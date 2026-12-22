"""Document- and occurrence-scoped entity evidence."""

from __future__ import annotations

import pytest

from wuwaterm.entity_scope import (
    ArchiveDropReason,
    ArchiveFact,
    SurfaceScope,
    active_work_at,
    chapter_work_states,
    classify_surface,
    document_wuwa_anchors,
    scope_archive_facts,
)

_ZZZ = (
    "ZENLESS ZONE ZERO CHARACTER | RANK | DESCRIPTION\n"
    "Piper Wheel | A-Rank | A member of the Sons of Calydon.\n"
    "Lucy | A-Rank | Known to refer to herself as “Lady Lucy,” she exudes nobility."
)
_WUWA_CROSS_PARAGRAPH = (
    "Wuthering Waves profile.\n\n"
    "What are the names of Lucy’s ability and default outfit?"
)
_WUWA_MARKER = "鸣潮角色档案。莫宁的共鸣能力和默认衣装分别叫什么？"
_OTHER_WORK_THEN_WUWA = (
    "鸣潮角色档案\n\n莫宁的档案。\n\n《绝区零》角色档案\n\nLucy 的能力与衣装。"
    "\n\n鸣潮再开\n\nLucy 的档案。"
)

_PROFILE_FACTS = (
    ArchiveFact("Lucy", "wuwa-lucy", True, "ability"),
    ArchiveFact("Lucy", "wuwa-lucy", True, "outfit"),
    ArchiveFact("Lucy", "wuwa-lucy", False, "pronoun"),
)


@pytest.mark.parametrize(
    ("surface", "expected"),
    [
        # Non-ordinary Chinese names stand on their own, including 2 scalars.
        ("莫宁", SurfaceScope.DISTINCTIVE),
        ("今汐", SurfaceScope.DISTINCTIVE),
        ("吟霖", SurfaceScope.DISTINCTIVE),
        ("长离", SurfaceScope.DISTINCTIVE),
        ("忌炎", SurfaceScope.DISTINCTIVE),
        ("折枝", SurfaceScope.DISTINCTIVE),
        ("赞妮", SurfaceScope.DISTINCTIVE),
        ("露西", SurfaceScope.DISTINCTIVE),
        ("清宵", SurfaceScope.DISTINCTIVE),
        ("爱弥斯", SurfaceScope.DISTINCTIVE),
        ("洛瑟菈", SurfaceScope.DISTINCTIVE),
        # Everyday Chinese words and common person names collide.
        ("世界观", SurfaceScope.COLLIDING),
        ("安娜", SurfaceScope.COLLIDING),
        ("Lucy", SurfaceScope.COLLIDING),
        ("Rebecca", SurfaceScope.COLLIDING),
        ("A", SurfaceScope.COLLIDING),
        ("Mornye", SurfaceScope.DISTINCTIVE),
        ("Xeno-Domain Hacking", SurfaceScope.DISTINCTIVE),
        ("Wuthering Waves", SurfaceScope.DISTINCTIVE),
        ("", SurfaceScope.COLLIDING),
    ],
)
def test_surface_scope_uses_generic_rules(
    surface: str, expected: SurfaceScope
) -> None:
    assert classify_surface(surface) is expected


def test_alias_joins_an_entity_to_its_least_distinctive_form() -> None:
    assert classify_surface("露西", aliases=("Lucy",)) is SurfaceScope.COLLIDING
    assert classify_surface("莫宁", aliases=("Mornye",)) is SurfaceScope.DISTINCTIVE


def test_cross_paragraph_wuwa_marker_qualifies_a_colliding_surface() -> None:
    decision = scope_archive_facts(
        _WUWA_CROSS_PARAGRAPH, _PROFILE_FACTS, official_surfaces=("Lucy",)
    )
    assert decision.anchors == ("wuwa-domain-marker",)
    assert len(decision.kept) == 3
    assert decision.dropped == ()


def test_other_work_chapter_blocks_a_wuwa_dossier() -> None:
    decision = scope_archive_facts(_ZZZ, _PROFILE_FACTS, official_surfaces=("Lucy",))
    assert decision.anchors == ()
    assert tuple(fact.label for fact in decision.kept) == ("pronoun",)
    assert {drop.reason for drop in decision.dropped} == {ArchiveDropReason.OTHER_WORK}
    assert {drop.work for drop in decision.dropped} == {"zzz"}


def test_a_name_cannot_prove_its_own_document() -> None:
    decision = scope_archive_facts(
        "Lucy is a character.", _PROFILE_FACTS, official_surfaces=("Lucy",)
    )
    assert decision.anchors == ()
    assert tuple(fact.label for fact in decision.kept) == ("pronoun",)
    assert {drop.reason for drop in decision.dropped} == {
        ArchiveDropReason.NO_WUWA_CONTEXT
    }


def test_distinctive_official_surface_is_its_own_anchor() -> None:
    decision = scope_archive_facts(
        "Lucy uses Xeno-Domain Hacking.",
        _PROFILE_FACTS,
        official_surfaces=("Xeno-Domain Hacking", "Lucy"),
    )
    assert "Xeno-Domain Hacking" in decision.anchors
    assert len(decision.kept) == 3


def test_marker_in_one_paragraph_qualifies_another_paragraph() -> None:
    """The observed tension: same-paragraph marker worked, cross-paragraph did not."""
    same = scope_archive_facts(
        "鸣潮档案。莫宁的衣装。", (ArchiveFact("莫宁", "mornye", True),)
    )
    apart = scope_archive_facts(
        "鸣潮档案。\n\n莫宁的衣装。", (ArchiveFact("莫宁", "mornye", True),)
    )
    assert len(same.kept) == 1
    assert len(apart.kept) == 1


