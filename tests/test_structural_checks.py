"""Tests for pure stdlib structural verification and regrouping helpers."""

from __future__ import annotations

import secrets
import sys
import time

import pytest

from wuwaterm.structural_checks import (
    ParagraphStructureReport,
    STRUCTURE_RULES,
    StructureFinding,
    StructureLayout,
    StructureSpan,
    TAG_BINDING_RULE_ID,
    TAG_SEVERITY_DISPLAY_ONLY,
    TAG_SEVERITY_FATAL,
    check_paragraph_structure,
    check_segment_structure,
    check_segments_batch,
    check_tag_binding,
    classify_tag_integrity_failure,
    cumulative_cuts,
    extract_placeholders,
    has_text,
    line_scalar_counts,
    line_share_ratios,
    lines_merged_and_split,
    merged_line_indices,
    paragraph_line_counts,
    regroup_lines_into_source_paragraphs,
    split_line_indices,
)
from wuwaterm.text_spans import CLAUSE_END_RE


def test_paragraph_structure_report_and_regrouping():
    assert has_text("  a  ") is True
    assert has_text(" \u3000\t ") is False
    assert cumulative_cuts([2, 1, 3]) == frozenset({2, 3})
    assert line_scalar_counts("ab c\n\nde") == [3, 2]
    assert paragraph_line_counts("a\nb\n\nc") == [2, 1]

    source = "第一段。\n第二句。\n\n第三段。"
    collapsed = "First paragraph sentence.\nSecond sentence here.\nThird paragraph."
    report = check_paragraph_structure(source, collapsed)
    assert isinstance(report, ParagraphStructureReport)
    assert report.source_counts == (2, 1)
    assert report.answer_counts == (3,)
    assert report.paragraphs_match is False
    assert report.lines_match is True
    assert report.crossing_cuts is False
    assert report.merged_and_split is False
    assert report.regroupable is True

    regrouped = regroup_lines_into_source_paragraphs(source, collapsed)
    assert paragraph_line_counts(regrouped) == [2, 1]


def test_crossing_cuts_and_merge_split_block_regrouping():
    crossing = check_paragraph_structure("a1\n\na2\na3\n\nb1", "A1\nA2\n\nA3\nB1")
    assert crossing.crossing_cuts is True
    assert crossing.regroupable is False

    ratios = line_share_ratios([20, 20, 20, 20], [38, 8, 17, 17])
    assert merged_line_indices([20, 20, 20, 20], [38, 8, 17, 17], ratios) == [0]
    assert 1 in split_line_indices(ratios)
    assert (
        lines_merged_and_split(
            "a" * 20 + "\n" + "b" * 20 + "\n" + "c" * 20 + "\n" + "d" * 20,
            "A" * 38 + "\n" + "B" * 8 + "\n" + "C" * 17 + "\n" + "D" * 17,
        )
        is True
    )


def test_number_findings_and_thousand_grouping():
    assert findings("Version 3.7.8 gives 1,000 Astrite and 50% Crit", "none") == [
        ("number_missing", "3.7.8"),
        ("number_missing", "1,000"),
        ("number_missing", "50%"),
    ]
    assert findings("Cost 1,000 and 50% Crit", "消耗 1000 与 50% 暴击") == []
    assert findings("HP: 50,1000", "HP：50、1000") == []
    assert findings("100,200,3000", "100、200") == [("number_missing", "3000")]
    assert findings("Gain 250 and 250 or 3.7", "Gain 250") == [
        ("number_missing", "250"),
        ("number_missing", "3.7"),
    ]


def test_placeholder_extraction_and_structure_checks():
    nonce = secrets.token_hex(8)
    html_a = f"__WUWA_HTML_{nonce}_0000__"
    html_b = f"__WUWA_HTML_{nonce}_0001__"
    term_a = f"__WUWA_TERM_{nonce}_0002__"
    source = f"{html_a}{{player}} hits {term_a} for %1$s and 50%dmg{html_b}"
    reordered_template = f"{html_a}{term_a}被%1$s和{{player}}命中50%dmg{html_b}"

    assert extract_placeholders(source) == (html_a, "{player}", term_a, "%1$s", html_b)
    assert check_segment_structure(source, reordered_template).findings == ()
    assert findings("Cost %s", "Cost") == [("placeholder_missing", "%s")]


def findings(source: str, target: str) -> list[tuple[str, str | None]]:
    report = check_segment_structure(source, target)
    result = []
    for finding in report.findings:
        span = finding.source_span or finding.target_span
        side = source if finding.source_span else target
        if span is not None:
            assert side[span.start : span.end] == span.text
        result.append((finding.rule_id, None if span is None else span.text))
    return result


