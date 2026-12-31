from __future__ import annotations

import ast
import json
import logging
import sqlite3
from collections.abc import Sequence
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from scripts.verify_knowledge_db import (
    VerificationError,
    main as verify_kb_main,
    verify_knowledge_database,
)
from wuwaterm.constants import DEFAULT_SOURCE_PROFILE_NAME, get_source_profile
from wuwaterm.data_source import SourceProvenance
from wuwaterm.db import connect, initialize, insert_records
from wuwaterm.domain_knowledge import (
    DEFAULT_MAX_CANDIDATES,
    DEFAULT_MAX_SCALARS,
    ENTITY_TYPE_POLICIES,
    DomainKnowledgeCandidate,
    evaluate_knowledge_admission,
    is_single_cjk_char,
)
from wuwaterm.knowledge_builder import (
    AliasSpec,
    EntitySpec,
    KnowledgeBuildError,
    RelationSpec,
    build_knowledge_database,
    clean_kb_text,
    create_knowledge_database,
    extract_knowledge_records,
    extract_te_anchors,
    is_dirty_text,
)
from wuwaterm.knowledge_db import (
    KB_BUILDER_VERSION,
    KB_SCHEMA_VERSION,
    KnowledgeBaseError,
    KnowledgeBaseReader,
    KnowledgeBaseRevisionMismatchError,
    SurfacePrior,
    compute_kb_feature_fingerprint,
    compute_terms_db_revision,
    decide_surface_shield,
    kb_builder_identity_mismatches,
)
from wuwaterm.lookup import TermService
from wuwaterm.models import TermRecord


def _provenance(commit: str | None = None) -> SourceProvenance:
    profile = get_source_profile(DEFAULT_SOURCE_PROFILE_NAME)
    assert profile.expected_game_version is not None
    assert profile.expected_resource_version is not None
    assert profile.expected_changelist is not None
    return SourceProvenance(
        profile=profile.name,
        repo_url=profile.repo_url,
        commit=profile.pinned_commit if commit is None else commit,
        game_version=profile.expected_game_version,
        resource_version=profile.expected_resource_version,
        changelist=profile.expected_changelist,
    )


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def _build_synthetic_terms_db(
    path: Path,
    *,
    source_commit: str | None = None,
    include_source_commit: bool = True,
) -> str:
    commit_value = _provenance().commit if source_commit is None else source_commit
    with closing(connect(path)) as conn:
        initialize(conn)
        if include_source_commit:
            conn.execute(
                "INSERT INTO metadata(key, value) VALUES (?, ?)",
                ("source_commit", commit_value),
            )
        conn.execute(
            "INSERT INTO terms(category, source_file, source_id, text_key, zh, en, "
            "zh_norm, en_norm, pinyin, pinyin_abbrev, priority) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "resonator",
                "BinData/role/roleinfo.json",
                "1603",
                "RoleInfo_1603_Name",
                "椿",
                "Camellya",
                "椿",
                "camellya",
                "chun",
                "c",
                10,
            ),
        )
        conn.commit()
    return compute_terms_db_revision(path)


def _build_synthetic_wutheringdata(root: Path) -> Path:
    bin_root = root / "BinData"

    _write_json(
        bin_root / "Term" / "termconfig.json",
        [
            {"Id": 0, "Term": "无效零号术语", "Placeholder": []},
            {"Id": 850086, "Term": "夜归", "Placeholder": []},
            {"Id": 850099, "Term": "共鸣回路1", "Placeholder": []},
            {"Id": 850100, "Term": "dnt/内部测试词条", "Placeholder": []},
        ],
    )
    _write_json(
        bin_root / "element_info" / "elementinfo.json",
        [
            {"Id": 0, "Name": "ElementInfo_0_Name", "Describe": ""},
            {"Id": 1, "Name": "ElementInfo_1_Name", "Describe": "ElementInfo_1_Describe"},
            {"Id": 6, "Name": "ElementInfo_6_Name", "Describe": "ElementInfo_6_Describe"},
        ],
    )
    _write_json(
        bin_root / "influence" / "influence.json",
        [
            {"Id": 0, "Title": "", "Introduction": ""},
            {"Id": 1, "Title": "", "Introduction": ""},
        ],
    )
    _write_json(
        bin_root / "influence" / "country.json",
        [
            {"Id": 0, "Influences": [], "Title": "Country_0_Title", "Desc": ""},
            {
                "Id": 1,
                "Influences": [0, 1],
                "Title": "Country_1_Title",
                "Desc": "Country_1_Desc",
            },
        ],
    )
    _write_json(
        bin_root / "area" / "area.json",
        [
            {"AreaId": 0, "CountryId": 0, "Title": "Area_0_Title", "Father": 0},
            {"AreaId": 35, "CountryId": 1, "Title": "Area_35_Title", "Father": 0},
            {"AreaId": 3, "CountryId": 1, "Title": "Area_3_Title", "Father": 35},
        ],
    )
    _write_json(
        bin_root / "role" / "roletag.json",
        [
            {"Id": 3, "TagName": "RoleTag3", "TagDesc": "RoleTag3_TagDesc"},
        ],
    )
    _write_json(
        bin_root / "weapon" / "weaponconf.json",
        [
            {
                "ItemId": 21020011,
                "WeaponName": "WeaponConf_21020011_WeaponName",
                "ResonId": 21020011,
                "Desc": "WeaponConf_21020011_Desc",
                "BgDescription": "WeaponConf_21020011_BgDescription",
            },
        ],
    )
    _write_json(
        bin_root / "weapon" / "weaponreson.json",
        [
            {"Id": 1, "ResonId": 21020011, "Level": 1, "Name": "WeaponReson_1_Name"},
            {"Id": 2, "ResonId": 21020011, "Level": 2, "Name": "WeaponReson_1_Name"},
        ],
    )
    _write_json(
        bin_root / "role" / "roleinfo.json",
        [
            {
                "Id": 0,
                "Name": "RoleInfo_0_Name",
                "NickName": "",
                "Introduction": "",
                "Tag": [],
                "ElementId": 0,
                "PartyId": 0,
                "InitWeaponItemId": 0,
            },
            {
                "Id": 1402,
                "Name": "RoleInfo_1402_Name",
                "NickName": "RoleInfo_1402_NickName",
                "Introduction": "FavorRoleInfo_1402_Info",
                "Tag": [3],
                "ElementId": 1,
                "PartyId": 1,
                "InitWeaponItemId": 21020011,
            },
            {
                "Id": 1603,
                "Name": "RoleInfo_1603_Name",
                "NickName": "RoleInfo_1603_NickName",
                "Introduction": "FavorRoleInfo_1603_Info",
                "Tag": [3],
                "ElementId": 6,
                "PartyId": 1,
                "InitWeaponItemId": 21020011,
            },
            {
                "Id": 1699,
                "Name": "RoleInfo_1699_Name",
                "NickName": "RoleInfo_1699_NickName",
                "Introduction": "",
                "Tag": [],
                "ElementId": 6,
                "PartyId": 0,
                "InitWeaponItemId": 0,
            },
            {
                "Id": 9999,
                "Name": "RoleInfo_9999_Dirty",
                "NickName": "",
                "Introduction": "",
                "Tag": [],
                "ElementId": 0,
                "PartyId": 0,
                "InitWeaponItemId": 0,
            },
        ],
    )
    _write_json(
        bin_root / "resonate_chain" / "resonantchain.json",
        [
            {
                "Id": 1,
                "GroupId": 1402,
                "NodeName": "ResonantChain_1_NodeName",
                "AttributesDescription": "ResonantChain_1_AttributesDescription",
            },
        ],
    )
    _write_json(
        bin_root / "skill" / "skill.json",
        [
            {
                "Id": 1000101,
                "SkillGroupId": 1402,
                "SkillName": "Skill_1000101_SkillName",
                "SkillLevelGroupId": 1000101,
                "SkillDescribe": "Skill_1000101_SkillDescribe",
                "SkillResume": "Skill_1000101_SkillResume",
            },
        ],
    )
    _write_json(
        bin_root / "skill" / "skilldescription.json",
        [
            {
                "Id": 900003,
                "SkillLevelGroupId": 1000101,
                "AttributeName": "SkillDescription_900003_AttributeName",
                "Description": "SkillDescription_900003_Description",
            },
        ],
    )
    _write_json(
        bin_root / "phantom" / "phantomfetter.json",
        [
            {
                "Id": 1,
                "Name": "PhantomFetter_1_Name",
                "EffectDescription": "PhantomFetter_1_EffectDescription",
                "SimplyEffectDesc": "PhantomFetter_1_SimplyEffectDesc",
            },
        ],
    )
    _write_json(
        bin_root / "phantom" / "phantomskill.json",
        [
            {
                "Id": 1,
                "PhantomSkillId": 200001,
                "DescriptionEx": "PhantomSkill_200001_DescriptionEx",
                "SimplyDescription": "PhantomSkill_200001_SimplyDescription",
            },
        ],
    )
    _write_json(
        bin_root / "monster_Info" / "monsterinfo.json",
        [
            {
                "Id": 310000010,
                "Name": "MonsterInfo_310000010_Name",
                "ElementIdArray": [1],
                "DiscoveredDes": "MonsterInfo_310000010_DiscoveredDes",
                "UndiscoveredDes": "MonsterInfo_310000010_UndiscoveredDes",
                "PerchId": [3],
            },
        ],
    )

    zh_entries = {
        "Term850086_Title": "夜归",
        "Term850086_Desc": "<color=Highlight>夜归军</color>守卫今州边疆。",
        "Term850099_Title": "共鸣回路",
        "Term850099_Desc": "释放<color=Highlight>共鸣回路</color>触发特殊机制。",
        "Term850100_Title": "dnt/不要入库",
        "ElementInfo_0_Name": "零号元素",
        "ElementInfo_1_Name": "冷凝",
        "ElementInfo_1_Describe": "存在异常，如有疑问请联系官方客服",
        "ElementInfo_6_Name": "湮灭",
        "ElementInfo_6_Describe": "能够湮灭物质频率的属性。",
        "Influence_1_Title": "先行公约",
        "Influence_1_Introduction": "先行公约是科学与探索组织。",
        "Country_0_Title": "零号国家",
        "Country_1_Title": "瑝珑",
        "Country_1_Desc": "历史悠久的东方国度。",
        "Area_0_Title": "零号区域",
        "Area_35_Title": "瑝珑中枢",
        "Area_3_Title": "今州城",
        "RoleTag3": "协奏效率",
        "RoleTag3_TagDesc": "快速积累协奏能量。",
        "WeaponConf_21020011_WeaponName": "千古洑流",
        "WeaponConf_21020011_Desc": "提升共鸣效率。",
        "WeaponConf_21020011_BgDescription": "古老的迅刀。",
        "WeaponReson_1_Name": "流光洄溯",
        "RoleInfo_0_Name": "零号角色",
        "RoleInfo_1402_Name": "秧秧",
        "RoleInfo_1402_NickName": "风声羽息",
        "FavorRoleInfo_1402_Info": "<te href=850086>夜归军团</te>下设临时调查员，秧秧。",
        "RoleInfo_1603_Name": "椿",
        "RoleInfo_1603_NickName": "存在异常，如有疑问请联系官方客服",
        "FavorRoleInfo_1603_Info": "红椿绽放于<te href=850099>共鸣核心</te>之中。",
        "RoleInfo_1699_Name": "心",
        "RoleInfo_1699_NickName": "敬请期待",
        "RoleInfo_9999_Dirty": "测试文本_待删除",
        "ResonantChain_1_NodeName": "青蓝澄澈的初风",
        "ResonantChain_1_AttributesDescription": "施放技能后提升<color=Highlight>冷凝</color>抗性。",
        "Skill_1000101_SkillName": "微风轻羽",
        "Skill_1000101_SkillDescribe": "造成连续斩击伤害。",
        "Skill_1000101_SkillResume": "基础攻击。",
        "SkillDescription_900003_AttributeName": "第一段伤害",
        "SkillDescription_900003_Description": "触发<te href=850099>回路联动</te>。",
        "PhantomFetter_1_Name": "凝夜白霜",
        "PhantomFetter_1_EffectDescription": "冷凝伤害提升10%。",
        "PhantomFetter_1_SimplyEffectDesc": "提升冷凝伤害。",
        "PhantomSkill_200001_DescriptionEx": "召唤<color=#c49e55>寒霜残象</color>发起突袭。",
        "PhantomSkill_200001_SimplyDescription": "寒霜残象突袭",
        "MonsterInfo_310000010_Name": "啸叫种残象",
        "MonsterInfo_310000010_DiscoveredDes": "盘踞于今州城外围的残象。",
        "MonsterInfo_310000010_UndiscoveredDes": "未知残象记录。",
        "Standalone_Te_Text": "关于<te href=850086>夜归先锋</te>的记载。",
        "Dirty_Test1_Key": "Test1-placeholder",
    }
    en_entries = {
        "Term850086_Title": "Midnight Rangers",
        "Term850086_Desc": "<color=Highlight>Midnight Rangers</color> guard Jinzhou.",
        "Term850099_Title": "Forte Circuit",
        "Term850099_Desc": "Release <color=Highlight>Forte Circuit</color> for special effects.",
        "Term850100_Title": "dnt/InternalOnly",
        "ElementInfo_0_Name": "Zero Element",
        "ElementInfo_1_Name": "Glacio",
        "ElementInfo_1_Describe": "The ability to cool and freeze.",
        "ElementInfo_6_Name": "Havoc",
        "ElementInfo_6_Describe": "Annihilates frequencies.",
        "Influence_1_Title": "Pioneer Association",
        "Influence_1_Introduction": "Scientific and exploration organization.",
        "Country_0_Title": "Zero Country",
        "Country_1_Title": "Huanglong",
        "Country_1_Desc": "An ancient eastern nation.",
        "Area_0_Title": "Zero Area",
        "Area_35_Title": "Huanglong Central",
        "Area_3_Title": "Jinzhou",
        "RoleTag3": "Concerto Efficiency",
        "RoleTag3_TagDesc": "Rapidly builds Concerto Energy.",
        "WeaponConf_21020011_WeaponName": "Emerald of Genesis",
        "WeaponConf_21020011_Desc": "Increases Energy Regen.",
        "WeaponConf_21020011_BgDescription": "An ancient sword.",
        "WeaponReson_1_Name": "Stormy Resolution",
        "RoleInfo_0_Name": "Zero Resonator",
        "RoleInfo_1402_Name": "Yangyang",
        "RoleInfo_1402_NickName": "Breath of Winds",
        "FavorRoleInfo_1402_Info": "Outrider of the <te href=850086>Midnight Vanguard</te>.",
        "RoleInfo_1603_Name": "Camellya",
        "RoleInfo_1603_NickName": "Camellya",
        "FavorRoleInfo_1603_Info": "Blooms inside <te href=850099>Forte Core</te>.",
        "RoleInfo_1699_Name": "Hsin",
        "RoleInfo_1699_NickName": "TBA",
        "RoleInfo_9999_Dirty": "Test1-DirtyName",
        "ResonantChain_1_NodeName": "Sapphire Skies",
        "ResonantChain_1_AttributesDescription": "Increases <color=Highlight>Glacio</color> RES.",
        "Skill_1000101_SkillName": "Feather as Blade",
        "Skill_1000101_SkillDescribe": "Performs consecutive slashes.",
        "Skill_1000101_SkillResume": "Basic attack.",
        "SkillDescription_900003_AttributeName": "Stage 1 DMG",
        "SkillDescription_900003_Description": "Triggers <te href=850099>Circuit Link</te>.",
        "PhantomFetter_1_Name": "Freezing Frost",
        "PhantomFetter_1_EffectDescription": "Glacio DMG +10%.",
        "PhantomFetter_1_SimplyEffectDesc": "Increases Glacio DMG.",
        "PhantomSkill_200001_DescriptionEx": "Summons <color=#c49e55>Frost Remnant</color> to strike.",
        "PhantomSkill_200001_SimplyDescription": "Frost Remnant Strike",
        "MonsterInfo_310000010_Name": "Howler Remnant",
        "MonsterInfo_310000010_DiscoveredDes": "Roams outside Jinzhou.",
        "MonsterInfo_310000010_UndiscoveredDes": "Unknown remnant record.",
        "Standalone_Te_Text": "Chronicle of <te href=850086>Rangers Vanguard</te>.",
        "Dirty_Test1_Key": "Test1-placeholder",
    }

    _write_json(
        root / "Textmaps" / "zh-Hans" / "multi_text" / "MultiText.json",
        [{"Id": k, "Content": v} for k, v in zh_entries.items()],
    )
    _write_json(
        root / "Textmaps" / "en" / "multi_text" / "MultiText.json",
        [{"Id": k, "Content": v} for k, v in en_entries.items()],
    )
    return root


def _ent(
    entity_id: str,
    entity_type: str,
    zh: str,
    en: str,
    *,
    src: str = "BinData/weapon/weaponconf.json",
    sid: str = "1",
    gloss: str = "",
) -> EntitySpec:
    return EntitySpec(
        entity_id=entity_id,
        entity_type=entity_type,
        source_file=src,
        source_id=sid,
        zh=zh,
        en=en,
        context_gloss=gloss,
    )


def _create_kb(
    tmp_path: Path,
    name: str,
    entities: Sequence[EntitySpec],
    *,
    rev: str = "a" * 64,
    aliases: Sequence[AliasSpec] = (),
    relations: Sequence[RelationSpec] = (),
) -> tuple[Path, str]:
    kb_path = tmp_path / name
    create_knowledge_database(
        kb_path,
        entities=entities,
        aliases=aliases,
        contexts=[],
        relations=relations,
        terms_db_revision=rev,
        source_provenance=_provenance(),
    )
    return kb_path, rev


def _cand(
    entity_id: str = "resonator:1603",
    source_surface: str = "椿",
    *,
    zh: str = "椿",
    en: str = "Camellya",
    entity_type: str = "resonator",
    trust_tier: str = "official_authoritative",
    retrieval_channel: str = "short_ngram",
    score: float = 1.0,
    **kwargs: Any,
) -> DomainKnowledgeCandidate:
    return DomainKnowledgeCandidate(
        entity_id=entity_id,
        source_surface=source_surface,
        zh=zh,
        en=en,
        entity_type=entity_type,
        trust_tier=trust_tier,
        retrieval_channel=retrieval_channel,
        score=score,
        **kwargs,
    )


def _synthetic_kb(tmp_path: Path):
    """The fixture tree, a terms.db built from it, and a knowledge.db bound to that revision.

    Six tests opened with this exact stanza. The parts that must agree with each
    other - the revision the knowledge.db records and the one a reader verifies
    against - are exactly the parts a hand-copied stanza drifts on.
    """
    data_dir = _build_synthetic_wutheringdata(tmp_path / "wutheringdata")
    terms_db = tmp_path / "terms.db"
    revision = _build_synthetic_terms_db(terms_db)
    kb_path = tmp_path / "knowledge.db"
    build_knowledge_database(
        data_dir, kb_path, terms_db_path=terms_db, source_provenance=_provenance()
    )
    return data_dir, terms_db, kb_path, revision


def test_builder_entity_types_have_explicit_policies():
    """Cover declarations even when the synthetic data lacks the source table."""
    from wuwaterm import knowledge_archive, knowledge_builder

    declared: set[str] = set()

    def collect(value: ast.expr) -> None:
        if isinstance(value, ast.Constant) and isinstance(value.value, str):
            declared.add(value.value)
        elif isinstance(value, ast.IfExp):
            collect(value.body)
            collect(value.orelse)

    constructors = {"_TableSpec", "EntitySpec", "add_bilingual_entity", "EntityCard"}
    for module in (knowledge_builder, knowledge_archive):
        tree = ast.parse(Path(module.__file__).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            match node:
                case ast.Call(func=ast.Name(id=name)) if name in constructors:
                    if len(node.args) >= 2:
                        collect(node.args[1])
                    for kw in node.keywords:
                        if kw.arg == "entity_type":
                            collect(kw.value)
                case ast.Assign(targets=[ast.Name(id="entity_type")]):
                    collect(node.value)
                case ast.For(target=ast.Tuple(elts=targets), iter=ast.Tuple() | ast.List()):
                    for index, target in enumerate(targets):
                        if isinstance(target, ast.Name) and target.id == "entity_type":
                            for row in node.iter.elts:
                                if isinstance(row, (ast.Tuple, ast.List)):
                                    collect(row.elts[index])

    # Exercise all three archive declaration forms, including both conditional branches.
    assert {"animal", "lore_term", "lore_doc", "lore_story", "lore_item"} <= declared
    assert not declared - ENTITY_TYPE_POLICIES.keys()


def test_terms_db_revision_matches_lookup_identity(tmp_path: Path):
    terms_db = tmp_path / "terms.db"
    computed = _build_synthetic_terms_db(terms_db)
    identity = TermService(terms_db).dictionary_identity()
    assert computed == identity.revision


def test_kb_aliases_lock_eligible_check_constraint_and_candidate_isolation(tmp_path: Path):
    # (a) Runtime isolation on DomainKnowledgeCandidate
    with pytest.raises(ValueError, match="lock_eligible must always be False"):
        _cand(lock_eligible=True)  # type: ignore[arg-type]

    _data_dir, _terms_db, kb_path, revision = _synthetic_kb(tmp_path)

    # (a) SQLite hard CHECK(lock_eligible = 0) refuses both INSERT and UPDATE
    with closing(sqlite3.connect(kb_path)) as conn:
        conn.execute("PRAGMA foreign_keys = ON;")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO kb_aliases(entity_id, alias_surface, alias_norm, lang, alias_kind, trust_tier, lock_eligible) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("resonator:1402", "非法锁词", "非法锁词", "zh", "manual", "official_authoritative", 1),
            )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE kb_aliases SET lock_eligible = 1")

    # Reader is opened strictly read-only and refuses any write attempt
    with KnowledgeBaseReader(kb_path, expected_terms_db_revision=revision) as reader:
        assert reader.metadata["kb_schema_version"] == KB_SCHEMA_VERSION
        assert reader.entity_count() > 0
        with pytest.raises(sqlite3.OperationalError):
            reader._conn.execute("DELETE FROM kb_aliases")


def test_dirty_data_filtering_and_markup_cleaning(tmp_path: Path):
    # (b) Unit checks on dirty filter & markup cleaner
    assert is_dirty_text("dnt/内部测试")
    assert is_dirty_text("存在异常，如有疑问请联系官方客服")
    assert not clean_kb_text("存在異常，如有疑問請聯絡官方客服")
    assert not clean_kb_text("Error detected. If you have any questions, please contact Customer Service.")
    assert clean_kb_text("曾長期存在異常波動傾向") == "曾長期存在異常波動傾向"
    assert is_dirty_text("敬请期待")
    assert is_dirty_text("Coming soon TBA")
    assert is_dirty_text("测试文本_01")
    assert is_dirty_text("Test1-something")
    assert clean_kb_text("<color=Highlight>夜归军</color>") == "夜归军"
    assert clean_kb_text("<te href=850086>夜归</te>守卫") == "夜归守卫"
    assert clean_kb_text("dnt/should_drop") == ""

    data_dir = _build_synthetic_wutheringdata(tmp_path / "wutheringdata")
    terms_db = tmp_path / "terms.db"
    _build_synthetic_terms_db(terms_db)
    kb_path = tmp_path / "knowledge.db"

    build_knowledge_database(
        data_dir,
        kb_path,
        terms_db_path=terms_db,
        source_provenance=_provenance(),
    )

    with closing(sqlite3.connect(kb_path)) as conn:
        all_texts: list[str] = []
        for query in (
            "SELECT entity_id, zh, en, context_gloss FROM kb_entities",
            "SELECT alias_surface FROM kb_aliases",
            "SELECT zh_text, en_text FROM kb_contexts",
            "SELECT surface, zh, en, context_gloss FROM kb_fts_trigram",
            "SELECT ngram, surface FROM kb_short_ngrams",
        ):
            for row in conn.execute(query):
                all_texts.extend(str(col) for col in row)

        forbidden_markers = (
            "dnt/",
            "存在异常，如有疑问请联系官方客服",
            "敬请期待",
            "测试文本",
            "Test1-",
            "<color=",
            "<te ",
            "</te>",
            "</color>",
        )
        for text in all_texts:
            for marker in forbidden_markers:
                assert marker not in text, f"dirty marker {marker!r} leaked into {text!r}"

        # Id == 0 rows must never be persisted
        ids = {
            str(row[0])
            for row in conn.execute("SELECT entity_id FROM kb_entities")
        }
        assert not any(entity_id.endswith(":0") for entity_id in ids), ids
        # Element 1 (冷凝) stays even though its zh description was customer-service error
        assert "element:1" in ids
        # Dirty entity 9999 and dirty term 850100 are completely excluded
        assert "resonator:9999" not in ids
        assert "term:850100" not in ids


def test_terms_db_revision_tampering_fails_closed(tmp_path: Path):
    # (c) Tampered terms_db_revision must fail-closed on both reader and verifier
    data_dir, terms_db, kb_path, revision = _synthetic_kb(tmp_path)

    # Valid revision passes verification
    counts, metadata = verify_knowledge_database(kb_path, terms_db_path=terms_db)
    assert counts["resonator"] == 3
    assert metadata["terms_db_revision"] == revision

    # Wrong expected revision fails closed
    with pytest.raises(KnowledgeBaseRevisionMismatchError):
        KnowledgeBaseReader(kb_path, expected_terms_db_revision="0" * 64)

    # Tampering metadata inside knowledge.db fails both reader and verify_knowledge_db
    with closing(sqlite3.connect(kb_path)) as conn:
        conn.execute(
            "UPDATE kb_metadata SET value = ? WHERE key = 'terms_db_revision'",
            ("tampered-revision-sha256",),
        )
        conn.commit()

    with pytest.raises(KnowledgeBaseRevisionMismatchError):
        KnowledgeBaseReader(kb_path, expected_terms_db_revision=revision)

    with pytest.raises(VerificationError, match="terms_db_revision mismatch"):
        verify_knowledge_database(kb_path, terms_db_path=terms_db)


def test_short_ngram_recall_and_zero_false_injection_for_ordinary_words(tmp_path: Path):
    # (d) 1-2 char short terms recalled via kb_short_ngrams; 香椿/臭椿/心情 strictly 0.0%
    data_dir, terms_db, kb_path, revision = _synthetic_kb(tmp_path)

    with KnowledgeBaseReader(kb_path, expected_terms_db_revision=revision) as reader:
        # 2-char short term: 冷凝 -> Glacio
        glacio_hits = reader.query("冷凝伤害提升")
        assert any(c.zh == "冷凝" and c.en == "Glacio" for c in glacio_hits), glacio_hits
        assert all(c.lock_eligible is False for c in glacio_hits)

        # 1-char short term in valid resonator context: 椿 -> Camellya
        camellya_hits = reader.query("欢迎椿来到队伍")
        assert any(
            c.zh == "椿" and c.en == "Camellya" and c.lock_eligible is False
            for c in camellya_hits
        ), camellya_hits

        # 1-char short term in honorific context: 心大人 -> Hsin
        hsin_hits = reader.query("心大人请指示")
        assert any(
            c.zh == "心" and c.en == "Hsin" and c.lock_eligible is False
            for c in hsin_hits
        ), hsin_hits

        # Ordinary words containing 椿/心: strictly 0.0% false injection / false lock
        for ordinary_sentence in (
            "今天晚餐吃了香椿炒蛋",
            "院子里的臭椿长高了",
            "她今天的心情非常愉快",
            "香椿",
            "臭椿",
            "心情",
            "红椿·蕾",
        ):
            hits = reader.query(ordinary_sentence)
            assert not any(c.zh in {"椿", "心"} for c in hits), (
                ordinary_sentence,
                hits,
            )


