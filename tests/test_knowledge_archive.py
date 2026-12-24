"""Synthetic tests for offline archive extraction and streaming corpus mining."""

from __future__ import annotations

import json
from pathlib import Path

from wuwaterm.knowledge_archive import (
    ENTITY_CARD_SCHEMA_VERSION,
    EntityCard,
    extract_knowledge_archive,
    iter_aligned_multitext,
    iter_multitext,
    read_entity_cards_jsonl,
    render_compact_card,
    write_entity_cards_jsonl,
)
from wuwaterm.knowledge_mining import (
    classify_key_family,
    mine_aligned_corpus,
)


def _write_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def _build_fixture_root(tmp_path: Path) -> Path:
    root = tmp_path / "wd"
    bd = root / "BinData"

    root.mkdir(parents=True, exist_ok=True)
    (root / "README.md").write_text("# Fixture\n> Game Version: 9.9.9\n", encoding="utf-8")

    # BinData tables
    _write_json(
        bd / "role" / "roleinfo.json",
        [
            {
                "Id": 1001,
                "Name": "RoleInfo_1001_Name",
                "NickName": "RoleInfo_1001_NickName",
                "SkillId": 1001,
                "RoleType": 1,
                "QualityId": 5,
                "ElementId": 4,
                "WeaponType": 2,
                "ParentId": 0,
            },
            {
                "Id": 5001,
                "Name": "RoleInfo_5001_Name",
                "NickName": "",
                "SkillId": 1001,
                "RoleType": 2,
                "QualityId": 4,
                "ElementId": 4,
                "WeaponType": 2,
                "ParentId": 0,
            },
        ],
    )
    _write_json(
        bd / "favor" / "favorroleinfo.json",
        [
            {
                "Id": 1001,
                "RoleId": 1001,
                "Birthday": "FavorRoleInfo_1001_Birthday",
                "Sex": "FavorRoleInfo_1001_Sex",
                "Country": "FavorRoleInfo_1001_Country",
                "Influence": "FavorRoleInfo_1001_Influence",
                "Info": "FavorRoleInfo_1001_Info",
                "TalentName": "FavorRoleInfo_1001_TalentName",
                "TalentDoc": "FavorRoleInfo_1001_TalentDoc",
                "TalentCertification": "FavorRoleInfo_1001_TalentCertification",
                "CVNameCn": "FavorRoleInfo_1001_CN",
                "CVNameJp": "FavorRoleInfo_1001_JP",
                "CVNameKo": "FavorRoleInfo_1001_KO",
                "CVNameEn": "FavorRoleInfo_1001_EN",
            }
        ],
    )
    _write_json(
        bd / "skill" / "skill.json",
        [
            {
                "Id": 5001,
                "SkillGroupId": 1001,
                "SkillType": 1,
                "SkillName": "Skill_5001_SkillName",
                "SkillResume": "Skill_5001_SkillResume",
                "SkillDescribe": "",
            }
        ],
    )
    _write_json(
        bd / "favor" / "favorstory.json",
        [{"Id": 901, "RoleId": 1001, "Sort": 1, "Title": "FavorStory_901_Title", "Content": "FavorStory_901_Content"}],
    )
    _write_json(
        bd / "favor" / "favorgoods.json",
        [{"Id": 902, "RoleId": 1001, "Sort": 1, "Title": "FavorGoods_902_Title", "Content": "FavorGoods_902_Content"}],
    )
    _write_json(
        bd / "role" / "roleskin.json",
        [
            {
                "Id": 701,
                "RoleId": 1001,
                "QualityId": 5,
                "Name": "RoleInfo_1001_Name",
                "TitleName": "RoleSkin_701_TitleName",
                "SubDecName": "RoleSkin_701_SubDecName",
                "BgDescription": "RoleSkin_701_BgDescription",
            }
        ],
    )
    _write_json(
        bd / "loadingtips" / "loadingtipstext.json",
        [{"Id": 301, "LevelAreaId": 1, "Title": "LoadingTipsText_301_Title", "TipsText": "LoadingTipsText_301_TipsText"}],
    )
    _write_json(
        bd / "handbook" / "geographyhandbook.json",
        [{"Id": 1, "GeographyTabType": 1, "Type": 1, "Name": "GeographyHandBook_1_Name", "TypeDescrtption": "GeographyHandBook_1_Type", "Descrtption": "GeographyHandBook_1_Desc"}],
    )
    _write_json(
        bd / "handbook" / "phantomhandbook.json",
        [{"Id": 200, "Name": "PhantomHandBook_200_Name", "TypeDescrtption": "PhantomHandBook_200_Type", "Intensity": "PhantomHandBook_200_Intensity", "Place": "PhantomHandBook_200_Place", "Descrtption1": "PhantomHandBook_200_Desc1", "Descrtption2": ""}],
    )
    _write_json(
        bd / "handbook" / "monsterhandbook.json",
        [{"Id": 201, "MonsterId": 200, "Classification": 1, "Name": "MonsterInfo_201_Name", "Descrtption": "MonsterInfo_201_Desc"}],
    )
    _write_json(
        bd / "infodisplay" / "infodisplay.json",
        [{"Id": 401, "ItemId": 10, "Type": 1, "Title": "InfoDisplay_401_Title", "Text": "InfoDisplay_401_Text"}],
    )
    _write_json(
        bd / "handbook" / "nounhandbook.json",
        [{"Id": 401, "Type": 1}],
    )
    _write_json(
        bd / "handbook" / "chiphandbook.json",
        [{"Id": 401, "Type": 1, "VoiceDescrtption": "ChipHandBook_401_VoiceDescrtption"}],
    )
    _write_json(
        bd / "PersonalTitle" / "playertitle.json",
        [{"Id": 601, "TitleType": 1, "TitleQuality": 2, "TitleName": "EpithetName_601", "Description": "EpithetDesc_601", "HonorDescription": "EpithetSourcebriefDesc_601"}],
    )
    _write_json(
        bd / "PlotHandBook" / "plothandbookconfig.json",
        [{"QuestId": 801, "Data": json.dumps([{"TidTip": "Quest_801_Tip_1"}, {"TidTip": "Quest_801_Tip_2"}])}],
    )
    _write_json(
        bd / "influence" / "country.json",
        [{"Id": 1, "Influences": [2], "Title": "Country_1_Title", "Desc": ""}],
    )
    _write_json(
        bd / "handbook" / "animalhandbook.json",
        [{"Id": 1, "Name": "AnimalHandBook_1_Name", "TypeDescrtption": "", "Place": "", "Descrtption": ""}],
    )
    _write_json(
        bd / "handbook" / "itemhandbook.json",
        [{"Id": 9001, "Type": 1, "Title": "ItemHandBook_9001_Title"}],
    )
    _write_json(
        bd / "item" / "iteminfo.json",
        [{"Id": 9001, "Name": "ItemInfo_9001_Name", "BgDescription": "ItemInfo_9001_Bg"}],
    )
    _write_json(
        bd / "Term" / "termconfig.json",
        [{"Id": 850001, "Term": "星辉", "Color": "", "Placeholder": []}],
    )

    rows = [
        ("RoleInfo_1001_Name", "清风", "清風", "Qingfeng"),
        ("RoleInfo_5001_Name", "木偶", "木偶", "Puppet"),
        ("RoleInfo_1001_NickName", "风之翼", "風之翼", "Wind Wing"),
        ("FavorRoleInfo_1001_Birthday", "3月5日", "3月5日", "March 5th"),
        ("FavorRoleInfo_1001_Sex", "女", "女", "Female"),
        ("FavorRoleInfo_1001_Country", "北境", "北境", "Northland"),
        ("FavorRoleInfo_1001_Influence", "风卫队", "風衛隊", "Wind Guard"),
        (
            "FavorRoleInfo_1001_Info",
            "<te href=850001>星辉</te>旗下的风卫队巡查官清风。",
            "<te href=850001>星輝</te>旗下的風衛隊巡查官清風。",
            "Qingfeng is a Wind Guard Inspector under <te href=850001>Starlight</te>.",
        ),
        # Intentionally share exact surface "风刃" with Skill_5001_SkillName!
        ("FavorRoleInfo_1001_TalentName", "风刃", "風刃", "Gale Edge"),
        ("FavorRoleInfo_1001_TalentDoc", "与风卫队巡查官相关的记录。", "與風衛隊巡查官相關的記錄。", "Record of the Wind Guard Inspector."),
        ("FavorRoleInfo_1001_TalentCertification", "状态稳定。", "狀態穩定。", "Stable."),
        ("FavorRoleInfo_1001_CN", "声优甲", "聲優甲", "VA Alpha"),
        ("FavorRoleInfo_1001_JP", "声優乙", "聲優乙", "VA Beta"),
        ("FavorRoleInfo_1001_KO", "Kim", "Kim", "Kim"),
        ("FavorRoleInfo_1001_EN", "Alex", "Alex", "Alex"),
        ("Skill_5001_SkillName", "风刃", "風刃", "Wind Blade"),
        ("Skill_5001_SkillResume", "挥出风刃攻击敌人。", "揮出風刃攻擊敵人。", "Unleash Wind Blade."),
        ("FavorStory_901_Title", "旧信", "舊信", "Old Letter"),
        ("FavorStory_901_Content", "风卫队巡查官曾驻守北境。", "風衛隊巡查官曾駐守北境。", "The Wind Guard Inspector guarded Northland."),
        ("FavorGoods_902_Title", "风铃", "風鈴", "Wind Chime"),
        ("FavorGoods_902_Content", "清风随身携带。", "清風隨身攜帶。", "Carried by Qingfeng."),
        ("RoleSkin_701_TitleName", "云裳", "雲裳", "Cloud Garb"),
        ("RoleSkin_701_SubDecName", "清风-典藏", "清風-典藏", "Qingfeng - Outfit"),
        ("RoleSkin_701_BgDescription", "庆典服饰。", "慶典服飾。", "Festival attire."),
        ("LoadingTipsText_301_Title", "北境", "北境", "Northland"),
        ("LoadingTipsText_301_TipsText", "风卫队巡查官守护此处。", "風衛隊巡查官守護此處。", "The Wind Guard Inspector protects this land."),
        ("GeographyHandBook_1_Name", "风口", "風口", "Wind Pass"),
        ("GeographyHandBook_1_Type", "北境", "北境", "Northland"),
        ("GeographyHandBook_1_Desc", "常年大风。", "常年大風。", "Windy year-round."),
        ("PhantomHandBook_200_Name", "风灵", "風靈", "Wind Sprite"),
        ("PhantomHandBook_200_Type", "残象", "殘象", "Tacet Discord"),
        ("PhantomHandBook_200_Intensity", "轻波级", "輕波級", "Common Class"),
        ("PhantomHandBook_200_Place", "北境", "北境", "Northland"),
        ("PhantomHandBook_200_Desc1", "漂浮残象。", "漂浮殘象。", "Floating echo."),
        ("MonsterInfo_201_Name", "风灵", "風靈", "Wind Sprite"),
        ("MonsterInfo_201_Desc", "常见怪物。", "常見怪物。", "Common enemy."),
        ("InfoDisplay_401_Title", "巡查守则", "巡查守則", "Inspector Manual"),
        ("InfoDisplay_401_Text", "风卫队巡查官必须佩戴徽章。", "風衛隊巡查官必須佩戴徽章。", "Every Wind Guard Inspector wears a badge."),
        ("ChipHandBook_401_VoiceDescrtption", "语音备注。", "語音備註。", "Voice note."),
        ("EpithetName_601", "风之行者", "風之行者", "Wind Walker"),
        ("EpithetDesc_601", "授予风卫队成员。", "授予風衛隊成員。", "Granted to Wind Guard members."),
        ("EpithetSourcebriefDesc_601", "完成考验。", "完成考驗。", "Complete the trial."),
        ("Quest_801_Tip_1", "前往北境", "前往北境", "Go to Northland"),
        ("Quest_801_Tip_2", "与清风交谈", "與清風交談", "Talk to Qingfeng"),
        ("Country_1_Title", "北境", "北境", "Northland"),
        ("Country_2_Title", "南境", "南境", "Southland"),
        ("Term850001_Title", "星辉", "星輝", "Starlight"),
        ("Term850001_Desc", "古老组织。", "古老組織。", "Ancient order."),
        # Extra corpus rows for surface_prior, senses, and phrase Dice/PMI
        ("LevelPlay_10_Name", "风刃", "風刃", "Wind Slash"),
        ("Main_100_1", "清风正在等待。", "清風正在等待。", "Qingfeng is waiting."),
        ("Main_100_2", "清风出发前往北境。", "清風出發前往北境。", "Qingfeng sets off for Northland."),
        ("Main_100_3", "大家都在呼唤清风的名字。", "大家都在呼喚清風的名字。", "Everyone calls out Qingfeng's name."),
        ("Side_200_1", "有人在找声优甲合影。", "有人在找聲優甲合影。", "Someone asked for a photo with a guest."),
        ("Side_200_2", "请记住风卫队巡查官的职责。", "請記住風衛隊巡查官的職責。", "Remember the duty of a Wind Guard Inspector."),
        ("Side_200_3", "北境的星辉闪耀。", "北境的星輝閃耀。", "Starlight shines over Northland."),
        ("Side_200_4", "星辉照耀着风口。", "星輝照耀著風口。", "Starlight illuminates Wind Pass."),
        ("Side_200_5", "风刃再次被提到。", "風刃再次被提到。", "The wind edge was mentioned again."),
    ]

    for idx, lang in enumerate(("zh-Hans", "zh-Hant", "en")):
        ordered = list(reversed(rows)) if lang == "zh-Hant" else rows
        payload = [{"Id": r[0], "Content": r[idx + 1], "RedirectDbIndex": 0} for r in ordered]
        _write_json(root / "Textmaps" / lang / "multi_text" / "MultiText.json", payload)

    return root


