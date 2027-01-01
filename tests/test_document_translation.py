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

        current = job
        while True:
            step = replace(current, max_units=1)
            step_done = []
            async for event in document_events(step, acquire):
                assert not active
                if isinstance(event, Unit):
                    assert leases == len(completed)
                    span = (event.segment.start, event.segment.end)
                    assert span not in requested
                    requested.add(span)
                elif isinstance(event, CompletedSegment):
                    completed.append(event.done)
                    step_done.append(event.done)
            assert isinstance(event, Complete)
            if event.reason is None:
                break
            assert event.reason == "unit_limit" and len(step_done) == 1
            current = replace(
                current,
                done=tuple(sorted((*current.done, *step_done), key=lambda d: d.start)),
            )
        assert leases == len(completed) == transport.calls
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
                if cut < len(done):
                    # Both editors send the uncovered tail, even in a hard-cut sentence.
                    tail = ((done[cut].start, len(job.source)),)
                    assert await run(replace(job, done=tuple(done[:cut]), scope=tail)) == (
                        remaining,
                        resumed,
                    )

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


def test_resume_does_not_join_an_already_billed_tail_to_the_next_paragraph():
    source = "甲" * 1900 + "\n\n" + "乙" * 200
    job = DocumentRequest(source, False)
    units, _ = plan_document(job)
    assert [u.core_end - u.core_start for u in units] == [1800, 100, 200]
    retry = replace(job, scope=((1800, len(source)),), done=(Done(0, 1800, "One."),))
    assert plan_document(retry) == (units, {1800, 1902})

    # A human translation may stop anywhere. Do not force a natural
    # boundary into the selection or extend it on either side.
    manual = replace(job, scope=((1750, 2050),), done=(Done(0, 1750, "One."),))
    segments, pending = plan_document(manual)
    assert [(s.start, s.end) for s in segments if s.start in pending] == [(1750, 2050)]


@pytest.mark.parametrize("padding", ["", " "], ids=["at-limit", "over-limit"])
def test_recovery_limits_the_entire_source_including_trailing_space(padding):
    from wuwaterm.application import TranslationOutcome
    from wuwaterm.document_translation import (
        BatchGroupResult, UnitResult, WHOLE_DOC_BATCH_CHAR_LIMIT, translate_document,
    )

    # Both versions have exactly the same batchable cores.
    head = ("甲" * 1600 + "\n\n") * 6
    source = head + "乙" * (WHOLE_DOC_BATCH_CHAR_LIMIT - len(head)) + padding
    first = Done(0, 1602, "First.")
    job = DocumentRequest(source, False, done=(first,), resume=True)
    seen = []

    async def batch(call):
        if call.received:
            assert call.context.document_anchor is None
        seen.append((call.received, call.units[0].index))
        for i in range(len(call.received), len(call.units)):
            yield BatchGroupResult(i, UnitResult(TranslationOutcome("llm", "Next.")))

    async def single(call):
        pytest.fail("the remaining six paragraphs fit a single batch")

    async def run():
        return [event async for event in translate_document(job, single, translate_batch=batch)]

    events = asyncio.run(run())
    assert seen == ([((), 1)] if padding else [(("First.",), 0)])
    assert [e.unit.index for e in events if isinstance(e, CompletedSegment)] == list(range(1, 7))
    assert events[-1] == Complete(0)


def test_single_paragraph_at_the_document_request_limit():
    for size, expected in [(2000, [2000]), (2001, [1800, 201])]:
        segments, _ = plan_document(DocumentRequest("甲" * size, False))
        assert [s.core_end - s.core_start for s in segments] == expected


def test_what_is_left_is_cut_as_the_whole_text_was():
    paragraphs = [char * size + "。" for char, size in (("风", 1500), ("雨", 1000), ("雪", 900))]
    source = "\n".join(paragraphs)
    whole, _ = plan_document(DocumentRequest(source, False))
    left = (whole[1].start, len(source))
    assert left[1] - left[0] <= 2000
    segments, pending = plan_document(DocumentRequest(source, False, scope=(left,)))
    assert segments == whole
    assert pending == {s.start for s in whole[1:]}

    short = "\n".join(paragraphs[1:])
    assert len(plan_document(DocumentRequest(short, False))[0]) == 1


