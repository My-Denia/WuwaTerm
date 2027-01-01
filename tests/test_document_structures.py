"""Document structure ownership, reassembly and shared attempt accounting."""

import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace

import pytest

from tests._product_test_helpers import ScriptedLlm, clear_llm_env, enable_llm_env
from wuwaterm.application import (
    Complete,
    CompletedSegment,
    DocumentPart,
    DocumentRequest,
    DocumentRuntime,
    DocumentStructure,
    Done,
    build_term_service,
    document_events,
    plan_document,
)
from wuwaterm.document_translation import document_parts
from wuwaterm.sentence import SentenceTranslator
from wuwaterm.translation_plan import OperationExecutionBudget


def _translate(sample_db, request, llm, *, budget=None):
    @asynccontextmanager
    async def acquire():
        translator = SentenceTranslator(sample_db, llm_transport=llm.transport)
        try:
            yield DocumentRuntime(build_term_service(sample_db), translator)
        finally:
            await translator.aclose()

    async def run():
        events = document_events(
            request, acquire, plan=plan_document(request), execution_budget=budget
        )
        segments = []
        async for event in events:
            if isinstance(event, CompletedSegment):
                segments.append(event)
        assert isinstance(event, Complete)
        assert event.model_calls == llm.calls
        return segments, event

    return asyncio.run(run())


def test_oversized_group_stays_on_client_between_two_model_calls(
    sample_db, monkeypatch
):
    enable_llm_env(monkeypatch)
    left, right = "夜色渐渐降临。", "清晨的天空亮了。"
    tags = [f"<tag{i}>" for i in range(300)]
    request = DocumentRequest(
        left + right,
        False,
        structures=tuple(DocumentStructure(len(left)) for _ in tags),
    )
    llm = ScriptedLlm("Night falls.", "Dawn breaks.")
    segments, end = _translate(sample_db, request, llm)
    assert end.reason is None and llm.calls == 2
    assert [s.result.parts for s in segments] == [
        (DocumentPart(0, 0, len(left), "Night falls."),),
        (DocumentPart(300, 0, len(right), " Dawn breaks."),),
    ]
    visible = [""] * (len(tags) + 1)
    for segment in segments:
        for part in segment.result.parts:
            visible[part.index] = part.text
    assert (
        visible[0]
        + "".join(tag + text for tag, text in zip(tags, visible[1:], strict=True))
        == "Night falls." + "".join(tags) + " Dawn breaks."
    )


def test_structure_offsets_survive_hard_cut_and_resume():
    source = "风" * 2100
    request = DocumentRequest(
        source, False, structures=(DocumentStructure(1), DocumentStructure(len(source)))
    )
    units, _ = plan_document(request)
    left, right = units
    assert document_parts(request, left)[-1] == DocumentPart(1, 0, 1799, "风" * 1799)
    assert document_parts(request, right) == (
        DocumentPart(1, 1799, 2099, "风" * 300),
        DocumentPart(2, 0, 0, ""),
    )
    dense = replace(
        request, structures=(DocumentStructure(1),) * 256 + (DocumentStructure(3),)
    )
    units, _ = plan_document(dense)
    assert [s.start for s in units] == [0, 3, 1800]
    assert [len(document_parts(dense, s)) for s in units] == [257, 2, 1]
    for scope in (None, ((3, len(source)),)):
        assert plan_document(replace(dense, done=(Done(0, 3),), scope=scope)) == (
            units,
            {3, 1800},
        )
    assert plan_document(
        DocumentRequest("", False, structures=(DocumentStructure(0),))
    ) == ((), set())

    # A group before the final scalar and the EOF group cannot be split
    # between two nonempty units. Leave the EOF group intact on the client.
    eof = DocumentRequest(
        "风", False, structures=(DocumentStructure(0),) * 200 + (DocumentStructure(1),) * 100
    )
    (only,), _ = plan_document(eof)
    parts = document_parts(eof, only)
    assert len(parts) == 201 and parts[-1] == DocumentPart(200, 0, 1, "风")


