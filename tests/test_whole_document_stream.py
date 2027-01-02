"""Focused tests for whole-document streaming batching, alignment, recovery and concurrency."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import aclosing, asynccontextmanager
import json
import time

import httpx
import pytest

from tests._product_test_helpers import enable_llm_env, translation_source
from wuwaterm.application import (
    Complete,
    CompletedSegment,
    DocumentRequest,
    DocumentRuntime,
    Done,
    Example,
    Draft,
    OperationExecutionBudget,
    TranslationCache,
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
        s_lines = [f"## 第{g+1}章 章节标题 {100 + g}"]
        t_lines = [f"## Chapter {g+1} Title {100 + g}"]
        for p in range(1, 9):
            s_lines.append(
                f"这是第{g+1}组第{p}段的正文内容。" + "风吹过海面与山谷，留下清晰的回声。" * 6 + "远山。"
            )
            t_lines.append(
                (f"This is group {g+1} paragraph {p} body text. " + "Wind crosses the sea and valley. " * 4).strip()
            )
        src_groups.append("\n".join(s_lines))
        tgt_groups.append("\n".join(t_lines))
    full_src = "\n\n".join(src_groups)
    assert len(full_src) <= WHOLE_DOC_BATCH_CHAR_LIMIT
    segs = segment_text(full_src, limit=SEGMENT_LIMIT)
    assert len(segs) == 5 and all(full_src[s.core_start : s.core_end] == g for s, g in zip(segs, src_groups))
    return full_src, src_groups, tgt_groups


def _chunks_for(tgt_groups: list[str], indices: list[int], *, finish: str | None = "stop") -> list[bytes]:
    out: list[bytes] = []
    for pos, gi in enumerate(indices):
        lines = tgt_groups[gi].split("\n")
        for li, line in enumerate(lines):
            if li < len(lines) - 1:
                sep = "\n"
            elif finish is not None and pos == len(indices) - 1:
                sep = ""
            else:
                sep = "\n\n"
            out.append(_sse_chunk(line + sep))
    if finish is not None:
        out.extend([_sse_chunk("", finish=finish), b"data: [DONE]\n\n"])
    return out


def test_balanced_passage_swap_never_commits_the_wrong_owner():
    # The two headings, list lengths and total line count all agree.
    for left, right in (("1. ", "4. "), ("2,400 ", "7,500 "), ("{east} ", "{west} ")):
        source = [f"## East\n{left}Leave.\nRest.", f"## West\n{right}Return.\nStay."]
        split = StreamingGroupSplitter(source)
        assert split.feed(f"## 东\n{right}返回。\n休息。\n## 西\n{left}离开。\n停留。") == []
        assert split.finish() == [] and split.aborted and split.committed_count == 0

        # The same marker duplicated *after* an intact new heading cannot
        # invalidate the already translated first passage, even at EOF.
        for terminator in ("", "\n"):
            split = StreamingGroupSplitter(source)
            first = f"## 东\n{left}离开。\n休息。"
            got = split.feed(f"{first}\n## 西\n{left}离开。{terminator}") + split.finish()
            assert got == [(0, first)] and split.aborted and split.committed_count == 1

    # Renumbered typography, shared markers, a missing fact and a new number
    # that belongs to no passage are not proof of a cross-passage swap.
    split = StreamingGroupSplitter(["1. East\nCost 2000\nCost 3000", "2. West\nCost 2000\nCost 4000"])
    raw = "０１、 东\n花费 ４，０００\n未写明。\n２、 西\n花费 2000\n花费 7777"
    got = split.feed(raw) + split.finish()
    assert [i for i, _ in got] == [0, 1] and not split.aborted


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
            calls.append(translation_source(json.loads(req.content)["messages"][-1]["content"]))
            # Split inside a line and span group boundaries in the same delta.
            text = "\n\n".join(tgt_groups)
            pieces = [text[i : i + 73] for i in range(0, len(text), 73)]
            s = _Stream([*map(_sse_chunk, pieces), _sse_chunk("", finish="stop"), b"data: [DONE]\n\n"])
            streams.append(s)
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=s)

        landed, comp = await drive(h_ok, DocumentRequest(full_src, False, include_drafts=True))
        assert [d.target for d in landed] == tgt_groups and len(calls) == 1 and comp.model_calls == 1
        assert streams[0].closed

        # 2. Upstream disconnect after k=2 -> surfaces Complete(error) preserving G0..G1;
        #    resuming with done=(G0, G1) starts from G2 without resending G0..G1.
        calls, streams = [], []

        def h_drop(req):
            txt = translation_source(json.loads(req.content)["messages"][-1]["content"])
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

        # Even a plausible line count cannot certify the open tail of a filtered batch.
        def h_filtered(req):
            calls.append(translation_source(json.loads(req.content)["messages"][-1]["content"]))
            s = _Stream(_chunks_for(tgt_groups, [0, 1, 2, 3, 4], finish="content_filter"))
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=s)

        calls = []
        checked, incomplete = await drive(h_filtered, DocumentRequest(full_src, False))
        assert incomplete.reason == "error" and len(calls) == 1
        assert [d.target for d in checked] == tgt_groups[:4]
        calls.clear()

        def h_tail(req):
            calls.append(translation_source(json.loads(req.content)["messages"][-1]["content"]))
            return httpx.Response(200, json={"choices": [{"message": {"content": tgt_groups[4]}}]})

        tail, complete = await drive(h_tail, DocumentRequest(full_src, False, done=tuple(checked)))
        assert calls == [src_groups[4]] and complete.reason is None
        assert [d.target for d in (*checked, *tail)] == tgt_groups

        # 3. finish_reason=length after k=2 -> resumes from G2 without resending G0..G1.
        calls, streams = [], []

        def h_trunc(req):
            txt = translation_source(json.loads(req.content)["messages"][-1]["content"])
            calls.append(txt)
            if len(calls) == 1:
                g2 = tgt_groups[2].split("\n")
                chunks = _chunks_for(tgt_groups, [0, 1], finish=None) + [
                    _sse_chunk(g2[0] + "\n"), _sse_chunk(g2[1] + "\n"),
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
            txt = translation_source(json.loads(req.content)["messages"][-1]["content"])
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
            txt = translation_source(json.loads(req.content)["messages"][-1]["content"])
            calls.append(txt)
            if len(calls) == 1:
                g2 = tgt_groups[2].split("\n")
                bad_g2 = g2[:2] + g2[3:]
                chunks = _chunks_for(tgt_groups, [0, 1], finish=None) + [
                    _sse_chunk(line + ("\n\n" if i == len(bad_g2) - 1 else "\n"))
                    for i, line in enumerate(bad_g2)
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

        # 6. max_units=1 preserves single-unit call; >5,000 chars splits into 2 balanced batches
        #    sharing an identical document-level <reference> prefix for provider cache hits.
        single_calls = []

        def h_single(req):
            single_calls.append(translation_source(json.loads(req.content)["messages"][-1]["content"]))
            return httpx.Response(200, json={"choices": [{"message": {"content": tgt_groups[0]}, "finish_reason": "stop"}]})

        landed, comp = await drive(h_single, DocumentRequest(full_src, False, max_units=1))
        assert len(landed) == 1 and single_calls == [src_groups[0]] and comp.reason == "unit_limit"

        # Put 今汐 in group 0 and 声骸 in the last group across >10,000 chars so only a
        # document-level pinned prefix carries both across Batch 1 and Batch 2.
        big_groups = [
            src_groups[0].replace("远山。", "今汐远望。"),
            *src_groups[1:],
            *[g.replace(f"{100 + i}", f"{105 + i}") for i, g in enumerate(src_groups)],
            src_groups[0].replace("100", "110"),
            src_groups[1].replace("101", "111").replace("远山。", "声骸回响。"),
        ]
        big_src = "\n\n".join(big_groups)
        assert len(big_src) > WHOLE_DOC_BATCH_CHAR_LIMIT
        big_calls = []
        big_systems: list[str] = []
        big_ref_prefixes: list[str] = []

        def h_big(req):
            body = json.loads(req.content)
            sys_msg = body["messages"][0]["content"]
            user_msg = body["messages"][-1]["content"]
            txt = translation_source(user_msg)
            big_calls.append(len(txt))
            big_systems.append(sys_msg)
            assert "<reference>\n" in user_msg and "</reference>" in user_msg
            big_ref_prefixes.append(user_msg.partition("</reference>")[0] + "</reference>")
            assert len(txt) <= WHOLE_DOC_BATCH_CHAR_LIMIT
            if body.get("stream"):
                s = _Stream([_sse_chunk(txt), _sse_chunk("", finish="stop"), b"data: [DONE]\n\n"])
                return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=s)
            return httpx.Response(200, json={"choices": [{"message": {"content": txt}, "finish_reason": "stop"}]})

        landed, comp = await drive(h_big, DocumentRequest(big_src, False))
        assert len(landed) == 12 and len(big_calls) == 2 and comp.reason is None
        assert big_systems[0] == big_systems[1]
        assert big_ref_prefixes[0] == big_ref_prefixes[1]
        assert "今汐 -> Jinhsi" in big_ref_prefixes[0] and "声骸 -> Echo" in big_ref_prefixes[0]

    try:
        asyncio.run(scenario())
    finally:
        service.close()


def test_batch_recovery_reuses_only_complete_results_and_their_own_evidence(sample_db, monkeypatch):
    enable_llm_env(monkeypatch)
    source, groups, targets = _build_5group_doc()
    service = build_term_service(sample_db)

    async def run():
        calls = 0
        preparations = 0
        release = asyncio.Event()
        started = asyncio.Event()
        cache = TranslationCache()

        def handler(request):
            nonlocal calls
            calls += 1
            started.set()
            text = translation_source(json.loads(request.content)["messages"][-1]["content"])
            indices = [i for i, group in enumerate(groups) if group in text]
            assert indices == [0, 1, 2, 3, 4] or indices == [1, 2, 3, 4]
            return httpx.Response(
                200, headers={"content-type": "text/event-stream"},
                stream=_Stream(
                    _chunks_for(targets, indices),
                    drop_after=20 if calls == 1 else None, gate=release if calls == 2 else None,
                ),
            )

        tr = SentenceTranslator(sample_db, service=service, llm_transport=httpx.MockTransport(handler))
        prepare = tr.prepare_batch_request

        def counted(*args, **kwargs):
            nonlocal preparations
            preparations += 1
            return prepare(*args, **kwargs)

        monkeypatch.setattr(tr, "prepare_batch_request", counted)

        @asynccontextmanager
        async def acquire():
            yield DocumentRuntime(service, tr, cache=cache)

        async def translate(target="Sea", **options):
            example = Example(0, len(groups[0]), "海面", target, "similar")
            request = DocumentRequest(
                source, False, examples=(example,), include_prompt_references=True, include_drafts=True, **options,
            )
            async with aclosing(document_events(request, acquire)) as stream:
                events = [item async for item in stream if isinstance(item, (CompletedSegment, Complete))]
            return events[:-1], events[-1]

        try:
            prefix, failed = await translate()
            assert prefix and failed.reason == "error"
            assert cache.stats()["entries"] == 0

            started.clear()
            first = asyncio.create_task(translate())
            await asyncio.wait_for(started.wait(), 2)
            other = asyncio.create_task(translate())
            await asyncio.sleep(0)
            release.set()
            landed, done = await first
            assert len(landed) == 5 and done.model_calls == 1
            assert any(i["kind"] == "memory_reference" for i in landed[0].result.prompt_references["items"])
            assert not any(i["kind"] == "memory_reference" for i in landed[1].result.prompt_references["items"])
            for replay, complete in (await other, await translate()):
                assert replay == landed and complete == Complete(0)
            for count in (1, 4):
                prefix = tuple(s.done for s in landed[:count])
                left, final = await translate(
                    resume=True, done=prefix, scope=((prefix[-1].end, len(source)),),
                )
                assert [s.done for s in left] == [s.done for s in landed[count:]] and final == Complete(0)
                assert [s.result for s in left] == [s.result for s in landed[count:]]
            assert calls == preparations == 2

            # A change to the translator's own memory invalidates the whole prompt.
            assert (await translate("Ocean"))[1] == Complete(1)
            assert calls == preparations == 3
            first = landed[0].done
            for resume, previous in (
                (False, first),
                (True, Done(0, first.end, "An edit.")),
                (True, Done(0, first.end, "Confirmed.", origin="human")),
            ):
                left, final = await translate(resume=resume, done=(previous,))
                assert len(left) == 4 and final == Complete(1)
            assert calls == preparations == 6

            # A replacement can also lose its tail after the server finishes.
            # Even with identical first groups the two tails must not mix.
            targets[-1] = targets[-1].replace("Wind crosses", "A breeze crosses")
            attempt = "a" * 32
            rewritten, final = await translate(retranslation=attempt)
            assert final == Complete(1) and rewritten[-1].done != landed[-1].done
            assert rewritten[0].done == first
            for intent, expected in (({"retranslation": attempt}, rewritten), ({"resume": True}, landed)):
                left, final = await translate(done=(first,), **intent)
                assert final == Complete(0)
                assert [s.done for s in left] == [s.done for s in expected[1:]]
                assert [s.result for s in left] == [s.result for s in expected[1:]]
            assert calls == preparations == 7
            cache = TranslationCache(max_entries=0)
            assert (await translate())[1] == Complete(1)
            assert (await translate())[1] == Complete(1)
            assert calls == preparations == 9
        finally:
            release.set()
            await tr.aclose()

    try:
        asyncio.run(asyncio.wait_for(run(), 10))
    finally:
        service.close()


def test_long_streams_reserve_slot_for_short_requests(sample_db, monkeypatch):
    enable_llm_env(monkeypatch)
    full_src, src_groups, tgt_groups = _build_5group_doc()
    src3 = "\n\n".join(src_groups[:3])
    service = build_term_service(sample_db)

    async def scenario():
        release = asyncio.Event()
        long_started = asyncio.Event()

        def handler(req):
            txt = translation_source(json.loads(req.content)["messages"][-1]["content"])
            if len(txt) > 500:
                long_started.set()
                return httpx.Response(
                    200,
                    headers={"content-type": "text/event-stream"},
                    stream=_Stream(_chunks_for(tgt_groups, [0, 1, 2]), gate=release),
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
            async with aclosing(document_events(DocumentRequest(src3, False), acquire)) as evs:
                return [event async for event in evs if isinstance(event, (CompletedSegment, Complete))]

        tasks = [asyncio.create_task(run_long()) for _ in range(2)]
        try:
            await asyncio.wait_for(long_started.wait(), timeout=2.0)
            await asyncio.sleep(0.02)

            t0 = time.monotonic()
            answer = await asyncio.wait_for(tr.translate_async("你好", to_chinese=False), timeout=1.0)
            elapsed = time.monotonic() - t0
            assert answer == "Short ok." and elapsed < 0.5

            release.set()
            for events in await asyncio.gather(*tasks):
                assert events[-1] == Complete(1)
                assert [(e.unit.index, e.done.target) for e in events[:-1]] == list(enumerate(tgt_groups[:3]))
        finally:
            release.set()
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await tr.aclose()

    try:
        asyncio.run(scenario())
    finally:
        service.close()


@pytest.mark.parametrize("repaired", [True, False])
def test_a_batch_group_that_lost_a_tag_is_repaired_alone_or_refused(sample_db, monkeypatch, repaired):
    enable_llm_env(monkeypatch)
    g0 = ("## Section 1\n\n" + "First section text. " * 89).strip()
    g1 = ("## Section 2\n\n<b>Night</b> falls. " + "Second section text. " * 80).strip()
    doc = f"{g0}\n\n{g1}"
    assert [doc[s.core_start : s.core_end] for s in segment_text(doc, limit=SEGMENT_LIMIT)] == [g0, g1]
    t0, draft, fixed = "## 第一节\n\n正文。", "## 第二节\n\n夜幕降临。", "## 第二节\n\n<b>夜幕</b>降临。"
    posts: list[str] = []

    def handler(req):
        body = json.loads(req.content)
        posts.append(translation_source(body["messages"][-1]["content"]))
        if body.get("stream"):
            chunks = [_sse_chunk(f"{t0}\n\n{draft}"), _sse_chunk("", finish="stop"), b"data: [DONE]\n\n"]
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=_Stream(chunks))
        return httpx.Response(200, json={"choices": [{"message": {"content": fixed if repaired else draft}, "finish_reason": "stop"}]})

    service = build_term_service(sample_db)

    async def scenario():
        tr = SentenceTranslator(sample_db, service=service, llm_transport=httpx.MockTransport(handler))

        @asynccontextmanager
        async def acquire():
            yield DocumentRuntime(service, tr)

        try:
            async with aclosing(document_events(DocumentRequest(doc, to_chinese=True), acquire)) as events:
                return [ev async for ev in events]
        finally:
            await tr.aclose()

    try:
        events = asyncio.run(scenario())
    finally:
        service.close()
    landed = [ev.done.target for ev in events if isinstance(ev, CompletedSegment)]
    assert landed == ([t0, fixed] if repaired else [t0])
    assert events[-1].reason == (None if repaired else "error")
    assert len(posts) == 2 and posts[1] == g1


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
        assert pair1.zh not in {r.source for r in prep_ref.units[0].references}
        assert pair0.zh not in {r.source for r in prep_ref.units[1].references}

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

        # 7. memory_reference examples are isolated by original segment span and
        #    intersected with what the batch actually sent.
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


def test_batch_misalign_and_fallback_failure_emits_error_terminal_event(
    sample_db, monkeypatch
) -> None:
    """When whole-batch output misaligns and single-unit fallback also fails,
    Core must emit Complete(reason='error') with error_code, never silent done."""
    enable_llm_env(monkeypatch)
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


@pytest.mark.parametrize("max_units", [None, 1], ids=["batch", "plain_single"])
def test_pinned_prefix_isolates_shared_cache_and_projects_per_unit_receipts(
    tmp_path, monkeypatch, max_units
) -> None:
    """Two 7-group docs sharing identical neutral groups must not collide in TranslationCache,
    and per-unit prompt_references must project strictly onto each segment's source span."""
    from tests._product_test_helpers import make_terms_db
    from wuwaterm.models import TermRecord
    from wuwaterm.translation_cache import TranslationCache

    enable_llm_env(monkeypatch)
    db_path = tmp_path / "terms.db"
    make_terms_db(
        db_path,
        records=[
            TermRecord("resonator", "fixture", "1", "1", "今汐", "Jinhsi"),
            TermRecord("resonator", "fixture", "2", "2", "莫宁", "Mornye"),
            TermRecord("core_term", "fixture", "3", "3", "抓拍", "Snapshot"),
        ],
    )
    service = build_term_service(db_path)
    cache = TranslationCache()

    # 11 groups (~11,200 chars > WHOLE_DOC_BATCH_CHAR_LIMIT=10,000) triggering pinned doc prefix.
    g0 = "Snapshot mode records the quiet horizon. " + ("Calm waves drift past the harbor pier. " * 25)
    neutral = [
        f"Section {i}: " + ("She paused beside the lantern while mist settled over the pier. " * 16)
        for i in range(1, 10)
    ]
    g6_jinhsi = "Jinhsi stepped forward quietly. " + ("The breeze lingered above the courtyard. " * 25)
    g6_mornye = "Mornye stepped forward quietly. " + ("The breeze lingered above the courtyard. " * 25)
    doc_jinhsi = "\n\n".join([g0, *neutral, g6_jinhsi])
    doc_mornye = "\n\n".join([g0, *neutral, g6_mornye])

    seen_requests: list[tuple[str, str]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        sys_msg, user_msg = body["messages"][0]["content"], body["messages"][1]["content"]
        seen_requests.append((sys_msg, user_msg))
        tag = "JH" if "Jinhsi -> 今汐" in user_msg else ("MN" if "Mornye -> 莫宁" in user_msg else "NONE")
        src = translation_source(user_msg)
        paras = [f"[{tag}] {p[:18]}" for p in src.split("\n\n")]
        out = "\n\n".join(paras)
        if body.get("stream"):
            chunks = [_sse_chunk(out), _sse_chunk("", finish="stop"), b"data: [DONE]\n\n"]
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=_Stream(chunks))
        return httpx.Response(200, json={"choices": [{"message": {"content": out}, "finish_reason": "stop"}]})

    async def run_doc(source: str) -> list[CompletedSegment]:
        tr = SentenceTranslator(
            db_path, service=service, llm_transport=httpx.MockTransport(handler), llm_max_concurrency=2
        )

        @asynccontextmanager
        async def acquire():
            yield DocumentRuntime(service, tr, cache=cache)

        segs: list[CompletedSegment] = []
        try:
            req = DocumentRequest(
                source, True, include_prompt_references=True, document_memory=True, max_units=max_units
            )
            async with aclosing(document_events(req, acquire)) as evs:
                async for ev in evs:
                    if isinstance(ev, CompletedSegment):
                        segs.append(ev)
        finally:
            await tr.aclose()
        return segs

    try:
        segs_a = asyncio.run(run_doc(doc_jinhsi))
        calls_after_a = len(seen_requests)
        assert calls_after_a == 1 if max_units == 1 else calls_after_a >= 2
        # All batches/units of Doc A share identical system message and pinned <reference> prefix.
        ref_prefix_a = seen_requests[0][1].split("</reference>")[0] + "</reference>"
        for sys_m, usr_m in seen_requests:
            assert sys_m == seen_requests[0][0]
            assert usr_m.startswith(ref_prefix_a)

        # Doc B shares groups 0..5 verbatim with Doc A; cache MUST NOT return Doc A's [JH] translations!
        segs_b = asyncio.run(run_doc(doc_mornye))
        calls_after_b = len(seen_requests)
        assert calls_after_b > calls_after_a

        # Repeating Doc A hits TranslationCache with 0 additional LLM calls.
        segs_a_again = asyncio.run(run_doc(doc_jinhsi))
        assert len(seen_requests) == calls_after_b
    finally:
        service.close()

    assert all(s.done.target.startswith("[JH]") for s in segs_a)
    assert all(s.done.target.startswith("[MN]") for s in segs_b)
    assert [s.done.target for s in segs_a_again] == [s.done.target for s in segs_a]

    # Per-unit receipt projection: Group 0 has Snapshot only (no Jinhsi/Mornye leak), Group 1 is empty, Group 6 has resonator only.
    def sources(seg: CompletedSegment) -> list[str]:
        return [item["source"] for item in (seg.result.prompt_references or {}).get("items", ())]

    assert sources(segs_a[0]) == ["Snapshot"]
    assert sources(segs_b[0]) == ["Snapshot"]
    if len(segs_a) >= 2:
        assert "Jinhsi" not in sources(segs_a[0])
        assert "Mornye" not in sources(segs_b[0])
        assert sources(segs_a[-1]) == ["Jinhsi"]
        assert sources(segs_b[-1]) == ["Mornye"]


