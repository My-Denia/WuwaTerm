from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime

import httpx
import pytest

import wuwaterm.llm_transport as lt
from wuwaterm import request_trace
from wuwaterm.sentence import SentenceTranslator
from wuwaterm.translation_plan import OperationExecutionBudget
from wuwaterm_api.app import create_app
from wuwaterm_api.auth import DeviceStore
from wuwaterm_api.settings import (
    ApiConfigError,
    ApiSettings,
    validate_serve_numeric_settings,
)


@pytest.fixture(autouse=True)
def llm_env(monkeypatch):
    monkeypatch.setenv("WUWATERM_OPENAI_BASE_URL", "https://llm.example.test/v1")
    monkeypatch.setenv("WUWATERM_OPENAI_API_KEY", "sk-transient-test-key")
    monkeypatch.setenv("WUWATERM_OPENAI_MODEL", "m-test")
    monkeypatch.delenv("WUWATERM_SEMANTIC_REVIEW_MODEL", raising=False)
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)


def _ok(content: str = "translated") -> httpx.Response:
    return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})


def _record_sleeps(monkeypatch) -> list[float]:
    sleeps: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr(lt.asyncio, "sleep", fake_sleep)
    return sleeps


def test_default_max_transient_retries_zero_does_not_resend(monkeypatch):
    sleeps = _record_sleeps(monkeypatch)
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(503, json={"error": {"message": "unavailable"}})

    async def go() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            await lt.post_chat_completion(
                client,
                [{"role": "user", "content": "hi"}],
                purpose="translation",
            )

    with pytest.raises(lt.LLMTranslationError) as excinfo:
        asyncio.run(go())

    assert excinfo.value.reason == "upstream"
    assert attempts == 1
    assert sleeps == []


@pytest.mark.parametrize("status_code", [502, 503, 504])
def test_retryable_5xx_succeeds_and_records_logs_and_trace(
    monkeypatch, caplog, status_code: int
):
    sleeps = _record_sleeps(monkeypatch)
    monkeypatch.setattr(lt.random, "uniform", lambda low, high: (low + high) / 2.0)

    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts <= 2:
            return httpx.Response(status_code, json={"error": "bad gateway"})
        return _ok("recovered")

    metrics = request_trace.RuntimeMetrics()

    async def go() -> tuple[str, request_trace.RequestTrace]:
        trace = request_trace.start()
        try:
            async with httpx.AsyncClient(
                transport=httpx.MockTransport(handler)
            ) as client:
                out = await lt.post_chat_completion(
                    client,
                    [{"role": "user", "content": "hi"}],
                    purpose="translation",
                    max_transient_retries=2,
                )
            return out, trace
        finally:
            metrics.record_request(status_code=200, elapsed_ms=10.0, trace=trace)
            request_trace.reset()

    with caplog.at_level(logging.INFO, logger="wuwaterm.llm_transport"):
        result, trace = asyncio.run(go())

    assert result == "recovered"
    assert attempts == 3
    assert sleeps == [0.5, 1.0]
    log_lines = [
        r.getMessage()
        for r in caplog.records
        if r.name == "wuwaterm.llm_transport" and r.getMessage().startswith("llm call ")
    ]
    assert len(log_lines) == 3
    assert f"purpose=translation outcome=http_error status={status_code}" in log_lines[0]
    assert f"purpose=translation outcome=http_error status={status_code}" in log_lines[1]
    assert "purpose=translation outcome=ok status=200" in log_lines[2]
    assert trace.llm_calls == 3
    assert trace.transient_retry_attempts == 2
    assert trace.transient_retry_succeeded == 1
    assert trace.llm_outcomes == {"http_error": 2, "ok": 1}

    snap = metrics.snapshot()
    assert snap["strategy"]["transient_retry"] == {
        "attempts": 2,
        "succeeded": 1,
        "rescue_rate": 0.5,
    }


