"""Document- and occurrence-scoped entity evidence, and near-name isolation.

The cases come from the MY-776 ``archive-context`` probe: a Zenless Zone Zero
document must not receive Wuthering Waves dossier facts for ``Lucy``, while a
Wuthering Waves document keeps them even when the marker is in another
paragraph, and a name that is only close to an official one must neither
receive that official's dossier nor let the answer usurp its rendering.
"""

from __future__ import annotations

import pytest

from wuwaterm.entity_scope import (
    ArchiveDropReason,
    ArchiveFact,
    NearNameGuard,
    OfficialName,
    SurfaceScope,
    active_work_at,
    build_near_name_guard,
    chapter_work_states,
    classify_surface,
    document_wuwa_anchors,
    guard_near_name_output,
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
        ("莫宁", SurfaceScope.COLLIDING),
        ("露西", SurfaceScope.COLLIDING),
        ("清宵", SurfaceScope.COLLIDING),
        ("爱弥斯", SurfaceScope.DISTINCTIVE),
        ("洛瑟菈", SurfaceScope.DISTINCTIVE),
        ("世界观", SurfaceScope.COLLIDING),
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


# --- near-name isolation ---------------------------------------------------

_LUCILLA = OfficialName("wuwa-lucilla", "Lucilla", "洛瑟菈")


def test_near_name_blocks_the_official_dossier() -> None:
    guard = build_near_name_guard("Lucielle braided her hair.", (_LUCILLA,))
    assert guard.blocked_entity_ids() == ("wuwa-lucilla",)
    decision = scope_archive_facts(
        "Lucielle braided her hair.",
        (ArchiveFact("Lucilla", "wuwa-lucilla", True, "ability"),),
        official_surfaces=("Lucielle",),
        near_name_guard=guard,
    )
    assert decision.kept == ()
    assert decision.dropped[0].reason is ArchiveDropReason.NEAR_NAME


def test_near_name_guard_reports_usurpation_without_rewriting() -> None:
    guard = build_near_name_guard("Lucielle braided her hair.", (_LUCILLA,))
    answer = "洛瑟菈编好了头发，洛瑟菈笑了。"
    alerts = guard.check(answer)
    assert [(alert.start, alert.end) for alert in alerts] == [(0, 3), (9, 12)]
    assert {alert.rule for alert in alerts} == {"near_name_usurpation"}
    assert {alert.rendering for alert in alerts} == {"洛瑟菈"}
    assert guard_near_name_output(guard, answer) == alerts


def test_near_name_guard_ignores_a_real_mention_and_inflections() -> None:
    for source in (
        "Lucilla braided her hair.",
        "Lucillas braided their hair.",
        "Lucilla's hair is long.",
    ):
        guard = build_near_name_guard(source, (_LUCILLA,))
        assert guard.matches == ()
        assert guard.blocked_entity_ids() == ()
        assert guard.check("洛瑟菈编好了头发。") == ()


def test_near_name_guard_has_nothing_to_report_without_a_rendering() -> None:
    official = OfficialName("x", "Luciella")
    guard = build_near_name_guard("Lucielle braided her hair.", (official,))
    assert guard.matches
    assert guard.check("Lucielle braided her hair.") == ()


@pytest.mark.parametrize(
    ("mode", "official_names", "answer", "blocked", "alerted"),
    [
        ("no_terms", (), "露希儿编好了头发。", False, False),
        (
            "correct_term",
            (OfficialName("wuwa-lucielle", "Lucielle", "露希儿"),),
            "露希儿编好了头发。",
            False,
            False,
        ),
        (
            "near_name_distractor",
            (_LUCILLA,),
            "洛瑟菈编好了头发。",
            True,
            True,
        ),
    ],
)
def test_wmt25_three_terminology_modes(
    mode: str,
    official_names: tuple[OfficialName, ...],
    answer: str,
    blocked: bool,
    alerted: bool,
) -> None:
    """No terminology / correct terminology / near-name distractor.

    The distractor is the only mode that may block injection or raise a guard
    alert; the correct term is a real mention, and with no terms there is
    nothing to confuse.
    """
    guard = build_near_name_guard("Lucielle braided her hair.", official_names)
    assert bool(guard.blocked_entity_ids()) is blocked, mode
    assert bool(guard.check(answer)) is alerted, mode


def test_guard_is_deterministic() -> None:
    guard = build_near_name_guard("Lucielle braided her hair.", (_LUCILLA,))
    assert guard == build_near_name_guard("Lucielle braided her hair.", (_LUCILLA,))
    assert guard.matches[0].candidate == "lucielle"
    assert guard.matches[0].distance == 2


def test_empty_guard_reports_nothing() -> None:
    guard = NearNameGuard(matches=())
    assert guard.blocked_entity_ids() == ()
    assert guard.check("洛瑟菈。") == ()