def test_pinned_prefix_cache_separates_anna_vs_annabelle_unit_projection(
    tmp_path, monkeypatch
) -> None:
    """Two >10,000-char docs sharing unit 0 core='今天卡洛' must not share a cache entry
    when Doc A has standalone 卡洛 while Doc B cuts 卡洛 inside 卡洛娅 (even when
    standalone 卡洛 appears later in Doc B), and Doc B must never upgrade 卡洛 into
    <high_confidence_terms>. Also verify ordinary CJK surface 安娜 stays ambiguous in
    both standalone 安娜 and 安娜贝尔."""
    from tests._product_test_helpers import make_terms_db
    from wuwaterm.models import TermRecord
    from wuwaterm.translation_cache import TranslationCache

    enable_llm_env(monkeypatch)
    db_path = tmp_path / "terms.db"
    make_terms_db(
        db_path,
        records=[
            TermRecord("resonator", "fixture", "1", "1", "卡洛", "Carlow"),
            TermRecord("resonator", "fixture", "2", "2", "今汐", "Jinhsi"),
            TermRecord("resonator", "fixture", "3", "3", "安娜", "Anna"),
        ],
    )
    service = build_term_service(db_path)
    cache = TranslationCache()
    filler = "\n\n".join(f"第{i}段：" + ("海风轻拂港口石阶。" * 100) for i in range(1, 13))
    # Both documents exceed WHOLE_DOC_BATCH_CHAR_LIMIT and share core="今天卡洛" in
    # scope (0, 4): Doc A has standalone 卡洛 at [2:4]; Doc B cuts 卡洛 inside 卡洛娅.
    doc_carlow = f"今天卡洛。\n\n{filler}\n\n今汐也在现场。"
    doc_carlow_cut = f"今天卡洛娅。\n\n{filler}\n\n卡洛。今汐也在现场。"
    doc_anna = f"今天安娜。\n\n{filler}\n\n今汐也在现场。"
    doc_annabelle = f"今天安娜贝尔。\n\n{filler}\n\n安娜。今汐也在现场。"
    seen_users: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen_users.append(json.loads(req.content)["messages"][1]["content"])
        return httpx.Response(
            200, json={"choices": [{"message": {"content": "Translated."}, "finish_reason": "stop"}]}
        )

    async def run_first(source: str) -> CompletedSegment:
        tr = SentenceTranslator(
            db_path, service=service, llm_transport=httpx.MockTransport(handler), llm_max_concurrency=2
        )

        @asynccontextmanager
        async def acquire():
            yield DocumentRuntime(service, tr, cache=cache)

        segs: list[CompletedSegment] = []
        try:
            req = DocumentRequest(
                source, False, scope=((0, 4),), include_prompt_references=True,
                document_memory=True, max_units=1,
            )
            async with aclosing(document_events(req, acquire)) as evs:
                async for ev in evs:
                    if isinstance(ev, CompletedSegment):
                        segs.append(ev)
        finally:
            await tr.aclose()
        assert len(segs) == 1
        return segs[0]

    try:
        seg_a = asyncio.run(run_first(doc_carlow))
        seg_b = asyncio.run(run_first(doc_carlow_cut))
        seg_a_cached = asyncio.run(run_first(doc_carlow))
        seg_anna = asyncio.run(run_first(doc_anna))
        seg_annabelle = asyncio.run(run_first(doc_annabelle))
    finally:
        service.close()

    # 卡洛 vs 卡洛娅: distinct cache entries; 卡洛 cached hit reuses call 0; 安娜 vs 安娜贝尔 share ambiguous tier.
    assert len(seen_users) == 3
    high_a = seen_users[0].split("<high_confidence_terms>\n")[1].split("\n</high_confidence_terms>")[0]
    assert "卡洛 -> Carlow [共鸣者]" in high_a
    high_b = seen_users[1].split("<high_confidence_terms>\n")[1].split("\n</high_confidence_terms>")[0]
    amb_b = seen_users[1].split("<ambiguous_candidates>\n")[1].split("\n</ambiguous_candidates>")[0]
    assert "卡洛 -> Carlow" not in high_b
    assert "卡洛 -> Carlow [共鸣者]" in amb_b
    assert [i["source"] for i in (seg_a.result.prompt_references or {}).get("items", ())] == ["卡洛"]
    assert seg_a.result.outcome.dictionary_miss is False
    assert [i["source"] for i in (seg_b.result.prompt_references or {}).get("items", ())] == ["卡洛"]
    assert seg_b.result.outcome.dictionary_miss is True
    assert [i["source"] for i in (seg_a_cached.result.prompt_references or {}).get("items", ())] == ["卡洛"]
    assert seg_a_cached.result.outcome.dictionary_miss is False

    # Ordinary CJK word 安娜 (in cjk_words.txt) never enters <high_confidence_terms>,
    # whether standalone or inside 安娜贝尔, and keeps dictionary_miss=True.
    high_anna = seen_users[2].split("<high_confidence_terms>\n")[1].split("\n</high_confidence_terms>")[0]
    amb_anna = seen_users[2].split("<ambiguous_candidates>\n")[1].split("\n</ambiguous_candidates>")[0]
    assert "安娜 -> Anna" not in high_anna
    assert "安娜 -> Anna [共鸣者]" in amb_anna
    assert seg_anna.result.outcome.dictionary_miss is True
    assert seg_annabelle.result.outcome.dictionary_miss is True


