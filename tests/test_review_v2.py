"""Review-v2 frozen coverage, alignment, and freshness contract."""

from __future__ import annotations

import hashlib
import json
import re
import sys
import time
from pathlib import Path

import pytest

from tests._product_test_helpers import exclusion_metadata_json, make_terms_db, resolution_context_for
from wuwaterm.application import project_review_report, review_pair
from wuwaterm.cjk_span import JIEBA_COMMIT, LEXICON_FILTER, _WORDS
from wuwaterm.constants import FREE_TEXT_LOCK_ZH_EXCLUSIONS_KEY
from wuwaterm.db import connect
from wuwaterm.lookup import TermService
from wuwaterm.models import TermRecord
from wuwaterm.review import (
    REASON_AMBIGUOUS_REPEAT,
    REASON_FOUND_OUTSIDE_REGION,
    REASON_NO_TARGET_REGION,
    REASON_NOT_A_TERM,
    REASON_ORDINARY_WORD,
    RULE_VERSION_V2,
    VERDICT_CONFLICT,
    VERDICT_NEEDS_REVIEW,
    VERDICT_NOT_EVALUATED,
    VERDICT_VERIFIED,
    ReviewRequestError,
    _allocate_occurrences,
    _matching_size,
    _paragraph_pairing,
    _ReviewIndex,
    _review_sentence_ranges_v2,
    _sentence_ranges,
    _sentence_ranges_v2,
)
from wuwaterm.sentence import SentenceTranslator, exact_lockable_sources, select_term_spans
from wuwaterm.text_spans import paragraph_ranges

ROOT = Path(__file__).resolve().parents[1]
FROZEN = {
    item["id"]: item
    for item in json.loads((ROOT / "tests" / "fixtures" / "review-v2-cases.json").read_text(encoding="utf-8"))
}
HEX64 = re.compile(r"^[0-9a-f]{64}$")
DECIMAL_WORD_CASE = {"source": "倍率为1.5，今汐登场。", "target": "With a multiplier of one and a half, Jinhsi appears.", "direction": "en"}
SYNTHETIC_META = (("schema_version", "synthetic-v1"), ("source_commit", "fixture-commit"))


@pytest.fixture()
def v2_service(tmp_path: Path) -> TermService:
    return TermService(
        make_terms_db(
            tmp_path / "review-v2.db",
            (
                TermRecord("character", "SyntheticCharacters.json", "character-jinhsi", "character-jinhsi", "今汐", "Jinhsi"),
                TermRecord("item", "SyntheticItems.json", "item-echo", "item-echo", "声骸", "Echo"),
            ),
            metadata=SYNTHETIC_META,
        )
    )


def _v2(service: TermService, case_id: str, **overrides):
    case = FROZEN[case_id]
    return review_pair(service, case["source"], case["target"], case["direction"], review_version=RULE_VERSION_V2, **overrides)


def _pair(service: TermService, source: str, target: str, direction: str = "en", **overrides):
    return review_pair(service, source, target, direction, review_version=RULE_VERSION_V2, **overrides)


def _finding_for(report, term: str):
    return next(item for item in report.findings if item.source_span.text == term)


def _span(text: str, start: int, end: int) -> dict[str, object]:
    return {"start": start, "end": end, "text": text[start:end]}


def _whole_alignment(case_id: str) -> list[dict[str, object]]:
    case = FROZEN[case_id]
    return [{"source": _span(case["source"], 0, len(case["source"])), "target": _span(case["target"], 0, len(case["target"]))}]


def _official_pair_for(report, index: int) -> dict[str, object]:
    finding = report.findings[index]
    return {
        "resolutions": ({"mention_id": finding.id, "choice": "official_pair", "candidate_id": finding.candidates[0].candidate_id},),
        "resolution_context": resolution_context_for(report),
    }


def _differing_counts(source: str, target: str) -> None:
    assert len(_review_sentence_ranges_v2(source)) != len(_review_sentence_ranges_v2(target))


@pytest.mark.parametrize(
    ("case_id", "verdicts", "evaluated", "not_evaluated", "target_spans"),
    (
        ("basic-zh-en", [VERDICT_VERIFIED], 1, 1, [(0, 6, "Jinhsi")]),
        ("basic-en-zh", [VERDICT_VERIFIED], 1, 1, [(0, 2, "今汐")]),
        ("decimal", [VERDICT_VERIFIED], 1, 1, [(8, 14, "Jinhsi")]),
        ("nonbmp", [VERDICT_VERIFIED], 1, 1, [(1, 7, "Jinhsi")]),
    ),
)
def test_frozen_single_region_oracles(v2_service, case_id, verdicts, evaluated, not_evaluated, target_spans):
    report = _v2(v2_service, case_id)
    assert [item.verdict for item in report.findings] == verdicts
    assert (report.coverage.evaluated, report.coverage.not_evaluated) == (evaluated, not_evaluated)
    assert [
        (item.target_span.start, item.target_span.end, item.target_span.text)
        for item in report.findings
        if item.target_span is not None
    ] == target_spans


def test_occurrence_allocator_and_decimal_segmentation(v2_service):
    assert _allocate_occurrences([[(0, 5)], [(0, 5)], [(10, 15)]]) == [(0, 5), None, (10, 15)]
    assert _matching_size([frozenset({(0, 5)}), frozenset({(0, 5)}), frozenset({(10, 15)})]) == 2
    assert _allocate_occurrences([[(0, 5)], [(5, 10)]]) == [(0, 5), (5, 10)]
    assert _allocate_occurrences([[(0, 1)]], budget=0) is None

    assigned = _allocate_occurrences([[(0, 5), (5, 10)], [(0, 5)]], budget=20000)
    taken = [span for span in assigned if span is not None]
    assert len(taken) == 2 and (taken[0][1] <= taken[1][0] or taken[1][1] <= taken[0][0])

    text = FROZEN["decimal"]["target"]
    assert len(_sentence_ranges(text)) == 2 and _sentence_ranges_v2(text) == [(0, len(text))]


def test_decimal_word_target_demonstrates_v2_coverage_gain(v2_service):
    v1 = review_pair(v2_service, **DECIMAL_WORD_CASE)
    v2 = review_pair(v2_service, **DECIMAL_WORD_CASE, review_version=RULE_VERSION_V2)
    assert [item.verdict for item in v1.findings] == [VERDICT_NOT_EVALUATED]
    assert (v1.coverage.evaluated, v1.coverage.not_evaluated) == (0, 2)
    assert [item.verdict for item in v2.findings] == [VERDICT_VERIFIED]
    assert (v2.coverage.evaluated, v2.coverage.not_evaluated) == (1, 1)
    assert v2.findings[0].target_span is not None and v2.findings[0].target_span.text == "Jinhsi"


@pytest.mark.parametrize("case_id", ("merge", "split"))
def test_frozen_explicit_merge_and_split_cover_both_terms(v2_service, case_id):
    report = _v2(v2_service, case_id, alignments=_whole_alignment(case_id))
    assert [item.verdict for item in report.findings] == [VERDICT_VERIFIED, VERDICT_VERIFIED]
    assert (report.coverage.evaluated, report.coverage.not_evaluated) == (2, 1)
    assert {item.target_span.text for item in report.findings if item.target_span} == {"Jinhsi", "Echo"}
    assert len({item.target_span.start for item in report.findings if item.target_span}) == 2


@pytest.mark.parametrize(
    ("case_id", "verdict", "spans"),
    (("merge", VERDICT_VERIFIED, ["Jinhsi", "Echo"]), ("split", VERDICT_VERIFIED, ["Jinhsi", "Echo"]), ("unmatched", VERDICT_NEEDS_REVIEW, [None, None])),
)
def test_frozen_mismatched_counts_pair_the_single_paragraph(v2_service, case_id, verdict, spans):
    report = _v2(v2_service, case_id)
    assert [item.verdict for item in report.findings] == [verdict, verdict]
    assert [item.target_span.text if item.target_span else None for item in report.findings] == spans
    assert (report.coverage.evaluated, report.coverage.not_evaluated) == (2, 1)
    assert len({item.target_span.start for item in report.findings if item.target_span}) == len([s for s in spans if s])


