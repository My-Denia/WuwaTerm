"""Pure domain-knowledge candidate contract and fail-closed isolation gate.

This module sits in ``PURE_MATCHING``: it has no storage or SQLite dependency
and enforces the invariant that semantic/lexical RAG knowledge candidates can
never silently turn into mandatory placeholder term locks.
"""

from __future__ import annotations

import re
import unicodedata
from collections import Counter
from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass, replace
from functools import lru_cache
from typing import Literal

from .cjk_span import (
    SINGLE_CHAR_AMBIGUOUS_MENTION,
    SINGLE_CHAR_NAME_MENTION,
    SINGLE_CHAR_ORDINARY_WORD,
    classify_single_character_mention,
    fold_hant,
    has_single_char_name_honorific,
    is_ordinary_cjk_word,
    span_inside_known_word,
)
from .knowledge_probes import iter_latin_token_spans
from .english_plural import plural_forms, surface_forms
from .normalize import LINE_BREAK_RE, SPACE_RE, has_cjk, is_cjk_character, normalize_text
from .text_spans import is_span_covered, paragraph_spans


TrustTier = Literal[
    "official_authoritative",
    "official_derived",
    "community_curated",
]
TRUST_TIERS: frozenset[str] = frozenset(
    {"official_authoritative", "official_derived", "community_curated"}
)
_TRUST_TIER_PRIORITY: dict[str, int] = {
    "official_authoritative": 0,
    "official_derived": 1,
    "community_curated": 2,
}

RetrievalChannel = Literal[
    "lexical_alias",
    "short_ngram",
    "fts5_trigram",
    "graph_neighbor",
]
RETRIEVAL_CHANNELS: frozenset[str] = frozenset(
    {"lexical_alias", "short_ngram", "fts5_trigram", "graph_neighbor"}
)

EvidenceTier = Literal[
    "exact_surface",
    "exact_alias",
    "partial_surface",
    "gloss",
    "graph_neighbor",
]
EVIDENCE_TIERS: frozenset[str] = frozenset(
    {"exact_surface", "exact_alias", "partial_surface", "gloss", "graph_neighbor"}
)

KnowledgeDecisionReason = Literal[
    "matched",
    "no_candidates",
    "below_evidence_threshold",
    "homograph_suppressed",
]

DEFAULT_MAX_CANDIDATES = 8
DEFAULT_MAX_SCALARS = 400

PARTIAL_SURFACE_MIN_CJK_CHARS = 3
PARTIAL_SURFACE_MIN_LATIN_CHARS = 4
PARTIAL_SURFACE_MIN_COVERAGE = 0.45
PARTIAL_SURFACE_MIN_COVERAGE_WITH_ANCHOR = 0.30
PARTIAL_SURFACE_LOWERCASE_SOLO_MIN_CHARS = 6

GLOSS_MIN_PROBE_COUNT = 2
GLOSS_MIN_CJK_CHARS = 6
GLOSS_MIN_LATIN_CHARS = 8
GLOSS_MAX_RAW_BM25 = -2.5

_SINGLE_LATIN_WORD_RE = re.compile(r"^[A-Za-z][A-Za-z'-]*$")
_CJK_ONLY_RE = re.compile(r"^[\u3400-\u9fff]+$")
ORDINARY_ENGLISH_OVERLAP_WORDS: frozenset[str] = frozenset(
    {
        "encore", "echo", "echoes", "tuner", "tuners", "forte",
        "intro", "outro", "liberation", "resonance", "rover", "core",
    }
)

# Everyday English words, acronyms, and tech/brand names that collide with
# single-word game entities and therefore require game domain context or a
# verified 1-hop graph anchor before admission.
#
# This list is the *curated* homograph set. It is not confined to whole-word
# matches: the same entries also authorise rejection of the bare word inside a
# longer official title (``Discord`` is one token of ``Tacet Discord``), because
# the ambiguity is a property of the English word, not of the entity it hits.
HOMOGRAPH_ENGLISH_WORDS: frozenset[str] = ORDINARY_ENGLISH_OVERLAP_WORDS | frozenset(
    {
        "adjacent", "augment", "avalanche", "bank", "beyond", "blaze", "blossom",
        "blueprint", "bravo", "cadence", "cadenza", "canyons", "carnevale",
        "celestial", "channel", "chimera", "compassion", "concentration",
        "consensus", "convergent", "conviction", "counter", "cruise", "crusade",
        "currie", "cube", "discipline", "discord", "exchange", "focus", "foyer",
        "glacier", "imagination", "luck", "mist", "montage", "order", "overture",
        "photo", "play", "presence", "remove", "resolution", "speed", "sql",
        "star", "stars", "tcp", "team", "tempest", "thunderbolt", "trace",
        "tragicomedy", "triumph", "type", "unity", "upgrade", "variation",
        "veteran", "zeal", "zoom",
    }
)

# Six core Wuthering Waves elemental attribute names stay directly admissible
# even though several appear in the general Chinese word list.
_WUWA_ELEMENT_CJK_EXEMPT: frozenset[str] = frozenset(
    {"冷凝", "导电", "气动", "衍射", "湮灭", "热熔"}
)

# Everyday 2-char Chinese words (cuisine, herbs, performance, photography)
# below jieba's frequency-24 cutoff that collide with game entities.
_ORDINARY_CJK_HOMOGRAPH_SUPPLEMENT: frozenset[str] = frozenset(
    {"咖喱", "白芷", "安可", "变焦"}
)

WUWA_GAME_TITLE_PATTERNS: tuple[str, ...] = (
    r"wuthering\s+waves",
    r"[鸣鳴]潮",
    r"\bwuwa\b",
)
_WUWA_GAME_TITLE_RE = re.compile(
    "|".join(WUWA_GAME_TITLE_PATTERNS),
    re.IGNORECASE,
)

# Compact Wuthering Waves domain markers (deliberately excluding out-of-KB
# gacha/client/cross-game system words such as 抽卡/保底/星声/体力/帧率/手柄/
# 原神/星铁/pity/banner/PS5/DLSS/UID/Waveplate/Tuner/Sealed Tube/Sonance Casket).
_WUWA_COMBAT_MARKERS = (
    "震谐", "集谐", "谐度破坏", "七丘", "梦州", "拉海洛",
    "鸣潮", "声骸", "共鸣者", "共鸣技能", "共鸣解放", "共鸣回路", "共鸣链",
    "变奏技能", "延奏技能", "今州", "瑝珑", "黎那汐塔", "逆境深塔", "黑海岸",
    "无音区", "拉古那", "乘霄山", "索拉里斯",
)
_WUWA_DOMAIN_CJK_TERMS: tuple[str, ...] = (
    *_WUWA_COMBAT_MARKERS,
    "共鸣效率", "协奏", "专武", "配队", "合轴", "声骸套", "主C", "副C",
    "深塔", "衍射", "湮灭", "热熔", "冷凝", "导电", "气动", "光噪",
    "风蚀", "残象", "音感仪", "长刃", "迅刀", "佩枪", "臂铠",
    "漂泊者", "岁主", "鸣式", "悲鸣", "声痕", "令尹", "轮切", "速切",
    "协同攻击", "伤害加深",
)
_WUWA_EXCLUSIVE_LATIN_PHRASES: tuple[str, ...] = (
    r"tune\s+(?:break|rupture|strain)",
    r"(?-i:Off-Tune)",  # lowercase off-tune is ordinary musical prose
    r"lahai-roi",
    r"resonance\s+skill",
    r"resonance\s+liberation",
    r"resonance\s+chain",
    r"echo\s+skill",
    r"tacet\s+discord",
    r"tacet\s+field",
    r"black\s+shores",
    r"wuthering\s+waves",
)
# Action-RPG combat/role phrases shared with the query path. They never
# authorize general prompt candidates on their own; they only supply local game
# framing for a gloss-grounded multi-word entity alias (self-admission only).
_GAME_COMBAT_LATIN_PHRASES: tuple[str, ...] = (
    r"energy\s+regen",
    r"sub-dps",
    r"main\s+dps",
    r"quickswap",
)
_WUWA_DOMAIN_LATIN_PHRASE_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:"
    + "|".join((*_WUWA_EXCLUSIVE_LATIN_PHRASES, *_GAME_COMBAT_LATIN_PHRASES))
    + r")(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_WUWA_DOMAIN_LATIN_UNAMBIGUOUS: frozenset[str] = frozenset(
    {
        "resonator", "resonators", "sonata", "rectifier", "rectifiers",
        "broadblade", "broadblades", "gauntlets", "havoc", "spectro", "glacio",
        "electro", "aero", "tacet", "frazzle", "wuwa", "wuthering", "solaris",
        "huanglong", "jinzhou", "rinascita", "ragunna", "septimont", "concerto", "overworld",
        "tds",
    }
)
_WUWA_DOMAIN_LATIN_CAPITALIZED_ONLY: frozenset[str] = frozenset(
    {"fusion", "resonance", "forte", "liberation"}
)
# Prompt-only Latin markers that independently establish Wuthering Waves
# context without relying on cross-game or everyday English terms (such as
# Electro, Aero, Havoc, Gauntlets, Overworld, Sonata, Concerto, Rectifier,
# Energy Regen, Sub-DPS, Main DPS, Quickswap, or capitalized generic words).
# The standalone /v1/knowledge/query path keeps the broader query sets above.
_PROMPT_WUWA_DOMAIN_LATIN_PHRASE_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:"
    + "|".join((*_WUWA_EXCLUSIVE_LATIN_PHRASES, r"solaris-3"))
    + r")(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_GAME_COMBAT_LATIN_PHRASE_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:"
    + "|".join(_GAME_COMBAT_LATIN_PHRASES)
    + r")(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_PROMPT_WUWA_DOMAIN_LATIN_MARKERS: frozenset[str] = frozenset(
    {
        "resonator", "resonators", "broadblade", "broadblades",
        "spectro", "glacio", "tacet", "wuwa",
        "huanglong", "jinzhou", "rinascita", "ragunna", "septimont",
    }
)
# Cross-game or generic Latin terms excluded from prompt-only markers also
# never authorize *other* prompt KB candidates when supplied via locks,
# references, or KB entries (their own self-admission is unchanged).
_PROMPT_NON_AUTHORIZING_LATIN_SURFACES: frozenset[str] = (
    (_WUWA_DOMAIN_LATIN_UNAMBIGUOUS - _PROMPT_WUWA_DOMAIN_LATIN_MARKERS)
    | _WUWA_DOMAIN_LATIN_CAPITALIZED_ONLY
)


@dataclass(frozen=True, slots=True)
class EntityTypePolicy:
    index_mode: Literal["full", "exact", "archive", "shield"] = "full"
    index_cjk_stem: bool = False
    blocks_stem: bool = True
    context_gate: Literal["none", "domain", "combat"] = "none"
    can_authorize_domain: bool = True
    prose_translation_eligible: bool = True
    late_supplement: bool = False
    profile_eligible: bool = True
    surface_kind: Literal["name", "phrase", "description"] = "name"
    weapon_bonus: float = 0
    resonator_bonus: float = 0
    echo_boss_bonus: float = 0
    place_bonus: float = 0
    match_weapon_subtype: bool = False
    match_sonata_pieces: bool = False
    has_element_relation: bool = False


_STANDARD = EntityTypePolicy()
_STEM = EntityTypePolicy(index_cjk_stem=True)
_RESONATOR = replace(_STEM, resonator_bonus=0.0045, has_element_relation=True)
_COMBAT = EntityTypePolicy(index_mode="exact", context_gate="combat", can_authorize_domain=False)
ENTITY_TYPE_POLICIES = {
    **dict.fromkeys((
        "element", "influence", "resonant_chain", "skill",
        "resonance_ability", "combat_skill", "lore_story", "lore_item", "outfit",
        "lore_tip", "geography", "echo", "animal", "lore_term", "lore_doc", "player_title",
    ), _STANDARD),
    **dict.fromkeys(("area", "country"), replace(_STEM, place_bonus=0.0040)),
    "monster": replace(_STEM, echo_boss_bonus=0.0045, has_element_relation=True),
    "resonator": _RESONATOR,
    "weapon": replace(_STEM, match_weapon_subtype=True),
    "weapon_passive": EntityTypePolicy(weapon_bonus=0.0025),
    "sonata_fetter": replace(_STEM, match_sonata_pieces=True),
    **dict.fromkeys(("item", "role_tag", "speaker"), EntityTypePolicy(can_authorize_domain=False)),
    "term": replace(_STEM, can_authorize_domain=False),
    "property": _COMBAT,
    "community_expression": _COMBAT,
    "exploration_tool": EntityTypePolicy(
        index_mode="exact", blocks_stem=False, context_gate="domain",
        can_authorize_domain=False, late_supplement=True,
    ),
    "mentioned_npc": EntityTypePolicy(
        index_mode="exact", blocks_stem=False, context_gate="domain", can_authorize_domain=False,
    ),
    "official_phrase": EntityTypePolicy(surface_kind="phrase", context_gate="domain", can_authorize_domain=False),
    "echo_skill": EntityTypePolicy(surface_kind="description", echo_boss_bonus=0.0035, prose_translation_eligible=False),
    "cv": EntityTypePolicy(index_mode="shield", prose_translation_eligible=False, can_authorize_domain=False),
    "combat_actor": replace(
        _RESONATOR, prose_translation_eligible=False, profile_eligible=False, can_authorize_domain=False,
    ),
    "plot_quest": EntityTypePolicy(index_mode="archive", prose_translation_eligible=False),
}


