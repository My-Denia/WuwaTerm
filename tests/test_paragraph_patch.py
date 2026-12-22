"""Frozen counterexample matrix for the bounded paragraph patch.

The 16 cases are the ones recorded in the MY-776 offline diagnostic
(``repair-counterexamples/freeze.md``), re-expressed against this module's
decision instead of the old splices. The tally is fixed: four bad patches that
the old code accepted must be refused, four good patches must still be
accepted, and the eight patches that were already refused at the entry must
stay refused before any semantic check.
"""

from __future__ import annotations

from dataclasses import dataclass

import pytest

from wuwaterm.paragraph_patch import (
    MAX_PATCH_VALUE_CHARS,
    ParagraphPatchRequest,
    PatchRejectionCode,
    build_patch_instruction,
    decide_patch,
    paired_tag_defect,
    paragraphs,
    parse_patch,
    split_is_well_placed,
)

_TERM_PLACEHOLDER = "__WUWA_TERM_0000000000000001_0001__"


@dataclass(frozen=True)
class FrozenPatchCase:
    case_id: str
    group: str
    source: str
    draft: str
    raw: str
    expected_code: PatchRejectionCode | None = None
    expected_output: str | None = None
    locks: tuple[tuple[str, str, str], ...] = ()
    locked_text: str | None = None


def _lock_case(case_id: str, *, locks: tuple[tuple[str, str, str], ...], locked: str) -> FrozenPatchCase:
    return FrozenPatchCase(
        case_id=case_id,
        group="entry_reject",
        source="Setting\n\nThe city fell.",
        draft="城市陷落了。",
        raw='["insert", "Setting", "设定"]',
        expected_code=PatchRejectionCode.LOCKED_INPUT,
        locks=locks,
        locked_text=locked,
    )


FROZEN_CASES: tuple[FrozenPatchCase, ...] = (
    # 1. Targeted counterexamples the old splice accepted.
    FrozenPatchCase(
        case_id="ce_fused_reinsert",
        group="bad_patch",
        source="Setting\n\nThe city fell.",
        draft="世界观：城市陷落了。",
        raw='["insert", "Setting", "设定"]',
        expected_code=PatchRejectionCode.FUSED_TITLE_REINSERT,
    ),
    FrozenPatchCase(
        case_id="ce_inverted_insert",
        group="bad_patch",
        source="The gate closed.\n\nEntry was forbidden.",
        draft="城门关闭了。",
        raw='["insert", "Entry was forbidden.", "允许进入。"]',
        expected_code=PatchRejectionCode.POLARITY_INVERSION,
    ),
    FrozenPatchCase(
        case_id="ce_misplaced_split",
        group="bad_patch",
        source="Do not enter.\n\nWait outside.",
        draft="禁止进入，在外等候。",
        raw='["split", "禁止进入，在外等候。", "禁止"]',
        expected_code=PatchRejectionCode.MISPLACED_SPLIT,
    ),
    FrozenPatchCase(
        case_id="dup_punct_variant_accepted",
        group="bad_patch",
        source="The gate closed.\n\nEntry was forbidden.",
        draft="城门关闭了。",
        raw='["insert", "Entry was forbidden.", "城门关闭了！"]',
        expected_code=PatchRejectionCode.NEAR_DUPLICATE,
    ),
    # 2. Positive controls.
    FrozenPatchCase(
        case_id="ctrl_valid_insert_heading",
        group="good_patch",
        source="Setting\n\nThe city fell.",
        draft="城市陷落了。",
        raw='["insert", "Setting", "设定"]',
        expected_output="设定\n\n城市陷落了。",
    ),
    FrozenPatchCase(
        case_id="ctrl_valid_insert_sentence",
        group="good_patch",
        source="The gate closed.\n\nEntry was forbidden.",
        draft="城门关闭了。",
        raw='["insert", "Entry was forbidden.", "禁止进入。"]',
        expected_output="城门关闭了。\n\n禁止进入。",
    ),
    FrozenPatchCase(
        case_id="ctrl_valid_split_comma",
        group="good_patch",
        source="Do not enter.\n\nWait outside.",
        draft="禁止进入，在外等候。",
        raw='["split", "禁止进入，在外等候。", "禁止进入，"]',
        expected_output="禁止进入，\n\n在外等候。",
    ),
    FrozenPatchCase(
        case_id="ctrl_valid_split_period",
        group="good_patch",
        source="Do not enter.\n\nWait outside.",
        draft="禁止进入。在外等候。",
        raw='["split", "禁止进入。在外等候。", "禁止进入。"]',
        expected_output="禁止进入。\n\n在外等候。",
    ),
    # 3. The eight entry-stage refusals.
    FrozenPatchCase(
        case_id="dup_exact_substring_rejected",
        group="entry_reject",
        source="Setting\n\nThe city fell.",
        draft="设定：城市陷落了。",
        raw='["insert", "Setting", "设定"]',
        expected_code=PatchRejectionCode.EXACT_DUPLICATE,
    ),
    FrozenPatchCase(
        case_id="dup_exact_paragraph_rejected",
        group="entry_reject",
        source="The gate closed.\n\nEntry was forbidden.",
        draft="城门关闭了。",
        raw='["insert", "Entry was forbidden.", "城门关闭了。"]',
        expected_code=PatchRejectionCode.EXACT_DUPLICATE,
    ),
    _lock_case(
        "lock_realistic_rejected",
        locks=((_TERM_PLACEHOLDER, "Setting", "设定"),),
        locked=f"{_TERM_PLACEHOLDER}\n\nThe city fell.",
    ),
    _lock_case(
        "lock_nonempty_locks_only",
        locks=((_TERM_PLACEHOLDER, "Setting", "设定"),),
        locked="Setting\n\nThe city fell.",
    ),
    _lock_case(
        "lock_text_mismatch_only",
        locks=(),
        locked=f"{_TERM_PLACEHOLDER}\n\nThe city fell.",
    ),
    FrozenPatchCase(
        case_id="real_structure_damage_number_missing",
        group="entry_reject",
        source="Chapter 2\n\nThe city fell.",
        draft="城市陷落了。",
        raw='["insert", "Chapter 2", "设定"]',
        expected_code=PatchRejectionCode.NUMBER_DAMAGE,
    ),
    FrozenPatchCase(
        case_id="real_paired_tag_defect_entry",
        group="entry_reject",
        source="Setting\n\n<b>The city fell.</b>",
        draft="<b>城市陷落了。",
        raw='["insert", "Setting", "设定"]',
        expected_code=PatchRejectionCode.TAG_DAMAGE,
    ),
    FrozenPatchCase(
        case_id="ctrl_abstain_empty_array",
        group="entry_reject",
        source="Setting\n\nThe city fell.",
        draft="世界观：城市陷落了。",
        raw="[]",
        expected_code=PatchRejectionCode.ABSTAINED,
    ),
)


