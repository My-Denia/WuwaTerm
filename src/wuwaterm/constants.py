"""Project constants."""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType

# The HTTP API and local-control protocol this Core speaks. One copy because
# the API adapter, the standalone entry point and the Web workbench metadata
# all compare against it.
API_VERSION = "v1"
LOCAL_CONTROL_VERSION = "local-v1"
INSPECT_MAX_SUMMARY_SCALARS = 240


@dataclass(frozen=True)
class SourceProfile:
    name: str
    repo_url: str
    pinned_commit: str
    layout: str
    sparse_paths: tuple[str, ...]
    textmap_root: str
    textmap_record_kind: str
    version_file: str | None = None
    expected_game_version: str | None = None
    expected_resource_version: str | None = None
    expected_changelist: str | None = None
    representative_exact_hits: tuple[tuple[str, str], ...] = ()


SOURCE_PROFILES = {
    "arikatsu": SourceProfile(
        name="arikatsu",
        repo_url="https://github.com/Arikatsu/WutheringWaves_Data.git",
        pinned_commit="fb2fb23e26d5b6ccbae1c5a871e5262ce4704344",
        layout="arikatsu_textmaps",
        sparse_paths=("README.md", "Textmaps", "BinData"),
        textmap_root="Textmaps",
        textmap_record_kind="id_content_arrays",
        version_file="README.md",
        expected_game_version="4.0.0",
        expected_resource_version="4.0.8",
        expected_changelist="9981458",
        # verify_db.py requires this pair to stay single-valued in both
        # directions; after a data move that breaks it, measure another one.
        representative_exact_hits=(("景燃", "Jingran"),),
    ),
    "dimbreath_legacy": SourceProfile(
        name="dimbreath_legacy",
        repo_url="https://github.com/Dimbreath/WutheringData.git",
        pinned_commit="e9234ffe094b2d944d16b222d31102e8ab32d954",
        layout="dimbreath_configdb",
        sparse_paths=("ConfigDB", "TextMap/zh-Hans", "TextMap/en"),
        textmap_root="TextMap",
        textmap_record_kind="multitext_object",
    ),
}

DEFAULT_SOURCE_PROFILE_NAME = "arikatsu"
SOURCE_PROFILE_ENV = "WUWATERM_SOURCE_PROFILE"


def get_source_profile(name: str | None = None) -> SourceProfile:
    if name:
        profile_name = name
    else:
        env_name = os.getenv(SOURCE_PROFILE_ENV)
        profile_name = DEFAULT_SOURCE_PROFILE_NAME if env_name is None else env_name
    try:
        return SOURCE_PROFILES[profile_name]
    except KeyError as exc:
        known = ", ".join(sorted(SOURCE_PROFILES))
        raise ValueError(f"unknown source profile {profile_name!r}; known profiles: {known}") from exc


def source_profile_choices() -> tuple[str, ...]:
    return tuple(sorted(SOURCE_PROFILES))


ACTIVE_SOURCE_PROFILE = get_source_profile()
PINNED_WUTHERINGDATA_COMMIT = ACTIVE_SOURCE_PROFILE.pinned_commit
WUTHERINGDATA_REPO = ACTIVE_SOURCE_PROFILE.repo_url

# ``RedirectDbIndex`` names the sibling TextMap table that holds the official
# text of a record whose inline ``Content`` is only a masked placeholder. Only
# the indexes confirmed against the pinned data are listed; a key with any other
# index is never guessed at.
TEXTMAP_REDIRECT_DIRS: dict[int, str] = {1: "multi_text_1sthalf", 2: "multi_text_2ndhalf"}

