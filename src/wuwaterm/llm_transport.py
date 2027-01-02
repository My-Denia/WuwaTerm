"""Minimal HTTP/SSE transport for OpenAI-compatible chat completions.

Owns endpoint config resolution, shared TLS loading, one POST/SSE path,
strict non-idempotent retry gating, cooperative cancellation, truncation and
error-envelope checks, failure diagnostics, and a redacted per-attempt log line.
Nothing here ever logs the base URL, API key, model name, prompt, or output.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import json
import logging
import math
import os
import random
import ssl
import threading
import time
from collections.abc import AsyncIterator, Callable, Coroutine, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Literal, Protocol, TypeVar, get_args

import httpx

from . import request_trace
from .provider_capabilities import (
    CONCRETE_THINKING_MODES,
    redact_effective_effort,
    redact_provider_profile_name,
)

LOGGER = logging.getLogger(__name__)

BUDGET_EXHAUSTED_NOTICE = (
    "本月翻译额度已用完,请稍后再试。\n"
    "This month's translation quota is used up. Please try again later."
)
TRANSLATION_UNAVAILABLE_NOTICE = (
    "翻译服务暂时不可用，请稍后再试。\n"
    "Translation service is temporarily unavailable. Please try again later."
)

_LLM_FAILURE_REASONS = frozenset({
    "budget", "operation_budget", "cancelled", "rate_limit", "upstream",
    "timeout", "connect", "request", "http", "invalid_api_response",
    "invalid_response", "protected_text_integrity", "stale_before_llm",
    "authorization_changed_before_llm", "translation_unavailable", "unknown",
})
_LLM_FAILURE_DETAILS = frozenset({
    "empty_output", "non_text_output", "truncated_output",
    "missing_placeholder", "duplicate_placeholder", "not_configured",
    "auth_failed", "insufficient_balance", "model_not_found",
    "invalid_parameters", "upstream_error", "unspecified",
})
LlmFailureDetail = Literal[
    "not_configured", "auth_failed", "insufficient_balance", "model_not_found",
    "invalid_parameters", "timeout", "truncated_output", "upstream_error",
    "invalid_response", "connection_failed",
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

CallOutcome = Literal[
    "ok", "http_error", "timeout", "connect", "request", "invalid_api_response", "cancelled",
]
CONTROLLED_CANCEL_REASONS = frozenset({
    "cancelled", "user_cancelled", "client_disconnected", "deadline_exceeded",
    "timeout", "shutdown", "superseded", "budget_exhausted", "task_cancelled",
})
_KNOWN_REQUESTED_EFFORTS = frozenset(CONCRETE_THINKING_MODES)
_KNOWN_ATTEMPT_KINDS = frozenset({"initial", "timeout_fallback", "paragraph_repair"})
_KNOWN_DIRECTIONS = frozenset({"zh->en", "en->zh"})
_TRUNCATED_FINISH_REASONS = frozenset({"length", "max_tokens"})
_COMPLETE_FINISH_REASONS = frozenset({"stop", "end_turn", "stop_sequence", "eos"})
_INTERRUPTED_FINISH_REASONS = frozenset({"insufficient_system_resource", "aborted", "error"})
_QUOTA_EXHAUSTION_MARKERS = ("budget", "max_budget", "quota", "insufficient_quota", "billing")
_AUTH_ERROR_CODES = frozenset({"invalid_api_key", "authentication_error", "api_key_invalid"})
_MODEL_NOT_FOUND_ERROR_CODES = frozenset({"model_not_found", "1211"})
_MAX_LLM_DIAGNOSTIC_COUNT = 2_147_483_647
_MAX_RETRY_DELAY_SECONDS = 8.0
_MIN_RETRY_REMAINING_SECONDS = 5.0
_RETRY_BACKOFF_MIN_BASE_SECONDS = 0.25
_RETRY_BACKOFF_MAX_BASE_SECONDS = 0.75
_STREAM_TOTAL_TIMEOUT_FACTOR = 2


class _UpstreamStreamError(httpx.RemoteProtocolError):
    """The provider interrupted the answer, possibly after billable work."""


def _safe_str(value: object, allowed: frozenset[str], fallback: str) -> str:
    return value if type(value) is str and value in allowed else fallback


def _safe_count(value: object) -> int | None:
    return value if type(value) is int and 0 <= value <= _MAX_LLM_DIAGNOSTIC_COUNT else None


def _prompt_accounting(data: Any) -> tuple[int | None, int | None, int | None]:
    """Provider-reported input, cache-read, and cache-write token counts."""
    usage = (data.get("usage") or data.get("usageMetadata")) if isinstance(data, dict) else None
    if not isinstance(usage, dict):
        return None, None, None

    def count(*keys: str) -> int | None:
        for key in keys:
            if (val := _safe_count(usage.get(key))) is not None:
                return val
        return None

    cached = None
    for key in ("prompt_tokens_details", "input_tokens_details"):
        details = usage.get(key)
        if isinstance(details, dict) and (val := _safe_count(details.get("cached_tokens"))) is not None:
            cached = val
            break
    if cached is None:
        cached = count("cache_read_input_tokens", "prompt_cache_hit_tokens", "cachedContentTokenCount")
    return (
        count("prompt_tokens", "input_tokens", "promptTokenCount"),
        cached,
        count("cache_creation_input_tokens"),
    )


def _output_accounting(data: Any) -> tuple[int | None, int | None, int | None]:
    """``(completion_tokens, reasoning_tokens, output_chars)`` of one response."""
    body = data if isinstance(data, dict) else {}
    raw_usage = body.get("usage")
    usage = raw_usage if isinstance(raw_usage, dict) else {}
    raw_details = usage.get("completion_tokens_details")
    details = raw_details if isinstance(raw_details, dict) else {}
    choices = body.get("choices")
    first = choices[0] if isinstance(choices, list) and choices else None
    message = first.get("message") if isinstance(first, dict) else None
    content = message.get("content", 0) if isinstance(message, dict) else 0
    chars = 0 if content is None else len(content) if isinstance(content, str) else None
    return (
        _safe_count(usage.get("completion_tokens")),
        _safe_count(details.get("reasoning_tokens")),
        chars,
    )


@dataclass(frozen=True)
class LLMFailureDiagnostic:
    """Safe, bounded metadata for one failed LLM translation attempt."""

    reason: str
    detail: str = "unspecified"
    expected_count: int | None = None
    actual_count: int | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "reason", _safe_str(self.reason, _LLM_FAILURE_REASONS, "unknown"))
        object.__setattr__(self, "detail", _safe_str(self.detail, _LLM_FAILURE_DETAILS, "unspecified"))
        object.__setattr__(self, "expected_count", _safe_count(self.expected_count))
        object.__setattr__(self, "actual_count", _safe_count(self.actual_count))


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
            reason, detail=detail, expected_count=expected_count, actual_count=actual_count
        )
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
        if type(attached) is not LLMFailureDiagnostic or type(attached.reason) is not str or attached.reason != base.reason:
            return base
        return LLMFailureDiagnostic(
            base.reason,
            detail=attached.detail,
            expected_count=attached.expected_count,
            actual_count=attached.actual_count,
        )
    except Exception:
        return base


def llm_failure_detail_for_wire(
    diagnostic: LLMFailureDiagnostic | None,
) -> LlmFailureDetail | None:
    """Project an internal diagnostic onto the closed API wire detail enum."""
    if type(diagnostic) is not LLMFailureDiagnostic:
        return None
    return _WIRE_DETAIL_BY_DETAIL.get(diagnostic.detail) or _WIRE_DETAIL_BY_REASON.get(
        diagnostic.reason
    )


def log_llm_failure(diagnostic: LLMFailureDiagnostic) -> None:
    """Log one swallowed LLM failure with fixed-vocabulary fields only."""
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
            TRANSLATION_UNAVAILABLE_NOTICE, reason="invalid_response", detail="non_text_output"
        )
    normalized = content.strip()
    if not normalized:
        raise LLMTranslationError(
            TRANSLATION_UNAVAILABLE_NOTICE, reason="invalid_response", detail="empty_output"
        )
    return normalized


def _first_choice(data: Any) -> dict[str, Any] | None:
    if not isinstance(data, dict):
        raise ValueError("LLM response is not an object")
    if data.get("error") or data.get("model") == "error":
        raise _UpstreamStreamError("the provider reported an error")
    choices = data["choices"]
    if not isinstance(choices, list):
        raise ValueError("invalid LLM choices")
    if not choices:
        return None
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
    # Only ``content`` is read; provider reasoning fields stay isolated.
    content = message["content"]
    if not isinstance(content, str):
        raise ValueError("LLM content is not text")
    if finish_reason in _TRUNCATED_FINISH_REASONS:
        raise LLMTranslationError(
            TRANSLATION_UNAVAILABLE_NOTICE, reason="invalid_response", detail="truncated_output"
        )
    if finish_reason is not None and finish_reason not in _COMPLETE_FINISH_REASONS:
        raise ValueError("provider did not confirm a complete answer")
    return require_nonblank_llm_output(content)


def _response_json(response: httpx.Response) -> Any:
    try:
        return response.json()
    except ValueError:
        return None


def _error_text_from_json(data: Any) -> str:
    if data is None:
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

    collect(data["error"] if isinstance(data, dict) and "error" in data else data)
    return " ".join(parts).casefold()


def _has_quota_signal(data: Any) -> bool:
    text = _error_text_from_json(data)
    return bool(text and any(marker in text for marker in _QUOTA_EXHAUSTION_MARKERS))


def _classify_4xx_detail(data: Any) -> str:
    """Classify a 400/422 JSON error into a safe fixed detail without retrying."""
    if isinstance(data, list) and data and isinstance(data[0], dict):
        data = data[0]
    err = data.get("error") if isinstance(data, dict) else None
    if not isinstance(err, dict):
        return "invalid_parameters"
    raw_code = err.get("code")
    code = str(raw_code).strip().lower() if isinstance(raw_code, (str, int)) else ""
    raw_status = err.get("status")
    status = raw_status.strip().upper() if isinstance(raw_status, str) else ""
    raw_msg = err.get("message")
    msg = raw_msg.casefold() if type(raw_msg) is str else ""
    if code in _AUTH_ERROR_CODES or status == "UNAUTHENTICATED" or (
        ("api key" in msg or "api_key" in msg)
        and any(w in msg for w in ("valid", "invalid", "incorrect", "missing", "expired", "unauthorized"))
    ):
        return "auth_failed"
    if code in _MODEL_NOT_FOUND_ERROR_CODES or any(
        p in msg for p in ("model not found", "unknown model", "model_not_found", "no such model")
    ) or ("model" in msg and "does not exist" in msg):
        return "model_not_found"
    return "invalid_parameters"


def llm_error_from_response(response: httpx.Response) -> LLMTranslationError:
    status = response.status_code
    if status >= 500:
        return LLMTranslationError(TRANSLATION_UNAVAILABLE_NOTICE, reason="upstream")
    data = _response_json(response)
    if status == 429:
        reason = "budget" if _has_quota_signal(data) else "rate_limit"
        return LLMTranslationError(BUDGET_EXHAUSTED_NOTICE, reason=reason)
    if status == 402:
        return LLMTranslationError(
            TRANSLATION_UNAVAILABLE_NOTICE, reason="http", detail="insufficient_balance"
        )
    if _has_quota_signal(data):
        return LLMTranslationError(BUDGET_EXHAUSTED_NOTICE, reason="budget")
    if status in (401, 403):
        return LLMTranslationError(
            TRANSLATION_UNAVAILABLE_NOTICE, reason="http", detail="auth_failed"
        )
    if status == 404:
        return LLMTranslationError(
            TRANSLATION_UNAVAILABLE_NOTICE, reason="http", detail="model_not_found"
        )
    if status in (400, 422):
        return LLMTranslationError(
            TRANSLATION_UNAVAILABLE_NOTICE, reason="http", detail=_classify_4xx_detail(data)
        )
    return LLMTranslationError(TRANSLATION_UNAVAILABLE_NOTICE, reason="http")


@dataclass(frozen=True)
class LlmRuntimeConfig:
    """Explicit OpenAI-compatible LLM configuration bypassing ``os.environ``."""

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
            if override := self.semantic_review_model.strip():
                return override
        return self.model.strip()

    def is_configured(self) -> bool:
        return bool(
            self.normalized_base_url() and self.normalized_api_key() and self.normalized_model()
        )


def resolve_effective_timeout_seconds(
    *,
    request_llm_config: LlmRuntimeConfig | None = None,
    explicit_timeout_seconds: float | None = None,
    bound_llm_config: LlmRuntimeConfig | None = None,
    default_timeout_seconds: float | None = None,
) -> float | None:
    """Resolve effective LLM timeout: request config > explicit > bound config > default."""
    for candidate in (
        request_llm_config.timeout_seconds if request_llm_config is not None else None,
        explicit_timeout_seconds,
        bound_llm_config.timeout_seconds if bound_llm_config is not None else None,
        default_timeout_seconds,
    ):
        if candidate is not None:
            return max(0.1, float(candidate))
    return None


def resolve_llm_config(
    model_env: str | None = None, *, llm_config: LlmRuntimeConfig | None = None
) -> tuple[str, str, str]:
    """Return ``(base_url_without_trailing_slash, api_key, model)``."""
    if llm_config is not None:
        return (
            llm_config.normalized_base_url(),
            llm_config.normalized_api_key(),
            llm_config.normalized_model(
                semantic_review=(model_env == "WUWATERM_SEMANTIC_REVIEW_MODEL")
            ),
        )
    base_url = (
        os.getenv("WUWATERM_OPENAI_BASE_URL") or os.getenv("OPENAI_BASE_URL") or ""
    ).strip().rstrip("/")
    api_key = (
        os.getenv("WUWATERM_OPENAI_API_KEY") or os.getenv("OPENAI_API_KEY") or ""
    ).strip()
    model = os.getenv("WUWATERM_OPENAI_MODEL", "").strip()
    if model_env and (override := os.getenv(model_env, "").strip()):
        model = override
    return base_url, api_key, model


def llm_configured(*, llm_config: LlmRuntimeConfig | None = None) -> bool:
    return llm_config.is_configured() if llm_config is not None else all(resolve_llm_config())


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
    return load.result() if load.done() else await asyncio.shield(asyncio.wrap_future(load))


@dataclass(frozen=True)
class LlmCallMetadata:
    """Non-sensitive execution metadata attached to one LLM transport attempt."""

    requested_effort: str | None = None
    effective_effort: str | None = None
    provider_profile: str | None = None
    timeout_seconds: float | None = None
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
    """Bound queue and transport together; only translate our own expiry."""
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
    return _ACTIVE_EXECUTION_BUDGET.get()


@contextmanager
def activate_execution_budget(
    budget: ExecutionBudgetGuard | None,
) -> Iterator[ExecutionBudgetGuard | None]:
    token = _ACTIVE_EXECUTION_BUDGET.set(budget)
    try:
        yield budget
    finally:
        _ACTIVE_EXECUTION_BUDGET.reset(token)


def current_call_metadata() -> LlmCallMetadata | None:
    return _ACTIVE_CALL_METADATA.get()


@contextmanager
def activate_call_metadata(
    metadata: LlmCallMetadata | None,
) -> Iterator[LlmCallMetadata | None]:
    token = _ACTIVE_CALL_METADATA.set(metadata)
    try:
        yield metadata
    finally:
        _ACTIVE_CALL_METADATA.reset(token)


def _parse_retry_after_seconds(headers: httpx.Headers) -> float | None:
    """Parse non-negative integer seconds or RFC 7231 HTTP-date, capped at 8.0 s."""
    raw_value = headers.get("retry-after")
    if not isinstance(raw_value, str) or not (candidate := raw_value.strip()):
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
    return min(_MAX_RETRY_DELAY_SECONDS, delta) if math.isfinite(delta) and delta >= 0.0 else None


def _remaining_budget_seconds(active_budget: ExecutionBudgetGuard | None) -> float | None:
    traced = request_trace.remaining_budget_seconds()
    budget_rem = active_budget.remaining_seconds() if active_budget is not None else None
    if budget_rem is None:
        return traced
    return budget_rem if traced is None else min(budget_rem, traced)


def _transient_retry_delay(exc: LLMTranslationError, *, retry_number: int) -> float | None:
    """Only retry connection setup or explicit temporary refusals (503 / non-quota 429)."""
    if exc.reason == "cancelled":
        return None
    scale = 2 ** max(0, retry_number - 1)
    def jitter() -> float:
        return random.uniform(
            min(_MAX_RETRY_DELAY_SECONDS, _RETRY_BACKOFF_MIN_BASE_SECONDS * scale),
            min(_MAX_RETRY_DELAY_SECONDS, _RETRY_BACKOFF_MAX_BASE_SECONDS * scale),
        )
    cause = exc.__cause__
    if isinstance(cause, httpx.HTTPStatusError):
        response = cause.response
        if response.status_code == 503 or (
            response.status_code == 429 and not _has_quota_signal(_response_json(response))
        ):
            parsed = _parse_retry_after_seconds(response.headers)
            return parsed if parsed is not None else jitter()
    if isinstance(cause, (httpx.ConnectError, httpx.ConnectTimeout)):
        return jitter()
    return None


_T = TypeVar("_T")


async def _await_with_budget_cancel(
    coro: Coroutine[Any, Any, _T], active_budget: ExecutionBudgetGuard | None
) -> _T:
    """Await ``coro``, cancelling immediately if ``active_budget`` cancels."""
    add_cancel_callback = (
        getattr(active_budget, "add_cancel_callback", None) if active_budget is not None else None
    )
    if active_budget is None or not callable(add_cancel_callback):
        result = await coro
        if active_budget is not None and active_budget.is_cancelled:
            request_trace.note_cancelled()
            raise LLMTranslationError(TRANSLATION_UNAVAILABLE_NOTICE, reason="cancelled")
        return result

    loop = asyncio.get_running_loop()
    task: asyncio.Task[_T] = asyncio.create_task(coro)

    def _cancel_task() -> None:
        if task.done():
            return
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is loop:
            task.cancel()
        else:
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(task.cancel)

    remove_cancel_cb = add_cancel_callback(_cancel_task)
    try:
        if active_budget.is_cancelled:
            _cancel_task()
        result = await task
    except asyncio.CancelledError:
        if not task.done():
            task.cancel()
            with contextlib.suppress(BaseException):
                await task
        current = asyncio.current_task()
        if not (current is not None and current.cancelling() > 0) and active_budget.is_cancelled:
            request_trace.note_cancelled()
            raise LLMTranslationError(TRANSLATION_UNAVAILABLE_NOTICE, reason="cancelled") from None
        raise
    finally:
        remove_cancel_cb()
    if active_budget.is_cancelled:
        request_trace.note_cancelled()
        raise LLMTranslationError(TRANSLATION_UNAVAILABLE_NOTICE, reason="cancelled")
    return result


async def _read_streamed_answer(
    response: httpx.Response, on_delta: Callable[[str], None]
) -> dict[str, Any]:
    """Fold SSE events up to ``[DONE]`` into the JSON shape of a plain answer."""
    chunks: list[str] = []
    message: dict[str, str] = {}
    answer: dict[str, Any] = {"message": message, "finish_reason": None}
    body: dict[str, Any] = {"choices": [answer], "usage": None}
    buffer = b""
    # Split raw bytes on b"\n": aiter_lines also splits on U+2028/U+2029/U+0085.
    async for chunk in response.aiter_bytes():
        *lines, buffer = (buffer + chunk).split(b"\n")
        for line in lines:
            if not line.startswith(b"data:"):
                continue
            data = line[5:].strip()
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
                # Only ``content`` is streamed; ``reasoning_content`` stays isolated.
                if piece := delta.get("content"):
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
    """POST ``stream: true`` and fold SSE into one response, or read plain JSON fallback."""
    try:
        async with asyncio.timeout(total_seconds), client.stream("POST", url, **options) as response:
            if not response.is_success or "text/event-stream" not in response.headers.get("content-type", "").lower():
                await response.aread()
                return response
            body = await _read_streamed_answer(response, on_delta)
    except TimeoutError as exc:
        raise httpx.ReadTimeout("streamed answer exceeded its total time") from exc
    except AttributeError as exc:
        raise ValueError("LLM stream event has an unexpected shape") from exc
    return httpx.Response(response.status_code, json=body, request=response.request)


async def post_chat_completion(
    client: httpx.AsyncClient,
    messages: list[dict],
    *,
    purpose: str,
    model: str | None = None,
    temperature: float | None = 0,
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
    """POST one chat completion and return the verified text content."""
    if llm_config is not None:
        base_url, api_key, resolved_model = resolve_llm_config(model_env, llm_config=llm_config)
        timeout_seconds = resolve_effective_timeout_seconds(
            explicit_timeout_seconds=timeout_seconds, bound_llm_config=llm_config
        )
    else:
        base_url, api_key, resolved_model = resolve_llm_config(model_env)

    payload: dict[str, Any] = {
        "model": model if model is not None else resolved_model,
        "messages": messages,
    }
    if temperature is not None:
        payload["temperature"] = temperature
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

    meta = call_metadata if call_metadata is not None else current_call_metadata()
    requested_effort = (
        meta.requested_effort
        if meta is not None and type(meta.requested_effort) is str and meta.requested_effort in _KNOWN_REQUESTED_EFFORTS
        else None
    )
    effective_effort = redact_effective_effort(meta.effective_effort) if meta is not None else None
    provider_profile = redact_provider_profile_name(meta.provider_profile) if meta is not None else None
    attempt_kind = (
        meta.attempt_kind
        if meta is not None and type(meta.attempt_kind) is str and meta.attempt_kind in _KNOWN_ATTEMPT_KINDS
        else None
    )
    direction = meta.direction if meta is not None else None
    if direction is None and (trace := request_trace.current()) is not None:
        direction = trace.direction
    if direction not in _KNOWN_DIRECTIONS:
        direction = "-"
    read_timeout = getattr(getattr(client, "timeout", None), "read", None)
    client_read = float(read_timeout) if isinstance(read_timeout, (int, float)) and not isinstance(read_timeout, bool) else None
    base_timeout = (
        float(timeout_seconds)
        if timeout_seconds is not None
        else (float(meta.timeout_seconds) if meta is not None and meta.timeout_seconds is not None else client_read)
    )

    # Final choke-point before any paid POST starts.
    if request_trace.deadline_expired():
        raise LLMTranslationError(TRANSLATION_UNAVAILABLE_NOTICE, reason="timeout")
    active_budget = current_execution_budget()
    if active_budget is not None:
        try:
            active_budget.ensure_transport_can_start()
        except LLMTranslationError as exc:
            if exc.reason == "cancelled":
                request_trace.note_cancelled()
            raise

    if on_content is not None:
        prefix: list[str] = []

        def cumulative(piece: str) -> None:
            prefix.append(piece)
            on_content("".join(prefix))

        on_delta = cumulative

    async def _send_attempt(attempt_timeout: float | None) -> str:
        prompt_tokens = cached_prompt_tokens = cache_creation_tokens = None
        completion_tokens = reasoning_tokens = output_chars = None
        first_content_ms: int | None = None
        recorded_timeout = float(attempt_timeout) if attempt_timeout is not None else base_timeout
        outcome: CallOutcome = "request"
        status_code: int | None = None

        def check_cancelled(cause: Exception | None = None) -> None:
            nonlocal outcome
            if active_budget is None or not active_budget.is_cancelled:
                return
            outcome = "cancelled"
            if isinstance(cause, LLMTranslationError) and cause.reason == "cancelled":
                return
            raise LLMTranslationError(TRANSLATION_UNAVAILABLE_NOTICE, reason="cancelled") from cause

        started = time.monotonic()
        request_trace.note_effort_resolution(
            requested_effort=requested_effort,
            effective_effort=effective_effort,
            provider_profile=provider_profile,
        )
        request_trace.begin_llm_post()
        try:
            options: dict[str, Any] = {
                "headers": {"Authorization": f"Bearer {api_key}"},
                "json": payload,
            }
            if attempt_timeout is not None:
                options["timeout"] = httpx.Timeout(attempt_timeout)

            async def send() -> httpx.Response:
                url = f"{base_url}/chat/completions"
                if on_delta is None:
                    return await client.post(url, **options)

                def timed(piece: str) -> None:
                    nonlocal first_content_ms
                    if first_content_ms is None:
                        first_content_ms = int((time.monotonic() - started) * 1000)
                    on_delta(piece)

                total_seconds = _remaining_budget_seconds(active_budget)
                if total_seconds is None and recorded_timeout is not None:
                    total_seconds = recorded_timeout * _STREAM_TOTAL_TIMEOUT_FACTOR
                return await _post_streamed(client, url, on_delta=timed, total_seconds=total_seconds, **options)

            response = await _await_with_budget_cancel(send(), active_budget)
            status_code = response.status_code
            try:
                response.raise_for_status()
            except httpx.HTTPStatusError as exc:
                check_cancelled(exc)
                outcome = "http_error"
                raise llm_error_from_response(exc.response) from exc
            outcome = "invalid_api_response"
            data = response.json()
            prompt_tokens, cached_prompt_tokens, cache_creation_tokens = _prompt_accounting(data)
            completion_tokens, reasoning_tokens, output_chars = _output_accounting(data)
            content = extract_llm_content(data)
            check_cancelled()
            outcome = "ok"
            return content
        except asyncio.CancelledError:
            outcome = (
                "timeout"
                if request_trace.corrective_timer_expired()
                and not (active_budget is not None and active_budget.is_cancelled)
                else "cancelled"
            )
            raise
        except LLMTranslationError as exc:
            check_cancelled(exc)
            raise
        except httpx.TimeoutException as exc:
            check_cancelled(exc)
            outcome = "timeout"
            raise LLMTranslationError(TRANSLATION_UNAVAILABLE_NOTICE, reason="timeout") from exc
        except httpx.ConnectError as exc:
            check_cancelled(exc)
            outcome = "connect"
            raise LLMTranslationError(TRANSLATION_UNAVAILABLE_NOTICE, reason="connect") from exc
        except httpx.RequestError as exc:
            check_cancelled(exc)
            outcome = "request"
            raise LLMTranslationError(
                TRANSLATION_UNAVAILABLE_NOTICE,
                reason="request",
                detail="upstream_error" if isinstance(exc, _UpstreamStreamError) else "unspecified",
            ) from None
        except (json.JSONDecodeError, KeyError, IndexError, TypeError, ValueError) as exc:
            check_cancelled(exc)
            outcome = "invalid_api_response"
            raise LLMTranslationError(TRANSLATION_UNAVAILABLE_NOTICE, reason="invalid_api_response") from exc
        finally:
            cancelled = outcome == "cancelled"
            cancel_reason = None
            if cancelled:
                request_trace.note_cancelled()
                raw_cancel = getattr(active_budget, "cancel_reason", None)
                if raw_cancel is not None:
                    cancel_reason = _safe_str(raw_cancel, CONTROLLED_CANCEL_REASONS, "custom")
            request_trace.note_llm_outcome(outcome)
            request_trace.end_llm_post()
            elapsed_ms = int((time.monotonic() - started) * 1000)
            LOGGER.info(
                "llm call purpose=%s outcome=%s status=%s elapsed_ms=%s "
                "requested_effort=%s effective_effort=%s provider_profile=%s "
                "timeout_s=%s cancelled=%s cancel_reason=%s attempt_kind=%s "
                "prompt_tokens=%s cached_prompt_tokens=%s cache_creation_tokens=%s "
                "%sdirection=%s completion_tokens=%s reasoning_tokens=%s output_chars=%s",
                purpose, outcome, status_code, elapsed_ms,
                requested_effort or "-", effective_effort or "-", provider_profile or "-",
                f"{recorded_timeout:.2f}" if recorded_timeout is not None else "-",
                "true" if cancelled else "false", cancel_reason or "-", attempt_kind or "-",
                "-" if prompt_tokens is None else prompt_tokens,
                "-" if cached_prompt_tokens is None else cached_prompt_tokens,
                "-" if cache_creation_tokens is None else cache_creation_tokens,
                "" if first_content_ms is None else f"first_content_ms={first_content_ms} ",
                direction,
                "-" if completion_tokens is None else completion_tokens,
                "-" if reasoning_tokens is None else reasoning_tokens,
                "-" if output_chars is None else output_chars,
            )

    max_retries = max(0, int(max_transient_retries))
    attempt_timeout_seconds = timeout_seconds
    for attempt_number in range(1, max_retries + 2):
        is_retry = attempt_number > 1
        try:
            content = await _send_attempt(attempt_timeout_seconds)
        except LLMTranslationError as exc:
            if is_retry:
                request_trace.note_transient_retry(succeeded=False)
            if (
                attempt_number > max_retries
                or (active_budget is not None and active_budget.is_cancelled)
                or request_trace.deadline_expired()
            ):
                raise
            delay = _transient_retry_delay(exc, retry_number=attempt_number)
            if delay is None:
                raise
            remaining = _remaining_budget_seconds(active_budget)
            if remaining is not None and (
                remaining < _MIN_RETRY_REMAINING_SECONDS
                or delay > remaining - _MIN_RETRY_REMAINING_SECONDS
            ):
                raise
            if delay > 0.0:
                try:
                    await _await_with_budget_cancel(asyncio.sleep(delay), active_budget)
                except asyncio.CancelledError:
                    request_trace.note_cancelled()
                    raise
            elif active_budget is not None and active_budget.is_cancelled:
                request_trace.note_cancelled()
                raise LLMTranslationError(TRANSLATION_UNAVAILABLE_NOTICE, reason="cancelled")
            if request_trace.deadline_expired():
                raise
            remaining = _remaining_budget_seconds(active_budget)
            if remaining is not None:
                if remaining < _MIN_RETRY_REMAINING_SECONDS:
                    raise
                tightened = max(0.05, remaining - 1.0)
                attempt_timeout_seconds = (
                    min(base_timeout, tightened) if base_timeout is not None else tightened
                )
            continue
        except BaseException:
            if is_retry:
                request_trace.note_transient_retry(succeeded=False)
            raise
        if is_retry:
            request_trace.note_transient_retry(succeeded=True)
        return content
    raise AssertionError("unreachable")
