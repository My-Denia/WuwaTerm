"""Contract tests for streaming translation SSE endpoint (`POST /v1/translations/stream`)."""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx

from tests._product_test_helpers import clear_llm_env, enable_llm_env
from tests.conftest import build_settings, make_terms_db, post, run
from tests.test_api import issue_device
from wuwaterm.application import (
    CAPABILITY_TRANSLATION_STREAM,
    DEFAULT_PROVIDER_PROFILE,
    KnowledgeBaseStatus,
    service_capabilities,
)
from wuwaterm import translation_draft
from wuwaterm.models import TermRecord
from wuwaterm.prompt_references import RenderedPromptReferences, current_collector
from wuwaterm.protected_text import ProtectedText
from wuwaterm.sentence import SentenceTranslator
from wuwaterm_api.app import TimeoutMiddleware, create_app
from wuwaterm_api.auth import SCOPE_TRANSLATE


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
    """Minimal translator double exercising single, long-text, tag-error and protected paths."""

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

    def has_locked_terms(self, text: str, *, to_chinese: bool = False) -> bool:
        return False

    def confirmed_official_terms(self, text: str, translated: str, *, to_chinese: bool):
        from wuwaterm.sentence import ConfirmedOfficialTerms

        return ConfirmedOfficialTerms()

    async def translate_async(self, text: str, **kwargs: Any) -> str:
        self.calls.append(text)
        if self._handler is not None:
            return await self._handler(text, **kwargs)
        return f"ZH:{text}"

    async def translate_protected_async(self, protected: ProtectedText, **kwargs: Any) -> ProtectedText:
        self.calls.append("protected")
        return ProtectedText(
            tuple(f"ZH:{seg}" for seg in protected.visible_segments),
            protected.structures,
        )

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


def test_stream_exact_hit_and_prestream_errors(tmp_path: Path, monkeypatch):
    clear_llm_env(monkeypatch)
    app, token = _make_app(tmp_path, translator=_FakeStreamTranslator())
    assert CAPABILITY_TRANSLATION_STREAM in service_capabilities()

    # Exact hit streams SSE even without an LLM configured.
    resp = post(
        app,
        "/v1/translations/stream",
        {"text": "Jinhsi", "to": "zh", "include_prompt_references": True},
        token=token,
    )
    assert resp.status_code == 200, resp.text
    assert resp.headers["content-type"].startswith("text/event-stream")
    assert resp.headers["cache-control"] == "no-store"
    assert resp.headers["x-accel-buffering"] == "no"
    events = _parse_sse(resp.text)
    names = [name for name, _ in events]
    assert names == ["start", "progress", "segment", "progress", "complete"]
    assert events[0][1]["protocol_version"] == 1
    assert events[0][1]["segments"] == [{"index": 0, "start": 0, "end": len("Jinhsi")}]
    assert events[2][1]["preview"] is True
    assert events[2][1]["text"] == "今汐"
    assert events[-1][1]["kind"] == "exact"
    assert events[-1][1]["text"] == "今汐"
    assert events[-1][1]["prompt_references"] == {
        "calls": [],
        "items": [],
        "knowledge_revisions": [],
        "truncated": False,
    }

    # Pre-stream 503 when LLM is unconfigured and dictionary misses.
    miss = post(app, "/v1/translations/stream", {"text": "Unmatched prose sentence.", "to": "zh"}, token=token)
    assert miss.status_code == 503
    assert miss.headers["content-type"].startswith("application/json")
    assert miss.json()["error"]["code"] == "llm_unavailable"

    # Pre-stream 400 on invalid request body.
    bad = post(app, "/v1/translations/stream", {}, token=token)
    assert bad.status_code == 400
    assert bad.headers["content-type"].startswith("application/json")


