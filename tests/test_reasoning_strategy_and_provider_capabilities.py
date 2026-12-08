"""Zero-cost MockTransport tests for provider capabilities, dynamic reasoning, and cancellation.

Every test runs strictly offline against ``httpx.MockTransport`` with socket
connections blocked, verifying:
1. DeepSeek official effort mapping and custom OpenAI-compatible / Neon gateway
   profiles, including exact outbound JSON wire bodies;
2. Semantic complexity routing in ``translation_plan.py``;
3. Ambiguous term disambiguation context keeping candidates non-locking while
   escalating reasoning effort cleanly;
4. Request metadata recording, timeout fallback, explicit cancellation, and
   concurrency slot release.
"""

from __future__ import annotations

import asyncio
import json
import logging
import socket
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from tests._product_test_helpers import ScriptedLlm, clear_llm_env, enable_llm_env, llm_json_response, make_terms_db
from wuwaterm import llm_transport, request_trace
from wuwaterm.application import ContextBefore, Precedent, TranslationContext, build_translator
from wuwaterm.document_anchor import DocumentAnchor
from wuwaterm.models import TermRecord
from wuwaterm.provider_capabilities import (
    DEEPSEEK_EFFORT_MAPPING,
    DEFAULT_PROVIDER_PROFILE,
    NEON_GATEWAY_PROVIDER_PROFILE,
    OPENAI_REASONING_PROVIDER_PROFILE,
    PROVIDER_CAPABILITIES_JSON_ENV,
    PROVIDER_PROFILE_ENV,
    ConcreteThinkingMode,
    provider_profile_from_config,
    redact_provider_profile_name,
    resolve_provider_profile_from_env,
)
from wuwaterm.sentence import SentenceTranslator
from wuwaterm.single_char_context import ContextEvaluation, EvidenceHit
from wuwaterm.term_preparation import AmbiguousMention, TermOccurrence, TermReference
from wuwaterm.termbase import UserGlossaryReference
from wuwaterm.translation_plan import (
    TRANSLATION_THINKING_AUTO_CEILING_ENV,
    TRANSLATION_THINKING_EN_ZH_ENV,
    TRANSLATION_THINKING_ZH_EN_ENV,
    OperationExecutionBudget,
    RequestPolicy,
    TranslationPlan,
    analyze_term_planning,
    build_translation_request_spec,
    canonical_json,
    demote_ambiguous_locks_with_mentions,
    resolve_request_policy_from_env,
    sha256_bytes,
)

TEST_API_KEY = "sk-zero-cost-mock-secret-key-9999"
TEST_BASE_URL = "https://mock-gateway.invalid/v1"
TEST_MODEL = "mock-reasoning-model"