def test_pinned_prefix_cache_separates_camellya_vs_ordinary_compound_unit_projection(
    tmp_path, monkeypatch
) -> None:
    """Two >10,000-char docs with the exact same full-document glossary (both mention
    standalone 椿 later) must not share a cache entry when unit 0's projected
    references differ (欢迎椿 name_mention vs 椿 inside ordinary compound 椿树),
    keeping per-unit prompt_references and dictionary_miss accurate under max_units=1."""
    from tests._product_test_helpers import make_terms_db
    from wuwaterm.models import TermRecord
    from wuwaterm.translation_cache import TranslationCache

    enable_llm_env(monkeypatch)
    db_path = tmp_path / "terms.db"
    make_terms_db(
        db_path,
        records=[
            TermRecord("resonator", "fixture", "1", "1", "椿", "Camellya"),
            TermRecord("resonator", "fixture", "2", "2", "今汐", "Jinhsi"),
        ],
    )
    service = build_term_service(db_path)
    cache = TranslationCache()
    filler = "\n\n".join(f"第{i}段：" + ("海风轻拂港口石阶。" * 100) for i in range(1, 13))
    doc_camellya = f"欢迎椿。\n\n{filler}\n\n今汐也在现场。"
    doc_tree = f"欢迎椿树。\n\n{filler}\n\n欢迎椿和今汐也在现场。"
    calls = 0

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(
            200, json={"choices": [{"message": {"content": "Translated."}, "finish_reason": "stop"}]}
        )

    async def run_first(source: str) -> CompletedSegment:
        tr = SentenceTranslator(
            db_path, service=service, llm_transport=httpx.MockTransport(handler), llm_max_concurrency=2
        )

        @asynccontextmanager
        async def acquire():
            yield DocumentRuntime(service, tr, cache=cache)

        segs: list[CompletedSegment] = []
        try:
            req = DocumentRequest(
                source, False, scope=((0, 3),), include_prompt_references=True,
                document_memory=True, max_units=1,
            )
            async with aclosing(document_events(req, acquire)) as evs:
                async for ev in evs:
                    if isinstance(ev, CompletedSegment):
                        segs.append(ev)
        finally:
            await tr.aclose()
        assert len(segs) == 1
        return segs[0]

    try:
        seg_a = asyncio.run(run_first(doc_camellya))
        seg_b = asyncio.run(run_first(doc_tree))
        seg_a_cached = asyncio.run(run_first(doc_camellya))
    finally:
        service.close()

    assert calls == 2
    assert [i["source"] for i in (seg_a.result.prompt_references or {}).get("items", ())] == ["椿"]
    assert seg_a.result.outcome.dictionary_miss is False
    assert [i["source"] for i in (seg_b.result.prompt_references or {}).get("items", ())] == []
    assert seg_b.result.outcome.dictionary_miss is True
    assert [i["source"] for i in (seg_a_cached.result.prompt_references or {}).get("items", ())] == ["椿"]
    assert seg_a_cached.result.outcome.dictionary_miss is False