def test_transient_429_rate_limit_retries_with_integer_and_http_date_retry_after(
    monkeypatch,
):
    sleeps = _record_sleeps(monkeypatch)
    future_date = format_datetime(
        datetime.now(timezone.utc) + timedelta(seconds=3), usegmt=True
    )
    responses = [
        httpx.Response(
            429,
            headers={"Retry-After": "12"},  # capped at 8.0s
            json={"error": {"code": "rate_limit_exceeded", "message": "slow down"}},
        ),
        httpx.Response(
            429,
            headers={"Retry-After": future_date},
            json={"error": {"message": "rate-limit"}},
        ),
        _ok("ok-after-429"),
    ]
    attempts = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        resp = responses[attempts]
        attempts += 1
        return resp

    async def go() -> str:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await lt.post_chat_completion(
                client,
                [{"role": "user", "content": "hi"}],
                purpose="translation",
                max_transient_retries=2,
            )

    assert asyncio.run(go()) == "ok-after-429"
    assert attempts == 3
    assert len(sleeps) == 2
    assert sleeps[0] == 8.0
    assert 0.5 <= sleeps[1] <= 3.5


def test_parse_retry_after_seconds_handles_valid_invalid_negative_and_cap():
    assert lt._parse_retry_after_seconds(httpx.Headers({})) is None
    assert lt._parse_retry_after_seconds(httpx.Headers({"Retry-After": ""})) is None
    assert lt._parse_retry_after_seconds(httpx.Headers({"Retry-After": "0"})) == 0.0
    assert lt._parse_retry_after_seconds(httpx.Headers({"retry-after": "4"})) == 4.0
    assert lt._parse_retry_after_seconds(httpx.Headers({"Retry-After": "99"})) == 8.0
    assert lt._parse_retry_after_seconds(httpx.Headers({"Retry-After": "-3"})) is None
    assert lt._parse_retry_after_seconds(httpx.Headers({"Retry-After": "NaN"})) is None
    assert lt._parse_retry_after_seconds(httpx.Headers({"Retry-After": "inf"})) is None
    assert lt._parse_retry_after_seconds(httpx.Headers({"Retry-After": "1.5"})) is None
    assert (
        lt._parse_retry_after_seconds(httpx.Headers({"Retry-After": "invalid-date"}))
        is None
    )

    past_date = format_datetime(
        datetime.now(timezone.utc) - timedelta(seconds=5), usegmt=True
    )
    assert (
        lt._parse_retry_after_seconds(httpx.Headers({"Retry-After": past_date})) is None
    )

    far_future_date = format_datetime(
        datetime.now(timezone.utc) + timedelta(seconds=30), usegmt=True
    )
    assert (
        lt._parse_retry_after_seconds(httpx.Headers({"Retry-After": far_future_date}))
        == 8.0
    )


def test_retry_after_exceeding_budget_or_low_remaining_abandons_immediately(
    monkeypatch,
):
    sleeps = _record_sleeps(monkeypatch)
    attempts = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(
            429,
            headers={"Retry-After": "4"},
            json={"error": {"code": "rate_limit_exceeded"}},
        )

    # Budget is 8.0s remaining; delay 4.0 > 8.0 - 5.0 (3.0) -> must abandon immediately.
    budget = OperationExecutionBudget(max_total_calls=3, timeout_seconds=8.0)

    async def go() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            with budget.activate():
                await lt.post_chat_completion(
                    client,
                    [{"role": "user", "content": "hi"}],
                    purpose="translation",
                    max_transient_retries=2,
                )

    with pytest.raises(lt.LLMTranslationError) as excinfo:
        asyncio.run(go())

    assert excinfo.value.reason == "rate_limit"
    assert attempts == 1
    assert sleeps == []

    # Remaining budget < 5.0s -> must also abandon immediately without sleeping.
    attempts = 0
    low_budget = OperationExecutionBudget(max_total_calls=3, timeout_seconds=4.5)

    def handler_503(_request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(503, json={"error": "busy"})

    async def go_low() -> None:
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler_503)
        ) as client:
            with low_budget.activate():
                await lt.post_chat_completion(
                    client,
                    [{"role": "user", "content": "hi"}],
                    purpose="translation",
                    max_transient_retries=2,
                )

    with pytest.raises(lt.LLMTranslationError) as excinfo2:
        asyncio.run(go_low())

    assert excinfo2.value.reason == "upstream"
    assert attempts == 1
    assert sleeps == []


def test_cancel_signal_interrupts_backoff_sleep_without_second_post():
    attempts = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(429, headers={"Retry-After": "5"})

    budget = OperationExecutionBudget(max_total_calls=3, timeout_seconds=30.0)

    async def go() -> None:
        async def cancel_soon() -> None:
            await asyncio.sleep(0.02)
            budget.cancel("user_cancelled")

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            canceller = asyncio.create_task(cancel_soon())
            try:
                with budget.activate():
                    await lt.post_chat_completion(
                        client,
                        [{"role": "user", "content": "hi"}],
                        purpose="translation",
                        max_transient_retries=2,
                    )
            finally:
                await canceller

    with pytest.raises(lt.LLMTranslationError) as excinfo:
        asyncio.run(go())

    assert excinfo.value.reason == "cancelled"
    assert attempts == 1