def test_fts5_trigram_recall_and_te_anchor_aliases_and_relations(tmp_path: Path):
    # (e) FTS5 trigram >=3 scalar substring / superstring / alias recall
    # (f) <te href=TermId> official anchors generate kb_aliases & kb_relations
    data_dir = _build_synthetic_wutheringdata(tmp_path / "wutheringdata")
    terms_db = tmp_path / "terms.db"
    revision = _build_synthetic_terms_db(terms_db)
    kb_path = tmp_path / "knowledge.db"

    stats = build_knowledge_database(
        data_dir,
        kb_path,
        terms_db_path=terms_db,
        source_provenance=_provenance(),
    )
    assert stats.entities >= 12
    assert stats.aliases > 0
    assert stats.relations > 0
    assert stats.short_ngrams > 0
    assert stats.fts_rows > 0

    with closing(sqlite3.connect(kb_path)) as conn:
        te_aliases = {
            (str(r[0]), str(r[1]), str(r[2]), int(r[3]))
            for r in conn.execute(
                "SELECT entity_id, alias_surface, lang, lock_eligible "
                "FROM kb_aliases WHERE alias_kind = 'te_anchor'"
            )
        }
        assert ("term:850086", "夜归军团", "zh", 0) in te_aliases
        assert ("term:850086", "Midnight Vanguard", "en", 0) in te_aliases
        assert ("term:850086", "夜归先锋", "zh", 0) in te_aliases
        assert ("term:850099", "共鸣核心", "zh", 0) in te_aliases
        assert ("term:850099", "Forte Core", "en", 0) in te_aliases
        # The config's own ``Term`` text is an editor label, not a name.
        assert conn.execute(
            "SELECT 1 FROM kb_aliases WHERE alias_surface = '共鸣回路1'"
        ).fetchone() is None

        relations = {
            (str(r[0]), str(r[1]), str(r[2]))
            for r in conn.execute(
                "SELECT src_entity_id, relation_type, dst_entity_id FROM kb_relations"
            )
        }
        assert ("resonator:1402", "mentions_term", "term:850086") in relations
        assert ("resonator:1603", "mentions_term", "term:850099") in relations
        assert ("skill:1000101", "mentions_term", "term:850099") in relations
        assert ("resonator:1402", "has_element", "element:1") in relations
        assert ("skill:1000101", "skill_of", "resonator:1402") in relations

    with KnowledgeBaseReader(kb_path, expected_terms_db_revision=revision) as reader:
        # >=3 scalar substring query via FTS5 trigram against nickname alias "风声羽息"
        sub_hits = reader.query("风声羽")
        assert any(
            c.entity_id == "resonator:1402"
            and c.zh == "秧秧"
            and c.en == "Yangyang"
            and c.retrieval_channel == "fts5_trigram"
            and c.lock_eligible is False
            for c in sub_hits
        ), sub_hits

        # >=3 scalar English case-insensitive substring via FTS5 trigram
        en_hits = reader.query("midnight vanguard")
        assert any(
            c.entity_id == "term:850086"
            and c.zh == "夜归"
            and c.en == "Midnight Rangers"
            and c.lock_eligible is False
            for c in en_hits
        ), en_hits

        # >=3 scalar superstring sentence matching <te> alias "夜归军团"
        super_hits = reader.query("这支队伍隶属于夜归军团的前锋")
        assert any(
            c.entity_id == "term:850086" and c.lock_eligible is False
            for c in super_hits
        ), super_hits


def test_pure_selection_gate_conflicts_and_budgets():
    def scalar_length(candidate: DomainKnowledgeCandidate) -> int:
        """The Unicode scalar budget this test expects one candidate to consume."""
        return (
            len(candidate.source_surface)
            + len(candidate.zh)
            + len(candidate.en)
            + len(candidate.context_gloss)
        )

    assert is_single_cjk_char("椿")
    assert not is_single_cjk_char("冷凝")
    assert not is_single_cjk_char("A")

    candidates = [
        _cand("resonator:1603", "椿", zh="椿", en="Camellya", score=0.95, context_gloss="红椿共鸣者"),
        _cand("element:1", "冷凝", zh="冷凝", en="Glacio", entity_type="element", score=0.90, context_gloss="寒冰属性" * 20),
        _cand("term:850086", "夜归", zh="夜归", en="Midnight Rangers", entity_type="term", retrieval_channel="lexical_alias", score=0.88, context_gloss="守卫今州的军队"),
    ]

    # Locked/reference conflict drops 冷凝 and 夜归
    filtered = evaluate_knowledge_admission(
        "欢迎椿使用冷凝技能加入夜归", candidates, locked_surfaces=("冷凝",), reference_surfaces=("Midnight Rangers",),
    ).candidates
    assert [c.entity_id for c in filtered] == ["resonator:1603"]

    # Span-covered conflict drops 冷凝 when only covered by locked superstring 冷凝伤害
    span_filtered = evaluate_knowledge_admission("提升冷凝伤害效果", candidates, locked_surfaces=("冷凝伤害",)).candidates
    assert not any(c.entity_id == "element:1" for c in span_filtered)

    # Budget truncation: default max_candidates=8 and max_scalars=400
    many = [
        _cand(
            f"term:{i}", f"术语{i:02d}", zh=f"术语{i:02d}", en=f"Term {i:02d}",
            entity_type="term", retrieval_channel="fts5_trigram", score=1.0 - i * 0.01, context_gloss="说明文字" * 25,
        )
        for i in range(15)
    ]
    bounded = evaluate_knowledge_admission("术语00 术语01 术语02", many).candidates
    assert len(bounded) <= DEFAULT_MAX_CANDIDATES
    assert sum(scalar_length(c) for c in bounded) <= DEFAULT_MAX_SCALARS
    assert all(c.lock_eligible is False for c in bounded)

    # Tight scalar budget trims gloss without exceeding budget
    tight = evaluate_knowledge_admission("冷凝测试", [candidates[1]], max_scalars=20).candidates
    assert len(tight) == 1
    assert scalar_length(tight[0]) <= 20


def test_translation_recovers_only_standalone_names_without_displacing_evidence():
    from wuwaterm.domain_knowledge import prepare_prompt_domain_knowledge_candidates
    from wuwaterm.translation_plan import render_compact_domain_knowledge

    text = "Aster, Storm, Northern Research Institute, Silver Comet."
    donor = _cand("a", "Aster", zh="紫菀", en="Aster", context_gloss="x" * 400)
    pool = [
        donor,
        _cand("b", "Storm", zh="风暴", en="Storm", score=0.9),
        _cand("c", "Research Institute", zh="研究院", en="Research Institute", score=0.8),
        _cand("d", "Silver Comet", zh="银彗星", en="Silver Comet", score=0.7),
    ]
    original = evaluate_knowledge_admission(text, pool).candidates
    assert len(original) == 1
    selected = evaluate_knowledge_admission(text, pool, prose_translation=True).candidates
    assert [c.entity_id for c in selected] == ["a", "d"]
    assert len(original[0].context_gloss) - len(selected[0].context_gloss) == 27
    prompt = prepare_prompt_domain_knowledge_candidates(text, pool)
    assert prompt == selected
    assert render_compact_domain_knowledge(prompt, to_chinese=True).lines == (
        "Aster=紫菀", "Silver Comet=银彗星",
    )

    conflict = _cand("e", "Aster", zh="星辰", en="Aster", score=0.95)
    assert evaluate_knowledge_admission(
        text, [*pool, conflict], prose_translation=True
    ).candidates == original


def test_translation_name_budget_in_running_prose():
    # 12 base scalars + 374 gloss leave 14, short of the 27-scalar English pair.
    donor = _cand("a", "Aster", zh="紫菀", en="Aster", context_gloss="x" * 374)
    for text, surface in (
        ("Ride Silver Comet today, Aster.", "Silver Comet"),
        ("Aster, Silver Comet's engine.", "Silver Comet"),
        ("Aster, Silver Comet-powered flight.", "Silver Comet"),
        ("Aster，驾驶银彗星前往前线。", "银彗星"),
        ("Aster，银彗星的引擎。", "银彗星"),
    ):
        name = _cand("b", surface, zh="银彗星", en="Silver Comet", score=0.8)
        selected = evaluate_knowledge_admission(
            text, [donor, name], prose_translation=True
        ).candidates
        assert [c.entity_id for c in selected] == ["a", "b"], text
        assert sum(
            len(c.source_surface + c.zh + c.en + c.context_gloss) for c in selected
        ) == DEFAULT_MAX_SCALARS


def test_verify_knowledge_db_cli_and_failure_modes(tmp_path: Path):
    data_dir, terms_db, kb_path, revision = _synthetic_kb(tmp_path)

    assert verify_kb_main([str(kb_path), "--terms-db", str(terms_db)]) == 0
    assert (
        verify_kb_main(
            [str(kb_path), "--expected-terms-db-revision", revision]
        )
        == 0
    )

    # Extra unexpected table fails exact table-set check
    bad_table_db = tmp_path / "extra_table.db"
    bad_table_db.write_bytes(kb_path.read_bytes())
    with closing(sqlite3.connect(bad_table_db)) as conn:
        conn.execute("CREATE TABLE rogue_table (id INTEGER PRIMARY KEY)")
        conn.commit()
    with pytest.raises(VerificationError, match="table set mismatch"):
        verify_knowledge_database(bad_table_db, terms_db_path=terms_db)
    assert verify_kb_main([str(bad_table_db), "--terms-db", str(terms_db)]) == 1

    # Missing revision arg fails builder cleanly
    with pytest.raises(KnowledgeBuildError):
        build_knowledge_database(data_dir, tmp_path / "fail.db")

    # Invalid empty revision fails reader cleanly
    with pytest.raises(KnowledgeBaseError):
        KnowledgeBaseReader(kb_path, expected_terms_db_revision="  ")

    # Extraction helpers smoke checks
    assert extract_te_anchors("<te href=850086>夜归</te>") == [("850086", "夜归")]
    assert extract_te_anchors("<te href=0>零</te>") == []
    entities, aliases, contexts, relations = extract_knowledge_records(data_dir)
    assert entities and aliases and contexts and relations


def test_edge_validation_and_error_paths(tmp_path: Path):
    # DomainKnowledgeCandidate validation errors
    for overrides, pattern in (
        ({"entity_id": ""}, "non-empty"),
        ({"entity_id": "resonator:1", "trust_tier": "untrusted"}, "trust_tier"),
        ({"entity_id": "resonator:1", "retrieval_channel": "magic"}, "retrieval_channel"),
    ):
        with pytest.raises(ValueError, match=pattern):
            _cand(**overrides)

    # Empty text / zero budget / duplicate pair / oversized core
    c1 = _cand("term:1", "冷凝", zh="冷凝", en="Glacio", entity_type="element", trust_tier="official_derived", score=0.9)
    c_dup_pair = _cand("term:2", "冷凝", zh="冷凝", en="Glacio", entity_type="element", trust_tier="community_curated", retrieval_channel="lexical_alias", score=0.8)
    assert evaluate_knowledge_admission("", [c1]).candidates == ()
    assert evaluate_knowledge_admission("冷凝", [c1], max_candidates=0).candidates == ()
    assert evaluate_knowledge_admission("冷凝", [c1], max_scalars=3).candidates == ()
    deduped = evaluate_knowledge_admission("冷凝", [c1, c_dup_pair]).candidates
    assert [c.entity_id for c in deduped] == ["term:1"]

    # Missing files & bad schema version fail closed
    with pytest.raises(KnowledgeBaseError):
        compute_terms_db_revision(tmp_path / "missing_terms.db")
    with pytest.raises(KnowledgeBaseError):
        KnowledgeBaseReader(
            tmp_path / "missing_kb.db", expected_terms_db_revision="rev1"
        )

    bad_schema_db = tmp_path / "bad_schema.db"
    data_dir = _build_synthetic_wutheringdata(tmp_path / "wutheringdata")
    terms_db = tmp_path / "terms.db"
    rev = _build_synthetic_terms_db(terms_db)
    build_knowledge_database(
        data_dir,
        bad_schema_db,
        terms_db_revision=rev,
        source_provenance=_provenance(),
    )
    with KnowledgeBaseReader(bad_schema_db, expected_terms_db_revision=rev) as reader:
        assert reader.query("   ") == ()
        # Exercise short Latin token & 3-word English phrase probe paths
        assert isinstance(reader.query("HP Emerald of Genesis"), tuple)

    with closing(sqlite3.connect(bad_schema_db)) as conn:
        conn.execute(
            "UPDATE kb_metadata SET value = '999' WHERE key = 'kb_schema_version'"
        )
        conn.commit()
    with pytest.raises(KnowledgeBaseError, match="kb_schema_version"):
        KnowledgeBaseReader(bad_schema_db, expected_terms_db_revision=rev)

    # Atomic build cleans up temporary file on failure
    missing_data = tmp_path / "no_bindata"
    missing_data.mkdir()
    target_db = tmp_path / "atomic_fail.db"
    with pytest.raises(KnowledgeBuildError, match="missing BinData"):
        build_knowledge_database(
            missing_data,
            target_db,
            terms_db_revision=rev,
            source_provenance=_provenance(),
        )
    assert not target_db.exists()
    assert not list(tmp_path.glob(".atomic_fail.db.*.tmp"))

    # Legacy TextMap format + empty entities fail closed
    legacy_dir = tmp_path / "legacy_data"
    (legacy_dir / "BinData" / "area").mkdir(parents=True)
    _write_json(
        legacy_dir / "BinData" / "area" / "area.json",
        [{"AreaId": 7, "CountryId": 0, "Title": "Area_7_Title", "Father": 0}],
    )
    _write_json(
        legacy_dir / "TextMap" / "zh-Hans" / "MultiText.json",
        {"Area_7_Title": "云陵谷"},
    )
    _write_json(
        legacy_dir / "TextMap" / "en" / "MultiText.json",
        {"Area_7_Title": "Gorges of Spirits"},
    )
    stats = build_knowledge_database(
        legacy_dir,
        tmp_path / "legacy_kb.db",
        terms_db_revision=rev,
        source_provenance=_provenance(),
    )
    assert stats.entities == 1

    # Missing MultiText fails cleanly
    no_textmap = tmp_path / "no_textmap"
    (no_textmap / "BinData").mkdir(parents=True)
    with pytest.raises(KnowledgeBuildError, match="missing MultiText"):
        extract_knowledge_records(no_textmap)


def test_joint_single_char_and_locked_span_conflict_regression(tmp_path: Path):
    # Finding 1a: "心大人今天心情很好" with locked "心大人" must not emit "心"
    hsin_candidate = _cand("resonator:1699", "心", zh="心", en="Hsin", score=0.95)
    assert evaluate_knowledge_admission("心大人今天心情很好", [hsin_candidate], locked_surfaces=("心大人",)).candidates == ()

    # The same single-char rule must apply to the remaining uncovered alias
    # positions after a complete official surface trims the covered occurrence.
    heart_alias = _cand(
        "resonator:1699", "心", zh="心", en="Hsin", score=0.95,
        retrieval_channel="lexical_alias",
        evidence_tier="exact_alias",
        matched_source_spans=((0, 1), (5, 6)),
        requires_domain_context=True,
    )
    heart_adult = _cand(
        "term:heart_adult", "心大人", zh="心大人", en="Heart Adult",
        entity_type="term",
        evidence_tier="exact_surface",
        matched_source_spans=((0, 3),),
    )
    assert [
        candidate.entity_id
        for candidate in evaluate_knowledge_admission(
            "心大人今天心情很好",
            [heart_alias, heart_adult],
            prompt_injection=True,
        ).candidates
    ] == ["term:heart_adult"]

    # Finding 1b: case/whitespace-normalized span coverage blocks "Iron Forge"
    forge_candidate = _cand("area:900", "Iron Forge", zh="铁砧炉", en="Iron Forge", entity_type="area", retrieval_channel="lexical_alias", score=0.9)
    assert evaluate_knowledge_admission("Ancient IRON FORGE", [forge_candidate], locked_surfaces=("Ancient IRON FORGE",)).candidates == ()
    # Uncovered second occurrence is still admitted.
    kept = evaluate_knowledge_admission("Ancient IRON FORGE near Iron Forge", [forge_candidate], locked_surfaces=("Ancient IRON FORGE",)).candidates
    assert [c.entity_id for c in kept] == ["area:900"]

    # End-to-end reader verification on "心大人今天心情很好"
    _data_dir, _terms_db, kb_path, rev = _synthetic_kb(tmp_path)
    with KnowledgeBaseReader(kb_path, expected_terms_db_revision=rev) as reader:
        assert not any(c.zh == "心" for c in reader.query("心大人今天心情很好", locked_surfaces=("心大人",)))


def test_a_lowercase_word_does_not_keep_an_alias_inside_a_complete_name():
    text = "In Wuthering Waves, Windborne Rider met a lone rider."
    complete = _cand(
        "talent:1404", "Windborne Rider", zh="凌风逐野", en="Windborne Rider",
        entity_type="resonance_ability", evidence_tier="exact_surface",
        matched_source_spans=((20, 35),),
    )
    alias = _cand(
        "monster:330000020", "Rider", zh="燎照之骑", en="Inferno Rider",
        entity_type="monster", trust_tier="community_curated",
        evidence_tier="exact_alias", requires_domain_context=True,
        matched_source_spans=((30, 35), (47, 52)),
    )
    assert [
        candidate.entity_id
        for candidate in evaluate_knowledge_admission(
            text, [complete, alias], prompt_injection=True
        ).candidates
    ] == ["talent:1404"]


def test_fts_gloss_match_cannot_bypass_single_char_ordinary_word_filter(tmp_path: Path):
    # Finding 2: querying "平复心情" matches context_gloss of 1-char CJK entity 心 (Hsin),
    # which must not bypass single-char ordinary_word filtering via surface="Hsin".
    data_dir = _build_synthetic_wutheringdata(tmp_path / "wutheringdata")
    role_path = data_dir / "BinData" / "role" / "roleinfo.json"
    roles = json.loads(role_path.read_text(encoding="utf-8"))
    for row in roles:
        if row.get("Id") == 1699:
            row["Introduction"] = "FavorRoleInfo_1699_Info"
    _write_json(role_path, roles)

    for lang_dir, text in (
        ("zh-Hans", "能帮助同伴平复心情的共鸣者。"),
        ("en", "A resonator who calms companions' emotions."),
    ):
        mt_path = data_dir / "Textmaps" / lang_dir / "multi_text" / "MultiText.json"
        rows = json.loads(mt_path.read_text(encoding="utf-8"))
        rows.append({"Id": "FavorRoleInfo_1699_Info", "Content": text})
        _write_json(mt_path, rows)

    terms_db = tmp_path / "terms.db"
    rev = _build_synthetic_terms_db(terms_db)
    kb_path = tmp_path / "knowledge.db"
    build_knowledge_database(
        data_dir, kb_path, terms_db_path=terms_db, source_provenance=_provenance()
    )

    with KnowledgeBaseReader(kb_path, expected_terms_db_revision=rev) as reader:
        assert not any(c.entity_id == "resonator:1699" for c in reader.query("平复心情"))
        # Direct English query still recalls Hsin normally.
        en_hits = reader.query("Hsin")
        assert any(
            c.entity_id == "resonator:1699" and c.lock_eligible is False
            for c in en_hits
        ), en_hits


def test_long_input_tail_single_char_not_starved_by_bigrams(tmp_path: Path):
    # Finding 3: 144+ char Chinese input with >130 distinct bigrams before tail "心大人".
    data_dir, terms_db, kb_path, rev = _synthetic_kb(tmp_path)

    # 150 distinct Chinese characters producing 149 distinct 2-char bigrams before "心大人".
    filler_chars = [chr(0x4E00 + i) for i in range(150) if chr(0x4E00 + i) not in {"心", "椿"}]
    long_text = "".join(filler_chars[:145]) + "，请转告心大人。"
    assert len(long_text) > 144

    with KnowledgeBaseReader(kb_path, expected_terms_db_revision=rev) as reader:
        hits = reader.query(long_text)
        assert any(
            c.entity_id == "resonator:1699"
            and c.zh == "心"
            and c.en == "Hsin"
            and c.lock_eligible is False
            for c in hits
        ), hits


def test_build_preserves_existing_db_on_failure_and_forbids_overwriting_terms_db(
    tmp_path: Path,
):
    # Finding 4a: build failure must never delete or corrupt an existing knowledge.db.
    data_dir = _build_synthetic_wutheringdata(tmp_path / "wutheringdata")
    terms_db = tmp_path / "terms.db"
    rev = _build_synthetic_terms_db(terms_db)
    kb_path = tmp_path / "knowledge.db"

    build_knowledge_database(
        data_dir, kb_path, terms_db_path=terms_db, source_provenance=_provenance()
    )
    original_kb_bytes = kb_path.read_bytes()
    original_terms_bytes = terms_db.read_bytes()

    with pytest.raises(KnowledgeBuildError, match="no knowledge entities"):
        create_knowledge_database(
            kb_path,
            entities=[],
            aliases=[],
            contexts=[],
            relations=[],
            terms_db_revision=rev,
            source_provenance=_provenance(),
        )
    assert kb_path.read_bytes() == original_kb_bytes

    # Finding 4b: db_path pointing to terms_db_path must fail closed with ValueError.
    with pytest.raises(ValueError, match="must not point to the same file"):
        build_knowledge_database(
            data_dir,
            terms_db,
            terms_db_path=terms_db,
            source_provenance=_provenance(),
        )
    with pytest.raises(ValueError, match="must not point to the same file"):
        build_knowledge_database(
            data_dir,
            terms_db,
            terms_db_path=terms_db,
            source_provenance=_provenance(),
        )
    assert terms_db.read_bytes() == original_terms_bytes


def test_weapon_reson_multi_weapon_edges_en_only_te_anchors_and_strict_href(
    tmp_path: Path,
):
    # Finding 5c: strict numeric href rejects truncated/alphanumeric IDs.
    assert extract_te_anchors(
        '<te href="12a">坏锚点</te><te href=12b>坏锚点2</te>'
        '<te href="0">零</te><te href="850086">夜归正统</te>'
    ) == [("850086", "夜归正统")]

    data_dir = _build_synthetic_wutheringdata(tmp_path / "wutheringdata")

    # Finding 5a: ResonId=21010024 shared across 5 valid weapons.
    weapon_path = data_dir / "BinData" / "weapon" / "weaponconf.json"
    weapons = json.loads(weapon_path.read_text(encoding="utf-8"))
    shared_ids = [21010024, 21020024, 21030024, 21040024, 21050024]
    for wid in shared_ids:
        weapons.append(
            {
                "ItemId": wid,
                "WeaponName": f"WeaponConf_{wid}_WeaponName",
                "ResonId": 21010024,
                "Desc": "",
                "BgDescription": "",
            }
        )
    _write_json(weapon_path, weapons)

    reson_path = data_dir / "BinData" / "weapon" / "weaponreson.json"
    resons = json.loads(reson_path.read_text(encoding="utf-8"))
    resons.append(
        {"Id": 24, "ResonId": 21010024, "Level": 1, "Name": "WeaponReson_24_Name"}
    )
    _write_json(reson_path, resons)

    zh_mt = data_dir / "Textmaps" / "zh-Hans" / "multi_text" / "MultiText.json"
    en_mt = data_dir / "Textmaps" / "en" / "multi_text" / "MultiText.json"
    zh_rows = json.loads(zh_mt.read_text(encoding="utf-8"))
    en_rows = json.loads(en_mt.read_text(encoding="utf-8"))
    for idx, wid in enumerate(shared_ids, start=1):
        zh_rows.append({"Id": f"WeaponConf_{wid}_WeaponName", "Content": f"共享武器{idx}"})
        en_rows.append({"Id": f"WeaponConf_{wid}_WeaponName", "Content": f"Shared Weapon {idx}"})
    zh_rows.append({"Id": "WeaponReson_24_Name", "Content": "共鸣同调"})
    en_rows.append({"Id": "WeaponReson_24_Name", "Content": "Resonant Unison"})
    # Finding 5b: English-only standalone <te href=...> text (zh side has no <te> tag).
    zh_rows.append({"Id": "EnOnly_Te_Key", "Content": "纯中文说明不含锚点"})
    en_rows.append(
        {
            "Id": "EnOnly_Te_Key",
            "Content": "Only English has <te href=850086>Rangers Watch</te> and <te href=\"850086a\">Broken</te>.",
        }
    )
    rejected = ("them", "place", "mirror", "{Cus:Sap,Name}", "Broken}")
    for index, anchor in enumerate((*rejected, "Gladiator's Agon", "MR")):
        en_rows.append({
            "Id": f"Anchor_{index}",
            "Content": f"<te href=850086>{anchor}</te>",
        })
    _write_json(zh_mt, zh_rows)
    _write_json(en_mt, en_rows)

    terms_db = tmp_path / "terms.db"
    revision = _build_synthetic_terms_db(terms_db)
    kb_path = tmp_path / "knowledge.db"
    build_knowledge_database(
        data_dir, kb_path, terms_db_path=terms_db, source_provenance=_provenance()
    )

    with closing(sqlite3.connect(kb_path)) as conn:
        passive_targets = {
            str(r[0])
            for r in conn.execute(
                "SELECT dst_entity_id FROM kb_relations "
                "WHERE src_entity_id = 'weapon_reson:21010024' AND relation_type = 'passive_of'"
            )
        }
        assert passive_targets == {f"weapon:{wid}" for wid in shared_ids}

        en_te_aliases = {
            str(r[0])
            for r in conn.execute(
                "SELECT alias_surface FROM kb_aliases "
                "WHERE entity_id = 'term:850086' AND lang = 'en' AND alias_kind = 'te_anchor'"
            )
        }
        assert "Rangers Watch" in en_te_aliases
        assert "Broken" not in en_te_aliases
        assert "MR" in en_te_aliases
        rows = dict(conn.execute(
            "SELECT alias_surface, alias_kind FROM kb_aliases WHERE entity_id = 'term:850086'"
        ))
        assert rows.keys().isdisjoint(rejected)
        assert rows["Gladiator's Agon"] == "te_anchor_ctx"

    with KnowledgeBaseReader(kb_path, expected_terms_db_revision=revision) as reader:
        assert not any(
            hit.entity_id == "term:850086"
            for hit in reader.query("We played Gladiator's Agon yesterday.", prose_translation=True)
        )


def test_verify_knowledge_db_rejects_emptied_fts_and_short_ngram_indexes(tmp_path: Path):
    # Finding 6: emptying kb_fts_trigram or kb_short_ngrams must fail verification.
    data_dir = _build_synthetic_wutheringdata(tmp_path / "wutheringdata")
    terms_db = tmp_path / "terms.db"
    _build_synthetic_terms_db(terms_db)
    kb_path = tmp_path / "knowledge.db"
    build_knowledge_database(
        data_dir, kb_path, terms_db_path=terms_db, source_provenance=_provenance()
    )

    empty_fts = tmp_path / "empty_fts.db"
    empty_fts.write_bytes(kb_path.read_bytes())
    with closing(sqlite3.connect(empty_fts)) as conn:
        conn.execute("DELETE FROM kb_fts_trigram")
        conn.commit()
    with pytest.raises(VerificationError, match="kb_fts_trigram missing"):
        verify_knowledge_database(empty_fts, terms_db_path=terms_db)

    empty_short = tmp_path / "empty_short.db"
    empty_short.write_bytes(kb_path.read_bytes())
    with closing(sqlite3.connect(empty_short)) as conn:
        conn.execute("DELETE FROM kb_short_ngrams")
        conn.commit()
    with pytest.raises(VerificationError, match="kb_short_ngrams missing"):
        verify_knowledge_database(empty_short, terms_db_path=terms_db)


def test_unicode_nfd_nfc_lock_coverage_and_fts_substring_lock_regression(tmp_path: Path):
    # Repro 1a: NFC lock "Café Forge" must cover NFD source "Cafe\u0301 Forge" so "Forge" is dropped.
    forge_candidate = _cand("area:901", "Forge", zh="熔炉", en="Forge", entity_type="area", retrieval_channel="lexical_alias", score=0.9)
    assert evaluate_knowledge_admission("Cafe\u0301 Forge", [forge_candidate], locked_surfaces=("Café Forge",)).candidates == ()

    # Repro 1b: Querying "Ice" with locked "Ice" must not emit FTS hit "Ice Blade".
    ice_blade = _cand("weapon:902", "Ice Blade", zh="冰刃", en="Ice Blade", entity_type="weapon", retrieval_channel="fts5_trigram", score=0.85)
    assert evaluate_knowledge_admission("Ice", [ice_blade], locked_surfaces=("Ice",)).candidates == ()
    assert evaluate_knowledge_admission("Cast Ice today", [ice_blade], locked_surfaces=("Ice",)).candidates == ()
    kept = evaluate_knowledge_admission("Cast Ice and Blade", [ice_blade], locked_surfaces=("Ice",)).candidates
    assert [c.entity_id for c in kept] == ["weapon:902"]

    kb_path, rev = _create_kb(tmp_path, "ice_kb.db", [_ent("weapon:902", "weapon", "冰刃", "Ice Blade", sid="902")])
    with KnowledgeBaseReader(kb_path, expected_terms_db_revision=rev) as reader:
        assert any(c.en == "Ice Blade" for c in reader.query("Blade"))
        assert reader.query("Blade", locked_surfaces=("Blade",)) == ()