def test_archive_extraction_and_mining_roundtrip(tmp_path: Path) -> None:
    root = _build_fixture_root(tmp_path)

    # 1. Verify out-of-order streaming alignment still pairs keys 1:1
    aligned = list(iter_aligned_multitext(root))
    assert len(aligned) >= 40
    aligned_map = dict(aligned)
    assert aligned_map["RoleInfo_1001_Name"]["zh-Hant"] == "清風"

    # 2. Extract structured archive cards
    archive = extract_knowledge_archive(root)
    assert archive.missing_tables == []
    assert archive.source_meta.get("Game Version") == "9.9.9"

    by_id = {c.card_id: c for c in archive.cards}
    role = by_id["role:1001"]
    assert role.names == {"zh-Hans": "清风", "zh-Hant": "清風", "en": "Qingfeng"}
    rel_types = {r["type"] for r in role.relations}
    assert {
        "has_resonance_ability",
        "has_combat_skill",
        "has_lore_item",
        "has_outfit",
        "belongs_to_faction",
        "belongs_to_country",
        "voiced_by",
        "pronoun_from_sex",
        "references_term",
    } <= rel_types
    assert any(r["type"] == "pronoun_from_sex" and r["target"] == "pronoun:she/her" for r in role.relations)

    # Same-name multi-field_role coexistence: TalentName vs SkillName both exist
    talent = by_id["talent:1001"]
    skill = by_id["skill:5001"]
    assert talent.names["zh-Hans"] == "风刃" and talent.field_role == "resonance_ability"
    assert skill.names["zh-Hans"] == "风刃" and skill.field_role == "combat_skill"
    # Non-playable stub roles (RoleType != 1) must not inherit playable skill_of links
    assert not any(r["type"] == "skill_of" and r["target"] == "role:5001" for r in skill.relations)
    assert not any(r["type"] == "has_combat_skill" for r in by_id["role:5001"].relations)

    # Native 1:1 zh-Hant divergence stats and aliases
    assert archive.zh_hant_stats.core_entities_total > 0
    assert archive.zh_hant_stats.core_entities_diff > 0
    assert any(a["zh-Hant"] == "清風" and a["zh-Hans"] == "清风" for a in archive.zh_hant_aliases)

    # InfoDisplay enriched by nounhandbook & chiphandbook
    info_card = by_id["infodisplay:401"]
    assert info_card.field_role == "handbook_noun"
    assert any(s["field_role"] == "chip_voice_desc" for s in info_card.semantics)

    # Monster -> Echo FK link
    assert any(r["type"] == "has_echo" and r["target"] == "echo:200" for r in by_id["monster:201"].relations)

    # Entity Card JSONL roundtrip & compact card rendering budget
    cards_jsonl = tmp_path / "entity_cards.jsonl"
    assert write_entity_cards_jsonl(archive.cards, cards_jsonl) == len(archive.cards)
    loaded = read_entity_cards_jsonl(cards_jsonl)
    assert len(loaded) == len(archive.cards)
    assert isinstance(loaded[0], EntityCard)
    assert loaded[0].to_dict()["schema_version"] == ENTITY_CARD_SCHEMA_VERSION
    compact = render_compact_card(role, max_lines=12, max_chars=600)
    assert len(compact.splitlines()) <= 12
    assert len(compact) <= 600

    # 3. Single-pass streaming mining
    mining = mine_aligned_corpus(
        root,
        archive.cards,
        archive.cv_names,
        min_phrase_cooccur=2,
        min_phrase_dice=0.3,
        min_phrase_pmi=1.0,
    )
    assert mining.aligned_rows >= 40

    # CV names must be written with field_family='cv_name' and prior=0.0
    cv_rows = [r for r in mining.surface_prior_rows if r["field_family"] == "cv_name"]
    assert cv_rows
    assert all(r["prior"] == 0.0 for r in cv_rows)
    assert any(r["surface_zh"] == "声优甲" and r["prior"] == 0.0 for r in cv_rows)
    # A CV that also has a Chinese spelling still shields its Latin surface:
    # an en-source document contains "VA Alpha", not "声优甲".
    assert any(r["surface_zh"] == "VA Alpha" and r["prior"] == 0.0 for r in cv_rows)

    # Resonator contextual prior should be positive and high for both zh-Hans and zh-Hant-only surfaces
    qingfeng_prior = [
        r for r in mining.surface_prior_rows if r["surface_zh"] == "清风" and r["field_family"] == "resonator"
    ]
    assert qingfeng_prior and qingfeng_prior[0]["prior"] == 1.0
    qingfeng_hant_prior = [
        r for r in mining.surface_prior_rows if r["surface_zh"] == "清風" and r["field_family"] == "resonator"
    ]
    assert qingfeng_hant_prior and qingfeng_hant_prior[0]["total_count"] > 0
    assert qingfeng_hant_prior[0]["prior"] == 1.0

    # Single-role Country_2_Title ("南境") and Term850001_Title ("星辉") must not be flagged multi-role
    assert not any(r["surface_zh"] == "南境" and r["is_multi_role"] for r in mining.sense_rows)
    assert not any(r["surface_zh"] == "星辉" and r["is_multi_role"] for r in mining.sense_rows)

    # Multi-translation surface "风刃" retains competing senses and key families
    wind_senses = [r for r in mining.sense_rows if r["surface_zh"] == "风刃"]
    assert len({r["en_norm"] for r in wind_senses}) >= 3
    assert {"resonance_ability", "combat_skill", "gameplay_objective"} <= {
        r["field_role"] for r in wind_senses
    }

    # Compound phrase verified by Dice/PMI with official casing preserved;
    # subsumed fragments should be pruned
    assert any(
        r["phrase_zh"] == "风卫队巡查官" and r["phrase_en"] == "Wind Guard Inspector"
        for r in mining.phrase_rows
    )
    assert not any(
        r["phrase_zh"] == "卫队巡查官" and r["phrase_en"] == "Wind Guard Inspector"
        for r in mining.phrase_rows
    )


