"""Pure domain-knowledge candidate contract and fail-closed isolation gate.

This module sits in ``PURE_MATCHING``: it has no storage or SQLite dependency
and enforces the invariant that semantic/lexical RAG knowledge candidates can
never silently turn into mandatory placeholder term locks.
"""

from __future__ import annotations

import math
import re
import unicodedata
from collections.abc import Collection, Iterable
from dataclasses import dataclass, replace
from typing import Literal

from .cjk_span import (
    SINGLE_CHAR_AMBIGUOUS_MENTION,
    SINGLE_CHAR_NAME_MENTION,
    SINGLE_CHAR_ORDINARY_WORD,
    classify_single_character_mention,
    has_single_char_name_honorific,
    is_ordinary_cjk_word,
)
from .normalize import SPACE_RE, has_cjk, normalize_text


TrustTier = Literal[
    "official_authoritative",
    "official_derived",
    "community_curated",
]
TRUST_TIERS: frozenset[str] = frozenset(
    {
        "official_authoritative",
        "official_derived",
        "community_curated",
    }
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
    "dense_semantic",
    "graph_neighbor",
]
RETRIEVAL_CHANNELS: frozenset[str] = frozenset(
    {
        "lexical_alias",
        "short_ngram",
        "fts5_trigram",
        "dense_semantic",
        "graph_neighbor",
    }
)

EvidenceTier = Literal[
    "exact_surface",
    "exact_alias",
    "partial_surface",
    "gloss",
    "graph_neighbor",
    "dense_semantic",
]
EVIDENCE_TIERS: frozenset[str] = frozenset(
    {
        "exact_surface",
        "exact_alias",
        "partial_surface",
        "gloss",
        "graph_neighbor",
        "dense_semantic",
    }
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
        "encore",
        "echo",
        "echoes",
        "tuner",
        "tuners",
        "forte",
        "intro",
        "outro",
        "liberation",
        "resonance",
        "rover",
        "core",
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
        "adjacent",
        "augment",
        "avalanche",
        "bank",
        "beyond",
        "blaze",
        "blossom",
        "blueprint",
        "bravo",
        "cadence",
        "cadenza",
        "canyons",
        "carnevale",
        "celestial",
        "channel",
        "chimera",
        "compassion",
        "concentration",
        "consensus",
        "convergent",
        "conviction",
        "counter",
        "cruise",
        "crusade",
        "currie",
        "cube",
        "discipline",
        "discord",
        "exchange",
        "focus",
        "foyer",
        "glacier",
        "imagination",
        "luck",
        "mist",
        "montage",
        "order",
        "overture",
        "photo",
        "play",
        "presence",
        "remove",
        "resolution",
        "speed",
        "sql",
        "star",
        "stars",
        "tcp",
        "team",
        "tempest",
        "thunderbolt",
        "trace",
        "tragicomedy",
        "triumph",
        "type",
        "unity",
        "upgrade",
        "variation",
        "veteran",
        "zeal",
        "zoom",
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

# Compact Wuthering Waves domain markers (deliberately excluding out-of-KB
# gacha/client/cross-game system words such as 抽卡/保底/星声/体力/帧率/手柄/
# 原神/星铁/pity/banner/PS5/DLSS/UID/Waveplate/Tuner/Sealed Tube/Sonance Casket).
_WUWA_DOMAIN_CJK_TERMS: tuple[str, ...] = (
    "声骸",
    "共鸣者",
    "共鸣技能",
    "共鸣解放",
    "共鸣回路",
    "共鸣效率",
    "共鸣链",
    "协奏",
    "变奏技能",
    "延奏技能",
    "专武",
    "配队",
    "合轴",
    "声骸套",
    "主C",
    "副C",
    "逆境深塔",
    "深塔",
    "衍射",
    "湮灭",
    "热熔",
    "冷凝",
    "导电",
    "气动",
    "光噪",
    "风蚀",
    "残象",
    "无音区",
    "鸣潮",
    "音感仪",
    "长刃",
    "迅刀",
    "佩枪",
    "臂铠",
    "漂泊者",
    "黑海岸",
    "瑝珑",
    "今州",
    "黎那汐塔",
    "拉古那",
    "七丘",
    "乘霄山",
    "索拉里斯",
    "岁主",
    "鸣式",
    "悲鸣",
    "声痕",
    "令尹",
    "轮切",
    "速切",
    "协同攻击",
    "伤害加深",
)
_WUWA_DOMAIN_LATIN_PHRASE_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:"
    r"resonance\s+skill|resonance\s+liberation|resonance\s+chain|"
    r"echo\s+skill|energy\s+regen|tacet\s+discord|tacet\s+field|"
    r"black\s+shores|wuthering\s+waves|sub-dps|main\s+dps|quickswap"
    r")(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_WUWA_DOMAIN_LATIN_UNAMBIGUOUS: frozenset[str] = frozenset(
    {
        "resonator",
        "resonators",
        "sonata",
        "rectifier",
        "rectifiers",
        "broadblade",
        "broadblades",
        "gauntlets",
        "havoc",
        "spectro",
        "glacio",
        "electro",
        "aero",
        "tacet",
        "frazzle",
        "wuwa",
        "wuthering",
        "solaris",
        "huanglong",
        "jinzhou",
        "rinascita",
        "ragunna",
        "concerto",
        "overworld",
        "tds",
    }
)
_WUWA_DOMAIN_LATIN_CAPITALIZED_ONLY: frozenset[str] = frozenset(
    {"fusion", "resonance", "forte", "liberation"}
)