# Complete, single-source-of-truth file manifest read from Arikatsu
# WutheringWaves_Data by data_source, builder, knowledge_builder, and
# knowledge_archive.
HTTP_SOURCE_METADATA_FILENAME = ".wuwaterm-source.json"
FLOW_STATE_SOURCE = "BinData/flowState/flowstate.json"
# Archive tables read by ``knowledge_archive.extract_knowledge_archive``.
# Defined once here and folded straight into ``ARIKATSU_REQUIRED_SOURCE_FILES``
# so the archive reader and the HTTP downloader cannot drift apart.
KNOWLEDGE_ARCHIVE_TABLE_PATHS: Mapping[str, str] = MappingProxyType(
    {
        "roleinfo": "BinData/role/roleinfo.json",
        "favorroleinfo": "BinData/favor/favorroleinfo.json",
        "favorword": "BinData/favor/favorword.json",
        "roleskillfighttrick": "BinData/skillTree/roleskillfighttrick.json",
        "skillinput": "BinData/skillTree/skillinput.json",
        "skillbranch": "BinData/skill/skillbranch.json",
        "questtreenode": "BinData/QuestTree/questtreenode.json",
        "questreviewnode": "BinData/QuestReview/questreviewnode.json",
        "favorstory": "BinData/favor/favorstory.json",
        "favorgoods": "BinData/favor/favorgoods.json",
        "roleskin": "BinData/role/roleskin.json",
        "loadingtipstext": "BinData/loadingtips/loadingtipstext.json",
        "geographyhandbook": "BinData/handbook/geographyhandbook.json",
        "monsterinfo": "BinData/monster_Info/monsterinfo.json",
        "monsterhandbook": "BinData/handbook/monsterhandbook.json",
        "phantomhandbook": "BinData/handbook/phantomhandbook.json",
        "animalhandbook": "BinData/handbook/animalhandbook.json",
        "itemhandbook": "BinData/handbook/itemhandbook.json",
        "chiphandbook": "BinData/handbook/chiphandbook.json",
        "nounhandbook": "BinData/handbook/nounhandbook.json",
        "infodisplay": "BinData/infodisplay/infodisplay.json",
        "playertitle": "BinData/PersonalTitle/playertitle.json",
        "plothandbook": "BinData/PlotHandBook/plothandbookconfig.json",
        "country": "BinData/influence/country.json",
        "skill": "BinData/skill/skill.json",
        "termconfig": "BinData/Term/termconfig.json",
        "iteminfo": "BinData/item/iteminfo.json",
    }
)
_ARIKATSU_TEXT_SOURCE_FILES: tuple[str, ...] = (
    "README.md",
    "Textmaps/zh-Hans/multi_text/MultiText.json",
    "Textmaps/en/multi_text/MultiText.json",
    "Textmaps/ja/multi_text/MultiText.json",
    "Textmaps/ko/multi_text/MultiText.json",
    "Textmaps/zh-Hant/multi_text/MultiText.json",
    # RedirectDbIndex targets in the main TextMaps (TEXTMAP_REDIRECT_DIRS).
    "Textmaps/zh-Hans/multi_text_1sthalf/MultiText.json",
    "Textmaps/en/multi_text_1sthalf/MultiText.json",
    "Textmaps/zh-Hant/multi_text_1sthalf/MultiText.json",
    "Textmaps/zh-Hans/multi_text_2ndhalf/MultiText.json",
    "Textmaps/en/multi_text_2ndhalf/MultiText.json",
    "Textmaps/zh-Hant/multi_text_2ndhalf/MultiText.json",
)
_ARIKATSU_CORE_BIN_SOURCE_FILES: tuple[str, ...] = (
    "BinData/PhoneMsg/chatbg.json",
    "BinData/PhoneMsg/chatcharm.json",
    "BinData/PhoneMsg/chatdialog.json",
    "BinData/PhoneMsg/chattheme.json",
    "BinData/QuestTree/questtreechapter.json",
    "BinData/achievement/achievementgroup.json",
    "BinData/activity/activity.json",
    "BinData/adventure_detect/secondaryguidedata.json",
    "BinData/area/area.json",
    "BinData/element_info/elementinfo.json",
    FLOW_STATE_SOURCE,
    "BinData/function/functioncondition.json",
    "BinData/gacha/gachaviewtypeinfo.json",
    "BinData/influence/influence.json",
    "BinData/map/mapperiodicactivity.json",
    "BinData/phantom/phantomfetter.json",
    "BinData/phantom/phantomfettergroup.json",
    "BinData/phantom/phantomitem.json",
    "BinData/phantom/phantomskill.json",
    "BinData/property/propertyindex.json",
    "BinData/quest_chapter/questchapter.json",
    "BinData/questtype/questmaintype.json",
    "BinData/resonate_chain/resonantchain.json",
    "BinData/role/roletag.json",
    "BinData/skill/skilldescription.json",
    "BinData/skill/skilltype.json",
    "BinData/speaker/speaker.json",
    "BinData/weapon/weaponconf.json",
    "BinData/weapon/weaponreson.json",
)
ARIKATSU_REQUIRED_SOURCE_FILES: tuple[str, ...] = (
    *_ARIKATSU_TEXT_SOURCE_FILES,
    *sorted({*_ARIKATSU_CORE_BIN_SOURCE_FILES, *KNOWLEDGE_ARCHIVE_TABLE_PATHS.values()}),
)

CATEGORY_ORDER = {
    "core_term": 0,
    "resonator": 10,
    "weapon": 20,
    "echo": 30,
    "skill": 40,
    "sonata_effect": 50,
    "location": 60,
    "item": 70,
    "speaker": 80,
}

