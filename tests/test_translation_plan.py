"""Tests for TranslationPlan, RequestPolicy and ProviderProfile."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx
from tests._product_test_helpers import translation_source
import pytest

from tests.test_api_semantic_review import configure_llm
from wuwaterm import llm_transport, sentence
from wuwaterm.application import ContextBefore, Precedent, TranslationContext
from wuwaterm.db import connect, initialize, insert_records
from wuwaterm.models import TermRecord
from wuwaterm.sentence import SentenceTranslator
from wuwaterm.translation_plan import (
    PromptTemplates,
    ProviderProfile,
    RequestPolicy,
    SegmentExecutionBudget,
    TranslationPlan,
    build_translation_request_spec,
)


def _plan(text: str, *, locked_text: str | None = None, locks=(), references=(), to_chinese: bool = False,
          **fields) -> TranslationPlan:
    """A plan whose prepared text is the source text unless a test says otherwise."""
    return TranslationPlan(
        source_text=text,
        prepared_text=text,
        locked_text=text if locked_text is None else locked_text,
        locks=locks,
        references=references,
        to_chinese=to_chinese,
        **fields,
    )


def _spec(plan: TranslationPlan, *, policy: RequestPolicy | None = None, **options):
    return build_translation_request_spec(plan, policy=policy or RequestPolicy(), model="m", **options)


def _make_db(tmp_path: Path) -> Path:
    db_path = tmp_path / "terms.db"
    with connect(db_path) as conn:
        initialize(conn)
        conn.executemany(
            "INSERT INTO metadata(key, value) VALUES (?, ?)",
            (("schema_version", "2"), ("source_commit", "test-commit")),
        )
        insert_records(
            conn,
            [
                TermRecord("resonator", "fixture", "1", "1", "今汐", "Jinhsi"),
                TermRecord("item", "fixture", "2", "2", "星声", "Astrite"),
            ],
        )
        conn.commit()
    return db_path


def test_provider_profile_wire_mapping_and_transport_options():
    deepseek = ProviderProfile()
    assert deepseek.reasoning_extra_body("omit") == {}
    assert deepseek.reasoning_extra_body("disabled") == {"thinking": {"type": "disabled"}}
    assert deepseek.reasoning_extra_body("low") == {
        "thinking": {"type": "enabled"},
        "reasoning_effort": "low",
    }
    assert deepseek.reasoning_extra_body("high") == {
        "thinking": {"type": "enabled"},
        "reasoning_effort": "high",
    }

    omit_all = ProviderProfile(name="no_reasoning_gateway", thinking_protocol="omit_all")
    assert omit_all.reasoning_extra_body("disabled") == {}
    assert omit_all.reasoning_extra_body("low") == {}

    plan = _plan("你好")
    omit_spec = _spec(plan, policy=RequestPolicy(configured_thinking_zh_en="omit"), provider_profile=deepseek)
    assert omit_spec.transport_options() == {}
    assert omit_spec.wire_payload() == {
        "model": "m",
        "messages": [
            {"role": "system", "content": omit_spec.system_prompt},
            {"role": "user", "content": "<source>\n你好\n</source>"},
        ],
        "temperature": 0,
    }

    timed_spec = _spec(plan, policy=RequestPolicy(configured_thinking_zh_en="disabled"),
                       provider_profile=deepseek, timeout_override=12.5)
    assert timed_spec.transport_options() == {
        "extra_body": {"thinking": {"type": "disabled"}},
        "timeout_seconds": 12.5,
    }


def test_wire_payload_rejects_extra_body_collision():
    plan = _plan("你好")
    spec = _spec(plan)
    bad = type(spec)(
        model=spec.model,
        messages=spec.messages,
        temperature=spec.temperature,
        extra_body={"model": "override"},
        timeout_seconds=None,
        direction=spec.direction,
        thinking_mode=spec.thinking_mode,
    )
    with pytest.raises(ValueError, match="extra_body may not replace model"):
        bad.wire_payload()


def test_request_policy_repair_window_and_segment_budget():
    policy = RequestPolicy(timeout_seconds=45.0)
    assert policy.paragraph_repair_timeout_seconds(14.9) == (False, None)
    assert policy.paragraph_repair_timeout_seconds(20.0) == (True, 18.0)

    budget = SegmentExecutionBudget(max_corrective_calls=1)
    assert budget.can_use_corrective_call
    budget.consume_corrective_call()
    assert not budget.can_use_corrective_call
    with pytest.raises(RuntimeError, match="exhausted"):
        budget.consume_corrective_call()


def test_translator_plan_and_spec_match_wire_transport(tmp_path: Path, monkeypatch):
    db_path = _make_db(tmp_path)
    configure_llm(monkeypatch, semantic_enabled=False)
    monkeypatch.setenv("WUWATERM_OPENAI_MODEL", "plan-test-model")
    monkeypatch.setenv("WUWATERM_TRANSLATION_THINKING_ZH_EN", "disabled")

    captured: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        captured.append(body)
        return httpx.Response(
            200, json={"choices": [{"message": {"content": "Jinhsi arrived."}}]}
        )

    translator = SentenceTranslator(
        db_path,
        llm_transport=httpx.MockTransport(handler),
    )
    try:
        # Exact dictionary hit skips planning an LLM call.
        exact, exact_plan = translator.plan_translation("今汐", to_chinese=False)
        assert exact == "Jinhsi"
        assert exact_plan is None

        ctx = TranslationContext(
            before=ContextBefore(source="前置", target="Before"),
            precedents=(
                Precedent(
                    surface="星声",
                    choice="official_pair",
                    rendering="Astrite",
                    snippet="星声",
                    segment_index=0,
                    source_start=0,
                    source_end=2,
                ),
            ),
        )
        ans, plan = translator.plan_translation(
            "今汐来了。", to_chinese=False, context=ctx
        )
        assert ans is None
        assert plan is not None
        spec = translator.build_request_spec(plan)

        out = asyncio.run(
            translator.translate_async(
                "今汐来了。", to_chinese=False, context=ctx
            )
        )
        assert out == "Jinhsi arrived."
        assert len(captured) == 1
        assert captured[0] == spec.wire_payload()
    finally:
        asyncio.run(translator.aclose())
        assert llm_transport.resolve_llm_config()[2] == "plan-test-model"


def test_direction_scoped_policy_identity():
    zh_en_plan = _plan("你好")
    policy_omit = RequestPolicy(configured_thinking_en_zh="omit")
    policy_high = RequestPolicy(configured_thinking_en_zh="high")

    assert _spec(zh_en_plan, policy=policy_omit).wire_payload() == (
        _spec(zh_en_plan, policy=policy_high).wire_payload()
    )
    # The cache key hashes this direction-scoped policy dict.
    assert policy_omit.to_identity_dict(to_chinese=False) == policy_high.to_identity_dict(
        to_chinese=False
    )
    assert policy_omit.to_identity_dict(to_chinese=True) != policy_high.to_identity_dict(
        to_chinese=True
    )
    assert RequestPolicy(max_corrective_calls=1).to_identity_dict(to_chinese=False) != (
        RequestPolicy(max_corrective_calls=0).to_identity_dict(to_chinese=False)
    )


def test_provider_profile_propagates_across_sync_async_and_protected_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from wuwaterm.protected_text import ProtectedStructure, ProtectedText

    db_path = _make_db(tmp_path)
    configure_llm(monkeypatch, semantic_enabled=False)
    monkeypatch.setenv("WUWATERM_OPENAI_MODEL", "profile-model")
    monkeypatch.setenv("WUWATERM_TRANSLATION_THINKING_ZH_EN", "disabled")
    monkeypatch.setenv("WUWATERM_TRANSLATION_THINKING_EN_ZH", "disabled")

    captured: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        captured.append(body)
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": translation_source(body["messages"][-1]["content"])}}]},
        )

    omit_profile = ProviderProfile(name="omit_gateway", thinking_protocol="omit_all")
    omit_translator = SentenceTranslator(
        db_path,
        llm_transport=httpx.MockTransport(handler),
        provider_profile=omit_profile,
    )
    default_translator = SentenceTranslator(
        db_path,
        llm_transport=httpx.MockTransport(handler),
    )
    try:
        protected = ProtectedText(
            ("", "你好世界", ""),
            (ProtectedStructure("<b>"), ProtectedStructure("</b>")),
        )
        asyncio.run(omit_translator.translate_async("你好世界", to_chinese=False))
        asyncio.run(
            omit_translator.translate_protected_async(protected, to_chinese=False)
        )
        assert len(captured) == 2
        for body in captured:
            assert "thinking" not in body
            assert "reasoning_effort" not in body

        captured.clear()
        asyncio.run(default_translator.translate_async("你好世界", to_chinese=False))
        assert len(captured) == 1
        for body in captured:
            assert body.get("thinking") == {"type": "disabled"}
    finally:
        asyncio.run(omit_translator.aclose())
        asyncio.run(default_translator.aclose())


def test_paragraph_repair_passes_its_attempt_kind_and_instruction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    db_path = _make_db(tmp_path)
    configure_llm(monkeypatch, semantic_enabled=False)
    monkeypatch.setenv("WUWATERM_OPENAI_MODEL", "corrective-model")

    recorded_specs: list[tuple[str, str]] = []
    real_build_spec = sentence.build_translation_request_spec

    def spy_build_spec(plan, **kwargs):
        spec = real_build_spec(plan, **kwargs)
        recorded_specs.append((spec.attempt_kind, spec.system_prompt))
        return spec

    monkeypatch.setattr(sentence, "build_translation_request_spec", spy_build_spec)

    repair_calls: list[dict] = []

    def repair_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        repair_calls.append(body)
        if len(repair_calls) == 1:
            return httpx.Response(200, json={"choices": [{"message": {"content": "一段话。"}}]})
        return httpx.Response(
            200, json={"choices": [{"message": {"content": "<te href=1>第一段。</te>\n\n第二段。"}}]}
        )

    t_repair = SentenceTranslator(
        db_path, llm_transport=httpx.MockTransport(repair_handler)
    )
    try:
        ctx = TranslationContext(before=ContextBefore(source="Prev", target="前文"))
        out = asyncio.run(
            t_repair.translate_async("<te href=1>Para one.</te>\n\nPara two.", to_chinese=True, context=ctx)
        )
        assert out == "<te href=1>第一段。</te>\n\n第二段。"
        assert [kind for kind, _ in recorded_specs] == ["initial", "paragraph_repair"]
        instruction = PromptTemplates().format_paragraph_repair_instruction(2)
        first, second = (call["messages"][0]["content"] for call in repair_calls)
        assert instruction not in first and instruction in second
    finally:
        asyncio.run(t_repair.aclose())


def test_frozen_directional_prefixes_and_source_envelope():
    import hashlib

    # SHA-256 pins the exact UTF-8 bytes measured with the experiment tokenizer.
    for cn, digest in (
        (True, "5e210f42a5051355b50a0b4af092deb1e4c814ccbf22d40598bee73488140abf"),  # 163 tokens
        (False, "238b084b6d8000c8047ae3dd0932aeab526fe9192114573c3a45093111f85f7f"),  # 158 tokens
    ):
        spec = _spec(_plan("Sample", to_chinese=cn))
        assert hashlib.sha256(spec.system_prompt.encode()).hexdigest() == digest
        assert spec.user_prompt == "<source>\nSample\n</source>"
        assert "Sample" not in spec.system_prompt