def test_verify_knowledge_db_checks_per_row_ngram_len_and_nfkc_expanding_fts_probe(tmp_path: Path):
    # Repro 2a: tampering 心's ngram_len from 1 to 2 must fail verification.
    _data_dir, terms_db, kb_path, _rev = _synthetic_kb(tmp_path)

    bad_len_db = tmp_path / "bad_ngram_len.db"
    bad_len_db.write_bytes(kb_path.read_bytes())
    with closing(sqlite3.connect(bad_len_db)) as conn:
        conn.execute("UPDATE kb_short_ngrams SET ngram_len = 2 WHERE ngram = '心'")
        conn.commit()
    with pytest.raises(VerificationError, match="invalid ngram_len"):
        verify_knowledge_database(bad_len_db, terms_db_path=terms_db)

    # Repro 2b: single-codepoint "Ⅲ" (\u2162, NFKC-expands to "iii") must verify cleanly.
    roman_kb, rev = _create_kb(tmp_path, "roman_kb.db", [_ent("term:3", "term", "Ⅲ", "3", src="BinData/Term/termconfig.json", sid="3")], rev="b" * 64)
    counts, _meta = verify_knowledge_database(roman_kb, expected_terms_db_revision=rev)
    assert counts == {"term": 1}


def test_te_anchor_parses_href_strictly_at_html_attribute_boundaries():
    # Repro 3: title="href=12" must never shadow the actual href="34" attribute.
    assert extract_te_anchors('<te title="href=12" href="34">术语</te>') == [("34", "术语")]
    assert extract_te_anchors('<te title="href=12">无真实属性</te>') == []
    assert extract_te_anchors('<te data-href="12" title="a>b" href="34">术语</te>') == [("34", "术语")]


def test_matched_source_spans_gate_icebound_and_winter_blade_regressions(tmp_path: Path):
    with pytest.raises(ValueError, match="invalid matched_source_span"):
        _cand("weapon:1", "Icebound", zh="冰封", en="Icebound", entity_type="weapon", retrieval_channel="fts5_trigram", score=0.8, matched_source_spans=((4, 4),))

    kb_path, rev = _create_kb(
        tmp_path,
        "span_gate_kb.db",
        [
            _ent("weapon:910", "weapon", "冰封", "Frostbound", sid="910", gloss="Use Frostbound in combat"),
            _ent("weapon:911", "weapon", "寒冬之刃", "Winter Blade", sid="911"),
        ],
        rev="c" * 64,
    )

    with KnowledgeBaseReader(kb_path, expected_terms_db_revision=rev) as reader:
        # Case 1: "Use Frost now" with locked "Frost" must NOT emit "Frostbound"
        assert any(c.en == "Frostbound" and c.matched_source_spans == ((4, 9),) for c in reader.query("Use Frost now"))
        assert not any(c.en == "Frostbound" for c in reader.query("Use Frost now", locked_surfaces=("Frost",)))

        # Case 2: "Use Winter or Blad" with locked "Winter" retains "Winter Blade" via "Blad" (14, 18).
        kept = reader.query("Use Winter or Blad", locked_surfaces=("Winter",))
        assert any(c.en == "Winter Blade" and (14, 18) in c.matched_source_spans and c.lock_eligible is False for c in kept), kept
        assert not any(c.en == "Winter Blade" for c in reader.query("Use Winter or Blad", locked_surfaces=("Winter", "Blad")))


def test_exact_probe_spans_entity_priority_and_out_of_bounds_span_regressions(tmp_path: Path):
    kb_path, rev = _create_kb(
        tmp_path,
        "exact_spans_kb.db",
        [
            _ent("weapon:920", "weapon", "冰封之刃", "Icebound", sid="920"),
            _ent("weapon:921", "weapon", "甲乙融合", "A B1 Ion", sid="921"),
            _ent("weapon:922", "weapon", "北境之锋", "Northern Edge", sid="922", gloss="Use this blade in northern winds."),
        ],
        rev="d" * 64,
        aliases=[AliasSpec(entity_id="weapon:922", alias_surface="Icebound", lang="en", alias_kind="nickname")],
    )

    with KnowledgeBaseReader(kb_path, expected_terms_db_revision=rev) as reader:
        assert not any(c.entity_id == "weapon:920" for c in reader.query("Use Ice boost at this price", locked_surfaces=("Ice boost",)))
        assert any(c.entity_id == "weapon:921" for c in reader.query("Use A B1 now"))
        assert not any(c.entity_id == "weapon:921" for c in reader.query("Use A B1 now", locked_surfaces=("A B1",)))
        assert not any(c.entity_id == "weapon:922" for c in reader.query("Use Icebound now", locked_surfaces=("Icebound",)))

    # Repro 3: Out-of-bounds matched_source_spans ((40, 50),) must be rejected.
    oob_candidate = _cand("area:923", "Iron Forge", zh="铁砧炉", en="Iron Forge", entity_type="area", retrieval_channel="fts5_trigram", score=0.9, matched_source_spans=((40, 50),))
    assert evaluate_knowledge_admission("Ancient Iron Forge", [oob_candidate], locked_surfaces=("Ancient Iron Forge",)).candidates == ()
    assert evaluate_knowledge_admission("Ancient Iron Forge", [oob_candidate]).candidates == ()


def test_unified_probe_sqlite_alignment_and_tier_truncation_invariants(tmp_path: Path):
    kb_path, rev = _create_kb(
        tmp_path,
        "invariants_kb.db",
        [
            _ent("weapon:930", "weapon", "北境之锋", "Northern Edge", sid="930"),
            _ent("weapon:931", "weapon", "冻霜甲乙", "Frozen AB", sid="931"),
            _ent("stat:932", "term", "生命值", "HP", src="BinData/Term/termconfig.json", sid="932", gloss="Use HP to withstand enemy strikes."),
        ],
        rev="e" * 64,
    )

    with KnowledgeBaseReader(kb_path, expected_terms_db_revision=rev) as reader:
        assert reader.query("Northern，随后 Edge", locked_surfaces=("Northern", "Edge")) == ()
        assert not any(c.entity_id == "weapon:931" for c in reader.query("Frozen effect uses A B", locked_surfaces=("Frozen effect",)))
        assert any(c.entity_id == "stat:932" for c in reader.query("Use HP boost now"))
        assert reader.query("Use HP boost now", locked_surfaces=("HP boost",)) == ()


def test_fts5_authoritative_per_probe_unicode_folding_regression(tmp_path: Path):
    # Attribution must come from SQLite FTS5 column-qualified queries, never Python .casefold() guessing.
    kb_path, rev = _create_kb(tmp_path, "unicode_fts_kb.db", [_ent("area:940", "area", "冬日街道", "Winter Straße", src="BinData/area/area.json", sid="940")], rev="f" * 64)

    with KnowledgeBaseReader(kb_path, expected_terms_db_revision=rev) as reader:
        assert reader.query("Winter gear for Strasse", locked_surfaces=("Winter gear",)) == ()
        kept = reader.query("Winter gear for Straße", locked_surfaces=("Winter gear",))
        assert [c.entity_id for c in kept] == ["area:940"]
        assert kept[0].lock_eligible is False


def test_two_phase_fts_evidence_completion_avoids_limit_32_truncation(tmp_path: Path):
    entities = [
        _ent("weapon:1000", "weapon", "Blade", "Blade", sid="1000"),
        _ent("weapon:9991", "weapon", "剑缚长锋", "Blade Relic", sid="9991", gloss="Ancient relic to cleave shadows."),
        _ent("weapon:9992", "weapon", "冬缚长剑", "Frost Blade", sid="9992"),
    ]
    aliases = [AliasSpec("weapon:1000", f"DistractorAlias{idx:02d}", "en", "nickname") for idx in range(80)]
    kb_path, rev = _create_kb(tmp_path, "limit_truncation_kb.db", entities, rev="9" * 64, aliases=aliases)

    with KnowledgeBaseReader(kb_path, expected_terms_db_revision=rev) as reader:
        assert any(c.entity_id == "weapon:9991" for c in reader.query("Ancient Blade boost now"))
        assert not any(c.entity_id == "weapon:9991" for c in reader.query("Ancient Blade boost now", locked_surfaces=("Blade boost",)))
        hits_case2 = reader.query("Frost gear or Blade", locked_surfaces=("Frost gear",))
        assert any(c.entity_id == "weapon:9992" and (14, 19) in c.matched_source_spans and c.lock_eligible is False for c in hits_case2), hits_case2


def test_union_of_adjacent_and_overlapping_locks_filters_compound_span(tmp_path: Path):
    kb_path, rev = _create_kb(
        tmp_path, "union_locks_kb.db",
        [_ent("term_concept:glacio_dmg", "term_concept", "冷凝伤害", "Glacio DMG", src="BinData/property/property.json", sid="glacio_dmg")],
    )

    with KnowledgeBaseReader(kb_path, expected_terms_db_revision=rev) as reader:
        for locked, refs in ((("冷凝", "伤害"), ()), (("冷凝伤", "凝伤害"), ()), (("冷凝",), ("伤害",)), (("Glacio", "DMG"), ())):
            assert reader.query("Glacio DMG" if locked == ("Glacio", "DMG") else "冷凝伤害", locked_surfaces=locked, reference_surfaces=refs) == ()
        for text, locked in (("冷凝伤害", ("冷凝",)), ("冷凝伤害加成", ("冷凝", "加成"))):
            hits = reader.query(text, locked_surfaces=locked)
            assert [c.entity_id for c in hits] == ["term_concept:glacio_dmg"]
            assert hits[0].lock_eligible is False


def test_build_knowledge_database_enforces_terms_source_commit_parity(tmp_path: Path):
    data_dir = _build_synthetic_wutheringdata(tmp_path / "wutheringdata")
    commit_a = "aaaa111122223333444455556666777788889999"
    commit_b = "bbbb111122223333444455556666777788889999"

    terms_db = tmp_path / "terms.db"
    rev = _build_synthetic_terms_db(terms_db, source_commit=commit_a)

    # Matching source_commit succeeds and creates knowledge.db.
    kb_path = tmp_path / "knowledge.db"
    build_knowledge_database(
        data_dir,
        kb_path,
        terms_db_path=terms_db,
        source_provenance=_provenance(commit=commit_a),
    )
    orig_bytes = kb_path.read_bytes()
    orig_ino = kb_path.stat().st_ino

    # Mismatched source_commit fails before creating or overwriting knowledge.db.
    with pytest.raises(KnowledgeBuildError) as exc_info:
        build_knowledge_database(
            data_dir,
            kb_path,
            terms_db_path=terms_db,
            source_provenance=_provenance(commit=commit_b),
        )
    assert commit_a[:12] in str(exc_info.value)
    assert commit_b[:12] in str(exc_info.value)
    assert kb_path.read_bytes() == orig_bytes
    assert kb_path.stat().st_ino == orig_ino

    # Mismatch on a fresh output path never creates the target file.
    fresh_kb = tmp_path / "never_created.db"
    with pytest.raises(KnowledgeBuildError):
        build_knowledge_database(
            data_dir,
            fresh_kb,
            terms_db_path=terms_db,
            source_provenance=_provenance(commit=commit_b),
        )
    assert not fresh_kb.exists()

    # Missing source_commit in terms.db fails closed when terms_db_path is passed.
    terms_missing = tmp_path / "terms_missing_commit.db"
    _build_synthetic_terms_db(terms_missing, include_source_commit=False)
    with pytest.raises(KnowledgeBuildError, match="source_commit"):
        build_knowledge_database(
            data_dir,
            tmp_path / "missing_commit_kb.db",
            terms_db_path=terms_missing,
            source_provenance=_provenance(commit=commit_a),
        )

    # Passing only terms_db_revision (without terms_db_path) keeps existing behavior.
    rev_only_kb = tmp_path / "rev_only_kb.db"
    stats = build_knowledge_database(
        data_dir,
        rev_only_kb,
        terms_db_revision=rev,
        source_provenance=_provenance(commit=commit_b),
    )
    assert stats.entities > 0


def test_verify_knowledge_db_checks_source_commit_and_cli_check_terms_source(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
):
    data_dir = _build_synthetic_wutheringdata(tmp_path / "wutheringdata")
    pinned_commit = get_source_profile("arikatsu").pinned_commit
    other_commit = "cccc111122223333444455556666777788889999"

    terms_pinned = tmp_path / "terms_pinned.db"
    _build_synthetic_terms_db(terms_pinned, source_commit=pinned_commit)
    kb_path = tmp_path / "knowledge.db"
    build_knowledge_database(
        data_dir,
        kb_path,
        terms_db_path=terms_pinned,
        source_provenance=_provenance(commit=pinned_commit),
    )

    # Matching revision + matching source_commit passes (both with and without --require-source-commit).
    assert verify_kb_main([str(kb_path), "--terms-db", str(terms_pinned)]) == 0
    assert (
        verify_kb_main(
            [str(kb_path), "--terms-db", str(terms_pinned), "--require-source-commit"]
        )
        == 0
    )
    capsys.readouterr()

    # Same terms_db_revision but tampered kb_metadata.source_commit fails with both short SHAs.
    tampered_kb = tmp_path / "tampered_source.db"
    tampered_kb.write_bytes(kb_path.read_bytes())
    with closing(sqlite3.connect(tampered_kb)) as conn:
        conn.execute(
            "UPDATE kb_metadata SET value = ? WHERE key = 'source_commit'",
            (other_commit,),
        )
        conn.commit()

    with pytest.raises(VerificationError) as exc_info:
        verify_knowledge_database(tampered_kb, terms_db_path=terms_pinned)
    err_text = str(exc_info.value)
    assert "source_commit" in err_text
    assert pinned_commit[:12] in err_text
    assert other_commit[:12] in err_text

    assert verify_kb_main([str(tampered_kb), "--terms-db", str(terms_pinned)]) == 1
    cli_err = capsys.readouterr().err
    assert pinned_commit[:12] in cli_err
    assert other_commit[:12] in cli_err

    # --check-terms-source: matching pin -> exit 0.
    assert verify_kb_main(["--check-terms-source", str(terms_pinned)]) == 0
    capsys.readouterr()

    # --check-terms-source: mismatched source_commit -> exit 3 with both short SHAs.
    terms_old = tmp_path / "terms_old.db"
    _build_synthetic_terms_db(terms_old, source_commit=other_commit)
    assert verify_kb_main(["--check-terms-source", str(terms_old)]) == 3
    mismatch_err = capsys.readouterr().err
    assert other_commit[:12] in mismatch_err
    assert pinned_commit[:12] in mismatch_err

    # --check-terms-source: missing file, corrupt file, missing or malformed source_commit -> exit 1 (never 3).
    assert verify_kb_main(["--check-terms-source", str(tmp_path / "no_such.db")]) == 1
    corrupt = tmp_path / "corrupt.db"
    corrupt.write_bytes(b"not a sqlite file")
    assert verify_kb_main(["--check-terms-source", str(corrupt)]) == 1
    terms_no_commit = tmp_path / "terms_no_commit.db"
    _build_synthetic_terms_db(terms_no_commit, include_source_commit=False)
    assert verify_kb_main(["--check-terms-source", str(terms_no_commit)]) == 1
    for idx, bad_commit in enumerate(
        (
            "unknown",
            "",
            "deadbeef",
            "A" * 40,
            b"9218d612ad815e398e064e577e42aaf878899968",
        )
    ):
        bad_terms = tmp_path / f"terms_bad_commit_{idx}.db"
        _build_synthetic_terms_db(bad_terms, include_source_commit=False)
        with closing(sqlite3.connect(bad_terms)) as conn:
            conn.execute(
                "INSERT INTO metadata(key, value) VALUES ('source_commit', ?)",
                (bad_commit,),
            )
            conn.commit()
        assert verify_kb_main(["--check-terms-source", str(bad_terms)]) == 1
        with pytest.raises(KnowledgeBuildError, match="source_commit"):
            build_knowledge_database(
                data_dir,
                tmp_path / f"bad_build_{idx}.db",
                terms_db_path=bad_terms,
                source_provenance=_provenance(commit=pinned_commit),
            )
        with pytest.raises(VerificationError, match="source_commit"):
            verify_knowledge_database(kb_path, terms_db_path=bad_terms)
    capsys.readouterr()

    # Invalid kb_metadata.source_commit (BLOB or 'unknown') also fails verification with exit 1.
    for idx, bad_kb_commit in enumerate(("unknown", b"blob-commit")):
        bad_kb = tmp_path / f"bad_kb_commit_{idx}.db"
        bad_kb.write_bytes(kb_path.read_bytes())
        with closing(sqlite3.connect(bad_kb)) as conn:
            conn.execute(
                "UPDATE kb_metadata SET value = ? WHERE key = 'source_commit'",
                (bad_kb_commit,),
            )
            conn.commit()
        assert verify_kb_main([str(bad_kb), "--terms-db", str(terms_pinned)]) == 1
    capsys.readouterr()

    # Mutual exclusion: positional KB path + --check-terms-source is a CLI usage error.
    for bad_args in (
        [str(kb_path), "--check-terms-source", str(terms_pinned)],
        ["--check-terms-source", str(terms_pinned), "--terms-db", str(terms_pinned)],
        ["--check-terms-source", str(terms_pinned), "--require-source-commit"],
        [str(kb_path), "--require-source-commit"],
        [],
    ):
        with pytest.raises(SystemExit) as sys_exit:
            verify_kb_main(bad_args)
        assert sys_exit.value.code == 2


def test_evidence_tier_gate_stopwords_word_boundaries_gloss_and_homograph_abstention(
    tmp_path: Path,
):
    from wuwaterm.domain_knowledge import evaluate_knowledge_admission

    kb_path, rev = _create_kb(
        tmp_path,
        "evidence_gate_kb.db",
        [
            _ent("area:forest", "area", "无光之森", "Dim Forest", src="BinData/area/area.json", sid="7", gloss="Dark misty forest outside Huanglong."),
            _ent("resonator:cantarella", "resonator", "坎特蕾拉", "Cantarella", src="BinData/role/roleinfo.json", sid="1607", gloss="Head of the Fisalia family wielding poison and illusions."),
            _ent("weapon:discord", "weapon", "异响空灵", "Discord", sid="21010024", gloss="Four-star broadblade granting Concerto Energy."),
            _ent("weapon:thunderbolt", "weapon", "奔雷", "Thunderbolt", sid="21030074", gloss="Four-star pistol boosting Resonance Skill DMG."),
            _ent("term:echo_convergent", "term", "回声", "Convergent", src="BinData/Term/termconfig.json", sid="141205", gloss="Resonator combat mechanic."),
            _ent("term:bank", "term", "银行", "Bank", src="BinData/Term/termconfig.json", sid="850135", gloss="Averardo vault financial office."),
            _ent("term:echo_main", "term", "声骸", "Echo", src="BinData/Term/termconfig.json", sid="850082", gloss="记录于数据坞中的残象频率，可在战斗中释放声骸技能。"),
            _ent("weapon_reson:observer", "weapon_passive", "观测者", "Path Observer", src="BinData/weapon/weaponreson.json", sid="21050045", gloss="Ancient guide from the stars."),
        ],
        rev="b" * 64,
    )

    with KnowledgeBaseReader(kb_path, expected_terms_db_revision=rev) as reader:
        # 1. Stopwords & Latin word-boundary filtering
        assert reader.query("Can you check for a server UID update?") == ()

        # 2. Single-probe gloss hit ("数据坞") must abstain (below_evidence_threshold).
        gloss_outcome = reader.query_with_evidence("联觉等级升到六十级之后，数据坞吸收率是不是固定百分百掉金？", include_decision=True)
        assert gloss_outcome.hits == () and gloss_outcome.abstained is True
        assert gloss_outcome.decision_reason == "below_evidence_threshold"

        # 3. 2-char ordinary CJK words & capitalized English brand homographs abstain without domain context.
        for non_game_query in (
            "刚交房的毛坯房里空荡荡的，说话回声特别大。",
            "下午请假去银行办张借记卡顺便换点日元。",
            "Hop into the Discord voice call in five minutes.",
            "My laptop only has one Thunderbolt port left.",
        ):
            outcome = reader.query_with_evidence(non_game_query, include_decision=True)
            assert outcome.hits == () and outcome.abstained is True
            assert outcome.decision_reason == "homograph_suppressed", (non_game_query, outcome)

        # 4. With explicit game domain context, the exact same homograph entities recall.
        for query, expected_id in (
            ("这位共鸣者的声骸配队触发回声机制。", "term:echo_convergent"),
            ("Is Discord a good Broadblade for my Resonator?", "weapon:discord"),
        ):
            ctx_out = reader.query_with_evidence(query, include_decision=True)
            assert ctx_out.abstained is False and ctx_out.decision_reason == "matched"
            assert any(h.entity_id == expected_id for h in ctx_out.hits)

    # 5. Direct unit check on evaluate_knowledge_admission single-probe gloss rejection.
    single_probe_gloss = _cand(
        "term:850082", "声骸", zh="声骸", en="Echo", entity_type="term", retrieval_channel="fts5_trigram",
        score=0.015, matched_source_spans=((0, 3),), evidence_tier="gloss", raw_bm25=-7.1,
        surface_coverage=0.0, matched_char_len=3, matched_probe_count=1,
    )
    adm = evaluate_knowledge_admission("数据坞吸收率", [single_probe_gloss])
    assert adm.candidates == () and adm.abstained is True and adm.decision_reason == "below_evidence_threshold"


def test_everyday_word_inside_official_title_and_gloss_prose_need_domain_context():
    """A generic English sentence must not reach lore through one everyday word.

    The everyday noun ``Discord`` leaks into recall twice, from two different
    evidence tiers, and neither used to need any game vocabulary:

    1. ``partial_surface``: ``Discord`` is one token of the official title
       ``Tacet Discord``. Trigram matching therefore reports coverage of the
       whole title (7 of 13 chars) while the query only said the noun, so the
       coverage/length thresholds pass on borrowed length.
    2. ``gloss``: the same noun also appears in an unrelated entity's prose
       description, so an FTS hit on the gloss column reaches a second entity
       the query never named.

    Both must be rejected as homographs without domain context, and both must
    still be recallable once the query really does carry the title. The
    everyday-word checks must also leave genuine multi-word partial titles and
    neutral indirect descriptions alone.
    """
    from wuwaterm.domain_knowledge import evaluate_knowledge_admission

    everyday_sentence = "We moved the group chat to Discord last week."
    domain_sentence = "Tacet Discord spawns where Calcharo is fighting."

    def partial_title_hit(
        spans: tuple[tuple[int, int], ...], *, surface: str = "Tacet Discord", entity_id: str = "term:tacet_discord",
    ) -> DomainKnowledgeCandidate:
        return _cand(
            entity_id, surface, zh="残象", en=surface, entity_type="term", retrieval_channel="fts5_trigram",
            score=0.021, matched_source_spans=spans, evidence_tier="partial_surface",
            raw_bm25=-7.9, surface_coverage=7 / 13, matched_char_len=7, matched_probe_count=2,
        )

    def gloss_prose_hit(
        spans: tuple[tuple[int, int], ...], *, surface: str = "Calcharo", entity_id: str = "resonator:1301", entity_type: str = "resonator",
    ) -> DomainKnowledgeCandidate:
        return _cand(
            entity_id, surface, zh="卡卡罗", en=surface, entity_type=entity_type, retrieval_channel="fts5_trigram",
            score=0.019, matched_source_spans=spans, evidence_tier="gloss",
            raw_bm25=-4.4, surface_coverage=0.0, matched_char_len=12, matched_probe_count=2,
        )

    # "group" (13, 18) plus "Discord" (27, 34) are the probes that hit Calcharo.
    everyday_spans = ((27, 34),)
    everyday_admission = evaluate_knowledge_admission(
        everyday_sentence,
        [
            partial_title_hit(everyday_spans),
            gloss_prose_hit(((13, 18), everyday_spans[0])),
        ],
    )
    assert everyday_admission.candidates == (), everyday_admission.candidates
    assert everyday_admission.abstained is True
    assert everyday_admission.decision_reason == "homograph_suppressed"

    # The same two tiers stay admissible when the query carries the title, and
    # every admitted candidate remains non-locking soft context.
    domain_spans = ((0, 13),)
    domain_admission = evaluate_knowledge_admission(
        domain_sentence,
        [partial_title_hit(domain_spans), gloss_prose_hit(((27, 35), domain_spans[0]))],
    )
    assert domain_admission.abstained is False
    assert {c.entity_id for c in domain_admission.candidates} == {
        "term:tacet_discord",
        "resonator:1301",
    }
    for candidate in domain_admission.candidates:
        assert candidate.lock_eligible is False

    # A quoted everyday word is still the everyday word. Both the gloss tier's
    # whole-span scan and its individual fragments strip the quotes first, so
    # neither "'Discord'" nor "Discord" escapes. (The partial tier judges the
    # matched fragment alone and a quoted fragment arrives as "'Discord'", which
    # is not a bare everyday word, so it is exercised on the gloss path.)
    quoted_sentence = "We said 'Discord' in the standup yesterday."
    for quoted_spans in (((8, 17),), ((9, 16),)):
        quoted_admission = evaluate_knowledge_admission(
            quoted_sentence, [gloss_prose_hit(quoted_spans)]
        )
        assert quoted_admission.abstained is True, quoted_spans
        assert quoted_admission.decision_reason == "homograph_suppressed", quoted_spans

    # A genuine multi-word partial title that happens to contain an everyday
    # word is not a homograph even when FTS also emits the single-token probe
    # for that everyday word ("Celestial" at (18, 27)) alongside the multi-word
    # title span ("Celestial Observatory" at (18, 39)) and "Observatory" (28, 39).
    title_sentence = "Tell me about the Celestial Observatory record."
    title_spans = ((18, 27), (18, 39), (28, 39))
    title_admission = evaluate_knowledge_admission(
        title_sentence,
        [
            partial_title_hit(
                title_spans,
                surface="Celestial Observatory Chronicle",
                entity_id="term:celestial_observatory_chronicle",
            )
        ],
    )
    assert title_admission.abstained is False
    assert [c.entity_id for c in title_admission.candidates] == [
        "term:celestial_observatory_chronicle"
    ]

    # An unrelated everyday word elsewhere in a neutral question must not
    # suppress a gloss hit whose own matched span is a neutral description:
    # the sentence contains "team", the matched 18 characters do not.
    neutral_sentence = "Which team operates the nebula observatory?"
    neutral_admission = evaluate_knowledge_admission(
        neutral_sentence,
        [
            gloss_prose_hit(
                ((24, 42),),
                surface="Starlight Archive",
                entity_id="lore:starlight_archive",
                entity_type="lore",
            )
        ],
    )
    assert neutral_admission.abstained is False
    assert [c.entity_id for c in neutral_admission.candidates] == [
        "lore:starlight_archive"
    ]


