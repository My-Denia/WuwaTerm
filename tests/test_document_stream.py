"""Delivery and cancellation boundaries of document-translation-v1."""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from tests._product_test_helpers import ScriptedLlm, enable_llm_env
from tests.conftest import build_settings, make_terms_db, post, run
from tests.test_api import issue_device
from wuwaterm import translation_draft
from wuwaterm.application import DEFAULT_PROVIDER_PROFILE, KnowledgeBaseStatus
from wuwaterm.models import TermRecord
from wuwaterm.sentence import SentenceTranslator
from wuwaterm_api.app import create_app
from wuwaterm_api.auth import SCOPE_TRANSLATE
from wuwaterm_api.routes import documents

PATH = "/v1/documents/translations"
BODY = {"source": "风" * 1800 + "雨" * 400, "to": "en"}


def _parse_sse(raw: str) -> list[tuple[str, dict[str, Any]]]:
    events: list[tuple[str, dict[str, Any]]] = []
    for block in raw.split("\n\n"):
        if not block.strip() or block.startswith(":"):
            continue
        event_name = ""
        data_lines: list[str] = []
        for line in block.splitlines():
            if line.startswith("event:"):
                event_name = line[len("event:") :].strip()
            elif line.startswith("data:"):
                data_lines.append(line[len("data:") :].strip())
        if event_name and data_lines:
            events.append((event_name, json.loads("\n".join(data_lines))))
    return events


class _FakeStreamTranslator:
    """Minimal translator double for plain calls."""

    def __init__(self, handler=None) -> None:
        self.calls: list[str] = []
        self._handler = handler
        self.knowledge_runtime = None
        self.provider_profile = DEFAULT_PROVIDER_PROFILE

    def knowledge_base_status(self) -> KnowledgeBaseStatus:
        return KnowledgeBaseStatus(available=False, reason="unconfigured")

    def request_policy(self, *, to_chinese: bool, **kwargs: Any) -> Any:
        return SimpleNamespace(
            to_identity_dict=lambda *, to_chinese=to_chinese: {
                "direction": "zh" if to_chinese else "en",
                "fake": True,
            }
        )

    def dictionary_identity_digest(self) -> str:
        return "0" * 64

    def llm_endpoint_digest(self, **kwargs: Any) -> str:
        return "1" * 64

    def prepare_text(self, text: str) -> str:
        return text.strip()

    def preferred_exact_entry(self, prepared: str, *, service: Any = None):
        if service is None:
            return None
        from wuwaterm.lookup import preferred_exact_entry

        return preferred_exact_entry(service, prepared)

    async def translate_prepared_async(self, text: str, **kwargs: Any) -> tuple[str, bool]:
        self.calls.append(text)
        if self._handler is not None:
            return await self._handler(text, **kwargs), False
        return f"ZH:{text}", False

    async def aclose(self) -> None:
        return None


def _make_app(tmp_path: Path, translator: Any = None, **settings_overrides: Any):
    db_path = tmp_path / "terms.db"
    make_terms_db(
        db_path,
        records=[
            TermRecord(
                category="resonator",
                source_file="RoleInfo.json",
                source_id="Role_1304",
                text_key="Role_1304_Name",
                zh="今汐",
                en="Jinhsi",
            )
        ],
    )
    app = create_app(
        build_settings(tmp_path, db_path, **settings_overrides),
        translator=translator,
    )
    _, token = issue_device(app.state.device_store, "stream-client", scopes=(SCOPE_TRANSLATE,))
    return app, token


async def _drive_stream(app: Any, token: str, payload: dict[str, Any], on_body) -> None:
    """One raw ASGI exchange: ``on_body(chunk, disconnect)`` is the client's read."""
    request_sent = False
    disconnect = asyncio.Event()
    status_codes: list[int] = []

    async def receive() -> dict[str, Any]:
        nonlocal request_sent
        if not request_sent:
            request_sent = True
            body = json.dumps(payload).encode("utf-8")
            return {"type": "http.request", "body": body, "more_body": False}
        await disconnect.wait()
        return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        if message["type"] == "http.response.start":
            status_codes.append(int(message["status"]))
        elif message["type"] == "http.response.body":
            await on_body(message.get("body", b""), disconnect)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": PATH,
        "raw_path": PATH.encode("ascii"),
        "query_string": b"",
        "headers": [
            (b"content-type", b"application/json"),
            (b"authorization", f"Bearer {token}".encode("ascii")),
        ],
        "client": ("127.0.0.1", 12345),
        "server": ("127.0.0.1", 80),
    }
    await asyncio.wait_for(app(scope, receive, send), timeout=2.0)
    assert status_codes == [200]