def test_chapter_switch_is_per_occurrence() -> None:
    mornye_position = _OTHER_WORK_THEN_WUWA.index("莫宁")
    zzz_lucy_position = _OTHER_WORK_THEN_WUWA.index("Lucy")
    wuwa_lucy_position = _OTHER_WORK_THEN_WUWA.index("Lucy", _OTHER_WORK_THEN_WUWA.index("鸣潮再开"))
    facts = (
        ArchiveFact("莫宁", "mornye", True, position=mornye_position),
        ArchiveFact("Lucy", "wuwa-lucy", True, position=zzz_lucy_position),
        ArchiveFact("Lucy", "wuwa-lucy", True, position=wuwa_lucy_position),
    )
    decision = scope_archive_facts(
        _OTHER_WORK_THEN_WUWA, facts, official_surfaces=("莫宁", "Lucy")
    )
    kept = {(fact.surface, fact.position) for fact in decision.kept}
    assert kept == {("莫宁", mornye_position), ("Lucy", wuwa_lucy_position)}
    assert decision.dropped[0].reason is ArchiveDropReason.OTHER_WORK
    assert decision.dropped[0].work == "zzz"


def test_chapter_state_switches_back_on_a_wuwa_declaration() -> None:
    states = chapter_work_states("鸣潮档案\n\n绝区零档案\n\n鸣潮再开")
    assert tuple(state.active for state in states) == ("wuwa", "zzz", "wuwa")
    assert active_work_at("鸣潮档案\n\n绝区零档案", 0) == "wuwa"
    assert active_work_at("鸣潮档案\n\n绝区零档案", 6) == "zzz"


def test_confirmed_term_counts_as_document_evidence() -> None:
    anchors = document_wuwa_anchors(
        "莫宁的衣装。", official_surfaces=("莫宁",), confirmed_terms=("莫宁",)
    )
    assert anchors == ("莫宁",)


def test_two_scalar_wuwa_name_keeps_its_dossier_without_marker() -> None:
    for source in ("莫宁的衣装。", "莫宁的共鸣能力和默认衣装分别叫什么？"):
        decision = scope_archive_facts(
            source, (ArchiveFact("莫宁", "mornye", True, "ability"),)
        )
        assert len(decision.kept) == 1, source
        assert decision.dropped == (), source


def test_confirmed_term_authorizes_itself() -> None:
    decision = scope_archive_facts(
        "莫宁的衣装。",
        (ArchiveFact("莫宁", "mornye", True),),
        confirmed_terms=("莫宁",),
    )
    assert len(decision.kept) == 1
    assert decision.dropped == ()


def test_cross_game_combat_words_are_not_wuwa_markers() -> None:
    source = "Lucy is a great Sub-DPS with Energy Regen."
    assert document_wuwa_anchors(source, official_surfaces=("Lucy",)) == ()
    decision = scope_archive_facts(
        source, (ArchiveFact("Lucy", "lucy", True),), official_surfaces=("Lucy",)
    )
    assert decision.dropped[0].reason is ArchiveDropReason.NO_WUWA_CONTEXT


def test_official_surface_anchor_uses_word_boundaries() -> None:
    assert document_wuwa_anchors("Mornyex is here.", official_surfaces=("Mornye",)) == ()
    assert document_wuwa_anchors("Mornye is here.", official_surfaces=("Mornye",)) == (
        "Mornye",
    )


def test_comparison_paragraph_does_not_poison_the_following_chapter() -> None:
    text = (
        "Unlike Genshin Impact, Wuthering Waves has resonators.\n\n"
        "Mornye is a character."
    )
    assert active_work_at(text, text.index("Mornye")) == "wuwa"
    states = chapter_work_states(text)
    assert tuple(state.active for state in states) == ("wuwa", "wuwa")


def test_active_work_at_blank_space_keeps_the_previous_paragraph() -> None:
    text = "鸣潮档案\n\n绝区零档案"
    assert active_work_at(text, 0) == "wuwa"
    assert active_work_at(text, text.index("\n\n") + 1) == "wuwa"
    assert active_work_at(text, text.index("绝区零")) == "zzz"
    assert active_work_at("  \n\n" + text, 0) is None


def test_single_newline_paragraphs_follow_the_shared_view() -> None:
    text = "鸣潮档案\n绝区零档案\nMornye"
    states = chapter_work_states(text, single_newline_paragraphs=True)
    assert len(states) == 3
    assert tuple(state.active for state in states) == ("wuwa", "zzz", "zzz")


def test_archive_aliases_feed_classification() -> None:
    decision = scope_archive_facts(
        "露西的衣装。",
        (ArchiveFact("露西", "lucy", True, aliases=("Lucy",)),),
    )
    assert decision.dropped[0].reason is ArchiveDropReason.NO_WUWA_CONTEXT


@pytest.mark.parametrize("phrase", ["Resonance Skill", "Resonance Liberation", "Resonance Chain 6"])
def test_exclusive_phrases_authorize_lucy(phrase: str) -> None:
    fact = ArchiveFact("Lucy", "lucy", True)
    assert scope_archive_facts(f"Lucy uses {phrase}.", (fact,)).kept == (fact,)


@pytest.mark.parametrize("line_mode", [False, True])
def test_single_line_chapter_switch_isolates_archive_facts(line_mode: bool) -> None:
    text = "鸣潮角色档案\n莫宁的档案。\n绝区零角色档案\nLucy的档案。"
    decision = scope_archive_facts(
        text, (ArchiveFact("Lucy", "lucy", True),), single_newline_paragraphs=line_mode
    )
    assert decision.kept == ()
    assert decision.dropped[0].reason is ArchiveDropReason.OTHER_WORK