@pytest.mark.parametrize(
    "payload",
    [
        {"error": {"code": "insufficient_quota", "message": "quota exceeded"}},
        {"error": {"message": "max_budget reached"}},
        {"error": {"type": "billing_error", "message": "billing disabled"}},
        {"detail": "ExceededTokenBudget: Max Budget reached"},
    ],
)
def test_quota_exhaustion_429_never_retries_and_reports_budget(monkeypatch, payload):
    sleeps = _record_sleeps(monkeypatch)
    attempts = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(429, headers={"Retry-After": "1"}, json=payload)

    async def go() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            await lt.post_chat_completion(
                client,
                [{"role": "user", "content": "hi"}],
                purpose="translation",
                max_transient_retries=2,
            )

    with pytest.raises(lt.LLMTranslationError) as excinfo:
        asyncio.run(go())

    assert excinfo.value.reason == "budget"
    assert attempts == 1
    assert sleeps == []


def test_rate_limit_429_vs_quota_429_classification():
    rate_limit_resp = httpx.Response(
        429, json={"error": {"code": "rate_limit_exceeded", "message": "rate limit"}}
    )
    assert lt.has_structured_quota_exhaustion_signal(rate_limit_resp) is False
    assert lt.llm_error_from_response(rate_limit_resp).reason == "rate_limit"

    quota_resp = httpx.Response(
        429, json={"error": {"code": "insufficient_quota", "message": "no quota"}}
    )
    assert lt.has_structured_quota_exhaustion_signal(quota_resp) is True
    assert lt.llm_error_from_response(quota_resp).reason == "budget"


@pytest.mark.parametrize(
    "case",
    [
        "status_400",
        "status_401",
        "status_403",
        "status_404",
        "status_422",
        "status_500",
        "context_length",
        "invalid_api_response",
        "invalid_response",
        "read_timeout",
    ],
)
def test_non_retryable_errors_never_retry(monkeypatch, case: str):
    sleeps = _record_sleeps(monkeypatch)
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if case == "status_400":
            return httpx.Response(400, json={"error": "bad request"})
        if case == "status_401":
            return httpx.Response(401, json={"error": "unauthorized"})
        if case == "status_403":
            return httpx.Response(403, json={"error": "forbidden"})
        if case == "status_404":
            return httpx.Response(404, json={"error": "not found"})
        if case == "status_422":
            return httpx.Response(422, json={"error": "unprocessable"})
        if case == "status_500":
            return httpx.Response(500, json={"error": "internal server error"})
        if case == "context_length":
            return httpx.Response(
                400, json={"error": {"code": "context_length_exceeded"}}
            )
        if case == "invalid_api_response":
            return httpx.Response(200, content=b"not-json")
        if case == "invalid_response":
            return _ok("   ")
        raise httpx.ReadTimeout("upstream slow", request=request)

    async def go() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            await lt.post_chat_completion(
                client,
                [{"role": "user", "content": "hi"}],
                purpose="translation",
                max_transient_retries=2,
            )

    with pytest.raises(lt.LLMTranslationError):
        asyncio.run(go())

    assert attempts == 1
    assert sleeps == []


def test_remote_protocol_error_immediate_reconnect_once_then_backoff(monkeypatch):
    sleeps = _record_sleeps(monkeypatch)
    monkeypatch.setattr(lt.random, "uniform", lambda low, high: (low + high) / 2.0)
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts <= 2:
            raise httpx.RemoteProtocolError("server disconnected", request=request)
        return _ok("reconnected")

    async def go() -> str:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await lt.post_chat_completion(
                client,
                [{"role": "user", "content": "hi"}],
                purpose="translation",
                max_transient_retries=2,
            )

    assert asyncio.run(go()) == "reconnected"
    assert attempts == 3
    # First RemoteProtocolError -> 0ms (no asyncio.sleep call); second -> backoff sleep.
    assert sleeps == [1.0]