@pytest.mark.parametrize(
    ("zh", "en", "lead_tail", "after_cut"),
    [
        ("卡洛", "Carlow", "我见到卡洛", "娅。卡洛。"),
        ("心", "Hsin", "欢迎心", "情很好。欢迎心。"),
    ],
    ids=["carlow_name_boundary_cut", "hsin_ordinary_compound_cut"],
)
def test_batch_cache_replay_preserves_projected_dictionary_miss(
    tmp_path, monkeypatch, zh, en, lead_tail, after_cut
) -> None:
    """Batch cache replay must pass the document-projected has_dictionary_refs so a short
    unit cut inside 卡洛娅 (NameBoundary) or ordinary compound 心情 keeps
    dictionary_miss=True instead of rescanning detached text."""
    from tests._product_test_helpers import make_terms_db
    from wuwaterm.models import TermRecord
    from wuwaterm.translation_cache import TranslationCache

    enable_llm_env(monkeypatch)
    db_path = tmp_path / "terms.db"
    make_terms_db(db_path, records=[TermRecord("resonator", "fixture", "1", "1", zh, en)])
    service = build_term_service(db_path)
    cache = TranslationCache()
    lead = "山" * 1799 + f"\n\n{lead_tail}"
    source = lead + after_cut + "水" * 9200
    calls = 0

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        out = "Mountain paragraph.\n\nI saw Annabelle."
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            stream=_Stream([_sse_chunk(out), _sse_chunk("", finish="stop"), b"data: [DONE]\n\n"]),
        )

    async def run_once() -> list[CompletedSegment]:
        tr = SentenceTranslator(
            db_path, service=service, llm_transport=httpx.MockTransport(handler), llm_max_concurrency=2
        )

        @asynccontextmanager
        async def acquire():
            yield DocumentRuntime(service, tr, cache=cache)

        segs: list[CompletedSegment] = []
        try:
            req = DocumentRequest(
                source, False, scope=((0, len(lead)),), include_prompt_references=True, document_memory=True
            )
            async with aclosing(document_events(req, acquire)) as evs:
                async for ev in evs:
                    if isinstance(ev, CompletedSegment):
                        segs.append(ev)
        finally:
            await tr.aclose()
        return segs

    try:
        first = asyncio.run(run_once())
        second = asyncio.run(run_once())
    finally:
        service.close()

    assert calls == 1 and len(first) == len(second) == 2
    assert first[1].result.outcome.dictionary_miss is True
    assert second[1].result.outcome.dictionary_miss is True