@pytest.mark.parametrize(
    ("case_id", "expected_reason", "overrides"),
    [
        ("repeat-shortage", REASON_AMBIGUOUS_REPEAT, {}),
        ("swapped", REASON_FOUND_OUTSIDE_REGION, {}),
        ("basic-zh-en", REASON_NO_TARGET_REGION, {"alignments": []}),
    ],
)
def test_frozen_unassessed_cases(v2_service, case_id, expected_reason, overrides):
    report = _v2(v2_service, case_id, **overrides)
    assert all(f.verdict == VERDICT_NOT_EVALUATED and f.reason == expected_reason and f.target_span is None for f in report.findings)
    assert report.coverage.evaluated == 0


def test_frozen_omitted_map_and_null_target(v2_service):
    case = FROZEN["omitted-map"]
    report = _v2(v2_service, "omitted-map", alignments=[{"source": _span(case["source"], 0, 5), "target": _span(case["target"], 0, 15)}])
    assert [item.verdict for item in report.findings] == [VERDICT_VERIFIED, VERDICT_NOT_EVALUATED]
    assert (report.coverage.evaluated, report.coverage.not_evaluated) == (1, 2) and report.findings[1].target_span is None

    basic = FROZEN["basic-zh-en"]
    null_target = _v2(v2_service, "basic-zh-en", alignments=[{"source": _span(basic["source"], 0, len(basic["source"])), "target": None}])
    assert null_target.findings[0].verdict == VERDICT_NOT_EVALUATED and null_target.findings[0].target_span is None


def test_list_markers_no_longer_split_a_sentence(v2_service):
    source = "一、机制\n\n1. 今汐登场。\n\n声骸出现。"
    target = "I. Mechanics\n\n1. Jinhsi appears.\n\nAn Echo appears."
    assert len(_review_sentence_ranges_v2(source)) == len(_review_sentence_ranges_v2(target)) == 3
    target_paragraphs = paragraph_ranges(target)
    assert len(paragraph_ranges(source)) == len(target_paragraphs) == 3

    report = _pair(v2_service, source, target)
    assert [item.verdict for item in report.findings] == [VERDICT_VERIFIED, VERDICT_VERIFIED]
    for finding, paragraph in zip(report.findings, target_paragraphs[1:], strict=True):
        assert finding.target_span is not None and paragraph[0] <= finding.target_span.start and finding.target_span.end <= paragraph[1]
    assert [item.target_span.text for item in report.findings] == ["Jinhsi", "Echo"] and report.coverage.evaluated == 2


@pytest.mark.parametrize(
    ("source", "target"),
    (
        ("一、机制\n\n今汐登场。\n\n声骸出现。机制。", "I. Mechanics\n\nAn Echo appears.\n\nJinhsi appears."),
        ("今汐登场。\n\n声骸出现。", "An Echo appears. Truly.\n\nJinhsi appears."),
    ),
)
def test_form_found_only_in_another_paragraph_is_not_credited(v2_service, source, target):
    _differing_counts(source, target)
    report = _pair(v2_service, source, target)
    assert [item.verdict for item in report.findings] == [VERDICT_NOT_EVALUATED] * 2
    assert [item.reason for item in report.findings] == [REASON_FOUND_OUTSIDE_REGION] * 2
    assert all(item.target_span is None for item in report.findings)


def test_unequal_paragraph_counts_and_guarded_shortage(v2_service):
    source, target = "今汐登场。\n\n声骸出现。", "Jinhsi appears. An Echo appears. Truly."
    _differing_counts(source, target)
    assert len(paragraph_ranges(source)) != len(paragraph_ranges(target))
    report = _pair(v2_service, source, target)
    assert [f.verdict for f in report.findings] == [VERDICT_NOT_EVALUATED] * 2
    assert [f.reason for f in report.findings] == [REASON_NO_TARGET_REGION] * 2
    assert (report.coverage.evaluated, report.coverage.not_evaluated) == (0, 3)

    s_rep, t_rep = "今汐与今汐。", "Jinhsi. Indeed."
    _differing_counts(s_rep, t_rep)
    rep = _pair(v2_service, s_rep, t_rep)
    assert all(f.verdict == VERDICT_NOT_EVALUATED and f.reason == REASON_AMBIGUOUS_REPEAT and f.target_span is None and f.candidates for f in rep.findings)
    resolved = _pair(v2_service, s_rep, t_rep, **_official_pair_for(rep, 1))
    assert all(f.verdict == VERDICT_NOT_EVALUATED and f.reason == REASON_AMBIGUOUS_REPEAT for f in resolved.findings)
    equal = _v2(v2_service, "repeat-shortage")
    assert all(f.verdict == VERDICT_NOT_EVALUATED and f.reason == REASON_AMBIGUOUS_REPEAT for f in equal.findings)


def test_regroupable_paragraph_mismatch_maps_mentions_on_original_target_offsets(v2_service):
    # The model turned the single newline before the last line into a blank
    # line, so the target has three paragraphs to the source's two while every
    # non-empty line is still there. The extra sentence in the first target
    # line only makes the sentence counts differ, which is what sends review
    # down the paragraph-pairing path at all.
    source = "今汐登场。\n\n声骸出现。\n夜色降临。"
    target = "Jinhsi appears. Truly.\n\nAn Echo appears.\n\nThe night falls."
    assert len(paragraph_ranges(source)) == 2
    assert len(paragraph_ranges(target)) == 3
    _differing_counts(source, target)

    alignments = _paragraph_pairing(source, target)
    assert [target[a.target.start : a.target.end] for a in alignments if a.target is not None] == [
        "Jinhsi appears. Truly.",
        "An Echo appears.\n\n",
        "The night falls.",
    ]

    report = _pair(v2_service, source, target)
    assert [f.verdict for f in report.findings] == [VERDICT_VERIFIED, VERDICT_VERIFIED]
    assert all(f.reason is None for f in report.findings)


def test_guarded_mentions_compete_for_an_inflected_occurrence(tmp_path, v2_service):
    service = _plural_service(tmp_path, TermRecord("item", "fixture", "echoes", "echoes", "今汐", "Echoes"))
    source, target = "今汐与声骸。", "Echoes. Indeed."
    _differing_counts(source, target)

    report = _pair(service, source, target)
    assert [f.verdict for f in report.findings] == [VERDICT_NOT_EVALUATED] * 2
    assert [f.reason for f in report.findings] == [REASON_AMBIGUOUS_REPEAT] * 2
    assert [f.verdict for f in _pair(service, source, target, **_official_pair_for(report, 1)).findings] == [VERDICT_NOT_EVALUATED] * 2

    r_two = _pair(service, source, "Echoes and an Echo. Indeed.")
    assert [f.verdict for f in r_two.findings] == [VERDICT_VERIFIED] * 2
    assert {f.target_span.text for f in r_two.findings} == {"Echoes", "Echo"}

    r_both = _pair(service, source, "Echoes and Echoes. Indeed.")
    assert [f.verdict for f in r_both.findings] == [VERDICT_VERIFIED] * 2 and len({f.target_span.start for f in r_both.findings}) == 2

    r_unrel = _pair(v2_service, source, "Jinhsi and an Echo. Indeed.")
    assert [f.verdict for f in r_unrel.findings] == [VERDICT_VERIFIED] * 2
    assert [f.target_span.text for f in r_unrel.findings] == ["Jinhsi", "Echo"]


