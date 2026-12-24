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
from dataclasses import dataclass, field
import hashlib
import math
from pathlib import Path
import re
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
_EN_SENT_SPLIT_RE = re.compile(r"(?<!\b[A-Z][a-z]\.)(?<=[.!?])\s+|\n+")
_SPACE_RE = re.compile(r"\s+")
_HAS_CJK_RE = re.compile(r"[\u3400-\u9fff]")
_PLACEHOLDER_BRACES_RE = re.compile(r"\{[^{}]*\}")
_DIGIT_TRANS = str.maketrans("0123456789", "##########")
_BAD_SPAN_PUNCT_RE = re.compile(r"[,;()\[\]\"“”/\n]")
_SENT_START_PUNCT = frozenset(".!?:;\n…—")
_STRIP_PRE_CHARS = " \t\"“'‘([【「—-"
_TITLE_MINOR_WORDS = frozenset(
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
        "from",
        "into",
        "over",
        "under",
        "than",
    }
)

# Pure Chinese grammatical/modal particles that cannot begin or end a lexical term.
_ZH_EDGE_PARTICLES = frozenset("的了着吗呢吧啊哦呀嘛")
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


def _is_bound_zh_char(ch: str) -> bool:
    """Return True for characters that bind across a Chinese term boundary."""
    return "\u3400" <= ch <= "\u9fff" or ch == "·"


def _strip_placeholders(text: str) -> str:
    if "{" not in text:
        return text
    return _SPACE_RE.sub(" ", _PLACEHOLDER_BRACES_RE.sub(" ", text)).strip()


def _iter_aligned_phrase_segments(
    zh_text: str,
    en_text: str,
    *,
    max_zh: int = 220,
    max_en: int = 500,
) -> Iterable[tuple[str, str]]:
    """Yield placeholder-stripped aligned bilingual sentence segments."""
    zh_clean = _strip_placeholders(zh_text)
    en_clean = _strip_placeholders(en_text)
    if not zh_clean or not en_clean:
        return
    # Fast path for single-sentence rows (most MultiText entries).
    if (
        "。" not in zh_clean
        and "！" not in zh_clean
        and "？" not in zh_clean
        and "；" not in zh_clean
        and "\n" not in zh_clean
    ):
        if len(zh_clean) <= max_zh and len(en_clean) <= max_en:
            yield zh_clean, en_clean
        return
    zh_sents = [s.strip() for s in _ZH_SENT_SPLIT_RE.split(zh_clean) if s.strip()]
    en_sents = [s.strip() for s in _EN_SENT_SPLIT_RE.split(en_clean) if s.strip()]
    if len(zh_sents) == len(en_sents):
        for zs, es in zip(zh_sents, en_sents):
            if len(zs) <= max_zh and len(es) <= max_en:
                yield zs, es
    elif len(zh_clean) <= max_zh and len(en_clean) <= max_en:
        yield zh_clean, en_clean


def _segment_signature(zs: str, es_low: str) -> bytes:
    """Deterministic 8-byte template signature collapsing numeric rank variants."""
    raw = f"{zs.translate(_DIGIT_TRANS)}\t{es_low.translate(_DIGIT_TRANS)}".encode("utf-8")
    return hashlib.md5(raw, usedforsecurity=False).digest()[:8]


def _en_neighbor_stem(tok: str) -> str:
    """Normalize an adjacent English token for boundary-lock detection."""
    if not tok or tok in _EN_STOPWORDS or tok.isdigit():
        return ""
    if len(tok) > 4 and tok.endswith(("ses", "xes", "zes", "ches", "shes")):
        return tok[:-2]
    if len(tok) > 3 and tok.endswith("s") and not tok.endswith(("ss", "us", "is")):
        return tok[:-1]
    return tok


def _update_boundary_state(state: dict[str, str], key: str, neighbor: str) -> None:
    """3-state tracker: unseen -> single locked neighbor -> ``''`` (free)."""
    prev = state.get(key)
    if prev == "":
        return
    if prev is None:
        state[key] = neighbor
    elif prev != neighbor:
        state[key] = ""