@pytest.fixture(autouse=True)
def block_network_and_configure_mock_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Guarantee zero outbound network calls in this entire test module."""

    def refuse(*_args: object, **_kwargs: object) -> None:
        raise OSError("network disabled in zero-cost mock transport tests")

    for target, attr in (
        (socket.socket, "connect"),
        (socket.socket, "connect_ex"),
        (socket, "getaddrinfo"),
        (socket, "create_connection"),
    ):
        monkeypatch.setattr(target, attr, refuse)

    clear_llm_env_vars = (
        TRANSLATION_THINKING_ZH_EN_ENV,
        TRANSLATION_THINKING_EN_ZH_ENV,
        TRANSLATION_THINKING_AUTO_CEILING_ENV,
        PROVIDER_PROFILE_ENV,
        PROVIDER_CAPABILITIES_JSON_ENV,
    )
    clear_llm_env(monkeypatch, extra=clear_llm_env_vars)
    enable_llm_env(monkeypatch, base_url=TEST_BASE_URL, api_key=TEST_API_KEY, model=TEST_MODEL, semantic_enabled=False)


def _make_encore_db(tmp_path: Path) -> Path:
    return make_terms_db(
        tmp_path / "encore_terms.db",
        [
            TermRecord("resonator", "fixture", "1", "1", "安可", "Encore"),
            TermRecord("core_term", "fixture", "2", "2", "共鸣技能", "Resonance Skill"),
            TermRecord("resonator", "fixture", "3", "3", "今汐", "Jinhsi"),
            TermRecord("item", "fixture", "4", "4", "星声", "Astrite"),
        ],
        metadata=[("schema_version", "2"), ("source_commit", "mock-commit")],
    )


def _plain_plan(
    text: str,
    *,
    to_chinese: bool = False,
    locks: tuple[tuple[str, str, str], ...] = (),
    references: tuple[TermReference, ...] = (),
    locked_text: str | None = None,
    context: TranslationContext | None = None,
    ambiguous: tuple[AmbiguousMention, ...] = (),
) -> TranslationPlan:
    return TranslationPlan(
        source_text=text,
        prepared_text=text,
        locked_text=text if locked_text is None else locked_text,
        locks=locks,
        references=references,
        to_chinese=to_chinese,
        context=context,
        ambiguous=ambiguous,
    )


def _parse_llm_call_log(message: str) -> SimpleNamespace:
    fields: dict[str, str] = {}
    for token in message.removeprefix("llm call ").split():
        key, _, value = token.partition("=")
        fields[key] = value

    def _opt(key: str) -> str | None:
        val = fields.get(key)
        return None if val in (None, "-") else val

    timeout_raw = _opt("timeout_s")
    status_raw = fields.get("status")
    record = SimpleNamespace(
        purpose=fields["purpose"],
        outcome=fields["outcome"],
        status_code=None if status_raw in (None, "None") else int(status_raw),
        elapsed_ms=int(fields["elapsed_ms"]),
        requested_effort=_opt("requested_effort"),
        effective_effort=_opt("effective_effort"),
        provider_profile=_opt("provider_profile"),
        timeout_seconds=None if timeout_raw is None else float(timeout_raw),
        cancelled=fields.get("cancelled") == "true",
        cancel_reason=_opt("cancel_reason"),
        attempt_kind=_opt("attempt_kind"),
    )
    record.to_metadata_dict = lambda: {
        k: v for k, v in vars(record).items() if k != "to_metadata_dict"
    }
    return record


class _LlmLogCollector(logging.Handler):
    def __init__(self, records: list[SimpleNamespace]) -> None:
        super().__init__(logging.INFO)
        self._records = records

    def emit(self, record: logging.LogRecord) -> None:
        msg = record.getMessage()
        if msg.startswith("llm call "):
            self._records.append(_parse_llm_call_log(msg))


def _run_with_translator(
    translator: SentenceTranslator,
    fn,
    *,
    with_trace: bool = False,
) -> tuple[Any, list[SimpleNamespace], request_trace.RequestTrace | None]:
    records: list[SimpleNamespace] = []
    logger = logging.getLogger("wuwaterm.llm_transport")
    prev_level = logger.level
    if prev_level == logging.NOTSET or prev_level > logging.INFO:
        logger.setLevel(logging.INFO)
    handler = _LlmLogCollector(records)
    logger.addHandler(handler)
    trace = request_trace.start() if with_trace else None
    try:
        result = asyncio.run(fn(translator))
    finally:
        logger.removeHandler(handler)
        logger.setLevel(prev_level)
        if with_trace:
            request_trace.reset()
        asyncio.run(translator.aclose())
    return result, records, trace


# ---------------------------------------------------------------------------
# 1. Provider capability profiles & effort mapping
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("requested", "expected_effective", "expected_omitted", "expected_passthrough", "expected_extra"),
    [
        ("disabled", "disabled", False, True, {"thinking": {"type": "disabled"}}),
        ("minimal", "low", False, False, {"thinking": {"type": "enabled"}, "reasoning_effort": "low"}),
        ("low", "low", False, True, {"thinking": {"type": "enabled"}, "reasoning_effort": "low"}),
        ("medium", "high", False, False, {"thinking": {"type": "enabled"}, "reasoning_effort": "high"}),
        ("high", "high", False, True, {"thinking": {"type": "enabled"}, "reasoning_effort": "high"}),
        ("xhigh", "high", False, False, {"thinking": {"type": "enabled"}, "reasoning_effort": "high"}),
        ("max", "max", False, True, {"thinking": {"type": "enabled"}, "reasoning_effort": "max"}),
        ("ultra", "max", False, False, {"thinking": {"type": "enabled"}, "reasoning_effort": "max"}),
        ("omit", None, True, False, {}),
    ],
)
def test_deepseek_official_effort_mapping_and_wire_payload(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    requested: ConcreteThinkingMode,
    expected_effective: str | None,
    expected_omitted: bool,
    expected_passthrough: bool,
    expected_extra: dict[str, Any],
) -> None:
    resolution = DEFAULT_PROVIDER_PROFILE.resolve_effort(requested)
    assert resolution.requested_effort == requested
    assert resolution.effective_effort == expected_effective
    assert resolution.omitted is expected_omitted
    assert resolution.passthrough is expected_passthrough
    assert resolution.provider_profile == "openai_compatible_deepseek"
    assert resolution.extra_body == expected_extra
    for src, dst in (("minimal", "low"), ("medium", "high"), ("xhigh", "high"), ("max", "max"), ("ultra", "max")):
        assert DEEPSEEK_EFFORT_MAPPING[src] == dst

    monkeypatch.setenv(TRANSLATION_THINKING_ZH_EN_ENV, requested)
    llm = ScriptedLlm("Hello.")
    translator = SentenceTranslator(_make_encore_db(tmp_path), llm_transport=llm.transport)
    out, records, _ = _run_with_translator(translator, lambda t: t.translate_async("你好世界。", to_chinese=False))

    assert out == "Hello." and llm.calls == 1
    body = llm.body(0)
    assert {k: body[k] for k in ("thinking", "reasoning_effort") if k in body} == expected_extra
    assert len(records) == 1
    assert (records[0].requested_effort, records[0].effective_effort, records[0].provider_profile, records[0].cancelled) == (
        requested,
        expected_effective,
        "openai_compatible_deepseek",
        False,
    )


def test_custom_openai_compatible_and_neon_gateway_profiles(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    openai_res = OPENAI_REASONING_PROVIDER_PROFILE.resolve_effort("medium")
    assert openai_res.extra_body == {"reasoning_effort": "medium"}
    assert openai_res.effective_effort == "medium" and openai_res.passthrough is True
    assert OPENAI_REASONING_PROVIDER_PROFILE.resolve_effort("disabled").omitted is True

    assert NEON_GATEWAY_PROVIDER_PROFILE.resolve_effort("disabled").extra_body == {"reasoning_effort": "none"}
    assert NEON_GATEWAY_PROVIDER_PROFILE.resolve_effort("medium").extra_body == {"reasoning_effort": "medium"}
    assert NEON_GATEWAY_PROVIDER_PROFILE.resolve_effort("max").extra_body == {"reasoning_effort": "max"}

    custom_cfg = {
        "name": "neon_custom_gateway",
        "thinking_protocol": "custom_effort_mapping",
        "supports_structured_output": True,
        "supports_disable_thinking": True,
        "effort_field": "thought_level",
        "effort_mapping": {"minimal": "low", "low": "low", "medium": "medium", "high": "high", "xhigh": "high", "max": "max", "ultra": "max"},
        "enabled_extra_body": {"reasoning_mode": "adaptive"},
        "disabled_extra_body": {"thought_level": "off"},
        "max_reasoning_effort": "high",
    }
    monkeypatch.setenv(PROVIDER_CAPABILITIES_JSON_ENV, json.dumps(custom_cfg))
    monkeypatch.setenv(TRANSLATION_THINKING_ZH_EN_ENV, "max")

    resolved_profile = resolve_provider_profile_from_env()
    assert resolved_profile.name == "neon_custom_gateway"
    res = resolved_profile.resolve_effort("max")
    assert (res.requested_effort, res.effective_effort, res.passthrough) == ("max", "high", False)
    assert res.extra_body == {"reasoning_mode": "adaptive", "thought_level": "high"}
    assert resolved_profile.to_identity_dict() != DEFAULT_PROVIDER_PROFILE.to_identity_dict()

    llm = ScriptedLlm("Translated.")
    translator = build_translator(_make_encore_db(tmp_path))
    translator._llm_transport = llm.transport
    _, records, _ = _run_with_translator(translator, lambda t: t.translate_async("一段普通句子。", to_chinese=False))

    assert llm.calls == 1
    assert llm.body(0)["thought_level"] == "high" and llm.body(0)["reasoning_mode"] == "adaptive"
    assert "thinking" not in llm.body(0) and "reasoning_effort" not in llm.body(0)
    assert records[0].provider_profile is not None and records[0].provider_profile.startswith("custom:")
    assert "neon_custom_gateway" not in records[0].provider_profile
    assert (records[0].requested_effort, records[0].effective_effort) == ("max", "high")

    inherited = provider_profile_from_config({"base_profile": "neon_gateway", "name": "neon_tier_b", "effort_mapping": {"ultra": "xhigh"}})
    assert inherited.resolve_effort("ultra").effective_effort == "xhigh"


def test_invalid_provider_profile_env_falls_back_safely_without_leaking_value(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    secret_garbage = "SUPER_SECRET_TOKEN_12345"
    monkeypatch.setenv(PROVIDER_CAPABILITIES_JSON_ENV, secret_garbage)
    with caplog.at_level(logging.WARNING, logger="wuwaterm.provider_capabilities"):
        profile = resolve_provider_profile_from_env()
    assert profile == DEFAULT_PROVIDER_PROFILE and secret_garbage not in caplog.text


# ---------------------------------------------------------------------------
# 2. Dynamic reasoning planning & ambiguous candidate disambiguation
# ---------------------------------------------------------------------------


def test_dynamic_auto_reasoning_escalates_on_complexity_and_respects_ceiling_and_timeout() -> None:
    policy_auto = RequestPolicy(configured_thinking_en_zh="auto", timeout_seconds=45.0)
    simple_spec = build_translation_request_spec(_plain_plan("Good morning.", to_chinese=True), policy=policy_auto, model=TEST_MODEL)
    assert (simple_spec.thinking_mode, simple_spec.effective_effort) == ("low", "low")

    competing_plan = _plain_plan(
        "Tuner: pass me the Tuner.",
        to_chinese=True,
        references=(
            TermReference("Tuner", "调音师", "Tuner", "speaker", (TermOccurrence(0, 5, "Tuner", 0, 0, 5),)),
            TermReference("Tuner", "调谐器", "Tuner", "item", (TermOccurrence(19, 24, "Tuner", 0, 19, 24),)),
        ),
    )
    competing_spec = build_translation_request_spec(competing_plan, policy=policy_auto, model=TEST_MODEL)
    assert (competing_spec.thinking_mode, competing_spec.effective_effort) == ("high", "high")
    assert competing_spec.reasoning_decision is not None and "ambiguous_candidates" in competing_spec.reasoning_decision.reasons

    rich_context = TranslationContext(
        before=ContextBefore(source="Earlier on stage, the concert ended.", target="此前在舞台上，演出刚刚结束。"),
        precedents=(Precedent("encore", "ordinary_word", "返场", "audience demanded an encore", 0, 0, 6),),
        document_anchor=DocumentAnchor(topic="concert dialogue", section_heading="Finale", active_entities=("Encore",)),
        user_glossary_references=(UserGlossaryReference("g1", "standing ovation", "起立鼓掌", "zh", "community_term"),),
    )
    complex_text = (
        'After the final note faded, the conductor asked: "Did the audience mean an encore, '
        'or were they calling out to Encore herself?" Nobody answered immediately; instead, '
        "whispered debates rippled across the balcony, because the double meaning—both a "
        "musical curtain call and a Resonator's name—changed the whole line."
    )
    complex_plan = _plain_plan(
        complex_text,
        to_chinese=True,
        references=(TermReference("encore", "安可", "Encore", "resonator"),),
        context=rich_context,
    )

    spec_high = build_translation_request_spec(complex_plan, policy=policy_auto, model=TEST_MODEL)
    assert spec_high.thinking_mode == "high"
    assert spec_high.reasoning_decision is not None and spec_high.reasoning_decision.capped_by_ceiling is True
    assert "ceiling_clamped" in spec_high.reasoning_decision.reasons

    spec_max = build_translation_request_spec(
        complex_plan, policy=RequestPolicy(configured_thinking_en_zh="auto", auto_reasoning_ceiling="max", timeout_seconds=45.0), model=TEST_MODEL
    )
    assert (spec_max.thinking_mode, spec_max.effective_effort) == ("max", "max")
    assert spec_max.extra_body == {"thinking": {"type": "enabled"}, "reasoning_effort": "max"}

    spec_tight = build_translation_request_spec(
        complex_plan, policy=RequestPolicy(configured_thinking_en_zh="auto", auto_reasoning_ceiling="max", timeout_seconds=18.0), model=TEST_MODEL
    )
    assert spec_tight.thinking_mode == "low"
    assert spec_tight.reasoning_decision is not None and spec_tight.reasoning_decision.capped_by_timeout_or_budget is True
    assert "timeout_budget_guard" in spec_tight.reasoning_decision.reasons

    spec_explicit = build_translation_request_spec(complex_plan, policy=RequestPolicy(configured_thinking_en_zh="disabled"), model=TEST_MODEL)
    assert spec_explicit.thinking_mode == "disabled"
    assert spec_explicit.reasoning_decision is not None and spec_explicit.reasoning_decision.reasons == ("explicit_override",)


def test_ambiguous_encore_contexts_provide_non_locking_candidates_and_escalate_effort(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify '安可使用了共鸣技能。' vs 'The audience demanded an encore.' end-to-end."""
    monkeypatch.setenv(TRANSLATION_THINKING_ZH_EN_ENV, "auto")
    monkeypatch.setenv(TRANSLATION_THINKING_EN_ZH_ENV, "auto")

    llm = ScriptedLlm(
        responder=lambda _req, body, _idx: "Encore used her Resonance Skill." if "安可" in body["messages"][-1]["content"] else "观众要求返场。"
    )
    translator = SentenceTranslator(_make_encore_db(tmp_path), llm_transport=llm.transport)

    async def scenario(t: SentenceTranslator):
        exact_a, plan_a = t.plan_translation("安可使用了共鸣技能。", to_chinese=False)
        assert exact_a is None and plan_a is not None and plan_a.locks == ()
        meta_a = plan_a.term_planning_metadata()
        assert meta_a.has_ambiguous_candidates is True and meta_a.lock_candidate_collisions == ()
        assert any(c.source == "安可" for c in meta_a.ambiguous_candidates)
        spec_a = t.build_request_spec(plan_a)
        assert (spec_a.thinking_mode, spec_a.effective_effort) == ("high", "high")
        assert "安可 = Encore (resonator)" in spec_a.system_prompt and "__WUWA_TERM_" not in spec_a.user_prompt
        assert await t.translate_async("安可使用了共鸣技能。", to_chinese=False) == "Encore used her Resonance Skill."

        exact_b1, plan_b1 = t.plan_translation("The audience shouted Encore after the show.", to_chinese=True)
        assert exact_b1 is None and plan_b1 is not None and plan_b1.locks == () and plan_b1.has_ambiguous_candidates is True
        assert await t.translate_async("The audience shouted Encore after the show.", to_chinese=True) == "观众要求返场。"

        exact_b2, plan_b2 = t.plan_translation("The audience demanded an encore.", to_chinese=True)
        assert exact_b2 is None and plan_b2 is not None and plan_b2.locks == () and "__WUWA_TERM_" not in plan_b2.locked_text
        explicit_candidate_plan = TranslationPlan(
            source_text=plan_b2.source_text,
            prepared_text=plan_b2.prepared_text,
            locked_text=plan_b2.locked_text,
            locks=(),
            references=(TermReference("encore", "安可", "Encore", "resonator"),),
            to_chinese=True,
            dictionary_identity=plan_b2.dictionary_identity,
        )
        meta_b2 = explicit_candidate_plan.term_planning_metadata()
        assert meta_b2.has_ambiguous_candidates is True and meta_b2.guidance_mode == "contextual_candidates" and meta_b2.lock_candidate_collisions == ()
        spec_b2 = t.build_request_spec(explicit_candidate_plan)
        assert (spec_b2.thinking_mode, spec_b2.effective_effort) == ("high", "high")
        assert "ordinary English word" in spec_b2.system_prompt and "encore = 安可 (resonator)" in spec_b2.system_prompt
        assert "__WUWA_TERM_" not in spec_b2.user_prompt

    _, records, _ = _run_with_translator(translator, scenario)
    assert llm.calls == 2
    for body in llm.bodies:
        assert body["thinking"] == {"type": "enabled"} and body["reasoning_effort"] == "high"
        assert "__WUWA_TERM_" not in body["messages"][-1]["content"]
    assert [(r.requested_effort, r.effective_effort) for r in records] == [("high", "high"), ("high", "high")]