_V, _NR = VERDICT_VERIFIED, VERDICT_NEEDS_REVIEW
_OUTSIDE = (VERDICT_NOT_EVALUATED, REASON_FOUND_OUTSIDE_REGION)
_AMBIGUOUS = (VERDICT_NOT_EVALUATED, REASON_AMBIGUOUS_REPEAT)
_NA = (VERDICT_NOT_EVALUATED, REASON_NOT_A_TERM)
_ORDINARY = (VERDICT_NOT_EVALUATED, REASON_ORDINARY_WORD)
_C = (VERDICT_CONFLICT, None)
_LONGER_ONLY = ("声骸与声骸套装。", "Echo Set.")
_SHORT_CONFIRMED = {0: ("official_pair", "Echo")}

_OCCURRENCE_CASES = (
    ("exact", "今汐登场。", "Jinhsi appears.", [(_V, "Jinhsi")], None),
    ("inflected", "声骸出现。", "Echoes appear.", [(_V, "Echoes")], None),
    ("inflection competes", "回响与声骸。", "Echoes.", [_AMBIGUOUS, _AMBIGUOUS], [_AMBIGUOUS, _AMBIGUOUS]),
    ("nested, both present", "声骸与声骸套装。", "Echo and Echo Set.", [(_V, "Echo"), (_V, "Echo Set")], None),
    ("nested, order swapped", "声骸与声骸套装。", "Echo Set and Echo.", [(_V, "Echo"), (_V, "Echo Set")], None),
    ("nested, shorter missing", "声骸与声骸套装。", "Echo Set.", [(_NR, None), (_V, "Echo Set")], None),
    ("repeated, one occurrence", "今汐与今汐。", "Jinhsi.", [_AMBIGUOUS, _AMBIGUOUS], [_AMBIGUOUS, _AMBIGUOUS]),
    ("shifted to the other paragraph", "今汐登场。\n\n声骸出现。", "An Echo appears.\n\nJinhsi appears.", [_OUTSIDE, _OUTSIDE], None),
    ("missing entirely", "今汐登场。", "Someone appears.", [(_NR, None)], None),
    ("unrelated terms", "今汐与声骸。", "Jinhsi and an Echo.", [(_V, "Jinhsi"), (_V, "Echo")], None),
)
_OCCURRENCE_ACTIONS = (
    ("longer dismissed", *_LONGER_ONLY, [(_V, "Echo"), _NA], None, {1: "not_a_term"}, ()),
    ("longer dismissed, shorter confirmed", *_LONGER_ONLY, [(_V, "Echo"), _NA], None, {0: "official_pair", 1: "not_a_term"}, ()),
    ("longer excluded", *_LONGER_ONLY, [(_V, "Echo"), _ORDINARY], None, {}, ("声骸套装",)),
    ("longer excluded, shorter confirmed", *_LONGER_ONLY, [(_V, "Echo"), _ORDINARY], None, {0: "official_pair"}, ("声骸套装",)),
    ("longer excluded but confirmed", *_LONGER_ONLY, [(_NR, None), (_V, "Echo Set")], None, {1: "official_pair"}, ("声骸套装",)),
    ("shorter confirmed, longer a term", *_LONGER_ONLY, [_C, (_V, "Echo Set")], None, {0: "official_pair"}, ()),
)
_RESOLUTION_STATES = (
    ("unresolved", {}, ()),
    ("selected Echo Set", {1: ("official_pair", "Echo Set")}, ()),
    ("selected Starlight", {1: ("official_pair", "Starlight")}, ()),
    ("dismissed", {1: ("not_a_term", None)}, ()),
    ("excluded", {}, ("星辉",)),
)
_RESOLUTION_STRUCTURES = (
    ("nested present", "Echo and Echo Set.", {"unresolved": [(_V, "Echo"), (_V, "Echo Set")], "selected Echo Set": [(_V, "Echo"), (_V, "Echo Set")], "selected Starlight": [(_V, "Echo"), _C], "dismissed": [(_V, "Echo"), _NA], "excluded": [(_V, "Echo"), _ORDINARY]}),
    ("nested shorter missing", "Echo Set.", {"unresolved": [_C, (_V, "Echo Set")], "selected Echo Set": [_C, (_V, "Echo Set")], "selected Starlight": [(_NR, None), _C], "dismissed": [(_V, "Echo"), _NA], "excluded": [(_V, "Echo"), _ORDINARY]}),
    ("inflected", "Echoes and Echo Set.", {"unresolved": [(_V, "Echoes"), (_V, "Echo Set")], "selected Echo Set": [(_V, "Echoes"), (_V, "Echo Set")], "selected Starlight": [(_V, "Echoes"), _C], "dismissed": [(_V, "Echoes"), _NA], "excluded": [(_V, "Echoes"), _ORDINARY]}),
    ("unrelated", "Echo and Starlight.", {"unresolved": [(_V, "Echo"), (_V, "Starlight")], "selected Echo Set": [(_V, "Echo"), _C], "selected Starlight": [(_V, "Echo"), (_V, "Starlight")], "dismissed": [(_V, "Echo"), _NA], "excluded": [(_V, "Echo"), _ORDINARY]}),
)
_OCCURRENCE_RESOLUTIONS = tuple(
    (f"{structure}, 星辉 {state}", "声骸与星辉。", target, expected[state], None, {**_SHORT_CONFIRMED, **actions}, excluded)
    for structure, target, expected in _RESOLUTION_STRUCTURES
    for state, actions, excluded in _RESOLUTION_STATES
)
_OWN_CANDIDATES = (
    ("own longer candidate, unresolved", "回音出现。", "Echo Set appears.", [(_V, "Echo Set")], None, {}, ()),
    ("own longer candidate, Echo confirmed, only Echo Set", "回音出现。", "Echo Set appears.", [_C], None, {0: ("official_pair", "Echo")}, ()),
    ("own longer candidate, Echo confirmed, both", "回音出现。", "Echo Set and Echo appear.", [(_V, "Echo", 13)], None, {0: ("official_pair", "Echo")}, ()),
)
_OCCURRENCE_MATRIX = tuple((*row, {}, ()) for row in _OCCURRENCE_CASES) + _OCCURRENCE_ACTIONS + _OCCURRENCE_RESOLUTIONS + _OWN_CANDIDATES


def _matrix_service(tmp_path: Path, excluded: tuple[str, ...]) -> TermService:
    metadata = list(SYNTHETIC_META)
    if excluded:
        metadata.append((FREE_TEXT_LOCK_ZH_EXCLUSIONS_KEY, exclusion_metadata_json([(s, 12, 2) for s in sorted(excluded)])))
    return TermService(
        make_terms_db(
            tmp_path / "occurrence-matrix.db",
            (
                *_PLURAL_RECORDS,
                TermRecord("character", "fixture", "jinhsi", "jinhsi", "今汐", "Jinhsi"),
                TermRecord("item", "fixture", "echo-set", "echo-set", "声骸套装", "Echo Set"),
                TermRecord("item", "fixture", "echoes", "echoes", "回响", "Echoes"),
                TermRecord("item", "fixture", "xinghui-set", "xinghui-set", "星辉", "Echo Set"),
                TermRecord("character", "fixture", "xinghui", "xinghui", "星辉", "Starlight"),
                TermRecord("item", "fixture", "huiyin", "huiyin", "回音", "Echo"),
                TermRecord("item", "fixture", "huiyin-set", "huiyin-set", "回音", "Echo Set"),
            ),
            metadata=metadata,
        )
    )


