"""Single-pass streaming corpus mining over aligned WutheringData MultiText.

Pure builder-layer module: not imported by translation runtime modules.
Builds three compact offline tables in SQLite:
  - ``surface_prior``: contextual official-name grounding rate (``linked / total``),
    plus ``field_family='cv_name', prior=0.0`` negative-shield entries from archives.
  - ``senses``: ambiguous surfaces clustered by TextMap key family and ``field_role``
    (preserves competing senses instead of picking a single default).
  - ``phrases``: archive-derived compound CJK-EN n-gram pairs verified by full-corpus
    Dice and PMI scores.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from contextlib import closing
from dataclasses import dataclass, field
import json
import math
from pathlib import Path
import re
import sqlite3
from typing import Any

from .knowledge_archive import (
    DEFAULT_LANGUAGES,
    EntityCard,
    clean_archive_text,
    is_dirty_text,
    iter_aligned_multitext,
)

MINING_SCHEMA_VERSION = "wuwaterm.knowledge_mining.v1"

_CJK_RUN_RE = re.compile(r"[\u3400-\u9fff]{2,}")
_EN_WORD_RE = re.compile(r"[A-Za-z0-9]+(?:['’-][A-Za-z0-9]+)*")
_QUOTED_CJK_RE = re.compile(r"[「『【《“]([\u3400-\u9fff]{2,10})[」』】》”]")
_ZH_SENT_SPLIT_RE = re.compile(r"[。！？；\n]+")
_EN_SENT_SPLIT_RE = re.compile(r"(?<=[.!?])\s+|\n+")
_SPACE_RE = re.compile(r"\s+")
_HAS_CJK_RE = re.compile(r"[\u3400-\u9fff]")
_PLACEHOLDER_BRACES_RE = re.compile(r"\{[^{}]*\}")

_ZH_TRIM_CHARS = frozenset(
    "的了是在和与并或着过被把从向对将予于而之但冷却也都就很更最这那有不没会能可要去来到说让给为以中上下里内外前后时等啊呢吗吧哦呀嘛且若如其所之此彼每各再又只才"
)
_ZH_STOP_PHRASES = frozenset(
    {
        "一个",
        "一种",
        "一些",
        "什么",
        "怎么",
        "可以",
        "没有",
        "不是",
        "已经",
        "现在",
        "这里",
        "那里",
        "我们",
        "你们",
        "他们",
        "她们",
        "它们",
        "自己",
        "因为",
        "所以",
        "但是",
        "如果",
        "虽然",
        "还是",
        "这个",
        "那个",
        "成为",
        "进行",
        "能够",
        "开始",
        "出现",
        "发现",
        "存在",
        "知道",
        "觉得",
        "希望",
        "时候",
        "之后",
        "之前",
        "一样",
        "一切",
        "所有",
        "任何",
        "无法",
        "非常",
        "已经",
    }
)
_EN_STOPWORDS = frozenset(
    {
        "a",
        "an",
        "the",
        "of",
        "in",
        "on",
        "at",
        "to",
        "for",
        "with",
        "and",
        "or",
        "by",
        "as",
        "is",
        "are",
        "was",
        "were",
        "be",
        "been",
        "being",
        "it",
        "its",
        "his",
        "her",
        "hers",
        "their",
        "theirs",
        "this",
        "that",
        "these",
        "those",
        "from",
        "into",
        "over",
        "under",
        "about",
        "after",
        "before",
        "between",
        "through",
        "during",
        "without",
        "within",
        "not",
        "no",
        "nor",
        "but",
        "if",
        "then",
        "than",
        "so",
        "such",
        "very",
        "can",
        "may",
        "will",
        "would",
        "could",
        "should",
        "has",
        "have",
        "had",
        "do",
        "does",
        "did",
        "he",
        "she",
        "they",
        "we",
        "you",
        "who",
        "whom",
        "whose",
        "which",
        "what",
        "when",
        "where",
        "why",
        "how",
        "all",
        "any",
        "each",
        "every",
        "some",
        "more",
        "most",
        "other",
        "only",
        "also",
        "even",
        "just",
        "still",
        "once",
        "upon",
        "out",
        "up",
        "down",
    }
)

_PRIORITY_SEMANTIC_ROLES = frozenset(
    {
        "role_bio",
        "country",
        "faction",
        "resonance_evaluation",
        "overclocking_report",
        "outfit_bg",
        "geography_region",
        "geography_desc",
        "echo_class",
        "echo_intensity",
        "echo_place",
        "monster_desc",
        "loading_tip_text",
        "glossary_desc",
        "title_desc",
        "skill_resume",
        "favor_story_content",
        "favor_goods_content",
        "info_display_text",
        "handbook_noun_text",
    }
)
_HIGH_SIGNAL_SHORT_ROLES = frozenset(
    {"role_bio", "country", "faction", "geography_region", "echo_class", "title_desc", "outfit_bg"}
)


def classify_key_family(textmap_key: str) -> tuple[str, str]:
    """Classify a TextMap key into ``(key_family, field_role)`` generically."""
    if textmap_key.startswith("FavorRoleInfo_"):
        if textmap_key.endswith("_TalentName"):
            return "FavorRoleInfo_TalentName", "resonance_ability"
        if textmap_key.endswith("_Info"):
            return "FavorRoleInfo_Info", "role_bio"
        if textmap_key.endswith(("_CN", "_JP", "_KO", "_EN")):
            return "FavorRoleInfo_CV", "cv_name"
        if textmap_key.endswith(("_TalentDoc", "_TalentCertification")):
            return "FavorRoleInfo_Doc", "resonance_evaluation"
        if textmap_key.endswith("_Influence"):
            return "FavorRoleInfo_Influence", "faction"
        if textmap_key.endswith("_Country"):
            return "FavorRoleInfo_Country", "country"
        return "FavorRoleInfo", "role_profile"
    if textmap_key.startswith("RoleInfo_"):
        if textmap_key.endswith("_Name"):
            return "RoleInfo_Name", "resonator"
        if textmap_key.endswith("_NickName"):
            return "RoleInfo_NickName", "role_nickname"
        return "RoleInfo", "resonator"
    if textmap_key.startswith("RoleSkin_"):
        return "RoleSkin", "outfit"
    if textmap_key.startswith("FavorStory_"):
        return "FavorStory", "favor_story"
    if textmap_key.startswith("FavorGoods_"):
        return "FavorGoods", "favor_goods"
    if textmap_key.startswith("FavorWord_"):
        return "FavorWord", "voice_line"
    if textmap_key.startswith(("Character_", "CommonVoice_")):
        return "CharacterVoice", "voice_line"
    if textmap_key.startswith("SkillDescription_"):
        return "SkillDescription", "combat_skill_desc"
    if textmap_key.startswith("Skill_"):
        return "Skill", "combat_skill"
    if textmap_key.startswith("RoleSkillTreeInfo_"):
        return "RoleSkillTreeInfo", "resonance_tree"
    if textmap_key.startswith("ComboTeaching_"):
        return "ComboTeaching", "combat_tutorial"
    if textmap_key.startswith(("Buff_", "PassiveSkill_")):
        return "Buff", "combat_buff"
    if textmap_key.startswith(("PhantomHandBook_", "Phantom_", "PhantomInfo_")):
        return "Phantom", "echo"
    if textmap_key.startswith(("MonsterInfo_", "Monster_")):
        return "Monster", "monster"
    if textmap_key.startswith("GeographyHandBook"):
        return "Geography", "geography"
    if textmap_key.startswith("AnimalHandBook"):
        return "Animal", "animal"
    if textmap_key.startswith(("ItemInfo_", "ItemHandBook_")):
        return "Item", "item"
    if textmap_key.startswith("Term") and ("_Title" in textmap_key or "_Desc" in textmap_key):
        return "Term", "glossary_term"
    if textmap_key.startswith("InfoDisplay_"):
        return "InfoDisplay", "info_display"
    if textmap_key.startswith("LoadingTipsText_"):
        return "LoadingTipsText", "loading_tip"
    if textmap_key.startswith(("EpithetName_", "EpithetDesc_", "EpithetSourcebriefDesc_")):
        return "PlayerTitle", "player_title"
    if textmap_key.startswith("LevelPlay_"):
        return "LevelPlay", "gameplay_objective"
    if textmap_key.startswith(
        ("Main_", "MAIN_", "Side_", "SIDE_", "Quest_", "QuestBranch_", "Flow_", "POI_", "Guide_", "GNNPC_")
    ):
        return "Dialogue", "dialogue"
    if textmap_key.startswith(("Event_", "EVENT_")):
        return "Event", "event"
    if textmap_key.startswith("ErrorCode_"):
        return "ErrorCode", "system_message"
    if textmap_key.startswith(("GuideData_", "GuideFocusNew_", "GuideTutorial_", "Tutorial")):
        return "Tutorial", "tutorial"
    if textmap_key.startswith("MapMark"):
        return "MapMark", "map_marker"
    if textmap_key.startswith("Speaker_"):
        return "Speaker", "speaker_name"
    if textmap_key.startswith("Achievement_"):
        return "Achievement", "achievement"
    if textmap_key.startswith("Country_"):
        return "Country", "country"
    if textmap_key.startswith("Area_"):
        return "Area", "location"
    if textmap_key.startswith(("Entity_", "NPC_")):
        return "Entity", "world_entity"
    if textmap_key.startswith(("RogueRes_", "RogueBuffPool_")):
        return "Rogue", "roguelike"
    if textmap_key.startswith("PrefabTextItem_"):
        return "UI", "ui_label"
    prefix = textmap_key.split("_", 1)[0] if "_" in textmap_key else textmap_key
    return prefix or "Unknown", "other"


def _normalize_en(value: str) -> str:
    return _SPACE_RE.sub(" ", value).strip().casefold()


def _contains_en_phrase(haystack_lower: str, needle_lower: str) -> bool:
    if not needle_lower:
        return False
    n = len(needle_lower)
    hlen = len(haystack_lower)
    start = 0
    while True:
        idx = haystack_lower.find(needle_lower, start)
        if idx < 0:
            return False
        left_ok = idx == 0 or not haystack_lower[idx - 1].isalnum()
        end = idx + n
        right_ok = end == hlen or not haystack_lower[end].isalnum()
        if left_ok and right_ok:
            return True
        start = idx + 1


def _extract_cjk_ngrams(text: str, min_len: int = 2, max_len: int = 6) -> list[str]:
    grams: list[str] = []
    seen: set[str] = set()
    for run in _CJK_RUN_RE.findall(text):
        rlen = len(run)
        upper = min(max_len, rlen)
        for length in range(min_len, upper + 1):
            for i in range(rlen - length + 1):
                g = run[i : i + length]
                if g[0] in _ZH_TRIM_CHARS or g[-1] in _ZH_TRIM_CHARS:
                    continue
                if g in _ZH_STOP_PHRASES or g in seen:
                    continue
                seen.add(g)
                grams.append(g)
    return grams


def _extract_en_ngrams(text: str, min_words: int = 1, max_words: int = 4) -> list[str]:
    tokens = [t.casefold() for t in _EN_WORD_RE.findall(text)]
    if not tokens:
        return []
    grams: list[str] = []
    seen: set[str] = set()
    tlen = len(tokens)
    for width in range(min_words, min(max_words, tlen) + 1):
        for i in range(tlen - width + 1):
            window = tokens[i : i + width]
            if window[0] in _EN_STOPWORDS or window[-1] in _EN_STOPWORDS:
                continue
            if width == 1 and len(window[0]) < 3:
                continue
            if all(w.isdigit() for w in window):
                continue
            phrase = " ".join(window)
            if phrase in seen:
                continue
            seen.add(phrase)
            grams.append(phrase)
    return grams


def _build_two_char_index(surfaces: Iterable[str]) -> dict[str, tuple[str, ...]]:
    buckets: dict[str, list[str]] = defaultdict(list)
    seen: set[str] = set()
    for s in surfaces:
        if len(s) >= 2 and s not in seen:
            seen.add(s)
            buckets[s[:2]].append(s)
    return {k: tuple(sorted(v, key=len, reverse=True)) for k, v in buckets.items()}


def _find_indexed_surfaces(text: str, index: Mapping[str, tuple[str, ...]]) -> set[str]:
    found: set[str] = set()
    n = len(text)
    if n < 2:
        return found
    for i in range(n - 1):
        candidates = index.get(text[i : i + 2])
        if candidates is None:
            continue
        for cand in candidates:
            if cand not in found and text.startswith(cand, i):
                found.add(cand)
    return found


@dataclass(slots=True)
class _PriorTarget:
    surface_zh: str
    official_en: str
    official_en_lower: str
    field_family: str
    entity_type: str
    source_card_id: str
    total_count: int = 0
    linked_count: int = 0


@dataclass(slots=True)
class PhraseCandidateSpec:
    """Candidate CJK-EN phrase pairs discovered from archive/encyclopedia texts."""

    zh_cands: set[str]
    en_cands: set[str]
    pairs: dict[tuple[str, str], set[str]]  # (zh, en) -> source field roles


def extract_phrase_candidates(
    cards: Sequence[EntityCard],
    *,
    max_zh_cands: int = 12_000,
    max_pairs: int = 35_000,
) -> PhraseCandidateSpec:
    """Extract compound CJK/EN candidate pairs from archive semantic texts."""
    zh_doc_freq: Counter[str] = Counter()
    quoted_zh: set[str] = set()
    high_signal_zh: set[str] = set()
    aligned_segments: list[tuple[str, str, str]] = []  # (field_role, zh, en)

    for card in cards:
        if card.entity_type == "cv":
            continue
        # Short titles/names of multi-character archive records help seed compounds
        name_zh = card.names.get("zh-Hans", "")
        name_en = card.names.get("en", "")
        if 2 <= len(name_zh) <= 8 and name_en and _HAS_CJK_RE.search(name_zh):
            if card.field_role in {
                "resonance_ability",
                "combat_skill",
                "outfit",
                "player_title",
                "glossary_term",
                "geography",
                "echo",
                "monster",
                "country",
            }:
                aligned_segments.append((card.field_role, name_zh, name_en))
                high_signal_zh.add(name_zh)

        for sem in card.semantics:
            role = sem.get("field_role", "")
            if role not in _PRIORITY_SEMANTIC_ROLES:
                continue
            zh_text = sem.get("zh-Hans", "")
            en_text = sem.get("en", "")
            if not zh_text or not en_text:
                continue
            for qm in _QUOTED_CJK_RE.findall(zh_text):
                if qm[0] not in _ZH_TRIM_CHARS and qm[-1] not in _ZH_TRIM_CHARS:
                    quoted_zh.add(qm)

            zh_sents = [s.strip() for s in _ZH_SENT_SPLIT_RE.split(zh_text) if s.strip()]
            en_sents = [s.strip() for s in _EN_SENT_SPLIT_RE.split(en_text) if s.strip()]
            if len(zh_sents) == len(en_sents):
                for zs, es in zip(zh_sents, en_sents):
                    if len(zs) <= 180 and len(es) <= 450:
                        aligned_segments.append((role, zs, es))
            elif len(zh_text) <= 220 and len(en_text) <= 500:
                aligned_segments.append((role, zh_text, en_text))

    segment_grams: list[tuple[str, list[str], list[str]]] = []
    for role, zs, es in aligned_segments:
        zgrams = _extract_cjk_ngrams(zs, min_len=2, max_len=8)
        if not zgrams:
            continue
        egrams = _extract_en_ngrams(es, min_words=1, max_words=4)
        if not egrams:
            continue
        # Prefer longer compound CJK/EN n-grams when bounding fan-out below.
        zgrams.sort(key=lambda g: (-len(g), g))
        egrams.sort(key=lambda g: (-(g.count(" ") + 1), -len(g), g))
        for zg in zgrams:
            zh_doc_freq[zg] += 1
            if role in _HIGH_SIGNAL_SHORT_ROLES and len(zg) >= 2:
                high_signal_zh.add(zg)
        segment_grams.append((role, zgrams, egrams))

    # Prioritize quoted phrases, repeated archive phrases, and short high-signal roles
    eligible_zh = [
        (freq, zg)
        for zg, freq in zh_doc_freq.items()
        if freq >= 2 or zg in quoted_zh or zg in high_signal_zh
    ]
    eligible_zh.sort(key=lambda item: (-item[0], -len(item[1]), item[1]))
    zh_cands = {zg for _, zg in eligible_zh[:max_zh_cands]}

    pair_roles: dict[tuple[str, str], set[str]] = defaultdict(set)
    pair_archive_hits: Counter[tuple[str, str]] = Counter()
    for role, zgrams, egrams in segment_grams:
        active_z = [zg for zg in zgrams if zg in zh_cands]
        if not active_z:
            continue
        # Bound pair fan-out on any single segment while keeping compounds
        limited_z = active_z[:16]
        limited_e = egrams[:24]
        for zg in limited_z:
            for eg in limited_e:
                key = (zg, eg)
                pair_archive_hits[key] += 1
                if len(pair_roles[key]) < 4:
                    pair_roles[key].add(role)

    # Keep pairs seen >=2 times in archive OR originating from high-signal short fields
    selected_pairs: list[tuple[int, tuple[str, str]]] = []
    for key, hits in pair_archive_hits.items():
        roles = pair_roles[key]
        if hits >= 2 or key[0] in quoted_zh or (roles & _HIGH_SIGNAL_SHORT_ROLES and len(key[0]) <= 8):
            selected_pairs.append((hits, key))
    selected_pairs.sort(key=lambda item: (-item[0], -len(item[1][0]), item[1]))

    kept_pairs: dict[tuple[str, str], set[str]] = {}
    kept_zh: set[str] = set()
    kept_en: set[str] = set()
    for _, key in selected_pairs[:max_pairs]:
        kept_pairs[key] = pair_roles[key]
        kept_zh.add(key[0])
        kept_en.add(key[1])

    return PhraseCandidateSpec(zh_cands=kept_zh, en_cands=kept_en, pairs=kept_pairs)


@dataclass(slots=True)
class MiningResult:
    """In-memory mined tables ready to write to SQLite/JSONL."""

    aligned_rows: int = 0
    surface_prior_rows: list[dict[str, Any]] = field(default_factory=list)
    sense_rows: list[dict[str, Any]] = field(default_factory=list)
    phrase_rows: list[dict[str, Any]] = field(default_factory=list)
    stats: dict[str, Any] = field(default_factory=dict)


def _is_sense_candidate(zh: str, en: str) -> bool:
    zlen = len(zh)
    if zlen < 2 or zlen > 16:
        return False
    if "\n" in zh or "\n" in en:
        return False
    if not _HAS_CJK_RE.search(zh):
        return False
    if _PLACEHOLDER_BRACES_RE.search(zh) or _PLACEHOLDER_BRACES_RE.search(en):
        return False
    return True


def _build_prior_targets(cards: Sequence[EntityCard]) -> tuple[list[_PriorTarget], list[_PriorTarget]]:
    """Split surface-prior targets into ``zh-Hans`` and ``zh-Hant``-only sets.

    Keeping ``zh-Hant`` targets that differ from ``zh-Hans`` in a separate
    index lets us scan both scripts against their own text without
    double-counting shared spellings.
    """
    hans_targets: list[_PriorTarget] = []
    hant_only_targets: list[_PriorTarget] = []
    seen_hans: set[tuple[str, str, str]] = set()
    seen_hant: set[tuple[str, str, str]] = set()
    for card in cards:
        if card.entity_type == "cv":
            continue
        en = card.names.get("en", "").strip()
        if not en or is_dirty_text(en):
            continue
        en_lower = en.casefold()
        zh_hans = card.names.get("zh-Hans", "").strip()
        if 2 <= len(zh_hans) <= 20 and not is_dirty_text(zh_hans):
            dedupe_hans = (zh_hans, en_lower, card.field_role)
            if dedupe_hans not in seen_hans:
                seen_hans.add(dedupe_hans)
                hans_targets.append(
                    _PriorTarget(
                        surface_zh=zh_hans,
                        official_en=en,
                        official_en_lower=en_lower,
                        field_family=card.field_role,
                        entity_type=card.entity_type,
                        source_card_id=card.card_id,
                    )
                )
        zh_hant = card.names.get("zh-Hant", "").strip()
        if zh_hant and zh_hant != zh_hans and 2 <= len(zh_hant) <= 20 and not is_dirty_text(zh_hant):
            dedupe_hant = (zh_hant, en_lower, card.field_role)
            if dedupe_hant not in seen_hant:
                seen_hant.add(dedupe_hant)
                hant_only_targets.append(
                    _PriorTarget(
                        surface_zh=zh_hant,
                        official_en=en,
                        official_en_lower=en_lower,
                        field_family=card.field_role,
                        entity_type=card.entity_type,
                        source_card_id=card.card_id,
                    )
                )
    return hans_targets, hant_only_targets


def _build_cv_shield_rows(cv_names: Sequence[Mapping[str, str]]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for cv in cv_names:
        en = str(cv.get("en", "")).strip()
        card_id = str(cv.get("card_id", ""))
        for lang in ("zh-Hans", "zh-Hant"):
            surface = str(cv.get(lang, "")).strip()
            if not surface:
                continue
            dedupe = (surface, en.casefold())
            if dedupe in seen:
                continue
            seen.add(dedupe)
            rows.append(
                {
                    "surface_zh": surface,
                    "official_en": en,
                    "field_family": "cv_name",
                    "entity_type": "cv",
                    "source_card_id": card_id,
                    "total_count": 0,
                    "linked_count": 0,
                    "prior": 0.0,
                }
            )
        # A CV's Latin name is a hard shield on its own, whether or not the
        # same CV also has a Chinese spelling: the English surface is what an
        # en-source document will contain, and an untranslatable person name
        # must never be rendered as prose just because a zh alias exists.
        if en and en != str(cv.get("zh-Hans", "")).strip():
            dedupe = (en, en.casefold())
            if dedupe not in seen:
                seen.add(dedupe)
                rows.append(
                    {
                        "surface_zh": en,
                        "official_en": en,
                        "field_family": "cv_name",
                        "entity_type": "cv",
                        "source_card_id": card_id,
                        "total_count": 0,
                        "linked_count": 0,
                        "prior": 0.0,
                    }
                )
    return rows


def mine_aligned_corpus(
    wutheringdata_root: Path,
    cards: Sequence[EntityCard],
    cv_names: Sequence[Mapping[str, str]] = (),
    *,
    min_phrase_cooccur: int = 2,
    min_phrase_dice: float = 0.30,
    min_phrase_pmi: float = 4.0,
    max_phrases_per_zh: int = 2,
) -> MiningResult:
    """Run one streaming pass over aligned MultiText to mine all 3 tables."""
    root = Path(wutheringdata_root)

    # 1. Prepare surface_prior matchers (separate zh-Hans and zh-Hant-only indices)
    hans_targets, hant_only_targets = _build_prior_targets(cards)
    hans_by_surface: dict[str, list[_PriorTarget]] = defaultdict(list)
    for target in hans_targets:
        hans_by_surface[target.surface_zh].append(target)
    hans_index = _build_two_char_index(hans_by_surface.keys())

    hant_by_surface: dict[str, list[_PriorTarget]] = defaultdict(list)
    for target in hant_only_targets:
        hant_by_surface[target.surface_zh].append(target)
    hant_index = _build_two_char_index(hant_by_surface.keys())

    # 2. Prepare archive-seeded phrase candidates
    phrase_spec = extract_phrase_candidates(cards)
    phrase_zh_index = _build_two_char_index(phrase_spec.zh_cands)
    phrase_en_by_zh: dict[str, list[str]] = defaultdict(list)
    for zg, eg in phrase_spec.pairs:
        phrase_en_by_zh[zg].append(eg)
    phrase_zh_counts: Counter[str] = Counter()
    phrase_en_counts: Counter[str] = Counter()
    phrase_both_counts: Counter[tuple[str, str]] = Counter()
    max_en_words = max((eg.count(" ") + 1 for eg in phrase_spec.en_cands), default=0)

    # 3. Prepare compact sense aggregator: zh -> (key_family, field_role, en_norm) -> [count, display, keys]
    # To limit RAM, track counts and keep at most 3 example keys per sense bucket.
    sense_buckets: dict[str, dict[tuple[str, str, str], list[Any]]] = defaultdict(dict)

    aligned_rows = 0
    for key, entry in iter_aligned_multitext(root, DEFAULT_LANGUAGES):
        raw_zh = entry.get("zh-Hans", "")
        raw_en = entry.get("en", "")
        if not raw_zh or not raw_en:
            continue
        zh_clean = clean_archive_text(raw_zh)
        en_clean = clean_archive_text(raw_en)
        if not zh_clean or not en_clean or is_dirty_text(zh_clean) or is_dirty_text(en_clean):
            continue

        aligned_rows += 1
        en_lower = en_clean.casefold()

        # (a) surface_prior: contextual occurrences (exclude exact self-definition rows)
        hit_hans = _find_indexed_surfaces(zh_clean, hans_index)
        for surface in hit_hans:
            if zh_clean == surface:
                continue
            for target in hans_by_surface[surface]:
                target.total_count += 1
                if _contains_en_phrase(en_lower, target.official_en_lower):
                    target.linked_count += 1

        raw_hant = entry.get("zh-Hant", "")
        if hant_index and raw_hant and raw_hant != raw_zh:
            hant_clean = clean_archive_text(raw_hant)
            if hant_clean and not is_dirty_text(hant_clean):
                hit_hant = _find_indexed_surfaces(hant_clean, hant_index)
                for surface in hit_hant:
                    if hant_clean == surface:
                        continue
                    for target in hant_by_surface[surface]:
                        target.total_count += 1
                        if _contains_en_phrase(en_lower, target.official_en_lower):
                            target.linked_count += 1

        # (b) phrases: full-corpus co-occurrence stats for Dice/PMI
        if phrase_spec.pairs:
            hit_pzh = _find_indexed_surfaces(zh_clean, phrase_zh_index)
            tokens = _EN_WORD_RE.findall(en_lower)
            hit_pen: set[str] = set()
            if tokens and max_en_words > 0:
                tlen = len(tokens)
                upper_w = min(max_en_words, tlen)
                for width in range(1, upper_w + 1):
                    for i in range(tlen - width + 1):
                        cand = " ".join(tokens[i : i + width])
                        if cand in phrase_spec.en_cands:
                            hit_pen.add(cand)
            for zg in hit_pzh:
                phrase_zh_counts[zg] += 1
            for eg in hit_pen:
                phrase_en_counts[eg] += 1
            if hit_pzh and hit_pen:
                for zg in hit_pzh:
                    for eg in phrase_en_by_zh[zg]:
                        if eg in hit_pen:
                            phrase_both_counts[(zg, eg)] += 1

        # (c) senses: group short surfaces by (key_family, field_role, en_norm)
        if _is_sense_candidate(zh_clean, en_clean):
            key_family, field_role = classify_key_family(key)
            en_norm = _normalize_en(en_clean)
            if not en_norm:
                continue
            surface_map = sense_buckets[zh_clean]
            bucket_key = (key_family, field_role, en_norm)
            slot = surface_map.get(bucket_key)
            if slot is None:
                surface_map[bucket_key] = [1, en_clean, [key]]
            else:
                slot[0] += 1
                if len(slot[2]) < 3 and key not in slot[2]:
                    slot[2].append(key)

    # Finalize surface_prior (including cv_name prior=0.0 negative shield)
    surface_prior_rows: list[dict[str, Any]] = []
    for target in (*hans_targets, *hant_only_targets):
        if target.total_count <= 0:
            continue
        surface_prior_rows.append(
            {
                "surface_zh": target.surface_zh,
                "official_en": target.official_en,
                "field_family": target.field_family,
                "entity_type": target.entity_type,
                "source_card_id": target.source_card_id,
                "total_count": target.total_count,
                "linked_count": target.linked_count,
                "prior": round(target.linked_count / target.total_count, 6),
            }
        )
    cv_shield_rows = _build_cv_shield_rows(cv_names)
    surface_prior_rows.extend(cv_shield_rows)
    surface_prior_rows.sort(
        key=lambda r: (r["field_family"] != "cv_name", -r["total_count"], r["surface_zh"], r["official_en"])
    )

    # Finalize senses (retain competing translations AND multi-role collisions)
    sense_rows: list[dict[str, Any]] = []
    multi_translation_surfaces = 0
    multi_role_surfaces = 0
    for surface_zh, bucket_map in sense_buckets.items():
        distinct_en = {en_norm for (_kf, _fr, en_norm) in bucket_map}
        distinct_roles = {fr for (_kf, fr, _en_norm) in bucket_map}
        is_multi_en = len(distinct_en) >= 2
        is_multi_role = len(distinct_roles) >= 2
        if not is_multi_en and not is_multi_role:
            continue
        if is_multi_en:
            multi_translation_surfaces += 1
        if is_multi_role:
            multi_role_surfaces += 1
        total_count = sum(slot[0] for slot in bucket_map.values())
        for (key_family, field_role, en_norm), (cnt, en_display, ex_keys) in sorted(
            bucket_map.items(), key=lambda kv: (-kv[1][0], kv[0][0], kv[0][2])
        ):
            sense_rows.append(
                {
                    "surface_zh": surface_zh,
                    "en_norm": en_norm,
                    "en_display": en_display,
                    "key_family": key_family,
                    "field_role": field_role,
                    "count": cnt,
                    "total_surface_count": total_count,
                    "share": round(cnt / total_count, 6) if total_count else 0.0,
                    "example_keys": ex_keys,
                    "is_multi_translation": is_multi_en,
                    "is_multi_role": is_multi_role,
                }
            )
    sense_buckets.clear()

    # Maximal-span pruning: drop strict ZH/EN substrings whose co-occurrence and
    # Dice are already captured by a longer phrase containing them.
    raw_phrase_rows: list[dict[str, Any]] = []
    n_rows = max(aligned_rows, 1)
    for (zg, eg), c_both in phrase_both_counts.items():
        if c_both < min_phrase_cooccur:
            continue
        c_zh = phrase_zh_counts[zg]
        c_en = phrase_en_counts[eg]
        if c_zh <= 0 or c_en <= 0:
            continue
        dice = (2.0 * c_both) / (c_zh + c_en)
        pmi = math.log2((c_both * n_rows) / (c_zh * c_en))
        if dice < min_phrase_dice or pmi < min_phrase_pmi:
            continue
        raw_phrase_rows.append(
            {
                "phrase_zh": zg,
                "phrase_en": eg,
                "count_zh": c_zh,
                "count_en": c_en,
                "count_both": c_both,
                "dice": round(dice, 6),
                "pmi": round(pmi, 6),
                "source_roles": sorted(phrase_spec.pairs.get((zg, eg), ())),
            }
        )

    # Prune subsumed ZH fragments for the same EN phrase.
    by_en: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in raw_phrase_rows:
        by_en[row["phrase_en"]].append(row)
    zh_pruned: list[dict[str, Any]] = []
    for rows_for_en in by_en.values():
        rows_for_en.sort(key=lambda r: (-len(r["phrase_zh"]), -r["count_both"], -r["dice"]))
        kept_for_en: list[dict[str, Any]] = []
        for cand_row in rows_for_en:
            cz = cand_row["phrase_zh"]
            subsumed = any(
                cz != k["phrase_zh"]
                and cz in k["phrase_zh"]
                and cand_row["count_both"] <= k["count_both"] * 1.05
                and cand_row["dice"] <= k["dice"] + 0.02
                for k in kept_for_en
            )
            if not subsumed:
                kept_for_en.append(cand_row)
        zh_pruned.extend(kept_for_en)

    # Prune subsumed EN fragments for the same ZH phrase.
    phrases_by_zh: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in zh_pruned:
        phrases_by_zh[row["phrase_zh"]].append(row)

    phrase_rows: list[dict[str, Any]] = []
    for zg in sorted(phrases_by_zh):
        cands = phrases_by_zh[zg]
        cands.sort(key=lambda r: (-(r["phrase_en"].count(" ") + 1), -r["count_both"], -r["dice"], r["phrase_en"]))
        kept_for_zh: list[dict[str, Any]] = []
        for cand_row in cands:
            ce = cand_row["phrase_en"]
            subsumed = any(
                ce != k["phrase_en"]
                and _contains_en_phrase(k["phrase_en"], ce)
                and cand_row["count_both"] <= k["count_both"] * 1.05
                and cand_row["dice"] <= k["dice"] + 0.02
                for k in kept_for_zh
            )
            if not subsumed:
                kept_for_zh.append(cand_row)
        kept_for_zh.sort(key=lambda r: (-r["dice"], -r["count_both"], -r["pmi"], r["phrase_en"]))
        phrase_rows.extend(kept_for_zh[:max_phrases_per_zh])
    phrase_rows.sort(key=lambda r: (-r["count_both"], -r["dice"], r["phrase_zh"]))

    stats = {
        "schema_version": MINING_SCHEMA_VERSION,
        "aligned_rows": aligned_rows,
        "surface_prior_rows": len(surface_prior_rows),
        "surface_prior_non_cv_rows": len(surface_prior_rows) - len(cv_shield_rows),
        "cv_shield_rows": len(cv_shield_rows),
        "sense_rows": len(sense_rows),
        "multi_translation_surfaces": multi_translation_surfaces,
        "multi_role_surfaces": multi_role_surfaces,
        "phrase_candidates_zh": len(phrase_spec.zh_cands),
        "phrase_candidates_en": len(phrase_spec.en_cands),
        "phrase_candidate_pairs": len(phrase_spec.pairs),
        "phrase_rows_verified": len(phrase_rows),
    }

    return MiningResult(
        aligned_rows=aligned_rows,
        surface_prior_rows=surface_prior_rows,
        sense_rows=sense_rows,
        phrase_rows=phrase_rows,
        stats=stats,
    )


def write_mining_sqlite(result: MiningResult, db_path: Path) -> None:
    """Persist mined tables atomically into a compact SQLite database."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = db_path.with_suffix(db_path.suffix + ".tmp")
    if tmp_path.exists():
        tmp_path.unlink()

    with closing(sqlite3.connect(str(tmp_path))) as conn:
        conn.executescript(
            """
            PRAGMA journal_mode = OFF;
            PRAGMA synchronous = OFF;
            CREATE TABLE metadata (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE TABLE surface_prior (
                surface_zh TEXT NOT NULL,
                official_en TEXT NOT NULL,
                field_family TEXT NOT NULL,
                entity_type TEXT NOT NULL,
                source_card_id TEXT NOT NULL,
                total_count INTEGER NOT NULL,
                linked_count INTEGER NOT NULL,
                prior REAL NOT NULL
            );
            CREATE TABLE senses (
                surface_zh TEXT NOT NULL,
                en_norm TEXT NOT NULL,
                en_display TEXT NOT NULL,
                key_family TEXT NOT NULL,
                field_role TEXT NOT NULL,
                count INTEGER NOT NULL,
                total_surface_count INTEGER NOT NULL,
                share REAL NOT NULL,
                example_keys_json TEXT NOT NULL,
                is_multi_translation INTEGER NOT NULL,
                is_multi_role INTEGER NOT NULL
            );
            CREATE TABLE phrases (
                phrase_zh TEXT NOT NULL,
                phrase_en TEXT NOT NULL,
                count_zh INTEGER NOT NULL,
                count_en INTEGER NOT NULL,
                count_both INTEGER NOT NULL,
                dice REAL NOT NULL,
                pmi REAL NOT NULL,
                source_roles_json TEXT NOT NULL
            );
            """
        )
        conn.executemany(
            "INSERT INTO metadata(key, value) VALUES (?, ?)",
            [
                ("schema_version", MINING_SCHEMA_VERSION),
                ("aligned_rows", str(result.aligned_rows)),
                ("stats_json", json.dumps(result.stats, ensure_ascii=False)),
            ],
        )
        conn.executemany(
            """
            INSERT INTO surface_prior(
                surface_zh, official_en, field_family, entity_type,
                source_card_id, total_count, linked_count, prior
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    r["surface_zh"],
                    r["official_en"],
                    r["field_family"],
                    r["entity_type"],
                    r["source_card_id"],
                    r["total_count"],
                    r["linked_count"],
                    r["prior"],
                )
                for r in result.surface_prior_rows
            ],
        )
        conn.executemany(
            """
            INSERT INTO senses(
                surface_zh, en_norm, en_display, key_family, field_role,
                count, total_surface_count, share, example_keys_json,
                is_multi_translation, is_multi_role
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    r["surface_zh"],
                    r["en_norm"],
                    r["en_display"],
                    r["key_family"],
                    r["field_role"],
                    r["count"],
                    r["total_surface_count"],
                    r["share"],
                    json.dumps(r["example_keys"], ensure_ascii=False),
                    int(bool(r["is_multi_translation"])),
                    int(bool(r["is_multi_role"])),
                )
                for r in result.sense_rows
            ],
        )
        conn.executemany(
            """
            INSERT INTO phrases(
                phrase_zh, phrase_en, count_zh, count_en, count_both,
                dice, pmi, source_roles_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    r["phrase_zh"],
                    r["phrase_en"],
                    r["count_zh"],
                    r["count_en"],
                    r["count_both"],
                    r["dice"],
                    r["pmi"],
                    json.dumps(r["source_roles"], ensure_ascii=False),
                )
                for r in result.phrase_rows
            ],
        )
        conn.executescript(
            """
            CREATE INDEX idx_surface_prior_surface ON surface_prior(surface_zh);
            CREATE INDEX idx_senses_surface ON senses(surface_zh);
            CREATE INDEX idx_phrases_zh ON phrases(phrase_zh);
            VACUUM;
            """
        )
        conn.commit()
    tmp_path.replace(db_path)