def test_stream_long_text_tag_failure_and_protected(tmp_path: Path, monkeypatch):
    enable_llm_env(monkeypatch, api_key="test-key")
    # Force two segments by setting a long plain text with a clear paragraph break > 4500 scalars.
    seg_a = ("Alpha sentence. " * 220).strip()  # ~3520 scalars
    seg_b = ("Beta sentence. " * 140).strip()   # ~2100 scalars
    long_text = f"{seg_a}\n\n{seg_b}"

    async def with_references(text: str, **kwargs: Any) -> str:
        collector = current_collector()
        assert collector is not None
        collector.begin_call(
            attempt_kind="initial", rendered=RenderedPromptReferences()
        ).mark_response_received()
        return f"ZH:{text}"

    translator = _FakeStreamTranslator(handler=with_references)
    body = {
        "text": long_text, "to": "zh", "allow_long_text": True,
        "include_prompt_references": True,
    }
    app, token = _make_app(
        tmp_path,
        translator=translator,
        long_text_input_limit=8000,
        max_body_bytes=64 * 1024,
    )

    # Normal multi-segment long text stream.
    resp = post(
        app,
        "/v1/translations/stream",
        body,
        token=token,
    )
    assert resp.status_code == 200, resp.text
    events = _parse_sse(resp.text)
    start_payload = dict(events)["start"]
    assert start_payload["total_segments"] >= 2
    seg_events = [payload for name, payload in events if name == "segment"]
    assert len(seg_events) == start_payload["total_segments"]
    segment_spans = start_payload["segments"]
    assert seg_events
    assert all(
        any(ev["start"] == span["start"] and ev["end"] == span["end"] for span in segment_spans)
        for ev in seg_events
    )
    assert all(ev["preview"] is True for ev in seg_events)
    assert events[-1][0] == "complete"
    assert events[-1][1]["kind"] == "llm"
    assert len(translator.calls) >= 2
    first_call_count = len(translator.calls)

    # Each cached unit still delivers its preview and exactly its own calls.
    cached_resp = post(
        app,
        "/v1/translations/stream",
        body,
        token=token,
    )
    assert cached_resp.status_code == 200, cached_resp.text
    cached_events = _parse_sse(cached_resp.text)
    cached_start = dict(cached_events)["start"]
    cached_segs = [payload for name, payload in cached_events if name == "segment"]
    assert cached_segs == seg_events
    references = events[-1][1]["prompt_references"]
    assert len(references["calls"]) == first_call_count
    assert cached_events[-1][1]["prompt_references"] == references
    final_progress = [
        payload for name, payload in cached_events if name == "progress"
    ][-1]
    assert final_progress["completed_segments"] == cached_start["total_segments"]
    assert final_progress["stage"] == "finalizing"
    assert cached_events[-1][0] == "complete"
    assert cached_events[-1][1]["text"] == events[-1][1]["text"]
    assert len(translator.calls) == first_call_count

    # Archive evidence for the unchanged first unit can depend on the tail.
    changed = post(
        app, "/v1/translations/stream", {**body, "text": long_text + " More."}, token=token
    )
    assert _parse_sse(changed.text)[-1][0] == "complete"
    assert translator.calls[first_call_count] == translator.calls[0]

    # Cross-segment paired tag failure emits preview segment(s) then error (never complete).
    async def break_tags(text: str, **kwargs: Any) -> str:
        # Drop closing tag so reassembled paired-tag integrity fails.
        return text.replace("</color>", "")

    tagged_a = "<color=red>" + ("Word " * 700).strip()
    tagged_b = ("More " * 500).strip() + "</color>"
    tagged_text = f"{tagged_a}\n\n{tagged_b}"
    tag_translator = _FakeStreamTranslator(handler=break_tags)
    tag_app, tag_token = _make_app(
        tmp_path / "tag",
        translator=tag_translator,
        long_text_input_limit=8000,
        max_body_bytes=64 * 1024,
    )
    tag_resp = post(
        tag_app,
        "/v1/translations/stream",
        {"text": tagged_text, "to": "zh", "allow_long_text": True},
        token=tag_token,
    )
    assert tag_resp.status_code == 200
    tag_events = _parse_sse(tag_resp.text)
    assert any(name == "segment" for name, _ in tag_events)
    assert not any(name == "complete" for name, _ in tag_events)
    assert tag_events[-1][0] == "error"
    assert tag_events[-1][1]["code"] == "llm_unavailable"

    # Failed previews cannot poison the next attempt.
    tag_translator._handler = None
    retry = post(
        tag_app, "/v1/translations/stream",
        {"text": tagged_text, "to": "zh", "allow_long_text": True},
        token=tag_token,
    )
    assert _parse_sse(retry.text)[-1][0] == "complete"

    # Protected translation streams single validated segment then complete with protected_used.
    prot_resp = post(
        app,
        "/v1/translations/stream",
        {
            "protected": {
                "visible_segments": ["Hello ", "!"],
                "structures": [{"visible_context": ""}],
            },
            "to": "zh",
        },
        token=token,
    )
    assert prot_resp.status_code == 200, prot_resp.text
    prot_events = _parse_sse(prot_resp.text)
    assert [name for name, _ in prot_events] == [
        "start",
        "progress",
        "segment",
        "progress",
        "complete",
    ]
    assert prot_events[-1][1]["protected_used"] is True
    assert prot_events[-1][1]["translated_segments"] == ["ZH:Hello ", "ZH:!"]

    # Stream timeout middleware assigns a wider ceiling to /v1/translations/stream.
    mw = TimeoutMiddleware(app, timeout_seconds=90.0)
    assert mw.stream_timeout_seconds > mw.timeout_seconds
    assert mw.stream_timeout_seconds <= 600.0


