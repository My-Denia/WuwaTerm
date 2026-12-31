"""Ambiguous one-character name mentions (MY-18 B2a).

The translation path leaves an ``ambiguous_mention`` occurrence alone: never a
lock, never a reference. review-v2 evaluates request-local evidence for it with
``single_char_context`` under the opt-in ``ambiguous-mention-v1`` feature.
"""

from __future__ import annotations

import itertools

import pytest

from wuwaterm.cjk_span import (
    SINGLE_CHAR_AMBIGUOUS_MENTION,
    SINGLE_CHAR_ORDINARY_WORD,
    classify_single_character_mention,
)
from wuwaterm.single_char_context import (
    ENTITY_EVIDENCE_KINDS,
    EVIDENCE_KINDS,
    ContextEntity,
    ContextEvaluation,
    EvidenceHit,
    RequestContextIndex,
    evaluate_ambiguous_mention,
)
from wuwaterm.term_preparation import (
    PreparedTerms,
    _paragraph_spans,
    _paragraphs_with_official_terms,
    prepare_term_segment,
)

PREFIX = "__WUWA_TERM_0123456789abcdef_"

LOCKABLE = (
    ("共鸣者", ("共鸣者", "Resonator")),
    ("心月狐", ("心月狐", "Hsin the Moon Fox")),
    ("今汐", ("今汐", "Jinhsi")),
    ("声骸", ("声骸", "Echo")),
    ("心", ("心", "Hsin")),
    ("椿", ("椿", "Camellya")),
)
CATEGORIES = {
    "共鸣者": "core_term",
    "心月狐": "resonator",
    "今汐": "resonator",
    "声骸": "core_term",
    "心": "resonator",
    "椿": "resonator",
}
DIRECT_TEXT = "心很重要。\n\n心加入队伍，今汐和椿姐也在。\n\n她的心很痛，红椿蕊开了。"


def _prepare(
    text: str,
    *,
    to_chinese: bool | None = False,
    lockable=LOCKABLE,
    categories=CATEGORIES,
    reference_only: frozenset[str] = frozenset(),
    context_gated_reference_only: frozenset[str] = frozenset(),
) -> PreparedTerms:
    return prepare_term_segment(
        text,
        lockable=lockable,
        context_text=text,
        context_offset=0,
        categories=categories if to_chinese is not None else {},
        reference_only=reference_only,
        to_chinese=to_chinese,
        allow_plural_inflection=False,
        nfkc_spellings=frozenset(),
        placeholder_prefix=PREFIX,
        context_gated_reference_only=context_gated_reference_only,
    )


def _assert_kind(text: str, start: int, expected: str = SINGLE_CHAR_AMBIGUOUS_MENTION) -> None:
    assert classify_single_character_mention(text, start, start + 1) == expected


def _jinhsi_evidence(text: str):
    """Evaluate the 椿 inside ``text`` against 今汐 as the only entity."""
    return _evaluate(text, text.index("椿"), entities=(_entity(text, "今汐", "resonator", "Jinhsi"),))


def _evaluate(text: str, start: int, *, entities=(), paragraphs=None, source=None, en="Camellya"):
    index = RequestContextIndex(
        text,
        paragraphs=paragraphs if paragraphs is not None else _paragraph_spans(text),
        entities=entities,
    )
    return evaluate_ambiguous_mention(
        index, start, start + 1, source=source or text[start], en=en
    )


def _entity(text: str, surface: str, category: str, en: str, *, nth: int = 0) -> ContextEntity:
    start = -1
    for _ in range(nth + 1):
        start = text.index(surface, start + 1)
    return ContextEntity(start, start + len(surface), surface, surface, en, category)


# fmt: on


# ---------------------------------------------------------------------------
# I1: never a lock, never a reference, never evidence for locking or gating.
# ---------------------------------------------------------------------------


def test_ambiguous_mentions_are_never_locked_or_references():
    """I1: ambiguous occurrences stay raw text in every direction."""
    ambiguous = {0, 16, 25, 30}
    for start in ambiguous:
        _assert_kind(DIRECT_TEXT, start)
    for to_chinese in (False, True):
        prepared = _prepare(DIRECT_TEXT, to_chinese=to_chinese)
        referenced = {occ.start for ref in prepared.references for occ in ref.occurrences}
        assert not referenced & ambiguous
        for surface in ("心很重要", "椿姐", "她的心很痛", "红椿蕊"):
            assert surface in prepared.locked_text


