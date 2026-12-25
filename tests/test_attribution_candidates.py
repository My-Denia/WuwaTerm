"""The number-attribution reader behind ``targeted-review-v1`` (ADR 0024)."""

from __future__ import annotations

import pytest

from wuwaterm.attribution_candidates import MAX_SIDE_SCALARS, has_attribution_candidate

SWAP_SOURCE = "攻击力提升20%，暴击率提升10%。"
SWAP_TARGET = "ATK +10%, CRIT Rate +20%."


@pytest.mark.parametrize(
    ("source", "target"),
    [
        (SWAP_SOURCE, SWAP_TARGET),
        # Markup, templates and builds (`SapTag=0`, `S3R1`) are not stat values.
        (
            "在{Cus:Sap,S=stack P=stacks SapTag=0}任务中，<color=Red>攻击力提升20%</color>，"
            "暴击率提升10%，S3R1时再解锁。",
            "During the <color=Red>ATK +10%</color> task, CRIT Rate +20% at S3R1.",
        ),
    ],
    ids=["plain", "markup"],
)
def test_one_value_moved_onto_another_stat_is_a_candidate(source, target):
    assert has_attribution_candidate(source, target)


@pytest.mark.parametrize(
    ("source", "target"),
    [
        ("造成20%伤害，冷却8秒。", "Cooldown: 8s. Deals 20% DMG."),
        ("Cooldown: 8s. Deals 20% DMG.", "造成20%伤害，冷却8秒。"),
        (SWAP_SOURCE, "ATK +20%, CRIT Rate +10%."),
        # 10 only on the target is Layer 1's number_missing question.
        ("攻击力提升20%。", "ATK +20%, CRIT Rate +10%."),
        # Both stats are "20%": no slot owns the number, so nothing is paired.
        ("攻击力与暴击率均为20%。", "ATK and CRIT Rate are both 20%."),
    ],
    ids=["reordered", "reordered-en-zh", "every-value-kept", "one-sided-value", "shared-value"],
)
def test_a_pair_that_moves_no_value_is_not_a_candidate(source, target):
    assert not has_attribution_candidate(source, target)


def test_the_reader_is_bounded_on_both_sides():
    padding = " " * MAX_SIDE_SCALARS
    assert not has_attribution_candidate(SWAP_SOURCE + padding, SWAP_TARGET)
    assert not has_attribution_candidate(SWAP_SOURCE, SWAP_TARGET + padding)
