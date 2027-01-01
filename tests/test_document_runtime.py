"""Admission and generation changes during one document translation."""

import asyncio
from dataclasses import replace

from tests.conftest import make_terms_db, post
from tests.test_document_stream import _parse_sse
from tests.test_local_control import AUTH, RECORDS, _managed_app
from wuwaterm.sentence import SentenceTranslator


PATH = "/v1/documents/translations"


def test_document_auth_precedes_read_and_charges_the_window_once(tmp_path):
    db = tmp_path / "terms.db"
    make_terms_db(db, records=RECORDS)
    runtime, app = _managed_app(tmp_path, db_path=db, rate_limit_per_minute=2)

    async def unread():
        raise AssertionError("body read before admission")
        yield b""  # Make this an async byte stream without sending data.

    async def oversized():
        yield b" " * (4 * 1024 * 1024)
        yield b"x"

    try:
        assert post(app, PATH, content=unread()).status_code == 401
        headers = {"Content-Type": "application/json"}
        body = b'{"source":"Jinhsi","to":"zh"}'.ljust(4 * 1024 * 1024)
        result = post(app, PATH, content=body, token=AUTH, headers=headers)
        assert _parse_sse(result.text)[-1][0] == "complete"
        assert post(app, PATH, content=oversized(), token=AUTH).status_code == 413
        assert post(app, PATH, content=unread(), token=AUTH).status_code == 429
    finally:
        runtime.close()


def test_document_switches_model_and_dictionary_between_units(tmp_path, monkeypatch):
    db = tmp_path / "terms.db"
    replacement = tmp_path / "replacement.db"
    make_terms_db(db, records=RECORDS)
    make_terms_db(replacement, records=(replace(RECORDS[0], en="Updated"),))
    runtime, app = _managed_app(tmp_path, db_path=db)
    runtime.update_llm_config(
        {"base_url": "https://llm.invalid/v1", "model": "first", "api_key": "key"}
    )
    old = runtime.generation
    retired = asyncio.Event()
    close = old.translator.aclose

    async def record_close():
        await close()
        retired.set()

    async def translate(self, text, *, llm_config, **kwargs):
        assert llm_config is self.llm_config
        if self is old.translator:
            runtime.update_llm_config({"model": "second"})
            await asyncio.to_thread(runtime.import_terms, replacement)
            assert not retired.is_set()
        else:
            # The response is still open, but the first unit is finished.
            await asyncio.wait_for(retired.wait(), timeout=5)
        return llm_config.model, False

    monkeypatch.setattr(old.translator, "aclose", record_close)
    monkeypatch.setattr(SentenceTranslator, "translate_prepared_async", translate)
    try:
        result = post(app, PATH, {
            "source": "第一段。今汐最后一段。",
            "to": "en",
            "scope": [{"start": 0, "end": 4}, {"start": 4, "end": 6}, {"start": 6, "end": 11}],
        }, token=AUTH)
        events = _parse_sse(result.text)
        assert events[-1][0] == "complete"
        assert [data["text"] for name, data in events if name == "segment"] == [
            "first", " Updated", " second",
        ]
    finally:
        runtime.close()
