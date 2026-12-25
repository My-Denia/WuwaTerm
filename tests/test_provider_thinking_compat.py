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

from tests.test_api import bearer, build_client_app, issue_device
from wuwaterm import llm_transport as lt
from wuwaterm.application import (
    LlmRuntimeConfig,
    TranslationJob,
    build_translator,
    translate_request_async,
)
from wuwaterm.db import connect, initialize
from wuwaterm.provider_capabilities import (
    DEFAULT_PROVIDER_PROFILE,
    OPENAI_REASONING_PROVIDER_PROFILE,
    default_provider_profile_for_endpoint,
)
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
            if state.responder is not None:
                status, response = state.responder(body, len(state.calls))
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
            self.send_header("Content-Type", "application/json")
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


def test_default_provider_profile_omits_deepseek_thinking_for_non_deepseek_endpoints(
    empty_db, monkeypatch
):
    assert default_provider_profile_for_endpoint("https://api.deepseek.com/v1", "deepseek-chat") == DEFAULT_PROVIDER_PROFILE
    assert default_provider_profile_for_endpoint("http://127.0.0.1:4000/v1", "deepseek-chat") == DEFAULT_PROVIDER_PROFILE
    assert default_provider_profile_for_endpoint("https://api.openai.com/v1", "gpt-5") == OPENAI_REASONING_PROVIDER_PROFILE
    assert default_provider_profile_for_endpoint("https://api.anthropic.com/v1", "claude-sonnet-4-7") == OPENAI_REASONING_PROVIDER_PROFILE
    assert default_provider_profile_for_endpoint("https://generativelanguage.googleapis.com/v1beta/openai", "gemini-2.5-pro") == OPENAI_REASONING_PROVIDER_PROFILE

    monkeypatch.delenv("WUWATERM_PROVIDER_PROFILE", raising=False)
    monkeypatch.delenv("WUWATERM_PROVIDER_CAPABILITIES_JSON", raising=False)
    seen_non_deepseek: list[dict] = []
    seen_deepseek: list[dict] = []

    def capture(bucket):
        def handler(request: httpx.Request) -> httpx.Response:
            bucket.append(json.loads(request.content))
            return httpx.Response(200, json={"choices": [{"message": {"content": ANSWER}}]})
        return httpx.MockTransport(handler)

    tr_other = build_translator(
        empty_db,
        llm_config=LlmRuntimeConfig(
            base_url="https://api.openai.com/v1",
            api_key="synthetic-key",
            model="gpt-5",
        ),
    )
    tr_other._llm_transport = capture(seen_non_deepseek)
    tr_ds = build_translator(
        empty_db,
        llm_config=LlmRuntimeConfig(
            base_url="https://api.deepseek.com/v1",
            api_key="synthetic-key",
            model="deepseek-chat",
        ),
    )
    tr_ds._llm_transport = capture(seen_deepseek)

    async def go():
        try:
            await tr_other.translate_async(SOURCE, propagate_errors=True)
            await tr_ds.translate_async(SOURCE, propagate_errors=True)
        finally:
            await tr_other.aclose()
            await tr_ds.aclose()

    asyncio.run(go())
    assert "thinking" not in seen_non_deepseek[0]
    assert "reasoning_effort" not in seen_non_deepseek[0]
    assert seen_deepseek[0]["thinking"] == {"type": "disabled"}
    assert seen_deepseek[0]["temperature"] == 0


@pytest.mark.parametrize(
    ("case_name", "reject_key", "error_body"),
    [
        (
            "openai_temperature",
            "temperature",
            {
                "error": {
                    "code": "unsupported_value",
                    "param": "temperature",
                    "message": "Unsupported value: 'temperature' does not support 0 with this model. Only the default (1) value is supported.",
                }
            },
        ),
        (
            "claude_temperature",
            "temperature",
            {
                "error": {
                    "type": "invalid_request_error",
                    "message": "temperature below 1 is not supported for this model",
                }
            },
        ),
        (
            "kimi_temperature",
            "temperature",
            {
                "error": {
                    "type": "invalid_request_error",
                    "message": "invalid temperature: only 1 is allowed for this model",
                }
            },
        ),
        (
            "thinking_rejected",
            "thinking",
            {
                "error": {
                    "code": "unsupported_parameter",
                    "param": "thinking",
                    "message": UNTRUSTED,
                }
            },
        ),
    ],
)
def test_rejected_optional_parameter_adapts_retries_and_remembers(
    provider, empty_db, caplog, case_name, reject_key, error_body
):
    caplog.set_level(logging.INFO, logger="wuwaterm.llm_transport")
    provider.parameter = reject_key
    provider.error = error_body

    # First call rejects the parameter, adapts it, retries once, and succeeds.
    assert translate(empty_db) == ANSWER
    assert len(provider.calls) == 2
    assert reject_key in provider.calls[0][2]
    assert reject_key not in provider.calls[1][2]

    # Second call reuses the in-process endpoint memory on its very first POST.
    assert translate(empty_db) == ANSWER
    assert len(provider.calls) == 3
    assert reject_key not in provider.calls[2][2]

    for secret in (UNTRUSTED, "synthetic-secret", "private.example.invalid"):
        assert secret not in caplog.text