def test_demote_ambiguous_locks_rescues_erroneous_ambiguous_placeholder() -> None:
    placeholder = "__WUWA_TERM_1111111111111111_0000__"
    bad_plan = _plain_plan(
        "The audience demanded an Encore.",
        locked_text=f"The audience demanded an {placeholder}.",
        locks=((placeholder, "安可", "Encore"),),
        to_chinese=True,
    )
    safe_plan = bad_plan.without_ambiguous_locks()
    assert safe_plan.locks == () and safe_plan.locked_text == "The audience demanded an Encore."
    assert len(safe_plan.references) == 1 and safe_plan.references[0].source == "Encore"
    meta = safe_plan.term_planning_metadata()
    assert meta.has_ambiguous_candidates is True and meta.lock_candidate_collisions == ()

    p_astrite = "__WUWA_TERM_2222222222222222_0000__"
    text, locks, refs, mentions = demote_ambiguous_locks_with_mentions(
        f"{placeholder} collected {p_astrite}.",
        ((placeholder, "安可", "Encore"), (p_astrite, "星声", "Astrite")),
        (),
        to_chinese=True,
    )
    assert mentions == ()
    assert locks == ((p_astrite, "星声", "Astrite"),) and text == f"Encore collected {p_astrite}."
    assert [r.source for r in refs] == ["Encore"]
    mixed_meta = analyze_term_planning(locks, refs, to_chinese=True)
    assert mixed_meta.guidance_mode == "mixed"
    assert mixed_meta.locked_surfaces == ("Astrite",) and mixed_meta.candidate_only_surfaces == ("Encore",)