def test_document_limits_count_attempts_and_reject_bad_history(tmp_path, monkeypatch):
    enable_llm_env(monkeypatch)
    upstream = ScriptedLlm("Wind.")
    translator = SentenceTranslator(
        tmp_path / "terms.db", llm_transport=upstream.transport
    )
    app, token = _make_app(tmp_path, translator, llm_calls_per_minute=1)
    try:
        bad = post(
            app,
            PATH,
            {**BODY, "done": [{"start": 1801, "end": 2200, "origin": "machine"}]},
            token=token,
        )
        assert (
            bad.status_code == 422 and bad.json()["error"]["code"] == "done_misaligned"
        )
        assert not upstream.calls
        blocked = post(app, PATH, {**BODY, "max_model_calls": 1}, token=token)
        frames = _parse_sse(blocked.text)
        assert [name for name, _ in frames] == ["start", "complete"]
        assert frames[-1][1]["reason"] == "call_limit" and not upstream.calls
        reply = post(app, PATH, {**BODY, "max_model_calls": 2}, token=token)
        events = _parse_sse(reply.text)
        # Without include_drafts there is no draft event and no streamed call.
        assert [e for e, _ in events] == ["start", "unit", "segment", "complete"]
        assert "stream" not in upstream.body()
        assert events[-1][1] == {
            "status": "partial",
            "reason": "call_limit",
            "usage": {"model_calls": 1},
        }
        # A repeated unit is served from the cache, even with no model call left.
        again = post(app, PATH, {**BODY, "max_model_calls": 2}, token=token)
        assert _parse_sse(again.text)[1:3] == events[1:3]
        done = {"start": 0, "end": 1800, "origin": "machine", "target": "Wind."}
        retry = post(app, PATH, {**BODY, "done": [done]}, token=token)
        events = _parse_sse(retry.text)
        assert events[0][1]["units"] == 2 and events[0][1]["remaining"] == 1
        assert 0 < events[-1][1].pop("retry_after") <= 60
        assert events[-1][1] == {
            "status": "partial",
            "reason": "rate_limited",
            "usage": {"model_calls": 0},
        }
        assert upstream.calls == 1
    finally:
        asyncio.run(translator.aclose())


def test_replacement_attempt_does_not_replay_the_first_translation_or_replace_its_cache(tmp_path, monkeypatch):
    enable_llm_env(monkeypatch)
    upstream = ScriptedLlm("First.", "Second.", "Third.")
    translator = SentenceTranslator(tmp_path / "terms.db", llm_transport=upstream.transport)
    app, token = _make_app(tmp_path, translator)
    try:
        def translate(attempt=""):
            headers = {"Prefer": "retranslate=" + attempt} if attempt else {}
            reply = post(app, PATH, {"source": "山谷里的风停了。", "to": "en"}, token=token, headers=headers)
            events = dict(_parse_sse(reply.text))
            return events["segment"]["text"], events["complete"]["usage"]["model_calls"]

        assert translate() == ("First.", 1)
        assert translate("a" * 32) == ("Second.", 1)
        assert translate("a" * 32) == ("Second.", 0)
        assert translate("b" * 32) == ("Third.", 1)
        assert translate() == translate("invalid") == ("First.", 0)
        assert upstream.calls == 3
        assert all("prefer" not in req.headers for req in upstream.requests)
        assert upstream.bodies[0] == upstream.bodies[1] == upstream.bodies[2]
    finally:
        asyncio.run(translator.aclose())


def test_disconnect_cancels_the_current_unit_and_never_starts_the_next(
    tmp_path, monkeypatch
):
    enable_llm_env(monkeypatch)
    cancelled = asyncio.Event()
    announced = asyncio.Event()

    async def slow(text, **kwargs):
        assert announced.is_set()
        disconnect.set()
        try:
            await asyncio.Future()
        finally:
            cancelled.set()

    translator = _FakeStreamTranslator(slow)
    app, token = _make_app(tmp_path, translator)
    disconnect = asyncio.Event()

    async def on_body(body, signal):
        nonlocal disconnect
        if b"event: unit" in body:
            disconnect = signal
            announced.set()

    asyncio.run(_drive_stream(app, token, BODY, on_body))
    assert cancelled.is_set() and len(translator.calls) == 1


def test_document_keepalive_while_waiting_for_model(tmp_path, monkeypatch):
    enable_llm_env(monkeypatch)
    monkeypatch.setattr(documents, "STREAM_KEEPALIVE_SECONDS", 0.01)
    received = asyncio.Event()
    started = asyncio.Event()

    async def slow(text, **kwargs):
        started.set()
        await asyncio.wait_for(received.wait(), timeout=0.5)
        return "Wind."

    app, token = _make_app(tmp_path, _FakeStreamTranslator(slow))

    async def on_body(body, signal):
        if started.is_set() and body == b": keepalive\n\n":
            received.set()

    asyncio.run(_drive_stream(app, token, {"source": "风吹过。"}, on_body))
    assert received.is_set()