@pytest.mark.parametrize("include_refs", [True, False], ids=["with_refs", "without_refs"])
def test_unpinned_batch_cache_replay_preserves_kb_title_dictionary_miss(
    tmp_path, monkeypatch, include_refs
) -> None:
    """Non-pinned batches (<=5,000 chars) whose final short unit matches a KB-only title
    (莫宁教授 / 安娜小姐) must preserve dictionary_miss=True on cache replay instead of
    rescanning the detached short unit with use_knowledge=False."""
    import sqlite3
    from contextlib import closing
    from tests.conftest import make_knowledge_db, make_terms_db
    from wuwaterm.knowledge_builder import EntitySpec
    from wuwaterm.models import TermRecord
    from wuwaterm.translation_cache import TranslationCache

    enable_llm_env(monkeypatch)
    db_path = tmp_path / "terms.db"
    kb_path = tmp_path / "knowledge.db"
    rev = make_terms_db(
        db_path,
        records=[
            TermRecord("resonator", "fixture", "1", "1", "莫宁", "Mornye"),
            TermRecord("resonator", "fixture", "2", "2", "安娜", "Anna"),
        ],
    )
    make_knowledge_db(
        kb_path,
        terms_db_revision=rev,
        entities=[EntitySpec("term:1", "term", "fixture", "1", "声骸", "Echo")],
    )
    with closing(sqlite3.connect(kb_path)) as db:
        db.executemany(
            "INSERT INTO kb_atomic_facts VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    "f-prof", "favor_address", "莫宁(Mornye)职称:教授(Professor)",
                    json.dumps([["莫宁", "mornye"]], ensure_ascii=False), "[]", 9, "fw1", "莫宁", "Mornye",
                ),
                (
                    "f-anna", "favor_address", "莉莉(Lily)称安娜(Anna)为「安娜小姐」(Lady Anna)",
                    json.dumps([["安娜", "anna"]], ensure_ascii=False), "[]", 8, "fw2", "安娜", "Anna",
                ),
            ],
        )
        db.commit()

    service = build_term_service(db_path)
    cache = TranslationCache()
    calls = 0

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        out = "Mountain paragraph.\n\nWater paragraph.\n\nProfessor Mornye"
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            stream=_Stream([_sse_chunk(out), _sse_chunk("", finish="stop"), b"data: [DONE]\n\n"]),
        )

    async def run_doc(tail: str) -> tuple[list[CompletedSegment], list[CompletedSegment]]:
        source = "山" * 1799 + "\n\n" + "水" * 1799 + f"\n\n{tail}"
        tr = SentenceTranslator(
            db_path,
            service=service,
            knowledge_db_path=kb_path,
            llm_transport=httpx.MockTransport(handler),
            llm_max_concurrency=2,
        )

        @asynccontextmanager
        async def acquire():
            yield DocumentRuntime(service, tr, cache=cache)

        async def once() -> list[CompletedSegment]:
            segs: list[CompletedSegment] = []
            req = DocumentRequest(source, False, include_prompt_references=include_refs)
            async with aclosing(document_events(req, acquire)) as evs:
                async for ev in evs:
                    if isinstance(ev, CompletedSegment):
                        segs.append(ev)
            return segs

        try:
            return await once(), await once()
        finally:
            await tr.aclose()

    try:
        for tail in ("莫宁教授", "安娜小姐"):
            first, second = asyncio.run(run_doc(tail))
            assert len(first) == len(second) == 3
            assert first[2].result.outcome.dictionary_miss is True
            assert second[2].result.outcome.dictionary_miss is True
    finally:
        service.close()

    assert calls == 2