@pytest.mark.parametrize(
    ("source", "target"),
    [
        ("获得１,０００星声", "Obtain 1000 Astrite"),
        ("Costs 1,000.50", "花费1000.5"),
        ("获得1.5万星声", "Obtain 15,000 Astrite"),
        ("获得10万", "Get 100,000"),
        ("1.5 million", "150万"),
        ("获得三个", "Get 3"),
        ("二〇二四年", "in 2024"),
        ("百分之五十", "50%"),
        ("Get twenty-one items", "获得21个"),
        ("two hundred and five", "205"),
        ("Hit twice", "命中2次"),
        ("1. 第一项\n2. 第二项", "• First\n• Second"),
        ("(1) 第一项", "First item"),
        ("①攻击 ②防御", "Attack, defend"),
        ("面积10m²", "Area of 10 square meters"),
        ("100，200", "100, 200"),
        ("100,200", "100、200"),
        ("１００,２００．５", "100、200.5"),
        ("凌晨4:00刷新", "Resets at 4 AM"),
        ("<size=20>文本</size>", "<size=20>Text</size>"),
        ("<te href=123>链接</te>", "<te href=123>link</te>"),
        ("<color=#ffd700>金</color>", "<color=#ffd700>Gold</color>"),
        ("{0}个", "{0} items"),
        ("{Male=他;Female=她}来了", "{Male=He;Female=She} is here"),
        ("今汐", "Jinhsi"),
        ("", "Anything 5"),
        # A bare `1` written in Chinese is not reported on its own.
        ("添加任意1个<ano=角色>角色</ano>", "Add any <ano=角色>Resonator</ano>"),
        ("每2秒可触发1次", "Can be triggered every 2s"),
        # `上半`/`下半` are `Phase 1`/`Phase 2`.
        ("上半卡池", "Phase 1 banners"),
        ("下半卡池", "Phase 2 banners"),
        # Han text touching the scale word does not hide it.
        ("120 million下载", "120 million downloads"),
    ],
)
def test_structure_checks_accept_equivalent_pairs(source, target):
    assert findings(source, target) == []


@pytest.mark.parametrize(
    ("source", "target", "expected"),
    [
        (
            "造成300点伤害",
            "Deals 30 damage",
            [("number_missing", "300"), ("number_unexpected", "30")],
        ),
        ("Gain 250 and 250", "获得250", [("number_missing", "250")]),
        ("消耗三个", "Consume 4", [("number_unexpected", "4")]),
        (
            "提升１２％",
            "Increase by 13%",
            [("number_missing", "１２％"), ("number_unexpected", "13%")],
        ),
        (
            "<color=Highlight>今汐</color>",
            "Jinhsi",
            [("placeholder_missing", "<color=Highlight>"), ("placeholder_missing", "</color>")],
        ),
        (
            "{PlayerName}来了",
            "{Player} is here",
            [("placeholder_missing", "{PlayerName}"), ("placeholder_unexpected", "{Player}")],
        ),
        ("%1$s获得%d", "%1$s gained", [("placeholder_missing", "%d")]),
        (
            "<b><i>x</i></b>",
            "<b><i>x</b></i>",
            [("tag_unbalanced", "<b>"), ("tag_unbalanced", "</b>")],
        ),
        (
            "<a>x</a><a name='n'/>",
            "</a>x<a><a name='n'/>",
            [("tag_unbalanced", "</a>"), ("tag_unbalanced", "<a>")],
        ),
        ("第一段\n\n第二段", "One paragraph only.", [("paragraph_count_mismatch", None)]),
        ("一行\n两行", "One line.", [("line_count_mismatch", None)]),
        ("原文 5 {0}", " \u200b\u3000", [("empty_target", None)]),
        (
            "第一段 {0}\n\n第二段 5",
            "Only {1} paragraph 6",
            [
                ("paragraph_count_mismatch", None),
                ("placeholder_missing", "{0}"),
                ("placeholder_unexpected", "{1}"),
                ("number_missing", "5"),
                ("number_unexpected", "6"),
            ],
        ),
    ],
)
def test_structure_checks_report_breaks_in_a_fixed_order(source, target, expected):
    assert findings(source, target) == expected


