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
import sqlite3
from pathlib import Path

import pytest

from tests.conftest import get
from tests.test_api import build_client_app, issue_device
from wuwaterm.builder import ARIKATSU_BIN_SPECS, iter_records
from wuwaterm.constants import (
    LOCALIZED_TERMS_REVISION_KEY,
    SOURCE_PROFILES,
)
from wuwaterm.data_source import SourceProvenance
from wuwaterm.db import SCHEMA_VERSION, connect, create_database, insert_records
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


def _write_textmap(root: Path, lang: str, rows: dict[str, str]) -> None:
    path = root / "Textmaps" / lang / "multi_text" / "MultiText.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            [{"Id": key, "Content": value} for key, value in rows.items()],
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )


def _write_tree(root: Path, *, localize: bool = True) -> Path:
    _write_textmap(root, "zh-Hans", {key: pair[0] for key, pair in TERMS.items()})
    _write_textmap(root, "en", {key: pair[1] for key, pair in TERMS.items()})
    if localize:
        _write_textmap(root, "ja", JA)
        _write_textmap(root, "ko", KO)
    for spec in ARIKATSU_BIN_SPECS:
        config = root / "BinData" / spec.config_file
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text("[]\n", encoding="utf-8")
    return root


def _provenance(*, exact_profile: bool = False) -> SourceProvenance:
    profile = SOURCE_PROFILES["arikatsu"]
    if exact_profile:
        return SourceProvenance(
            profile=profile.name,
            repo_url=profile.repo_url,
            commit=profile.pinned_commit,
            game_version=profile.expected_game_version or "",
            resource_version=profile.expected_resource_version or "",
            changelist=profile.expected_changelist or "",
        )
    return SourceProvenance(
        profile=profile.name,
        repo_url=profile.repo_url,
        commit=profile.pinned_commit,
        game_version="fixture-unavailable",
        resource_version="fixture-unavailable",
        changelist="fixture-unavailable",
    )


def _build_db(tmp_path: Path, *, localize: bool = True) -> Path:
    root = _write_tree(tmp_path / "wutheringdata", localize=localize)
    profile = SOURCE_PROFILES["arikatsu"]
    db_path = tmp_path / "terms.db"
    create_database(
        db_path,
        iter_records(root, profile.name),
        source_profile=profile,
        source_provenance=_provenance(),
    )
    return db_path


@pytest.fixture()
def localized_db(tmp_path: Path) -> Path:
    return _build_db(tmp_path)


def _localized_rows(db_path: Path) -> list[tuple[str, str, str]]:
    with connect(db_path) as conn:
        return [
            (str(row["text_key"]), str(row["lang"]), str(row["surface"]))
            for row in conn.execute(
                "SELECT t.text_key, l.lang, l.surface FROM term_localizations AS l "
                "JOIN terms AS t ON t.id = l.term_id "
                "ORDER BY t.text_key, l.lang"
            )
        ]


# --------------------------------------------------------------------------
# Builder and schema
# --------------------------------------------------------------------------


def test_localizations_join_the_final_term_rows(localized_db):
    rows = _localized_rows(localized_db)

    by_key: dict[str, dict[str, str]] = {}
    for text_key, lang, surface in rows:
        by_key.setdefault(text_key, {})[lang] = surface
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


def test_schema_3_records_the_localized_revision(localized_db):
    with connect(localized_db) as conn:
        metadata = dict(conn.execute("SELECT key, value FROM metadata").fetchall())

    assert metadata["schema_version"] == SCHEMA_VERSION == "3"
    assert len(metadata[LOCALIZED_TERMS_REVISION_KEY]) == 64


def test_terms_db_revision_ignores_localizations(tmp_path):
    # The Chinese/English dictionary identity must not move because a
    # localization was added: saved review bases and personal memory stay valid.
    with_localized = _build_db(tmp_path / "with", localize=True)
    without_localized = _build_db(tmp_path / "without", localize=False)

    assert compute_terms_db_revision(with_localized) == compute_terms_db_revision(
        without_localized
    )
    with connect(with_localized) as conn:
        localized_revision = dict(
            conn.execute("SELECT key, value FROM metadata").fetchall()
        )[LOCALIZED_TERMS_REVISION_KEY]
    with connect(without_localized) as conn:
        empty_revision = dict(
            conn.execute("SELECT key, value FROM metadata").fetchall()
        )[LOCALIZED_TERMS_REVISION_KEY]
    assert localized_revision != empty_revision