def test_connect_error_and_connect_timeout_retry_with_tightened_timeout(monkeypatch):
    sleeps = _record_sleeps(monkeypatch)
    monkeypatch.setattr(lt.random, "uniform", lambda low, high: (low + high) / 2.0)

    seen_timeouts: list[float | None] = []
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        timeout_ext = request.extensions.get("timeout")
        seen_timeouts.append(
            timeout_ext.get("read") if isinstance(timeout_ext, dict) else None
        )
        if attempts == 1:
            raise httpx.ConnectError("refused", request=request)
        if attempts == 2:
            raise httpx.ConnectTimeout("connect timed out", request=request)
        return _ok("connected")

    now = [100.0]
    budget = OperationExecutionBudget(
        max_total_calls=2, timeout_seconds=20.0, clock=lambda: now[0]
    )

    async def go() -> str:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            with budget.activate():
                return await lt.post_chat_completion(
                    client,
                    [{"role": "user", "content": "hi"}],
                    purpose="translation",
                    timeout_seconds=45.0,
                    max_transient_retries=2,
                )

    assert asyncio.run(go()) == "connected"
    assert attempts == 3
    assert sleeps == [0.5, 1.0]
    assert seen_timeouts[0] == 45.0
    assert seen_timeouts[1] == pytest.approx(19.0)
    assert seen_timeouts[2] == pytest.approx(19.0)
    assert budget.calls_used == 1


def test_sentence_translator_keepalive_limits_and_retry_wiring(sample_db):
    translator = SentenceTranslator(
        sample_db,
        llm_max_concurrency=3,
        llm_max_transient_retries=2,
    )

    async def inspect_pool() -> tuple[int | None, int | None, float | None]:
        try:
            client = await translator._current_llm_client()
            pool = client._transport._pool  # type: ignore[attr-defined]
            return (
                pool._max_connections,
                pool._max_keepalive_connections,
                pool._keepalive_expiry,
            )
        finally:
            await translator.aclose()

    max_conn, max_ka, ka_expiry = asyncio.run(inspect_pool())
    assert max_conn == 8
    assert max_ka == 6
    assert ka_expiry == 60.0

    # Verify SentenceTranslator forwards llm_max_transient_retries through complete_chat_async.
    attempts = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(503)
        return _ok("ok")

    retry_translator = SentenceTranslator(
        sample_db,
        llm_max_concurrency=2,
        llm_max_transient_retries=1,
        llm_transport=httpx.MockTransport(handler),
    )

    async def run_chat() -> str:
        try:
            return await retry_translator.complete_chat_async(
                [{"role": "user", "content": "hi"}], purpose="review"
            )
        finally:
            await retry_translator.aclose()

    assert asyncio.run(run_chat()) == "ok"
    assert attempts == 2


def test_api_settings_and_create_app_wire_transient_retries(
    monkeypatch, tmp_path, sample_db
):
    monkeypatch.delenv("WUWATERM_API_LLM_MAX_TRANSIENT_RETRIES", raising=False)
    defaults = ApiSettings.from_env()
    assert defaults.llm_max_transient_retries == 2
    validate_serve_numeric_settings(defaults)

    monkeypatch.setenv("WUWATERM_API_LLM_MAX_TRANSIENT_RETRIES", "3")
    maxed = ApiSettings.from_env()
    assert maxed.llm_max_transient_retries == 3
    validate_serve_numeric_settings(maxed)

    monkeypatch.setenv("WUWATERM_API_LLM_MAX_TRANSIENT_RETRIES", "0")
    disabled = ApiSettings.from_env()
    assert disabled.llm_max_transient_retries == 0
    validate_serve_numeric_settings(disabled)

    for bad_raw in ("-1", "4", "SENSITIVE_BAD_RETRY"):
        monkeypatch.setenv("WUWATERM_API_LLM_MAX_TRANSIENT_RETRIES", bad_raw)
        invalid = ApiSettings.from_env()
        assert invalid.llm_max_transient_retries == 2
        with pytest.raises(ApiConfigError) as excinfo:
            validate_serve_numeric_settings(invalid)
        assert bad_raw not in str(excinfo.value)

    settings = ApiSettings(
        db_path=sample_db,
        device_db_path=tmp_path / "devices.db",
        llm_max_transient_retries=3,
    )
    store = DeviceStore(settings.device_db_path)
    store.initialize()
    app = create_app(settings, device_store=store)
    assert app.state.translator.llm_max_transient_retries == 3
