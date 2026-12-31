"""Contract tests for zero-LLM contextual inspection (`POST /v1/knowledge/inspect`)."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path

from tests.conftest import (
    build_settings,
    make_terms_db,
    post,
)
from tests.test_api import issue_device
from wuwaterm.application import (
    CAPABILITY_KNOWLEDGE_INSPECT,
    InspectDialogueInfo,
    InspectDictionaryMeta,
    InspectDossier,
    InspectDossierRelation,
    InspectExample,
    InspectOfficialMatch,
    InspectPhrase,
    InspectRelation,
    InspectSense,
    KnowledgeInspectResult,
    build_knowledge_runtime,
    build_term_service,
    inspect_knowledge,
    service_capabilities,
)
from wuwaterm.knowledge_db import initialize_knowledge_db
from wuwaterm.models import TermRecord
from wuwaterm_api.app import create_app
from wuwaterm_api.auth import SCOPE_META, SCOPE_TRANSLATE
from wuwaterm_api.schemas import (
    KNOWLEDGE_INSPECT_MAX_RESPONSE_BYTES,
    _build_bounded_knowledge_inspect_response,
)


def _seed_terms(tmp_path: Path, *, with_localized: bool = True) -> tuple[Path, str]:
    db_path = tmp_path / "terms.db"
    records = [
        TermRecord(
            category="resonator",
            source_file="RoleInfo.json",
            source_id="Role_1304",
            text_key="Role_1304_Name",
            zh="今汐",
            en="Jinhsi",
            localizations=(("ja", "今汐"), ("ko", "금희")) if with_localized else (),
        ),
        TermRecord(
            category="skill",
            source_file="Skill.json",
            source_id="Skill_1",
            text_key="Skill_1_Name",
            zh="流光",
            en="Flowing Light",
        ),
    ]
    revision = make_terms_db(db_path, records=records)
    if with_localized:
        with closing(sqlite3.connect(db_path)) as conn:
            conn.execute("UPDATE metadata SET value = '3' WHERE key = 'schema_version'")
            conn.commit()
    return db_path, revision


def test_inspect_keeps_localizations_on_the_preferred_sense(tmp_path: Path):
    path = tmp_path / "terms.db"
    make_terms_db(
        path,
        records=[
            TermRecord(
                category="core_term", source_file=table, source_id=key, text_key=key,
                zh=zh, en="Aero Erosion", localizations=(("ja", ja),),
            )
            for table, key, zh, ja in (
                ("BinData/role/roletag.json", "tag", "风蚀", "short"),
                ("core.json", "name", "风蚀效应", "full"),
            )
        ],
    )
    service = build_term_service(path)
    assert service.lookup_localized("Aero Erosion", "en")[0].zh == "风蚀"
    result = inspect_knowledge(
        service, build_knowledge_runtime(tmp_path / "missing.db"), "Aero Erosion", direction="zh"
    )
    assert result.official is not None
    assert (result.official.zh, result.official.ja) == ("风蚀效应", "full")


def _seed_full_knowledge(
    kb_path: Path, *, terms_db_revision: str, with_corpus: bool = True, empty_corpus: bool = False
) -> None:
    with closing(sqlite3.connect(kb_path)) as conn:
        initialize_knowledge_db(conn, include_parallel_corpus=with_corpus)
        conn.executemany(
            "INSERT INTO kb_metadata(key, value) VALUES (?, ?)",
            [
                ("kb_schema_version", "1"),
                ("terms_db_revision", terms_db_revision),
                ("source_profile", "test"),
                ("source_commit", "0" * 40),
                ("source_game_version", "2.0"),
                ("source_resource_version", "2.0.0"),
                ("source_changelist", "1"),
                ("parallel_corpus", "included" if with_corpus else "absent"),
            ],
        )
        conn.executemany(
            "INSERT INTO kb_entities("
            "entity_id, entity_type, source_file, source_id, zh, en, zh_norm, en_norm, trust_tier, context_gloss"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                ("role:1304", "resonator", "RoleInfo.json", "Role_1304", "今汐", "Jinhsi", "今汐", "jinhsi", "official_authoritative", ""),
                ("faction:jinzhou", "faction", "Faction.json", "Faction_1", "今州", "Jinzhou", "今州", "jinzhou", "official_authoritative", ""),
                ("role:unknown", "resonator", "RoleInfo.json", "Role_9999", "未录入角色", "Unlisted Resonator", "未录入角色", "unlisted resonator", "official_derived", ""),
            ],
        )
        conn.execute(
            "INSERT INTO kb_relations(src_entity_id, relation_type, dst_entity_id, source_file, evidence_key) "
            "VALUES (?, ?, ?, ?, ?)",
            ("role:1304", "belongs_to_faction", "faction:jinzhou", "RoleInfo.json", "Role_1304"),
        )
        conn.execute(
            "INSERT INTO kb_dossiers(card_id, entity_id, entity_type, field_role, "
            "name_zh, name_hant, name_en, pronoun, relations_json, summary, card_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "card:role:1304",
                "role:1304",
                "resonator",
                "resonator",
                "今汐",
                "今汐",
                "Jinhsi",
                "she",
                json.dumps([{"type": "belongs_to_faction", "target": "faction:jinzhou", "label_zh": "今州", "label_en": "Jinzhou"}]),
                "Magistrate of Jinzhou.",
                "{}",
            ),
        )
        conn.execute(
            "INSERT INTO kb_senses(surface_zh, en_norm, field_role, key_family, "
            "occurrence_count, is_multi_translation, is_multi_role, example_key) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("今汐", "jinhsi", "resonator", "role", 12, 0, 0, "Talk_1"),
        )
        conn.execute(
            "INSERT INTO kb_phrases(phrase_zh, phrase_en, support, dice, pmi) "
            "VALUES (?, ?, ?, ?, ?)",
            ("今汐令尹", "Magistrate Jinhsi", 5, 0.85, 4.2),
        )
        if with_corpus and not empty_corpus:
            conn.executemany(
                "INSERT INTO parallel_text(id, text_key, zh, en) VALUES (?, ?, ?, ?)",
                [
                    (1, "Speaker_10_Name", "今汐", "Jinhsi"),
                    (2, "Talk_0", "大家久等了。", "Sorry to keep everyone waiting."),
                    (3, "Talk_1", "今汐在此守护今州。", "Jinhsi guards Jinzhou here."),
                    (4, "Talk_2", "我们出发吧。", "Let us depart."),
                ],
            )
            conn.execute(
                "INSERT INTO parallel_fts(parallel_fts) VALUES ('rebuild')"
            )
            conn.execute(
                "INSERT INTO kb_contexts(entity_id, context_kind, source_file, text_key, zh_text, en_text) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                ("role:1304", "dialogue", "Flow.json", "Talk_1", "今汐在此守护今州。", "Jinhsi guards Jinzhou here."),
            )
            conn.execute(
                "INSERT INTO dialogue_occurrence("
                "text_id, state_key, action_pos, item_pos, option_pos, who_id, "
                "speaker_id, previous_id, following_id, prompt_id, jump_id"
                ") VALUES (3, 'Main_1', 0, 1, NULL, 10, 1, 2, 4, NULL, NULL)"
            )
        conn.commit()


def test_inspection_reserves_space_for_distinct_renderings(tmp_path: Path):
    path, revision = _seed_terms(tmp_path)
    kb = tmp_path / "knowledge.db"
    _seed_full_knowledge(kb, terms_db_revision=revision, with_corpus=False)
    with closing(sqlite3.connect(kb)) as conn:
        conn.executemany(
            "INSERT INTO kb_senses(surface_zh, en_norm, field_role, key_family, "
            "occurrence_count, is_multi_translation, is_multi_role) "
            "VALUES ('流光', ?, 'skill', ?, ?, 1, 0)",
            [("flowing light", str(n), n) for n in range(2, 7)] + [("glow", "other", 1)],
        )
        conn.commit()
    result = inspect_knowledge(build_term_service(path), build_knowledge_runtime(kb), "流光")
    assert [(s.en_norm, s.occurrence_count) for s in result.senses[:2]] == [
        ("flowing light", 6), ("glow", 1)
    ]
    assert [s.key_family for s in result.senses[2:]] == ["5", "4", "3"]


def test_shared_translation_does_not_attach_another_namesakes_profile(tmp_path: Path):
    path, kb = tmp_path / "terms.db", tmp_path / "knowledge.db"
    revision = make_terms_db(
        path,
        records=[
            TermRecord(
                "resonator", "Role.json", "1", "Role_1", "今汐", "Jinhsi", (("ko", "금희"),)
            ),
            TermRecord("speaker", "Cast.json", "5", "Cast_5", "今汐", "A namesake"),
            TermRecord("item", "Item.json", "2", "Item_2", "同名物品", "Jinhsi"),
            TermRecord("item", "Item.json", "3", "Item_3", "今州", "Jinzhou"),
            TermRecord("item", "Item.json", "4", "Item_4", "「今州」", "Jinzhou"),
        ],
    )
    _seed_full_knowledge(kb, terms_db_revision=revision, with_corpus=False)
    service, runtime = build_term_service(path), build_knowledge_runtime(kb)
    item = inspect_knowledge(service, runtime, "同名物品")
    assert item.official is not None and item.official.en == "Jinhsi"
    assert not item.dossiers and not item.relations
    assert inspect_knowledge(service, runtime, "「今州」").relations
    for query in ("今汐", "Jinhsi", "금희"):
        assert [card.zh for card in inspect_knowledge(service, runtime, query).dossiers] == ["今汐"]


def test_typeset_apostrophe_only_recovers_a_missing_inspection_candidate(tmp_path: Path):
    path, revision = _seed_terms(tmp_path, with_localized=False)
    kb = tmp_path / "knowledge.db"
    _seed_full_knowledge(kb, terms_db_revision=revision, with_corpus=False)
    with closing(sqlite3.connect(kb)) as conn:
        conn.executemany(
            "INSERT INTO kb_aliases(entity_id, alias_surface, alias_norm, lang, alias_kind, trust_tier) "
            "VALUES (?, ?, ?, 'en', 'te_anchor', 'official_authoritative')",
            [
                ("role:1304", "Jinhsi's", "jinhsi's"),
                ("role:1304", "Bailiff’s Notes", "bailiff’snotes"),
                ("faction:jinzhou", "Bailiff's Notes", "bailiff'snotes"),
            ],
        )
        conn.commit()
    service, runtime = build_term_service(path), build_knowledge_runtime(kb)
    result = inspect_knowledge(service, runtime, "Jinhsi’s", direction="zh")
    assert result.surface == "Jinhsi’s"
    assert result.official is None and result.provenance == "retrieval_candidate"
    assert [card.zh for card in result.dossiers] == ["今汐"]
    # The spelling with an exact KB match must never acquire a namesake's card.
    assert not inspect_knowledge(service, runtime, "Bailiff's Notes").dossiers
    assert not inspect_knowledge(service, runtime, "Jinhsis").dossiers


def test_knowledge_inspect_full_corpus_and_provenance_states(tmp_path: Path):
    db_path, revision = _seed_terms(tmp_path, with_localized=True)
    kb_path = tmp_path / "knowledge.db"
    _seed_full_knowledge(kb_path, terms_db_revision=revision, with_corpus=True)

    app = create_app(build_settings(tmp_path, db_path, knowledge_db_path=kb_path))
    _, meta_token = issue_device(app.state.device_store, "inspector", scopes=(SCOPE_META,))
    _, translate_token = issue_device(app.state.device_store, "translator", scopes=(SCOPE_TRANSLATE,))

    assert CAPABILITY_KNOWLEDGE_INSPECT in service_capabilities()

    # Requires meta scope.
    forbidden = post(app, "/v1/knowledge/inspect", {"surface": "今汐"}, token=translate_token)
    assert forbidden.status_code == 403

    # Exact official hit with 4-lang surface, dossier, senses, phrases, relations, dialogue example.
    hit = post(app, "/v1/knowledge/inspect", {"surface": "今汐", "direction": "en", "limit": 2}, token=meta_token)
    assert hit.status_code == 200, hit.text
    body = hit.json()
    assert body["provenance"] == "official_confirmed"
    assert body["knowledge_status"] == "available"
    assert body["examples_available"] is True
    assert body["official"]["zh"] == "今汐"
    assert body["official"]["en"] == "Jinhsi"
    assert body["official"]["ja"] == "今汐"
    assert body["official"]["ko"] == "금희"
    assert body["official"]["dictionary"]["revision"] == revision
    assert body["dossiers"] and body["dossiers"][0]["pronoun"] == "she"
    assert body["senses"] and body["senses"][0]["en_norm"] == "jinhsi"
    assert body["phrases"] and body["phrases"][0]["phrase_en"] == "Magistrate Jinhsi"
    assert body["relations"] and body["relations"][0]["related_zh"] == "今州"
    assert body["examples"]
    linked_example = next((ex for ex in body["examples"] if ex["text_key"] == "Talk_1"), None)
    assert linked_example is not None
    assert linked_example["dialogue"]["speaker_en"] == "Jinhsi"
    assert linked_example["dialogue"]["previous_en"] == "Sorry to keep everyone waiting."
    assert linked_example["dialogue"]["following_en"] == "Let us depart."
    assert body["truncated"] is False
    assert body["truncated_reason"] is None

    # KB-only entity -> retrieval_candidate.
    kb_only = post(app, "/v1/knowledge/inspect", {"surface": "未录入角色"}, token=meta_token)
    assert kb_only.status_code == 200
    assert kb_only.json()["official"] is None
    assert kb_only.json()["provenance"] == "retrieval_candidate"

    # Available KB with no hit anywhere -> unrecorded_model.
    miss = post(app, "/v1/knowledge/inspect", {"surface": "TotallyUnknownTerm"}, token=meta_token)
    assert miss.status_code == 200
    assert miss.json()["official"] is None
    assert miss.json()["knowledge_status"] == "available"
    assert miss.json()["provenance"] == "unrecorded_model"


def test_knowledge_inspect_graceful_unavailable_corpus_free_and_16k_bound(tmp_path: Path):
    db_path, revision = _seed_terms(tmp_path, with_localized=False)

    # 1. Missing knowledge.db -> 200 OK, knowledge_status="unavailable", never disguised as unrecorded_model.
    missing_kb = tmp_path / "missing-knowledge.db"
    service = build_term_service(db_path)
    missing_runtime = build_knowledge_runtime(missing_kb)

    miss = inspect_knowledge(service, missing_runtime, "UnknownSurface")
    assert miss.knowledge_status == "unavailable"
    assert miss.examples_available is False
    assert miss.examples == ()
    assert miss.provenance is None

    hit = inspect_knowledge(service, missing_runtime, "Jinhsi", direction="zh")
    assert hit.knowledge_status == "unavailable"
    assert hit.provenance == "official_confirmed"
    assert hit.official is not None and hit.official.ja is None and hit.official.ko is None

    # 2. Corpus-free KB (both without tables and with empty parallel_text) -> knowledge_status="corpus_free".
    no_corpus_kb = tmp_path / "no_corpus.db"
    _seed_full_knowledge(no_corpus_kb, terms_db_revision=revision, with_corpus=False)
    no_corpus_res = inspect_knowledge(service, build_knowledge_runtime(no_corpus_kb), "今汐")
    assert no_corpus_res.knowledge_status == "corpus_free"
    assert no_corpus_res.examples_available is False
    assert no_corpus_res.examples == ()
    assert no_corpus_res.dossiers

    empty_corpus_kb = tmp_path / "empty_corpus.db"
    _seed_full_knowledge(empty_corpus_kb, terms_db_revision=revision, with_corpus=True, empty_corpus=True)
    empty_corpus_res = inspect_knowledge(service, build_knowledge_runtime(empty_corpus_kb), "今汐")
    assert empty_corpus_res.knowledge_status == "corpus_free"
    assert empty_corpus_res.examples_available is False
    assert empty_corpus_res.examples == ()

    # 3. Hard 16 KiB wire ceiling with explicit truncation metadata.
    oversized = KnowledgeInspectResult(
        surface="今汐",
        provenance="official_confirmed",
        provenance_reason="Exact match in official terms dictionary.",
        knowledge_status="available",
        knowledge_revision="a" * 64,
        official=InspectOfficialMatch(
            zh="今汐",
            en="Jinhsi",
            ja="今汐",
            ko="금희",
            category="resonator",
            dictionary=InspectDictionaryMeta(
                revision=revision,
                schema_version="3",
                source_commit="deadbeef",
                source_game_version="2.0",
            ),
        ),
        dossiers=tuple(
            InspectDossier(
                card_id=f"c{i}",
                entity_id=f"e{i}",
                entity_type="resonator",
                field_role="resonator",
                zh="今汐",
                zh_hant="今汐",
                en="Jinhsi",
                pronoun="she",
                summary="X" * 240,
            )
            for i in range(20)
        ),
        senses=tuple(
            InspectSense("今汐", f"jinhsi-{i}", "resonator", "role", i, False, False)
            for i in range(20)
        ),
        phrases=tuple(
            InspectPhrase(f"今汐短语{i}", f"Jinhsi Phrase {i}", i, 0.5, 1.0)
            for i in range(20)
        ),
        relations=tuple(
            InspectRelation("rel", "outgoing", f"dst:{i}", "今州", "Jinzhou", "Role.json")
            for i in range(40)
        ),
        examples=tuple(
            InspectExample(f"k{i}", "例" * 200, "E" * 360, "fts")
            for i in range(30)
        ),
        examples_available=True,
    )
    bounded = _build_bounded_knowledge_inspect_response("req-1", oversized)
    wire = json.dumps(
        bounded.model_dump(mode="json"),
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
    ).encode("utf-8")
    assert len(wire) <= KNOWLEDGE_INSPECT_MAX_RESPONSE_BYTES
    assert bounded.truncated is True
    assert bounded.truncated_reason == "byte_limit"


def test_knowledge_inspect_projection_excludes_undeclared_fields():
    revision = "b" * 64
    dict_meta = InspectDictionaryMeta(
        revision=revision,
        schema_version="3",
        source_commit="deadbeef",
        source_game_version="2.0",
    )
    official = InspectOfficialMatch(
        zh="今汐",
        en="Jinhsi",
        ja="今汐",
        ko="금희",
        category="resonator",
        dictionary=dict_meta,
    )
    dossier_rel = InspectDossierRelation("belongs_to_faction", "faction:jinzhou", "今州", "Jinzhou")
    dossier = InspectDossier(
        card_id="card:1",
        entity_id="role:1304",
        entity_type="resonator",
        field_role="resonator",
        zh="今汐",
        zh_hant="今汐",
        en="Jinhsi",
        pronoun="she",
        summary="Magistrate of Jinzhou.",
        relations=(dossier_rel,),
    )
    sense = InspectSense("今汐", "jinhsi", "resonator", "role", 12, False, False)
    phrase = InspectPhrase("今汐令尹", "Magistrate Jinhsi", 5, 0.85, 4.2)
    relation = InspectRelation("belongs_to_faction", "outgoing", "faction:jinzhou", "今州", "Jinzhou", "RoleInfo.json")
    dialogue = InspectDialogueInfo(
        state_key="Main_1",
        speaker_zh="今汐",
        speaker_en="Jinhsi",
    )
    example = InspectExample("Talk_1", "今汐在此守护今州。", "Jinhsi guards Jinzhou here.", "linked", dialogue=dialogue)
    result = KnowledgeInspectResult(
        surface="今汐",
        provenance="official_confirmed",
        provenance_reason="Exact match in official terms dictionary.",
        knowledge_status="available",
        knowledge_revision="a" * 64,
        official=official,
        dossiers=(dossier,),
        senses=(sense,),
        phrases=(phrase,),
        relations=(relation,),
        examples=(example,),
        examples_available=True,
    )

    sentinel = "INTERNAL_ONLY_SENTINEL"
    for obj in (
        result,
        official,
        dict_meta,
        dossier,
        dossier_rel,
        sense,
        phrase,
        relation,
        example,
        dialogue,
    ):
        object.__setattr__(obj, "internal_secret", sentinel)

    bounded = _build_bounded_knowledge_inspect_response("req-whitelist", result)
    serialized = json.dumps(bounded.model_dump(mode="json"), ensure_ascii=False)
    assert "internal_secret" not in serialized
    assert sentinel not in serialized


def test_english_phrase_queries_use_index_and_skip_legacy_tables(tmp_path: Path, monkeypatch):
    from wuwaterm import knowledge_inspect

    path, revision = _seed_terms(tmp_path)
    kb = tmp_path / "knowledge.db"
    _seed_full_knowledge(kb, terms_db_revision=revision, with_corpus=False)
    service = build_term_service(path)
    statements: list[str] = []
    connect = knowledge_inspect.connect_knowledge_db_read_only

    def traced(path):
        conn = connect(path)
        conn.set_trace_callback(statements.append)
        return conn

    monkeypatch.setattr(knowledge_inspect, "connect_knowledge_db_read_only", traced)
    runtime = build_knowledge_runtime(kb)
    for surface in ("MAGIsTRATE Jinhsi", "mAGIST"):
        result = inspect_knowledge(service, runtime, surface)
        assert [p.phrase_zh for p in result.phrases] == ["今汐令尹"]
    queries = [sql for sql in statements if "FROM kb_phrases" in sql]
    assert any(" = " in sql for sql in queries)
    assert any(" >= " in sql for sql in queries)
    with closing(sqlite3.connect(kb)) as conn:
        for sql in queries:
            plan = conn.execute("EXPLAIN QUERY PLAN " + sql).fetchone()[3]
            assert "SEARCH" in plan and "idx_kb_phrases_en" in plan
        conn.execute("DROP INDEX idx_kb_phrases_en")
    statements.clear()
    legacy = build_knowledge_runtime(kb)
    assert not inspect_knowledge(service, legacy, "Magistrate").phrases
    assert not any("FROM kb_phrases" in sql for sql in statements)
    assert inspect_knowledge(service, legacy, "今汐").phrases[0].phrase_en == "Magistrate Jinhsi"
