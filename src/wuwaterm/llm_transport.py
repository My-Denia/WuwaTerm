"""HTTP transport for OpenAI-compatible chat completions.

Owns env resolution, the single POST path, error mapping, the failure
diagnostic types and a redacted per-attempt log line. It carries no prompt
construction and no domain logic, so sentence translation and other callers
(for example the semantic review engine) share one transport.

Nothing here ever logs the base URL, key, model output or any text.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import hashlib
import json
import logging
import math
import os
import random
import re
import ssl
import threading
import time
from collections import OrderedDict
from concurrent.futures import Future, ThreadPoolExecutor
from collections.abc import AsyncIterator, Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Literal, Protocol, get_args

import httpx

from . import request_trace
from .provider_capabilities import (
    redact_effective_effort,
    redact_provider_profile_name,
)

LOGGER = logging.getLogger(__name__)

# Bilingual user-facing notices: Chinese line first, then English (single "\n").
BUDGET_EXHAUSTED_NOTICE = (
    "本月翻译额度已用完,请稍后再试。\n"
    "This month's translation quota is used up. Please try again later."
)
TRANSLATION_UNAVAILABLE_NOTICE = (
    "翻译服务暂时不可用，请稍后再试。\n"
    "Translation service is temporarily unavailable. Please try again later."
)


_LLM_FAILURE_REASONS = frozenset(
    {
        "budget",
        "operation_budget",
        "cancelled",
        "rate_limit",
        "upstream",
        "timeout",
        "connect",
        "request",
        "http",
        "invalid_api_response",
        "invalid_response",
        "protected_text_integrity",
        "stale_before_llm",
        "authorization_changed_before_llm",
        "translation_unavailable",
        "unknown",
    }
)
_LLM_FAILURE_DETAILS = frozenset(
    {
        "empty_output",
        "non_text_output",
        "truncated_output",
        "missing_placeholder",
        "duplicate_placeholder",
        "unsupported_thinking",
        "unsupported_reasoning_effort",
        "unsupported_temperature",
        "unsupported_max_tokens",
        "unsupported_max_completion_tokens",
        "not_configured",
        "auth_failed",
        "insufficient_balance",
        "model_not_found",
        "invalid_parameters",
        "upstream_error",
        "unspecified",
    }
)
LlmFailureDetail = Literal[
    "not_configured",
    "auth_failed",
    "insufficient_balance",
    "model_not_found",
    "invalid_parameters",
    "timeout",
    "truncated_output",
    "upstream_error",
    "invalid_response",
    "connection_failed",
]
_WIRE_DETAIL_BY_DETAIL: dict[str, LlmFailureDetail] = {
    d: d for d in get_args(LlmFailureDetail)
}
_WIRE_DETAIL_BY_REASON: dict[str, LlmFailureDetail] = {
    "timeout": "timeout",
    "upstream": "upstream_error",
    "connect": "connection_failed",
    "request": "connection_failed",
    "invalid_api_response": "invalid_response",
}


class _UpstreamStreamError(httpx.RemoteProtocolError):
    """The provider interrupted the answer, possibly after billable work."""


_MAX_LLM_DIAGNOSTIC_COUNT = 2_147_483_647

# ``choices[0].finish_reason`` reports why the provider stopped generating.
# The documented Chat Completions value for "hit the length/token cap" is
# ``length``; some OpenAI-compatible gateways echo Anthropic's stop
# vocabulary, where ``max_tokens`` names the same cap. Both mean the content is
# a prefix of an answer, never a finished one.
_TRUNCATED_FINISH_REASONS = frozenset({"length", "max_tokens"})
# A completed plain JSON response can omit the field. A stream needs
# affirmative closure of the choice as well as the HTTP/SSE transport.
_COMPLETE_FINISH_REASONS = ("stop", "end_turn", "stop_sequence", "eos")
# DeepSeek documents the first two, other gateways send ``error``.
_INTERRUPTED_FINISH_REASONS = frozenset(
    {"insufficient_system_resource", "aborted", "error"}
)


def _safe_diagnostic_value(value: object, allowed: frozenset[str], fallback: str) -> str:
    # Require a builtin str so a hostile subclass cannot retain custom string
    # behavior in an object that crosses into logging code.
    if type(value) is str and value in allowed:
        return value
    return fallback


def _safe_diagnostic_count(value: object) -> int | None:
    # bool is an int subclass; the diagnostic contract accepts exact ints only.
    if type(value) is int and 0 <= value <= _MAX_LLM_DIAGNOSTIC_COUNT:
        return value
    return None


CallOutcome = Literal[
    "ok",
    "http_error",
    "timeout",
    "connect",
    "request",
    "invalid_api_response",
    "cancelled",
]
_KNOWN_REQUESTED_EFFORTS = frozenset(
    {
        "disabled",
        "minimal",
        "low",
        "medium",
        "high",
        "xhigh",
        "max",
        "ultra",
        "omit",
    }
)
_KNOWN_ATTEMPT_KINDS = frozenset(
    {"initial", "timeout_fallback", "paragraph_repair", "placeholder_repair"}
)
_KNOWN_DIRECTIONS = frozenset({"zh->en", "en->zh"})
CONTROLLED_CANCEL_REASONS = frozenset(
    {
        "cancelled",
        "user_cancelled",
        "client_disconnected",
        "deadline_exceeded",
        "timeout",
        "shutdown",
        "superseded",
        "budget_exhausted",
        "task_cancelled",
    }
)


def _safe_requested_effort(value: object) -> str | None:
    if type(value) is str and value in _KNOWN_REQUESTED_EFFORTS:
        return value
    return None


def _safe_effective_effort(value: object) -> str | None:
    if value is None:
        return None
    if type(value) is not str:
        return "custom"
    return redact_effective_effort(value)


def _safe_provider_profile(value: object) -> str | None:
    if value is None:
        return None
    if type(value) is not str:
        return "custom"
    return redact_provider_profile_name(value)


def _safe_attempt_kind(value: object) -> str | None:
    if type(value) is str and value in _KNOWN_ATTEMPT_KINDS:
        return value
    return None


def _prompt_accounting(data: Any) -> tuple[int | None, int | None, int | None]:
    """Provider-reported input, cache read and cache write counts, without estimates."""
    body = data if isinstance(data, dict) else {}
    usage = body.get("usage") or body.get("usageMetadata")
    if not isinstance(usage, dict):
        return None, None, None

    def count(*keys: str) -> int | None:
        for key in keys:
            value = _safe_diagnostic_count(usage.get(key))
            if value is not None:
                return value
        return None

    cached = None
    for key in ("prompt_tokens_details", "input_tokens_details"):
        details = usage.get(key)
        if isinstance(details, dict):
            cached = _safe_diagnostic_count(details.get("cached_tokens"))
            if cached is not None:
                break
    if cached is None:
        cached = count("cache_read_input_tokens", "prompt_cache_hit_tokens", "cachedContentTokenCount")
    return (
        count("prompt_tokens", "input_tokens", "promptTokenCount"),
        cached,
        count("cache_creation_input_tokens"),
    )


def _output_accounting(data: Any) -> tuple[int | None, int | None, int | None]:
    """``(completion_tokens, reasoning_tokens, output_chars)`` of one response.

    Numbers only, never text, and it never raises: a provider that omits or
    misshapes a field leaves it unknown. Read before the content is judged, so
    a reply that spent its whole allowance on hidden reasoning is still counted.
    """
    body = data if isinstance(data, dict) else {}
    usage = body.get("usage")
    usage = usage if isinstance(usage, dict) else {}
    details = usage.get("completion_tokens_details")
    details = details if isinstance(details, dict) else {}
    choices = body.get("choices")
    first = choices[0] if isinstance(choices, list) and choices else None
    message = first.get("message") if isinstance(first, dict) else None
    content = message.get("content", 0) if isinstance(message, dict) else 0
    # ``null`` content is an answer of no characters, which is what a reply
    # that was all reasoning looks like; anything else unreadable is unknown.
    chars = 0 if content is None else len(content) if isinstance(content, str) else None
    return (
        _safe_diagnostic_count(usage.get("completion_tokens")),
        _safe_diagnostic_count(details.get("reasoning_tokens")),
        chars,
    )


def _safe_cancel_reason(value: object) -> str | None:
    if value is None:
        return None
    if type(value) is str and value in CONTROLLED_CANCEL_REASONS:
        return value
    return "custom"


@dataclass(frozen=True)
class LLMFailureDiagnostic:
    """Safe, bounded metadata for one failed LLM translation attempt."""

    reason: str
    detail: str = "unspecified"
    expected_count: int | None = None
    actual_count: int | None = None

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "reason",
            _safe_diagnostic_value(
                self.reason, _LLM_FAILURE_REASONS, "unknown"
            ),
        )
        object.__setattr__(
            self,
            "detail",
            _safe_diagnostic_value(
                self.detail, _LLM_FAILURE_DETAILS, "unspecified"
            ),
        )
        object.__setattr__(
            self, "expected_count", _safe_diagnostic_count(self.expected_count)
        )
        object.__setattr__(
            self, "actual_count", _safe_diagnostic_count(self.actual_count)
        )


class LLMTranslationError(RuntimeError):
    def __init__(
        self,
        user_message: str,
        *,
        reason: str = "translation_unavailable",
        detail: str = "unspecified",
        expected_count: int | None = None,
        actual_count: int | None = None,
    ):
        super().__init__(user_message)
        self.user_message = user_message
        self.diagnostic = LLMFailureDiagnostic(
            reason,
            detail=detail,
            expected_count=expected_count,
            actual_count=actual_count,
        )
        # Keep the legacy attribute's original semantics. Consumers that
        # cross a logging or protocol boundary use ``diagnostic`` instead.
        self.reason = reason
        self.failure_stage: str | None = None


def safe_llm_failure_diagnostic(exc: object) -> LLMFailureDiagnostic:
    """Project an exception onto a safe diagnostic tied to its legacy reason."""

    try:
        original_reason = getattr(exc, "reason", "translation_unavailable")
    except Exception:
        original_reason = "translation_unavailable"
    base = LLMFailureDiagnostic(original_reason)

    try:
        attached = getattr(exc, "diagnostic", None)
        if type(attached) is not LLMFailureDiagnostic:
            return base
        if type(attached.reason) is not str or attached.reason != base.reason:
            return base
        return LLMFailureDiagnostic(
            base.reason,
            detail=attached.detail,
            expected_count=attached.expected_count,
            actual_count=attached.actual_count,
        )
    except Exception:
        return base


_safe_llm_failure_diagnostic = safe_llm_failure_diagnostic


def llm_failure_detail_for_wire(
    diagnostic: LLMFailureDiagnostic | None,
) -> LlmFailureDetail | None:
    """Project an internal failure diagnostic onto the closed API detail enum.

    Never returns raw upstream text, URLs, or secrets; returns ``None`` for
    failure classes that keep the generic ``llm_unavailable`` envelope.
    """
    if type(diagnostic) is not LLMFailureDiagnostic:
        return None
    direct = _WIRE_DETAIL_BY_DETAIL.get(diagnostic.detail)
    if direct is not None:
        return direct
    if diagnostic.detail.startswith("unsupported_"):
        return "invalid_parameters"
    return _WIRE_DETAIL_BY_REASON.get(diagnostic.reason)


def log_llm_failure(diagnostic: LLMFailureDiagnostic) -> None:
    """Log one swallowed LLM failure with its fixed-vocabulary detail.

    ``reason`` alone cannot separate a provider timeout from a 200-OK answer
    that ``LockedSentence.restore`` rejected because a placeholder came back
    missing or duplicated, and those two have different owners (the provider
    versus this process' prompt-and-restore pair). ``detail`` and the two
    counts are bounded values from this module's own vocabulary — never source
    text, never model output — so they are safe beside the reason. Counts stay
    absent when the failure carried none, and no caller text is logged.
    """
    LOGGER.warning(
        "llm translation failed reason=%s detail=%s expected=%s actual=%s",
        diagnostic.reason,
        diagnostic.detail,
        diagnostic.expected_count,
        diagnostic.actual_count,
    )


def require_nonblank_llm_output(content: str) -> str:
    if not isinstance(content, str):
        raise LLMTranslationError(
            TRANSLATION_UNAVAILABLE_NOTICE,
            reason="invalid_response",
            detail="non_text_output",
        )
    normalized = content.strip()
    if not normalized:
        raise LLMTranslationError(
            TRANSLATION_UNAVAILABLE_NOTICE,
            reason="invalid_response",
            detail="empty_output",
        )
    return normalized


_require_nonblank_llm_output = require_nonblank_llm_output


def _first_choice(data: Any) -> dict[str, Any] | None:
    if not isinstance(data, dict):
        raise ValueError("LLM response is not an object")
    # A gateway may close a failed request with model="error", a diagnostic
    # as content, "stop" and [DONE]. Never inspect the user's prose for it.
    if data.get("error") or data.get("model") == "error":
        raise _UpstreamStreamError("the provider reported an error")
    choices = data["choices"]
    if not isinstance(choices, list):
        raise ValueError("invalid LLM choices")
    if not choices:
        return None  # A usage-only stream event.
    first = choices[0]
    if not isinstance(first, dict):
        raise ValueError("LLM choice is not an object")
    finish_reason = first.get("finish_reason")
    if finish_reason is not None and not isinstance(finish_reason, str):
        raise ValueError("invalid finish reason")
    if first.get("error") or finish_reason in _INTERRUPTED_FINISH_REASONS:
        raise _UpstreamStreamError("the provider interrupted its answer")
    return first


def extract_llm_content(data: Any) -> str:
    first = _first_choice(data)
    if first is None:
        raise ValueError("LLM response has no choices")
    finish_reason = first.get("finish_reason")
    message = first["message"]
    if not isinstance(message, dict):
        raise ValueError("LLM message is not an object")
    if message.get("refusal") or message.get("tool_calls") or message.get("function_call"):
        raise ValueError("expected a text answer")
    content = message["content"]
    if not isinstance(content, str):
        raise ValueError("LLM content is not text")
    if finish_reason in _TRUNCATED_FINISH_REASONS:
        # The provider says it stopped early, so whatever content survived is
        # a prefix. It must not reach a caller as a finished translation; the
        # reason stays ``invalid_response`` (unusable model output) and only
        # the diagnostic detail distinguishes a cap stop from blank output.
        raise LLMTranslationError(
            TRANSLATION_UNAVAILABLE_NOTICE,
            reason="invalid_response",
            detail="truncated_output",
        )
    if finish_reason is not None and finish_reason not in _COMPLETE_FINISH_REASONS:
        raise ValueError("provider did not confirm a complete answer")
    return require_nonblank_llm_output(content)


_ADAPTABLE_PARAMETERS = ("thinking", "reasoning_effort", "temperature", "max_tokens", "max_completion_tokens")
_EXPLICIT_UNSUPPORTED_ERROR_CODES = frozenset(
    {"unsupported_parameter", "unsupported_value", "unknown_parameter", "invalid_value", "extra_forbidden"}
)
_AUTH_ERROR_CODES = frozenset({"invalid_api_key", "authentication_error", "api_key_invalid"})
_MODEL_NOT_FOUND_ERROR_CODES = frozenset({"model_not_found", "1211"})
_CONTEXT_LENGTH_MARKERS = ("context length", "context window", "maximum context", "too many tokens", "context_length_exceeded")
_PARAMETER_REJECTION_PHRASES = (
    "unsupported", "not supported", "does not support", "not allowed", "disallowed",
    "unknown parameter", "unknown field", "unknown name", "cannot find field",
    "unrecognized request argument", "unrecognized parameter", "unexpected keyword",
    "unexpected parameter", "extra inputs are not permitted", "not permitted",
    "only 1 is allowed", "only the default", "must be 1", "cannot be set", "below 1",
    "invalid parameter", "invalid value", "invalid_value", "unsupported_parameter",
    "unsupported_value", "不支持关闭思考",
)
_PARAM_WORD_PATTERNS: dict[str, re.Pattern[str]] = {
    name: re.compile(rf"(?<![a-z0-9_]){re.escape(name)}(?![a-z0-9_])", re.IGNORECASE)
    for name in _ADAPTABLE_PARAMETERS
}
_ENDPOINT_ADAPTATIONS_MAX_ENTRIES = 128
_ENDPOINT_ADAPTATIONS_LOCK = threading.Lock()
_ENDPOINT_STATES: OrderedDict[str, dict[tuple[str, str], str]] = OrderedDict()


def clear_endpoint_parameter_adaptations() -> None:
    """Clear remembered per-endpoint optional-parameter adaptations (for tests)."""
    with _ENDPOINT_ADAPTATIONS_LOCK:
        _ENDPOINT_STATES.clear()


def _endpoint_adaptation_key(base_url: str, model: str) -> str:
    return hashlib.sha256(
        f"{base_url.strip().rstrip('/')}\0{model.strip()}".encode("utf-8", errors="surrogatepass")
    ).hexdigest()


def _param_val_key(param: str, value: Any) -> str:
    if param in ("max_tokens", "max_completion_tokens"):
        return "*"
    try:
        return json.dumps(value, sort_keys=True, separators=(",", ":"))
    except TypeError:
        return repr(value)


def _get_endpoint_state(endpoint_key: str) -> dict[tuple[str, str], str]:
    with _ENDPOINT_ADAPTATIONS_LOCK:
        state = _ENDPOINT_STATES.get(endpoint_key)
        if state is None:
            return {}
        _ENDPOINT_STATES.move_to_end(endpoint_key)
        return dict(state)


def _record_endpoint_success(
    endpoint_key: str,
    *,
    keep_thinking_key: str | None,
    applied_adaptations: Mapping[tuple[str, str], str],
) -> None:
    remembered = {k: v for k, v in applied_adaptations.items() if v != "drop_once"}
    if not remembered and keep_thinking_key is None:
        return
    with _ENDPOINT_ADAPTATIONS_LOCK:
        state = _ENDPOINT_STATES.setdefault(endpoint_key, {})
        if keep_thinking_key is not None:
            state.setdefault(("thinking", keep_thinking_key), "keep")
        state.update(remembered)
        _ENDPOINT_STATES.move_to_end(endpoint_key)
        while len(_ENDPOINT_STATES) > _ENDPOINT_ADAPTATIONS_MAX_ENTRIES:
            _ENDPOINT_STATES.popitem(last=False)


def _apply_endpoint_adaptations(
    payload: dict[str, Any], adaptations: Mapping[tuple[str, str], str]
) -> None:
    for param in _ADAPTABLE_PARAMETERS:
        if param not in payload:
            continue
        action = adaptations.get((param, _param_val_key(param, payload[param])))
        if action in ("drop", "drop_once"):
            payload.pop(param, None)
        elif action == "use_max_completion_tokens" and param == "max_tokens":
            payload["max_completion_tokens"] = payload.pop("max_tokens")


def _extract_error_fields(response: httpx.Response) -> tuple[str, str, Any, str]:
    """Return ``(code, status, raw_param, msg_lower)`` for OpenAI, Gemini, or 422 detail errors."""
    try:
        data = response.json()
    except ValueError:
        return "", "", None, ""
    if isinstance(data, list) and data and isinstance(data[0], dict):
        data = data[0]
    if not isinstance(data, dict):
        return "", "", None, ""
    err = data.get("error")
    if isinstance(err, dict):
        raw_code = err.get("code")
        code = str(raw_code).strip().lower() if isinstance(raw_code, (str, int)) else ""
        raw_status = err.get("status")
        status = raw_status.strip().upper() if isinstance(raw_status, str) else ""
        raw_msg = err.get("message")
        msg = raw_msg.casefold() if type(raw_msg) is str else ""
        return code, status, err.get("param") or None, msg
    detail = data.get("detail")
    if isinstance(detail, list) and detail and isinstance(detail[0], dict):
        item = detail[0]
        raw_type = item.get("type")
        code = raw_type.strip().lower() if isinstance(raw_type, str) else ""
        loc = item.get("loc")
        # Keep the field that failed, including fields we cannot adapt.
        if isinstance(loc, list) and loc[:1] == ["body"]:
            loc = loc[1:]
        param = loc[0] if isinstance(loc, list) and loc else None
        raw_msg = item.get("msg")
        msg = raw_msg.casefold() if type(raw_msg) is str else ""
        return code, "", param, msg
    return "", "", None, ""


def _classify_4xx_non_param(code: str, status: str, msg_lower: str) -> str | None:
    if code in _AUTH_ERROR_CODES or status == "UNAUTHENTICATED" or (
        ("api key" in msg_lower or "api_key" in msg_lower)
        and any(w in msg_lower for w in ("valid", "invalid", "incorrect", "missing", "expired", "unauthorized"))
    ):
        return "auth_failed"
    if code in _MODEL_NOT_FOUND_ERROR_CODES or any(
        p in msg_lower for p in ("model not found", "unknown model", "model_not_found", "no such model")
    ) or ("model" in msg_lower and "does not exist" in msg_lower):
        return "model_not_found"
    if code == "context_length_exceeded" or any(m in msg_lower for m in _CONTEXT_LENGTH_MARKERS):
        return "context_length"
    return None


def _message_has_rejection_signal(msg_lower: str, param: str) -> bool:
    return any(p in msg_lower for p in _PARAMETER_REJECTION_PHRASES) or any(
        f"{pre} {q}{param}{q}" in msg_lower for pre in ("invalid", "parameter") for q in ("", "'", '"')
    )


def _detect_rejected_optional_parameter(
    response: httpx.Response,
    sent_payload: Mapping[str, Any],
    *,
    endpoint_state: Mapping[tuple[str, str], str] | None = None,
    allow_generic_thinking: bool = True,
) -> tuple[str, str, str] | None:
    """Identify one rejected optional parameter in a 400/422 response."""
    if response.status_code not in (400, 422):
        return None
    present = tuple(p for p in _ADAPTABLE_PARAMETERS if p in sent_payload)
    if not present or has_structured_quota_exhaustion_signal(response):
        return None
    code, status, raw_param, msg_lower = _extract_error_fields(response)
    if _classify_4xx_non_param(code, status, msg_lower) is not None:
        return None

    # 1. Structured ``error.param`` (including dotted ``thinking.type``) or 422 ``detail[].loc``.
    base_param = raw_param.split(".", 1)[0] if type(raw_param) is str else raw_param
    if type(base_param) is str and base_param in present:
        if base_param == "max_tokens":
            return base_param, "*", ("use_max_completion_tokens" if "max_completion_tokens" in msg_lower else "drop")
        if code in _EXPLICIT_UNSUPPORTED_ERROR_CODES or (
            msg_lower and _message_has_rejection_signal(msg_lower, base_param)
        ):
            return base_param, _param_val_key(base_param, sent_payload[base_param]), "drop"

    # 2. Message-based match when ``param`` is absent/null/empty.
    if raw_param is None and msg_lower:
        if "max_tokens" in present and _PARAM_WORD_PATTERNS["max_tokens"].search(msg_lower):
            return "max_tokens", "*", ("use_max_completion_tokens" if "max_completion_tokens" in msg_lower else "drop")
        matched = [
            p for p in present
            if (_PARAM_WORD_PATTERNS[p].search(msg_lower) or (p == "thinking" and "不支持关闭思考" in msg_lower))
            and _message_has_rejection_signal(msg_lower, p)
        ]
        if len(matched) == 1:
            return matched[0], _param_val_key(matched[0], sent_payload[matched[0]]), "drop"

    # 3. A cold-start fallback may omit thinking once unless the error names a different field.
    if allow_generic_thinking and base_param in (None, "thinking") and "thinking" in present:
        val_key = _param_val_key("thinking", sent_payload["thinking"])
        if not endpoint_state or endpoint_state.get(("thinking", val_key)) != "keep":
            return "thinking", val_key, "drop_once"
    return None


def _log_unrecovered_parameter_rejection(detail: str) -> None:
    if detail in ("unsupported_thinking", "unsupported_reasoning_effort"):
        LOGGER.warning(
            "llm provider rejected parameter=%s; for translation set "
            "WUWATERM_TRANSLATION_THINKING_ZH_EN=omit (Chinese to English) or "
            "WUWATERM_TRANSLATION_THINKING_EN_ZH=omit (English to Chinese) "
            "for the affected direction, or choose a provider supporting this parameter; "
            "omit uses the provider default and does not disable thinking",
            detail.removeprefix("unsupported_"),
        )


def llm_error_from_response(
    response: httpx.Response,
    *,
    sent_payload: Mapping[str, Any] | None = None,
) -> LLMTranslationError:
    if response.status_code >= 500:
        return LLMTranslationError(TRANSLATION_UNAVAILABLE_NOTICE, reason="upstream")
    if response.status_code == 429:
        reason = "budget" if has_structured_quota_exhaustion_signal(response) else "rate_limit"
        return LLMTranslationError(BUDGET_EXHAUSTED_NOTICE, reason=reason)
    if response.status_code == 402:
        return LLMTranslationError(TRANSLATION_UNAVAILABLE_NOTICE, reason="http", detail="insufficient_balance")
    if has_structured_quota_exhaustion_signal(response):
        return LLMTranslationError(BUDGET_EXHAUSTED_NOTICE, reason="budget")
    if response.status_code in (401, 403):
        return LLMTranslationError(TRANSLATION_UNAVAILABLE_NOTICE, reason="http", detail="auth_failed")
    if response.status_code == 404:
        return LLMTranslationError(TRANSLATION_UNAVAILABLE_NOTICE, reason="http", detail="model_not_found")
    if response.status_code in (400, 422):
        code, status, _, msg_lower = _extract_error_fields(response)
        non_param = _classify_4xx_non_param(code, status, msg_lower)
        if non_param in ("auth_failed", "model_not_found"):
            return LLMTranslationError(TRANSLATION_UNAVAILABLE_NOTICE, reason="http", detail=non_param)
        probe = sent_payload if sent_payload is not None else {p: None for p in _ADAPTABLE_PARAMETERS}
        detected = _detect_rejected_optional_parameter(response, probe, allow_generic_thinking=False)
        detail = f"unsupported_{detected[0]}" if detected is not None else "invalid_parameters"
        return LLMTranslationError(TRANSLATION_UNAVAILABLE_NOTICE, reason="http", detail=detail)
    return LLMTranslationError(TRANSLATION_UNAVAILABLE_NOTICE, reason="http")


_QUOTA_EXHAUSTION_MARKERS = (
    "budget",
    "max_budget",
    "quota",
    "insufficient_quota",
    "billing",
)


def has_structured_quota_exhaustion_signal(response: httpx.Response) -> bool:
    """Return True when the structured error payload indicates billing/quota exhaustion."""
    text = structured_llm_error_text(response)
    if not text:
        return False
    # Do not match generic "exceeded": context-length errors commonly use that
    # word but are ordinary translation failures, not quota exhaustion.
    return any(marker in text for marker in _QUOTA_EXHAUSTION_MARKERS)


def structured_llm_error_text(response: httpx.Response) -> str:
    try:
        data = response.json()
    except ValueError:
        return ""
    parts: list[str] = []

    def collect(value: Any) -> None:
        if isinstance(value, str):
            parts.append(value)
        elif isinstance(value, dict):
            for key in ("code", "type", "message", "detail", "error", "param"):
                if key in value:
                    collect(value[key])
        elif isinstance(value, list):
            for item in value:
                collect(item)

    if isinstance(data, dict) and "error" in data:
        collect(data["error"])
    else:
        collect(data)
    return " ".join(parts).casefold()


@dataclass(frozen=True)
class LlmRuntimeConfig:
    """Explicit OpenAI-compatible LLM configuration bypassing ``os.environ``.

    ``api_key`` is omitted from ``repr``/``str`` so credentials never appear in
    logs, tracebacks, or diagnostic strings.
    """

    base_url: str
    api_key: str = field(repr=False)
    model: str
    timeout_seconds: float | None = None
    thinking_zh_en: str | None = None
    thinking_en_zh: str | None = None
    semantic_review_enabled: bool = True
    semantic_review_model: str | None = None
    semantic_review_thinking: str | None = None
    semantic_review_timeout_seconds: float | None = None
    semantic_review_json_mode: bool = True

    def normalized_base_url(self) -> str:
        return self.base_url.strip().rstrip("/")

    def normalized_api_key(self) -> str:
        return self.api_key.strip()

    def normalized_model(self, *, semantic_review: bool = False) -> str:
        if semantic_review and self.semantic_review_model is not None:
            override = self.semantic_review_model.strip()
            if override:
                return override
        return self.model.strip()

    def is_configured(self) -> bool:
        return bool(
            self.normalized_base_url()
            and self.normalized_api_key()
            and self.normalized_model()
        )


def resolve_effective_timeout_seconds(
    *,
    request_llm_config: LlmRuntimeConfig | None = None,
    explicit_timeout_seconds: float | None = None,
    bound_llm_config: LlmRuntimeConfig | None = None,
    default_timeout_seconds: float | None = None,
) -> float | None:
    """Resolve effective LLM timeout with one consistent precedence order.

    Precedence: per-request ``request_llm_config.timeout_seconds`` >
    explicit caller/constructor ``explicit_timeout_seconds`` >
    bound ``bound_llm_config.timeout_seconds`` > ``default_timeout_seconds``.
    """
    for candidate in (
        request_llm_config.timeout_seconds
        if request_llm_config is not None
        else None,
        explicit_timeout_seconds,
        bound_llm_config.timeout_seconds
        if bound_llm_config is not None
        else None,
        default_timeout_seconds,
    ):
        if candidate is not None:
            return max(0.1, float(candidate))
    return None


def resolve_llm_config(
    model_env: str | None = None,
    *,
    llm_config: LlmRuntimeConfig | None = None,
) -> tuple[str, str, str]:
    """Return ``(base_url_without_trailing_slash, api_key, model)``."""

    if llm_config is not None:
        use_semantic = model_env == "WUWATERM_SEMANTIC_REVIEW_MODEL"
        return (
            llm_config.normalized_base_url(),
            llm_config.normalized_api_key(),
            llm_config.normalized_model(semantic_review=use_semantic),
        )

    base_url = (
        os.getenv("WUWATERM_OPENAI_BASE_URL")
        or os.getenv("OPENAI_BASE_URL")
        or ""
    ).strip().rstrip("/")
    api_key = (
        os.getenv("WUWATERM_OPENAI_API_KEY")
        or os.getenv("OPENAI_API_KEY")
        or ""
    ).strip()
    model = os.getenv("WUWATERM_OPENAI_MODEL", "").strip()
    if model_env:
        override = os.getenv(model_env, "").strip()
        if override:
            model = override
    return base_url, api_key, model


# A concurrent future can be shared across event loops. Only the load runs
# in a worker. Retire that worker immediately and retain just the TLS context.
_tls_lock = threading.Lock()
_tls_load: Future[ssl.SSLContext] | None = None
_tls_paths: tuple[str | None, str | None] | None = None


def _model_tls_load() -> Future[ssl.SSLContext]:
    global _tls_load, _tls_paths
    paths = (os.getenv("SSL_CERT_FILE"), os.getenv("SSL_CERT_DIR"))
    with _tls_lock:
        if (
            _tls_load is None
            or paths != _tls_paths
            or (_tls_load.done() and _tls_load.exception() is not None)
        ):
            executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="model-tls")
            try:
                _tls_load = executor.submit(httpx.create_ssl_context)
                _tls_paths = paths
            finally:
                executor.shutdown(wait=False)
        return _tls_load


def warm_model_tls(config: LlmRuntimeConfig | None) -> None:
    if llm_configured(llm_config=config):
        _model_tls_load()


async def model_tls_context() -> ssl.SSLContext:
    load = _model_tls_load()
    if load.done():
        return load.result()
    # A cancelled translation must not cancel another caller's handshake.
    return await asyncio.shield(asyncio.wrap_future(load))


def llm_configured(*, llm_config: LlmRuntimeConfig | None = None) -> bool:
    if llm_config is not None:
        return llm_config.is_configured()
    return bool(
        (os.getenv("WUWATERM_OPENAI_BASE_URL") or os.getenv("OPENAI_BASE_URL") or "").strip()
        and (os.getenv("WUWATERM_OPENAI_API_KEY") or os.getenv("OPENAI_API_KEY") or "").strip()
        and os.getenv("WUWATERM_OPENAI_MODEL", "").strip()
    )


@dataclass(frozen=True)
class LlmCallMetadata:
    """Non-sensitive execution metadata attached to one LLM transport attempt."""

    requested_effort: str | None = None
    effective_effort: str | None = None
    provider_profile: str | None = None
    timeout_seconds: float | None = None
    effort_omitted: bool | None = None
    effort_passthrough: bool | None = None
    attempt_kind: str | None = None
    direction: str | None = None


class ExecutionBudgetGuard(Protocol):
    """Protocol for operation-scoped call, cancellation, and deadline guards."""

    @property
    def is_cancelled(self) -> bool: ...

    def remaining_seconds(self) -> float | None: ...

    def check_can_continue(self) -> None: ...

    def ensure_transport_can_start(self) -> None: ...


_ACTIVE_EXECUTION_BUDGET: contextvars.ContextVar[ExecutionBudgetGuard | None] = (
    contextvars.ContextVar("wuwaterm_execution_budget", default=None)
)
_ACTIVE_CALL_METADATA: contextvars.ContextVar[LlmCallMetadata | None] = (
    contextvars.ContextVar("wuwaterm_llm_call_metadata", default=None)
)


@contextlib.asynccontextmanager
async def corrective_timeout(
    seconds: float | None, budget: ExecutionBudgetGuard | None
) -> AsyncIterator[None]:
    """Bound queue and transport together. Only translate our own expiry."""
    if seconds is None:
        yield
        return
    timer = asyncio.timeout(seconds)
    try:
        async with request_trace.corrective_timer(timer):
            yield
    except TimeoutError as exc:
        if not timer.expired():
            raise
        if budget is not None and budget.is_cancelled:
            request_trace.note_cancelled()
            budget.check_can_continue()
        raise LLMTranslationError(TRANSLATION_UNAVAILABLE_NOTICE, reason="timeout") from exc


def current_execution_budget() -> ExecutionBudgetGuard | None:
    """Return the active operation execution budget, if any."""
    return _ACTIVE_EXECUTION_BUDGET.get()


@contextmanager
def activate_execution_budget(
    budget: ExecutionBudgetGuard | None,
) -> Iterator[ExecutionBudgetGuard | None]:
    """Bind ``budget`` for the current async context and restore on exit."""
    token = _ACTIVE_EXECUTION_BUDGET.set(budget)
    try:
        yield budget
    finally:
        _ACTIVE_EXECUTION_BUDGET.reset(token)


def current_call_metadata() -> LlmCallMetadata | None:
    """Return the active non-sensitive LLM call metadata, if any."""
    return _ACTIVE_CALL_METADATA.get()


@contextmanager
def activate_call_metadata(
    metadata: LlmCallMetadata | None,
) -> Iterator[LlmCallMetadata | None]:
    """Bind per-attempt call metadata for the current async context."""
    token = _ACTIVE_CALL_METADATA.set(metadata)
    try:
        yield metadata
    finally:
        _ACTIVE_CALL_METADATA.reset(token)


_MAX_RETRY_DELAY_SECONDS = 8.0
_MIN_RETRY_REMAINING_SECONDS = 5.0
_RETRY_BACKOFF_MIN_BASE_SECONDS = 0.25
_RETRY_BACKOFF_MAX_BASE_SECONDS = 0.75


def _parse_retry_after_seconds(headers: httpx.Headers) -> float | None:
    """Parse non-negative integer seconds or RFC 7231 HTTP-date, capped at 8.0s."""
    raw_value = headers.get("retry-after")
    if not isinstance(raw_value, str):
        return None
    candidate = raw_value.strip()
    if not candidate:
        return None
    if candidate.isascii() and candidate.isdigit():
        return min(_MAX_RETRY_DELAY_SECONDS, float(int(candidate)))
    try:
        dt = parsedate_to_datetime(candidate)
    except (TypeError, ValueError, OverflowError):
        return None
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    delta = (dt - datetime.now(timezone.utc)).total_seconds()
    if not math.isfinite(delta) or delta < 0.0:
        return None
    return min(_MAX_RETRY_DELAY_SECONDS, delta)


def _full_jitter_backoff_seconds(retry_number: int) -> float:
    scale = 2 ** max(0, retry_number - 1)
    low = min(_MAX_RETRY_DELAY_SECONDS, _RETRY_BACKOFF_MIN_BASE_SECONDS * scale)
    high = min(_MAX_RETRY_DELAY_SECONDS, _RETRY_BACKOFF_MAX_BASE_SECONDS * scale)
    return random.uniform(low, high)


def _remaining_budget_seconds(
    active_budget: ExecutionBudgetGuard | None,
) -> float | None:
    traced = request_trace.remaining_budget_seconds()
    budget_rem = (
        active_budget.remaining_seconds() if active_budget is not None else None
    )
    if budget_rem is None:
        return traced
    if traced is None:
        return budget_rem
    return min(budget_rem, traced)


def _transient_retry_delay(
    exc: LLMTranslationError, *, retry_number: int,
) -> float | None:
    """Only retry connection setup or an explicit temporary refusal.

    A completion POST is not idempotent. A gateway failure or disconnect
    before the first visible token says nothing about execution upstream.
    """
    if exc.reason == "cancelled":
        return None
    cause = exc.__cause__
    if isinstance(cause, httpx.HTTPStatusError):
        response = cause.response
        if response.status_code == 503 or (
            response.status_code == 429
            and not has_structured_quota_exhaustion_signal(response)
        ):
            parsed = _parse_retry_after_seconds(response.headers)
            return parsed if parsed is not None else _full_jitter_backoff_seconds(retry_number)
    if isinstance(cause, (httpx.ConnectError, httpx.ConnectTimeout)):
        return _full_jitter_backoff_seconds(retry_number)
    return None


async def _sleep_with_cancel(
    delay: float,
    active_budget: ExecutionBudgetGuard | None,
) -> None:
    """Sleep for ``delay`` seconds, waking immediately on budget cancellation."""
    if delay <= 0.0:
        if active_budget is not None and active_budget.is_cancelled:
            request_trace.note_cancelled()
            raise LLMTranslationError(
                TRANSLATION_UNAVAILABLE_NOTICE, reason="cancelled"
            )
        return
    add_cancel_callback = (
        getattr(active_budget, "add_cancel_callback", None)
        if active_budget is not None
        else None
    )
    if active_budget is None or not callable(add_cancel_callback):
        try:
            await asyncio.sleep(delay)
        except asyncio.CancelledError:
            request_trace.note_cancelled()
            raise
        if active_budget is not None and active_budget.is_cancelled:
            request_trace.note_cancelled()
            raise LLMTranslationError(
                TRANSLATION_UNAVAILABLE_NOTICE, reason="cancelled"
            )
        return

    loop = asyncio.get_running_loop()
    sleep_task = asyncio.create_task(asyncio.sleep(delay))

    def _cancel_sleep() -> None:
        if sleep_task.done():
            return
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is loop:
            sleep_task.cancel()
        else:
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(sleep_task.cancel)

    remove_cancel_cb = add_cancel_callback(_cancel_sleep)
    try:
        if active_budget.is_cancelled:
            _cancel_sleep()
        await sleep_task
    except asyncio.CancelledError:
        if not sleep_task.done():
            sleep_task.cancel()
            with contextlib.suppress(BaseException):
                await sleep_task
        request_trace.note_cancelled()
        current = asyncio.current_task()
        outer_cancelling = current is not None and current.cancelling() > 0
        if not outer_cancelling and active_budget.is_cancelled:
            raise LLMTranslationError(
                TRANSLATION_UNAVAILABLE_NOTICE, reason="cancelled"
            ) from None
        raise
    finally:
        remove_cancel_cb()
    if active_budget.is_cancelled:
        request_trace.note_cancelled()
        raise LLMTranslationError(
            TRANSLATION_UNAVAILABLE_NOTICE, reason="cancelled"
        )


def _client_read_timeout(client: httpx.AsyncClient) -> float | None:
    timeout = getattr(client, "timeout", None)
    read_timeout = getattr(timeout, "read", None)
    if isinstance(read_timeout, (int, float)) and not isinstance(read_timeout, bool):
        return float(read_timeout)
    return None


# The total for a streamed call that has no deadline around it, because every
# chunk, also a keep-alive line, resets the read timeout.
_STREAM_TOTAL_TIMEOUT_FACTOR = 2


async def _read_streamed_answer(
    response: httpx.Response, on_delta: Callable[[str], None]
) -> dict[str, Any]:
    """Fold the events up to ``[DONE]`` into the JSON body of a plain answer."""
    chunks: list[str] = []
    message: dict[str, str] = {}
    answer: dict[str, Any] = {"message": message, "finish_reason": None}
    body: dict[str, Any] = {"choices": [answer], "usage": None}
    buffer = b""
    # Not ``aiter_lines``: it also splits at U+2028, U+2029 and U+0085, which
    # JSON leaves raw inside strings.
    async for chunk in response.aiter_bytes():
        *lines, buffer = (buffer + chunk).split(b"\n")
        for line in lines:
            if not line.startswith(b"data:"):
                continue
            data = line[len(b"data:") :].strip()
            if data == b"[DONE]":
                if answer["finish_reason"] is None:
                    raise ValueError("stream closed without a choice finish reason")
                message["content"] = "".join(chunks)
                return body
            event = json.loads(data)
            choice = _first_choice(event)
            body["usage"] = event.get("usage") or event.get("usageMetadata") or body["usage"]
            if choice is not None:
                delta = choice.get("delta") or {}
                if answer["finish_reason"] is not None:
                    raise ValueError("unexpected choice after stream finish")
                if delta.get("refusal") or delta.get("tool_calls") or delta.get("function_call"):
                    raise ValueError("expected a text answer")
                answer["finish_reason"] = choice.get("finish_reason")
                piece = delta.get("content")
                if piece:
                    if not isinstance(piece, str):
                        raise ValueError("expected a text delta")
                    chunks.append(piece)
                    on_delta(piece)
    if answer["finish_reason"] is None:
        raise httpx.RemoteProtocolError("stream ended before the answer did")
    message["content"] = "".join(chunks)
    return body


async def _post_streamed(
    client: httpx.AsyncClient,
    url: str,
    *,
    on_delta: Callable[[str], None],
    total_seconds: float | None,
    **options: Any,
) -> httpx.Response:
    """POST a ``stream: true`` payload and return the response it adds up to.

    Status mapping, accounting and content checks then stay one path. A stream
    that breaks off after text has arrived leaves the work unfinished.
    ``on_delta`` gets each new piece. It runs
    inside the read, so it must neither wait nor raise.

    Usage needs no ``stream_options``: DeepSeek puts it on the last chunk
    either way, and a provider that does not know the field could refuse the
    request. A provider that sends no usage is logged as unknown, as before.
    """
    try:
        async with (
            asyncio.timeout(total_seconds),
            client.stream("POST", url, **options) as response,
        ):
            media_type = response.headers.get("content-type", "").lower()
            if not response.is_success or "text/event-stream" not in media_type:
                # An error, or a provider that ignored ``stream``.
                await response.aread()
                return response
            body = await _read_streamed_answer(response, on_delta)
    except TimeoutError as exc:
        raise httpx.ReadTimeout("streamed answer exceeded its total time") from exc
    except AttributeError as exc:
        raise ValueError("LLM stream event has an unexpected shape") from exc
    return httpx.Response(response.status_code, json=body, request=response.request)


async def _post_chat_completion_once(
    client: httpx.AsyncClient,
    *,
    base_url: str,
    api_key: str,
    payload: dict[str, Any],
    purpose: str,
    attempt_timeout_seconds: float | None,
    base_timeout: float | None,
    requested_effort: str | None,
    effective_effort: str | None,
    provider_profile: str | None,
    attempt_kind: str | None,
    direction: str,
    active_budget: ExecutionBudgetGuard | None,
    on_delta: Callable[[str], None] | None,
) -> str:
    prompt_tokens = cached_prompt_tokens = cache_creation_tokens = None
    completion_tokens = reasoning_tokens = output_chars = None
    first_content_ms: int | None = None
    recorded_timeout = (
        float(attempt_timeout_seconds)
        if attempt_timeout_seconds is not None
        else base_timeout
    )
    outcome: CallOutcome = "request"
    status_code: int | None = None
    cancelled = False
    cancel_reason: str | None = None
    started = time.monotonic()
    # One stage mark per attempt, so a request timed out inside this window
    # reports ``llm_post`` (with the elapsed part of the POST included) rather
    # than whatever it was doing before. No-op outside an HTTP request.
    request_trace.note_effort_resolution(
        requested_effort=requested_effort,
        effective_effort=effective_effort,
        provider_profile=provider_profile,
    )
    request_trace.begin_llm_post()
    try:
        post_options: dict[str, Any] = {}
        if attempt_timeout_seconds is not None:
            # Overrides the client's timeout for this request only.
            post_options["timeout"] = httpx.Timeout(attempt_timeout_seconds)

        async def send() -> httpx.Response:
            url = f"{base_url}/chat/completions"
            options = {
                "headers": {"Authorization": f"Bearer {api_key}"},
                "json": payload,
                **post_options,
            }
            if on_delta is None:
                return await client.post(url, **options)

            def timed(content: str) -> None:
                nonlocal first_content_ms
                if first_content_ms is None:
                    first_content_ms = int((time.monotonic() - started) * 1000)
                on_delta(content)

            total_seconds = _remaining_budget_seconds(active_budget)
            if total_seconds is None and recorded_timeout is not None:
                total_seconds = recorded_timeout * _STREAM_TOTAL_TIMEOUT_FACTOR
            return await _post_streamed(
                client, url, on_delta=timed, total_seconds=total_seconds, **options
            )

        add_cancel_callback = (
            getattr(active_budget, "add_cancel_callback", None)
            if active_budget is not None
            else None
        )
        if active_budget is not None and callable(add_cancel_callback):
            loop = asyncio.get_running_loop()
            post_task = asyncio.create_task(send())

            def _cancel_in_flight() -> None:
                if post_task.done():
                    return
                try:
                    running = asyncio.get_running_loop()
                except RuntimeError:
                    running = None
                if running is loop:
                    post_task.cancel()
                else:
                    with contextlib.suppress(RuntimeError):
                        loop.call_soon_threadsafe(post_task.cancel)

            remove_cancel_cb = add_cancel_callback(_cancel_in_flight)
            try:
                if active_budget.is_cancelled:
                    _cancel_in_flight()
                response = await post_task
            except asyncio.CancelledError:
                if not post_task.done():
                    post_task.cancel()
                    with contextlib.suppress(BaseException):
                        await post_task
                current = asyncio.current_task()
                outer_cancelling = current is not None and current.cancelling() > 0
                if not outer_cancelling and active_budget.is_cancelled:
                    outcome = "cancelled"
                    cancelled = True
                    request_trace.note_cancelled()
                    cancel_reason = _safe_cancel_reason(
                        getattr(active_budget, "cancel_reason", None)
                    )
                    raise LLMTranslationError(
                        TRANSLATION_UNAVAILABLE_NOTICE, reason="cancelled"
                    ) from None
                raise
            finally:
                remove_cancel_cb()
            if active_budget.is_cancelled:
                outcome = "cancelled"
                cancelled = True
                cancel_reason = _safe_cancel_reason(
                    getattr(active_budget, "cancel_reason", None)
                )
                request_trace.note_cancelled()
                raise LLMTranslationError(
                    TRANSLATION_UNAVAILABLE_NOTICE, reason="cancelled"
                )
        else:
            response = await send()
            if active_budget is not None and active_budget.is_cancelled:
                outcome = "cancelled"
                cancelled = True
                cancel_reason = _safe_cancel_reason(
                    getattr(active_budget, "cancel_reason", None)
                )
                request_trace.note_cancelled()
                raise LLMTranslationError(
                    TRANSLATION_UNAVAILABLE_NOTICE, reason="cancelled"
                )
        status_code = response.status_code
        try:
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            if active_budget is not None and active_budget.is_cancelled:
                outcome = "cancelled"
                cancelled = True
                cancel_reason = _safe_cancel_reason(
                    getattr(active_budget, "cancel_reason", None)
                )
                request_trace.note_cancelled()
                raise LLMTranslationError(
                    TRANSLATION_UNAVAILABLE_NOTICE, reason="cancelled"
                ) from exc
            outcome = "http_error"
            raise llm_error_from_response(
                exc.response, sent_payload=payload
            ) from exc
        outcome = "invalid_api_response"
        data = response.json()
        prompt_tokens, cached_prompt_tokens, cache_creation_tokens = _prompt_accounting(data)
        completion_tokens, reasoning_tokens, output_chars = _output_accounting(data)
        content = extract_llm_content(data)
        if active_budget is not None and active_budget.is_cancelled:
            outcome = "cancelled"
            cancelled = True
            cancel_reason = _safe_cancel_reason(
                getattr(active_budget, "cancel_reason", None)
            )
            request_trace.note_cancelled()
            raise LLMTranslationError(
                TRANSLATION_UNAVAILABLE_NOTICE, reason="cancelled"
            )
        outcome = "ok"
        return content
    except asyncio.CancelledError:
        if request_trace.corrective_timer_expired() and not (
            active_budget is not None and active_budget.is_cancelled
        ):
            outcome = "timeout"
        else:
            outcome = "cancelled"
            cancelled = True
            request_trace.note_cancelled()
        raise
    except LLMTranslationError as exc:
        if active_budget is not None and active_budget.is_cancelled:
            outcome = "cancelled"
            cancelled = True
            cancel_reason = _safe_cancel_reason(
                getattr(active_budget, "cancel_reason", None)
            )
            request_trace.note_cancelled()
            if exc.reason == "cancelled":
                raise
            raise LLMTranslationError(
                TRANSLATION_UNAVAILABLE_NOTICE, reason="cancelled"
            ) from exc
        raise
    except httpx.TimeoutException as exc:
        if active_budget is not None and active_budget.is_cancelled:
            outcome = "cancelled"
            cancelled = True
            cancel_reason = _safe_cancel_reason(
                getattr(active_budget, "cancel_reason", None)
            )
            request_trace.note_cancelled()
            raise LLMTranslationError(
                TRANSLATION_UNAVAILABLE_NOTICE, reason="cancelled"
            ) from exc
        outcome = "timeout"
        raise LLMTranslationError(
            TRANSLATION_UNAVAILABLE_NOTICE, reason="timeout"
        ) from exc
    except httpx.ConnectError as exc:
        if active_budget is not None and active_budget.is_cancelled:
            outcome = "cancelled"
            cancelled = True
            cancel_reason = _safe_cancel_reason(
                getattr(active_budget, "cancel_reason", None)
            )
            request_trace.note_cancelled()
            raise LLMTranslationError(
                TRANSLATION_UNAVAILABLE_NOTICE, reason="cancelled"
            ) from exc
        outcome = "connect"
        raise LLMTranslationError(
            TRANSLATION_UNAVAILABLE_NOTICE, reason="connect"
        ) from exc
    except httpx.RequestError as exc:
        if active_budget is not None and active_budget.is_cancelled:
            outcome = "cancelled"
            cancelled = True
            cancel_reason = _safe_cancel_reason(
                getattr(active_budget, "cancel_reason", None)
            )
            request_trace.note_cancelled()
            raise LLMTranslationError(
                TRANSLATION_UNAVAILABLE_NOTICE, reason="cancelled"
            ) from exc
        outcome = "request"
        raise LLMTranslationError(
            TRANSLATION_UNAVAILABLE_NOTICE,
            reason="request",
            detail="upstream_error" if isinstance(exc, _UpstreamStreamError) else "unspecified",
        ) from None
    except (json.JSONDecodeError, KeyError, IndexError, TypeError, ValueError) as exc:
        if active_budget is not None and active_budget.is_cancelled:
            outcome = "cancelled"
            cancelled = True
            cancel_reason = _safe_cancel_reason(
                getattr(active_budget, "cancel_reason", None)
            )
            request_trace.note_cancelled()
            raise LLMTranslationError(
                TRANSLATION_UNAVAILABLE_NOTICE, reason="cancelled"
            ) from exc
        # Response ENVELOPE failure (malformed JSON, wrong schema): a gateway
        # or schema outage, not model content drift. Distinct from
        # "invalid_response" (blank output / broken placeholders) so the HTML
        # paths do not burn a plain-retry call on an outage that would fail
        # identically.
        outcome = "invalid_api_response"
        raise LLMTranslationError(
            TRANSLATION_UNAVAILABLE_NOTICE, reason="invalid_api_response"
        ) from exc
    finally:
        request_trace.note_llm_outcome(outcome)
        request_trace.end_llm_post()
        elapsed_ms = int((time.monotonic() - started) * 1000)
        LOGGER.info(
            "llm call purpose=%s outcome=%s status=%s elapsed_ms=%s "
            "requested_effort=%s effective_effort=%s provider_profile=%s "
            "timeout_s=%s cancelled=%s cancel_reason=%s attempt_kind=%s "
            "prompt_tokens=%s cached_prompt_tokens=%s cache_creation_tokens=%s "
            "%sdirection=%s completion_tokens=%s reasoning_tokens=%s "
            "output_chars=%s",
            purpose,
            outcome,
            status_code,
            elapsed_ms,
            requested_effort or "-",
            effective_effort or "-",
            provider_profile or "-",
            f"{recorded_timeout:.2f}" if recorded_timeout is not None else "-",
            "true" if cancelled else "false",
            cancel_reason or "-",
            attempt_kind or "-",
            "-" if prompt_tokens is None else prompt_tokens,
            "-" if cached_prompt_tokens is None else cached_prompt_tokens,
            "-" if cache_creation_tokens is None else cache_creation_tokens,
            "" if first_content_ms is None else f"first_content_ms={first_content_ms} ",
            direction,
            "-" if completion_tokens is None else completion_tokens,
            "-" if reasoning_tokens is None else reasoning_tokens,
            "-" if output_chars is None else output_chars,
        )


async def post_chat_completion(
    client: httpx.AsyncClient,
    messages: list[dict],
    *,
    purpose: str,
    model: str | None = None,
    temperature: float = 0,
    max_tokens: int | None = None,
    response_format: dict | None = None,
    model_env: str | None = None,
    extra_body: dict | None = None,
    timeout_seconds: float | None = None,
    call_metadata: LlmCallMetadata | None = None,
    max_transient_retries: int = 0,
    llm_config: LlmRuntimeConfig | None = None,
    on_content: Callable[[str], None] | None = None,
    on_delta: Callable[[str], None] | None = None,
) -> str:
    """POST one chat completion and return the message content.

    ``extra_body`` adds provider-specific top-level fields (for example
    DeepSeek's ``thinking``); it may not replace the fields built here.
    ``max_transient_retries`` bounds automatic retries on temporary refusals
    (503 and non-quota 429) and connection setup failures.
    ``on_content`` asks the provider to stream and receives the unchecked
    answer so far. ``on_delta`` receives only each new piece instead.
    Once text has arrived we never reconnect and replay
    that generation automatically.
    """
    if llm_config is not None:
        base_url, api_key, resolved_model = resolve_llm_config(
            model_env, llm_config=llm_config
        )
        timeout_seconds = resolve_effective_timeout_seconds(
            explicit_timeout_seconds=timeout_seconds,
            bound_llm_config=llm_config,
        )
    else:
        base_url, api_key, resolved_model = resolve_llm_config(model_env)
    effective_model = model if model is not None else resolved_model
    payload: dict[str, Any] = {
        "model": effective_model,
        "messages": messages,
        "temperature": temperature,
    }
    if max_tokens is not None:
        payload["max_tokens"] = max_tokens
    if response_format is not None:
        payload["response_format"] = response_format
    if on_content is not None and on_delta is not None:
        raise ValueError("choose either on_content or on_delta")
    if on_content is not None or on_delta is not None:
        payload["stream"] = True
    for key, value in (extra_body or {}).items():
        if key in payload:
            raise ValueError(f"extra_body may not replace {key}")
        payload[key] = value
    endpoint_key = _endpoint_adaptation_key(base_url, effective_model)
    _apply_endpoint_adaptations(payload, _get_endpoint_state(endpoint_key))
    meta = call_metadata if call_metadata is not None else current_call_metadata()
    requested_effort = (
        _safe_requested_effort(meta.requested_effort) if meta is not None else None
    )
    effective_effort = (
        _safe_effective_effort(meta.effective_effort) if meta is not None else None
    )
    provider_profile = (
        _safe_provider_profile(meta.provider_profile) if meta is not None else None
    )
    attempt_kind = (
        _safe_attempt_kind(meta.attempt_kind) if meta is not None else None
    )
    # Translation calls name their pair in the metadata; a semantic review has
    # none, so it takes the pair its request recorded.
    direction = meta.direction if meta is not None else None
    if direction is None:
        trace = request_trace.current()
        direction = trace.direction if trace is not None else None
    if direction not in _KNOWN_DIRECTIONS:
        direction = "-"
    base_timeout = (
        float(timeout_seconds)
        if timeout_seconds is not None
        else (
            float(meta.timeout_seconds)
            if meta is not None and meta.timeout_seconds is not None
            else _client_read_timeout(client)
        )
    )
    # The last point before money is spent, and the one place the decision is
    # made. A request whose own budget is already spent must not start a POST:
    # the deadline normally stops it by cancelling the task, but a layer that
    # swallows cancellation, a retry shaped as a new call, or a fallback that
    # runs after the cancel arrived would each reach here with the answer
    # already sent. Refusing HERE is what makes "no paid work after the 504" a
    # property of the transport rather than of the chain above it. No-op
    # outside an HTTP request, and no-op for a request with no deadline.
    if request_trace.deadline_expired():
        raise LLMTranslationError(
            TRANSLATION_UNAVAILABLE_NOTICE, reason="timeout"
        )
    active_budget = current_execution_budget()
    if active_budget is not None:
        try:
            active_budget.ensure_transport_can_start()
        except LLMTranslationError as exc:
            if exc.reason == "cancelled":
                request_trace.note_cancelled()
            raise

    max_retries = max(0, int(max_transient_retries))
    attempt_timeout_seconds = timeout_seconds
    transient_retry_count = 0
    applied_adaptations: dict[tuple[str, str], str] = {}
    recorded_success = False

    def _record_payload_accepted() -> None:
        nonlocal recorded_success
        if recorded_success:
            return
        recorded_success = True
        _record_endpoint_success(
            endpoint_key,
            keep_thinking_key=(
                _param_val_key("thinking", payload["thinking"])
                if "thinking" in payload
                else None
            ),
            applied_adaptations=applied_adaptations,
        )

    if on_content is not None:
        # Only callers requesting cumulative snapshots pay for each prefix.
        prefix: list[str] = []

        def cumulative(piece: str) -> None:
            prefix.append(piece)
            on_content("".join(prefix))

        on_delta = cumulative

    wrapped_on_delta: Callable[[str], None] | None = None
    if on_delta is not None:
        def _on_delta_and_record(piece: str) -> None:
            _record_payload_accepted()
            on_delta(piece)
        wrapped_on_delta = _on_delta_and_record

    while True:
        try:
            content = await _post_chat_completion_once(
                client,
                base_url=base_url,
                api_key=api_key,
                payload=payload,
                purpose=purpose,
                attempt_timeout_seconds=attempt_timeout_seconds,
                base_timeout=base_timeout,
                requested_effort=requested_effort,
                effective_effort=effective_effort,
                provider_profile=provider_profile,
                attempt_kind=attempt_kind,
                direction=direction,
                active_budget=active_budget,
                on_delta=wrapped_on_delta,
            )
        except LLMTranslationError as exc:
            cause = exc.__cause__
            if (
                isinstance(cause, httpx.HTTPStatusError)
                and cause.response.status_code in (400, 422)
                and not (active_budget is not None and active_budget.is_cancelled)
                and not request_trace.deadline_expired()
            ):
                detected = _detect_rejected_optional_parameter(
                    cause.response,
                    payload,
                    endpoint_state=_get_endpoint_state(endpoint_key),
                )
                if detected is not None:
                    param_name, val_key, action = detected
                    pair = (param_name, val_key)
                    if pair not in applied_adaptations:
                        remaining = _remaining_budget_seconds(active_budget)
                        if remaining is None or remaining >= 1.0:
                            applied_adaptations[pair] = action
                            _apply_endpoint_adaptations(payload, {pair: action})
                            LOGGER.warning(
                                "llm provider rejected optional parameter=%s; "
                                "retrying with action=%s",
                                param_name,
                                action,
                            )
                            if remaining is not None:
                                tightened = max(0.05, remaining - 0.5)
                                attempt_timeout_seconds = (
                                    min(base_timeout, tightened)
                                    if base_timeout is not None
                                    else tightened
                                )
                            continue
            if applied_adaptations and exc.reason == "invalid_response":
                _record_payload_accepted()
            if transient_retry_count > 0:
                request_trace.note_transient_retry(succeeded=False)
            if transient_retry_count >= max_retries:
                _log_unrecovered_parameter_rejection(exc.diagnostic.detail)
                raise
            if active_budget is not None and active_budget.is_cancelled:
                raise
            delay = _transient_retry_delay(exc, retry_number=transient_retry_count + 1)
            if delay is None:
                _log_unrecovered_parameter_rejection(exc.diagnostic.detail)
                raise
            if request_trace.deadline_expired():
                raise
            remaining = _remaining_budget_seconds(active_budget)
            if remaining is not None and (
                remaining < _MIN_RETRY_REMAINING_SECONDS
                or delay > remaining - _MIN_RETRY_REMAINING_SECONDS
            ):
                raise
            transient_retry_count += 1
            await _sleep_with_cancel(delay, active_budget)
            if active_budget is not None and active_budget.is_cancelled:
                request_trace.note_cancelled()
                raise LLMTranslationError(
                    TRANSLATION_UNAVAILABLE_NOTICE, reason="cancelled"
                ) from exc
            if request_trace.deadline_expired():
                raise
            remaining = _remaining_budget_seconds(active_budget)
            if remaining is not None:
                if remaining < _MIN_RETRY_REMAINING_SECONDS:
                    raise
                tightened = max(0.05, remaining - 1.0)
                attempt_timeout_seconds = (
                    min(base_timeout, tightened)
                    if base_timeout is not None
                    else tightened
                )
        except BaseException:
            if transient_retry_count > 0:
                request_trace.note_transient_retry(succeeded=False)
            raise
        else:
            _record_payload_accepted()
            if transient_retry_count > 0:
                request_trace.note_transient_retry(succeeded=True)
            return content

