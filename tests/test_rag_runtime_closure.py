"""Runtime closure tests for P0-2: companion knowledge.db wiring,
protected-text soft RAG retrieval, /v1/knowledge/query, dynamic capability
negotiation, and zero-cost Core in-place upgrade replacement.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import sqlite3
from contextlib import closing
from pathlib import Path

import httpx
import pytest

from tests.test_api import (
    _META_EXACT_11_KEYS,
    _TRANSLATION_EXACT_5_KEYS,
    bearer,
    build_settings,
    call,
    disable_llm,
    issue_device,
    run,
)
from wuwaterm.application import (
    CAPABILITY_KNOWLEDGE_RETRIEVAL,
    ERROR_INVALID_REQUEST,
    ERROR_KNOWLEDGE_UNAVAILABLE,
    KIND_ERROR,
    KIND_LLM,
    ProtectedStructure,
    ProtectedTranslationJob,
    TranslationJob,
    build_translator,
    query_domain_knowledge,
    service_capabilities,
    translate_protected_request_async,
    translate_request_async,
)
from wuwaterm.data_source import SourceProvenance
from wuwaterm.db import connect, initialize, insert_records
from wuwaterm.knowledge_builder import (
    AliasSpec,
    ContextSpec,
    EntitySpec,
    RelationSpec,
    create_knowledge_database,
)
from wuwaterm.knowledge_db import compute_terms_db_revision
from wuwaterm.lookup import TermService
from wuwaterm.models import TermRecord
from wuwaterm.protected_text import ProtectedText
from wuwaterm.sentence import SentenceTranslator
from wuwaterm.translation_plan import DOMAIN_KNOWLEDGE_HEADER
from wuwaterm_api.app import create_app
from wuwaterm_api.auth import SCOPE_META, SCOPE_TRANSLATE, DeviceStore
from wuwaterm_api.settings import ApiSettings


def _test_provenance(commit: str = "commit-v1", game_version: str = "2.4") -> SourceProvenance:
    return SourceProvenance(
        profile="arikatsu",
        repo_url="https://example.invalid/wutheringdata",
        commit=commit,
        game_version=game_version,
        resource_version=f"{game_version}.0",
        changelist="100001",
    )


def _create_terms_db(
    db_path: Path,
    *,
    extra_records: tuple[TermRecord, ...] = (),
    commit: str = "commit-v1",
    game_version: str = "2.4",
) -> str:
    records = [
        TermRecord("resonator", "fixture", "101", "Role_101", "今汐", "Jinhsi"),
        TermRecord("echo", "fixture", "102", "Echo_102", "声骸", "Echo"),
        TermRecord("location", "fixture", "103", "Area_103", "黑海岸", "Black Shores"),
        *extra_records,
    ]
    with closing(connect(db_path)) as conn:
        initialize(conn)
        conn.executemany(
            "INSERT INTO metadata(key, value) VALUES (?, ?)",
            (
                ("schema_version", "2"),
                ("source_profile", "arikatsu"),
                ("source_commit", commit),
                ("source_game_version", game_version),
                ("source_resource_version", f"{game_version}.0"),
                ("source_changelist", "100001"),
            ),
        )
        insert_records(conn, records)
        conn.commit()
    return compute_terms_db_revision(db_path)


def _create_knowledge_db(
    kb_path: Path,
    *,
    terms_db_revision: str,
    commit: str = "commit-v1",
    game_version: str = "2.4",
    extra_entities: tuple[EntitySpec, ...] = (),
) -> None:
    entities = [
        EntitySpec(
            "element:glacio",
            "element",
            "BinData/element.json",
            "1",
            "冷凝",
            "Glacio",
            "official_authoritative",
            "Ice-aligned Resonator damage attribute.",
        ),
        EntitySpec(
            "faction:midnight_rangers",
            "faction",
            "BinData/faction.json",
            "2",
            "夜归",
            "Midnight Rangers",
            "official_authoritative",
            "Huanglong military defense corps.",
        ),
        EntitySpec(
            "resonator:camellya",
            "resonator",
            "BinData/role/camellya.json",
            "1603",
            "椿",
            "Camellya",
            "official_authoritative",
            "Black Shores Bloom Bearer resonator.",
        ),
        EntitySpec(
            "resonator:encore",
            "resonator",
            "BinData/role/encore.json",
            "1203",
            "安可",
            "Encore",
            "official_authoritative",
            "Black Shores Fusion resonator.",
        ),
        EntitySpec(
            "mechanic:echo_system",
            "mechanic",
            "BinData/echo.json",
            "3001",
            "声骸系统",
            "Echo",
            "official_derived",
            "Equipable Tacet Discord echo system.",
        ),
        EntitySpec(
            "location:black_shores",
            "location",
            "BinData/area.json",
            "103",
            "黑海岸",
            "Black Shores",
            "official_authoritative",
            "Secretive island organization.",
        ),
        *extra_entities,
    ]
    aliases = [
        AliasSpec("faction:midnight_rangers", "夜归军", "zh", "short_alias", "official_derived"),
        AliasSpec("resonator:camellya", "椿", "zh", "canonical", "official_authoritative"),
        AliasSpec("resonator:encore", "Encore", "en", "canonical", "official_authoritative"),
        AliasSpec("mechanic:echo_system", "Echo", "en", "canonical", "official_derived"),
    ]
    relations = [
        RelationSpec(
            "resonator:camellya",
            "belongs_to",
            "location:black_shores",
            "BinData/role/camellya.json",
            "Role_1603_Faction",
        ),
    ]
    create_knowledge_database(
        kb_path,
        entities=entities,
        aliases=aliases,
        contexts=[],
        relations=relations,
        terms_db_revision=terms_db_revision,
        source_provenance=_test_provenance(commit=commit, game_version=game_version),
    )


def _enable_llm(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WUWATERM_OPENAI_BASE_URL", "http://127.0.0.1:4000/v1")
    monkeypatch.setenv("WUWATERM_OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("WUWATERM_OPENAI_MODEL", "test-model")


def _mock_llm_app(
    tmp_path: Path,
    terms_db: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    knowledge_db: Path | None = None,
    captured_payloads: list[dict] | None = None,
    response_fn=None,
):
    _enable_llm(monkeypatch)
    seen = captured_payloads if captured_payloads is not None else []

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        seen.append(payload)
        user_msg = payload["messages"][1]["content"]
        content = response_fn(payload) if response_fn is not None else user_msg
        return httpx.Response(
            200, json={"choices": [{"message": {"content": content}}]}
        )

    settings = build_settings(
        tmp_path,
        terms_db,
        knowledge_db_path=knowledge_db,
        max_body_bytes=64 * 1024,
    )
    store = DeviceStore(settings.device_db_path)
    store.initialize()
    translator = SentenceTranslator(
        terms_db,
        en_zh_protocol=True,
        llm_transport=httpx.MockTransport(handler),
        knowledge_db_path=knowledge_db,
    )
    app = create_app(settings, device_store=store, translator=translator)
    return app, store, seen


def test_settings_knowledge_db_path_env_parsing(monkeypatch, tmp_path):
    monkeypatch.delenv("WUWATERM_API_KNOWLEDGE_DB_PATH", raising=False)
    assert ApiSettings.from_env().knowledge_db_path is None

    monkeypatch.setenv("WUWATERM_API_KNOWLEDGE_DB_PATH", "   ")
    assert ApiSettings.from_env().knowledge_db_path is None

    target = tmp_path / "data" / "knowledge.db"
    monkeypatch.setenv("WUWATERM_API_KNOWLEDGE_DB_PATH", f"  {target}  ")
    assert ApiSettings.from_env().knowledge_db_path == target


@pytest.mark.parametrize("failure_kind", ["missing", "corrupt", "mismatch"])
def test_api_startup_degrades_safely_without_leaking_paths(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    failure_kind: str,
):
    disable_llm(monkeypatch)
    secret_dir = tmp_path / "private_operator_vault_9912"
    secret_dir.mkdir()
    terms_db = secret_dir / "terms.db"
    _create_terms_db(terms_db)
    kb_path = secret_dir / "knowledge.db"

    if failure_kind == "corrupt":
        kb_path.write_bytes(b"not-a-valid-sqlite-database")
    elif failure_kind == "mismatch":
        _create_knowledge_db(kb_path, terms_db_revision="0" * 64)

    settings = build_settings(tmp_path, terms_db, knowledge_db_path=kb_path)
    store = DeviceStore(settings.device_db_path)
    store.initialize()
    _, meta_token = issue_device(store, "meta reader", [SCOPE_META])

    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="wuwaterm_api"):
        app = create_app(settings, device_store=store)

    assert any(
        "degrading to dictionary-only mode" in rec.message for rec in caplog.records
    )
    assert all("private_operator_vault_9912" not in rec.message for rec in caplog.records)
    assert all(str(kb_path) not in rec.message for rec in caplog.records)

    # API stays healthy and ready, capability is omitted, and /v1/knowledge/query fails closed.
    ready = run(call(app, "GET", "/readyz"))
    assert ready.status_code == 200

    caps = run(call(app, "GET", "/v1/capabilities", headers=bearer(meta_token)))
    assert caps.status_code == 200
    assert CAPABILITY_KNOWLEDGE_RETRIEVAL not in caps.json()["capabilities"]

    query_resp = run(
        call(
            app,
            "POST",
            "/v1/knowledge/query",
            json={"query": "夜归冷凝"},
            headers=bearer(meta_token),
        )
    )
    assert query_resp.status_code == 503
    body = query_resp.json()
    assert body["error"]["code"] == ERROR_KNOWLEDGE_UNAVAILABLE
    assert "private_operator_vault_9912" not in query_resp.text
    assert str(kb_path) not in query_resp.text


def test_capabilities_meta_and_knowledge_query_dynamic_lifecycle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    disable_llm(monkeypatch)
    terms_db = tmp_path / "terms.db"
    kb_path = tmp_path / "knowledge.db"
    rev1 = _create_terms_db(terms_db, commit="commit-v1", game_version="2.4")
    _create_knowledge_db(kb_path, terms_db_revision=rev1, commit="commit-v1", game_version="2.4")

    settings = build_settings(tmp_path, terms_db, knowledge_db_path=kb_path)
    store = DeviceStore(settings.device_db_path)
    store.initialize()
    _, meta_token = issue_device(store, "meta reader", [SCOPE_META])
    _, translate_only_token = issue_device(store, "translator", [SCOPE_TRANSLATE])

    app = create_app(settings, device_store=store)

    # Zero-argument service_capabilities stays backward compatible (no KB advertised).
    assert CAPABILITY_KNOWLEDGE_RETRIEVAL not in service_capabilities()
    assert CAPABILITY_KNOWLEDGE_RETRIEVAL in service_capabilities(
        knowledge_retrieval_available=True
    )

    # Default /v1/meta keeps exact 11 keys even when knowledge.db is mounted.
    default_meta = run(call(app, "GET", "/v1/meta", headers=bearer(meta_token)))
    assert default_meta.status_code == 200
    assert set(default_meta.json()) == _META_EXACT_11_KEYS

    # /v1/capabilities and opt-in /v1/meta both advertise knowledge-retrieval-v1.
    caps_resp = run(call(app, "GET", "/v1/capabilities", headers=bearer(meta_token)))
    assert caps_resp.status_code == 200
    caps_list = caps_resp.json()["capabilities"]
    assert CAPABILITY_KNOWLEDGE_RETRIEVAL in caps_list
    assert len(caps_list) <= 32
    assert all(re.fullmatch(r"^[a-z0-9][a-z0-9.-]{0,63}$", item) for item in caps_list)

    optin_meta = run(
        call(
            app,
            "GET",
            "/v1/meta",
            headers={**bearer(meta_token), "X-WuwaTerm-Meta-Features": "capabilities-v1"},
        )
    )
    assert optin_meta.status_code == 200
    assert optin_meta.json()["capabilities"] == caps_list

    # Scope enforcement: translate-only token is rejected with 403.
    forbidden = run(
        call(
            app,
            "POST",
            "/v1/knowledge/query",
            json={"query": "夜归"},
            headers=bearer(translate_only_token),
        )
    )
    assert forbidden.status_code == 403
    assert forbidden.json()["error"]["code"] == "forbidden"

    # Successful lexical knowledge query + category filter + strict lock_eligible=False.
    ok_resp = run(
        call(
            app,
            "POST",
            "/v1/knowledge/query",
            json={"query": "夜归冷凝", "top_k": 5, "mode": "lexical"},
            headers=bearer(meta_token),
        )
    )
    assert ok_resp.status_code == 200, ok_resp.text
    ok_body = ok_resp.json()
    assert set(ok_body) == {
        "request_id",
        "knowledge_revision",
        "mode_used",
        "source_provenance",
        "hits",
        "abstained",
        "decision_reason",
    }
    assert ok_body["abstained"] is False
    assert ok_body["decision_reason"] == "matched"
    assert re.fullmatch(r"^[0-9a-f]{64}$", ok_body["knowledge_revision"])
    assert ok_body["mode_used"] == "lexical"
    assert ok_body["source_provenance"] == {
        "source_profile": "arikatsu",
        "source_commit": "commit-v1",
        "source_game_version": "2.4",
        "source_resource_version": "2.4.0",
        "source_changelist": "100001",
        "terms_db_revision": rev1,
    }
    assert len(ok_body["hits"]) >= 2
    assert {hit["en"] for hit in ok_body["hits"]} >= {"Glacio", "Midnight Rangers"}
    for hit in ok_body["hits"]:
        assert set(hit) == {
            "entity_id",
            "source_surface",
            "zh",
            "en",
            "entity_type",
            "trust_tier",
            "retrieval_channel",
            "score",
            "context_gloss",
            "source_file",
            "source_id",
            "match_reason",
            "contexts",
            "relations",
            "lock_eligible",
        }
        assert hit["lock_eligible"] is False

    filtered_resp = run(
        call(
            app,
            "POST",
            "/v1/knowledge/query",
            json={"query": "夜归冷凝", "top_k": 5, "categories": ["element"]},
            headers=bearer(meta_token),
        )
    )
    assert filtered_resp.status_code == 200
    filtered_hits = filtered_resp.json()["hits"]
    assert len(filtered_hits) == 1
    assert filtered_hits[0]["entity_type"] == "element"
    assert filtered_hits[0]["en"] == "Glacio"

    # Hybrid mode fails closed with 400 invalid_request while hybrid-rag-v1 is absent.
    hybrid_resp = run(
        call(
            app,
            "POST",
            "/v1/knowledge/query",
            json={"query": "夜归", "mode": "hybrid"},
            headers=bearer(meta_token),
        )
    )
    assert hybrid_resp.status_code == 400
    assert hybrid_resp.json()["error"]["code"] == ERROR_INVALID_REQUEST

    # Simulate terms.db updating to rev2 while knowledge.db still points to rev1:
    # capability must be withdrawn automatically and query must fail closed with 503.
    rev2_tmp = tmp_path / "terms.v2.db"
    rev2 = _create_terms_db(
        rev2_tmp,
        extra_records=(TermRecord("weapon", "fixture", "201", "Wpn_201", "岁华", "Ages of Harvest"),),
        commit="commit-v2",
        game_version="2.5",
    )
    assert rev2 != rev1
    os.replace(rev2_tmp, terms_db)

    caps_drift = run(call(app, "GET", "/v1/capabilities", headers=bearer(meta_token)))
    assert caps_drift.status_code == 200
    assert CAPABILITY_KNOWLEDGE_RETRIEVAL not in caps_drift.json()["capabilities"]

    meta_drift = run(
        call(
            app,
            "GET",
            "/v1/meta",
            headers={**bearer(meta_token), "X-WuwaTerm-Meta-Features": "capabilities-v1"},
        )
    )
    assert CAPABILITY_KNOWLEDGE_RETRIEVAL not in meta_drift.json()["capabilities"]

    query_drift = run(
        call(
            app,
            "POST",
            "/v1/knowledge/query",
            json={"query": "夜归"},
            headers=bearer(meta_token),
        )
    )
    assert query_drift.status_code == 503
    assert query_drift.json()["error"]["code"] == ERROR_KNOWLEDGE_UNAVAILABLE

    # Updating knowledge.db to match rev2 restores knowledge-retrieval-v1 automatically.
    _create_knowledge_db(
        kb_path,
        terms_db_revision=rev2,
        commit="commit-v2",
        game_version="2.5",
        extra_entities=(
            EntitySpec(
                "location:rinascita",
                "location",
                "BinData/area.json",
                "204",
                "黎那汐塔",
                "Rinascita",
                "official_authoritative",
                "Island nation of Resonators.",
            ),
        ),
    )
    caps_restored = run(call(app, "GET", "/v1/capabilities", headers=bearer(meta_token)))
    assert CAPABILITY_KNOWLEDGE_RETRIEVAL in caps_restored.json()["capabilities"]

    query_restored = run(
        call(
            app,
            "POST",
            "/v1/knowledge/query",
            json={"query": "黎那汐塔"},
            headers=bearer(meta_token),
        )
    )
    assert query_restored.status_code == 200
    restored_body = query_restored.json()
    assert restored_body["knowledge_revision"] != ok_body["knowledge_revision"]
    assert any(hit["en"] == "Rinascita" for hit in restored_body["hits"])

    # Direct application-layer read-only query helper works with Path as well.
    direct = query_domain_knowledge(TermService(terms_db), kb_path, "黎那汐塔", top_k=3)
    assert direct.mode_used == "lexical"
    assert any(hit.en == "Rinascita" and hit.lock_eligible is False for hit in direct.hits)


def test_protected_async_rag_injection_isolation_and_ordinary_word_guards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    terms_db = tmp_path / "terms.db"
    kb_path = tmp_path / "knowledge.db"
    rev = _create_terms_db(terms_db)
    _create_knowledge_db(kb_path, terms_db_revision=rev)

    # 1. Baseline without knowledge_db_path: prompt and OperationIdentity are byte-for-byte identical.
    base_captured: list[dict] = []
    app_no_kb, store_no_kb, _ = _mock_llm_app(
        tmp_path / "no_kb",
        terms_db,
        monkeypatch,
        knowledge_db=None,
        captured_payloads=base_captured,
    )
    _, token_no_kb = issue_device(store_no_kb, "tg-no-kb")

    resp_no_kb = run(
        call(
            app_no_kb,
            "POST",
            "/v1/translations",
            json={
                "to": "en",
                "protected": {
                    "visible_segments": ["", "夜归", "释放了", "冷凝", "技能。"],
                    "structures": [
                        {"visible_context": ""},
                        {"visible_context": ""},
                        {"visible_context": ""},
                        {"visible_context": ""},
                    ],
                },
            },
            headers=bearer(token_no_kb),
        )
    )
    assert resp_no_kb.status_code == 200, resp_no_kb.text
    assert len(base_captured) == 1
    assert DOMAIN_KNOWLEDGE_HEADER not in base_captured[0]["messages"][0]["content"]

    # Verify plan_translation OperationIdentity is byte-identical when knowledge_db_path=None.
    tr_a = SentenceTranslator(terms_db)
    tr_b = SentenceTranslator(terms_db, knowledge_db_path=None)
    policy_a = tr_a.request_policy(to_chinese=False)
    policy_b = tr_b.request_policy(to_chinese=False)
    _, plan_a = tr_a.plan_translation("夜归释放了冷凝技能。", to_chinese=False)
    _, plan_b = tr_b.plan_translation("夜归释放了冷凝技能。", to_chinese=False)
    assert plan_a is not None and plan_b is not None
    assert tr_a.build_request_spec(plan_a, policy=policy_a).operation_identity(
        policy_a
    ) == tr_b.build_request_spec(plan_b, policy=policy_b).operation_identity(policy_b)

    # 2. Mounted knowledge.db: protected HTML path injects soft KB from visible text only,
    # preserves all structural placeholders, and never exposes raw markup to retrieval.
    kb_captured: list[dict] = []
    app_kb, store_kb, _ = _mock_llm_app(
        tmp_path / "with_kb",
        terms_db,
        monkeypatch,
        knowledge_db=kb_path,
        captured_payloads=kb_captured,
    )
    _, token_kb = issue_device(store_kb, "tg-kb")

    prot_resp = run(
        call(
            app_kb,
            "POST",
            "/v1/translations",
            json={
                "to": "en",
                "protected_text": {
                    "visible_segments": ["", "夜归", "释放了", "冷凝", "技能。"],
                    "structures": [
                        {"original": "<b data-tag='椿'>", "visible_context": ""},
                        {"original": "</b>", "visible_context": ""},
                        {"original": "<i>", "visible_context": ""},
                        {"original": "</i>", "visible_context": ""},
                    ],
                },
            },
            headers=bearer(token_kb),
        )
    )
    assert prot_resp.status_code == 200, prot_resp.text
    prot_body = prot_resp.json()
    assert prot_body["protected_used"] is True
    assert prot_body["visible_segments"] == ["", "夜归", "释放了", "冷凝", "技能。"]
    sys_prompt = kb_captured[-1]["messages"][0]["content"]
    user_prompt = kb_captured[-1]["messages"][1]["content"]
    assert DOMAIN_KNOWLEDGE_HEADER in sys_prompt
    assert "Midnight Rangers" in sys_prompt
    assert "Glacio" in sys_prompt
    # Raw HTML tag text containing '椿' must NEVER reach retrieval or prompt.
    assert "Camellya" not in sys_prompt
    assert "data-tag" not in sys_prompt
    assert "data-tag" not in user_prompt
    # Soft KB never creates term placeholders in Locked terms.
    locked_section = sys_prompt.split("Locked terms:\n", 1)[1].split("\n", 1)[0]
    assert "Glacio" not in locked_section
    assert "Midnight Rangers" not in locked_section

    # 3. Ordinary-word guards inside protected HTML path: 香椿 / encore / echo -> ZERO injection.
    for body_case in (
        {
            "to": "en",
            "protected": {
                "visible_segments": ["今天吃了", "椿", "炒鸡蛋。"],
                "structures": [{"visible_context": "香"}, {"visible_context": ""}],
            },
        },
        {
            "to": "en",
            "protected": {
                "visible_segments": ["今天吃了香", "椿", "炒鸡蛋。"],
                "structures": [{"visible_context": ""}, {"visible_context": ""}],
            },
        },
        {
            "to": "zh",
            "protected": {
                "visible_segments": ["The audience cheered for an ", "encore", " tonight."],
                "structures": [{"visible_context": ""}, {"visible_context": ""}],
            },
        },
        {
            "to": "zh",
            "protected": {
                "visible_segments": ["We heard a faint ", "echo", " in the cave."],
                "structures": [{"visible_context": ""}, {"visible_context": ""}],
            },
        },
    ):
        before_count = len(kb_captured)
        resp = run(
            call(app_kb, "POST", "/v1/translations", json=body_case, headers=bearer(token_kb))
        )
        assert resp.status_code == 200, (body_case, resp.text)
        assert len(kb_captured) == before_count + 1
        prompt = kb_captured[-1]["messages"][0]["content"]
        assert DOMAIN_KNOWLEDGE_HEADER not in prompt, (body_case, prompt)
        assert "Camellya" not in prompt
        assert "安可" not in prompt

    # 4. retrieval_mode="off" disables KB retrieval even when KB is mounted;
    # retrieval_mode="lexical" works when mounted and fails closed when unmounted;
    # retrieval_mode="hybrid" always fails closed with 400 invalid_request.
    off_resp = run(
        call(
            app_kb,
            "POST",
            "/v1/translations",
            json={
                "to": "en",
                "context": {"retrieval_mode": "off"},
                "protected": {
                    "visible_segments": ["", "夜归", "释放了冷凝。"],
                    "structures": [{"visible_context": ""}, {"visible_context": ""}],
                },
            },
            headers=bearer(token_kb),
        )
    )
    assert off_resp.status_code == 200, off_resp.text
    assert DOMAIN_KNOWLEDGE_HEADER not in kb_captured[-1]["messages"][0]["content"]

    lex_resp = run(
        call(
            app_kb,
            "POST",
            "/v1/translations",
            json={"text": "夜归释放了冷凝技能。", "context": {"retrieval_mode": "lexical"}},
            headers=bearer(token_kb),
        )
    )
    assert lex_resp.status_code == 200, lex_resp.text
    assert set(lex_resp.json()) == _TRANSLATION_EXACT_5_KEYS
    assert DOMAIN_KNOWLEDGE_HEADER in kb_captured[-1]["messages"][0]["content"]

    hybrid_rejected = run(
        call(
            app_kb,
            "POST",
            "/v1/translations",
            json={"text": "夜归释放了冷凝技能。", "context": {"retrieval_mode": "hybrid"}},
            headers=bearer(token_kb),
        )
    )
    assert hybrid_rejected.status_code == 400
    assert hybrid_rejected.json()["error"]["code"] == ERROR_INVALID_REQUEST

    # Application-layer retrieval_mode checks for both plain and protected functions.
    service = TermService(terms_db)
    app_captured: list[dict] = []

    def app_handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        app_captured.append(payload)
        return httpx.Response(
            200, json={"choices": [{"message": {"content": payload["messages"][1]["content"]}}]}
        )

    tr_no_kb_app = SentenceTranslator(terms_db, llm_transport=httpx.MockTransport(app_handler))
    tr_kb_app = build_translator(terms_db, knowledge_db_path=kb_path)
    tr_kb_app._llm_transport = httpx.MockTransport(app_handler)
    try:
        err_plain = asyncio.run(
            translate_request_async(
                service,
                tr_no_kb_app,
                TranslationJob(text="夜归释放了冷凝技能。"),
                retrieval_mode="lexical",
            )
        )
        assert err_plain.kind == KIND_ERROR
        assert err_plain.error_code == ERROR_INVALID_REQUEST

        err_prot = asyncio.run(
            translate_protected_request_async(
                service,
                tr_no_kb_app,
                ProtectedTranslationJob(
                    visible_segments=("", "夜归", "。"),
                    structures=(ProtectedStructure(""), ProtectedStructure("")),
                ),
                retrieval_mode="lexical",
            )
        )
        assert err_prot.kind == KIND_ERROR
        assert err_prot.error_code == ERROR_INVALID_REQUEST

        ok_prot_off = asyncio.run(
            translate_protected_request_async(
                service,
                tr_kb_app,
                ProtectedTranslationJob(
                    visible_segments=("", "夜归", "释放了冷凝。"),
                    structures=(ProtectedStructure(""), ProtectedStructure("")),
                ),
                retrieval_mode="off",
            )
        )
        assert ok_prot_off.kind == KIND_LLM
        assert DOMAIN_KNOWLEDGE_HEADER not in app_captured[-1]["messages"][0]["content"]

        # Direct translate_protected_async byte-equality check when knowledge_db_path=None.
        protected_obj = ProtectedText(
            ("", "夜归释放了冷凝。", ""),
            (ProtectedStructure("<b>"), ProtectedStructure("</b>")),
        )
        app_captured.clear()
        asyncio.run(tr_no_kb_app.translate_protected_async(protected_obj, to_chinese=False))
        prompt_without_kb = app_captured[-1]["messages"][0]["content"]
        assert DOMAIN_KNOWLEDGE_HEADER not in prompt_without_kb
        asyncio.run(
            tr_kb_app.translate_protected_async(
                protected_obj, to_chinese=False, retrieval_mode="off"
            )
        )
        assert app_captured[-1]["messages"][0]["content"] == prompt_without_kb
        asyncio.run(
            tr_kb_app.translate_protected_async(
                protected_obj, to_chinese=False, retrieval_mode="auto"
            )
        )
        assert DOMAIN_KNOWLEDGE_HEADER in app_captured[-1]["messages"][0]["content"]

        # Direct core-layer check: hit-capable CJK terms inside ProtectedStructure.original
        # must NEVER enter retrieval or prompt even when calling translate_protected_async directly.
        markup_only_hit = ProtectedText(
            ("", "今天天气不错。", ""),
            (
                ProtectedStructure(original="<b data-tag='椿' title='夜归'>", visible_context=""),
                ProtectedStructure(original="</b>", visible_context=""),
            ),
        )
        app_captured.clear()
        asyncio.run(
            tr_kb_app.translate_protected_async(
                markup_only_hit, to_chinese=False, retrieval_mode="auto"
            )
        )
        direct_sys = app_captured[-1]["messages"][0]["content"]
        direct_user = app_captured[-1]["messages"][1]["content"]
        assert DOMAIN_KNOWLEDGE_HEADER not in direct_sys
        assert "Camellya" not in direct_sys
        assert "Midnight Rangers" not in direct_sys
        assert "data-tag" not in direct_sys
        assert "data-tag" not in direct_user
    finally:
        asyncio.run(tr_no_kb_app.aclose())
        asyncio.run(tr_kb_app.aclose())


def test_zero_cost_core_inplace_upgrade_replacement_across_three_client_shapes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Simulate unchanged Web / Windows / Telegram HTTP clients switching from
    Core v1 (terms rev1, no KB) to Core v2 (terms rev2 + matching knowledge.db)
    with a local mock LLM transport (zero external calls).
    """
    # Core v1: terms.db rev1, no knowledge.db.
    v1_dir = tmp_path / "core_v1"
    v1_dir.mkdir()
    terms_v1 = v1_dir / "terms.db"
    rev1 = _create_terms_db(terms_v1, commit="core-v1-sha", game_version="2.4")
    v1_prompts: list[dict] = []
    app_v1, store_v1, _ = _mock_llm_app(
        v1_dir,
        terms_v1,
        monkeypatch,
        knowledge_db=None,
        captured_payloads=v1_prompts,
    )
    _, web_token_v1 = issue_device(store_v1, "web-bff", [SCOPE_META, SCOPE_TRANSLATE])
    _, win_token_v1 = issue_device(store_v1, "windows-client", [SCOPE_META, SCOPE_TRANSLATE])
    _, tg_token_v1 = issue_device(store_v1, "telegram-bot", [SCOPE_META, SCOPE_TRANSLATE])

    # Fixed client request shapes (zero client changes between v1 and v2).
    web_translate_req = {"text": "夜归释放了冷凝技能。", "to": "en"}
    win_translate_req = {
        "text": "夜归释放了冷凝技能。",
        "to": "en",
        "context": {"before": {"source": "黑海岸简报", "target": "Black Shores Briefing"}},
    }
    tg_protected_req = {
        "to": "en",
        "protected": {
            "visible_segments": ["", "夜归", "在", "黑海岸", "释放了冷凝。"],
            "structures": [
                {"visible_context": ""},
                {"visible_context": ""},
                {"visible_context": ""},
                {"visible_context": ""},
            ],
        },
    }

    # --- Phase 1: clients talk to Core v1 ---
    v1_meta = run(call(app_v1, "GET", "/v1/meta", headers=bearer(web_token_v1)))
    assert v1_meta.status_code == 200
    assert set(v1_meta.json()) == _META_EXACT_11_KEYS

    v1_dict = run(call(app_v1, "GET", "/v1/dictionary", headers=bearer(win_token_v1)))
    assert v1_dict.status_code == 200
    assert v1_dict.json()["revision"] == rev1

    v1_caps = run(call(app_v1, "GET", "/v1/capabilities", headers=bearer(win_token_v1)))
    assert CAPABILITY_KNOWLEDGE_RETRIEVAL not in v1_caps.json()["capabilities"]

    v1_kb = run(
        call(
            app_v1,
            "POST",
            "/v1/knowledge/query",
            json={"query": "夜归冷凝"},
            headers=bearer(win_token_v1),
        )
    )
    assert v1_kb.status_code == 503
    assert v1_kb.json()["error"]["code"] == ERROR_KNOWLEDGE_UNAVAILABLE

    v1_web_tr = run(
        call(app_v1, "POST", "/v1/translations", json=web_translate_req, headers=bearer(web_token_v1))
    )
    assert v1_web_tr.status_code == 200
    assert set(v1_web_tr.json()) == _TRANSLATION_EXACT_5_KEYS

    v1_win_tr = run(
        call(app_v1, "POST", "/v1/translations", json=win_translate_req, headers=bearer(win_token_v1))
    )
    assert v1_win_tr.status_code == 200
    assert set(v1_win_tr.json()) == _TRANSLATION_EXACT_5_KEYS

    v1_tg_tr = run(
        call(app_v1, "POST", "/v1/translations", json=tg_protected_req, headers=bearer(tg_token_v1))
    )
    assert v1_tg_tr.status_code == 200
    assert v1_tg_tr.json()["protected_used"] is True
    assert all(
        DOMAIN_KNOWLEDGE_HEADER not in item["messages"][0]["content"] for item in v1_prompts
    )

    # --- Phase 2: Core upgraded in-place to v2 (terms rev2 + matching knowledge.db) ---
    v2_dir = tmp_path / "core_v2"
    v2_dir.mkdir()
    terms_v2 = v2_dir / "terms.db"
    kb_v2 = v2_dir / "knowledge.db"
    rev2 = _create_terms_db(
        terms_v2,
        extra_records=(TermRecord("location", "fixture", "205", "Area_205", "拉古那", "Ragunna"),),
        commit="core-v2-sha",
        game_version="2.5",
    )
    assert rev2 != rev1
    _create_knowledge_db(kb_v2, terms_db_revision=rev2, commit="core-v2-sha", game_version="2.5")

    v2_prompts: list[dict] = []
    app_v2, store_v2, _ = _mock_llm_app(
        v2_dir,
        terms_v2,
        monkeypatch,
        knowledge_db=kb_v2,
        captured_payloads=v2_prompts,
    )
    _, web_token_v2 = issue_device(store_v2, "web-bff", [SCOPE_META, SCOPE_TRANSLATE])
    _, win_token_v2 = issue_device(store_v2, "windows-client", [SCOPE_META, SCOPE_TRANSLATE])
    _, tg_token_v2 = issue_device(store_v2, "telegram-bot", [SCOPE_META, SCOPE_TRANSLATE])

    # Web default /v1/meta keeps exact 11 keys and surfaces new game_version.
    v2_meta = run(call(app_v2, "GET", "/v1/meta", headers=bearer(web_token_v2)))
    assert v2_meta.status_code == 200
    assert set(v2_meta.json()) == _META_EXACT_11_KEYS
    assert v2_meta.json()["source_game_version"] == "2.5"

    # Windows observes new dictionary_revision + knowledge-retrieval-v1 automatically.
    v2_dict = run(call(app_v2, "GET", "/v1/dictionary", headers=bearer(win_token_v2)))
    assert v2_dict.status_code == 200
    assert v2_dict.json()["revision"] == rev2
    assert v2_dict.json()["revision"] != rev1

    v2_caps = run(call(app_v2, "GET", "/v1/capabilities", headers=bearer(win_token_v2)))
    assert CAPABILITY_KNOWLEDGE_RETRIEVAL in v2_caps.json()["capabilities"]

    v2_kb = run(
        call(
            app_v2,
            "POST",
            "/v1/knowledge/query",
            json={"query": "夜归冷凝"},
            headers=bearer(win_token_v2),
        )
    )
    assert v2_kb.status_code == 200
    assert any(hit["en"] == "Midnight Rangers" for hit in v2_kb.json()["hits"])
    assert all(hit["lock_eligible"] is False for hit in v2_kb.json()["hits"])

    # Exact same unchanged Web / Windows / Telegram translation requests now automatically
    # receive soft RAG background in plain, context, and protected-HTML flows.
    v2_web_tr = run(
        call(app_v2, "POST", "/v1/translations", json=web_translate_req, headers=bearer(web_token_v2))
    )
    assert v2_web_tr.status_code == 200
    assert set(v2_web_tr.json()) == _TRANSLATION_EXACT_5_KEYS

    v2_win_tr = run(
        call(app_v2, "POST", "/v1/translations", json=win_translate_req, headers=bearer(win_token_v2))
    )
    assert v2_win_tr.status_code == 200
    assert set(v2_win_tr.json()) == _TRANSLATION_EXACT_5_KEYS

    v2_tg_tr = run(
        call(app_v2, "POST", "/v1/translations", json=tg_protected_req, headers=bearer(tg_token_v2))
    )
    assert v2_tg_tr.status_code == 200
    assert v2_tg_tr.json()["protected_used"] is True
    assert len(v2_prompts) == 3
    for idx, prompt_payload in enumerate(v2_prompts):
        sys_text = prompt_payload["messages"][0]["content"]
        assert DOMAIN_KNOWLEDGE_HEADER in sys_text, f"client #{idx} missing KB block"
        assert "Midnight Rangers" in sys_text
        assert "Glacio" in sys_text


