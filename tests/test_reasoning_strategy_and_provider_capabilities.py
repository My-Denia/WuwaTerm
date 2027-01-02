"""Zero-cost MockTransport tests for built-in provider profiles and cancellation.

Every test runs strictly offline against ``httpx.MockTransport`` with socket
connections blocked, verifying:
1. Built-in DeepSeek, OpenAI reasoning, and omit_all profiles and exact
   outbound JSON wire bodies;
2. Ambiguous term context keeping candidates non-locking;
3. Redacted request metadata, explicit cancellation, post-slot budgets, and
   concurrency slot release.
"""

from __future__ import annotations

import asyncio
import logging
import socket
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import httpx
import pytest

from tests._product_test_helpers import ScriptedLlm, clear_llm_env, enable_llm_env, llm_json_response, make_terms_db
from wuwaterm import llm_transport, request_trace
from wuwaterm.application import TranslationContext, build_translator
from wuwaterm.models import TermRecord
from wuwaterm.provider_capabilities import (
    DEFAULT_PROVIDER_PROFILE,
    OMIT_ALL_PROVIDER_PROFILE,
    OPENAI_PROVIDER_PROFILE,
    OPENAI_REASONING_PROVIDER_PROFILE,
    PROVIDER_PROFILE_ENV,
    ConcreteThinkingMode,
    ProviderProfile,
    redact_effective_effort,
    redact_provider_profile_name,
    resolve_provider_profile_from_env,
)
from wuwaterm.sentence import SentenceTranslator
from wuwaterm.translation_plan import (
    TRANSLATION_THINKING_EN_ZH_ENV,
    TRANSLATION_THINKING_ZH_EN_ENV,
    OperationExecutionBudget,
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

    clear_llm_env(
        monkeypatch,
        extra=(TRANSLATION_THINKING_ZH_EN_ENV, TRANSLATION_THINKING_EN_ZH_ENV, PROVIDER_PROFILE_ENV),
    )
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
    return SimpleNamespace(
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
# 1. Built-in provider capability profiles & wire mapping
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("requested", "expected_effective", "expected_extra"),
    [
        ("disabled", "disabled", {"thinking": {"type": "disabled"}}),
        ("low", "low", {"thinking": {"type": "enabled"}, "reasoning_effort": "low"}),
        ("medium", "high", {"thinking": {"type": "enabled"}, "reasoning_effort": "high"}),
        ("high", "high", {"thinking": {"type": "enabled"}, "reasoning_effort": "high"}),
        ("omit", None, {}),
    ],
)
def test_deepseek_effort_mapping_and_wire_payload(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    requested: ConcreteThinkingMode,
    expected_effective: str | None,
    expected_extra: dict[str, Any],
) -> None:
    resolution = DEFAULT_PROVIDER_PROFILE.resolve_effort(requested)
    assert resolution.requested_effort == requested
    assert resolution.effective_effort == expected_effective
    assert resolution.provider_profile == "openai_compatible_deepseek"
    assert resolution.extra_body == expected_extra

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


def test_openai_reasoning_and_omit_all_profiles() -> None:
    for mode in ("low", "medium", "high"):
        res = OPENAI_REASONING_PROVIDER_PROFILE.resolve_effort(mode)
        assert res.extra_body == {"reasoning_effort": mode}
        assert res.effective_effort == mode
    assert OPENAI_REASONING_PROVIDER_PROFILE.resolve_effort("disabled").extra_body == {}
    assert OPENAI_REASONING_PROVIDER_PROFILE.resolve_effort("omit").extra_body == {}
    assert OPENAI_REASONING_PROVIDER_PROFILE.max_tokens_field == "max_completion_tokens"
    assert OPENAI_REASONING_PROVIDER_PROFILE.supports_temperature is False
    assert OPENAI_PROVIDER_PROFILE.max_tokens_field == "max_tokens"
    assert OPENAI_PROVIDER_PROFILE.supports_temperature is True
    for mode in ("disabled", "low", "medium", "high", "omit"):
        assert OPENAI_PROVIDER_PROFILE.resolve_effort(mode).extra_body == {}
        assert OMIT_ALL_PROVIDER_PROFILE.resolve_effort(mode).extra_body == {}


def test_invalid_provider_profile_env_falls_back_safely_without_leaking_value(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    secret_garbage = "SUPER_SECRET_TOKEN_12345"
    monkeypatch.setenv(PROVIDER_PROFILE_ENV, secret_garbage)
    with caplog.at_level(logging.WARNING, logger="wuwaterm.provider_capabilities"):
        profile = resolve_provider_profile_from_env()
    assert profile == DEFAULT_PROVIDER_PROFILE and secret_garbage not in caplog.text


def test_provider_profile_rejects_invalid_values() -> None:
    with pytest.raises(ValueError, match="non-empty"):
        ProviderProfile(name="   ")
    with pytest.raises(ValueError, match="UTF-8"):
        ProviderProfile(name="bad-\ud800-name")
    with pytest.raises(ValueError, match="thinking_protocol"):
        ProviderProfile(name="bad", thinking_protocol=cast(Any, "unknown"))
    with pytest.raises(ValueError, match="thinking mode"):
        DEFAULT_PROVIDER_PROFILE.resolve_effort(cast(Any, "ultra"))


# ---------------------------------------------------------------------------
# 2. Cancellation races, redaction, and runtime wiring
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("cancel_reason", "race"), [
    ("user_cancelled", "success"), ("client_disconnected", "timeout"), ("user_cancelled", "status"),
])
def test_cooperative_cancel_race_with_response_and_timeout_always_records_cancelled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cancel_reason: str, race: str
) -> None:
    """Cooperative cancellation wins even after the response has arrived."""
    monkeypatch.setenv(TRANSLATION_THINKING_ZH_EN_ENV, "disabled")
    budget = OperationExecutionBudget.for_segments(1)

    class CancelOnStatus(httpx.Response):
        def raise_for_status(self):
            budget.cancel(cancel_reason)
            return super().raise_for_status()

    def race_responder(req: httpx.Request, _body: dict[str, Any], _idx: int):
        if race == "status":
            return CancelOnStatus(503)
        budget.cancel(cancel_reason)
        if race == "timeout":
            raise httpx.ReadTimeout("raced timeout", request=req)
        return "MUST NOT BE RETURNED"

    llm = ScriptedLlm(responder=race_responder)
    translator = SentenceTranslator(_make_encore_db(tmp_path), llm_transport=llm.transport)

    async def run(t: SentenceTranslator):
        with pytest.raises(llm_transport.LLMTranslationError) as caught:
            await t.translate_async("你好世界。", to_chinese=False, propagate_errors=True, execution_budget=budget)
        return caught.value

    caught_err, records, _ = _run_with_translator(translator, run)
    assert caught_err.reason == "cancelled" and len(records) == llm.calls == 1
    if race == "status":
        assert records[0].status_code == 503
        assert isinstance(caught_err.__cause__, httpx.HTTPStatusError)
    assert (records[0].outcome, records[0].cancelled, records[0].cancel_reason) == ("cancelled", True, cancel_reason)