@pytest.mark.parametrize(
    ("entries", "choice", "expected"),
    [
        pytest.param(
            [("Yangyang", "human", None), ("Yangyang", "machine", None)],
            None,
            "Yangyang",
            id="confirmed-before-machine",
        ),
        pytest.param(
            [("Nova", "machine", None), ("Nova", "human", "Sun")],
            None,
            "Nova",
            id="edited-after-machine",
        ),
        pytest.param(
            [("Sun", "machine", None), ("Nova", "human", "Sun")],
            None,
            "Nova",
            id="edit-replaces-machine",
        ),
        pytest.param(
            [
                ("Sun", "human", None),
                ("Sun", "machine", None),
                ("Nova", "human", "Sun"),
            ],
            None,
            "Nova",
            id="nearest-confirmation",
        ),
        pytest.param(
            [("Sun", "human", None), ("Nova", "human", "Sun")],
            "Moon",
            "Moon",
            id="choice-overrides-edit",
        ),
    ],
)
def test_confirmation_belongs_to_its_own_entry(entries, choice, expected):
    from wuwaterm.application import TranslationOutcome
    from wuwaterm.document_translation import UnitResult, translate_document

    line = "秧秧：你好。"
    source = (line + "\n\n") * len(entries) + "秧秧：再见。"
    step = len(line) + 2
    done = tuple(
        Done(
            i * step,
            i * step + len(line),
            f"{name}: Hello.",
            origin,
            f"{baseline}: Hello." if baseline else None,
        )
        for i, (name, origin, baseline) in enumerate(entries)
    )
    job = DocumentRequest(
        source,
        False,
        scope=((len(entries) * step, len(source)),),
        done=done,
        choices=(Choice(0, 2, "user_rendering", choice),) if choice else (),
    )
    observed = []

    async def translate(call):
        observed.extend(call.context.document_anchor.established_renderings)
        return UnitResult(TranslationOutcome("llm", "Goodbye."))

    async def run():
        async for _ in translate_document(job, translate):
            pass

    asyncio.run(run())
    assert [(pair.source, pair.target, pair.authority) for pair in observed] == [
        ("秧秧", expected, "human")
    ]


@pytest.mark.parametrize("more", [False, True])
def test_delivery_stops_before_replaying_a_trailing_gap(monkeypatch, more):
    from wuwaterm import document_translation as engine
    from wuwaterm.application import TranslationOutcome

    source = "风" * 4000
    job = DocumentRequest(
        source,
        False,
        scope=((0, 10), (3990, 4000)) if more else ((0, 10),),
        max_units=1,
    )
    visited = []
    feed = engine._History.feed

    def track(self, index, *args):
        visited.append(index)
        feed(self, index, *args)

    monkeypatch.setattr(engine._History, "feed", track)

    async def translate(call):
        return engine.UnitResult(TranslationOutcome("llm", "Wind."))

    async def run():
        return [event async for event in engine.translate_document(job, translate)]

    events = asyncio.run(run())
    assert events[-1].reason == ("unit_limit" if more else None)
    assert visited == [0]


def test_inline_zh_en_continuation_adds_space_across_draft_parts_and_resume():
    from wuwaterm.application import TranslationOutcome
    from wuwaterm.document_translation import Draft, UnitResult, translate_document

    source = "第一句。" * 450 + "第二句。" * 450 + "第三句。" * 100

    async def run(job, replies):
        it = iter(replies)
        drafts, completed = [], []

        async def translate(call):
            reply = next(it)
            if call.on_draft is not None:
                call.on_draft(reply)
            return UnitResult(TranslationOutcome("llm", reply))

        async for event in translate_document(job, translate):
            if isinstance(event, Draft):
                drafts.append((event.unit.segment.start, event.text))
            elif isinstance(event, CompletedSegment):
                completed.append((event.unit.segment, event.done))
        return drafts, completed

    job = DocumentRequest(source, False, include_drafts=True)
    drafts, completed = asyncio.run(run(job, ["First.", "Second.", "Third."]))
    assert [d.target for _, d in completed] == ["First.", " Second.", " Third."]
    assert drafts == [(s.start, d.target) for s, d in completed]
    assert "".join(d.target for _, d in completed) == "First. Second. Third."

    for cut in (1, 2):
        resumed_drafts, resumed = asyncio.run(
            run(
                replace(job, done=tuple(d for _, d in completed[:cut])),
                ["First.", "Second.", "Third."][cut:],
            )
        )
        assert resumed == completed[cut:]
        assert resumed_drafts == drafts[cut:]

    _, trailing_space = asyncio.run(
        run(
            replace(job, done=(replace(completed[0][1], target="First. "),)),
            ["Second.", "Third."],
        )
    )
    assert [d.target for _, d in trailing_space] == ["Second.", " Third."]

    # Do not insert a space across an ASCII-only cut (URL/filename) or before a closing quote.
    url = "https://wiki.example." + "com/mc"
    _, url_done = asyncio.run(
        run(
            DocumentRequest(url, False, scope=((0, 21), (21, len(url)))),
            ["https://wiki.example.", "com/mc"],
        )
    )
    assert "".join(d.target for _, d in url_done) == "https://wiki.example.com/mc"

    for open_q, close_q in (("“", "”"), ('"', '"')):
        quoted = f"他说{open_q}第一句。" + f"{close_q}第二句。"
        _, quoted_done = asyncio.run(
            run(
                DocumentRequest(quoted, False, scope=((0, 7), (7, len(quoted)))),
                ['He said "First.', '" Second.'],
            )
        )
        assert "".join(d.target for _, d in quoted_done) == 'He said "First." Second.'


