"""Entries added through ``CORE_TERM_KEYS``: 飞讯摆件 -> WavesLine Decor
and the 3.7 version title.

The three original members of ``CORE_TERM_KEYS`` are stable system names that
no BinData Name field carries, so they are read straight from the pinned text
map. This module covers the entries added beside them and, just as importantly,
what the mechanism must not grow: a second record for an identical mirror key,
or a bare fragment of a brand or title becoming a dictionary term.

The whole build path is real here: a fixture in the pinned Arikatsu layout goes
through ``iter_records`` and ``create_database`` into ``TermService``, and the
sentence assertions call the same ``prepare_text``/lock/restore functions the
translation path calls. A key the builder never looks up fails this module.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from wuwaterm.builder import ARIKATSU_BIN_SPECS, iter_records
from wuwaterm.constants import (
    CATEGORY_ORDER,
    CORE_TERM_KEYS,
    OFFICIAL_ANNOUNCEMENT_SOURCE_FILE,
    OFFICIAL_ANNOUNCEMENT_TERMS,
    SOURCE_PROFILES,
)
from wuwaterm.data_source import SourceProvenance
from wuwaterm.db import connect, create_database
from wuwaterm.lookup import TermService
from wuwaterm.normalize import normalize_text
from wuwaterm.sentence import SentenceTranslator
from wuwaterm.protected_text import ProtectedStructure, ProtectedText

BRAND_ZH = "飞讯摆件"
BRAND_EN = "WavesLine Decor"
# The official saved pair for the 3.7 version title, verbatim from the pinned
# snapshot: U+FF0C inside the Chinese title, ASCII comma inside the English one.
VERSION_ZH = "镜锁妄世，心照红尘"
VERSION_EN = "Prism's Illusion, Heart's Illumination"
# Bare achievement name: the same snapshot's other official wording.
BARE_VERSION_ZH = "心照红尘"
BARE_VERSION_EN = "To the Mortal World, a Burning Heart"
MAPMARK_ZH = "扶风转标"
MAPMARK_EN = "Gravity Calibrator"
# The 3.7 pairing for 徽记 is the same English as 羁旅印章's, so /tr Sigil must
# still answer with both Chinese names instead of collapsing to one.
SIGIL_MARK_ZH = "徽记"
SIGIL_MARK_EN = "Sigil"

ORIGINAL_CORE_KEYS = (
    "LoadingTipsText_1005_Title",
    "Term850082_Title",
    "OccupationConfig_漂泊者_Name",
)

# One saved pair per key, exactly as the pinned snapshot stores it. The mirror
# key (PrefabTextItem_2083276822_Text) carries the same pair upstream on
# purpose: it must stay out of the dictionary, so the row count asserts it.
UPSTREAM_TEXT = {
    "LoadingTipsText_1005_Title": ("共鸣者", "Resonator"),
    "Term850082_Title": ("声骸", "Echo"),
    "OccupationConfig_漂泊者_Name": ("漂泊者", "Rover"),
    "Personalize_Card": ("羁旅印章", "Sigil"),
    "WeRougeBuffTriggerNameDivineDamage": (SIGIL_MARK_ZH, SIGIL_MARK_EN),
    "FunctionMenu_10130_FunctionName": ("飞讯", "WavesLine"),
    "ItemType_ChatTheme": ("飞讯主题", "WavesLine Theme"),
    "ItemType_ChatCharm": (BRAND_ZH, BRAND_EN),
    "ItemType_ChatBg": ("聊天背景", "Chat Background"),
    "ItemType_ChatBubble": ("聊天气泡", "Chat Bubble"),
    "HelpText_694_Title": ("历程回顾模式", "Replay Mode"),
    "VisionFetterTitle": ("合鸣效果", "Sonata Effect"),
    "VisionSkinTitleText": ("声骸异相", "Phantom Appearance"),
    "BackgroundCard_80065030_Title": ("舞台时刻！", "Showtime!"),
    "BackgroundCard_80065016_Title": ("匿于宙海的星光", "Concealed Starlight"),
    "AchievementGroup_1013_Title": ("万相归心境", "All Forms in One Heart"),
    "PlayerHead_82000019_Name": ("羊咩祝福", "Wooly's Blessing"),
    "PlayerHead_82000018_Name": ("推布布", "Abby Tossing"),
    "MotorSticker_89103070_Name": ("落日狐影", "Fox Shadow at Sunset"),
    "MotorDecorations_89300004_Name": ("心团子", "Hsin Cube"),
    "OrnamentName_80871006": ("布是偶", "Not Even Close"),
    "OrnamentName_80870016": ("何处梦清辉", "Where Dreams Shine Clear"),
    "FlySkinConfig_84100004_Name": ("缀星纺宙之缍", "Cosmic Spindle"),
    "PrefabTextItem_2083276822_Text": (BRAND_ZH, BRAND_EN),
    "Advertising_VersionTitle_37": (VERSION_ZH, VERSION_EN),
    "MapMark_170100_MarkTitle": (MAPMARK_ZH, MAPMARK_EN),
    "Term850078_Title": ("无音区", "Tacet Field"),
    "Term850079_Title": ("索拉里斯", "Solaris"),
    "Term850093_Title": ("瑝珑", "Huanglong"),
    "Influence_998_Title": ("残星会", "Fractsidus"),
    # Official labels pinned in CORE_TERM_KEYS because the BinData specs do not
    # register them. Each surface also occurs under unrelated TextMap keys in
    # the real snapshot, and those keys stay unimported.
    "Text_RoleFragment_Text": ("回音频段", "Waveband"),
    "DetectionText_0_Text": ("轻波级", "Common Class"),
    "DetectionText_1_Text": ("巨浪级", "Elite Class"),
    "DetectionText_2_Text": ("怒涛级", "Overlord Class"),
    "DetectionText_3_Text": ("海啸级", "Calamity Class"),
    "PropertyIndex_11_Name": ("共鸣效率", "Energy Regen"),
    "FavorRoleInfo_1203_Country": ("新联邦", "New Federation"),
    "FavorRoleInfo_1304_TalentName": ("寒尽觉春生", "Thawborn Renewal"),
    "MapMark_3760001_MarkTitle": ("梦构狐像", "Dream Fox Statue"),
    "Tutorial_34369_Title": ("衍世千瓣", "Thousandfold Petals"),
    # Mirror key carrying the identical pair, and the bare achievement name
    # with different official English: neither may become a second row.
    "LoadingTipsText_901401_Title": (VERSION_ZH, VERSION_EN),
    "Achievement_200691_Name": (BARE_VERSION_ZH, BARE_VERSION_EN),
}


def _write_arikatsu_tree(root: Path, texts: dict[str, tuple[str, str]]) -> Path:
    """Write the minimal Textmaps/BinData layout ``iter_arikatsu_records`` reads."""
    for lang, index in (("zh-Hans", 0), ("en", 1)):
        text_map = root / "Textmaps" / lang / "multi_text" / "MultiText.json"
        text_map.parent.mkdir(parents=True, exist_ok=True)
        rows = [{"Id": key, "Content": pair[index]} for key, pair in texts.items()]
        text_map.write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
    for spec in ARIKATSU_BIN_SPECS:
        config = root / "BinData" / spec.config_file
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text("[]\n", encoding="utf-8")
    return root


def _build(tmp_path: Path, texts: dict[str, tuple[str, str]]) -> Path:
    data_dir = _write_arikatsu_tree(tmp_path / "wutheringdata", texts)
    profile = SOURCE_PROFILES["arikatsu"]
    db_path = tmp_path / "terms.db"
    create_database(
        db_path,
        iter_records(data_dir, profile.name),
        source_profile=profile,
        source_provenance=SourceProvenance(
            profile=profile.name,
            repo_url=profile.repo_url,
            commit=profile.pinned_commit,
            game_version="fixture-unavailable",
            resource_version="fixture-unavailable",
            changelist="fixture-unavailable",
        ),
    )
    return db_path


@pytest.fixture()
def core_term_db(tmp_path: Path) -> Path:
    return _build(tmp_path, UPSTREAM_TEXT)


def _direct_rows(db_path: Path) -> dict[str, object]:
    with connect(db_path) as conn:
        rows = conn.execute(
            "SELECT * FROM terms WHERE source_file = ?",
            ("Textmaps/multi_text/MultiText.json",),
        ).fetchall()
    return {row["text_key"]: row for row in rows}


def test_world_region_faction_and_field_names_register_exact_rows(core_term_db: Path):
    rows = _direct_rows(core_term_db)
    expected = {
        "Term850078_Title": ("无音区", "Tacet Field", "core_term"),
        "Term850079_Title": ("索拉里斯", "Solaris", "core_term"),
        "Term850093_Title": ("瑝珑", "Huanglong", "location"),
        "Influence_998_Title": ("残星会", "Fractsidus", "core_term"),
    }
    service = TermService(core_term_db)
    for key, (zh, en, category) in expected.items():
        row = rows[key]
        assert (row["zh"], row["en"], row["category"]) == (zh, en, category)
        assert row["priority"] == CATEGORY_ORDER[category]
        hit = service.lookup_exact(zh)
        assert hit.exact and hit.best.entry.en == en


def test_chat_charm_key_registers_one_core_term_row(core_term_db: Path):
    rows = _direct_rows(core_term_db)

    # The mirror key holds the same pair upstream and is still not a second row.
    assert set(rows) == set(CORE_TERM_KEYS)

    row = rows["ItemType_ChatCharm"]
    # Same category, priority and normalisation path as the three keys that
    # were already registered; no schema or annotation change.
    assert row["category"] == "core_term"
    assert row["priority"] == CATEGORY_ORDER["core_term"]
    assert (row["zh"], row["en"]) == (BRAND_ZH, BRAND_EN)
    assert row["zh_norm"] == normalize_text(BRAND_ZH)
    assert row["en_norm"] == normalize_text(BRAND_EN)


def test_chat_charm_is_an_exact_entry_in_both_directions(core_term_db: Path):
    service = TermService(core_term_db)

    zh_hit = service.lookup_exact(BRAND_ZH)
    assert zh_hit.exact
    assert zh_hit.best.entry.en == BRAND_EN
    assert zh_hit.best.entry.category == "core_term"

    en_hit = service.lookup_exact(BRAND_EN)
    assert en_hit.exact
    assert en_hit.best.entry.zh == BRAND_ZH
    assert en_hit.best.entry.category == "core_term"


def test_map_mark_registers_a_location_term_and_locks(core_term_db: Path):
    rows = _direct_rows(core_term_db)
    row = rows["MapMark_170100_MarkTitle"]
    assert row["category"] == "location"
    assert row["priority"] == CATEGORY_ORDER["location"]
    assert (row["zh"], row["en"]) == (MAPMARK_ZH, MAPMARK_EN)
    assert row["zh_norm"] == normalize_text(MAPMARK_ZH)
    assert row["en_norm"] == normalize_text(MAPMARK_EN)

    service = TermService(core_term_db)
    for query, expected_en in ((MAPMARK_ZH, MAPMARK_EN), (MAPMARK_EN, MAPMARK_EN)):
        hit = service.lookup_exact(query)
        assert hit.exact and hit.best.entry.category == "location"
    assert service.lookup_exact(MAPMARK_ZH).best.entry.en == MAPMARK_EN

    translator = SentenceTranslator(core_term_db)
    source = translator.prepare_text(f"前方有{MAPMARK_ZH}，先启动它。")
    locked = translator._lock_terms_with_references(source, to_chinese=False)
    assert (MAPMARK_ZH, MAPMARK_ZH, MAPMARK_EN, "location") in {
        ref.as_tuple() for ref in locked.references
    }


@pytest.mark.parametrize(
    ("key", "category"),
    [
        ("Text_RoleFragment_Text", "core_term"),
        ("DetectionText_0_Text", "core_term"),
        ("DetectionText_1_Text", "core_term"),
        ("DetectionText_2_Text", "core_term"),
        ("DetectionText_3_Text", "core_term"),
        ("PropertyIndex_11_Name", "core_term"),
        ("FavorRoleInfo_1203_Country", "core_term"),
        ("FavorRoleInfo_1304_TalentName", "core_term"),
        ("MapMark_3760001_MarkTitle", "location"),
        ("Tutorial_34369_Title", "core_term"),
    ],
)
def test_official_label_keys_register_their_exact_row(
    core_term_db: Path, key: str, category: str
):
    zh, en = UPSTREAM_TEXT[key]
    row = _direct_rows(core_term_db)[key]
    assert (row["zh"], row["en"], row["category"]) == (zh, en, category)
    assert row["priority"] == CATEGORY_ORDER[category]
    hit = TermService(core_term_db).lookup_exact(zh)
    assert hit.exact and hit.best.entry.en == en


def test_chat_charm_references_into_english_and_locks_into_chinese(
    core_term_db: Path,
):
    translator = SentenceTranslator(core_term_db)

    # Every call goes through prepare_text(), the same preparation translate()
    # applies, so the surfaces are matched against real user text.
    zh_source = translator.prepare_text(f"新版本上架了{BRAND_ZH}，可以在外观里查看。")
    zh_locked = translator._lock_terms_with_references(zh_source, to_chinese=False)
    assert (BRAND_ZH, BRAND_ZH, BRAND_EN, "core_term") in {
        ref.as_tuple() for ref in zh_locked.references
    }

    en_source = translator.prepare_text(f"Claim the new {BRAND_EN} from the event.")
    en_locked = translator._lock_terms_with_references(en_source, to_chinese=True)
    assert len(en_locked.locks) == 1
    placeholder, lock_zh, lock_en = en_locked.locks[0]
    assert (lock_zh, lock_en) == (BRAND_ZH, BRAND_EN)
    assert en_locked.locked_text == f"Claim the new {placeholder} from the event."
    restored = en_locked.restore(en_locked.locked_text, to_en=False)
    assert BRAND_ZH in restored
    assert BRAND_EN not in restored


def test_wavesline_and_announcement_ui_core_terms_register_and_reference(
    core_term_db: Path,
):
    rows = _direct_rows(core_term_db)
    expected = {
        "Personalize_Card": ("羁旅印章", "Sigil", "core_term"),
        "WeRougeBuffTriggerNameDivineDamage": (SIGIL_MARK_ZH, SIGIL_MARK_EN, "core_term"),
        "FunctionMenu_10130_FunctionName": ("飞讯", "WavesLine", "core_term"),
        "ItemType_ChatTheme": ("飞讯主题", "WavesLine Theme", "core_term"),
        "ItemType_ChatBg": ("聊天背景", "Chat Background", "core_term"),
        "ItemType_ChatBubble": ("聊天气泡", "Chat Bubble", "core_term"),
        "HelpText_694_Title": ("历程回顾模式", "Replay Mode", "core_term"),
        "VisionFetterTitle": ("合鸣效果", "Sonata Effect", "core_term"),
        "VisionSkinTitleText": ("声骸异相", "Phantom Appearance", "core_term"),
        "BackgroundCard_80065030_Title": ("舞台时刻！", "Showtime!", "item"),
        "BackgroundCard_80065016_Title": ("匿于宙海的星光", "Concealed Starlight", "item"),
        "AchievementGroup_1013_Title": ("万相归心境", "All Forms in One Heart", "item"),
        "PlayerHead_82000019_Name": ("羊咩祝福", "Wooly's Blessing", "item"),
        "PlayerHead_82000018_Name": ("推布布", "Abby Tossing", "item"),
        "MotorSticker_89103070_Name": ("落日狐影", "Fox Shadow at Sunset", "item"),
        "MotorDecorations_89300004_Name": ("心团子", "Hsin Cube", "item"),
        "OrnamentName_80871006": ("布是偶", "Not Even Close", "item"),
        "OrnamentName_80870016": ("何处梦清辉", "Where Dreams Shine Clear", "item"),
        "FlySkinConfig_84100004_Name": ("缀星纺宙之缍", "Cosmic Spindle", "item"),
    }
    service = TermService(core_term_db)
    for key, (zh, en, category) in expected.items():
        row = rows[key]
        assert (row["zh"], row["en"], row["category"]) == (zh, en, category)
        hit = service.lookup_exact(zh)
        assert hit.exact and hit.best.entry.en == en

    # Both Chinese names that share the English Sigil stay reachable.
    sigil = service.lookup_exact(SIGIL_MARK_EN)
    assert sigil.exact
    assert {candidate.entry.zh for candidate in sigil.candidates} >= {
        "羁旅印章",
        SIGIL_MARK_ZH,
    }

    with connect(core_term_db) as conn:
        supplement_rows = conn.execute(
            "SELECT zh, en, category, source_id FROM terms WHERE source_file = ?",
            (OFFICIAL_ANNOUNCEMENT_SOURCE_FILE,),
        ).fetchall()
    assert {
        (row["zh"], row["en"], row["category"], row["source_id"])
        for row in supplement_rows
    } == set(OFFICIAL_ANNOUNCEMENT_TERMS)

    # The combat-teaching pairs the 3.7 build retired stay out: 协奏技能 is the
    # current Concerto Skill and Frostbite is an ordinary noun as well.
    for retired in ("连携技能", "冰痕"):
        assert retired not in {row["zh"] for row in supplement_rows}
        assert not service.lookup_exact(retired).exact

    translator = SentenceTranslator(core_term_db)
    bare = translator._lock_terms_with_references(
        translator.prepare_text("打开飞讯查看飞讯外观、月影溯环与布是偶。"),
        to_chinese=False,
    )
    bare_tuples = {ref.as_tuple() for ref in bare.references}
    assert ("飞讯", "飞讯", "WavesLine", "core_term") in bare_tuples
    assert ("飞讯外观", "飞讯外观", "WavesLine Looks", "core_term") in bare_tuples
    assert ("月影溯环", "月影溯环", "Moonlit Ring", "item") in bare_tuples
    assert ("布是偶", "布是偶", "Not Even Close", "item") in bare_tuples


def test_version_title_registers_one_row_and_keeps_mirror_and_bare_name_out(
    core_term_db: Path,
):
    rows = _direct_rows(core_term_db)

    # The mirror key carries the identical pair and the bare 心照红尘 has its
    # own different official English; neither is a dictionary entry.
    assert set(rows) == set(CORE_TERM_KEYS)

    row = rows["Advertising_VersionTitle_37"]
    assert row["category"] == "core_term"
    assert row["priority"] == CATEGORY_ORDER["core_term"]
    assert (row["zh"], row["en"]) == (VERSION_ZH, VERSION_EN)
    assert row["zh_norm"] == normalize_text(VERSION_ZH)
    assert row["en_norm"] == normalize_text(VERSION_EN)

    service = TermService(core_term_db)
    # Lookup keys are NFKC-folded on both sides, so the title is exact in the
    # saved spelling and in the ASCII-comma spelling a user may type.
    for zh in (VERSION_ZH, "镜锁妄世,心照红尘"):
        zh_hit = service.lookup_exact(zh)
        assert zh_hit.exact
        assert zh_hit.best.entry.en == VERSION_EN
    en_hit = service.lookup_exact(VERSION_EN)
    assert en_hit.exact
    assert en_hit.best.entry.zh == VERSION_ZH
    assert not service.lookup_exact(BARE_VERSION_ZH).exact


def test_version_title_references_and_locks_while_html_stays_raw_exact(
    core_term_db: Path,
):
    translator = SentenceTranslator(core_term_db)

    # The announcement line keeps its U+FF0C; prepare_text folds it to ASCII,
    # so this reference exists only because the prepared plain-text path also
    # compares the stored raw surface's NFKC spelling (the flag the translate
    # path passes). Bare 心照红尘 stays out of the dictionary and out of refs.
    zh_source = translator.prepare_text(f"全新3.7版本「{VERSION_ZH}」即将开启！")
    assert "，" not in zh_source and "," in zh_source
    zh_locked = translator._lock_terms_with_references(
        zh_source, to_chinese=False, allow_nfkc_spelling=True
    )
    assert (VERSION_ZH, VERSION_ZH, VERSION_EN, "core_term") in {
        ref.as_tuple() for ref in zh_locked.references
    }
    bare = translator._lock_terms_with_references(
        translator.prepare_text(f"「{BARE_VERSION_ZH}」即将开启！"),
        to_chinese=False,
        allow_nfkc_spelling=True,
    )
    assert bare.references == ()

    # en→zh keeps the pair as one span; the comma inside the title does not
    # split it, and restore returns the official Chinese title.
    en_source = translator.prepare_text(f"Version 3.7 {VERSION_EN} is coming.")
    en_locked = translator._lock_terms_with_references(en_source, to_chinese=True)
    assert len(en_locked.locks) == 1
    placeholder, lock_zh, lock_en = en_locked.locks[0]
    assert (lock_zh, lock_en) == (VERSION_ZH, VERSION_EN)
    assert en_locked.locked_text == f"Version 3.7 {placeholder} is coming."
    assert VERSION_ZH in en_locked.restore(en_locked.locked_text, to_en=False)

    # Protected text is not prepared, so its raw U+FF0C segment matches the
    # raw dictionary surface exactly. An ASCII-comma variant inside protected
    # text has no NFKC candidate by design (protected text keeps exact
    # matching): that is a stated source boundary, not full coverage.
    raw_protected = ProtectedText(
        ("", f"全新3.7版本「{VERSION_ZH}」即将开启！", ""),
        (ProtectedStructure("<b>"), ProtectedStructure("</b>")),
    )
    raw_locked = translator._lock_protected_terms_with_references(
        raw_protected, to_chinese=False
    )
    assert (VERSION_ZH, VERSION_ZH, VERSION_EN, "core_term") in {
        ref.as_tuple() for ref in raw_locked.references
    }

    ascii_protected = ProtectedText(
        ("", "全新3.7版本「镜锁妄世,心照红尘」即将开启！", ""),
        (ProtectedStructure("<b>"), ProtectedStructure("</b>")),
    )
    ascii_locked = translator._lock_protected_terms_with_references(
        ascii_protected, to_chinese=False
    )
    assert ascii_locked.references == ()


def test_term_glossary_titles_are_imported(tmp_path: Path):
    texts = {
        **UPSTREAM_TEXT,
        "Term260001_Title": ("镇抚司", "Internal Security Agency"),
    }
    rows = _direct_rows(_build(tmp_path, texts))
    row = rows["Term260001_Title"]
    assert (row["zh"], row["en"], row["category"]) == (
        "镇抚司",
        "Internal Security Agency",
        "core_term",
    )
    hit = TermService(_build(tmp_path / "second", texts)).lookup_exact("镇抚司")
    assert hit.exact and hit.best.entry.en == "Internal Security Agency"


def test_missing_upstream_key_still_skips_and_keeps_the_original_three(
    tmp_path: Path,
):
    added_keys = set(CORE_TERM_KEYS) - set(ORIGINAL_CORE_KEYS)
    texts = {key: pair for key, pair in UPSTREAM_TEXT.items() if key not in added_keys}

    rows = _direct_rows(_build(tmp_path, texts))

    # Registering a key never makes a build fail when the pinned snapshot has
    # no such row: _record_for_key skips it, exactly as before.
    assert set(rows) == set(ORIGINAL_CORE_KEYS)