def test_prompt_gate_abstains_only_embedded_capitalized_homograph_evidence():
    # Prompt-only locality gate for ordinary ``term`` homographs: drop only
    # when every capitalized wordform (exact, possessive, ``+s``) is glued
    # to a neighbouring capitalized content word over spaces/tabs alone.
    # Synthetic candidates isolate prompt admission. Possessive and
    # plural evidence comes from the text itself.
    from wuwaterm.domain_knowledge import (
        evaluate_knowledge_admission,
        prepare_prompt_domain_knowledge_candidates,
    )

    def spans_of(text, needle, first_only=False):
        spans = []
        start = text.find(needle)
        while start >= 0:
            spans.append((start, start + len(needle)))
            if first_only:
                break
            start = text.find(needle, start + 1)
        return tuple(spans)

    def candidate(text, surface, zh, needle=None, **kwargs):
        return _cand(
            f"term:{surface.casefold()}",
            surface,
            zh=zh,
            en=surface,
            entity_type=kwargs.pop("entity_type", "term"),
            retrieval_channel="lexical_alias",
            score=0.9,
            matched_source_spans=spans_of(text, needle or surface, kwargs.pop("first_only", False)),
            evidence_tier="exact_surface",
            **kwargs,
        )

    locked = ("Resonator",)
    # (text, surface, zh, drop?, candidate kwargs, locked_surfaces)
    cases = [
        ("The Resonator Team Level rewards are listed in Solaris.", "Team", "战队", True, {}, locked),
        ("The Heart Radio Channel program aired in Solaris for every Resonator.", "Channel", "信道", True, {}, locked),
        ("The Order's Guard met the Resonator in Solaris.", "Order", "隐海修会", True, {"needle": "Order's"}, locked),
        ("The Order\u2019s Guard met the Resonator in Solaris.", "Order", "隐海修会", True, {"needle": "Order"}, locked),
        ("The Order's Team met the Resonator in Solaris.", "Team", "战队", True, {}, locked),
        ("The Order\u2019s Team met the Resonator in Solaris.", "Team", "战队", True, {}, locked),
        ('The "Team Level" rewards are listed by the Resonator in Solaris.', "Team", "战队", True, {}, locked),
        ("The \u2018Dodge Counters\u2019 charge stunned every Resonator in Solaris.", "Counter", "反伤", True, {"needle": "Counters"}, locked),
        ("The Team Level guide said Team rewarded every Resonator in Solaris.", "Team", "战队", True, {}, ("Resonator", "Team rewarded")),
        ("The Resonator Team Level rewards are listed in Solaris.", "Team", "战队", False, {"graph_anchor_count": 1}, locked),
        ("Unlike Team Level, under \u2018Team\u2019 Jinhsi can invite a Resonator in Solaris.", "Team", "战队", False, {}, locked),
        ('Solaris "Team" rewarded every Resonator.', "Team", "战队", False, {}, locked),
        ("Fisalias and the Order plotted with the Resonator in Solaris.", "Order", "隐海修会", False, {}, locked),
        ("Unlike Order Penitentiary, the Order's executive met the Resonator in Solaris.", "Order", "隐海修会", False, {"first_only": True}, locked),
        ("Unlike Order Penitentiary, the Order\u2019s executive met the Resonator in Solaris.", "Order", "隐海修会", False, {"first_only": True}, locked),
        ("Unlike Order Penitentiary, sealed Orders reached the Resonator in Solaris.", "Order", "隐海修会", False, {"first_only": True}, locked),
        ("The Orders' Guard met the Resonator in Solaris.", "Order", "隐海修会", False, {"needle": "Orders"}, locked),
        ("The Orders\u2019 Guard met the Resonator in Solaris.", "Order", "隐海修会", False, {"needle": "Orders"}, locked),
        ("Ask Encore about the Resonator in Solaris.", "Encore", "安可", False, {"entity_type": "resonator"}, locked),
        ("Raise the Team\nLevel rewards for the Resonator in Solaris.", "Team", "战队", False, {}, locked),
        ("The Winter Blade glows beside the Resonator in Solaris.", "Winter Blade", "寒冬之刃", False, {}, locked),
    ]
    for index, (text, surface, zh, drop, kwargs, surfaces) in enumerate(cases):
        cand = candidate(text, surface, zh, **kwargs)
        if index == 0:
            # The public query path never applies the prompt gate.
            assert evaluate_knowledge_admission(text, [cand], locked_surfaces=surfaces).candidates == (cand,)
        assert prepare_prompt_domain_knowledge_candidates(text, [cand], locked_surfaces=surfaces) == (() if drop else (cand,)), text


def test_prompt_context_gate_checks_independent_evidence_at_location():
    from wuwaterm.domain_knowledge import prepare_prompt_domain_knowledge_candidates

    def spans(text: str, needle: str) -> tuple[tuple[int, int], ...]:
        start = text.index(needle)
        return ((start, start + len(needle)),)

    def cand(
        text: str,
        surface: str,
        zh: str,
        entity_id: str = "term:853704",
        *,
        entity_type: str = "term",
        en: str | None = None,
        score: float = 0.9,
        evidence_tier: str = "exact_alias",
        requires_context: bool = True,
        **kwargs: object,
    ) -> DomainKnowledgeCandidate:
        return _cand(
            entity_id,
            surface,
            zh=zh,
            en=en or surface,
            entity_type=entity_type,
            retrieval_channel="lexical_alias",
            score=score,
            matched_source_spans=spans(text, surface),
            evidence_tier=evidence_tier,
            requires_domain_context=requires_context,
            **kwargs,
        )

    # Cross-paragraph weak prefixes do not vouch; same-paragraph markers do.
    for prefix in ("Guard.", "Overclocking.", "A Fixer left."):
        text = f"{prefix}\n\nSpeed and Counter are skills."
        candidates = (
            cand(text, "Speed", "迅捷", "term:853702"),
            cand(text, "Counter", "反伤"),
        )
        assert prepare_prompt_domain_knowledge_candidates(
            text, candidates, reference_surfaces=("Guard", "Overclocking", "Fixer")
        ) == ()
    for text, surface, zh, entity_type in (
        ("Wuthering Waves: Speed is a skill.", "Speed", "迅捷", "term"),
        ("Wuthering Waves: Counter is a skill.", "Counter", "反伤", "term"),
        ("Wuthering Waves: use the Motorbike.", "Motorbike", "摩托唤醒", "exploration_tool"),
    ):
        candidate = cand(
            text,
            surface,
            zh,
            "term:853702" if surface == "Speed" else "tool:9020" if surface == "Motorbike" else "term:853704",
            entity_type=entity_type,
            en="Expedition Motorbike" if surface == "Motorbike" else surface,
            evidence_tier="exact_surface" if entity_type == "exploration_tool" else "exact_alias",
        )
        assert prepare_prompt_domain_knowledge_candidates(text, (candidate,)) == (candidate,)

    # Literal official phrase still needs local context across paragraphs.
    phrase_source = "Wuthering Waves.\n\nDevelopment\nThe director spoke."
    development = cand(
        phrase_source,
        "Development",
        "天工",
        "official_phrase:天工:development",
        entity_type="official_phrase",
        en="development",
        score=-1.0,
        evidence_tier="exact_surface",
    )
    assert prepare_prompt_domain_knowledge_candidates(phrase_source, (development,)) == ()

    # Self-marker cannot self-authorize in the prompt path; query keeps it.
    marker_text = "Tacet"
    self_marker = cand(
        marker_text,
        "Tacet",
        "无音区",
        "term:850003",
        en="Tacet Field",
    )
    assert prepare_prompt_domain_knowledge_candidates(marker_text, (self_marker,)) == ()
    assert evaluate_knowledge_admission(marker_text, [self_marker]).candidates == (self_marker,)

    # Locked/known same-paragraph evidence works; split paragraph and boundary
    # substrings do not. A blocked candidate cannot authorize another.
    known_source = "Qingfeng uses Counter now."
    known_counter = cand(known_source, "Counter", "反伤")
    assert [
        item.source_surface
        for item in prepare_prompt_domain_knowledge_candidates(
            known_source, (known_counter,), locked_surfaces=("Qingfeng",)
        )
    ] == ["Counter"]
    for blocked_text, surface, locked in (
        ("Qingfeng.\n\nCounter is a skill.", "Counter", ("Qingfeng",)),
        ("Guard.\n\nThe bodyguard checks Speed.", "Speed", ("Guard",)),
    ):
        blocked_candidate = cand(blocked_text, surface, "迅捷" if surface == "Speed" else "反伤")
        assert prepare_prompt_domain_knowledge_candidates(
            blocked_text, (blocked_candidate,), locked_surfaces=locked
        ) == ()
    blocked_text = "TermA. Speed is a skill."
    blocked_term = cand(
        blocked_text,
        "TermA",
        "甲",
        "term:blocked",
        en="TermA",
        evidence_tier="exact_surface",
        requires_context=False,
    )
    blocked_speed = cand(blocked_text, "Speed", "迅捷", "term:853702")
    assert prepare_prompt_domain_knowledge_candidates(
        blocked_text, (blocked_term, blocked_speed), reference_surfaces=("TermA",)
    ) == ()

    # Context-free canonical pair authorizes; a distinct alias or out-of-KB
    # system surface does not.
    pair_text = "Ages of Harvest. Speed is a skill."
    pair = cand(
        pair_text,
        "Ages of Harvest",
        "时和岁稔",
        "weapon:21010026",
        entity_type="weapon",
        en="Ages of Harvest",
        evidence_tier="exact_surface",
        requires_context=False,
    )
    pair_speed = cand(pair_text, "Speed", "迅捷", "term:853702")
    assert {
        item.source_surface
        for item in prepare_prompt_domain_knowledge_candidates(pair_text, (pair, pair_speed))
    } == {"Ages of Harvest", "Speed"}
    alias_text = "AoH. Speed is a skill."
    alias = cand(
        alias_text,
        "AoH",
        "时和岁稔",
        "weapon:21010026",
        entity_type="weapon",
        en="Ages of Harvest",
        evidence_tier="exact_surface",
        requires_context=False,
    )
    alias_speed = cand(alias_text, "Speed", "迅捷", "term:853702")
    assert [
        item.source_surface
        for item in prepare_prompt_domain_knowledge_candidates(alias_text, (alias, alias_speed))
    ] == ["AoH"]
    system_text = "Waveplate. Speed is a skill."
    system_pair = cand(
        system_text,
        "Waveplate",
        "结晶波片",
        "item:waveplate",
        entity_type="item",
        en="Waveplate",
        evidence_tier="exact_surface",
        requires_context=False,
    )
    system_speed = cand(system_text, "Speed", "迅捷", "term:853702")
    assert [
        item.source_surface
        for item in prepare_prompt_domain_knowledge_candidates(
            system_text, (system_pair, system_speed)
        )
    ] == ["Waveplate"]

    # Graph anchor is prompt-ineligible but query-admitted.
    anchor_text = "Speed is a skill."
    anchored = cand(anchor_text, "Speed", "迅捷", "term:853702", graph_anchor_count=1)
    assert prepare_prompt_domain_knowledge_candidates(anchor_text, (anchored,)) == ()
    assert evaluate_knowledge_admission(anchor_text, [anchored]).candidates == (anchored,)

    # Work name stays; a mixed ordinary Counter abstains globally even when an
    # unadmitted partial long name overlaps its second position.
    mixed_text = "Wuthering Waves: Counter deals damage.\n\nThe shop has a Counter Display."
    work = cand(
        mixed_text,
        "Wuthering Waves",
        "鸣潮",
        "official_phrase:鸣潮:wuthering waves",
        entity_type="official_phrase",
        en="wuthering waves",
        score=-1.0,
        evidence_tier="exact_surface",
    )
    mixed_counter = cand(mixed_text, "Counter", "反伤")
    partial = cand(
        mixed_text,
        "Counter Display",
        "反伤显示",
        "term:counter_display_probe",
        en="Counter Display",
        score=0.01,
        evidence_tier="partial_surface",
        requires_context=False,
    )
    selected = prepare_prompt_domain_knowledge_candidates(
        mixed_text, (work, mixed_counter, partial)
    )
    assert [item.source_surface for item in selected] == ["Wuthering Waves"]
    assert prepare_prompt_domain_knowledge_candidates("Wuthering Waves", (work,)) == (work,)

    # Ordinary public-security prose is rejected, while the query API keeps its
    # marker-based positive control.
    for security_text, written in (
        ("Public security is a shared responsibility.", "Public security"),
        ("Police improve public security.", "public security"),
    ):
        security = cand(
            security_text,
            written,
            "治安署",
            "official_phrase:治安署:public security",
            entity_type="official_phrase",
            en="public security",
            score=-1.0,
            evidence_tier="exact_surface",
        )
        assert prepare_prompt_domain_knowledge_candidates(security_text, (security,)) == ()
        query_text = f"Wuthering Waves: {security_text}"
        query = _cand(
            "official_phrase:治安署:public security",
            written,
            zh="治安署",
            en="public security",
            entity_type="official_phrase",
            retrieval_channel="lexical_alias",
            score=-1.0,
            matched_source_spans=spans(query_text, written),
            evidence_tier="exact_surface",
            requires_domain_context=True,
        )
        assert evaluate_knowledge_admission(query_text, [query]).candidates == (query,)

    # Cross-paragraph relaxation applies only to term-styled compound phrases:
    # lowercase English prose and Chinese phrases with all-lowercase English
    # renderings stay strictly per-paragraph even when paragraph 1 has multiple
    # game terms.
    for leak_text, surface, zh_val, en_val, locked in (
        (
            "I visited Jinzhou in Wuthering Waves.\n\nThe new solar panels power the school.",
            "new solar",
            "换日",
            "new solar",
            ("Jinzhou",),
        ),
        (
            "I like Tacet Discords and a Tacet Discord.\n\n"
            "The new solar panels power the school.",
            "new solar",
            "换日",
            "new solar",
            (),
        ),
        (
            "物理课上我们学习了衍射和导电。\n\n电影中部分角色的表演令人难忘。",
            "部分角色",
            "部分角色",
            "certain resonators",
            ("衍射", "导电"),
        ),
        (
            "我玩过鸣潮（Wuthering Waves）。\n\n这部电影里部分角色的表演很出色。",
            "部分角色",
            "部分角色",
            "certain resonators",
            (),
        ),
        (
            "New Solar Inc. opened a factory in Jinzhou, China.\n\n"
            "New Solar Inc. employs 300 people.",
            "New Solar",
            "换日",
            "New Solar",
            ("Jinzhou",),
        ),
        (
            "New Solar Inc. employs 300 people.\n\n"
            "New Solar Inc. opened a factory in Jinzhou, China.",
            "New Solar",
            "换日",
            "New Solar",
            ("Jinzhou",),
        ),
        (
            "JINZHOU APPROVES NEW SOLAR PANELS\n\n"
            "New Solar Inc. won the contract.",
            "NEW SOLAR",
            "换日",
            "New Solar",
            ("Jinzhou",),
        ),
        (
            "New Solar Inc. won the contract.\n\n"
            "JINZHOU APPROVES NEW SOLAR PANELS",
            "New Solar",
            "换日",
            "New Solar",
            ("Jinzhou",),
        ),
    ):
        leak_phrase = cand(
            leak_text,
            surface,
            zh_val,
            f"official_phrase:{zh_val}:{en_val}",
            entity_type="official_phrase",
            en=en_val,
            score=1.8,
            evidence_tier="exact_surface",
        )
        assert (
            prepare_prompt_domain_knowledge_candidates(
                leak_text, (leak_phrase,), locked_surfaces=locked
            )
            == ()
        ), leak_text

    # A title-cased English term ("Tune Concord") or Chinese phrase whose table
    # rendering carries uppercase ("Tune Concord") relaxes across paragraphs
    # only when the segment explicitly names the game.
    guide_text = "Wuthering Waves guide.\n\nUse Tune Concord first."
    tc_phrase = cand(
        guide_text,
        "Tune Concord",
        "恒谐",
        "official_phrase:恒谐:Tune Concord",
        entity_type="official_phrase",
        en="Tune Concord",
        score=2.0,
        evidence_tier="exact_surface",
    )
    assert prepare_prompt_domain_knowledge_candidates(guide_text, (tc_phrase,)) == (
        tc_phrase,
    )
    zh_guide = "鸣潮攻略。\n\n优先触发恒谐。"
    zh_tc_upper = cand(
        zh_guide,
        "恒谐",
        "恒谐",
        "official_phrase:恒谐:Tune Concord",
        entity_type="official_phrase",
        en="Tune Concord",
        score=2.0,
        evidence_tier="exact_surface",
    )
    assert prepare_prompt_domain_knowledge_candidates(zh_guide, (zh_tc_upper,)) == (
        zh_tc_upper,
    )
    zh_tc_lower = cand(
        zh_guide,
        "恒谐",
        "恒谐",
        "official_phrase:恒谐:tune concord",
        entity_type="official_phrase",
        en="tune concord",
        score=2.0,
        evidence_tier="exact_surface",
    )
    assert prepare_prompt_domain_knowledge_candidates(zh_guide, (zh_tc_lower,)) == ()
    zh_possessive = "鸣潮攻略。\n\n先看朝圣船。"
    zh_name = cand(
        zh_possessive,
        "朝圣船",
        "朝圣船",
        "official_phrase:朝圣船:Pilgrim's Sail",
        entity_type="official_phrase",
        en="Pilgrim's Sail",
        score=2.0,
        evidence_tier="exact_surface",
    )
    assert prepare_prompt_domain_knowledge_candidates(zh_possessive, (zh_name,)) == (zh_name,)
    zh_other = "鸣潮攻略。\n\n部分角色无法参加。"
    zh_mixed_case = cand(
        zh_other,
        "部分角色",
        "部分角色",
        "official_phrase:部分角色:certain Resonators",
        entity_type="official_phrase",
        en="certain Resonators",
        score=2.0,
        evidence_tier="exact_surface",
    )
    assert prepare_prompt_domain_knowledge_candidates(zh_other, (zh_mixed_case,)) == ()

    # Cross-game or generic English markers do not authorize prompt candidates,
    # while the standalone query API keeps its original marker behavior.
    for cross_text in (
        "In Genshin Impact, Electro boosts Speed.",
        "In another RPG, my sub-DPS boosts Speed.",
        "Wuthering Heights: Speed is a skill.",
    ):
        cross_speed = cand(cross_text, "Speed", "迅捷", "term:853702")
        assert prepare_prompt_domain_knowledge_candidates(cross_text, (cross_speed,)) == (), cross_text
        assert evaluate_knowledge_admission(cross_text, [cross_speed]).candidates == (cross_speed,), cross_text

    # Cross-game/generic official KB pairs (e.g. Electro, Overclocking, role_tag)
    # keep their own independent admission but never authorize another
    # context-dependent KB candidate, and locked cross-game surfaces match.
    electro_text = "In Genshin Impact, Electro boosts Speed."
    electro_cand = cand(
        electro_text,
        "Electro",
        "导电",
        "element:3",
        entity_type="element",
        en="Electro",
        evidence_tier="exact_surface",
        requires_context=False,
    )
    electro_speed = cand(electro_text, "Speed", "迅捷", "term:853702")
    assert [
        item.entity_id
        for item in prepare_prompt_domain_knowledge_candidates(
            electro_text, (electro_cand, electro_speed)
        )
    ] == ["element:3"]
    assert prepare_prompt_domain_knowledge_candidates(
        electro_text, (electro_speed,), locked_surfaces=("Electro",)
    ) == ()

    overclock_text = "Limbus Company: Overclocking. Counter is a skill."
    overclock_cand = cand(
        overclock_text,
        "Overclocking",
        "超频",
        "term:850073",
        entity_type="term",
        en="Overclocking",
        evidence_tier="exact_surface",
        requires_context=False,
    )
    overclock_counter = cand(overclock_text, "Counter", "反伤")
    assert [
        item.entity_id
        for item in prepare_prompt_domain_knowledge_candidates(
            overclock_text, (overclock_cand, overclock_counter)
        )
    ] == ["term:850073"]

    # WuWa-specific element (Spectro) still authorizes same-paragraph Speed,
    # while two weak _ctx aliases in one paragraph never vouch for each other.
    spectro_text = "Spectro boosts Speed."
    spectro_cand = cand(
        spectro_text,
        "Spectro",
        "衍射",
        "element:5",
        entity_type="element",
        en="Spectro",
        evidence_tier="exact_surface",
        requires_context=False,
    )
    spectro_speed = cand(spectro_text, "Speed", "迅捷", "term:853702")
    assert {
        item.entity_id
        for item in prepare_prompt_domain_knowledge_candidates(
            spectro_text, (spectro_cand, spectro_speed)
        )
    } == {"element:5", "term:853702"}

    weak_pair_text = "Should my sub-DPS hold Rider while the healer runs Sentry for damage reduction?"
    rider = cand(
        weak_pair_text,
        "Rider",
        "燎照之骑",
        "monster:330000020",
        entity_type="monster",
        en="Inferno Rider",
        trust_tier="community_curated",
    )
    sentry = cand(
        weak_pair_text,
        "Sentry",
        "异构武装",
        "monster:330000120",
        entity_type="monster",
        en="Sentry Construct",
        trust_tier="community_curated",
    )
    assert prepare_prompt_domain_knowledge_candidates(
        weak_pair_text, (rider, sentry)
    ) == ()

    # Multi-word descriptive alias grounded in both official name and official
    # gloss passes for itself alongside a same-paragraph combat/role phrase,
    # never authorizing other candidates or accepting broad query markers
    # (e.g. sonata, electro); a truncated title (Last Dance) fails even when
    # its gloss repeats the title.
    turtle_gloss = (
        "This enemy has a higher RES to Glacio DMG. "
        "A torpid snapping turtle in the frozen lake, carrying an ancient bell on its back."
    )

    def turtle_cand(text: str) -> DomainKnowledgeCandidate:
        return cand(
            text,
            "Bell Turtle",
            "鸣钟之龟",
            "monster:340000020",
            entity_type="monster",
            en="Bell-Borne Geochelone",
            trust_tier="community_curated",
            context_gloss=turtle_gloss,
        )

    ns18_text = (
        "Should my sub-DPS hold Heron while the healer runs Bell Turtle for damage reduction?"
    )
    heron_cand = cand(
        ns18_text,
        "Heron",
        "无常凶鹭",
        "monster:330000030",
        entity_type="monster",
        en="Impermanence Heron",
        trust_tier="community_curated",
        context_gloss="Impermanence Heron attacks enemies.",
    )
    assert [
        item.entity_id
        for item in prepare_prompt_domain_knowledge_candidates(
            ns18_text, (heron_cand, turtle_cand(ns18_text))
        )
    ] == ["monster:340000020"]

    turtle_speed_text = "Should my sub-DPS run Bell Turtle and Speed?"
    assert [
        item.entity_id
        for item in prepare_prompt_domain_knowledge_candidates(
            turtle_speed_text,
            (turtle_cand(turtle_speed_text), cand(turtle_speed_text, "Speed", "迅捷", "term:853702")),
        )
    ] == ["monster:340000020"]

    for rejected_turtle_text in (
        "I saw a Bell Turtle at the zoo.",
        "I saw a Bell Turtle at the zoo while listening to a piano sonata.",
        "In Genshin Impact, Electro boosts Bell Turtle.",
        "My sub-DPS is ready.\n\nI saw a Bell Turtle at the zoo.",
    ):
        assert prepare_prompt_domain_knowledge_candidates(
            rejected_turtle_text, (turtle_cand(rejected_turtle_text),)
        ) == (), rejected_turtle_text

    last_dance_text = "Should my sub-DPS run Last Dance?"
    for dance_gloss in (
        "Increases ATK by 12%. Resonance Skill DMG Bonus increases.",
        "The Last Dance increases ATK by 12%.",
    ):
        last_dance = cand(
            last_dance_text,
            "Last Dance",
            "死与舞",
            "weapon:21030016",
            entity_type="weapon",
            en="The Last Dance",
            trust_tier="community_curated",
            context_gloss=dance_gloss,
        )
        assert prepare_prompt_domain_knowledge_candidates(
            last_dance_text, (last_dance,)
        ) == (), dance_gloss

    # Single-newline line splitting isolates non-context plain lines, while
    # blank-line mode keeps intra-paragraph single line breaks together.
    single_nl_source = "Wuthering Waves\nDevelopment\nThe director spoke."
    single_nl_dev = cand(
        single_nl_source,
        "Development",
        "天工",
        "official_phrase:天工:development",
        entity_type="official_phrase",
        en="development",
        score=-1.0,
        evidence_tier="exact_surface",
    )
    assert prepare_prompt_domain_knowledge_candidates(
        single_nl_source, (single_nl_dev,), single_newline_paragraphs=True
    ) == ()
    assert prepare_prompt_domain_knowledge_candidates(
        single_nl_source, (single_nl_dev,), single_newline_paragraphs=False
    ) == (single_nl_dev,)

    # Unconfirmed reference_surfaces never cover an unbacked second occurrence
    # during local validation (only confirmed spans or locks may cover).
    assert prepare_prompt_domain_knowledge_candidates(
        mixed_text,
        (work, mixed_counter),
        reference_surfaces=("Counter Display",),
    ) == (work,)

    # max_candidates is applied after local validation: rejecting a high-score
    # cross-paragraph phrase still leaves budget for a low-score reliable pair.
    budget_text = "Wuthering Waves TermB.\n\nDevelopment"
    high_cross = cand(
        budget_text,
        "Development",
        "天工",
        "official_phrase:天工:development",
        entity_type="official_phrase",
        en="development",
        score=100.0,
        evidence_tier="exact_surface",
    )
    low_reliable = cand(
        budget_text,
        "TermB",
        "乙",
        "element:low",
        en="TermB",
        score=0.01,
        evidence_tier="exact_surface",
        requires_context=False,
    )
    assert [
        item.entity_id
        for item in prepare_prompt_domain_knowledge_candidates(
            budget_text, (high_cross, low_reliable), max_candidates=1
        )
    ] == ["element:low"]


def test_partial_surface_word_boundary_handles_casefold_expansion_and_cjk_adjacent_latin(tmp_path: Path):
    kb_path, rev = _create_kb(
        tmp_path,
        "casefold_cjk_boundary_kb.db",
        [
            _ent("weapon:gross_blade", "weapon", "大刃", "Groß Blade", sid="9101"),
            _ent("weapon:cjk_blade", "weapon", "中文Blade测试", "CjkBladeTerm", sid="9102"),
            _ent("weapon:latin_mid_blade", "weapon", "子串剑", "fooBladebar", sid="9103"),
        ],
        rev="d" * 64,
    )

    with KnowledgeBaseReader(kb_path, expected_terms_db_revision=rev) as reader:
        by_id = {c.entity_id: c for c in reader.query("看看Blade效果")}
        assert by_id["weapon:gross_blade"].surface_coverage == pytest.approx(5 / 11)
        assert by_id["weapon:gross_blade"].lock_eligible is False
        assert by_id["weapon:cjk_blade"].surface_coverage == pytest.approx(5 / 9)
        assert by_id["weapon:cjk_blade"].lock_eligible is False
        assert "weapon:latin_mid_blade" not in by_id


def _span_of(text: str, needle: str) -> tuple[int, int]:
    start = text.index(needle)
    return start, start + len(needle)


def _partial_surface_candidate(
    surface: str,
    *,
    entity_id: str,
    zh: str = "占位",
    matched_source_spans: tuple[tuple[int, int], ...] = (),
    matched_probe_count: int = 1,
    graph_anchor_count: int = 0,
) -> DomainKnowledgeCandidate:
    return _cand(
        entity_id, surface, zh=zh, en=surface, entity_type="term", retrieval_channel="fts5_trigram",
        score=0.02, matched_source_spans=matched_source_spans, evidence_tier="partial_surface",
        raw_bm25=-7.5, surface_coverage=0.5, matched_char_len=5,
        matched_probe_count=matched_probe_count, graph_anchor_count=graph_anchor_count,
    )


def test_one_word_of_a_longer_proper_noun_phrase_injects_no_neighbor_entities(tmp_path: Path):
    """``Heart`` inside ``Simulacrum of the Heart`` must not reach other titles."""
    kb_path, rev = _create_kb(
        tmp_path,
        "proper_noun_phrase_kb.db",
        [
            _ent("term:heartpour", "term", "饮心", "Heartpour", src="BinData/knowledge/story.json", sid="9301"),
            _ent("term:qin_heart", "term", "琴心", "Qin Heart", src="BinData/knowledge/story.json", sid="9302"),
            _ent("term:heart_realm", "term", "心域", "Heart Realm", src="BinData/knowledge/story.json", sid="9303"),
            _ent("term:simulacrum_nexus", "term", "拟像中枢", "Simulacrum Nexus", src="BinData/knowledge/story.json", sid="9304"),
        ],
        rev="e" * 64,
    )
    paragraph = (
        "Version 3.7 opens the Simulacrum of the Heart, a new chapter deep in the "
        "Simulacrum Nexus. Resonators who clear it earn Echo drops during the Waking Moon Festival."
    )

    with KnowledgeBaseReader(kb_path, expected_terms_db_revision=rev) as reader:
        hits = {c.entity_id: c for c in reader.query(paragraph)}

    assert {"term:heartpour", "term:qin_heart", "term:heart_realm"}.isdisjoint(hits), hits
    assert "term:simulacrum_nexus" in hits
    assert all(candidate.lock_eligible is False for candidate in hits.values())


def test_multi_word_and_graph_anchored_partial_recall_survive(tmp_path: Path):
    """The tighter shapes must leave genuine partial recall alone."""
    kb_path, rev = _create_kb(
        tmp_path,
        "partial_recall_kb.db",
        [
            _ent("term:order_deep_acolyte", "term", "深海侍祭之令", "Order of the Deep Acolyte", src="BinData/knowledge/story.json", sid="9402"),
            _ent("term:qin_heart", "term", "琴心", "Qin Heart", src="BinData/knowledge/story.json", sid="9404"),
            _ent("term:heart_realm", "term", "心域", "Heart Realm", src="BinData/knowledge/story.json", sid="9405"),
        ],
        rev="f" * 64,
        relations=[
            RelationSpec("term:qin_heart", "related_to", "term:heart_realm", "BinData/knowledge/story.json", "rel:qin_heart"),
            RelationSpec("term:heart_realm", "related_to", "term:qin_heart", "BinData/knowledge/story.json", "rel:heart_realm"),
        ],
    )

    with KnowledgeBaseReader(kb_path, expected_terms_db_revision=rev) as reader:
        partial_hits = {c.entity_id: c for c in reader.query("Order of the Deep")}
        assert partial_hits["term:order_deep_acolyte"].evidence_tier == "partial_surface"
        assert partial_hits["term:order_deep_acolyte"].matched_probe_count >= 2
        assert partial_hits["term:order_deep_acolyte"].raw_bm25 is not None

        anchored = {
            c.entity_id: c
            for c in reader.query("The Heart Realm anomalies returned, and the Simulacrum of the Heart is next.")
        }
        assert "term:heart_realm" in anchored
        assert anchored["term:qin_heart"].graph_anchor_count >= 1
        assert anchored["term:qin_heart"].lock_eligible is False