def test_stream_non_direct_hit_runs_dictionary_stage_once(tmp_path: Path, monkeypatch):
    """Preflight and delivery share one preparation, so the lookup runs once."""
    enable_llm_env(monkeypatch, api_key="test-key")
    from wuwaterm import application as application_module

    calls: list[str] = []
    dictionary_stage = application_module._dictionary_stage

    def counting_dictionary_stage(*args: Any, **kwargs: Any):
        calls.append(args[2].text)
        return dictionary_stage(*args, **kwargs)

    monkeypatch.setattr(application_module, "_dictionary_stage", counting_dictionary_stage)
    app, token = _make_app(tmp_path, translator=_FakeStreamTranslator())

    resp = post(
        app,
        "/v1/translations/stream",
        {"text": "Unmatched prose sentence.", "to": "zh"},
        token=token,
    )

    assert resp.status_code == 200, resp.text
    events = _parse_sse(resp.text)
    assert events[-1][0] == "complete"
    assert calls == ["Unmatched prose sentence."]


def test_json_response_and_stream_complete_agree_on_business_fields(
    tmp_path: Path, monkeypatch
):
    """The JSON route and the SSE terminal event are one projection."""
    enable_llm_env(monkeypatch, api_key="test-key")
    app, token = _make_app(tmp_path, translator=_FakeStreamTranslator())

    inputs = [
        {
            "text": "Unmatched prose sentence.",
            "to": "zh",
            "include_prompt_references": True,
        },
        {
            "protected": {
                "visible_segments": ["Hello ", "!"],
                "structures": [{"visible_context": ""}],
            },
            "to": "zh",
        },
    ]
    for body in inputs:
        json_resp = post(app, "/v1/translations", body, token=token)
        assert json_resp.status_code == 200, json_resp.text
        stream_resp = post(app, "/v1/translations/stream", body, token=token)
        assert stream_resp.status_code == 200, stream_resp.text
        complete = [
            payload
            for name, payload in _parse_sse(stream_resp.text)
            if name == "complete"
        ][-1]
        json_payload = json_resp.json()
        # request_id names the HTTP request, not the translation, so it is the
        # one field the two transports cannot share.
        assert set(complete) - {"request_id"} == set(json_payload) - {"request_id"}
        for key in set(complete) - {"request_id"}:
            assert complete[key] == json_payload[key], key


async def _drive_stream(app: Any, token: str, payload: dict[str, Any], on_body, *, path="/v1/translations/stream") -> None:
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
        "path": path,
        "raw_path": path.encode("ascii"),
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


def test_stream_disconnect_cancels_producer_under_shield(tmp_path: Path, monkeypatch):
    enable_llm_env(monkeypatch, api_key="test-key")
    seg_a = ("Alpha sentence. " * 220).strip()
    seg_b = ("Beta sentence. " * 140).strip()
    long_text = f"{seg_a}\n\n{seg_b}"

    first_started = asyncio.Event()
    cleanup_finished = asyncio.Event()
    call_count = 0

    async def slow_handler(text: str, **kwargs: Any) -> str:
        nonlocal call_count
        call_count += 1
        first_started.set()
        try:
            await asyncio.sleep(5.0)
        finally:
            cleanup_finished.set()
        return f"ZH:{text}"

    translator = _FakeStreamTranslator(handler=slow_handler)
    app, token = _make_app(
        tmp_path,
        translator=translator,
        long_text_input_limit=8000,
        max_body_bytes=64 * 1024,
    )

    async def on_body(body: bytes, disconnect: asyncio.Event) -> None:
        if b"event: start" in body:
            await asyncio.wait_for(first_started.wait(), timeout=2.0)
            disconnect.set()

    payload = {"text": long_text, "to": "zh", "allow_long_text": True}
    run(_drive_stream(app, token, payload, on_body))
    assert cleanup_finished.is_set()
    assert call_count == 1


def test_stream_first_window_preserves_offsets_and_bounds_extra_segments():
    from wuwaterm.application import plan_translation_stream_segments
    from wuwaterm.segmentation import segment_text

    text = ("潮" * 777 + "\r\n\r\n") * 12
    regular = segment_text(text, limit=4500)
    stream = plan_translation_stream_segments(text, segment_limit=4500)
    assert 600 <= stream[0].core_end <= stream[0].end <= 1800
    assert stream[0].end == 781
    assert len(stream) <= len(regular) + 1
    assert "".join(text[s.start:s.end] for s in stream) == text
    assert stream[1].core_end - stream[1].core_start > 1800
    unbroken = "潮" * 5000
    assert plan_translation_stream_segments(unbroken, segment_limit=4500) == tuple(
        segment_text(unbroken, limit=4500)
    )