def test_knowledge_query_filters_categories_before_top_k_truncation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """40 entities sharing an alias must not crowd out the 40th entity's category."""
    disable_llm(monkeypatch)
    terms_db = tmp_path / "terms.db"
    kb_path = tmp_path / "knowledge.db"
    rev = _create_terms_db(terms_db)

    entities: list[EntitySpec] = []
    aliases: list[AliasSpec] = []
    for idx in range(39):
        entity_id = f"item:{idx:03d}"
        entities.append(
            EntitySpec(
                entity_id,
                "item",
                "BinData/item.json",
                str(idx),
                f"共鸣核心{idx:02d}",
                f"Resonance Core {idx:02d}",
                "official_authoritative",
                f"Shared alias distractor item {idx:02d}.",
            )
        )
        aliases.append(
            AliasSpec(
                entity_id,
                "星环共鸣",
                "zh",
                "shared_alias",
                "official_authoritative",
            )
        )
    # 40th entity sorts last by entity_id and trust tier, with the target category.
    target_id = "zzz_rare_boss:999"
    entities.append(
        EntitySpec(
            target_id,
            "boss",
            "BinData/boss.json",
            "999",
            "星环共鸣体",
            "Astral Ring Resonant",
            "community_curated",
            "Target boss sitting past the first 39 shared-alias distractors.",
        )
    )
    aliases.append(
        AliasSpec(
            target_id,
            "星环共鸣",
            "zh",
            "shared_alias",
            "community_curated",
        )
    )
    create_knowledge_database(
        kb_path,
        entities=entities,
        aliases=aliases,
        contexts=[],
        relations=[],
        terms_db_revision=rev,
        source_provenance=_test_provenance(),
    )

    settings = build_settings(tmp_path, terms_db, knowledge_db_path=kb_path)
    store = DeviceStore(settings.device_db_path)
    store.initialize()
    _, meta_token = issue_device(store, "meta reader", [SCOPE_META])
    app = create_app(settings, device_store=store)

    # Alias-channel hit past 39 higher-ranked distractors with top_k=1.
    resp = run(
        call(
            app,
            "POST",
            "/v1/knowledge/query",
            json={"query": "星环共鸣", "top_k": 1, "categories": ["boss"]},
            headers=bearer(meta_token),
        )
    )
    assert resp.status_code == 200, resp.text
    hits = resp.json()["hits"]
    assert len(hits) == 1
    assert hits[0]["entity_id"] == target_id
    assert hits[0]["entity_type"] == "boss"
    assert hits[0]["en"] == "Astral Ring Resonant"
    assert hits[0]["lock_eligible"] is False

    # FTS5-channel gloss/surface match past 39 distractors with top_k=1.
    fts_resp = run(
        call(
            app,
            "POST",
            "/v1/knowledge/query",
            json={"query": "Ring Resonant", "top_k": 1, "categories": ["boss"]},
            headers=bearer(meta_token),
        )
    )
    assert fts_resp.status_code == 200, fts_resp.text
    fts_hits = fts_resp.json()["hits"]
    assert len(fts_hits) == 1
    assert fts_hits[0]["entity_id"] == target_id