def entity_policy(entity_type: str, trust_tier: str = "") -> EntityTypePolicy:
    # Preserve the v6 on-disk and public query category for non-playable labels.
    if entity_type == "resonator" and trust_tier == "official_derived":
        return ENTITY_TYPE_POLICIES["combat_actor"]
    # Readers and callers can supply custom categories. Production builds check registration.
    return ENTITY_TYPE_POLICIES.get(entity_type, _STANDARD)


_WEAPON_SUBTYPE_TOKEN_MAP: dict[str, str] = {
    "长刃": "broadblade",
    "broadblade": "broadblade",
    "broadblades": "broadblade",
    "迅刀": "sword",
    "sword": "sword",
    "swords": "sword",
    "佩枪": "pistols",
    "pistol": "pistols",
    "pistols": "pistols",
    "臂铠": "gauntlets",
    "拳套": "gauntlets",
    "gauntlet": "gauntlets",
    "gauntlets": "gauntlets",
    "音感仪": "rectifier",
    "法器": "rectifier",
    "rectifier": "rectifier",
    "rectifiers": "rectifier",
}
_WEAPON_SUBTYPE_CUE_RE = re.compile(
    r"长刃|迅刀|佩枪|臂铠|拳套|音感仪|法器|"
    r"(?<![A-Za-z0-9])(?:broadblades?|swords?|pistols?|gauntlets?|rectifiers?)(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_WEAPON_ID_PREFIX_TO_SUBTYPE: dict[str, str] = {
    "2101": "broadblade",
    "2102": "sword",
    "2103": "pistols",
    "2104": "gauntlets",
    "2105": "rectifier",
}


def extract_weapon_subtype_cues(text: str) -> frozenset[str]:
    """Scan ``text`` in a single O(L) pass for the five Wuthering Waves weapon subtypes."""
    if not text:
        return frozenset()
    found: set[str] = set()
    for match in _WEAPON_SUBTYPE_CUE_RE.finditer(text):
        subtype = _WEAPON_SUBTYPE_TOKEN_MAP.get(match.group(0).casefold())
        if subtype is not None:
            found.add(subtype)
            if len(found) == 5:
                break
    return frozenset(found)


def infer_weapon_subtype(entity_id: str, zh: str = "", en: str = "") -> str | None:
    """Infer canonical weapon subtype from ``weapon:210X...`` ID prefix or surface text."""
    if entity_id.startswith("weapon:"):
        prefix = entity_id[7:11]
        if prefix in _WEAPON_ID_PREFIX_TO_SUBTYPE:
            return _WEAPON_ID_PREFIX_TO_SUBTYPE[prefix]
    if zh or en:
        matched = extract_weapon_subtype_cues(f"{zh} {en}")
        if len(matched) == 1:
            return next(iter(matched))
    return None


# Out-of-KB system/currency terms that may exist in terms.db locks/references
# but should not count as in-KB game lore context for admitting unrelated hits.
_OUT_OF_KB_SYSTEM_SURFACES: frozenset[str] = frozenset(
    {
        "astrite", "astrites", "convene", "waveplate", "waveplates",
        "crystal solvent", "sealed tube", "sealed tubes", "tuner", "tuners",
        "sonance casket", "sonance caskets", "union level", "data bank",
        "星声", "唤取", "结晶波片", "密音筒", "调谐器", "声匣", "联觉等级",
        "数据坞", "先约电台",
    }
)


@dataclass(frozen=True)
class DomainKnowledgeCandidate:
    """Immutable soft-context candidate from the companion knowledge base.

    ``lock_eligible`` is typed and runtime-enforced as ``False`` so downstream
    translation planning can only consume these candidates as soft reference
    context, never as mandatory term placeholder locks.
    """

    entity_id: str
    source_surface: str
    zh: str
    en: str
    entity_type: str
    trust_tier: TrustTier
    retrieval_channel: RetrievalChannel
    score: float
    context_gloss: str = ""
    lock_eligible: Literal[False] = False
    matched_source_spans: tuple[tuple[int, int], ...] = ()
    evidence_tier: EvidenceTier = "exact_surface"
    raw_bm25: float | None = None
    surface_coverage: float = 1.0
    matched_char_len: int = 0
    matched_probe_count: int = 0
    graph_anchor_count: int = 0
    requires_domain_context: bool = False

    @property
    def policy(self) -> EntityTypePolicy:
        return entity_policy(self.entity_type, self.trust_tier)

    def __post_init__(self) -> None:
        if self.lock_eligible is not False:
            raise ValueError("DomainKnowledgeCandidate.lock_eligible must always be False")
        if not self.entity_id or not self.source_surface:
            raise ValueError("entity_id and source_surface must be non-empty")
        for field_name, value, allowed in (
            ("trust_tier", self.trust_tier, TRUST_TIERS),
            ("retrieval_channel", self.retrieval_channel, RETRIEVAL_CHANNELS),
            ("evidence_tier", self.evidence_tier, EVIDENCE_TIERS),
        ):
            if value not in allowed:
                raise ValueError(f"unsupported {field_name}: {value!r}")
        if not 0.0 <= float(self.surface_coverage) <= 1.0:
            raise ValueError(f"surface_coverage must be in [0.0, 1.0]: {self.surface_coverage!r}")
        for field_name, count in (
            ("matched_char_len", self.matched_char_len),
            ("matched_probe_count", self.matched_probe_count),
            ("graph_anchor_count", self.graph_anchor_count),
        ):
            if count < 0:
                raise ValueError(f"{field_name} must be non-negative: {count!r}")
        for start, end in self.matched_source_spans:
            if start < 0 or end <= start:
                raise ValueError(f"invalid matched_source_span: {(start, end)!r}")


@dataclass(frozen=True)
class StructuredEntityFact:
    """One bounded, read-only KB v6 hint tied to one entity in the request.

    ``hint`` is already projected into the request's target language by
    ``knowledge_runtime``. ``anchored`` marks a fact for an entity the
    request already names through a lock or dictionary reference: it renders as
    background only, never as a second ``source=target`` line. The structure is deliberately independent of
    ``DomainKnowledgeCandidate`` so the candidate field contract stays fixed.
    """

    entity_id: str
    surface: str
    hint: str
    zh: str = ""
    en: str = ""
    entity_type: str = "term"
    field_role: str = "other"
    anchored: bool = False
    render_kind: Literal["entity_hint", "standalone_fact"] = "entity_hint"
    subject_offsets: tuple[int, ...] = ()

    def __post_init__(self) -> None:
        if not self.entity_id or not self.surface or not self.hint:
            raise ValueError("entity_id, surface and hint must be non-empty")


@dataclass(frozen=True)
class KnowledgeAdmissionResult:
    """Outcome of the unified cross-query knowledge admission & abstention gate."""

    candidates: tuple[DomainKnowledgeCandidate, ...] = ()
    abstained: bool = True
    decision_reason: KnowledgeDecisionReason = "no_candidates"


def is_single_cjk_char(surface: str) -> bool:
    """Return True when ``surface`` is exactly one CJK unified ideograph."""
    return len(surface) == 1 and is_cjk_character(surface)


def is_single_latin_word(surface: str) -> bool:
    """Return True when ``surface`` is a single ASCII/Latin word token."""
    return bool(_SINGLE_LATIN_WORD_RE.fullmatch(surface.strip()))


def is_lowercase_english_for_capitalized_official(
    surface: str, official_en: str
) -> bool:
    """True when ``surface`` is all-lowercase English while ``official_en`` has uppercase."""
    stripped = surface.strip()
    if not stripped or not official_en or has_cjk(stripped):
        return False
    return (
        any(ch.isalpha() for ch in stripped)
        and stripped == stripped.lower()
        and any(ch.isupper() for ch in official_en)
    )


def _strip_leading_article(name: str) -> str:
    folded = name.casefold()
    return folded[4:] if folded.startswith("the ") else folded


def is_fragment_alias_candidate(candidate: DomainKnowledgeCandidate) -> bool:
    """True when an auto-derived alias candidate's surface is a strict fragment of its full official name."""
    if candidate.policy.surface_kind != "name":
        return False
    if candidate.trust_tier == "community_curated":
        return False
    if candidate.evidence_tier != "exact_alias" or is_canonical_official_surface(candidate):
        return False
    surface = candidate.source_surface.strip()
    if not surface:
        return False
    if has_cjk(surface):
        surf_norm = normalize_text(surface)
        zh_norm = normalize_text(candidate.zh)
        return bool(surf_norm and zh_norm and surf_norm != zh_norm and surf_norm in zh_norm)
    norm_surface = " ".join(unicodedata.normalize("NFKC", surface).split())
    norm_en = " ".join(unicodedata.normalize("NFKC", candidate.en).split())
    if not norm_surface or not norm_en:
        return False
    if _strip_leading_article(norm_surface) == _strip_leading_article(norm_en):
        return False
    return (
        re.search(
            rf"(?<![A-Za-z0-9]){re.escape(norm_surface)}(?![A-Za-z0-9])",
            norm_en,
            re.IGNORECASE,
        )
        is not None
    )


def _candidate_spans_lowercase_for_capitalized_official(
    text: str,
    candidate: DomainKnowledgeCandidate,
    spans: Collection[tuple[int, int]],
) -> bool:
    """True when every uncovered source span of an entity soft candidate is lowercase English
    while the official English name contains an uppercase letter."""
    if candidate.policy.surface_kind == "phrase" or not candidate.en:
        return False
    if not any(ch.isupper() for ch in candidate.en):
        return False
    return _spans_are_all_lowercase_latin(text, spans)


def is_rejected_lowercase_single_latin_candidate(
    text: str,
    candidate: DomainKnowledgeCandidate,
    *,
    uncovered_spans: Collection[tuple[int, int]] = (),
    index: NormalizedTextIndex | None = None,
    occupied: list[tuple[int, int]] | None = None,
) -> bool:
    """Reject single-word Latin candidates matched only as ordinary lowercase words.

    Prevents everyday lowercase English words (e.g. ``encore``, ``echo``,
    ``tuner``, or any lowercase word whose official game name is capitalized)
    from leaking into soft RAG retrieval or prompt rendering, while allowing
    capitalized proper-noun uses (e.g. ``Encore``, ``Glacio``) and multi-word
    phrases.
    """
    surf = candidate.source_surface.strip()
    if not is_single_latin_word(surf):
        # A Chinese surface or a multi-word alias, even for an entity whose
        # English name happens to be one word.
        return False
    en = candidate.en.strip()

    surf_cf = surf.casefold()
    en_cf = en.casefold()
    is_overlap_word = (
        surf_cf in ORDINARY_ENGLISH_OVERLAP_WORDS
        or en_cf in ORDINARY_ENGLISH_OVERLAP_WORDS
    )
    canonical_has_upper = any(ch.isupper() for ch in surf) or any(
        ch.isupper() for ch in en
    )
    if not (is_overlap_word or canonical_has_upper):
        return False

    if uncovered_spans:
        check_spans = list(uncovered_spans)
    else:
        norm_idx = build_normalized_index(text) if index is None else index
        occ_list = [] if occupied is None else occupied
        check_spans = [
            span
            for span in find_normalized_spans(norm_idx, surf)
            if not is_span_covered(span, occ_list)
        ]

    # Require at least one uncovered matched span (or uncovered direct surface
    # match when gloss-only) to carry an uppercase letter.
    return not any(
        any(ch.isupper() for ch in text[start:end]) for start, end in check_spans
    )


@dataclass(frozen=True)
class NormalizedTextIndex:
    """Normalized text aligned back to original ``(start, end)`` spans."""

    norm_text: str
    orig_spans: tuple[tuple[int, int], ...]


_LATIN_WORD_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9'_-]*")
_CJK_RUN_RE = re.compile(r"[\u3400-\u9fff]+")


@lru_cache(maxsize=8192)
def _normalized_cluster(cluster: str) -> str:
    return SPACE_RE.sub("", unicodedata.normalize("NFKC", cluster).casefold())