def test_custom_profile_name_and_free_text_cancel_reason_are_redacted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    secret_profile_name, secret_cancel_reason = (
        "sk-secret-gateway-name-777",
        "abort-token-secret-888",
    )
    custom_profile = ProviderProfile(
        name=secret_profile_name, thinking_protocol="openai_reasoning_effort"
    )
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
    assert records[0].cancel_reason == "custom"

    assert trace is not None
    combined = caplog.text + str(trace.provider_profile) + str(trace.effective_effort)
    for forbidden in (secret_profile_name, secret_cancel_reason):
        assert forbidden not in combined


def test_cooperative_cancel_during_truncated_response_records_cancelled_in_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """finish_reason=length racing with cancel records cancelled everywhere."""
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
    """custom:<8-hex>-shaped raw names still hash identically everywhere."""
    spoofed_name, spoofed_effort = "custom:deadbeef", "custom:01234567"
    assert redact_effective_effort(spoofed_effort) != spoofed_effort
    profile = ProviderProfile(name=spoofed_name, thinking_protocol="openai_reasoning_effort")
    monkeypatch.setenv(TRANSLATION_THINKING_ZH_EN_ENV, "high")
    llm = ScriptedLlm("Hi.")
    translator = SentenceTranslator(_make_encore_db(tmp_path), llm_transport=llm.transport, provider_profile=profile)

    with caplog.at_level(logging.INFO, logger="wuwaterm.llm_transport"):
        _, records, trace = _run_with_translator(translator, lambda t: t.translate_async("你好世界。", to_chinese=False), with_trace=True)

    assert records[0].provider_profile != spoofed_name
    assert spoofed_name not in caplog.text
    assert trace is not None
    assert redact_provider_profile_name(spoofed_name) == records[0].provider_profile == trace.provider_profile