@pytest.mark.parametrize(
    ("source", "target", "expected"),
    [
        # The four blind spots of the 2026-11-26 audit, and their variants.
        ("攻击力提高 50%", "ATK increases by 50", [("number_missing", "50%"), ("number_unexpected", "50")]),
        ("伤害提升至1.5倍", "DMG is increased to 1.5", [("number_missing", "1.5倍"), ("number_unexpected", "1.5")]),
        ("Deals 1.5× DMG", "造成1.5点伤害", [("number_missing", "1.5×"), ("number_unexpected", "1.5")]),
        ("暴击率 +20%", "CRIT Rate −20%", [("number_missing", "+20%"), ("number_unexpected", "−20%")]),
        ("暴击率 +20%", "CRIT Rate -20%", [("number_missing", "+20%"), ("number_unexpected", "-20%")]),
        ("暴击率 +20%", "CRIT Rate –20%", [("number_missing", "+20%"), ("number_unexpected", "–20%")]),
        ("攻击力+100", "ATK-100", [("number_missing", "+100"), ("number_unexpected", "-100")]),
        ("攻击力+20%", "ATK-20%", [("number_missing", "+20%"), ("number_unexpected", "-20%")]),
        (
            "需要大于 150%",
            "Requires less than 150%",
            [("number_missing", "大于 150%"), ("number_unexpected", "less than 150%")],
        ),
        ("至少 3 层", "at most 3 stacks", [("number_missing", "至少 3"), ("number_unexpected", "at most 3")]),
        ("≥ 150%", "< 150%", [("number_missing", "≥ 150%"), ("number_unexpected", "< 150%")]),
        ("50%以下", "over 50%", [("number_missing", "50%以下"), ("number_unexpected", "over 50%")]),
        ("不低于30%", "below 30%", [("number_missing", "不低于30%"), ("number_unexpected", "below 30%")]),
        # Build markers are one fact each.
        ("S0R1即可", "S0R5 is enough", [("number_missing", "S0R1"), ("number_unexpected", "S0R5")]),
        ("S0R1即可", "S1R0 is enough", [("number_missing", "S0R1"), ("number_unexpected", "S1R0")]),
        ("推荐3+1", "2+1 is recommended", [("number_missing", "3+1"), ("number_unexpected", "2+1")]),
        ("推荐3+1配置", "This setup is recommended", [("number_missing", "3+1")]),
        ("6链后", "At S5", [("number_missing", "6链"), ("number_unexpected", "S5")]),
        # A marker naming less than the other is a different marker.
        ("S0R1即可", "S0 is enough", [("number_missing", "S0R1"), ("number_unexpected", "S0")]),
        ("推荐0+1", "S0 is recommended", [("number_missing", "0+1"), ("number_unexpected", "S0")]),
        ("S6R5", "R5", [("number_missing", "S6R5"), ("number_unexpected", "R5")]),
        # Omitted integer parts still carry value, unit and multiplicity.
        (".5 seconds", "5秒", [("number_missing", ".5 seconds"), ("number_unexpected", "5秒")]),
        (".5秒", "0.5 minutes", [("number_missing", ".5秒"), ("number_unexpected", "0.5 minutes")]),
        (".5秒，.5秒", "0.5s", [("number_missing", ".5秒")]),
        # Two units written on both sides that differ.
        ("持续20秒", "Lasts 20m", [("number_missing", "20秒"), ("number_unexpected", "20m")]),
        ("冷却2分钟", "Cooldown: 2s", [("number_missing", "2分钟"), ("number_unexpected", "2s")]),
        # Scale identity through the PyO3 bridge (full matrix lives in Rust unit tests).
        ("5 million", "5 billion", [("number_missing", "5 million"), ("number_unexpected", "5 billion")]),
        ("5万", "5亿", [("number_missing", "5万"), ("number_unexpected", "5亿")]),
        (
            "550–600 million",
            "5.5亿至7亿",
            [("number_missing", "600 million"), ("number_unexpected", "7亿")],
        ),
        ("5 million, 5", "500万", [("number_missing", "5")]),
        ("5–10 km", "5000秒至10000米", [("number_missing", "5"), ("number_unexpected", "5000秒")]),
        ("下半卡池", "Phase 3 banners", [("number_unexpected", "3")]),
        # A bare `1` in Chinese is reported when the other side has a number of its own.
        ("添加任意1个角色", "Add any 2 Resonators", [("number_missing", "1"), ("number_unexpected", "2")]),
        (
            "每2秒可触发1次",
            "Can be triggered 3 times every 2s",
            [("number_missing", "1"), ("number_unexpected", "3 times")],
        ),
        # A `1` written in English, or carrying a percent sign, is always reported.
        ("Obtain 1 「星声」", "获得「星声」", [("number_missing", "1")]),
        # `01` belongs to a time or a date, not to `1个`.
        ("活动将于12:01结束", "Event ends at 12:00", [("number_missing", "01")]),
        ("提升1%", "Grants a bonus", [("number_missing", "1%")]),
    ],
)
def test_structure_checks_report_changed_numeric_facts(source, target, expected):
    assert findings(source, target) == expected
    # The rule is symmetric: swapped sides report the same spans.
    swapped = {"number_missing": "number_unexpected", "number_unexpected": "number_missing"}
    assert sorted(findings(target, source)) == sorted(
        (swapped[rule], text) for rule, text in expected
    )


