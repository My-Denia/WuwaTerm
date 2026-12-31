"""Synthetic tests for offline archive extraction and streaming corpus mining."""

from __future__ import annotations

from contextlib import closing
from dataclasses import replace
import json
from pathlib import Path
import sqlite3

import pytest

from tests.conftest import make_terms_db, provenance
from wuwaterm.application import inspect_knowledge
from wuwaterm.constants import KNOWLEDGE_ARCHIVE_TABLE_PATHS
from wuwaterm.knowledge_archive import (
    extract_knowledge_archive,
    iter_aligned_multitext,
    iter_multitext,
    render_compact_card,
)
from wuwaterm.knowledge_builder import EntitySpec, create_knowledge_database
from wuwaterm.knowledge_mining import (
    classify_key_family,
    mine_aligned_corpus,
)
from wuwaterm.knowledge_runtime import KnowledgeRuntime
from wuwaterm.lookup import TermService


def _write_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def _build_fixture_root(tmp_path: Path) -> Path:
    root = tmp_path / "wd"
    bd = root / "BinData"

    root.mkdir(parents=True, exist_ok=True)
    (root / "README.md").write_text("# Fixture\n> Game Version: 9.9.9\n", encoding="utf-8")

    # BinData tables
    for rel_path in KNOWLEDGE_ARCHIVE_TABLE_PATHS.values():
        _write_json(root / rel_path, [])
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
                "NickName": "RoleInfo_1001_NickName",
                "SkillId": 1001,
                "RoleType": 2,
                "QualityId": 4,
                "ElementId": 4,
                "WeaponType": 2,
                "ParentId": 1001,
            },
            {"Id": 7101, "RoleType": 7, "SkillId": 7101, "Name": "Rig_Name"},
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
            },
            {"Id": 5002, "SkillGroupId": 7101, "SkillName": "Skill_5001_SkillName",
             "SkillResume": "FavorRoleInfo_1001_Info"},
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
        bd / "monster_Info" / "monsterinfo.json",
        [{"Id": 201, "Name": "MonsterInfo_201_Name", "DiscoveredDes": "MonsterInfo_201_Desc"}],
    )
    _write_json(
        bd / "handbook" / "monsterhandbook.json",
        [{
            "Id": 201, "MonsterId": 200, "Classification": 1,
            "Name": "GeographyHandBook_1_Name", "Descrtption": "GeographyHandBook_1_Desc",
        }],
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
        ("Rig_Name", "机甲", "機甲", "Mech"),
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
        ("FavorRoleInfo_1001_TalentDoc", "与「风卫队巡查官」相关的记录。", "與「風衛隊巡查官」相關的記錄。", "Record of the \"Wind Guard Inspector\"."),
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
        # Extra corpus rows for surface_prior, senses, and phrase support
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
    assert len(archive.table_counts) == len(KNOWLEDGE_ARCHIVE_TABLE_PATHS)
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
    # Same skill name, different owners. The puppet only borrows the playable group.
    assert [r["target"] for r in skill.relations if r["type"] == "skill_of"] == ["role:1001"]
    mech = by_id["skill:5002"]
    assert mech.names == skill.names
    assert mech.relations[0] == {"type": "skill_of", "target": "role:7101", "label_zh": "机甲", "label_en": "Mech"}
    assert mech.relations[1]["type"] == "references_term"
    assert not by_id["role:7101"].aliases
    puppet = by_id["role:5001"]
    assert puppet.names["en"] == "Puppet"
    assert not puppet.aliases and "nickname" not in puppet.textmap_keys
    assert "skill_group_id" not in puppet.metadata and "weapon_type" not in puppet.metadata
    assert [(r["type"], r["target"]) for r in puppet.relations] == [("variant_of", "role:1001")]
    assert any(a["text"] == "Wind Wing" for a in role.aliases)

    # Native 1:1 zh-Hant divergence stats and aliases
    assert archive.zh_hant_stats.core_entities_total > 0
    assert archive.zh_hant_stats.core_entities_diff > 0
    assert any(a["zh-Hant"] == "清風" and a["zh-Hans"] == "清风" for a in archive.zh_hant_aliases)

    # InfoDisplay enriched by nounhandbook & chiphandbook
    info_card = by_id["infodisplay:401"]
    assert info_card.field_role == "handbook_noun"
    assert any(s["field_role"] == "chip_voice_desc" for s in info_card.semantics)

    # A reused handbook title or description cannot replace the monster's own text.
    monster = by_id["monster:201"]
    assert monster.names["en"] == "Wind Sprite"
    assert monster.textmap_keys["desc"] == "MonsterInfo_201_Desc"
    assert any(r["type"] == "has_echo" and r["target"] == "echo:200" for r in monster.relations)

    compact = render_compact_card(role)
    assert "清風" in compact and "Wind Wing" in compact
    assert "巡查官" in compact and "Wind Guard Inspector" in compact
    assert "[resonator]" not in compact and "Rel[" not in compact
    long_skill = replace(skill, semantics=[{"zh-Hans": "声" * 300, "en": "Echo " * 60}])
    excerpt = render_compact_card(long_skill)
    assert len(excerpt) <= 240 and "声…" in excerpt and "Echo" in excerpt and excerpt.endswith("…")

    # 3. Single-pass streaming mining
    mining = mine_aligned_corpus(root, archive.cards, archive.cv_names)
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

    # Phrases are the names a row quotes on both sides or holds alone
    assert {(r["phrase_zh"], r["phrase_en"]) for r in mining.phrase_rows} == {
        ("风卫队巡查官", "Wind Guard Inspector"),
        ("风卫队", "Wind Guard"),
        ("北境", "Northland"),
        ("清风", "Qingfeng"),
    }

    # 4. Missing required archive table fails closed instead of silently dropping cards
    from wuwaterm.knowledge_builder import KnowledgeBuildError, extract_archive_and_mining

    missing_rel = "BinData/favor/favorroleinfo.json"
    (root / missing_rel).unlink()
    with pytest.raises(FileNotFoundError, match=missing_rel):
        extract_knowledge_archive(root)
    with pytest.raises(KnowledgeBuildError, match=missing_rel):
        extract_archive_and_mining(root)


def test_phrases_are_the_names_official_text_delimits(tmp_path: Path) -> None:
    rows = [
        ("集谐·偏移", "Tune Strain - Shifting"),
        ("恒谐·偏移", "Tune Concord - Shifting"),
        ("恒谐·干涉", "Tune Concord - Interfered"),
        ("确认提交", "Submit"),
        ("谢谢", "Thank you"),
        ("找到「命运」。", 'Find "Fate".'),
        ("引发<te href=800018>风息裂象</te>。", "Triggers <te href=800018>Breeze Breaker</te>."),
        # Two marked names, in a different order in each language
        (
            "<color=Highlight>朝圣船</color>与<color=Highlight>神启者</color>",
            "The <color=Highlight>Enlightened One</color> and the <color=Highlight>Pilgrim's Sail</color>",
        ),
    ]
    for i in range(6):
        rows += [
            (f"施加恒谐·偏移{i}层。", f"Inflict {i} stacks of Tune Concord - Shifting."),
            (f"目标处于恒谐·干涉状态{i}秒。", f"The target is in Tune Concord - Interfered for {i}s."),
            (f"施加集谐·偏移{i}层。", f"Inflict {i} stacks of Tune Strain - Shifting."),
            (f"第{i}艘朝圣船已经启航。", f"Now the Pilgrim's Sail {i} has departed."),
            (f"第{i}位神启者还在这里。", f"Now the Enlightened One {i} is still here."),
            (f"再次引发风息裂象{i}。", f"This triggers Breeze Breaker {i} again."),
            (f"点击确认提交第{i}份。", f"Submit item {i}."),
            (f"我想说谢谢{i}次。", f"I say, Thank you {i} times."),
            (f"这就是我的命运{i}。", f"This is my fate {i}."),
        ]
    for lang, idx in (("zh-Hans", 0), ("zh-Hant", 0), ("en", 1)):
        _write_json(
            tmp_path / "Textmaps" / lang / "multi_text" / "MultiText.json",
            [{"Id": f"Row_{n}", "Content": row[idx]} for n, row in enumerate(rows)],
        )

    phrases = {r["phrase_zh"]: r["phrase_en"] for r in mine_aligned_corpus(tmp_path, ()).phrase_rows}

    # Not there: the button 确认提交, the phrase 谢谢, 命运 (running text writes a
    # lowercase "fate"), and 偏移, the generic half of two names.
    assert phrases == {
        "朝圣船": "Pilgrim's Sail",
        "神启者": "Enlightened One",
        "风息裂象": "Breeze Breaker",
        "恒谐": "Tune Concord",
        "恒谐·偏移": "Tune Concord - Shifting",
        "恒谐偏移": "Tune Concord - Shifting",
        "恒谐·干涉": "Tune Concord - Interfered",
        "恒谐干涉": "Tune Concord - Interfered",
        "集谐·偏移": "Tune Strain - Shifting",
        "集谐偏移": "Tune Strain - Shifting",
    }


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
    for rel_path in KNOWLEDGE_ARCHIVE_TABLE_PATHS.values():
        _write_json(root / rel_path, [])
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


def test_role_evidence_and_official_plot_synopses(tmp_path: Path) -> None:
    root = _build_fixture_root(tmp_path)
    tables = {
        "roleinfo": [{"Id": 17, "Name": "role", "SkillId": 0, "SkillBranchIds": [43]}],
        "roleskillfighttrick": [{"RoleId": 17, "SkillDesc": [42]}],
        "skillinput": [{"Id": 42, "Description": "trick"}],
        "skillbranch": [{"Id": 43, "Name": "branch", "Desc": "mode"}],
        "favorword": [{"RoleId": 17, "Content": k} for k in ("line", "grunt", "hant", "pause", "effort")],
        "questtreenode": [{"Id": 11, "QuestArray": [801], "Name": "quest", "Summary": "summary"}],
        "questreviewnode": [
            {"Id": 11, "Title": "review", "Brief": "brief", "Desc": "desc", "SuccessorNodeId": 12},
            {"Id": 12, "Title": "next", "SuccessorNodeId": 0},
        ],
    }
    for name, rows in tables.items():
        _write_json(root / KNOWLEDGE_ARCHIVE_TABLE_PATHS[name], rows)
    texts = {
        "role": "清风", "trick": "长按攻击", "branch": "震谐", "mode": "切换共鸣模态",
        "line": "前往<te href=123>今州</te>。", "grunt": "<te href=456>（语气词）</te>",
        "hant": "<te href=457>（語氣詞）</te>",
        "pause": "<te href=789>……</te>", "effort": "<te href=999>(Effort sound)</te>",
        "quest": "序章", "summary": "完整故事" * 320, "review": "回顾", "brief": "概要",
        "desc": "故事正文", "next": "后续", "Quest_801_Tip_1": "任务步骤",
    }
    _write_json(root / "Textmaps/zh-Hans/multi_text/MultiText.json", [
        {"Id": key, "Content": value, "RedirectDbIndex": 0} for key, value in texts.items()
    ])
    archive = extract_knowledge_archive(root)
    cards = {card.card_id: card for card in archive.cards}
    assert len(cards) == len(archive.cards)
    role = cards["role:17"]
    assert {s["field_role"]: s["zh-Hans"] for s in role.semantics} == {
        "combat_trick": "长按攻击", "combat_branch": "震谐", "combat_branch_desc": "切换共鸣模态",
    }
    assert role.relations == [{"type": "mentions_term", "target": "term:123"}]
    quest = cards["plot_quest:801"]
    assert quest.names["zh-Hans"] == "序章"
    assert [s["zh-Hans"] for s in quest.semantics] == [texts["summary"], "任务步骤"]
    review = cards["quest_review:11"]
    assert [s["zh-Hans"] for s in review.semantics] == ["概要", "故事正文"]
    assert review.relations == [{"type": "successor", "target": "quest_review:12"}]
    assert not cards["quest_review:12"].relations


def test_plot_titles_are_inspectable_without_becoming_translation_terms(tmp_path: Path) -> None:
    root = _build_fixture_root(tmp_path)
    _write_json(root / KNOWLEDGE_ARCHIVE_TABLE_PATHS["questtreenode"], [
        {"Id": 7, "QuestArray": [1, 2], "Name": "tree", "Summary": "summary"},
    ])
    _write_json(root / KNOWLEDGE_ARCHIVE_TABLE_PATHS["questreviewnode"], [
        {"Id": 8, "Title": "review"},
    ])
    for lang, tree, review, summary in (
        ("zh-Hans", "花束", "宝石", "关于花束与宝石的故事"),
        ("zh-Hant", "花束", "寶石", "關於花束與寶石的故事"),
        ("en", "Bouquet", "Gem", "A story about Bouquet and Gem."),
    ):
        _write_json(root / "Textmaps" / lang / "multi_text/MultiText.json", [
            {"Id": key, "Content": value, "RedirectDbIndex": 0}
            for key, value in (("tree", tree), ("review", review), ("summary", summary))
        ])
    archive = extract_knowledge_archive(root)
    db, kb = tmp_path / "terms.db", tmp_path / "knowledge.db"
    create_knowledge_database(
        kb, terms_db_revision=make_terms_db(db), source_provenance=provenance(),
        entities=(EntitySpec("element:glacio", "element", "fixture", "2", "冷凝", "Glacio"),),
        aliases=(), contexts=(), relations=(), archive=archive,
        mining=mine_aligned_corpus(root, archive.cards),
    )
    with closing(sqlite3.connect(kb)) as conn:
        for table in ("kb_entities", "kb_short_ngrams", "kb_fts_trigram", "kb_surface_prior"):
            assert not conn.execute(
                f"SELECT 1 FROM {table} WHERE entity_id IN ('quest_tree:7', 'quest_review:8')"
            ).fetchone()
    with closing(TermService(db)) as service, closing(KnowledgeRuntime(kb)) as runtime:
        for title, expected in (("花束", "quest_tree:7"), ("寶石", "quest_review:8"), ("gem", "quest_review:8")):
            assert [d.card_id for d in inspect_knowledge(service, runtime, title).dossiers] == [expected]