def test_classify_key_family_generic_rules() -> None:
    assert classify_key_family("FavorRoleInfo_1402_TalentName") == ("FavorRoleInfo_TalentName", "resonance_ability")
    assert classify_key_family("FavorRoleInfo_1402_CN") == ("FavorRoleInfo_CV", "cv_name")
    assert classify_key_family("LevelPlay_999_Name") == ("LevelPlay", "gameplay_objective")
    assert classify_key_family("Skill_1000101_SkillName") == ("Skill", "combat_skill")
    assert classify_key_family("Buff_42_Desc") == ("Buff", "combat_buff")
    assert classify_key_family("POI_TYDBJ_13_17") == ("Dialogue", "dialogue")
    assert classify_key_family("Guide_BWHC_12_6") == ("Dialogue", "dialogue")
    assert classify_key_family("GuideData_0_TitleText") == ("Tutorial", "tutorial")
    assert classify_key_family("Area_10_Title") == ("Area", "location")
    assert classify_key_family("Country_1_Title") == ("Country", "country")


def test_iter_multitext_redirects_and_chunked_object_mode(tmp_path: Path) -> None:
    # 1. Each known RedirectDbIndex resolves from its own sibling table; mask/unresolved skipped
    r2_dir = tmp_path / "Textmaps" / "zh-Hans" / "multi_text_2ndhalf"
    _write_json(r2_dir / "MultiText.json", [{"Id": "k_redir2", "Content": "后半表对白"}])
    mt_dir = tmp_path / "Textmaps" / "zh-Hans" / "multi_text"
    r1_dir = tmp_path / "Textmaps" / "zh-Hans" / "multi_text_1sthalf"
    _write_json(
        mt_dir / "MultiText.json",
        [
            {"Id": "k_ok", "Content": "正常文本", "RedirectDbIndex": 0},
            {"Id": "k_redir", "Content": "*****", "RedirectDbIndex": 1},
            {"Id": "k_missing", "Content": "*****", "RedirectDbIndex": 1},
            {"Id": "k_redir2", "Content": "*****", "RedirectDbIndex": 2},
            {"Id": "k_unknown", "Content": "*****", "RedirectDbIndex": 9},
            {"Id": "k_mask", "Content": " *** ", "RedirectDbIndex": 0},
        ],
    )
    _write_json(
        r1_dir / "MultiText.json",
        [
            {"Id": "k_redir", "Content": "还原后的对白", "RedirectDbIndex": 0},
        ],
    )
    assert list(iter_multitext(mt_dir / "MultiText.json")) == [
        ("k_ok", "正常文本"),
        ("k_redir", "还原后的对白"),
        ("k_redir2", "后半表对白"),
    ]

    # 2. Object-mode value spanning the 256 KiB chunk boundary must preserve its key
    pad = "a" * 260_000
    long_val = "b" * 10_000
    obj_path = tmp_path / "obj_multitext.json"
    _write_json(
        obj_path,
        {
            "first": pad,
            "crossing_key": long_val,
            "mask": "****",
            "last": "ok",
        },
    )
    parsed = dict(iter_multitext(obj_path))
    assert parsed == {"first": pad, "crossing_key": long_val, "last": "ok"}