CORE_TERM_KEYS = {
    # Named puppet and manoeuvre. RoleInfo also carries a descriptive combat
    # label for Zapstring (吟霖人偶). Keep that row searchable alongside the
    # actual name in the sigil title and in Yinlin's localized skill text.
    "BackgroundCard_80060016_Title": "core_term",  # 悬丝 -> Zapstring
    "MechaModel_90700009_ManouevreTraitName": "skill",  # 回旋冲刺 -> Spin Boost
    "LoadingTipsText_1005_Title": "core_term",  # 共鸣者 -> Resonator
    "Term850082_Title": "core_term",  # 声骸 -> Echo
    "OccupationConfig_漂泊者_Name": "core_term",  # 漂泊者 -> Rover
    "Personalize_Card": "core_term",  # 羁旅印章 -> Sigil
    "WeRougeBuffTriggerNameDivineDamage": "core_term",  # 徽记 -> Sigil
    "FunctionMenu_10130_FunctionName": "core_term",  # 飞讯 -> WavesLine
    "ItemType_ChatTheme": "core_term",  # 飞讯主题 -> WavesLine Theme
    "ItemType_ChatCharm": "core_term",  # 飞讯摆件 -> WavesLine Decor
    "ItemType_ChatBg": "core_term",  # 聊天背景 -> Chat Background
    "ItemType_ChatBubble": "core_term",  # 聊天气泡 -> Chat Bubble
    "HelpText_694_Title": "core_term",  # 历程回顾模式 -> Replay Mode
    "VisionFetterTitle": "core_term",  # 合鸣效果 -> Sonata Effect
    "VisionSkinTitleText": "core_term",  # 声骸异相 -> Phantom Appearance
    "Advertising_VersionTitle_37": "core_term",  # 镜锁妄世，心照红尘 -> Prism's Illusion, Heart's Illumination
    # A pinned map mark rather than a core system name. The value is still the
    # term category, so it enters lookup and locking as a location.
    "MapMark_170100_MarkTitle": "location",  # 扶风转标 -> Gravity Calibrator
    "MapMark_3760001_MarkTitle": "location",  # 梦构狐像 -> Dream Fox Statue
    # World, region, faction and field names that the Term/Influence tables
    # carry with an exact official pair but the BinData specs do not register.
    "Term850078_Title": "core_term",  # 无音区 -> Tacet Field
    "Term850079_Title": "core_term",  # 索拉里斯 -> Solaris
    "Term850093_Title": "location",  # 瑝珑 -> Huanglong
    "Influence_998_Title": "core_term",  # 残星会 -> Fractsidus
    # Announcement cosmetics whose BinData table also carries unrelated
    # ordinary English words, so the individual verified row is pinned here
    # instead of importing the table.
    "BackgroundCard_80065030_Title": "item",  # 舞台时刻！ -> Showtime!
    "BackgroundCard_80065016_Title": "item",  # 匿于宙海的星光 -> Concealed Starlight
    "AchievementGroup_1013_Title": "item",  # 万相归心境 -> All Forms in One Heart
    "PlayerHead_82000019_Name": "item",  # 羊咩祝福 -> Wooly's Blessing
    "PlayerHead_82000018_Name": "item",  # 推布布 -> Abby Tossing
    "MotorSticker_89103070_Name": "item",  # 落日狐影 -> Fox Shadow at Sunset
    "MotorDecorations_89300004_Name": "item",  # 心团子 -> Hsin Cube
    "OrnamentName_80871006": "item",  # 布是偶 -> Not Even Close
    "OrnamentName_80870016": "item",  # 何处梦清辉 -> Where Dreams Shine Clear
    "FlySkinConfig_84100004_Name": "item",  # 缀星纺宙之缍 -> Cosmic Spindle
    # Official labels the BinData specs do not register, each verified against
    # the pinned TextMap. The TextMap repeats most of these surfaces under
    # unrelated keys, so the individual row is pinned instead of importing the
    # family. 回音频段 is also the surface the knowledge base otherwise reads as
    # the substring 回音 -> Remnant Energy; 巨浪级 is Elite Class (Overlord is
    # 怒涛级); 共鸣效率 is Energy Regen, not a literal "Resonance Efficiency";
    # 新联邦 is one faction name that must not split before 人.
    "Text_RoleFragment_Text": "core_term",  # 回音频段 -> Waveband
    "DetectionText_0_Text": "core_term",  # 轻波级 -> Common Class
    "DetectionText_1_Text": "core_term",  # 巨浪级 -> Elite Class
    "DetectionText_2_Text": "core_term",  # 怒涛级 -> Overlord Class
    "DetectionText_3_Text": "core_term",  # 海啸级 -> Calamity Class
    "PropertyIndex_11_Name": "core_term",  # 共鸣效率 -> Energy Regen
    "FavorRoleInfo_1203_Country": "core_term",  # 新联邦 -> New Federation
    "FavorRoleInfo_1304_TalentName": "core_term",  # 寒尽觉春生 -> Thawborn Renewal
    "Tutorial_34369_Title": "core_term",  # 衍世千瓣 -> Thousandfold Petals
}

