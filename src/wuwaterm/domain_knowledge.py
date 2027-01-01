"""Knowledge database contracts and bounded selection for explicit queries."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Collection, Iterable
from dataclasses import dataclass, replace
from functools import lru_cache
from typing import Literal

from .cjk_span import (
    SINGLE_CHAR_NAME_MENTION,
    SINGLE_CHAR_AMBIGUOUS_MENTION,
    has_single_char_name_honorific,
    classify_single_character_mention,
    fold_hant,
    is_ordinary_cjk_word,
    span_inside_known_word,
)
from .normalize import LINE_BREAK_RE, SPACE_RE, has_cjk, is_cjk_character, normalize_text
from .text_spans import is_span_covered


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

_SINGLE_LATIN_WORD_RE = re.compile(r"^[A-Za-z][A-Za-z'-]*$")
_CJK_ONLY_RE = re.compile(r"^[\u3400-\u9fff]+$")

# Shared by the v6 alias builder and query abstention contract.
HOMOGRAPH_ENGLISH_WORDS: frozenset[str] = frozenset(
    {
        "encore", "echo", "echoes", "tuner", "tuners", "forte",
        "intro", "outro", "liberation", "resonance", "rover", "core",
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


@dataclass(frozen=True, slots=True)
class EntityTypePolicy:
    index_mode: Literal["full", "exact", "archive", "shield"] = "full"
    index_cjk_stem: bool = False
    blocks_stem: bool = True
    context_gate: Literal["none", "domain", "combat"] = "none"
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
_COMBAT = EntityTypePolicy(index_mode="exact", context_gate="combat")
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
    **dict.fromkeys(("item", "role_tag", "speaker"), _STANDARD),
    "term": _STEM,
    "property": _COMBAT,
    "community_expression": _COMBAT,
    "exploration_tool": EntityTypePolicy(
        index_mode="exact", blocks_stem=False, context_gate="domain",
        late_supplement=True,
    ),
    "mentioned_npc": EntityTypePolicy(
        index_mode="exact", blocks_stem=False, context_gate="domain",
    ),
    "official_phrase": EntityTypePolicy(surface_kind="phrase", context_gate="domain"),
    "echo_skill": EntityTypePolicy(surface_kind="description", echo_boss_bonus=0.0035, prose_translation_eligible=False),
    "cv": EntityTypePolicy(index_mode="shield", prose_translation_eligible=False),
    "combat_actor": replace(
        _RESONATOR, prose_translation_eligible=False, profile_eligible=False,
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
    """Ranked hits and the reason returned with an explicit knowledge query."""

    candidates: tuple[DomainKnowledgeCandidate, ...] = ()
    abstained: bool = True
    decision_reason: KnowledgeDecisionReason = "no_candidates"


def is_single_cjk_char(surface: str) -> bool:
    """Return True when ``surface`` is exactly one CJK unified ideograph."""
    return len(surface) == 1 and is_cjk_character(surface)


def is_single_latin_word(surface: str) -> bool:
    """Return True when ``surface`` is a single ASCII/Latin word token."""
    return bool(_SINGLE_LATIN_WORD_RE.fullmatch(surface.strip()))


@dataclass(frozen=True)
class NormalizedTextIndex:
    """Normalized text aligned back to original ``(start, end)`` spans."""

    norm_text: str
    orig_spans: tuple[tuple[int, int], ...]


_LATIN_WORD_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9'_-]*")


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


def is_homograph_risk_surface(surface: str) -> bool:
    """Classify ambiguous names for the alias builder and query API."""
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


_PARTIAL_MISMATCH_STOPWORDS: frozenset[str] = frozenset(
    {
        "a", "an", "and", "as", "at", "by", "for", "from",
        "in", "into", "of", "on", "or", "the", "to", "with",
    }
)
SHORT_TYPED_QUERY_MAX_CHARS = 40
_SENTENCE_END_PUNCTUATION: frozenset[str] = frozenset({".", ";", "。", "；"})


def is_short_typed_query(text: str) -> bool:
    """Return True when ``text`` is a short typed query rather than prose."""
    stripped = (text or "").strip()
    if not stripped or len(stripped) > SHORT_TYPED_QUERY_MAX_CHARS:
        return False
    return not any(ch in _SENTENCE_END_PUNCTUATION for ch in stripped)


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


def _candidate_sort_key(
    item: DomainKnowledgeCandidate,
) -> tuple[float, int, str, str]:
    return (
        -float(item.score),
        _TRUST_TIER_PRIORITY[item.trust_tier],
        item.entity_id,
        item.source_surface,
    )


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


def full_surface_name_spans(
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


def outermost_spans(spans: Iterable[tuple[int, int]]) -> set[tuple[int, int]]:
    """Keep ties and partial overlaps, visiting the longest span at each start first."""
    outer: set[tuple[int, int]] = set()
    right = -1
    for start, end in sorted(spans, key=lambda span: (span[0], -span[1])):
        if end > right:
            outer.add((start, end))
            right = end
    return outer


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


def select_query_hits(
    text: str,
    candidates: Iterable[DomainKnowledgeCandidate],
    *,
    categories: Collection[str] | None = None,
    max_candidates: int = DEFAULT_MAX_CANDIDATES,
    max_scalars: int = DEFAULT_MAX_SCALARS,
    locked_surfaces: Collection[str] = (),
    reference_surfaces: Collection[str] = (),
    corroborated: bool = False,
) -> KnowledgeAdmissionResult:
    """Charge only distinct, in-category results against the response budget."""
    if not text or max_candidates <= 0 or max_scalars <= 0:
        return KnowledgeAdmissionResult()
    blocked = (*locked_surfaces, *reference_surfaces)
    occupied = _occupied_spans(text, build_normalized_index(text), blocked) if blocked else []
    blocked_names = {normalize_text(s) for s in blocked if s}
    selected: list[DomainKnowledgeCandidate] = []
    entities: set[str] = set()
    pairs: set[tuple[str, str]] = set()
    reason: KnowledgeDecisionReason = "no_candidates"
    ranked = sorted(candidates, key=_candidate_sort_key)
    anchored_spans = {
        span for c in ranked
        if c.graph_anchor_count and c.evidence_tier in ("exact_surface", "exact_alias")
        for span in c.matched_source_spans
    }
    short_query = is_short_typed_query(text)
    gloss_min_chars = 6 if has_cjk(text) else 8
    for hit in ranked:
        if categories is not None and hit.entity_type not in categories:
            continue
        if reason == "no_candidates":
            reason = "below_evidence_threshold"
        pair = (hit.zh, hit.en)
        if hit.entity_id in entities or pair in pairs:
            continue
        if blocked_names and any(normalize_text(s) in blocked_names for s in (*pair, hit.source_surface)):
            continue
        spans = tuple(
            span for span in hit.matched_source_spans
            if span[1] <= len(text) and not is_span_covered(span, occupied)
        )
        if hit.matched_source_spans and not spans:
            continue
        if hit.evidence_tier == "gloss":
            if (
                hit.matched_probe_count < 2
                or hit.matched_char_len < gloss_min_chars
                or (hit.raw_bm25 is not None and hit.raw_bm25 > -2.5 and not hit.graph_anchor_count)
            ):
                continue
        elif hit.evidence_tier == "partial_surface":
            cjk = has_cjk(hit.source_surface)
            if (
                hit.matched_char_len < (3 if cjk else 4)
                or hit.surface_coverage < (0.30 if hit.graph_anchor_count else 0.45)
                or (not hit.graph_anchor_count and spans and anchored_spans.issuperset(spans))
            ):
                continue
            if not cjk and not hit.graph_anchor_count:
                # A single short fragment in prose is weaker than a typed
                # prefix. Longer names and token lists retain partial recall.
                if not short_query and hit.matched_probe_count < 2 and hit.matched_char_len < 6:
                    continue
                if not corroborated and spans and all(
                    text[a:b].islower() or is_homograph_risk_surface(text[a:b]) for a, b in spans
                ):
                    continue
        elif is_single_cjk_char(hit.source_surface):
            # Reuse the review classifier, including names followed by a title.
            spans = tuple(
                (a, b) for a, b in spans
                if text[a:b] == hit.source_surface and (
                    (kind := classify_single_character_mention(text, a, b)) == SINGLE_CHAR_NAME_MENTION
                    or (kind == SINGLE_CHAR_AMBIGUOUS_MENTION and has_single_char_name_honorific(text, b))
                )
            )
            if not spans:
                continue
        elif hit.requires_domain_context and not (corroborated or hit.graph_anchor_count):
            reason = "homograph_suppressed"
            continue
        cost = len(hit.source_surface) + len(hit.zh) + len(hit.en)
        if cost > max_scalars:
            continue
        gloss = hit.context_gloss[:max_scalars - cost]
        max_scalars -= cost + len(gloss)
        selected.append(replace(hit, context_gloss=gloss, matched_source_spans=spans))
        entities.add(hit.entity_id)
        pairs.add(pair)
        if len(selected) == max_candidates:
            break
    if not selected:
        return KnowledgeAdmissionResult(decision_reason=reason)
    return KnowledgeAdmissionResult(tuple(selected), False, "matched")