def test_plothandbook_preserves_step_alignment_when_translation_missing(tmp_path: Path) -> None:
    root = tmp_path / "wd_plot"
    bd = root / "BinData"
    _write_json(
        bd / "PlotHandBook" / "plothandbookconfig.json",
        [
            {
                "QuestId": 900,
                "Data": json.dumps(
                    [
                        {"TidTip": "Quest_900_Tip_1"},
                        {"TidTip": "Quest_900_Tip_2"},
                        {"TidTip": "Quest_900_Tip_3"},
                    ]
                ),
            }
        ],
    )
    rows = [
        ("Quest_900_Tip_1", "第一步", "第一步", "Step One"),
        ("Quest_900_Tip_2", "第二步", "第二步", ""),
        ("Quest_900_Tip_3", "第三步", "第三步", "Step Three"),
    ]
    for idx, lang in enumerate(("zh-Hans", "zh-Hant", "en")):
        payload = [{"Id": r[0], "Content": r[idx + 1], "RedirectDbIndex": 0} for r in rows]
        _write_json(root / "Textmaps" / lang / "multi_text" / "MultiText.json", payload)

    archive = extract_knowledge_archive(root)
    plot_card = next(c for c in archive.cards if c.card_id == "plot_quest:900")
    assert plot_card.names == {"zh-Hans": "第一步", "zh-Hant": "第一步", "en": "Step One"}
    sem = next(s for s in plot_card.semantics if s["field_role"] == "plot_steps")
    assert sem["zh-Hans"].split(" | ") == ["第一步", "第二步", "第三步"]
    assert sem["en"].split(" | ") == ["Step One", "", "Step Three"]