@pytest.mark.parametrize("path", ("equal", "guarded"))
@pytest.mark.parametrize(("case", "source", "target", "equal", "guarded", "actions", "excluded"), _OCCURRENCE_MATRIX, ids=[r[0] for r in _OCCURRENCE_MATRIX])
def test_occurrence_matrix(tmp_path, path, case, source, target, equal, guarded, actions, excluded):
    """The judge and the guard read one occurrence model on both mapping paths."""
    service = _matrix_service(tmp_path, excluded)
    expected = equal
    if path == "guarded":
        source, target = "一、" + source + "机制。", "I. " + target
        _differing_counts(source, target)
        assert len(paragraph_ranges(source)) == len(paragraph_ranges(target))
        expected = guarded or equal
    else:
        assert len(_review_sentence_ranges_v2(source)) == len(_review_sentence_ranges_v2(target))

    report = _pair(service, source, target)
    if actions:
        resolutions = []
        for index, action in sorted(actions.items()):
            choice, form = action if isinstance(action, tuple) else (action, None)
            finding = report.findings[index]
            resolution = {"mention_id": finding.id, "choice": choice}
            if choice == "official_pair":
                resolution["candidate_id"] = next(c.candidate_id for c in finding.candidates if form is None or c.en == form)
            resolutions.append(resolution)
        report = _pair(service, source, target, resolutions=tuple(resolutions), resolution_context=resolution_context_for(report))

    offset = 3 if path == "guarded" else 0
    actual = [
        (item.verdict, item.reason)
        if item.verdict == VERDICT_NOT_EVALUATED
        else (item.verdict, item.target_span.text if item.target_span else None)
        if len(want) == 2
        else (item.verdict, item.target_span.text, item.target_span.start - offset)
        for item, want in zip(report.findings, expected, strict=True)
    ]
    assert actual == expected, case


def test_guarded_paragraph_performance_and_no_form_verdicts(v2_service):
    source = "、".join(["今汐", "声骸"] * 200) + "。"
    target = ", ".join(["Jinhsi", "Echo"] * 140) + ". Indeed."
    assert len(source) <= 2000 and len(target) <= 2000
    _differing_counts(source, target)
    # CPU time, not wall clock: this asserts what the review costs, and it does
    # no I/O. The budget is an order of magnitude rather than a tight one
    # because the defect it pins is one: the guarded-paragraph claim overlap
    # compared every pair of claims, which turned this 400-mention paragraph
    # from 0.05 s into 35 s (#265). A ratio against a shorter version of the
    # same pair cannot stand in for it - the full pair already costs 3.1x the
    # half one, most of the 4x a quadratic regression would show. What is left
    # to allow for is the line tracer: PEP 669 arrives in 3.12, so only the
    # 3.11 leg pays a per-line hook, and the same review costs 44 ms plain,
    # about 0.3 s under coverage, and 1.06-1.16 s on the two-core runner where
    # that leg runs three workers wide. 4 s is three times the worst of those
    # readings and still more than eight times under the regression.
    budget = 1.0 if sys.gettrace() is None else 4.0
    started = time.process_time()
    perf_report = _pair(v2_service, source, target)
    assert {item.reason for item in perf_report.findings} == {REASON_AMBIGUOUS_REPEAT}
    assert time.process_time() - started < budget

    s2, t2 = "今汐登场。\n\n声骸出现。", "Someone appears. Truly.\n\nSomething appears."
    _differing_counts(s2, t2)
    r2 = _pair(v2_service, s2, t2)
    assert [f.verdict for f in r2.findings] == [VERDICT_NEEDS_REVIEW] * 2 and all(f.target_span is None for f in r2.findings)
    assert [f.verdict for f in _pair(v2_service, s2, t2, **_official_pair_for(r2, 0)).findings] == [VERDICT_CONFLICT, VERDICT_NEEDS_REVIEW]


def test_v2_reason_and_wire_shape_contracts(v2_service):
    reasons = {REASON_NOT_A_TERM, REASON_ORDINARY_WORD, REASON_NO_TARGET_REGION, REASON_FOUND_OUTSIDE_REGION, REASON_AMBIGUOUS_REPEAT}
    baseline = _v2(v2_service, "basic-zh-en")
    case = FROZEN["basic-zh-en"]
    by_reason = {
        REASON_NOT_A_TERM: _v2(
            v2_service, "basic-zh-en",
            resolutions=({"mention_id": baseline.findings[0].id, "choice": "not_a_term"},),
            resolution_context=resolution_context_for(baseline),
        ),
        REASON_NO_TARGET_REGION: _v2(v2_service, "basic-zh-en", alignments=[{"source": _span(case["source"], 0, len(case["source"])), "target": None}]),
        REASON_FOUND_OUTSIDE_REGION: _v2(v2_service, "swapped"),
        REASON_AMBIGUOUS_REPEAT: _pair(v2_service, "今汐与今汐。", "Jinhsi. Indeed."),
    }
    for reason, report in by_reason.items():
        assert {item.reason for item in report.findings} == {reason}

    unmatched = _v2(v2_service, "unmatched")
    conflict = _v2(v2_service, "unmatched", **_official_pair_for(unmatched, 0))
    assert VERDICT_CONFLICT in {item.verdict for item in conflict.findings}
    for report in (*by_reason.values(), baseline, unmatched, conflict, _v2(v2_service, "repeat-shortage")):
        for item in report.findings:
            assert (item.reason in reasons) if item.verdict == VERDICT_NOT_EVALUATED else (item.reason is None)

    v1 = review_pair(v2_service, **DECIMAL_WORD_CASE)
    assert [item.verdict for item in v1.findings] == [VERDICT_NOT_EVALUATED] and v1.findings[0].reason is None

    body_reason = project_review_report(by_reason[REASON_FOUND_OUTSIDE_REGION], "request-reason")
    assert body_reason["findings"]
    for finding in body_reason["findings"]:
        assert set(finding) == {"candidates", "candidates_truncated", "id", "rule_id", "source_span", "target_span", "verdict"}

    body = project_review_report(baseline, "request-v2")
    assert set(body) == {"coverage", "dictionary", "findings", "matcher_revision", "request_id", "rule_version", "source_revision", "target_revision", "truncated"}
    assert body["rule_version"] == RULE_VERSION_V2 and HEX64.fullmatch(body["matcher_revision"])
    legacy = project_review_report(review_pair(v2_service, "今汐。", "Jinhsi.", "en"), "request-v1")
    assert legacy["rule_version"] == "review-v1" and "matcher_revision" not in legacy
    assert set(body["dictionary"]) == {"schema_version", "source_commit", "term_count", "revision"} and HEX64.fullmatch(body["dictionary"]["revision"])
    cands = body["findings"][0]["candidates"]
    assert cands and all(set(item) == {"candidate_id", "category", "en", "sources", "zh"} and HEX64.fullmatch(item["candidate_id"]) for item in cands)


def test_snapshot_revision_and_bounded_review_snapshot(v2_service, monkeypatch):
    first = _v2(v2_service, "basic-zh-en")
    first_cand = first.findings[0].candidates[0].candidate_id
    with connect(v2_service.db_path) as conn:
        conn.execute("UPDATE terms SET source_id = ? WHERE source_id = ?", ("character-jinhsi-changed", "character-jinhsi"))
        conn.commit()
    second = _v2(v2_service, "basic-zh-en")
    assert first.dictionary.term_count == second.dictionary.term_count == 2
    assert first.dictionary.revision != second.dictionary.revision and first_cand != second.findings[0].candidates[0].candidate_id

    for method in ("metadata", "term_count", "entries"):
        monkeypatch.setattr(v2_service, method, lambda m=method: pytest.fail(f"v2 must not make a separate {m} read"))
    report = _v2(v2_service, "basic-zh-en")
    assert report.dictionary.term_count == 2 and HEX64.fullmatch(report.dictionary.revision or "")


