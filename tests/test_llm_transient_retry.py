from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from unittest.mock import Mock

import httpx
import pytest

from tests.test_llm_transport import _ok, _post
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


def _record_sleeps(monkeypatch) -> list[float]:
    sleeps: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr(lt.asyncio, "sleep", fake_sleep)
    return sleeps


def _refusal(monkeypatch, response, **options):
    sleeps = _record_sleeps(monkeypatch)
    send = Mock(side_effect=response) if isinstance(response, Exception) else Mock(return_value=response)
    with pytest.raises(lt.LLMTranslationError) as error:
        _post(send, purpose="translation", **options)
    assert send.call_count == 1
    assert not sleeps
    return error.value.reason


def test_default_max_transient_retries_zero_does_not_resend(monkeypatch):
    assert _refusal(monkeypatch, httpx.Response(503, json={"error": "unavailable"})) == "upstream"


def test_overload_recovers_and_records_logs_and_trace(monkeypatch, caplog):
    sleeps = _record_sleeps(monkeypatch)
    monkeypatch.setattr(lt.random, "uniform", lambda low, high: (low + high) / 2.0)
    send = Mock(side_effect=[
        httpx.Response(503, json={"error": "overloaded"}),
        httpx.Response(503, json={"error": "overloaded"}),
        _ok("recovered"),
    ])
    metrics = request_trace.RuntimeMetrics()

    trace = request_trace.start()
    try:
        with caplog.at_level(logging.INFO, logger="wuwaterm.llm_transport"):
            assert _post(send, purpose="translation", max_transient_retries=2) == "recovered"
    finally:
        metrics.record_request(status_code=200, elapsed_ms=10.0, trace=trace)
        request_trace.reset()

    assert send.call_count == 3
    assert sleeps == [0.5, 1.0]
    log_lines = [
        r.getMessage()
        for r in caplog.records
        if r.name == "wuwaterm.llm_transport" and r.getMessage().startswith("llm call ")
    ]
    assert len(log_lines) == 3
    assert "purpose=translation outcome=http_error status=503" in log_lines[0]
    assert "purpose=translation outcome=http_error status=503" in log_lines[1]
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
    send = Mock(side_effect=responses)
    assert _post(send, purpose="translation", max_transient_retries=2) == "ok-after-429"
    assert send.call_count == 3
    assert len(sleeps) == 2
    assert sleeps[0] == 8.0
    assert 0.5 <= sleeps[1] <= 3.5


def test_parse_retry_after_seconds_handles_valid_invalid_negative_and_cap():
    parse = lt._parse_retry_after_seconds
    assert parse(httpx.Headers()) is None
    for raw in ("", "-3", "NaN", "inf", "1.5", "invalid-date"):
        assert parse(httpx.Headers({"Retry-After": raw})) is None
    for raw, expected in [("0", 0), ("4", 4), ("99", 8)]:
        assert parse(httpx.Headers({"retry-after": raw})) == expected
    for seconds, limit in [(-5, None), (30, 8)]:
        date = format_datetime(datetime.now(timezone.utc) + timedelta(seconds=seconds), usegmt=True)
        assert parse(httpx.Headers({"Retry-After": date})) == limit


@pytest.mark.parametrize(("seconds", "response", "reason"), [
    # The four-second delay would leave less than five seconds for a second POST.
    (8, httpx.Response(429, headers={"Retry-After": "4"}, json={"error": {"code": "rate_limit_exceeded"}}), "rate_limit"),
    (4.5, httpx.Response(503, json={"error": "busy"}), "upstream"),
])
def test_retry_after_exceeding_budget_or_low_remaining_abandons_immediately(monkeypatch, seconds, response, reason):
    with OperationExecutionBudget(max_total_calls=3, timeout_seconds=seconds).activate():
        assert _refusal(monkeypatch, response, max_transient_retries=2) == reason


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
    response = httpx.Response(429, headers={"Retry-After": "1"}, json=payload)
    assert _refusal(monkeypatch, response, max_transient_retries=2) == "budget"


@pytest.mark.parametrize("response", [
    *(httpx.Response(status, json={"error": "failed"}) for status in (400, 401, 403, 404, 422, 500, 502, 504)),
    httpx.RemoteProtocolError("lost response"),
    httpx.Response(400, json={"error": {"code": "context_length_exceeded"}}),
    httpx.Response(200, content=b"not-json"),
    _ok("   "),
    httpx.ReadTimeout("upstream slow"),
], ids=lambda response: str(response.status_code) if isinstance(response, httpx.Response) else type(response).__name__)
def test_non_retryable_errors_never_retry(monkeypatch, response):
    _refusal(monkeypatch, response, max_transient_retries=2)


def test_connect_error_and_connect_timeout_retry_with_tightened_timeout(monkeypatch):
    sleeps = _record_sleeps(monkeypatch)
    monkeypatch.setattr(lt.random, "uniform", lambda low, high: (low + high) / 2.0)

    send = Mock(side_effect=[httpx.ConnectError("refused"), httpx.ConnectTimeout("slow"), _ok("connected")])
    budget = OperationExecutionBudget(max_total_calls=2, timeout_seconds=20.0, clock=lambda: 100.0)
    with budget.activate():
        assert _post(send, purpose="translation", timeout_seconds=45.0, max_transient_retries=2) == "connected"
    assert sleeps == [0.5, 1.0]
    assert [call.args[0].extensions["timeout"]["read"] for call in send.call_args_list] == [45.0, 19.0, 19.0]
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

    for limit in (3, 0):
        monkeypatch.setenv("WUWATERM_API_LLM_MAX_TRANSIENT_RETRIES", str(limit))
        configured = ApiSettings.from_env()
        assert configured.llm_max_transient_retries == limit
        validate_serve_numeric_settings(configured)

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


def test_transient_retry_exhaustion_bounds_attempts_and_reports_last_error(monkeypatch):
    sleeps = _record_sleeps(monkeypatch)
    monkeypatch.setattr(lt.random, "uniform", lambda low, high: (low + high) / 2.0)
    send = Mock(
        side_effect=[
            httpx.Response(503, json={"error": "busy-1"}),
            httpx.Response(503, json={"error": "busy-2"}),
            httpx.Response(429, headers={"Retry-After": "1"}, json={"error": "still-limited"}),
        ]
    )
    trace = request_trace.start()
    try:
        with pytest.raises(lt.LLMTranslationError) as excinfo:
            _post(send, purpose="translation", max_transient_retries=2)
    finally:
        request_trace.reset()

    assert excinfo.value.reason == "rate_limit"
    assert send.call_count == 3
    assert sleeps == [0.5, 1.0]
    assert trace.transient_retry_attempts == 2
    assert trace.transient_retry_succeeded == 0
