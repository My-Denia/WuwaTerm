"""Delivery and cancellation boundaries of document-translation-v1."""

import asyncio

from tests._product_test_helpers import ScriptedLlm, enable_llm_env
from tests.conftest import post
from tests.test_translation_stream_api import (
    _drive_stream,
    _FakeStreamTranslator,
    _make_app,
    _parse_sse,
)
from wuwaterm.sentence import SentenceTranslator

PATH = "/v1/documents/translations"
BODY = {"source": "风" * 1800 + "雨" * 400, "to": "en"}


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
        assert [e for e, _ in events] == ["start", "unit", "segment", "complete"]
        assert events[-1][1] == {
            "status": "partial",
            "reason": "call_limit",
            "usage": {"model_calls": 1},
        }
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

    asyncio.run(_drive_stream(app, token, BODY, on_body, path=PATH))
    assert cancelled.is_set() and len(translator.calls) == 1


def test_document_keepalive_while_waiting_for_model(tmp_path, monkeypatch):
    from wuwaterm_api.routes import translate

    enable_llm_env(monkeypatch)
    monkeypatch.setattr(translate, "STREAM_KEEPALIVE_SECONDS", 0.01)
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

    asyncio.run(_drive_stream(app, token, {"source": "风吹过。"}, on_body, path=PATH))
    assert received.is_set()


def test_document_reserves_repair_time_before_next_unit(tmp_path, monkeypatch):
    from wuwaterm_api.routes import documents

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


def test_document_stream_inline_continuation_draft_matches_segment(
    tmp_path, monkeypatch
):
    enable_llm_env(monkeypatch)
    replies = iter(["First.", "Second."])

    async def handler(text, **kwargs):
        reply = next(replies)
        on_draft = kwargs.get("on_draft")
        if on_draft is not None:
            on_draft(reply)
        return reply

    app, token = _make_app(tmp_path, _FakeStreamTranslator(handler))
    zh_source = "第一句。" * 450 + "第二句。" * 100
    zh_events = _parse_sse(
        post(
            app,
            PATH,
            {"source": zh_source, "to": "en", "include_drafts": True},
            token=token,
        ).text
    )
    drafts = [payload for name, payload in zh_events if name == "draft"]
    segments = [payload for name, payload in zh_events if name == "segment"]
    assert [s["text"] for s in segments] == ["First.", " Second."]
    assert [d["text"] for d in drafts] == ["First.", " Second."]

    replies = iter(["第一句。", "第二句。"])
    en_source = ("First sentence. " * 130 + "Second sentence.").rstrip()
    en_events = _parse_sse(
        post(app, PATH, {"source": en_source, "to": "zh"}, token=token).text
    )
    en_segments = [payload for name, payload in en_events if name == "segment"]
    assert len(en_segments) == 2
    assert en_segments[0]["core_end"] == en_segments[0]["end"]
    assembled = "".join(
        en_source[s["start"] : s["core_start"]]
        + s["text"]
        + en_source[s["core_end"] : s["end"]]
        for s in en_segments
    )
    assert assembled == "第一句。第二句。"