def test_current_candidate_resolution_and_not_a_term_context(v2_service):
    baseline = _v2(v2_service, "basic-zh-en")
    finding = baseline.findings[0]
    resolutions = ({"mention_id": finding.id, "choice": "official_pair", "candidate_id": finding.candidates[0].candidate_id},)
    context = resolution_context_for(baseline)

    assert _v2(v2_service, "basic-zh-en", resolutions=resolutions, resolution_context=context).findings[0].verdict == VERDICT_VERIFIED

    for ctx_override, res_override, match in (
        (None, resolutions, "resolution_context"),
        ({**context, "dictionary_revision": "0" * 64}, resolutions, "stale"),
        (context, ({**resolutions[0], "candidate_id": "f" * 64},), "not current"),
    ):
        kw = {"resolutions": res_override, **({"resolution_context": ctx_override} if ctx_override is not None else {})}
        with pytest.raises(ReviewRequestError, match=match) as caught:
            _v2(v2_service, "basic-zh-en", **kw)
        assert caught.value.code == "invalid_request"

    not_a_term = _v2(v2_service, "basic-zh-en", resolutions=({"mention_id": finding.id, "choice": "not_a_term"},), resolution_context=context)
    assert not_a_term.findings[0].verdict == VERDICT_NOT_EVALUATED


@pytest.mark.parametrize(
    "mutate",
    (
        lambda s, t: [{"source": _span(s, 0, 2), "target": _span(t, 0, 6)}, {"source": _span(s, 1, 3), "target": _span(t, 7, 11)}],
        lambda s, t: [{"source": _span(s, 0, 2), "target": _span(t, 7, 11)}, {"source": _span(s, 3, 5), "target": _span(t, 0, 6)}],
        lambda s, t: [{"source": {"start": 0, "end": len(s) + 1, "text": s}, "target": _span(t, 0, len(t))}],
        lambda s, t: [{"source": {"start": True, "end": 2, "text": s[:2]}, "target": _span(t, 0, 6)}],
        lambda s, t: [{"source": {"start": 0, "end": 2, "text": "stale"}, "target": _span(t, 0, 6)}],
        lambda s, t: [{"source": _span(s, 1, len(s)), "target": _span(t, 0, len(t))}],
        lambda s, t: [{"source": _span(s, 0, len(s)), "target": _span(t, 0, len(t)), "unknown": True}],
    ),
    ids=("source-overlap", "target-unordered", "out-of-bounds", "boolean-offset", "stale-text", "term-cut", "unknown-key"),
)
def test_invalid_alignment_shapes_fail_closed(v2_service, mutate):
    with pytest.raises(ReviewRequestError) as caught:
        _pair(v2_service, "今汐。声骸。", "Jinhsi. Echo.", alignments=mutate("今汐。声骸。", "Jinhsi. Echo."))
    assert caught.value.code == "invalid_request"


def test_more_than_64_alignments_and_version_validation(v2_service):
    source, target = "x" * 65, "y" * 65
    alignments = [{"source": _span(source, i, i + 1), "target": _span(target, i, i + 1)} for i in range(65)]
    for kw in ({"review_version": RULE_VERSION_V2, "alignments": alignments}, {"alignments": []}, {"review_version": "review-v3"}):
        with pytest.raises(ReviewRequestError) as caught:
            review_pair(v2_service, source if "alignments" in kw and len(kw["alignments"]) == 65 else "今汐。", target if "alignments" in kw and len(kw["alignments"]) == 65 else "Jinhsi.", "en", **kw)
        assert caught.value.code == "invalid_request"


def test_frozen_before_after_measurement(v2_service):
    def summarize(report):
        return {
            "evaluated": report.coverage.evaluated,
            "not_evaluated": report.coverage.not_evaluated,
            "verdicts": [item.verdict for item in report.findings],
            "target_spans": [None if item.target_span is None else {"start": item.target_span.start, "end": item.target_span.end, "text": item.target_span.text} for item in report.findings],
        }

    matrix = {}
    for case_id in ("basic-zh-en", "basic-en-zh", "decimal", "decimal-word", "merge", "split", "repeat-shortage", "swapped", "unmatched", "omitted-map", "nonbmp"):
        case = DECIMAL_WORD_CASE if case_id == "decimal-word" else FROZEN[case_id]
        v1 = review_pair(v2_service, case["source"], case["target"], case["direction"])
        overrides = {}
        if case_id in {"merge", "split"}:
            overrides["alignments"] = _whole_alignment(case_id)
        elif case_id == "omitted-map":
            overrides["alignments"] = [{"source": _span(case["source"], 0, 5), "target": _span(case["target"], 0, 15)}]
        v2 = review_pair(v2_service, **case, review_version=RULE_VERSION_V2, **overrides) if case_id == "decimal-word" else _v2(v2_service, case_id, **overrides)
        matrix[case_id] = {"v1": summarize(v1), "v2": summarize(v2)}

    assert matrix["decimal"]["v2"]["verdicts"] == [VERDICT_VERIFIED]
    assert matrix["decimal-word"]["v1"]["verdicts"] == [VERDICT_NOT_EVALUATED] and matrix["decimal-word"]["v2"]["verdicts"] == [VERDICT_VERIFIED]
    for cid in ("merge", "split"):
        assert matrix[cid]["v2"]["verdicts"].count(VERDICT_VERIFIED) == 2 and matrix[cid]["v1"]["verdicts"].count(VERDICT_VERIFIED) < 2
    assert matrix["swapped"]["v2"]["verdicts"].count(VERDICT_VERIFIED) == 0
    assert matrix["unmatched"]["v2"]["verdicts"].count(VERDICT_VERIFIED) == 0
    assert matrix["omitted-map"]["v2"]["verdicts"].count(VERDICT_VERIFIED) == 1
    assert matrix["repeat-shortage"]["v2"]["verdicts"].count(VERDICT_VERIFIED) == 0
    print("FROZEN_REVIEW_METRICS=" + json.dumps(matrix, ensure_ascii=False, sort_keys=True))


_ONE_CHARACTER_RECORDS = (
    TermRecord("speaker", "fixture", "wo", "wo", "我", "Rover"),
    TermRecord("core_term", "fixture", "rover", "rover", "漂泊者", "Rover"),
    TermRecord("resonator", "fixture", "xin", "xin", "心", "Hsin"),
    TermRecord("speaker", "fixture", "xin-speaker", "xin-speaker", "心", "Hsin"),
    TermRecord("resonator", "fixture", "chun", "chun", "椿", "Camellya"),
    TermRecord("echo", "fixture", "jiao", "jiao", "角", "Jué"),
    TermRecord("item", "fixture", "yan", "yan", "盐", "Salt"),
    TermRecord("item", "fixture", "mi", "mi", "米", "Rice"),
    TermRecord("resonator", "fixture", "jinhsi", "jinhsi", "今汐", "Jinhsi"),
    TermRecord("core_term", "fixture", "echo", "echo", "声骸", "Echo"),
    TermRecord("resonator", "fixture", "jia", "jia", "甲", "A"),
)


def _one_character_service(tmp_path: Path) -> TermService:
    return TermService(make_terms_db(tmp_path / "one-character-v2.db", _ONE_CHARACTER_RECORDS, metadata=SYNTHETIC_META))


def _v2_surfaces(service: TermService, source: str) -> set[str]:
    report = _pair(service, source, "placeholder")
    assert report.rule_version == RULE_VERSION_V2
    return {item.source_span.text for item in report.findings}