def test_pinned_prefix_single_unit_keeps_receipt_when_later_unit_upgrades_ambiguity(
    tmp_path, monkeypatch
) -> None:
    """In a >10,000-char pinned-prefix doc under max_units=1, a later unambiguous hit
    (欢迎椿来到港口) must NEVER upgrade Unit 0's ambiguous hit (椿姐) into
    <high_confidence_terms>; both units share the conservatively demoted
    <ambiguous_candidates> prefix while preserving accurate receipts and dictionary_miss."""
    from tests._product_test_helpers import make_terms_db
    from wuwaterm.models import TermRecord

    enable_llm_env(monkeypatch)
    db_path = tmp_path / "terms.db"
    make_terms_db(db_path, records=[TermRecord("resonator", "fixture", "1", "1", "椿", "Camellya")])
    service = build_term_service(db_path)
    filler = "\n\n".join(f"第{i}段：" + ("海风轻拂港口石阶。" * 100) for i in range(1, 13))
    tail = "欢迎椿来到港口"
    source = f"先聊聊椿姐吧。\n\n{filler}\n\n{tail}。"
    assert len(source) > WHOLE_DOC_BATCH_CHAR_LIMIT
    tail_start = source.index(tail)
    seen_users: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen_users.append(json.loads(req.content)["messages"][1]["content"])
        return httpx.Response(
            200, json={"choices": [{"message": {"content": "Translated."}, "finish_reason": "stop"}]}
        )

    async def run_scope(span: tuple[int, int]) -> list[CompletedSegment]:
        tr = SentenceTranslator(
            db_path, service=service, llm_transport=httpx.MockTransport(handler), llm_max_concurrency=2
        )

        @asynccontextmanager
        async def acquire():
            yield DocumentRuntime(service, tr)

        segs: list[CompletedSegment] = []
        try:
            req = DocumentRequest(
                source, False, scope=(span,), include_prompt_references=True,
                document_memory=True, max_units=1,
            )
            async with aclosing(document_events(req, acquire)) as evs:
                async for ev in evs:
                    if isinstance(ev, CompletedSegment):
                        segs.append(ev)
        finally:
            await tr.aclose()
        return segs

    try:
        segs_head = asyncio.run(run_scope((0, 6)))
        segs_tail = asyncio.run(run_scope((tail_start, tail_start + len(tail))))
    finally:
        service.close()

    assert len(segs_head) == 1 and len(segs_tail) == 1 and len(seen_users) == 2
    for user_msg in seen_users:
        assert "<high_confidence_terms>" not in user_msg
        assert "[Context signal: 0 exclusive Wuthering Waves terms detected" in user_msg
        amb_block = user_msg.split("<ambiguous_candidates>\n")[1].split("\n</ambiguous_candidates>")[0]
        assert "椿 -> Camellya [共鸣者]" in amb_block
    assert [i["source"] for i in (segs_head[0].result.prompt_references or {}).get("items", ())] == ["椿"]
    assert segs_head[0].result.outcome.dictionary_miss is True
    assert [i["source"] for i in (segs_tail[0].result.prompt_references or {}).get("items", ())] == ["椿"]
    assert segs_tail[0].result.outcome.dictionary_miss is False