def _decision(case: FrozenPatchCase):
    return decide_patch(
        ParagraphPatchRequest(
            source=case.source,
            draft=case.draft,
            locks=case.locks,
            locked_text=case.locked_text,
        ),
        case.raw,
    )


@pytest.mark.parametrize("case", FROZEN_CASES, ids=lambda case: case.case_id)
def test_frozen_counterexample_matrix(case: FrozenPatchCase) -> None:
    decision = _decision(case)
    assert decision.code is case.expected_code
    assert decision.output == case.expected_output


def test_frozen_matrix_keeps_its_fixed_tally() -> None:
    """4 bad refused, 4 good accepted, 8 entry refusals -- 16/16."""
    by_group = {
        group: tuple(case for case in FROZEN_CASES if case.group == group)
        for group in ("bad_patch", "good_patch", "entry_reject")
    }
    assert {group: len(cases) for group, cases in by_group.items()} == {
        "bad_patch": 4,
        "good_patch": 4,
        "entry_reject": 8,
    }
    assert len(FROZEN_CASES) == 16
    for case in FROZEN_CASES:
        decision = _decision(case)
        if case.group == "good_patch":
            assert decision.accepted
        else:
            assert not decision.accepted


def test_abstain_is_reported_as_abstain_not_as_acceptance() -> None:
    decision = decide_patch(
        ParagraphPatchRequest(source="Setting\n\nThe city fell.", draft="城市陷落了。"),
        "[]",
    )
    assert decision.patch is None
    assert decision.output is None
    assert decision.code is PatchRejectionCode.ABSTAINED


@pytest.mark.parametrize(
    "raw",
    [
        "not json",
        "{}",
        '["insert"]',
        '["insert", "Setting"]',
        '["replace", "Setting", "设定"]',
        '["insert", "", "设定"]',
        '["insert", "Setting", ""]',
        '["insert", "Setting", 3]',
        '["insert", "Setting", "a\\n\\nb"]',
        '["insert", "Setting", "' + "x" * (MAX_PATCH_VALUE_CHARS + 1) + '"]',
    ],
)
def test_parse_patch_refuses_shapes_that_are_not_one_bounded_edit(raw: str) -> None:
    with pytest.raises(ValueError):
        parse_patch(raw)


def test_parse_patch_accepts_a_decoded_sequence() -> None:
    patch = parse_patch(["split", "禁止进入，在外等候。", "禁止进入，"])
    assert patch is not None
    assert (patch.kind, patch.key, patch.value) == (
        "split",
        "禁止进入，在外等候。",
        "禁止进入，",
    )
    assert parse_patch([]) is None