# ---------------------------------------------------------------------------
# 3. Timeout, cancellation propagation, slot release, and redacted metadata
# ---------------------------------------------------------------------------


def test_auto_high_timeout_falls_back_to_disabled_and_records_redacted_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv(TRANSLATION_THINKING_ZH_EN_ENV, "auto")
    llm = ScriptedLlm(
        responder=lambda req, _body, idx: httpx.ReadTimeout("first attempt timed out", request=req)
        if idx == 0
        else "Encore used Resonance Skill."
    )
    translator = SentenceTranslator(_make_encore_db(tmp_path), llm_timeout_seconds=45.0, llm_transport=llm.transport)
    with caplog.at_level(logging.INFO, logger="wuwaterm.llm_transport"):
        out, records, trace = _run_with_translator(
            translator, lambda t: t.translate_async("安可使用了共鸣技能。", to_chinese=False), with_trace=True
        )

    assert out == "Encore used Resonance Skill." and llm.calls == 2
    assert llm.body(0)["reasoning_effort"] == "high"
    assert llm.body(1)["thinking"] == {"type": "disabled"} and "reasoning_effort" not in llm.body(1)

    assert (records[0].outcome, records[0].requested_effort, records[0].effective_effort, records[0].attempt_kind, records[0].timeout_seconds, records[0].cancelled) == (
        "timeout", "high", "high", "initial", 45.0, False
    )
    assert (records[1].outcome, records[1].requested_effort, records[1].effective_effort, records[1].attempt_kind, records[1].timeout_seconds, records[1].cancelled) == (
        "ok", "disabled", "disabled", "timeout_fallback", 20.0, False
    )
    assert trace is not None
    assert (trace.configured_thinking, trace.initial_thinking_mode, trace.provider_profile, trace.timeout_fallback_attempts, trace.timeout_fallback_succeeded) == (
        "auto", "high", "openai_compatible_deepseek", 1, 1
    )
    dumped = caplog.text + json.dumps([r.to_metadata_dict() for r in records])
    for forbidden in (TEST_API_KEY, "mock-gateway.invalid", "安可", "Encore used Resonance Skill"):
        assert forbidden not in dumped