def test_duplicate_choices_pick_nearest_earlier_regardless_of_order():
    from wuwaterm.application import TranslationOutcome
    from wuwaterm.document_translation import UnitResult, translate_document

    p0 = "澜声在码头。"
    p1 = "风吹过山谷。"
    p2 = "澜声敲响雾钟。"
    p3 = "澜声转身离开。"
    source = "\n\n".join((p0, p1, p2, p3))
    off0 = 0
    off2 = len(p0) + 2 + len(p1) + 2
    off3 = off2 + len(p2) + 2
    early = Choice(off0, off0 + 2, "user_rendering", "Early")
    recent = Choice(off2, off2 + 2, "user_rendering", "Recent")
    done = (
        Done(off0, off0 + len(p0), "Early at dock."),
        Done(len(p0) + 2, len(p0) + 2 + len(p1), "Wind blows."),
        Done(off2, off2 + len(p2), "Recent rings bell."),
    )
    for ordered in ((early, recent), (recent, early)):
        job = DocumentRequest(
            source,
            False,
            scope=((off3, len(source)),),
            done=done,
            choices=ordered,
        )
        observed = []

        async def translate(call):
            observed.append((call.context.document_anchor, call.context.precedents))
            return UnitResult(TranslationOutcome("llm", "Recent leaves."))

        async def run():
            async for _ in translate_document(job, translate):
                pass

        asyncio.run(run())
        anchor, precedents = observed[0]
        assert [(p.source, p.target, p.authority) for p in anchor.established_renderings] == [
            ("澜声", "Recent", "human")
        ]
        assert precedents[0].surface == "澜声" and precedents[0].rendering == "Recent"

    # When more than 12 choices exist, projection keeps the 12 nearest ones.
    many_paras = [f"名{i:02d}出现。" for i in range(15)] + ["尾段无名。"]
    many_src = "\n\n".join(many_paras)
    many_choices, many_done = [], []
    pos = 0
    for i in range(15):
        end = pos + len(many_paras[i])
        many_choices.append(Choice(pos, pos + 3, "user_rendering", f"Name{i:02d}"))
        many_done.append(Done(pos, end, f"Line {i:02d}."))
        pos = end + 2
    many_job = DocumentRequest(
        many_src,
        False,
        scope=((pos, len(many_src)),),
        done=tuple(many_done),
        choices=tuple(many_choices),
    )
    projected = []

    async def capture(call):
        projected.extend(p.target for p in call.context.document_anchor.established_renderings)
        return UnitResult(TranslationOutcome("llm", "Tail."))

    async def run_many():
        async for _ in translate_document(many_job, capture):
            pass

    asyncio.run(run_many())
    assert projected == [f"Name{i:02d}" for i in range(14, 2, -1)]


def test_middle_done_gap_replays_in_one_offload_batch():
    from wuwaterm.application import TranslationOutcome
    from wuwaterm.document_translation import UnitResult, translate_document

    paras = [f"第{i}段测试。" for i in range(52)]
    source = "\n\n".join(paras)
    done = []
    pos = len(paras[0]) + 2
    for i in range(1, 51):
        end = pos + len(paras[i])
        done.append(Done(pos, end, f"Paragraph {i}."))
        pos = end + 2
    job = DocumentRequest(
        source,
        False,
        scope=((0, len(paras[0])), (pos, len(source))),
        done=tuple(done),
    )
    offload_calls = 0

    async def offload(fn, *args):
        nonlocal offload_calls
        offload_calls += 1
        return fn(*args)

    seen_before = []

    async def translate(call):
        seen_before.append(call.context.before)
        return UnitResult(TranslationOutcome("llm", "Done."))

    async def run():
        async for _ in translate_document(job, translate, offload=offload):
            pass

    asyncio.run(run())
    assert offload_calls == 2
    assert seen_before[0] is None
    assert seen_before[1] is not None
    assert "Paragraph 49.\n\nParagraph 50." in seen_before[1].target


