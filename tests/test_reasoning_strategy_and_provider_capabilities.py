"""Zero-cost MockTransport tests for provider capabilities and cancellation.

Every test runs strictly offline against ``httpx.MockTransport`` with socket
connections blocked, verifying:
1. DeepSeek official effort mapping and custom OpenAI-compatible / Neon gateway
   profiles, including exact outbound JSON wire bodies;
2. Ambiguous term context keeping candidates non-locking;
3. Redacted request metadata, explicit cancellation, post-slot budgets, and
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
from wuwaterm.application import TranslationContext, build_translator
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
from wuwaterm.term_preparation import TermReference
from wuwaterm.translation_plan import (
    TRANSLATION_THINKING_EN_ZH_ENV,
    TRANSLATION_THINKING_ZH_EN_ENV,
    OperationExecutionBudget,
    RequestPolicy,
    TranslationPlan,
    build_translation_request_spec,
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
) -> TranslationPlan:
    return TranslationPlan(
        source_text=text,
        prepared_text=text,
        locked_text=text if locked_text is None else locked_text,
        locks=locks,
        references=references,
        to_chinese=to_chinese,
        context=context,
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
# 2. Timeout, cancellation propagation, slot release, and redacted metadata
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# 3. Regression tests for review findings
# ---------------------------------------------------------------------------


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


def test_custom_profile_name_and_free_text_cancel_reason_are_redacted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Finding 5: custom profile names and free-text cancel reasons never leak to logs."""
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

    combined = caplog.text + str(trace.provider_profile) + str(trace.effective_effort)
    for forbidden in (secret_profile_name, secret_cancel_reason, secret_effort_wire):
        assert forbidden not in combined


def test_cooperative_cancel_during_truncated_response_records_cancelled_in_log(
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

    effort_meta = profile.resolve_effort("high").to_metadata_dict()

    assert records[0].provider_profile != spoofed_name and records[0].effective_effort != spoofed_effort
    assert spoofed_name not in caplog.text and spoofed_effort not in caplog.text
    assert trace is not None
    assert effort_meta["provider_profile"] == records[0].provider_profile == trace.provider_profile
    assert effort_meta["effective_effort"] == records[0].effective_effort == trace.effective_effort


def test_translator_env_provider_profile_and_redaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Runtime build_translator env resolution resolves the profile and redacts its name."""
    db_path = _make_encore_db(tmp_path)

    t_default = build_translator(db_path)
    try:
        # Configured non-DeepSeek endpoint defaults to standard OpenAI reasoning
        # so DeepSeek-only ``thinking`` fields are not sent to other providers.
        assert t_default._provider_profile == OPENAI_REASONING_PROVIDER_PROFILE
    finally:
        asyncio.run(t_default.aclose())

    monkeypatch.setenv("WUWATERM_OPENAI_BASE_URL", "https://api.deepseek.com/v1")
    monkeypatch.setenv("WUWATERM_OPENAI_MODEL", "deepseek-chat")
    t_deepseek = build_translator(db_path)
    try:
        assert t_deepseek._provider_profile == DEFAULT_PROVIDER_PROFILE
    finally:
        asyncio.run(t_deepseek.aclose())

    monkeypatch.setenv(PROVIDER_PROFILE_ENV, "neon_gateway")
    t_neon = build_translator(db_path)
    try:
        assert t_neon._provider_profile == NEON_GATEWAY_PROVIDER_PROFILE
        # The cache key covers this dict, so a different profile separates keys.
        assert t_neon._provider_profile.to_identity_dict() != DEFAULT_PROVIDER_PROFILE.to_identity_dict()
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
        meta = t_custom._provider_profile.resolve_effort("high").to_metadata_dict()
        assert meta["provider_profile"] == redact_provider_profile_name(secret_name)
        assert secret_name not in json.dumps(meta)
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


# ---------------------------------------------------------------------------
# Restored regressions
# ---------------------------------------------------------------------------


def test_ambiguous_encore_contexts_provide_non_locking_candidates(tmp_path: Path) -> None:
    """Verify 'The audience shouted Encore after the show.' end-to-end."""
    llm = ScriptedLlm(responder=lambda _req, _body, _idx: "观众要求返场。")
    translator = SentenceTranslator(_make_encore_db(tmp_path), llm_transport=llm.transport)

    async def scenario(t: SentenceTranslator):
        exact_b1, plan_b1 = t.plan_translation("The audience shouted Encore after the show.", to_chinese=True)
        assert exact_b1 is None and plan_b1 is not None and plan_b1.locks == ()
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
        )
        spec_b2 = t.build_request_spec(explicit_candidate_plan)
        assert (
            "Extra game terms (reference only):" in spec_b2.system_prompt
            and "keep ordinary words ordinary" in spec_b2.system_prompt
            and "encore = 安可" in spec_b2.system_prompt
        )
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
    """Finding 1A: the recorded timeout must match the actual post-slot budget."""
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
    """Follow-up 1: paragraph repair applies its own post-slot remaining timeout window."""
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
