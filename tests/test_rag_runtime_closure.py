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
from typing import Any

import httpx
import pytest

from tests.test_api import (
    _META_EXACT_11_KEYS,
    _TRANSLATION_EXACT_5_KEYS,
    bearer,
    build_settings,
    disable_llm,
    issue_device,
    run,
)

from tests.conftest import (
    get,
    make_knowledge_db,
    make_terms_db,
    post,
    provenance,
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
from wuwaterm.knowledge_builder import (
    AliasSpec,
    ContextSpec,
    EntitySpec,
    RelationSpec,
    create_knowledge_database,
)
from wuwaterm.lookup import TermService
from wuwaterm.models import TermRecord
from wuwaterm.protected_text import ProtectedText
from wuwaterm.sentence import SentenceTranslator
from wuwaterm.translation_plan import DOMAIN_KNOWLEDGE_HEADER
from wuwaterm_api.app import create_app
from wuwaterm_api.auth import SCOPE_META, SCOPE_TRANSLATE, DeviceStore
from wuwaterm_api.settings import ApiSettings


def _test_provenance(
    commit: str = "commit-v1", game_version: str = "2.4"
) -> Any:
    return provenance(commit, game_version)


def _enable_llm(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WUWATERM_OPENAI_BASE_URL", "http://127.0.0.1:4000/v1")
    monkeypatch.setenv("WUWATERM_OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("WUWATERM_OPENAI_MODEL", "test-model")


TERMS_RECORDS = (
    TermRecord("resonator", "fixture", "101", "Role_101", "今汐", "Jinhsi"),
    TermRecord("echo", "fixture", "102", "Echo_102", "声骸", "Echo"),
    TermRecord("location", "fixture", "103", "Area_103", "黑海岸", "Black Shores"),
)

KB_ENTITIES = (
    EntitySpec("element:glacio", "element", "BinData/element.json", "1", "冷凝", "Glacio", "official_authoritative", "Ice-aligned Resonator damage attribute."),
    EntitySpec("faction:midnight_rangers", "faction", "BinData/faction.json", "2", "夜归", "Midnight Rangers", "official_authoritative", "Huanglong military defense corps."),
    EntitySpec("resonator:camellya", "resonator", "BinData/role/camellya.json", "1603", "椿", "Camellya", "official_authoritative", "Black Shores Bloom Bearer resonator."),
    EntitySpec("resonator:encore", "resonator", "BinData/role/encore.json", "1203", "安可", "Encore", "official_authoritative", "Black Shores Fusion resonator."),
    EntitySpec("mechanic:echo_system", "mechanic", "BinData/echo.json", "3001", "声骸系统", "Echo", "official_derived", "Equipable Tacet Discord echo system."),
    EntitySpec("location:black_shores", "location", "BinData/area.json", "103", "黑海岸", "Black Shores", "official_authoritative", "Secretive island organization."),
)

KB_ALIASES = (
    AliasSpec("faction:midnight_rangers", "夜归军", "zh", "short_alias", "official_derived"),
    AliasSpec("resonator:camellya", "椿", "zh", "canonical", "official_authoritative"),
    AliasSpec("resonator:encore", "Encore", "en", "canonical", "official_authoritative"),
    AliasSpec("mechanic:echo_system", "Echo", "en", "canonical", "official_derived"),
)

KB_RELATIONS = (
    RelationSpec("resonator:camellya", "belongs_to", "location:black_shores", "BinData/role/camellya.json", "Role_1603_Faction"),
)


def _create_terms_db(
    db_path: Path,
    *,
    extra_records: tuple[TermRecord, ...] = (),
    commit: str = "commit-v1",
    game_version: str = "2.4",
) -> str:
    return make_terms_db(
        db_path,
        records=(*TERMS_RECORDS, *extra_records),
        commit=commit,
        game_version=game_version,
    )


def _create_knowledge_db(
    kb_path: Path,
    *,
    terms_db_revision: str,
    commit: str = "commit-v1",
    game_version: str = "2.4",
    extra_entities: tuple[EntitySpec, ...] = (),
) -> None:
    make_knowledge_db(
        kb_path,
        terms_db_revision=terms_db_revision,
        entities=(*KB_ENTITIES, *extra_entities),
        aliases=KB_ALIASES,
        relations=KB_RELATIONS,
        commit=commit,
        game_version=game_version,
    )


def _kb_app(
    tmp_path: Path,
    terms_db: Path,
    kb_path: Path,
    *,
    name: str = "meta reader",
):
    settings = build_settings(tmp_path, terms_db, knowledge_db_path=kb_path)
    store = DeviceStore(settings.device_db_path)
    store.initialize()
    app = create_app(settings, device_store=store)
    _, token = issue_device(store, name, [SCOPE_META])
    return app, token


def _assert_kb_capability(app: Any, token: str, *, expected: bool) -> None:
    caps_resp = get(app, "/v1/capabilities", token=token)
    assert caps_resp.status_code == 200
    caps_list = caps_resp.json()["capabilities"]
    meta_resp = get(app, "/v1/meta", headers={**bearer(token), "X-WuwaTerm-Meta-Features": "capabilities-v1"})
    assert meta_resp.status_code == 200
    assert meta_resp.json()["capabilities"] == caps_list
    assert (CAPABILITY_KNOWLEDGE_RETRIEVAL in caps_list) is expected


def _mock_llm_app(
    tmp_path: Path,
    terms_db: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    knowledge_db: Path | None = None,
    captured_payloads: list[dict] | None = None,
    response_fn=None,
):
    """Serve `/v1` against a mock model, recording every payload it received."""
    for name, value in (
        ("WUWATERM_OPENAI_BASE_URL", "http://127.0.0.1:4000/v1"),
        ("WUWATERM_OPENAI_API_KEY", "test-key"),
        ("WUWATERM_OPENAI_MODEL", "test-model"),
    ):
        monkeypatch.setenv(name, value)
    seen = captured_payloads if captured_payloads is not None else []

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        seen.append(payload)
        user_message = payload["messages"][1]["content"]
        content = response_fn(payload) if response_fn is not None else user_message
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    settings = build_settings(
        tmp_path, terms_db, knowledge_db_path=knowledge_db, max_body_bytes=64 * 1024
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
    monkeypatch.setenv("WUWATERM_DB_PATH", str(tmp_path / "data" / "terms.db"))
    monkeypatch.delenv("WUWATERM_API_KNOWLEDGE_DB_PATH", raising=False)
    # Unset turns the companion database on beside the dictionary: a missing
    # file then degrades in KnowledgeRuntime instead of blocking startup.
    assert ApiSettings.from_env().knowledge_db_path == (
        tmp_path / "data" / "knowledge.db"
    )

    # An explicitly empty value, or an off spelling in any case, keeps the
    # dictionary-only choice an existing .env may already carry.
    for disabled in ("", "   ", "off", "OFF", "none", "None", "disabled", "DISABLED"):
        monkeypatch.setenv("WUWATERM_API_KNOWLEDGE_DB_PATH", disabled)
        assert ApiSettings.from_env().knowledge_db_path is None, disabled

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
    ready = get(app, "/readyz")
    assert ready.status_code == 200

    caps = get(app, "/v1/capabilities", token=meta_token)
    assert caps.status_code == 200
    assert CAPABILITY_KNOWLEDGE_RETRIEVAL not in caps.json()["capabilities"]

    query_resp = post(app, "/v1/knowledge/query", {"query": "夜归冷凝"}, token=meta_token)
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
    default_meta = get(app, "/v1/meta", token=meta_token)
    assert default_meta.status_code == 200
    assert set(default_meta.json()) == _META_EXACT_11_KEYS

    # /v1/capabilities and opt-in /v1/meta both advertise knowledge-retrieval-v1.
    caps_resp = get(app, "/v1/capabilities", token=meta_token)
    assert caps_resp.status_code == 200
    caps_list = caps_resp.json()["capabilities"]
    assert CAPABILITY_KNOWLEDGE_RETRIEVAL in caps_list
    assert len(caps_list) <= 32
    assert all(re.fullmatch(r"^[a-z0-9][a-z0-9.-]{0,63}$", item) for item in caps_list)

    optin_meta = get(app, "/v1/meta", headers={**bearer(meta_token), "X-WuwaTerm-Meta-Features": "capabilities-v1"})
    assert optin_meta.status_code == 200
    assert optin_meta.json()["capabilities"] == caps_list

    # Scope enforcement: translate-only token is rejected with 403.
    forbidden = post(app, "/v1/knowledge/query", {"query": "夜归"}, token=translate_only_token)
    assert forbidden.status_code == 403
    assert forbidden.json()["error"]["code"] == "forbidden"

    # Successful lexical knowledge query + category filter + strict lock_eligible=False.
    ok_resp = post(app, "/v1/knowledge/query", {"query": "夜归冷凝", "top_k": 5, "mode": "lexical"}, token=meta_token)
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

    filtered_resp = post(
        app,
        "/v1/knowledge/query",
        {"query": "夜归冷凝", "top_k": 5, "categories": ["element"]},
        token=meta_token,
    )
    assert filtered_resp.status_code == 200
    filtered_hits = filtered_resp.json()["hits"]
    assert len(filtered_hits) == 1
    assert filtered_hits[0]["entity_type"] == "element"
    assert filtered_hits[0]["en"] == "Glacio"

    # Hybrid mode fails closed with 400 invalid_request while hybrid-rag-v1 is absent.
    hybrid_resp = post(app, "/v1/knowledge/query", {"query": "夜归", "mode": "hybrid"}, token=meta_token)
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

    caps_drift = get(app, "/v1/capabilities", token=meta_token)
    assert caps_drift.status_code == 200
    assert CAPABILITY_KNOWLEDGE_RETRIEVAL not in caps_drift.json()["capabilities"]

    meta_drift = get(app, "/v1/meta", headers={**bearer(meta_token), "X-WuwaTerm-Meta-Features": "capabilities-v1"})
    assert CAPABILITY_KNOWLEDGE_RETRIEVAL not in meta_drift.json()["capabilities"]

    query_drift = post(app, "/v1/knowledge/query", {"query": "夜归"}, token=meta_token)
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
    caps_restored = get(app, "/v1/capabilities", token=meta_token)
    assert CAPABILITY_KNOWLEDGE_RETRIEVAL in caps_restored.json()["capabilities"]

    query_restored = post(app, "/v1/knowledge/query", {"query": "黎那汐塔"}, token=meta_token)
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

    # 1. Baseline without knowledge_db_path: prompt and request identity are byte-for-byte identical.
    base_captured: list[dict] = []
    app_no_kb, store_no_kb, _ = _mock_llm_app(
        tmp_path / "no_kb",
        terms_db,
        monkeypatch,
        knowledge_db=None,
        captured_payloads=base_captured,
    )
    _, token_no_kb = issue_device(store_no_kb, "tg-no-kb")

    resp_no_kb = post(
        app_no_kb,
        "/v1/translations",
        {
            "to": "en",
            "protected": {
                "visible_segments": ["", "夜归", "释放了", "冷凝", "技能。"],
                "structures": [{"visible_context": ""}] * 4,
            },
        },
        token=token_no_kb,
    )
    assert resp_no_kb.status_code == 200, resp_no_kb.text
    assert len(base_captured) == 1
    assert DOMAIN_KNOWLEDGE_HEADER not in base_captured[0]["messages"][0]["content"]

    # Verify plan_translation request identity is byte-identical when knowledge_db_path=None.
    tr_a = SentenceTranslator(terms_db)
    tr_b = SentenceTranslator(terms_db, knowledge_db_path=None)
    policy_a = tr_a.request_policy(to_chinese=False)
    policy_b = tr_b.request_policy(to_chinese=False)
    _, plan_a = tr_a.plan_translation("夜归释放了冷凝技能。", to_chinese=False)
    _, plan_b = tr_b.plan_translation("夜归释放了冷凝技能。", to_chinese=False)
    assert plan_a is not None and plan_b is not None
    assert tr_a.build_request_spec(plan_a, policy=policy_a).request_identity() == (
        tr_b.build_request_spec(plan_b, policy=policy_b).request_identity()
    )
    assert tr_a.build_request_spec(plan_a, policy=policy_a).messages == (
        tr_b.build_request_spec(plan_b, policy=policy_b).messages
    )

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

    prot_resp = post(
        app_kb,
        "/v1/translations",
        {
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
        token=token_kb,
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
    # Soft KB never creates term placeholders in Locked terms. A request with
    # no hard locks renders no ``Locked terms:`` block at all.
    locked_section = (
        sys_prompt.split("Locked terms:\n", 1)[1].split("\n", 1)[0]
        if "Locked terms:\n" in sys_prompt
        else ""
    )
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
        resp = post(app_kb, "/v1/translations", body_case, token=token_kb)
        assert resp.status_code == 200, (body_case, resp.text)
        assert len(kb_captured) == before_count + 1
        prompt = kb_captured[-1]["messages"][0]["content"]
        assert DOMAIN_KNOWLEDGE_HEADER not in prompt, (body_case, prompt)
        assert "Camellya" not in prompt
        assert "安可" not in prompt

    # 4. retrieval_mode="off" disables KB retrieval even when KB is mounted;
    # retrieval_mode="lexical" works when mounted and fails closed when unmounted;
    # retrieval_mode="hybrid" always fails closed with 400 invalid_request.
    off_resp = post(
        app_kb,
        "/v1/translations",
        {
            "to": "en",
            "context": {"retrieval_mode": "off"},
            "protected": {
                "visible_segments": ["", "夜归", "释放了冷凝。"],
                "structures": [{"visible_context": ""}, {"visible_context": ""}],
            },
        },
        token=token_kb,
    )
    assert off_resp.status_code == 200, off_resp.text
    assert DOMAIN_KNOWLEDGE_HEADER not in kb_captured[-1]["messages"][0]["content"]

    lex_resp = post(
        app_kb,
        "/v1/translations",
        {"text": "夜归释放了冷凝技能。", "context": {"retrieval_mode": "lexical"}},
        token=token_kb,
    )
    assert lex_resp.status_code == 200, lex_resp.text
    assert set(lex_resp.json()) == _TRANSLATION_EXACT_5_KEYS
    assert DOMAIN_KNOWLEDGE_HEADER in kb_captured[-1]["messages"][0]["content"]

    hybrid_rejected = post(
        app_kb,
        "/v1/translations",
        {"text": "夜归释放了冷凝技能。", "context": {"retrieval_mode": "hybrid"}},
        token=token_kb,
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
    v1_meta = get(app_v1, "/v1/meta", token=web_token_v1)
    assert v1_meta.status_code == 200
    assert set(v1_meta.json()) == _META_EXACT_11_KEYS

    v1_dict = get(app_v1, "/v1/dictionary", token=win_token_v1)
    assert v1_dict.status_code == 200
    assert v1_dict.json()["revision"] == rev1

    v1_caps = get(app_v1, "/v1/capabilities", token=win_token_v1)
    assert CAPABILITY_KNOWLEDGE_RETRIEVAL not in v1_caps.json()["capabilities"]

    v1_kb = post(app_v1, "/v1/knowledge/query", {"query": "夜归冷凝"}, token=win_token_v1)
    assert v1_kb.status_code == 503
    assert v1_kb.json()["error"]["code"] == ERROR_KNOWLEDGE_UNAVAILABLE

    v1_web_tr = post(app_v1, "/v1/translations", web_translate_req, token=web_token_v1)
    assert v1_web_tr.status_code == 200
    assert set(v1_web_tr.json()) == _TRANSLATION_EXACT_5_KEYS

    v1_win_tr = post(app_v1, "/v1/translations", win_translate_req, token=win_token_v1)
    assert v1_win_tr.status_code == 200
    assert set(v1_win_tr.json()) == _TRANSLATION_EXACT_5_KEYS

    v1_tg_tr = post(app_v1, "/v1/translations", tg_protected_req, token=tg_token_v1)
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
    v2_meta = get(app_v2, "/v1/meta", token=web_token_v2)
    assert v2_meta.status_code == 200
    assert set(v2_meta.json()) == _META_EXACT_11_KEYS
    assert v2_meta.json()["source_game_version"] == "2.5"

    # Windows observes new dictionary_revision + knowledge-retrieval-v1 automatically.
    v2_dict = get(app_v2, "/v1/dictionary", token=win_token_v2)
    assert v2_dict.status_code == 200
    assert v2_dict.json()["revision"] == rev2
    assert v2_dict.json()["revision"] != rev1

    v2_caps = get(app_v2, "/v1/capabilities", token=win_token_v2)
    assert CAPABILITY_KNOWLEDGE_RETRIEVAL in v2_caps.json()["capabilities"]

    v2_kb = post(app_v2, "/v1/knowledge/query", {"query": "夜归冷凝"}, token=win_token_v2)
    assert v2_kb.status_code == 200
    assert any(hit["en"] == "Midnight Rangers" for hit in v2_kb.json()["hits"])
    assert all(hit["lock_eligible"] is False for hit in v2_kb.json()["hits"])

    # Exact same unchanged Web / Windows / Telegram translation requests now automatically
    # receive soft RAG background in plain, context, and protected-HTML flows.
    v2_web_tr = post(app_v2, "/v1/translations", web_translate_req, token=web_token_v2)
    assert v2_web_tr.status_code == 200
    assert set(v2_web_tr.json()) == _TRANSLATION_EXACT_5_KEYS

    v2_win_tr = post(app_v2, "/v1/translations", win_translate_req, token=win_token_v2)
    assert v2_win_tr.status_code == 200
    assert set(v2_win_tr.json()) == _TRANSLATION_EXACT_5_KEYS

    v2_tg_tr = post(app_v2, "/v1/translations", tg_protected_req, token=tg_token_v2)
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

    app, token = _kb_app(tmp_path, terms_db, kb_path)

    # Alias-channel hit past 39 higher-ranked distractors with top_k=1.
    resp = post(app, "/v1/knowledge/query", {"query": "星环共鸣", "top_k": 1, "categories": ["boss"]}, token=token)
    assert resp.status_code == 200, resp.text
    hits = resp.json()["hits"]
    assert len(hits) == 1
    assert hits[0]["entity_id"] == target_id
    assert hits[0]["entity_type"] == "boss"
    assert hits[0]["en"] == "Astral Ring Resonant"
    assert hits[0]["lock_eligible"] is False

    # FTS5-channel gloss/surface match past 39 distractors with top_k=1.
    fts_resp = post(
        app, "/v1/knowledge/query", {"query": "Ring Resonant", "top_k": 1, "categories": ["boss"]}, token=token,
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

    # 1. Missing required retrieval table (`kb_aliases` dropped): rejected at open/status.
    broken_dir = tmp_path / "missing_table_case"
    broken_dir.mkdir()
    broken_kb = broken_dir / "knowledge.db"
    _create_knowledge_db(broken_kb, terms_db_revision=rev)
    with closing(sqlite3.connect(broken_kb)) as conn:
        conn.execute("DROP TABLE kb_aliases")
        conn.commit()

    broken_app, broken_token = _kb_app(broken_dir, terms_db, broken_kb)
    assert broken_app.state.knowledge_runtime.status(broken_app.state.term_service).available is False
    _assert_kb_capability(broken_app, broken_token, expected=False)
    broken_query = post(broken_app, "/v1/knowledge/query", {"query": "夜归"}, token=broken_token)
    assert broken_query.status_code == 503
    assert broken_query.json()["error"]["code"] == ERROR_KNOWLEDGE_UNAVAILABLE

    # 2. Runtime SQLite query error closes reader and withdraws capability until file changes.
    live_dir = tmp_path / "query_error_case"
    live_dir.mkdir()
    live_kb = live_dir / "knowledge.db"
    _create_knowledge_db(live_kb, terms_db_revision=rev)

    live_app, live_token = _kb_app(live_dir, terms_db, live_kb)
    _assert_kb_capability(live_app, live_token, expected=True)

    cached_reader = live_app.state.knowledge_runtime._reader
    assert cached_reader is not None
    monkeypatch.setattr(cached_reader, "query_with_evidence", lambda *a, **kw: (_ for _ in ()).throw(sqlite3.DatabaseError("simulated corrupt b-tree")))

    failed_query = post(live_app, "/v1/knowledge/query", {"query": "夜归"}, token=live_token)
    assert failed_query.status_code == 503
    assert failed_query.json()["error"]["code"] == ERROR_KNOWLEDGE_UNAVAILABLE
    assert live_app.state.knowledge_runtime.status(live_app.state.term_service).available is False
    _assert_kb_capability(live_app, live_token, expected=False)

    # Replacing knowledge.db with a fresh valid file restores capability.
    _create_knowledge_db(
        live_kb,
        terms_db_revision=rev,
        extra_entities=(
            EntitySpec("location:septimont", "location", "BinData/area.json", "299", "七丘", "Septimont", "official_authoritative", "Arena city-state."),
        ),
    )
    _assert_kb_capability(live_app, live_token, expected=True)
    recovered_query = post(live_app, "/v1/knowledge/query", {"query": "七丘"}, token=live_token)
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
    caps_before = get(app, "/v1/capabilities", token=token)
    assert CAPABILITY_KNOWLEDGE_RETRIEVAL in caps_before.json()["capabilities"]
    query_before = post(app, "/v1/knowledge/query", {"query": "夜归"}, token=token)
    assert query_before.status_code == 200

    # Failure triggered through the translation path withdraws capability & query immediately.
    cached_reader = app.state.knowledge_runtime._reader
    assert cached_reader is not None

    def _boom(*_args, **_kwargs):
        raise sqlite3.DatabaseError("simulated corrupt b-tree on translate")

    monkeypatch.setattr(cached_reader, "query", _boom)

    tr_resp = post(app, "/v1/translations", {"text": "夜归与守岸人正在调查今州。", "direction": "zh2en"}, token=token)
    assert tr_resp.status_code == 200, tr_resp.text

    caps_after = get(app, "/v1/capabilities", token=token)
    assert CAPABILITY_KNOWLEDGE_RETRIEVAL not in caps_after.json()["capabilities"]
    query_after = post(app, "/v1/knowledge/query", {"query": "夜归"}, token=token)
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
    caps_recovered = get(app, "/v1/capabilities", token=token)
    assert CAPABILITY_KNOWLEDGE_RETRIEVAL in caps_recovered.json()["capabilities"]
    query_recovered = post(app, "/v1/knowledge/query", {"query": "七丘"}, token=token)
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
        "graph_anchor_count",
        "requires_domain_context",
    ]

    disable_llm(monkeypatch)
    terms_db = tmp_path / "terms.db"
    kb_path = tmp_path / "knowledge.db"
    rev = _create_terms_db(terms_db, commit="commit-k1", game_version="3.1")

    entities = [
        EntitySpec("location:black_shores", "location", "BinData/area.json", "103", "黑海岸", "Black Shores", "official_authoritative", "Secretive island organization."),
        EntitySpec("resonator:camellya", "resonator", "BinData/role/camellya.json", "1603", "椿华", "Camellya", "official_authoritative", "Bloom Bearer of the Black Shores."),
        EntitySpec("faction:midnight_rangers", "faction", "BinData/faction.json", "2", "夜归", "Midnight Rangers", "official_authoritative", "Huanglong frontier defense legion."),
        EntitySpec("weapon:broadblade", "weapon", "BinData/weapon.json", "401", "苍鳞千嶂", "Verdant Summit", "official_authoritative", "Signature broadblade of the vanguard general."),
        EntitySpec("element:glacio", "element", "BinData/element.json", "1", "冷凝", "Glacio", "official_authoritative", "Crystalline frost resonance attribute."),
        EntitySpec("lore:starlight_archive", "lore", "BinData/lore.json", "901", "星辉秘录", "Starlight Archive", "official_derived", "Ancient celestial observatory chronicle about nebula resonance."),
    ]
    aliases = [
        AliasSpec("faction:midnight_rangers", "夜归", "zh", "canonical", "official_authoritative"),
        AliasSpec("location:black_shores", "黑海岸", "zh", "canonical", "official_authoritative"),
        AliasSpec("element:glacio", "Glacio", "en", "canonical", "official_authoritative"),
    ]
    relations = [
        RelationSpec("resonator:camellya", "belongs_to", "location:black_shores", "BinData/role/camellya.json", "Role_1603_Faction"),
        RelationSpec("weapon:broadblade", "used_by_faction", "faction:midnight_rangers", "BinData/weapon.json", "Wpn_401_Faction"),
    ]
    create_knowledge_database(
        kb_path, entities=entities, aliases=aliases, contexts=[], relations=relations,
        terms_db_revision=rev, source_provenance=_test_provenance(commit="commit-k1", game_version="3.1"),
    )

    app, token = _kb_app(tmp_path, terms_db, kb_path, name="k1-meta")

    # 1. Mixed CJK + English + emoji + leading whitespace + multi-channel + graph boost isolation.
    raw_query = "  \t🌟 黑海岸 Camellya 夜归 Glacio  "
    resp = post(app, "/v1/knowledge/query", {"query": raw_query, "top_k": 10}, token=token)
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
    gloss_resp = post(app, "/v1/knowledge/query", {"query": gloss_query, "top_k": 5}, token=token)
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

    entities = [
        EntitySpec(f"resonator:e{i}", "resonator", f"BinData/role/e{i}.json", str(100 + i), f"共鸣者{i}号", f"ResonatorUnit{i}", "official_authoritative", f"Unit {i} gloss.")
        for i in range(5)
    ] + [
        EntitySpec(f"item:rel{j:02d}", "item", "BinData/item.json", str(2000 + j), f"关联物品{j:02d}", f"RelatedItem{j:02d}", "official_derived", "")
        for j in range(25)
    ]

    long_zh, long_en = "甲" * 200, "E" * 400
    short_zh, short_en = "乙" * 160, "A" * 320

    contexts = [
        ContextSpec("resonator:e0", "01_long", "BinData/role/e0.json", "k_000", long_zh, long_en),
        ContextSpec("resonator:e0", "02_exact", "BinData/role/e0.json", "k_001", short_zh, short_en),
        *(ContextSpec("resonator:e0", f"03_extra_{k:02d}", "BinData/role/e0.json", f"k_{k + 2:03d}", f"多余中文{k}", f"Extra English {k}") for k in range(23)),
        *(ContextSpec(f"resonator:e{i}", "profile", f"BinData/role/e{i}.json", f"p_{i}", f"角色{i}简介", f"Profile for unit {i}") for i in range(1, 4)),
    ]

    relations = [
        *(RelationSpec("resonator:e0", "uses_item", f"item:rel{j:02d}", "BinData/role/e0.json", f"ev_out_{j:02d}") for j in range(12)),
        *(RelationSpec(f"item:rel{j:02d}", "referenced_by", "resonator:e0", "BinData/item.json", f"ev_in_{j:02d}") for j in range(12, 25)),
        RelationSpec("resonator:e1", "equips", "item:rel00", "BinData/role/e1.json", "ev_e1_out"),
        RelationSpec("item:rel01", "belongs_to_unit", "resonator:e1", "BinData/item.json", "ev_e1_in"),
        RelationSpec("resonator:e2", "equips", "item:rel02", "BinData/role/e2.json", "ev_e2_out"),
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

        # (d) Translation candidate retrieval executes 0 kb_contexts/kb_relations queries.
        traced_sql.clear()
        tr_cands = runtime.query_candidates_with_revision(
            service, "ResonatorUnit0 ResonatorUnit1"
        ).candidates
        assert len(tr_cands) >= 2
        assert not [s for s in traced_sql if "kb_contexts" in s or "kb_relations" in s]
    finally:
        runtime.close()


def _make_synthetic_query_result(
    terms_rev: str,
    *,
    prefix: str,
    gloss_fn: Any,
    with_evidence: bool = True,
    emoji_mult: int = 0,
    kb_rev: str = "a" * 64,
):
    from wuwaterm.knowledge_db import (
        KnowledgeContextSnippet,
        KnowledgeMatchReason,
        KnowledgeQueryHit,
        KnowledgeRelationEvidence,
        KnowledgeSourceProvenance,
    )
    from wuwaterm.knowledge_runtime import DomainKnowledgeQueryResult

    hits = tuple(
        KnowledgeQueryHit(
            entity_id=f"{prefix}:{i}:" + ("🌟" * (40 * emoji_mult) if emoji_mult else ""),
            source_surface=f"s{i}_" + ("🌟" * (120 * emoji_mult) if emoji_mult else f"Unit{i:02d}"),
            zh=f"中{i}_" + ("🌟" * (120 * emoji_mult) if emoji_mult else f"单位{i:02d}"),
            en=f"En{i}_" + ('"' * (200 * emoji_mult) if emoji_mult else f"Unit{i:02d}"),
            entity_type="resonator_" + ("🌟" * (20 * emoji_mult) if emoji_mult else "base"),
            trust_tier="official_authoritative",
            retrieval_channel="lexical_alias",
            score=1.0 - i * 0.01,
            context_gloss=gloss_fn(i),
            source_file="BinData/" + ("🌟" * (80 * emoji_mult) if emoji_mult else f"role/s_{i}.json"),
            source_id=f"ID_{i}_" + ("🌟" * (40 * emoji_mult) if emoji_mult else str(i)),
            match_reason=KnowledgeMatchReason(
                primary_channel="lexical_alias",
                channels=("lexical_alias", "short_ngram", "fts5_trigram") if with_evidence else ("lexical_alias",),
                evidence_kind="surface",
                matched_spans=tuple((k * 2, k * 2 + 1) for k in range(20 if emoji_mult == 1 else 30)) if emoji_mult else ((0, 12),),
                graph_boosted=bool(emoji_mult),
                anchor_entity_ids=tuple(f"anc:{k}:" + ("🌟" * (40 * emoji_mult)) for k in range(10 if emoji_mult == 1 else 15)) if emoji_mult else (),
            ),
            contexts=tuple(
                KnowledgeContextSnippet(f"k{c}", "BinData/c.json", f"tk_{i}_{c}", "🌟" * 160, "🔥" * 320, True)
                for c in range(2)
            ) if with_evidence else (),
            relations=tuple(
                KnowledgeRelationEvidence(f"rel_{r}", "outgoing", f"rel:{r}", "🌟" * 120, "🔥" * 200, "BinData/r.json", f"ek_{r}")
                for r in range(3)
            ) if with_evidence else (),
            lock_eligible=False,
        )
        for i in range(10)
    )
    prov = KnowledgeSourceProvenance(
        source_profile="🌟" * (60 * emoji_mult) if emoji_mult else "arikatsu",
        source_commit="🌟" * (60 * emoji_mult) if emoji_mult else "commit-stage3",
        source_game_version="🌟" * (60 * emoji_mult) if emoji_mult else "3.3",
        source_resource_version="🌟" * (60 * emoji_mult) if emoji_mult else "3.3.0",
        source_changelist="🌟" * (60 * emoji_mult) if emoji_mult else "100001",
        terms_db_revision=terms_rev,
    )
    return DomainKnowledgeQueryResult(knowledge_revision=kb_rev, mode_used="lexical", source_provenance=prov, hits=hits)


def test_project_knowledge_query_result_caps_copies_and_never_drops_hits():
    from wuwaterm.knowledge_db import (
        KnowledgeContextSnippet,
        KnowledgeMatchReason,
        KnowledgeQueryHit,
        KnowledgeRelationEvidence,
        KnowledgeSourceProvenance,
    )
    from wuwaterm.knowledge_runtime import (
        DEFAULT_MAX_CONTEXTS_PER_HIT,
        DEFAULT_MAX_RELATIONS_PER_HIT,
        DomainKnowledgeQueryResult,
        project_knowledge_query_result,
    )

    # Scalar 160 (the zh cap) lands exactly on the space, so the cap cut +
    # right-strip leaves 159 scalars and must flag truncation.
    zh_overlong = "中" * 159 + " " + "中" * 40
    hit = KnowledgeQueryHit(
        entity_id="resonator:fixture",
        source_surface="Fixture",
        zh="中文名",
        en="Fixture Name",
        entity_type="resonator",
        trust_tier="official_authoritative",
        retrieval_channel="lexical_alias",
        score=0.75,
        context_gloss="fixture gloss",
        source_file="BinData/role/fixture.json",
        source_id="SID_1",
        match_reason=KnowledgeMatchReason(
            primary_channel="lexical_alias",
            channels=("lexical_alias", "graph_neighbor"),
            evidence_kind="gloss",
            matched_spans=((0, 3), (5, 9)),
            graph_boosted=False,
            anchor_entity_ids=("anc:1",),
        ),
        contexts=(
            KnowledgeContextSnippet("ctx", "BinData/ctx.json", "k0", zh_overlong, "short", False),
            KnowledgeContextSnippet("ctx", "BinData/ctx.json", "k1", "短", "short", True),
            KnowledgeContextSnippet("ctx", "BinData/ctx.json", "k2", "dropped", "dropped", False),
        ),
        relations=tuple(
            KnowledgeRelationEvidence(f"rel_{r}", "outgoing", f"rel:{r}", "x", "y", "BinData/r.json", f"ek_{r}")
            for r in range(DEFAULT_MAX_RELATIONS_PER_HIT + 1)
        ),
    )
    result = DomainKnowledgeQueryResult(
        knowledge_revision="b" * 64,
        mode_used="lexical",
        source_provenance=KnowledgeSourceProvenance(
            source_profile="profile",
            source_commit="commit-1",
            source_game_version="3.3",
            source_resource_version="3.3.0",
            source_changelist="100001",
            terms_db_revision="e" * 64,
        ),
        hits=(hit,),
        abstained=True,
        decision_reason="below_evidence_threshold",
    )

    payload = project_knowledge_query_result(result, request_id="req-proj")
    json.dumps(payload)  # plain dict/scalar types only, no HTTP or pydantic types
    assert payload["request_id"] == "req-proj"
    assert payload["knowledge_revision"] == "b" * 64
    assert payload["abstained"] is True
    assert payload["decision_reason"] == "below_evidence_threshold"
    assert payload["source_provenance"] == {
        "source_profile": "profile",
        "source_commit": "commit-1",
        "source_game_version": "3.3",
        "source_resource_version": "3.3.0",
        "source_changelist": "100001",
        "terms_db_revision": "e" * 64,
    }
    assert len(payload["hits"]) == 1
    projected = payload["hits"][0]
    assert projected["lock_eligible"] is False
    assert projected["score"] == 0.75
    # Match-reason evidence is copied verbatim, anchors included, matching the
    # published wire projection the API has always served.
    assert projected["match_reason"] == {
        "primary_channel": "lexical_alias",
        "channels": ["lexical_alias", "graph_neighbor"],
        "evidence_kind": "gloss",
        "matched_spans": [{"start": 0, "end": 3}, {"start": 5, "end": 9}],
        "graph_boosted": False,
        "anchor_entity_ids": ["anc:1"],
    }
    contexts = projected["contexts"]
    assert len(contexts) == DEFAULT_MAX_CONTEXTS_PER_HIT
    assert contexts[0]["zh_text"] == "中" * 159
    assert contexts[0]["en_text"] == "short"
    assert contexts[0]["truncated"] is True
    # A snippet already flagged truncated stays flagged when no cap cut lands.
    assert contexts[1]["zh_text"] == "短"
    assert contexts[1]["truncated"] is True
    assert [rel["related_entity_id"] for rel in projected["relations"]] == ["rel:0", "rel:1", "rel:2"]


def test_knowledge_api_response_equals_shared_projection_below_byte_cap():
    from wuwaterm.knowledge_runtime import project_knowledge_query_result
    from wuwaterm_api.schemas import _build_bounded_knowledge_query_response

    result = _make_synthetic_query_result("d" * 64, prefix="proj", gloss_fn=lambda i: f"Gloss {i}")
    bounded = _build_bounded_knowledge_query_response(
        "req-proj-api", result, max_response_bytes=10**9
    )
    # Below the 48 KiB ceiling the HTTP layer adds nothing: the wire body is
    # exactly the shared projection. Any drift here breaks byte compatibility
    # with the Web/Windows/Telegram contract consumers.
    assert bounded.model_dump(mode="json") == project_knowledge_query_result(
        result, request_id="req-proj-api"
    )


def _write_swap_kb(
    path: Path,
    rev: str,
    *,
    source_file: str,
    sid: str,
    zh: str,
    gloss: str,
    commit: str,
) -> None:
    create_knowledge_database(
        path,
        entities=[EntitySpec("resonator:swap_target", "resonator", source_file, sid, zh, "SwapTarget", "official_authoritative", gloss)],
        aliases=[],
        contexts=[],
        relations=[],
        terms_db_revision=rev,
        source_provenance=_test_provenance(commit=commit, game_version="3.5"),
    )


def test_knowledge_query_48kib_progressive_trimming_and_atomic_kb_swap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    disable_llm(monkeypatch)
    terms_db = tmp_path / "terms.db"
    kb_path = tmp_path / "knowledge.db"
    rev1 = _create_terms_db(terms_db, commit="commit-swap-v1", game_version="3.3")

    entities = [
        EntitySpec(
            f"resonator:huge_{i:02d}", "resonator", "BinData/role/" + ("path_" * 40) + f"{i}.json",
            "SID_" + ("9" * 160) + f"_{i}", f"超长名{i:02d}共鸣者实体", f"MaxToken{i:02d} Resonator",
            "official_authoritative", f"Gloss{i:02d} " + ("星" * 170),
        )
        for i in range(10)
    ] + [
        EntitySpec(f"item:target_{j}", "item", "BinData/item/" + ("dir_" * 40) + f"{j}.json", f"T_{j}", "目标" + ("雪" * 180), "Target " + ("W" * 240), "official_derived", "")
        for j in range(3)
    ]
    contexts = [
        ContextSpec(f"resonator:huge_{i:02d}", f"ctx_{c}", "BinData/ctx/" + ("seg_" * 40) + f"{c}.json", f"key_{i}_{c}_" + ("k" * 150), "🌟" * 170, "🔥" * 340)
        for i in range(10) for c in range(2)
    ]
    relations = [
        RelationSpec(f"resonator:huge_{i:02d}", "rel_" + ("r" * 80) + f"_{j}", f"item:target_{j}", "BinData/rel/" + ("src_" * 40) + f"{j}.json", f"ev_{i}_{j}_" + ("e" * 150))
        for j in range(3) for i in range(10)
    ]

    create_knowledge_database(
        kb_path, entities=entities, aliases=[], contexts=contexts, relations=relations,
        terms_db_revision=rev1, source_provenance=_test_provenance(commit="commit-swap-v1", game_version="3.3"),
    )

    app, token = _kb_app(tmp_path, terms_db, kb_path, name="k1-worst")
    query_all_10 = " ".join(f"MaxToken{i:02d}" for i in range(10))
    resp = post(app, "/v1/knowledge/query", {"query": query_all_10, "top_k": 10}, token=token)
    assert resp.status_code == 200 and len(resp.content) <= 48 * 1024
    body = resp.json()
    assert len(body["hits"]) == 10 and all(h["lock_eligible"] is False for h in body["hits"])

    rel_counts = [len(h["relations"]) for h in body["hits"]]
    ctx_counts = [len(h["contexts"]) for h in body["hits"]]
    assert rel_counts == sorted(rel_counts, reverse=True)
    assert ctx_counts == sorted(ctx_counts, reverse=True)
    if any(c > 0 for c in ctx_counts):
        assert all(r == 0 for r in rel_counts)

    from wuwaterm_api.schemas import (
        KNOWLEDGE_QUERY_MAX_RESPONSE_BYTES,
        _build_bounded_knowledge_query_response,
        _knowledge_response_wire_bytes,
    )

    adversarial_result = _make_synthetic_query_result(rev1, prefix="adv", gloss_fn=lambda i: f"G{i}_" + ("🔥" * 240), emoji_mult=1)
    bounded = _build_bounded_knowledge_query_response("req-adv-test", adversarial_result)
    assert len(bounded.hits) == 10
    assert _knowledge_response_wire_bytes(bounded) <= KNOWLEDGE_QUERY_MAX_RESPONSE_BYTES
    assert all(h.relations == [] and h.contexts == [] and h.lock_eligible is False for h in bounded.hits)
    assert [h.score for h in bounded.hits] == [h.score for h in adversarial_result.hits]

    normal_result = _make_synthetic_query_result(rev1, prefix="stage3", gloss_fn=lambda i: f"Gloss{i:02d} " + ("星" * 180), with_evidence=False)
    full_normal = _build_bounded_knowledge_query_response("req-stage3-full", normal_result, max_response_bytes=10**9)
    gloss_trimmed_budget = _knowledge_response_wire_bytes(full_normal) - 1200
    stage3 = _build_bounded_knowledge_query_response("req-stage3-trim", normal_result, max_response_bytes=gloss_trimmed_budget)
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

    in_flight = post(app, "/v1/knowledge/query", {"query": "MaxToken00", "top_k": 1}, token=token)
    assert swapped is True
    assert in_flight.status_code == 200
    v1_body = in_flight.json()
    assert v1_body["source_provenance"]["source_commit"] == "commit-swap-v1"
    assert v1_body["source_provenance"]["terms_db_revision"] == rev1
    assert v1_body["hits"][0]["contexts"][0]["context_kind"] == "ctx_0"

    after_swap = post(app, "/v1/knowledge/query", {"query": "MaxToken00", "top_k": 1}, token=token)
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
    kb_path, kb_v2, kb_v3 = tmp_path / "knowledge.db", tmp_path / "knowledge.v2.db", tmp_path / "knowledge.v3.db"
    _write_swap_kb(kb_path, rev, source_file="BinData/v1.json", sid="1", zh="旧版共鸣者", gloss="v1 gloss", commit="commit-open-v1")
    _write_swap_kb(kb_v2, rev, source_file="BinData/v2.json", sid="2", zh="新版共鸣者", gloss="v2 gloss", commit="commit-open-v2")
    _write_swap_kb(kb_v3, rev, source_file="BinData/v3.json", sid="3", zh="三版共鸣者", gloss="v3 gloss", commit="commit-open-v3")

    v1_sha, v2_sha, v3_sha = (hashlib.sha256(p.read_bytes()).hexdigest() for p in (kb_path, kb_v2, kb_v3))
    assert v1_sha != v2_sha and v3_sha != v2_sha

    service = TermService(terms_db)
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
        assert swapped_a is True and res_a.knowledge_revision == v2_sha
        assert res_a.source_provenance.source_commit == "commit-open-v2"
        assert res_a.hits[0].source_file == "BinData/v2.json"
    finally:
        runtime_a.close()

    swapped_b = False

    def _reader_with_post_swap(path: Path, *, expected_terms_db_revision: str):
        nonlocal swapped_b
        instance = real_reader_cls(path, expected_terms_db_revision=expected_terms_db_revision)
        if not swapped_b:
            swapped_b = True
            os.replace(kb_v3, path)
        return instance

    monkeypatch.setattr(kr_mod, "KnowledgeBaseReader", _reader_with_post_swap)
    runtime_b = KnowledgeRuntime(kb_path)
    try:
        res_b = runtime_b.query_domain_knowledge(service, "SwapTarget", top_k=1)
        assert swapped_b is True and res_b.knowledge_revision == v3_sha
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

    long_alias = "长别名验证" + ("甲" * 135)
    long_en = "ExtendedOfficialTitle " + ("Word " * 45).strip()
    create_knowledge_database(
        kb_path,
        entities=[EntitySpec("lore:long_alias_entity", "lore", "BinData/lore/long_alias.json", "7001", "长别名本体", long_en, "official_authoritative", "Detailed official gloss that stays untouched below 48 KiB.")],
        aliases=[AliasSpec("lore:long_alias_entity", long_alias, "zh", "title_alias", "official_authoritative")],
        contexts=[],
        relations=[],
        terms_db_revision=rev,
        source_provenance=_test_provenance(commit="commit-long-alias", game_version="3.5"),
    )

    app, token = _kb_app(tmp_path, terms_db, kb_path, name="k1-long-alias")
    raw_query = f"  {long_alias}  "
    resp = post(app, "/v1/knowledge/query", {"query": raw_query, "top_k": 5}, token=token)
    assert resp.status_code == 200 and len(resp.content) < 48 * 1024
    hits = resp.json()["hits"]
    assert len(hits) == 1
    hit = hits[0]
    assert hit["source_surface"] == long_alias and len(hit["source_surface"]) == 140
    assert hit["en"] == long_en
    assert [raw_query[sp["start"] : sp["end"]] for sp in hit["match_reason"]["matched_spans"]] == [long_alias]

    from wuwaterm_api.schemas import (
        KNOWLEDGE_QUERY_MAX_RESPONSE_BYTES,
        _build_bounded_knowledge_query_response,
        _knowledge_response_wire_bytes,
    )

    mega_res = _make_synthetic_query_result(rev, prefix="mega", gloss_fn=lambda _i: "", with_evidence=False, emoji_mult=9, kb_rev="c" * 64)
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


def test_query_failure_cooldown_retries_instead_of_latching_until_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
):
    """One transient SQLite error must not mean dictionary-only mode forever.

    The runtime recorded a failed artifact and never retried it, so a momentary
    ``database is locked`` or an I/O blip withdrew ``knowledge-retrieval-v1``
    for the rest of the process: one warning, no recovery, and nothing telling
    the operator that a restart is the only way back. The artifact is now held
    back for a cooldown and then retried, with the interval doubling per
    consecutive failure up to a cap so a genuinely broken file is not
    re-validated on every request.
    """
    from wuwaterm.knowledge_runtime import KnowledgeRuntime
    from wuwaterm.knowledge_db import KnowledgeBaseReader

    terms_db = tmp_path / "terms.db"
    rev = _create_terms_db(terms_db, commit="commit-cooldown", game_version="3.6")
    kb_path = tmp_path / "knowledge.db"
    _create_knowledge_db(kb_path, terms_db_revision=rev)
    service = TermService(terms_db)

    # Injected clock: the cooldown is crossed without sleeping.
    clock = [1000.0]
    runtime = KnowledgeRuntime(kb_path, clock=lambda: clock[0])
    try:
        assert runtime.status(service).available
        good_query = KnowledgeBaseReader.query

        def locked(_self: Any, *_args: Any, **_kwargs: Any) -> Any:
            raise sqlite3.OperationalError("database is locked")

        monkeypatch.setattr(KnowledgeBaseReader, "query", locked)
        with caplog.at_level(logging.WARNING, logger="wuwaterm.knowledge_runtime"):
            assert runtime.query_candidates_with_revision(service, "Camellya").candidates == ()
            assert runtime.status(service).reason == "unreadable"

            # Inside the cooldown the artifact is not re-opened ...
            clock[0] += 0.5
            assert runtime.status(service).reason == "unreadable"

            # ... and every consecutive failure extends the interval.
            for _ in range(4):
                clock[0] += 600.0
                assert runtime.query_candidates_with_revision(service, "Camellya").candidates == ()

            # At the cap the artifact is tried again rather than latched, and
            # not before: 60 s is the longest the wait ever becomes.
            clock[0] += 59.0
            assert runtime.status(service).reason == "unreadable"
            clock[0] += 2.0
            assert runtime.status(service).available

        monkeypatch.setattr(KnowledgeBaseReader, "query", good_query)
        # Five failed queries, one logged transition: not one line per request.
        degradations = [
            record
            for record in caplog.records
            if "degrading to dictionary-only mode" in record.message
        ]
        assert len(degradations) == 1
    finally:
        runtime.close()


def test_knowledge_runtime_ignores_windows_path_handle_ctime_difference(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """A stable path/handle ctime difference is not a concurrent replacement.

    On Windows a path stat and an fstat of the same file report different
    ``st_ctime`` values. Comparing that field across the two sources made
    every open exhaust its retries ("changed repeatedly while opening"), so
    managed Core reported ``terms_ready=true`` with
    ``knowledge_ready=false`` and answered 503 for knowledge queries. Each
    source's own before/after comparison still uses the full key.
    """
    import types

    import wuwaterm.knowledge_runtime as kr_mod
    from wuwaterm.knowledge_runtime import KnowledgeRuntime

    terms_db = tmp_path / "terms.db"
    rev = _create_terms_db(terms_db, commit="commit-path-handle", game_version="3.6")
    kb_path = tmp_path / "knowledge.db"
    _create_knowledge_db(kb_path, terms_db_revision=rev)
    service = TermService(terms_db)

    real_fstat = os.fstat

    def windows_fstat(fd: int) -> Any:
        st = real_fstat(fd)
        return types.SimpleNamespace(
            st_mode=st.st_mode,
            st_dev=st.st_dev,
            st_ino=st.st_ino,
            st_size=st.st_size,
            st_mtime_ns=st.st_mtime_ns,
            # Stable for one file, as observed on Windows 11: the path stat
            # and the opened handle disagree on ctime.
            st_ctime_ns=st.st_ctime_ns + 1_000_000_000,
        )

    monkeypatch.setattr(kr_mod.os, "fstat", windows_fstat)
    runtime = KnowledgeRuntime(kb_path)
    try:
        status = runtime.status(service)
        assert status.available is True, status
        assert status.reason == "ok"
        assert status.knowledge_revision
    finally:
        runtime.close()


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
            assert runtime.query_candidates_with_revision(service, "夜归").candidates == ()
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
    r_match = post(app, "/v1/knowledge/query", {"query": "夜归冷凝", "top_k": 5}, token=meta_token)
    assert r_match.status_code == 200
    b_match = r_match.json()
    assert b_match["abstained"] is False
    assert b_match["decision_reason"] == "matched"
    assert len(b_match["hits"]) >= 2

    # 2. no_candidates
    r_none = post(app, "/v1/knowledge/query", {"query": "CompletelyUnknownZzz", "top_k": 5}, token=meta_token)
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
        r_homo = post(app, "/v1/knowledge/query", {"query": homograph_q, "top_k": 5}, token=meta_token)
        assert r_homo.status_code == 200
        b_homo = r_homo.json()
        assert b_homo["hits"] == []
        assert b_homo["abstained"] is True
        assert b_homo["decision_reason"] == "homograph_suppressed", b_homo

    # 4. below_evidence_threshold (single-probe gloss hit)
    r_weak = post(app, "/v1/knowledge/query", {"query": "数据坞吸收率是不是固定百分百掉金？", "top_k": 5}, token=meta_token)
    assert r_weak.status_code == 200
    b_weak = r_weak.json()
    assert b_weak["hits"] == []
    assert b_weak["abstained"] is True
    assert b_weak["decision_reason"] == "below_evidence_threshold"

    # 5. POST /v1/translations keeps exact 5 default keys and injects 0 KB candidates on abstain.
    tr_resp = post(
        app,
        "/v1/translations",
        {"text": "Hop into the Discord voice call in five minutes."},
        token=tr_token,
    )
    assert tr_resp.status_code == 200
    assert set(tr_resp.json()) == _TRANSLATION_EXACT_5_KEYS
    assert len(captured) == 1
    assert DOMAIN_KNOWLEDGE_HEADER not in captured[0]["messages"][0]["content"]