def build_normalized_index(text: str) -> NormalizedTextIndex:
    """Normalize ``text`` by combining-character clusters using NFKC + casefold.

    Grouping base characters with trailing combining marks ensures NFD inputs
    (e.g. ``Cafe\\u0301 Forge``) produce the same normalized string and span
    mapping as NFC inputs (``Café Forge``).
    """
    norm_chars: list[str] = []
    orig_spans: list[tuple[int, int]] = []
    idx = 0
    length = len(text)
    while idx < length:
        end = idx + 1
        while end < length and unicodedata.combining(text[end]) != 0:
            end += 1
        for norm_ch in _normalized_cluster(text[idx:end]):
            norm_chars.append(norm_ch)
            orig_spans.append((idx, end))
        idx = end
    return NormalizedTextIndex(
        norm_text="".join(norm_chars),
        orig_spans=tuple(orig_spans),
    )


def find_normalized_spans(
    index: NormalizedTextIndex, needle: str
) -> tuple[tuple[int, int], ...]:
    """Return all original ``(start, end)`` spans in ``index`` matching ``needle``."""
    norm_needle = normalize_text(needle)
    if not norm_needle or not index.norm_text:
        return ()
    spans: list[tuple[int, int]] = []
    start = 0
    needle_len = len(norm_needle)
    while True:
        pos = index.norm_text.find(norm_needle, start)
        if pos < 0:
            break
        orig_start = index.orig_spans[pos][0]
        orig_end = index.orig_spans[pos + needle_len - 1][1]
        spans.append((orig_start, orig_end))
        start = pos + 1
    return tuple(spans)


def _occupied_spans(
    text: str, index: NormalizedTextIndex, surfaces: Collection[str]
) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    for surface in surfaces:
        spans.extend(find_normalized_spans(index, surface))
    if len(spans) <= 1:
        return spans
    spans.sort()
    merged: list[tuple[int, int]] = [spans[0]]
    for start, end in spans[1:]:
        prev_start, prev_end = merged[-1]
        if start <= prev_end or not normalize_text(text[prev_end:start]):
            merged[-1] = (prev_start, max(prev_end, end))
        else:
            merged.append((start, end))
    return merged


def _is_entire_index_covered(
    index: NormalizedTextIndex, occupied: list[tuple[int, int]]
) -> bool:
    if not index.orig_spans or not occupied:
        return False
    return all(is_span_covered(span, occupied) for span in index.orig_spans)


def _candidate_partial_match_spans(
    index: NormalizedTextIndex,
    candidate: DomainKnowledgeCandidate,
) -> list[tuple[int, int]]:
    """Return spans in ``index`` where substrings/tokens of ``candidate`` hit.

    Fallback used when ``candidate.matched_source_spans`` was not populated by
    a retriever and the candidate's full ``source_surface`` is longer than the
    matched fragment in ``text``.
    """
    spans: list[tuple[int, int]] = []
    seen_needles: set[str] = set()
    fields = (candidate.source_surface, candidate.zh, candidate.en)

    if index.norm_text:
        for field in fields:
            field_norm = normalize_text(field)
            if field_norm and index.norm_text in field_norm:
                spans.append((index.orig_spans[0][0], index.orig_spans[-1][1]))
                break

    for field in fields:
        for token in _LATIN_WORD_RE.findall(field):
            tok_norm = normalize_text(token)
            if len(tok_norm) >= 2 and tok_norm not in seen_needles:
                seen_needles.add(tok_norm)
                spans.extend(find_normalized_spans(index, token))
        for run in _CJK_RUN_RE.findall(field):
            if len(run) >= 3:
                for pos in range(0, len(run) - 2):
                    tri = run[pos : pos + 3]
                    if tri not in seen_needles:
                        seen_needles.add(tri)
                        spans.extend(find_normalized_spans(index, tri))
            elif len(run) == 2 and run not in seen_needles:
                seen_needles.add(run)
                spans.extend(find_normalized_spans(index, run))
    return spans


def _has_uncovered_non_ordinary_single_cjk(
    text: str,
    index: NormalizedTextIndex,
    char: str,
    occupied: list[tuple[int, int]],
) -> bool:
    occurrences = find_normalized_spans(index, char)
    for start, end in occurrences:
        if is_span_covered((start, end), occupied):
            continue
        if (
            end - start == 1
            and classify_single_character_mention(text, start, end)
            != SINGLE_CHAR_ORDINARY_WORD
        ):
            return True
    return False


def _has_uncovered_name_mention_single_cjk(
    text: str,
    index: NormalizedTextIndex,
    char: str,
    occupied: list[tuple[int, int]],
    spans: Collection[tuple[int, int]] = (),
) -> bool:
    check_spans = (
        list(spans)
        if spans
        else [
            span
            for span in find_normalized_spans(index, char)
            if not is_span_covered(span, occupied)
        ]
    )
    for start, end in check_spans:
        if end - start != 1 or text[start:end] != char:
            continue
        mention_kind = classify_single_character_mention(text, start, end)
        if mention_kind == SINGLE_CHAR_NAME_MENTION or (
            mention_kind == SINGLE_CHAR_AMBIGUOUS_MENTION
            and has_single_char_name_honorific(text, end)
        ):
            return True
    return False


def is_homograph_risk_surface(surface: str) -> bool:
    """Return True when ``surface`` is an everyday homograph requiring domain context.

    Covers:
    - Single-character CJK surfaces (e.g. ``椿``, ``心``, ``角``).
    - 2-character or 3-character ordinary CJK words listed in ``cjk_words.txt``
      (excluding the 6 Wuthering Waves elemental attribute names) plus a small
      curated everyday supplement (``咖喱``, ``白芷``, ``安可``, ``变焦``).
    - Single-word English homographs / tech brand acronyms (``Discord``,
      ``Thunderbolt``, ``Zoom``, ``SQL``, ``TCP``, ``Overture``, ``Variation``,
      ``Encore``, ``Echo``, ``Foyer``, ``Bank``, ``Mist``, ``Speed``,
      ``Glacier``, ``Star``, etc.).
    """
    stripped = surface.strip()
    if not stripped:
        return False
    if is_single_cjk_char(stripped):
        return True
    if _CJK_ONLY_RE.fullmatch(stripped) and 2 <= len(stripped) <= 3:
        folded = fold_hant(stripped)
        forms = (stripped,) if folded == stripped else (stripped, folded)
        if any(form in _WUWA_ELEMENT_CJK_EXEMPT for form in forms):
            return False
        return any(
            is_ordinary_cjk_word(form) or form in _ORDINARY_CJK_HOMOGRAPH_SUPPLEMENT
            for form in forms
        )
    if is_single_latin_word(stripped):
        return stripped.casefold() in HOMOGRAPH_ENGLISH_WORDS
    return False


def _is_everyday_latin_fragment(fragment: str) -> bool:
    """Return True when ``fragment`` is a single Latin word on the homograph list.

    A multi-word fragment (``Tacet Discord``) is not itself an everyday word,
    but the English noun a query contains (``Discord``) is. Callers check the
    matched *text* with this helper so an ordinary word smuggled in as one token
    of an official title is judged on the word, not on the title.
    """
    stripped = fragment.strip()
    return is_single_latin_word(stripped) and stripped.casefold() in HOMOGRAPH_ENGLISH_WORDS


def _has_everyday_latin_token(text: str) -> bool:
    """Return True when ``text`` contains a whole everyday English word.

    Complements :func:`_is_everyday_latin_fragment`, which judges the text a
    candidate matched. This one judges the query as a whole, so a tier whose
    evidence is shared prose can tell "the user typed an everyday word that is
    also a KB surface" apart from "the user described something in neutral
    words".
    """
    for match in _LATIN_WORD_RE.finditer(text):
        if _is_everyday_latin_fragment(match.group(0).strip("'")):
            return True
    return False


def _is_domain_supporting_official_surface(surface: str) -> bool:
    stripped = surface.strip()
    if not stripped:
        return False
    if is_homograph_risk_surface(stripped):
        return False
    if stripped.casefold() in _OUT_OF_KB_SYSTEM_SURFACES:
        return False
    if is_single_latin_word(stripped) and stripped.islower():
        return False
    return True


def is_prompt_authorizing_surface(surface: str) -> bool:
    """Whether an official surface may authorize other prompt KB candidates.

    Shared across locks, confirmed references, and KB pairs so cross-game or
    generic Latin terms excluded from prompt markers cannot authorize another
    context-dependent candidate while keeping their own self-admission.
    """
    return (
        _is_domain_supporting_official_surface(surface)
        and surface.strip().casefold() not in _PROMPT_NON_AUTHORIZING_LATIN_SURFACES
    )


def is_shared_combat_phrase(surface: str) -> bool:
    """Generic action-RPG phrases cannot identify a particular game."""
    return _GAME_COMBAT_LATIN_PHRASE_RE.fullmatch(surface.strip()) is not None


def has_wuwa_domain_marker(
    text: str, *, prompt_only: bool = False, combat_only: bool = False
) -> bool:
    if not text:
        return False
    markers = _WUWA_COMBAT_MARKERS if combat_only else _WUWA_DOMAIN_CJK_TERMS
    if any(marker in text for marker in markers):
        return True
    if not text.isascii():
        folded_text = fold_hant(text)
        if folded_text != text and any(marker in folded_text for marker in markers):
            return True
    phrase_re = (
        _PROMPT_WUWA_DOMAIN_LATIN_PHRASE_RE
        if prompt_only
        else _WUWA_DOMAIN_LATIN_PHRASE_RE
    )
    if phrase_re.search(text) is not None:
        return True
    latin_markers = (
        _PROMPT_WUWA_DOMAIN_LATIN_MARKERS
        if prompt_only
        else _WUWA_DOMAIN_LATIN_UNAMBIGUOUS
    )
    for match in _LATIN_WORD_RE.finditer(text):
        token = match.group(0).strip("'")
        if not token:
            continue
        tok_cf = token.casefold()
        if tok_cf in latin_markers:
            return True
        if (
            not prompt_only
            and tok_cf in _WUWA_DOMAIN_LATIN_CAPITALIZED_ONLY
            and any(ch.isupper() for ch in token)
        ):
            return True
    return False


def has_combat_context(
    text: str,
    candidates: Sequence[DomainKnowledgeCandidate],
    known_surfaces: Collection[str],
) -> bool:
    """Generic combat vocabulary and build shorthand cannot vouch for each other."""
    if has_wuwa_domain_marker(text, prompt_only=True, combat_only=True):
        return True
    return any(
        surface in text and is_prompt_authorizing_surface(surface)
        for surface in known_surfaces
    ) or any(
        c.entity_type == "resonator" and _can_authorize_prompt_context(c)
        and not is_rejected_lowercase_single_latin_candidate(
            text, c, uncovered_spans=c.matched_source_spans
        )
        for c in candidates
    )


def has_query_domain_context(
    text: str,
    candidates: Iterable[DomainKnowledgeCandidate] = (),
    *,
    locked_surfaces: Collection[str] = (),
    reference_surfaces: Collection[str] = (),
) -> bool:
    """Return True when the query carries explicit Wuthering Waves domain context.

    Domain context is established by any of:
    1. A compact Wuthering Waves domain marker in ``text`` (excluding out-of-KB
       gacha/client/cross-game system words).
    2. A non-homograph exact official entity/alias hit among ``candidates``.
    3. A non-homograph, non-out-of-KB official term in ``locked_surfaces`` or
       ``reference_surfaces``.
    """
    if has_wuwa_domain_marker(text):
        return True
    for surface in (*locked_surfaces, *reference_surfaces):
        if _is_domain_supporting_official_surface(surface):
            return True
    for cand in candidates:
        if cand.evidence_tier not in ("exact_surface", "exact_alias"):
            continue
        # A candidate that itself needs domain context never supplies it: for
        # existing types this is the same field-or-homograph check as before,
        # and exploration-tool generic surfaces join it through the predicate.
        if candidate_needs_domain_context(cand):
            continue
        if is_rejected_lowercase_single_latin_candidate(
            text, cand, uncovered_spans=cand.matched_source_spans
        ):
            continue
        return True
    return False


def _mask_paragraph_spans(
    text: str,
    paragraph: tuple[int, int],
    spans: Sequence[tuple[int, int]],
) -> str:
    """Return one paragraph slice with ``spans`` blanked in place."""
    start, end = paragraph
    masked = list(text[start:end])
    for span_start, span_end in spans:
        lo = max(span_start, start) - start
        hi = min(span_end, end) - start
        if lo < hi:
            masked[lo:hi] = [" "] * (hi - lo)
    return "".join(masked)


def _covered_by_longer_span(
    span: tuple[int, int], covers: Sequence[tuple[int, int]]
) -> bool:
    start, end = span
    width = end - start
    return any(
        cover_start <= start and end <= cover_end and (cover_end - cover_start) > width
        for cover_start, cover_end in covers
    )


_TERM_WORD_RE = re.compile(r"[A-Za-z]+(?:['’][A-Za-z]+)*")


def _all_content_words_capitalized(phrase: str) -> bool:
    """Return True when ``phrase`` has content words and every one is capitalized."""
    words = _TERM_WORD_RE.findall(phrase)
    saw_content = False
    for word in words:
        if word.casefold() in _PARTIAL_MISMATCH_STOPWORDS:
            continue
        saw_content = True
        if not word[0].isupper():
            return False
    return saw_content