def test_review_v2_one_character_mentions_and_compounds(tmp_path):
    service = _one_character_service(tmp_path)
    for source, expected in (
        ("盐和米不是一句术语。", set()), ("椿加入队伍。", {"椿"}), ("和椿加入队伍。", {"椿"}),
        ("请让椿加入队伍。", {"椿"}), ("今汐装备了声骸。", {"今汐", "声骸"}), ("我是漂泊者。", {"漂泊者"}),
        ("心里想着今汐。", {"今汐"}), ("角色提到香椿和声骸。", {"声骸"}), ("香椿", set()), ("椿树", set()),
        ("欢迎椿", {"椿"}), ("快找椿", {"椿"}), ("给椿。", {"椿"}), ("A joins the party.", set()),
        ("香椿拌豆腐。", set()), ("院子里的臭椿长高了。", set()), ("老椿树发芽了。", set()),
        ("春椿茶庄开业了。", set()), ("椿芽很香。", set()), ("椿木很硬。", set()), ("椿皮可以入药。", set()),
        ("心很重要。", set()), ("她的心很痛。", set()), ("和心一起。", set()), ("心情很好。", set()),
    ):
        assert _v2_surfaces(service, source) == expected, source

    missing = _finding_for(_pair(service, "心加入队伍。", "A joins the party."), "心")
    assert missing.verdict == VERDICT_NEEDS_REVIEW and missing.target_span is None
    found = _finding_for(_pair(service, "心加入队伍。", "Hsin joins the party."), "心")
    assert found.verdict == VERDICT_VERIFIED and found.target_span.text == "Hsin"

    for source, translated, mistranslated in (
        ("欢迎椿来到黑海岸。", "Welcome Camellya to the Black Shores.", "Welcome Chun to the Black Shores."),
        ("快找椿商量对策。", "Find Camellya quickly to discuss the plan.", "Find Chun quickly to discuss the plan."),
        ("给椿。", "Give it to Camellya.", "Give it to Chun."),
    ):
        bad = _finding_for(_pair(service, source, mistranslated), "椿")
        assert bad.verdict == VERDICT_NEEDS_REVIEW and bad.target_span is None
        good = _finding_for(_pair(service, source, translated), "椿")
        assert good.verdict == VERDICT_VERIFIED and good.target_span is not None and good.target_span.text == "Camellya"


def test_review_v2_unknown_mention_cross_word_drops_and_matcher_revision(sample_db, tmp_path):
    service = _one_character_service(tmp_path)
    base_one = _pair(service, "椿加入队伍。", "placeholder")
    with pytest.raises(ReviewRequestError, match="does not match a finding") as caught:
        _pair(service, "椿加入队伍。", "placeholder", resolutions=({"mention_id": "0:1:nope", "choice": "not_a_term"},), resolution_context=resolution_context_for(base_one))
    assert caught.value.code == "invalid_request"

    svc = TermService(sample_db)
    current = _pair(svc, "回声骸骨", "placeholder")
    assert current.rule_version == RULE_VERSION_V2 and not current.findings
    removed = next(item for item in review_pair(svc, "回声骸骨", "placeholder", "en").findings if item.source_span.text == "声骸")
    with pytest.raises(ReviewRequestError, match="does not match a finding") as c2:
        _pair(svc, "回声骸骨", "placeholder", resolutions=({"mention_id": removed.id, "choice": "not_a_term"},), resolution_context=resolution_context_for(current))
    assert c2.value.code == "invalid_request"
    assert {item.source_span.text for item in _pair(svc, "给安可装备声骸。", "placeholder").findings} == {"安可", "声骸"}

    report = _pair(svc, "给安可装备声骸。", "placeholder")
    assert HEX64.fullmatch(report.matcher_revision or "")
    finding = _finding_for(report, "安可")
    resolutions = ({"mention_id": finding.id, "choice": "not_a_term"},)
    old = {"source_revision": report.source_revision, "rule_version": report.rule_version, "dictionary_revision": report.dictionary.revision}
    for ctx_extra, match in (({}, "stale"), ({"matcher_revision": ""}, "not valid"), ({"matcher_revision": "0" * 64}, "stale")):
        with pytest.raises(ReviewRequestError, match=match) as err:
            _pair(svc, "给安可装备声骸。", "placeholder", resolutions=resolutions, resolution_context={**old, **ctx_extra})
        assert err.value.code == "invalid_request"
    accepted = _pair(svc, "给安可装备声骸。", "placeholder", resolutions=resolutions, resolution_context={**old, "matcher_revision": report.matcher_revision})
    assert {item.source_span.text for item in accepted.findings} == {"安可", "声骸"}
    assert next(item for item in accepted.findings if item.id == finding.id).verdict == VERDICT_NOT_EVALUATED

    legacy_payload = json.dumps(["wuwaterm-cjk-matcher-v1", JIEBA_COMMIT, LEXICON_FILTER, sorted(_WORDS)], ensure_ascii=False, separators=(",", ":")).encode()
    old_hash = hashlib.sha256(legacy_payload).hexdigest()
    b2 = _pair(svc, "Echo.", "使用声骸。", "zh")
    assert HEX64.fullmatch(b2.matcher_revision or "") and b2.matcher_revision != old_hash
    f2 = _finding_for(b2, "Echo")
    res2 = ({"mention_id": f2.id, "choice": "not_a_term"},)
    three_key = {"source_revision": b2.source_revision, "rule_version": b2.rule_version, "dictionary_revision": b2.dictionary.revision}
    with pytest.raises(ReviewRequestError, match="stale") as s2:
        _pair(svc, "Echo.", "使用声骸。", "zh", resolutions=res2, resolution_context={**three_key, "matcher_revision": old_hash})
    assert s2.value.code == "invalid_request"
    legacy = _pair(svc, "Echo.", "使用声骸。", "zh", resolutions=res2, resolution_context=three_key, require_matcher_revision=False)
    assert next(item for item in legacy.findings if item.id == f2.id).verdict == VERDICT_NOT_EVALUATED


def test_review_v2_target_cross_word_and_veto_cases(sample_db):
    service = TermService(sample_db)
    for source, target, term, extra in (
        ("Echo.", "回声骸骨。", "Echo", {}),
        ("Encore.", "平安可贵。", "Encore", {}),
        ("Echo.", "回声骸骨。", "Echo", {"alignments": ({"source": _span("Echo.", 0, 4), "target": _span("回声骸骨。", 1, 5)},)}),
        ("Echo.", "平安。回声骸骨。", "Echo", {"alignments": ({"source": _span("Echo.", 0, 4), "target": _span("平安。回声骸骨。", 0, 3)},)}),
    ):
        finding = _finding_for(_pair(service, source, target, "zh", **extra), term)
        assert finding.verdict == VERDICT_NEEDS_REVIEW and finding.target_span is None

    echoes = [item for item in _pair(service, "Echo and Echo.", "声骸与回声骸骨。", "zh").findings if item.source_span.text == "Echo"]
    assert len(echoes) == 2 and all(i.verdict == VERDICT_NOT_EVALUATED and i.reason == REASON_AMBIGUOUS_REPEAT and i.target_span is None for i in echoes)


@pytest.mark.parametrize(("source", "target", "term", "zh"), [("Echo.", "回声骸骨。", "Echo", "声骸"), ("Encore.", "平安可贵。", "Encore", "安可")])
def test_review_v2_official_pair_on_cross_word_span_is_conflict(sample_db, source, target, term, zh):
    service = TermService(sample_db)
    baseline = _pair(service, source, target, "zh")
    finding = _finding_for(baseline, term)
    candidate = next(item for item in finding.candidates if item.zh == zh)
    resolved = _pair(
        service, source, target, "zh",
        resolutions=({"mention_id": finding.id, "choice": "official_pair", "candidate_id": candidate.candidate_id},),
        resolution_context=resolution_context_for(baseline),
    )
    chosen = next(item for item in resolved.findings if item.id == finding.id)
    assert chosen.verdict == VERDICT_CONFLICT and chosen.target_span is None


@pytest.mark.parametrize(
    ("source", "target", "term", "zh", "span"),
    [
        ("Use Echo.", "使用声骸。", "Echo", "声骸", (2, 4)),
        ("Encore joins.", "安可加入队伍。", "Encore", "安可", (0, 2)),
        ("Echo.", "一声骸。", "Echo", "声骸", (1, 3)),
        ("Echo.", "强大声骸。", "Echo", "声骸", (2, 4)),
        ("Echo.", "声骸。", "Echo", "声骸", (0, 2)),
    ],
)
def test_review_v2_keeps_continuous_target_hits(sample_db, source, target, term, zh, span):
    finding = _finding_for(_pair(TermService(sample_db), source, target, "zh"), term)
    assert finding.verdict == VERDICT_VERIFIED and finding.target_span is not None
    assert (finding.target_span.start, finding.target_span.end, finding.target_span.text) == (*span, zh)