def test_phrase_mining_boundaries_and_official_casing(tmp_path: Path) -> None:
    """Short terms survive long windows, 能/那/里/会 endings stay intact, and official casing is kept."""
    root = tmp_path / "wd_phrases"
    # Build synthetic aligned MultiText + EntityCard semantics with diverse contexts so:
    # 1) short exact terms (暴击伤害=Crit. DMG, 偏谐值=Off-Tune) appear inside long sentences
    #    with >20 longer overlapping CJK windows,
    # 2) names ending in 能/那/里/会 (共鸣技能, 拉古那, 莫塔里, 残星会) have free boundaries,
    # 3) ordinary lowercase English phrases (certain resonators, students) are filtered even
    #    when also appearing at sentence start.
    rows = [
        (
            "LoadingTipsText_1_TipsText",
            "在复杂多变的实战环境里持续触发高额暴击伤害是核心输出手段。",
            "Sustaining high Crit. DMG during varied combat encounters is the core strategy.",
        ),
        (
            "LoadingTipsText_2_TipsText",
            "装备声骸后角色面板上的暴击伤害数值会显著提高。",
            "Equipping echoes raises the Crit. DMG stat shown on the character screen.",
        ),
        (
            "LoadingTipsText_3_TipsText",
            "精准闪避并反击可以立刻获得额外暴击伤害收益。",
            "Dodging and countering grants bonus Crit. DMG right away.",
        ),
        (
            "LoadingTipsText_4_TipsText",
            "长按按键即可施放强力的共鸣技能并打断敌方动作。",
            "Hold the button to cast a powerful Resonance Skill and interrupt foes.",
        ),
        (
            "LoadingTipsText_5_TipsText",
            "冷却结束后再次使用共鸣技能可以衔接连招。",
            "Using Resonance Skill again after cooldown links the combo.",
        ),
        (
            "LoadingTipsText_6_TipsText",
            "强化后的共鸣技能拥有更广的范围和更高倍率。",
            "The enhanced Resonance Skill covers a wider radius with higher scaling.",
        ),
        (
            "LoadingTipsText_7_TipsText",
            "乘船穿越迷雾海峡即可抵达繁华的拉古那港口。",
            "Sail across the misty strait to reach the bustling port of Ragunna.",
        ),
        (
            "LoadingTipsText_8_TipsText",
            "来自拉古那的商队经常在此交换珍稀物资。",
            "Caravans from Ragunna often trade rare goods here.",
        ),
        (
            "LoadingTipsText_9_TipsText",
            "每年庆典都会在拉古那广场点亮无数灯火。",
            "Every festival lights countless lanterns in the Ragunna square.",
        ),
        (
            "LoadingTipsText_10_TipsText",
            "声名显赫的莫塔里家族掌控着城邦贸易命脉。",
            "The renowned Montelli family controls the city trade routes.",
        ),
        (
            "LoadingTipsText_11_TipsText",
            "只有受邀宾客才能踏入莫塔里庄园深处。",
            "Only invited guests may enter the inner Montelli estate.",
        ),
        (
            "LoadingTipsText_12_TipsText",
            "卫兵佩戴着象征莫塔里徽记的银质胸针。",
            "Guards wear silver brooches bearing the Montelli crest.",
        ),
        (
            "LoadingTipsText_13_TipsText",
            "隐秘行动的残星会成员正在暗中收集频率。",
            "Secretive Fractsidus agents are quietly gathering frequencies.",
        ),
        (
            "LoadingTipsText_14_TipsText",
            "巡逻队截获了属于残星会的加密密信。",
            "Patrols intercepted an encrypted letter from Fractsidus.",
        ),
        (
            "LoadingTipsText_15_TipsText",
            "各地档案都记载过残星会制造的异变事件。",
            "Regional archives record anomalies caused by Fractsidus.",
        ),
        (
            "LoadingTipsText_16_TipsText",
            "连续命中目标能够快速积累偏谐值并瓦解护盾。",
            "Repeated hits quickly build Off-Tune and shatter shields.",
        ),
        (
            "LoadingTipsText_17_TipsText",
            "当敌人的偏谐值蓄满时将陷入短暂失衡。",
            "When an enemy fills Off-Tune completely they stagger briefly.",
        ),
        (
            "LoadingTipsText_18_TipsText",
            "特定武器特效可以大幅提升偏谐值增长效率。",
            "Specific weapon passives greatly speed up Off-Tune buildup.",
        ),
        # Lowercase prose phrase (even with sentence-start capital) must be excluded.
        (
            "LoadingTipsText_19_TipsText",
            "部分角色在雨天探索时会触发额外语音。",
            "Certain resonators trigger extra voice lines when exploring in rain.",
        ),
        (
            "LoadingTipsText_20_TipsText",
            "这项机制仅对部分角色生效且不叠加。",
            "This mechanic applies to certain resonators without stacking.",
        ),
        (
            "LoadingTipsText_21_TipsText",
            "队内存在部分角色时切换入场更流畅。",
            "Swapping flows smoothly when certain resonators join the party.",
        ),
        (
            "LoadingTipsText_22_TipsText",
            "调整配队能让部分角色发挥更大作用。",
            "Adjusting teams helps certain resonators perform much better.",
        ),
        # Numeric rank templates must collapse instead of inflating co-occurrence.
        (
            "LoadingTipsText_23_TipsText",
            "测试模板词条效果额外提高10%持续5秒。",
            "Synthetic template clause increases effect by 10% for 5s.",
        ),
        (
            "LoadingTipsText_24_TipsText",
            "测试模板词条效果额外提高20%持续5秒。",
            "Synthetic template clause increases effect by 20% for 5s.",
        ),
        (
            "LoadingTipsText_25_TipsText",
            "测试模板词条效果额外提高30%持续5秒。",
            "Synthetic template clause increases effect by 30% for 5s.",
        ),
    ]
    for lang, col in (("zh-Hans", 1), ("zh-Hant", 1), ("en", 2)):
        payload = [{"Id": r[0], "Content": r[col], "RedirectDbIndex": 0} for r in rows]
        _write_json(root / "Textmaps" / lang / "multi_text" / "MultiText.json", payload)

    cards = [
        EntityCard(
            card_id="tip:1",
            entity_type="lore_tip",
            field_role="loading_tip",
            source_table="loadingtipstext.json",
            source_id="1",
            names={"zh-Hans": "提示", "en": "Tip"},
            semantics=[
                {"field_role": "loading_tip_text", "zh-Hans": zh, "en": en}
                for _key, zh, en in rows
            ],
        )
    ]
    mining = mine_aligned_corpus(
        root,
        cards,
        min_phrase_cooccur=3,
        min_phrase_dice=0.35,
        min_phrase_pmi=1.0,
    )
    pairs = {(r["phrase_zh"], r["phrase_en"]) for r in mining.phrase_rows}

    assert ("暴击伤害", "Crit. DMG") in pairs
    assert ("共鸣技能", "Resonance Skill") in pairs
    assert ("拉古那", "Ragunna") in pairs
    assert ("莫塔里", "Montelli") in pairs
    assert ("残星会", "Fractsidus") in pairs
    assert ("偏谐值", "Off-Tune") in pairs
    # Truncated endings must not appear
    assert not any(zh in {"共鸣技", "拉古", "莫塔", "残星"} for zh, _en in pairs)
    # Predominantly lowercase prose phrase and deduplicated numeric templates must be absent
    assert not any(en.casefold() == "certain resonators" for _zh, en in pairs)
    assert not any("测试模板" in zh for zh, _en in pairs)
