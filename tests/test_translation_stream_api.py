"""Contract tests for streaming translation SSE endpoint (`POST /v1/translations/stream`)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from tests._product_test_helpers import clear_llm_env, enable_llm_env
from tests.conftest import build_settings, make_terms_db, post
from tests.test_api import issue_device
from wuwaterm.application import CAPABILITY_TRANSLATION_STREAM, service_capabilities
from wuwaterm.models import TermRecord
from wuwaterm.protected_text import ProtectedText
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
    resp = post(app, "/v1/translations/stream", {"text": "Jinhsi", "to": "zh"}, token=token)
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

    translator = _FakeStreamTranslator()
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
        {"text": long_text, "to": "zh", "allow_long_text": True},
        token=token,
    )
    assert resp.status_code == 200, resp.text
    events = _parse_sse(resp.text)
    start_payload = dict(events)["start"]
    assert start_payload["total_segments"] >= 2
    seg_events = [payload for name, payload in events if name == "segment"]
    assert len(seg_events) == start_payload["total_segments"]
    assert all(ev["preview"] is True for ev in seg_events)
    assert events[-1][0] == "complete"
    assert events[-1][1]["kind"] == "llm"
    assert len(translator.calls) >= 2

    # Cross-segment paired tag failure emits preview segment(s) then error (never complete).
    async def break_tags(text: str, **kwargs: Any) -> str:
        # Drop closing tag so reassembled paired-tag integrity fails.
        return text.replace("</color>", "")

    tagged_a = "<color=red>" + ("Word " * 700).strip()
    tagged_b = ("More " * 500).strip() + "</color>"
    tagged_text = f"{tagged_a}\n\n{tagged_b}"
    tag_app, tag_token = _make_app(
        tmp_path / "tag",
        translator=_FakeStreamTranslator(handler=break_tags),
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