def test_review_v2_keeps_both_terms_in_one_sentence(sample_db):
    by_term = {item.source_span.text: item for item in _pair(TermService(sample_db), "Encore uses Echo.", "给安可装备声骸。", "zh").findings}
    assert set(by_term) == {"Encore", "Echo"}
    for term, zh in (("Encore", "安可"), ("Echo", "声骸")):
        assert by_term[term].verdict == VERDICT_VERIFIED and by_term[term].target_span.text == zh


@pytest.mark.parametrize(("target", "valid"), [("香椿加入队伍。", False), ("椿树很好看。", False), ("这是一棵臭椿。", False), ("椿加入队伍。", True), ("与椿组队。", True), ("椿", True)])
def test_review_v2_single_character_target_uses_compound_context(tmp_path, target, valid):
    service = _one_character_service(tmp_path)
    source = "Camellya joins the team."
    automatic = _pair(service, source, target, "zh")
    finding = _finding_for(automatic, "Camellya")
    assert finding.verdict == (VERDICT_VERIFIED if valid else VERDICT_NEEDS_REVIEW)
    assert (finding.target_span.text if finding.target_span else None) == ("椿" if valid else None)
    selected = _pair(
        service, source, target, "zh",
        resolutions=({"mention_id": finding.id, "choice": "official_pair", "candidate_id": finding.candidates[0].candidate_id},),
        resolution_context=resolution_context_for(automatic),
    )
    chosen = _finding_for(selected, "Camellya")
    assert chosen.verdict == (VERDICT_VERIFIED if valid else VERDICT_CONFLICT)
    assert (chosen.target_span.text if chosen.target_span else None) == ("椿" if valid else None)
    assert _finding_for(review_pair(service, source, target, "zh"), "Camellya").verdict == VERDICT_VERIFIED


def test_review_v2_single_character_compound_elsewhere_is_not_an_occurrence(tmp_path):
    service = _one_character_service(tmp_path)
    source = "Camellya joins the team."
    for target, expected in [("无关。香椿加入队伍。", VERDICT_NEEDS_REVIEW), ("无关。椿加入队伍。", VERDICT_NOT_EVALUATED)]:
        report = _pair(service, source, target, "zh", alignments=({"source": _span(source, 0, len(source)), "target": _span(target, 0, 3)},))
        f = _finding_for(report, "Camellya")
        assert f.verdict == expected and f.target_span is None


@pytest.mark.parametrize(
    ("target", "start", "end", "valid"),
    [("xEcho", 1, 5, False), ("Echox", 0, 4, False), ("xEchoz", 1, 5, False), ("xEchoes", 1, 5, False), ("Echo", 0, 4, True), ("x Echo", 2, 6, True), ("Echo and more", 0, 4, True)],
)
def test_review_v2_alignment_filters_full_word_matches_without_banning_ranges(sample_db, target, start, end, valid):
    service = TermService(sample_db)
    alignment = ({"source": _span("声骸", 0, 2), "target": _span(target, start, end)},)
    report = _pair(service, "声骸", target, alignments=alignment)
    finding = _finding_for(report, "声骸")
    assert finding.verdict == (VERDICT_VERIFIED if valid else VERDICT_NEEDS_REVIEW)
    assert (finding.target_span.text if finding.target_span else None) == ("Echo" if valid else None)
    selected = _pair(
        service, "声骸", target, alignments=alignment,
        resolutions=({"mention_id": finding.id, "choice": "official_pair", "candidate_id": finding.candidates[0].candidate_id},),
        resolution_context=resolution_context_for(report),
    )
    assert _finding_for(selected, "声骸").verdict == (VERDICT_VERIFIED if valid else VERDICT_CONFLICT)


_PLURAL_RECORDS = (
    TermRecord("core_term", "fixture", "resonator", "resonator", "共鸣者", "Resonator"),
    TermRecord("item", "fixture", "echo", "echo", "声骸", "Echo"),
    TermRecord("item", "fixture", "restorative", "restorative", "S型还原素", "Type-S Restorative"),
)


def _plural_service(tmp_path: Path, *extra: TermRecord) -> TermService:
    return TermService(make_terms_db(tmp_path / "review-v2-plural.db", (*_PLURAL_RECORDS, *extra), metadata=SYNTHETIC_META))


def test_review_v2_plural_forward_reverse_and_v1_contracts(tmp_path):
    service = _plural_service(
        tmp_path,
        TermRecord("core_term", "fixture", "waveworn", "waveworn", "海蚀", "Waveworn Phenomena"),
        TermRecord("core_term", "fixture", "main_quest", "main_quest", "潮汐任务", "Main Quests"),
        TermRecord("core_term", "fixture", "companion", "companion", "伴星任务", "Companion Stories"),
        TermRecord("speaker", "fixture", "mars", "mars", "玛尔斯", "Mars"),
        TermRecord("item", "fixture", "messages", "messages", "讯息", "Messages"),
        TermRecord("item", "fixture", "chorus", "chorus", "群鸣", "Echoes"),
    )
    r_en = _pair(service, "交付共鸣者、声骸与S型还原素。", "Deliver Resonators, Echoes and Type-S Restoratives.")
    assert {(i.source_span.text, i.verdict, i.target_span.text) for i in r_en.findings} == {
        ("共鸣者", VERDICT_VERIFIED, "Resonators"), ("声骸", VERDICT_VERIFIED, "Echoes"), ("S型还原素", VERDICT_VERIFIED, "Type-S Restoratives")
    }

    s_pl, t_pl = "Collect and deliver Type-S Restoratives to progress the restoration.", "收集并交付S型还原素以推进修复。"
    r_pl = _pair(service, s_pl, t_pl, "zh")
    f_pl = _finding_for(r_pl, "Type-S Restoratives")
    assert f_pl.id == f"{f_pl.source_span.start}:{f_pl.source_span.end}:{f_pl.source_span.text}"
    assert f_pl.verdict == VERDICT_VERIFIED and f_pl.target_span.text == "S型还原素"
    res_pl = _pair(service, s_pl, t_pl, "zh", resolutions=({"mention_id": f_pl.id, "choice": "not_a_term"},), resolution_context=resolution_context_for(r_pl))
    assert _finding_for(res_pl, "Type-S Restoratives").verdict == VERDICT_NOT_EVALUATED

    r_sing = _pair(service, "完成潮汐任务与伴星任务，调查海蚀。", "Complete the Main Quest and Companion Story to investigate the Waveworn Phenomenon.")
    assert {(i.source_span.text, i.verdict, i.target_span.text) for i in r_sing.findings} == {
        ("潮汐任务", VERDICT_VERIFIED, "Main Quest"), ("伴星任务", VERDICT_VERIFIED, "Companion Story"), ("海蚀", VERDICT_VERIFIED, "Waveworn Phenomenon")
    }

    src_lock = "Mars briefed the Resonators, then read every Message on the Mar 15 board."
    entries = service.entries()
    locked = select_term_spans(src_lock, exact_lockable_sources(entries), src_lock, 0, allow_plural_inflection=True)
    mentioned = _ReviewIndex.build(entries).collect_mentions(
        src_lock, allow_plural_inflection=True
    )
    assert [(s.start, s.end) for s in mentioned] == [(s.start, s.end) for s in locked]
    assert [s.source for s in mentioned] == ["Mars", "Resonator"] and [s.source for s in locked] == ["Mars", "Resonators"]
    assert mentioned[-1].end - mentioned[-1].start == len("Resonators")
    r_lock = _pair(service, src_lock, "玛尔斯向共鸣者做了简述，然后查看了3月15日板上的讯息。", "zh")
    assert {(i.source_span.text, i.verdict, i.target_span.text) for i in r_lock.findings} == {("Mars", VERDICT_VERIFIED, "玛尔斯"), ("Resonators", VERDICT_VERIFIED, "共鸣者")}

    r_tie = _pair(service, "New Echoes appear.", "新的群鸣出现了。", "zh")
    assert _finding_for(r_tie, "Echoes").candidates[0].zh == "群鸣" and not any(i.source_span.text == "Echo" for i in r_tie.findings)

    v1_target = review_pair(service, "交付共鸣者。", "Deliver Resonators.", "en")
    assert _finding_for(v1_target, "共鸣者").verdict == VERDICT_NEEDS_REVIEW and _finding_for(v1_target, "共鸣者").target_span is None
    assert review_pair(service, "Collect Type-S Restoratives.", "收集并交付。", "zh").findings == ()