@pytest.mark.parametrize("use_budget_cancel", [False, True], ids=["task-cancel", "cooperative-budget-cancel"])
def test_inflight_cancel_propagates_releases_slot_and_never_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, use_budget_cancel: bool
) -> None:
    monkeypatch.setenv(TRANSLATION_THINKING_ZH_EN_ENV, "auto")
    entered = asyncio.Event()
    transport_cancelled = 0
    post_count = 0

    async def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal transport_cancelled, post_count
        post_count += 1
        if post_count == 1:
            entered.set()
            try:
                await asyncio.sleep(10.0)
            except asyncio.CancelledError:
                transport_cancelled += 1
                raise
        return llm_json_response("Recovered ok.")

    translator = SentenceTranslator(_make_encore_db(tmp_path), llm_max_concurrency=1, llm_transport=httpx.MockTransport(handler))

    async def scenario(t: SentenceTranslator) -> str:
        budget = OperationExecutionBudget.for_segments(1) if use_budget_cancel else None
        task = asyncio.create_task(
            t.translate_async("安可使用了共鸣技能。", to_chinese=False, propagate_errors=use_budget_cancel, execution_budget=budget)
        )
        await entered.wait()
        if use_budget_cancel:
            assert budget is not None
            budget.cancel("user_cancelled")
            with pytest.raises(llm_transport.LLMTranslationError) as caught:
                await task
            assert caught.value.reason == "cancelled"
        else:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        assert t._current_llm_slots().locked() is False
        return await t.translate_async("你好世界。", to_chinese=False)

    recovered, records, trace = _run_with_translator(translator, scenario, with_trace=not use_budget_cancel)
    assert recovered == "Recovered ok." and transport_cancelled == 1 and post_count == 2
    if not use_budget_cancel:
        assert trace is not None and trace.cancelled is True
        assert (records[0].requested_effort, records[0].effective_effort) == ("high", "high")
    else:
        assert records[0].cancel_reason == "user_cancelled"
    assert (records[0].outcome, records[0].cancelled, records[1].outcome, records[1].cancelled) == ("cancelled", True, "ok", False)


def test_cancel_after_initial_timeout_does_not_retry_or_mask_cancel_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(TRANSLATION_THINKING_EN_ZH_ENV, "auto")
    budget = OperationExecutionBudget.for_segments(1)
    llm = ScriptedLlm(
        responder=lambda req, _body, _idx: (budget.cancel("abort_during_timeout"), httpx.ReadTimeout("slow", request=req))[1]
    )
    translator = SentenceTranslator(_make_encore_db(tmp_path), llm_transport=llm.transport)

    async def run(t: SentenceTranslator):
        with pytest.raises(llm_transport.LLMTranslationError) as caught:
            await t.translate_async("Short line.", to_chinese=True, propagate_errors=True, execution_budget=budget)
        return caught.value

    caught_err, _, trace = _run_with_translator(translator, run, with_trace=True)
    assert llm.calls == 1 and caught_err.reason == "cancelled" and budget.corrective_calls_used == 0
    assert trace is not None and trace.timeout_fallback_attempts == 0 and trace.cancelled is True


def test_env_auto_ceiling_and_execution_metadata_dict(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(TRANSLATION_THINKING_EN_ZH_ENV, "auto")
    monkeypatch.setenv(TRANSLATION_THINKING_AUTO_CEILING_ENV, "max")
    policy = resolve_request_policy_from_env(to_chinese=True)
    assert policy.auto_reasoning_ceiling == "max"

    plan = _plain_plan(
        "The audience demanded an encore.",
        to_chinese=True,
        references=(TermReference("encore", "安可", "Encore", "resonator"),),
    )
    spec = build_translation_request_spec(plan, policy=policy, provider_profile=NEON_GATEWAY_PROVIDER_PROFILE, model=TEST_MODEL, timeout_override=35.0)
    meta = spec.execution_metadata_dict()
    assert (meta["requested_effort"], meta["effective_effort"], meta["provider_profile"], meta["timeout_seconds"], meta["cancelled"]) == (
        "high", "high", "neon_gateway", 35.0, False
    )
    assert meta["term_planning"]["ambiguous_candidate_count"] == 1 and meta["term_planning"]["disambiguation_required"] is True
    assert "encore" not in json.dumps(meta).lower() and "audience" not in json.dumps(meta).lower()


# ---------------------------------------------------------------------------
# 4. Regression tests for review findings
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("queued_drain", [False, True], ids=["client-18s", "post-slot-18s"])
def test_post_slot_budget_and_client_timeout_align_effort_and_recorded_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, queued_drain: bool
) -> None:
    """Finding 1A: auto effort & recorded timeout must match actual post-slot budget."""
    monkeypatch.setenv(TRANSLATION_THINKING_ZH_EN_ENV, "auto")
    db_path = _make_encore_db(tmp_path)
    llm = ScriptedLlm("Encore used Resonance Skill.")
    now = [100.0]
    budget = OperationExecutionBudget.for_segments(1, timeout_seconds=40.0, clock=lambda: now[0]) if queued_drain else None
    translator = SentenceTranslator(
        db_path,
        llm_timeout_seconds=45.0 if queued_drain else 18.0,
        llm_max_concurrency=1 if queued_drain else 4,
        llm_transport=llm.transport,
    )

    async def scenario(t: SentenceTranslator) -> None:
        if queued_drain:
            slots = t._current_llm_slots()
            await slots.acquire()
            task = asyncio.create_task(t.translate_async("安可使用了共鸣技能。", to_chinese=False, execution_budget=budget))
            await asyncio.sleep(0)
            now[0] = 122.0
            slots.release()
            await task
        else:
            await t.translate_async("安可使用了共鸣技能。", to_chinese=False)

    _, records, _ = _run_with_translator(translator, scenario)
    assert llm.body(0)["reasoning_effort"] == "low"
    assert llm.read_timeouts[0] == pytest.approx(18.0)
    assert records[0].requested_effort == "low" and records[0].timeout_seconds == pytest.approx(18.0)


@pytest.mark.parametrize("ceiling", ["disabled", "minimal"])
def test_paragraph_repair_respects_auto_reasoning_ceiling(ceiling: ConcreteThinkingMode) -> None:
    """Finding 1B: paragraph_repair_thinking_mode must never exceed auto_reasoning_ceiling."""
    policy = RequestPolicy(configured_thinking_en_zh="auto", auto_reasoning_ceiling=ceiling)
    assert policy.paragraph_repair_thinking_mode(to_chinese=True, initial_thinking_mode="disabled", lock_count=1) == ceiling


@pytest.mark.parametrize(("cancel_reason", "timeout_race"), [("user_cancelled", False), ("client_disconnected", True)])
def test_cooperative_cancel_race_with_response_and_timeout_always_records_cancelled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cancel_reason: str, timeout_race: bool
) -> None:
    """Finding 2: cooperative cancel racing with HTTP 200 or ReadTimeout never returns ok/timeout."""
    monkeypatch.setenv(TRANSLATION_THINKING_ZH_EN_ENV, "disabled")
    budget = OperationExecutionBudget.for_segments(1)

    def race_responder(req: httpx.Request, _body: dict[str, Any], _idx: int):
        budget.cancel(cancel_reason)
        if timeout_race:
            raise httpx.ReadTimeout("raced timeout", request=req)
        return "MUST NOT BE RETURNED"

    llm = ScriptedLlm(responder=race_responder)
    translator = SentenceTranslator(_make_encore_db(tmp_path), llm_transport=llm.transport)

    async def run(t: SentenceTranslator):
        with pytest.raises(llm_transport.LLMTranslationError) as caught:
            await t.translate_async("你好世界。", to_chinese=False, propagate_errors=True, execution_budget=budget)
        return caught.value

    caught_err, records, _ = _run_with_translator(translator, run)
    assert caught_err.reason == "cancelled" and len(records) == 1
    assert (records[0].outcome, records[0].cancelled, records[0].cancel_reason) == ("cancelled", True, cancel_reason)


