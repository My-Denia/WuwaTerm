"""Provider compatibility through real Core calls and a synthetic HTTP server."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import httpx
import pytest

from tests._product_test_helpers import translation_source
from tests.test_api import bearer, build_client_app, issue_device
from wuwaterm import llm_transport as lt
from wuwaterm.application import (
    DocumentRequest,
    DocumentRuntime,
    Complete,
    CompletedSegment,
    TranslationJob,
    document_events,
    translate_request_async,
)
from wuwaterm.db import connect, initialize
from wuwaterm.sentence import SentenceTranslator
from wuwaterm_api.errors import MESSAGE_BY_CODE


SOURCE = "窗边的纸鹤正在旋转。"
ANSWER = "A paper crane turns by the window."
ZH_EN = "WUWATERM_TRANSLATION_THINKING_ZH_EN"
EN_ZH = "WUWATERM_TRANSLATION_THINKING_EN_ZH"
UNTRUSTED = "synthetic-source synthetic-secret https://private.example.invalid/path"


class Provider:
    def __init__(self):
        self.status = 400
        self.parameter: str | None = "thinking"
        self.error: object = {
            "error": {
                "code": "unsupported_parameter",
                "param": "thinking",
                "message": UNTRUSTED,
            }
        }
        self.responder = None
        self.calls: list[tuple[str, str, dict]] = []


@pytest.fixture(autouse=True)
def _clear_adaptations():
    lt.clear_endpoint_parameter_adaptations()
    yield
    lt.clear_endpoint_parameter_adaptations()


@pytest.fixture
def provider(monkeypatch):
    state = Provider()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            state.calls.append((self.command, self.path, body))
            content_type = "application/json"
            if state.responder is not None:
                res = state.responder(body, len(state.calls))
                if len(res) == 3:
                    status, raw_body, content_type = res
                    raw = raw_body if isinstance(raw_body, bytes) else raw_body.encode()
                else:
                    status, response = res
                    raw = json.dumps(response).encode()
            else:
                status = state.status
                if state.parameter is not None and state.parameter not in body:
                    status = 200
                response = (
                    state.error
                    if status != 200
                    else {"choices": [{"message": {"content": ANSWER}}]}
                )
                raw = json.dumps(response).encode()
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            try:
                self.wfile.write(raw)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.timeout = 5
    thread = Thread(target=lambda: server.serve_forever(poll_interval=0.01))
    monkeypatch.setenv("WUWATERM_OPENAI_BASE_URL", f"http://127.0.0.1:{server.server_port}/v1")
    monkeypatch.setenv("WUWATERM_OPENAI_API_KEY", "synthetic-placeholder")
    monkeypatch.setenv("WUWATERM_OPENAI_MODEL", "synthetic-model")
    for key in (ZH_EN, EN_ZH, "WUWATERM_PROVIDER_PROFILE", "WUWATERM_PROVIDER_CAPABILITIES_JSON", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    thread.start()
    try:
        yield state
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        assert not thread.is_alive()
        assert server.socket.fileno() == -1


@pytest.fixture
def empty_db(tmp_path):
    path = tmp_path / "synthetic.sqlite"
    with connect(path) as conn:
        initialize(conn)
    return path


def translate(db_path, entrypoint="raise", *, timeout_seconds: float = 2.0):
    translator = SentenceTranslator(db_path, llm_timeout_seconds=timeout_seconds)
    assert not translator.service.lookup_exact(SOURCE).exact
    job = TranslationJob(text=SOURCE, forced_to_chinese=False)

    async def go():
        try:
            if entrypoint == "application_async":
                return await translate_request_async(translator.service, translator, job)
            return await translator.translate_async(SOURCE, propagate_errors=entrypoint == "raise")
        finally:
            await translator.aclose()

    return asyncio.run(go())


@pytest.mark.parametrize(
    ("case_name", "reject_key", "status", "error_body"),
    [
        ("openai_temperature", "temperature", 400, {"error": {"code": "unsupported_value", "param": "temperature", "message": "Unsupported value: 'temperature' does not support 0 with this model. Only the default (1) value is supported."}}),
        ("claude_temperature", "temperature", 400, {"error": {"type": "invalid_request_error", "message": "temperature below 1 is not supported for this model"}}),
        ("kimi_temperature", "temperature", 400, {"error": {"type": "invalid_request_error", "message": "invalid temperature: only 1 is allowed for this model"}}),
        ("openai_thinking", "thinking", 400, {"error": {"code": "unsupported_parameter", "param": "thinking", "message": UNTRUSTED}}),
        ("gemini_thinking", "thinking", 400, [{"error": {"code": 400, "message": 'Invalid JSON payload received. Unknown name "thinking": Cannot find field.', "status": "INVALID_ARGUMENT"}}]),
        ("glm53_thinking", "thinking", 400, {"error": {"code": "1210", "message": "该模型始终思考，不支持关闭思考；请使用 low、high 或 max。"}}),
        ("dotted_thinking_type", "thinking", 400, {"error": {"code": "unsupported_parameter", "param": "thinking.type", "message": UNTRUSTED}}),
        ("status_422_thinking", "thinking", 422, {"detail": [{"type": "extra_forbidden", "loc": ["body", "thinking"], "msg": "Extra inputs are not permitted"}]}),
    ],
)
def test_rejected_optional_parameter_adapts_retries_and_remembers(
    provider, empty_db, caplog, case_name, reject_key, status, error_body
):
    caplog.set_level(logging.INFO, logger="wuwaterm.llm_transport")
    provider.status, provider.parameter, provider.error = status, reject_key, error_body

    assert translate(empty_db) == ANSWER
    assert len(provider.calls) == 2
    assert reject_key in provider.calls[0][2] and reject_key not in provider.calls[1][2]
    assert "WUWATERM_TRANSLATION_THINKING_ZH_EN=omit" not in caplog.text

    assert translate(empty_db) == ANSWER
    assert len(provider.calls) == 3 and reject_key not in provider.calls[2][2]
    for secret in (UNTRUSTED, "synthetic-secret", "private.example.invalid"):
        assert secret not in caplog.text


def test_adaptation_memory_is_keyed_by_parameter_and_value(provider):
    provider.responder = lambda body, _i: (
        (400, [{"error": {"code": 400, "message": "Invalid value for reasoning_effort: minimal is not supported", "status": "INVALID_ARGUMENT"}}])
        if body.get("reasoning_effort") == "minimal"
        else (200, {"choices": [{"message": {"content": ANSWER}}]})
    )

    async def go():
        async with httpx.AsyncClient(timeout=httpx.Timeout(2.0)) as client:
            for effort in ("high", "minimal", "high", "minimal"):
                await lt.post_chat_completion(
                    client, [{"role": "user", "content": SOURCE}],
                    purpose="translation", extra_body={"reasoning_effort": effort},
                )

    asyncio.run(go())
    assert [c[2].get("reasoning_effort") for c in provider.calls] == ["high", "minimal", None, "high", None]


def test_generic_400_does_not_drop_thinking_after_endpoint_succeeded(provider, empty_db):
    # Cold-start generic 400 drops thinking for that request only, never remembered.
    provider.responder = lambda _b, idx: (
        (400, {"error": {"message": "bad request"}}) if idx == 1 else (200, {"choices": [{"message": {"content": ANSWER}}]})
    )
    assert translate(empty_db) == ANSWER
    assert translate(empty_db) == ANSWER
    assert ["thinking" in c[2] for c in provider.calls] == [True, False, True]

    # Once thinking has succeeded, a later generic 400 fails without dropping it.
    provider.calls.clear()
    provider.responder = lambda _b, _i: (400, {"error": {"message": "bad request"}})
    with pytest.raises(lt.LLMTranslationError) as caught:
        translate(empty_db)
    assert (caught.value.reason, caught.value.diagnostic.detail) == ("http", "invalid_parameters")
    assert len(provider.calls) == 1 and provider.calls[0][2]["thinking"] == {"type": "disabled"}

    # A named rejection still overrides that success, and is remembered.
    provider.calls.clear()
    provider.responder = None
    assert translate(empty_db) == ANSWER
    assert translate(empty_db) == ANSWER
    assert ["thinking" in c[2] for c in provider.calls] == [True, False, False]

    # Concurrent cold-start race: one generic 400 does not poison sibling or later calls.
    lt.clear_endpoint_parameter_adaptations()
    sent: list[dict] = []

    async def race():
        async def handle(req: httpx.Request) -> httpx.Response:
            body = json.loads(req.content)
            sent.append(body)
            if body["messages"][0]["content"] == "bad" and "thinking" in body:
                return httpx.Response(400, json={"error": {"message": "bad request"}})
            if body["messages"][0]["content"] == "bad":
                await asyncio.sleep(0.05)
            return httpx.Response(200, json={"choices": [{"message": {"content": ANSWER}}]})

        cfg = lt.LlmRuntimeConfig(base_url="http://race.test/v1", api_key="k", model="deepseek-flash")
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            async def one(text: str) -> None:
                await lt.post_chat_completion(
                    client, [{"role": "user", "content": text}],
                    purpose="translation", llm_config=cfg, extra_body={"thinking": {"type": "disabled"}},
                )

            await asyncio.gather(*(one(x) for x in ("bad", "b", "c", "d")))
            for _ in range(3):
                await one("later")

    asyncio.run(race())
    assert "".join("D" if "thinking" in b else "-" for b in sent) == "D-DDDDDD"


def test_max_tokens_adaptation_and_long_document_cap_recovery(provider, empty_db):
    def openai_respond(body: dict, _idx: int):
        if "max_tokens" in body:
            return 400, {"error": {"code": "unsupported_parameter", "param": "max_tokens", "message": "Unsupported parameter: 'max_tokens' is not supported with this model. Use 'max_completion_tokens' instead."}}
        if "temperature" in body:
            return 400, {"error": {"code": "unsupported_value", "param": "temperature", "message": "Unsupported value: 'temperature' does not support 0 with this model."}}
        return 200, {"choices": [{"message": {"content": ANSWER}}]}

    provider.responder = openai_respond

    async def call_once():
        async with httpx.AsyncClient(timeout=httpx.Timeout(2.0)) as client:
            return await lt.post_chat_completion(
                client, [{"role": "user", "content": SOURCE}],
                purpose="translation", temperature=0, max_tokens=4096,
            )

    assert asyncio.run(call_once()) == ANSWER
    assert len(provider.calls) == 3
    assert provider.calls[1][2]["max_completion_tokens"] == 4096
    assert "temperature" not in provider.calls[2][2]
    assert asyncio.run(call_once()) == ANSWER and len(provider.calls) == 4

    # DashScope-style max_tokens range rejection + cap truncation split/resume on a 16k-char document
    lt.clear_endpoint_parameter_adaptations()
    provider.calls.clear()

    def dashscope_respond(body: dict, _idx: int):
        if "max_tokens" in body and body["max_tokens"] > 8192:
            # Relay proxies (e.g. New API / One API) commonly emit param="" instead of null.
            return 400, {"error": {"code": "invalid_parameter_error", "param": "", "message": "<400> InternalError.Algo.InvalidParameter: Range of max_tokens should be [1, 8192]"}}
        lines = [ln for ln in translation_source(body["messages"][-1]["content"]).split("\n") if ln.strip()]
        out = "\n".join(f"Line {i}: translated." for i in range(len(lines)))
        # Multi-segment batch exceeds provider output cap; single-segment fallback fits.
        finish_reason = "length" if len(lines) > 12 else "stop"
        return 200, {"choices": [{"message": {"content": out}, "finish_reason": finish_reason}]}

    provider.responder = dashscope_respond
    long_doc = "\n\n".join(f"第{i}段。" + "窗边的纸鹤正在旋转。" * 18 for i in range(85))
    assert len(long_doc) > 15_000

    async def run_doc():
        from contextlib import asynccontextmanager
        tr = SentenceTranslator(empty_db, llm_timeout_seconds=2.0)

        @asynccontextmanager
        async def acquire():
            yield DocumentRuntime(tr.service, tr)

        completed, end = 0, None
        try:
            async for ev in document_events(DocumentRequest(long_doc, to_chinese=False), acquire):
                if isinstance(ev, CompletedSegment):
                    completed += 1
                elif isinstance(ev, Complete):
                    end = ev
        finally:
            await tr.aclose()
        return completed, end

    completed, end = asyncio.run(run_doc())
    assert end is not None and end.error is None and end.reason is None and completed >= 9
    assert "max_tokens" in provider.calls[0][2]
    assert all("max_tokens" not in c[2] for c in provider.calls[1:])


@pytest.mark.parametrize(
    ("status", "error_body", "reason", "expected_detail"),
    [
        pytest.param(
            400, {"error": {"param": "messages[0].content", "code": "invalid_type"}},
            "http", "invalid_parameters", id="named-content",
        ),
        pytest.param(
            422, {"detail": [{"loc": ["body", "messages", 0, "content"], "type": "string_type"}]},
            "http", "invalid_parameters", id="body-content",
        ),
        (401, {"error": {"message": UNTRUSTED}}, "http", "auth_failed"),
        (402, {"error": {"message": "Insufficient Balance"}}, "http", "insufficient_balance"),
        (403, {"error": {"message": UNTRUSTED}}, "http", "auth_failed"),
        (403, {"error": {"code": "insufficient_quota", "message": "You exceeded your current quota"}}, "budget", "unspecified"),
        (403, {"error": {"code": "AllocationQuota.FreeTierOnly", "message": "Free tier quota exhausted"}}, "budget", "unspecified"),
        (401, {"error": {"code": "billing_not_active", "message": "Account billing inactive"}}, "budget", "unspecified"),
        (404, {"error": {"message": UNTRUSTED}}, "http", "model_not_found"),
        (429, {"error": {"message": "rate limit"}}, "rate_limit", "unspecified"),
        (500, {"error": {"message": "server error"}}, "upstream", "unspecified"),
        (503, {"error": {"message": "overloaded"}}, "upstream", "unspecified"),
    ],
)
def test_ordinary_http_failures_never_retry_and_classify_detail(
    provider, empty_db, status, error_body, reason, expected_detail
):
    provider.responder = lambda _b, _i: (status, error_body)

    with pytest.raises(lt.LLMTranslationError) as caught:
        translate(empty_db)
    assert caught.value.reason == reason
    assert caught.value.diagnostic.detail == expected_detail
    assert len(provider.calls) == 1


@pytest.mark.parametrize(
    "error",
    [
        {"code": "context_length_exceeded", "message": "This model's maximum context length is 8192 tokens (requested max_tokens)."},
        {"code": "unsupported_parameter", "param": None},
        {"code": "unsupported_parameter", "param": ["thinking"]},
        {"code": "unsupported_parameter", "param": {"name": "thinking"}},
        {"code": "unsupported_parameter"},
        {"type": "unsupported_parameter", "param": "thinking"},
        {"code": "invalid_request_error", "param": "thinking"},
        {"code": "invalid_request_error", "param": "thinking", "message": UNTRUSTED},
        {"message": "unsupported thinking and temperature"},
        "unsupported thinking and temperature",
    ],
)
def test_lookalikes_do_not_trigger_parameter_retry(provider, empty_db, error):
    # Once thinking has succeeded on this endpoint, lookalike 400s must not retry.
    provider.responder = lambda _b, _i: (200, {"choices": [{"message": {"content": ANSWER}}]})
    assert translate(empty_db) == ANSWER
    provider.calls.clear()
    provider.responder = lambda _b, _i: (400, {"error": error})

    with pytest.raises(lt.LLMTranslationError) as caught:
        translate(empty_db)
    assert caught.value.reason == "http"
    assert caught.value.diagnostic.detail == "invalid_parameters"
    assert len(provider.calls) == 1


@pytest.mark.parametrize(
    ("mode", "expected_detail"),
    [
        ("auth_401", "auth_failed"),
        ("gemini_key_400", "auth_failed"),
        ("balance_402", "insufficient_balance"),
        ("not_found_404", "model_not_found"),
        ("bad_request_400", "invalid_parameters"),
        ("timeout", "timeout"),
        ("truncated", "truncated_output"),
        ("html_200", "invalid_response"),
        ("no_choices_200", "invalid_response"),
        ("upstream_500", "upstream_error"),
    ],
)
def test_api_translation_and_document_stream_expose_safe_failure_detail(
    provider, empty_db, tmp_path, caplog, mode, expected_detail
):
    # Prime thinking as succeeded only for bad_request_400 so it tests unrecovered 400.
    primed = mode != "bad_request_400"

    def respond(body: dict, _idx: int):
        nonlocal primed
        if not primed:
            primed = True
            return 200, {"choices": [{"message": {"content": ANSWER}}]}
        if mode == "auth_401":
            return 401, {"error": {"message": UNTRUSTED}}
        if mode == "gemini_key_400":
            return 400, [{"error": {"code": 400, "message": "Please pass a valid API key", "status": "INVALID_ARGUMENT"}}]
        if mode == "balance_402":
            return 402, {"error": {"message": "Insufficient Balance"}}
        if mode == "not_found_404":
            return 404, {"error": {"message": UNTRUSTED}}
        if mode == "bad_request_400":
            return 400, {"error": {"code": "invalid_request_error", "message": UNTRUSTED}}
        if mode == "timeout":
            time.sleep(0.35)
            return 200, {"choices": [{"message": {"content": ANSWER}}]}
        if mode == "html_200":
            return 200, "<html><body>not json</body></html>", "text/html"
        if mode == "no_choices_200":
            return 200, {"id": "cmpl-1"}
        if mode == "upstream_500":
            return 500, {"error": {"message": "overloaded"}}
        return 200, {
            "choices": [
                {
                    "message": {"role": "assistant", "content": "A paper crane"},
                    "finish_reason": "length",
                }
            ]
        }

    provider.responder = respond
    app, store = build_client_app(
        tmp_path,
        empty_db,
        llm_timeout_seconds=0.15 if mode == "timeout" else 2.0,
        llm_max_transient_retries=0,
    )
    _, token = issue_device(store, "synthetic-provider-fixture")

    async def go():
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://api.test"
            ) as client:
                if mode == "bad_request_400":
                    prime = await client.post(
                        "/v1/translations",
                        json={"text": "今天天气不错。", "to": "en"},
                        headers=bearer(token),
                    )
                    assert prime.status_code == 200
                    provider.calls.clear()
                plain = await client.post(
                    "/v1/translations",
                    json={"text": SOURCE, "to": "en"},
                    headers=bearer(token),
                )
                doc = await client.post(
                    "/v1/documents/translations",
                    json={"source": SOURCE, "to": "en"},
                    headers=bearer(token),
                )
                return plain, doc

    plain, doc = asyncio.run(go())
    body = plain.json()
    assert plain.status_code == 503
    assert set(body) == {"error", "request_id"}
    assert body["error"] == {
        "code": "llm_unavailable",
        "message": MESSAGE_BY_CODE["llm_unavailable"],
        "detail": expected_detail,
    }

    assert doc.status_code == 200
    error_frames = [
        json.loads(line[len("data: ") :])
        for block in doc.text.split("\n\n")
        if "event: error\n" in block
        for line in block.splitlines()
        if line.startswith("data: ")
    ]
    assert len(error_frames) == 1
    assert error_frames[0]["code"] == "llm_unavailable"
    assert error_frames[0]["detail"] == expected_detail

    assert len(provider.calls) == 2
    leaked_text = caplog.text + plain.text + doc.text
    for secret in (UNTRUSTED, "synthetic-secret", "private.example.invalid", "synthetic-placeholder"):
        assert secret not in leaked_text