def test_isolated_single_token_partial_mismatch_needs_all_four_conditions():
    """The rejection shape is structural, not a word list."""
    from wuwaterm.domain_knowledge import (
        _is_isolated_single_token_partial_mismatch,
        evaluate_knowledge_admission,
    )

    chapter = "The Simulacrum of the Heart chapter is open."
    cases = [
        (chapter, "Qin Heart", "term:qin_heart", "Heart", True, {}),
        (chapter, "Qin Heart", "term:qin_heart", "Heart", False, {"graph_anchor_count": 1}),
        (chapter, "Qin Heart", "term:qin_heart", "Heart", False, {"matched_probe_count": 2}),
        (chapter, "Heartpour", "term:heartpour", "Heart", False, {}),
        ("Qin Heart trial began.", "Qin Heart", "term:qin_heart", "Heart", False, {}),
        ("We finally reached the Heart.", "Qin Heart", "term:qin_heart", "Heart", False, {}),
        ("The Heart is open.", "Qin Heart", "term:qin_heart", "Heart", False, {}),
        ("今天 Rover 去打副本拿到 Heart 道具。", "Qin Heart", "term:qin_heart", "Heart", False, {}),
        ("Search the Order of the Deep for clues.", "Order of the Deep Acolyte", "term:order_deep_acolyte", "Order of the Deep", False, {}),
        ("Ancient Blade boost now", "Blade Relic", "weapon:9991", "Blade", False, {}),
    ]
    for text, surface, entity_id, needle, expected, extra in cases:
        assert (
            _is_isolated_single_token_partial_mismatch(
                text, _partial_surface_candidate(surface, entity_id=entity_id, **extra), [_span_of(text, needle)]
            )
            is expected
        ), (text, surface, extra)

    admission = evaluate_knowledge_admission(
        chapter,
        [_partial_surface_candidate("Qin Heart", entity_id="term:qin_heart", matched_source_spans=(_span_of(chapter, "Heart"),))],
        reference_surfaces=("Resonator",),
    )
    assert admission.abstained is True and admission.decision_reason == "below_evidence_threshold"


def test_curated_aliases_structural_derivations_and_context_disambiguation(
    tmp_path: Path,
):
    from wuwaterm.knowledge_builder import (
        CuratedAliasEntry,
        enforce_alias_domain_context_kind,
        load_curated_aliases,
    )

    # 1. Auto _ctx enforcement catches single CJK, ordinary CJK, <=3 Latin, ordinary EN.
    for surface, kind, expected in (
        ("椿", "community_nickname", "community_nickname_ctx"),
        ("船长", "community_nickname", "community_nickname_ctx"),
        ("SK", "community_abbrev", "community_abbrev_ctx"),
        ("Calculator", "community_nickname", "community_nickname_ctx"),
        ("Carte", "community_abbrev", "community_abbrev_ctx"),
        ("岸宝", "community_nickname", "community_nickname"),
    ):
        assert enforce_alias_domain_context_kind(surface, kind) == expected

    # Packaged curated_aliases.json loads cleanly with valid entries.
    packaged = load_curated_aliases()
    assert len(packaged) >= 200
    assert any(e.entity_id == "resonator:1505" and e.alias_surface == "岸宝" for e in packaged)
    assert not any(e.entity_id == "weapon:21050024" and e.alias_surface == "变奏" for e in packaged)
    assert any(
        e.entity_id == "resonator:1409" and e.alias_surface == "Carte"
        and e.alias_kind == "community_abbrev_ctx" and e.requires_domain_context is True
        for e in packaged
    )

    # 2. Build a synthetic WutheringData exercising RoleType==1 vs RoleType==2,
    # phantomfettergroup 2pc/5pc, 4-char weapon derivation, and curated alias guards.
    root = tmp_path / "wd_pr3"
    bin_root = root / "BinData"
    _write_json(bin_root / "element_info" / "elementinfo.json", [
        {"Id": 1, "Name": "Elem_1", "Describe": "Elem_1_Desc"},
        {"Id": 5, "Name": "Elem_5", "Describe": "Elem_5_Desc"},
    ])
    _write_json(bin_root / "role" / "roleinfo.json", [
        {"Id": 1505, "RoleType": 1, "Name": "Role_1505_Name", "NickName": "", "Introduction": "Role_1505_Intro", "ElementId": 5, "Tag": [], "PartyId": 0, "InitWeaponItemId": 0},
        {"Id": 5099, "RoleType": 2, "Name": "Role_1505_Name", "NickName": "Elem_1", "Introduction": "Role_1505_Intro", "ElementId": 5, "Tag": [], "PartyId": 0, "InitWeaponItemId": 0},
    ])
    _write_json(bin_root / "weapon" / "weaponconf.json", [
        {"ItemId": 21050036, "WeaponName": "W_21050036_Name", "ResonId": 21050036, "Desc": "W_21050036_Desc", "BgDescription": ""},
        {"ItemId": 21020015, "WeaponName": "W_21020015_Name", "ResonId": 21020015, "Desc": "W_21020015_Desc", "BgDescription": ""},
    ])
    _write_json(bin_root / "phantom" / "phantomfetter.json", [
        {"Id": 102, "Name": "PF_102_Name", "EffectDescription": "PF_102_Desc", "SimplyEffectDesc": ""},
        {"Id": 105, "Name": "PF_102_Name", "EffectDescription": "PF_105_Desc", "SimplyEffectDesc": ""},
    ])
    _write_json(bin_root / "phantom" / "phantomfettergroup.json", [
        {"Id": 10, "FetterMap": [{"Key": 2, "Value": 102}, {"Key": 5, "Value": 105}], "FetterGroupName": "PF_102_Name"},
    ])
    _write_json(bin_root / "monster_Info" / "monsterinfo.json", [
        {"Id": 340000120, "Name": "M_340000120_Name", "ElementIdArray": [], "DiscoveredDes": "M_340000120_Desc", "UndiscoveredDes": "", "PerchId": []},
    ])
    zh_entries = {
        "Elem_1": "冷凝",
        "Elem_1_Desc": "冷凝属性伤害。",
        "Elem_5": "衍射",
        "Elem_5_Desc": "衍射属性伤害。",
        "Role_1505_Name": "守岸人",
        "Role_1505_Intro": "黑海岸守岸人共鸣者。",
        "W_21050036_Name": "星序协响",
        "W_21050036_Desc": "提升共鸣效率的五星音感仪。",
        "W_21020015_Name": "千古洑流",
        "W_21020015_Desc": "提升暴击率的五星迅刀。",
        "PF_102_Name": "凌冽决断之心",
        "PF_102_Desc": "冷凝伤害提升10%。",
        "PF_105_Desc": "施放共鸣技能后冷凝伤害大幅提升。",
        "M_340000120_Name": "芙露德莉斯",
        "M_340000120_Desc": "高难强敌。",
    }
    en_entries = {
        "Elem_1": "Glacio",
        "Elem_1_Desc": "Glacio DMG.",
        "Elem_5": "Spectro",
        "Elem_5_Desc": "Spectro DMG.",
        "Role_1505_Name": "Shorekeeper",
        "Role_1505_Intro": "Guardian of the Black Shores.",
        "W_21050036_Name": "Stellar Symphony",
        "W_21050036_Desc": "5-star rectifier boosting Energy Regen.",
        "W_21020015_Name": "Emerald of Genesis",
        "W_21020015_Desc": "5-star sword boosting Crit Rate.",
        "PF_102_Name": "Frosty Resolve",
        "PF_102_Desc": "Glacio DMG +10%.",
        "PF_105_Desc": "Casting Resonance Skill boosts Glacio DMG.",
        "M_340000120_Name": "Fleurdelys",
        "M_340000120_Desc": "Formidable boss.",
    }
    _write_json(
        root / "Textmaps" / "zh-Hans" / "multi_text" / "MultiText.json",
        [{"Id": k, "Content": v} for k, v in zh_entries.items()],
    )
    _write_json(
        root / "Textmaps" / "en" / "multi_text" / "MultiText.json",
        [{"Id": k, "Content": v} for k, v in en_entries.items()],
    )

    custom_curated = (
        CuratedAliasEntry("resonator:1505", "SK", "en", "community_abbrev", False, "test", ""),
        CuratedAliasEntry("resonator:1505", "岸宝", "zh", "community_nickname", False, "test", ""),
        CuratedAliasEntry("resonator:1505", "Carte", "en", "community_abbrev", False, "test", ""),
        CuratedAliasEntry("monster:340000120", "Fallacy", "en", "community_abbrev", False, "test", ""),
        # Shared ambiguous alias across resonator and monster for type-cue disambiguation:
        CuratedAliasEntry("resonator:1505", "星灵", "zh", "community_nickname", False, "test", ""),
        CuratedAliasEntry("monster:340000120", "星灵", "zh", "community_nickname", False, "test", ""),
        # Non-playable RoleType==2 clone MUST be skipped:
        CuratedAliasEntry("resonator:5099", "克隆体别名", "zh", "community_nickname", False, "test", ""),
        # Missing entity ID MUST be skipped safely and counted:
        CuratedAliasEntry("resonator:999999", "不存在角色", "zh", "community_nickname", False, "test", ""),
    )
    extract_stats: dict[str, int] = {}
    entities, aliases, contexts, relations = extract_knowledge_records(
        root, curated_aliases=custom_curated, stats_out=extract_stats
    )
    assert extract_stats["curated_aliases"] == 6
    assert extract_stats["skipped_curated_aliases"] == 2
    assert not any(a.entity_id == "resonator:5099" for a in aliases)
    assert [c.entity_id for c in contexts if c.text_key == "Role_1505_Intro"] == ["resonator:1505"]
    assert not any(r.src_entity_id == "resonator:5099" for r in relations)

    kb_path = tmp_path / "pr3_kb.db"
    rev = "e" * 64
    build_stats = create_knowledge_database(
        kb_path,
        entities=entities,
        aliases=aliases,
        contexts=contexts,
        relations=relations,
        terms_db_revision=rev,
        source_provenance=_provenance(),
        skipped_curated_aliases=extract_stats["skipped_curated_aliases"],
    )
    assert build_stats.curated_aliases == 6
    assert build_stats.skipped_curated_aliases == 2
    verify_knowledge_database(kb_path, expected_terms_db_revision=rev)

    with closing(sqlite3.connect(kb_path)) as conn:
        # RoleType==1 gets official_authoritative, RoleType==2 gets official_derived.
        role_tiers = dict(
            conn.execute(
                "SELECT entity_id, trust_tier FROM kb_entities WHERE entity_type = 'resonator'"
            ).fetchall()
        )
        assert role_tiers == {
            "resonator:1505": "official_authoritative",
            "resonator:5099": "official_derived",
        }

        # same_sonata_group edge links 2pc -> 5pc.
        sonata_rels = conn.execute(
            "SELECT src_entity_id, dst_entity_id FROM kb_relations "
            "WHERE relation_type = 'same_sonata_group'"
        ).fetchall()
        assert sonata_rels == [("sonata_fetter:102", "sonata_fetter:105")]

        # Derived & curated aliases obey trust_tier, lock_eligible=0, and auto _ctx.
        alias_map = {
            (str(r[0]), str(r[1])): (str(r[2]), str(r[3]), int(r[4]))
            for r in conn.execute(
                "SELECT entity_id, alias_surface, alias_kind, trust_tier, lock_eligible "
                "FROM kb_aliases"
            )
        }
        assert alias_map[("resonator:1505", "SK")] == (
            "community_abbrev_ctx",
            "community_curated",
            0,
        )
        assert alias_map[("resonator:1505", "岸宝")] == (
            "community_nickname",
            "community_curated",
            0,
        )
        assert ("resonator:5099", "克隆体别名") not in alias_map
        assert alias_map[("sonata_fetter:102", "凌冽套")] == (
            "derived_sonata_short",
            "official_derived",
            0,
        )
        assert alias_map[("weapon:21050036", "星序")] == (
            "derived_short_ctx",
            "official_derived",
            0,
        )
        # 千古 is an ordinary CJK word in cjk_words.txt and must NOT be auto-derived.
        assert ("weapon:21020015", "千古") not in alias_map

        # community_curated and *_ctx aliases must NEVER enter kb_fts_trigram or kb_short_ngrams.
        fts_surfaces = {
            (str(r[0]), str(r[1]))
            for r in conn.execute("SELECT entity_id, surface FROM kb_fts_trigram")
        }
        short_surfaces = {
            (str(r[0]), str(r[1]))
            for r in conn.execute("SELECT entity_id, surface FROM kb_short_ngrams")
        }
        assert ("resonator:1505", "SK") not in short_surfaces
        assert ("resonator:1505", "岸宝") not in short_surfaces
        assert ("weapon:21050036", "星序") not in short_surfaces
        assert ("resonator:1505", "Carte") not in fts_surfaces
        assert ("monster:340000120", "Fallacy") not in fts_surfaces
        assert ("sonata_fetter:102", "凌冽套") in fts_surfaces

    with KnowledgeBaseReader(kb_path, expected_terms_db_revision=rev) as reader:
        # Auto-_ctx & index exclusion protect everyday English/Chinese sentences.
        for everyday_sentence in (
            "My SK Hynix drive works great.",
            "Fall leaves are turning orange.",
            "Carte blanche was given to the committee.",
        ):
            everyday_out = reader.query_with_evidence(
                everyday_sentence, include_decision=True
            )
            assert everyday_out.hits == (), (everyday_sentence, everyday_out)
            assert everyday_out.abstained is True, (everyday_sentence, everyday_out)

        everyday_weapon = reader.query_with_evidence(
            "天文观测记录了星序排列规律。", include_decision=True
        )
        assert everyday_weapon.hits == ()
        assert everyday_weapon.abstained is True

        # With domain context, SK and 星序 recall cleanly, and RoleType==1 beats RoleType==2.
        sk_game = reader.query("Is SK worth equipping with a rectifier?")
        assert any(c.entity_id == "resonator:1505" for c in sk_game), sk_game
        assert not any(c.entity_id == "resonator:5099" for c in sk_game), sk_game

        weapon_game = reader.query("岸宝带专卫星序好用吗？")
        assert {c.entity_id for c in weapon_game} >= {"resonator:1505", "weapon:21050036"}

        # 2pc vs 5pc sonata context disambiguation.
        two_pc = reader.query("凌冽套二件套效果")
        assert any(c.entity_id == "sonata_fetter:102" for c in two_pc), two_pc
        five_pc = reader.query("凌冽套五件套效果")
        assert any(c.entity_id == "sonata_fetter:105" for c in five_pc), five_pc
        default_set = reader.query("凌冽套强度怎么样")
        assert any(c.entity_id == "sonata_fetter:105" for c in default_set), default_set

        # Entity-type cue disambiguation between resonator and monster sharing an alias.
        as_resonator = reader.query("星灵当主C角色怎么配队？")
        assert as_resonator[0].entity_id == "resonator:1505", as_resonator
        as_boss = reader.query("星灵这个声骸Boss怎么打？")
        assert as_boss[0].entity_id == "monster:340000120", as_boss


def test_curated_aliases_v38_resonator_abbrevs_reach_builder_and_sonata_shorts_are_derived(tmp_path: Path):
    from wuwaterm.knowledge_builder import extract_knowledge_records, load_curated_aliases

    packaged = load_curated_aliases()
    pairs = {(e.entity_id, e.alias_surface) for e in packaged}
    assert len(pairs) == len(packaged)
    # Only the five resonator abbreviations are curated; sonata ``套`` shorts
    # are the builder's structural derivation, never a second curated copy.
    for entity_id, surface in (
        ("resonator:1109", "洛瑟"),
        ("resonator:1210", "爱弥"),
        ("resonator:1211", "达妮"),
        ("resonator:1308", "丽贝"),
        ("resonator:1412", "西格"),
    ):
        assert (entity_id, surface) in pairs
    assert not any(
        e.entity_id.startswith("sonata_fetter:")
        and e.provenance.endswith(":wutheringwaves-v3.8")
        for e in packaged
    )
    import re as _re

    assert all(_re.fullmatch(r"[a-z_]+:[0-9]+", e.entity_id) for e in packaged if e.entity_id.split(":")[0] in {"resonator", "sonata_fetter"})

    # Actual build surface: curated resonator abbrevs land as
    # community_curated, the sonata short lands via official derivation.
    root = tmp_path / "wd_v38"
    bin_root = root / "BinData"
    _write_json(bin_root / "role" / "roleinfo.json", [
        {"Id": 1109, "RoleType": 1, "Name": "Role_1109_Name", "NickName": "", "Introduction": "", "ElementId": 1, "Tag": [], "PartyId": 0, "InitWeaponItemId": 0},
    ])
    # Hypothetical update: two different sets now share a prefix and a
    # third set's generated short name is another entity's official name.
    names = {
        352: ("冥途夜行之灯", "Lamp of Nether Road"),
        401: ("星河长明", "Starlit River"),
        402: ("星河远渡", "Star Crossing"),
        403: ("云海之上", "Above the Clouds"),
        404: ("云海套", "Cloud Set"),
    }
    _write_json(bin_root / "phantom" / "phantomfetter.json", [
        {"Id": i, "Name": f"PF_{i}_Name", "EffectDescription": "", "SimplyEffectDesc": ""}
        for i in names
    ])
    zh_entries = {"Role_1109_Name": "洛瑟菈", **{f"PF_{i}_Name": v[0] for i, v in names.items()}}
    en_entries = {"Role_1109_Name": "Lucilla", **{f"PF_{i}_Name": v[1] for i, v in names.items()}}
    _write_json(root / "Textmaps" / "zh-Hans" / "multi_text" / "MultiText.json", [{"Id": k, "Content": v} for k, v in zh_entries.items()])
    _write_json(root / "Textmaps" / "en" / "multi_text" / "MultiText.json", [{"Id": k, "Content": v} for k, v in en_entries.items()])
    _entities, aliases, _contexts, _relations = extract_knowledge_records(root, curated_aliases=packaged)
    by_pair = {(a.entity_id, a.alias_surface): a for a in aliases}
    assert by_pair[("resonator:1109", "洛瑟")].trust_tier == "community_curated"
    assert by_pair[("sonata_fetter:352", "冥途套")].trust_tier == "official_derived"
    assert ("sonata_fetter:403", "云海套") not in by_pair
    assert not any(surface == "星河套" for _, surface in by_pair)


def test_builder_drops_nickname_colliding_with_another_entity_canonical_name(tmp_path: Path):
    from wuwaterm.knowledge_builder import extract_knowledge_records

    root = tmp_path / "wd_nick_guard"
    bin_root = root / "BinData"
    _write_json(bin_root / "role" / "roleinfo.json", [
        {"Id": 1107, "RoleType": 1, "Name": "Role_1107_Name", "NickName": "Role_1107_NickName", "Introduction": "", "ElementId": 1, "Tag": [], "PartyId": 0, "InitWeaponItemId": 0},
        {"Id": 1110, "RoleType": 1, "Name": "Role_1110_Name", "NickName": "Role_1107_NickName", "Introduction": "", "ElementId": 1, "Tag": [], "PartyId": 0, "InitWeaponItemId": 0},
        {"Id": 1505, "RoleType": 1, "Name": "Role_1505_Name", "NickName": "Role_1505_NickName", "Introduction": "", "ElementId": 1, "Tag": [], "PartyId": 0, "InitWeaponItemId": 0},
    ])
    zh_entries = {
        "Role_1107_Name": "珂莱塔", "Role_1107_NickName": "珂莱塔",
        "Role_1110_Name": "穗穗", "Role_1505_Name": "守岸人", "Role_1505_NickName": "岸宝",
    }
    en_entries = {
        "Role_1107_Name": "Carlotta", "Role_1107_NickName": "Carlotta",
        "Role_1110_Name": "Suisui", "Role_1505_Name": "Shorekeeper", "Role_1505_NickName": "Shorey",
    }
    _write_json(root / "Textmaps" / "zh-Hans" / "multi_text" / "MultiText.json", [{"Id": k, "Content": v} for k, v in zh_entries.items()])
    _write_json(root / "Textmaps" / "en" / "multi_text" / "MultiText.json", [{"Id": k, "Content": v} for k, v in en_entries.items()])
    stats: dict[str, int] = {}
    _entities, aliases, _contexts, _relations = extract_knowledge_records(
        root, curated_aliases=(), stats_out=stats
    )
    surfaces = {(a.entity_id, a.alias_surface) for a in aliases if a.alias_kind == "nickname"}
    # Upstream pointed 1110's NickName at 1107's text: never hang 珂莱塔/Carlotta on 1110.
    assert ("resonator:1110", "珂莱塔") not in surfaces
    assert ("resonator:1110", "Carlotta") not in surfaces
    assert stats.get("skipped_nickname_collisions", 0) >= 1
    # A genuine nickname that collides with nobody is kept.
    assert ("resonator:1505", "岸宝") in surfaces


def test_prose_translation_admits_real_multiword_and_cjk_partial_hits(tmp_path: Path):
    from wuwaterm.domain_knowledge import prepare_prompt_domain_knowledge_candidates

    kb_path, rev = _create_kb(
        tmp_path,
        "prose_real_hits_kb.db",
        [
            _ent("event:waking_moon", "event", "朝月会", "Waking Moon Festival", src="BinData/activity/activity.json", sid="1"),
            _ent("area:simulacrum_nexus", "area", "梦枢天罗", "Simulacrum Nexus of Mengzhou", src="BinData/area/area.json", sid="2"),
            _ent("echo:skywatch", "echo", "异相·巡霄枪卫", "Phantom: Skywatch Lancer", src="BinData/phantom/phantom.json", sid="3"),
            _ent("echo:smolder", "echo", "异相·不熄猎手", "Phantom: Smolder", src="BinData/phantom/phantom.json", sid="4"),
            _ent("weapon:training_rectifier", "weapon", "教学音感仪", "Training Rectifier", sid="5"),
        ],
        rev="a" * 64,
    )

    with KnowledgeBaseReader(kb_path, expected_terms_db_revision=rev) as reader:
        waking = reader.query("[Gifts of Waking Moon] 7-Day Login Event", prose_translation=True)
        assert [c.entity_id for c in waking] == ["event:waking_moon"]

        nexus = reader.query("New Tacet Discord Nest: Simulacrum Nexus Tacet Discord Nest", prose_translation=True)
        assert [c.entity_id for c in nexus] == ["area:simulacrum_nexus"]

        # Head word "Phantom" is locked, so uncovered_spans holds only "Smolder" /
        # "Skywatch Lancer"; counting on matched_source_spans preserves both.
        phantom_line = "Phantom Echoes: Phantom - Skywatch Lancer, Phantom - Smolder"
        phantoms = reader.query(phantom_line, locked_surfaces=("Phantom",), prose_translation=True)
        assert {c.entity_id for c in phantoms} == {"echo:skywatch", "echo:smolder"}

        zh_hits = reader.query("5星共鸣者「心」(导电 | 音感仪)", prose_translation=True)
        assert [c.entity_id for c in zh_hits] == ["weapon:training_rectifier"]

    # Render-time prompt gate also enforces the same matched_source_spans count.
    smolder_cand = _partial_surface_candidate(
        "Phantom: Smolder",
        entity_id="echo:smolder",
        zh="异相·不熄猎手",
        matched_source_spans=(_span_of(phantom_line, "Phantom"), _span_of(phantom_line, "Smolder")),
        matched_probe_count=2,
    )
    # The retrieval path above admits the partial hit; the translation-prompt
    # gate is exact-only, so this partial_surface candidate is not injected.
    assert prepare_prompt_domain_knowledge_candidates(
        phantom_line, [smolder_cand], locked_surfaces=("Phantom",)
    ) == ()


def test_prose_translation_rejects_single_capitalized_and_lowercase_partial_noise(tmp_path: Path):
    from wuwaterm.domain_knowledge import prepare_prompt_domain_knowledge_candidates

    kb_path, rev = _create_kb(
        tmp_path,
        "prose_noise_hits_kb.db",
        [
            _ent("term:tethys_system", "term", "泰缇斯", "Tethys System", src="BinData/Term/termconfig.json", sid="1"),
            _ent("area:vernal_screen", "area", "翠落画屏", "Vernal Screen", src="BinData/area/area.json", sid="2"),
            _ent("term:weapon_dmg", "term", "武器伤害", "Weapon DMG", src="BinData/Term/termconfig.json", sid="3"),
            _ent("weapon:tyro_rectifier", "weapon", "原初音感仪·听浪", "Tyro Rectifier", sid="4"),
            _ent("area:heart_of_appearance", "area", "相心域", "Heart of Appearance", src="BinData/area/area.json", sid="5"),
            _ent("lore:beyond_the_cycle", "lore", "终始之外", "Beyond the Cycle", src="BinData/lore/lore.json", sid="6"),
        ],
        rev="b" * 64,
    )

    noise_cases = (
        "Android: [System] Android 7.0 or later",
        "PS5: Open the home screen > Select Wuthering Waves",
        "5-Star Weapon: Unspoken Rue (Sword)",
        "5-Star Resonator: Hsin (Electro/Rectifier)",
        "Sanhua's Appearance",
        "Beyond the Waves: Featured Exploration Event",
    )
    with KnowledgeBaseReader(kb_path, expected_terms_db_revision=rev) as reader:
        for text in noise_cases:
            assert reader.query(text, prose_translation=True) == (), (text,)

    # Direct render-time gate check for all four noise shapes + stopword-only second token.
    rect_line = "5-Star Resonator: Hsin (Electro/Rectifier)"
    weapon_line = "5-Star Weapon: Unspoken Rue (Sword)"
    beyond_line = "Beyond the Waves: Featured Exploration Event"
    direct_noise = (
        ("Android: [System] Android 7.0 or later", "Tethys System", "term:tethys_system", (_span_of("Android: [System] Android 7.0 or later", "System"),)),
        ("PS5: Open the home screen > Select Wuthering Waves", "Vernal Screen", "area:vernal_screen", (_span_of("PS5: Open the home screen > Select Wuthering Waves", "screen"),)),
        (weapon_line, "Weapon DMG", "term:weapon_dmg", (_span_of(weapon_line, "Weapon"),)),
        (rect_line, "Tyro Rectifier", "weapon:tyro_rectifier", (_span_of(rect_line, "Rectifier"),)),
        (beyond_line, "Beyond the Cycle", "lore:beyond_the_cycle", (_span_of(beyond_line, "Beyond"), _span_of(beyond_line, "Beyond the"))),
    )
    for text, surf, eid, spans in direct_noise:
        cand = _partial_surface_candidate(surf, entity_id=eid, matched_source_spans=spans, matched_probe_count=len(spans))
        assert prepare_prompt_domain_knowledge_candidates(text, [cand]) == (), (text, surf)


def test_short_queries_and_term_lookup_keep_existing_results(tmp_path: Path):
    from wuwaterm.domain_knowledge import prepare_prompt_domain_knowledge_candidates

    kb_path, rev = _create_kb(
        tmp_path,
        "short_queries_kb.db",
        [
            _ent("sonata_fetter:14", "sonata_fetter", "隐世回光", "Rejuvenating Glow", src="BinData/phantom/phantomfetter.json", sid="14"),
            _ent("weapon_reson:21040023", "weapon_passive", "愈合", "Rejuvinate", sid="21040023"),
            _ent("term:850072", "term", "声痕", "Tacet Mark", src="BinData/Term/termconfig.json", sid="850072"),
            _ent("term:850078", "term", "无音区", "Tacet Field", src="BinData/Term/termconfig.json", sid="850078"),
            _ent("area:1301", "area", "原点科考站", "Tower of Adversity", src="BinData/area/area.json", sid="1301"),
        ],
        rev="c" * 64,
        aliases=[AliasSpec("area:1301", "深塔", "zh", "community_nickname")],
    )

    with KnowledgeBaseReader(kb_path, expected_terms_db_revision=rev) as reader:
        expected = {
            "Rejuv": {"weapon_reson:21040023"},
            "Rejuvenating": {"sonata_fetter:14"},
            "Tacet": {"term:850072", "term:850078"},
            "深塔": {"area:1301"},
        }
        # Exact surface/alias evidence survives the translation-prompt gate; a
        # short partial query keeps its retrieval hits but is not injected.
        expected_prompt = {
            "Rejuv": set(),
            "Rejuvenating": set(),
            "Tacet": set(),
            "深塔": {"area:1301"},
        }
        for query_text, expected_ids in expected.items():
            lookup_hits = reader.query_with_evidence(query_text)
            prose_path_hits = reader.query(query_text, prose_translation=True)
            assert {h.entity_id for h in lookup_hits} == expected_ids, query_text
            assert {c.entity_id for c in prose_path_hits} == expected_ids, query_text
            re_gated = prepare_prompt_domain_knowledge_candidates(query_text, prose_path_hits)
            assert {c.entity_id for c in re_gated} == expected_prompt[query_text], query_text