def test_review_v2_middle_dot_spelling_reaches_the_long_reference(tmp_path):
    # The dictionary stores the name separator as "·"; submitted text may
    # spell it "・" or halfwidth "･". The NFKC spelling channel joins them
    # without rewriting the text, so the reference range stays the raw one and
    # a neighbouring unadmitted spelling cannot claim the long form.
    db = make_terms_db(
        tmp_path / "middle-dot.db",
        (
            TermRecord("echo", "SyntheticMonsters.json", "phantom-lancer", "phantom-lancer", "异相·巡霄枪卫", "Phantom: Skywatch Lancer"),
            TermRecord("echo", "SyntheticMonsters.json", "lancer", "lancer", "巡霄枪卫", "Skywatch Lancer"),
        ),
        metadata=SYNTHETIC_META,
    )
    source = "异相・巡霄枪卫与异相•巡霄枪卫。"
    translator = SentenceTranslator(db)
    locked = translator._lock_terms_with_references(
        translator.prepare_text(source), to_chinese=False, allow_nfkc_spelling=True
    )
    long_ref = next(ref for ref in locked.references if ref.source == "异相·巡霄枪卫")
    assert long_ref.as_tuple() == (
        "异相·巡霄枪卫", "异相·巡霄枪卫", "Phantom: Skywatch Lancer", "echo",
    )
    assert [(o.start, o.end, o.matched_text) for o in long_ref.occurrences] == [
        (0, 7, "异相・巡霄枪卫")
    ]
    assert "异相・巡霄枪卫" in locked.locked_text and "异相•巡霄枪卫" in locked.locked_text

    report = _pair(TermService(db), source, "Phantom: Skywatch Lancer and Skywatch Lancer.")
    assert _finding_for(report, "异相・巡霄枪卫").verdict == VERDICT_VERIFIED
    assert [f.source_span.text for f in report.findings].count("异相・巡霄枪卫") == 1


def test_review_v2_accepts_a_lowercase_leading_article(tmp_path):
    service = TermService(
        make_terms_db(
            tmp_path / "article.db",
            (
                TermRecord("location", "SyntheticLocations.json", "black-shores", "black-shores", "黑海岸", "The Black Shores"),
            ),
            metadata=SYNTHETIC_META,
        )
    )
    assert _finding_for(_pair(service, "黑海岸在海上。", "The Black Shores is at sea."), "黑海岸").verdict == VERDICT_VERIFIED
    assert _finding_for(_pair(service, "黑海岸在海上。", "the Black Shores is at sea."), "黑海岸").verdict == VERDICT_VERIFIED
    # Only the leading article is relaxed; the rest of the form stays exact.
    assert _finding_for(_pair(service, "黑海岸在海上。", "the black shores are at sea."), "黑海岸").verdict == VERDICT_NEEDS_REVIEW


def test_review_v2_uses_batch_review_scanner_without_per_hit_boundary_callbacks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import wuwaterm.review as review_module

    records = (
        TermRecord("resonator", "SyntheticCharacters.json", "char-jinhsi", "char-jinhsi", "今汐", "Jinhsi"),
        TermRecord("resonator", "SyntheticCharacters.json", "char-camellya", "char-camellya", "椿", "Camellya"),
        TermRecord("item", "SyntheticItems.json", "item-echo", "item-echo", "声骸", "Echo"),
    )
    source = "欢迎椿，今汐使用声骸，红椿蕊在声骸中。" * 4
    target = "Welcome Camellya, Jinhsi uses Echo, Camellia bud in Echo." * 4

    monkeypatch.setenv("WUWATERM_DISABLE_NATIVE_KERNEL", "1")
    py_service = TermService(make_terms_db(tmp_path / "py.db", records, metadata=SYNTHETIC_META))
    py_index = review_module._review_index_for(py_service.review_snapshot())
    assert py_index._scanner is None
    expected_report = _pair(py_service, source, target, "en")
    expected_rows = [
        (span.start, span.end, span.order, span.source)
        for span in py_index.collect_mentions(
            source,
            apply_v2_gates=True,
            allow_plural_inflection=False,
            allow_nfkc_spelling=True,
            excluded_sources=review_module._automatic_term_exclusions_for(
                py_service.review_snapshot()
            )
            | py_index.reference_only_sources,
        )
    ]

    monkeypatch.delenv("WUWATERM_DISABLE_NATIVE_KERNEL", raising=False)
    native_service = TermService(make_terms_db(tmp_path / "native.db", records, metadata=SYNTHETIC_META))
    native_snapshot = native_service.review_snapshot()
    scanner_calls: list[tuple[str, bool, bool, bool, object]] = []

    probe_index = review_module._review_index_for(native_snapshot)
    if probe_index._scanner is not None:
        real_scanner = probe_index._scanner

        class _CountingScanner:
            def collect_mentions(
                self,
                text: str,
                apply_v2_gates: bool,
                allow_plural_inflection: bool,
                allow_nfkc_spelling: bool,
                excluded_sources: object,
            ):
                scanner_calls.append(
                    (text, apply_v2_gates, allow_plural_inflection, allow_nfkc_spelling, excluded_sources)
                )
                return real_scanner.collect_mentions(
                    text,
                    apply_v2_gates,
                    allow_plural_inflection,
                    allow_nfkc_spelling,
                    excluded_sources,
                )

        probe_index._scanner = _CountingScanner()
    else:
        class _SpyScanner:
            def collect_mentions(
                self,
                text: str,
                apply_v2_gates: bool,
                allow_plural_inflection: bool,
                allow_nfkc_spelling: bool,
                excluded_sources: object,
            ):
                scanner_calls.append(
                    (text, apply_v2_gates, allow_plural_inflection, allow_nfkc_spelling, excluded_sources)
                )
                return list(expected_rows)

        built_rows: list[tuple[str, int, int, str, int]] = []

        def _fake_build_review_scanner(patterns, gate):
            assert gate is not None
            built_rows.extend(patterns)
            return _SpyScanner()

        monkeypatch.setattr(review_module, "native_lexicon_gate", lambda: object())
        monkeypatch.setattr(review_module, "build_review_scanner", _fake_build_review_scanner)
        if native_snapshot.derived_cache is not None:
            native_snapshot.derived_cache.review_index = None
        built_index = review_module._review_index_for(native_snapshot)
        assert built_index._scanner is not None
        assert any(row[3] == "椿" and row[4] == 1 for row in built_rows)

    source_boundary_calls = 0
    orig_boundary = review_module.crosses_cjk_word_boundary

    def _counting_boundary(text: str, start: int, end: int) -> bool:
        nonlocal source_boundary_calls
        if text == source:
            source_boundary_calls += 1
        return orig_boundary(text, start, end)

    monkeypatch.setattr(review_module, "crosses_cjk_word_boundary", _counting_boundary)
    actual_report = _pair(native_service, source, target, "en")

    assert len(scanner_calls) == 1
    assert scanner_calls[0][1] is True
    assert source_boundary_calls == 0
    assert actual_report == expected_report