@pytest.mark.parametrize(
    ("head_text", "short_query"),
    [
        ("natural echo", False),
        ("natural-echo", True),
        ("Echo filled the quiet cave.", False),
    ],
    ids=["lowercase_natural_echo_vs_Echo", "short_lowercase_echo_vs_Echo", "sentence_start_Echo_vs_mid_Echo"],
)
def test_pinned_prefix_english_homograph_demotes_across_units_and_keeps_receipts(
    tmp_path, monkeypatch, head_text, short_query
) -> None:
    """In >10,000-char en->zh docs where Unit 0 has lowercase 'echo' or sentence-start
    'Echo' and a later unit has mid-sentence 'Echo', the shared prefix must conservatively
    demote Echo to <ambiguous_candidates> (never <high_confidence_terms>), while both
    single-unit and batch paths keep accurate receipts and dictionary_miss."""
    from tests._product_test_helpers import make_terms_db
    from wuwaterm.models import TermRecord

    enable_llm_env(monkeypatch)
    db_path = tmp_path / "terms.db"
    make_terms_db(db_path, records=[TermRecord("core_term", "fixture", "1", "1", "声骸", "Echo")])
    service = build_term_service(db_path)
    filler = "\n\n".join(
        f"Section {i}: " + ("Calm winds drifted across the harbor lantern pier. " * 20)
        for i in range(1, 13)
    )
    tail = "Equip your Echo now."
    source = f"{head_text}\n\n{filler}\n\n{tail}"
    assert len(source) > WHOLE_DOC_BATCH_CHAR_LIMIT
    tail_start = source.index(tail)
    seen_users: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        seen_users.append(body["messages"][1]["content"])
        return httpx.Response(
            200, json={"choices": [{"message": {"content": "已翻译。"}, "finish_reason": "stop"}]}
        )

    async def run_scope(span: tuple[int, int]) -> CompletedSegment:
        tr = SentenceTranslator(
            db_path, service=service, llm_transport=httpx.MockTransport(handler), llm_max_concurrency=2
        )

        @asynccontextmanager
        async def acquire():
            yield DocumentRuntime(service, tr)

        segs: list[CompletedSegment] = []
        try:
            req = DocumentRequest(
                source, True, scope=(span,), include_prompt_references=True,
                document_memory=True, max_units=1,
            )
            async with aclosing(document_events(req, acquire)) as evs:
                async for ev in evs:
                    if isinstance(ev, CompletedSegment):
                        segs.append(ev)
        finally:
            await tr.aclose()
        assert len(segs) == 1
        return segs[0]

    try:
        head_seg = asyncio.run(run_scope((0, len(head_text))))
        tail_seg = asyncio.run(run_scope((tail_start, tail_start + len(tail))))
        tr_check = SentenceTranslator(db_path, service=service)
        analysis, rev, _ = tr_check.prepare_document_prefix(source, to_chinese=True)
        head_unit = tr_check._prepare_unit(
            head_text, to_chinese=True, pinned_analysis=analysis, pinned_revision=rev, unit_span=(0, len(head_text))
        )
        tail_unit = tr_check._prepare_unit(
            tail, to_chinese=True, pinned_analysis=analysis, pinned_revision=rev, unit_span=(tail_start, tail_start + len(tail))
        )
    finally:
        service.close()

    assert len(seen_users) == 2
    assert seen_users[0].split("</reference>")[0] == seen_users[1].split("</reference>")[0]
    for user_msg in seen_users:
        assert "<high_confidence_terms>" not in user_msg
        assert "[Context signal: 0 exclusive Wuthering Waves terms detected" in user_msg
        amb_block = user_msg.split("<ambiguous_candidates>\n")[1].split("\n</ambiguous_candidates>")[0]
        assert "Echo -> 声骸 [游戏专词]" in amb_block
    assert [i["source"] for i in (head_seg.result.prompt_references or {}).get("items", ())] == ["Echo"]
    assert [i["source"] for i in (tail_seg.result.prompt_references or {}).get("items", ())] == ["Echo"]
    assert head_unit.has_dictionary_refs is False
    assert tail_unit.has_dictionary_refs is True
    if short_query:
        assert head_seg.result.outcome.dictionary_miss is True