@pytest.mark.parametrize(
    ("source", "target"),
    [
        # A sign, unit or comparison written on one side only.
        ("受到的伤害降低15%", "DMG taken -15%"),
        ("暴击率+20%", "Crit Rate increases by 20%"),
        ("至少需要3层", "Requires 3 stacks"),
        ("冷却时间：12秒", "Cooldown: 12"),
        # The same fact written differently.
        ("50%", "50 percent"),
        ("50%", "50 per cent"),
        ("百分之50", "50%"),
        ("1.5倍", "1.5 times"),
        ("1.5倍", "x1.5"),
        ("2倍伤害", "double DMG"),
        ("暴击伤害-10%", "Crit DMG −10%"),
        ("防御力–20%", "DEF -20%"),
        ("150%以上", "over 150%"),
        ("不超过3次", "no more than 3 times"),
        ("至少3层", "3 or more stacks"),
        ("至少3层", "3 stacks or more"),
        ("最多2次", "up to 2 times"),
        ("10米内", "within 10m"),
        ("20分钟", "20m"),
        ("0.5秒", "0.5s"),
        ("Wait .5 seconds", "等待0.5 秒"),
        ("持续．０５秒", "Lasts 0.05s"),
        (".25–.5 seconds", "0.25至0.5秒"),
        # Counts that English writes as `×N` or `N times`.
        ("获得100星声", "Obtain Astrite ×100"),
        ("攻击3次", "Attacks 3 times"),
        # Ranges and lists: the dash is not a sign, the last unit covers all.
        ("100–150", "100-150"),
        ("攻击提升30%-45%", "ATK +30-45%"),
        ("技能倍率50%/60%/70%", "Multipliers: 50/60/70%"),
        ("持续3至5秒", "Lasts 3-5s"),
        ("1.5~2倍", "1.5x-2x"),
        ("第1-2关", "Stages 1-2"),
        ("2025年5月22日", "2025-05-22"),
        ("4-3-3-1-1", "4-3-3-1-1"),
        ("Type-2无人机", "Type 2 drone"),
        # Scale identity, shared ranges, and unit/chain boundaries through the PyO3 bridge.
        ("5 million and 5", "500万和5"),
        ("4 billion, April", "40亿、4月"),
        ("550–600 million", "5.5亿至6亿"),
        ("距离5千米", "Distance 5 km"),
        ("5千米", "5000米"),
        ("5千克", "5 kg"),
        ("5千克", "5000克"),
        ("5千瓦", "5000瓦"),
        ("1–2万–3万", "1–20000–30000"),
        # Comparisons and units read across markup, never across placeholders.
        ("生命值低于<color=Red>50%</color>时", "When HP is <color=Red>below 50%</color>"),
        ("获得<color=Highlight>1.1</color>倍积分", "Yields <color=Highlight>1.1x</color> points"),
        ("提升{0}%，持续5秒", "+{0}% for 5s"),
        # Build markers in their other spellings, and arithmetic left alone.
        ("C0R1的椿", "An S0R1 Camellya"),
        ("0链1精", "S0R1"),
        ("0+1配置", "S0R1 setup"),
        ("3+1的赞妮", "Zani at Sequence 3 with Refinement 1"),
        ("6链0精", "S6R0"),
        ("S1赛季第12层", "Floor 12 in Season 1"),
        ("1+1=2", "1+1=2"),
        ("伤害提升5+1倍", "DMG +5+1x"),
        ("造成5+1倍伤害", "Deals 5+1x DMG"),
        ("造成5+1倍伤害", "Deals 5+1X DMG"),
        ("1+2×3", "1+2*3"),
        # A trailing `and below` that opens the next number is not this one's,
        # even across a markup tag.
        ("持续至少3回合，生命值低于50%时", "Lasts 3 turns and below 50% HP"),
        (
            "持续至少3回合，生命值低于<color=Red>50%</color>时",
            "Lasts 3 turns and below <color=Red>50%</color> HP",
        ),
        (
            "持续3回合，生命值低于<color=Red>50%</color>",
            "Lasts 3 turns and below <color=Red>50%</color>",
        ),
        # Client `{Cus:...}` template directives are masked from number reading
        # without entering placeholder comparison.
        ("最多叠加{0}层", "Stacks up to {0} {Cus:Sap,S=stack P=stacks SapTag=0}"),
        ("按任意键继续", "Press {Cus:Ipt,PC=Space Mobile=Tap} to continue"),
        # Digits glued after an ASCII letter or hyphenated code excuse only.
        ("索拉等级", "SOL3 Phase"),
        ("索拉", "SOL-3"),
        ("Sol-3", "SOL-3"),
        ("锁天工", "T-G0NG"),
        ("普通文本", "Ax2"),
        # Standalone uppercase ASCII Roman numerals (1-39) excuse only.
        ("伤痕2", "Scar II"),
        ("体能训练4", "Physical Training IV"),
        ("挑战39", "Challenge XXXIX"),
        ("挑战2", "LVIV_A_II"),
        # Month names account for the month of a date.
        ("11月26日06:00", "November 26, 06:00"),
        ("4月{0}日开启", "Available Apr {0}"),
        # Which number goes with which attribute is not checked (Layer 2).
        ("攻击力 20%，暴击率 10%", "ATK 10%, CRIT Rate 20%"),
    ],
)
def test_structure_checks_accept_the_same_numeric_facts(source, target):
    assert findings(source, target) == []
    assert findings(target, source) == []


def test_numbers_of_one_value_pair_as_many_as_their_facets_allow():
    # Reading order alone would give the unsigned 70 to `More than 70` and
    # leave `<=70` with nothing; a maximum matching pairs all four.
    source = "70<数量：A。30<数量<=70：B。"
    target = "More than 70: A. 30 to 70: B."
    assert findings(source, target) == []
    assert findings("+20% 和 20%", "20% and −20%") == []
    assert findings("+20% 和 +20%", "20% and −20%") == [
        ("number_missing", "+20%"),
        ("number_unexpected", "−20%"),
    ]