def test_confirmed_names_from_the_request_body_reach_a_resumed_batch():
    from pydantic import ValidationError
    from wuwaterm.application import TranslationOutcome
    from wuwaterm.document_translation import (
        BatchEnd,
        BatchGroupResult,
        UnitResult,
        translate_document,
    )
    from wuwaterm_api.schemas import DocumentTranslationRequest

    paras = ("# 港口", "澜声和顾南听见雾钟。", "雾气散开了。", "澜声穿过长廊。", "顾南停下脚步。")
    source = "\n\n".join(paras)
    at = [source.index(p) for p in paras]
    body = {
        "source": source,
        "to": "en",
        "scope": [{"start": at[3], "end": at[4]}, {"start": at[4], "end": len(source)}],
        "done": [{
            "start": at[1], "end": at[1] + len(paras[1]), "origin": "human",
            "target": "Lanshen and Gu Nan hear the Mist Bell.",
            "baseline": "Lanshen and Gunnar hear the Mist Bell.",
            "refs": [
                {"kind": "locked_term", "source": "顾南", "target": "Gu Nan"},
                {"kind": "locked_term", "source": "雾钟", "target": "Mist Bell"},
            ],
        }],
        "choices": [
            {"start": at[1], "end": at[1] + 2, "choice": "official_pair", "rendering": "Lanshen"},
            {"start": at[1] + 5, "end": at[1] + 7, "choice": "not_a_term"},
        ],
        "profiles": [{"name": "澜声", "rendering": "Lanshen", "pronoun": "she"}],
        "glossary": [{"id": "g1", "source": "长廊", "target": "corridor", "direction": "en", "kind": "preferred_term"}],
        "examples": [{"start": at[3], "end": at[3] + len(paras[3]), "source": paras[3],
                      "target": "Lanshen crosses the corridor.", "match_kind": "normalized"}],
    }

    def context(job):
        seen = []

        async def batch(call):
            seen.append(call.context)
            for i, _ in enumerate(call.units):
                yield BatchGroupResult(i, UnitResult(TranslationOutcome("llm", "Done.")))
            yield BatchEnd(len(call.units), "done")

        async def single(call):
            pytest.fail("both pending paragraphs belong to one batch")

        async def run():
            async for _ in translate_document(job, single, translate_batch=batch):
                pass

        asyncio.run(run())
        (only,) = seen
        return only

    job = DocumentTranslationRequest.model_validate(body).to_job()
    # A heading alone must survive even when the ledger has no renderings.
    heading = context(replace(job, choices=(), profiles=(), done=())).document_anchor
    assert heading.section_path == ("港口",) and not heading.established_renderings
    on = context(job)
    assert (on.before.source, on.before.target) == (paras[2], "")
    anchor = on.document_anchor
    assert anchor.section_path == ("港口",)
    assert [(p.name, p.rendering, p.pronoun) for p in anchor.entity_profiles] == [("澜声", "Lanshen", "she")]
    assert {(r.source, r.target, r.authority) for r in anchor.established_renderings} >= {
        ("澜声", "Lanshen", "human"), ("顾南", "Gu Nan", "human"), ("雾钟", "Mist Bell", "auto"),
    }
    assert [(p.surface, p.choice) for p in on.precedents] == [("澜声", "official_pair"), ("听见", "not_a_term")]
    assert [g.source for g in on.user_glossary_references] == ["长廊"]
    assert [m.source for m in on.memory_references] == [paras[3]]

    # Without document memory the history fields are refused one by one, and only names and choices are withheld.
    entry = {k: v for k, v in body["done"][0].items() if k not in ("baseline", "refs")}
    plain = {k: v for k, v in body.items() if k not in ("choices", "profiles")} | {"document_memory": False, "done": [entry]}
    off = context(DocumentTranslationRequest.model_validate(plain).to_job())
    assert off.document_anchor is None and off.precedents == () and off.before == on.before
    assert off.user_glossary_references == on.user_glossary_references
    assert off.memory_references == on.memory_references
    for extra in (
        {"choices": body["choices"]},
        {"profiles": body["profiles"]},
        {"done": [entry | {"baseline": body["done"][0]["baseline"]}]},
        {"done": [entry | {"refs": body["done"][0]["refs"]}]},
    ):
        with pytest.raises(ValidationError, match="document history requires document_memory"):
            DocumentTranslationRequest.model_validate(plain | extra)


def test_inline_continuation_preserves_words_and_closing_punctuation():
    from wuwaterm.document_translation import _inline_space
    from wuwaterm.segmentation import Segment

    segments = (Segment(0, 1, 0, 1, True), Segment(1, 2, 1, 2, False))
    for source, gap in [("AB", ""), ("风」", ""), ("风声", " ")]:
        assert _inline_space(
            DocumentRequest(source, False), segments, 1, {0: Done(0, 1, "Wind")}, "Song"
        ) == gap


def test_empty_leading_core_cannot_consume_the_next_batch_slot():
    from wuwaterm.document_translation import _select_batch
    from wuwaterm.segmentation import Segment

    segments = (Segment(0, 1, 0, 0, False), Segment(1, 2, 1, 2, False))
    assert _select_batch(
        DocumentRequest("\n风", False), segments, {0, 1}, 0, remaining_unit_limit=2
    ) == [0]
