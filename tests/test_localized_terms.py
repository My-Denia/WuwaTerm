"""Official JA/KO term surfaces: extraction, schema, lookup and HTTP contract.

The whole path is real here: a fixture in the pinned Arikatsu layout goes
through ``iter_records`` and ``create_database`` into ``TermService``, and the
HTTP assertions run the ASGI app. A surface upstream does not localize stays
``None``/absent - this module also pins that nothing is ever filled in by
translating or by guessing from a same-named row.
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from tests._product_test_helpers import add_terms, pin_version_fields, resolution_context_for
from tests.conftest import build_terms_database, get
from tests.test_api import build_client_app, issue_device
from wuwaterm.builder import ARIKATSU_BIN_SPECS
from wuwaterm.constants import (
    LOCALIZED_TERMS_REVISION_KEY,
    SOURCE_PROFILES,
)
from wuwaterm.data_source import SourceProvenance
from wuwaterm.db import SCHEMA_VERSION, connect, create_database
from wuwaterm.knowledge_db import compute_terms_db_revision
from wuwaterm.lookup import (
    LOCALIZED_SOURCE_LANGS,
    TERM_MATCH_LIMIT,
    LocalizedTermsUnavailableError,
    TermService,
    _prefix_upper_bound,
)
from wuwaterm.models import TermRecord
from wuwaterm.normalize import normalize_text
from wuwaterm_api import TERM_QUERY_MAX_LENGTH
from wuwaterm_api.auth import SCOPE_META

# (zh, en) per text key, with the localized surfaces a full checkout carries.
# A language missing from a row's dict is a real upstream gap.
TERMS: dict[str, tuple[str, str]] = {
    "Term850082_Title": ("声骸", "Echo"),
    "Term850078_Title": ("无音区", "Tacet Field"),
    "Tutorial_34369_Title": ("衍世千瓣", "Thousandfold Petals"),
    "Text_RoleFragment_Text": ("回音频段", "Waveband"),
    # Same Chinese surface, two meanings: the homonym case.
    "Term900001_Title": ("神威", "Divine Might"),
    "Term900002_Title": ("神威", "Awe"),
    # Same Japanese/Korean surface, different categories.
    "Term900003_Title": ("甲", "Alpha"),
    "Term900004_Title": ("乙", "Beta"),
    "MapMark_170100_MarkTitle": ("丙", "Gamma"),
}
JA = {
    # Rich-text markup is official and must be cleaned like the Chinese side.
    "Term850082_Title": "<color=#FF0000>音骸</color>",
    "Term850078_Title": "音のない区域",
    "Tutorial_34369_Title": "千花繚乱",
    "Text_RoleFragment_Text": "音の帯",
    "Term900001_Title": "神威",
    "Term900002_Title": "カムイ",
    "Term900003_Title": "共通",
    "Term900004_Title": "共通",
    "MapMark_170100_MarkTitle": "共通",
    # Present upstream but owned by no extracted term: never imported.
    "Unused_900_Title": "未使用",
}
KO = {
    "Term850082_Title": "에코",
    "Term850078_Title": "무음 구역",
    "Text_RoleFragment_Text": "음파 대역",
    "Term900001_Title": "신위",
    "Term900002_Title": "카무이",
    "Term900003_Title": "공통",
    "Term900004_Title": "공통",
    "MapMark_170100_MarkTitle": "공통",
    # Tutorial_34369_Title deliberately absent: no Korean surface exists.
}


def _write_json(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")


def _write_tree(root, terms, **languages):
    languages["zh-Hans"] = {key: pair[0] for key, pair in terms.items()}
    languages["en"] = {key: pair[1] for key, pair in terms.items()}
    for lang, rows in languages.items():
        _write_json(
            root / "Textmaps" / lang / "multi_text" / "MultiText.json",
            [{"Id": key, "Content": value} for key, value in rows.items()],
        )
    for spec in ARIKATSU_BIN_SPECS:
        _write_json(root / "BinData" / spec.config_file, [])


def _dictionary(path, records, *, exact_profile=False):
    profile = SOURCE_PROFILES["arikatsu"]
    versions = pin_version_fields() if exact_profile else ("fixture-unavailable",) * 3
    create_database(
        path,
        records,
        source_profile=profile,
        source_provenance=SourceProvenance(
            profile.name, profile.repo_url, profile.pinned_commit, *versions
        ),
    )
    return path


def _build_db(tmp_path: Path, *, localize: bool = True) -> Path:
    root = tmp_path / "wutheringdata"
    languages = {"ja": JA, "ko": KO} if localize else {}
    _write_tree(root, TERMS, **languages)
    return build_terms_database(tmp_path / "terms.db", root, "arikatsu")


@pytest.fixture(scope="module")
def localized_seed(tmp_path_factory):
    return _build_db(tmp_path_factory.mktemp("localized"))


@pytest.fixture
def localized_db(tmp_path, localized_seed):
    # Mutating tests (schema downgrade, deployment, new meanings) get private files.
    return shutil.copy2(localized_seed, tmp_path / "terms.db")


def _localized_rows(db_path: Path) -> dict[str, dict[str, str]]:
    by_key: dict[str, dict[str, str]] = {}
    with closing(connect(db_path)) as conn:
        for key, lang, surface in conn.execute(
            "SELECT t.text_key, l.lang, l.surface FROM term_localizations AS l "
            "JOIN terms AS t ON t.id = l.term_id ORDER BY t.text_key, l.lang"
        ):
            by_key.setdefault(key, {})[lang] = surface
    return by_key


def test_localizations_join_the_final_term_rows(localized_db):
    by_key = _localized_rows(localized_db)
    assert by_key["Term850082_Title"] == {"ja": "音骸", "ko": "에코"}
    assert by_key["Term850078_Title"] == {"ja": "音のない区域", "ko": "무음 구역"}
    # No Korean surface upstream, so no Korean row - not an empty one.
    assert by_key["Tutorial_34369_Title"] == {"ja": "千花繚乱"}
    # An upstream key owned by no term never enters the dictionary.
    assert "Unused_900_Title" not in by_key
    # Every localized row references an existing term row.
    with connect(localized_db) as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM term_localizations AS l "
            "LEFT JOIN terms AS t ON t.id = l.term_id WHERE t.id IS NULL"
        ).fetchone()[0] == 0


def test_localized_surfaces_are_cleaned_and_normalized(localized_db):
    service = TermService(localized_db)

    match = next(
        item
        for item in service.lookup_localized("音骸", "ja")
        if item.zh == "声骸"
    )

    assert match.ja == "音骸" and "<color" not in match.ja
    with connect(localized_db) as conn:
        row = conn.execute(
            "SELECT surface, normalized FROM term_localizations "
            "WHERE term_id = (SELECT id FROM terms WHERE zh = '声骸') AND lang = 'ja'"
        ).fetchone()
    assert row["surface"] == "音骸"
    assert row["normalized"] == normalize_text("音骸")


def _localized_revision(path):
    with closing(connect(path)) as conn:
        metadata = dict(conn.execute("SELECT key, value FROM metadata"))
    assert metadata["schema_version"] == SCHEMA_VERSION == "3"
    return metadata[LOCALIZED_TERMS_REVISION_KEY]


def test_terms_db_revision_ignores_localizations(tmp_path, localized_db):
    # Saved review bases and personal memory keep the Chinese/English identity.
    plain = _build_db(tmp_path / "without", localize=False)
    assert compute_terms_db_revision(localized_db) == compute_terms_db_revision(plain)
    revision = _localized_revision(localized_db)
    assert len(revision) == 64
    assert revision != _localized_revision(plain)


# --------------------------------------------------------------------------
# Lookup
# --------------------------------------------------------------------------


ECHO = {"zh": "声骸", "en": "Echo", "ja": "音骸", "ko": "에코"}


def test_lookup_answers_from_every_explicit_source_language(localized_db):
    service = TermService(localized_db)
    for lang, query in ECHO.items():
        matches = service.lookup_localized(query, lang)
        assert [item.zh for item in matches] == ["声骸"], (query, lang)

    assert LOCALIZED_SOURCE_LANGS == ("zh", "en", "ja", "ko")


def test_lookup_carries_all_four_surfaces_with_null_for_missing(localized_db):
    service = TermService(localized_db)

    match = service.lookup_localized("千花繚乱", "ja")[0]
    assert (match.zh, match.en, match.ja, match.ko) == (
        "衍世千瓣",
        "Thousandfold Petals",
        "千花繚乱",
        None,
    )
    reverse = service.lookup_localized("Thousandfold Petals", "en")[0]
    assert (reverse.ja, reverse.ko) == ("千花繚乱", None)


def test_the_same_kanji_surface_resolves_by_the_stated_language(localized_db):
    service = TermService(localized_db)

    as_chinese = service.lookup_localized("神威", "zh")
    as_japanese = service.lookup_localized("神威", "ja")

    # Same characters, different meaning: the language is the caller's word,
    # never inferred from the script.
    assert [item.en for item in as_chinese] == ["Divine Might", "Awe"]
    assert [item.en for item in as_japanese] == ["Divine Might"]


def test_homonyms_are_ordered_deterministically_and_bounded(localized_db):
    service = TermService(localized_db)

    matches = service.lookup_localized("共通", "ja")

    assert [item.category for item in matches] == ["core_term", "core_term", "location"]
    assert [item.en for item in matches] == ["Alpha", "Beta", "Gamma"]
    assert service.lookup_localized("共通", "ja") == matches
    assert len(service.lookup_localized("共通", "ja", limit=1)) == 1
    assert len(service.lookup_localized("共通", "ja", limit=TERM_MATCH_LIMIT + 100)) <= TERM_MATCH_LIMIT


def test_lookup_rejects_an_unknown_source_language(localized_db):
    with pytest.raises(ValueError, match="source_lang"):
        TermService(localized_db).lookup_localized("声骸", "fr")  # type: ignore[arg-type]


def test_no_match_is_an_empty_list_not_an_error(localized_db):
    assert TermService(localized_db).lookup_localized("없는 말", "ko") == []


def _downgrade(path):
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("DROP TABLE term_localizations")
        conn.execute("DELETE FROM metadata WHERE key = ?", (LOCALIZED_TERMS_REVISION_KEY,))
        conn.execute("UPDATE metadata SET value = '2' WHERE key = 'schema_version'")
    return path


@pytest.fixture
def downgraded_db(localized_db):
    return _downgrade(localized_db)


def test_schema_2_database_keeps_chinese_and_english_and_withdraws_localized(downgraded_db):
    service = TermService(downgraded_db)

    # The existing dictionary path is untouched.
    assert service.lookup_exact("声骸").best.entry.en == "Echo"
    assert service.term_count() > 0
    # And the localized capability is simply absent, never a crash.
    assert service.localized_terms_available() is False
    with pytest.raises(LocalizedTermsUnavailableError):
        service.lookup_localized("声骸", "zh")


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------


def _client(tmp_path, db):
    app, store = build_client_app(tmp_path, db)
    _, token = issue_device(store, "reader", [SCOPE_META])
    return app, token


@pytest.fixture
def client(tmp_path, localized_db):
    return _client(tmp_path, localized_db)


def _localized(client, q="声骸", source_lang="zh", **params):
    app, token = client
    if source_lang is not None:
        params["source_lang"] = source_lang
    return get(app, "/v1/terms/localized", token=token, params={"q": q, **params})


def test_capabilities_and_meta_advertise_localized_terms(client):
    app, token = client

    caps = get(app, "/v1/capabilities", token=token)
    meta = get(
        app,
        "/v1/meta",
        token=token,
        headers={"X-WuwaTerm-Meta-Features": "capabilities-v1"},
    )

    assert "localized-terms-v1" in caps.json()["capabilities"]
    assert "localized-terms-candidates-v1" in caps.json()["capabilities"]
    assert "localized-terms-v1" in meta.json()["capabilities"]


def test_localized_terms_endpoint_answers_all_four_languages(client):
    for lang, query in ECHO.items():
        response = _localized(client, query, lang)
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["query"] == query and body["source_lang"] == lang
        assert body["matches"][0] == {**ECHO, "category": "core_term"}
        assert response.headers["X-Request-Id"] == body["request_id"]


def test_localized_terms_endpoint_keeps_the_existing_terms_contract(client):
    app, token = client

    legacy = get(app, "/v1/terms", token=token, params={"q": "声骸"})
    localized = _localized(client)

    assert legacy.status_code == 200
    assert set(legacy.json()["matches"][0]) == {
        "zh",
        "en",
        "category",
        "score",
        "reason",
    }
    assert localized.status_code == 200
    assert set(localized.json()["matches"][0]) == {"zh", "en", "ja", "ko", "category"}


@pytest.mark.parametrize("params", [
    {"source_lang": None},
    {"source_lang": "fr"},
    {"q": "  "},
    {"q": "x" * (TERM_QUERY_MAX_LENGTH + 1), "source_lang": "en"},
    {"match": "fuzzy"},
], ids=["missing-language", "unknown-language", "blank", "too-long", "unknown-match"])
def test_localized_request_validation(client, params):
    response = _localized(client, **params)
    assert response.status_code == 400, response.text
    assert response.json()["error"]["code"] == "invalid_request"


def test_localized_terms_endpoint_requires_the_meta_scope(client):
    app, _token = client

    response = get(
        app, "/v1/terms/localized", params={"q": "声骸", "source_lang": "zh"}
    )

    assert response.status_code == 401


@pytest.fixture
def legacy_db(tmp_path):
    return _write_schema_2_db(tmp_path / "legacy.db")


@pytest.mark.parametrize("database", ["downgraded_db", "sample_db", "legacy_db"])
def test_unavailable_dictionary_hides_both_localized_modes(tmp_path, request, database):
    client_pair = _client(tmp_path, request.getfixturevalue(database))
    app, token = client_pair
    caps = get(app, "/v1/capabilities", token=token).json()["capabilities"]
    assert "localized-terms-v1" not in caps
    assert "localized-terms-candidates-v1" not in caps
    terms = get(app, "/v1/terms", token=token, params={"q": "声骸"})
    assert terms.status_code == 200 and terms.json()["matches"][0]["en"] == "Echo"
    for params in ({}, {"match": "candidates"}):
        response = _localized(client_pair, **params)
        assert response.status_code == 503
        assert response.json()["error"]["code"] == "localized_terms_unavailable"


def test_localized_terms_endpoint_is_documented_in_openapi(client):
    app, _token = client

    document = app.openapi()

    operation = document["paths"]["/v1/terms/localized"]["get"]
    parameters = {item["name"]: item for item in operation["parameters"]}
    assert set(parameters) == {"q", "source_lang", "limit", "match"}
    assert parameters["source_lang"]["required"] is True
    assert parameters["source_lang"]["schema"]["enum"] == ["zh", "en", "ja", "ko"]
    assert parameters["limit"]["schema"]["default"] == TERM_MATCH_LIMIT
    assert parameters["match"]["required"] is False
    assert parameters["match"]["schema"]["default"] == "exact"
    assert parameters["match"]["schema"]["enum"] == ["exact", "candidates"]

    schemas = document["components"]["schemas"]
    assert set(schemas["LocalizedTermMatchBody"]["properties"]) == {
        "zh", "en", "ja", "ko", "category"
    }
    assert set(schemas["LocalizedTermsResponseBody"]["properties"]) == {
        "query", "source_lang", "matches", "request_id"
    }
    assert set(schemas["LocalizedTermCandidateMatchBody"]["properties"]) == {
        "zh", "en", "ja", "ko", "category", "match_kind"
    }
    assert schemas["LocalizedTermCandidateMatchBody"]["properties"]["match_kind"]["enum"] == [
        "exact", "prefix", "contains"
    ]
    ok_schema = operation["responses"]["200"]["content"]["application/json"]["schema"]
    assert set(ok_schema["anyOf"][0]) == {"$ref"}
    assert {
        item["$ref"] for item in ok_schema["anyOf"]
    } == {
        "#/components/schemas/LocalizedTermsResponseBody",
        "#/components/schemas/LocalizedTermCandidatesResponseBody",
    }


# --------------------------------------------------------------------------
# Bounded answers, snapshot freshness and deployment schema compatibility
# --------------------------------------------------------------------------


def _write_schema_2_db(path: Path) -> Path:
    echo = TermRecord("core_term", "fixture.json", "1", "Term850082_Title", "声骸", "Echo")
    return _downgrade(_dictionary(path, [echo], exact_profile=True))


def _repeated(index, zh, en, *localizations):
    return TermRecord(
        "core_term", "repeat.json", str(index), f"Repeat_{index}", zh, en,
        localizations=localizations,
    )


def test_a_repeated_meaning_does_not_hide_a_later_one(localized_db):
    # Six copies exhaust the SQL limit unless meanings are deduplicated first.
    records = [_repeated(i, "同名测试", "Same Meaning") for i in range(6)]
    records.append(_repeated(99, "同名测试", "Another Meaning"))
    add_terms(localized_db, records)
    matches = TermService(localized_db).lookup_localized("同名测试", "zh", limit=5)

    assert [item.en for item in matches] == ["Same Meaning", "Another Meaning"]


def test_localized_availability_belongs_to_the_snapshot(tmp_path, localized_db):
    service = TermService(localized_db)
    assert service.snapshot().localized_terms_available is True

    # Replacing the file is what a deployment does; the next snapshot must read
    # the new revision instead of keeping the first answer.
    os.replace(_write_schema_2_db(tmp_path / "legacy.db"), localized_db)

    assert service.localized_terms_available() is False
    assert service.lookup_exact("声骸").best.entry.en == "Echo"


def test_runtime_snapshot_accepts_a_schema_2_database_but_not_a_contradiction(
    tmp_path, monkeypatch
):
    import scripts.runtime_update as runtime_update

    root = tmp_path / "deployment"
    (root / "data").mkdir(parents=True)
    db_path = _write_schema_2_db(root / "data" / "terms.db")
    monkeypatch.setattr(runtime_update, "ROOT", root)

    identity = runtime_update._database_snapshot()

    assert identity.terms_provenance["schema_version"] == "2"

    # Claiming schema 3 without the table is still refused.
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "UPDATE metadata SET value = ? WHERE key = 'schema_version'",
            (SCHEMA_VERSION,),
        )
    with pytest.raises(runtime_update.RuntimeUpdateError, match="invalid_database"):
        runtime_update._database_snapshot()


def test_runtime_snapshot_rejects_schema_2_metadata_on_a_schema_3_table_set(
    tmp_path, monkeypatch, localized_db
):
    import scripts.runtime_update as runtime_update

    root = tmp_path / "deployment"
    (root / "data").mkdir(parents=True)
    with sqlite3.connect(localized_db) as conn:
        conn.execute("UPDATE metadata SET value = '2' WHERE key = 'schema_version'")
    (root / "data" / "terms.db").write_bytes(localized_db.read_bytes())
    monkeypatch.setattr(runtime_update, "ROOT", root)

    with pytest.raises(runtime_update.RuntimeUpdateError, match="invalid_database"):
        runtime_update._database_snapshot()


def test_build_manifest_admits_a_schema_2_database_only_when_asked(tmp_path):
    from scripts.deployment_manifest import ManifestError, build_manifest

    db_path = _write_schema_2_db(tmp_path / "terms.db")
    kwargs = dict(
        source_commit="a" * 40,
        image_ref="wuwaterm-runtime:test",
        image_id="sha256:" + "b" * 64,
        image_digest="sha256:" + "c" * 64,
        image_revision="a" * 40,
        db_path=db_path,
        db_display_path="data/terms.db",
        backup_path="none",
        deployment_utc="2026-12-14T00:00:00Z",
    )

    with pytest.raises(ManifestError, match="schema_version"):
        build_manifest(**kwargs)

    payload = build_manifest(**kwargs, allow_legacy_schema=True)

    assert payload["database"]["provenance"]["schema_version"] == "2"


def test_review_identity_and_resolution_context_are_independent_of_the_storage_schema(
    tmp_path, localized_db
):
    """Core's review identity is storage-schema independent; the reported string is not.

    The review report carries the served dictionary's `schema_version`, so that
    one string honestly differs between "2" and "3" - and the `.wuwaterm`
    segment caches of the Web and Windows clients include it in their basis
    six-tuple, so a 2 -> 3 upgrade costs them one re-review (no manuscript is
    lost). Everything Core itself decides with is independent of it:
    `dictionary.revision` (the SHA-256 of the term rows), both submitted-side
    revisions, the matcher revision, the findings, and the `resolution_context`
    built from them - so a basis produced by a schema-2 server still validates
    against a schema-3 one.
    """
    from wuwaterm.application import review_pair

    source = "声骸与无音区"
    target = "Echo and Tacet Field"
    schema_3 = review_pair(
        TermService(localized_db), source, target, "en", review_version="review-v2"
    )

    legacy = tmp_path / "legacy-review.db"
    legacy.write_bytes(localized_db.read_bytes())
    _downgrade(legacy)
    schema_2 = review_pair(
        TermService(legacy), source, target, "en", review_version="review-v2"
    )

    assert schema_3.dictionary.schema_version == SCHEMA_VERSION
    assert schema_2.dictionary.schema_version == "2"
    assert schema_3.dictionary.revision == schema_2.dictionary.revision
    assert schema_3.source_revision == schema_2.source_revision
    assert schema_3.target_revision == schema_2.target_revision
    assert schema_3.matcher_revision == schema_2.matcher_revision
    assert schema_3.findings == schema_2.findings

    # The basis a schema-2 server produced is still accepted by a schema-3 one.
    finding = next(
        item
        for item in schema_2.findings
        if item.candidates and item.source_span is not None
    )
    resolved = review_pair(
        TermService(localized_db),
        source,
        target,
        "en",
        (
            {
                "mention_id": finding.id,
                "choice": "official_pair",
                "candidate_id": finding.candidates[0].candidate_id,
            },
        ),
        review_version="review-v2",
        resolution_context=resolution_context_for(schema_2),
    )

    assert resolved.dictionary.schema_version == SCHEMA_VERSION
    resolved_finding = next(item for item in resolved.findings if item.id == finding.id)
    assert resolved_finding.candidates == finding.candidates


# --------------------------------------------------------------------------
# On-demand candidate retrieval (match=candidates, ADR 0028)
# --------------------------------------------------------------------------

# Surfaces chosen so one query per language walks all three tiers:
# exact "音波"/"음파"/"sound", prefix "音波帯"/"음파대"/"Sound Wave" and
# "音波語"/"음파어"/"Sound Waves", contains "無音波"/"무음파"/"The Sound Field".
CANDIDATE_TERMS: tuple[TermRecord, ...] = (
    TermRecord(
        "core_term", "fixture.json", "sound", "Sound", "音波", "Sound",
        localizations=(("ja", "音波"), ("ko", "음파")),
    ),
    TermRecord(
        "core_term", "fixture.json", "sound-wave", "SoundWave", "音波区", "Sound Wave",
        localizations=(("ja", "音波帯"), ("ko", "음파대")),
    ),
    TermRecord(
        "core_term", "fixture.json", "sound-waves", "SoundWaves", "音波語",
        "Sound Waves", localizations=(("ja", "音波語"), ("ko", "음파어")),
    ),
    TermRecord(
        "location", "fixture.json", "sound-field", "SoundField", "无音波",
        "The Sound Field", localizations=(("ja", "無音波"), ("ko", "무음파")),
    ),
    TermRecord(
        "buff", "fixture.json", "percent", "Percent", "100%_dmg", "Percent Under",
        localizations=(("ja", "100%_ダメージ"), ("ko", "피해 100%")),
    ),
    TermRecord(
        "buff", "fixture.json", "thousand", "Thousand", "1000x", "Thousand X",
        localizations=(("ja", "1000倍"), ("ko", "1000배")),
    ),
    TermRecord(
        "core_term", "fixture.json", "max", "Max", "\U0010FFFFA", "Max Plus",
        localizations=(("ja", "\U0010FFFFA"), ("ko", "최대")),
    ),
    TermRecord(
        "core_term", "fixture.json", "suffix", "Suffix", "a\U0010FFFFB", "Max Suffix",
        localizations=(("ja", "a\U0010FFFFB"), ("ko", "최대2")),
    ),
    TermRecord(
        "core_term", "fixture.json", "bee", "Bee", "b", "Bee",
        localizations=(("ja", "b"), ("ko", "비")),
    ),
    # U+D7FF is the last scalar before the UTF-16 surrogate range, so its
    # prefix successor has to skip 0xD800..0xDFFF.
    TermRecord(
        "core_term", "fixture.json", "d7ff", "D7FF", "힯", "D7FF Tail",
        localizations=(("ja", "\uD7FFの"), ("ko", "\uD7FF어")),
    ),
)


@pytest.fixture(scope="module")
def candidate_seed(tmp_path_factory):
    path = tmp_path_factory.mktemp("candidates") / "terms.db"
    return _dictionary(path, CANDIDATE_TERMS)


@pytest.fixture
def candidate_service(tmp_path, candidate_seed):
    db = shutil.copy2(candidate_seed, tmp_path / "candidates.db")
    with closing(TermService(db)) as service:
        yield service


def _candidates(tmp_path, records):
    return TermService(_dictionary(tmp_path / "candidates.db", records))


@pytest.mark.parametrize(
    ("source_lang", "query"),
    [("zh", "音波"), ("en", "sound"), ("ja", "音波"), ("ko", "음파")],
)
def test_candidates_order_exact_prefix_contains_in_every_language(
    candidate_service, source_lang, query
):
    matches = candidate_service.lookup_localized_candidates(query, source_lang)

    assert [(item.match_kind, item.en) for item in matches] == [
        ("exact", "Sound"),
        ("prefix", "Sound Wave"),
        ("prefix", "Sound Waves"),
        ("contains", "The Sound Field"),
    ]
    # A meaning reached twice keeps its strongest tier: no duplicate survived.
    assert len({(item.zh, item.en, item.ja, item.ko, item.category) for item in matches}) == len(matches)


@pytest.mark.parametrize(("query", "lang", "expected"), [
    ("100%", "zh", ["Percent Under"]),
    ("100%_", "zh", ["Percent Under"]),
    ("\U0010FFFF", "ja", ["Max Plus"]),  # no upper bound
    ("a\U0010FFFF", "ja", ["Max Suffix"]),  # suffix pops before incrementing
    ("\uD7FF", "ja", ["D7FF Tail"]),
    ("\uD7FF", "ko", ["D7FF Tail"]),
    ("\uD7FF\U0010FFFF", "ja", []),
])
def test_candidate_prefix_literal_and_scalar_bounds(candidate_service, query, lang, expected):
    matches = candidate_service.lookup_localized_candidates(query, lang)
    assert isinstance(matches, list)
    assert [item.en for item in matches] == expected


def test_candidate_prefix_bound_skips_the_surrogate_range():
    assert _prefix_upper_bound("\uD7FF") == "\uE000"
    assert _prefix_upper_bound("\uD7FF\U0010FFFF") == "\uE000"


def test_candidate_tiers_dedupe_raw_rows_before_counting_the_limit(tmp_path):
    records = [
        _repeated(i, "重复", "Repeat", ("ja", "重複語"), ("ko", "중복어"))
        for i in range(6)
    ]
    records.append(_repeated(99, "重复语", "Repeat Tail", ("ja", "重複語尾"), ("ko", "중복어끝")))
    service = _candidates(tmp_path, records)

    assert [(item.en, item.match_kind) for item in service.lookup_localized_candidates("重複", "ja", limit=2)] == [
        ("Repeat", "prefix"),
        ("Repeat Tail", "prefix"),
    ]
    assert [item.en for item in service.lookup_localized_candidates("重複", "ja", limit=1)] == [
        "Repeat"
    ]


def test_candidate_carries_null_for_a_language_the_source_lacks(tmp_path):
    service = _candidates(
        tmp_path,
        (
            TermRecord(
                "core_term", "fixture.json", "ja-only", "JaOnly", "仅日",
                "Japanese Only", localizations=(("ja", "音のみ"),),
            ),
        ),
    )

    match = service.lookup_localized_candidates("音", "ja")[0]

    assert (match.ja, match.ko) == ("音のみ", None)
    assert match.match_kind == "prefix"


def test_one_scalar_query_skips_the_contains_tier(tmp_path):
    service = _candidates(
        tmp_path,
        (
            TermRecord(
                "core_term", "fixture.json", "1", "Prefix", "甲", "Prefix",
                localizations=(("ko", "파형"),),
            ),
            TermRecord(
                "core_term", "fixture.json", "2", "Inside", "乙", "Inside",
                localizations=(("ko", "무음파"),),
            ),
        ),
    )

    assert [item.en for item in service.lookup_localized_candidates("파", "ko")] == ["Prefix"]
    # Two scalars are enough for the contains tier to see the embedded surface.
    assert [item.en for item in service.lookup_localized_candidates("음파", "ko")] == ["Inside"]


def test_candidates_default_and_explicit_exact_keep_the_original_body(client):
    default = _localized(client)
    explicit = _localized(client, match="exact")
    assert default.status_code == 200, default.text
    assert explicit.status_code == 200, explicit.text
    default_body = default.json()
    explicit_body = explicit.json()
    assert default_body.pop("request_id")
    assert explicit_body.pop("request_id")
    assert default_body == explicit_body
    assert set(default_body) == {"query", "source_lang", "matches"}
    assert set(default_body["matches"][0]) == {"zh", "en", "ja", "ko", "category"}


def test_candidates_match_mode_returns_typed_candidates(client):
    exact = _localized(client, "音骸", "ja", match="candidates")
    prefixed = _localized(client, "音", "ja", match="candidates")
    assert exact.status_code == 200, exact.text
    body = exact.json()
    assert set(body) == {"query", "source_lang", "matches", "request_id"}
    assert set(body["matches"][0]) == {"zh", "en", "ja", "ko", "category", "match_kind"}
    assert body["matches"][0]["match_kind"] == "exact"
    assert prefixed.status_code == 200, prefixed.text
    kinds = [item["match_kind"] for item in prefixed.json()["matches"]]
    assert kinds and set(kinds) == {"prefix"}


# --------------------------------------------------------------------------
# Native Traditional Chinese (zh-Hant) surfaces inside schema 3
# --------------------------------------------------------------------------


def _build_zh_hant_db(tmp_path: Path, *, include_zh_hant: bool = True) -> Path:
    root = tmp_path / "wutheringdata"
    terms = {
        "Term850082_Title": ("声骸", "Echo"),
        "Term850078_Title": ("无音区", "Tacet Field"),
        "RoleInfo_1205_Name": ("长离", "Changli"),
        "Area_41001_Title": ("星炬学院", "Startorch Academy"),
        # Same simplified/traditional surface across two senses.
        "Term900001_Title": ("神威", "Divine Might"),
        "Term900002_Title": ("神威", "Awe"),
        # Masked in main MultiText and resolved via RedirectDbIndex=1.
        "Term900003_Title": ("炽霞", "Chixia"),
        # Canonical simplified surface intentionally matches another row's zh-Hant.
        "Term900004_Title": ("芙露德莉斯", "Canonical Entry"),
        "Term900005_Title": ("芙露德莉丝", "Redirected Entry"),
    }
    _write_tree(
        root, terms,
        ja={
            "Term850082_Title": "音骸",
            "Term850078_Title": "音のない区域",
            "Area_41001_Title": "スタートーチ学園",
        },
        ko={"Term850082_Title": "에코", "Term850078_Title": "무음 구역"},
    )
    _write_json(
        root / "BinData/role/roleinfo.json",
        [{"Id": 1205, "Name": "RoleInfo_1205_Name"}],
    )
    if include_zh_hant:
        hant = root / "Textmaps/zh-Hant"
        _write_json(hant / "multi_text/MultiText.json", [
            {"Id": "Term850082_Title", "Content": "<color=#FFFFFF>聲骸</color>"},
            {"Id": "Term850078_Title", "Content": "無音區"},
            {"Id": "RoleInfo_1205_Name", "Content": "長離"},
            {"Id": "Area_41001_Title", "Content": "星炬學院"},
            {"Id": "Term900001_Title", "Content": "神威"},
            {"Id": "Term900002_Title", "Content": "神威"},
            {"Id": "Term900003_Title", "Content": "****", "RedirectDbIndex": 1},
            {"Id": "Term900005_Title", "Content": "芙露德莉斯"},
            {"Id": "Term900004_Title", "Content": "***"},  # no redirect
        ])
        _write_json(
            hant / "multi_text_1sthalf/MultiText.json",
            [{"Id": "Term900003_Title", "Content": "熾霞"}],
        )
    return build_terms_database(tmp_path / "terms-zh-hant.db", root, "arikatsu")


def test_zh_hant_extraction_handles_redirects_masks_and_missing_dir(tmp_path):
    with_hant = _build_zh_hant_db(tmp_path / "with", include_zh_hant=True)
    without_hant = _build_zh_hant_db(tmp_path / "without", include_zh_hant=False)

    assert compute_terms_db_revision(with_hant) == compute_terms_db_revision(
        without_hant
    )
    by_key = _localized_rows(with_hant)
    assert by_key["RoleInfo_1205_Name"]["zh-Hant"] == "長離"
    assert by_key["Term850082_Title"]["zh-Hant"] == "聲骸"
    assert by_key["Term900003_Title"]["zh-Hant"] == "熾霞"
    assert "zh-Hant" not in by_key.get("Term900004_Title", {})
    assert all("zh-Hant" not in row for row in _localized_rows(without_hant).values())


def test_zh_hant_exact_and_localized_lookup_preserve_contracts(tmp_path):
    db_path = _build_zh_hant_db(tmp_path, include_zh_hant=True)
    service = TermService(db_path)
    try:
        # Exact dictionary lookup hits native zh-Hant surfaces and normalizes spacing.
        changli = service.lookup_exact(" 長 離 ")
        assert changli.exact is True
        assert changli.best is not None
        assert (changli.best.entry.zh, changli.best.entry.en) == ("长离", "Changli")
        assert service.term_text("熾霞") == "Chixia"
        assert service.lookup("聲骸").best.entry.en == "Echo"  # type: ignore[union-attr]

        # Canonical zh-Hans/en exact index takes precedence on collisions.
        canonical = service.lookup_exact("芙露德莉斯")
        assert canonical.exact is True
        assert canonical.best is not None
        assert canonical.best.entry.en == "Canonical Entry"

        # Localized lookup accepts native zh-Hant under source_lang="zh" without
        # altering the four-language wire contract or JA/KO behavior.
        loc_exact = service.lookup_localized("星炬學院", "zh")
        assert [(m.zh, m.en, m.ja, m.ko, m.category) for m in loc_exact] == [
            ("星炬学院", "Startorch Academy", "スタートーチ学園", None, "location")
        ]
        loc_prefix = service.lookup_localized_candidates("星炬學", "zh")
        assert [(c.zh, c.en, c.match_kind) for c in loc_prefix] == [
            ("星炬学院", "Startorch Academy", "prefix")
        ]
        loc_contains = service.lookup_localized_candidates("炬學院", "zh")
        assert [(c.zh, c.en, c.match_kind) for c in loc_contains] == [
            ("星炬学院", "Startorch Academy", "contains")
        ]
        assert [m.en for m in service.lookup_localized("神威", "zh")] == [
            "Divine Might",
            "Awe",
        ]
        assert [m.zh for m in service.lookup_localized("音骸", "ja")] == ["声骸"]
        assert [m.zh for m in service.lookup_localized("에코", "ko")] == ["声骸"]
    finally:
        service.close()


def test_zh_hant_exact_index_tracks_snapshot_updates(tmp_path):
    db_path = _build_zh_hant_db(tmp_path, include_zh_hant=True)
    service = TermService(db_path)
    try:
        inflight = service.snapshot()
        assert service.lookup_exact("長離").exact is True

        with connect(db_path) as writer:
            writer.execute(
                "UPDATE term_localizations SET surface = ?, normalized = ? "
                "WHERE lang = 'zh-Hant' AND surface = '長離'",
                ("長離改", normalize_text("長離改")),
            )
            writer.commit()

        assert service.lookup_exact("長離改").exact is True
        assert service.lookup_exact("長離").exact is False
        assert "長離" in inflight.zh_hant_exact_index
        assert "長離改" not in inflight.zh_hant_exact_index
    finally:
        service.close()


def test_zh_hant_review_basis_is_hant_only(tmp_path):
    """Review keeps the zh/en identity while its matcher basis tracks Hant only.

    The Chinese/English revision is what the knowledge binding and personal
    memory are keyed to, so adding Traditional Chinese surfaces must not move
    it. The matcher basis does move - it is the review resolution basis - but
    only for ``zh-Hant``: Japanese/Korean rows leave it alone.
    """

    from wuwaterm.application import review_pair
    from wuwaterm.cjk_span import MATCHER_REVISION
    from wuwaterm.review import VERDICT_VERIFIED, ReviewRequestError

    with_hant = _build_zh_hant_db(tmp_path / "with", include_zh_hant=True)
    without_hant = _build_zh_hant_db(tmp_path / "without", include_zh_hant=False)
    hant_service = TermService(with_hant)
    plain_service = TermService(without_hant)
    try:
        hant_snapshot = hant_service.snapshot()
        plain_snapshot = plain_service.snapshot()
        assert (
            hant_snapshot.dictionary_identity.revision
            == plain_snapshot.dictionary_identity.revision
        )
        assert plain_snapshot.zh_hant_revision is None
        assert hant_snapshot.zh_hant_revision is not None

        hant_report = review_pair(
            hant_service, "Echo", "聲骸", "zh", review_version="review-v2"
        )
        plain_report = review_pair(
            plain_service, "Echo", "声骸", "zh", review_version="review-v2"
        )
        assert hant_report.dictionary.revision == plain_report.dictionary.revision
        assert plain_report.matcher_revision == MATCHER_REVISION
        assert hant_report.matcher_revision != MATCHER_REVISION
        assert hant_report.findings != plain_report.findings

        # Japanese/Korean-only change: neither the Hant attribution nor the
        # matcher basis moves.
        with connect(with_hant) as writer:
            writer.execute(
                "UPDATE term_localizations SET surface = 'エコー', "
                "normalized = 'エコー' WHERE lang = 'ja'"
            )
            writer.commit()
        assert (
            hant_service.snapshot().zh_hant_revision
            == hant_snapshot.zh_hant_revision
        )
        assert (
            review_pair(
                hant_service, "Echo", "聲骸", "zh", review_version="review-v2"
            ).matcher_revision
            == hant_report.matcher_revision
        )

        # Response basis, resolution validation and semantic review read the
        # same value: the Hant-aware basis is current, the lexicon-only one is
        # stale.
        finding = next(
            item
            for item in hant_report.findings
            if any(candidate.en == "Echo" for candidate in item.candidates)
        )
        candidate = next(
            candidate for candidate in finding.candidates if candidate.en == "Echo"
        )
        resolution = {
            "mention_id": finding.id,
            "choice": "official_pair",
            "candidate_id": candidate.candidate_id,
        }
        context = resolution_context_for(hant_report)
        resolved = review_pair(
            hant_service,
            "Echo",
            "聲骸",
            "zh",
            (resolution,),
            review_version="review-v2",
            resolution_context=context,
        )
        assert (
            next(item for item in resolved.findings if item.id == finding.id).verdict
            == VERDICT_VERIFIED
        )
        with pytest.raises(ReviewRequestError, match="stale"):
            review_pair(
                hant_service,
                "Echo",
                "聲骸",
                "zh",
                (resolution,),
                review_version="review-v2",
                resolution_context={
                    **context,
                    "matcher_revision": MATCHER_REVISION,
                },
            )
    finally:
        hant_service.close()
        plain_service.close()
