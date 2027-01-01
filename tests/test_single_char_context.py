"""Review evidence for ambiguous one-character name mentions."""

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
from wuwaterm.text_spans import paragraph_spans


def _assert_kind(text: str, start: int, expected: str = SINGLE_CHAR_AMBIGUOUS_MENTION) -> None:
    assert classify_single_character_mention(text, start, start + 1) == expected


def _jinhsi_evidence(text: str):
    """Evaluate the 椿 inside ``text`` against 今汐 as the only entity."""
    return _evaluate(text, text.index("椿"), entities=(_entity(text, "今汐", "resonator", "Jinhsi"),))


def _evaluate(text: str, start: int, *, entities=(), paragraphs=None, source=None, en="Camellya"):
    index = RequestContextIndex(
        text,
        paragraphs=paragraphs if paragraphs is not None else paragraph_spans(text),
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

@pytest.mark.parametrize("text", ["红椿·蕾", "香椿拌豆腐", "红椿·蕾和香椿拌豆腐"])
def test_middle_dot_and_compound_words_stay_ordinary(text):
    """I6: 红椿·蕾 and 香椿拌豆腐 are ordinary words, never ambiguous mentions."""
    for position, char in enumerate(text):
        if char == "椿":
            _assert_kind(text, position, SINGLE_CHAR_ORDINARY_WORD)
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