def _is_term_styled_compound_official_phrase(
    text: str,
    candidate: DomainKnowledgeCandidate,
    ungrounded_spans: Sequence[tuple[int, int]],
) -> bool:
    """True when a non-homograph compound official phrase is written as a term.

    English source: every non-function word in each occurrence lacking local
    paragraph evidence must be capitalized (``Tune Concord``, ``Off-Tune``;
    not lowercase prose like ``new solar``).
    Chinese source: every non-function word in the phrase table's official
    English rendering must be capitalized (so mixed-case ordinary phrases
    like ``certain Resonators`` never relax across paragraphs).
    """
    if candidate.policy.surface_kind != "phrase":
        return False
    surface = candidate.source_surface.strip()
    if not surface or is_homograph_risk_surface(surface):
        return False
    if is_single_latin_word(surface) and "-" not in surface:
        return False
    if has_cjk(surface):
        return _all_content_words_capitalized(candidate.en)
    if not ungrounded_spans:
        return False
    return all(
        _all_content_words_capitalized(text[start:end])
        for start, end in ungrounded_spans
    )


def _prompt_candidate_has_domain_context(
    text: str,
    candidate: DomainKnowledgeCandidate,
    *,
    evidence: PromptEvidence,
    names_game: bool,
    confirmed_cover_spans: list[tuple[int, int]],
    known_evidence_spans: Sequence[tuple[int, int]],
    reliable_evidence: Sequence[tuple[str, str, tuple[tuple[int, int], ...]]],
) -> bool:
    """Verify independent domain evidence at every real candidate position.

    Every boundary-valid occurrence not covered by a confirmed locked/reference
    span or an admitted longer canonical official candidate must sit in a
    paragraph with a prompt-only curated domain marker, a confirmed strong
    reference, another context-free canonical official candidate pair, or
    two independent high-confidence English compound titles.
    Unconfirmed or uncertain scoped references from the global collision set
    never mask positions here. If any valid occurrence lacks local evidence,
    the whole global candidate line is dropped rather than partially applied
    to one paragraph, except that term-styled non-homograph compound
    ``official_phrase`` candidates may relax across paragraphs when the segment
    explicitly names the game (``WUWA_GAME_TITLE_PATTERNS``). The candidate's
    own surface is blanked before marker scanning. A lone title cannot
    establish context. ``marked_paragraphs`` and ``names_game`` say
    what the unblanked text holds, so text without a marker is scanned once
    for all candidates.
    """
    own_norm = normalize_text(candidate.source_surface)
    paragraphs = evidence.paragraphs
    marked_paragraphs = evidence.marked
    forms = surface_forms(candidate.source_surface, candidate.entity_type)
    # A plural first mention must not hide singular occurrences from locality or masking.
    if (
        candidate.entity_type == "official_phrase"
        and candidate.en not in forms
        and not has_cjk(candidate.source_surface)
    ):
        forms += surface_forms(candidate.en, candidate.entity_type)
    full_spans = evidence.spans(forms)
    reliable_spans = [
        span
        for _entity_id, _other_norm, spans in reliable_evidence
        for span in spans
    ]
    valid_spans = tuple(
        span
        for span in full_spans
        if not is_span_covered(span, confirmed_cover_spans)
        and not _covered_by_longer_span(span, reliable_spans)
    )
    if not valid_spans:
        return False
    spans_by_paragraph: dict[int, list[tuple[int, int]]] = {}
    for span in valid_spans:
        span_start, span_end = span
        for index, (paragraph_start, paragraph_end) in enumerate(paragraphs):
            if paragraph_start < span_end and span_start < paragraph_end:
                spans_by_paragraph.setdefault(index, []).append(span)
    if not spans_by_paragraph:
        return False
    allow_gloss_grounded = _is_gloss_grounded_alias(candidate)
    ungrounded_spans: list[tuple[int, int]] = []
    for index in sorted(spans_by_paragraph):
        if index in evidence.corroborated:
            continue
        paragraph = paragraphs[index]
        paragraph_start, paragraph_end = paragraph
        if any(
            paragraph_start <= span_start and span_end <= paragraph_end
            for span_start, span_end in known_evidence_spans
        ) or any(
            entity_id != candidate.entity_id
            and other_norm != own_norm
            and any(
                paragraph_start <= span_start and span_end <= paragraph_end
                for span_start, span_end in other_spans
            )
            for entity_id, other_norm, other_spans in reliable_evidence
        ):
            continue
        marked = marked_paragraphs[index]
        if marked or allow_gloss_grounded:
            masked = _mask_paragraph_spans(text, paragraph, valid_spans)
            if (
                marked
                and (
                    has_wuwa_domain_marker(
                        masked, prompt_only=True, combat_only=candidate.policy.context_gate == "combat"
                    )
                    or (
                        candidate.policy.context_gate != "combat"
                        and is_canonical_official_surface(candidate)
                        and has_wuwa_domain_marker(
                            candidate.source_surface, prompt_only=True
                        )
                    )
                )
            ) or (
                allow_gloss_grounded
                and _GAME_COMBAT_LATIN_PHRASE_RE.search(masked) is not None
            ):
                continue
        if not names_game:
            return False
        ungrounded_spans.extend(spans_by_paragraph[index])
    if not ungrounded_spans:
        return True
    if not _is_term_styled_compound_official_phrase(text, candidate, ungrounded_spans):
        return False
    masked_segment = _mask_paragraph_spans(text, (0, len(text)), valid_spans)
    return _WUWA_GAME_TITLE_RE.search(masked_segment) is not None


def _spans_are_all_lowercase_latin(
    text: str, spans: Collection[tuple[int, int]]
) -> bool:
    saw_alpha = False
    for start, end in spans:
        if not (0 <= start < end <= len(text)):
            continue
        piece = text[start:end]
        if has_cjk(piece):
            return False
        for ch in piece:
            if ch.isalpha():
                saw_alpha = True
                if ch != ch.lower():
                    return False
    return saw_alpha


# English function words that may bridge two capitalized words of one proper
# noun phrase (``Simulacrum of the Heart``). ``_PARTIAL_MISMATCH_STOPWORDS`` is
# the wider set used to decide what counts as a content word of a surface.
_PARTIAL_MISMATCH_STOPWORDS: frozenset[str] = frozenset(
    {
        "a", "an", "and", "as", "at", "by", "for", "from",
        "in", "into", "of", "on", "or", "the", "to", "with",
    }
)
_PARTIAL_MISMATCH_BRIDGE_WORDS: frozenset[str] = frozenset(
    {"of", "the", "in", "to", "for", "and", "on", "at"}
)
# A short, unpunctuated query reads as player shorthand typed by hand
# (``Rejuv``, ``Ancient Blade boost now``), not announcement prose or dialogue.
SHORT_TYPED_QUERY_MAX_CHARS = 40
_SENTENCE_END_PUNCTUATION: frozenset[str] = frozenset({".", ";", "。", "；"})
_BARE_SHORT_QUERY_MAX_CHARS = 32
_BARE_SHORT_QUERY_RE = re.compile(
    r"^(?:[A-Za-z]+(?:\s+[A-Za-z]+)?|[\u3400-\u9fff]{1,6})$"
)


def is_short_typed_query(text: str) -> bool:
    """Return True when ``text`` is a short typed query rather than prose."""
    stripped = (text or "").strip()
    if not stripped or len(stripped) > SHORT_TYPED_QUERY_MAX_CHARS:
        return False
    return not any(ch in _SENTENCE_END_PUNCTUATION for ch in stripped)


def _is_bare_short_query(text: str) -> bool:
    """Return True only for bare 1-2 word queries, never prose or titled headings."""
    stripped = (text or "").strip()
    if not stripped or len(stripped) > _BARE_SHORT_QUERY_MAX_CHARS:
        return False
    return _BARE_SHORT_QUERY_RE.fullmatch(stripped) is not None


def _distinct_capitalized_content_words(
    text: str, spans: Collection[tuple[int, int]]
) -> set[str]:
    """Return casefolded distinct capitalized content words within ``spans``."""
    text_len = len(text)
    in_bounds = sorted(
        (start, end) for start, end in spans if 0 <= start < end <= text_len
    )
    if not in_bounds:
        return set()
    merged: list[tuple[int, int]] = [in_bounds[0]]
    for start, end in in_bounds[1:]:
        prev_start, prev_end = merged[-1]
        if start < prev_end:
            merged[-1] = (prev_start, max(prev_end, end))
        else:
            merged.append((start, end))
    words: set[str] = set()
    for start, end in merged:
        for match in _LATIN_WORD_RE.finditer(text[start:end]):
            token = match.group(0)
            if _is_capitalized_content_word(token):
                words.add(token.strip("'").casefold())
    return words


def latin_content_words(value: str) -> list[str]:
    """Return the casefolded non-stopword Latin words of ``value``, in order."""
    words: list[str] = []
    for match in _LATIN_WORD_RE.finditer(value):
        token = match.group(0).strip("'")
        folded = token.casefold()
        if len(folded) < 2 or folded in _PARTIAL_MISMATCH_STOPWORDS:
            continue
        words.append(folded)
    return words


def _is_capitalized_latin_word(token: str) -> bool:
    cleaned = token.strip("'")
    return bool(cleaned) and cleaned[0].isupper()


def _is_capitalized_content_word(token: str) -> bool:
    cleaned = token.strip("'")
    return (
        bool(cleaned)
        and cleaned[0].isupper()
        and cleaned.casefold() not in _PARTIAL_MISMATCH_STOPWORDS
    )


def _capitalized_phrase_tokens(
    text: str, spans: Collection[tuple[int, int]]
) -> tuple[tuple[str, int, int], ...] | None:
    """Return the capitalized Latin proper-noun phrase each span sits inside.

    A phrase is a run of capitalized Latin words bridged by at most 2 English
    function words (``Simulacrum of the Heart``). Returns ``None`` when any span
    is not embedded in a longer such phrase, i.e. the match stands alone in the
    sentence or is only flanked by ordinary lowercase words.
    """
    tokens = [
        (match.group(0), match.start(), match.end())
        for match in _LATIN_WORD_RE.finditer(text)
    ]
    if not tokens:
        return None

    def gap_is_phrase_internal(left_end: int, right_start: int) -> bool:
        # Only a plain space keeps two Latin words inside one name. Any other
        # separator (CJK text, quotes, brackets, punctuation) ends the phrase,
        # so mixed-script prose cannot glue unrelated words into one name.
        gap = text[left_end:right_start]
        return bool(gap) and gap.strip(" ") == ""

    phrase_tokens: list[tuple[str, int, int]] = []
    for start, end in spans:
        index: int | None = None
        for pos, (token, token_start, token_end) in enumerate(tokens):
            if token_start <= start and end <= token_end:
                index = pos
                break
        if index is None:
            return None
        token_text = tokens[index][0]
        if not _is_capitalized_latin_word(token_text):
            return None
        token_folded = token_text.strip("'").casefold()

        def extend(step: int) -> int:
            edge = index
            bridged = 0
            limit = 0 if step < 0 else len(tokens) - 1
            while edge != limit and bridged <= 2:
                adj_text, adj_start, adj_end = tokens[edge + step]
                gap_ok = (
                    gap_is_phrase_internal(adj_end, tokens[edge][1])
                    if step < 0
                    else gap_is_phrase_internal(tokens[edge][2], adj_start)
                )
                if not gap_ok:
                    break
                if _is_capitalized_content_word(adj_text):
                    edge += step
                    bridged = 0
                elif adj_text.strip("'").casefold() in _PARTIAL_MISMATCH_BRIDGE_WORDS:
                    edge += step
                    bridged += 1
                else:
                    break
            while edge != index and not _is_capitalized_content_word(tokens[edge][0]):
                edge -= step
            return edge

        phrase_start = extend(-1)
        phrase_end = extend(1)

        run = tokens[phrase_start : phrase_end + 1]
        if len(run) <= 1 or not any(
            _is_capitalized_content_word(tok)
            and tok.strip("'").casefold() != token_folded
            for tok, _s, _e in run
        ):
            return None
        phrase_tokens.extend(run)
    return tuple(phrase_tokens)


def _embedded_wordform_gate_scope(candidate: DomainKnowledgeCandidate) -> bool:
    surface = candidate.source_surface.strip()
    return (
        candidate.entity_type == "term"
        and candidate.graph_anchor_count == 0
        and _LATIN_WORD_RE.fullmatch(surface) is not None
        and is_homograph_risk_surface(surface)
    )