def test_missing_required_table_and_query_error_withdraw_capability(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    disable_llm(monkeypatch)
    terms_db = tmp_path / "terms.db"
    rev = _create_terms_db(terms_db)

    # 1. Missing required retrieval table (`kb_aliases` dropped): rejected at open/status,
    # never advertised as knowledge-retrieval-v1, and /v1/knowledge/query returns 503.
    broken_dir = tmp_path / "missing_table_case"
    broken_dir.mkdir()
    broken_kb = broken_dir / "knowledge.db"
    _create_knowledge_db(broken_kb, terms_db_revision=rev)
    with closing(sqlite3.connect(broken_kb)) as conn:
        conn.execute("DROP TABLE kb_aliases")
        conn.commit()

    broken_settings = build_settings(broken_dir, terms_db, knowledge_db_path=broken_kb)
    broken_store = DeviceStore(broken_settings.device_db_path)
    broken_store.initialize()
    _, broken_token = issue_device(broken_store, "meta reader", [SCOPE_META])
    broken_app = create_app(broken_settings, device_store=broken_store)

    assert broken_app.state.knowledge_runtime.status(broken_app.state.term_service).available is False
    broken_caps = run(
        call(broken_app, "GET", "/v1/capabilities", headers=bearer(broken_token))
    )
    assert broken_caps.status_code == 200
    assert CAPABILITY_KNOWLEDGE_RETRIEVAL not in broken_caps.json()["capabilities"]

    broken_meta = run(
        call(
            broken_app,
            "GET",
            "/v1/meta",
            headers={**bearer(broken_token), "X-WuwaTerm-Meta-Features": "capabilities-v1"},
        )
    )
    assert broken_meta.status_code == 200
    assert CAPABILITY_KNOWLEDGE_RETRIEVAL not in broken_meta.json()["capabilities"]

    broken_query = run(
        call(
            broken_app,
            "POST",
            "/v1/knowledge/query",
            json={"query": "夜归"},
            headers=bearer(broken_token),
        )
    )
    assert broken_query.status_code == 503
    assert broken_query.json()["error"]["code"] == ERROR_KNOWLEDGE_UNAVAILABLE

    # 2. Runtime SQLite query error closes reader and withdraws knowledge-retrieval-v1
    # until the underlying knowledge.db file changes.
    live_dir = tmp_path / "query_error_case"
    live_dir.mkdir()
    live_kb = live_dir / "knowledge.db"
    _create_knowledge_db(live_kb, terms_db_revision=rev)

    live_settings = build_settings(live_dir, terms_db, knowledge_db_path=live_kb)
    live_store = DeviceStore(live_settings.device_db_path)
    live_store.initialize()
    _, live_token = issue_device(live_store, "meta reader", [SCOPE_META])
    live_app = create_app(live_settings, device_store=live_store)

    # Healthy initially.
    caps_before = run(
        call(live_app, "GET", "/v1/capabilities", headers=bearer(live_token))
    )
    assert CAPABILITY_KNOWLEDGE_RETRIEVAL in caps_before.json()["capabilities"]

    # Inject a persistent SQLite query failure on the cached reader.
    cached_reader = live_app.state.knowledge_runtime._reader
    assert cached_reader is not None

    def _boom(*_args, **_kwargs):
        raise sqlite3.DatabaseError("simulated corrupt b-tree")

    monkeypatch.setattr(cached_reader, "query_with_evidence", _boom)

    failed_query = run(
        call(
            live_app,
            "POST",
            "/v1/knowledge/query",
            json={"query": "夜归"},
            headers=bearer(live_token),
        )
    )
    assert failed_query.status_code == 503
    assert failed_query.json()["error"]["code"] == ERROR_KNOWLEDGE_UNAVAILABLE

    # Capability must now be withdrawn immediately on both /v1/capabilities and opt-in /v1/meta.
    assert live_app.state.knowledge_runtime.status(live_app.state.term_service).available is False
    caps_after = run(
        call(live_app, "GET", "/v1/capabilities", headers=bearer(live_token))
    )
    assert CAPABILITY_KNOWLEDGE_RETRIEVAL not in caps_after.json()["capabilities"]
    meta_after = run(
        call(
            live_app,
            "GET",
            "/v1/meta",
            headers={**bearer(live_token), "X-WuwaTerm-Meta-Features": "capabilities-v1"},
        )
    )
    assert CAPABILITY_KNOWLEDGE_RETRIEVAL not in meta_after.json()["capabilities"]

    # Replacing knowledge.db with a fresh valid file clears the failure and restores capability.
    _create_knowledge_db(
        live_kb,
        terms_db_revision=rev,
        extra_entities=(
            EntitySpec(
                "location:septimont",
                "location",
                "BinData/area.json",
                "299",
                "七丘",
                "Septimont",
                "official_authoritative",
                "Arena city-state.",
            ),
        ),
    )
    caps_recovered = run(
        call(live_app, "GET", "/v1/capabilities", headers=bearer(live_token))
    )
    assert CAPABILITY_KNOWLEDGE_RETRIEVAL in caps_recovered.json()["capabilities"]
    recovered_query = run(
        call(
            live_app,
            "POST",
            "/v1/knowledge/query",
            json={"query": "七丘"},
            headers=bearer(live_token),
        )
    )
    assert recovered_query.status_code == 200
    assert any(hit["en"] == "Septimont" for hit in recovered_query.json()["hits"])


def test_create_app_shares_single_knowledge_runtime_and_syncs_translation_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    _enable_llm(monkeypatch)
    terms_db = tmp_path / "terms.db"
    rev = _create_terms_db(terms_db)
    kb_path = tmp_path / "knowledge.db"
    _create_knowledge_db(kb_path, terms_db_revision=rev)

    def _llm_handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        user_msg = payload["messages"][1]["content"]
        return httpx.Response(
            200, json={"choices": [{"message": {"content": user_msg}}]}
        )

    settings = build_settings(
        tmp_path, terms_db, knowledge_db_path=kb_path, max_body_bytes=64 * 1024
    )
    store = DeviceStore(settings.device_db_path)
    store.initialize()
    _, token = issue_device(store, "owner client", [SCOPE_META, SCOPE_TRANSLATE])
    app = create_app(settings, device_store=store)
    app.state.translator._llm_transport = httpx.MockTransport(_llm_handler)

    # Single authoritative KnowledgeRuntime shared by app.state and translator.
    assert app.state.knowledge_runtime is app.state.translator.knowledge_runtime
    assert app.state.knowledge_runtime._reader is not None

    # External runtime ownership: translator does not prematurely close the shared runtime.
    app.state.translator.close_knowledge_reader()
    assert app.state.knowledge_runtime._reader is not None
    with pytest.raises(ValueError, match="conflicts"):
        SentenceTranslator(
            terms_db,
            knowledge_db_path=tmp_path / "other.db",
            knowledge_runtime=app.state.knowledge_runtime,
        )

    # Standalone translator retains backward-compatible ownership and closes its own reader.
    standalone = SentenceTranslator(terms_db, knowledge_db_path=kb_path)
    assert standalone.knowledge_base_status().available is True
    assert standalone.knowledge_runtime._reader is not None
    standalone.close_knowledge_reader()
    assert standalone.knowledge_runtime._reader is None

    # Healthy initially on both /v1/capabilities and /v1/knowledge/query.
    caps_before = run(call(app, "GET", "/v1/capabilities", headers=bearer(token)))
    assert CAPABILITY_KNOWLEDGE_RETRIEVAL in caps_before.json()["capabilities"]
    query_before = run(
        call(
            app,
            "POST",
            "/v1/knowledge/query",
            json={"query": "夜归"},
            headers=bearer(token),
        )
    )
    assert query_before.status_code == 200

    # Failure triggered through the translation path withdraws capability & query immediately.
    cached_reader = app.state.knowledge_runtime._reader
    assert cached_reader is not None

    def _boom(*_args, **_kwargs):
        raise sqlite3.DatabaseError("simulated corrupt b-tree on translate")

    monkeypatch.setattr(cached_reader, "query", _boom)

    tr_resp = run(
        call(
            app,
            "POST",
            "/v1/translations",
            json={"text": "夜归与守岸人正在调查今州。", "direction": "zh2en"},
            headers=bearer(token),
        )
    )
    assert tr_resp.status_code == 200, tr_resp.text

    caps_after = run(call(app, "GET", "/v1/capabilities", headers=bearer(token)))
    assert CAPABILITY_KNOWLEDGE_RETRIEVAL not in caps_after.json()["capabilities"]
    query_after = run(
        call(
            app,
            "POST",
            "/v1/knowledge/query",
            json={"query": "夜归"},
            headers=bearer(token),
        )
    )
    assert query_after.status_code == 503
    assert query_after.json()["error"]["code"] == ERROR_KNOWLEDGE_UNAVAILABLE

    # Replacing knowledge.db with a fresh valid file restores both paths synchronously.
    _create_knowledge_db(
        kb_path,
        terms_db_revision=rev,
        extra_entities=(
            EntitySpec(
                "location:septimont",
                "location",
                "BinData/area.json",
                "299",
                "七丘",
                "Septimont",
                "official_authoritative",
                "Arena city-state.",
            ),
        ),
    )
    caps_recovered = run(call(app, "GET", "/v1/capabilities", headers=bearer(token)))
    assert CAPABILITY_KNOWLEDGE_RETRIEVAL in caps_recovered.json()["capabilities"]
    query_recovered = run(
        call(
            app,
            "POST",
            "/v1/knowledge/query",
            json={"query": "七丘"},
            headers=bearer(token),
        )
    )
    assert query_recovered.status_code == 200
    assert any(hit["en"] == "Septimont" for hit in query_recovered.json()["hits"])

    # Lifespan teardown closes the shared runtime exactly once (no double close).
    close_calls = 0
    real_close = app.state.knowledge_runtime.close

    def _counted_close() -> None:
        nonlocal close_calls
        close_calls += 1
        real_close()

    monkeypatch.setattr(app.state.knowledge_runtime, "close", _counted_close)

    async def _run_lifespan() -> None:
        async with app.router.lifespan_context(app):
            pass

    run(_run_lifespan())
    assert close_calls == 1


def test_knowledge_query_evidence_spans_channels_gloss_and_direct_graph_anchors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from dataclasses import fields as dataclass_fields

    from wuwaterm.domain_knowledge import DomainKnowledgeCandidate
    from wuwaterm.knowledge_db import KnowledgeBaseReader

    # DomainKnowledgeCandidate schema keeps all legacy fields first plus additive structured evidence fields.
    assert [f.name for f in dataclass_fields(DomainKnowledgeCandidate)] == [
        "entity_id",
        "source_surface",
        "zh",
        "en",
        "entity_type",
        "trust_tier",
        "retrieval_channel",
        "score",
        "context_gloss",
        "lock_eligible",
        "matched_source_spans",
        "evidence_tier",
        "raw_bm25",
        "surface_coverage",
        "matched_char_len",
        "matched_probe_count",
        "contributing_channels",
        "graph_anchor_count",
        "requires_domain_context",
    ]

    disable_llm(monkeypatch)
    terms_db = tmp_path / "terms.db"
    kb_path = tmp_path / "knowledge.db"
    rev = _create_terms_db(terms_db, commit="commit-k1", game_version="3.1")

    entities = [
        EntitySpec(
            "location:black_shores",
            "location",
            "BinData/area.json",
            "103",
            "黑海岸",
            "Black Shores",
            "official_authoritative",
            "Secretive island organization.",
        ),
        EntitySpec(
            "resonator:camellya",
            "resonator",
            "BinData/role/camellya.json",
            "1603",
            "椿华",
            "Camellya",
            "official_authoritative",
            "Bloom Bearer of the Black Shores.",
        ),
        EntitySpec(
            "faction:midnight_rangers",
            "faction",
            "BinData/faction.json",
            "2",
            "夜归",
            "Midnight Rangers",
            "official_authoritative",
            "Huanglong frontier defense legion.",
        ),
        EntitySpec(
            "weapon:broadblade",
            "weapon",
            "BinData/weapon.json",
            "401",
            "苍鳞千嶂",
            "Verdant Summit",
            "official_authoritative",
            "Signature broadblade of the vanguard general.",
        ),
        EntitySpec(
            "element:glacio",
            "element",
            "BinData/element.json",
            "1",
            "冷凝",
            "Glacio",
            "official_authoritative",
            "Crystalline frost resonance attribute.",
        ),
        EntitySpec(
            "lore:starlight_archive",
            "lore",
            "BinData/lore.json",
            "901",
            "星辉秘录",
            "Starlight Archive",
            "official_derived",
            "Ancient celestial observatory chronicle about nebula resonance.",
        ),
    ]
    aliases = [
        AliasSpec("faction:midnight_rangers", "夜归", "zh", "canonical", "official_authoritative"),
        AliasSpec("location:black_shores", "黑海岸", "zh", "canonical", "official_authoritative"),
        AliasSpec("element:glacio", "Glacio", "en", "canonical", "official_authoritative"),
    ]
    relations = [
        # Anchor pair 1: black_shores <-> camellya
        RelationSpec(
            "resonator:camellya",
            "belongs_to",
            "location:black_shores",
            "BinData/role/camellya.json",
            "Role_1603_Faction",
        ),
        # Anchor pair 2: midnight_rangers <-> broadblade
        RelationSpec(
            "weapon:broadblade",
            "used_by_faction",
            "faction:midnight_rangers",
            "BinData/weapon.json",
            "Wpn_401_Faction",
        ),
    ]
    create_knowledge_database(
        kb_path,
        entities=entities,
        aliases=aliases,
        contexts=[],
        relations=relations,
        terms_db_revision=rev,
        source_provenance=_test_provenance(commit="commit-k1", game_version="3.1"),
    )

    settings = build_settings(tmp_path, terms_db, knowledge_db_path=kb_path)
    store = DeviceStore(settings.device_db_path)
    store.initialize()
    app = create_app(settings, device_store=store)
    _, token = issue_device(store, "k1-meta", [SCOPE_META])

    # 1. Mixed CJK + English + emoji + leading whitespace + multi-channel + graph boost isolation.
    raw_query = "  \t🌟 黑海岸 Camellya 夜归 Glacio  "
    resp = run(
        call(
            app,
            "POST",
            "/v1/knowledge/query",
            json={"query": raw_query, "top_k": 10},
            headers=bearer(token),
        )
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["source_provenance"] == {
        "source_profile": "arikatsu",
        "source_commit": "commit-k1",
        "source_game_version": "3.1",
        "source_resource_version": "3.1.0",
        "source_changelist": "100001",
        "terms_db_revision": rev,
    }

    # Verify ordering and scores match reader.query() bit-for-bit.
    with KnowledgeBaseReader(kb_path, expected_terms_db_revision=rev) as reader:
        baseline = reader.query(
            raw_query.strip(),
            use_graph=True,
            max_candidates=10,
            max_scalars=max(10 * 240, 1200),
        )
    assert [h["entity_id"] for h in body["hits"]] == [c.entity_id for c in baseline]
    assert [h["score"] for h in body["hits"]] == [c.score for c in baseline]

    by_id = {h["entity_id"]: h for h in body["hits"]}
    assert set(by_id) >= {
        "location:black_shores",
        "resonator:camellya",
        "faction:midnight_rangers",
        "element:glacio",
    }

    # Leading whitespace + emoji Unicode scalar offset verification.
    for eid, expected_piece in (
        ("location:black_shores", "黑海岸"),
        ("resonator:camellya", "Camellya"),
        ("faction:midnight_rangers", "夜归"),
        ("element:glacio", "Glacio"),
    ):
        hit = by_id[eid]
        assert hit["lock_eligible"] is False
        mr = hit["match_reason"]
        assert mr["evidence_kind"] == "surface"
        assert mr["primary_channel"] == hit["retrieval_channel"]
        assert mr["primary_channel"] in mr["channels"]
        assert mr["matched_spans"], (eid, mr)
        sliced = [raw_query[sp["start"] : sp["end"]] for sp in mr["matched_spans"]]
        assert expected_piece in sliced, (eid, sliced, mr)

    # Multi-channel preservation: "夜归" matches both lexical_alias and short_ngram;
    # "黑海岸" matches both lexical_alias and fts5_trigram.
    assert set(by_id["faction:midnight_rangers"]["match_reason"]["channels"]) >= {
        "lexical_alias",
        "short_ngram",
    }
    assert set(by_id["location:black_shores"]["match_reason"]["channels"]) >= {
        "lexical_alias",
        "fts5_trigram",
    }

    # Direct anchor isolation:
    # - camellya is connected ONLY to black_shores (not midnight_rangers or glacio).
    # - glacio is NOT connected to any anchor -> graph_boosted=False, anchor_entity_ids=[].
    # - midnight_rangers has no connected anchor present in the query -> graph_boosted=False.
    assert by_id["resonator:camellya"]["match_reason"]["graph_boosted"] is True
    assert by_id["resonator:camellya"]["match_reason"]["anchor_entity_ids"] == [
        "location:black_shores"
    ]
    assert by_id["element:glacio"]["match_reason"]["graph_boosted"] is False
    assert by_id["element:glacio"]["match_reason"]["anchor_entity_ids"] == []
    assert by_id["faction:midnight_rangers"]["match_reason"]["graph_boosted"] is False
    assert by_id["faction:midnight_rangers"]["match_reason"]["anchor_entity_ids"] == []

    # 2. Gloss-only hit verification with leading whitespace.
    gloss_query = "   nebula observatory   "
    gloss_resp = run(
        call(
            app,
            "POST",
            "/v1/knowledge/query",
            json={"query": gloss_query, "top_k": 5},
            headers=bearer(token),
        )
    )
    assert gloss_resp.status_code == 200, gloss_resp.text
    gloss_hits = gloss_resp.json()["hits"]
    assert len(gloss_hits) == 1
    gh = gloss_hits[0]
    assert gh["entity_id"] == "lore:starlight_archive"
    assert gh["source_file"] == "BinData/lore.json"
    assert gh["source_id"] == "901"
    assert gh["match_reason"]["evidence_kind"] == "gloss"
    assert gh["match_reason"]["primary_channel"] == "fts5_trigram"
    assert gh["match_reason"]["channels"] == ["fts5_trigram"]
    assert gh["match_reason"]["graph_boosted"] is False
    assert gh["match_reason"]["anchor_entity_ids"] == []
    assert gh["contexts"] == []
    assert gh["relations"] == []
    for sp in gh["match_reason"]["matched_spans"]:
        assert 0 <= sp["start"] < sp["end"] <= len(gloss_query)
        assert gloss_query[sp["start"] : sp["end"]].strip()


def test_knowledge_query_contexts_relations_caps_and_sql_batching(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from wuwaterm.knowledge_runtime import KnowledgeRuntime

    disable_llm(monkeypatch)
    terms_db = tmp_path / "terms.db"
    kb_path = tmp_path / "knowledge.db"
    rev = _create_terms_db(terms_db, commit="commit-batch", game_version="3.2")

    # Five entities: E0 has 25 contexts and 25 relations (bidirectional), E1..E3 have 1 each, E4 has 0.
    entities = [
        EntitySpec(
            f"resonator:e{i}",
            "resonator",
            f"BinData/role/e{i}.json",
            str(100 + i),
            f"共鸣者{i}号",
            f"ResonatorUnit{i}",
            "official_authoritative",
            f"Unit {i} gloss.",
        )
        for i in range(5)
    ]
    # Extra target entities for E0's 25 relations so FK constraints pass.
    for j in range(25):
        entities.append(
            EntitySpec(
                f"item:rel{j:02d}",
                "item",
                "BinData/item.json",
                str(2000 + j),
                f"关联物品{j:02d}",
                f"RelatedItem{j:02d}",
                "official_derived",
                "",
            )
        )

    long_zh = "甲" * 200  # > 160 scalars
    long_en = "E" * 400  # > 320 scalars
    short_zh = "乙" * 160  # == 160 scalars (not truncated)
    short_en = "A" * 320  # == 320 scalars (not truncated)

    contexts = [
        ContextSpec(
            "resonator:e0",
            "01_long",
            "BinData/role/e0.json",
            "k_000",
            long_zh,
            long_en,
        ),
        ContextSpec(
            "resonator:e0",
            "02_exact",
            "BinData/role/e0.json",
            "k_001",
            short_zh,
            short_en,
        ),
        *(
            ContextSpec(
                "resonator:e0",
                f"03_extra_{k:02d}",
                "BinData/role/e0.json",
                f"k_{k + 2:03d}",
                f"多余中文{k}",
                f"Extra English {k}",
            )
            for k in range(23)
        ),
        *(
            ContextSpec(
                f"resonator:e{i}",
                "profile",
                f"BinData/role/e{i}.json",
                f"p_{i}",
                f"角色{i}简介",
                f"Profile for unit {i}",
            )
            for i in range(1, 4)
        ),
    ]

    relations = [
        # E0 has 12 outgoing and 13 incoming relations.
        *(
            RelationSpec(
                "resonator:e0",
                "uses_item",
                f"item:rel{j:02d}",
                "BinData/role/e0.json",
                f"ev_out_{j:02d}",
            )
            for j in range(12)
        ),
        *(
            RelationSpec(
                f"item:rel{j:02d}",
                "referenced_by",
                "resonator:e0",
                "BinData/item.json",
                f"ev_in_{j:02d}",
            )
            for j in range(12, 25)
        ),
        # E1 has 1 outgoing and 1 incoming relation to verify bidirectional output.
        RelationSpec(
            "resonator:e1",
            "equips",
            "item:rel00",
            "BinData/role/e1.json",
            "ev_e1_out",
        ),
        RelationSpec(
            "item:rel01",
            "belongs_to_unit",
            "resonator:e1",
            "BinData/item.json",
            "ev_e1_in",
        ),
        RelationSpec(
            "resonator:e2",
            "equips",
            "item:rel02",
            "BinData/role/e2.json",
            "ev_e2_out",
        ),
    ]

    create_knowledge_database(
        kb_path,
        entities=entities,
        aliases=[],
        contexts=contexts,
        relations=relations,
        terms_db_revision=rev,
        source_provenance=_test_provenance(commit="commit-batch", game_version="3.2"),
    )

    service = TermService(terms_db)
    runtime = KnowledgeRuntime(kb_path)
    try:
        # Warm up reader and entity graph once so trace measures steady-state query SQL only.
        _ = runtime.query_domain_knowledge(service, "ResonatorUnit0", top_k=5)
        reader = runtime._reader
        assert reader is not None
        _ = reader.entity_graph

        traced_sql: list[str] = []
        reader._conn.set_trace_callback(traced_sql.append)

        # (a) 1-hit query: exactly 1 kb_contexts query + 1 kb_relations query.
        traced_sql.clear()
        one_hit = runtime.query_domain_knowledge(service, "ResonatorUnit0", top_k=5)
        ctx_sql_1 = [s for s in traced_sql if "kb_contexts" in s]
        rel_sql_1 = [s for s in traced_sql if "kb_relations" in s]
        assert len(one_hit.hits) == 1
        assert len(ctx_sql_1) == 1
        assert len(rel_sql_1) == 1

        # (b) 5-hit query: still exactly 1 kb_contexts query + 1 kb_relations query (O(1), no N+1).
        traced_sql.clear()
        five_hits = runtime.query_domain_knowledge(
            service,
            "ResonatorUnit0 ResonatorUnit1 ResonatorUnit2 ResonatorUnit3 ResonatorUnit4",
            top_k=5,
        )
        ctx_sql_5 = [s for s in traced_sql if "kb_contexts" in s]
        rel_sql_5 = [s for s in traced_sql if "kb_relations" in s]
        assert len(five_hits.hits) == 5
        assert len(ctx_sql_5) == 1
        assert len(rel_sql_5) == 1

        by_id = {h.entity_id: h for h in five_hits.hits}
        # E0 capped to 2 contexts & 3 relations without starving E1..E3.
        e0 = by_id["resonator:e0"]
        assert len(e0.contexts) == 2
        assert e0.contexts[0].context_kind == "01_long"
        assert len(e0.contexts[0].zh_text) == 160
        assert len(e0.contexts[0].en_text) == 320
        assert e0.contexts[0].truncated is True
        assert e0.contexts[1].context_kind == "02_exact"
        assert len(e0.contexts[1].zh_text) == 160
        assert len(e0.contexts[1].en_text) == 320
        assert e0.contexts[1].truncated is False
        assert len(e0.relations) == 3
        assert [r.related_entity_id for r in e0.relations] == [
            "item:rel00",
            "item:rel01",
            "item:rel02",
        ]

        # E1 has both outgoing and incoming relations with related_zh/related_en.
        e1 = by_id["resonator:e1"]
        assert len(e1.contexts) == 1
        assert len(e1.relations) == 2
        assert {(r.direction, r.related_entity_id, r.related_zh, r.related_en) for r in e1.relations} == {
            ("outgoing", "item:rel00", "关联物品00", "RelatedItem00"),
            ("incoming", "item:rel01", "关联物品01", "RelatedItem01"),
        }
        # E2 and E3 were not starved by E0's 25 contexts/relations.
        assert len(by_id["resonator:e2"].contexts) == 1
        assert len(by_id["resonator:e2"].relations) == 1
        assert len(by_id["resonator:e3"].contexts) == 1
        assert by_id["resonator:e3"].relations == ()
        # E4 has empty evidence.
        assert by_id["resonator:e4"].contexts == ()
        assert by_id["resonator:e4"].relations == ()

        # (c) 0-hit query executes 0 evidence queries.
        traced_sql.clear()
        zero_hits = runtime.query_domain_knowledge(service, "CompletelyUnknownZzz", top_k=5)
        assert zero_hits.hits == ()
        assert not [s for s in traced_sql if "kb_contexts" in s or "kb_relations" in s]

        # (d) Translation query_candidates() executes 0 kb_contexts/kb_relations queries.
        traced_sql.clear()
        tr_cands = runtime.query_candidates(service, "ResonatorUnit0 ResonatorUnit1")
        assert len(tr_cands) >= 2
        assert not [s for s in traced_sql if "kb_contexts" in s or "kb_relations" in s]
    finally:
        runtime.close()


def test_knowledge_query_48kib_progressive_trimming_and_atomic_kb_swap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    disable_llm(monkeypatch)
    terms_db = tmp_path / "terms.db"
    kb_path = tmp_path / "knowledge.db"
    rev1 = _create_terms_db(terms_db, commit="commit-swap-v1", game_version="3.3")

    # Build 10 hits with worst-case oversized fields (> 48 KiB before trimming).
    entities: list[EntitySpec] = []
    contexts: list[ContextSpec] = []
    relations: list[RelationSpec] = []
    for i in range(10):
        eid = f"resonator:huge_{i:02d}"
        token = f"MaxToken{i:02d}"
        entities.append(
            EntitySpec(
                eid,
                "resonator",
                "BinData/role/" + ("path_" * 40) + f"{i}.json",
                "SID_" + ("9" * 160) + f"_{i}",
                f"超长名{i:02d}共鸣者实体",
                f"{token} ResonatorUnit",
                "official_authoritative",
                f"Gloss{i:02d} " + ("星" * 170),
            )
        )
        for c in range(2):
            contexts.append(
                ContextSpec(
                    eid,
                    f"ctx_{c}",
                    "BinData/ctx/" + ("seg_" * 40) + f"{c}.json",
                    f"key_{i}_{c}_" + ("k" * 150),
                    "🌟" * 170,
                    "🔥" * 340,
                )
            )
    for j in range(3):
        target_id = f"item:target_{j}"
        entities.append(
            EntitySpec(
                target_id,
                "item",
                "BinData/item/" + ("dir_" * 40) + f"{j}.json",
                f"T_{j}",
                "目标" + ("雪" * 180),
                "Target " + ("W" * 240),
                "official_derived",
                "",
            )
        )
        for i in range(10):
            relations.append(
                RelationSpec(
                    f"resonator:huge_{i:02d}",
                    "rel_" + ("r" * 80) + f"_{j}",
                    target_id,
                    "BinData/rel/" + ("src_" * 40) + f"{j}.json",
                    f"ev_{i}_{j}_" + ("e" * 150),
                )
            )

    create_knowledge_database(
        kb_path,
        entities=entities,
        aliases=[],
        contexts=contexts,
        relations=relations,
        terms_db_revision=rev1,
        source_provenance=_test_provenance(commit="commit-swap-v1", game_version="3.3"),
    )

    settings = build_settings(tmp_path, terms_db, knowledge_db_path=kb_path)
    store = DeviceStore(settings.device_db_path)
    store.initialize()
    app = create_app(settings, device_store=store)
    _, token = issue_device(store, "k1-worst", [SCOPE_META])

    query_all_10 = " ".join(f"MaxToken{i:02d}" for i in range(10))
    resp = run(
        call(
            app,
            "POST",
            "/v1/knowledge/query",
            json={"query": query_all_10, "top_k": 10},
            headers=bearer(token),
        )
    )
    assert resp.status_code == 200, resp.text
    assert len(resp.content) <= 48 * 1024
    body = resp.json()
    assert len(body["hits"]) == 10  # Progressive trimming must NEVER delete hits.
    assert all(h["lock_eligible"] is False for h in body["hits"])

    # Verify progressive order: relations are trimmed from lowest-ranked hit first.
    # For a smaller top_k that only slightly exceeds 48 KiB, higher-ranked hits retain
    # contexts/relations while lower-ranked hits are trimmed first.
    rel_counts = [len(h["relations"]) for h in body["hits"]]
    ctx_counts = [len(h["contexts"]) for h in body["hits"]]
    assert rel_counts == sorted(rel_counts, reverse=True)
    assert ctx_counts == sorted(ctx_counts, reverse=True)
    # If any hit still has a context, no lower-ranked hit may retain a relation.
    if any(c > 0 for c in ctx_counts):
        assert all(r == 0 for r in rel_counts)

    # Also verify Stage 3 (gloss trimming) under an absolute worst-case synthetic
    # 10-hit payload with 4-byte emoji and quotes in every dynamic field.
    from wuwaterm.knowledge_db import (
        KnowledgeContextSnippet,
        KnowledgeMatchReason,
        KnowledgeQueryHit,
        KnowledgeRelationEvidence,
        KnowledgeSourceProvenance,
    )
    from wuwaterm.knowledge_runtime import DomainKnowledgeQueryResult
    from wuwaterm_api.app import (
        KNOWLEDGE_QUERY_MAX_RESPONSE_BYTES,
        _build_bounded_knowledge_query_response,
        _knowledge_response_wire_bytes,
    )

    adversarial_hits = tuple(
        KnowledgeQueryHit(
            entity_id=f"adv:{i}:" + ("🌟" * 40),
            source_surface=f's{i}"' + ("🌟" * 120),
            zh=f"中{i}" + ("🌟" * 120),
            en=f"En{i}" + ('"' * 200),
            entity_type="resonator_" + ("🌟" * 20),
            trust_tier="official_authoritative",
            retrieval_channel="lexical_alias",
            score=1.0 - i * 0.01,
            context_gloss=f"G{i}_" + ("🔥" * 240),
            source_file="BinData/" + ("🌟" * 80),
            source_id=f"ID_{i}_" + ("🌟" * 40),
            match_reason=KnowledgeMatchReason(
                primary_channel="lexical_alias",
                channels=("lexical_alias", "short_ngram", "fts5_trigram"),
                evidence_kind="surface",
                matched_spans=tuple((k * 2, k * 2 + 1) for k in range(20)),
                graph_boosted=True,
                anchor_entity_ids=tuple(f"anc:{k}:" + ("🌟" * 40) for k in range(10)),
            ),
            contexts=tuple(
                KnowledgeContextSnippet(
                    context_kind=f"k{c}",
                    source_file="BinData/c.json",
                    text_key=f"tk_{i}_{c}",
                    zh_text="🌟" * 160,
                    en_text="🔥" * 320,
                    truncated=True,
                )
                for c in range(2)
            ),
            relations=tuple(
                KnowledgeRelationEvidence(
                    relation_type=f"rel_{r}",
                    direction="outgoing",
                    related_entity_id=f"rel:{r}",
                    related_zh="🌟" * 120,
                    related_en="🔥" * 200,
                    source_file="BinData/r.json",
                    evidence_key=f"ek_{r}",
                )
                for r in range(3)
            ),
            lock_eligible=False,
        )
        for i in range(10)
    )
    adversarial_result = DomainKnowledgeQueryResult(
        knowledge_revision="a" * 64,
        mode_used="lexical",
        source_provenance=KnowledgeSourceProvenance(
            source_profile="🌟" * 60,
            source_commit="🌟" * 60,
            source_game_version="🌟" * 60,
            source_resource_version="🌟" * 60,
            source_changelist="🌟" * 60,
            terms_db_revision=rev1,
        ),
        hits=adversarial_hits,
    )
    bounded = _build_bounded_knowledge_query_response("req-adv-test", adversarial_result)
    assert len(bounded.hits) == 10
    assert _knowledge_response_wire_bytes(bounded) <= KNOWLEDGE_QUERY_MAX_RESPONSE_BYTES
    assert all(h.relations == [] for h in bounded.hits)
    assert all(h.contexts == [] for h in bounded.hits)
    assert all(h.lock_eligible is False for h in bounded.hits)
    assert [h.score for h in bounded.hits] == [h.score for h in adversarial_hits]

    # Trigger Stage 3 explicitly on normal-sized fields: gloss trimmed from
    # lowest-ranked hit upward while higher-ranked hits keep full gloss and all
    # 10 hits stay intact without touching legacy fields.
    normal_hits = tuple(
        KnowledgeQueryHit(
            entity_id=f"resonator:stage3_{i:02d}",
            source_surface=f"Stage3Unit{i:02d}",
            zh=f"三阶段单位{i:02d}",
            en=f"Stage3Unit{i:02d}",
            entity_type="resonator",
            trust_tier="official_authoritative",
            retrieval_channel="lexical_alias",
            score=1.0 - i * 0.01,
            context_gloss=f"Gloss{i:02d} " + ("星" * 180),
            source_file=f"BinData/role/s3_{i}.json",
            source_id=str(300 + i),
            match_reason=KnowledgeMatchReason(
                primary_channel="lexical_alias",
                channels=("lexical_alias",),
                evidence_kind="surface",
                matched_spans=((0, 12),),
                graph_boosted=False,
                anchor_entity_ids=(),
            ),
            contexts=(),
            relations=(),
            lock_eligible=False,
        )
        for i in range(10)
    )
    normal_result = DomainKnowledgeQueryResult(
        knowledge_revision="a" * 64,
        mode_used="lexical",
        source_provenance=KnowledgeSourceProvenance(
            source_profile="arikatsu",
            source_commit="commit-stage3",
            source_game_version="3.3",
            source_resource_version="3.3.0",
            source_changelist="100001",
            terms_db_revision=rev1,
        ),
        hits=normal_hits,
    )
    full_normal = _build_bounded_knowledge_query_response(
        "req-stage3-full", normal_result, max_response_bytes=10**9
    )
    gloss_trimmed_budget = _knowledge_response_wire_bytes(full_normal) - 1200
    stage3 = _build_bounded_knowledge_query_response(
        "req-stage3-trim",
        normal_result,
        max_response_bytes=gloss_trimmed_budget,
    )
    assert len(stage3.hits) == 10
    assert _knowledge_response_wire_bytes(stage3) <= gloss_trimmed_budget
    assert stage3.hits[0].context_gloss == full_normal.hits[0].context_gloss
    assert len(stage3.hits[-1].context_gloss) < len(full_normal.hits[-1].context_gloss)

    # Atomic KB swap during an in-flight query: even if knowledge.db is replaced on disk
    # while a query is executing, the in-flight query returns a consistent v1 snapshot
    # and the following query returns a consistent v2 snapshot.
    rev2_tmp = tmp_path / "terms.v2.db"
    rev2 = _create_terms_db(
        rev2_tmp,
        extra_records=(TermRecord("weapon", "fixture", "999", "W_999", "新刃", "New Blade"),),
        commit="commit-swap-v2",
        game_version="3.4",
    )
    kb_v2_tmp = tmp_path / "knowledge.v2.db"
    create_knowledge_database(
        kb_v2_tmp,
        entities=[
            EntitySpec(
                "resonator:huge_00",
                "resonator",
                "BinData/role/v2.json",
                "V2_00",
                "新版共鸣者",
                "MaxToken00",
                "official_authoritative",
                "Version 2 gloss.",
            )
        ],
        aliases=[],
        contexts=[
            ContextSpec(
                "resonator:huge_00",
                "v2_ctx",
                "BinData/role/v2.json",
                "v2_k0",
                "二版上下文",
                "Version 2 context",
            )
        ],
        relations=[],
        terms_db_revision=rev2,
        source_provenance=_test_provenance(commit="commit-swap-v2", game_version="3.4"),
    )

    reader_v1 = app.state.knowledge_runtime._reader
    assert reader_v1 is not None
    orig_load_contexts = reader_v1.load_contexts_batch
    swapped = False

    def _swap_mid_query(*args, **kwargs):
        nonlocal swapped
        if not swapped:
            swapped = True
            os.replace(rev2_tmp, terms_db)
            os.replace(kb_v2_tmp, kb_path)
        return orig_load_contexts(*args, **kwargs)

    monkeypatch.setattr(reader_v1, "load_contexts_batch", _swap_mid_query)

    in_flight = run(
        call(
            app,
            "POST",
            "/v1/knowledge/query",
            json={"query": "MaxToken00", "top_k": 1},
            headers=bearer(token),
        )
    )
    assert swapped is True
    assert in_flight.status_code == 200
    v1_body = in_flight.json()
    assert v1_body["source_provenance"]["source_commit"] == "commit-swap-v1"
    assert v1_body["source_provenance"]["terms_db_revision"] == rev1
    assert v1_body["hits"][0]["contexts"][0]["context_kind"] == "ctx_0"

    after_swap = run(
        call(
            app,
            "POST",
            "/v1/knowledge/query",
            json={"query": "MaxToken00", "top_k": 1},
            headers=bearer(token),
        )
    )
    assert after_swap.status_code == 200
    v2_body = after_swap.json()
    assert v2_body["knowledge_revision"] != v1_body["knowledge_revision"]
    assert v2_body["source_provenance"]["source_commit"] == "commit-swap-v2"
    assert v2_body["source_provenance"]["terms_db_revision"] == rev2
    assert v2_body["hits"][0]["source_file"] == "BinData/role/v2.json"
    assert v2_body["hits"][0]["contexts"][0]["context_kind"] == "v2_ctx"


def test_knowledge_runtime_atomic_open_retries_on_replace_between_hash_and_reader(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    import hashlib

    import wuwaterm.knowledge_runtime as kr_mod
    from wuwaterm.knowledge_runtime import KnowledgeRuntime

    terms_db = tmp_path / "terms.db"
    rev = _create_terms_db(terms_db, commit="commit-v1", game_version="3.5")

    kb_path = tmp_path / "knowledge.db"
    kb_v2 = tmp_path / "knowledge.v2.db"
    create_knowledge_database(
        kb_path,
        entities=[
            EntitySpec(
                "resonator:swap_target",
                "resonator",
                "BinData/v1.json",
                "1",
                "旧版共鸣者",
                "SwapTarget",
                "official_authoritative",
                "v1 gloss",
            )
        ],
        aliases=[],
        contexts=[],
        relations=[],
        terms_db_revision=rev,
        source_provenance=_test_provenance(commit="commit-open-v1", game_version="3.5"),
    )
    create_knowledge_database(
        kb_v2,
        entities=[
            EntitySpec(
                "resonator:swap_target",
                "resonator",
                "BinData/v2.json",
                "2",
                "新版共鸣者",
                "SwapTarget",
                "official_authoritative",
                "v2 gloss",
            )
        ],
        aliases=[],
        contexts=[],
        relations=[],
        terms_db_revision=rev,
        source_provenance=_test_provenance(commit="commit-open-v2", game_version="3.5"),
    )
    v1_sha = hashlib.sha256(kb_path.read_bytes()).hexdigest()
    v2_sha = hashlib.sha256(kb_v2.read_bytes()).hexdigest()
    assert v1_sha != v2_sha

    service = TermService(terms_db)

    # Window A: atomic os.replace happens right after hashing v1 and before opening
    # KnowledgeBaseReader. Runtime must detect the inode/stat change, discard the
    # torn open, retry, and return v2's digest paired with v2's content.
    real_reader_cls = kr_mod.KnowledgeBaseReader
    swapped_a = False

    def _reader_with_pre_swap(path: Path, *, expected_terms_db_revision: str):
        nonlocal swapped_a
        if not swapped_a:
            swapped_a = True
            os.replace(kb_v2, path)
        return real_reader_cls(path, expected_terms_db_revision=expected_terms_db_revision)

    monkeypatch.setattr(kr_mod, "KnowledgeBaseReader", _reader_with_pre_swap)
    runtime_a = KnowledgeRuntime(kb_path)
    try:
        res_a = runtime_a.query_domain_knowledge(service, "SwapTarget", top_k=1)
        assert swapped_a is True
        assert res_a.knowledge_revision == v2_sha
        assert res_a.source_provenance.source_commit == "commit-open-v2"
        assert res_a.hits[0].source_file == "BinData/v2.json"
    finally:
        runtime_a.close()

    # Window B: atomic os.replace happens right AFTER KnowledgeBaseReader opens v2
    # (before post-open os.stat). Runtime must close the old reader, retry, and
    # converge cleanly on v3 without mixing v2's digest and v3's reader.
    kb_v3 = tmp_path / "knowledge.v3.db"
    create_knowledge_database(
        kb_v3,
        entities=[
            EntitySpec(
                "resonator:swap_target",
                "resonator",
                "BinData/v3.json",
                "3",
                "三版共鸣者",
                "SwapTarget",
                "official_authoritative",
                "v3 gloss",
            )
        ],
        aliases=[],
        contexts=[],
        relations=[],
        terms_db_revision=rev,
        source_provenance=_test_provenance(commit="commit-open-v3", game_version="3.5"),
    )
    v3_sha = hashlib.sha256(kb_v3.read_bytes()).hexdigest()
    assert v3_sha != v2_sha

    swapped_b = False

    def _reader_with_post_swap(path: Path, *, expected_terms_db_revision: str):
        nonlocal swapped_b
        instance = real_reader_cls(
            path, expected_terms_db_revision=expected_terms_db_revision
        )
        if not swapped_b:
            swapped_b = True
            os.replace(kb_v3, path)
        return instance

    monkeypatch.setattr(kr_mod, "KnowledgeBaseReader", _reader_with_post_swap)
    runtime_b = KnowledgeRuntime(kb_path)
    try:
        res_b = runtime_b.query_domain_knowledge(service, "SwapTarget", top_k=1)
        assert swapped_b is True
        assert res_b.knowledge_revision == v3_sha
        assert res_b.source_provenance.source_commit == "commit-open-v3"
        assert res_b.hits[0].source_file == "BinData/v3.json"
    finally:
        runtime_b.close()


def test_knowledge_query_preserves_long_legacy_fields_under_48kib_and_caps_over_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    disable_llm(monkeypatch)
    terms_db = tmp_path / "terms.db"
    kb_path = tmp_path / "knowledge.db"
    rev = _create_terms_db(terms_db, commit="commit-long-alias", game_version="3.5")

    long_alias = "长别名验证" + ("甲" * 135)  # 140 Unicode scalars (> 120)
    long_en = "ExtendedOfficialTitle " + ("Word " * 45).strip()  # > 200 scalars
    create_knowledge_database(
        kb_path,
        entities=[
            EntitySpec(
                "lore:long_alias_entity",
                "lore",
                "BinData/lore/long_alias.json",
                "7001",
                "长别名本体",
                long_en,
                "official_authoritative",
                "Detailed official gloss that stays untouched below 48 KiB.",
            )
        ],
        aliases=[
            AliasSpec(
                "lore:long_alias_entity",
                long_alias,
                "zh",
                "title_alias",
                "official_authoritative",
            )
        ],
        contexts=[],
        relations=[],
        terms_db_revision=rev,
        source_provenance=_test_provenance(commit="commit-long-alias", game_version="3.5"),
    )

    settings = build_settings(tmp_path, terms_db, knowledge_db_path=kb_path)
    store = DeviceStore(settings.device_db_path)
    store.initialize()
    app = create_app(settings, device_store=store)
    _, token = issue_device(store, "k1-long-alias", [SCOPE_META])

    raw_query = f"  {long_alias}  "
    resp = run(
        call(
            app,
            "POST",
            "/v1/knowledge/query",
            json={"query": raw_query, "top_k": 5},
            headers=bearer(token),
        )
    )
    assert resp.status_code == 200, resp.text
    assert len(resp.content) < 48 * 1024
    hits = resp.json()["hits"]
    assert len(hits) == 1
    hit = hits[0]
    assert hit["source_surface"] == long_alias
    assert len(hit["source_surface"]) == 140
    assert hit["en"] == long_en
    spans = hit["match_reason"]["matched_spans"]
    assert spans
    assert [raw_query[sp["start"] : sp["end"]] for sp in spans] == [long_alias]

    # Verify Stage 4 last-resort fallback guarantees <= 48 KiB even when 10 hits
    # have multi-kilobyte legacy fields and zero contexts/relations/gloss.
    from wuwaterm.knowledge_db import (
        KnowledgeMatchReason,
        KnowledgeQueryHit,
        KnowledgeSourceProvenance,
    )
    from wuwaterm.knowledge_runtime import DomainKnowledgeQueryResult
    from wuwaterm_api.app import (
        KNOWLEDGE_QUERY_MAX_RESPONSE_BYTES,
        _build_bounded_knowledge_query_response,
        _knowledge_response_wire_bytes,
    )

    mega_hits = tuple(
        KnowledgeQueryHit(
            entity_id=f"mega:{i}:" + ("🌟" * 200),
            source_surface=f"surf_{i}_" + ("🌟" * 1000),
            zh=f"中_{i}_" + ("🌟" * 1000),
            en=f"En_{i}_" + ('"' * 1000),
            entity_type="type_" + ("🌟" * 200),
            trust_tier="official_authoritative",
            retrieval_channel="lexical_alias",
            score=1.0 - i * 0.01,
            context_gloss="",
            source_file="BinData/" + ("🌟" * 500),
            source_id="SID_" + ("🌟" * 500),
            match_reason=KnowledgeMatchReason(
                primary_channel="lexical_alias",
                channels=("lexical_alias",),
                evidence_kind="surface",
                matched_spans=tuple((k * 2, k * 2 + 1) for k in range(30)),
                graph_boosted=True,
                anchor_entity_ids=tuple(f"anc:{k}:" + ("🌟" * 200) for k in range(15)),
            ),
            contexts=(),
            relations=(),
            lock_eligible=False,
        )
        for i in range(10)
    )
    mega_res = DomainKnowledgeQueryResult(
        knowledge_revision="c" * 64,
        mode_used="lexical",
        source_provenance=KnowledgeSourceProvenance(
            source_profile="🌟" * 500,
            source_commit="🌟" * 500,
            source_game_version="🌟" * 500,
            source_resource_version="🌟" * 500,
            source_changelist="🌟" * 500,
            terms_db_revision=rev,
        ),
        hits=mega_hits,
    )
    bounded_mega = _build_bounded_knowledge_query_response("req-mega", mega_res)
    assert len(bounded_mega.hits) == 10
    assert _knowledge_response_wire_bytes(bounded_mega) <= KNOWLEDGE_QUERY_MAX_RESPONSE_BYTES


def test_knowledge_batch_evidence_sql_vm_steps_stay_bounded_at_100x_volume(
    tmp_path: Path,
):
    from wuwaterm.knowledge_db import KnowledgeBaseReader

    rev = "e" * 64

    def _measure_for_volume(n_rows: int) -> tuple[int, int, int, int, tuple, tuple]:
        kb_file = tmp_path / f"kb_{n_rows}.db"
        entities = [
            EntitySpec("resonator:e0", "resonator", "f0", "0", "共鸣者零", "UnitZero"),
            EntitySpec("resonator:e1", "resonator", "f1", "1", "共鸣者一", "UnitOne"),
            *(
                EntitySpec(
                    f"item:t{j:04d}",
                    "item",
                    "fi",
                    str(j),
                    f"物品{j:04d}",
                    f"Item{j:04d}",
                    "official_derived",
                )
                for j in range(n_rows)
            ),
        ]
        contexts = [
            *(
                ContextSpec(
                    "resonator:e0",
                    f"ctx_{j:04d}",
                    "f0",
                    f"k_{j:04d}",
                    f"中文片段{j}",
                    f"English snippet {j}",
                )
                for j in range(n_rows)
            ),
            ContextSpec("resonator:e1", "profile", "f1", "k_e1", "简介", "Profile"),
        ]
        relations = [
            *(
                RelationSpec(
                    "resonator:e0",
                    "uses_item",
                    f"item:t{j:04d}",
                    "f0",
                    f"ev_out_{j:04d}",
                )
                for j in range(n_rows)
            ),
            *(
                RelationSpec(
                    f"item:t{j:04d}",
                    "linked_to",
                    "resonator:e0",
                    "fi",
                    f"ev_in_{j:04d}",
                )
                for j in range(n_rows)
            ),
            RelationSpec("resonator:e1", "uses_item", "item:t0000", "f1", "ev_e1"),
        ]
        create_knowledge_database(
            kb_file,
            entities=entities,
            aliases=[],
            contexts=contexts,
            relations=relations,
            terms_db_revision=rev,
            source_provenance=_test_provenance(commit="commit-scale", game_version="3.5"),
        )
        with KnowledgeBaseReader(kb_file, expected_terms_db_revision=rev) as reader:
            traced: list[str] = []
            steps = 0

            def _progress() -> int:
                nonlocal steps
                steps += 1
                return 0

            reader._conn.set_trace_callback(traced.append)
            reader._conn.set_progress_handler(_progress, 1)

            traced.clear()
            steps = 0
            ctxs = reader.load_contexts_batch(["resonator:e0", "resonator:e1"])
            ctx_steps = steps
            ctx_sql_count = len([s for s in traced if "kb_contexts" in s])

            traced.clear()
            steps = 0
            rels = reader.load_relations_batch(["resonator:e0", "resonator:e1"])
            rel_steps = steps
            rel_sql_count = len([s for s in traced if "kb_relations" in s])

            # Verify incoming-only entity with 25 vs 2,500 incoming relations is also O(1).
            return (
                ctx_sql_count,
                ctx_steps,
                rel_sql_count,
                rel_steps,
                ctxs["resonator:e0"],
                rels["resonator:e0"],
            )

    ctx_q_25, ctx_s_25, rel_q_25, rel_s_25, ctx_25, rel_25 = _measure_for_volume(25)
    ctx_q_2500, ctx_s_2500, rel_q_2500, rel_s_2500, ctx_2500, rel_2500 = _measure_for_volume(2500)

    assert ctx_q_25 == 1 and ctx_q_2500 == 1
    assert rel_q_25 == 1 and rel_q_2500 == 1
    # 100x more per-entity rows must NOT cause linear VM step explosion.
    assert ctx_s_2500 <= ctx_s_25 * 2, (ctx_s_25, ctx_s_2500)
    assert rel_s_2500 <= rel_s_25 * 2, (rel_s_25, rel_s_2500)
    assert ctx_25 == ctx_2500
    assert rel_25 == rel_2500


def test_knowledge_runtime_skips_full_file_hash_on_revision_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    import wuwaterm.knowledge_runtime as kr_mod
    from wuwaterm.knowledge_runtime import KnowledgeRuntime, KnowledgeUnavailableError

    terms_db = tmp_path / "terms.db"
    rev = _create_terms_db(terms_db, commit="commit-live", game_version="3.5")
    stale_rev = "f" * 64
    assert stale_rev != rev

    kb_path = tmp_path / "knowledge.db"
    _create_knowledge_db(kb_path, terms_db_revision=stale_rev)

    hash_calls = 0
    real_hash = kr_mod._file_sha256_and_stat

    def _counted_hash(path: Path):
        nonlocal hash_calls
        hash_calls += 1
        return real_hash(path)

    monkeypatch.setattr(kr_mod, "_file_sha256_and_stat", _counted_hash)

    service = TermService(terms_db)
    runtime = KnowledgeRuntime(kb_path)
    try:
        for _ in range(3):
            st = runtime.status(service)
            assert st.available is False
            assert st.reason == "revision_mismatch"
            assert runtime.query_candidates(service, "夜归") == ()
            with pytest.raises(KnowledgeUnavailableError):
                runtime.query_domain_knowledge(service, "夜归")
        assert hash_calls == 0
    finally:
        runtime.close()


def test_knowledge_query_abstention_reasons_and_translation_zero_injection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    terms_db = tmp_path / "terms.db"
    kb_path = tmp_path / "knowledge.db"
    rev = _create_terms_db(terms_db, commit="commit-abstain", game_version="3.7")
    _create_knowledge_db(
        kb_path,
        terms_db_revision=rev,
        commit="commit-abstain",
        game_version="3.7",
        extra_entities=(
            EntitySpec(
                "weapon:discord",
                "weapon",
                "BinData/weapon.json",
                "21010024",
                "异响空灵",
                "Discord",
                "official_authoritative",
                "Four-star broadblade granting Concerto Energy.",
            ),
            EntitySpec(
                "term:echo_convergent",
                "term",
                "BinData/term.json",
                "141205",
                "回声",
                "Convergent",
                "official_authoritative",
                "记录于数据坞中的回声机制。",
            ),
        ),
    )

    captured: list[dict] = []
    app, store, _ = _mock_llm_app(
        tmp_path,
        terms_db,
        monkeypatch,
        knowledge_db=kb_path,
        captured_payloads=captured,
    )
    _, meta_token = issue_device(store, "abstain-meta", [SCOPE_META])
    _, tr_token = issue_device(store, "abstain-tr", [SCOPE_TRANSLATE])

    # 1. matched
    r_match = run(
        call(
            app,
            "POST",
            "/v1/knowledge/query",
            json={"query": "夜归冷凝", "top_k": 5},
            headers=bearer(meta_token),
        )
    )
    assert r_match.status_code == 200
    b_match = r_match.json()
    assert b_match["abstained"] is False
    assert b_match["decision_reason"] == "matched"
    assert len(b_match["hits"]) >= 2

    # 2. no_candidates
    r_none = run(
        call(
            app,
            "POST",
            "/v1/knowledge/query",
            json={"query": "CompletelyUnknownZzz", "top_k": 5},
            headers=bearer(meta_token),
        )
    )
    assert r_none.status_code == 200
    b_none = r_none.json()
    assert b_none["hits"] == []
    assert b_none["abstained"] is True
    assert b_none["decision_reason"] == "no_candidates"

    # 3. homograph_suppressed (English brand + 2-char CJK ordinary word)
    for homograph_q in (
        "Hop into the Discord voice call in five minutes.",
        "刚交房的毛坯房里空荡荡的，说话回声特别大。",
    ):
        r_homo = run(
            call(
                app,
                "POST",
                "/v1/knowledge/query",
                json={"query": homograph_q, "top_k": 5},
                headers=bearer(meta_token),
            )
        )
        assert r_homo.status_code == 200
        b_homo = r_homo.json()
        assert b_homo["hits"] == []
        assert b_homo["abstained"] is True
        assert b_homo["decision_reason"] == "homograph_suppressed", b_homo

    # 4. below_evidence_threshold (single-probe gloss hit)
    r_weak = run(
        call(
            app,
            "POST",
            "/v1/knowledge/query",
            json={"query": "数据坞吸收率是不是固定百分百掉金？", "top_k": 5},
            headers=bearer(meta_token),
        )
    )
    assert r_weak.status_code == 200
    b_weak = r_weak.json()
    assert b_weak["hits"] == []
    assert b_weak["abstained"] is True
    assert b_weak["decision_reason"] == "below_evidence_threshold"

    # 5. POST /v1/translations keeps exact 5 default keys and injects 0 KB candidates on abstain.
    tr_resp = run(
        call(
            app,
            "POST",
            "/v1/translations",
            json={"text": "Hop into the Discord voice call in five minutes."},
            headers=bearer(tr_token),
        )
    )
    assert tr_resp.status_code == 200
    assert set(tr_resp.json()) == _TRANSLATION_EXACT_5_KEYS
    assert len(captured) == 1
    assert DOMAIN_KNOWLEDGE_HEADER not in captured[0]["messages"][0]["content"]
