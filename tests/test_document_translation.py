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


def test_inline_continuation_joins_across_directions_resume_and_structures(
    sample_db, monkeypatch
):
    from wuwaterm.application import DocumentStructure, TranslationOutcome
    from wuwaterm.document_translation import Draft, UnitResult, translate_document

    def assemble(source, pairs):
        return "".join(
            source[seg.start : seg.core_start]
            + text
            + source[seg.core_end : seg.end]
            for seg, text in pairs
        )

    # zh->en: >1,800-scalar single paragraph splits inline; drafts, segments,
    # resume and resubmitted spaced history all stay consistent.
    zh_source = "第一句。" * 450 + "第二句。" * 450 + "第三句。" * 100
    zh_replies = iter(["First.", "Second.", "Third."])

    async def run_zh(job, replies):
        it = iter(replies)
        drafts = []
        done_pairs = []

        async def translate(call):
            reply = next(it)
            if call.on_draft is not None:
                call.on_draft(reply)
            return UnitResult(TranslationOutcome("llm", reply))

        async for event in translate_document(job, translate):
            if isinstance(event, Draft):
                drafts.append((event.unit.segment.start, event.text))
            elif isinstance(event, CompletedSegment):
                done_pairs.append((event.unit.segment, event.done))
        return drafts, done_pairs

    zh_job = DocumentRequest(zh_source, False, include_drafts=True)
    drafts, completed = asyncio.run(run_zh(zh_job, list(zh_replies)))
    assert [d.target for _, d in completed] == ["First.", " Second.", " Third."]
    assert drafts == [(s.start, d.target) for s, d in completed]
    assert assemble(zh_source, [(s, d.target) for s, d in completed]) == (
        "First. Second. Third."
    )

    # Resuming after chunk 1 or chunk 2 with the emitted spaced targets is
    # byte-identical and never doubles spaces; a trailing space in done also
    # suppresses adding a second space.
    for cut in (1, 2):
        resumed_drafts, resumed = asyncio.run(
            run_zh(
                replace(zh_job, done=tuple(d for _, d in completed[:cut])),
                ["First.", "Second.", "Third."][cut:],
            )
        )
        assert resumed == completed[cut:]
        assert resumed_drafts == drafts[cut:]
    _, trailing_done = asyncio.run(
        run_zh(
            replace(zh_job, done=(replace(completed[0][1], target="First. "),)),
            ["Second.", "Third."],
        )
    )
    assert [d.target for _, d in trailing_done] == ["Second.", " Third."]

    # zh->en boundary punctuation: quotes, brackets, dashes, numbers, ellipses.
    def join_pair(src_a, src_b, out_a, out_b, *, to_chinese=False):
        text = src_a + src_b
        job = DocumentRequest(
            text, to_chinese, scope=((0, len(src_a)), (len(src_a), len(text)))
        )
        it = iter([out_a, out_b])

        async def translate(call):
            return UnitResult(TranslationOutcome("llm", next(it)))

        async def run():
            return [
                (e.unit.segment, e.done.target)
                async for e in translate_document(job, translate)
                if isinstance(e, CompletedSegment)
            ]

        return assemble(text, asyncio.run(run()))

    assert join_pair("甲。", "乙。", 'He said "Hi."', '"Bye."') == 'He said "Hi." "Bye."'
    assert join_pair("甲。", "乙。", "(Note)", "Next.") == "(Note) Next."
    assert join_pair("甲。", "乙。", "First.", "(Note)") == "First. (Note)"
    assert join_pair("甲……", "乙。", "Wait...", "Then.") == "Wait... Then."
    assert join_pair("甲。", "……乙。", "First.", "...Second.") == "First. ...Second."
    assert join_pair("版本3。", "200人。", "Version 3.", "200 players.") == (
        "Version 3. 200 players."
    )
    assert join_pair("甲", "乙", 'He said "', 'Hello."') == 'He said "Hello."'
    assert join_pair("甲", "乙", "Hello.", '" he said.') == 'Hello." he said.'
    assert join_pair("甲", "乙", "Jinhsi", "'s sword") == "Jinhsi's sword"
    assert join_pair("甲", "乙", "Note (", "see)") == "Note (see)"
    assert join_pair("甲", "乙", "see", ") next") == "see) next"
    assert join_pair("甲", "乙", "well-", "known") == "well-known"
    assert join_pair("甲", "乙", "wait", "—stop") == "wait—stop"
    assert join_pair("12", "34", "12", "34") == "1234"
    assert join_pair("3.", "7", "3.", "7") == "3.7"
    assert join_pair("50", "%", "50", "%") == "50%"
    assert join_pair("甲", "……", "Wait", "...") == "Wait..."

    # en->zh: single English paragraph > 1,800 scalars absorbs ASCII spaces
    # between Chinese clauses while preserving spacing around Latin/digits.
    en_a = "First sentence. " * 112
    en_b = "Second sentence. " * 20
    en_source = (en_a + en_b).rstrip()
    en_job = DocumentRequest(en_source, True, include_drafts=True)
    en_drafts, en_done = asyncio.run(run_zh(en_job, ["第一句。", "第二句。"]))
    assert len(en_done) == 2
    assert en_done[0][0].core_end == en_done[0][0].end
    assert assemble(en_source, [(s, d.target) for s, d in en_done]) == "第一句。第二句。"
    assert en_drafts == [(s.start, d.target) for s, d in en_done]
    _, en_resumed = asyncio.run(
        run_zh(replace(en_job, done=(en_done[0][1],)), ["第二句。"])
    )
    assert en_resumed == en_done[1:]

    assert join_pair("Alpha ", "Beta", "Echo", "Update", to_chinese=True) == "Echo Update"
    assert join_pair("Use ", "Echo", "使用", "Echo", to_chinese=True) == "使用 Echo"
    assert join_pair("First. ", "Echo", "第一句。", "Echo很强。", to_chinese=True) == (
        "第一句。Echo很强。"
    )

    # Protected documents: parts concatenation equals text and reassembly joins cleanly.
    import re

    enable_llm_env(monkeypatch)
    for src, to_zh, struct_at, llm_replies, expected_text in (
        (
            "第一句。" * 450 + "第二句。" * 100,
            False,
            1804,
            ["First.", "Second__TAG__end."],
            "First. Second <b>end.",
        ),
        (
            ("First sentence. " * 130 + "Second sentence.").rstrip(),
            True,
            10,
            ["第一__TAG__句。", "第二句。"],
            "第一<b>句。第二句。",
        ),
    ):
        def make_responder(replies):
            def respond(_, body, i):
                template = replies[i]
                if "__TAG__" not in template:
                    return template
                match = re.search(
                    r"__WUWA_HTML_[0-9a-f]+_\d+__",
                    body["messages"][-1]["content"],
                )
                assert match is not None
                return template.replace("__TAG__", match.group(0))

            return respond

        llm = ScriptedLlm(responder=make_responder(llm_replies))
        req = DocumentRequest(
            src, to_zh, structures=(DocumentStructure(struct_at),)
        )

        @asynccontextmanager
        async def acquire(llm=llm):
            translator = SentenceTranslator(sample_db, llm_transport=llm.transport)
            try:
                yield DocumentRuntime(build_term_service(sample_db), translator)
            finally:
                await translator.aclose()

        async def run_protected(req=req):
            return [
                ev
                async for ev in document_events(req, acquire)
                if isinstance(ev, CompletedSegment)
            ]

        segs = asyncio.run(run_protected())
        assert len(segs) == 2
        for seg in segs:
            assert seg.result.parts is not None
            assert "".join(p.text for p in seg.result.parts) == seg.done.target
        visible = [src[:struct_at], src[struct_at:]]
        edits: list[list[tuple[int, int, str]]] = [[], []]
        for seg in segs:
            for part in seg.result.parts:
                edits[part.index].append((part.lo, part.hi, part.text))
        for idx, spans in enumerate(edits):
            for lo, hi, repl in reversed(spans):
                visible[idx] = visible[idx][:lo] + repl + visible[idx][hi:]
        assert visible[0] + "<b>" + visible[1] == expected_text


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
    assert seen_before[1] is not None and seen_before[1].target.endswith(
        "Paragraph 50."
    )