def _capitalized_wordform_index(
    text: str, occupied: list[tuple[int, int]]
) -> dict[str, tuple[bool, bool]]:
    """Capitalized wordform evidence by form: ``(has_embedded, has_independent)``.

    One tokenization of ``text``, after an equal-length normalization
    local to this index: curly apostrophes become straight ones in a
    copy, so ``Order's`` and ``Order\u2019s`` tokenize identically.
    Offsets are unchanged by the one-for-one replacement, and the
    caller's text (hence model input) is untouched. The shared tokenizer
    trims outer single quotes from token spans, so those quotes stay in
    the surrounding gaps and block adjacency there; only word-internal
    apostrophes remain in tokens. An occurrence is embedded only when the
    immediately neighbouring token is a capitalized content word across a
    gap of spaces/tabs alone. Occurrences covered by locked/reference
    surfaces are skipped.
    """
    normalized = text.replace("\u2019", "'")
    tokens = iter_latin_token_spans(normalized)
    index: dict[str, tuple[bool, bool]] = {}
    for pos, (token, start, end) in enumerate(tokens):
        if not token[0].isupper() or is_span_covered((start, end), occupied):
            continue
        embedded = False
        if pos > 0:
            prev = tokens[pos - 1]
            gap = normalized[prev[2] : start]
            embedded = (
                bool(gap)
                and all(ch in " \t" for ch in gap)
                and _is_capitalized_content_word(prev[0])
            )
        if not embedded and pos + 1 < len(tokens):
            nxt = tokens[pos + 1]
            gap = normalized[end : nxt[1]]
            embedded = (
                bool(gap)
                and all(ch in " \t" for ch in gap)
                and _is_capitalized_content_word(nxt[0])
            )
        key = token.casefold()
        was_embedded, was_independent = index.get(key, (False, False))
        index[key] = (was_embedded or embedded, was_independent or not embedded)
    return index


def _embedded_only_wordform_evidence(
    candidate: DomainKnowledgeCandidate,
    index: dict[str, tuple[bool, bool]],
) -> bool:
    """True when every capitalized occurrence of the surface's wordforms is embedded."""
    folded = candidate.source_surface.strip().replace("\u2019", "'").casefold()
    embedded = independent = False
    for form in (folded, f"{folded}'s", f"{folded}s"):
        has_embedded, has_independent = index.get(form, (False, False))
        embedded |= has_embedded
        independent |= has_independent
    return embedded and not independent


def _is_isolated_single_token_partial_mismatch(
    text: str,
    candidate: DomainKnowledgeCandidate,
    uncovered_spans: Collection[tuple[int, int]],
) -> bool:
    """Return True when a partial hit is one ordinary word borrowed from a name.

    A single matched word can borrow a whole multi-word official title's
    coverage (``Heart`` against ``Qin Heart`` / ``Heart Realm`` / ``Heartpour``)
    while the title's own distinguishing word never appears. Requiring all of
    the following keeps that shape out without touching genuinely partial
    recall:

    1. The candidate is a Latin-only surface with no 1-hop graph anchor.
    2. Exactly one probe matched, and every matched fragment is a single word.
    3. The surface carries at least 2 content words, so an unmatched
       distinguishing word exists (``qin``, ``realm``, ``heartpour``).
    4. Every matched word sits inside a longer adjacent capitalized phrase
       (``Simulacrum of the Heart``), and none of that phrase's other
       capitalized words is the unmatched content word of the candidate.

    A short, unpunctuated query is exempt, because that is a player typing
    words rather than prose: :func:`is_short_typed_query`, the same shape the
    ``{surface zh en}`` prefix rule uses. Announcement text and dialogue lines
    carry a sentence terminator or run longer than 40 characters, so the rule
    still applies everywhere the borrowed-coverage shape actually occurs.

    A surface whose own distinguishing word appears in the surrounding phrase
    (``Order of the Deep`` -> ``Order of the Deep Acolyte``) keeps its recall,
    as does a short typed abbreviation (``Rejuv``) and any multi-probe match.
    """
    if is_short_typed_query(text):
        return False
    surface = candidate.source_surface.strip()
    if not surface or has_cjk(surface):
        return False
    if candidate.graph_anchor_count != 0:
        return False
    if candidate.matched_probe_count != 1:
        return False
    spans = [
        (start, end)
        for start, end in uncovered_spans
        if 0 <= start < end <= len(text)
    ]
    if not spans:
        return False
    fragments: list[str] = []
    for start, end in spans:
        piece = text[start:end].strip()
        if not _SINGLE_LATIN_WORD_RE.fullmatch(piece):
            return False
        fragments.append(piece.casefold())
    surface_content = latin_content_words(surface)
    if len(surface_content) < 2:
        return False
    matched_words = set(fragments)
    unmatched_content = {word for word in surface_content if word not in matched_words}
    if not unmatched_content:
        return False
    phrase_tokens = _capitalized_phrase_tokens(text, spans)
    if phrase_tokens is None:
        return False
    phrase_words = {
        token.strip("'").casefold()
        for token, _start, _end in phrase_tokens
        if _is_capitalized_content_word(token)
    } - matched_words
    return not (phrase_words & unmatched_content)


def candidate_needs_domain_context(candidate: DomainKnowledgeCandidate) -> bool:
    # Exploration-tool evidence is a late, soft supplement: in either language
    # it needs independent game evidence (a domain marker, a locked/reference
    # surface, or a non-tool exact hit) and never supplies that evidence for
    # itself or for other candidates.
    return (
        candidate.requires_domain_context
        or candidate.policy.context_gate != "none"
        or is_homograph_risk_surface(candidate.source_surface)
    )


def is_reliable_complete_official_candidate(
    candidate: DomainKnowledgeCandidate,
) -> bool:
    """True for a reliable official exact surface that needs no context."""
    return (
        candidate.evidence_tier == "exact_surface"
        and not candidate_needs_domain_context(candidate)
        and _TRUST_TIER_PRIORITY[candidate.trust_tier]
        <= _TRUST_TIER_PRIORITY["official_derived"]
    )


def is_canonical_official_surface(candidate: DomainKnowledgeCandidate) -> bool:
    """True when the candidate's surface is its own official pair side."""
    if _TRUST_TIER_PRIORITY[candidate.trust_tier] > _TRUST_TIER_PRIORITY["official_derived"]:
        return False
    surface_norm = normalize_text(candidate.source_surface)
    if not surface_norm:
        return False
    if surface_norm in {normalize_text(candidate.zh), normalize_text(candidate.en)}:
        return True
    return (
        not candidate.source_surface.isascii()
        and not candidate.zh.isascii()
        and normalize_text(fold_hant(candidate.source_surface))
        == normalize_text(fold_hant(candidate.zh))
    )


def _latin_whole_words(value: str) -> frozenset[str]:
    """Return casefolded whole ASCII/Latin tokens (splitting on hyphens/punctuation)."""
    return frozenset(
        token.casefold()
        for token in re.findall(r"[A-Za-z0-9]+", value)
        if len(token) >= 2
    )


def _is_gloss_grounded_alias(candidate: DomainKnowledgeCandidate) -> bool:
    """Whether a multi-word alias is independently grounded in name and gloss.

    Permits self-admission (never authorizing other candidates) alongside
    same-paragraph game context when a multi-word entity alias carries at least
    two distinct Latin content words that are all supported as whole words by
    the entity's official ``context_gloss``, with at least one word grounded in
    the official ``en`` name and at least one independent descriptive word from
    ``context_gloss`` outside ``en``. Truncated titles (e.g. ``Last Dance``
    for ``The Last Dance``) and single-word aliases never qualify.
    """
    if candidate.evidence_tier != "exact_alias":
        return False
    if not candidate.policy.can_authorize_domain:
        return False
    if not candidate.en.strip() or not candidate.context_gloss.strip():
        return False
    content_words = tuple(
        dict.fromkeys(latin_content_words(candidate.source_surface))
    )
    if len(content_words) < 2:
        return False
    en_words = _latin_whole_words(candidate.en)
    gloss_words = _latin_whole_words(candidate.context_gloss)
    return (
        any(word in en_words for word in content_words)
        and all(word in gloss_words for word in content_words)
        and any(
            word in gloss_words and word not in en_words
            for word in content_words
        )
    )


def _can_authorize_prompt_context(
    candidate: DomainKnowledgeCandidate,
) -> bool:
    """Whether a validated KB candidate may authorize other prompt items.

    Distinct from self-admission: a context-free cross-game or generic entity
    (such as ``Electro`` or ``Overclocking``) keeps its own admission, while
    only canonical official non-generic pairs passing the unified
    prompt-authorizing surface check may vouch for another context-dependent
    candidate.
    """
    return (
        candidate.evidence_tier in ("exact_surface", "exact_alias")
        and candidate.policy.can_authorize_domain
        and not candidate_needs_domain_context(candidate)
        and is_canonical_official_surface(candidate)
        and is_prompt_authorizing_surface(candidate.source_surface)
    )


def archive_anchor_surfaces(
    candidates: Sequence[DomainKnowledgeCandidate],
) -> tuple[str, ...]:
    """Only independently authorizing official entities can anchor a dossier."""
    return tuple(
        c.source_surface for c in candidates
        if _can_authorize_prompt_context(c)
    )


def _is_vetted_single_cjk_resonator(
    text: str,
    candidate: DomainKnowledgeCandidate,
    *,
    norm_index: NormalizedTextIndex,
    occupied: list[tuple[int, int]],
    spans: Collection[tuple[int, int]],
) -> bool:
    """Single-character CJK resonator vetted by strict name-grammar context."""
    return (
        is_single_cjk_char(candidate.source_surface)
        and candidate.entity_type == "resonator"
        and _has_uncovered_name_mention_single_cjk(
            text,
            norm_index,
            candidate.source_surface,
            occupied,
            spans=spans,
        )
    )


def _candidate_sort_key(
    item: DomainKnowledgeCandidate,
) -> tuple[float, int, str, str]:
    return (
        -float(item.score),
        _TRUST_TIER_PRIORITY[item.trust_tier],
        item.entity_id,
        item.source_surface,
    )


def _independent_name_span(
    text: str, span: tuple[int, int], covers: Sequence[tuple[int, int]]
) -> bool:
    """Use the same visible boundaries as full names, including in CJK prose."""
    if not _span_has_full_boundaries(text, span) or _covered_by_longer_span(span, covers):
        return False
    start, end = span
    name = text[start:end]
    if has_cjk(name):
        return len(name) >= 3
    first = _LATIN_WORD_RE.match(text, start, end)
    if not first or len(latin_content_words(name)) < 2:
        return False
    # An unknown longer English title can combine several retrieved names.
    # A single sentence-initial capital (e.g. an imperative) is inconclusive.
    phrase = _capitalized_phrase_tokens(text, (first.span(),))
    if not phrase:
        return True
    if phrase[-1][1] >= end:
        return False
    if phrase[0][1] == start:
        return True
    prefix = text[:phrase[0][1]].rstrip(" \t")
    return phrase[1][1] == start and (not prefix or prefix[-1] in ".!?\n")


def _fit_candidate_to_budget(
    candidate: DomainKnowledgeCandidate, remaining: int
) -> tuple[DomainKnowledgeCandidate, int] | None:
    # Prompts no longer render the gloss but still charge it: uncharged, the
    # space went to lower-ranked entries, almost all of them everyday words.
    base_cost = len(candidate.source_surface) + len(candidate.zh) + len(candidate.en)
    if base_cost > remaining:
        return None
    full_cost = base_cost + len(candidate.context_gloss)
    if full_cost > remaining:
        allowed_gloss = remaining - base_cost
        trimmed = (
            candidate.context_gloss[:allowed_gloss].rstrip()
            if allowed_gloss > 0
            else ""
        )
        candidate = replace(candidate, context_gloss=trimmed)
        full_cost = base_cost + len(candidate.context_gloss)
    return candidate, full_cost


def is_weak_prose_latin_partial(
    text: str, candidate: DomainKnowledgeCandidate
) -> bool:
    """Return True when a Latin ``partial_surface`` hit lacks 2 capitalized content words in prose."""
    if candidate.evidence_tier != "partial_surface":
        return False
    surf = candidate.source_surface.strip()
    if has_cjk(surf):
        return False
    text_len = len(text)
    if any(
        has_cjk(text[s:e])
        for s, e in candidate.matched_source_spans
        if 0 <= s < e <= text_len
    ):
        return False
    if _is_bare_short_query(text):
        return False
    return (
        len(_distinct_capitalized_content_words(text, candidate.matched_source_spans))
        < 2
    )


