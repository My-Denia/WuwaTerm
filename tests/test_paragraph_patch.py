"""Frozen counterexample matrix for the bounded paragraph patch.

The 16 cases come from the offline paragraph-repair diagnostic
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


def test_paired_tags_are_judged_on_the_spliced_candidate() -> None:
    decision = decide_patch(
        ParagraphPatchRequest(
            source="Setting\n\n<b>The city fell.</b>",
            draft="<b>城市陷落了。</b>",
        ),
        '["insert", "Setting", "<b>设定"]',
    )
    assert decision.code is PatchRejectionCode.TAG_DAMAGE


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
    """A draft that really lost the number is exactly what the repair fixes."""
    decision = decide_patch(
        ParagraphPatchRequest(
            source="Chapter 2\n\nThe city fell.",
            draft="城市陷落了。",
        ),
        '["insert", "Chapter 2", "第二章"]',
    )
    assert decision.accepted
    assert decision.output == "第二章\n\n城市陷落了。"


def test_lost_placeholder_in_the_draft_is_refused_after_the_splice() -> None:
    source = "The gate __WUWA_HTML_00000000000000aa_0001__ closed.\n\nWait outside."
    decision = decide_patch(
        ParagraphPatchRequest(source=source, draft="大门关闭了。"),
        '["insert", "Wait outside.", "在外等候。"]',
    )
    assert decision.code is PatchRejectionCode.STRUCTURE_DAMAGE


def test_copied_source_script_is_refused_for_a_chinese_target() -> None:
    decision = decide_patch(
        ParagraphPatchRequest(source="Setting\n\nThe city fell.", draft="城市陷落了。"),
        '["insert", "Setting", "Setting"]',
    )
    assert decision.code is PatchRejectionCode.DIRECTION_MISMATCH


def test_a_one_line_source_paragraph_gets_a_one_line_value() -> None:
    decision = decide_patch(
        ParagraphPatchRequest(source="Setting\n\nThe city fell.", draft="城市陷落了。"),
        '["insert", "Setting", "设定\\n第二行"]',
    )
    assert decision.code is PatchRejectionCode.LINE_COUNT_MISMATCH


def test_split_replaces_a_paragraph_in_a_crlf_draft() -> None:
    decision = decide_patch(
        ParagraphPatchRequest(
            source="A.\n\nB.\n\nC.",
            draft="甲。\r\n\r\n乙，丙。",
        ),
        '["split", "乙，丙。", "乙，"]',
    )
    assert decision.accepted
    assert decision.output == "甲。\n\n乙，\n\n丙。"


def test_split_replaces_a_paragraph_after_a_padded_blank_line() -> None:
    decision = decide_patch(
        ParagraphPatchRequest(source="A.\n\nB.\n\nC.", draft="甲。\n  \n乙，丙。"),
        '["split", "乙，丙。", "乙，"]',
    )
    assert decision.accepted
    assert decision.output == "甲。\n  \n乙，\n\n丙。"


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
    assert "Source paragraphs:\n  0: Source" in instruction
    assert "Draft paragraphs:\n  0: Draft" in instruction


def test_paragraphs_ignores_blank_blocks_and_normalizes_line_endings() -> None:
    assert paragraphs("a\r\n\r\n \r\n\r\nb\n\n\nc") == ("a", "b", "c")


@pytest.mark.parametrize(
    ("source", "draft", "key", "value", "expected"),
    [
        # Insert between two paragraphs: the four-newline run before the next
        # paragraph and both indents stay verbatim.
        (
            "A\n\nB middle\n\nC",
            "  A\n\n\n\n  C",
            "B middle",
            "乙中。",
            "  A\n\n\n\n乙中。\n\n  C",
        ),
        # An odd separator run is one break, not a break plus a stray newline.
        (
            "A\n\nB middle\n\nC",
            "  A\n\n\n  C",
            "B middle",
            "乙中。",
            "  A\n\n\n乙中。\n\n  C",
        ),
        # Insert first: the existing text keeps its layout after the value,
        # including a leading odd separator run.
        (
            "B\n\nA\n\nC",
            "\n\n\n  A\n\n  C",
            "B",
            "乙。",
            "\n\n\n乙。\n\n  A\n\n  C",
        ),
        # Insert last: the draft is kept whole and one separator is appended.
        (
            "A\n\nC\n\nB",
            "  A\n\n  C",
            "B",
            "乙。",
            "  A\n\n  C\n\n乙。",
        ),
        # A trailing single newline is part of the last span; it stays a suffix.
        (
            "A\n\nC\n\nB",
            "  A\n\n  C\n",
            "B",
            "乙。",
            "  A\n\n  C\n\n乙。\n",
        ),
        # A trailing separator run is after the last span; it stays a suffix.
        (
            "A\n\nC\n\nB",
            "  A\n\n  C\n\n",
            "B",
            "乙。",
            "  A\n\n  C\n\n乙。\n\n",
        ),
    ],
)
def test_insert_keeps_the_layout_of_untouched_paragraphs(
    source: str, draft: str, key: str, value: str, expected: str
) -> None:
    decision = decide_patch(
        ParagraphPatchRequest(source=source, draft=draft),
        ["insert", key, value],
    )
    assert decision.accepted
    assert decision.output == expected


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


def test_self_closing_break_tag_is_not_tag_damage() -> None:
    decision = decide_patch(
        ParagraphPatchRequest(
            source="Setting\n\nLine one<br/>line two",
            draft="第一行<br/>第二行",
        ),
        '["insert", "Setting", "设定"]',
    )
    assert decision.accepted
    assert decision.output == "设定\n\n第一行<br/>第二行"


def test_positive_idioms_are_not_negations() -> None:
    """not only / no wonder are positive, so the insert need not be negative."""
    decision = decide_patch(
        ParagraphPatchRequest(
            source="Not only the gate fell.\n\nWait outside.",
            draft="城门关闭了。",
        ),
        '["insert", "Not only the gate fell.", "不仅是城门倒塌了。"]',
    )
    assert decision.accepted
    decision = decide_patch(
        ParagraphPatchRequest(
            source="No wonder he left.\n\nWait outside.",
            draft="城门关闭了。",
        ),
        '["insert", "No wonder he left.", "难怪他离开了。"]',
    )
    assert decision.accepted


@pytest.mark.parametrize(
    ("source", "value"),
    [
        ("He did not know.", "他不知道。"),
        ("Entry is not allowed.", "不允许进入。"),
        ("He did not go.", "他没去。"),
        ("He didn’t go.", "他没去。"),
        ("An unknown foe appeared.", "未知敌人出现了。"),
        ("Enter the Tacet Field.", "进入无音区。"),
        ("The city sank.", "城市沉没了。"),
        ("Farewell, traveler.", "告别吧，旅人。"),
    ],
)
def test_insert_preserves_polarity(source: str, value: str) -> None:
    decision = decide_patch(
        ParagraphPatchRequest(source=source + "\n\nWait outside.", draft="在外等候。"),
        ["insert", source, value],
    )
    assert decision.accepted


@pytest.mark.parametrize(
    ("key", "value"),
    [("Setting", "设定 9999"), ("Level 2", "等级 2 2"), ("Level 2.3", "等级 2.3 和 2.4")],
)
def test_splice_rejects_extra_numbers(key: str, value: str) -> None:
    decision = decide_patch(
        ParagraphPatchRequest(source=key + "\n\nThe city fell.", draft="城市陷落了。"),
        ["insert", key, value],
    )
    assert decision.code is PatchRejectionCode.STRUCTURE_DAMAGE


def test_was_not_is_still_a_negation() -> None:
    decision = decide_patch(
        ParagraphPatchRequest(
            source="The gate wasn't open.\n\nWait outside.",
            draft="城门关闭了。",
        ),
        '["insert", "The gate wasn\'t open.", "大门未开启。"]',
    )
    assert decision.accepted


def test_fused_title_only_inspects_the_paragraph_at_the_gap() -> None:
    """An earlier inline title belongs to other content and must not reject."""
    decision = decide_patch(
        ParagraphPatchRequest(
            source="A title\n\nB middle\n\nC tail.",
            draft="世界观：甲。\n\n丙尾。",
        ),
        '["insert", "B middle", "乙中。"]',
    )
    assert decision.accepted
    assert decision.output == "世界观：甲。\n\n乙中。\n\n丙尾。"


def test_fused_title_holds_when_the_next_source_paragraph_has_a_title() -> None:
    decision = decide_patch(
        ParagraphPatchRequest(
            source="Intro\n\nSub: detail",
            draft="副：详情。",
        ),
        '["insert", "Intro", "引言"]',
    )
    assert decision.accepted
    assert decision.output == "引言\n\n副：详情。"