def test_tower_of_adversity_acronym_never_names_the_map_area(tmp_path: Path):
    from wuwaterm.knowledge_builder import load_curated_aliases

    # ``ToA`` is the gameplay abbreviation of 逆境深塔, not a name of the map
    # area 原点科考站 that Area.json calls Tower of Adversity. An ``en`` alias on
    # area:1301 made en->zh inject the map's Chinese name for the gameplay.
    packaged = load_curated_aliases()
    assert not any(e.alias_surface.casefold() == "toa" for e in packaged)
    area_aliases = [e for e in packaged if e.entity_id == "area:1301"]
    assert {e.alias_surface for e in area_aliases} == {"深塔", "逆境深塔"}
    assert all(e.lang == "zh" for e in area_aliases)

    kb_path, rev = _create_kb(
        tmp_path,
        "tower_of_adversity_kb.db",
        [
            _ent("area:1301", "area", "原点科考站", "Tower of Adversity", src="BinData/area/area.json", sid="1301"),
        ],
        rev="e" * 64,
        aliases=[
            AliasSpec(e.entity_id, e.alias_surface, e.lang, e.alias_kind)
            for e in area_aliases
        ],
    )
    with KnowledgeBaseReader(kb_path, expected_terms_db_revision=rev) as reader:
        assert reader.query_with_evidence("ToA") == ()
        assert reader.query("ToA", prose_translation=True) == ()
        # The Chinese gameplay names still resolve for the zh->en direction.
        assert {h.entity_id for h in reader.query_with_evidence("逆境深塔")} == {"area:1301"}
        assert {h.entity_id for h in reader.query_with_evidence("深塔")} == {"area:1301"}


def test_prose_translation_rejects_gloss_only_candidates(tmp_path: Path):
    from wuwaterm.domain_knowledge import (
        evaluate_knowledge_admission,
        prepare_prompt_domain_knowledge_candidates,
    )

    kb_path, rev = _create_kb(
        tmp_path,
        "prose_gloss_kb.db",
        [
            _ent("lore:blazing_valor", "lore", "炽盛决意", "Blazing Valor", src="BinData/lore.json", sid="1", gloss="Once the following Resonator enters battle, grant bonus."),
            _ent("skill:tianluo_fox", "skill", "天罗狐影", "Nexus Fox Shadow", src="BinData/skill.json", sid="2", gloss="梦枢天罗区域的狐影机关说明。"),
            # BM25 weights a rare probe only against a corpus of realistic size.
            *(
                _ent(f"area:{n}", "area", f"地区{n}", f"Area {n}", src="BinData/area.json", sid=str(n), gloss="Misty island of ancient ruins.")
                for n in range(100, 220)
            ),
        ],
        rev="d" * 64,
    )

    en_prose = "Once the maintenance begins, apply the following Resonator steps."
    zh_prose = "「梦枢天罗」区域的神秘机关说明。"
    with KnowledgeBaseReader(kb_path, expected_terms_db_revision=rev) as reader:
        # Standalone /v1/knowledge/query lookup still returns gloss hits.
        assert [h.entity_id for h in reader.query_with_evidence(en_prose)] == ["lore:blazing_valor"]
        assert [h.entity_id for h in reader.query_with_evidence(zh_prose)] == ["skill:tianluo_fox"]
        # Prose translation path drops gloss-only hits in both directions.
        assert reader.query(en_prose, prose_translation=True) == ()
        assert reader.query(zh_prose, prose_translation=True) == ()

    anchored_gloss = _cand(
        "lore:blazing_valor",
        "Blazing Valor",
        zh="炽盛决意",
        en="Blazing Valor",
        entity_type="lore",
        retrieval_channel="fts5_trigram",
        score=0.05,
        matched_source_spans=((0, 4), (43, 52)),
        evidence_tier="gloss",
        raw_bm25=-6.0,
        surface_coverage=0.0,
        matched_char_len=13,
        matched_probe_count=2,
        graph_anchor_count=1,
    )
    assert prepare_prompt_domain_knowledge_candidates(en_prose, [anchored_gloss]) == ()
    adm = evaluate_knowledge_admission(en_prose, [anchored_gloss], prose_translation=True)
    assert adm.candidates == () and adm.abstained is True and adm.decision_reason == "below_evidence_threshold"


def test_cjk_leading_stem_indexes_only_allowed_categories(tmp_path: Path):
    entities = (
        _ent("term:852014", "term", "朝月会", "Waking Moon Festival", sid="852014"),
        _ent("area:46", "area", "梦枢天罗", "Simulacrum Nexus of Mengzhou", sid="46"),
        _ent("monster:340000120", "monster", "芙露德莉斯", "Fleurdelys", sid="340000120"),
        _ent("resonator:1607", "resonator", "坎特蕾拉", "Cantarella", sid="1607"),
        _ent("weapon:21010094", "weapon", "容赦的沉思录", "Aureate Conviction", sid="21010094"),
        _ent("sonata_fetter:15", "sonata_fetter", "轻云出月", "Moonlit Clouds", sid="15"),
        _ent("country:3", "country", "黎那汐塔", "Rinascita", sid="3"),
        _ent("resonant_chain:360", "resonant_chain", "不教朝月负今人", "The Moon Owes Its Light to the Living", sid="360"),
        _ent("skill:1006101", "skill", "万相流转此心自明", "Forms Turn Heart Abides", sid="1006101"),
        _ent("echo_skill:280001", "echo_skill", "幻化为无常凶鹭", "Transform into Impermanence Heron", sid="280001"),
        _ent("role_tag:1", "role_tag", "主力输出", "Main Damage Dealer", sid="1"),
        _ent("weapon_reson:2101", "weapon_passive", "破晓之鸣", "Dawn Resonance", sid="2101"),
    )
    kb_path, _rev = _create_kb(tmp_path, "stem_categories.db", entities, rev="e" * 64)
    with closing(sqlite3.connect(kb_path)) as conn:
        stem_rows = {
            (str(r[0]), str(r[1]))
            for r in conn.execute("SELECT ngram, entity_id FROM kb_short_ngrams WHERE ngram_len = 2")
        }
    assert stem_rows == {
        ("朝月", "term:852014"),
        ("梦枢", "area:46"),
        ("芙露", "monster:340000120"),
        ("坎特", "resonator:1607"),
        ("容赦", "weapon:21010094"),
        ("轻云", "sonata_fetter:15"),
        ("黎那", "country:3"),
    }


def test_cjk_leading_stem_skips_ordinary_words_and_existing_surfaces(tmp_path: Path):
    terms_db = tmp_path / "terms.db"
    with closing(connect(terms_db)) as conn:
        initialize(conn)
        insert_records(
            conn,
            [TermRecord("speaker", "dialog.json", "s1", "s1", "索拉", "Serra")],
        )
        conn.execute(
            "INSERT OR REPLACE INTO metadata(key, value) VALUES ('source_commit', ?)",
            (_provenance().commit,),
        )
        conn.commit()
    rev = compute_terms_db_revision(terms_db)
    entities = (
        _ent("term:ordinary", "term", "不见春", "Unseen Spring", sid="1"),
        _ent("term:time_ordinary", "term", "时间之隙", "Rift of Time", sid="2"),
        _ent("term:in_terms", "term", "索拉里斯", "Solaris-3", sid="3"),
        _ent("term:entity_dup", "term", "玄方", "Xuanfang", sid="4"),
        _ent("area:entity_dup_long", "area", "玄方城", "Xuanfang Hold", sid="5"),
        _ent("weapon:ctx_alias", "weapon", "星序协响", "Stellar Symphony", sid="6"),
        _ent("area:allowed", "area", "梦枢天罗", "Simulacrum Nexus of Mengzhou", sid="7"),
    )
    aliases = (
        AliasSpec("weapon:ctx_alias", "星序", "zh", "derived_short_ctx", "official_derived"),
    )
    kb_path = tmp_path / "stem_exclusions.db"
    create_knowledge_database(
        kb_path,
        entities=entities,
        aliases=aliases,
        contexts=(),
        relations=(),
        terms_db_revision=rev,
        source_provenance=_provenance(),
        terms_db_path=terms_db,
    )
    verify_knowledge_database(kb_path, terms_db_path=terms_db)
    with closing(sqlite3.connect(kb_path)) as conn:
        short_rows = {
            (str(r[0]), str(r[1]))
            for r in conn.execute("SELECT ngram, entity_id FROM kb_short_ngrams")
        }
    assert ("不见", "term:ordinary") not in short_rows
    assert ("时间", "term:time_ordinary") not in short_rows
    assert ("索拉", "term:in_terms") not in short_rows
    assert ("玄方", "area:entity_dup_long") not in short_rows
    assert ("星序", "weapon:ctx_alias") not in short_rows
    assert ("玄方", "term:entity_dup") in short_rows
    assert ("梦枢", "area:allowed") in short_rows