def _bm_update(slot: list[Any], offset: int, token: str) -> None:
    """Update Boyer-Moore majority slot ``[tok, votes, free]`` in place."""
    if not token:
        slot[offset + 2] += 1
        if slot[offset + 1] > 0:
            slot[offset + 1] -= 1
    elif token == slot[offset]:
        slot[offset + 1] += 1
    elif slot[offset + 1] == 0:
        slot[offset] = token
        slot[offset + 1] = 1
    else:
        slot[offset + 1] -= 1


def _extract_cjk_ngrams_with_bounds(
    text: str, min_len: int = 2, max_len: int = 8
) -> list[tuple[str, str, str]]:
    """Return unique ``(gram, left_bound_char, right_bound_char)`` in ``text``."""
    bounds: dict[str, list[str]] = {}
    tlen = len(text)
    for match in _CJK_RUN_RE.finditer(text):
        run = match.group(0)
        base = match.start()
        rlen = len(run)
        upper = min(max_len, rlen)
        for length in range(min_len, upper + 1):
            for i in range(rlen - length + 1):
                g = run[i : i + length]
                if g[0] in _ZH_EDGE_PARTICLES or g[-1] in _ZH_EDGE_PARTICLES:
                    continue
                if g in _ZH_STOP_PHRASES:
                    continue
                s = base + i
                e = s + length
                lc = text[s - 1] if s > 0 and _is_bound_zh_char(text[s - 1]) else ""
                rc = text[e] if e < tlen and _is_bound_zh_char(text[e]) else ""
                slot = bounds.get(g)
                if slot is None:
                    bounds[g] = [lc, rc]
                else:
                    if slot[0] != lc:
                        slot[0] = ""
                    if slot[1] != rc:
                        slot[1] = ""
    return [(g, lr[0], lr[1]) for g, lr in bounds.items()]