def test_document_reserves_repair_time_before_next_unit(tmp_path, monkeypatch):
    enable_llm_env(monkeypatch)
    translator = _FakeStreamTranslator()
    app, token = _make_app(tmp_path, translator)
    monkeypatch.setattr(
        documents,
        "remaining_budget_seconds",
        lambda: app.state.settings.llm_timeout_seconds + 14,
    )
    events = _parse_sse(post(app, PATH, BODY, token=token).text)
    assert [name for name, _ in events] == ["start", "unit", "segment", "complete"]
    assert events[-1][1]["reason"] == "time_limit"
    assert len(translator.calls) == 1


def test_empty_protected_answer_allows_one_plain_retry(tmp_path, monkeypatch):
    enable_llm_env(monkeypatch)
    upstream = ScriptedLlm("", "Wind.")
    translator = SentenceTranslator(
        tmp_path / "terms.db", llm_transport=upstream.transport
    )
    app, token = _make_app(tmp_path, translator)
    try:
        response = post(
            app,
            PATH,
            {
                "source": "风吹过。",
                "structures": [{"at": 1, "hint": ""}],
                "fallback_to_plain": True,
                "to": "en",
            },
            token=token,
        )
        events = _parse_sse(response.text)
        assert events[-1][0] == "complete" and events[-1][1]["status"] == "done"
        assert upstream.calls == events[-1][1]["usage"]["model_calls"] == 2
        assert events[-2][1]["text"] == "Wind." and "parts" not in events[-2][1]
    finally:
        asyncio.run(translator.aclose())


def test_sse_frames_escape_unicode_line_boundaries() -> None:
    """A raw U+2028/2029/0085 would split one data line for splitlines() clients."""
    text = "a\u2028b\u2029c\u0085d"
    frame = documents.encode_sse("segment", {"start": 0, "text": text})
    lines = frame.splitlines()
    assert lines[0] == "event: segment"
    data_lines = [line for line in lines if line.startswith("data:")]
    assert len(data_lines) == 1
    assert json.loads(data_lines[0][len("data:") :].strip())["text"] == text
    assert "\\u2028" in frame
    assert "\\u2029" in frame
    assert "\\u0085" in frame


def test_stream_unexpected_failure_logs_only_the_error_type(
    tmp_path: Path, monkeypatch, caplog
) -> None:
    """An exception message can carry source text; production logs get the type."""
    enable_llm_env(monkeypatch, api_key="test-key")
    secret = "secret source text 机密原文"

    async def explode(text: str, **kwargs: Any) -> str:
        raise RuntimeError(secret)

    app, token = _make_app(tmp_path, translator=_FakeStreamTranslator(handler=explode))
    with caplog.at_level(logging.ERROR, logger="wuwaterm_api"):
        resp = post(
            app,
            PATH,
            {"source": "Unmatched prose sentence.", "to": "zh"},
            token=token,
        )
    assert resp.status_code == 200, resp.text
    events = _parse_sse(resp.text)
    assert events[-1][0] == "error"
    assert events[-1][1]["code"] == "internal"
    assert any(
        "error_type=RuntimeError" in record.getMessage()
        for record in caplog.records
    )
    assert all(record.exc_info is None for record in caplog.records)
    assert secret not in caplog.text


class _ModelStream(httpx.AsyncByteStream):
    """A streamed model answer that can hang after its last piece."""

    def __init__(self, *pieces: str, hang: bool = False) -> None:
        self._pieces = pieces
        self._hang = hang
        self.finished = asyncio.Event()
        self.closed = False

    async def __aiter__(self):
        for piece in self._pieces:
            choice = {"delta": {"content": piece}}
            yield f"data: {json.dumps({'choices': [choice]})}\n\n".encode()
            await asyncio.sleep(0)
        if self._hang:
            await asyncio.sleep(60)
        yield b'data: {"choices": [{"delta": {}, "finish_reason": "stop"}]}\n\n'
        self.finished.set()

    async def aclose(self) -> None:
        self.closed = True


def _make_model_app(tmp_path: Path, monkeypatch, handler):
    """The real translator behind the route, with only the provider faked."""
    enable_llm_env(monkeypatch, api_key="test-key")
    monkeypatch.setattr(translation_draft, "DRAFT_INTERVAL_SECONDS", 0.0)
    app, token = _make_app(tmp_path)
    app.state.translator._llm_transport = httpx.MockTransport(handler)
    return app, token