def _evaluate_tier_admission(
    text: str,
    candidate: DomainKnowledgeCandidate,
    *,
    has_domain_context: bool,
    uncovered_spans: list[tuple[int, int]],
    norm_index: NormalizedTextIndex,
    occupied: list[tuple[int, int]],
    prose_translation: bool = False,
    prompt_injection: bool = False,
    embedded_only_wordform_evidence: bool = False,
    lowercase_for_capitalized_official: bool = False,
) -> Literal["admit", "homograph", "evidence"]:
    """Evaluate per-tier cross-query admission thresholds for one candidate.

    ``prompt_injection`` is the translation-prompt path only: there a soft
    candidate must be an exact surface or alias hit, because partial-surface
    fragments and 1-hop graph neighbours are noise the model cannot use. The
    ``/v1/knowledge/query`` retrieval path keeps every tier.
    """
    tier: EvidenceTier = candidate.evidence_tier
    has_anchor = candidate.graph_anchor_count >= 1
    in_bounds_fragments = [
        text[s:e] for s, e in uncovered_spans if 0 <= s < e <= len(text)
    ]

    if prompt_injection and (
        tier not in ("exact_surface", "exact_alias")
        or is_fragment_alias_candidate(candidate)
    ):
        return "evidence"

    if tier in ("exact_surface", "exact_alias"):
        if not candidate_needs_domain_context(candidate) and not (
            prompt_injection and lowercase_for_capitalized_official
        ):
            return "admit"
        # Prompt-only locality gate, ordinary ``term`` senses only: a lone
        # homograph whose every capitalized wordform occurrence is glued to
        # a longer capitalized phrase (``Team Level``) has no evidence for
        # its own sense here. The caller computes the flag from the shared
        # wordform index; other entity types and the query path keep
        # existing admission.
        if prompt_injection and embedded_only_wordform_evidence:
            return "homograph"
        # Single-character resonator names already vetted by cjk_span's strict
        # name-grammar classifier (e.g. 欢迎椿来到, 心大人) remain admissible.
        if (
            has_domain_context
            or (has_anchor and not prompt_injection)
            or _is_vetted_single_cjk_resonator(
                text,
                candidate,
                norm_index=norm_index,
                occupied=occupied,
                spans=uncovered_spans,
            )
        ):
            return "admit"
        return "homograph"

    if tier == "partial_surface":
        surf = candidate.source_surface.strip()
        is_cjk_match = has_cjk(surf) or any(has_cjk(frag) for frag in in_bounds_fragments)
        min_chars = (
            PARTIAL_SURFACE_MIN_CJK_CHARS if is_cjk_match else PARTIAL_SURFACE_MIN_LATIN_CHARS
        )
        min_cov = (
            PARTIAL_SURFACE_MIN_COVERAGE_WITH_ANCHOR
            if has_anchor
            else PARTIAL_SURFACE_MIN_COVERAGE
        )
        if (
            candidate.matched_char_len < min_chars
            or float(candidate.surface_coverage) < min_cov
            or candidate.matched_probe_count <= 0
            or _is_isolated_single_token_partial_mismatch(text, candidate, uncovered_spans)
        ):
            return "evidence"
        # In the prose translation path, Latin partial_surface hits require at least
        # two distinct capitalized content words on candidate.matched_source_spans
        # (not uncovered_spans, so locked head words like "Phantom" still count).
        # Bare 1-2 word short queries keep single-word partial recall intact.
        if prose_translation and is_weak_prose_latin_partial(text, candidate):
            return "evidence"
        # Everyday word matched only as a token of a multi-word title requires
        # domain context or a 1-hop anchor, just like whole-word homographs.
        if (
            not has_domain_context
            and not has_anchor
            and in_bounds_fragments
            and all(_is_everyday_latin_fragment(frag) for frag in in_bounds_fragments)
        ):
            return "homograph"
        # Lowercase Latin partial hits against a capitalized official title
        # require a 1-hop anchor or domain context plus lexical specificity.
        if (
            not is_cjk_match
            and not has_anchor
            and any(ch.isupper() for ch in surf)
            and uncovered_spans
            and _spans_are_all_lowercase_latin(text, uncovered_spans)
            and (
                not has_domain_context
                or (
                    candidate.matched_probe_count <= 1
                    and candidate.matched_char_len
                    < PARTIAL_SURFACE_LOWERCASE_SOLO_MIN_CHARS
                )
            )
        ):
            return "evidence"
        return "admit"

    if tier == "gloss":
        if prose_translation:
            return "evidence"
        is_cjk_gloss = any(has_cjk(frag) for frag in in_bounds_fragments) or (
            not uncovered_spans and has_cjk(text)
        )
        min_chars = GLOSS_MIN_CJK_CHARS if is_cjk_gloss else GLOSS_MIN_LATIN_CHARS
        bm25_ok = candidate.raw_bm25 is None or float(candidate.raw_bm25) <= GLOSS_MAX_RAW_BM25
        if (
            candidate.matched_probe_count < GLOSS_MIN_PROBE_COUNT
            or candidate.matched_char_len < min_chars
            or not (bm25_ok or has_anchor)
        ):
            return "evidence"
        # Judge matched spans (falling back to whole text only when no span
        # survived) so an everyday homograph word in gloss-hit prose requires
        # domain context or a 1-hop anchor.
        if not has_domain_context and not has_anchor:
            ambiguous = (
                any(_has_everyday_latin_token(frag) for frag in in_bounds_fragments)
                if in_bounds_fragments
                else _has_everyday_latin_token(text)
            )
            if ambiguous:
                return "homograph"
        return "admit"

    # Tier D ("graph_neighbor") passes directly after upstream lock/single-char/lowercase checks.
    return "admit"


def _resolve_candidate_uncovered_spans(
    text: str,
    candidate: DomainKnowledgeCandidate,
    *,
    norm_index: NormalizedTextIndex,
    occupied: list[tuple[int, int]],
    surface_norm: str,
) -> tuple[Literal["ok", "skip", "covered_exact", "homograph"], list[tuple[int, int]]]:
    """Resolve uncovered spans and single-char/lowercase-Latin pre-checks."""
    if candidate.matched_source_spans:
        text_len = len(text)
        valid_spans = [
            (start, end)
            for start, end in candidate.matched_source_spans
            if 0 <= start < end <= text_len
        ]
        if not valid_spans:
            return "skip", []
        uncovered = [s for s in valid_spans if not is_span_covered(s, occupied)]
        if not uncovered:
            return "covered_exact", []
        if is_single_cjk_char(candidate.source_surface):
            if not any(
                end - start == 1
                and text[start:end] == candidate.source_surface
                and classify_single_character_mention(text, start, end)
                != SINGLE_CHAR_ORDINARY_WORD
                for start, end in uncovered
            ):
                return "homograph", []
        elif is_single_cjk_char(candidate.zh):
            matched_in_spans = bool(surface_norm) and any(
                (span_norm := normalize_text(text[start:end]))
                and (span_norm in surface_norm or surface_norm in span_norm)
                for start, end in uncovered
            )
            if not matched_in_spans and not _has_uncovered_non_ordinary_single_cjk(
                text, norm_index, candidate.zh, occupied
            ):
                return "homograph", []
    else:
        surface_occs = find_normalized_spans(norm_index, candidate.source_surface)
        uncovered = [s for s in surface_occs if not is_span_covered(s, occupied)]
        if surface_occs and not uncovered:
            return "covered_exact", []
        if not surface_occs and occupied:
            if _is_entire_index_covered(norm_index, occupied):
                return "covered_exact", []
            partial_spans = _candidate_partial_match_spans(norm_index, candidate)
            if partial_spans and all(is_span_covered(s, occupied) for s in partial_spans):
                return "skip", []
        if is_single_cjk_char(candidate.source_surface):
            if not _has_uncovered_non_ordinary_single_cjk(
                text, norm_index, candidate.source_surface, occupied
            ):
                return "homograph", []
        elif is_single_cjk_char(candidate.zh):
            directly_matched = bool(uncovered) or (
                len(norm_index.norm_text) >= 3
                and bool(surface_norm)
                and norm_index.norm_text in surface_norm
            )
            if not directly_matched and not _has_uncovered_non_ordinary_single_cjk(
                text, norm_index, candidate.zh, occupied
            ):
                return "homograph", []

    if is_rejected_lowercase_single_latin_candidate(
        text, candidate, uncovered_spans=uncovered, index=norm_index, occupied=occupied
    ):
        return "homograph", []
    return "ok", uncovered