def test_match_receipt_items_enforces_tier_note_trust_and_case_isolation() -> None:
    """_match_receipt_items must never match an ambiguous local reference to a
    high-confidence plan reference, must honor conservative demotion, and must
    separate distinct notes, trust tiers, and categories."""
    from wuwaterm.sentence import _match_receipt_items
    from wuwaterm.term_matching import GlossaryReference
    from wuwaterm.translation_plan import glossary_record

    high_cam = GlossaryReference("椿", "椿", "Camellya", "resonator", "共鸣者", ambiguous=False)
    amb_cam = GlossaryReference("椿", "椿", "Camellya", "resonator", "共鸣者", ambiguous=True)
    high_echo = GlossaryReference("Echo", "声骸", "Echo", "core_term", "游戏专词", ambiguous=False)
    amb_echo = GlossaryReference("Echo", "声骸", "Echo", "core_term", "游戏专词", ambiguous=True)
    low_echo = GlossaryReference("echo", "声骸", "Echo", "core_term", "游戏专词", ambiguous=True)
    amb_cafe = GlossaryReference("Café", "咖啡馆", "Café", "location", "鸣潮地点", ambiguous=True)
    low_nfd_cafe = GlossaryReference("cafe\u0301", "咖啡馆", "Café", "location", "鸣潮地点", ambiguous=True)
    kb_official = GlossaryReference(
        "Meta", "梅塔", "Meta", "mentioned_npc", "角色/说话人",
        entity_id="fact_npc:梅塔:Meta", trust_tier="official_derived", ambiguous=True, note="官方中文代词用「祂」",
    )
    kb_other_note = GlossaryReference(
        "Meta", "梅塔", "Meta", "mentioned_npc", "角色/说话人",
        entity_id="fact_npc:梅塔:Meta", trust_tier="official_derived", ambiguous=True, note="",
    )
    kb_other_tier = GlossaryReference(
        "Meta", "梅塔", "Meta", "mentioned_npc", "角色/说话人",
        entity_id="fact_npc:梅塔:Meta", trust_tier="community_curated", ambiguous=True, note="官方中文代词用「祂」",
    )

    # 1. Ambiguous local ref MUST NOT match high-confidence plan ref (exact or folded case).
    assert _match_receipt_items([high_cam], [glossary_record(high_cam)], [amb_cam]) == set()
    assert _match_receipt_items([high_echo], [glossary_record(high_echo)], [amb_echo]) == set()
    assert _match_receipt_items([high_echo], [glossary_record(high_echo)], [low_echo]) == set()

    # 2. Locally high-confidence ref matches conservatively demoted ambiguous plan ref.
    assert _match_receipt_items([amb_cam], [glossary_record(amb_cam)], [high_cam]) == {glossary_record(amb_cam)}
    assert _match_receipt_items([amb_echo], [glossary_record(amb_echo)], [high_echo]) == {glossary_record(amb_echo)}

    # 3. Lowercase (including NFD) local ref matches canonical cased ambiguous plan ref.
    assert _match_receipt_items([amb_echo], [glossary_record(amb_echo)], [low_echo]) == {glossary_record(amb_echo)}
    assert _match_receipt_items([amb_cafe], [glossary_record(amb_cafe)], [low_nfd_cafe]) == {glossary_record(amb_cafe)}

    # 4. Different note or trust_tier never cross-match.
    assert _match_receipt_items([kb_official], [glossary_record(kb_official)], [kb_other_note]) == set()
    assert _match_receipt_items([kb_official], [glossary_record(kb_official)], [kb_other_tier]) == set()
    assert _match_receipt_items([kb_official], [glossary_record(kb_official)], [kb_official]) == {
        glossary_record(kb_official)
    }


def test_scanner_kb_mixed_case_en_zh_preserves_canonical_en_and_receipts() -> None:
    """KB senses without explicit canonical (canonical='') must populate ref.en from
    sense.source rather than lowercase display so mixed-case en->zh groups keep
    canonical en and never drop receipts in _match_receipt_items in either order."""
    from wuwaterm.sentence import _match_receipt_items
    from wuwaterm.term_matching import GlossarySense, UnifiedLexiconScanner
    from wuwaterm.translation_plan import glossary_record

    scanner = UnifiedLexiconScanner(
        (),
        (),
        frozenset(),
        (
            (
                True,
                GlossarySense(
                    "Meta", "梅塔", "mentioned_npc", "角色/说话人",
                    entity_id="fact_npc:梅塔:Meta", trust_tier="official_derived",
                    note="官方中文代词用「祂」",
                ),
            ),
            (
                True,
                GlossarySense(
                    "Café", "咖啡馆", "location", "鸣潮地点",
                    entity_id="loc:cafe", trust_tier="official_authoritative",
                ),
            ),
        ),
    )

    for groups, expected_en in (
        (("talk about meta.", "Meet Meta here."), "Meta"),
        (("Meet Meta here.", "talk about meta."), "Meta"),
        (("visit cafe\u0301 now.", "Meet at Café."), "Café"),
        (("Meet at Café.", "visit cafe\u0301 now."), "Café"),
    ):
        grouped, analysis = scanner.analyze_groups(groups, to_chinese=True)
        sent_items = [glossary_record(ref) for ref in analysis.references]
        assert len(analysis.references) == 1
        assert analysis.references[0].en == expected_en
        assert analysis.references[0].ambiguous is True
        for local_refs in grouped:
            assert len(local_refs) == 1
            assert local_refs[0].en == expected_en
            matched = _match_receipt_items(analysis.references, sent_items, local_refs)
            assert matched == {sent_items[0]}