def _stratified_cap(items: list[str], df: Counter[str], limit: int) -> list[str]:
    """Bound per-segment fan-out by keeping both high-df and low-df items."""
    if len(items) <= limit:
        return items
    half = limit // 2
    by_high = sorted(items, key=lambda x: (-df[x], len(x), x))[:half]
    chosen = set(by_high)
    by_low = sorted((x for x in items if x not in chosen), key=lambda x: (df[x], len(x), x))
    return by_high + by_low[: limit - len(by_high)]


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
    index_get = index.get
    startswith = text.startswith
    found_add = found.add
    for i in range(n - 1):
        candidates = index_get(text[i : i + 2])
        if candidates is None:
            continue
        for cand in candidates:
            if cand not in found and startswith(cand, i):
                found_add(cand)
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
    max_pairs: int = 35_000,
) -> PhraseCandidateSpec:
    """Extract boundary-clean CJK/EN candidate pairs from deduplicated archive segments."""
    seen_arch: set[bytes] = set()
    quoted_zh: set[str] = set()
    high_signal_zh: set[str] = set()
    aligned_segments: list[tuple[str, str, str]] = []  # (field_role, zh, en)

    for card in cards:
        if card.entity_type == "cv":
            continue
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
                sig = _segment_signature(name_zh, name_en.casefold())
                if sig not in seen_arch:
                    seen_arch.add(sig)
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
                if qm[0] not in _ZH_EDGE_PARTICLES and qm[-1] not in _ZH_EDGE_PARTICLES:
                    quoted_zh.add(qm)
            for zs, es in _iter_aligned_phrase_segments(zh_text, en_text):
                sig = _segment_signature(zs, es.casefold())
                if sig not in seen_arch:
                    seen_arch.add(sig)
                    aligned_segments.append((role, zs, es))
    seen_arch.clear()

    # Pass 1: document frequency, 3-state ZH boundary freedom, and conservative
    # archive-level prose capitalization pre-filter for EN candidates.
    zh_doc_freq: Counter[str] = Counter()
    zh_lstate: dict[str, str] = {}
    zh_rstate: dict[str, str] = {}
    en_doc_freq: Counter[str] = Counter()
    en_arch_prose_tot: Counter[str] = Counter()
    en_arch_prose_cap: Counter[str] = Counter()
    high_signal_en: set[str] = set()
    seg_cache: list[tuple[bool, list[str], list[str]]] = []

    for role, zs, es in aligned_segments:
        zg_list = _extract_cjk_ngrams_with_bounds(zs, min_len=2, max_len=8)
        if not zg_list:
            continue
        raw_toks = _EN_WORD_RE.findall(es)
        if not raw_toks:
            continue
        low_toks = [
            lt[:-2] if len(lt) > 2 and (lt.endswith("'s") or lt.endswith("’s")) else lt
            for lt in (rt.casefold() for rt in raw_toks)
        ]
        is_prose = _is_prose_en_segment(es, raw_toks, low_toks)
        is_hs = role in _HIGH_SIGNAL_SHORT_ROLES or len(zs) <= 12
        tlen = len(low_toks)
        seen_e: set[str] = set()
        egrams: list[str] = []
        for width in range(1, min(4, tlen) + 1):
            for i in range(tlen - width + 1):
                window = low_toks[i : i + width]
                if window[0] in _EN_STOPWORDS or window[-1] in _EN_STOPWORDS:
                    continue
                if width == 1 and len(window[0]) < 3:
                    continue
                if all(w.isdigit() for w in window):
                    continue
                eg = " ".join(window)
                if eg not in seen_e:
                    seen_e.add(eg)
                    egrams.append(eg)
                    en_doc_freq[eg] += 1
                    if is_hs:
                        high_signal_en.add(eg)
                if is_prose and i > 0:
                    en_arch_prose_tot[eg] += 1
                    if _is_capitalized_tokens(raw_toks[i : i + width], window):
                        en_arch_prose_cap[eg] += 1
        if not egrams:
            continue
        zgrams: list[str] = []
        for zg, lc, rc in zg_list:
            zgrams.append(zg)
            zh_doc_freq[zg] += 1
            _update_boundary_state(zh_lstate, zg, lc)
            _update_boundary_state(zh_rstate, zg, rc)
            if is_hs and lc == "" and rc == "":
                high_signal_zh.add(zg)
        seg_cache.append((is_hs, zgrams, egrams))
    aligned_segments.clear()

    # Drop substrings locked on BOTH sides in the archive (interior sliding windows).
    zh_cands: set[str] = set()
    zh_both_free: set[str] = set()
    for zg, freq in zh_doc_freq.items():
        lf = zh_lstate.get(zg) == ""
        rf = zh_rstate.get(zg) == ""
        if lf and rf:
            zh_both_free.add(zg)
            if freq >= 2 or zg in quoted_zh or zg in high_signal_zh:
                zh_cands.add(zg)
        elif (lf or rf) and freq >= 2:
            zh_cands.add(zg)
    zh_lstate.clear()
    zh_rstate.clear()

    # Pre-drop clearly lowercase generic prose English phrases before pair expansion.
    en_cands: set[str] = {
        eg
        for eg, freq in en_doc_freq.items()
        if (freq >= 2 or eg in high_signal_en)
        and not (
            en_arch_prose_tot[eg] >= 4
            and (en_arch_prose_cap[eg] / en_arch_prose_tot[eg]) < 0.20
        )
    }
    en_arch_prose_tot.clear()
    en_arch_prose_cap.clear()

    # Pass 2: pair co-occurrence with stratified capping (no length bias).
    pair_archive_hits: Counter[tuple[str, str]] = Counter()
    high_signal_pairs: set[tuple[str, str]] = set()
    for is_hs, zgrams, egrams in seg_cache:
        az = [zg for zg in zgrams if zg in zh_cands]
        if not az:
            continue
        ae = [eg for eg in egrams if eg in en_cands]
        if not ae:
            continue
        bf = [zg for zg in az if zg in zh_both_free]
        rest = [zg for zg in az if zg not in zh_both_free]
        limited_z = _stratified_cap(bf, zh_doc_freq, 20)
        if len(limited_z) < 24 and rest:
            limited_z = limited_z + _stratified_cap(rest, zh_doc_freq, 24 - len(limited_z))
        limited_e = _stratified_cap(ae, en_doc_freq, 24)
        for zg in limited_z:
            for eg in limited_e:
                key = (zg, eg)
                pair_archive_hits[key] += 1
                if is_hs and zg in zh_both_free:
                    high_signal_pairs.add(key)
    seg_cache.clear()

    # Rank pairs with hits >= 2 first by Laplace-smoothed archive Dice so rare
    # clean terms (e.g. hits=2, Dice=1.0) are not crowded out by noisy cross-products.
    selected_pairs: list[tuple[bool, float, int, tuple[str, str]]] = []
    for key, hits in pair_archive_hits.items():
        zg, eg = key
        if hits >= 2 or zg in quoted_zh or key in high_signal_pairs:
            sm_dice = (2.0 * hits) / (zh_doc_freq[zg] + en_doc_freq[eg] + 4.0)
            if hits >= 2 and sm_dice < 0.12:
                continue
            selected_pairs.append((hits < 2, -sm_dice, -hits, key))
    selected_pairs.sort(key=lambda item: (item[0], item[1], item[2], len(item[3][0]), item[3]))

    kept_pairs: dict[tuple[str, str], set[str]] = {}
    kept_zh: set[str] = set()
    kept_en: set[str] = set()
    for _, _, _, key in selected_pairs[:max_pairs]:
        kept_pairs[key] = set()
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