def evaluate_knowledge_admission(
    text: str,
    candidates: Iterable[DomainKnowledgeCandidate],
    *,
    locked_surfaces: Collection[str] = (),
    reference_surfaces: Collection[str] = (),
    confirmed_reference_spans: Collection[tuple[int, int]] | None = None,
    phrase_reference_spans: Collection[tuple[int, int]] = (),
    single_newline_paragraphs: bool = False,
    evidence: PromptEvidence | None = None,
    categories: Collection[str] | None = None,
    max_candidates: int = DEFAULT_MAX_CANDIDATES,
    max_scalars: int = DEFAULT_MAX_SCALARS,
    prose_translation: bool = False,
    prompt_injection: bool = False,
) -> KnowledgeAdmissionResult:
    """Unified cross-query evidence admission, homograph suppression, and abstention gate.

    Shared by both standalone ``/v1/knowledge/query`` retrieval and translation
    prompt preparation so both paths make identical admission decisions.
    ``prompt_injection`` narrows the translation-prompt path to exact tiers and
    applies one post-validation local gate after the original alias trimming;
    the query endpoint never sets it.
    """
    allowed_categories = frozenset(categories) if categories is not None else None
    raw_candidates = (
        # PhantomSkill has no name pair. Its two display fields are clipped
        # descriptions for lookup, never bilingual names for translation.
        [c for c in candidates if not prose_translation or c.policy.prose_translation_eligible]
        if text
        and max_candidates > 0
        and max_scalars > 0
        and (allowed_categories is None or bool(allowed_categories))
        else []
    )
    category_candidates = [
        item
        for item in raw_candidates
        if allowed_categories is None or item.entity_type in allowed_categories
    ]
    if not category_candidates:
        return KnowledgeAdmissionResult()

    if prompt_injection and evidence is None:
        evidence = PromptEvidence(text, single_newline_paragraphs, category_candidates)
    norm_index = evidence.index if evidence else build_normalized_index(text)
    blocked_surfaces = tuple(s for s in (*locked_surfaces, *reference_surfaces) if s)
    blocked_norm = {
        norm for surface in blocked_surfaces if (norm := normalize_text(surface))
    }
    occupied = _occupied_spans(text, norm_index, blocked_surfaces)
    domain_context = bool(evidence and evidence.corroborated) or has_query_domain_context(
        text,
        raw_candidates,
        locked_surfaces=locked_surfaces,
        reference_surfaces=reference_surfaces,
    )

    def full_surface_spans(
        candidate: DomainKnowledgeCandidate,
        resolved_spans: tuple[tuple[int, int], ...],
    ) -> tuple[tuple[int, int], ...]:
        surface_norm = normalize_text(candidate.source_surface)
        full = tuple(
            (start, end)
            for start, end in resolved_spans
            if 0 <= start < end <= len(text)
            and normalize_text(text[start:end]) == surface_norm
        )
        if full:
            return full
        # Retrieval can carry a shorter FTS probe span for an exact surface;
        # never let that fragment stand in for the full official occurrence.
        return tuple(
            span
            for span in find_normalized_spans(norm_index, candidate.source_surface)
            if not is_span_covered(span, occupied)
        )

    selected: list[DomainKnowledgeCandidate] = []
    seen_entities: set[str] = set()
    seen_pairs: set[tuple[str, str]] = set()
    dominated_exact_spans: list[tuple[int, int]] = []
    used_scalars = 0
    rejected_homograph = False
    rejected_non_homograph_exact = False
    wordform_index: dict[str, tuple[bool, bool]] | None = None

    # Existing score order within each group; exploration tools always
    # evaluate after established evidence so they only spend leftover
    # budget and can never displace or re-order original candidates.
    ordered_candidates = sorted(
        category_candidates,
        key=lambda item: (item.policy.late_supplement, _candidate_sort_key(item)),
    )
    # Resolve lock/conflict-filtered uncovered spans and evidence admission
    # once per candidate; aliases may only be trimmed by complete surfaces
    # that survive this same validation.
    validated: list[
        tuple[DomainKnowledgeCandidate, bool, tuple[tuple[int, int], ...], tuple[str, str]]
    ] = []
    for candidate in ordered_candidates:
        is_exact_tier = candidate.evidence_tier in ("exact_surface", "exact_alias")
        is_plain_exact = is_exact_tier and not candidate_needs_domain_context(candidate)
        surface_norm = normalize_text(candidate.source_surface)
        zh_norm = normalize_text(candidate.zh)
        en_norm = normalize_text(candidate.en)
        if any(n and n in blocked_norm for n in (surface_norm, zh_norm, en_norm)):
            rejected_non_homograph_exact = rejected_non_homograph_exact or is_plain_exact
            continue

        span_status, uncovered_spans = _resolve_candidate_uncovered_spans(
            text,
            candidate,
            norm_index=norm_index,
            occupied=occupied,
            surface_norm=surface_norm,
        )
        if span_status != "ok":
            if span_status == "covered_exact" and is_plain_exact:
                rejected_non_homograph_exact = True
            elif span_status == "homograph":
                rejected_homograph = True
            continue

        embedded_only = False
        if (
            prompt_injection
            and is_exact_tier
            and _embedded_wordform_gate_scope(candidate)
        ):
            if wordform_index is None:
                wordform_index = _capitalized_wordform_index(text, occupied)
            embedded_only = _embedded_only_wordform_evidence(candidate, wordform_index)
        lowercase_official = (
            prompt_injection
            and is_exact_tier
            and _candidate_spans_lowercase_for_capitalized_official(
                text, candidate, uncovered_spans
            )
        )
        tier_verdict = _evaluate_tier_admission(
            text,
            candidate,
            has_domain_context=domain_context,
            uncovered_spans=uncovered_spans,
            norm_index=norm_index,
            occupied=occupied,
            prose_translation=prose_translation,
            prompt_injection=prompt_injection,
            embedded_only_wordform_evidence=embedded_only,
            lowercase_for_capitalized_official=lowercase_official,
        )
        if tier_verdict != "admit":
            if tier_verdict == "homograph":
                rejected_homograph = True
            continue
        validated.append(
            (candidate, is_exact_tier, tuple(uncovered_spans), (zh_norm, en_norm))
        )

    if prompt_injection:
        reliable_complete: list[
            tuple[DomainKnowledgeCandidate, tuple[tuple[int, int], ...]]
        ] = []
        for complete, _exact, spans, _pair in validated:
            if is_reliable_complete_official_candidate(complete):
                full_spans = full_surface_spans(complete, spans)
                if full_spans:
                    reliable_complete.append((complete, full_spans))
        if reliable_complete:
            filtered: list[
                tuple[
                    DomainKnowledgeCandidate,
                    bool,
                    tuple[tuple[int, int], ...],
                    tuple[str, str],
                ]
            ] = []
            for candidate, is_exact_tier, spans, pair_key in validated:
                if candidate.evidence_tier == "exact_alias" and spans:
                    alias_spans = full_surface_spans(candidate, spans)
                    covering = [
                        complete_spans
                        for complete, complete_spans in reliable_complete
                        if _TRUST_TIER_PRIORITY[candidate.trust_tier]
                        >= _TRUST_TIER_PRIORITY[complete.trust_tier]
                    ]
                    if alias_spans and covering:
                        remaining = tuple(
                            (start, end)
                            for start, end in alias_spans
                            if not any(
                                complete_start <= start
                                and end <= complete_end
                                and (complete_end - complete_start)
                                > (end - start)
                                for complete_spans in covering
                                for complete_start, complete_end in complete_spans
                            )
                        )
                        if not remaining:
                            continue
                        if remaining != spans:
                            narrowed = replace(
                                candidate, matched_source_spans=remaining
                            )
                            revalidation_occupied = [
                                *occupied,
                                *(
                                    span
                                    for complete_spans in covering
                                    for span in complete_spans
                                ),
                            ]
                            span_status, uncovered_spans = (
                                _resolve_candidate_uncovered_spans(
                                    text,
                                    narrowed,
                                    norm_index=norm_index,
                                    occupied=revalidation_occupied,
                                    surface_norm=normalize_text(
                                        candidate.source_surface
                                    ),
                                )
                            )
                            if span_status != "ok":
                                if span_status == "homograph":
                                    rejected_homograph = True
                                continue
                            embedded_only = False
                            if (
                                prompt_injection
                                and is_exact_tier
                                and _embedded_wordform_gate_scope(narrowed)
                            ):
                                embedded_only = _embedded_only_wordform_evidence(
                                    narrowed,
                                    _capitalized_wordform_index(
                                        text, revalidation_occupied
                                    ),
                                )
                            tier_verdict = _evaluate_tier_admission(
                                text,
                                narrowed,
                                has_domain_context=domain_context,
                                uncovered_spans=uncovered_spans,
                                norm_index=norm_index,
                                occupied=revalidation_occupied,
                                prose_translation=prose_translation,
                                prompt_injection=prompt_injection,
                                embedded_only_wordform_evidence=embedded_only,
                                lowercase_for_capitalized_official=(
                                    _candidate_spans_lowercase_for_capitalized_official(
                                        text, narrowed, uncovered_spans
                                    )
                                ),
                            )
                            if tier_verdict != "admit":
                                if tier_verdict == "homograph":
                                    rejected_homograph = True
                                continue
                            candidate = replace(
                                narrowed,
                                matched_source_spans=tuple(uncovered_spans),
                            )
                            spans = tuple(uncovered_spans)
                        elif remaining != candidate.matched_source_spans:
                            candidate = replace(
                                candidate, matched_source_spans=remaining
                            )
                filtered.append(
                    (candidate, is_exact_tier, spans, pair_key)
                )
            validated = filtered

    if prompt_injection and validated:
        assert evidence is not None
        locked_cover_parts: list[tuple[int, int]] = []
        known_span_parts: list[tuple[int, int]] = []
        for surface in locked_surfaces:
            spans_for_surface = evidence.spans((surface, *plural_forms(surface)))
            locked_cover_parts.extend(spans_for_surface)
            if is_prompt_authorizing_surface(surface):
                known_span_parts.extend(spans_for_surface)
        if confirmed_reference_spans:
            for span in confirmed_reference_spans:
                start, end = span
                if not _span_has_full_boundaries(text, (start, end)):
                    continue
                if not is_prompt_authorizing_surface(text[start:end]):
                    continue
                known_span_parts.append((start, end))
        known_evidence_spans = tuple(dict.fromkeys(known_span_parts))
        # Distinctive core mechanics support mined phrases only. Keep their
        # spans out of the general context and coverage for other KB hits.
        phrase_evidence = known_evidence_spans + tuple(
            (start, end) for start, end in phrase_reference_spans
            if _span_has_full_boundaries(text, (start, end))
            and is_prompt_authorizing_surface(text[start:end])
        )
        confirmed_cover_spans = list(
            dict.fromkeys((*locked_cover_parts, *known_evidence_spans))
        )
        reliable_evidence: list[
            tuple[str, str, tuple[tuple[int, int], ...]]
        ] = []
        for reliable, _exact, reliable_spans, _pair in validated:
            if not _can_authorize_prompt_context(reliable):
                continue
            if _candidate_spans_lowercase_for_capitalized_official(
                text, reliable, reliable_spans
            ):
                continue
            boundary_spans = tuple(
                span
                for span in evidence.spans(surface_forms(reliable.source_surface, reliable.entity_type))
                if any(
                    span[0] < end and start < span[1]
                    for start, end in reliable_spans
                )
            )
            if boundary_spans:
                reliable_evidence.append(
                    (
                        reliable.entity_id,
                        normalize_text(reliable.source_surface),
                        boundary_spans,
                    )
                )
        locally_validated: list[
            tuple[
                DomainKnowledgeCandidate,
                bool,
                tuple[tuple[int, int], ...],
                tuple[str, str],
            ]
        ] = []
        segment_has_prompt_context = bool(
            known_evidence_spans
            or reliable_evidence
            or has_wuwa_domain_marker(text, prompt_only=True)
        )
        names_game = _WUWA_GAME_TITLE_RE.search(text) is not None
        for candidate, is_exact_tier, candidate_spans, pair_key in validated:
            is_lowercase_official = (
                _candidate_spans_lowercase_for_capitalized_official(
                    text, candidate, candidate_spans
                )
            )
            if (
                (
                    not candidate_needs_domain_context(candidate)
                    and (not is_lowercase_official or segment_has_prompt_context)
                )
                or _is_vetted_single_cjk_resonator(
                    text,
                    candidate,
                    norm_index=norm_index,
                    occupied=occupied,
                    spans=candidate_spans,
                )
                or _prompt_candidate_has_domain_context(
                    text,
                    candidate,
                    evidence=evidence,
                    names_game=names_game,
                    confirmed_cover_spans=confirmed_cover_spans,
                    known_evidence_spans=(
                        phrase_evidence if candidate.policy.surface_kind == "phrase"
                        else known_evidence_spans
                    ),
                    reliable_evidence=reliable_evidence,
                )
            ):
                locally_validated.append(
                    (candidate, is_exact_tier, candidate_spans, pair_key)
                )
            else:
                rejected_homograph = True
        validated = locally_validated

    # Resolve competing phrases only after local validation. Prefer longer
    # names, breaking ties in score order, without reordering the budget queue.
    phrase_indices = [
        i for i, (c, _, spans, _) in enumerate(validated)
        if c.policy.surface_kind == "phrase" and spans
    ]
    claimed: list[tuple[int, int]] = []
    suppressed: set[int] = set()
    for i in sorted(phrase_indices, key=lambda i: -len(validated[i][0].source_surface)):
        phrase, exact, spans, pair = validated[i]
        kept = tuple(
            (start, end) for start, end in spans
            if not any(start < b and a < end for a, b in claimed)
        )
        if not kept:
            suppressed.add(i)
            continue
        if kept != spans:
            validated[i] = (replace(phrase, matched_source_spans=kept), exact, kept, pair)
        claimed.extend(kept)
    if suppressed:
        validated = [row for i, row in enumerate(validated) if i not in suppressed]

    for candidate, is_exact_tier, candidate_spans, pair_key in validated:
        if len(selected) >= max_candidates or used_scalars >= max_scalars:
            break
        if candidate.entity_id in seen_entities:
            continue
        if (
            candidate.evidence_tier == "partial_surface"
            and candidate.graph_anchor_count == 0
            and candidate_spans
            and dominated_exact_spans
            and all(
                is_span_covered(span, dominated_exact_spans)
                for span in candidate_spans
            )
        ):
            continue
        if pair_key in seen_pairs:
            continue
        fitted = _fit_candidate_to_budget(candidate, max_scalars - used_scalars)
        if fitted is None:
            if is_exact_tier:
                rejected_non_homograph_exact = True
            continue
        candidate, full_cost = fitted
        selected.append(candidate)
        seen_entities.add(candidate.entity_id)
        seen_pairs.add(pair_key)
        if is_exact_tier and candidate.graph_anchor_count >= 1 and candidate_spans:
            dominated_exact_spans.extend(candidate_spans)
        used_scalars += full_cost

    # Freeze the normal selection first, including any clipped sense cues.
    # Only translation can omit glosses of unambiguous complete names. Spend
    # that space on other such names, never on weaker overflow evidence.
    if prose_translation and 0 < len(selected) < min(
        max_candidates, len(validated)
    ):
        counts = Counter(normalize_text(c.source_surface) for c in category_candidates)

        def unambiguous(c: DomainKnowledgeCandidate) -> bool:
            return (
                c.policy.surface_kind != "phrase"
                and is_reliable_complete_official_candidate(c)
                and counts[normalize_text(c.source_surface)] == 1
            )

        optional = {
            i: c.context_gloss for i, c in enumerate(selected)
            if c.context_gloss and unambiguous(c)
        }
        available = max_scalars - used_scalars + sum(map(len, optional.values()))
        covers = [span for _, exact, spans, _ in validated if exact for span in spans]
        aliases = [
            span for c, _, spans, _ in validated
            if c.entity_id in seen_entities and c.evidence_tier == "exact_alias"
            for span in spans
        ]
        for candidate, _, candidate_spans, pair_key in validated:
            if not optional or len(selected) >= max_candidates:
                break
            surface = candidate.source_surface
            if (
                candidate.entity_id in seen_entities
                or pair_key in seen_pairs
                or candidate.trust_tier != "official_authoritative"
                or not unambiguous(candidate)
                or surface not in (candidate.en, candidate.zh)
                or not is_prompt_authorizing_surface(surface)
                or not candidate.zh
                or not candidate.en
                or any(_covered_by_longer_span(span, candidate_spans) for span in aliases)
                or not any(
                    text[start:end] == surface
                    and _independent_name_span(text, (start, end), covers)
                    for start, end in candidate_spans
                )
            ):
                continue
            fitted = _fit_candidate_to_budget(replace(candidate, context_gloss=""), available)
            if fitted is not None:
                name, cost = fitted
                selected.append(name)
                available -= cost
                seen_entities.add(name.entity_id)
                seen_pairs.add(pair_key)

        # Keep as much original context as fits after the names. Discarding
        # it wholesale would let unrelated late phrase rows claim the savings.
        for i, gloss in optional.items():
            if available < len(gloss):
                selected[i] = replace(selected[i], context_gloss=gloss[:available])
            available = max(0, available - len(gloss))

    if selected:
        return KnowledgeAdmissionResult(
            candidates=tuple(selected), abstained=False, decision_reason="matched"
        )
    reason: KnowledgeDecisionReason = (
        "homograph_suppressed"
        if rejected_homograph and not rejected_non_homograph_exact
        else "below_evidence_threshold"
    )
    return KnowledgeAdmissionResult(candidates=(), abstained=True, decision_reason=reason)