def test_cus_and_sap_tag_masking_ignores_wrapper_and_keeps_real_numbers():
    # `SapTag=1` inside `{Cus:Sap,...}` and `<SapTag=1>`/`</SapTag>` must neither
    # raise placeholder/number findings on their own nor excuse missing numbers.
    result = findings(
        "每2秒可触发3次",
        "triggered <SapTag=3>{1}</SapTag> {Cus:Sap,S=time P=times SapTag=3} every {0}s",
    )
    assert result == [
        ("placeholder_unexpected", "{1}"),
        ("placeholder_unexpected", "{0}"),
        ("number_missing", "2秒"),
        ("number_missing", "3"),
    ]
    assert findings(
        "每2秒可触发1次",
        "triggered <SapTag=1>1</SapTag> {Cus:Sap,S=time P=times SapTag=1} every 2s",
    ) == []
    assert findings(
        "每2秒可触发2次",
        "triggered <SapTag=1>1</SapTag> {Cus:Sap,S=time P=times SapTag=1} every 2s",
    ) == [("number_missing", "2"), ("number_unexpected", "1")]


def test_clause_end_re_keeps_decimals_and_thousands():
    assert [m.start() for m in CLAUSE_END_RE.finditer("1.5s, 1,000. Next")] == [4, 11]


def test_letter_glued_digits_and_roman_boundaries():
    # Glued `3` in `SOL3` / `SOL-3` excuses Chinese `3`, while 3 != 4 stays flagged.
    assert findings("索拉等级3阶", "SOL3 Phase 4") == [("number_unexpected", "4")]
    assert findings("索拉等级3阶", "SOL-3 Phase 4") == [("number_unexpected", "4")]
    # Exception (b): glued digits carrying an attached percent or unit are still reported.
    assert findings("生命值40%", "HP50%") == [
        ("number_missing", "40%"),
        ("number_unexpected", "50%"),
    ]
    # Exception (a): standalone `x`/`X` multiplier prefix is still reported.
    assert findings("枢芯×1", "Kernel x2") == [
        ("number_missing", "×1"),
        ("number_unexpected", "x2"),
    ]
    # Trailing `and below` before a tagged number does not attach to `3` or widen its span.
    assert findings(
        "持续4回合，生命值低于<color=Red>50%</color>",
        "Lasts 3 turns and below <color=Red>50%</color>",
    ) == [("number_missing", "4"), ("number_unexpected", "3")]
    # Pronoun `I` followed by English prose does not excuse `1`, and `I have 1 apple` still flags `1`.
    assert findings("我有苹果", "I have 1 apple") == [("number_unexpected", "1")]
    assert findings("提升1%", "I have an apple") == [("number_missing", "1%")]
    assert findings("提升1%", "I’ve got an apple") == [("number_missing", "1%")]
    # `LVIV` is not a Roman numeral (preceded/joined with letters); only `II` excuses 2.
    assert findings("挑战4", "LVIV_A_II") == [("number_missing", "4")]
    # L/C/D/M are excluded from ASCII Roman numeral excuses.
    assert findings("等级50", "Tier L") == [("number_missing", "50")]
    assert findings("数量100", "Rank C") == [("number_missing", "100")]