def test_cjk_leading_stem_end_to_end_rebuilt_temp_kb(tmp_path: Path):
    data_dir = tmp_path / "wutheringdata"
    zh_dir = data_dir / "Textmaps" / "zh-Hans" / "multi_text"
    en_dir = data_dir / "Textmaps" / "en" / "multi_text"
    term_dir = data_dir / "BinData" / "Term"
    for d in (zh_dir, en_dir, term_dir):
        d.mkdir(parents=True, exist_ok=True)
    (term_dir / "termconfig.json").write_text(
        json.dumps([{"Id": 852014}, {"Id": 852015}]),
        encoding="utf-8",
    )
    (zh_dir / "MultiText.json").write_text(
        json.dumps(
            [
                {"Id": "Term852014_Title", "Content": "朝月会"},
                {"Id": "Term852015_Title", "Content": "不见春"},
            ],
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (en_dir / "MultiText.json").write_text(
        json.dumps(
            [
                {"Id": "Term852014_Title", "Content": "Waking Moon Festival"},
                {"Id": "Term852015_Title", "Content": "Unseen Spring"},
            ],
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    terms_db = tmp_path / "terms.db"
    with closing(connect(terms_db)) as conn:
        initialize(conn)
        insert_records(
            conn,
            [
                TermRecord("core_term", "BinData/Term/termconfig.json", "852014", "Term852014_Title", "朝月会", "Waking Moon Festival"),
                TermRecord("core_term", "BinData/Term/termconfig.json", "852015", "Term852015_Title", "不见春", "Unseen Spring"),
            ],
        )
        conn.execute(
            "INSERT OR REPLACE INTO metadata(key, value) VALUES ('source_commit', ?)",
            (_provenance().commit,),
        )
        conn.commit()
    rev = compute_terms_db_revision(terms_db)
    kb_path = tmp_path / "knowledge.db"
    build_knowledge_database(
        data_dir,
        kb_path,
        terms_db_path=terms_db,
        source_provenance=_provenance(),
    )
    verify_knowledge_database(kb_path, terms_db_path=terms_db)

    with KnowledgeBaseReader(kb_path, expected_terms_db_revision=rev) as reader:
        hit_ids = {c.entity_id for c in reader.query("[朝月赠礼]七日签到活动", prose_translation=True)}
        assert "term:852014" in hit_ids
        assert reader.query("他从此不见踪影。", prose_translation=True) == ()


def test_kb_metadata_fingerprint_and_stripped_v2_rejection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Builder v2 fingerprint rejects stem-stripped or forged DBs and gates legacy DBs behind --allow-legacy-builder."""
    terms_db = tmp_path / "terms.db"
    with closing(connect(terms_db)) as conn:
        initialize(conn)
        insert_records(
            conn,
            [TermRecord("resonator", "fixture.json", "1603", "r1603", "椿", "Camellya")],
        )
        conn.execute(
            "INSERT OR REPLACE INTO metadata(key, value) VALUES ('source_commit', ?)",
            (_provenance().commit,),
        )
        conn.commit()
    rev = compute_terms_db_revision(terms_db)
    entities = (
        _ent("resonator:1603", "resonator", "椿", "Camellya", sid="1603"),
        _ent("term:852014", "term", "朝月会", "Waking Moon Festival", sid="852014"),
        _ent("area:46", "area", "梦枢天罗", "Simulacrum Nexus of Mengzhou", sid="46"),
    )
    kb_path = tmp_path / "knowledge.db"
    create_knowledge_database(
        kb_path,
        entities=entities,
        aliases=(),
        contexts=(),
        relations=(),
        terms_db_revision=rev,
        source_provenance=_provenance(),
        terms_db_path=terms_db,
    )
    _counts, meta = verify_knowledge_database(kb_path, terms_db_path=terms_db)
    assert meta["kb_schema_version"] == KB_SCHEMA_VERSION
    assert meta["kb_builder_version"] == KB_BUILDER_VERSION
    assert meta["kb_feature_fingerprint"] == compute_kb_feature_fingerprint()
    # Raising the content version alone marks this artifact as out of date.
    with monkeypatch.context() as patch:
        patch.setattr("wuwaterm.knowledge_db.KB_CONTENT_VERSION", "next")
        assert [field for field, _, _ in kb_builder_identity_mismatches(meta)] == [
            "kb_feature_fingerprint"
        ]

    # Anti-forgery 1: Stripping ALL leading stems while keeping v2 metadata MUST fail
    # (even with allow_legacy_builder=True), eliminating the old self-referential heuristic.
    stripped_v2 = tmp_path / "stripped_v2.db"
    stripped_v2.write_bytes(kb_path.read_bytes())
    with closing(sqlite3.connect(stripped_v2)) as conn:
        conn.execute("DELETE FROM kb_short_ngrams WHERE ngram IN ('朝月', '梦枢')")
        conn.commit()
    with pytest.raises(VerificationError, match="kb_short_ngrams missing"):
        verify_knowledge_database(stripped_v2, terms_db_path=terms_db)
    with pytest.raises(VerificationError, match="kb_short_ngrams missing"):
        verify_knowledge_database(
            stripped_v2, terms_db_path=terms_db, allow_legacy_builder=True
        )

    # Anti-forgery 2: Tampered kb_feature_fingerprint MUST fail both default and legacy mode.
    forged_fp = tmp_path / "forged_fp.db"
    forged_fp.write_bytes(kb_path.read_bytes())
    with closing(sqlite3.connect(forged_fp)) as conn:
        conn.execute(
            "UPDATE kb_metadata SET value = ? WHERE key = 'kb_feature_fingerprint'",
            ("0" * 64,),
        )
        conn.commit()
    with pytest.raises(VerificationError, match="kb_feature_fingerprint mismatch"):
        verify_knowledge_database(forged_fp, terms_db_path=terms_db)
    with pytest.raises(VerificationError, match="kb_feature_fingerprint mismatch"):
        verify_knowledge_database(
            forged_fp, terms_db_path=terms_db, allow_legacy_builder=True
        )

    # Genuine pre-v2 legacy DB (lacks builder version & fingerprint and stems) fails default
    # verification, and passes only when --allow-legacy-builder is explicitly set.
    legacy_kb = tmp_path / "legacy.db"
    legacy_kb.write_bytes(stripped_v2.read_bytes())
    with closing(sqlite3.connect(legacy_kb)) as conn:
        conn.execute(
            "DELETE FROM kb_metadata WHERE key IN ('kb_builder_version', 'kb_feature_fingerprint')"
        )
        conn.commit()
    with pytest.raises(VerificationError, match="kb_builder_version is missing"):
        verify_knowledge_database(legacy_kb, terms_db_path=terms_db)
    verify_knowledge_database(
        legacy_kb, terms_db_path=terms_db, allow_legacy_builder=True
    )
    assert (
        verify_kb_main(
            [str(legacy_kb), "--terms-db", str(terms_db), "--allow-legacy-builder"]
        )
        == 0
    )


def test_knowledge_runtime_warns_once_on_drifted_builder_fingerprint_without_blocking(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
):
    """KnowledgeRuntime emits one sanitized warning on drifted builder metadata without blocking."""
    from wuwaterm.knowledge_runtime import KnowledgeRuntime
    from wuwaterm.lookup import TermService

    _data_dir, terms_db, kb_path, _rev = _synthetic_kb(tmp_path)
    drifted_kb = tmp_path / "secret_dir_name" / "drifted.db"
    drifted_kb.parent.mkdir(parents=True)
    drifted_kb.write_bytes(kb_path.read_bytes())
    with closing(sqlite3.connect(drifted_kb)) as conn:
        conn.execute(
            "UPDATE kb_metadata SET value = ? WHERE key = 'kb_feature_fingerprint'",
            ("f" * 64,),
        )
        conn.commit()

    service = TermService(terms_db)
    fresh_runtime = KnowledgeRuntime(kb_path)
    drifted_runtime = KnowledgeRuntime(drifted_kb)
    try:
        with caplog.at_level(logging.WARNING, logger="wuwaterm.knowledge_runtime"):
            fresh_status = fresh_runtime.status(service)
            assert fresh_status.available is True
            assert not [
                rec
                for rec in caplog.records
                if "builder metadata is stale or drifted" in rec.getMessage()
            ]

            s1 = drifted_runtime.status(service)
            s2 = drifted_runtime.status(service)
            hits = drifted_runtime.query_candidates_with_revision(service, "欢迎椿").candidates
        assert s1.available is True and s2.available is True
        assert hits  # Startup and queries remain unblocked on stale artifacts.
        stale_warnings = [
            rec.getMessage()
            for rec in caplog.records
            if "builder metadata is stale or drifted" in rec.getMessage()
        ]
        assert len(stale_warnings) == 1
        assert "secret_dir_name" not in stale_warnings[0]
        assert str(drifted_kb) not in stale_warnings[0]
    finally:
        fresh_runtime.close()
        drifted_runtime.close()
        service.close()


@pytest.mark.parametrize(
    ("metadata_updates", "mismatched_fields", "matching_fields"),
    [
        (
            {"kb_feature_fingerprint": "f" * 64},
            ("kb_feature_fingerprint",),
            ("kb_builder_version",),
        ),
        (
            {"kb_builder_version": "999"},
            ("kb_builder_version",),
            ("kb_feature_fingerprint",),
        ),
        (
            {"kb_builder_version": "999", "kb_feature_fingerprint": "f" * 64},
            ("kb_builder_version", "kb_feature_fingerprint"),
            (),
        ),
    ],
)
def test_knowledge_runtime_drift_warning_names_only_mismatched_builder_fields(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    metadata_updates: dict[str, str],
    mismatched_fields: tuple[str, ...],
    matching_fields: tuple[str, ...],
):
    """A drift warning reports every mismatched field and no equal one."""
    from wuwaterm.knowledge_runtime import KnowledgeRuntime
    from wuwaterm.lookup import TermService

    _data_dir, terms_db, kb_path, _rev = _synthetic_kb(tmp_path)
    drifted_kb = tmp_path / "drifted.db"
    drifted_kb.write_bytes(kb_path.read_bytes())
    with closing(sqlite3.connect(drifted_kb)) as conn:
        for key, value in metadata_updates.items():
            conn.execute("UPDATE kb_metadata SET value = ? WHERE key = ?", (value, key))
        conn.commit()

    service = TermService(terms_db)
    runtime = KnowledgeRuntime(drifted_kb)
    try:
        with caplog.at_level(logging.WARNING, logger="wuwaterm.knowledge_runtime"):
            first = runtime.status(service)
            second = runtime.status(service)
        warnings = [
            rec.getMessage()
            for rec in caplog.records
            if "builder metadata is stale or drifted" in rec.getMessage()
        ]
    finally:
        runtime.close()
        service.close()

    assert len(warnings) == 1
    assert first.available is True
    assert tuple(
        field for field, _actual, _expected in first.builder_mismatches
    ) == mismatched_fields
    assert second == first
    warning = warnings[0]
    for key, value in metadata_updates.items():
        assert f"{key}={value!r}" in warning
    if "kb_builder_version" in mismatched_fields:
        assert f"expected {KB_BUILDER_VERSION!r}" in warning
    if "kb_feature_fingerprint" in mismatched_fields:
        assert f"expected {compute_kb_feature_fingerprint()!r}" in warning
    for field in matching_fields:
        assert field not in warning
    # The reported defect: claiming drift while printing two equal versions.
    assert (
        f"builder_version={KB_BUILDER_VERSION}, expected={KB_BUILDER_VERSION}"
        not in warning
    )


_FTS_PROBE_POOL = (
    "凝霜夜归寒潭铸锋鸣潮残月落星海蚀古木荒原苍狼碧空"
    "玄岩幽林暗影炽焰冰渊雷泽风镰赤霄白露青岚丹霞紫陌"
    "素练银沙墨羽金乌玉衡瑶光参商斗转天枢星陨流萤碎玉"
)


def test_fts_probe_budget_keeps_latin_names_recallable_in_long_mixed_script(tmp_path: Path):
    """Long CJK prose must not spend the whole FTS5 probe budget before Latin names."""
    import random

    from wuwaterm.knowledge_probes import MAX_FTS_PHRASES, extract_fts_probes

    # (a) Short text keeps the pre-refactor probe list, set and order included.
    assert extract_fts_probes("夜归冷凝") == [
        ("夜归冷凝", ((0, 4),)),
        ("夜归冷", ((0, 3),)),
        ("归冷凝", ((1, 4),)),
    ]
    assert extract_fts_probes("霜铸长锋 Frostbound") == [
        ("霜铸长锋 Frostbound", ((0, 15),)),
        ("霜铸长锋", ((0, 4),)),
        ("霜铸长", ((0, 3),)),
        ("铸长锋", ((1, 4),)),
        ("Frostbound", ((5, 15),)),
    ]
    assert extract_fts_probes("Glacio DMG boost") == [
        ("Glacio DMG boost", ((0, 16),)),
        ("Glacio DMG", ((0, 10),)),
        ("DMG boost", ((7, 16),)),
        ("Glacio", ((0, 6),)),
        ("DMG", ((7, 10),)),
        ("boost", ((11, 16),)),
    ]

    # (b) 1,800 CJK characters followed by one Latin name: the CJK 3-grams alone
    # overflow the budget, and the Latin name has to survive it.
    rng = random.Random(20260701)
    body = "".join(rng.choice(_FTS_PROBE_POOL) for _ in range(1800))
    text = body[:900] + "的Frostbound Edge效果触发" + body[900:]
    probes = extract_fts_probes(text)
    latin = [probe for probe, _spans in probes if not any(ord(ch) > 0x2FFF for ch in probe)]
    assert len(probes) == MAX_FTS_PHRASES
    assert len(latin) == 3
    assert set(latin) == {"Frostbound Edge", "Frostbound", "Edge"}
    assert len(probes) - len(latin) >= MAX_FTS_PHRASES // 2

    # (c) ... and the entity named only in Latin inside that wall is recalled.
    kb_path, rev = _create_kb(
        tmp_path,
        "latin_budget_kb.db",
        [
            _ent("weapon:9001", "weapon", "霜铸长锋", "Frostbound Edge", sid="9001"),
            _ent("weapon:9002", "weapon", "夜归寒锋", "Nightwarden Edge", sid="9002"),
        ],
        rev="7" * 64,
    )
    with KnowledgeBaseReader(kb_path, expected_terms_db_revision=rev) as reader:
        hits = reader.query(text, max_candidates=10)
    hit_ids = [c.entity_id for c in hits]
    assert "weapon:9001" in hit_ids, hit_ids
    assert "weapon:9002" not in hit_ids, hit_ids


def test_fts_branch_limit_applies_categories_before_truncation(tmp_path: Path):
    """Each FTS5 branch is bounded, and an entity-type filter runs before that bound."""
    entities = [
        _ent(
            f"item:{idx:04d}",
            "item",
            f"星陨碎片{idx:02d}",
            f"Astral Shard {idx:02d}",
            src="BinData/item/item.json",
            sid=str(idx),
        )
        for idx in range(48)
    ]
    target_id = "zzz_rare_boss:999"
    entities.append(
        _ent(
            target_id,
            "boss",
            "星环共鸣体",
            "Astral Ring Resonant Blade Of The Deep Abyss",
            src="BinData/boss/boss.json",
            sid="999",
        )
    )
    kb_path, rev = _create_kb(tmp_path, "bounded_fts_kb.db", entities, rev="8" * 64)

    with KnowledgeBaseReader(kb_path, expected_terms_db_revision=rev) as reader:
        # The branch itself stops at the per-probe budget instead of returning the
        # full 49-row match set for the Python side to sort.
        bounded = reader._execute_fts_tier_batch(
            [(0, '{surface zh en} : "Astral"')], per_probe_limit=5
        )
        assert len(bounded[0]) == 5

        # 48 shorter, higher-ranked items fill the unfiltered per-probe budget, so
        # the boss cannot appear without a filter that runs before the truncation.
        _admitted, unfiltered = reader.query_with_diagnostics("Astral", max_candidates=1)
        unfiltered_ids = [c.entity_id for c in unfiltered.candidates]
        assert len(unfiltered_ids) == 32
        assert target_id not in unfiltered_ids

        # The entity-type filter is part of the same statement, so the truncation
        # sees only the categories the caller asked for.
        _admitted, filtered = reader.query_with_diagnostics(
            "Astral", categories=("boss",), max_candidates=1
        )
        assert [c.entity_id for c in filtered.candidates] == [target_id]
        assert filtered.candidates[0].entity_type == "boss"
        assert filtered.candidates[0].lock_eligible is False


def test_fts_name_prefilter_matches_unfiltered_mixed_script_retrieval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Name prefilter produces identical retrieval to unfiltered FTS on mixed-script text."""
    kb_path, rev = _create_kb(
        tmp_path,
        "prefilter_kb.db",
        [
            _ent("weapon:1", "weapon", "冲击波", "Impact Wave", sid="1"),
            _ent("weapon:2", "weapon", "试炼Frostbound", "霜铸长锋", sid="2"),
            _ent("weapon:3", "weapon", "\uf900Aetherblade", "穹光剑", sid="3"),
            _ent("weapon:4", "weapon", "\U00020000Starfall", "落星刃", sid="4"),
            _ent("item:5", "item", "潮汐回响装置", "Tidal Resonator", sid="5"),
        ],
        aliases=[AliasSpec("item:5", "Old Tidecaller", "en", "nickname")],
        rev="9" * 64,
    )
    text = (
        "无关旁白提到 act 与 Frostbound、Aetherblade、"
        "Starfall，以及潮汐回响装置、Tidecaller。"
    )
    with KnowledgeBaseReader(kb_path, expected_terms_db_revision=rev) as reader:
        assert reader._names_can_match("act") is False
        assert reader._names_can_match("无关旁") is False

        filtered_results = {
            prose: reader.query_with_diagnostics(text, prose_translation=prose)
            for prose in (False, True)
        }
        monkeypatch.setattr(reader, "_names_can_match", lambda _probe: True)
        unfiltered_results = {
            prose: reader.query_with_diagnostics(text, prose_translation=prose)
            for prose in (False, True)
        }

    for prose in (False, True):
        assert filtered_results[prose] == unfiltered_results[prose]
        candidate_ids = {c.entity_id for c in filtered_results[prose][1].candidates}
        assert {"weapon:2", "weapon:3", "weapon:4", "item:5"} <= candidate_ids
        assert "weapon:1" not in candidate_ids


def test_knowledge_runtime_concurrent_queries_use_per_thread_read_handles(tmp_path: Path):
    """Concurrent queries keep their own read handles across a reload, with no leak."""
    import gc
    import os
    import threading

    from wuwaterm.knowledge_runtime import (
        KnowledgeRuntime,
        KnowledgeUnavailableError,
    )

    terms_db = tmp_path / "terms.db"
    rev = _build_synthetic_terms_db(terms_db)
    kb_path, rev = _create_kb(
        tmp_path,
        "concurrent_kb.db",
        [
            _ent("weapon:9100", "weapon", "霜铸长锋", "Frostbound Edge", sid="9100"),
            _ent(
                "item:9101",
                "item",
                "凝霜碎玉",
                "Frostshard",
                src="BinData/item/item.json",
                sid="9101",
            ),
        ],
        rev=rev,
    )

    def open_kb_handles() -> int:
        """Count this process's descriptors on the artifact, or -1 when not visible."""
        try:
            names = os.listdir("/proc/self/fd")
        except OSError:
            return -1
        target = str(kb_path.resolve())
        count = 0
        for name in names:
            try:
                if os.readlink(f"/proc/self/fd/{name}") == target:
                    count += 1
            except OSError:
                continue
        return count

    # (a) A close() cannot tear a handle out from under a session in another
    # thread, and a session that has not opened its handle yet still gets one
    # after the reader was closed under it.
    deferred = KnowledgeBaseReader(kb_path, expected_terms_db_revision=rev)
    try:
        with deferred.session():
            conn = deferred._conn
            deferred.close()
            assert conn.execute("SELECT COUNT(*) FROM kb_entities").fetchone()[0] == 2
        assert deferred._live_handle_count == 0
        with pytest.raises(sqlite3.ProgrammingError):
            conn.execute("SELECT 1")
        with pytest.raises(KnowledgeBaseError):
            deferred._conn.execute("SELECT 1")
    finally:
        deferred.close()

    raced = KnowledgeBaseReader(kb_path, expected_terms_db_revision=rev)
    graph_before = raced.entity_graph
    sonata_before = raced._get_sonata_piece_map()
    elements_before = raced._get_entity_element_map()
    entered = threading.Event()
    closed = threading.Event()
    first_use: list[int] = []
    errors: list[str] = []

    def first_use_after_close() -> None:
        try:
            with raced.session():
                entered.set()
                closed.wait(timeout=30)
                first_use.append(
                    int(raced._conn.execute("SELECT COUNT(*) FROM kb_entities").fetchone()[0])
                )
                # Shared read state must survive a close() that an in-flight
                # session still depends on, instead of collapsing to None.
                first_use.append(1 if raced.entity_graph is graph_before else 0)
                first_use.append(1 if raced._get_sonata_piece_map() is sonata_before else 0)
                first_use.append(1 if raced._get_entity_element_map() is elements_before else 0)
        except Exception as exc:  # noqa: BLE001 - reported, never swallowed
            errors.append(f"{type(exc).__name__}: {exc}")

    try:
        racer = threading.Thread(target=first_use_after_close)
        racer.start()
        assert entered.wait(timeout=30)
        raced.close()  # a reload closes the reader while that session is running
        closed.set()
        racer.join(timeout=30)
        assert errors == []
        assert first_use == [2, 1, 1, 1]
        assert raced._live_handle_count == 0
    finally:
        closed.set()
        raced.close()

    # (b) Two threads that query at the same time each own a distinct read
    # handle, and a finished thread's handle is released instead of lingering
    # until the reader is closed.
    concurrent = KnowledgeBaseReader(kb_path, expected_terms_db_revision=rev)
    handles: list[tuple[int, int]] = []
    live_counts: list[int] = []
    start_line = threading.Barrier(2, timeout=30)
    counted = threading.Barrier(2, timeout=30)
    handles_before = open_kb_handles()

    def hold_handle() -> None:
        with concurrent.session():
            conn = concurrent._conn
            start_line.wait()
            live_counts.append(concurrent._live_handle_count)
            counted.wait()
            handles.append((id(conn), int(conn.execute("SELECT 1").fetchone()[0])))

    try:
        threads = [threading.Thread(target=hold_handle) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        # The constructor thread plus the two query threads, one handle each,
        # all held at the same moment.
        assert live_counts == [3, 3]
        assert len(handles) == 2
        assert len({handle for handle, _probe in handles}) == 2
        assert {probe for _handle, probe in handles} == {1}
        gc.collect()
        # Only the constructing thread is left, and the finished threads'
        # descriptors went with them.
        assert concurrent._live_handle_count == 1
        if handles_before >= 0:
            assert open_kb_handles() == handles_before
    finally:
        concurrent.close()

    # (c) Concurrent runtime queries keep their hits while the artifact is
    # re-validated mid-flight, and close() leaves no handle behind.
    service = TermService(terms_db)
    runtime = KnowledgeRuntime(kb_path)
    failures: list[str] = []
    try:
        baseline_handles = open_kb_handles()
        assert runtime.query_domain_knowledge(service, "Frostbound Edge", top_k=3)
        first_reader = runtime._reader
        assert first_reader is not None

        def query_loop() -> None:
            for _ in range(8):
                try:
                    result = runtime.query_domain_knowledge(
                        service, "Frostbound Edge", top_k=3
                    )
                except KnowledgeUnavailableError:
                    # Fail-closed while the artifact is mid-swap is the documented
                    # contract; a lost hit or another exception is not.
                    continue
                except Exception as exc:  # noqa: BLE001 - reported, never swallowed
                    failures.append(f"{type(exc).__name__}: {exc}")
                    return
                if not any(hit.entity_id == "weapon:9100" for hit in result.hits):
                    failures.append(
                        f"lost hit: {[hit.entity_id for hit in result.hits]}"
                    )
                    return

        def reload_loop() -> None:
            for _ in range(6):
                os.utime(kb_path, None)

        workers = [threading.Thread(target=query_loop) for _ in range(4)]
        for worker in workers:
            worker.start()
        reloader = threading.Thread(target=reload_loop)
        reloader.start()
        reloader.join(timeout=30)
        for worker in workers:
            worker.join(timeout=30)
        assert failures == []
        # The storm really did re-validate the artifact under the running
        # queries, and the superseded reader released every handle it opened.
        assert runtime._reader is not first_reader
        assert first_reader._live_handle_count == 0
        settled = runtime.query_domain_knowledge(service, "Frostbound Edge", top_k=3)
        assert any(hit.entity_id == "weapon:9100" for hit in settled.hits)
        assert runtime.status(service).available is True
    finally:
        runtime.close()
        service.close()
    if baseline_handles >= 0:
        assert open_kb_handles() == baseline_handles


def test_prompt_injection_keeps_exact_evidence_only_while_query_path_keeps_all_tiers():
    """The translation prompt admits exact surface/alias evidence; /v1 query keeps every tier."""
    from wuwaterm.domain_knowledge import evaluate_knowledge_admission

    text = "岁光与相邻BUFF出现在今州。"
    exact = _cand(
        "resonator:1311", "岁光", zh="岁光", en="Jué",
        matched_source_spans=((0, 2),),
    )
    partial_noise = _cand(
        "term:adjacent_buff", "相邻BUFF", zh="相邻BUFF", en="Adjacent BUFF", entity_type="term",
        evidence_tier="partial_surface", matched_source_spans=((3, 9),),
        matched_char_len=4, matched_probe_count=1, surface_coverage=0.6,
    )
    graph_noise = _cand(
        "area:1", "今州", zh="今州", en="Jinzhou", entity_type="area",
        evidence_tier="graph_neighbor", graph_anchor_count=1,
        matched_source_spans=((12, 14),),
    )
    candidates = [exact, partial_noise, graph_noise]

    query_path = evaluate_knowledge_admission(text, candidates)
    assert {c.entity_id for c in query_path.candidates} == {
        "resonator:1311", "term:adjacent_buff", "area:1",
    }

    prompt_path = evaluate_knowledge_admission(text, candidates, prompt_injection=True)
    assert {c.entity_id for c in prompt_path.candidates} == {"resonator:1311"}


def _exploration_tool_kb(tmp_path: Path) -> tuple[Path, Path, str, Path]:
    """Synthetic KB whose TextMaps also carry ExploreTools_<n>_Name keys.

    Admitted: clean pairs, an exact duplicate pair under a second key, and
    nested long/short pairs (Freeze Frame Camera/Camera, the Motorbike
    parking pair). Skipped at build: missing-side keys, dirty values, a pair
    whose surfaces are already occupied in the bilingual terms set (9005
    Memo on the English side, 9006 Waypoint on the Chinese side), pairs
    repeating an
    existing KB canonical surface, a pair colliding with a derived stem, a
    pair colliding with an existing nickname alias, and every pair in a
    tool-internal bidirectional mismatch group.
    """
    data_dir = _build_synthetic_wutheringdata(tmp_path / "wd-exploration")
    zh_extra = {
        "ExploreTools_9001_Name": "先约随心频道",
        "ExploreTools_9002_Name": "先约随心频道",
        "ExploreTools_9003_Name": "缺侧工具甲",
        "ExploreTools_9004_Name": "TBA",
        "ExploreTools_9005_Name": "溯言",
        "ExploreTools_9006_Name": "借位信标",
        "ExploreTools_9007_Name": "万向锚",
        "ExploreTools_9008_Name": "感知",
        "ExploreTools_9009_Name": "冲突工具名",
        "ExploreTools_9010_Name": "椿",
        "ExploreTools_9011_Name": "敬请期待",
        "ExploreTools_9013_Name": "时停相机",
        "ExploreTools_9014_Name": "快照",
        "ExploreTools_9015_Name": "冲突甲工具",
        "ExploreTools_9016_Name": "冲突甲工具",
        "ExploreTools_9017_Name": "冲突乙工具",
        "ExploreTools_9018_Name": "凝夜",
        "ExploreTools_9019_Name": "风声羽息",
        "ExploreTools_9020_Name": "摩托唤醒",
        "ExploreTools_9021_Name": "摩托唤醒（自律停靠）",
    }
    en_extra = {
        "ExploreTools_9001_Name": "Heart Radio Channel",
        "ExploreTools_9002_Name": "Heart Radio Channel",
        "ExploreTools_9004_Name": "Dirty Tool",
        "ExploreTools_9005_Name": "Memo",
        "ExploreTools_9006_Name": "Waypoint",
        "ExploreTools_9007_Name": "Adaptive Hook",
        "ExploreTools_9008_Name": "Sensor",
        "ExploreTools_9009_Name": "Camellya",
        "ExploreTools_9010_Name": "Camellya",
        "ExploreTools_9011_Name": "Coming Soon Tool",
        "ExploreTools_9012_Name": "English Only Tool",
        "ExploreTools_9013_Name": "Freeze Frame Camera",
        "ExploreTools_9014_Name": "Camera",
        "ExploreTools_9015_Name": "Alpha Tool One",
        "ExploreTools_9016_Name": "Beta Tool Two",
        "ExploreTools_9017_Name": "Alpha Tool One",
        "ExploreTools_9018_Name": "Editorial Tool",
        "ExploreTools_9019_Name": "Nickname Tool Name",
        "ExploreTools_9020_Name": "Motorbike",
        "ExploreTools_9021_Name": "Motorbike (Auto Parking)",
    }
    for lang, extra in (("zh-Hans", zh_extra), ("en", en_extra)):
        path = data_dir / "Textmaps" / lang / "multi_text" / "MultiText.json"
        rows = json.loads(path.read_text(encoding="utf-8"))
        rows.extend({"Id": key, "Content": value} for key, value in extra.items())
        _write_json(path, rows)

    terms_db = tmp_path / "terms-exploration.db"
    _build_synthetic_terms_db(terms_db)
    with closing(connect(terms_db)) as conn:
        conn.executemany(
            "INSERT INTO terms(category, source_file, source_id, text_key, zh, en, "
            "zh_norm, en_norm, pinyin, pinyin_abbrev, priority) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                ("item", "BinData/item/iteminfo.json", "10802",
                 "ItemInfo_10802_Name", "借位信标", "Waypoint", "借位信标",
                 "waypoint", "jie", "j", 10),
                ("item", "BinData/item/iteminfo.json", "10999",
                 "ItemInfo_10999_Name", "备忘明细", "Memo", "备忘明细",
                 "memo", "bei", "b", 10),
            ],
        )
        conn.commit()
    revision = compute_terms_db_revision(terms_db)
    kb_path = tmp_path / "knowledge-exploration.db"
    build_knowledge_database(
        data_dir, kb_path, terms_db_path=terms_db, source_provenance=_provenance()
    )
    return kb_path, terms_db, revision, data_dir


def test_exploration_tool_extraction_filters_conflicts_and_dedupes(tmp_path: Path):
    kb_path, terms_db, revision, data_dir = _exploration_tool_kb(tmp_path)

    with closing(sqlite3.connect(kb_path)) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT entity_id, source_file, source_id, zh, en FROM kb_entities "
            "WHERE entity_type = 'exploration_tool' ORDER BY CAST(source_id AS INTEGER)"
        ).fetchall()
        assert [(row["entity_id"], row["zh"], row["en"]) for row in rows] == [
            ("exploration_tool:9001", "先约随心频道", "Heart Radio Channel"),
            ("exploration_tool:9007", "万向锚", "Adaptive Hook"),
            ("exploration_tool:9008", "感知", "Sensor"),
            ("exploration_tool:9013", "时停相机", "Freeze Frame Camera"),
            ("exploration_tool:9014", "快照", "Camera"),
            ("exploration_tool:9020", "摩托唤醒", "Motorbike"),
            ("exploration_tool:9021", "摩托唤醒（自律停靠）", "Motorbike (Auto Parking)"),
        ]
        assert {row["source_file"] for row in rows} == {
            "Textmaps/multi_text/MultiText.json"
        }
        # Soft evidence only: no aliases, relations, graph edges, partial
        # recall indexes, or derived stems come from tool names.
        assert conn.execute(
            "SELECT COUNT(*) FROM kb_aliases WHERE entity_id LIKE 'exploration_tool:%'"
        ).fetchone()[0] == 0
        assert conn.execute(
            "SELECT COUNT(*) FROM kb_relations "
            "WHERE src_entity_id LIKE 'exploration_tool:%' "
            "OR dst_entity_id LIKE 'exploration_tool:%'"
        ).fetchone()[0] == 0
        assert conn.execute(
            "SELECT COUNT(*) FROM kb_fts_trigram WHERE entity_id LIKE 'exploration_tool:%'"
        ).fetchone()[0] == 0
        assert conn.execute(
            "SELECT COUNT(*) FROM kb_short_ngrams WHERE entity_id LIKE 'exploration_tool:%'"
        ).fetchone()[0] == 0
        # Tools never displace original evidence: the sonata stem and the
        # resonator nickname that tools collided with are still present.
        assert conn.execute(
            "SELECT COUNT(*) FROM kb_short_ngrams "
            "WHERE ngram = '凝夜' AND entity_id = 'sonata_fetter:1'"
        ).fetchone()[0] == 1
        assert conn.execute(
            "SELECT COUNT(*) FROM kb_aliases "
            "WHERE entity_id = 'resonator:1402' AND alias_surface = '风声羽息' "
            "AND alias_kind = 'nickname'"
        ).fetchone()[0] == 1

    counts, metadata = verify_knowledge_database(kb_path, terms_db_path=terms_db)
    assert counts["exploration_tool"] == 7
    assert metadata["kb_builder_version"] == KB_BUILDER_VERSION
    # Building the KB must not touch the dictionary it is bound to.
    assert compute_terms_db_revision(terms_db) == revision

    # A revision-only build has no terms surfaces to defer to: no tools.
    entities, aliases, contexts, relations = extract_knowledge_records(data_dir)
    no_terms_kb = tmp_path / "knowledge-exploration-no-terms.db"
    create_knowledge_database(
        no_terms_kb,
        entities=entities,
        aliases=aliases,
        contexts=contexts,
        relations=relations,
        terms_db_revision="b" * 64,
        source_provenance=_provenance(),
    )
    with closing(sqlite3.connect(no_terms_kb)) as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM kb_entities WHERE entity_type = 'exploration_tool'"
        ).fetchone()[0] == 0


def test_exploration_tool_exact_soft_path_and_generic_surface_gate(tmp_path: Path):
    kb_path, _terms_db, revision, _data_dir = _exploration_tool_kb(tmp_path)
    with KnowledgeBaseReader(kb_path, expected_terms_db_revision=revision) as reader:
        heart = reader.query_with_evidence("鸣潮里先约随心频道 Heart Radio Channel 怎么开启？")
        heart_hits = [h for h in heart if h.entity_id == "exploration_tool:9001"]
        # Public query: one item per tool entity, provenance retained.
        assert len(heart_hits) == 1
        assert heart_hits[0].lock_eligible is False
        assert heart_hits[0].source_file == "Textmaps/multi_text/MultiText.json"
        assert heart_hits[0].source_id == "9001"

        hook = reader.query_with_evidence("鸣潮探索工具 Adaptive Hook 怎么获得？")
        assert "exploration_tool:9007" in {hit.entity_id for hit in hook}

        # No independent game evidence: neither tool surface admits, and two
        # tool mentions in an ordinary sentence cannot activate each other.
        bare_en = reader.query_with_evidence("Sensor")
        assert "exploration_tool:9008" not in {hit.entity_id for hit in bare_en}
        bare_zh = reader.query_with_evidence("感知")
        assert "exploration_tool:9008" not in {hit.entity_id for hit in bare_zh}
        ordinary = reader.query_with_evidence(
            "Heart Radio Channel and Sensor are mentioned in this sentence."
        )
        assert "exploration_tool:9001" not in {hit.entity_id for hit in ordinary}
        assert "exploration_tool:9008" not in {hit.entity_id for hit in ordinary}
        in_game = reader.query_with_evidence("鸣潮里 Sensor 有什么用？")
        assert "exploration_tool:9008" in {hit.entity_id for hit in in_game}
        # Existing non-tool locks/references keep supplying domain context.
        locked_ctx = reader.query(
            "Heart Radio Channel", locked_surfaces=("秧秧",), source_to_chinese=True
        )
        assert "exploration_tool:9001" in {cand.entity_id for cand in locked_ctx}

        # A short name occurring only inside a longer tool name abstains; an
        # independent standalone mention still admits. Parenthesized full
        # names match in prose in both languages.
        nested_en = reader.query_with_evidence("鸣潮里 Freeze Frame Camera 怎么用？")
        assert "exploration_tool:9013" in {hit.entity_id for hit in nested_en}
        assert "exploration_tool:9014" not in {hit.entity_id for hit in nested_en}
        nested_both = reader.query_with_evidence(
            "鸣潮里 Freeze Frame Camera 和 Camera 怎么用？"
        )
        assert "exploration_tool:9013" in {hit.entity_id for hit in nested_both}
        assert "exploration_tool:9014" in {hit.entity_id for hit in nested_both}
        paren_zh = reader.query_with_evidence("鸣潮里摩托唤醒（自律停靠）怎么用？")
        assert "exploration_tool:9021" in {hit.entity_id for hit in paren_zh}
        assert "exploration_tool:9020" not in {hit.entity_id for hit in paren_zh}
        paren_en = reader.query_with_evidence("鸣潮里 Motorbike (Auto Parking) 怎么用？")
        assert "exploration_tool:9021" in {hit.entity_id for hit in paren_en}
        assert "exploration_tool:9020" not in {hit.entity_id for hit in paren_en}
        standalone = reader.query_with_evidence("鸣潮里摩托唤醒怎么用？")
        assert "exploration_tool:9020" in {hit.entity_id for hit in standalone}

        # Boundary checks read the original neighbours through NFKC: a
        # fullwidth trailing/leading letter still continues the word, and
        # no line-break kind may stand inside the matched full name, while
        # a complete fullwidth word still matches at its original span.
        assert "exploration_tool:9008" not in {
            hit.entity_id
            for hit in reader.query_with_evidence("鸣潮 Sensor\uff53 有什么用？")
        }
        assert "exploration_tool:9008" not in {
            hit.entity_id
            for hit in reader.query_with_evidence("鸣潮 \uff58Sensor 有什么用？")
        }
        for gap in ("\u2028", "\n", "\x85"):
            assert "exploration_tool:9001" not in {
                hit.entity_id
                for hit in reader.query_with_evidence(f"鸣潮 Heart{gap}Radio Channel 怎么开启？")
            }, repr(gap)
        fullwidth_text = "鸣潮 \uff33\uff45\uff4e\uff53\uff4f\uff52 有什么用？"
        fullwidth_hits = reader.query(fullwidth_text)
        fullwidth_start = fullwidth_text.index("\uff33")
        assert any(
            c.entity_id == "exploration_tool:9008"
            and c.matched_source_spans == ((fullwidth_start, fullwidth_start + 6),)
            for c in fullwidth_hits
        ), fullwidth_hits

        # Direction is chosen at first selection in the reader: mixed text
        # hitting both names yields exactly the source side per direction.
        mixed = "鸣潮先约随心频道 Heart Radio Channel"
        to_zh = reader.query(mixed, source_to_chinese=True)
        assert [c.source_surface for c in to_zh if c.entity_id == "exploration_tool:9001"] == [
            "Heart Radio Channel"
        ]
        to_en = reader.query(mixed, source_to_chinese=False)
        assert [c.source_surface for c in to_en if c.entity_id == "exploration_tool:9001"] == [
            "先约随心频道"
        ]

        # Tight scalar budget: the long name does not fit, and its nested
        # short name is not substituted; an independent short mention fits.
        long_only = reader.query(
            "鸣潮摩托唤醒（自律停靠）来了。",
            max_candidates=8,
            max_scalars=32,
            source_to_chinese=False,
        )
        assert "exploration_tool:9021" not in {c.entity_id for c in long_only}
        assert "exploration_tool:9020" not in {c.entity_id for c in long_only}
        with_short = reader.query(
            "鸣潮摩托唤醒（自律停靠）来了，摩托唤醒也行。",
            max_candidates=8,
            max_scalars=32,
            source_to_chinese=False,
        )
        assert "exploration_tool:9021" not in {c.entity_id for c in with_short}
        assert "exploration_tool:9020" in {c.entity_id for c in with_short}

        # Shared admission rejects the lowercase single-word tool before the
        # first budget spend, so the capitalized tool keeps the only slot.
        one_slot = reader.query("鸣潮 sensor Motorbike", max_candidates=1)
        assert [c.entity_id for c in one_slot] == ["exploration_tool:9020"]
        # Public query: the lowercase English surface must not crowd out the
        # admitted Chinese surface of the same tool before admission runs.
        mixed_case = reader.query_with_evidence("鸣潮『感知』 sensor")
        mixed_hits = [h for h in mixed_case if h.entity_id == "exploration_tool:9008"]
        assert len(mixed_hits) == 1
        assert mixed_hits[0].source_surface == "感知"
        # Category-restricted tool queries still judge context from the
        # pre-category original candidates in the same text.
        tools_only = reader.query(
            "秧秧 Sensor", categories=("exploration_tool",)
        )
        assert "exploration_tool:9008" in {c.entity_id for c in tools_only}
        # An ordinary Chinese verb embedded in a continuous Han run is not
        # the tool; quoted/bounded mentions still are.
        verb_use = reader.query_with_evidence("鸣潮里我感知到了危险")
        assert "exploration_tool:9008" not in {hit.entity_id for hit in verb_use}
        quoted_use = reader.query_with_evidence("鸣潮里使用『感知』")
        assert "exploration_tool:9008" in {hit.entity_id for hit in quoted_use}

    # Same sentence against a tools-free rebuild: established evidence keeps
    # identical scores, surfaces, and order in both databases.
    entities, aliases, contexts, relations = extract_knowledge_records(_data_dir)
    no_tools_kb = tmp_path / "knowledge-exploration-no-tools.db"
    create_knowledge_database(
        no_tools_kb,
        entities=entities,
        aliases=aliases,
        contexts=contexts,
        relations=relations,
        terms_db_revision="b" * 64,
        source_provenance=_provenance(),
    )
    same_sentence = "鸣潮秧秧来到今州。Heart Radio Channel 开启。"
    with KnowledgeBaseReader(
        kb_path, expected_terms_db_revision=revision
    ) as tools_reader, KnowledgeBaseReader(
        no_tools_kb, expected_terms_db_revision="b" * 64
    ) as plain_reader:
        with_tools = tools_reader.query(same_sentence, source_to_chinese=True)
        without_tools = plain_reader.query(same_sentence, source_to_chinese=True)
        assert [c.entity_id for c in with_tools if c.entity_type == "exploration_tool"] == [
            "exploration_tool:9001"
        ]
        base_pairs = [
            (c.entity_id, c.source_surface, c.score) for c in without_tools
        ]
        assert base_pairs
        assert [
            (c.entity_id, c.source_surface, c.score)
            for c in with_tools
            if c.entity_type != "exploration_tool"
        ] == base_pairs


def _write_structured_wutheringdata(root: Path) -> Path:
    """Write a small three-language source with archive tables and bilingual corpus."""
    from wuwaterm.constants import KNOWLEDGE_ARCHIVE_TABLE_PATHS

    for rel_path in KNOWLEDGE_ARCHIVE_TABLE_PATHS.values():
        _write_json(root / rel_path, [])
    bin_root = root / "BinData"
    _write_json(
        bin_root / "role" / "roleinfo.json",
        [
            {
                "Id": 1001,
                "Name": "RoleInfo_1001_Name",
                "NickName": "RoleInfo_1001_NickName",
                "SkillId": 5001,
                "RoleType": 1,
                "QualityId": 5,
                "ElementId": 1,
                "WeaponType": 1,
                "ParentId": 0,
            }
        ],
    )
    _write_json(
        bin_root / "favor" / "favorroleinfo.json",
        [
            {
                "Id": 1,
                "RoleId": 1001,
                "Birthday": "",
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
                "CVNameEn": "",
            }
        ],
    )
    _write_json(
        bin_root / "skill" / "skill.json",
        [
            {
                "Id": 5001,
                "SkillGroupId": 5001,
                "SkillType": 1,
                "SkillName": "Skill_5001_SkillName",
                "SkillResume": "Skill_5001_SkillResume",
                "SkillDescribe": "",
            }
        ],
    )
    _write_json(
        bin_root / "Term" / "termconfig.json",
        [{"Id": 850001, "Term": "星辉", "Placeholder": []}],
    )
    _write_json(
        bin_root / "handbook" / "phantomhandbook.json",
        [
            {
                "Id": 200,
                "Name": "PhantomHandBook_200_Name",
                "TypeDescrtption": "PhantomHandBook_200_Type",
                "Place": "",
                "Intensity": "",
                "Descrtption1": "",
                "Descrtption2": "",
            }
        ],
    )

    rows = [
        ("RoleInfo_1001_Name", "清风", "清風", "Qingfeng"),
        ("RoleInfo_1001_NickName", "风之翼", "風之翼", "Wind Wing"),
        (
            "FavorRoleInfo_1001_Info",
            "清风是风卫队巡查官。",
            "清風是風衛隊巡查官。",
            "Qingfeng is a Wind Guard Inspector.",
        ),
        ("FavorRoleInfo_1001_Sex", "女", "女", "Female"),
        ("FavorRoleInfo_1001_Country", "北境", "北境", "Northland"),
        ("FavorRoleInfo_1001_Influence", "风卫队", "風衛隊", "Wind Guard"),
        ("FavorRoleInfo_1001_TalentName", "风刃", "風刃", "Gale Edge"),
        (
            "FavorRoleInfo_1001_TalentDoc",
            "记录「风卫队巡查官」的事迹。",
            "記錄「風衛隊巡查官」的事跡。",
            'Records of the "Wind Guard Inspector".',
        ),
        (
            "FavorRoleInfo_1001_TalentCertification",
            "状态稳定。",
            "狀態穩定。",
            "Stable.",
        ),
        ("FavorRoleInfo_1001_CN", "声优甲", "聲優甲", "VA Alpha"),
        ("FavorRoleInfo_1001_JP", "Rebecca Yeo", "Rebecca Yeo", "Rebecca Yeo"),
        ("FavorRoleInfo_1001_KO", "石川由依", "石川由依", "石川由依"),
        ("Skill_5001_SkillName", "风刃", "風刃", "Wind Blade"),
        (
            "Skill_5001_SkillResume",
            "挥出风刃攻击敌人。",
            "揮出風刃攻擊敵人。",
            "Unleash Wind Blade on the enemy.",
        ),
        ("Term850001_Title", "星辉", "星輝", "Starlight"),
        ("Term850001_Desc", "古老组织。", "古老組織。", "An ancient order."),
        ("PhantomHandBook_200_Name", "风灵", "風靈", "Wind Sprite"),
        ("PhantomHandBook_200_Type", "残象", "殘象", "Tacet Discord"),
        ("Main_100_1", "清风是风卫队巡查官。", "清風是風衛隊巡查官。", "Qingfeng is a Wind Guard Inspector."),
        ("Main_100_2", "清风驻守北境。", "清風駐守北境。", "Qingfeng guards Northland."),
        (
            "Main_100_3",
            "风卫队巡查官与清风同行。",
            "風衛隊巡查官與清風同行。",
            "The Wind Guard Inspector travels with Qingfeng.",
        ),
        ("Main_100_4", "清风再次挥出风刃。", "清風再次揮出風刃。", "Qingfeng unleashes the Wind Blade again."),
        ("Side_200_1", "风刃划过夜空。", "風刃劃過夜空。", "The wind edge cuts the night."),
        (
            "Side_200_2",
            "风卫队巡查官记录风刃。",
            "風衛隊巡查官記錄風刃。",
            "The Wind Guard Inspector records the gale edge.",
        ),
        (
            "Side_200_3",
            "风刃与风卫队巡查官。",
            "風刃與風衛隊巡查官。",
            "The wind slash and the Wind Guard Inspector.",
        ),
    ]
    for idx, lang in enumerate(("zh-Hans", "zh-Hant", "en")):
        _write_json(
            root / "Textmaps" / lang / "multi_text" / "MultiText.json",
            [
                {"Id": row[0], "Content": row[idx + 1], "RedirectDbIndex": 0}
                for row in rows
            ],
        )
    return root


def test_combat_clone_does_not_compete_with_resonator_in_translation(tmp_path: Path):
    from wuwaterm.knowledge_runtime import KnowledgeRuntime
    from wuwaterm.lookup import TermService

    root = _write_structured_wutheringdata(tmp_path / "structured")
    path = root / "BinData" / "role" / "roleinfo.json"
    roles = json.loads(path.read_text(encoding="utf-8"))
    roles.append({"Id": 1000, "RoleType": 2, "Name": "RoleInfo_1001_Name"})
    _write_json(path, roles)
    terms = tmp_path / "terms.db"
    _build_synthetic_terms_db(terms)
    kb = tmp_path / "structured.db"
    build_knowledge_database(root, kb, terms_db_path=terms, source_provenance=_provenance())

    with closing(TermService(terms)) as service, closing(KnowledgeRuntime(kb)) as runtime:
        for surface in ("清风", "清風"):
            text = f"鸣潮{surface}"
            result = runtime.query_candidates_with_revision(service, text, source_to_chinese=False)
            assert [c.entity_id for c in result.candidates if c.entity_type == "resonator"] == [
                "resonator:1001"
            ]
            locked = runtime.query_candidates_with_revision(
                service, text, locked_surfaces=(surface,), source_to_chinese=False
            )
            assert any(
                fact.anchored and fact.entity_id == "resonator:1001" and fact.hint == "pronoun: she/her"
                for fact in locked.structured_facts
            )


def test_archive_mining_tables_and_reader_queries(tmp_path: Path):
    root = _write_structured_wutheringdata(tmp_path / "structured")
    kb_path = tmp_path / "structured.db"
    stats = build_knowledge_database(
        root,
        kb_path,
        terms_db_revision="a" * 64,
        source_provenance=_provenance(),
    )
    assert stats.archive_cards > 0
    assert stats.dossiers == stats.archive_cards
    assert stats.zh_hant_aliases > 0
    assert stats.surface_prior_rows > 0
    assert stats.sense_rows > 0
    with closing(sqlite3.connect(kb_path)) as conn:
        # Competing senses are preserved instead of collapsing to one.
        senses = conn.execute(
            "SELECT en_norm, field_role FROM kb_senses WHERE surface_zh = '风刃'"
        ).fetchall()
    assert len({en for en, _ in senses}) >= 2 and len({role for _, role in senses}) >= 2
    assert stats.phrase_rows >= 1

    with KnowledgeBaseReader(kb_path, expected_terms_db_revision="a" * 64) as reader:
        assert reader.has_structured_tables is True
        hans = reader.query_surface_prior("清风")
        hant = reader.query_surface_prior("清風", script="zh-Hant")
        assert hans and hans[0].script == "Hans"
        assert hant and hant[0].script == "Hant"
        assert any(row.field_family == "resonator" for row in hant)
        assert reader.query_surface_prior("清风", script="Hant") == ()
        # CV names are a hard shield; official core names never are.
        assert reader.is_negative_shield("聲優甲") == "hard"
        assert reader.is_negative_shield("清风") == "none"
        # A CV with both a Chinese and a Latin spelling shields the Latin one
        # too, and every casing of it matches the NOCASE-stored surface.
        assert reader.is_negative_shield("VA Alpha") == "hard"
        assert reader.is_negative_shield("va alpha", script="en") == "hard"
        va_rows = reader.query_surface_prior("VA ALPHA")
        assert va_rows and {row.script for row in va_rows} == {"Latn"}
        # The batch path (WHERE surface IN (...)) is case-insensitive as well.
        batched = reader._load_surface_priors({"VA Alpha", "va alpha", "VA ALPHA"})
        assert set(batched) == {"va alpha"}
        assert {row.surface for row in batched["va alpha"]} == {"VA Alpha"}
        # A pure-Latin CV name is Latn (not Hans) and matches case-insensitively.
        latin = reader.query_surface_prior("Rebecca Yeo")
        assert latin and {row.script for row in latin} == {"Latn"}
        assert reader.is_negative_shield("rebecca yeo") == "hard"
        assert reader.is_negative_shield("REBECCA YEO", script="en") == "hard"
        # A shared simplified/traditional CJK spelling is stored under both scripts.
        shared_hans = reader.query_surface_prior("石川由依", script="zh-Hans")
        shared_hant = reader.query_surface_prior("石川由依", script="zh-Hant")
        assert shared_hans and shared_hant
        assert reader.is_negative_shield("石川由依", script="zh-Hant") == "hard"
        # A traditional-only spelling is not served under the simplified script.
        assert reader.query_surface_prior("清風", script="Hans") == ()
        # Official compound phrase verified by the corpus.
        phrases = reader.query_phrases("风卫队巡查官守护此处。")
        assert any(phrase.phrase_zh == "风卫队巡查官" for phrase in phrases)
        rows = reader.query_entity_pronouns(["role:1001", "resonator:1001", "resonator:1001"])
        assert [(r["entity_id"], r["pronoun"]) for r in rows] == [("resonator:1001", "she/her")]
        assert reader.query_entity_pronouns(["role:1001"]) == ()
        # Native zh-Hant alias hit on the existing resonator entity (清風 folds to
        # the ordinary word 清风, so like 清风 it requires domain context).
        assert reader.query("清風") == ()
        assert any(
            candidate.entity_id == "resonator:1001"
            for candidate in reader.query("鳴潮清風")
        )
        # A CV name never surfaces as an entity candidate.
        assert reader.query("聲優甲") == ()


def test_legacy_v5_artifact_without_structured_tables_still_serves(tmp_path: Path):
    root = _write_structured_wutheringdata(tmp_path / "structured")
    kb_path = tmp_path / "structured.db"
    build_knowledge_database(
        root,
        kb_path,
        terms_db_revision="a" * 64,
        source_provenance=_provenance(),
    )
    with closing(sqlite3.connect(kb_path)) as conn:
        for table in ("kb_dossiers", "kb_surface_prior", "kb_senses", "kb_phrases"):
            conn.execute(f"DROP TABLE {table}")
        conn.commit()

    with KnowledgeBaseReader(kb_path, expected_terms_db_revision="a" * 64) as reader:
        assert reader.has_structured_tables is False
        assert reader.query_surface_prior("清風") == ()
        assert reader.is_negative_shield("聲優甲") == "none"
        assert reader.query_phrases("风卫队巡查官") == ()
        assert reader.query_entity_pronouns(["resonator:1001"]) == ()

    # The metadata still claims the current builder, so verification must
    # report the missing tables instead of silently accepting the artifact.
    with pytest.raises(VerificationError, match="structured tables are missing"):
        verify_knowledge_database(kb_path, expected_terms_db_revision="a" * 64)


def _prior_row(
    field_family: str,
    linked_count: int,
    total_count: int,
    prior: float,
    *,
    script: str = "Hans",
    entity_id: str = "card:1",
) -> SurfacePrior:
    return SurfacePrior(
        surface="surface",
        script=script,
        entity_id=entity_id,
        field_family=field_family,
        linked_count=linked_count,
        total_count=total_count,
        prior=prior,
    )


def test_decide_surface_shield_never_suppresses_core_or_high_linked():
    assert decide_surface_shield(()) == "none"
    assert decide_surface_shield([_prior_row("cv_name", 0, 0, 0.0)]) == "hard"
    # Core official families win even with a zero prior (Dev-16 false positives).
    assert decide_surface_shield([_prior_row("monster", 2, 10, 0.0)]) == "none"
    assert decide_surface_shield([_prior_row("resonator", 140, 406, 0.34)]) == "none"
    assert decide_surface_shield([_prior_row("glossary_term", 786, 4088, 0.19)]) == "none"
    # A well-linked non-core surface is protected as well.
    assert decide_surface_shield([_prior_row("loading_tip", 242, 796, 0.30)]) == "none"
    # Ordinary low-prior words are only soft-shielded.
    assert decide_surface_shield([_prior_row("lore_story", 3, 20, 0.10)]) == "soft"
    assert decide_surface_shield([_prior_row("lore_story", 3, 20, 0.50)]) == "none"
    # A CV row still hard-shields an otherwise ordinary surface...
    assert (
        decide_surface_shield(
            [_prior_row("cv_name", 0, 0, 0.0), _prior_row("lore_story", 3, 20, 0.1)]
        )
        == "hard"
    )
    # ...but never a core official entity.
    assert (
        decide_surface_shield(
            [_prior_row("cv_name", 0, 0, 0.0), _prior_row("resonator", 10, 10, 0.9)]
        )
        == "none"
    )


def test_structured_tables_stay_empty_without_three_language_textmaps(tmp_path: Path):
    from wuwaterm.knowledge_builder import extract_archive_and_mining

    data_dir = _build_synthetic_wutheringdata(tmp_path / "wutheringdata")
    assert extract_archive_and_mining(data_dir).status == "skipped_missing_textmaps"

    kb_path = tmp_path / "knowledge.db"
    stats = build_knowledge_database(
        data_dir,
        kb_path,
        terms_db_revision="a" * 64,
        source_provenance=_provenance(),
    )
    assert stats.archive_cards == 0
    assert stats.dossiers == 0
    assert stats.zh_hant_aliases == 0
    assert stats.surface_prior_rows == 0
    assert stats.sense_rows == 0
    assert stats.phrase_rows == 0

    with KnowledgeBaseReader(kb_path, expected_terms_db_revision="a" * 64) as reader:
        # The tables exist (current schema) but carry no evidence.
        assert reader.has_structured_tables is True
        assert reader.query_surface_prior("任何") == ()
        assert reader.is_negative_shield("任何") == "none"
        assert reader.query_phrases("任何文本") == ()
        assert reader.query_entity_pronouns(["resonator:1603"]) == ()


def test_combat_properties_and_player_expressions_need_independent_game_evidence(tmp_path: Path):
    from dataclasses import replace

    from wuwaterm.domain_knowledge import prepare_prompt_domain_knowledge_candidates
    from wuwaterm.knowledge_builder import load_curated_aliases

    pairs = {
        2: ("生命", "HP"), 4: ("护盾值", "Shield"), 7: ("攻击", "ATK"),
        10011: ("共鸣效率", "Energy Regen"), 11: ("共鸣效率", "Energy Regen"),
        12: ("dnt/内部", "Internal"), 13: ("单语", ""),
    }
    (tmp_path / "BinData").mkdir()
    for index, lang in enumerate(("zh-Hans", "en")):
        _write_json(tmp_path / "Textmaps" / lang / "multi_text/MultiText.json", [
            {"Id": f"PropertyIndex_{sid}_Name", "Content": pair[index]}
            for sid, pair in pairs.items()
        ] + [{
            "Id": "Role_1505_Name", "Content": ("守岸人", "Shorekeeper")[index],
        }, {
            "Id": "InstanceDungeon_308060_MonsterTips",
            "Content": ("全属性伤害提升40%", "40% All-Attribute DMG Bonus")[index],
        }])
    minimal, *_ = extract_knowledge_records(tmp_path)
    assert [e.entity_id for e in minimal] == ["property:all_attribute_bonus"]
    _write_json(tmp_path / "BinData/property/propertyindex.json", [
        {"Id": sid, "Name": f"PropertyIndex_{sid}_Name"} for sid in pairs
    ])
    _write_json(tmp_path / "BinData/role/roleinfo.json", [
        {"Id": 1505, "RoleType": 1, "Name": "Role_1505_Name"},
    ])
    entities, aliases, _, _ = extract_knowledge_records(tmp_path)
    explicit, *_ = extract_knowledge_records(tmp_path, curated_aliases=load_curated_aliases())
    assert explicit == entities
    assert sum(e.entity_type == "community_expression" for e in entities) == 7
    assert {e.entity_id for e in entities if e.entity_type == "property"} == {
        "property:2", "property:4", "property:7", "property:11", "property:all_attribute_bonus",
    }
    path, rev = _create_kb(tmp_path, "combat.db", entities, aliases=aliases)
    verify_knowledge_database(path, expected_terms_db_revision=rev)
    with closing(sqlite3.connect(path)) as conn:
        for table in ("kb_fts_trigram", "kb_short_ngrams"):
            assert conn.execute(
                f"SELECT count(*) FROM {table} JOIN kb_entities USING(entity_id) "
                "WHERE entity_type IN ('property', 'community_expression') OR surface = 'ER'"
            ).fetchone() == (0,)
    with KnowledgeBaseReader(path, expected_terms_db_revision=rev) as reader:
        def prompt_pairs(text: str):
            raw = reader.query(text, prose_translation=True, prompt_injection=True)
            return {(c.source_surface, c.en) for c in prepare_prompt_domain_knowledge_candidates(text, raw)}

        assert not prompt_pairs("海风吹过渔村，老船长继续守岸观察潮汐变化。")
        assert ("守岸", "Shorekeeper") in prompt_pairs("今汐和守岸一起打深塔")
        assert prompt_pairs("七丘排轴") == {("排轴", "rotation")}
        for text in (
            "Tune Strain each rotation", "The ER rotation starts at HP tomorrow.", "Shield the ATK sensor.",
            "这次攻击危及生命。", "计算0+1的结果。", "S0R1", "凹分", "速切", "专武", "主C和副C",
            "quickswap rotation", "Energy Regen", "专武0+1，速切凹分",
            "失谐攻击", "谐度攻击", "偏谐专武", "排轴",
            "这次攻击破坏了社区和谐度。", "The ER radio is off-tune.",
        ):
            assert not reader.query(text), text
        for text, target in (
            ("Off-Tune ER", "property:11"), ("Tune Rupture Shield", "property:4"),
            ("谐度破坏攻击", "property:7"), ("七丘0+1", "community:build"),
            ("Tune Break ER", "property:11"), ("梦州共鸣效率", "property:11"),
            ("鸣潮攻击", "property:7"), ("WuWa HP", "property:2"),
            ("拉海洛全属性伤害提升", "property:all_attribute_bonus"),
            ("鸣潮0+1", "community:build"), ("Septimont S0R1", "community:build"),
            ("震谐凹分", "community:score"), ("Lahai-Roi quickswap", "community:swap"),
            ("鸣潮主C", "community:main"),
            ("集谐副C", "community:sub"), ("鸣潮专武", "community:signature"),
            ("七丘排轴", "community:rotation"),
        ):
            raw = reader.query(text, prose_translation=True, prompt_injection=True)
            hits = prepare_prompt_domain_knowledge_candidates(text, raw)
            assert [c.entity_id for c in hits] == [target], (text, raw)
            assert hits[0].requires_domain_context and not hits[0].lock_eligible
            # Direct callers can bypass the reader and omit its context flag.
            surface = hits[0].source_surface
            direct = replace(hits[0], requires_domain_context=False, matched_source_spans=((0, len(surface)),))
            assert not prepare_prompt_domain_knowledge_candidates(surface, [direct]), surface


def test_prompt_reader_skips_fts_for_exact_names_and_aliases(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    path, rev = _create_kb(
        tmp_path, "exact.db",
        [
            _ent("term:1", "term", "今州", "Jinzhou"),
            _ent("weapon:2", "weapon", "北境之锋", "Northern Edge"),
        ],
        aliases=[AliasSpec("weapon:2", "Icebound", "en", "nickname")],
    )

    def unexpected_fts(*args, **kwargs):
        pytest.fail("Prompt retrieval must skip FTS probe extraction and search")

    monkeypatch.setattr("wuwaterm.knowledge_db.extract_fts_probes", unexpected_fts)
    monkeypatch.setattr(KnowledgeBaseReader, "_query_fts_batched", unexpected_fts)
    with KnowledgeBaseReader(path, expected_terms_db_revision=rev) as reader:
        hits = reader.query("Icebound in Jinzhou", prompt_injection=True)
        assert {(c.source_surface, c.evidence_tier) for c in hits} == {
            ("Jinzhou", "exact_surface"), ("Icebound", "exact_alias"),
        }


def test_prompt_reader_reserves_budget_for_exact_hits(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from wuwaterm.knowledge_db import _CHANNEL_WEIGHTS

    # Force the partial above the exact hit independently of BM25 changes.
    monkeypatch.setitem(_CHANNEL_WEIGHTS, "fts5_trigram", 5.0)
    path, rev = _create_kb(tmp_path, "slots.db", [
        _ent("term:1", "term", "深海侍祭之令", "Order of the Deep Acolyte"),
        _ent("term:2", "term", "今州", "Jinzhou"),
    ])
    with KnowledgeBaseReader(path, expected_terms_db_revision=rev) as reader:
        text = "Order of the Deep in 今州"
        assert reader.query_with_evidence(text, max_candidates=1)[0].entity_id == "term:1"
        assert reader.query(text, prose_translation=True, max_candidates=1)[0].evidence_tier == "partial_surface"
        assert not reader.query("Order of the Deep", prose_translation=True, prompt_injection=True)
        hits = reader.query(text, prose_translation=True, prompt_injection=True, max_candidates=1)
        assert [c.entity_id for c in hits] == ["term:2"]


def test_prompt_budget_is_spent_after_collisions(tmp_path: Path):
    from wuwaterm.domain_knowledge import prepare_prompt_domain_knowledge_candidates

    names = ("今州", "长离", "忌炎", "秧秧", "白芷", "炽霞", "丹瑾", "散华", "吟霖")
    path, rev = _create_kb(tmp_path, "nine.db", [
        _ent(f"term:{i}", "term", name, f"ResonatorUnit{i}") for i, name in enumerate(names)
    ])
    text = "鸣潮：" + "、".join(names)
    with KnowledgeBaseReader(path, expected_terms_db_revision=rev) as reader:
        raw = reader.query(text, prose_translation=True, prompt_injection=True, use_graph=False)
        assert len(raw) == 9
        # A merged request may already name the first eight through locks.
        selected = prepare_prompt_domain_knowledge_candidates(
            text, raw, locked_surfaces=tuple(c.source_surface for c in raw[:8])
        )
        assert [c.entity_id for c in selected] == [raw[8].entity_id]


def test_atomic_facts_exact_names_and_prompt_admission(tmp_path: Path):
    from wuwaterm.application import build_translator

    root, terms, db, revision = _synthetic_kb(tmp_path)
    with KnowledgeBaseReader(db, expected_terms_db_revision=revision) as reader:
        before = reader.entity_count()
    role_path = root / "BinData/role/roleinfo.json"
    roles = json.loads(role_path.read_text(encoding="utf-8"))
    next(row for row in roles if row["Id"] == 1402)["SkillBranchIds"] = [1, 2]
    _write_json(role_path, roles)
    _write_json(root / "BinData/skill/skillbranch.json", [
        {"Id": 1, "Name": "first"}, {"Id": 2, "Name": "second"},
    ])
    _write_json(root / "BinData/skillTree/roleskillfighttrick.json", [
        {"Id": 3, "RoleId": 1402, "SkillDesc": [4]},
    ])
    _write_json(root / "BinData/skillTree/skillinput.json", [{"Id": 4, "Description": "gain"}])
    _write_json(root / "BinData/favor/favorword.json", [
        {"Id": 5, "RoleId": 1402, "Title": "about", "Content": "line"},
        {"Id": 6, "RoleId": 1402, "Title": "other", "Content": "owner"},
    ])
    pairs = {
        "first": ("共鸣模态·星火", "Resonance Mode - Spark"),
        "second": ("共鸣模态·流光", "Resonance Mode - Gleam"),
        "gain": ("回复【月影】", "The skill recovers Moonshade."),
        "about": ("关于艾琳·其一", "About Erin I"),
        "line": ("艾琳教授是我的老师。", "Professor Erin taught me."),
        "other": ("关于森露", "About Sylva"),
        "owner": ("祂自称是森林的主人。", "Sylva calls itself the forest's owner."),
    }
    for index, lang in enumerate(("zh-Hans", "en")):
        path = root / "Textmaps" / lang / "multi_text" / "MultiText.json"
        rows = json.loads(path.read_text(encoding="utf-8"))
        rows.extend({"Id": k, "Content": v[index]} for k, v in pairs.items())
        _write_json(path, rows)
    stats = build_knowledge_database(root, db, terms_db_path=terms, source_provenance=_provenance())
    assert stats.entities == before + 2
    verify_knowledge_database(db, terms_db_path=terms)
    with closing(sqlite3.connect(db)) as conn:
        for table in ("kb_fts_trigram", "kb_short_ngrams"):
            assert conn.execute(
                f"SELECT count(*) FROM {table} JOIN kb_entities USING(entity_id) "
                "WHERE entity_type='mentioned_npc'"
            ).fetchone() == (0,)
        facts = dict(conn.execute("SELECT fact_text, category FROM kb_atomic_facts"))
        assert set(facts.values()) == {"combat_branch", "combat_mechanic", "favor_address"}
        assert "森露(Sylva)在秧秧语音中代词为「祂」(it)" in facts
        assert all(len(s) <= 75 and "主人" not in s and "rel:" not in s for s in facts)

    translator = build_translator(terms, knowledge_db_path=db)
    try:
        def lines(text: str) -> tuple[str, ...]:
            _, plan = translator.plan_translation(text, to_chinese=True)
            assert plan is not None and plan.domain_knowledge_render is not None
            return plan.domain_knowledge_render.lines

        assert not any("Erin" in s for s in lines("Professor Erin teaches history."))
        assert not set(facts).intersection(lines("Yangyang is here."))
        assert not set(facts).intersection(lines("Yangyang is here.\n\nMoonshade is a book."))
        admitted = lines("Wuthering Waves: Yangyang, Professor Erin, Spark and Moonshade.")
        assert any("Erin=艾琳" in s for s in admitted)
        selected = [s for s in admitted if s in facts]
        assert len(selected) == 2 and len("\n".join(selected)) <= 160
        assert facts[selected[0]] == "combat_branch"
        assert any("月影(Moonshade)" in s for s in lines("Wuthering Waves: Yangyang gains Moonshade."))
        assert any("职称:教授" in s for s in lines("Wuthering Waves: Professor Erin arrived."))

        from unittest.mock import patch

        groups = ("Wuthering Waves: Yangyang gains Moonshade.", "Yangyang is here.") * 3
        statements: list[str] = []
        runtime = translator._knowledge_runtime
        with runtime.read_session(translator.service), runtime._query_session(translator.service) as (reader, _):
            reader._conn.set_trace_callback(statements.append)
            try:
                with patch.object(translator, "_assemble_domain_knowledge", wraps=translator._assemble_domain_knowledge) as assemble:
                    batch = translator.prepare_batch_request(groups, "\n\n".join(groups), to_chinese=True)
                    assert assemble.call_count == 1
            finally:
                reader._conn.set_trace_callback(None)
        assert sum("FROM kb_atomic_facts" in sql for sql in statements) == 1
        assert [
            any(item.gloss in facts for item in refs.items) for refs in batch.group_prompt_references
        ] == [True, False] * 3
    finally:
        translator.close_knowledge_reader()


def test_pre_atomic_database_still_reads_without_facts(tmp_path: Path):
    _, _, db, revision = _synthetic_kb(tmp_path)
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("DROP TABLE kb_atomic_anchors")
        conn.execute("DROP TABLE kb_atomic_facts")
    with KnowledgeBaseReader(db, expected_terms_db_revision=revision) as reader:
        assert reader.query_atomic_facts(("Yangyang",)) == ()
        assert reader.entity_count() > 0
    with pytest.raises(VerificationError, match="missing atomic fact tables"):
        verify_knowledge_database(db, expected_terms_db_revision=revision)


def test_hard_shielded_phrase_does_not_hide_inner_phrase(tmp_path: Path):
    from wuwaterm.domain_knowledge import prepare_prompt_domain_knowledge_candidates
    from wuwaterm.knowledge_runtime import _official_phrase_candidates

    path = tmp_path / "structured.db"
    build_knowledge_database(
        _write_structured_wutheringdata(tmp_path / "structured"), path,
        terms_db_revision="a" * 64, source_provenance=_provenance(),
    )
    with closing(sqlite3.connect(path)) as conn:
        conn.executemany("INSERT INTO kb_phrases VALUES (?, ?, 10, ?, 5)", [
            ("声优甲", "VA Alpha Beta Gamma", 0.98),
            ("甲乙", "Alpha Beta", 0.95), ("乙丙", "Beta Gamma", 0.9),
            ("新特殊回路", "New Special Circuit", 0.85), ("特殊回路", "Special Circuit", 0.92),
        ])
        conn.execute(
            "INSERT INTO kb_surface_prior VALUES ('VA Alpha Beta Gamma', 'Latn', 'cv', 'cv_name', 0, 1, 0)"
        )
        conn.commit()
    with KnowledgeBaseReader(path, expected_terms_db_revision="a" * 64) as reader:
        def admitted(text: str):
            hits = _official_phrase_candidates(reader, text, (), to_chinese=True)
            return {c.en: c.matched_source_spans for c in prepare_prompt_domain_knowledge_candidates(text, hits)}

        assert admitted("Wuthering Waves\n\nnew Special Circuit") == {"Special Circuit": ((21, 36),)}
        assert reader.is_negative_shield("VA Alpha Beta Gamma") == "hard"
        assert admitted("WuWa VA Alpha Beta Gamma") == {"Alpha Beta": ((8, 18),)}
        assert admitted("WuWa VA Alpha Beta Gamma and Beta Gamma") == {
            "Alpha Beta": ((8, 18),), "Beta Gamma": ((29, 39),),
        }
        assert admitted("WuWa New Special Circuit") == {"New Special Circuit": ((5, 24),)}


def test_english_phrase_corroboration(tmp_path: Path):
    from wuwaterm.knowledge_runtime import _official_phrase_candidates
    from wuwaterm.translation_plan import assemble_domain_knowledge, find_surface_span

    path = tmp_path / "structured.db"
    build_knowledge_database(
        _write_structured_wutheringdata(tmp_path / "structured"), path,
        terms_db_revision="a" * 64, source_provenance=_provenance(),
    )
    with closing(sqlite3.connect(path)) as conn:
        conn.executemany("INSERT INTO kb_phrases VALUES (?, ?, 10, ?, 5)", [
            ("新特殊回路", "New Special Circuit", 0.85),
            ("特殊回路", "Special Circuit", 0.8),
            ("无音回路", "Tacet Circuit", 0.9),
            ("矩阵拟态", "Matrix Mimic", 0.9),
            ("普通标题", "Annual Report", 0.79),
            ("传感器", "Detector", 0.95),
        ])
        conn.commit()

    with KnowledgeBaseReader(path, expected_terms_db_revision="a" * 64) as reader:
        def admitted(title: str):
            text = title + ". Please read the following information carefully. " * 3
            hits = _official_phrase_candidates(reader, text, (), to_chinese=True)
            for hit in hits:
                assert find_surface_span(text, (hit.source_surface,)) == hit.matched_source_spans[0]
            return {c.source_surface for c in assemble_domain_knowledge(
                source_text=text, domain_knowledge_candidates=hits, to_chinese=True,
            ).selected_candidates}

        assert admitted("Special Circuits and Matrix Mimic") == {"Special Circuits", "Matrix Mimic"}
        assert admitted(
            "Special Circuits and Matrix Mimic.\n\nFix the special circuit on your board"
        ) == {"Matrix Mimic"}
        assert not admitted("Use Tacet Circuits and tacet circuit")
        assert not admitted("Special Circuit and Special Circuits")
        assert not admitted("New Special Circuit and New Special Circuit")
        assert admitted("New Special Circuit and Special Circuit") == {
            "New Special Circuit", "Special Circuit",
        }
        assert not admitted("Special Circuits and Annual Report")
        assert not admitted("Special Circuits and matrix mimic")
        assert not admitted("Special Circuits.\n\nMatrix Mimic")
        assert not reader.query_phrases("Detectors", to_chinese=True)
        assert not reader.query_phrases("Special Circuits", to_chinese=False)