def test_ambiguous_mention_still_counts_as_unadmitted_for_selective_locking():
    """I1: B1b's raw_other_count counts an ambiguous mention."""
    text = "欢迎椿来到这里，今汐和椿姐也在。"
    prepared = _prepare(text)
    # 欢迎椿 is locked exactly as before because 椿姐 is still an unadmitted
    # raw occurrence; 椿姐 itself keeps its raw character.
    assert [lock[1:] for lock in prepared.locks] == [("椿", "Camellya")]
    assert prepared.locked_text == f"欢迎{PREFIX}0000__来到这里，今汐和椿姐也在。"
    assert [ref.source for ref in prepared.references] == ["今汐"]


def test_ambiguous_mention_is_not_official_paragraph_evidence():
    """I1: an ambiguous mention does not open derived gating."""
    lockable = (*LOCKABLE, ("教学楼", ("学部教学楼", "Academia Hall")))
    categories = {**CATEGORIES, "教学楼": "location"}
    text = "0+1 椿姐 S0R1，教学楼很旧。\n\n欢迎椿。"
    gated = frozenset({"教学楼"})
    prepared = _prepare(
        text,
        lockable=lockable,
        categories=categories,
        reference_only=gated,
        context_gated_reference_only=gated,
    )
    assert "教学楼" not in {ref.source for ref in prepared.references}
    paragraphs = _paragraph_spans(text)
    evidence = _paragraphs_with_official_terms(
        text,
        paragraphs,
        lockable=lockable,
        categories=categories,
        reference_only=gated,
        allow_plural_inflection=False,
        nfkc_spellings=frozenset(),
    )
    assert evidence.derived == evidence.dictionary_soft_casing == frozenset({1})


# ---------------------------------------------------------------------------
# I4, I5, I6 (I4's import boundary is guarded by check_architecture_boundaries)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("text", ["红椿·蕾", "香椿拌豆腐", "红椿·蕾和香椿拌豆腐"])
def test_middle_dot_and_compound_words_stay_ordinary(text):
    """I6: 红椿·蕾 and 香椿拌豆腐 are ordinary words, never ambiguous mentions."""
    for position, char in enumerate(text):
        if char == "椿":
            _assert_kind(text, position, SINGLE_CHAR_ORDINARY_WORD)
    for to_chinese in (False, True):
        prepared = _prepare(text, to_chinese=to_chinese)
        assert prepared.locks == ()
        assert "椿" not in {ref.source for ref in prepared.references}


# ---------------------------------------------------------------------------
# Evidence kinds and the threshold.
# ---------------------------------------------------------------------------


def test_threshold_truth_table_with_distinct_supports():
    """admitted iff >= 2 kinds hold and one of them is an entity kind."""
    for flags in itertools.product((False, True), repeat=len(EVIDENCE_KINDS)):
        hits = tuple(
            EvidenceHit(kind, ((index * 10, index * 10 + 1),))
            for index, (kind, on) in enumerate(zip(EVIDENCE_KINDS, flags))
            if on
        )
        evaluation = ContextEvaluation(hits)
        kinds = {kind for kind, on in zip(EVIDENCE_KINDS, flags) if on}
        assert set(evaluation.evidence) == kinds
        expected = len(kinds) >= 2 and bool(kinds & ENTITY_EVIDENCE_KINDS)
        assert evaluation.admitted_as_low_constraint is expected, kinds


def test_one_span_cannot_satisfy_two_kinds():
    shared = ((3, 5),)
    single = ContextEvaluation(
        (EvidenceHit("document_topic", shared), EvidenceHit("same_paragraph_entity", shared))
    )
    assert single.document_topic and single.same_paragraph_entity
    assert not single.admitted_as_low_constraint
    second = ContextEvaluation(
        (
            EvidenceHit("document_topic", shared),
            EvidenceHit("same_paragraph_entity", ((3, 5), (8, 10))),
        )
    )
    assert second.admitted_as_low_constraint