# Out-of-KB system/currency terms that may exist in terms.db locks/references
# but should not count as in-KB game lore context for admitting unrelated hits.
_OUT_OF_KB_SYSTEM_SURFACES: frozenset[str] = frozenset(
    {
        "astrite",
        "astrites",
        "convene",
        "waveplate",
        "waveplates",
        "crystal solvent",
        "sealed tube",
        "sealed tubes",
        "tuner",
        "tuners",
        "sonance casket",
        "sonance caskets",
        "union level",
        "data bank",
        "星声",
        "唤取",
        "结晶波片",
        "密音筒",
        "调谐器",
        "声匣",
        "联觉等级",
        "数据坞",
        "先约电台",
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

    def __post_init__(self) -> None:
        if self.lock_eligible is not False:
            raise ValueError(
                "DomainKnowledgeCandidate.lock_eligible must always be False"
            )
        if not self.entity_id or not self.source_surface:
            raise ValueError("entity_id and source_surface must be non-empty")
        if self.trust_tier not in TRUST_TIERS:
            raise ValueError(f"unsupported trust_tier: {self.trust_tier!r}")
        if self.retrieval_channel not in RETRIEVAL_CHANNELS:
            raise ValueError(
                f"unsupported retrieval_channel: {self.retrieval_channel!r}"
            )
        if self.evidence_tier not in EVIDENCE_TIERS:
            raise ValueError(f"unsupported evidence_tier: {self.evidence_tier!r}")
        if not 0.0 <= float(self.surface_coverage) <= 1.0:
            raise ValueError(
                f"surface_coverage must be in [0.0, 1.0]: {self.surface_coverage!r}"
            )
        if self.matched_char_len < 0:
            raise ValueError(
                f"matched_char_len must be non-negative: {self.matched_char_len!r}"
            )
        if self.matched_probe_count < 0:
            raise ValueError(
                f"matched_probe_count must be non-negative: {self.matched_probe_count!r}"
            )
        if self.graph_anchor_count < 0:
            raise ValueError(
                f"graph_anchor_count must be non-negative: {self.graph_anchor_count!r}"
            )
        for start, end in self.matched_source_spans:
            if start < 0 or end <= start:
                raise ValueError(f"invalid matched_source_span: {(start, end)!r}")

    def as_prompt_dict(self, *, to_chinese: bool = False) -> dict[str, str]:
        """Bounded JSON-serializable shape rendered as non-binding background context."""
        payload: dict[str, str] = {
            "source": self.source_surface,
            "zh": self.zh,
            "en": self.en,
            "target": self.zh if to_chinese else self.en,
            "entity_type": self.entity_type,
            "trust_tier": self.trust_tier,
        }
        if self.context_gloss:
            payload["gloss"] = self.context_gloss
        return payload


@dataclass(frozen=True)
class KnowledgeAdmissionResult:
    """Outcome of the unified cross-query knowledge admission & abstention gate."""

    candidates: tuple[DomainKnowledgeCandidate, ...] = ()
    abstained: bool = True
    decision_reason: KnowledgeDecisionReason = "no_candidates"


def is_single_cjk_char(surface: str) -> bool:
    """Return True when ``surface`` is exactly one CJK unified ideograph."""
    return len(surface) == 1 and "\u3400" <= surface <= "\u9fff"


def is_single_latin_word(surface: str) -> bool:
    """Return True when ``surface`` is a single ASCII/Latin word token."""
    return bool(_SINGLE_LATIN_WORD_RE.fullmatch(surface.strip()))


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
    en = candidate.en.strip()
    surf_is_single_latin = is_single_latin_word(surf)
    en_is_single_latin = is_single_latin_word(en)
    if not surf_is_single_latin and not en_is_single_latin:
        return False

    surf_cf = surf.casefold()
    en_cf = en.casefold()
    is_overlap_word = (
        surf_cf in ORDINARY_ENGLISH_OVERLAP_WORDS
        or en_cf in ORDINARY_ENGLISH_OVERLAP_WORDS
    )
    canonical_has_upper = any(ch.isupper() for ch in surf) or any(
        ch.isupper() for ch in en
    )
    # Without source text (e.g. direct render_context_instruction call), reject
    # any lowercase single Latin surface that is an ordinary-overlap word or
    # differs in casing from a capitalized official name.
    if not text:
        return bool(
            surf_is_single_latin
            and surf.islower()
            and (is_overlap_word or canonical_has_upper)
        )

    if not surf_is_single_latin:
        # Candidate matched a non-single-Latin surface (e.g. Chinese surface or
        # multi-word alias) for an entity whose English name happens to be one word.
        return False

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
            if not _is_span_covered(span, occ_list)
        ]

    if check_spans:
        # Require at least one uncovered matched span to carry an uppercase
        # letter (matching proper-noun / title-cased game terminology).
        return not any(
            any(ch.isupper() for ch in text[start:end]) for start, end in check_spans
        )

    # No direct surface span matched in text (e.g. gloss-only FTS5 hit for a
    # single-word Latin entity): reject unless the surface appears with
    # uppercase somewhere uncovered in text.
    norm_idx = build_normalized_index(text) if index is None else index
    occ_list = [] if occupied is None else occupied
    direct_spans = [
        span
        for span in find_normalized_spans(norm_idx, surf)
        if not _is_span_covered(span, occ_list)
    ]
    return not any(
        any(ch.isupper() for ch in text[start:end]) for start, end in direct_spans
    )


@dataclass(frozen=True)
class NormalizedTextIndex:
    """Normalized text aligned back to original ``(start, end)`` spans."""

    norm_text: str
    orig_spans: tuple[tuple[int, int], ...]


_LATIN_WORD_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9'_-]*")
_CJK_RUN_RE = re.compile(r"[\u3400-\u9fff]+")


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
        cluster = text[idx:end]
        piece = SPACE_RE.sub("", unicodedata.normalize("NFKC", cluster).casefold())
        for norm_ch in piece:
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


def _is_span_covered(span: tuple[int, int], occupied: list[tuple[int, int]]) -> bool:
    start, end = span
    return any(occ_start <= start and end <= occ_end for occ_start, occ_end in occupied)


def _is_entire_index_covered(
    index: NormalizedTextIndex, occupied: list[tuple[int, int]]
) -> bool:
    if not index.orig_spans or not occupied:
        return False
    return all(_is_span_covered(span, occupied) for span in index.orig_spans)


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
        if _is_span_covered((start, end), occupied):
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
            if not _is_span_covered(span, occupied)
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
        if stripped in _WUWA_ELEMENT_CJK_EXEMPT:
            return False
        return (
            is_ordinary_cjk_word(stripped)
            or stripped in _ORDINARY_CJK_HOMOGRAPH_SUPPLEMENT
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


def _text_has_wuwa_domain_marker(text: str) -> bool:
    if not text:
        return False
    for marker in _WUWA_DOMAIN_CJK_TERMS:
        if marker in text:
            return True
    if _WUWA_DOMAIN_LATIN_PHRASE_RE.search(text) is not None:
        return True
    for match in _LATIN_WORD_RE.finditer(text):
        token = match.group(0).strip("'")
        if not token:
            continue
        tok_cf = token.casefold()
        if tok_cf in _WUWA_DOMAIN_LATIN_UNAMBIGUOUS:
            return True
        if tok_cf in _WUWA_DOMAIN_LATIN_CAPITALIZED_ONLY and any(
            ch.isupper() for ch in token
        ):
            return True
    return False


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
    if _text_has_wuwa_domain_marker(text):
        return True
    for surface in (*locked_surfaces, *reference_surfaces):
        if _is_domain_supporting_official_surface(surface):
            return True
    for cand in candidates:
        if cand.retrieval_channel == "dense_semantic":
            continue
        if cand.evidence_tier not in ("exact_surface", "exact_alias"):
            continue
        if cand.requires_domain_context:
            continue
        if is_homograph_risk_surface(cand.source_surface):
            continue
        if is_rejected_lowercase_single_latin_candidate(
            text, cand, uncovered_spans=cand.matched_source_spans
        ):
            continue
        return True
    return False


def _effective_gloss_bm25_ceiling(corpus_size: int | None) -> float:
    """Scale the FTS5 BM25 ceiling logarithmically for tiny synthetic test DBs."""
    if corpus_size is None or corpus_size >= 100:
        return GLOSS_MAX_RAW_BM25
    scale = min(1.0, math.log(max(corpus_size, 2)) / math.log(1000))
    return GLOSS_MAX_RAW_BM25 * scale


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
                if ch.isupper():
                    return False
    return saw_alpha


# English function words that may bridge two capitalized words of one proper
# noun phrase (``Simulacrum of the Heart``). ``_PARTIAL_MISMATCH_STOPWORDS`` is
# the wider set used to decide what counts as a content word of a surface.
_PARTIAL_MISMATCH_STOPWORDS: frozenset[str] = frozenset(
    {
        "a",
        "an",
        "and",
        "as",
        "at",
        "by",
        "for",
        "from",
        "in",
        "into",
        "of",
        "on",
        "or",
        "the",
        "to",
        "with",
    }
)
_PARTIAL_MISMATCH_BRIDGE_WORDS: frozenset[str] = frozenset(
    {"of", "the", "in", "to", "for", "and", "on", "at"}
)
# Same shape the ``{surface zh en}`` prefix rule reads as a typed query: short
# and unpunctuated. Kept as a local constant because ``domain_knowledge`` is the
# pure matching module and does not import the storage layer.
_PARTIAL_MISMATCH_TYPED_QUERY_MAX_CHARS = 40
_PARTIAL_MISMATCH_SENTENCE_END: frozenset[str] = frozenset({".", ";", "。", "；"})
# Punctuation and symbols that end a proper noun phrase. A neighboring word
# across one of these is not part of the same name.
_PARTIAL_MISMATCH_PHRASE_BREAKS: frozenset[str] = frozenset(
    {
        ",",
        ";",
        ":",
        ".",
        "!",
        "?",
        "(",
        ")",
        "[",
        "]",
        "{",
        "}",
        "/",
        "\\",
        "|",
        "=",
        "+",
        "\n",
        "\t",
        "\u3002",
        "\uff0c",
        "\uff1b",
        "\uff1a",
        "\uff01",
        "\uff1f",
        "\u201c",
        "\u201d",
        "\u2018",
        "\u2019",
        "\u3001",
    }
)


def _reads_as_typed_query(text: str) -> bool:
    """Return True when ``text`` is a short typed query rather than prose."""
    stripped = (text or "").strip()
    if not stripped or len(stripped) > _PARTIAL_MISMATCH_TYPED_QUERY_MAX_CHARS:
        return False
    return not any(ch in _PARTIAL_MISMATCH_SENTENCE_END for ch in stripped)


def _latin_content_words(value: str) -> list[str]:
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
    return bool(token) and token[0].isupper()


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
        gap = text[left_end:right_start]
        return not any(ch in _PARTIAL_MISMATCH_PHRASE_BREAKS for ch in gap)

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

        phrase_start = index
        bridged = 0
        while phrase_start > 0 and bridged <= 2:
            prev_text, _prev_start, prev_end = tokens[phrase_start - 1]
            if not gap_is_phrase_internal(prev_end, tokens[phrase_start][1]):
                break
            if _is_capitalized_latin_word(prev_text):
                phrase_start -= 1
                bridged = 0
                continue
            if prev_text.casefold() in _PARTIAL_MISMATCH_BRIDGE_WORDS:
                phrase_start -= 1
                bridged += 1
                continue
            break
        while phrase_start < index and not _is_capitalized_latin_word(
            tokens[phrase_start][0]
        ):
            phrase_start += 1

        phrase_end = index
        bridged = 0
        while phrase_end < len(tokens) - 1 and bridged <= 2:
            next_text, next_start, _next_end = tokens[phrase_end + 1]
            if not gap_is_phrase_internal(tokens[phrase_end][2], next_start):
                break
            if _is_capitalized_latin_word(next_text):
                phrase_end += 1
                bridged = 0
                continue
            if next_text.casefold() in _PARTIAL_MISMATCH_BRIDGE_WORDS:
                phrase_end += 1
                bridged += 1
                continue
            break
        while phrase_end > index and not _is_capitalized_latin_word(
            tokens[phrase_end][0]
        ):
            phrase_end -= 1

        run = tokens[phrase_start : phrase_end + 1]
        if len(run) <= 1 or not any(
            _is_capitalized_latin_word(tok) and tok != token_text
            for tok, _s, _e in run
        ):
            return None
        phrase_tokens.extend(run)
    return tuple(phrase_tokens)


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
    words rather than prose: the same shape the ``{surface zh en}`` prefix rule
    treats as a typed query. Announcement text and dialogue lines carry a
    sentence terminator or run longer than 40 characters, so the rule still
    applies everywhere the borrowed-coverage shape actually occurs.

    A surface whose own distinguishing word appears in the surrounding phrase
    (``Order of the Deep`` -> ``Order of the Deep Acolyte``) keeps its recall,
    as does a short typed abbreviation (``Rejuv``) and any multi-probe match.
    """
    if _reads_as_typed_query(text):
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
    surface_content = _latin_content_words(surface)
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
        token.casefold()
        for token, _start, _end in phrase_tokens
        if _is_capitalized_latin_word(token)
    } - matched_words
    return not (phrase_words & unmatched_content)


def _evaluate_tier_admission(
    text: str,
    candidate: DomainKnowledgeCandidate,
    *,
    has_domain_context: bool,
    uncovered_spans: list[tuple[int, int]],
    norm_index: NormalizedTextIndex,
    occupied: list[tuple[int, int]],
    corpus_size: int | None,
) -> Literal["admit", "homograph", "evidence"]:
    """Evaluate per-tier cross-query admission thresholds for one candidate."""
    tier: EvidenceTier = (
        "dense_semantic"
        if candidate.retrieval_channel == "dense_semantic"
        else candidate.evidence_tier
    )

    if tier in ("exact_surface", "exact_alias"):
        needs_context = candidate.requires_domain_context or is_homograph_risk_surface(
            candidate.source_surface
        )
        if needs_context:
            # Single-character resonator names already vetted by cjk_span's strict
            # name-grammar classifier (e.g. 欢迎椿来到, 心大人) remain admissible.
            if (
                is_single_cjk_char(candidate.source_surface)
                and candidate.entity_type == "resonator"
                and _has_uncovered_name_mention_single_cjk(
                    text,
                    norm_index,
                    candidate.source_surface,
                    occupied,
                    spans=uncovered_spans,
                )
            ):
                return "admit"
            if has_domain_context or candidate.graph_anchor_count >= 1:
                return "admit"
            return "homograph"
        return "admit"

    if tier == "partial_surface":
        surf = candidate.source_surface.strip()
        is_cjk_match = has_cjk(surf) or any(
            has_cjk(text[s:e])
            for s, e in uncovered_spans
            if 0 <= s < e <= len(text)
        )
        min_chars = (
            PARTIAL_SURFACE_MIN_CJK_CHARS
            if is_cjk_match
            else PARTIAL_SURFACE_MIN_LATIN_CHARS
        )
        if candidate.matched_char_len < min_chars:
            return "evidence"
        min_cov = (
            PARTIAL_SURFACE_MIN_COVERAGE_WITH_ANCHOR
            if candidate.graph_anchor_count >= 1
            else PARTIAL_SURFACE_MIN_COVERAGE
        )
        if float(candidate.surface_coverage) < min_cov:
            return "evidence"
        if candidate.matched_probe_count <= 0:
            return "evidence"
        # One ordinary word borrowed from a longer official title carries none of
        # the title's own distinguishing words (``Heart`` inside
        # ``Simulacrum of the Heart`` against ``Qin Heart`` / ``Heart Realm`` /
        # ``Heartpour``). Domain context in the surrounding announcement prose
        # says nothing about that entity, so the match shape alone decides.
        if _is_isolated_single_token_partial_mismatch(text, candidate, uncovered_spans):
            return "evidence"
        # An everyday word that matched only as one token of a multi-word
        # official title ("Discord" in "Tacet Discord", "Remove" -> "Removed")
        # carries the same everyday sense as the bare surface, so it needs
        # domain context or a 1-hop graph anchor exactly like the curated
        # whole-word homographs. Every matched fragment has to be such a word:
        # a genuine multi-word partial title ("Order of the Deep" -> "Order of
        # the Deep Acolyte") also carries a single-token probe for its everyday
        # word, and only the wording of the whole match separates the two.
        if not has_domain_context and candidate.graph_anchor_count < 1:
            matched_fragments = [
                text[s:e] for s, e in uncovered_spans if 0 <= s < e <= len(text)
            ]
            if matched_fragments and all(
                _is_everyday_latin_fragment(fragment)
                for fragment in matched_fragments
            ):
                return "homograph"
        # Lowercase Latin partial hits against a capitalized official title
        # (e.g. "final" -> "Final Act", "bank"+"street" -> "Bank Street")
        # require either a 1-hop graph anchor or domain context plus strong
        # multi-probe / long-token lexical specificity.
        if (
            not is_cjk_match
            and any(ch.isupper() for ch in surf)
            and uncovered_spans
            and _spans_are_all_lowercase_latin(text, uncovered_spans)
        ):
            if candidate.graph_anchor_count >= 1:
                return "admit"
            if not has_domain_context:
                return "evidence"
            if (
                candidate.matched_probe_count <= 1
                and candidate.matched_char_len
                < PARTIAL_SURFACE_LOWERCASE_SOLO_MIN_CHARS
            ):
                return "evidence"
        return "admit"

    if tier == "gloss":
        bm25_ceiling = _effective_gloss_bm25_ceiling(corpus_size)
        is_cjk_gloss = any(
            has_cjk(text[s:e])
            for s, e in uncovered_spans
            if 0 <= s < e <= len(text)
        ) or (not uncovered_spans and has_cjk(text))
        min_chars = GLOSS_MIN_CJK_CHARS if is_cjk_gloss else GLOSS_MIN_LATIN_CHARS
        if candidate.matched_probe_count < GLOSS_MIN_PROBE_COUNT:
            return "evidence"
        if candidate.matched_char_len < min_chars:
            return "evidence"
        bm25_ok = (
            candidate.raw_bm25 is None
            or float(candidate.raw_bm25) <= bm25_ceiling
        )
        if not (bm25_ok or candidate.graph_anchor_count >= 1):
            return "evidence"
        # The gloss column is shared lore prose, so any sentence that names a
        # game concept can legitimately reach an entity it did not name ("nebula
        # observatory" -> a celestial-observatory chronicle). That recall stays.
        # What makes a hit a homograph instead is the query carrying an everyday
        # word that is itself a KB surface: "Discord" is both a chat app and a
        # Wuthering Waves concept, so the sentence matches Calcharo's "summon a
        # special Tacet Discord" and Tacet Discord's own gloss without the user
        # meaning the game at all. Such a query is explanation, not evidence of
        # intent, unless context or a 1-hop anchor says otherwise.
        #
        # Judge the matched spans rather than the whole sentence: an unrelated
        # everyday word elsewhere in a neutral question ("Which team operates
        # the nebula observatory?" contains "team") says nothing about this
        # hit. Only when no span survived does the whole text decide.
        if not has_domain_context and candidate.graph_anchor_count < 1:
            matched_fragments = [
                text[s:e] for s, e in uncovered_spans if 0 <= s < e <= len(text)
            ]
            if matched_fragments:
                ambiguous = any(
                    _has_everyday_latin_token(fragment)
                    for fragment in matched_fragments
                )
            else:
                ambiguous = _has_everyday_latin_token(text)
            if ambiguous:
                return "homograph"
        return "admit"

    # Tier D ("graph_neighbor") and "dense_semantic" pass directly after
    # upstream lock/single-char/lowercase checks.
    return "admit"


def evaluate_knowledge_admission(
    text: str,
    candidates: Iterable[DomainKnowledgeCandidate],
    *,
    locked_surfaces: Collection[str] = (),
    reference_surfaces: Collection[str] = (),
    categories: Collection[str] | None = None,
    max_candidates: int = DEFAULT_MAX_CANDIDATES,
    max_scalars: int = DEFAULT_MAX_SCALARS,
    corpus_size: int | None = None,
) -> KnowledgeAdmissionResult:
    """Unified cross-query evidence admission, homograph suppression, and abstention gate.

    Shared by both standalone ``/v1/knowledge/query`` retrieval and translation
    prompt preparation so both paths make identical admission decisions.
    """
    if not text or max_candidates <= 0 or max_scalars <= 0:
        return KnowledgeAdmissionResult(
            candidates=(), abstained=True, decision_reason="no_candidates"
        )
    allowed_categories: frozenset[str] | None = (
        frozenset(categories) if categories is not None else None
    )
    if allowed_categories is not None and not allowed_categories:
        return KnowledgeAdmissionResult(
            candidates=(), abstained=True, decision_reason="no_candidates"
        )

    raw_candidates = list(candidates)
    if not raw_candidates:
        return KnowledgeAdmissionResult(
            candidates=(), abstained=True, decision_reason="no_candidates"
        )

    category_candidates = [
        item
        for item in raw_candidates
        if allowed_categories is None or item.entity_type in allowed_categories
    ]
    if not category_candidates:
        return KnowledgeAdmissionResult(
            candidates=(), abstained=True, decision_reason="no_candidates"
        )

    norm_index = build_normalized_index(text)
    blocked_surfaces = tuple(s for s in (*locked_surfaces, *reference_surfaces) if s)
    blocked_norm = {
        norm for surface in blocked_surfaces if (norm := normalize_text(surface))
    }
    occupied = _occupied_spans(text, norm_index, blocked_surfaces)

    domain_context = has_query_domain_context(
        text,
        raw_candidates,
        locked_surfaces=locked_surfaces,
        reference_surfaces=reference_surfaces,
    )

    ordered = sorted(
        category_candidates,
        key=lambda item: (
            -float(item.score),
            _TRUST_TIER_PRIORITY[item.trust_tier],
            item.entity_id,
            item.source_surface,
        ),
    )

    selected: list[DomainKnowledgeCandidate] = []
    seen_entities: set[str] = set()
    seen_pairs: set[tuple[str, str]] = set()
    used_scalars = 0
    rejected_homograph = False
    rejected_non_homograph_exact = False

    for candidate in ordered:
        if len(selected) >= max_candidates or used_scalars >= max_scalars:
            break
        if candidate.entity_id in seen_entities:
            continue

        is_exact_tier = candidate.evidence_tier in ("exact_surface", "exact_alias")
        surface_norm = normalize_text(candidate.source_surface)
        zh_norm = normalize_text(candidate.zh)
        en_norm = normalize_text(candidate.en)
        if (
            (surface_norm and surface_norm in blocked_norm)
            or (zh_norm and zh_norm in blocked_norm)
            or (en_norm and en_norm in blocked_norm)
        ):
            if is_exact_tier and not (
                candidate.requires_domain_context
                or is_homograph_risk_surface(candidate.source_surface)
            ):
                rejected_non_homograph_exact = True
            continue

        uncovered_spans: list[tuple[int, int]] = []
        if candidate.matched_source_spans:
            text_len = len(text)
            valid_spans = [
                (start, end)
                for start, end in candidate.matched_source_spans
                if 0 <= start < end <= text_len
            ]
            if not valid_spans:
                continue
            uncovered_spans = [
                span
                for span in valid_spans
                if not _is_span_covered(span, occupied)
            ]
            if not uncovered_spans:
                if is_exact_tier and not (
                    candidate.requires_domain_context
                    or is_homograph_risk_surface(candidate.source_surface)
                ):
                    rejected_non_homograph_exact = True
                continue
            if is_single_cjk_char(candidate.source_surface):
                if not any(
                    end - start == 1
                    and text[start:end] == candidate.source_surface
                    and classify_single_character_mention(text, start, end)
                    != SINGLE_CHAR_ORDINARY_WORD
                    for start, end in uncovered_spans
                ):
                    rejected_homograph = True
                    continue
            elif is_single_cjk_char(candidate.zh):
                surface_matched_in_spans = bool(surface_norm) and any(
                    (span_norm := normalize_text(text[start:end]))
                    and (span_norm in surface_norm or surface_norm in span_norm)
                    for start, end in uncovered_spans
                )
                if not surface_matched_in_spans and not _has_uncovered_non_ordinary_single_cjk(
                    text, norm_index, candidate.zh, occupied
                ):
                    rejected_homograph = True
                    continue
            if is_rejected_lowercase_single_latin_candidate(
                text,
                candidate,
                uncovered_spans=uncovered_spans,
                index=norm_index,
                occupied=occupied,
            ):
                rejected_homograph = True
                continue
        else:
            surface_occs = find_normalized_spans(norm_index, candidate.source_surface)
            uncovered_surface_occs = [
                span for span in surface_occs if not _is_span_covered(span, occupied)
            ]
            uncovered_spans = uncovered_surface_occs
            if surface_occs and not uncovered_surface_occs:
                if is_exact_tier and not (
                    candidate.requires_domain_context
                    or is_homograph_risk_surface(candidate.source_surface)
                ):
                    rejected_non_homograph_exact = True
                continue
            if not surface_occs and occupied:
                if _is_entire_index_covered(norm_index, occupied):
                    if is_exact_tier and not (
                        candidate.requires_domain_context
                        or is_homograph_risk_surface(candidate.source_surface)
                    ):
                        rejected_non_homograph_exact = True
                    continue
                partial_spans = _candidate_partial_match_spans(norm_index, candidate)
                if partial_spans and all(
                    _is_span_covered(span, occupied) for span in partial_spans
                ):
                    continue

            if is_single_cjk_char(candidate.source_surface):
                if not _has_uncovered_non_ordinary_single_cjk(
                    text, norm_index, candidate.source_surface, occupied
                ):
                    rejected_homograph = True
                    continue
            elif is_single_cjk_char(candidate.zh):
                surface_directly_matched = bool(uncovered_surface_occs) or (
                    len(norm_index.norm_text) >= 3
                    and bool(surface_norm)
                    and norm_index.norm_text in surface_norm
                )
                if not surface_directly_matched and not _has_uncovered_non_ordinary_single_cjk(
                    text, norm_index, candidate.zh, occupied
                ):
                    rejected_homograph = True
                    continue
            if is_rejected_lowercase_single_latin_candidate(
                text,
                candidate,
                uncovered_spans=uncovered_surface_occs,
                index=norm_index,
                occupied=occupied,
            ):
                rejected_homograph = True
                continue

        tier_verdict = _evaluate_tier_admission(
            text,
            candidate,
            has_domain_context=domain_context,
            uncovered_spans=uncovered_spans,
            norm_index=norm_index,
            occupied=occupied,
            corpus_size=corpus_size,
        )
        if tier_verdict == "homograph":
            rejected_homograph = True
            continue
        if tier_verdict == "evidence":
            continue

        pair_key = (zh_norm, en_norm)
        if pair_key in seen_pairs:
            continue

        base_cost = (
            len(candidate.source_surface) + len(candidate.zh) + len(candidate.en)
        )
        full_cost = base_cost + len(candidate.context_gloss)
        remaining = max_scalars - used_scalars
        if base_cost > remaining:
            if is_exact_tier:
                rejected_non_homograph_exact = True
            continue
        if full_cost > remaining:
            allowed_gloss = remaining - base_cost
            trimmed_gloss = (
                candidate.context_gloss[:allowed_gloss].rstrip()
                if allowed_gloss > 0
                else ""
            )
            candidate = replace(candidate, context_gloss=trimmed_gloss)
            full_cost = base_cost + len(candidate.context_gloss)

        selected.append(candidate)
        seen_entities.add(candidate.entity_id)
        seen_pairs.add(pair_key)
        used_scalars += full_cost

    if selected:
        return KnowledgeAdmissionResult(
            candidates=tuple(selected),
            abstained=False,
            decision_reason="matched",
        )
    if rejected_homograph and not rejected_non_homograph_exact:
        return KnowledgeAdmissionResult(
            candidates=(),
            abstained=True,
            decision_reason="homograph_suppressed",
        )
    return KnowledgeAdmissionResult(
        candidates=(),
        abstained=True,
        decision_reason="below_evidence_threshold",
    )


def select_domain_knowledge_candidates(
    text: str,
    candidates: Iterable[DomainKnowledgeCandidate],
    *,
    locked_surfaces: Collection[str] = (),
    reference_surfaces: Collection[str] = (),
    categories: Collection[str] | None = None,
    max_candidates: int = DEFAULT_MAX_CANDIDATES,
    max_scalars: int = DEFAULT_MAX_SCALARS,
) -> tuple[DomainKnowledgeCandidate, ...]:
    """Filter and budget-truncate domain knowledge candidates deterministically.

    Delegates directly to :func:`evaluate_knowledge_admission` so standalone
    knowledge queries and prompt preparation share one admission gate.
    """
    return evaluate_knowledge_admission(
        text,
        candidates,
        locked_surfaces=locked_surfaces,
        reference_surfaces=reference_surfaces,
        categories=categories,
        max_candidates=max_candidates,
        max_scalars=max_scalars,
    ).candidates


def prepare_prompt_domain_knowledge_candidates(
    text: str,
    candidates: Iterable[object],
    *,
    locked_surfaces: Collection[str] = (),
    reference_surfaces: Collection[str] = (),
    max_candidates: int = DEFAULT_MAX_CANDIDATES,
    max_scalars: int = DEFAULT_MAX_SCALARS,
) -> tuple[DomainKnowledgeCandidate, ...]:
    """Secondary render-time gate enforcing ``lock_eligible is False``, lock isolation, and caps.

    Used at prompt construction time so callers passing ``DomainKnowledgeCandidate``
    entries directly via ``TranslationContext`` or ``TranslationPlan`` can never
    bypass type checks, ``lock_eligible is False``, lock/reference collision checks,
    single-character ordinary-word gating, evidence-tier thresholds, or scalar budgets.
    """
    valid: list[DomainKnowledgeCandidate] = []
    for item in candidates:
        if not isinstance(item, DomainKnowledgeCandidate):
            continue
        if item.lock_eligible is not False:
            continue
        valid.append(item)
    if not valid or max_candidates <= 0 or max_scalars <= 0:
        return ()

    if text:
        return evaluate_knowledge_admission(
            text,
            valid,
            locked_surfaces=locked_surfaces,
            reference_surfaces=reference_surfaces,
            max_candidates=max_candidates,
            max_scalars=max_scalars,
        ).candidates

    # Fallback when rendered without segment text: still enforce lock/reference
    # collision checks, deduplication, and strict scalar/count budgets.
    blocked_norm = {
        norm
        for surface in (*locked_surfaces, *reference_surfaces)
        if surface and (norm := normalize_text(surface))
    }
    ordered = sorted(
        valid,
        key=lambda item: (
            -float(item.score),
            _TRUST_TIER_PRIORITY[item.trust_tier],
            item.entity_id,
            item.source_surface,
        ),
    )
    selected: list[DomainKnowledgeCandidate] = []
    seen_entities: set[str] = set()
    seen_pairs: set[tuple[str, str]] = set()
    used_scalars = 0
    for candidate in ordered:
        if len(selected) >= max_candidates or used_scalars >= max_scalars:
            break
        if candidate.entity_id in seen_entities:
            continue
        if is_rejected_lowercase_single_latin_candidate("", candidate):
            continue
        surface_norm = normalize_text(candidate.source_surface)
        zh_norm = normalize_text(candidate.zh)
        en_norm = normalize_text(candidate.en)
        if (
            (surface_norm and surface_norm in blocked_norm)
            or (zh_norm and zh_norm in blocked_norm)
            or (en_norm and en_norm in blocked_norm)
        ):
            continue
        pair_key = (zh_norm, en_norm)
        if pair_key in seen_pairs:
            continue
        base_cost = (
            len(candidate.source_surface) + len(candidate.zh) + len(candidate.en)
        )
        full_cost = base_cost + len(candidate.context_gloss)
        remaining = max_scalars - used_scalars
        if base_cost > remaining:
            continue
        if full_cost > remaining:
            allowed_gloss = remaining - base_cost
            trimmed_gloss = (
                candidate.context_gloss[:allowed_gloss].rstrip()
                if allowed_gloss > 0
                else ""
            )
            candidate = replace(candidate, context_gloss=trimmed_gloss)
            full_cost = base_cost + len(candidate.context_gloss)
        selected.append(candidate)
        seen_entities.add(candidate.entity_id)
        seen_pairs.add(pair_key)
        used_scalars += full_cost
    return tuple(selected)
