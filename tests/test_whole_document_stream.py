"""Focused tests for whole-document streaming batching, alignment, recovery and concurrency."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import aclosing, asynccontextmanager
import json
import time

import httpx

from tests._product_test_helpers import enable_llm_env
from wuwaterm.application import (
    Complete,
    CompletedSegment,
    DocumentRequest,
    DocumentRuntime,
    Done,
    Draft,
    OperationExecutionBudget,
    Unit,
    WHOLE_DOC_BATCH_CHAR_LIMIT,
    build_term_service,
    document_events,
    error_code_for_llm_reason,
)
from wuwaterm.segmentation import SEGMENT_LIMIT, segment_text
from wuwaterm.sentence import LLMTranslationError, LockedSentence, SentenceTranslator
from wuwaterm.structural_checks import StreamingGroupSplitter
from wuwaterm.translation_draft import finished_sentences


def _sse_chunk(text: str, finish: str | None = None) -> bytes:
    payload = {
        "choices": [
            {"index": 0, "delta": {"content": text} if text else {}, "finish_reason": finish}
        ]
    }
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n".encode("utf-8")


class _Stream(httpx.AsyncByteStream):
    def __init__(
        self,
        chunks: list[bytes],
        *,
        drop_after: int | None = None,
        gate: asyncio.Event | None = None,
    ) -> None:
        self._chunks = chunks
        self._drop_after = drop_after
        self._gate = gate
        self.closed = False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for idx, chunk in enumerate(self._chunks):
            if self._gate is not None and idx == 1:
                await self._gate.wait()
            yield chunk
            if self._drop_after is not None and idx + 1 >= self._drop_after:
                raise httpx.RemoteProtocolError("simulated upstream disconnect")

    async def aclose(self) -> None:
        self.closed = True


def _build_5group_doc() -> tuple[str, list[str], list[str]]:
    src_groups, tgt_groups = [], []
    for g in range(5):
        s_paras = [f"## 第{g+1}章 章节标题 {100 + g}"]
        t_paras = [f"## Chapter {g+1} Title {100 + g}"]
        for p in range(1, 9):
            s_paras.append(
                f"这是第{g+1}组第{p}段的正文内容。" + "风吹过海面与山谷，留下清晰的回声。" * 12 + "远山。"
            )
            t_paras.append(
                (f"This is group {g+1} paragraph {p} body text. " + "Wind crosses the sea and valley. " * 4).strip()
            )
        src_groups.append("\n\n".join(s_paras))
        tgt_groups.append("\n\n".join(t_paras))
    full_src = "\n\n".join(src_groups)
    segs = segment_text(full_src, limit=SEGMENT_LIMIT)
    assert len(segs) == 5 and all(full_src[s.core_start : s.core_end] == g for s, g in zip(segs, src_groups))
    return full_src, src_groups, tgt_groups


def _chunks_for(tgt_groups: list[str], indices: list[int], *, finish: str | None = "stop") -> list[bytes]:
    out: list[bytes] = []
    for pos, gi in enumerate(indices):
        lines = tgt_groups[gi].split("\n\n")
        for li, line in enumerate(lines):
            sep = "" if (finish is not None and pos == len(indices) - 1 and li == len(lines) - 1) else "\n\n"
            out.append(_sse_chunk(line + sep))
    if finish is not None:
        out.extend([_sse_chunk("", finish=finish), b"data: [DONE]\n\n"])
    return out


def test_splitter_defers_unanchored_blocks_shifts_and_isolates_content_defects():
    # Pure narrative without headings: must defer G0 until EOF, catching any shift before commit.
    g0 = "First narrative line.\n\nSecond narrative line."
    g1 = "Third narrative line.\n\nFourth narrative line."
    # Normal with blank-line collapse -> commits both at EOF; draft continues past G0 before commit.
    sp = StreamingGroupSplitter([g0, g1])
    assert sp.feed("第一行。\n第二行。\n第三行。\n第四行。\n") == []
    draft_g, draft_text = sp.current_group_draft()
    assert draft_g == 0 and draft_text.rstrip("\n") == "第一行。\n第二行。\n第三行。\n第四行。"
    assert not sp.aborted
    assert [i for i, _ in sp.finish()] == [0, 1]

    # Dropped line -> EOF rejects without committing any misaligned group.
    sp_drop = StreamingGroupSplitter([g0, g1])
    assert sp_drop.feed("第一行。\n第三行。\n第四行。\n") == []
    assert sp_drop.finish() == []
    assert sp_drop.aborted and sp_drop.committed_count == 0

    # Anchored heading + multi-line list merge trap: block-start alone must NOT confirm G0.
    s0 = "Intro line.\n\nLead in:"
    s1 = "- Item A\n- Item B\n\nClosing line."
    sp_merge = StreamingGroupSplitter([s0, s1])
    out = sp_merge.feed("引子。\n\n前导：- 项A\n- 项B\n\n结语。\n")
    assert out == [] and sp_merge.aborted and sp_merge.committed_count == 0

    # Content defect (missing number in place without shift) does NOT abort the stream.
    h0 = "## Section 1\n\nValue is 2026 here."
    h1 = "## Section 2\n\nDone."
    sp_num = StreamingGroupSplitter([h0, h1])
    committed = sp_num.feed("## 第一节\n\n此处缺少数字。\n\n## 第二节\n\n完成。\n")
    committed.extend(sp_num.finish())
    assert not sp_num.aborted and [i for i, _ in committed] == [0, 1]

    # Foreign/extra internal placeholder is rejected by BOTH splitter and LockedSentence.restore.
    tok = "__WUWA_TERM_0123456789abcdef_0001__"
    sp_ph = StreamingGroupSplitter(["甲", tok])
    assert sp_ph.feed(f"A {tok}\n{tok}\n") == []
    assert sp_ph.finish() == [] and sp_ph.aborted and sp_ph.committed_count == 0
    # Cross-group drafts never expose internal placeholders, even split across chunks.
    sp_mask = StreamingGroupSplitter(["First line.", f"Second {tok} line."])
    assert sp_mask.feed("第一行。\n第二行。__WU") == []
    assert finished_sentences(sp_mask.current_group_draft()[1]) == "第一行。\n第二行。"
    assert sp_mask.feed(f"{tok[4:]}后续。\n") == []
    assert finished_sentences(sp_mask.current_group_draft()[1]) == "第一行。\n第二行。"
    try:
        LockedSentence("甲", (), ()).restore(f"A {tok}", to_en=True)
        raise AssertionError("expected foreign placeholder rejection")
    except LLMTranslationError as exc:
        assert exc.reason == "invalid_response" and exc.diagnostic.detail == "duplicate_placeholder"


def test_whole_document_stream_normal_drop_truncation_disconnect_misalign_and_limits(
    sample_db, monkeypatch
):
    enable_llm_env(monkeypatch)
    full_src, src_groups, tgt_groups = _build_5group_doc()
    service = build_term_service(sample_db)

    async def drive(handler, request: DocumentRequest, *, stop_after: int | None = None):
        tr = SentenceTranslator(
            sample_db, service=service, llm_transport=httpx.MockTransport(handler), llm_max_concurrency=2
        )

        @asynccontextmanager
        async def acquire():
            yield DocumentRuntime(service, tr)

        landed: list[Done] = []
        complete: Complete | None = None
        try:
            async with aclosing(document_events(request, acquire)) as events:
                async for ev in events:
                    if isinstance(ev, CompletedSegment):
                        landed.append(ev.done)
                        if stop_after is not None and len(landed) >= stop_after:
                            break
                    elif isinstance(ev, Complete):
                        complete = ev
        finally:
            await tr.aclose()
        return landed, complete

    async def scenario():
        # 1. Normal: 5 groups in 1 streaming call.
        calls, streams = [], []

        def h_ok(req):
            calls.append(json.loads(req.content)["messages"][-1]["content"])
            s = _Stream(_chunks_for(tgt_groups, [0, 1, 2, 3, 4]))
            streams.append(s)
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=s)

        landed, comp = await drive(h_ok, DocumentRequest(full_src, False, include_drafts=True))
        assert [d.target for d in landed] == tgt_groups and len(calls) == 1 and comp.model_calls == 1
        assert streams[0].closed

        # 2. Upstream disconnect after k=2 -> surfaces Complete(error) preserving G0..G1;
        #    resuming with done=(G0, G1) starts from G2 without resending G0..G1.
        calls, streams = [], []

        def h_drop(req):
            txt = json.loads(req.content)["messages"][-1]["content"]
            calls.append(txt)
            if len(calls) == 1:
                s = _Stream(_chunks_for(tgt_groups, [0, 1, 2, 3, 4]), drop_after=9 + 9 + 2)
            else:
                assert src_groups[0] not in txt and src_groups[1] not in txt and txt.startswith(src_groups[2])
                s = _Stream(_chunks_for(tgt_groups, [2, 3, 4]))
            streams.append(s)
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=s)

        part1, comp1 = await drive(h_drop, DocumentRequest(full_src, False))
        assert [d.target for d in part1] == tgt_groups[:2] and len(calls) == 1
        assert comp1 is not None and comp1.reason == "error" and comp1.error is not None
        assert comp1.error.llm_failure is not None and comp1.error.llm_failure.reason == "request"
        assert streams[0].closed
        part2, comp2 = await drive(h_drop, DocumentRequest(full_src, False, done=tuple(part1)))
        assert [d.target for d in (*part1, *part2)] == tgt_groups and len(calls) == 2 and comp2.reason is None
        assert all(s.closed for s in streams)

        # 3. finish_reason=length after k=2 -> resumes from G2 without resending G0..G1.
        calls, streams = [], []

        def h_trunc(req):
            txt = json.loads(req.content)["messages"][-1]["content"]
            calls.append(txt)
            if len(calls) == 1:
                g2 = tgt_groups[2].split("\n\n")
                chunks = _chunks_for(tgt_groups, [0, 1], finish=None) + [
                    _sse_chunk(g2[0] + "\n\n"), _sse_chunk(g2[1] + "\n\n"),
                    _sse_chunk("", finish="length"), b"data: [DONE]\n\n",
                ]
                s = _Stream(chunks)
            else:
                assert src_groups[0] not in txt and src_groups[1] not in txt and txt.startswith(src_groups[2])
                s = _Stream(_chunks_for(tgt_groups, [2, 3, 4]))
            streams.append(s)
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=s)

        landed, comp = await drive(h_trunc, DocumentRequest(full_src, False))
        assert [d.target for d in landed] == tgt_groups and len(calls) == 2 and all(s.closed for s in streams)

        # 4. Client disconnect after k=2 -> closes upstream immediately; resume starts from G2.
        calls, streams = [], []

        def h_disc(req):
            txt = json.loads(req.content)["messages"][-1]["content"]
            calls.append(txt)
            if len(calls) == 1:
                s = _Stream(_chunks_for(tgt_groups, [0, 1, 2, 3, 4]))
            else:
                assert src_groups[0] not in txt and src_groups[1] not in txt and txt.startswith(src_groups[2])
                s = _Stream(_chunks_for(tgt_groups, [2, 3, 4]))
            streams.append(s)
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=s)

        part1, _ = await drive(h_disc, DocumentRequest(full_src, False), stop_after=2)
        assert len(part1) == 2 and streams[0].closed
        part2, comp = await drive(h_disc, DocumentRequest(full_src, False, done=tuple(part1)))
        assert [d.target for d in (*part1, *part2)] == tgt_groups and len(calls) == 2

        # 5. Misalignment at G2 -> closes upstream, G2 single-group fallback, G3..G4 batch resume.
        calls, streams = [], []

        def h_misalign(req):
            txt = json.loads(req.content)["messages"][-1]["content"]
            calls.append(txt)
            if len(calls) == 1:
                g2 = tgt_groups[2].split("\n\n")
                chunks = _chunks_for(tgt_groups, [0, 1], finish=None) + [
                    _sse_chunk(line + "\n\n") for line in (g2[:2] + g2[3:])
                ] + _chunks_for(tgt_groups, [3, 4])
                s = _Stream(chunks)
                streams.append(s)
                return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=s)
            if len(calls) == 2:
                assert txt == src_groups[2]
                return httpx.Response(200, json={"choices": [{"message": {"content": tgt_groups[2]}, "finish_reason": "stop"}]})
            assert txt.startswith(src_groups[3]) and src_groups[0] not in txt
            s = _Stream(_chunks_for(tgt_groups, [3, 4]))
            streams.append(s)
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=s)

        landed, comp = await drive(h_misalign, DocumentRequest(full_src, False))
        assert [d.target for d in landed] == tgt_groups and len(calls) == 3 and all(s.closed for s in streams)

        # 6. max_units=1 preserves single-unit call; >11,000 chars splits into 2 batches.
        single_calls = []

        def h_single(req):
            single_calls.append(json.loads(req.content)["messages"][-1]["content"])
            return httpx.Response(200, json={"choices": [{"message": {"content": tgt_groups[0]}, "finish_reason": "stop"}]})

        landed, comp = await drive(h_single, DocumentRequest(full_src, False, max_units=1))
        assert len(landed) == 1 and single_calls == [src_groups[0]] and comp.reason == "unit_limit"

        big_src = "\n\n".join(src_groups + [src_groups[0].replace("100", "105"), src_groups[1].replace("101", "106")])
        assert len(big_src) > WHOLE_DOC_BATCH_CHAR_LIMIT
        big_calls = []

        def h_big(req):
            body = json.loads(req.content)
            txt = body["messages"][-1]["content"]
            big_calls.append(len(txt))
            assert len(txt) <= WHOLE_DOC_BATCH_CHAR_LIMIT
            if body.get("stream"):
                s = _Stream([_sse_chunk(txt), _sse_chunk("", finish="stop"), b"data: [DONE]\n\n"])
                return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=s)
            return httpx.Response(200, json={"choices": [{"message": {"content": txt}, "finish_reason": "stop"}]})

        landed, comp = await drive(h_big, DocumentRequest(big_src, False))
        assert len(landed) == 7 and len(big_calls) == 2 and comp.reason is None

    try:
        asyncio.run(scenario())
    finally:
        service.close()


def test_long_streams_reserve_slot_for_short_requests(sample_db, monkeypatch):
    enable_llm_env(monkeypatch)
    full_src, src_groups, tgt_groups = _build_5group_doc()
    src2 = "\n\n".join(src_groups[:2])
    service = build_term_service(sample_db)

    async def scenario():
        release = asyncio.Event()
        long_started = asyncio.Event()

        def handler(req):
            txt = json.loads(req.content)["messages"][-1]["content"]
            if len(txt) > 500:
                long_started.set()
                return httpx.Response(
                    200,
                    headers={"content-type": "text/event-stream"},
                    stream=_Stream(_chunks_for(tgt_groups, [0, 1]), gate=release),
                )
            return httpx.Response(
                200,
                json={"choices": [{"message": {"content": "Short ok."}, "finish_reason": "stop"}]},
            )

        tr = SentenceTranslator(
            sample_db, service=service, llm_transport=httpx.MockTransport(handler), llm_max_concurrency=2
        )

        @asynccontextmanager
        async def acquire():
            yield DocumentRuntime(service, tr)

        async def run_long():
            async with aclosing(document_events(DocumentRequest(src2, False), acquire)) as evs:
                async for _ in evs:
                    pass

        t1 = asyncio.create_task(run_long())
        t2 = asyncio.create_task(run_long())
        await asyncio.wait_for(long_started.wait(), timeout=2.0)
        await asyncio.sleep(0.02)

        t0 = time.monotonic()
        answer = await asyncio.wait_for(tr.translate_async("你好", to_chinese=False), timeout=1.0)
        elapsed = time.monotonic() - t0
        assert answer == "Short ok." and elapsed < 0.5

        release.set()
        await asyncio.gather(t1, t2)
        await tr.aclose()

    try:
        asyncio.run(scenario())
    finally:
        service.close()


def test_timeout_during_group_repair_and_slow_client_slot_release(sample_db, monkeypatch):
    enable_llm_env(monkeypatch)
    full_src, src_groups, tgt_groups = _build_5group_doc()
    service = build_term_service(sample_db)

    async def scenario():
        # 1. Timeout expires during single-group repair (while batch stream is still open)
        #    -> reports timeout (not CancelledError) while preserving already-committed G0.
        g0_src = ("## Section 1: Detailed Overview\n\n" + "First section narrative text. " * 58).strip()
        g1_src = ("## Section 2: Detailed Overview\n\n<b>5-Star</b> Resonator. " + "Second section text. " * 82).strip()
        g2_src = ("## Section 3: Detailed Overview\n\n" + "Third section narrative text. " * 58).strip()
        doc_src = g0_src + "\n\n" + g1_src + "\n\n" + g2_src
        segs = segment_text(doc_src, limit=SEGMENT_LIMIT)
        assert [doc_src[s.core_start : s.core_end] for s in segs] == [g0_src, g1_src, g2_src]

        repair_started = asyncio.Event()
        hold_g2 = asyncio.Event()
        call_count = 0

        async def h_timeout_repair(req):
            nonlocal call_count
            call_count += 1
            body = json.loads(req.content)
            if call_count == 1 and body.get("stream"):
                # G0 valid; G1 drops paired <b>...</b> tag so post-verify repair runs
                # while G2 is still streaming and the stream's timeout expires.
                chunks = [
                    _sse_chunk(
                        "## 第一节\n\n第一节正文。\n\n"
                        "## 第二节\n\n5星共鸣者。第二节正文。\n\n"
                        "## 第三节\n\n第三节首行。\n\n"
                    ),
                    _sse_chunk("第三节尾行。"),
                    _sse_chunk("", finish="stop"),
                    b"data: [DONE]\n\n",
                ]
                return httpx.Response(
                    200,
                    headers={"content-type": "text/event-stream"},
                    stream=_Stream(chunks, gate=hold_g2),
                )
            repair_started.set()
            await asyncio.sleep(0.05)
            raise httpx.ReadTimeout("simulated repair timeout")

        tr1 = SentenceTranslator(
            sample_db,
            service=service,
            llm_transport=httpx.MockTransport(h_timeout_repair),
            llm_max_concurrency=2,
            llm_timeout_seconds=0.2,
        )

        @asynccontextmanager
        async def acquire1():
            yield DocumentRuntime(service, tr1)

        landed: list[Done] = []
        complete: Complete | None = None
        budget = OperationExecutionBudget.for_segments(3, timeout_seconds=30.0)
        try:
            async with aclosing(
                document_events(
                    DocumentRequest(doc_src, to_chinese=True),
                    acquire1,
                    execution_budget=budget,
                )
            ) as evs:
                async for ev in evs:
                    if isinstance(ev, CompletedSegment):
                        landed.append(ev.done)
                    elif isinstance(ev, Complete):
                        complete = ev
        finally:
            hold_g2.set()
            await tr1.aclose()

        assert repair_started.is_set()
        assert len(landed) == 1 and landed[0].start == segs[0].start
        assert complete is not None and complete.reason == "error"
        assert complete.error is not None
        assert complete.error.error_code == error_code_for_llm_reason("timeout")
        assert complete.error.llm_failure is not None and complete.error.llm_failure.reason == "timeout"

        # 2. Slow client with drafts: never receives stale Unit/Draft for a completed group,
        #    and when paused after G0 the model stream finishes and immediately releases
        #    LLM slots, long-stream slot, and runtime lease.
        active_leases = 0
        streams: list[_Stream] = []

        def h_fast(req):
            s = _Stream(_chunks_for(tgt_groups, [0, 1, 2, 3, 4]))
            streams.append(s)
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=s)

        tr2 = SentenceTranslator(
            sample_db,
            service=service,
            llm_transport=httpx.MockTransport(h_fast),
            llm_max_concurrency=2,
        )

        @asynccontextmanager
        async def acquire2():
            nonlocal active_leases
            active_leases += 1
            try:
                yield DocumentRuntime(service, tr2)
            finally:
                active_leases -= 1

        completed_indices: set[int] = set()
        try:
            async with aclosing(
                document_events(DocumentRequest(full_src, False, include_drafts=True), acquire2)
            ) as evs:
                async for ev in evs:
                    if isinstance(ev, (Unit, Draft)):
                        idx = ev.index if isinstance(ev, Unit) else ev.unit.index
                        assert idx not in completed_indices
                    elif isinstance(ev, CompletedSegment):
                        completed_indices.add(ev.unit.index)
                        if len(completed_indices) == 1:
                            # Stop reading briefly without closing generator yet.
                            await asyncio.sleep(0.05)
                            assert streams[0].closed
                            assert active_leases == 0
                            assert tr2._current_llm_slots()._value == 2
                            assert tr2._current_long_stream_slots()._value == 1
        finally:
            await tr2.aclose()
        assert completed_indices == {0, 1, 2, 3, 4}

        # 3. Per-group prompt_references and group_locked.references never leak across groups.
        #    sample_db has distinct entries we can place exclusively in G0 vs G1.
        entries = list(service.snapshot().entries)
        pair0, pair1 = entries[0], entries[1]
        p0_src = f"## 第一节\n\n{pair0.zh}。" + "风吹过山谷留下回声。" * 160
        p1_src = f"## 第二节\n\n{pair1.zh}。" + "夜色落在海岸与灯塔。" * 160
        ref_doc = p0_src + "\n\n" + p1_src
        ref_segs = segment_text(ref_doc, limit=SEGMENT_LIMIT)
        assert len(ref_segs) == 2

        def h_refs(req):
            s = _Stream([
                _sse_chunk(f"## Section 1\n\n{pair0.en}.\n\n## Section 2\n\n{pair1.en}."),
                _sse_chunk("", finish="stop"),
                b"data: [DONE]\n\n",
            ])
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=s)

        tr3 = SentenceTranslator(
            sample_db, service=service, llm_transport=httpx.MockTransport(h_refs), llm_max_concurrency=2
        )

        @asynccontextmanager
        async def acquire3():
            yield DocumentRuntime(service, tr3)

        prep_ref = tr3.prepare_batch_request(
            [ref_doc[ref_segs[0].core_start : ref_segs[0].core_end], ref_doc[ref_segs[1].core_start : ref_segs[1].core_end]],
            ref_doc,
            to_chinese=False,
        )
        assert pair1.zh not in {r.source for r in prep_ref.units[0].locked.references}
        assert pair0.zh not in {r.source for r in prep_ref.units[1].locked.references}

        ref_events: list[CompletedSegment] = []
        try:
            async with aclosing(
                document_events(
                    DocumentRequest(ref_doc, False, include_prompt_references=True), acquire3
                )
            ) as evs:
                async for ev in evs:
                    if isinstance(ev, CompletedSegment):
                        ref_events.append(ev)
        finally:
            await tr3.aclose()
        assert len(ref_events) == 2
        g0_ref_sources = {item["source"] for item in (ref_events[0].result.prompt_references or {}).get("items", ())}
        g1_ref_sources = {item["source"] for item in (ref_events[1].result.prompt_references or {}).get("items", ())}
        assert pair1.zh not in g0_ref_sources
        assert pair0.zh not in g1_ref_sources

        # 4. Cooperative budget.cancel() during batch streaming returns Complete(error, cancelled)
        #    instead of leaking an uncaught LLMTranslationError.
        cancel_budget = OperationExecutionBudget.for_segments(5, timeout_seconds=30.0)
        tr4 = SentenceTranslator(
            sample_db, service=service, llm_transport=httpx.MockTransport(h_fast), llm_max_concurrency=2
        )

        @asynccontextmanager
        async def acquire4():
            yield DocumentRuntime(service, tr4)

        cancel_complete: Complete | None = None
        try:
            async with aclosing(
                document_events(DocumentRequest(full_src, False), acquire4, execution_budget=cancel_budget)
            ) as evs:
                async for ev in evs:
                    if isinstance(ev, Unit):
                        cancel_budget.cancel("user_stop")
                    elif isinstance(ev, Complete):
                        cancel_complete = ev
        finally:
            await tr4.aclose()
        assert cancel_complete is not None and cancel_complete.reason == "error"
        assert cancel_complete.error is not None and cancel_complete.error.llm_failure is not None
        assert cancel_complete.error.llm_failure.reason == "cancelled"

        # 5. Cancelling while prepare_batch_request is offloaded in a worker thread
        #    keeps the runtime lease alive until the thread exits, and releases it after.
        import threading

        entered_prepare = threading.Event()
        release_prepare = threading.Event()
        lease_closed_while_preparing = False
        prep_leases = 0
        tr5 = SentenceTranslator(
            sample_db, service=service, llm_transport=httpx.MockTransport(h_fast), llm_max_concurrency=2
        )
        orig_prepare = tr5.prepare_batch_request

        def slow_prepare(*args, **kwargs):
            nonlocal lease_closed_while_preparing
            entered_prepare.set()
            release_prepare.wait(timeout=2.0)
            if prep_leases <= 0:
                lease_closed_while_preparing = True
            return orig_prepare(*args, **kwargs)

        tr5.prepare_batch_request = slow_prepare  # type: ignore[method-assign]

        @asynccontextmanager
        async def acquire5():
            nonlocal prep_leases
            prep_leases += 1
            try:
                yield DocumentRuntime(service, tr5)
            finally:
                prep_leases -= 1

        async def _run_prep_cancel() -> None:
            async with aclosing(
                document_events(
                    DocumentRequest(full_src, False), acquire5, offload=asyncio.to_thread
                )
            ) as evs:
                async for _ in evs:
                    pass

        prep_task = asyncio.create_task(_run_prep_cancel())
        try:
            await asyncio.to_thread(entered_prepare.wait, 2.0)
            assert entered_prepare.is_set()
            prep_task.cancel()
            await asyncio.sleep(0.03)
            # Worker thread is still running, so the runtime lease must still be held.
            assert prep_leases == 1
            release_prepare.set()
            was_cancelled = False
            try:
                await prep_task
            except asyncio.CancelledError:
                was_cancelled = True
            assert was_cancelled
            assert not lease_closed_while_preparing
            assert prep_leases == 0
        finally:
            release_prepare.set()
            await tr5.aclose()

        # 6. AnyIO cancellation during run_offloaded does not busy-spin asyncio.shield,
        #    and worker ValueError during Task.cancel() never masks CancelledError.
        import time as _time
        import anyio
        from wuwaterm.sentence import run_offloaded

        orig_shield = asyncio.shield
        shield_calls = 0

        def _counting_shield(fut):
            nonlocal shield_calls
            shield_calls += 1
            return orig_shield(fut)

        asyncio.shield = _counting_shield  # type: ignore[assignment]
        cpu_before = _time.process_time()
        try:
            with anyio.move_on_after(0.01) as cancel_scope:
                await run_offloaded(asyncio.to_thread, _time.sleep, 0.08)
        finally:
            asyncio.shield = orig_shield  # type: ignore[assignment]
        assert cancel_scope.cancelled_caught
        assert shield_calls <= 6, f"busy-spun shield {shield_calls} times"
        assert _time.process_time() - cpu_before < 0.05

        def _raise_after_delay() -> None:
            _time.sleep(0.03)
            raise ValueError("worker failure during cancel")

        boom_task = asyncio.create_task(run_offloaded(asyncio.to_thread, _raise_after_delay))
        await asyncio.sleep(0.005)
        boom_task.cancel()
        got_cancel = False
        try:
            await boom_task
        except asyncio.CancelledError:
            got_cancel = True
        assert got_cancel

        # 6b. During normal cleanup in await_shielded, 1x or 2x outer Task.cancel()
        #     (and outer AnyIO cancel) must re-raise CancelledError after subtask finishes,
        #     while a subtask's own cancellation/error without outer cancel stays absorbed.
        from wuwaterm.sentence import await_shielded

        for cancel_count in (1, 2):
            gate = asyncio.Event()
            finished_sub = False

            async def _sub_wait() -> None:
                nonlocal finished_sub
                await gate.wait()
                finished_sub = True

            sub = asyncio.create_task(_sub_wait())
            cleanup = asyncio.create_task(await_shielded(sub))
            await asyncio.sleep(0.005)
            for _ in range(cancel_count):
                cleanup.cancel()
                await asyncio.sleep(0.005)
            assert not cleanup.done()
            gate.set()
            got_cleanup_cancel = False
            try:
                await cleanup
            except asyncio.CancelledError:
                got_cleanup_cancel = True
            assert got_cleanup_cancel and finished_sub

        # Subtask cancelled on its own (no outer cancel) does not raise from await_shielded.
        own_sub = asyncio.create_task(asyncio.sleep(10))
        own_sub.cancel()
        await await_shielded(own_sub)

        # 7. Batch KB candidate matched_source_spans are shifted to batch coordinates
        #    (so group 1's leading span is not covered by group 0's leading lock)
        #    while each unit keeps its own group-local spans.
        from wuwaterm.domain_knowledge import DomainKnowledgeCandidate
        from wuwaterm.knowledge_runtime import DomainKnowledgeCandidatesResult

        en_g0 = f"{pair0.en} leads the team." + " Calm wind crosses the valley." * 30
        en_g1 = "Valkyrie arrives at dawn." + " Quiet waves meet the shore." * 30
        en_batch = en_g0 + "\n\n" + en_g1
        g1_cand = DomainKnowledgeCandidate(
            entity_id="ent:valkyrie",
            source_surface="Valkyrie",
            zh="瓦尔基里",
            en="Valkyrie",
            entity_type="resonator",
            trust_tier="official_authoritative",
            retrieval_channel="lexical_alias",
            score=1.0,
            matched_source_spans=((0, len("Valkyrie")),),
            evidence_tier="exact_surface",
            matched_char_len=len("Valkyrie"),
            matched_probe_count=1,
        )
        tr6 = SentenceTranslator(
            sample_db, service=service, llm_transport=httpx.MockTransport(h_fast), llm_max_concurrency=2
        )

        def _fake_kb(text, **kwargs):
            if text.startswith("Valkyrie"):
                return DomainKnowledgeCandidatesResult(candidates=(g1_cand,), knowledge_revision="rev-kb")
            return DomainKnowledgeCandidatesResult()

        tr6.retrieve_domain_knowledge_with_revision = _fake_kb  # type: ignore[method-assign]
        try:
            prep_kb = tr6.prepare_batch_request((en_g0, en_g1), en_batch, to_chinese=True)
            assert "Valkyrie=瓦尔基里" in prep_kb.spec.system_prompt
            assert prep_kb.units[1].kb_result.candidates[0].matched_source_spans == ((0, len("Valkyrie")),)
            assert any(i.kind == "domain_knowledge" and i.source == "Valkyrie" for i in prep_kb.group_prompt_references[1].items)
            assert not any(i.kind == "domain_knowledge" and i.source == "Valkyrie" for i in prep_kb.group_prompt_references[0].items)
        finally:
            await tr6.aclose()

        # 8. memory_reference examples are isolated by original segment span and
        #    intersected with what the batch actually sent.
        from wuwaterm.application import Example

        ex0 = Example(ref_segs[0].start, ref_segs[0].end, "甲段例句", "Group 0 example", "similar")
        ex1 = Example(ref_segs[1].start, ref_segs[1].end, "乙段例句", "Group 1 example", "similar")
        tr7 = SentenceTranslator(
            sample_db, service=service, llm_transport=httpx.MockTransport(h_refs), llm_max_concurrency=2
        )

        @asynccontextmanager
        async def acquire7():
            yield DocumentRuntime(service, tr7)

        mem_events: list[CompletedSegment] = []
        try:
            async with aclosing(
                document_events(
                    DocumentRequest(
                        ref_doc, False, include_prompt_references=True, examples=(ex0, ex1)
                    ),
                    acquire7,
                )
            ) as evs:
                async for ev in evs:
                    if isinstance(ev, CompletedSegment):
                        mem_events.append(ev)
        finally:
            await tr7.aclose()
        assert len(mem_events) == 2
        g0_mems = {
            item["source"]
            for item in (mem_events[0].result.prompt_references or {}).get("items", ())
            if item["kind"] == "memory_reference"
        }
        g1_mems = {
            item["source"]
            for item in (mem_events[1].result.prompt_references or {}).get("items", ())
            if item["kind"] == "memory_reference"
        }
        assert g0_mems == {"甲段例句"}
        assert g1_mems == {"乙段例句"}

    try:
        asyncio.run(scenario())
    finally:
        service.close()


def test_batch_keeps_lowercase_ordinary_word_demoted_when_other_group_is_capitalized(
    sample_db, monkeypatch
) -> None:
    """Capitalized proper-noun match in one group must not promote a lowercase
    reference_only occurrence in another group out of the Extra tier."""
    from wuwaterm.knowledge_runtime import DomainKnowledgeCandidatesResult
    from wuwaterm.sentence import _PreparedUnit
    from wuwaterm.term_preparation import TermOccurrence, TermReference

    enable_llm_env(monkeypatch)
    import wuwaterm.translation_draft as _td
    monkeypatch.setattr(_td, "DRAFT_INTERVAL_SECONDS", 0.0)
    service = build_term_service(sample_db)
    tr = SentenceTranslator(sample_db, service=service)
    try:
        g0 = "Enter the Tower ahead."
        g1 = "A lone tower stood nearby."
        g2 = "Another tower fell later."
        full = f"{g0}\n\n{g1}\n\n{g2}"
        r0 = TermReference(
            source="Tower",
            zh="逆境之塔",
            en="Tower",
            category="landmark",
            occurrences=(TermOccurrence(10, 15, "Tower", 0, 10, 15),),
            origin="dictionary",
            reason="reference_only",
        )
        r1 = TermReference(
            source="Tower",
            zh="逆境之塔",
            en="Tower",
            category="landmark",
            occurrences=(TermOccurrence(7, 12, "tower", 0, 7, 12),),
            origin="dictionary",
            reason="reference_only",
        )
        empty_kb = DomainKnowledgeCandidatesResult()

        def fake_prepare_unit(text, **kwargs):
            refs = (r0,) if text == g0 else ((r1,) if text == g1 else ())
            locked = LockedSentence(text, (), refs)
            ev = tr._assemble_request_evidence(
                source_text=text,
                prepared_text=text,
                locked=locked,
                to_chinese=True,
                context=None,
                kb_candidates=(),
                structured_facts=(),
                single_newline_paragraphs=False,
            )
            return _PreparedUnit(text, locked, empty_kb, ev)

        monkeypatch.setattr(tr, "_prepare_unit", fake_prepare_unit)
        prep = tr.prepare_batch_request((g0, g1, g2), full, to_chinese=True)
        sys_msg = prep.spec.messages[0]["content"]
        dict_section, sep, extra_section = sys_msg.partition("Extra game terms (reference only):")
        assert sep
        assert "Tower = 逆境之塔" in dict_section
        assert "tower = 逆境之塔" not in dict_section
        assert "tower = 逆境之塔 (landmark) — ONLY at:" in extra_section
        assert "NOT at:" in extra_section and "other 「tower」 fell" in extra_section
        assert {i.source for i in prep.group_prompt_references[0].items} == {"Tower"}
        assert {i.source for i in prep.group_prompt_references[1].items} == {"tower"}
        assert prep.group_prompt_references[2].items == ()
    finally:
        service.close()


def test_batch_misalign_and_fallback_failure_emits_error_terminal_event(
    sample_db, monkeypatch
) -> None:
    """When whole-batch output misaligns and single-unit fallback also fails,
    Core must emit Complete(reason='error') with error_code, never silent done."""
    enable_llm_env(monkeypatch)
    import wuwaterm.translation_draft as _td
    monkeypatch.setattr(_td, "DRAFT_INTERVAL_SECONDS", 0.0)
    service = build_term_service(sample_db)
    doc = ("# 第一章\n" + "潮水拍打着石阶。" * 180) + "\n\n" + ("# 第二章\n" + "灯塔亮起微光。" * 180)
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            # Whole-batch call returns only 1 line -> misaligned, triggers fallback.
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                stream=_Stream([_sse_chunk("# Chapter 1\n"), _sse_chunk("", finish="stop"), b"data: [DONE]\n\n"]),
            )
        # Single-unit fallback fails with 503.
        return httpx.Response(503, json={"error": {"message": "upstream down"}})

    async def run() -> list[object]:
        tr = SentenceTranslator(
            sample_db, service=service, llm_transport=httpx.MockTransport(handler), llm_max_concurrency=2
        )

        @asynccontextmanager
        async def acquire():
            yield DocumentRuntime(service, tr)

        events: list[object] = []
        try:
            async with aclosing(document_events(DocumentRequest(doc, False), acquire)) as stream:
                async for ev in stream:
                    events.append(ev)
        finally:
            await tr.aclose()
        return events

    try:
        events = asyncio.run(run())
    finally:
        service.close()

    assert calls == 2
    assert isinstance(events[-1], Complete)
    assert events[-1].reason == "error"
    assert events[-1].error is not None
    assert events[-1].error.error_code == "llm_unavailable"


def test_zh_en_batch_finalize_repairs_official_name_moved_outside_paired_tag(
    sample_db, monkeypatch
) -> None:
    """In ZH->EN whole-batch finalize, moving an official name outside a paired
    inline tag must still trigger tag_binding repair."""
    from tests._product_test_helpers import ScriptedLlm

    enable_llm_env(monkeypatch)
    import wuwaterm.translation_draft as _td
    monkeypatch.setattr(_td, "DRAFT_INTERVAL_SECONDS", 0.0)
    service = build_term_service(sample_db)
    g0 = "<b>今汐</b>登场了。"
    g1 = "<i>夜色</i>渐渐降临。"
    llm = ScriptedLlm("<b>Jinhsi</b> arrived.")
    tr = SentenceTranslator(sample_db, service=service, llm_transport=llm.transport)
    try:
        prep = tr.prepare_batch_request([g0, g1], f"{g0}\n\n{g1}", to_chinese=False)
        phs = [lk[0] for lk in prep.units[0].locked.locks]
        raw_bad = f"{' '.join(phs)} <b>arrived</b>." if phs else "Jinhsi <b>arrived</b>."
        finalized = asyncio.run(
            tr.finalize_batch_group(
                prep, 0, raw_bad,
                to_chinese=False, context=None,
                execution_budget=None, before_llm_call=None, llm_config=None,
            )
        )
        assert llm.calls == 1
        assert finalized == "<b>Jinhsi</b> arrived."
    finally:
        asyncio.run(tr.aclose())
        service.close()


def test_structured_batch_streams_mixed_groups_no_draft_leak_and_isolates_group_retry(
    sample_db, monkeypatch
) -> None:
    """Structured long documents batch in one stream, never leak internal placeholders
    in Draft events, tolerate intra-group tag newlines/moves, restore cross-group tags,
    and retry/fallback only a group whose structure broke."""
    import json as _json
    import re as _re
    from wuwaterm.document_translation import (
        DocumentStructure,
        WHOLE_DOC_BATCH_MAX_STRUCTURES,
        _select_batch,
        plan_document,
    )

    enable_llm_env(monkeypatch)
    import wuwaterm.translation_draft as _td
    monkeypatch.setattr(_td, "DRAFT_INTERVAL_SECONDS", 0.0)
    service = build_term_service(sample_db)
    # 3 groups (~1850 chars each):
    # G0: opening <b> + two lines with inline <i>...</i> (2+ structures)
    # G1: plain text (0 structures, inside cross-group <b>...</b>)
    # G2: inline <a>...</a> + closing </b> (3 structures)
    g0_a, g0_b = "第一章说明。" + "潮水拍打石阶。" * 100, "斜体提示。" + "微风拂过海岸。" * 100
    g1 = "# 第二章\n中间纯文本段落。" + "远处的灯塔持续闪耀。" * 140
    g2 = "# 第三章\n详情见公告链接。" + "群山在夜幕中静立。" * 140
    source = f"{g0_a}\n{g0_b}\n\n{g1}\n\n{g2}"
    g0_end = len(g0_a) + 1 + len(g0_b)
    g2_start = g0_end + 2 + len(g1) + 2 + len("# 第三章\n")
    # Structures: <b> at 0, <i> at len(g0_a)+1, </i> at len(g0_a)+6, <a> at g2_start, </a> at g2_start+4, </b> at end
    tags = ("<b>", "<i>", "</i>", '<a href="https://example.invalid">', "</a>", "</b>")
    structs = (
        DocumentStructure(0),
        DocumentStructure(len(g0_a) + 1),
        DocumentStructure(len(g0_a) + 6),
        DocumentStructure(g2_start),
        DocumentStructure(g2_start + 4),
        DocumentStructure(len(source)),
    )
    ph_re = _re.compile(r"__WUWA_HTML_[0-9a-f]{16}_[0-9]{4,}__")

    class _YieldStream(httpx.AsyncByteStream):
        def __init__(self, chunks: list[bytes]) -> None:
            self._chunks = chunks

        async def __aiter__(self):
            for chunk in self._chunks:
                yield chunk
                await asyncio.sleep(0)

    def _run_case(corrupt_g2_mode: str, *, fallback_to_plain: bool = False):
        calls: list[dict[str, object]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            body = _json.loads(request.content.decode("utf-8"))
            calls.append(body)
            user_msg = body["messages"][-1]["content"]
            if len(calls) == 1:
                phs = ph_re.findall(user_msg)
                assert len(phs) == 6 and len(set(phs)) == 6
                # G0: tag on its own newline + inline tag moved to adjacent line inside G0
                if corrupt_g2_mode == "lower_draft":
                    t_g0 = f"Chapter 1 lead. {phs[1].lower()} note.\n{phs[0]}Italic{phs[2]} tip."
                    t_g1 = f"# Chapter 2\nMiddle plain {phs[3].lower()} leaked."
                    t_g2 = f"# Chapter 3\n{phs[3]}Notice{phs[4]} link.{phs[5]}"
                else:
                    t_g0 = f"{phs[0]}\nChapter 1 {phs[1]}note.\nItalic{phs[2]} tip."
                    t_g1 = "# Chapter 2\nMiddle plain paragraph streaming visible preview text cleanly."
                    if corrupt_g2_mode == "ok":
                        t_g2 = f"# Chapter 3\n{phs[3]}Notice{phs[4]} link.{phs[5]}"
                    elif corrupt_g2_mode == "plain_leak":
                        t_g1 = "# Chapter 2\nMiddle plain __WUWA_HTML_deadbeef01234567_9999__ leaked."
                        t_g2 = f"# Chapter 3\n{phs[3]}Notice{phs[4]} link.{phs[5]}"
                    elif corrupt_g2_mode == "swap":
                        # Intra-group order swap in G2 only
                        t_g2 = f"# Chapter 3\n{phs[4]}Notice{phs[3]} link.{phs[5]}"
                    else:
                        # Missing one placeholder in G2 only
                        t_g2 = f"# Chapter 3\n{phs[3]}Notice link.{phs[5]}"
                full_out = f"{t_g0}\n\n{t_g1}\n\n{t_g2}"
                chunks = [_sse_chunk(full_out[i : i + 19]) for i in range(0, len(full_out), 19)]
                chunks.extend([_sse_chunk("", finish="stop"), b"data: [DONE]\n\n"])
                return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=_YieldStream(chunks))
            # Single-unit retry (G2 protected, G0 protected, or G1 plain)
            phs = ph_re.findall(user_msg)
            if corrupt_g2_mode in ("plain_leak", "lower_draft") and not phs:
                out = "# Chapter 2\nMiddle plain clean retry."
            elif corrupt_g2_mode == "lower_draft" and phs:
                out = f"{phs[0]}Chapter 1 {phs[1]}note.\nItalic{phs[2]} tip."
            elif corrupt_g2_mode == "plain_fallback" and phs:
                out = "# Chapter 3\nBroken retry missing placeholders."
            elif phs:
                out = f"# Chapter 3\n{phs[0]}Notice{phs[1]} link.{phs[2]}"
            else:
                out = "# Chapter 3\nNotice link plain."
            return httpx.Response(200, json={"choices": [{"message": {"content": out}}]})

        async def drive():
            tr = SentenceTranslator(
                sample_db, service=service, llm_transport=httpx.MockTransport(handler), llm_max_concurrency=2
            )

            @asynccontextmanager
            async def acquire():
                yield DocumentRuntime(service, tr)

            evs: list[object] = []
            req = DocumentRequest(
                source, False, structures=structs, include_drafts=True, fallback_to_plain=fallback_to_plain
            )
            try:
                async with aclosing(document_events(req, acquire)) as stream:
                    async for ev in stream:
                        evs.append(ev)
            finally:
                await tr.aclose()
            return evs

        return calls, asyncio.run(drive())

    try:
        # 1. Mixed batch happy path + tag newline + intra-group move + no draft leak + exact cross-group restore
        calls_ok, evs_ok = _run_case("ok")
        assert len(calls_ok) == 1
        drafts = [e for e in evs_ok if isinstance(e, Draft)]
        segs = [e for e in evs_ok if isinstance(e, CompletedSegment)]
        assert isinstance(evs_ok[-1], Complete) and evs_ok[-1].reason is None
        assert len(segs) == 3
        assert drafts and all("__WUWA_" not in d.text for d in drafts)
        assert all(d.unit.index == 1 for d in drafts)
        visible = [""] * (len(tags) + 1)
        for seg in segs:
            assert seg.result.parts is not None
            for part in seg.result.parts:
                visible[part.index] = part.text
        rebuilt = visible[0] + "".join(t + v for t, v in zip(tags, visible[1:], strict=True))
        assert rebuilt.startswith("<b>") and rebuilt.endswith("</b>")
        assert "<i>" in rebuilt and "</i>" in rebuilt
        assert '<a href="https://example.invalid">Notice</a>' in rebuilt

        # 2. Intra-group order swap in G2 -> G0 & G1 stay from batch, ONLY G2 retries (2 calls total)
        calls_sw, evs_sw = _run_case("swap")
        assert len(calls_sw) == 2
        segs_sw = [e for e in evs_sw if isinstance(e, CompletedSegment)]
        assert isinstance(evs_sw[-1], Complete) and evs_sw[-1].reason is None
        assert len(segs_sw) == 3 and all(s.result.parts is not None for s in segs_sw)

        # 3. Missing tag in G2 + retry still broken + fallback_to_plain=True -> G0/G1 keep parts, G2 degrades to plain
        calls_fb, evs_fb = _run_case("plain_fallback", fallback_to_plain=True)
        assert len(calls_fb) == 3  # 1 batch + 1 protected retry + 1 plain fallback for G2 only
        segs_fb = [e for e in evs_fb if isinstance(e, CompletedSegment)]
        assert isinstance(evs_fb[-1], Complete) and evs_fb[-1].reason is None
        assert segs_fb[0].result.parts is not None and segs_fb[1].result.parts is not None
        assert segs_fb[2].result.parts is None and segs_fb[2].done.target == "# Chapter 3\nNotice link plain."

        # 4. Cross-group HTML leak aborts immediately; term-lock shift still aborts;
        #    structured batch drafts continue across group boundaries up to first HTML placeholder.
        h0 = "__WUWA_HTML_0123456789abcdef_0000__"
        h1 = "__WUWA_HTML_0123456789abcdef_0001__"
        sp_leak = StreamingGroupSplitter([f"{h0}甲", f"{h1}乙"])
        assert sp_leak.feed(f"A\n{h0}{h1}B\n") == [] and sp_leak.aborted
        t0 = "__WUWA_TERM_0123456789abcdef_0000__"
        sp_term = StreamingGroupSplitter([f"{t0}甲\n乙", "丙"])
        assert sp_term.feed(f"A\n{t0}B\n\nC\n") == [] and sp_term.aborted
        sp_cross = StreamingGroupSplitter(["第一行。\n第二行。", f"第三行。\n{h0}第四行。"])
        assert sp_cross.feed("Line 1.\nLine 2.\nLine 3.\n" + h0[:6]) == []
        assert finished_sentences(sp_cross.current_group_draft()[1]) == "Line 1.\nLine 2.\nLine 3."

        # 5. Batch cumulative structure cap (128) splits dense structured groups
        p1, p2 = "甲" * 1600, "乙" * 1600
        dense_req = DocumentRequest(
            f"{p1}\n\n{p2}",
            False,
            structures=(
                *(DocumentStructure(i + 1) for i in range(70)),
                *(DocumentStructure(len(p1) + 2 + i + 1) for i in range(70)),
            ),
        )
        d_segs, d_pending = plan_document(dense_req)
        assert WHOLE_DOC_BATCH_MAX_STRUCTURES == 128
        assert _select_batch(dense_req, d_segs, d_pending, 0, remaining_unit_limit=None) == [0]

        # 6. Plain group hallucinating __WUWA_HTML_...__ in a mixed batch retries ONLY that group;
        #    lowercase corrupted placeholders in formatted or plain groups never leak in Draft events.
        calls_pl, evs_pl = _run_case("plain_leak")
        assert len(calls_pl) == 2
        segs_pl = [e for e in evs_pl if isinstance(e, CompletedSegment)]
        assert isinstance(evs_pl[-1], Complete) and evs_pl[-1].reason is None
        assert segs_pl[1].done.target == "# Chapter 2\nMiddle plain clean retry."
        assert "__WUWA_HTML_" not in segs_pl[1].done.target
        assert all("wuwa" not in e.text.lower() for e in evs_pl if isinstance(e, Draft))

        _calls_ld, evs_ld = _run_case("lower_draft")
        assert isinstance(evs_ld[-1], Complete) and evs_ld[-1].reason is None
        assert all("wuwa" not in e.text.lower() for e in evs_ld if isinstance(e, Draft))
        assert all(e.unit.index == 1 for e in evs_ld if isinstance(e, Draft))

        # 7. Mixed batch evidence surface offsets, html_mode prompt, max_tokens expansion,
        #    and group_core_offsets with non-empty structure hint.
        from wuwaterm.protected_text import ProtectedStructure
        from wuwaterm.translation_plan import HTML_MODE_INSTRUCTION_ZH

        tr_ev = SentenceTranslator(sample_db, service=service)
        captured_ev: list[tuple[str, object]] = []
        orig_ass = tr_ev._assemble_request_evidence

        def _spy_ass(*a, **kw):
            res = orig_ass(*a, **kw)
            captured_ev.append((kw["source_text"], res.ledger))
            return res

        tr_ev._assemble_request_evidence = _spy_ass  # type: ignore[method-assign]
        try:
            g0_plain = "Jinhsi meets the Magistrate in Jinzhou."
            g1_segs = ("Later, ", "Jinhsi", " and ", "Rover", " inspect ", "Resonance Liberation", ".")
            g1_structs = (
                ProtectedStructure("<b>", ""),
                ProtectedStructure("</b>", " "),
                ProtectedStructure("<i>", ""),
                ProtectedStructure("</i>", ""),
                ProtectedStructure("<code>", ""),
                ProtectedStructure("</code>", ""),
            )
            g1_core = "".join(g1_segs)
            b_src = f"{g0_plain}\n\n{g1_core}"
            prep_ev = tr_ev.prepare_batch_request(
                (g0_plain, g1_core),
                b_src,
                to_chinese=True,
                group_protected=(None, (g1_segs, g1_structs)),
                group_core_offsets=(0, len(g0_plain) + 2),
            )
            b_vis, ledger = captured_ev[-1]
            assert ledger.mentions and all(b_vis[m.span[0] : m.span[1]] == m.surface for m in ledger.mentions)  # type: ignore[attr-defined]
            assert HTML_MODE_INSTRUCTION_ZH in prep_ev.spec.system_prompt
            # Literal __WUWA_HTML_...__ in plain source must not trigger false failure.
            lit = "Literal __WUWA_HTML_1111222233334444_0000__ stays."
            prep_lit = tr_ev.prepare_batch_request(
                (lit, g1_core),
                f"{lit}\n\n{g1_core}",
                to_chinese=False,
                group_protected=(None, (g1_segs, g1_structs)),
                group_core_offsets=(0, len(lit) + 2),
            )
            res_lit, _ = asyncio.run(
                tr_ev.finalize_batch_group_result(
                    prep_lit, 0, lit,
                    to_chinese=False, context=None, execution_budget=None,
                    before_llm_call=None, llm_config=None,
                )
            )
            assert res_lit == lit
            # max_tokens reflects placeholder-expanded length for long structured batches.
            long_seg = ("A" * 2100, "B" * 2100)
            long_structs = (ProtectedStructure("<b>"),)
            long_many = tuple(["X" * 50] * 101)
            many_structs = tuple(ProtectedStructure("<b>") for _ in range(100))
            prep_big = tr_ev.prepare_batch_request(
                ("".join(long_seg), "".join(long_many)),
                f"{''.join(long_seg)}\n\n{''.join(long_many)}",
                to_chinese=True,
                group_protected=((long_seg, long_structs), (long_many, many_structs)),
            )
            assert prep_big.spec.extra_body["max_tokens"] > len(f"{''.join(long_seg)}\n\n{''.join(long_many)}")
        finally:
            asyncio.run(tr_ev.aclose())
    finally:
        service.close()