def test_document_topic_reads_the_request_head():
    text = "共鸣者攻略\n\n今天红椿蕊开了。"
    start = text.index("椿")
    _assert_kind(text, start)
    topic = _entity(text, "共鸣者", "core_term", "Resonator")
    assert _evaluate(text, start, entities=(topic,)).document_topic
    # A game-system term outside the head is not the topic.
    late = "今天红椿蕊开了。\n\n共鸣者攻略"
    late_start = late.index("椿")
    assert not _evaluate(
        late, late_start, entities=(_entity(late, "共鸣者", "core_term", "Resonator"),)
    ).document_topic
    # A longer official name of the same character is a topic signal.
    hsin = "心月狐的故事\n\n她说心很重要。"
    hsin_start = hsin.index("心很")
    _assert_kind(hsin, hsin_start)
    fox = _entity(hsin, "心月狐", "resonator", "Hsin the Moon Fox")
    assert _evaluate(hsin, hsin_start, entities=(fox,), en="Hsin").document_topic
    # A resonator with an unrelated name in the head is not the topic.
    other = ContextEntity(0, 3, "心月狐", "心月狐", "Moon Fox", "resonator")
    assert not _evaluate(hsin, hsin_start, entities=(other,), en="Hsin").document_topic


def test_same_paragraph_entity_stays_in_its_paragraph():
    text = "今汐来了。\n\n红椿蕊开了。"
    start = text.index("椿")
    jinhsi = _entity(text, "今汐", "resonator", "Jinhsi")
    assert not _evaluate(text, start, entities=(jinhsi,)).same_paragraph_entity
    assert _jinhsi_evidence("今汐来了，红椿蕊开了。").same_paragraph_entity


def test_resonator_cooccurrence_sentence_window_and_same_character():
    filler = "然后大家一起走了很久很久很久很久很久很久"  # 20 scalars, no punctuation
    text = f"今汐说{filler}红椿蕊开了。"
    start = text.index("椿")
    _assert_kind(text, start)
    jinhsi = _entity(text, "今汐", "resonator", "Jinhsi")
    assert start - jinhsi.end > 20
    # Same sentence, outside the 24-scalar window: still co-occurrence.
    assert _evaluate(text, start, entities=(jinhsi,)).resonator_cooccurrence
    # Another sentence but inside the window.
    assert _jinhsi_evidence("今汐来了。红椿蕊开了。").resonator_cooccurrence
    # Another sentence and outside the window.
    assert not _jinhsi_evidence(f"今汐来了。{filler}。红椿蕊开了。").resonator_cooccurrence
    # The window never crosses a paragraph break.
    assert not _jinhsi_evidence("今汐来了。\n\n红椿蕊开了。").resonator_cooccurrence
    # A non-resonator entity and the same character's Latin name are not another resonator.
    echo = "声骸和红椿蕊。"
    assert not _evaluate(
        echo, echo.index("椿"), entities=(_entity(echo, "声骸", "core_term", "Echo"),)
    ).resonator_cooccurrence
    latin = "Camellya和红椿蕊。"
    assert not _evaluate(
        latin, latin.index("椿"), entities=(_entity(latin, "Camellya", "resonator", "Camellya"),)
    ).resonator_cooccurrence


@pytest.mark.parametrize(
    ("text", "needle"),
    [
        ("椿姐：今天去哪？", "椿"),
        ("  椿姐: 走吧", "椿"),
        ("今汐、椿姐、守岸人", "椿"),
        ("0+1 椿姐 配队", "椿"),
        ("0+1椿姐", "椿"),
        ("椿姐 S0R1 很强", "椿"),
        ("6链椿姐", "椿"),
        ("他说「椿姐来了」", "椿"),
        ("# 椿姐配队", "椿"),
        ("椿姐配队攻略\n\n正文在这里", "椿"),
    ],
)
def test_position_context_kinds(text, needle):
    start = text.index(needle)
    _assert_kind(text, start)
    evaluation = _evaluate(text, start)
    assert evaluation.position_context
    assert evaluation.evidence == ("position_context",)
    assert not evaluation.admitted_as_low_constraint


@pytest.mark.parametrize(
    ("text", "needle"),
    [
        ("心很重要。\n\n心加入队伍。", "心"),
        ("她说椿姐：好", "椿"),
        ("红椿蕊开了", "椿"),
        ("今天的红椿蕊开了，很美", "椿"),
        ("A1椿姐", "椿"),
    ],
)
def test_position_context_negatives(text, needle):
    start = text.index(needle)
    _assert_kind(text, start)
    assert not _evaluate(text, start).position_context


def test_invalid_coordinates_give_no_evidence():
    text = "今汐、椿姐"
    index = RequestContextIndex(text, paragraphs=((0, len(text)),), entities=())
    assert evaluate_ambiguous_mention(index, 0, 1, source="椿", en="Camellya") == ContextEvaluation()
    assert evaluate_ambiguous_mention(index, 9, 10, source="椿", en="Camellya") == ContextEvaluation()