OFFICIAL_ANNOUNCEMENT_SOURCE_FILE = "official_announcement"

# Derived name rows. Three builder mechanisms add names no BinData row pairs:
# the Arikatsu Area_<n>_Title keys no area/area.json row references, imported
# from the TextMap as locations; the Advertising_VersionTitle_<n> family from
# the same TextMap, which names a release rather than a glossary meaning; and
# the base pair of a complete four-tier item family, whose source_id is
# ITEM_TIER_BASE_SOURCE_PREFIX plus the Basic-tier row id. Runtime reads a
# row's provenance from these markers (term_classification.is_derived_name_entry).
ARIKATSU_MULTITEXT_SOURCE_FILE = "Textmaps/multi_text/MultiText.json"
AREA_TITLE_KEY_RE = re.compile(r"Area_\d+_Title")
ADVERTISING_VERSION_TITLE_RE = re.compile(r"Advertising_VersionTitle_\d+")
ITEM_TIER_BASE_SOURCE_PREFIX = "tier-base:"

# Official localized surfaces stored beside the Chinese/English pair. The
# files live under Textmaps/<lang>/multi_text/MultiText.json in the upstream
# layout; a language the checkout does not carry stays absent (never guessed).
LOCALIZED_TERM_LANGS: tuple[str, ...] = ("ja", "ko", "zh-Hant")
# Languages that a full upstream build and ``verify_db.py --require-localized-terms``
# always expect to be present. ``zh-Hant`` stays optional here so schema-3
# databases built before native Traditional Chinese support and synthetic
# fixtures without a zh-Hant TextMap continue to verify cleanly; when
# ``zh-Hant`` rows are present, the verifier still checks the coverage floor.
REQUIRED_LOCALIZED_TERM_LANGS: tuple[str, ...] = ("ja", "ko")
# Metadata key carrying the content revision of the localized rows. It is a
# separate identity from the Chinese/English dictionary revision on purpose:
# Core's review basis, the knowledge binding and a personal translation memory
# never move because a localization appeared, while a localization change must
# still be detectable. Client `.wuwaterm` segment caches also key on the
# dictionary `schema_version`, so the one-time schema-2 -> schema-3 upgrade
# re-reviews them once; after that, adding or changing a localization moves
# neither `schema_version` nor the dictionary revision and leaves them valid.
LOCALIZED_TERMS_REVISION_KEY = "localized_terms_revision"
LOCALIZED_TERMS_REVISION_VERSION = "wuwaterm-localized-terms-v1"
# Terms-database builder contract recorded by ``create_database``. Databases
# from before this flag existed are classified by their schema-3 localization
# CHECK: DDL admitting ``zh-Hant`` is current, the older ja/ko-only CHECK
# needs one rebuild. The flag does not enter either dictionary revision.
TERMS_BUILDER_VERSION_KEY = "terms_builder_version"
TERMS_BUILDER_VERSION = "4"

# Paired names from these tables are contextual in running text. Either
# side can be a standalone exact term. Neither is a forced substitution.
REFERENCE_ONLY_BIN_SOURCE_FILES = frozenset(
    {
        "BinData/role/roletag.json",
        "BinData/monster_Info/monsterinfo.json",
        "BinData/activity/activity.json",
        "BinData/adventure_detect/secondaryguidedata.json",
        "BinData/function/functioncondition.json",
        "BinData/achievement/achievementgroup.json",
        "BinData/quest_chapter/questchapter.json",
        "BinData/QuestTree/questtreechapter.json",
    }
)

# Reference-only system/guide tables whose single-word English labels
# (e.g. Gallery, Utilities, Guidebook, Convene, Crafting) overlap ordinary
# English when capitalized at a sentence start or inside a non-game proper
# noun. Their single-word English surfaces stay in the dictionary and fire
# inside paragraphs with official game context, but are withheld from isolated
# non-game paragraphs via term_classification.derived_context_gated_sources.
CONTEXT_GATED_SINGLE_WORD_EN_BIN_SOURCE_FILES = frozenset(
    {
        "BinData/adventure_detect/secondaryguidedata.json",
        "BinData/function/functioncondition.json",
    }
)