def _is_capitalized_tokens(raw_toks: Sequence[str], low_toks: Sequence[str]) -> bool:
    """Return True when every non-minor token starts with uppercase or a digit."""
    body = [
        raw
        for raw, low in zip(raw_toks, low_toks)
        if low not in _TITLE_MINOR_WORDS
    ] or list(raw_toks)
    return bool(body) and all(w[0].isupper() or w[0].isdigit() for w in body)


def _is_capitalized_surface(surface: str) -> bool:
    raw_toks = _EN_WORD_RE.findall(surface)
    if not raw_toks:
        return False
    low_toks = [t.casefold() for t in raw_toks]
    return _is_capitalized_tokens(raw_toks, low_toks)


def _pick_official_en_surface(surfaces: Mapping[str, int], fallback: str) -> str:
    """Pick the most frequent capitalized prose spelling (preserving hyphens/dots)."""
    if not surfaces:
        return fallback
    cap_items = [
        (cnt, span) for span, cnt in surfaces.items() if _is_capitalized_surface(span)
    ]
    pool = cap_items if cap_items else [(cnt, span) for span, cnt in surfaces.items()]
    pool.sort(key=lambda item: (-item[0], item[1]))
    return pool[0][1]


def _is_prose_en_segment(
    es: str, raw_toks: Sequence[str], low_toks: Sequence[str]
) -> bool:
    """Return True for running prose (excludes ALL-CAPS and Title-Case headings/buttons)."""
    if len(raw_toks) < 2 or es.isupper():
        return False
    for idx in range(1, len(raw_toks)):
        if raw_toks[idx][0].islower() and low_toks[idx] not in _EN_STOPWORDS:
            return True
    return False


def _is_boundary_locked(
    cond_votes: int,
    cb: int,
    glob_votes: int,
    glob_free: int,
    cg: int,
) -> bool:
    """Return True when a phrase edge is statistically locked to one neighbor."""
    if cond_votes == cb or cond_votes >= 0.94 * cb:
        return True
    if cond_votes >= 0.90 * cb and glob_votes >= 0.88 * cg:
        return True
    if glob_free == 0 and cond_votes >= 0.80 * cb:
        return True
    return False