def _surface_span_is_full_match(
    text: str,
    surface: str,
    surface_index: NormalizedTextIndex,
    text_index: NormalizedTextIndex,
    norm_pos: int,
    span: tuple[int, int],
) -> bool:
    """Validate one normalized full-name hit against the original text.

    Normalization removes whitespace, so a raw normalized find could invent
    matches inside a longer word, across a line break, or between words the
    text never separated. Gaps between matched characters must mirror the
    canonical surface exactly (separator present iff the surface has one,
    never a line break), and both edges must sit on a real word boundary
    in the original coordinates: an adjacent character whose NFKC form is
    an ASCII letter or digit (a fullwidth letter counts) continues the
    word the hit sits inside.
    """
    start, end = span
    if LINE_BREAK_RE.search(text[start:end]):
        return False
    orig_spans = text_index.orig_spans[norm_pos : norm_pos + len(surface_index.norm_text)]
    for idx in range(len(orig_spans) - 1):
        text_gap = text[orig_spans[idx][1] : orig_spans[idx + 1][0]]
        surface_gap = surface[
            surface_index.orig_spans[idx][1] : surface_index.orig_spans[idx + 1][0]
        ]
        if surface_gap:
            if not text_gap or text_gap.strip():
                return False
        elif text_gap:
            return False
    return _span_has_word_boundaries(text, start, end)


def _full_surface_name_spans(
    text: str, index: NormalizedTextIndex, surface: str
) -> tuple[tuple[int, int], ...]:
    surface_index = build_normalized_index(surface)
    surf_norm = surface_index.norm_text
    if not surf_norm or not index.norm_text:
        return ()
    spans: list[tuple[int, int]] = []
    pos = index.norm_text.find(surf_norm)
    while pos >= 0:
        orig = index.orig_spans[pos : pos + len(surf_norm)]
        span = (orig[0][0], orig[-1][1])
        if _surface_span_is_full_match(
            text, surface, surface_index, index, pos, span
        ):
            spans.append(span)
        pos = index.norm_text.find(surf_norm, pos + 1)
    return tuple(dict.fromkeys(spans))


def _span_has_word_boundaries(text: str, start: int, end: int) -> bool:
    """Validate edge word boundaries for a located span in original text."""
    if not (0 <= start < end <= len(text)):
        return False
    piece = text[start:end]
    first = unicodedata.normalize("NFKC", piece[0])
    last = unicodedata.normalize("NFKC", piece[-1])

    def _nfkc_is_ascii_alnum(ch: str) -> bool:
        normalized = unicodedata.normalize("NFKC", ch)
        return normalized.isascii() and normalized.isalnum()

    joins_cjk = False
    if start > 0:
        prev = text[start - 1]
        if first.isascii() and first.isalnum() and _nfkc_is_ascii_alnum(prev):
            return False
        joins_cjk = is_single_cjk_char(first) and is_single_cjk_char(prev)
    if end < len(text):
        nxt = text[end]
        if last.isascii() and last.isalnum() and _nfkc_is_ascii_alnum(nxt):
            return False
        joins_cjk = joins_cjk or (is_single_cjk_char(last) and is_single_cjk_char(nxt))
    return not (joins_cjk and span_inside_known_word(text, start, end))


def _span_has_full_boundaries(text: str, span: tuple[int, int]) -> bool:
    """Validate one already-located span against visible boundaries and breaks."""
    start, end = span
    if not (0 <= start < end <= len(text)):
        return False
    piece = text[start:end]
    if not piece.strip() or LINE_BREAK_RE.search(piece):
        return False
    return _span_has_word_boundaries(text, start, end)


def _outermost_spans(spans: Iterable[tuple[int, int]]) -> set[tuple[int, int]]:
    """Keep ties and partial overlaps, visiting the longest span at each start first."""
    outer: set[tuple[int, int]] = set()
    right = -1
    for start, end in sorted(spans, key=lambda span: (span[0], -span[1])):
        if end > right:
            outer.add((start, end))
            right = end
    return outer


def exact_supplements(
    text: str,
    matches: Iterable[tuple[str, str, str, str, TrustTier]],
    blocked: Collection[str],
    source_to_chinese: bool | None,
) -> list[DomainKnowledgeCandidate]:
    """Keep independent whole names before admission can spend any budget.

    Both languages must survive until admission. A lowercase English hit can
    fail while the Chinese name of the same entity is still usable.
    """
    index = build_normalized_index(text)
    occupied = _occupied_spans(text, index, blocked)
    raw: list[DomainKnowledgeCandidate] = []
    for entity_id, kind, zh, en, tier in matches:
        for surface, chinese in ((zh, True), (en, False)):
            if chinese == source_to_chinese:
                continue
            # An unbounded short homograph (感知 as a verb) is not a name.
            risky = chinese and is_homograph_risk_surface(surface)
            spans = tuple(
                (start, end) for start, end in _full_surface_name_spans(text, index, surface)
                if not is_span_covered((start, end), occupied)
                and not (risky and (
                    (start and is_single_cjk_char(text[start - 1]))
                    or (end < len(text) and is_single_cjk_char(text[end]))
                ))
            )
            if spans:
                raw.append(DomainKnowledgeCandidate(
                    entity_id, surface, zh, en, kind, tier, "lexical_alias", 0.0,
                    matched_source_spans=spans, matched_char_len=len(normalize_text(surface)),
                    matched_probe_count=1, requires_domain_context=True,
                ))

    # A nested short name cannot replace a longer name rejected on budget.
    outer = _outermost_spans({span for c in raw for span in c.matched_source_spans})
    return [
        replace(c, matched_source_spans=kept) for c in raw
        if (kept := tuple(span for span in c.matched_source_spans if span in outer))
    ]


@dataclass(frozen=True)
class AtomicFact:
    fact_id: str
    priority: int
    hint: str
    category: str
    zh: str
    en: str
    anchors: tuple[tuple[str, ...], ...]
    keywords: tuple[str, ...]


class PromptEvidence:
    """Request-local evidence shared by lexical and atomic admission."""

    def __init__(
        self, text: str, single_newline_paragraphs: bool, candidates: Iterable[object] = (),
    ):
        self.text = text
        self.index = build_normalized_index(text)
        self.paragraphs = paragraph_spans(text, single_newline_paragraphs=single_newline_paragraphs)
        self.marked = tuple(
            has_wuwa_domain_marker(text[a:b], prompt_only=True) for a, b in self.paragraphs
        )
        self._spans: dict[str, tuple[tuple[int, int], ...]] = {}
        self.corroborated = self._corroborated_paragraphs(candidates)

    def spans(self, forms: Sequence[str]) -> tuple[tuple[int, int], ...]:
        result: set[tuple[int, int]] = set()
        for form in forms:
            if form not in self._spans:
                self._spans[form] = _full_surface_name_spans(self.text, self.index, form)
            result.update(self._spans[form])
        return tuple(sorted(result))

    def _corroborated_paragraphs(self, candidates: Iterable[object]) -> set[int]:
        """Count independent English titles, never repeated or nested mentions."""
        occurrences: list[tuple[int, str, int, int]] = []
        for c in candidates:
            if (
                not isinstance(c, DomainKnowledgeCandidate)
                or c.entity_type != "official_phrase"
                or c.evidence_tier != "exact_surface"
                or c.score < 1.80  # Runtime ranks phrases by 1 + Dice + a tiny support tie-break.
                or has_cjk(c.source_surface)
                or len(_TERM_WORD_RE.findall(c.en)) < 2
            ):
                continue
            key = normalize_text(c.en)
            for a, b in self.spans(surface_forms(c.en, c.entity_type)):
                if not _is_term_styled_compound_official_phrase(self.text, c, ((a, b),)):
                    continue
                for i, (start, end) in enumerate(self.paragraphs):
                    if start <= a and b <= end:
                        occurrences.append((i, key, a, b))
                        break

        # Filter before reducing each title to its extremes. Otherwise two
        # copies of one title can corroborate each other through a substring.
        outer = _outermost_spans((a, b) for _, _, a, b in occurrences)
        hits: dict[int, dict[str, tuple[int, int]]] = {}
        for i, key, a, b in occurrences:
            if (a, b) in outer:
                titles = hits.setdefault(i, {})
                first_end, last_start = titles.get(key, (b, a))
                titles[key] = min(first_end, b), max(last_start, a)
        return {
            i for i, titles in hits.items()
            if any(
                key != other and end <= start
                for key, (end, _) in titles.items() for other, (_, start) in titles.items()
            )
        }

    def select_facts(
        self, facts: Sequence[AtomicFact], candidates: Sequence[DomainKnowledgeCandidate],
        locked_surfaces: Sequence[str], reference_spans: Iterable[tuple[int, int]],
        confirmed_spans: Collection[tuple[int, int]],
    ) -> tuple[StructuredEntityFact, ...]:
        """Only final, admitted names can authorize a fact in their own paragraph."""
        text = self.text
        occurrences = {
            span: span in confirmed_spans and is_prompt_authorizing_surface(text[slice(*span)])
            for span in reference_spans if _span_has_full_boundaries(text, span)
        }
        for surface in locked_surfaces:
            for span in self.spans((surface,)):
                occurrences[span] = is_prompt_authorizing_surface(surface)
        for candidate in candidates:
            if candidate.evidence_tier not in ("exact_alias", "exact_surface"):
                continue
            for span in self.spans((candidate.source_surface,)):
                if not _candidate_spans_lowercase_for_capitalized_official(text, candidate, (span,)):
                    occurrences[span] = occurrences.get(span, False) or _can_authorize_prompt_context(candidate)

        ranked: dict[str, tuple[int, int, str, StructuredEntityFact]] = {}
        subject_offsets: dict[str, list[int]] = {}
        for (start, end), marked in zip(self.paragraphs, self.marked, strict=True):
            hits: dict[str, list[int]] = {}
            surfaces: dict[str, str] = {}
            for (a, b), allowed in occurrences.items():
                if start <= a and b <= end:
                    marked |= allowed
                    key = text[a:b].casefold()
                    hits.setdefault(key, []).append(a)
                    surfaces[key] = text[a:b]
            if not marked or not hits:
                continue
            paragraph = text[start:end]
            for row in facts:
                matched = [next((k for k in names if k in hits), None) for names in row.anchors]
                subject = matched[0]
                if not subject:
                    continue
                overlap = sum(bool(s) for s in matched) + sum(
                    bool(re.search(rf"(?<![a-z0-9]){re.escape(k)}(?![a-z0-9])", paragraph, re.I))
                    if k.isascii() else k in paragraph for k in row.keywords
                )
                if overlap < 2:
                    continue
                subject_offsets.setdefault(row.fact_id, []).extend(hits[subject])
                rank = (-row.priority, -overlap, row.fact_id)
                if row.fact_id not in ranked or rank < ranked[row.fact_id][:3]:
                    ranked[row.fact_id] = (*rank, StructuredEntityFact(
                        entity_id=f"atomic:{row.fact_id}", hint=row.hint,
                        surface=surfaces[subject],
                        zh=row.zh, en=row.en, entity_type=row.category, anchored=True,
                        render_kind="standalone_fact",
                    ))
        selected: list[StructuredEntityFact] = []
        remaining = 160
        for _, _, fid, fact in sorted(ranked.values(), key=lambda item: item[:3]):
            if len(fact.hint) <= remaining and fact.hint not in {f.hint for f in selected}:
                selected.append(replace(fact, subject_offsets=tuple(subject_offsets[fid])))
                remaining -= len(fact.hint) + 1
                if len(selected) == 2:
                    break
        return tuple(selected)


def prepare_prompt_domain_knowledge_candidates(
    text: str,
    candidates: Iterable[object],
    *,
    locked_surfaces: Collection[str] = (),
    reference_surfaces: Collection[str] = (),
    confirmed_reference_spans: Collection[tuple[int, int]] | None = None,
    phrase_reference_spans: Collection[tuple[int, int]] = (),
    single_newline_paragraphs: bool = False,
    evidence: PromptEvidence | None = None,
    max_candidates: int = DEFAULT_MAX_CANDIDATES,
    max_scalars: int = DEFAULT_MAX_SCALARS,
) -> tuple[DomainKnowledgeCandidate, ...]:
    """Secondary render-time gate enforcing ``lock_eligible is False``, lock isolation, and caps.

    Used at prompt construction time so callers passing ``DomainKnowledgeCandidate``
    entries directly via ``TranslationContext`` or ``TranslationPlan`` can never
    bypass type checks, ``lock_eligible is False``, lock/reference collision checks,
    single-character ordinary-word gating, evidence-tier thresholds, or scalar budgets.
    """
    valid = [
        item
        for item in candidates
        if isinstance(item, DomainKnowledgeCandidate) and item.lock_eligible is False
    ]
    return evaluate_knowledge_admission(
        text,
        valid,
        locked_surfaces=locked_surfaces,
        reference_surfaces=reference_surfaces,
        confirmed_reference_spans=confirmed_reference_spans,
        phrase_reference_spans=phrase_reference_spans,
        single_newline_paragraphs=single_newline_paragraphs,
        evidence=evidence,
        max_candidates=max_candidates,
        max_scalars=max_scalars,
        prose_translation=True,
        prompt_injection=True,
    ).candidates