# Fixed official bilingual announcement terms with no standalone MultiText key:
# the CMS announcement label that the 3.7 maintenance notice renders as
# 飞讯外观 / WavesLine Looks (absent from client MultiText, 0 zh / 0 en), the
# 3.7 companion-task pair carried inside HelpText_487_Content and
# AdvertisingIntelligence_3010503_ContentText (伴行任务 / Starpath Tasks), and
# the 3.7 reward currency HelpText_516_Title renders as 月影溯环获取方式 /
# How to Obtain Moonlit Rings. Only pairs with no ordinary homograph are listed:
# (zh, en, category, source_id).
#
# 连携技能 / Concerto Skill and 冰痕 / Frostbite are deliberately absent:
# 连携技能 is absent from 3.7 and every bilingual 3.7 skill description carrying
# "Concerto Skill" renders it as 协奏技能, so the pairing would hard-lock a word
# the game no longer uses, and Frostbite also occurs in 39 official English
# strings as an ordinary noun and as a monster prefix ("Frostbite ointment" ->
# 冻伤膏, "Frostbite Coleoid" -> 霜鳞蜃甲), so the pair would override those
# readings in the en->zh direction.
OFFICIAL_ANNOUNCEMENT_TERMS: tuple[tuple[str, str, str, str], ...] = (
    ("飞讯外观", "WavesLine Looks", "core_term", "wavesline_looks"),
    ("伴行任务", "Starpath Task", "core_term", "starpath_task"),
    ("月影溯环", "Moonlit Ring", "item", "moonlit_ring"),
)

# Free-text lock exclusions. The builder counts how often each English
# dictionary surface is locked in official English text and how often the
# parallel official Chinese text carries its official Chinese name. Surfaces
# locked at least FREE_TEXT_LOCK_MIN_OCCURRENCES times with an aligned share
# below FREE_TEXT_LOCK_MAX_ALIGNED_RATIO (numerator, denominator) are stored
# under the metadata key and do not lock in free-text sentence translation.
FREE_TEXT_LOCK_EXCLUSIONS_KEY = "free_text_lock_exclusions"
FREE_TEXT_LOCK_EXCLUSIONS_VERSION = 1
FREE_TEXT_LOCK_MIN_OCCURRENCES = 10
FREE_TEXT_LOCK_MAX_ALIGNED_RATIO = (1, 5)

# Chinese-surface free-text lock exclusions, measured in the zh direction: the
# builder counts how often each Chinese dictionary surface locks in official
# Chinese lines that have a parallel English line, and counts a line aligned
# when the parallel English (casefolded, quote-stripped) carries the surface's
# official English or the English of any record carrying that surface. On the
# 3.7 census (277,917 aligned line pairs) the per-surface aligned share is
# strongly bimodal with a density valley around 0.2 — 74 surfaces sit in
# [0.05,0.15), only 26 in [0.15,0.25), then the density rises again to 676
# surfaces at >=0.95 — so 1/5 is the cut that misclassifies the fewest
# boundary surfaces. N>=10 is where the distribution actually separates: the
# N in [5,9] band shows no valley (one aligned line moves a ratio by 10-20
# points there), and cutting at N>=5 would add 30 surfaces on that noise. The
# values coincide with the English side by convergence from an independent
# distribution, not by copying; they are defined separately so either side
# can move without renegotiating the other.
FREE_TEXT_LOCK_ZH_EXCLUSIONS_KEY = "free_text_lock_exclusions_zh"
FREE_TEXT_LOCK_ZH_EXCLUSIONS_VERSION = 1
FREE_TEXT_LOCK_ZH_MIN_OCCURRENCES = 10
FREE_TEXT_LOCK_ZH_MAX_ALIGNED_RATIO = (1, 5)

# (zh, en) pairs whose English official sentences write in lower case. The
# dictionary stores a speaker label or an item name in title case
# (士兵 = Soldier) although official prose writes "a soldier"; a zh->en prompt
# reference copies the prose spelling so the model does not capitalize it. A
# pair is listed when at least MIN_OCCURRENCES mid-sentence uses exist and fewer
# than MAX_CAPITALIZED_RATIO of them are capitalized. Below that count a name
# official text rarely uses looks like an ordinary word, so the dictionary
# spelling stays.
LOWERCASE_ENGLISH_PAIRS_KEY = "lowercase_english_pairs"
LOWERCASE_ENGLISH_PAIRS_VERSION = 1
LOWERCASE_ENGLISH_MIN_OCCURRENCES = 10
LOWERCASE_ENGLISH_MAX_CAPITALIZED_RATIO = (1, 5)
