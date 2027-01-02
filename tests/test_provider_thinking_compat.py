"""Provider HTTP failure classification and wire detail exposure through real Core calls."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import httpx
import pytest

from tests.test_api import bearer, build_client_app, issue_device
from wuwaterm import llm_transport as lt
from wuwaterm.application import TranslationJob, translate_request_async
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
        self.responder = None
        self.calls: list[tuple[str, str, dict]] = []


@pytest.fixture
def provider(monkeypatch):
    state = Provider()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            state.calls.append((self.command, self.path, body))
            content_type = "application/json"
            assert state.responder is not None
            res = state.responder(body, len(state.calls))
            if len(res) == 3:
                status, raw_body, content_type = res
                raw = raw_body if isinstance(raw_body, bytes) else raw_body.encode()
            else:
                status, response = res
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
    for key in (ZH_EN, EN_ZH, "WUWATERM_PROVIDER_PROFILE", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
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
    ("status", "error_body", "reason", "expected_detail"),
    [
        pytest.param(
            400, {"error": {"code": "unsupported_parameter", "param": "thinking", "message": UNTRUSTED}},
            "http", "invalid_parameters", id="unsupported-thinking-never-blind-retries",
        ),
        pytest.param(
            400, {"error": {"code": "unsupported_value", "param": "temperature", "message": "Only 1 is allowed"}},
            "http", "invalid_parameters", id="unsupported-temperature-never-blind-retries",
        ),
        pytest.param(
            422, {"detail": [{"type": "extra_forbidden", "loc": ["body", "thinking"], "msg": "Extra inputs are not permitted"}]},
            "http", "invalid_parameters", id="status-422-never-blind-retries",
        ),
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
    provider, empty_db, caplog, status, error_body, reason, expected_detail
):
    caplog.set_level(logging.INFO, logger="wuwaterm.llm_transport")
    provider.responder = lambda _b, _i: (status, error_body)

    with pytest.raises(lt.LLMTranslationError) as caught:
        translate(empty_db)
    assert caught.value.reason == reason
    assert caught.value.diagnostic.detail == expected_detail
    assert len(provider.calls) == 1
    for secret in (UNTRUSTED, "synthetic-secret", "private.example.invalid"):
        assert secret not in caplog.text


def test_plain_response_isolates_reasoning_content(provider, empty_db):
    provider.responder = lambda _b, _i: (
        200,
        {
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": "",
                        "reasoning_content": "private hidden chain of thought",
                    },
                    "finish_reason": "stop",
                }
            ]
        },
    )
    with pytest.raises(lt.LLMTranslationError) as caught:
        translate(empty_db)
    assert caught.value.reason == "invalid_response"
    assert caught.value.diagnostic.detail == "empty_output"

    provider.responder = lambda _b, _i: (
        200,
        {
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": ANSWER,
                        "reasoning_content": "private hidden chain of thought",
                    },
                    "finish_reason": "stop",
                }
            ]
        },
    )
    assert translate(empty_db) == ANSWER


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
    def respond(body: dict, _idx: int):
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