def test_translator_env_provider_profile_and_redaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = _make_encore_db(tmp_path)

    t_default = build_translator(db_path)
    try:
        assert t_default._provider_profile == DEFAULT_PROVIDER_PROFILE
    finally:
        asyncio.run(t_default.aclose())

    monkeypatch.setenv(PROVIDER_PROFILE_ENV, "openai_reasoning")
    t_openai = build_translator(db_path)
    try:
        assert t_openai._provider_profile == OPENAI_REASONING_PROVIDER_PROFILE
        assert t_openai._provider_profile.to_identity_dict() != DEFAULT_PROVIDER_PROFILE.to_identity_dict()
    finally:
        asyncio.run(t_openai.aclose())

    t_override = build_translator(db_path, provider_profile=DEFAULT_PROVIDER_PROFILE)
    try:
        assert t_override._provider_profile == DEFAULT_PROVIDER_PROFILE
    finally:
        asyncio.run(t_override.aclose())


def test_direct_sentence_translator_stays_on_default_profile_while_runtime_entries_honor_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from wuwaterm_api.app import create_app
    from wuwaterm_api.settings import ApiSettings

    db_path = _make_encore_db(tmp_path)
    monkeypatch.setenv(PROVIDER_PROFILE_ENV, "openai_reasoning")
    monkeypatch.setenv(TRANSLATION_THINKING_ZH_EN_ENV, "medium")

    direct_llm = ScriptedLlm("Hello.")
    direct_translator = SentenceTranslator(db_path, llm_transport=direct_llm.transport)
    assert direct_translator._provider_profile == DEFAULT_PROVIDER_PROFILE
    out_direct, _, _ = _run_with_translator(direct_translator, lambda t: t.translate_async("你好世界。", to_chinese=False))
    assert out_direct == "Hello." and direct_llm.calls == 1
    assert direct_llm.body(0).get("thinking") == {"type": "enabled"}
    assert direct_llm.body(0).get("reasoning_effort") == "high"

    app_llm = ScriptedLlm("Hello.")
    app_translator = build_translator(db_path)
    app_translator._llm_transport = app_llm.transport
    assert app_translator._provider_profile == OPENAI_REASONING_PROVIDER_PROFILE
    out_app, _, _ = _run_with_translator(app_translator, lambda t: t.translate_async("你好世界。", to_chinese=False))
    assert out_app == "Hello." and app_llm.calls == 1
    assert app_llm.body(0).get("reasoning_effort") == "medium"
    assert "thinking" not in app_llm.body(0) and "temperature" not in app_llm.body(0)

    api_app = create_app(ApiSettings(db_path=db_path, device_db_path=tmp_path / "devices.db"))
    try:
        assert api_app.state.translator._provider_profile == OPENAI_REASONING_PROVIDER_PROFILE
    finally:
        asyncio.run(api_app.state.translator.aclose())


# ---------------------------------------------------------------------------
# 3. Context, cancellation propagation, slot release, and timeout windows
# ---------------------------------------------------------------------------


def test_ambiguous_encore_contexts_provide_non_locking_candidates(tmp_path: Path) -> None:
    """Verify 'The audience shouted Encore after the show.' end-to-end."""
    llm = ScriptedLlm(responder=lambda _req, _body, _idx: "观众要求返场。")
    translator = SentenceTranslator(_make_encore_db(tmp_path), llm_transport=llm.transport)

    async def scenario(t: SentenceTranslator):
        exact_b1, plan_b1 = t.plan_translation("The audience shouted Encore after the show.", to_chinese=True)
        assert exact_b1 is None and plan_b1 is not None and plan_b1.locks == ()
        spec_b1 = t.build_request_spec(plan_b1)
        assert "Encore -> 安可 [共鸣者]" in spec_b1.user_prompt
        assert "ordinary prose" in spec_b1.system_prompt
        assert await t.translate_async("The audience shouted Encore after the show.", to_chinese=True) == "观众要求返场。"

        # Lowercase 'encore' in ordinary prose is filtered out by A1+ denoising.
        exact_b2, plan_b2 = t.plan_translation("The audience demanded an encore.", to_chinese=True)
        assert exact_b2 is None and plan_b2 is not None and plan_b2.locks == () and "__WUWA_TERM_" not in plan_b2.locked_text
        spec_b2 = t.build_request_spec(plan_b2)
        assert "Encore -> 安可" not in spec_b2.user_prompt
        assert "ordinary prose" in spec_b2.system_prompt
        assert "__WUWA_TERM_" not in spec_b2.user_prompt

    _run_with_translator(translator, scenario)
    assert llm.calls == 1
    for body in llm.bodies:
        assert "__WUWA_TERM_" not in body["messages"][-1]["content"]