@pytest.mark.parametrize(
    "pair",
    [
        ("+1" * 1000, "-1" * 1000),
        ("1%" * 1000, "1 " * 1000),
        ("S0R1" * 500, "S1R0" * 500),
        ("不" * 1990 + "低于50%", "less " * 395 + "than 5"),
        ("大于3" * 666, "小于3" * 666),
        ("".join(f"+{n}% {n}秒 >{n} " for n in range(1000))[:2000],
         "".join(f"-{n}% {n}m <{n} " for n in range(1000))[:2000]),
        ("9" * 2000, "亿" * 2000),
        (("{Cus:Sap,S=stack P=stacks SapTag=0} " * 60)[:2000], ("{Cus:Sap," + "a" * 1990)[:2000]),
        (("XXXVIII IV I have " * 120)[:2000], ("SOL3 T-G0NG HP50% " * 120)[:2000]),
    ],
)
def test_numeric_facts_stay_linear_on_adversarial_sides(pair):
    """Cost may grow with the input, but not faster than it does.

    Counted as executed Python lines for the full pair and for the same pair
    cut in half, which does not depend on the runner's load or on coverage.
    A linear pass measures about 2x; a Python loop that walks every token for
    each number measures about 4x. Work inside a single C call, such as a
    regex or str method re-reading the text for every match, adds no lines,
    so this test does not catch it.
    """
    source, target = pair
    half = _executed_lines(source[: len(source) // 2], target[: len(target) // 2])
    full = _executed_lines(source, target)
    assert full < 3 * half


def _executed_lines(source: str, target: str) -> int:
    """Executed Python lines of one structure check; deterministic, unlike time."""
    count = 0

    def trace(frame, event, arg):
        nonlocal count
        count += event == "line"
        return trace

    # Keep any outer tracer (coverage) and hand it back afterwards.
    previous = sys.gettrace()
    sys.settrace(trace)
    try:
        check_segment_structure(source, target)
    finally:
        sys.settrace(previous)
    return count


def test_printf_zero_run_is_read_in_linear_time():
    # An ambiguous printf pattern took about 1 s at 24 zeros and doubled per zero.
    text = "%" + "0" * 40 + "z"
    started = time.perf_counter()
    assert check_segment_structure(text, text).findings == ()
    assert time.perf_counter() - started < 1.0


def test_structure_layout_counts_paragraphs_and_lines():
    report = check_segment_structure("a\r\nb\r\n\r\nc", "A\nB\n\nC")
    assert report.findings == ()
    assert report.layout == StructureLayout(
        source_paragraphs=2, target_paragraphs=2, source_lines=3, target_lines=3
    )


def test_check_segments_batch_matches_single_calls():
    assert check_segments_batch([]) == []
    pairs = [("暴击率 +20%", "CRIT Rate −20%"), ("获得1.5万星声", "Obtain 15,000 Astrite")]
    assert check_segments_batch(pairs) == [check_segment_structure(s, t) for s, t in pairs]


def test_tag_binding_catches_displaced_anchors_and_avoids_false_positives():
    # `tag_binding` stays outside the locked structure-check-v1 wire enum.
    assert TAG_BINDING_RULE_ID not in STRUCTURE_RULES

    # Misbound star count: `5` leaves `<b>` and lands outside it.
    res = check_tag_binding("<b>5星</b>共鸣者", "5-Star <b>Resonator</b>")
    assert res == (
        StructureFinding(
            rule_id=TAG_BINDING_RULE_ID,
            source_span=StructureSpan(3, 4, "5"),
            target_span=StructureSpan(0, 1, "5"),
        ),
    )

    # Misbound percentage and comma-grouped numeric normalization.
    pct = check_tag_binding("<b>50%</b>暴击率", "50% <b>CRIT Rate</b>")
    assert len(pct) == 1 and pct[0].rule_id == TAG_BINDING_RULE_ID
    assert pct[0].source_span == StructureSpan(3, 6, "50%")
    assert pct[0].target_span == StructureSpan(0, 3, "50%")

    grouped = check_tag_binding("<b>1,000</b>星声", "1000 <b>Astrite</b>")
    assert len(grouped) == 1 and grouped[0].rule_id == TAG_BINDING_RULE_ID
    assert grouped[0].source_span == StructureSpan(3, 8, "1,000")
    assert grouped[0].target_span == StructureSpan(0, 4, "1000")

    # Misbound Latin/code tokens (`HP`, `S0R1`) and link tag body text.
    hp = check_tag_binding("<b>HP</b>回复", "HP <b>restored</b>")
    assert len(hp) == 1 and hp[0].source_span == StructureSpan(3, 5, "HP")

    build = check_tag_binding("推荐<b>S0R1</b>配置", "S0R1 <b>setup</b> recommended")
    assert len(build) == 1 and build[0].source_span == StructureSpan(5, 9, "S0R1")

    # Hyphenated identifiers stay atomic when present in source without
    # polluting standalone numbers or hiding merged target stat formulas.
    sol = check_tag_binding("到达<b>SOL-3</b>阶段", "SOL-3 <b>phase</b> reached")
    assert len(sol) == 1 and sol[0].source_span == StructureSpan(5, 10, "SOL-3")
    assert check_tag_binding("到达<b>SOL-3</b>阶段", "Reached <b>SOL-3</b> phase") == ()

    sol_and_3_out = check_tag_binding(
        "SOL-3阶段获得<b>3</b>点", "SOL-3 phase, gain 3 <b>points</b>"
    )
    assert len(sol_and_3_out) == 1
    assert sol_and_3_out[0].source_span == StructureSpan(12, 13, "3")
    assert sol_and_3_out[0].target_span == StructureSpan(18, 19, "3")

    sol_and_3_swap = check_tag_binding(
        "SOL-3阶段获得<b>3</b>点", "<b>SOL-3</b> phase, gain 3 points"
    )
    assert len(sol_and_3_swap) == 1
    assert sol_and_3_swap[0].source_span == StructureSpan(12, 13, "3")
    assert sol_and_3_swap[0].target_span == StructureSpan(25, 26, "3")

    both_displaced = check_tag_binding(
        "<b>SOL-3</b>和<b>3</b>", "SOL-3 and 3 <b>points</b>"
    )
    assert [(f.source_span.text if f.source_span else None) for f in both_displaced] == [
        "SOL-3",
        "3",
    ]

    ns_sol = check_tag_binding("到达<b>ns::SOL-3</b>阶段", "ns::SOL-3 <b>phase</b> reached")
    assert len(ns_sol) == 1 and ns_sol[0].source_span == StructureSpan(5, 14, "ns::SOL-3")
    assert ns_sol[0].target_span == StructureSpan(0, 9, "ns::SOL-3")

    hp_num = check_tag_binding("HP-<b>100</b>点", "HP-100 <b>points</b>")
    assert hp_num == (
        StructureFinding(
            rule_id=TAG_BINDING_RULE_ID,
            source_span=StructureSpan(6, 9, "100"),
            target_span=StructureSpan(3, 6, "100"),
        ),
    )

    hp_dec = check_tag_binding("HP-<b>1.5</b>秒", "HP-1.5 <b>s</b>")
    assert hp_dec == (
        StructureFinding(
            rule_id=TAG_BINDING_RULE_ID,
            source_span=StructureSpan(6, 9, "1.5"),
            target_span=StructureSpan(3, 6, "1.5"),
        ),
    )

    hp_sub_100 = check_tag_binding("<b>HP</b>-100", "HP-100 <b>bonus</b>")
    assert hp_sub_100 == (
        StructureFinding(
            rule_id=TAG_BINDING_RULE_ID,
            source_span=StructureSpan(3, 5, "HP"),
            target_span=StructureSpan(0, 2, "HP"),
        ),
    )

    hp_bonus = check_tag_binding("<b>HP</b>+20%", "HP+20% <b>bonus</b>")
    assert len(hp_bonus) == 1 and hp_bonus[0].source_span == StructureSpan(3, 5, "HP")
    assert hp_bonus[0].target_span == StructureSpan(0, 2, "HP")

    hp_minus = check_tag_binding("<b>HP</b>-20%", "HP-20% <b>penalty</b>")
    assert len(hp_minus) == 1 and hp_minus[0].source_span == StructureSpan(3, 5, "HP")
    assert hp_minus[0].target_span == StructureSpan(0, 2, "HP")

    hp_slash = check_tag_binding("<b>HP</b>/ATK", "HP/ATK <b>bonus</b>")
    assert len(hp_slash) == 1 and hp_slash[0].source_span == StructureSpan(3, 5, "HP")

    link_src = '<a href="https://example.com/item/5">5星</a>共鸣者'
    link_tgt = '5-Star <a href="https://example.com/item/5">Resonator</a>'
    link_res = check_tag_binding(link_src, link_tgt)
    assert len(link_res) == 1 and link_res[0].rule_id == TAG_BINDING_RULE_ID
    assert link_res[0].source_span is not None
    assert link_src[link_res[0].source_span.start : link_res[0].source_span.end] == "5"
    assert link_res[0].target_span is not None
    assert link_tgt[link_res[0].target_span.start : link_res[0].target_span.end] == "5"

    # Official entity pair mapping catches cross-language anchor displacement.
    ent_bad = check_tag_binding(
        "<b>今汐</b>是最强主C",
        "Jinhsi is the strongest <b>main DPS</b>",
        entity_pairs=[("今汐", "Jinhsi")],
    )
    assert len(ent_bad) == 1
    assert ent_bad[0].source_span == StructureSpan(3, 5, "今汐")
    assert ent_bad[0].target_span == StructureSpan(0, 6, "Jinhsi")

    ent_ok = check_tag_binding(
        "<b>今汐</b>是最强主C",
        "<b>Jinhsi</b> is the strongest main DPS",
        entity_pairs=[("今汐", "Jinhsi")],
    )
    assert ent_ok == ()

    # Legal bilingual reordering keeps each anchor inside its own tag.
    assert (
        check_tag_binding("<b>5星</b><i>共鸣者</i>", "<i>Resonator</i> of <b>5-Star</b>")
        == ()
    )
    # Full-width percent kept inside tag is accepted.
    assert check_tag_binding("<b>50%</b>暴击", "<b>50％</b> CRIT") == ()
    # Anchor appearing both inside and outside the tag in source is not exclusive.
    assert (
        check_tag_binding("<b>5星</b>共鸣者和5星武器", "5-Star <b>Resonator</b> and 5-Star weapon")
        == ()
    )
    # Anchor translated rather than displaced outside is not a binding defect.
    assert check_tag_binding("<b>HP</b>回复", "<b>生命值</b> restored") == ()
    # Anchor kept inside alongside an outside copy is not wholly displaced.
    assert (
        check_tag_binding("<b>5星</b>共鸣者", "5-Star <b>5-Star Resonator</b>") == ()
    )
    # Prose-only modifiers with no objective anchor never false-positive.
    assert check_tag_binding("<b>强大</b>的共鸣者", "A powerful <b>Resonator</b>") == ()
    # Short uppercase preposition does not collide with lowercase English prose.
    assert check_tag_binding("<b>IN</b> game", "in <b>the game</b>") == ()
    # Completely dropped tags belong to placeholder_missing / paired_tag_integrity.
    assert check_tag_binding("<b>5星</b>共鸣者", "5-Star Resonator") == ()
    # Nested tag misbinding reports once per displaced span.
    nested = check_tag_binding(
        '<a href="https://example.com/guide"><b>5星</b></a>共鸣者',
        '5-Star <a href="https://example.com/guide"><b>Resonator</b></a>',
    )
    assert len(nested) == 1


def test_classify_tag_integrity_failure_shadow_severity():
    # Fatal corruptions.
    assert (
        classify_tag_integrity_failure("<b>文本</b>", "   ") == TAG_SEVERITY_FATAL
    )
    assert (
        classify_tag_integrity_failure("<b>{0}</b>", "<b>text</b>")
        == TAG_SEVERITY_FATAL
    )
    assert (
        classify_tag_integrity_failure("<b>%s</b>", "<b>text</b>")
        == TAG_SEVERITY_FATAL
    )
    assert (
        classify_tag_integrity_failure("<b>a</b>", "<b>a") == TAG_SEVERITY_FATAL
    )
    assert (
        classify_tag_integrity_failure("<b><i>x</i></b>", "<b><i>x</b></i>")
        == TAG_SEVERITY_FATAL
    )
    assert (
        classify_tag_integrity_failure(
            '<a href="https://example.com/1">link</a>',
            '<a href="https://example.com/2">link</a>',
        )
        == TAG_SEVERITY_FATAL
    )
    assert (
        classify_tag_integrity_failure(
            "<b>a</b>", "<b>a</b> <a href=\"https://example.com/x\">"
        )
        == TAG_SEVERITY_FATAL
    )
    assert (
        classify_tag_integrity_failure("<b>重要</b>", "Important")
        == TAG_SEVERITY_FATAL
    )
    assert (
        classify_tag_integrity_failure("<color=Red>50%</color>", "<color=Blue>50%</color>")
        == TAG_SEVERITY_FATAL
    )
    assert (
        classify_tag_integrity_failure("<b>5星</b>共鸣者", "5-Star <b>Resonator</b>")
        == TAG_SEVERITY_FATAL
    )
    assert (
        classify_tag_integrity_failure(
            "<b>a</b>", "<b>a</b>", findings=(StructureFinding(TAG_BINDING_RULE_ID),)
        )
        == TAG_SEVERITY_FATAL
    )
    assert (
        classify_tag_integrity_failure(
            "<te href=123>a b</te>", "<te href=123>a</te> <te href=123>b</te>"
        )
        == TAG_SEVERITY_FATAL
    )
    # Non-tag opaque placeholder mismatch (e.g. `{PlayerName}` renamed).
    assert (
        classify_tag_integrity_failure("<b>{PlayerName}</b>", "<b>{Player}</b>")
        == TAG_SEVERITY_FATAL
    )
    # Unclosed tag opener followed by another tag before end-of-string.
    assert (
        classify_tag_integrity_failure("<b>a</b>", '<a href="https://x" <b>a</b>')
        == TAG_SEVERITY_FATAL
    )
    # Tags alone must not mask completely dropped visible prose.
    assert (
        classify_tag_integrity_failure("<b>重要</b>", "<b></b><b></b>")
        == TAG_SEVERITY_FATAL
    )
    assert (
        classify_tag_integrity_failure("<b>重要</b>", "<b>   </b>")
        == TAG_SEVERITY_FATAL
    )
    # Self-closing display tags cannot be dropped or invented.
    assert classify_tag_integrity_failure("a<br/>b", "ab") == TAG_SEVERITY_FATAL
    assert classify_tag_integrity_failure("ab", "a<br/>b") == TAG_SEVERITY_FATAL

    # Display-only formatting drift: legal split or re-nesting of balanced pure
    # display tags present in source with semantics, placeholders and links intact.
    assert (
        classify_tag_integrity_failure("<b>a b</b>", "<b>a</b> <b>b</b>")
        == TAG_SEVERITY_DISPLAY_ONLY
    )
    assert (
        classify_tag_integrity_failure("<b>a<br/>b</b>", "<b>a</b><br/><b>b</b>")
        == TAG_SEVERITY_DISPLAY_ONLY
    )
    assert (
        classify_tag_integrity_failure("<b><i>x</i></b>", "<i><b>x</b></i>")
        == TAG_SEVERITY_DISPLAY_ONLY
    )
    assert (
        classify_tag_integrity_failure(
            "<b>5星</b>共鸣者", "<b>5-Star</b> <b>Resonator</b>"
        )
        == TAG_SEVERITY_DISPLAY_ONLY
    )
    assert (
        classify_tag_integrity_failure(
            "<color=#ffd700>a b</color>",
            "<color=#ffd700>a</color> <color=#ffd700>b</color>",
        )
        == TAG_SEVERITY_DISPLAY_ONLY
    )
    # Translated gender switch prose stays non-fatal when display tag splits.
    assert (
        classify_tag_integrity_failure(
            "<b>{Male=他;Female=她} 来了</b>",
            "<b>{Male=He;Female=She}</b> <b>arrived</b>",
        )
        == TAG_SEVERITY_DISPLAY_ONLY
    )