def test_disconnect_while_drafting_closes_the_model_connection(tmp_path: Path, monkeypatch):
    stream = _ModelStream("第一句。", hang=True)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, stream=stream
        )

    app, token = _make_model_app(tmp_path, monkeypatch, handler)

    async def on_body(body: bytes, disconnect: asyncio.Event) -> None:
        if b"event: draft" in body:
            disconnect.set()

    payload = {"source": "First sentence.", "to": "zh", "include_drafts": True}
    run(_drive_stream(app, token, payload, on_body))
    assert stream.closed
    assert not stream.finished.is_set()


def test_cancel_while_client_is_stalled_closes_the_model_connection(tmp_path, monkeypatch):
    stream = _ModelStream("第一句。", hang=True)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, stream=stream
        )

    app, token = _make_model_app(tmp_path, monkeypatch, handler)

    async def scenario() -> None:
        stalled = asyncio.Event()

        async def on_body(body: bytes, disconnect: asyncio.Event) -> None:
            if b"event: draft" in body:
                stalled.set()
                await asyncio.Event().wait()

        payload = {"source": "First sentence.", "to": "zh", "include_drafts": True}
        task = asyncio.create_task(_drive_stream(app, token, payload, on_body))
        await asyncio.wait_for(stalled.wait(), 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert stream.closed

    run(scenario())


def test_client_that_stops_reading_does_not_hold_up_the_model(tmp_path: Path, monkeypatch):
    stream = _ModelStream(*[f"第{n}句。" for n in range(200)])

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, stream=stream
        )

    app, token = _make_model_app(tmp_path, monkeypatch, handler)
    received: list[bytes] = []

    async def on_body(body: bytes, disconnect: asyncio.Event) -> None:
        received.append(body)
        if b"event: draft" in body:
            # Stop reading until the model has finished its whole answer.
            await stream.finished.wait()

    payload = {"source": "Many sentences.", "to": "zh", "include_drafts": True}
    run(_drive_stream(app, token, payload, on_body))
    drafts = [body for body in received if b"event: draft" in body]
    assert 1 <= len(drafts) <= 2
    assert any(b"event: complete" in body for body in received)


def test_answer_with_lock_placeholders_is_not_drafted(tmp_path: Path, monkeypatch):
    enable_llm_env(monkeypatch, api_key="test-key")
    record = TermRecord(
        category="resonator",
        source_file="RoleInfo.json",
        source_id="Role_1603",
        text_key="Role_1603_Name",
        zh="椿",
        en="Camellya",
    )
    db_path = tmp_path / "terms.db"
    make_terms_db(db_path, records=[record])
    bodies: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        message = {"content": bodies[-1]["messages"][-1]["content"] + "\n"}
        return httpx.Response(200, json={"choices": [{"message": message}]})

    translator = SentenceTranslator(db_path, llm_transport=httpx.MockTransport(handler))
    drafts: list[str] = []
    text = run(translator.translate_async("椿的红椿蕊很强。", on_draft=drafts.append))
    assert "__WUWA_TERM_" in bodies[0]["messages"][-1]["content"]
    assert text == "Camellya的红椿蕊很强。"
    assert drafts == [] and "stream" not in bodies[0]


def test_drafts_end_at_whole_sentences_and_follow_a_retry(monkeypatch):
    cut = translation_draft.finished_sentences
    assert cut("“好。”他") == "“好。”"
    assert cut("Version 3.8 is out") == ""
    assert cut("It is out. The ne") == "It is out."
    assert cut("Title\nIt is ") == "Title"
    assert cut("HP<50%。攻") == "HP<50%。"
    # Only the checked segment can tell markup from the model's own tags.
    assert cut("<think>内部思路。</think>译文。") == ""
    assert cut("一。<b>二。") == "一。"
    assert cut("一。__WUWA_TERM_0123456789abcdef_0000__二。") == "一。"
    assert cut("一。__WUWA_HTML_0123456789abcdef_0000__二。") == "一。"

    clock = [0.0]
    monkeypatch.setattr(translation_draft.time, "monotonic", lambda: clock[0])
    published: list[str] = []
    feed = translation_draft.DraftFeed(published.append)
    feed("一。")
    feed("二。")  # too soon
    clock[0] += translation_draft.DRAFT_INTERVAL_SECONDS
    feed("三。")
    # A retry starts the answer over: its first sentence does not wait either.
    feed.reset()
    feed("甲")
    assert published == ["一。", "一。二。三。"]
    feed("。")
    feed("乙。")  # too soon
    assert published[2:] == ["甲。"]
    feed.reset()
    feed("新的首句，比旧稿更长。")
    assert published[3:] == ["新的首句，比旧稿更长。"]
    feed.reset()
    feed("End.")
    feed("”")
    feed(") next")
    assert published[4:] == ["End.”)"]
