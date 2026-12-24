"""Single-pass streaming corpus mining over aligned WutheringData MultiText.

Pure builder-layer module: not imported by translation runtime modules.
Builds three compact offline tables in SQLite:
  - ``surface_prior``: contextual official-name grounding rate (``linked / total``),
    plus ``field_family='cv_name', prior=0.0`` negative-shield entries from archives.
  - ``senses``: ambiguous surfaces clustered by TextMap key family and ``field_role``
    (preserves competing senses instead of picking a single default).
  - ``phrases``: official CJK-EN phrase pairs discovered from maximal capitalized
    English spans in running prose and aligned by full-corpus Dice and PMI.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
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
_ZH_SENT_SPLIT_RE = re.compile(r"[。！？；\n]+")
_EN_SENT_SPLIT_RE = re.compile(
    r"(?<!\b[A-Z][a-z]\.)(?<!\b[A-Z][a-z]{2}\.)(?<!\b[A-Z][a-z]{3}\.)(?<=[.!?])\s+|\n+"
)
_SPACE_RE = re.compile(r"\s+")
_HAS_CJK_RE = re.compile(r"[\u3400-\u9fff]")
_PLACEHOLDER_BRACES_RE = re.compile(r"\{[^{}]*\}")
_DIGIT_TRANS = str.maketrans("0123456789", "##########")

# Pure Chinese grammatical/modal particles that cannot begin or end a lexical term.
_ZH_EDGE_PARTICLES = frozenset("的了着吗呢吧啊哦呀嘛")
# Only "of" and articles bridge a capitalized English proper-name span
# (keeps "Port City of Guixu", "Order of the Deep" while splitting clauses like
# "RES to Electro DMG" or "Crit. Rate and Crit. DMG").
_SPAN_CONNECTORS = frozenset({"of", "the", "a", "an"})
_HEADING_MINOR_WORDS = _SPAN_CONNECTORS | frozenset(
    {"in", "on", "at", "to", "for", "with", "and", "or", "by", "as", "from", "into"}
)
_SENT_START_PUNCT = frozenset(".!?:;\n…—")
_MID_SENT_PUNCT_RE = re.compile(r"[.!?:;\n…—]")
_STRIP_PRE_CHARS = " \t\"“'‘([【「—-"
_PRONOUN_I = frozenset({"i", "i'm", "i've", "i'll", "i'd", "i’m", "i’ve", "i’ll", "i’d"})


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


def _strip_placeholders(text: str) -> str:
    if "{" not in text:
        return text
    return _SPACE_RE.sub(" ", _PLACEHOLDER_BRACES_RE.sub(" | ", text)).strip()


def _iter_aligned_phrase_segments(
    zh_text: str,
    en_text: str,
    *,
    max_zh: int = 300,
    max_en: int = 600,
) -> Iterable[tuple[str, str]]:
    """Yield placeholder-stripped aligned bilingual sentence segments."""
    zh_clean = _strip_placeholders(zh_text)
    en_clean = _strip_placeholders(en_text)
    if not zh_clean or not en_clean:
        return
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
    if len(zh_sents) <= 1:
        if len(zh_clean) <= max_zh and len(en_clean) <= max_en:
            yield zh_clean, en_clean
        return
    en_sents = [s.strip() for s in _EN_SENT_SPLIT_RE.split(en_clean) if s.strip()]
    if len(zh_sents) == len(en_sents):
        for zs, es in zip(zh_sents, en_sents):
            if len(zs) <= max_zh and len(es) <= max_en:
                yield zs, es
    elif len(zh_clean) <= max_zh and len(en_clean) <= max_en:
        yield zh_clean, en_clean


def _segment_signature(zs: str, es_low: str) -> int:
    """Compact template signature collapsing numeric rank variants within one run."""
    return hash((zs.translate(_DIGIT_TRANS), es_low.translate(_DIGIT_TRANS)))


def _strip_possessive(token: str) -> str:
    if len(token) > 2 and (token.endswith("'s") or token.endswith("’s")):
        return token[:-2]
    return token


def _is_prose_en_segment(
    es: str, raw_toks: Sequence[str], low_toks: Sequence[str]
) -> bool:
    """Return True for running prose (excludes ALL-CAPS and Title-Case headings/buttons)."""
    if len(raw_toks) < 2 or es.isupper():
        return False
    for idx in range(1, len(raw_toks)):
        if raw_toks[idx][0].islower() and low_toks[idx] not in _HEADING_MINOR_WORDS:
            return True
    return False


def _extract_maximal_cap_spans(es: str) -> list[tuple[str, str]]:
    """Extract maximal capitalized English spans from non-sentence-start running prose.

    Skips sentence-start tokens, ALL-CAPS lines, and Title-Case headings/buttons.
    Allows internal ``of``/article connectors and short abbreviation dots
    (e.g. ``Crit. DMG``, ``Mt. Firmament``).
    """
    if " " not in es or es.isupper() or es[1:].islower():
        return []
    matches = list(_EN_WORD_RE.finditer(es))
    n = len(matches)
    if n < 2:
        return []
    raw_toks = [m.group(0) for m in matches]
    if not any(t[0].isupper() for t in raw_toks[1:]):
        return []
    low_toks = [t.lower() for t in raw_toks]
    if "'" in es or "’" in es:
        low_toks = [_strip_possessive(t) for t in low_toks]
    if not _is_prose_en_segment(es, raw_toks, low_toks):
        return []

    spans: list[tuple[str, str]] = []
    i = 1  # token 0 is always sentence-start
    while i < n:
        if not raw_toks[i][0].isupper() or low_toks[i] in _SPAN_CONNECTORS:
            i += 1
            continue
        pre = es[matches[i - 1].end() : matches[i].start()].rstrip(_STRIP_PRE_CHARS)
        if pre and pre[-1] in _SENT_START_PUNCT:
            prev_raw = raw_toks[i - 1]
            if not (
                pre == "."
                and prev_raw[0].isupper()
                and not prev_raw.isupper()
                and len(prev_raw) <= 4
            ):
                i += 1
                continue

        start_i = i
        end_i = i
        j = i + 1
        while j < n:
            sep = es[matches[j - 1].end() : matches[j].start()]
            is_ws = sep.strip() == "" and "\n" not in sep
            is_abbr = (
                sep.strip() == "."
                and raw_toks[j - 1][0].isupper()
                and not raw_toks[j - 1].isupper()
                and len(raw_toks[j - 1]) <= 4
                and "\n" not in sep
            )
            if not (is_ws or is_abbr):
                break
            if raw_toks[j][0].isupper():
                end_i = j
                j += 1
            elif low_toks[j] in _SPAN_CONNECTORS and not is_abbr:
                k = j + 1
                while (
                    k < n
                    and k - j <= 2
                    and es[matches[k - 1].end() : matches[k].start()].strip() == ""
                    and low_toks[k] in _SPAN_CONNECTORS
                ):
                    k += 1
                if (
                    k < n
                    and es[matches[k - 1].end() : matches[k].start()].strip() == ""
                    and raw_toks[k][0].isupper()
                ):
                    end_i = k
                    j = k + 1
                else:
                    break
            else:
                break

        surface = _strip_possessive(
            " ".join(es[matches[start_i].start() : matches[end_i].end()].split())
        )
        key_toks = low_toks[start_i : end_i + 1]
        en_key = " ".join(key_toks)
        if not (len(key_toks) == 1 and (len(key_toks[0]) < 3 or key_toks[0] in _PRONOUN_I)):
            spans.append((en_key, surface))
        i = end_i + 1
    return spans


def _extract_cjk_ngrams(text: str, min_len: int = 2, max_len: int = 8) -> set[str]:
    """Return unique CJK substrings of ``min_len..max_len`` without particle edges."""
    out: set[str] = set()
    particles = _ZH_EDGE_PARTICLES
    out_add = out.add
    for run in _CJK_RUN_RE.findall(text):
        rlen = len(run)
        for idx in range(rlen - min_len + 1):
            if run[idx] in particles:
                continue
            hi = min(idx + max_len, rlen)
            for end in range(idx + min_len, hi + 1):
                if run[end - 1] not in particles:
                    out_add(run[idx:end])
    return out


def _drop_exact_substrings(counts: Mapping[str, int]) -> set[str]:
    """Drop shorter CJK substrings that never appear outside a longer superstring."""
    ordered = sorted(counts.items(), key=lambda kv: (-len(kv[0]), -kv[1], kv[0]))
    kept: list[tuple[str, int]] = []
    for gram, cnt in ordered:
        if any(gram in longer and lcnt >= cnt for longer, lcnt in kept):
            continue
        kept.append((gram, cnt))
    return {gram for gram, _ in kept}


def _build_two_char_index(
    surfaces: Iterable[str],
) -> dict[str, tuple[tuple[int, ...], frozenset[str]]]:
    buckets: dict[str, set[str]] = defaultdict(set)
    for s in surfaces:
        if len(s) >= 2:
            buckets[s[:2]].add(s)
    return {
        k: (tuple(sorted({len(s) for s in v}, reverse=True)), frozenset(v))
        for k, v in buckets.items()
    }


def _find_indexed_surfaces(
    text: str, index: Mapping[str, tuple[tuple[int, ...], frozenset[str]]]
) -> set[str]:
    found: set[str] = set()
    n = len(text)
    if n < 2:
        return found
    index_get = index.get
    found_add = found.add
    for i in range(n - 1):
        entry = index_get(text[i : i + 2])
        if entry is None:
            continue
        lengths, cands = entry
        for length in lengths:
            if i + length <= n:
                sub = text[i : i + length]
                if sub in cands:
                    found_add(sub)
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
    """Split surface-prior targets into ``zh-Hans`` and ``zh-Hant``-only sets."""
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
        # same CV also has a Chinese spelling.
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


def _mine_phrases(
    segments: Sequence[tuple[str, str]],
    en_cap_prose: Counter[str],
    en_surfaces: dict[str, Counter[str]],
    en_zh_samples: dict[str, list[str]],
    *,
    min_cooccur: int,
    min_dice: float,
    min_pmi: float,
    min_cap_ratio: float,
    superstring_ratio: float = 0.85,
    max_samples_per_en: int = 48,
) -> tuple[list[dict[str, Any]], int, int]:
    """Align capitalized English spans with Chinese substrings by full-corpus Dice/PMI."""
    # Recover productive capitalized prefixes shared by >= 2 distinct continuations
    # (e.g. "Off-Tune" -> Level/Buildup, "Tune" -> Break/Strain/Concord/Rupture,
    # "Crit" -> DMG/Rate; excludes "Intro" which only precedes "Skill").
    prefix_next: dict[str, dict[str, list[str]]] = defaultdict(lambda: defaultdict(list))
    for ek, cnt in en_cap_prose.items():
        if cnt < min_cooccur or " " not in ek:
            continue
        words = ek.split()
        for w in range(1, min(3, len(words))):
            if words[w - 1] in _SPAN_CONNECTORS:
                continue
            pref = " ".join(words[:w])
            if len(pref) >= 3 and pref not in _PRONOUN_I:
                prefix_next[pref][words[w]].append(ek)
    for pref, by_next in prefix_next.items():
        if len(by_next) < 2:
            continue
        pref_words = pref.count(" ") + 1
        existing = en_zh_samples[pref]
        families: list[list[str]] = []
        for _nw, children in sorted(
            by_next.items(), key=lambda kv: -sum(en_cap_prose[c] for c in kv[1])
        ):
            children.sort(key=lambda c: -en_cap_prose[c])
            total_c = sum(en_cap_prose[c] for c in children)
            en_cap_prose[pref] += total_c
            child_surf = en_surfaces[children[0]].most_common(1)[0][0]
            surf_matches = list(_EN_WORD_RE.finditer(child_surf))
            if len(surf_matches) >= pref_words:
                pref_surf = _strip_possessive(
                    child_surf[: surf_matches[pref_words - 1].end()]
                )
                en_surfaces[pref][pref_surf] += total_c
            fam: list[str] = []
            for c in children:
                fam.extend(en_zh_samples[c])
            families.append(fam)
        idx = 0
        while len(existing) < max_samples_per_en:
            added = False
            for fam in families:
                if idx < len(fam) and len(existing) < max_samples_per_en:
                    existing.append(fam[idx])
                    added = True
            if not added:
                break
            idx += 1
    prefix_next.clear()

    # Collect per-EN Chinese substring candidates from sampled sentences.
    # Necessary lower bound: Dice >= d implies cooccur / en_count >= d / 2.
    min_prose_obs = min(2, min_cooccur)
    en_cands: set[str] = set()
    en_to_zh_cands: dict[str, set[str]] = {}
    all_zh_cands: set[str] = set()
    for ek, cnt in en_cap_prose.items():
        if cnt < min_cooccur:
            continue
        samples = en_zh_samples[ek]
        if not samples:
            continue
        z_counts: Counter[str] = Counter()
        for zs in samples:
            for gram in _extract_cjk_ngrams(zs):
                z_counts[gram] += 1
        min_hits = max(min_cooccur, int(math.ceil(len(samples) * (min_dice * 0.5))))
        filtered = {g: c for g, c in z_counts.items() if c >= min_hits}
        if not filtered:
            continue
        cand_zs = _drop_exact_substrings(filtered)
        if cand_zs:
            en_cands.add(ek)
            en_to_zh_cands[ek] = cand_zs
            all_zh_cands.update(cand_zs)
    en_zh_samples.clear()
    if not en_cands:
        return [], 0, 0

    # Pass 2 over deduplicated segments: exact global ZH/EN counts, co-occurrences,
    # and non-sentence-start prose capitalization ratio.
    zh_index = _build_two_char_index(all_zh_cands)
    en_1word = frozenset(ek for ek in en_cands if " " not in ek)
    en_by_pair_mut: dict[tuple[str, str], list[tuple[tuple[str, ...], str]]] = defaultdict(list)
    for ek in en_cands:
        if " " in ek:
            parts = tuple(ek.split())
            en_by_pair_mut[(parts[0], parts[1])].append((parts, ek))
    en_by_pair = {k: tuple(v) for k, v in en_by_pair_mut.items()}
    en_by_pair_get = en_by_pair.get
    en_first_set = en_1word | frozenset(k[0] for k in en_by_pair)

    zh_count: Counter[str] = Counter()
    en_count: Counter[str] = Counter()
    en_prose_tot: Counter[str] = Counter()
    en_prose_cap: Counter[str] = Counter()
    pair_count: Counter[tuple[str, str]] = Counter()

    for zs, es in segments:
        hit_zh = _find_indexed_surfaces(zs, zh_index)
        for zg in hit_zh:
            zh_count[zg] += 1

        raw_toks = _EN_WORD_RE.findall(es)
        if not raw_toks:
            continue
        low_toks = [t.lower() for t in raw_toks]
        if "'" in es or "’" in es:
            low_toks = [_strip_possessive(t) for t in low_toks]
        if en_first_set.isdisjoint(low_toks):
            continue
        is_prose = _is_prose_en_segment(es, raw_toks, low_toks)
        has_mid_punct = is_prose and bool(_MID_SENT_PUNCT_RE.search(es, 0, max(len(es) - 1, 0)))
        matches: list[re.Match[str]] | None = None
        hit_en: set[str] = set()
        tlen = len(low_toks)
        for i, tok in enumerate(low_toks):
            matched: list[tuple[int, str]] | None = None
            if tok in en_1word:
                matched = [(1, tok)]
            if i + 1 < tlen:
                pair_entries = en_by_pair_get((tok, low_toks[i + 1]))
                if pair_entries is not None:
                    for parts, ek in pair_entries:
                        w = len(parts)
                        if i + w <= tlen and (w == 2 or tuple(low_toks[i : i + w]) == parts):
                            if matched is None:
                                matched = [(w, ek)]
                            else:
                                matched.append((w, ek))
            if matched is None:
                continue
            is_sent_start = i == 0
            if is_prose and i > 0 and has_mid_punct:
                if matches is None:
                    matches = list(_EN_WORD_RE.finditer(es))
                pre = es[: matches[i].start()].rstrip(_STRIP_PRE_CHARS)
                is_sent_start = (not pre) or (pre[-1] in _SENT_START_PUNCT)
            for w, cand in matched:
                hit_en.add(cand)
                if is_prose and not is_sent_start:
                    en_prose_tot[cand] += 1
                    if w == 1:
                        if raw_toks[i][0].isupper():
                            en_prose_cap[cand] += 1
                    else:
                        body = [
                            raw_toks[k]
                            for k in range(i, i + w)
                            if low_toks[k] not in _SPAN_CONNECTORS
                        ] or raw_toks[i : i + w]
                        if all(b[0].isupper() for b in body):
                            en_prose_cap[cand] += 1
        for ek in hit_en:
            en_count[ek] += 1
            if hit_zh:
                for zg in hit_zh & en_to_zh_cands[ek]:
                    pair_count[(zg, ek)] += 1

    def _en_contains(haystack: str, needle: str) -> bool:
        return f" {needle} " in f" {haystack} "

    # Filter ordinary lowercase phrases by prose capitalization ratio, then drop
    # truncated EN fragments covered >= superstring_ratio by a longer compound
    # (e.g. "Intro" inside "Intro Skill").
    active_ens = [
        ek
        for ek in en_cands
        if en_count[ek] >= min_cooccur
        and en_prose_tot[ek] >= min_prose_obs
        and (en_prose_cap[ek] / en_prose_tot[ek]) >= min_cap_ratio
    ]
    en_by_word: dict[str, list[str]] = defaultdict(list)
    for ek in active_ens:
        for w in ek.split():
            en_by_word[w].append(ek)
    kept_ens = {
        ek
        for ek in active_ens
        if not any(
            len(le) > len(ek)
            and _en_contains(le, ek)
            and en_count[le] >= en_count[ek] * superstring_ratio
            for le in en_by_word[ek.split(" ", 1)[0]]
        )
    }

    # Score valid (zh, en) pairs and select 1-to-1 by highest Dice (longest on tie).
    pairs_by_en: dict[str, list[tuple[str, int, float]]] = defaultdict(list)
    pairs_by_zh: dict[str, list[tuple[str, int, float]]] = defaultdict(list)
    n_rows = max(len(segments), 1)
    for ek in kept_ens:
        ce = en_count[ek]
        for zg in en_to_zh_cands[ek]:
            cb = pair_count.get((zg, ek), 0)
            if cb < min_cooccur:
                continue
            cz = zh_count[zg]
            dice = (2.0 * cb) / (cz + ce)
            pmi = math.log2((cb * n_rows) / (cz * ce))
            if dice < min_dice or pmi < min_pmi:
                continue
            pairs_by_en[ek].append((zg, cb, dice))
            pairs_by_zh[zg].append((ek, cb, dice))

    best_en_of_zh = {
        zg: max(items, key=lambda it: (round(it[2], 9), it[1], len(it[0])))[0]
        for zg, items in pairs_by_zh.items()
    }

    proposals_by_zh: dict[str, list[tuple[str, int, float, float]]] = defaultdict(list)
    for ek, items in pairs_by_en.items():
        candidates = []
        for zg, cb, dice in items:
            owner = best_en_of_zh.get(zg, "")
            # A shorter EN root skips ZH compounds already owned by a longer EN compound
            # (e.g. Tune skips 谐度破坏 owned by Tune Break so Tune selects 谐度).
            if len(owner) > len(ek) and _en_contains(owner, ek):
                continue
            # Drop ZH fragments covered >= superstring_ratio by a longer ZH of the same EN.
            if any(
                len(lz) > len(zg)
                and zg in lz
                and lcb >= cb * superstring_ratio
                and best_en_of_zh.get(lz) == ek
                for lz, lcb, _ld in items
            ):
                continue
            candidates.append((zg, cb, dice))
        if not candidates:
            continue
        zg, cb, dice = max(candidates, key=lambda it: (round(it[2], 9), len(it[0]), it[1], it[0]))
        pmi = math.log2((cb * n_rows) / (zh_count[zg] * en_count[ek]))
        proposals_by_zh[zg].append((ek, cb, dice, pmi))

    phrase_rows: list[dict[str, Any]] = []
    for zg, items in proposals_by_zh.items():
        ek, cb, dice, pmi = max(items, key=lambda it: (round(it[2], 9), len(it[0]), it[1], it[0]))
        surface = en_surfaces[ek].most_common(1)[0][0]
        phrase_rows.append(
            {
                "phrase_zh": zg,
                "phrase_en": surface,
                "count_zh": zh_count[zg],
                "count_en": en_count[ek],
                "count_both": cb,
                "dice": round(dice, 6),
                "pmi": round(pmi, 6),
                "source_roles": [],
            }
        )
    phrase_rows.sort(key=lambda r: (-r["count_both"], -r["dice"], r["phrase_zh"]))
    return phrase_rows, len(all_zh_cands), len(en_cands)


def mine_aligned_corpus(
    wutheringdata_root: Path,
    cards: Sequence[EntityCard],
    cv_names: Sequence[Mapping[str, str]] = (),
    *,
    min_phrase_cooccur: int = 15,
    min_phrase_dice: float = 0.35,
    min_phrase_pmi: float = 4.0,
    min_phrase_cap_ratio: float = 0.60,
    max_samples_per_en: int = 48,
) -> MiningResult:
    """Run streaming corpus mining over aligned MultiText for all 3 offline tables."""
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

    # 2. Prepare compact sense aggregator and phrase Pass 1 accumulators
    sense_buckets: dict[str, dict[tuple[str, str, str], list[Any]]] = defaultdict(dict)
    dedup_segments: list[tuple[str, str]] = []
    seen_phrase_segs: set[int] = set()
    en_cap_prose: Counter[str] = Counter()
    en_surfaces: dict[str, Counter[str]] = defaultdict(Counter)
    en_zh_samples: dict[str, list[str]] = defaultdict(list)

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

        # (b) phrases pass 1: deduplicated segments + maximal capitalized EN spans
        for zs, es in _iter_aligned_phrase_segments(zh_clean, en_clean):
            es_low = en_lower if es is en_clean else es.casefold()
            sig = _segment_signature(zs, es_low)
            if sig in seen_phrase_segs:
                continue
            seen_phrase_segs.add(sig)
            dedup_segments.append((zs, es))
            spans = _extract_maximal_cap_spans(es)
            if spans:
                seen_en: set[str] = set()
                for ek, surf in spans:
                    en_surfaces[ek][surf] += 1
                    if ek not in seen_en:
                        seen_en.add(ek)
                        en_cap_prose[ek] += 1
                        samples = en_zh_samples[ek]
                        if len(samples) < max_samples_per_en:
                            samples.append(zs)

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

    seen_phrase_segs.clear()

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

    # Finalize phrases (Pass 2 over deduplicated segments)
    phrase_rows, zh_cand_count, en_cand_count = _mine_phrases(
        dedup_segments,
        en_cap_prose,
        en_surfaces,
        en_zh_samples,
        min_cooccur=min_phrase_cooccur,
        min_dice=min_phrase_dice,
        min_pmi=min_phrase_pmi,
        min_cap_ratio=min_phrase_cap_ratio,
        max_samples_per_en=max_samples_per_en,
    )
    dedup_segments.clear()

    stats = {
        "schema_version": MINING_SCHEMA_VERSION,
        "aligned_rows": aligned_rows,
        "surface_prior_rows": len(surface_prior_rows),
        "surface_prior_non_cv_rows": len(surface_prior_rows) - len(cv_shield_rows),
        "cv_shield_rows": len(cv_shield_rows),
        "sense_rows": len(sense_rows),
        "multi_translation_surfaces": multi_translation_surfaces,
        "multi_role_surfaces": multi_role_surfaces,
        "phrase_candidates_zh": zh_cand_count,
        "phrase_candidates_en": en_cand_count,
        "phrase_candidate_pairs": len(phrase_rows),
        "phrase_rows_verified": len(phrase_rows),
    }

    return MiningResult(
        aligned_rows=aligned_rows,
        surface_prior_rows=surface_prior_rows,
        sense_rows=sense_rows,
        phrase_rows=phrase_rows,
        stats=stats,
    )