def test_max_tokens_swaps_to_max_completion_tokens_and_remembers_with_temperature(
    provider,
):
    def respond(body: dict, _idx: int):
        if "max_tokens" in body:
            return 400, {
                "error": {
                    "code": "unsupported_parameter",
                    "param": "max_tokens",
                    "message": "Unsupported parameter: 'max_tokens' is not supported with this model. Use 'max_completion_tokens' instead.",
                }
            }
        if "temperature" in body:
            return 400, {
                "error": {
                    "code": "unsupported_value",
                    "param": "temperature",
                    "message": "Unsupported value: 'temperature' does not support 0 with this model.",
                }
            }
        return 200, {"choices": [{"message": {"content": ANSWER}}]}

    provider.responder = respond

    async def call_once():
        async with httpx.AsyncClient(timeout=httpx.Timeout(2.0)) as client:
            return await lt.post_chat_completion(
                client,
                [{"role": "user", "content": SOURCE}],
                purpose="translation",
                temperature=0,
                max_tokens=4096,
            )

    assert asyncio.run(call_once()) == ANSWER
    assert len(provider.calls) == 3
    assert provider.calls[0][2]["max_tokens"] == 4096
    assert provider.calls[1][2]["max_completion_tokens"] == 4096
    assert "max_tokens" not in provider.calls[1][2]
    assert "temperature" not in provider.calls[2][2]
    assert provider.calls[2][2]["max_completion_tokens"] == 4096

    # Subsequent call sends the adapted payload directly in one POST.
    assert asyncio.run(call_once()) == ANSWER
    assert len(provider.calls) == 4
    assert "max_tokens" not in provider.calls[3][2]
    assert "temperature" not in provider.calls[3][2]
    assert provider.calls[3][2]["max_completion_tokens"] == 4096


@pytest.mark.parametrize(
    ("status", "reason", "expected_detail"),
    [
        (400, "http", "invalid_parameters"),
        (401, "http", "auth_failed"),
        (403, "http", "auth_failed"),
        (404, "http", "model_not_found"),
        (429, "rate_limit", "unspecified"),
        (500, "upstream", "unspecified"),
        (503, "upstream", "unspecified"),
    ],
)
def test_ordinary_http_failures_never_retry_and_classify_detail(
    provider, empty_db, status, reason, expected_detail
):
    provider.parameter = None
    provider.status = status
    provider.error = {
        "error": {
            "code": "invalid_request_error",
            "param": "thinking",
            "message": UNTRUSTED,
        }
    }
    with pytest.raises(lt.LLMTranslationError) as caught:
        translate(empty_db)
    assert caught.value.reason == reason
    assert caught.value.diagnostic.detail == expected_detail
    assert len(provider.calls) == 1


@pytest.mark.parametrize(
    "error",
    [
        {"code": "context_length_exceeded", "message": "This model's maximum context length is 8192 tokens (requested max_tokens)."},
        {"code": "unsupported_parameter", "param": "thinking.type"},
        {"code": "unsupported_parameter", "param": None},
        {"code": "unsupported_parameter", "param": ["thinking"]},
        {"code": "unsupported_parameter", "param": {"name": "thinking"}},
        {"code": "unsupported_parameter"},
        {"type": "unsupported_parameter", "param": "thinking"},
        {"code": "invalid_request_error", "param": "thinking"},
        {"message": "unsupported thinking and temperature"},
        "unsupported thinking and temperature",
    ],
)
def test_lookalikes_do_not_trigger_parameter_retry(provider, empty_db, error):
    provider.parameter = None
    provider.error = {"error": error}
    with pytest.raises(lt.LLMTranslationError) as caught:
        translate(empty_db)
    assert caught.value.reason == "http"
    assert caught.value.diagnostic.detail == "invalid_parameters"
    assert len(provider.calls) == 1


@pytest.mark.parametrize(
    ("mode", "expected_detail"),
    [
        ("auth_401", "auth_failed"),
        ("not_found_404", "model_not_found"),
        ("bad_request_400", "invalid_parameters"),
        ("timeout", "timeout"),
        ("truncated", "truncated_output"),
    ],
)
def test_api_translation_and_document_stream_expose_safe_failure_detail(
    provider, empty_db, tmp_path, caplog, mode, expected_detail
):
    def respond(_body: dict, _idx: int):
        if mode == "auth_401":
            return 401, {"error": {"message": UNTRUSTED}}
        if mode == "not_found_404":
            return 404, {"error": {"message": UNTRUSTED}}
        if mode == "bad_request_400":
            return 400, {"error": {"code": "invalid_request_error", "message": UNTRUSTED}}
        if mode == "timeout":
            time.sleep(0.35)
            return 200, {"choices": [{"message": {"content": ANSWER}}]}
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

    # Each route made exactly 1 upstream POST (no spurious retries) and never leaked raw errors.
    assert len(provider.calls) == 2
    leaked_text = caplog.text + plain.text + doc.text
    for secret in (UNTRUSTED, "synthetic-secret", "private.example.invalid", "synthetic-placeholder"):
        assert secret not in leaked_text