@pytest.mark.parametrize(
    ("bad_cfg", "match"),
    [
        ({"supports_structured_output": "false"}, "supports_structured_output must be a boolean"),
        ({"supports_disable_thinking": "false"}, "supports_disable_thinking must be a boolean"),
        ({"effort_mapping": {"high": None}}, "effort_mapping"),
        ({"effort_mapping": {"high": 123}}, "effort_mapping"),
        ({"name": "bad_float_gw", "enabled_extra_body": {"scale": float("nan")}}, "finite"),
        ({"name": "bad_float_gw", "enabled_extra_body": {"scale": float("inf")}}, "finite"),
        ({"name": "bad_float_gw", "enabled_extra_body": {"scale": float("-inf")}}, "finite"),
        ({"name": "bad-\ud800-name"}, "UTF-8"),
        ({"name": "bad_body", "enabled_extra_body": {"tag": "bad-\udfff"}}, "UTF-8"),
    ],
)
def test_provider_config_rejects_invalid_values(bad_cfg: dict[str, Any], match: str) -> None:
    with pytest.raises(ValueError, match=match):
        provider_profile_from_config(bad_cfg)


def test_provider_config_lossless_structure_thaw_and_invalid_env_json(monkeypatch: pytest.MonkeyPatch) -> None:
    """Finding 3 + Follow-up 3: lossless {} vs [[k, v]] round-trip and NaN/Inf/surrogate env fallback."""
    profile = provider_profile_from_config(
        {
            "name": "nested_json_gateway",
            "thinking_protocol": "custom_effort_mapping",
            "enabled_extra_body": {"options": {}, "pairs": [["k1", 1], ["k2", 2]], "empty_list": []},
            "disabled_extra_body": {"options": {}},
        }
    )
    res_high = profile.resolve_effort("high")
    assert res_high.extra_body == {"options": {}, "pairs": [["k1", 1], ["k2", 2]], "empty_list": [], "reasoning_effort": "high"}
    assert isinstance(res_high.extra_body["options"], dict) and isinstance(res_high.extra_body["pairs"], list) and isinstance(res_high.extra_body["empty_list"], list)
    assert profile.resolve_effort("disabled").extra_body == {"options": {}}

    for bad_env in (
        '{"name": "nan_gw", "enabled_extra_body": {"scale": NaN}}',
        '{"name": "inf_gw", "enabled_extra_body": {"scale": Infinity}}',
        '{"name": "surrogate_\\ud800_gw"}',
    ):
        monkeypatch.setenv(PROVIDER_CAPABILITIES_JSON_ENV, bad_env)
        assert resolve_provider_profile_from_env() == DEFAULT_PROVIDER_PROFILE


def test_without_ambiguous_locks_remaps_scoped_reference_and_ambiguous_mention_offsets() -> None:
    """Finding 4: demoting placeholders remaps downstream reference and mention coordinates."""
    placeholder = "__WUWA_TERM_1111111111111111_0000__"
    locked_text = f"{placeholder}和椿以及秧在战斗。"
    camellya_start, yang_start = locked_text.index("椿"), locked_text.index("秧")

    plan = _plain_plan(
        "安可和椿以及秧在战斗。",
        locked_text=locked_text,
        locks=((placeholder, "安可", "Encore"),),
        references=(
            TermReference("椿", "椿", "Camellya", "resonator", (TermOccurrence(3, 4, "椿", 0, camellya_start, camellya_start + 1),), reason="single_char_name_mention"),
        ),
        ambiguous=(
            AmbiguousMention(
                "秧", "秧", "Yangyang", "resonator",
                TermOccurrence(6, 7, "秧", 0, yang_start, yang_start + 1),
                ContextEvaluation((EvidenceHit("same_paragraph_entity", ((3, 4),)), EvidenceHit("position_context", ((0, 2),)))),
            ),
        ),
        to_chinese=False,
    )

    safe_plan = plan.without_ambiguous_locks()
    assert safe_plan.locked_text == "安可和椿以及秧在战斗。"
    occ = next(ref for ref in safe_plan.references if ref.source == "椿").occurrences[0]
    assert (occ.model_start, occ.model_end) == (3, 4) and safe_plan.locked_text[occ.model_start : occ.model_end] == "椿"
    amb_occ = safe_plan.ambiguous[0].occurrence
    assert (amb_occ.model_start, amb_occ.model_end) == (6, 7) and safe_plan.locked_text[amb_occ.model_start : amb_occ.model_end] == "秧"

    spec = build_translation_request_spec(safe_plan, policy=RequestPolicy(ambiguous_mention_exposure="scoped_alternative"), model=TEST_MODEL)
    assert "Scoped term references:" in spec.system_prompt and "Low-confidence name candidates:" in spec.system_prompt