def test_sse_frames_escape_unicode_line_boundaries() -> None:
    """A raw U+2028/2029/0085 would split one data line for splitlines() clients."""
    from wuwaterm_api.routes.translate import _format_sse_event

    text = "a\u2028b\u2029c\u0085d"
    frame = _format_sse_event(
        "segment",
        {
            "index": 0,
            "start": 0,
            "end": len(text),
            "text": text,
            "kind": "llm",
            "dictionary_miss": False,
            "preview": True,
        },
    )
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
            "/v1/translations/stream",
            {"text": "Unmatched prose sentence.", "to": "zh"},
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

    def __init__(
        self, *pieces: str, hang: bool = False, after: asyncio.Event | None = None
    ) -> None:
        self._pieces = pieces
        self._hang = hang
        self._after = after
        self.finished = asyncio.Event()
        self.closed = False

    async def __aiter__(self):
        if self._after is not None:
            await self._after.wait()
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
    app, token = _make_app(
        tmp_path, long_text_input_limit=8000, max_body_bytes=64 * 1024
    )
    app.state.translator._llm_transport = httpx.MockTransport(handler)
    return app, token


def _model_reply(
    request: httpx.Request, pieces: list[str], after: asyncio.Event | None = None
) -> httpx.Response:
    if json.loads(request.content).get("stream"):
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            stream=_ModelStream(*pieces, after=after),
        )
    message = {"content": "".join(pieces)}
    return httpx.Response(200, json={"choices": [{"message": message}]})


def test_drafts_are_opt_in_and_only_add_draft_events(tmp_path: Path, monkeypatch):
    first = ("Alpha sentence. " * 220).strip()
    second = ("Beta sentence. " * 140).strip()
    payload = {"text": f"{first}\n\n{second}", "to": "zh", "allow_long_text": True}

    def events_for(name: str, extra: dict[str, Any]):
        streamed: list[bool] = []
        # A draft is dropped while the client has not taken the last frame, so each
        # segment's model answers only once the progress frame before it was sent.
        sent = (asyncio.Event(), asyncio.Event())

        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            streamed.append(body.get("stream", False))
            index = 0 if "Alpha" in body["messages"][-1]["content"] else 1
            word = "甲乙"[index]
            pieces = [f"{word}一。", f"{word}二。{word}", "三。"]
            return _model_reply(request, pieces, after=sent[index])

        (tmp_path / name).mkdir()
        app, token = _make_model_app(tmp_path / name, monkeypatch, handler)

        async def watched(scope, receive, send) -> None:
            async def note(message) -> None:
                await send(message)
                for done, event in enumerate(sent):
                    if f'"completed_segments":{done},'.encode() in message.get("body", b""):
                        event.set()

            await app(scope, receive, note)

        resp = post(
            watched, "/v1/translations/stream", {**payload, **extra}, token=token
        )
        assert resp.status_code == 200, resp.text
        events = _parse_sse(resp.text)
        for _name, data in events:
            data.pop("request_id", None)
        return events, streamed

    plain, plain_calls = events_for("plain", {})
    drafted, drafted_calls = events_for("drafted", {"include_drafts": True})
    assert plain_calls == [False, False]
    assert drafted_calls == [True, True]
    assert plain[-1][0] == "complete"
    assert [event for event in drafted if event[0] != "draft"] == plain

    spans = plain[0][1]["segments"]
    drafts = [data for name, data in drafted if name == "draft"]
    assert {data["index"] for data in drafts} == {0, 1}
    segments = {data["index"]: data["text"] for name, data in plain if name == "segment"}
    for data in drafts:
        assert spans[data["index"]].items() <= data.items()
        assert segments[data["index"]].startswith(data["text"])
    # A draft never follows the checked text of its own segment.
    order = [(name, data["index"]) for name, data in drafted if name in ("draft", "segment")]
    assert order.index(("segment", 0)) < order.index(("draft", 1))
    assert ("draft", 0) not in order[order.index(("segment", 0)) :]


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

    payload = {"text": "First sentence.", "to": "zh", "include_drafts": True}
    run(_drive_stream(app, token, payload, on_body))
    assert stream.closed
    assert not stream.finished.is_set()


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

    payload = {"text": "Many sentences.", "to": "zh", "include_drafts": True}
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
        return _model_reply(request, [bodies[-1]["messages"][-1]["content"], "\n"])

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
    feed("一。二。")  # too soon
    clock[0] += translation_draft.DRAFT_INTERVAL_SECONDS
    feed("一。二。三。")
    # A retry starts the answer over: its first sentence does not wait either.
    feed("甲")
    assert published == ["一。", "一。二。三。"]
    feed("甲。")
    feed("甲。乙。")  # too soon
    assert published[2:] == ["甲。"]
    feed("新的首句，比旧稿更长。")
    assert published[3:] == ["新的首句，比旧稿更长。"]