@pytest.mark.parametrize("use_budget_cancel", [False, True], ids=["task-cancel", "cooperative-budget-cancel"])
def test_inflight_cancel_propagates_releases_slot_and_never_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, use_budget_cancel: bool
) -> None:
    monkeypatch.setenv(TRANSLATION_THINKING_EN_ZH_ENV, "high")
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
            t.translate_async("The audience shouted Encore after the show.", to_chinese=True, propagate_errors=use_budget_cancel, execution_budget=budget)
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
        return await t.translate_async("Another English line.", to_chinese=True)

    recovered, records, trace = _run_with_translator(translator, scenario, with_trace=not use_budget_cancel)
    assert recovered == "Recovered ok." and transport_cancelled == 1 and post_count == 2
    if not use_budget_cancel:
        assert trace is not None and trace.cancelled is True
        assert (records[0].requested_effort, records[0].effective_effort) == ("high", "high")
    else:
        assert records[0].cancel_reason == "user_cancelled"
    assert (records[0].outcome, records[0].cancelled, records[1].outcome, records[1].cancelled) == ("cancelled", True, "ok", False)


@pytest.mark.parametrize("queued_drain", [False, True], ids=["client-18s", "post-slot-18s"])
def test_post_slot_budget_and_client_timeout_align_the_recorded_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, queued_drain: bool
) -> None:
    """The recorded timeout must match the actual post-slot budget."""
    db_path = _make_encore_db(tmp_path)
    llm = ScriptedLlm("观众要求返场。")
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
            task = asyncio.create_task(t.translate_async("The audience shouted Encore after the show.", to_chinese=True, execution_budget=budget))
            await asyncio.sleep(0)
            now[0] = 122.0
            slots.release()
            await task
        else:
            await t.translate_async("The audience shouted Encore after the show.", to_chinese=True)

    _, records, _ = _run_with_translator(translator, scenario)
    assert llm.read_timeouts[0] == pytest.approx(18.0)
    assert records[0].timeout_seconds == pytest.approx(18.0)


def test_paragraph_repair_keeps_the_named_mode_inside_the_remaining_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Paragraph repair applies its own post-slot remaining timeout window."""
    monkeypatch.setenv(TRANSLATION_THINKING_EN_ZH_ENV, "high")
    now = [100.0]
    budget = OperationExecutionBudget.for_segments(1, timeout_seconds=45.0, clock=lambda: now[0])

    def responder(_req: httpx.Request, _body: dict[str, Any], idx: int) -> str:
        if idx == 0:
            now[0] = 125.0
            return "观众要求返场，他们鼓掌了。"
        return "<te href=1>观众要求返场。</te>\n\n他们鼓掌了。"

    llm = ScriptedLlm(responder=responder)
    translator = SentenceTranslator(_make_encore_db(tmp_path), llm_timeout_seconds=45.0, llm_transport=llm.transport)
    out, records, _ = _run_with_translator(
        translator,
        lambda t: t.translate_async("<te href=1>The audience shouted Encore after the show.</te>\n\nThey clapped loudly.", to_chinese=True, context=TranslationContext(), execution_budget=budget),
    )

    assert out == "<te href=1>观众要求返场。</te>\n\n他们鼓掌了。" and llm.calls == 2
    assert (llm.body(0)["reasoning_effort"], llm.body(1)["reasoning_effort"]) == ("high", "high")
    assert llm.read_timeouts[1] == pytest.approx(18.0)
    assert (records[0].attempt_kind, records[0].requested_effort) == ("initial", "high")
    assert (records[1].attempt_kind, records[1].requested_effort) == ("paragraph_repair", "high")
    assert records[1].timeout_seconds == pytest.approx(18.0)