def test_protected_hints_do_not_enter_manuscript_or_history(sample_db, monkeypatch):
    enable_llm_env(monkeypatch)
    request = DocumentRequest(
        "  风吹过。  ",
        False,
        structures=(
            DocumentStructure(2, "hint"),
            DocumentStructure(2),
            DocumentStructure(6),
        ),
    )
    echo = ScriptedLlm(responder=lambda _, body, i: body["messages"][-1]["content"])
    segments, end = _translate(sample_db, request, echo)
    assert end.reason is None and echo.calls == 1
    (segment,) = segments
    assert segment.done.target == "风吹过。"
    assert segment.result.parts == (
        DocumentPart(0, 2, 2, ""),
        DocumentPart(1, 0, 0, ""),
        DocumentPart(2, 0, 4, "风吹过。"),
        DocumentPart(3, 0, 0, ""),
    )


@pytest.mark.parametrize(
    ("allow", "limit", "calls"), [(False, 2, 1), (True, 1, 1), (True, 2, 2)]
)
def test_plain_retry_requires_permission_and_a_call_slot(
    sample_db, monkeypatch, allow, limit, calls
):
    enable_llm_env(monkeypatch)
    request = DocumentRequest(
        "测试句子。", False, structures=(DocumentStructure(4),), fallback_to_plain=allow
    )
    llm = ScriptedLlm("Missing the marker.", "Plain fallback.")
    budget = OperationExecutionBudget.for_segments(1, max_total_calls=limit)
    segments, end = _translate(sample_db, request, llm, budget=budget)
    assert llm.calls == calls
    if calls == 1:
        assert not segments and end.error is not None
    else:
        assert end.reason is None and len(segments) == 1
        assert segments[0].done.target == "Plain fallback."
        assert segments[0].result.parts is None


def test_document_dictionary_substitution_is_opt_in(sample_db, monkeypatch):
    clear_llm_env(monkeypatch)
    request = DocumentRequest("今天使用了声骸", False)
    llm = ScriptedLlm()
    segments, end = _translate(sample_db, request, llm)
    assert not segments and end.error.error_code == "llm_unavailable"
    segments, end = _translate(
        sample_db, replace(request, fallback_to_dictionary=True), llm
    )
    assert end.reason is None and llm.calls == 0
    assert segments[0].result.outcome.kind == "dictionary_fallback"
    assert "Echo" in segments[0].done.target


def test_single_marker_keeps_both_translations_in_their_own_parts(sample_db, monkeypatch):
    enable_llm_env(monkeypatch)
    job = DocumentRequest("风吹过。", False, structures=(DocumentStructure(1),))
    echo = ScriptedLlm(responder=lambda _, body, i: body["messages"][-1]["content"])
    (segment,), end = _translate(sample_db, job, echo)
    assert end.reason is None
    assert segment.result.parts == (
        DocumentPart(0, 0, 1, "风"),
        DocumentPart(1, 0, 3, "吹过。"),
    )


def test_adjacent_markers_restart_offsets_even_with_empty_outer_parts():
    job = DocumentRequest(
        "甲乙丙", False, structures=tuple(DocumentStructure(i) for i in (0, 1, 1, 3))
    )
    (segment,), _ = plan_document(job)
    assert document_parts(job, segment) == (
        DocumentPart(0, 0, 0, ""),
        DocumentPart(1, 0, 1, "甲"),
        DocumentPart(2, 0, 0, ""),
        DocumentPart(3, 0, 2, "乙丙"),
        DocumentPart(4, 0, 0, ""),
    )


def test_batch_preparation_failure_delivers_no_completed_group(sample_db, monkeypatch):
    from wuwaterm.sentence import LLMTranslationError

    enable_llm_env(monkeypatch)

    def fail(*args, **kwargs):
        raise LLMTranslationError("unavailable", reason="upstream")

    monkeypatch.setattr(SentenceTranslator, "prepare_batch_request", fail)
    job = DocumentRequest("\n\n".join(["风吹过。" * 400] * 5), False)
    segments, end = _translate(sample_db, job, ScriptedLlm())
    assert not segments and end.reason == "error" and end.model_calls == 0