def test_custom_profile_name_and_free_text_cancel_reason_are_redacted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Finding 5: custom profile names and free-text cancel reasons never leak to logs/observers."""
    secret_profile_name, secret_cancel_reason, secret_effort_wire = (
        "sk-secret-gateway-name-777",
        "abort-token-secret-888",
        "sk-secret-wire-effort-999",
    )
    custom_profile = provider_profile_from_config({"name": secret_profile_name, "effort_mapping": {"high": secret_effort_wire}})
    monkeypatch.setenv(TRANSLATION_THINKING_ZH_EN_ENV, "high")
    budget = OperationExecutionBudget.for_segments(1)
    llm = ScriptedLlm(responder=lambda _req, _body, _idx: (budget.cancel(secret_cancel_reason), "late")[1])
    translator = SentenceTranslator(_make_encore_db(tmp_path), llm_transport=llm.transport, provider_profile=custom_profile)

    async def run(t: SentenceTranslator):
        with pytest.raises(llm_transport.LLMTranslationError) as caught:
            await t.translate_async("你好世界。", to_chinese=False, propagate_errors=True, execution_budget=budget)
        return caught.value

    with caplog.at_level(logging.INFO, logger="wuwaterm.llm_transport"):
        caught_err, records, trace = _run_with_translator(translator, run, with_trace=True)

    assert caught_err.reason == "cancelled" and len(records) == 1
    assert records[0].provider_profile and records[0].provider_profile.startswith("custom:")
    assert records[0].effective_effort and records[0].effective_effort.startswith("custom:")
    assert records[0].cancel_reason == "custom"

    spec = build_translation_request_spec(
        _plain_plan("你好世界。"), policy=RequestPolicy(configured_thinking_zh_en="high"), provider_profile=custom_profile, model=TEST_MODEL
    )
    exec_meta = spec.execution_metadata_dict(cancelled=True, cancel_reason=secret_cancel_reason)
    assert exec_meta["provider_profile"].startswith("custom:") and exec_meta["cancel_reason"] == "custom"

    combined = caplog.text + json.dumps(records[0].to_metadata_dict()) + json.dumps(exec_meta) + str(trace.provider_profile) + str(trace.effective_effort)
    for forbidden in (secret_profile_name, secret_cancel_reason, secret_effort_wire):
        assert forbidden not in combined


@pytest.mark.parametrize(
    ("profile_factory", "check_omitted"),
    [
        (lambda: OPENAI_REASONING_PROVIDER_PROFILE, False),
        (
            lambda: provider_profile_from_config({"name": "effort_only_proxy", "effort_mapping": {"low": "low", "high": "high"}}),
            True,
        ),
    ],
    ids=["openai-no-disable", "custom-effort-only"],
)
def test_profile_without_disable_thinking_skips_timeout_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, profile_factory, check_omitted: bool
) -> None:
    """Profiles without supports_disable_thinking=True must not trigger disabled timeout retry."""
    monkeypatch.setenv(TRANSLATION_THINKING_EN_ZH_ENV, "auto")
    profile = profile_factory()
    if check_omitted:
        assert profile.resolve_effort("disabled").omitted is True and profile.has_explicit_disable_thinking() is False

    policy = RequestPolicy(configured_thinking_en_zh="auto", timeout_seconds=45.0)
    assert policy.allows_timeout_fallback(to_chinese=True, initial_thinking_mode="low", provider_profile=profile) is False

    llm = ScriptedLlm(responder=lambda req, _body, _idx: httpx.ReadTimeout("timed out", request=req))
    translator = SentenceTranslator(_make_encore_db(tmp_path), llm_transport=llm.transport, provider_profile=profile)

    async def run(t: SentenceTranslator):
        with pytest.raises(llm_transport.LLMTranslationError) as caught:
            await t.translate_async("Short line that times out.", to_chinese=True, propagate_errors=True)
        return caught.value

    caught_err, _, _ = _run_with_translator(translator, run)
    assert caught_err.reason == "timeout" and llm.calls == 1


def test_paragraph_repair_downgrades_high_to_low_when_remaining_window_is_tight(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Follow-up 1: paragraph repair applies its own post-slot remaining timeout window."""
    monkeypatch.setenv(TRANSLATION_THINKING_ZH_EN_ENV, "auto")
    now = [100.0]
    budget = OperationExecutionBudget.for_segments(1, timeout_seconds=45.0, clock=lambda: now[0])

    def responder(_req: httpx.Request, _body: dict[str, Any], idx: int) -> str:
        if idx == 0:
            now[0] = 125.0
            return "Encore used Resonance Skill in one merged paragraph."
        return "Encore arrived.\n\nShe used Resonance Skill."

    llm = ScriptedLlm(responder=responder)
    translator = SentenceTranslator(_make_encore_db(tmp_path), llm_timeout_seconds=45.0, llm_transport=llm.transport)
    out, records, _ = _run_with_translator(
        translator,
        lambda t: t.translate_async("安可来了。\n\n她使用了共鸣技能。", to_chinese=False, context=TranslationContext(), execution_budget=budget),
    )

    assert out == "Encore arrived.\n\nShe used Resonance Skill." and llm.calls == 2
    assert (llm.body(0)["reasoning_effort"], llm.body(1)["reasoning_effort"]) == ("high", "low")
    assert llm.read_timeouts[1] == pytest.approx(18.0)
    assert (records[0].attempt_kind, records[0].requested_effort) == ("initial", "high")
    assert (records[1].attempt_kind, records[1].requested_effort) == ("paragraph_repair", "low")
    assert records[1].timeout_seconds == pytest.approx(18.0)


def test_cooperative_cancel_during_truncated_response_records_cancelled_in_observer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Follow-up 2: finish_reason=length racing with cancel records cancelled everywhere."""
    monkeypatch.setenv(TRANSLATION_THINKING_ZH_EN_ENV, "disabled")
    budget = OperationExecutionBudget.for_segments(1)
    llm = ScriptedLlm(
        responder=lambda _req, _body, _idx: (budget.cancel("user_cancelled"), llm_json_response("partial", finish_reason="length"))[1]
    )
    translator = SentenceTranslator(_make_encore_db(tmp_path), llm_transport=llm.transport)

    async def run(t: SentenceTranslator):
        with pytest.raises(llm_transport.LLMTranslationError) as caught:
            await t.translate_async("你好世界。", to_chinese=False, propagate_errors=True, execution_budget=budget)
        return caught.value

    caught_err, records, _ = _run_with_translator(translator, run)
    assert caught_err.reason == "cancelled" and len(records) == 1
    assert (records[0].outcome, records[0].cancelled, records[0].cancel_reason) == ("cancelled", True, "user_cancelled")


def test_custom_prefix_profile_name_cannot_bypass_hashing_and_matches_across_layers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Follow-up 4: custom:<8-hex>-shaped raw names still hash once identically everywhere."""
    spoofed_name, spoofed_effort = "custom:deadbeef", "custom:01234567"
    profile = provider_profile_from_config({"name": spoofed_name, "effort_mapping": {"high": spoofed_effort}})
    monkeypatch.setenv(TRANSLATION_THINKING_ZH_EN_ENV, "high")
    llm = ScriptedLlm("Hi.")
    translator = SentenceTranslator(_make_encore_db(tmp_path), llm_transport=llm.transport, provider_profile=profile)

    with caplog.at_level(logging.INFO, logger="wuwaterm.llm_transport"):
        _, records, trace = _run_with_translator(translator, lambda t: t.translate_async("你好世界。", to_chinese=False), with_trace=True)

    spec = build_translation_request_spec(_plain_plan("你好世界。"), policy=RequestPolicy(configured_thinking_zh_en="high"), provider_profile=profile, model=TEST_MODEL)
    exec_meta = spec.execution_metadata_dict()
    effort_meta = profile.resolve_effort("high").to_metadata_dict()

    assert records[0].provider_profile != spoofed_name and records[0].effective_effort != spoofed_effort
    assert spoofed_name not in caplog.text and spoofed_effort not in caplog.text
    assert trace is not None
    assert effort_meta["provider_profile"] == exec_meta["provider_profile"] == records[0].provider_profile == trace.provider_profile
    assert effort_meta["effective_effort"] == exec_meta["effective_effort"] == records[0].effective_effort == trace.effective_effort


