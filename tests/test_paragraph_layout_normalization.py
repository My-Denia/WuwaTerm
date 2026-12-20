"""A one-paragraph source has no blank line to restore.

Model answers to such a source sometimes insert ``\\n\\n`` between lines. The
existing regrouping can only move blank lines between matching lines, so it
refuses as soon as a translation merges or splits a line. These tests pin the
deterministic fold that removes the model's blank lines without a second call,
and pin that every other layout keeps its previous behavior.
"""

from __future__ import annotations

from wuwaterm.sentence import SentenceTranslator
from wuwaterm.structural_checks import paragraph_line_counts


def _paragraphs(text: str) -> list[int]:
    return paragraph_line_counts(text)


def test_single_paragraph_source_folds_blank_lines_with_matching_lines() -> None:
    source = "第一行\n第二行\n第三行\n第四行\n第五行"
    answer = "Line one\nLine two\n\nLine three\n\nLine four\n\nLine five"
    assert _paragraphs(source) == [5]
    assert len(_paragraphs(answer)) == 4

    out = SentenceTranslator._regroup_answer(source, answer)

    assert _paragraphs(out) == [5]
    assert out.splitlines() == [
        "Line one",
        "Line two",
        "Line three",
        "Line four",
        "Line five",
    ]
    # Deterministic and idempotent: the same answer is never folded twice.
    assert SentenceTranslator._regroup_answer(source, out) == out


def test_single_paragraph_source_folds_blank_lines_when_line_count_differs() -> None:
    source = "第一行\n第二行\n第三行\n第四行\n第五行"
    # The model merged the last two lines, which makes the old regrouping
    # refuse (line counts differ) and used to leave every blank line in place.
    answer = "Line one\nLine two\n\nLine three\n\nLine four five"
    assert _paragraphs(source) == [5]
    assert len(_paragraphs(answer)) == 3

    out = SentenceTranslator._regroup_answer(source, answer)

    assert _paragraphs(out) == [4]
    assert out == "Line one\nLine two\nLine three\nLine four five"


def test_single_paragraph_fold_keeps_lock_and_structural_placeholders() -> None:
    term = "__WUWA_TERM_0123456789abcdef_0001__"
    html = "__WUWA_HTML_0123456789abcdef_0002__"
    source = f"{html} 开头\n中间 {term}\n结尾"
    answer = f"{html} Start\n\nMiddle {term}\n\nEnd"

    out = SentenceTranslator._regroup_answer(source, answer)

    assert out == f"{html} Start\nMiddle {term}\nEnd"
    assert _paragraphs(out) == [3]


def test_single_paragraph_fold_preserves_outer_whitespace() -> None:
    source = "一行\n二行"
    answer = "  One\n\nTwo  "

    out = SentenceTranslator._regroup_answer(source, answer)

    assert out == "  One\nTwo  "


def test_single_line_source_is_untouched() -> None:
    source = "只有一行"
    answer = "Only\n\nline"

    assert SentenceTranslator._regroup_answer(source, answer) == answer


def test_multi_paragraph_source_keeps_existing_regrouping() -> None:
    source = "甲\n乙\n\n丙\n丁"
    answer = "A\n\nB\n\n\nC\n\nD"

    out = SentenceTranslator._regroup_answer(source, answer)

    # The pre-existing regrouping contract: two paragraphs of two lines each,
    # model blank lines moved back to the source's paragraph boundary.
    assert _paragraphs(out) == [2, 2]
    assert out == "A\nB\n\nC\nD"


def test_single_paragraph_source_with_no_extra_blank_lines_is_untouched() -> None:
    source = "一行\n二行\n三行"
    answer = "One\nTwo\nThree"

    assert SentenceTranslator._regroup_answer(source, answer) == answer
