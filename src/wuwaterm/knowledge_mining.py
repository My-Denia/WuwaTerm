"""Single-pass streaming corpus mining over aligned WutheringData MultiText.

Pure builder-layer module: not imported by translation runtime modules.
Builds three compact offline tables in SQLite:
  - ``surface_prior``: contextual official-name grounding rate (``linked / total``),
    plus ``field_family='cv_name', prior=0.0`` negative-shield entries from archives.
  - ``senses``: ambiguous surfaces clustered by TextMap key family and ``field_role``
    (preserves competing senses instead of picking a single default).
  - ``phrases``: names the official text delimits on both sides itself (a whole
    short line, a colour or link tag, brackets or quotes), verified by how often
    both sides occur together in running text.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
import math
from pathlib import Path
import re
from typing import Any

from .domain_knowledge import entity_policy
from .knowledge_archive import (
    DEFAULT_LANGUAGES,
    EntityCard,
    clean_archive_text,
    is_dirty_text,
    iter_aligned_multitext,
)

MINING_SCHEMA_VERSION = "wuwaterm.knowledge_mining.v1"

_EN_WORD_RE = re.compile(r"[A-Za-z0-9]+(?:['’-][A-Za-z0-9]+)*")
# ``<color=Highlight>name</color>`` and ``<te href=800018>name</te>``.
_MARKUP_RE = re.compile(r"<(color|te)(?:=|\s+)([^>]*)>(.*?)</\1>", re.DOTALL)
_ZH_QUOTED_RE = re.compile(r"[「『【《“]([^「『【《“」』】》”\n]+)[」』】》”]")
_EN_QUOTED_RE = re.compile(
    r"\"([^\"\n]+)\"|“([^”\n]+)”|\[([^\]\n]+)\]|(?<!\w)'([^'\n]+)'(?!\w)"
)
_ZH_NAME_RE = re.compile(r"[\u3400-\u9fff]+(?:·[\u3400-\u9fff]+)*")
# Title case: only short function words inside the name may start in lower case
# (``Bell of the Dawn``, not ``Thank you``).
_EN_NAME_RE = re.compile(
    r"[A-Z0-9][\w'’.-]*(?:(?: - |: | )(?:[A-Z0-9][\w'’.-]*|[a-z]{1,4}(?= )))*", re.ASCII
)
_EN_NAME_SEPARATOR_RE = re.compile(r" - |: ")
# What may stand between two words of one sentence.
_SAME_SENTENCE_GAP_RE = re.compile(r"[ '\"“‘\[(-]+|, ")
_SPACE_RE = re.compile(r"\s+")
_HAS_CJK_RE = re.compile(r"[\u3400-\u9fff]")
_PLACEHOLDER_BRACES_RE = re.compile(r"\{[^{}]*\}")

_MAX_NAME_CJK_CHARS = 12
_MAX_NAME_EN_WORDS = 6
# Running-text rows in which both sides of a phrase must occur together, and
# the Dice score those rows must reach. A leading part that official text never
# delimits by itself needs the stronger score.
_MIN_PHRASE_SUPPORT = 5
_MIN_PHRASE_DICE = 0.60
_MIN_LEADING_PART_DICE = 0.80
# Rows that write the English capitalised inside a sentence. Names keep their
# capitals there; button captions, objectives and dialogue lines do not.
_MIN_MID_SENTENCE_ROWS = 2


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


def _name_pair(zh: str, en: str) -> tuple[str, str] | None:
    """Return the trimmed pair when both sides are shaped like a name."""
    zh = zh.strip(" 「」『』【】《》“”，。！？：")
    en = _SPACE_RE.sub(" ", en).strip(" \"“”[],.!?:;")
    if not 2 <= len(zh) <= _MAX_NAME_CJK_CHARS or not _ZH_NAME_RE.fullmatch(zh):
        return None
    if not _EN_NAME_RE.fullmatch(en) or len(_EN_WORD_RE.findall(en)) > _MAX_NAME_EN_WORDS:
        return None
    return zh, en


def _delimited_pairs(raw_zh: str, raw_en: str, zh: str, en: str) -> set[tuple[str, str]]:
    """Pair the names one aligned row delimits alike on both sides.

    A name is a whole line, a colour or link tag, or a bracketed or quoted span.

    Languages order their clauses differently, so a row that marks several names
    offers every combination; the counts across rows decide between them.
    """
    groups: list[tuple[list[str], list[str]]] = [([zh], [en])]
    if quoted_zh := _ZH_QUOTED_RE.findall(zh):
        groups.append((quoted_zh, ["".join(found) for found in _EN_QUOTED_RE.findall(en)]))
    if "<" in raw_zh:
        tagged: dict[tuple[str, str], tuple[list[str], list[str]]] = defaultdict(lambda: ([], []))
        for side, raw in enumerate((raw_zh, raw_en)):
            for tag, attribute, inner in _MARKUP_RE.findall(raw):
                tagged[tag, attribute.strip()][side].append(clean_archive_text(inner))
        groups.extend(tagged.values())
    return {
        pair
        for zh_spans, en_spans in groups
        if len(zh_spans) == len(en_spans)
        for zh_span in zh_spans
        for en_span in en_spans
        if (pair := _name_pair(zh_span, en_span)) is not None
    }


def _leading_parts(pairs: Iterable[tuple[str, str]]) -> set[tuple[str, str]]:
    """Split the qualifying first part off names built alike in both languages.

    ``恒谐·干涉 = Tune Concord - Interfered`` gives ``恒谐 = Tune Concord``, and
    ``变奏技能 = Intro Skill`` minus ``技能 = Skill`` gives ``变奏 = Intro``. The
    remaining part (``干涉``, ``技能``) is the generic half and is not split off.
    One name alone does not show where the halves meet (``潮汐任务 = Main Quest``
    does not make ``潮汐`` mean Main), so a part must recur in another name.
    """
    pairs = set(pairs)
    english: dict[str, set[str]] = defaultdict(set)
    for zh, en in pairs:
        english[zh].add(en)
    parts: dict[tuple[str, str], set[str]] = defaultdict(set)
    for zh, en in pairs:
        zh_parts = zh.split("·")
        en_parts = _EN_NAME_SEPARATOR_RE.split(en)
        if len(zh_parts) == len(en_parts) > 1:
            parts[zh_parts[0], en_parts[0]].add(zh)
        for cut in range(2, len(zh) - 1):
            for tail in english.get(zh[cut:], ()):
                if en.endswith(f" {tail}"):
                    parts[zh[:cut], en[: -len(tail) - 1]].add(zh)
    return {
        part for part, names in parts.items() if len(names) > 1 and _name_pair(*part) == part
    } - pairs


def _verify_phrases(
    delimited: Mapping[tuple[str, str], int], body: Sequence[tuple[str, str]]
) -> list[dict[str, Any]]:
    """Keep the delimited pairs that running official text confirms."""
    times_delimited: Counter[tuple[str, str]] = Counter()
    spellings: dict[str, Counter[str]] = defaultdict(Counter)
    for (zh, en), count in [*delimited.items(), *((part, 0) for part in _leading_parts(delimited))]:
        key = " ".join(_EN_WORD_RE.findall(en))
        times_delimited[zh, key] += count
        spellings[key][en] += count
    partners: dict[str, list[str]] = defaultdict(list)
    for zh, key in times_delimited:
        partners[key].append(zh)
    # First word -> second word ("" for a one-word name) -> lengths to try.
    openings: dict[str, dict[str, set[int]]] = defaultdict(lambda: defaultdict(set))
    for key in spellings:
        words = key.split(" ")
        openings[words[0]][words[1] if len(words) > 1 else ""].add(len(words))

    # Only the official capitalised spelling counts: lowercase ``fate`` in a
    # sentence is the ordinary word, not evidence for a name.
    en_rows: Counter[str] = Counter()
    both_rows: Counter[tuple[str, str]] = Counter()
    mid_sentence_rows: Counter[str] = Counter()
    for zh_text, en_text in body:
        words = _EN_WORD_RE.findall(en_text)
        found: dict[str, int] = {}
        for start, word in enumerate(words):
            if word not in openings:
                continue
            if "" in openings[word]:
                found[word] = start
            for width in openings[word].get("".join(words[start + 1 : start + 2]), ()):
                key = " ".join(words[start : start + width])
                if key in spellings:
                    found[key] = start
        for key, start in found.items():
            en_rows[key] += 1
            for zh in partners[key]:
                if zh in zh_text:
                    both_rows[zh, key] += 1
            if start and mid_sentence_rows[key] < _MIN_MID_SENTENCE_ROWS:
                matches = list(_EN_WORD_RE.finditer(en_text))
                gap = en_text[matches[start - 1].end() : matches[start].start()]
                mid_sentence_rows[key] += _SAME_SENTENCE_GAP_RE.fullmatch(gap) is not None

    supported = {
        pair: both
        for pair, both in both_rows.items()
        if both >= _MIN_PHRASE_SUPPORT and mid_sentence_rows[pair[1]] >= _MIN_MID_SENTENCE_ROWS
    }
    zh_index = _build_two_char_index(zh for zh, _key in supported)
    zh_rows: Counter[str] = Counter()
    for zh_text, _en_text in body:
        zh_rows.update(_find_indexed_surfaces(zh_text, zh_index))

    # Each side keeps the partner it is delimited with most often.
    ranked: list[tuple[int, float, int, str, str]] = []
    for (zh, key), both in supported.items():
        count = times_delimited[zh, key]
        dice = 2.0 * both / (zh_rows[zh] + en_rows[key])
        if dice >= (_MIN_PHRASE_DICE if count else _MIN_LEADING_PART_DICE):
            ranked.append((count, dice, both, zh, key))
    ranked.sort(reverse=True)
    rows: list[dict[str, Any]] = []
    used: set[str] = set()
    for _count, dice, both, zh, key in ranked:
        if zh in used or key in used:
            continue
        used.update((zh, key))
        # Official text also writes ``集谐·偏移`` as ``集谐偏移``.
        for spelling in dict.fromkeys((zh, zh.replace("·", ""))):
            rows.append(
                {
                    "phrase_zh": spelling,
                    "phrase_en": max(spellings[key], key=lambda en: (spellings[key][en], en)),
                    "count_both": both,
                    "dice": round(dice, 6),
                    "pmi": round(math.log2(both * len(body) / (zh_rows[zh] * en_rows[key])), 6),
                }
            )
    return rows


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
        if entity_policy(card.entity_type).index_mode in ("shield", "archive"):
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
) -> MiningResult:
    """Stream aligned MultiText once, then verify phrases against its running text."""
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

    hans_index = _build_two_char_index(hans_by_surface)

    # 2. Names the rows delimit themselves, and the text that verifies them
    delimited: Counter[tuple[str, str]] = Counter()
    body: list[tuple[str, str]] = []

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

        # (b) phrases: names the row delimits, verified against all rows below
        body.append((zh_clean, en_clean))
        delimited.update(_delimited_pairs(raw_zh, raw_en, zh_clean, en_clean))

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

    phrase_rows = _verify_phrases(delimited, body)

    stats = {
        "schema_version": MINING_SCHEMA_VERSION,
        "aligned_rows": aligned_rows,
        "surface_prior_rows": len(surface_prior_rows),
        "surface_prior_non_cv_rows": len(surface_prior_rows) - len(cv_shield_rows),
        "cv_shield_rows": len(cv_shield_rows),
        "sense_rows": len(sense_rows),
        "multi_translation_surfaces": multi_translation_surfaces,
        "multi_role_surfaces": multi_role_surfaces,
        "phrase_candidate_pairs": len(delimited),
        "phrase_rows_verified": len(phrase_rows),
    }

    return MiningResult(
        aligned_rows=aligned_rows,
        surface_prior_rows=surface_prior_rows,
        sense_rows=sense_rows,
        phrase_rows=phrase_rows,
        stats=stats,
    )