def test_translator_env_provider_profile_aligns_with_operation_identity_and_redaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Runtime build_translator env resolution aligns with OperationIdentity and redaction."""
    db_path = _make_encore_db(tmp_path)
    plan = _plain_plan("你好世界。")
    policy = RequestPolicy(configured_thinking_zh_en="high")

    def op_id(translator: SentenceTranslator):
        return build_translation_request_spec(plan, policy=policy, provider_profile=translator._provider_profile, model=TEST_MODEL).operation_identity(
            policy, translator._provider_profile
        )

    t_default = build_translator(db_path)
    try:
        assert t_default._provider_profile == DEFAULT_PROVIDER_PROFILE
        op_default = op_id(t_default)
        assert op_default.provider_profile_sha256 == sha256_bytes(canonical_json(DEFAULT_PROVIDER_PROFILE.to_identity_dict()))
    finally:
        asyncio.run(t_default.aclose())

    monkeypatch.setenv(PROVIDER_PROFILE_ENV, "neon_gateway")
    t_neon = build_translator(db_path)
    try:
        assert t_neon._provider_profile == NEON_GATEWAY_PROVIDER_PROFILE
        op_neon = op_id(t_neon)
        assert op_neon.provider_profile_sha256 != op_default.provider_profile_sha256 and op_neon.operation_sha256 != op_default.operation_sha256
    finally:
        asyncio.run(t_neon.aclose())

    t_override = build_translator(db_path, provider_profile=DEFAULT_PROVIDER_PROFILE)
    try:
        assert t_override._provider_profile == DEFAULT_PROVIDER_PROFILE
    finally:
        asyncio.run(t_override.aclose())

    secret_name = "sk-eval-secret-profile"
    monkeypatch.setenv(
        PROVIDER_CAPABILITIES_JSON_ENV,
        json.dumps({"name": secret_name, "effort_mapping": {"low": "low", "high": "high"}, "disabled_extra_body": {"reasoning_effort": "none"}}),
    )
    t_custom = build_translator(db_path)
    try:
        assert t_custom._provider_profile.name == secret_name
        spec_custom = build_translation_request_spec(plan, policy=policy, provider_profile=t_custom._provider_profile, model=TEST_MODEL)
        assert spec_custom.operation_identity(policy, t_custom._provider_profile).provider_profile_sha256 not in {
            op_default.provider_profile_sha256,
            op_neon.provider_profile_sha256,
        }
        exec_meta = spec_custom.execution_metadata_dict()
        assert exec_meta["provider_profile"] == redact_provider_profile_name(secret_name)
        assert secret_name not in json.dumps(exec_meta)
    finally:
        asyncio.run(t_custom.aclose())


def test_direct_sentence_translator_stays_on_default_profile_while_runtime_entries_honor_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Direct SentenceTranslator stays on DEFAULT_PROVIDER_PROFILE while runtime entrypoints resolve env."""
    from wuwaterm_api.app import create_app
    from wuwaterm_api.settings import ApiSettings

    db_path = _make_encore_db(tmp_path)
    monkeypatch.setenv(PROVIDER_PROFILE_ENV, "neon_gateway")

    direct_llm = ScriptedLlm("Hello.")
    direct_translator = SentenceTranslator(db_path, llm_transport=direct_llm.transport)
    assert direct_translator._provider_profile == DEFAULT_PROVIDER_PROFILE
    out_direct, _, _ = _run_with_translator(direct_translator, lambda t: t.translate_async("你好世界。", to_chinese=False))
    assert out_direct == "Hello." and direct_llm.calls == 1
    assert direct_llm.body(0).get("thinking") == {"type": "disabled"} and "reasoning_effort" not in direct_llm.body(0)

    app_llm = ScriptedLlm("Hello.")
    app_translator = build_translator(db_path)
    app_translator._llm_transport = app_llm.transport
    assert app_translator._provider_profile == NEON_GATEWAY_PROVIDER_PROFILE
    out_app, _, _ = _run_with_translator(app_translator, lambda t: t.translate_async("你好世界。", to_chinese=False))
    assert out_app == "Hello." and app_llm.calls == 1
    assert app_llm.body(0).get("reasoning_effort") == "none" and "thinking" not in app_llm.body(0)

    api_app = create_app(ApiSettings(db_path=db_path, device_db_path=tmp_path / "devices.db"))
    try:
        assert api_app.state.translator._provider_profile == NEON_GATEWAY_PROVIDER_PROFILE
    finally:
        asyncio.run(api_app.state.translator.aclose())


@pytest.mark.parametrize(
    ("base_profile", "expected_effective", "expected_omitted", "expected_extra"),
    [
        ("deepseek", "disabled", False, {"thinking": {"type": "disabled"}}),
        ("neon_gateway", "none", False, {"reasoning_effort": "none"}),
        ("openai_reasoning", None, True, {}),
    ],
)
def test_max_reasoning_effort_disabled_preserves_requested_effort(
    base_profile: str, expected_effective: str | None, expected_omitted: bool, expected_extra: dict[str, Any]
) -> None:
    """Clamping an active effort down to disabled preserves requested_effort metadata."""
    capped = provider_profile_from_config({"base_profile": base_profile, "name": f"{base_profile}_capped_disabled", "max_reasoning_effort": "disabled"})
    res = capped.resolve_effort("high")
    assert (res.requested_effort, res.effective_effort, res.omitted, res.passthrough, res.extra_body) == (
        "high", expected_effective, expected_omitted, False, expected_extra
    )
    if base_profile == "deepseek":
        spec = build_translation_request_spec(_plain_plan("你好世界。"), policy=RequestPolicy(configured_thinking_zh_en="high"), provider_profile=capped, model=TEST_MODEL)
        assert (spec.requested_effort, spec.effective_effort, spec.extra_body) == ("high", "disabled", expected_extra)