def test_entry_order_reports_locked_input_before_a_malformed_patch() -> None:
    decision = decide_patch(
        ParagraphPatchRequest(
            source="Setting\n\nThe city fell.",
            draft="城市陷落了。",
            locks=((_TERM_PLACEHOLDER, "Setting", "设定"),),
        ),
        "not json",
    )
    assert decision.code is PatchRejectionCode.LOCKED_INPUT


def test_paired_tag_defect_compares_counts_and_nesting() -> None:
    assert paired_tag_defect("<b>x</b>", "<b>y</b>") is None
    assert paired_tag_defect("<b>x</b>", "<b>y") == "tag_count_mismatch"
    assert paired_tag_defect("plain", "<b>y</b>") == "unexpected_tag"
    assert paired_tag_defect("<b><i>x</i></b>", "<b><i>y</b></i>") == "tag_nesting"


@pytest.mark.parametrize(
    ("left", "right", "expected"),
    [
        ("禁止进入，", "在外等候。", True),
        ("禁止进入。", "在外等候。", True),
        ("禁止", "进入，在外等候。", False),
        ("他走了", "她留下。", True),
        ("他走了", "进入房间。", False),
        ("", "在外等候。", False),
        ("禁止进入，", "", False),
        ("（", "在外等候。", False),
    ],
)
def test_split_boundary_requires_a_clause_or_sentence_edge(
    left: str, right: str, expected: bool
) -> None:
    assert split_is_well_placed(left, right, to_chinese=True) is expected


def test_inserted_number_may_be_written_in_chinese() -> None:
    decision = decide_patch(
        ParagraphPatchRequest(
            source="Chapter 2\n\nThe city fell.",
            draft="城市陷落了，见第2章。",
        ),
        '["insert", "Chapter 2", "第二章"]',
    )
    assert decision.accepted
    assert decision.output == "第二章\n\n城市陷落了，见第2章。"


def test_lost_placeholder_in_the_draft_is_refused_at_the_entry() -> None:
    source = "The gate __WUWA_HTML_00000000000000aa_0001__ closed.\n\nWait outside."
    decision = decide_patch(
        ParagraphPatchRequest(source=source, draft="大门关闭了。"),
        '["insert", "Wait outside.", "在外等候。"]',
    )
    assert decision.code is PatchRejectionCode.PLACEHOLDER_DAMAGE


def test_instruction_names_both_inventories_and_stays_bounded() -> None:
    instruction = build_patch_instruction(
        "Setting\n\nThe city fell.",
        "世界观：城市陷落了。",
    )
    assert len(instruction) <= 1500
    assert "0: Setting" in instruction
    assert "1: The city fell." in instruction
    assert "0: 世界观：城市陷落了。" in instruction
    assert '["insert"' in instruction
    assert '["split"' in instruction
    assert "[]" in instruction


def test_instruction_is_bounded_for_a_long_segment() -> None:
    source = "\n\n".join(f"Source paragraph {index}. " * 40 for index in range(20))
    draft = "\n\n".join(f"Draft paragraph {index}. " * 40 for index in range(19))
    instruction = build_patch_instruction(source, draft, max_chars=900)
    assert len(instruction) <= 900
    assert "Source paragraphs:" in instruction


def test_paragraphs_ignores_blank_blocks_and_normalizes_line_endings() -> None:
    assert paragraphs("a\r\n\r\n \r\n\r\nb\n\n\nc") == ("a", "b", "c")


def test_split_replaces_the_whole_paragraph_not_an_inside_occurrence() -> None:
    """A draft paragraph that is also a prefix of an earlier longer paragraph."""
    draft = "他说禁止进入，在外等候。\n\n禁止进入，在外等候。"
    source = "Do not enter.\n\nWait outside.\n\nThird paragraph."
    decision = decide_patch(
        ParagraphPatchRequest(source=source, draft=draft),
        '["split", "禁止进入，在外等候。", "禁止进入，"]',
    )
    assert decision.accepted
    assert decision.output == "他说禁止进入，在外等候。\n\n禁止进入，\n\n在外等候。"


def test_chinese_numeral_inside_a_word_is_not_a_lost_number() -> None:
    """一 in 一个 is a word, so a draft that drops it keeps its repair."""
    decision = decide_patch(
        ParagraphPatchRequest(
            source="一个旅人。\n\nWait outside.",
            draft="A traveler.",
        ),
        '["insert", "Wait outside.", "在外等候。"]',
    )
    assert decision.accepted
    assert decision.output == "A traveler.\n\n在外等候。"