def mine_aligned_corpus(
    wutheringdata_root: Path,
    cards: Sequence[EntityCard],
    cv_names: Sequence[Mapping[str, str]] = (),
    *,
    min_phrase_cooccur: int = 3,
    min_phrase_dice: float = 0.35,
    min_phrase_pmi: float = 4.0,
    min_phrase_cap_ratio: float = 0.60,
    max_phrases_per_zh: int = 2,
    max_phrases_per_en: int = 1,
) -> MiningResult:
    """Run one streaming pass over aligned MultiText to mine all 3 tables."""
    root = Path(wutheringdata_root)

    # 1. Prepare surface_prior matchers (separate zh-Hans and zh-Hant-only indices)
    hans_targets, hant_only_targets = _build_prior_targets(cards)
    hans_by_surface: dict[str, list[_PriorTarget]] = defaultdict(list)
    for target in hans_targets:
        hans_by_surface[target.surface_zh].append(target)

    hant_by_surface: dict[str, list[_PriorTarget]] = defaultdict(list)
    for target in hant_only_targets:
        hant_by_surface[target.surface_zh].append(target)
    hant_index = _build_two_char_index(hant_by_surface.keys())

    # 2. Prepare archive-seeded phrase candidates and compact Boyer-Moore slots
    phrase_spec = extract_phrase_candidates(cards)
    # Combine surface_prior and phrase ZH keys in one index so single-sentence rows
    # (the common case) scan zh_clean only once.
    hans_index = _build_two_char_index(hans_by_surface.keys() | phrase_spec.zh_cands)
    phrase_zh_index = _build_two_char_index(phrase_spec.zh_cands)
    phrase_zh_cands = phrase_spec.zh_cands
    phrase_en_cands = phrase_spec.en_cands
    tmp_en_by_zh: dict[str, list[str]] = defaultdict(list)
    for zg, eg in phrase_spec.pairs:
        tmp_en_by_zh[zg].append(eg)
    phrase_en_by_zh: dict[str, tuple[str, ...]] = {
        zg: tuple(eg_list) for zg, eg_list in tmp_en_by_zh.items()
    }
    tmp_en_by_zh.clear()
    en_first_max: dict[str, int] = {}
    for eg in phrase_en_cands:
        first = eg.split(" ", 1)[0]
        words = eg.count(" ") + 1
        if words > en_first_max.get(first, 0):
            en_first_max[first] = words

    # Global and conditional Boyer-Moore majority slots for boundary locking:
    # zh_glob[z] = [count, l_tok, l_votes, l_free, r_tok, r_votes, r_free]
    # en_glob[e] = [count, l_tok, l_votes, l_free, r_tok, r_votes, r_free, prose_tot, prose_cap]
    # pair_stats[(z, e)] = [count, zl_t, zl_v, zl_f, zr_t, zr_v, zr_f, el_t, el_v, el_f, er_t, er_v, er_f]
    phrase_zh_glob: dict[str, list[Any]] = {}
    phrase_en_glob: dict[str, list[Any]] = {}
    phrase_en_surfaces: dict[str, Counter[str]] = defaultdict(Counter)
    phrase_pair_stats: dict[tuple[str, str], list[Any]] = {}
    seen_phrase_segs: set[bytes] = set()
    pzh_index_get = phrase_zh_index.get
    en_first_get = en_first_max.get
    en_first_set = frozenset(en_first_max)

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
            for target in hans_by_surface.get(surface, ()):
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

        # (b) phrases: deduplicated sentence-level co-occurrence & neighbor-lock stats
        if phrase_spec.pairs:
            for zs, es in _iter_aligned_phrase_segments(zh_clean, en_clean, max_zh=300, max_en=600):
                raw_toks = _EN_WORD_RE.findall(es)
                if raw_toks:
                    if "'" in es or "’" in es:
                        low_toks = [
                            lt[:-2]
                            if len(lt) > 2 and (lt.endswith("'s") or lt.endswith("’s"))
                            else lt
                            for lt in (rt.lower() for rt in raw_toks)
                        ]
                    else:
                        low_toks = [rt.lower() for rt in raw_toks]
                    has_en_prefix = not en_first_set.isdisjoint(low_toks)
                else:
                    low_toks = []
                    has_en_prefix = False
                if zs is zh_clean:
                    zh_hits_in_cands = hit_hans & phrase_zh_cands
                    if not zh_hits_in_cands and not has_en_prefix:
                        continue
                else:
                    zh_hits_in_cands = set()

                es_low = en_lower if es is en_clean else es.casefold()
                sig = _segment_signature(zs, es_low)
                if sig in seen_phrase_segs:
                    continue
                seen_phrase_segs.add(sig)

                zlen = len(zs)
                hit_pzh: dict[str, tuple[str, str]] = {}
                if zs is zh_clean:
                    for zg in zh_hits_in_cands:
                        idx = zs.find(zg)
                        if idx >= 0:
                            if idx > 0:
                                ch = zs[idx - 1]
                                lc = ch if ("\u3400" <= ch <= "\u9fff" or ch == "·") else ""
                            else:
                                lc = ""
                            end = idx + len(zg)
                            if end < zlen:
                                ch = zs[end]
                                rc = ch if ("\u3400" <= ch <= "\u9fff" or ch == "·") else ""
                            else:
                                rc = ""
                            hit_pzh[zg] = (lc, rc)
                else:
                    for i in range(zlen - 1):
                        cands = pzh_index_get(zs[i : i + 2])
                        if cands is None:
                            continue
                        for zg in cands:
                            if zg not in hit_pzh and zs.startswith(zg, i):
                                if i > 0:
                                    ch = zs[i - 1]
                                    lc = ch if ("\u3400" <= ch <= "\u9fff" or ch == "·") else ""
                                else:
                                    lc = ""
                                end = i + len(zg)
                                if end < zlen:
                                    ch = zs[end]
                                    rc = ch if ("\u3400" <= ch <= "\u9fff" or ch == "·") else ""
                                else:
                                    rc = ""
                                hit_pzh[zg] = (lc, rc)

                hit_pen: dict[str, tuple[str, str]] = {}
                if has_en_prefix:
                    is_prose = _is_prose_en_segment(es, raw_toks, low_toks)
                    has_mid_punct = is_prose and (
                        ". " in es
                        or ":" in es
                        or "! " in es
                        or "? " in es
                        or ";" in es
                        or "—" in es
                        or "…" in es[:-1]
                        or " - " in es
                    )
                    matches: list[re.Match[str]] | None = None
                    tlen = len(low_toks)
                    for i, tok in enumerate(low_toks):
                        max_w = en_first_get(tok)
                        if max_w is None:
                            continue
                        upper_w = min(max_w, tlen - i)
                        lt = ""
                        lt_ready = False
                        sent_start_checked = False
                        is_sent_start = i == 0
                        cand = tok
                        for width in range(1, upper_w + 1):
                            if width > 1:
                                cand = f"{cand} {low_toks[i + width - 1]}"
                            if cand not in phrase_en_cands:
                                continue
                            if cand not in hit_pen:
                                if not lt_ready:
                                    lt = _en_neighbor_stem(low_toks[i - 1]) if i > 0 else ""
                                    lt_ready = True
                                end_i = i + width
                                rt = _en_neighbor_stem(low_toks[end_i]) if end_i < tlen else ""
                                hit_pen[cand] = (lt, rt)
                            if is_prose:
                                if not sent_start_checked:
                                    sent_start_checked = True
                                    if i > 0 and has_mid_punct:
                                        if matches is None:
                                            matches = list(_EN_WORD_RE.finditer(es))
                                        pre = es[: matches[i].start()].rstrip(_STRIP_PRE_CHARS)
                                        is_sent_start = (not pre) or (pre[-1] in _SENT_START_PUNCT)
                                if not is_sent_start:
                                    eslot = phrase_en_glob.get(cand)
                                    if eslot is None:
                                        eslot = [0, "", 0, 0, "", 0, 0, 0, 0]
                                        phrase_en_glob[cand] = eslot
                                    eslot[7] += 1
                                    if width == 1:
                                        r0 = raw_toks[i]
                                        if r0[0].isupper() or r0[0].isdigit():
                                            eslot[8] += 1
                                        span = r0
                                    else:
                                        if _is_capitalized_tokens(
                                            raw_toks[i : i + width], low_toks[i : i + width]
                                        ):
                                            eslot[8] += 1
                                        if matches is None:
                                            matches = list(_EN_WORD_RE.finditer(es))
                                        span = " ".join(
                                            es[matches[i].start() : matches[i + width - 1].end()].split()
                                        )
                                    if len(span) > 2 and (
                                        span.endswith("'s") or span.endswith("’s")
                                    ):
                                        span = span[:-2]
                                    if span and not _BAD_SPAN_PUNCT_RE.search(span):
                                        phrase_en_surfaces[cand][span] += 1

                for zg, (zlc, zrc) in hit_pzh.items():
                    zslot = phrase_zh_glob.get(zg)
                    if zslot is None:
                        zslot = [0, "", 0, 0, "", 0, 0]
                        phrase_zh_glob[zg] = zslot
                    zslot[0] += 1
                    _bm_update(zslot, 1, zlc)
                    _bm_update(zslot, 4, zrc)

                for eg, (elc, erc) in hit_pen.items():
                    eslot = phrase_en_glob.get(eg)
                    if eslot is None:
                        eslot = [0, "", 0, 0, "", 0, 0, 0, 0]
                        phrase_en_glob[eg] = eslot
                    eslot[0] += 1
                    _bm_update(eslot, 1, elc)
                    _bm_update(eslot, 4, erc)

                if hit_pzh and hit_pen:
                    n_hit_en = len(hit_pen)
                    for zg, (zlc, zrc) in hit_pzh.items():
                        eg_tuple = phrase_en_by_zh[zg]
                        if len(eg_tuple) <= n_hit_en:
                            for eg in eg_tuple:
                                eb = hit_pen.get(eg)
                                if eb is not None:
                                    pair = (zg, eg)
                                    ps = phrase_pair_stats.get(pair)
                                    if ps is None:
                                        ps = [0, "", 0, 0, "", 0, 0, "", 0, 0, "", 0, 0]
                                        phrase_pair_stats[pair] = ps
                                    ps[0] += 1
                                    _bm_update(ps, 1, zlc)
                                    _bm_update(ps, 4, zrc)
                                    _bm_update(ps, 7, eb[0])
                                    _bm_update(ps, 10, eb[1])
                        else:
                            for eg, eb in hit_pen.items():
                                pair = (zg, eg)
                                if pair in phrase_spec.pairs:
                                    ps = phrase_pair_stats.get(pair)
                                    if ps is None:
                                        ps = [0, "", 0, 0, "", 0, 0, "", 0, 0, "", 0, 0]
                                        phrase_pair_stats[pair] = ps
                                    ps[0] += 1
                                    _bm_update(ps, 1, zlc)
                                    _bm_update(ps, 4, zrc)
                                    _bm_update(ps, 7, eb[0])
                                    _bm_update(ps, 10, eb[1])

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

    seen_phrase_segs.clear()

    # Filter by support/Dice/PMI, official prose capitalization, and boundary locks.
    # Filtering non-term lowercase English phrases BEFORE global greedy matching prevents
    # generic words (e.g. "amplified", "attack") from displacing official terms
    # ("DMG Amplification", "ATK").
    raw_phrase_rows: list[dict[str, Any]] = []
    n_rows = max(aligned_rows, 1)
    min_prose_obs = min(2, min_phrase_cooccur)
    for (zg, eg), ps in phrase_pair_stats.items():
        c_both = ps[0]
        if c_both < min_phrase_cooccur:
            continue
        zg_slot = phrase_zh_glob[zg]
        eg_slot = phrase_en_glob[eg]
        c_zh = zg_slot[0]
        c_en = eg_slot[0]
        if c_zh <= 0 or c_en <= 0:
            continue
        prose_tot = eg_slot[7]
        prose_cap = eg_slot[8]
        if prose_tot < min_prose_obs or (prose_cap / prose_tot) < min_phrase_cap_ratio:
            continue
        dice = (2.0 * c_both) / (c_zh + c_en)
        pmi = math.log2((c_both * n_rows) / (c_zh * c_en))
        if dice < min_phrase_dice or pmi < min_phrase_pmi:
            continue
        if (
            _is_boundary_locked(ps[2], c_both, zg_slot[2], zg_slot[3], c_zh)
            or _is_boundary_locked(ps[5], c_both, zg_slot[5], zg_slot[6], c_zh)
            or _is_boundary_locked(ps[8], c_both, eg_slot[2], eg_slot[3], c_en)
            or _is_boundary_locked(ps[11], c_both, eg_slot[5], eg_slot[6], c_en)
        ):
            continue
        surfaces = phrase_en_surfaces.get(eg)
        if not surfaces:
            continue
        raw_phrase_rows.append(
            {
                "phrase_zh": zg,
                "phrase_en": _pick_official_en_surface(surfaces, eg),
                "_en_norm": eg,
                "count_zh": c_zh,
                "count_en": c_en,
                "count_both": c_both,
                "dice": round(dice, 6),
                "pmi": round(pmi, 6),
                "source_roles": sorted(phrase_spec.pairs.get((zg, eg), ())),
            }
        )
    phrase_pair_stats.clear()
    phrase_zh_glob.clear()
    phrase_en_glob.clear()
    phrase_en_surfaces.clear()

    # Global best-Dice greedy alignment: highest mutual specificity wins first,
    # rejecting nested spans on either side and opposite-direction cross-swaps.
    raw_phrase_rows.sort(
        key=lambda r: (
            -r["dice"],
            -r["count_both"],
            len(r["phrase_zh"]),
            r["_en_norm"].count(" "),
            r["phrase_zh"],
            r["_en_norm"],
        )
    )
    kept_by_en: dict[str, list[dict[str, Any]]] = defaultdict(list)
    kept_by_zh: dict[str, list[dict[str, Any]]] = defaultdict(list)
    accepted_by_en_word: dict[str, list[tuple[str, str]]] = defaultdict(list)
    phrase_rows: list[dict[str, Any]] = []
    for row in raw_phrase_rows:
        zg = row["phrase_zh"]
        eg = row["_en_norm"]
        en_list = kept_by_en[eg]
        if len(en_list) >= max_phrases_per_en:
            continue
        if any(zg in k["phrase_zh"] or k["phrase_zh"] in zg for k in en_list):
            continue
        zh_list = kept_by_zh[zg]
        if len(zh_list) >= max_phrases_per_zh:
            continue
        if zh_list and row["dice"] < zh_list[0]["dice"] * 0.75:
            continue
        if any(
            _contains_en_phrase(k["_en_norm"], eg) or _contains_en_phrase(eg, k["_en_norm"])
            for k in zh_list
        ):
            continue
        # Monotonicity guard: reject opposite-direction cross-nesting against
        # a stronger accepted pair (e.g. shorter ZH paired with longer EN).
        eg_words = eg.split()
        cross_nested = False
        for word in eg_words:
            for kg, kp in accepted_by_en_word.get(word, ()):
                if kg == zg or kp == eg:
                    continue
                if (
                    (zg in kg and _contains_en_phrase(eg, kp))
                    or (kg in zg and _contains_en_phrase(kp, eg))
                ):
                    cross_nested = True
                    break
            if cross_nested:
                break
        if cross_nested:
            continue
        en_list.append(row)
        zh_list.append(row)
        for word in eg_words:
            accepted_by_en_word[word].append((zg, eg))
        phrase_rows.append(row)
    for row in phrase_rows:
        row.pop("_en_norm", None)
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
