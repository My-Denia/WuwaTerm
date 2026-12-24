"""Exercise replay at the actual model-message boundary with a local transport."""

import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
import json

import pytest

from tests._product_test_helpers import ScriptedLlm, enable_llm_env
from wuwaterm.application import DocumentRuntime, build_term_service, document_events
from wuwaterm.document_selection import Choice
from wuwaterm.document_translation import (
    Complete,
    CompletedSegment,
    DocumentRequest,
    Done,
    Unit,
    plan_document,
)
from wuwaterm.sentence import SentenceTranslator
from wuwaterm.termbase import UserGlossaryReference


def test_resume_replays_every_message_after_any_unit(sample_db, monkeypatch):
    enable_llm_env(monkeypatch)
    prefix = "章节序言"
    source = (
        prefix + "风" * 4000 + "\n\n" + "星海依旧。" * 200 + "\n\n" + "晚安。" * 330
    )
    request = DocumentRequest(
        source,
        False,
        scope=((len(prefix), len(source)),),
        choices=(Choice(0, 2, "user_rendering", "Chapter"),),
        glossary=(UserGlossaryReference("wind", "风", "Wind", "en", "preferred_term"),),
    )
    service = build_term_service(sample_db)

    async def run(job):
        transport = ScriptedLlm("Wind passes through the valley.")
        active = False
        completed = []
        requested = {(d.start, d.end) for d in job.done}
        leases = 0

        @asynccontextmanager
        async def acquire():
            nonlocal active, leases
            assert not active
            active = True
            leases += 1
            translator = SentenceTranslator(
                sample_db, llm_transport=transport.transport
            )
            try:
                yield DocumentRuntime(service, translator)
            finally:
                await translator.aclose()
                active = False

        async for event in document_events(job, acquire):
            assert not active
            if isinstance(event, Unit):
                assert leases == len(completed)
                span = (event.segment.start, event.segment.end)
                assert span not in requested
                requested.add(span)
            elif isinstance(event, CompletedSegment):
                completed.append(event.done)
        assert isinstance(event, Complete) and event.reason is None
        assert leases == len(completed) == transport.calls == event.model_calls
        return completed, [
            json.dumps(b["messages"], ensure_ascii=False).encode()
            for b in transport.bodies
        ]

    async def scenario():
        for enabled in (True, False):
            job = replace(request, include_prompt_references=enabled)
            done, messages = await run(job)
            assert len(done) == 5
            assert bool(done[0].refs) is enabled
            for cut in range(1, len(done) + 1):
                remaining, resumed = await run(replace(job, done=tuple(done[:cut])))
                assert resumed == messages[cut:]
                assert remaining == done[cut:]

    asyncio.run(scenario())


def test_misaligned_history_rejected_before_first_lease():
    request = DocumentRequest("风" * 4000, False)

    def unexpected():
        pytest.fail("acquired a runtime before checking all history")

    async def check():
        for done in (
            (Done(1801, 3600),),
            (Done(1800, 3600), Done(0, 1800)),
            (Done(0, 1800), Done(1799, 3600)),
        ):
            with pytest.raises(ValueError, match="done_misaligned"):
                await anext(document_events(replace(request, done=done), unexpected))

    asyncio.run(check())


def test_single_retranslation_scope_uses_the_full_short_window():
    source = "前文" + "风" * 1999 + "后文"
    segments, pending = plan_document(
        DocumentRequest(source, False, scope=((2, 2001),))
    )
    assert pending == {2}
    assert [(s.start, s.end) for s in segments] == [(0, 2), (2, 2001), (2001, 2003)]