# --------------------------------------------------------------------------
# Lookup
# --------------------------------------------------------------------------


def test_lookup_answers_from_every_explicit_source_language(localized_db):
    service = TermService(localized_db)

    expected = {
        ("声骸", "zh"),
        ("Echo", "en"),
        ("音骸", "ja"),
        ("에코", "ko"),
    }
    for query, lang in expected:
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


def test_schema_2_database_keeps_chinese_and_english_and_withdraws_localized(
    localized_db,
):
    with sqlite3.connect(localized_db) as conn:
        conn.execute("DROP TABLE term_localizations")
        conn.execute(
            "DELETE FROM metadata WHERE key = ?", (LOCALIZED_TERMS_REVISION_KEY,)
        )
        conn.execute("UPDATE metadata SET value = '2' WHERE key = 'schema_version'")
    service = TermService(localized_db)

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


@pytest.fixture()
def client(tmp_path: Path, localized_db: Path):
    app, store = build_client_app(tmp_path, localized_db)
    _device, token = issue_device(store, "reader", [SCOPE_META])
    return app, token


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
    app, token = client

    for query, lang in (("声骸", "zh"), ("Echo", "en"), ("音骸", "ja"), ("에코", "ko")):
        response = get(
            app,
            "/v1/terms/localized",
            token=token,
            params={"q": query, "source_lang": lang},
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["query"] == query and body["source_lang"] == lang
        assert body["matches"][0] == {
            "zh": "声骸",
            "en": "Echo",
            "ja": "音骸",
            "ko": "에코",
            "category": "core_term",
        }
        assert response.headers["X-Request-Id"] == body["request_id"]


def test_localized_terms_endpoint_keeps_the_existing_terms_contract(client):
    app, token = client

    legacy = get(app, "/v1/terms", token=token, params={"q": "声骸"})
    localized = get(
        app,
        "/v1/terms/localized",
        token=token,
        params={"q": "声骸", "source_lang": "zh"},
    )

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


def test_localized_terms_endpoint_requires_language_and_bounds_query(client):
    app, token = client

    missing_lang = get(app, "/v1/terms/localized", token=token, params={"q": "声骸"})
    bad_lang = get(
        app,
        "/v1/terms/localized",
        token=token,
        params={"q": "声骸", "source_lang": "fr"},
    )
    empty = get(
        app,
        "/v1/terms/localized",
        token=token,
        params={"q": "  ", "source_lang": "zh"},
    )
    too_long = get(
        app,
        "/v1/terms/localized",
        token=token,
        params={"q": "x" * (TERM_QUERY_MAX_LENGTH + 1), "source_lang": "en"},
    )

    for response in (missing_lang, bad_lang, empty, too_long):
        assert response.status_code == 400, response.text
        assert response.json()["error"]["code"] == "invalid_request"


def test_localized_terms_endpoint_requires_the_meta_scope(client):
    app, _token = client

    response = get(
        app, "/v1/terms/localized", params={"q": "声骸", "source_lang": "zh"}
    )

    assert response.status_code == 401


def test_schema_2_dictionary_answers_503_and_hides_the_capability(
    tmp_path: Path, localized_db
):
    with sqlite3.connect(localized_db) as conn:
        conn.execute("DROP TABLE term_localizations")
        conn.execute(
            "DELETE FROM metadata WHERE key = ?", (LOCALIZED_TERMS_REVISION_KEY,)
        )
        conn.execute("UPDATE metadata SET value = '2' WHERE key = 'schema_version'")
    app, store = build_client_app(tmp_path, localized_db)
    _device, token = issue_device(store, "reader", [SCOPE_META])

    caps = get(app, "/v1/capabilities", token=token)
    terms = get(app, "/v1/terms", token=token, params={"q": "声骸"})
    localized = get(
        app,
        "/v1/terms/localized",
        token=token,
        params={"q": "声骸", "source_lang": "zh"},
    )

    assert "localized-terms-v1" not in caps.json()["capabilities"]
    # The Chinese/English dictionary keeps working.
    assert terms.status_code == 200 and terms.json()["matches"][0]["en"] == "Echo"
    assert localized.status_code == 503
    assert localized.json()["error"]["code"] == "localized_terms_unavailable"


def test_dictionary_without_localized_data_hides_the_capability(
    tmp_path: Path, sample_db
):
    app, store = build_client_app(tmp_path, sample_db)
    _device, token = issue_device(store, "reader", [SCOPE_META])

    caps = get(app, "/v1/capabilities", token=token)
    localized = get(
        app, "/v1/terms/localized", token=token, params={"q": "声骸", "source_lang": "zh"}
    )

    assert "localized-terms-v1" not in caps.json()["capabilities"]
    assert localized.status_code == 503
    assert localized.json()["error"]["code"] == "localized_terms_unavailable"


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
    """A complete schema-2 dictionary with profile-exact provenance."""
    profile = SOURCE_PROFILES["arikatsu"]
    create_database(
        path,
        [
            TermRecord(
                "core_term", "fixture.json", "1", "Term850082_Title", "声骸", "Echo"
            )
        ],
        source_profile=profile,
        source_provenance=_provenance(exact_profile=True),
    )
    with sqlite3.connect(path) as conn:
        conn.execute("DROP TABLE term_localizations")
        conn.execute(
            "DELETE FROM metadata WHERE key = ?", (LOCALIZED_TERMS_REVISION_KEY,)
        )
        conn.execute("UPDATE metadata SET value = '2' WHERE key = 'schema_version'")
    return path


def test_a_repeated_meaning_does_not_hide_a_later_one(localized_db):
    """The answer bound counts meanings, not raw rows.

    Six source rows carry the same Chinese surface with the same official
    English, and a seventh carries another meaning. A SQL ``LIMIT`` before the
    deduplication would spend the whole answer on the repeats and drop the
    other sense.
    """
    with connect(localized_db) as conn:
        insert_records(
            conn,
            [
                TermRecord(
                    "core_term",
                    "repeat.json",
                    str(index),
                    f"Repeat_{index}",
                    "同名测试",
                    "Same Meaning",
                )
                for index in range(6)
            ]
            + [
                TermRecord(
                    "core_term", "repeat.json", "99", "Repeat_99", "同名测试", "Another Meaning"
                )
            ],
        )
        conn.commit()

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
    from tests._product_test_helpers import resolution_context_for
    from wuwaterm.application import review_pair

    source = "声骸与无音区"
    target = "Echo and Tacet Field"
    schema_3 = review_pair(
        TermService(localized_db), source, target, "en", review_version="review-v2"
    )

    legacy = tmp_path / "legacy-review.db"
    legacy.write_bytes(localized_db.read_bytes())
    with sqlite3.connect(legacy) as conn:
        # A real schema-2 database: no side table and no localized revision.
        conn.execute("DROP TABLE term_localizations")
        conn.execute(
            "DELETE FROM metadata WHERE key = ?", (LOCALIZED_TERMS_REVISION_KEY,)
        )
        conn.execute("UPDATE metadata SET value = '2' WHERE key = 'schema_version'")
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


def _candidate_db(
    tmp_path: Path, records: tuple[TermRecord, ...] = CANDIDATE_TERMS
) -> Path:
    db_path = tmp_path / "candidates.db"
    create_database(
        db_path,
        records,
        source_profile=SOURCE_PROFILES["arikatsu"],
        source_provenance=_provenance(),
    )
    return db_path


@pytest.mark.parametrize(
    ("source_lang", "query"),
    [("zh", "音波"), ("en", "sound"), ("ja", "音波"), ("ko", "음파")],
)
def test_candidates_order_exact_prefix_contains_in_every_language(
    tmp_path, source_lang, query
):
    service = TermService(_candidate_db(tmp_path))

    matches = service.lookup_localized_candidates(query, source_lang)

    assert [(item.match_kind, item.en) for item in matches] == [
        ("exact", "Sound"),
        ("prefix", "Sound Wave"),
        ("prefix", "Sound Waves"),
        ("contains", "The Sound Field"),
    ]
    # A meaning reached twice keeps its strongest tier: no duplicate survived.
    assert len({(item.zh, item.en, item.ja, item.ko, item.category) for item in matches}) == len(matches)


def test_candidate_prefix_treats_percent_and_underscore_literally(tmp_path):
    service = TermService(_candidate_db(tmp_path))

    assert [item.en for item in service.lookup_localized_candidates("100%", "zh")] == [
        "Percent Under"
    ]
    assert [item.en for item in service.lookup_localized_candidates("100%_", "zh")] == [
        "Percent Under"
    ]


def test_candidate_prefix_bound_handles_the_maximum_scalar(tmp_path):
    service = TermService(_candidate_db(tmp_path))

    # The query ends in U+10FFFF, so the range has no successor bound.
    assert [item.en for item in service.lookup_localized_candidates("\U0010FFFF", "ja")] == [
        "Max Plus"
    ]
    # Suffix scalars pop before incrementing: the bound of "a<max>" is "b".
    assert [item.en for item in service.lookup_localized_candidates("a\U0010FFFF", "ja")] == [
        "Max Suffix"
    ]


def test_candidate_prefix_bound_skips_the_surrogate_range(tmp_path):
    """A query ending in U+D7FF must not bind an unencodable surrogate bound."""
    service = TermService(_candidate_db(tmp_path))

    assert _prefix_upper_bound("\uD7FF") == "\uE000"
    assert _prefix_upper_bound("\uD7FF\U0010FFFF") == "\uE000"
    # Real lookup calls: these raised UnicodeEncodeError in sqlite3 before.
    assert [item.en for item in service.lookup_localized_candidates("\uD7FF", "ja")] == [
        "D7FF Tail"
    ]
    assert [item.en for item in service.lookup_localized_candidates("\uD7FF", "ko")] == [
        "D7FF Tail"
    ]
    assert service.lookup_localized_candidates("\uD7FF\U0010FFFF", "ja") == []


def test_candidate_tiers_dedupe_raw_rows_before_counting_the_limit(tmp_path):
    records = tuple(
        TermRecord(
            "core_term", "repeat.json", str(index), f"Repeat_{index}", "重复", "Repeat",
            localizations=(("ja", "重複語"), ("ko", "중복어")),
        )
        for index in range(6)
    ) + (
        TermRecord(
            "core_term", "repeat.json", "99", "Repeat_99", "重复语", "Repeat Tail",
            localizations=(("ja", "重複語尾"), ("ko", "중복어끝")),
        ),
    )
    service = TermService(_candidate_db(tmp_path, records))

    assert [(item.en, item.match_kind) for item in service.lookup_localized_candidates("重複", "ja", limit=2)] == [
        ("Repeat", "prefix"),
        ("Repeat Tail", "prefix"),
    ]
    assert [item.en for item in service.lookup_localized_candidates("重複", "ja", limit=1)] == [
        "Repeat"
    ]


def test_candidate_carries_null_for_a_language_the_source_lacks(tmp_path):
    db_path = _candidate_db(
        tmp_path,
        (
            TermRecord(
                "core_term", "fixture.json", "ja-only", "JaOnly", "仅日",
                "Japanese Only", localizations=(("ja", "音のみ"),),
            ),
        ),
    )

    match = TermService(db_path).lookup_localized_candidates("音", "ja")[0]

    assert (match.ja, match.ko) == ("音のみ", None)
    assert match.match_kind == "prefix"


def test_one_scalar_query_skips_the_contains_tier(tmp_path):
    db_path = _candidate_db(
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
    service = TermService(db_path)

    assert [item.en for item in service.lookup_localized_candidates("파", "ko")] == ["Prefix"]
    # Two scalars are enough for the contains tier to see the embedded surface.
    assert [item.en for item in service.lookup_localized_candidates("음파", "ko")] == ["Inside"]


def test_candidates_default_and_explicit_exact_keep_the_original_body(client):
    app, token = client

    default = get(
        app, "/v1/terms/localized", token=token, params={"q": "声骸", "source_lang": "zh"}
    )
    explicit = get(
        app,
        "/v1/terms/localized",
        token=token,
        params={"q": "声骸", "source_lang": "zh", "match": "exact"},
    )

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
    app, token = client

    exact = get(
        app,
        "/v1/terms/localized",
        token=token,
        params={"q": "音骸", "source_lang": "ja", "match": "candidates"},
    )
    prefixed = get(
        app,
        "/v1/terms/localized",
        token=token,
        params={"q": "音", "source_lang": "ja", "match": "candidates"},
    )

    assert exact.status_code == 200, exact.text
    body = exact.json()
    assert set(body) == {"query", "source_lang", "matches", "request_id"}
    assert set(body["matches"][0]) == {"zh", "en", "ja", "ko", "category", "match_kind"}
    assert body["matches"][0]["match_kind"] == "exact"
    assert prefixed.status_code == 200, prefixed.text
    kinds = [item["match_kind"] for item in prefixed.json()["matches"]]
    assert kinds and set(kinds) == {"prefix"}


def test_an_unknown_match_mode_is_rejected(client):
    app, token = client

    response = get(
        app,
        "/v1/terms/localized",
        token=token,
        params={"q": "声骸", "source_lang": "zh", "match": "fuzzy"},
    )

    # Every request-validation failure in this API is the same 400 envelope.
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_request"


def test_schema_2_dictionary_withdraws_candidates_too(tmp_path):
    db_path = _write_schema_2_db(tmp_path / "legacy.db")
    app, store = build_client_app(tmp_path, db_path)
    _device, token = issue_device(store, "reader", [SCOPE_META])

    caps = get(app, "/v1/capabilities", token=token)
    response = get(
        app,
        "/v1/terms/localized",
        token=token,
        params={"q": "声骸", "source_lang": "zh", "match": "candidates"},
    )

    assert "localized-terms-v1" not in caps.json()["capabilities"]
    assert "localized-terms-candidates-v1" not in caps.json()["capabilities"]
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "localized_terms_unavailable"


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
    _write_textmap(root, "zh-Hans", {key: pair[0] for key, pair in terms.items()})
    _write_textmap(root, "en", {key: pair[1] for key, pair in terms.items()})
    _write_textmap(
        root,
        "ja",
        {
            "Term850082_Title": "音骸",
            "Term850078_Title": "音のない区域",
            "Area_41001_Title": "スタートーチ学園",
        },
    )
    _write_textmap(
        root,
        "ko",
        {
            "Term850082_Title": "에코",
            "Term850078_Title": "무음 구역",
        },
    )
    if include_zh_hant:
        main_path = root / "Textmaps" / "zh-Hant" / "multi_text" / "MultiText.json"
        main_path.parent.mkdir(parents=True, exist_ok=True)
        main_path.write_text(
            json.dumps(
                [
                    {"Id": "Term850082_Title", "Content": "<color=#FFFFFF>聲骸</color>"},
                    {"Id": "Term850078_Title", "Content": "無音區"},
                    {"Id": "RoleInfo_1205_Name", "Content": "長離"},
                    {"Id": "Area_41001_Title", "Content": "星炬學院"},
                    {"Id": "Term900001_Title", "Content": "神威"},
                    {"Id": "Term900002_Title", "Content": "神威"},
                    {
                        "Id": "Term900003_Title",
                        "Content": "****",
                        "RedirectDbIndex": 1,
                    },
                    {"Id": "Term900005_Title", "Content": "芙露德莉斯"},
                    # Mask-only entry without redirect is ignored.
                    {"Id": "Term900004_Title", "Content": "***"},
                ],
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        redir_path = (
            root / "Textmaps" / "zh-Hant" / "multi_text_1sthalf" / "MultiText.json"
        )
        redir_path.parent.mkdir(parents=True, exist_ok=True)
        redir_path.write_text(
            json.dumps(
                [{"Id": "Term900003_Title", "Content": "熾霞"}],
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
    for spec in ARIKATSU_BIN_SPECS:
        config = root / "BinData" / spec.config_file
        config.parent.mkdir(parents=True, exist_ok=True)
        if spec.config_file == "role/roleinfo.json":
            config.write_text(
                json.dumps([{"Id": 1205, "Name": "RoleInfo_1205_Name"}]),
                encoding="utf-8",
            )
        else:
            config.write_text("[]\n", encoding="utf-8")

    profile = SOURCE_PROFILES["arikatsu"]
    db_path = tmp_path / "terms-zh-hant.db"
    create_database(
        db_path,
        iter_records(root, profile.name),
        source_profile=profile,
        source_provenance=_provenance(),
    )
    return db_path


def test_zh_hant_extraction_handles_redirects_masks_and_missing_dir(tmp_path):
    with_hant = _build_zh_hant_db(tmp_path / "with", include_zh_hant=True)
    without_hant = _build_zh_hant_db(tmp_path / "without", include_zh_hant=False)

    assert compute_terms_db_revision(with_hant) == compute_terms_db_revision(
        without_hant
    )
    rows = _localized_rows(with_hant)
    by_key: dict[str, dict[str, str]] = {}
    for text_key, lang, surface in rows:
        by_key.setdefault(text_key, {})[lang] = surface
    assert by_key["RoleInfo_1205_Name"]["zh-Hant"] == "長離"
    assert by_key["Term850082_Title"]["zh-Hant"] == "聲骸"
    assert by_key["Term900003_Title"]["zh-Hant"] == "熾霞"
    assert "zh-Hant" not in by_key.get("Term900004_Title", {})
    assert not any(lang == "zh-Hant" for _, lang, _ in _localized_rows(without_hant))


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
    from tests._product_test_helpers import resolution_context_for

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


def test_http_fetch_downloads_zh_hant_and_builds_terms_db(tmp_path):
    import hashlib

    import httpx

    from wuwaterm.constants import ARIKATSU_REQUIRED_SOURCE_FILES
    from wuwaterm.data_source import (
        HTTP_SOURCE_METADATA_FILENAME,
        fetch_pinned_source_http,
        inspect_data_source,
    )

    profile = SOURCE_PROFILES["arikatsu"]
    commit = profile.pinned_commit
    payloads: dict[str, bytes] = {
        rel: b"[]\n" for rel in ARIKATSU_REQUIRED_SOURCE_FILES if rel.endswith(".json")
    }
    payloads["README.md"] = (
        f"# WW_Data\n\n> Game Version: {profile.expected_game_version}</br>\n"
        f"> Resource Version: {profile.expected_resource_version}</br>\n"
        f"> Changelist: {profile.expected_changelist}\n"
    ).encode("utf-8")
    payloads["Textmaps/zh-Hans/multi_text/MultiText.json"] = json.dumps(
        [
            {"Id": "RoleInfo_1205_Name", "Content": "长离"},
            {"Id": "Term900003_Title", "Content": "炽霞"},
        ],
        ensure_ascii=False,
    ).encode("utf-8")
    payloads["Textmaps/en/multi_text/MultiText.json"] = json.dumps(
        [
            {"Id": "RoleInfo_1205_Name", "Content": "Changli"},
            {"Id": "Term900003_Title", "Content": "Chixia"},
        ],
        ensure_ascii=False,
    ).encode("utf-8")
    payloads["Textmaps/zh-Hant/multi_text/MultiText.json"] = json.dumps(
        [
            {"Id": "RoleInfo_1205_Name", "Content": "長離"},
            {"Id": "Term900003_Title", "Content": "****", "RedirectDbIndex": 1},
        ],
        ensure_ascii=False,
    ).encode("utf-8")
    payloads["Textmaps/zh-Hant/multi_text_1sthalf/MultiText.json"] = json.dumps(
        [{"Id": "Term900003_Title", "Content": "熾霞"}],
        ensure_ascii=False,
    ).encode("utf-8")
    payloads["BinData/role/roleinfo.json"] = json.dumps(
        [{"Id": 1205, "Name": "RoleInfo_1205_Name"}]
    ).encode("utf-8")

    def handler(request: httpx.Request) -> httpx.Response:
        marker = f"/{commit}/"
        rel = str(request.url).split(marker, 1)[1]
        if rel not in payloads:
            return httpx.Response(404)
        return httpx.Response(200, content=payloads[rel])

    dest = tmp_path / "http-source"
    provenance = fetch_pinned_source_http(
        dest,
        commit=commit,
        profile_name=profile.name,
        transport=httpx.MockTransport(handler),
    )
    metadata = json.loads((dest / HTTP_SOURCE_METADATA_FILENAME).read_text("utf-8"))
    for rel in (
        "Textmaps/zh-Hant/multi_text/MultiText.json",
        "Textmaps/zh-Hant/multi_text_1sthalf/MultiText.json",
    ):
        assert metadata["files"][rel] == hashlib.sha256(payloads[rel]).hexdigest()
    assert inspect_data_source(dest, profile.name) == provenance

    db_path = tmp_path / "terms-from-http.db"
    create_database(
        db_path,
        iter_records(dest, profile.name),
        source_profile=profile,
        source_provenance=provenance,
    )
    service = TermService(db_path)
    try:
        assert service.term_text("長離") == "Changli"
        assert service.term_text("熾霞") == "Chixia"
    finally:
        service.close()
