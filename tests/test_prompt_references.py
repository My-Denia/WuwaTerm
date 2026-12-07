"""Tests for K2 prompt_references (prompt-references-v1, MY-18)."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from contextlib import closing
from pathlib import Path
from typing import Any

import httpx
import pytest

from tests.test_api import (
    _TRANSLATION_EXACT_5_KEYS,
    bearer,
    build_settings,
    call,
    disable_llm,
    issue_device,
    run,
)
from wuwaterm import llm_transport, request_trace
from wuwaterm.application import (
    CAPABILITY_PROMPT_REFERENCES,
    PROMPT_REFERENCES_MAX_ATTACHMENT_BYTES,
    PROMPT_REFERENCES_MAX_CALLS,
    PROMPT_REFERENCES_MAX_ITEMS,
    PROMPT_REFERENCES_MAX_RESPONSE_BYTES,
    DomainKnowledgeCandidate,
    TranslationContext,
    TranslationJob,
    collect_prompt_references,
    current_prompt_reference_collector,
    project_prompt_references,
    service_capabilities,
    translate_request_async,
)
from wuwaterm.data_source import SourceProvenance
from wuwaterm.db import connect, initialize, insert_records
from wuwaterm.knowledge_builder import EntitySpec, create_knowledge_database
from wuwaterm.knowledge_db import compute_terms_db_revision
from wuwaterm.knowledge_runtime import KnowledgeRuntime
from wuwaterm.lookup import TermService
from wuwaterm.models import TermRecord
from wuwaterm.prompt_references import (
    PromptReferenceCall,
    PromptReferenceItem,
    PromptReferenceRecord,
    PromptReferencesSnapshot,
)
from wuwaterm.sentence import LLMTranslationError, SentenceTranslator
from wuwaterm.single_char_context import ContextEvaluation
from wuwaterm.term_preparation import AmbiguousMention, TermOccurrence, TermReference
from wuwaterm.translation_plan import (
    DEFAULT_PROVIDER_PROFILE,
    RequestPolicy,
    TranslationPlan,
    build_translation_messages,
    build_translation_prompt,
    build_translation_request_spec,
    normalize_term_placeholders,
)
from wuwaterm_api.app import create_app
from wuwaterm_api.auth import SCOPE_META, DeviceStore


def _provenance(commit: str = "commit-k2-v1", game_version: str = "2.4") -> SourceProvenance:
    return SourceProvenance(
        profile="arikatsu",
        repo_url="https://example.invalid/wutheringdata",
        commit=commit,
        game_version=game_version,
        resource_version=f"{game_version}.0",
        changelist="200001",
    )


def _create_terms_db(
    db_path: Path,
    *,
    extra_records: tuple[TermRecord, ...] = (),
) -> str:
    records = [
        TermRecord("resonator", "fixture", "101", "Role_101", "今汐", "Jinhsi"),
        TermRecord("resonator", "fixture", "102", "Role_102", "椿", "Camellya"),
        TermRecord("item", "fixture", "103", "Item_103", "星声", "Astrite"),
        TermRecord("echo", "fixture", "104", "Echo_104", "声骸", "Echo"),
        TermRecord("skill", "fixture", "105", "Skill_105", "延奏技能", "Outro Skill"),
        *extra_records,
    ]
    with closing(connect(db_path)) as conn:
        initialize(conn)
        conn.executemany(
            "INSERT INTO metadata(key, value) VALUES (?, ?)",
            (
                ("schema_version", "2"),
                ("source_profile", "arikatsu"),
                ("source_commit", "commit-k2-v1"),
                ("source_game_version", "2.4"),
                ("source_resource_version", "2.4.0"),
                ("source_changelist", "200001"),
            ),
        )
        insert_records(conn, records)
        conn.commit()
    return compute_terms_db_revision(db_path)


def _create_kb_db(
    kb_path: Path,
    *,
    terms_db_revision: str,
    gloss_suffix: str = "",
    commit: str = "commit-k2-v1",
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
            f"Ice-aligned Resonator damage attribute.{gloss_suffix}",
        ),
        EntitySpec(
            "faction:midnight_rangers",
            "faction",
            "BinData/faction.json",
            "2",
            "夜归",
            "Midnight Rangers",
            "official_authoritative",
            f"Huanglong military defense corps.{gloss_suffix}",
        ),
    ]
    create_knowledge_database(
        kb_path,
        entities=entities,
        aliases=[],
        contexts=[],
        relations=[],
        source_provenance=_provenance(commit=commit),
        terms_db_revision=terms_db_revision,
    )


def _configure_llm(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WUWATERM_OPENAI_BASE_URL", "http://127.0.0.1:4000/v1")
    monkeypatch.setenv("WUWATERM_OPENAI_API_KEY", "test-key-do-not-log")
    monkeypatch.setenv("WUWATERM_OPENAI_MODEL", "test-model")
    monkeypatch.setenv("WUWATERM_TRANSLATION_THINKING_ZH_EN", "disabled")
    monkeypatch.setenv("WUWATERM_TRANSLATION_THINKING_EN_ZH", "disabled")


def _build_api_app(
    tmp_path: Path,
    db_path: Path,
    handler: Any,
    *,
    kb_path: Path | None = None,
    long_text_input_limit: int = 8000,
    max_body_bytes: int = 128 * 1024,
):
    settings = build_settings(
        tmp_path,
        db_path,
        long_text_input_limit=long_text_input_limit,
        max_body_bytes=max_body_bytes,
    )
    store = DeviceStore(settings.device_db_path)
    store.initialize()
    kb_runtime = KnowledgeRuntime(kb_path)
    translator = SentenceTranslator(
        db_path,
        en_zh_protocol=True,
        llm_transport=httpx.MockTransport(handler),
        knowledge_runtime=kb_runtime,
    )
    app = create_app(
        settings,
        device_store=store,
        translator=translator,
        knowledge_runtime=kb_runtime,
    )
    return app, store, kb_runtime


def _extract_prompt_sections(system_prompt: str) -> dict[str, Any]:
    """Parse locked terms, global refs, scoped refs, and KB JSON from system prompt."""
    locks: list[tuple[str, str]] = []
    global_refs: list[tuple[str, str, str]] = []
    scoped_refs: list[tuple[str, str, str]] = []
    kb_items: list[dict[str, Any]] = []

    lines = system_prompt.splitlines()
    mode: str | None = None
    for line in lines:
        if line == "Locked terms:":
            mode = "locks"
            continue
        if line == "Dictionary term references:":
            mode = "global"
            continue
        if line == "Scoped term references:" or line.endswith("Scoped term references:"):
            mode = "scoped"
            continue
        if line.startswith("Domain knowledge background references"):
            mode = "kb"
            continue
        if (
            line.startswith("Dictionary term references below")
            or line.startswith("Multiple official pairs")
            or line.startswith("Context rules:")
            or line.startswith("Domain knowledge candidates below")
            or line.startswith("The source has exactly")
        ):
            mode = None
            continue
        if not line.strip():
            continue
        if mode == "locks" and " = " in line:
            lhs, rhs = line.split(" = ", 1)
            locks.append((lhs, rhs))
        elif mode == "global":
            m = re.fullmatch(r"(.+?) = (.+?) \(([^()]*)\)", line)
            if m:
                global_refs.append((m.group(1), m.group(2), m.group(3)))
        elif mode == "scoped":
            m = re.match(r"^(.+?) = (.+?) \(([^()]*)\) — ", line)
            if m:
                scoped_refs.append((m.group(1), m.group(2), m.group(3)))
        elif mode == "kb" and line.startswith("["):
            kb_items = json.loads(line)
            mode = None
    return {
        "locks": locks,
        "global_refs": global_refs,
        "scoped_refs": scoped_refs,
        "kb_items": kb_items,
    }


def test_capability_prompt_references_independent_of_kb_and_llm(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    db_path = tmp_path / "terms.db"
    _create_terms_db(db_path)

    disable_llm(monkeypatch)
    assert CAPABILITY_PROMPT_REFERENCES == "prompt-references-v1"
    assert CAPABILITY_PROMPT_REFERENCES in service_capabilities()
    assert CAPABILITY_PROMPT_REFERENCES in service_capabilities(
        knowledge_retrieval_available=False
    )
    assert CAPABILITY_PROMPT_REFERENCES in service_capabilities(
        knowledge_retrieval_available=True
    )

    app, store, _ = _build_api_app(
        tmp_path, db_path, lambda req: httpx.Response(200, json={}), kb_path=None
    )
    _, meta_token = issue_device(store, "meta-client", [SCOPE_META])
    resp = run(call(app, "GET", "/v1/capabilities", headers=bearer(meta_token)))
    assert resp.status_code == 200
    assert CAPABILITY_PROMPT_REFERENCES in resp.json()["capabilities"]


def test_build_translation_prompt_single_source_of_truth_and_identity_invariance():
    text = "欢迎椿与延奏释放，涉及冷凝与星声"
    # Simulate locked term + global ref + multiple scoped refs + merged context/plan KB candidates
    plan_kb_ok = DomainKnowledgeCandidate(
        entity_id="element:glacio",
        source_surface="冷凝",
        zh="冷凝",
        en="Glacio",
        entity_type="element",
        trust_tier="official_authoritative",
        retrieval_channel="lexical_alias",
        score=0.95,
        context_gloss="A" * 500,  # exceeds 400-scalar budget -> must be truncated identically
    )
    plan_kb_blocked_by_lock = DomainKnowledgeCandidate(
        entity_id="item:astrite",
        source_surface="星声",
        zh="星声",
        en="Astrite",
        entity_type="item",
        trust_tier="official_authoritative",
        retrieval_channel="lexical_alias",
        score=0.99,
        context_gloss="Should be dropped because 星声 is locked.",
    )
    ctx_kb = DomainKnowledgeCandidate(
        entity_id="faction:midnight_rangers",
        source_surface="夜归",
        zh="夜归",
        en="Midnight Rangers",
        entity_type="faction",
        trust_tier="official_derived",
        retrieval_channel="fts5_trigram",
        score=0.80,
        context_gloss="Context candidate merged with plan candidates.",
    )
    ctx = TranslationContext(domain_knowledge_candidates=(ctx_kb,))
    locked_text = "欢迎椿与延奏释放，涉及冷凝与__WUWA_TERM_0123456789abcdef_0000__"
    scoped_camellya = TermReference(
        source="椿",
        zh="椿",
        en="Camellya",
        category="resonator",
        occurrences=(
            TermOccurrence(start=2, end=3, matched_text="椿", model_start=2, model_end=3),
        ),
        origin="dictionary",
        reason="single_char_name_mention",
    )
    scoped_skill = TermReference(
        source="延奏",
        zh="延奏技能",
        en="Outro Skill",
        category="skill",
        occurrences=(
            TermOccurrence(start=4, end=6, matched_text="延奏", model_start=4, model_end=6),
        ),
        origin="scoped_skill_stem",
        reason="local_skill_action",
    )
    global_ref = TermReference(
        source="今汐",
        zh="今汐",
        en="Jinhsi",
        category="resonator",
    )
    plan = TranslationPlan(
        source_text=text,
        prepared_text=text,
        locked_text=locked_text,
        locks=(("__WUWA_TERM_0123456789abcdef_0000__", "星声", "Astrite"),),
        references=(global_ref, scoped_camellya, scoped_skill),
        to_chinese=False,
        context=ctx,
        domain_knowledge_candidates=(plan_kb_ok, plan_kb_blocked_by_lock),
        knowledge_revision="a" * 64,
    )

    built = build_translation_prompt(plan)
    assert built.messages == build_translation_messages(plan)

    parsed = _extract_prompt_sections(built.messages[0]["content"])
    assert len(parsed["locks"]) == 1
    assert len(parsed["global_refs"]) == 1
    assert len(parsed["scoped_refs"]) == 2
    assert len(parsed["kb_items"]) == 1  # plan_kb_ok consumed scalar budget or merged

    # Every recorded item must match rendered prompt exactly
    items_by_kind: dict[str, list[PromptReferenceRecord]] = {}
    for item in built.rendered_references.items:
        items_by_kind.setdefault(item.kind, []).append(item)

    assert len(items_by_kind["locked_term"]) == 1
    lock_item = items_by_kind["locked_term"][0]
    assert (lock_item.source, lock_item.zh, lock_item.en) == ("星声", "星声", "Astrite")
    assert lock_item.category is None
    assert lock_item.entity_id is None

    dict_items = items_by_kind["dictionary_reference"]
    assert [(i.source, i.en, i.category) for i in dict_items] == [
        ("今汐", "Jinhsi", "resonator"),
        ("椿", "Camellya", "resonator"),
        ("延奏", "Outro Skill", "skill"),
    ]

    kb_records = items_by_kind["domain_knowledge"]
    assert len(kb_records) == len(parsed["kb_items"])
    for rec, rendered_dict in zip(kb_records, parsed["kb_items"], strict=True):
        assert rec.source == rendered_dict["source"]
        assert rec.zh == rendered_dict["zh"]
        assert rec.en == rendered_dict["en"]
        assert rec.entity_type == rendered_dict["entity_type"]
        assert rec.trust_tier == rendered_dict["trust_tier"]
        assert rec.gloss == rendered_dict.get("gloss")
    assert built.rendered_references.knowledge_revision == "a" * 64

    # RequestIdentity & OperationIdentity stay unchanged with or without knowledge_revision
    plan_no_rev = TranslationPlan(
        source_text=text,
        prepared_text=text,
        locked_text=locked_text,
        locks=plan.locks,
        references=plan.references,
        to_chinese=plan.to_chinese,
        context=ctx,
        domain_knowledge_candidates=plan.domain_knowledge_candidates,
    )
    policy = RequestPolicy()
    spec_a = build_translation_request_spec(plan, policy=policy, model="m")
    spec_b = build_translation_request_spec(plan_no_rev, policy=policy, model="m")
    assert spec_a.request_identity() == spec_b.request_identity()
    assert spec_a.operation_identity(policy, DEFAULT_PROVIDER_PROFILE) == (
        spec_b.operation_identity(policy, DEFAULT_PROVIDER_PROFILE)
    )


def test_api_prompt_references_matches_system_prompt_and_preserves_defaults(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    db_path = tmp_path / "terms.db"
    kb_path = tmp_path / "knowledge.db"
    terms_rev = _create_terms_db(db_path)
    _create_kb_db(kb_path, terms_db_revision=terms_rev)
    _configure_llm(monkeypatch)

    seen_prompts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        sys_prompt = body["messages"][0]["content"]
        user_msg = body["messages"][1]["content"]
        seen_prompts.append(sys_prompt)
        # Preserve any placeholder in user_msg
        placeholders = re.findall(r"__WUWA_TERM_[0-9a-f]{16}_[0-9]{4,}__", user_msg)
        reply = " ".join(placeholders) + " Glacio Camellya translation"
        return httpx.Response(200, json={"choices": [{"message": {"content": reply.strip()}}]})

    app, store, kb_runtime = _build_api_app(tmp_path, db_path, handler, kb_path=kb_path)
    _, token = issue_device(store, "translator-client")
    expected_kb_rev = kb_runtime.status(app.state.term_service).knowledge_revision
    assert expected_kb_rev is not None

    # 1. Default en->zh (locks Astrite, references Jinhsi, KB Glacio) -> exact 5 keys
    text = "Jinhsi spent Astrite to boost Glacio."
    default_resp = run(
        call(
            app,
            "POST",
            "/v1/translations",
            json={"text": text, "to": "zh"},
            headers=bearer(token),
        )
    )
    assert default_resp.status_code == 200, default_resp.text
    assert set(default_resp.json()) == _TRANSLATION_EXACT_5_KEYS
    assert current_prompt_reference_collector() is None

    # 2. Opt-in include_prompt_references: true -> adds prompt_references matching system prompt
    opt_resp = run(
        call(
            app,
            "POST",
            "/v1/translations",
            json={"text": text, "to": "zh", "include_prompt_references": True},
            headers=bearer(token),
        )
    )
    assert opt_resp.status_code == 200, opt_resp.text
    opt_body = opt_resp.json()
    assert set(opt_body) == _TRANSLATION_EXACT_5_KEYS | {"prompt_references"}
    pr = opt_body["prompt_references"]
    assert pr["truncated"] is False
    assert pr["knowledge_revisions"] == [expected_kb_rev]
    assert pr["calls"] == [
        {
            "index": 0,
            "attempt_kind": "initial",
            "outcome": "response_received",
            "knowledge_revision": expected_kb_rev,
        }
    ]
    parsed = _extract_prompt_sections(seen_prompts[-1])
    raw_json = json.dumps(pr, ensure_ascii=False)
    assert "__WUWA_TERM_" not in raw_json
    assert "used_for_result" not in raw_json
    assert "score" not in raw_json
    assert "ONLY at:" not in raw_json
    assert "NOT at:" not in raw_json

    kinds = {item["kind"] for item in pr["items"]}
    assert kinds == {"locked_term", "dictionary_reference", "domain_knowledge"}
    assert len([i for i in pr["items"] if i["kind"] == "locked_term"]) == len(parsed["locks"])
    assert len([i for i in pr["items"] if i["kind"] == "dictionary_reference"]) == (
        len(parsed["global_refs"]) + len(parsed["scoped_refs"])
    )
    assert len([i for i in pr["items"] if i["kind"] == "domain_knowledge"]) == len(
        parsed["kb_items"]
    )
    assert current_prompt_reference_collector() is None

    # 3. include_prompt_references inside context must be rejected (extra="forbid")
    bad_ctx = run(
        call(
            app,
            "POST",
            "/v1/translations",
            json={"text": text, "context": {"include_prompt_references": True}},
            headers=bearer(token),
        )
    )
    assert bad_ctx.status_code == 400


def test_no_model_paths_return_empty_prompt_references(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    db_path = tmp_path / "terms.db"
    _create_terms_db(db_path)
    disable_llm(monkeypatch)

    app, store, _ = _build_api_app(
        tmp_path, db_path, lambda req: httpx.Response(500), kb_path=None
    )
    _, token = issue_device(store, "client")

    empty_pr = {
        "calls": [],
        "items": [],
        "knowledge_revisions": [],
        "truncated": False,
    }
    for payload, expected_kind in (
        ({"text": "声骸", "include_prompt_references": True}, "exact"),
        ({"text": "shenghai", "include_prompt_references": True}, "fuzzy"),
        ({"text": "   ", "include_prompt_references": True}, "noop"),
        (
            {
                "text": "今天使用了声骸",
                "fallback": "dictionary",
                "include_prompt_references": True,
            },
            "dictionary_fallback",
        ),
    ):
        resp = run(
            call(app, "POST", "/v1/translations", json=payload, headers=bearer(token))
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["kind"] == expected_kind
        assert body["prompt_references"] == empty_pr


def test_timeout_fallback_paragraph_repair_and_pre_transport_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    db_path = tmp_path / "terms.db"
    _create_terms_db(db_path)
    _configure_llm(monkeypatch)
    monkeypatch.setenv("WUWATERM_TRANSLATION_THINKING_EN_ZH", "auto")

    # (a) Timeout fallback: initial fails with timeout, timeout_fallback succeeds
    calls_seen = 0

    def timeout_then_ok(request: httpx.Request) -> httpx.Response:
        nonlocal calls_seen
        calls_seen += 1
        if calls_seen == 1:
            raise httpx.ReadTimeout("simulated timeout")
        return httpx.Response(
            200, json={"choices": [{"message": {"content": "今汐准备好了。"}}]}
        )

    service = TermService(db_path)
    translator = SentenceTranslator(
        db_path,
        service=service,
        llm_transport=httpx.MockTransport(timeout_then_ok),
    )
    with collect_prompt_references() as collector:
        out = run(
            translate_request_async(
                service,
                translator,
                TranslationJob(text="Jinhsi is ready.", forced_to_chinese=True),
            )
        )
    assert out.kind == "llm"
    snap = collector.snapshot()
    assert [(c.index, c.attempt_kind, c.outcome, c.knowledge_revision) for c in snap.calls] == [
        (0, "initial", "failed", None),
        (1, "timeout_fallback", "response_received", None),
    ]
    assert any(
        item.kind == "dictionary_reference"
        and item.source == "Jinhsi"
        and item.call_indexes == (0, 1)
        for item in snap.items
    )
    assert current_prompt_reference_collector() is None

    # (b) Paragraph repair: initial returns 1 paragraph for 2-paragraph source, repair returns 2
    repair_calls = 0

    def merge_then_repair(request: httpx.Request) -> httpx.Response:
        nonlocal repair_calls
        repair_calls += 1
        if repair_calls == 1:
            return httpx.Response(
                200, json={"choices": [{"message": {"content": "今汐来了。今天天气很好。"}}]}
            )
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": "今汐来了。\n\n今天天气很好。"}}]},
        )

    translator2 = SentenceTranslator(
        db_path,
        service=service,
        llm_transport=httpx.MockTransport(merge_then_repair),
    )
    with collect_prompt_references() as collector2:
        out2 = run(
            translate_request_async(
                service,
                translator2,
                TranslationJob(
                    text="Jinhsi arrived.\n\nThe weather is nice today.",
                    forced_to_chinese=True,
                    context=TranslationContext(),
                ),
            )
        )
    assert out2.kind == "llm"
    snap2 = collector2.snapshot()
    assert [(c.index, c.attempt_kind, c.outcome) for c in snap2.calls] == [
        (0, "initial", "response_received"),
        (1, "paragraph_repair", "response_received"),
    ]

    # (c) Pre-transport failure (before_llm_call guard raises) -> 0 calls recorded
    def reject_guard() -> None:
        raise LLMTranslationError("budget exhausted", reason="budget")

    with collect_prompt_references() as collector3:
        out3 = run(
            translate_request_async(
                service,
                translator2,
                TranslationJob(text="Jinhsi is ready.", forced_to_chinese=True),
                before_llm_call=reject_guard,
            )
        )
    assert out3.kind == "error"
    assert collector3.snapshot().calls == ()
    assert collector3.snapshot().items == ()

    # (d) Cancellation in transport -> recorded as failed and CancelledError preserved
    async def cancel_in_transport() -> None:
        started = asyncio.Event()

        async def slow_post(*args: Any, **kwargs: Any) -> str:
            started.set()
            await asyncio.sleep(10)
            return "never"

        monkeypatch.setattr(llm_transport, "post_chat_completion", slow_post)
        with collect_prompt_references() as collector4:
            task = asyncio.create_task(
                translator2.translate_async("Jinhsi is ready.", to_chinese=True)
            )
            await started.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            snap4 = collector4.snapshot()
            assert [(c.index, c.attempt_kind, c.outcome) for c in snap4.calls] == [
                (0, "initial", "failed")
            ]

    asyncio.run(cancel_in_transport())
    assert current_prompt_reference_collector() is None


def test_long_text_kb_swap_between_calls_and_protected_fallback(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    db_path = tmp_path / "terms.db"
    kb_path = tmp_path / "knowledge.db"
    terms_rev = _create_terms_db(db_path)
    _create_kb_db(kb_path, terms_db_revision=terms_rev, gloss_suffix=" v1", commit="commit-v1")
    _configure_llm(monkeypatch)

    kb_runtime = KnowledgeRuntime(kb_path)
    service = TermService(db_path)
    rev1 = kb_runtime.status(service).knowledge_revision
    assert rev1 is not None

    # Swap KB after first segment call completes
    seg_call = 0
    rev2_holder: list[str] = []

    def long_text_handler(request: httpx.Request) -> httpx.Response:
        nonlocal seg_call
        seg_call += 1
        if seg_call == 1:
            tmp_kb = tmp_path / "knowledge_v2.db"
            _create_kb_db(
                tmp_kb,
                terms_db_revision=terms_rev,
                gloss_suffix=" v2",
                commit="commit-v2",
            )
            os.replace(tmp_kb, kb_path)
            rev2 = kb_runtime.status(service).knowledge_revision
            assert rev2 is not None and rev2 != rev1
            rev2_holder.append(rev2)
        return httpx.Response(
            200, json={"choices": [{"message": {"content": f"Translated seg {seg_call}."}}]}
        )

    app, store, _ = _build_api_app(
        tmp_path, db_path, long_text_handler, kb_path=kb_path, long_text_input_limit=6000
    )
    _, token = issue_device(store, "long-client")

    long_text = ("冷凝属性说明。" + "这是一段用于触发长文分段翻译的测试句子。" * 55) + "\n\n" + (
        "夜归军团驻防说明。" + "这是第二段用于验证知识库切换后修订分别记录的文本。" * 55
    )
    assert len(long_text) > 2000

    resp = run(
        call(
            app,
            "POST",
            "/v1/translations",
            json={
                "text": long_text,
                "to": "en",
                "allow_long_text": True,
                "include_prompt_references": True,
            },
            headers=bearer(token),
        )
    )
    assert resp.status_code == 200, resp.text
    pr = resp.json()["prompt_references"]
    assert len(pr["calls"]) >= 2
    assert pr["calls"][0]["knowledge_revision"] == rev1
    assert pr["calls"][1]["knowledge_revision"] == rev2_holder[0]
    assert pr["knowledge_revisions"] == [rev1, rev2_holder[0]]

    # Protected translation + fallback to plain text
    prot_calls = 0

    def protected_fallback_handler(request: httpx.Request) -> httpx.Response:
        nonlocal prot_calls
        prot_calls += 1
        if prot_calls == 1:
            # Drop HTML placeholder -> triggers protected_text_integrity -> fallback_to_plain
            return httpx.Response(
                200, json={"choices": [{"message": {"content": "missing structural placeholder"}}]}
            )
        return httpx.Response(
            200, json={"choices": [{"message": {"content": "Jinhsi Glacio plain fallback"}}]}
        )

    app_p, store_p, _ = _build_api_app(
        tmp_path / "prot", db_path, protected_fallback_handler, kb_path=kb_path
    )
    _, token_p = issue_device(store_p, "prot-client")

    # Default protected keeps existing keys without prompt_references
    prot_default = run(
        call(
            app_p,
            "POST",
            "/v1/translations",
            json={
                "text": "今汐冷凝",
                "to": "en",
                "protected": {
                    "visible_segments": ["今汐", "冷凝"],
                    "structures": [{"visible_context": ""}],
                    "fallback_to_plain": True,
                },
            },
            headers=bearer(token_p),
        )
    )
    assert prot_default.status_code == 200, prot_default.text
    assert "prompt_references" not in prot_default.json()
    assert prot_default.json()["protected_used"] is False

    # Opt-in protected + fallback records both call 0 (protected) and call 1 (plain fallback)
    prot_calls = 0
    prot_opt = run(
        call(
            app_p,
            "POST",
            "/v1/translations",
            json={
                "text": "今汐冷凝",
                "to": "en",
                "protected": {
                    "visible_segments": ["今汐", "冷凝"],
                    "structures": [{"visible_context": ""}],
                    "fallback_to_plain": True,
                },
                "include_prompt_references": True,
            },
            headers=bearer(token_p),
        )
    )
    assert prot_opt.status_code == 200, prot_opt.text
    prot_pr = prot_opt.json()["prompt_references"]
    assert len(prot_pr["calls"]) == 2
    assert prot_pr["calls"][0]["outcome"] == "response_received"
    assert prot_pr["calls"][1]["outcome"] == "response_received"


def test_concurrent_requests_isolated_and_no_logging_leak(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
):
    db_path = tmp_path / "terms.db"
    _create_terms_db(db_path)
    _configure_llm(monkeypatch)

    async def run_concurrent() -> None:
        gate = asyncio.Event()
        in_flight = 0

        async def mock_post(client, messages, *, purpose, **kwargs):
            nonlocal in_flight
            in_flight += 1
            if in_flight >= 2:
                gate.set()
            await gate.wait()
            sys_prompt = messages[0]["content"]
            if "Jinhsi" in sys_prompt:
                return "Jinhsi translated"
            return "Camellya translated"

        monkeypatch.setattr(llm_transport, "post_chat_completion", mock_post)
        service = TermService(db_path)
        translator = SentenceTranslator(db_path, service=service)

        async def one(text: str) -> PromptReferencesSnapshot:
            with collect_prompt_references() as collector:
                res = await translate_request_async(
                    service, translator, TranslationJob(text=text, forced_to_chinese=False)
                )
                assert res.kind == "llm"
                return collector.snapshot()

        snap_a, snap_b = await asyncio.gather(one("今汐登场了"), one("欢迎椿到来"))
        assert {i.source for i in snap_a.items} == {"今汐"}
        assert {i.source for i in snap_b.items} == {"椿"}
        assert current_prompt_reference_collector() is None

    with caplog.at_level(logging.DEBUG):
        asyncio.run(run_concurrent())
    assert "prompt_references" not in caplog.text


def test_truncation_60kib_budget_and_oversized_translation_never_truncated():
    # Build a large snapshot with many items + glosses
    calls = tuple(
        PromptReferenceCall(
            index=i,
            attempt_kind="initial",
            outcome="response_received",
            knowledge_revision="b" * 64,
        )
        for i in range(10)
    )
    items = tuple(
        PromptReferenceItem(
            kind="domain_knowledge",
            source=f"表面词{i}",
            zh=f"中文名{i}",
            en=f"EnglishName{i}",
            entity_id=f"entity:{i}",
            entity_type="lore",
            trust_tier="official_authoritative",
            retrieval_channel="fts5_trigram",
            gloss="G" * 800,
            call_indexes=(0, 1),
        )
        for i in range(90)
    )
    snap = PromptReferencesSnapshot(
        calls=calls,
        items=items,
        knowledge_revisions=("b" * 64,),
        truncated=False,
    )

    # 1. Ordinary translation total response <= 60 KiB
    base_response = {
        "kind": "llm",
        "text": "Normal translation output.",
        "direction": "en",
        "dictionary_miss": False,
        "request_id": "req-123",
    }
    projected = project_prompt_references(
        snap,
        base_response=base_response,
        max_response_bytes=PROMPT_REFERENCES_MAX_RESPONSE_BYTES,
    )
    full_payload = {**base_response, "prompt_references": projected}
    wire = json.dumps(
        full_payload, ensure_ascii=False, allow_nan=False, separators=(",", ":")
    ).encode("utf-8")
    assert len(wire) <= PROMPT_REFERENCES_MAX_RESPONSE_BYTES
    assert projected["truncated"] is True
    assert full_payload["text"] == "Normal translation output."

    # 2. Oversized ordinary translation (> 60 KiB text alone) -> empty records + truncated=True, text intact
    huge_text = "X" * (PROMPT_REFERENCES_MAX_RESPONSE_BYTES + 2048)
    oversized_base = {**base_response, "text": huge_text}
    projected_over = project_prompt_references(
        snap,
        base_response=oversized_base,
        max_response_bytes=PROMPT_REFERENCES_MAX_RESPONSE_BYTES,
    )
    assert projected_over == {
        "calls": [],
        "items": [],
        "knowledge_revisions": [],
        "truncated": True,
    }
    assert oversized_base["text"] == huge_text

    # 3. Protected / long-text attachment cap <= PROMPT_REFERENCES_MAX_ATTACHMENT_BYTES
    projected_att = project_prompt_references(
        snap,
        max_attachment_bytes=PROMPT_REFERENCES_MAX_ATTACHMENT_BYTES,
    )
    att_wire = json.dumps(
        projected_att, ensure_ascii=False, allow_nan=False, separators=(",", ":")
    ).encode("utf-8")
    assert len(att_wire) <= PROMPT_REFERENCES_MAX_ATTACHMENT_BYTES
    assert projected_att["truncated"] is True


def test_scoped_competing_senses_unrendered_ambiguous_and_zero_kb_revision():
    # Multiple scoped items (including NOT at: snippets and competing senses)
    # plus an unrendered AmbiguousMention (exposure="off") and a KB candidate
    # that is filtered out by lock collision (so knowledge_revision must be None).
    locked_text = "欢迎椿和红椿蕊，延奏释放后用__WUWA_TERM_0123456789abcdef_0000__"
    scoped_camellya = TermReference(
        source="椿",
        zh="椿",
        en="Camellya",
        category="resonator",
        occurrences=(
            TermOccurrence(start=2, end=3, matched_text="椿", model_start=2, model_end=3),
        ),
        origin="dictionary",
        reason="single_char_name_mention",
    )
    scoped_skill = TermReference(
        source="延奏",
        zh="延奏技能",
        en="Outro Skill",
        category="skill",
        occurrences=(
            TermOccurrence(start=8, end=10, matched_text="延奏", model_start=8, model_end=10),
        ),
        origin="scoped_skill_stem",
        reason="local_skill_action",
    )
    competing_speaker = TermReference(
        source="Tuner",
        zh="调音师",
        en="Tuner",
        category="speaker",
    )
    competing_item = TermReference(
        source="Tuner",
        zh="调谐器",
        en="Tuner",
        category="item",
    )
    unrendered_ambiguous = AmbiguousMention(
        source="椿",
        zh="椿",
        en="Camellya",
        category="resonator",
        occurrence=TermOccurrence(start=5, end=6, matched_text="椿", model_start=5, model_end=6),
        evaluation=ContextEvaluation(),
    )
    blocked_kb = DomainKnowledgeCandidate(
        entity_id="item:astrite",
        source_surface="星声",
        zh="星声",
        en="Astrite",
        entity_type="item",
        trust_tier="official_authoritative",
        retrieval_channel="lexical_alias",
        score=0.99,
        context_gloss="Blocked by locked term.",
    )
    plan = TranslationPlan(
        source_text="欢迎椿和红椿蕊，延奏释放后用星声",
        prepared_text="欢迎椿和红椿蕊，延奏释放后用星声",
        locked_text=locked_text,
        locks=(("__WUWA_TERM_0123456789abcdef_0000__", "星声", "Astrite"),),
        references=(competing_speaker, competing_item, scoped_camellya, scoped_skill),
        to_chinese=False,
        ambiguous=(unrendered_ambiguous,),
        domain_knowledge_candidates=(blocked_kb,),
        knowledge_revision="c" * 64,
    )

    built = build_translation_prompt(plan)
    sys_prompt = built.messages[0]["content"]
    assert "NOT at:" in sys_prompt
    assert "Domain knowledge background references" not in sys_prompt
    # No KB candidate was written -> knowledge_revision MUST be None
    assert built.rendered_references.knowledge_revision is None
    assert not any(
        item.kind == "domain_knowledge" for item in built.rendered_references.items
    )
    dict_items = [
        item for item in built.rendered_references.items if item.kind == "dictionary_reference"
    ]
    assert [(i.source, i.zh, i.en, i.category) for i in dict_items] == [
        ("Tuner", "调音师", "Tuner", "speaker"),
        ("Tuner", "调谐器", "Tuner", "item"),
        ("椿", "椿", "Camellya", "resonator"),
        ("延奏", "延奏技能", "Outro Skill", "skill"),
    ]


def test_deterministic_truncation_priority_and_count_caps():
    # Priority order: gloss -> domain_knowledge -> dictionary_reference -> locked_term -> calls
    calls = (
        PromptReferenceCall(
            index=0,
            attempt_kind="initial",
            outcome="response_received",
            knowledge_revision="d" * 64,
        ),
        PromptReferenceCall(
            index=1,
            attempt_kind="paragraph_repair",
            outcome="response_received",
            knowledge_revision="e" * 64,
        ),
    )
    lock_item = PromptReferenceItem(
        kind="locked_term",
        source="Astrite",
        zh="星声",
        en="Astrite",
        call_indexes=(0, 1),
    )
    dict_item = PromptReferenceItem(
        kind="dictionary_reference",
        source="Jinhsi",
        zh="今汐",
        en="Jinhsi",
        category="resonator",
        call_indexes=(0, 1),
    )
    kb_item = PromptReferenceItem(
        kind="domain_knowledge",
        source="Glacio",
        zh="冷凝",
        en="Glacio",
        entity_id="element:glacio",
        entity_type="element",
        trust_tier="official_authoritative",
        retrieval_channel="lexical_alias",
        gloss="X" * 300,
        call_indexes=(0, 1),
    )
    snap = PromptReferencesSnapshot(
        calls=calls,
        items=(lock_item, dict_item, kb_item),
        knowledge_revisions=("d" * 64, "e" * 64),
    )

    # Budget tight enough to drop kb_item + dict_item, keeping lock_item
    only_lock_ref = project_prompt_references(
        PromptReferencesSnapshot(calls=calls, items=(lock_item,), knowledge_revisions=("d" * 64, "e" * 64), truncated=True)
    )
    only_lock_bytes = len(
        json.dumps(only_lock_ref, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    )
    trimmed = project_prompt_references(snap, max_attachment_bytes=only_lock_bytes + 5)
    assert trimmed["truncated"] is True
    assert [i["kind"] for i in trimmed["items"]] == ["locked_term"]
    assert len(trimmed["calls"]) == 2

    # Tight enough to force dropping call 1 -> knowledge_revisions drops e*64
    only_call0 = project_prompt_references(
        PromptReferencesSnapshot(calls=(calls[0],), items=(), knowledge_revisions=("d" * 64,), truncated=True)
    )
    only_call0_bytes = len(
        json.dumps(only_call0, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    )
    trimmed_calls = project_prompt_references(snap, max_attachment_bytes=only_call0_bytes + 5)
    assert trimmed_calls["truncated"] is True
    assert trimmed_calls["items"] == []
    assert [c["index"] for c in trimmed_calls["calls"]] == [0]
    assert trimmed_calls["knowledge_revisions"] == ["d" * 64]

    # max_calls and max_items caps
    many_calls = tuple(
        PromptReferenceCall(index=i, attempt_kind="initial", outcome="response_received")
        for i in range(PROMPT_REFERENCES_MAX_CALLS + 5)
    )
    many_items = tuple(
        PromptReferenceItem(
            kind="domain_knowledge",
            source=f"s{i}",
            zh=f"z{i}",
            en=f"e{i}",
            entity_id=f"id:{i}",
            entity_type="lore",
            trust_tier="official_authoritative",
            retrieval_channel="lexical_alias",
            call_indexes=(0,),
        )
        for i in range(PROMPT_REFERENCES_MAX_ITEMS + 10)
    )
    capped = project_prompt_references(
        PromptReferencesSnapshot(calls=many_calls, items=many_items)
    )
    assert capped["truncated"] is True
    assert len(capped["calls"]) == PROMPT_REFERENCES_MAX_CALLS
    assert len(capped["items"]) == PROMPT_REFERENCES_MAX_ITEMS


def test_http_oversized_ordinary_translation_keeps_text_intact_and_prompt_invariance(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    db_path = tmp_path / "terms.db"
    kb_path = tmp_path / "knowledge.db"
    terms_rev = _create_terms_db(db_path)
    _create_kb_db(kb_path, terms_db_revision=terms_rev)
    _configure_llm(monkeypatch)

    seen_prompts: list[str] = []
    huge_reply = "A" * (PROMPT_REFERENCES_MAX_RESPONSE_BYTES + 1024)
    return_huge = False

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen_prompts.append(body["messages"][0]["content"])
        if return_huge:
            return httpx.Response(200, json={"choices": [{"message": {"content": huge_reply}}]})
        return httpx.Response(
            200, json={"choices": [{"message": {"content": "Jinhsi Glacio ok."}}]}
        )

    app, store, _ = _build_api_app(tmp_path, db_path, handler, kb_path=kb_path)
    _, token = issue_device(store, "client")

    # 1. Exact prompt invariance between include_prompt_references=False and True,
    # plus unknown top-level field ignored safely.
    r_off = run(
        call(
            app,
            "POST",
            "/v1/translations",
            json={"text": "今汐使用冷凝属性", "to": "en", "future_unknown_flag": True},
            headers=bearer(token),
        )
    )
    r_on = run(
        call(
            app,
            "POST",
            "/v1/translations",
            json={"text": "今汐使用冷凝属性", "to": "en", "include_prompt_references": True},
            headers=bearer(token),
        )
    )
    assert r_off.status_code == 200 and r_on.status_code == 200
    assert normalize_term_placeholders(seen_prompts[0]) == normalize_term_placeholders(
        seen_prompts[1]
    )
    assert set(r_off.json()) == _TRANSLATION_EXACT_5_KEYS
    assert "prompt_references" in r_on.json()

    # 2. Protected compat alias `protected_text` + noop protected
    r_compat_off = run(
        call(
            app,
            "POST",
            "/v1/translations",
            json={
                "to": "en",
                "protected_text": {
                    "visible_segments": ["   ", "   "],
                    "structures": [{"visible_context": ""}],
                },
            },
            headers=bearer(token),
        )
    )
    assert r_compat_off.status_code == 200
    assert "prompt_references" not in r_compat_off.json()
    assert "visible_segments" in r_compat_off.json()

    r_compat_on = run(
        call(
            app,
            "POST",
            "/v1/translations",
            json={
                "to": "en",
                "protected_text": {
                    "visible_segments": ["   ", "   "],
                    "structures": [{"visible_context": ""}],
                },
                "include_prompt_references": True,
            },
            headers=bearer(token),
        )
    )
    assert r_compat_on.status_code == 200
    assert r_compat_on.json()["prompt_references"] == {
        "calls": [],
        "items": [],
        "knowledge_revisions": [],
        "truncated": False,
    }

    # 3. Ordinary translation whose translated text alone exceeds 60 KiB:
    # text must NOT be truncated; prompt_references becomes empty + truncated=True.
    return_huge = True
    app.state.translation_cache.clear()
    r_huge = run(
        call(
            app,
            "POST",
            "/v1/translations",
            json={"text": "今汐使用冷凝属性", "to": "en", "include_prompt_references": True},
            headers=bearer(token),
        )
    )
    assert r_huge.status_code == 200, r_huge.text
    huge_body = r_huge.json()
    assert huge_body["text"] == huge_reply
    assert huge_body["prompt_references"] == {
        "calls": [],
        "items": [],
        "knowledge_revisions": [],
        "truncated": True,
    }

    # 4. request_trace stays clean (no prompt_references fields added)
    trace = request_trace.RequestTrace()
    fields = request_trace.completion_fields(trace)
    assert "prompt_references" not in fields


def test_non_llm_paths_never_query_kb_when_prompt_references_enabled(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    db_path = tmp_path / "terms.db"
    kb_path = tmp_path / "knowledge.db"
    terms_rev = _create_terms_db(db_path)
    _create_kb_db(kb_path, terms_db_revision=terms_rev)
    disable_llm(monkeypatch)

    app, store, kb_runtime = _build_api_app(
        tmp_path, db_path, lambda req: httpx.Response(500), kb_path=kb_path
    )
    _, token = issue_device(store, "no-llm-kb-client")

    kb_queries = 0
    orig_with_rev = kb_runtime.query_candidates_with_revision
    orig_cands = kb_runtime.query_candidates

    def spy_with_rev(*args: Any, **kwargs: Any):
        nonlocal kb_queries
        kb_queries += 1
        return orig_with_rev(*args, **kwargs)

    def spy_cands(*args: Any, **kwargs: Any):
        nonlocal kb_queries
        kb_queries += 1
        return orig_cands(*args, **kwargs)

    monkeypatch.setattr(kb_runtime, "query_candidates_with_revision", spy_with_rev)
    monkeypatch.setattr(kb_runtime, "query_candidates", spy_cands)

    empty_pr = {
        "calls": [],
        "items": [],
        "knowledge_revisions": [],
        "truncated": False,
    }
    cases = [
        ({"text": "声骸", "include_prompt_references": True}, "exact"),
        ({"text": "shenghai", "include_prompt_references": True}, "fuzzy"),
        ({"text": "   ", "include_prompt_references": True}, "noop"),
        (
            {
                "text": "今天使用冷凝与声骸",
                "fallback": "dictionary",
                "include_prompt_references": True,
            },
            "dictionary_fallback",
        ),
        (
            {
                "protected": {
                    "visible_segments": ["   ", "   "],
                    "structures": [{"visible_context": ""}],
                },
                "include_prompt_references": True,
            },
            "noop",
        ),
    ]
    for payload, expected_kind in cases:
        resp = run(
            call(app, "POST", "/v1/translations", json=payload, headers=bearer(token))
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["kind"] == expected_kind
        assert body["prompt_references"] == empty_pr

    assert kb_queries == 0


def test_adversarial_emoji_quotes_utf8_byte_ceilings_ordinary_and_protected(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    from fastapi.responses import JSONResponse

    calls = tuple(
        PromptReferenceCall(
            index=i,
            attempt_kind="initial",
            outcome="response_received",
            knowledge_revision="a" * 64,
        )
        for i in range(6)
    )
    adversarial = '🔥🚀✨"quoted\\slash"\n'
    items = tuple(
        PromptReferenceItem(
            kind="domain_knowledge",
            source=f"表面{adversarial}{i}",
            zh=f"中文{adversarial}{i}",
            en=f"English{adversarial}{i}",
            entity_id=f"entity:{i}",
            entity_type="lore",
            trust_tier="official_authoritative",
            retrieval_channel="fts5_trigram",
            gloss=adversarial * 24,
            call_indexes=(0, 1, 2, 3, 4, 5),
        )
        for i in range(60)
    )
    snap = PromptReferencesSnapshot(
        calls=calls,
        items=items,
        knowledge_revisions=("a" * 64,),
    )

    # 1. Protected / long-text attachment strictly <= 32,768 UTF-8 bytes
    projected_att = project_prompt_references(
        snap,
        max_attachment_bytes=PROMPT_REFERENCES_MAX_ATTACHMENT_BYTES,
    )
    att_body_bytes = len(JSONResponse(content=projected_att).body)
    assert att_body_bytes <= PROMPT_REFERENCES_MAX_ATTACHMENT_BYTES
    assert projected_att["truncated"] is True

    # 2a. Ordinary translation with ~50 KiB emoji/quote text strictly <= 61,440 UTF-8 bytes
    long_text = ('🔥"quoted\\text"译文' * 1900)
    base_response = {
        "kind": "llm",
        "text": long_text,
        "direction": "en",
        "dictionary_miss": False,
        "request_id": "req-adversarial-utf8",
    }
    projected_ord = project_prompt_references(
        snap,
        base_response=base_response,
        max_response_bytes=PROMPT_REFERENCES_MAX_RESPONSE_BYTES,
    )
    full_payload = {**base_response, "prompt_references": projected_ord}
    full_wire_bytes = len(JSONResponse(content=full_payload).body)
    assert full_wire_bytes <= PROMPT_REFERENCES_MAX_RESPONSE_BYTES
    assert full_payload["text"] == long_text
    assert projected_ord["truncated"] is True

    # 2b. Ordinary translation whose emoji/quote text alone exceeds 61,440 bytes:
    # text is never truncated; prompt_references returns empty + truncated=True.
    oversized_text = ('🔥"quoted\\text"译文' * 2400)
    oversized_base = {**base_response, "text": oversized_text}
    projected_over = project_prompt_references(
        snap,
        base_response=oversized_base,
        max_response_bytes=PROMPT_REFERENCES_MAX_RESPONSE_BYTES,
    )
    assert projected_over == {
        "calls": [],
        "items": [],
        "knowledge_revisions": [],
        "truncated": True,
    }
    assert oversized_base["text"] == oversized_text

    # 3. End-to-end HTTP ordinary translation with near-ceiling emoji+quote reply
    db_path = tmp_path / "terms.db"
    kb_path = tmp_path / "knowledge.db"
    terms_rev = _create_terms_db(db_path)
    _create_kb_db(kb_path, terms_db_revision=terms_rev)
    _configure_llm(monkeypatch)

    near_limit_reply = ('🔥"quoted\\reply"冷凝' * 2255)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": near_limit_reply}}]},
        )

    app, store, _ = _build_api_app(tmp_path, db_path, handler, kb_path=kb_path)
    _, token = issue_device(store, "utf8-ceiling-client")
    resp = run(
        call(
            app,
            "POST",
            "/v1/translations",
            json={
                "text": "今汐使用冷凝与夜归属性",
                "to": "en",
                "include_prompt_references": True,
            },
            headers=bearer(token),
        )
    )
    assert resp.status_code == 200, resp.text
    assert len(resp.content) <= PROMPT_REFERENCES_MAX_RESPONSE_BYTES
    body = resp.json()
    assert body["text"] == near_limit_reply
    assert body["prompt_references"]["truncated"] is True


def test_scoped_references_truncated_at_render_match_system_prompt_exactly(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    from wuwaterm import translation_plan as tp

    locked_text = "欢迎椿与延奏释放，还有椿的另一义项"
    scoped_sense_a = TermReference(
        source="椿",
        zh="椿",
        en="Camellya",
        category="resonator",
        occurrences=(
            TermOccurrence(start=2, end=3, matched_text="椿", model_start=2, model_end=3),
        ),
        origin="dictionary",
        reason="single_char_name_mention",
    )
    scoped_sense_b = TermReference(
        source="椿",
        zh="椿",
        en="Tsubaki",
        category="speaker",
        occurrences=(
            TermOccurrence(start=2, end=3, matched_text="椿", model_start=2, model_end=3),
        ),
        origin="dictionary",
        reason="single_char_name_mention",
    )
    scoped_skill = TermReference(
        source="延奏",
        zh="延奏技能",
        en="Outro Skill",
        category="skill",
        occurrences=(
            TermOccurrence(start=4, end=6, matched_text="延奏", model_start=4, model_end=6),
        ),
        origin="scoped_skill_stem",
        reason="local_skill_action",
    )

    real_format_scoped = tp.format_scoped_reference_lines

    def capped_format_scoped(*args: Any, **kwargs: Any) -> tuple[str, ...]:
        # Simulate scoped-line capping/filtering: only the first line enters system prompt
        lines = real_format_scoped(*args, **kwargs)
        return lines[:1]

    monkeypatch.setattr(tp, "format_scoped_reference_lines", capped_format_scoped)

    plan = TranslationPlan(
        source_text=locked_text,
        prepared_text=locked_text,
        locked_text=locked_text,
        locks=(),
        references=(scoped_sense_a, scoped_sense_b, scoped_skill),
        to_chinese=False,
    )
    built = build_translation_prompt(plan)
    parsed = _extract_prompt_sections(built.messages[0]["content"])
    assert parsed["scoped_refs"] == [("椿", "Camellya", "resonator")]
    assert [
        (item.source, item.en, item.category)
        for item in built.rendered_references.items
        if item.kind == "dictionary_reference"
    ] == [("椿", "Camellya", "resonator")]

    # Verify end-to-end through _call_llm_async with fake transport
    _configure_llm(monkeypatch)
    seen_system_prompts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        seen_system_prompts.append(payload["messages"][0]["content"])
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": "Welcome Camellya."}}]},
        )

    from wuwaterm.sentence import _call_llm_async

    with collect_prompt_references() as collector:
        out = asyncio.run(
            _call_llm_async(
                locked_text,
                (),
                to_chinese=False,
                references=(scoped_sense_a, scoped_sense_b, scoped_skill),
                transport=httpx.MockTransport(handler),
            )
        )
    assert out == "Welcome Camellya."
    parsed_wire = _extract_prompt_sections(seen_system_prompts[-1])
    snap = collector.snapshot()
    assert parsed_wire["scoped_refs"] == [("椿", "Camellya", "resonator")]
    assert [
        (item.source, item.en, item.category)
        for item in snap.items
        if item.kind == "dictionary_reference"
    ] == parsed_wire["scoped_refs"]
