"""Dictionary-backed pair review on submitted Unicode scalar coordinates.

This module is domain core. It reads the terminology database through
``TermService`` and must not import ``sentence`` or construct a translator.
Offsets are counted on the submitted source/target strings (Unicode scalars,
half-open), never on ``prepare_text`` output.
"""

from __future__ import annotations

import bisect
import hashlib
import json
import logging
import threading
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from .cjk_span import (
    MATCHER_REVISION,
    SINGLE_CHAR_AMBIGUOUS_MENTION,
    classify_single_character_mention,
    crosses_cjk_word_boundary,
    native_lexicon_gate,
    single_character_compound_at,
)
from .constants import (
    CATEGORY_ORDER,
    FREE_TEXT_LOCK_EXCLUSIONS_KEY,
    FREE_TEXT_LOCK_ZH_EXCLUSIONS_KEY,
)
from .english_plural import number_variants, plural_forms
from .exclusion_metadata import (
    parse_free_text_lock_exclusions,
    parse_free_text_zh_lock_exclusions,
)
from .lookup import (
    ReviewSnapshot,
    TermService,
    derived_reference_only_sources,
    dictionary_revision,
    zh_hant_source_records,
)
from .models import TermEntry
from .name_boundary import NameBoundary
from .native_kernel import build_review_scanner
from .single_char_context import (
    ContextEntity,
    RequestContextIndex,
    evaluate_ambiguous_mention,
)
from .structural_checks import regrouped_answer_paragraph_ranges
from .term_classification import generic_speaker_label_sources
from .term_matching import (
    admissible_nfkc_spellings,
    exact_lockable_source_records,
    spelling_candidates,
)
from .text_spans import (
    WHITESPACE as WHITESPACE,
    paragraph_ranges as paragraph_ranges,
    review_sentence_ranges_v2 as _review_sentence_ranges_v2,
    segment_core as segment_core,
    sentence_ranges as _sentence_ranges,
    sentence_ranges_v2 as sentence_ranges_v2,
)

LOGGER = logging.getLogger(__name__)

RULE_VERSION = "review-v1"
RULE_VERSION_V2 = "review-v2"
RULE_TERM_PAIR = "review.term_pair"
RULE_SENTENCE_MEANING = "review.sentence_meaning"
MAX_SIDE_SCALARS = 2000
MAX_ALIGNMENTS = 64
CHOICE_OFFICIAL_PAIR = "official_pair"
CHOICE_NOT_A_TERM = "not_a_term"
VERDICT_VERIFIED = "verified_constraint"
VERDICT_CONFLICT = "confirmed_conflict"
VERDICT_NEEDS_REVIEW = "needs_review"
VERDICT_NOT_EVALUATED = "not_evaluated"
# Why review-v2 left a mention unassessed. The default HTTP projection does
# not carry it, because both clients reject unknown finding keys; it appears on
# the wire only when the request enables the ``reason-v1``
# ``X-WuwaTerm-Review-Features`` capability, and is omitted otherwise.
REASON_NOT_A_TERM = "not_a_term"
REASON_ORDINARY_WORD = "ordinary_word"
REASON_NO_TARGET_REGION = "no_target_region"
REASON_FOUND_OUTSIDE_REGION = "found_outside_region"
REASON_AMBIGUOUS_REPEAT = "ambiguous_repeat"
# A one-character resonator name the classifier could not settle
# (``ambiguous_mention``) whose request-local evidence met the
# ``single_char_context`` threshold. review-v2 reports it only when the caller
# asks for ``ambiguous-mention-v1``; it is never judged unless the caller
# resolves it, so it can never become a verified constraint or a conflict on
# its own.
REASON_AMBIGUOUS_MENTION = "ambiguous_mention"
_SURROGATE_MIN = "\ud800"
_SURROGATE_MAX = "\udfff"

# Categories whose English form is a proper name. A translation spells such a
# name in its plural or not at all; accepting a reversed singular would make the
# name answer to an unrelated word (Mars / Mar, Wishes / Wish).
_PLURAL_ONLY_CATEGORIES = frozenset({"resonator", "speaker"})


class ReviewRequestError(ValueError):
    """Input the review engine refuses. ``code`` is an application error code."""

    def __init__(self, code: str, message: str = "") -> None:
        self.code = code
        self.message = message or code
        super().__init__(self.message)


@dataclass(frozen=True)
class ReviewResolution:
    mention_id: str
    choice: str
    zh: str | None = None
    en: str | None = None
    candidate_id: str | None = None


@dataclass(frozen=True)
class ReviewSpan:
    start: int
    end: int
    text: str


@dataclass(frozen=True)
class ReviewSource:
    source_file: str
    source_id: str


@dataclass(frozen=True)
class ReviewCandidate:
    zh: str
    en: str
    category: str
    sources: tuple[ReviewSource, ...]
    candidate_id: str | None = None


@dataclass(frozen=True)
class ReviewFinding:
    id: str
    verdict: str
    rule_id: str
    source_span: ReviewSpan
    target_span: ReviewSpan | None
    candidates: tuple[ReviewCandidate, ...]
    candidates_truncated: bool = False
    reason: str | None = None


@dataclass(frozen=True)
class ReviewDictionary:
    schema_version: str | None
    source_commit: str | None
    term_count: int
    revision: str | None = None


@dataclass(frozen=True)
class ReviewCoverage:
    evaluated: int
    not_evaluated: int
    rules: tuple[str, ...]


@dataclass(frozen=True)
class ReviewReport:
    source_revision: str
    target_revision: str
    rule_version: str
    dictionary: ReviewDictionary
    coverage: ReviewCoverage
    findings: tuple[ReviewFinding, ...]
    truncated: bool = False
    matcher_revision: str | None = None


@dataclass(frozen=True)
class _TermSpan:
    start: int
    end: int
    source: str
    order: int


@dataclass(frozen=True)
class ReviewAlignment:
    source: ReviewSpan
    target: ReviewSpan | None


@dataclass(frozen=True)
class ReviewResolutionContext:
    source_revision: str
    rule_version: str
    dictionary_revision: str
    matcher_revision: str | None = None


def mention_id(start: int, end: int, text: str) -> str:
    return f"{start}:{end}:{text}"


def _span_mention_id(source: str, start: int, end: int) -> str:
    """review-v2 mention id of the source span the report shows.

    A plural mention keeps its dictionary surface for candidates, but the
    span it was read from is the inflected word. Clients rebuild a mention id
    from ``source_span`` before submitting a resolution, so the id must be
    that span, never the surface: an exact span is unchanged, a plural span
    carries the inflected word the client sees.
    """
    return mention_id(start, end, source[start:end])


def text_revision(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _has_isolated_surrogate(text: str) -> bool:
    return any(_SURROGATE_MIN <= char <= _SURROGATE_MAX for char in text)


def _is_ascii_word_char(char: str) -> bool:
    return char.isascii() and char.isalnum()


def _ascii_word_boundaries_ok(text: str, start: int, end: int, source: str) -> bool:
    if not source:
        return False
    if (
        _is_ascii_word_char(source[0])
        and start > 0
        and _is_ascii_word_char(text[start - 1])
    ):
        return False
    if (
        _is_ascii_word_char(source[-1])
        and end < len(text)
        and _is_ascii_word_char(text[end])
    ):
        return False
    return True


def _source_priority(entry: TermEntry) -> int:
    if entry.source_id.startswith("OccupationConfig_") and entry.source_id.endswith(
        "_Name"
    ):
        return 0
    if "RoleInfo" in entry.source_file:
        return 1
    if entry.category == "speaker":
        return 8
    return 5


def _validate_side(name: str, text: object) -> str:
    if not isinstance(text, str) or text == "":
        raise ReviewRequestError(
            "invalid_request", f"{name} must be a non-empty string"
        )
    if _has_isolated_surrogate(text):
        raise ReviewRequestError(
            "invalid_request", f"{name} contains an isolated surrogate"
        )
    if len(text) > MAX_SIDE_SCALARS:
        raise ReviewRequestError(
            "input_too_long", f"{name} exceeds {MAX_SIDE_SCALARS} Unicode scalars"
        )
    return text


def _validate_direction(direction: object) -> str:
    if direction not in {"en", "zh"}:
        raise ReviewRequestError("invalid_request", "direction must be en or zh")
    return direction


def _validate_resolution_dict(
    item: dict[object, object], official_keys: set[str]
) -> tuple[str, str]:
    mention_id_value = item.get("mention_id")
    choice = item.get("choice")
    if not isinstance(mention_id_value, str) or not mention_id_value:
        raise ReviewRequestError("invalid_request", "resolution mention_id is required")
    if choice not in {CHOICE_OFFICIAL_PAIR, CHOICE_NOT_A_TERM}:
        raise ReviewRequestError("invalid_request", "resolution choice is not valid")
    allowed = official_keys if choice == CHOICE_OFFICIAL_PAIR else {"mention_id", "choice"}
    if set(item) != allowed:
        raise ReviewRequestError("invalid_request", "resolution keys are not valid")
    return mention_id_value, choice


def _coerce_resolution(item: object) -> ReviewResolution:
    if isinstance(item, ReviewResolution):
        if not item.mention_id:
            raise ReviewRequestError("invalid_request", "resolution mention_id is required")
        if item.choice not in {CHOICE_OFFICIAL_PAIR, CHOICE_NOT_A_TERM}:
            raise ReviewRequestError("invalid_request", "resolution choice is not valid")
        if item.choice == CHOICE_OFFICIAL_PAIR and (not item.zh or not item.en):
            raise ReviewRequestError("invalid_request", "official_pair requires zh and en")
        return item
    if not isinstance(item, dict):
        raise ReviewRequestError("invalid_request", "resolution is not valid")
    mention_id_value, choice = _validate_resolution_dict(
        item, {"mention_id", "choice", "zh", "en"}
    )
    zh = item.get("zh") if choice == CHOICE_OFFICIAL_PAIR else None
    en = item.get("en") if choice == CHOICE_OFFICIAL_PAIR else None
    if choice == CHOICE_OFFICIAL_PAIR and (
        not isinstance(zh, str) or not zh or not isinstance(en, str) or not en
    ):
        raise ReviewRequestError("invalid_request", "official_pair requires zh and en")
    return ReviewResolution(mention_id=mention_id_value, choice=choice, zh=zh, en=en)


def _coerce_resolution_v2(item: object) -> ReviewResolution:
    if not isinstance(item, dict):
        raise ReviewRequestError("invalid_request", "resolution is not valid")
    mention_id_value, choice = _validate_resolution_dict(
        item, {"mention_id", "choice", "candidate_id"}
    )
    candidate_id = item.get("candidate_id") if choice == CHOICE_OFFICIAL_PAIR else None
    if choice == CHOICE_OFFICIAL_PAIR and (
        not isinstance(candidate_id, str) or not candidate_id
    ):
        raise ReviewRequestError("invalid_request", "official_pair requires candidate_id")
    return ReviewResolution(
        mention_id=mention_id_value, choice=choice, candidate_id=candidate_id
    )


def _coerce_resolution_context(item: object) -> ReviewResolutionContext:
    base = {"source_revision", "rule_version", "dictionary_revision"}
    if not isinstance(item, dict) or set(item) not in (base, base | {"matcher_revision"}):
        raise ReviewRequestError("invalid_request", "resolution_context is not valid")
    matcher = item.get("matcher_revision")
    if "matcher_revision" in item and (not isinstance(matcher, str) or not matcher):
        raise ReviewRequestError("invalid_request", "resolution_context is not valid")
    values = tuple(item[key] for key in ("source_revision", "rule_version", "dictionary_revision"))
    if any(not isinstance(val, str) or not val for val in values):
        raise ReviewRequestError("invalid_request", "resolution_context is not valid")
    return ReviewResolutionContext(
        source_revision=values[0],
        rule_version=values[1],
        dictionary_revision=values[2],
        matcher_revision=matcher if isinstance(matcher, str) else None,
    )


def _canonical_json(value: object) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
    ).encode("utf-8")


_dictionary_revision = dictionary_revision


def _candidate_id(
    zh: str,
    en: str,
    category: str,
    sources: Sequence[ReviewSource],
) -> str:
    provenance = sorted((source.source_file, source.source_id) for source in sources)
    return hashlib.sha256(
        _canonical_json(("wuwaterm-review-candidate-v1", zh, en, category, provenance))
    ).hexdigest()


_REVIEW_AC_EXACT = 0
_REVIEW_AC_PLURAL = 1
_REVIEW_AC_NFKC = 2


class _TargetSurfaceLookup:
    """Precomputed first-char/length tables for O(|target|) dictionary span lookup."""

    __slots__ = ("surfaces", "exact_lengths", "compounds", "folded_lengths")

    def __init__(
        self,
        surfaces: frozenset[str],
        exact_lengths: dict[str, tuple[int, ...]],
        compounds: dict[str, tuple[str, ...]],
        folded_lengths: dict[str, tuple[int, ...]],
    ) -> None:
        self.surfaces = surfaces
        self.exact_lengths = exact_lengths
        self.compounds = compounds
        self.folded_lengths = folded_lengths

    @classmethod
    def build(cls, raw_surfaces: Iterable[str]) -> _TargetSurfaceLookup:
        surfaces = frozenset(
            surface
            for surface in raw_surfaces
            if len(surface) >= 2 and "\n" not in surface
        )
        exact_sets: dict[str, set[int]] = {}
        compound_lists: dict[str, list[str]] = {}
        folded_sets: dict[str, set[int]] = {}
        for surface in surfaces:
            exact_sets.setdefault(surface[0], set()).add(len(surface))
            if " " in surface:
                folded = surface.lower()
                compound_lists.setdefault(folded, []).append(surface)
                folded_sets.setdefault(folded[0], set()).add(len(folded))
        return cls(
            surfaces=surfaces,
            exact_lengths={ch: tuple(lens) for ch, lens in exact_sets.items()},
            compounds={k: tuple(v) for k, v in compound_lists.items()},
            folded_lengths={ch: tuple(lens) for ch, lens in folded_sets.items()},
        )

    def find_spans(
        self,
        target: str,
        excluded: frozenset[str] | set[str],
    ) -> frozenset[tuple[int, int]]:
        if not self.surfaces or not target:
            return frozenset()
        surfaces = self.surfaces
        exact_lengths = self.exact_lengths
        compounds = self.compounds
        folded_lengths = self.folded_lengths
        limit = len(target)
        found: set[tuple[int, int]] = set()
        for start in range(limit):
            char = target[start]
            lens = exact_lengths.get(char)
            if lens is not None:
                for size in lens:
                    end = start + size
                    if end > limit:
                        continue
                    candidate = target[start:end]
                    if (
                        candidate in surfaces
                        and candidate not in excluded
                        and _ascii_word_boundaries_ok(target, start, end, candidate)
                    ):
                        found.add((start, end))
            if folded_lengths:
                flens = folded_lengths.get(char.lower())
                if flens is not None:
                    for size in flens:
                        end = start + size
                        if end > limit:
                            continue
                        candidate = target[start:end]
                        if " " not in candidate:
                            continue
                        originals = compounds.get(candidate.lower())
                        if originals is None:
                            continue
                        if any(
                            orig not in excluded for orig in originals
                        ) and _ascii_word_boundaries_ok(
                            target, start, end, candidate
                        ):
                            found.add((start, end))
        return frozenset(found)


def _zh_hant_variant_forms(
    owners_by_surface: Mapping[str, tuple[TermEntry, ...]],
    exact_surfaces: frozenset[str],
) -> dict[tuple[str, str], tuple[str, ...]]:
    """Canonical ``(zh, en)`` pair -> native ``zh-Hant`` spellings that mean it.

    Attribution follows translation locking: a Hant surface belongs to every
    term row that carries it. It is offered as a variant only when all its
    owners share one concrete canonical pair, so a surface that also means
    another sense with the same simplified writing never verifies either one.
    A surface an exact term row already owns keeps that row's attribution and
    is not re-read as another pair's alias. Surfaces are sorted so occurrence
    order stays deterministic.
    """
    grouped: dict[tuple[str, str], set[str]] = {}
    for surface, owners in owners_by_surface.items():
        if surface in exact_surfaces:
            continue
        pairs = {(owner.zh, owner.en) for owner in owners}
        if len(pairs) != 1:
            continue
        grouped.setdefault(next(iter(pairs)), set()).add(surface)
    return {pair: tuple(sorted(surfaces)) for pair, surfaces in grouped.items()}


def _build_review_patterns(
    surfaces: Mapping[str, Sequence[TermEntry]],
    nfkc_spellings: frozenset[str],
) -> tuple[
    list[tuple[str, int, int, str, int]],
    list[tuple[int, str, str]],
]:
    patterns: list[tuple[str, int, int, str, int]] = []
    single_char: list[tuple[int, str, str]] = []
    for order, (surface, surface_entries) in enumerate(surfaces.items()):
        if len(surface) != 1:
            one_char_mode = 0
        else:
            winner = _winning_entry(surface_entries)
            is_single_char_resonator = (
                surface == winner.zh
                and winner.category == "resonator"
                and _is_cjk_character(surface)
            )
            one_char_mode = 1 if is_single_char_resonator else 2
            if is_single_char_resonator:
                single_char.append((order, surface, winner.en))
        patterns.append((surface, _REVIEW_AC_EXACT, order, surface, one_char_mode))
        for spelling in spelling_candidates(surface):
            if spelling not in nfkc_spellings:
                continue
            patterns.append(
                (spelling, _REVIEW_AC_NFKC, order, surface, one_char_mode)
            )
        if any(entry.en == surface for entry in surface_entries):
            for inflected in plural_forms(surface):
                patterns.append(
                    (inflected, _REVIEW_AC_PLURAL, order, surface, one_char_mode)
                )
    return patterns, single_char


class _ReviewIndex:
    """Immutable cached review surface index backed by Rust ``ReviewScanner``."""

    __slots__ = (
        "surfaces",
        "reference_only_sources",
        "single_char_resonators",
        "target_lookup_en",
        "target_lookup_zh",
        "zh_hant_owners",
        "zh_hant_variants",
        "zh_hant_by_zh",
        "exact_surfaces",
        "name_boundary",
        "_scanner",
        "_scanner_zh_hant",
        "_hant_scanner_lock",
        "_nfkc_spellings",
        "_has_patterns",
    )

    def __init__(
        self,
        *,
        surfaces: dict[str, list[TermEntry]],
        reference_only_sources: frozenset[str],
        single_char_resonators: tuple[tuple[int, str, str], ...],
        target_lookup_en: _TargetSurfaceLookup,
        target_lookup_zh: _TargetSurfaceLookup,
        zh_hant_owners: Mapping[str, tuple[TermEntry, ...]],
        zh_hant_variants: Mapping[tuple[str, str], tuple[str, ...]],
        zh_hant_by_zh: Mapping[str, tuple[str, ...]],
        exact_surfaces: frozenset[str],
        nfkc_spellings: frozenset[str],
        scanner: Any,
        has_patterns: bool,
        name_boundary: NameBoundary,
    ) -> None:
        self.surfaces = surfaces
        self.reference_only_sources = reference_only_sources
        self.single_char_resonators = single_char_resonators
        self.target_lookup_en = target_lookup_en
        self.target_lookup_zh = target_lookup_zh
        self.zh_hant_owners = zh_hant_owners
        self.zh_hant_variants = zh_hant_variants
        self.zh_hant_by_zh = zh_hant_by_zh
        self.exact_surfaces = exact_surfaces
        self.name_boundary = name_boundary
        self._scanner = scanner
        # Built on the first v2 call that actually has native Hant surfaces:
        # v1 keeps the exact scanner above, and a Hant-free database never
        # pays for a second automaton.
        self._scanner_zh_hant: Any = None
        self._hant_scanner_lock = threading.Lock()
        self._nfkc_spellings = nfkc_spellings
        self._has_patterns = has_patterns

    @classmethod
    def build(
        cls,
        entries: Sequence[TermEntry],
        *,
        reference_only_sources: frozenset[str] | None = None,
        zh_hant_surfaces: Sequence[tuple[int, str, str]] = (),
        name_boundary: NameBoundary | None = None,
    ) -> _ReviewIndex:
        surfaces = _surface_index(entries)
        ref_only = (
            reference_only_sources
            if reference_only_sources is not None
            else derived_reference_only_sources(entries)
        )
        # Every candidate spelling is admitted on its own, by the same rule
        # plain translation uses; review passes no case variants and applies
        # its own per-request exclusions at collection.
        nfkc_spellings = admissible_nfkc_spellings(
            exact_lockable_source_records(entries), [], frozenset()
        )
        patterns, single_char = _build_review_patterns(surfaces, nfkc_spellings)
        scanner = build_review_scanner(patterns, native_lexicon_gate())
        # The same native Hant attribution translation locking uses: one
        # surface per owner row, grouped in exact-index order. The base scanner
        # above stays byte-identical for review-v1; v2 may also scan these
        # surfaces on the source side and read them on the target side.
        zh_hant_owners = zh_hant_source_records(entries, zh_hant_surfaces)
        # _surface_index already drops newline rows and empty sides, so its
        # keys are exactly the exact zh/English surfaces - read before merging.
        exact_surfaces = frozenset(surfaces)
        zh_surfaces = [entry.zh for entry in entries if entry.zh]
        zh_surfaces.extend(zh_hant_owners)
        # The v2 source view adds a Hant surface only when no exact row owns
        # it, exactly like translation locking. Base keys keep their identical
        # candidate lists, so the frozen v1 path reads the same values.
        merged_surfaces = dict(surfaces)
        zh_hant_by_zh: dict[str, list[str]] = {}
        for surface, owners in zh_hant_owners.items():
            for zh in {owner.zh for owner in owners}:
                zh_hant_by_zh.setdefault(zh, []).append(surface)
            if surface not in merged_surfaces:
                merged_surfaces[surface] = list(owners)
        hant_by_zh = {
            zh: tuple(sorted(hant_surfaces))
            for zh, hant_surfaces in zh_hant_by_zh.items()
        }

        return cls(
            surfaces=merged_surfaces,
            reference_only_sources=ref_only,
            single_char_resonators=tuple(single_char),
            target_lookup_en=_TargetSurfaceLookup.build(
                entry.en for entry in entries if entry.en
            ),
            target_lookup_zh=_TargetSurfaceLookup.build(zh_surfaces),
            zh_hant_owners=zh_hant_owners,
            zh_hant_variants=_zh_hant_variant_forms(
                zh_hant_owners, exact_surfaces
            ),
            zh_hant_by_zh=hant_by_zh,
            exact_surfaces=exact_surfaces,
            nfkc_spellings=nfkc_spellings,
            scanner=scanner,
            has_patterns=bool(patterns),
            name_boundary=name_boundary or NameBoundary(entries, zh_hant_surfaces),
        )

    def is_zh_hant_alias(self, surface: str) -> bool:
        """Whether ``surface`` is a Hant-only alias, not an exact dictionary row."""
        return surface in self.zh_hant_owners and surface not in self.exact_surfaces

    def excluded_zh_hant(
        self,
        excluded: Iterable[str],
        *,
        reachable_from: Iterable[str] | None = None,
    ) -> frozenset[str]:
        """Hant surfaces that inherit an excluded simplified owner's policy.

        Mirrors translation locking: a surface an exact term row owns keeps
        that row's policy, and a traditional alias is withheld only when
        every owner is excluded, so one ordinary-word alias cannot withdraw an
        established term.

        ``excluded`` is the complete policy set - a fixed metadata exclusion
        and a user's not-a-term choice must be judged together, because a
        shared alias can have one owner in each. ``reachable_from`` only
        narrows which surfaces are visited (the reverse index of the newly
        excluded forms) without changing that union test.
        """
        excluded_set = frozenset(excluded)
        seeds = (
            excluded_set if reachable_from is None else frozenset(reachable_from)
        )
        found: set[str] = set()
        # Reverse index: only surfaces touching a seed form are read, so a
        # request never walks the whole Hant attribution again.
        for zh in seeds:
            for surface in self.zh_hant_by_zh.get(zh, ()):
                if surface in found or surface in self.exact_surfaces:
                    continue
                owners = self.zh_hant_owners[surface]
                if all(owner.zh in excluded_set for owner in owners):
                    found.add(surface)
        return frozenset(found)

    def _review_scanner(self, include_hant: bool) -> Any:
        """The base scanner, or the Hant-inclusive one built on first use.

        One automaton selects globally, so a long Hant term still occludes a
        shorter simplified one and equal-length overlaps keep the dictionary
        order. v1 never asks for it and a Hant-free database falls back to
        the base scanner unchanged.
        """
        if not include_hant or not self.zh_hant_owners:
            return self._scanner
        scanner = self._scanner_zh_hant
        if scanner is not None:
            return scanner
        with self._hant_scanner_lock:
            if self._scanner_zh_hant is None:
                patterns, _single_char = _build_review_patterns(
                    self.surfaces, self._nfkc_spellings
                )
                self._scanner_zh_hant = build_review_scanner(
                    patterns, native_lexicon_gate()
                )
            return self._scanner_zh_hant

    def collect_mentions(
        self,
        source: str,
        *,
        apply_v2_gates: bool = False,
        allow_plural_inflection: bool = False,
        allow_nfkc_spelling: bool = False,
        excluded_sources: frozenset[str] = frozenset(),
        include_hant: bool = False,
    ) -> list[_TermSpan]:
        if not source or not self._has_patterns:
            return []
        rows = self._review_scanner(include_hant).collect_mentions(
            source,
            apply_v2_gates,
            allow_plural_inflection,
            allow_nfkc_spelling,
            set(excluded_sources) if excluded_sources else None,
        )
        return [
            _TermSpan(
                start=int(start),
                end=int(end),
                source=str(surface),
                order=int(order),
            )
            for start, end, order, surface in rows
            # The translator is not given a name that only cuts a longer one,
            # so review-v2 must not ask the target for it. v1 stays frozen.
            if not apply_v2_gates
            or not self.name_boundary.cuts_longer_name(source, int(start), int(end))
        ]


def _review_index_for(snapshot: ReviewSnapshot) -> _ReviewIndex:
    cache = snapshot.derived_cache
    if cache is None:
        return _ReviewIndex.build(
            snapshot.entries, zh_hant_surfaces=snapshot.zh_hant_surfaces
        )
    cached = cache.review_index
    if isinstance(cached, _ReviewIndex):
        return cached
    with cache.lock:
        cached = cache.review_index
        if isinstance(cached, _ReviewIndex):
            return cached
        ref_only = cache.derived_reference_only
        if ref_only is None:
            ref_only = derived_reference_only_sources(snapshot.entries)
            cache.derived_reference_only = ref_only
        built = _ReviewIndex.build(
            snapshot.entries,
            reference_only_sources=ref_only,
            zh_hant_surfaces=snapshot.zh_hant_surfaces,
            name_boundary=cache.name_boundary,
        )
        cache.name_boundary = built.name_boundary
        cache.review_index = built
        return built


def _compose_matcher_revision(zh_hant_revision: str) -> str:
    """review-v2 matcher basis carrying the snapshot's Hant attribution."""
    return hashlib.sha256(
        _canonical_json(
            ("wuwaterm-review-matcher-v2", MATCHER_REVISION, zh_hant_revision)
        )
    ).hexdigest()


def _review_matcher_revision(snapshot: ReviewSnapshot) -> str:
    """The matcher revision review-v2 reports, validates, and hands to semantic review.

    Without native ``zh-Hant`` rows this is exactly ``MATCHER_REVISION``, so a
    schema-2 or Hant-free schema-3 database keeps every stored resolution
    context valid. With them it is a digest of the lexicon revision and the
    Hant-only attribution revision: a Traditional Chinese change invalidates
    the basis, while Japanese/Korean surfaces never enter it. Computed once
    per dictionary snapshot on its shared derived cache.
    """
    zh_hant_revision = snapshot.zh_hant_revision
    if zh_hant_revision is None:
        return MATCHER_REVISION
    cache = snapshot.derived_cache
    if cache is None:
        return _compose_matcher_revision(zh_hant_revision)
    cached = cache.matcher_revision
    if cached is not None and cached[0] == zh_hant_revision:
        return cached[1]
    with cache.lock:
        cached = cache.matcher_revision
        if cached is None or cached[0] != zh_hant_revision:
            cached = (zh_hant_revision, _compose_matcher_revision(zh_hant_revision))
            cache.matcher_revision = cached
        return cached[1]


def _hant_exclusions_for(
    snapshot: ReviewSnapshot,
    review_index: _ReviewIndex,
    base: frozenset[str],
) -> frozenset[str]:
    """Hant aliases inheriting the request-independent base exclusions.

    The base set comes from snapshot metadata and derived-name sources, so it
    is the same for every request on this snapshot; the expansion is cached
    beside the review index instead of rescanning the Hant attribution twice
    per request.
    """
    cache = snapshot.derived_cache
    if cache is None:
        return review_index.excluded_zh_hant(base)
    cached = cache.hant_exclusions
    if cached is not None and cached[0] == base:
        return cached[1]
    expanded = review_index.excluded_zh_hant(base)
    with cache.lock:
        cache.hant_exclusions = (base, expanded)
    return expanded


def _automatic_term_exclusions_for(snapshot: ReviewSnapshot) -> frozenset[str]:
    # Census exclusions plus every curated generic speaker label: review-v2
    # withholds all twelve, while translation references withhold only the
    # system/interface labels (lookup.build_lockable_snapshot), so a surface
    # is withheld from the prompt and from review together where both agree.
    cache = snapshot.derived_cache
    if cache is None:
        parsed = _automatic_term_exclusions(snapshot.metadata)[0]
        return parsed | generic_speaker_label_sources(snapshot.entries)
    key = (
        snapshot.metadata.get(FREE_TEXT_LOCK_EXCLUSIONS_KEY),
        snapshot.metadata.get(FREE_TEXT_LOCK_ZH_EXCLUSIONS_KEY),
    )
    entry = cache.auto_exclusions_entry
    if entry is not None and entry[0] == key:
        return entry[1]
    parsed, had_invalid = _automatic_term_exclusions(snapshot.metadata)
    result = parsed | generic_speaker_label_sources(snapshot.entries)
    if not had_invalid:
        with cache.lock:
            cache.auto_exclusions_entry = (key, result)
    return result


def _surface_index(
    entries: Sequence[TermEntry],
) -> dict[str, list[TermEntry]]:
    surfaces: dict[str, list[TermEntry]] = {}
    for entry in entries:
        if "\n" in entry.zh or "\n" in entry.en:
            continue
        if entry.zh:
            surfaces.setdefault(entry.zh, []).append(entry)
        if entry.en and entry.en != entry.zh:
            surfaces.setdefault(entry.en, []).append(entry)
    return surfaces


def _automatic_term_exclusions(
    metadata: dict[str, str],
) -> tuple[frozenset[str], bool]:
    """Return ``(surfaces, had_invalid)`` for ordinary-word exclusion metadata.

    The two free-text exclusion metadata keys carry official-corpus census
    evidence — a surface locked at least ten times whose official parallel
    line carried the official form in under one fifth of those lines — so
    automatic term discovery treats such a surface as an ordinary word
    unless the user says otherwise. Each metadata key is read independently: a
    missing key is the normal state of a database built without it and
    contributes nothing; an invalid
    value is warned about and contributes nothing from that key while the
    other key still applies. It decides whether an unresolved mention asserts
    a terminology constraint, and it also keeps an excluded ordinary word out
    of the synthesized-plural pass, because sentence locking removes excluded
    surfaces before selecting spans; candidates are unaffected either way.
    """
    surfaces: set[str] = set()
    had_invalid = False
    for key, parser in (
        (FREE_TEXT_LOCK_EXCLUSIONS_KEY, parse_free_text_lock_exclusions),
        (FREE_TEXT_LOCK_ZH_EXCLUSIONS_KEY, parse_free_text_zh_lock_exclusions),
    ):
        value = metadata.get(key)
        if value is None:
            continue
        try:
            rows = parser(value)
        except (TypeError, ValueError):
            had_invalid = True
            LOGGER.warning(
                "ignoring invalid %s metadata; no automatic term exclusions "
                "were applied from that key",
                key,
            )
            continue
        surfaces.update(surface for surface, _occurrences, _aligned in rows)
    return frozenset(surfaces), had_invalid


def _is_cjk_character(char: str) -> bool:
    # Same range as sentence._is_cjk_character. This module must not import
    # sentence; the review tests pin the shared one-character results.
    return "\u3400" <= char <= "\u9fff"


def _winning_entry(entries: Sequence[TermEntry]) -> TermEntry:
    return min(entries, key=lambda entry: CATEGORY_ORDER.get(entry.category, 999))


def _context_entities(
    mentions: Sequence[_TermSpan],
    surfaces: dict[str, list[TermEntry]],
    excluded_sources: frozenset[str],
) -> tuple[ContextEntity, ...]:
    """The review's own admitted, non-derived dictionary mentions as entities.

    These are the source mentions review-v2 judges, one-character name
    mentions included, minus every surface it already treats as prose (an
    ordinary-word exclusion or a derived name). An ambiguous mention is never
    among them, so one uncertain character cannot vouch for another.
    """
    entities: list[ContextEntity] = []
    for mention in mentions:
        if mention.source in excluded_sources:
            continue
        winner = _winning_entry(surfaces[mention.source])
        entities.append(
            ContextEntity(
                start=mention.start,
                end=mention.end,
                source=mention.source,
                zh=winner.zh,
                en=winner.en,
                category=winner.category,
            )
        )
    return tuple(entities)


def _ambiguous_mention_spans(
    source: str,
    surfaces: dict[str, list[TermEntry]],
    mentions: Sequence[_TermSpan],
    excluded_sources: frozenset[str],
    *,
    single_char_resonators: Sequence[tuple[int, str, str]],
) -> list[_TermSpan]:
    """One-character names that are ``ambiguous_mention`` yet well supported.

    The surfaces are the one-character Chinese resonator names whose winning
    record is their own Chinese resonator name at positions
    the classifier calls ``ambiguous_mention`` instead of ``name_mention``,
    outside every selected mention. A position is kept only when
    ``single_char_context`` finds at least two independent kinds of evidence
    in this source text, one of them an entity kind. Nothing read here comes
    from outside the submitted source.
    """
    found: list[tuple[_TermSpan, str]] = []
    for order, surface, official_en in single_char_resonators:
        if surface in excluded_sources:
            continue
        start = source.find(surface)
        while start != -1:
            end = start + 1
            if not any(
                mention.start < end and start < mention.end for mention in mentions
            ) and (
                classify_single_character_mention(source, start, end)
                == SINGLE_CHAR_AMBIGUOUS_MENTION
            ):
                found.append(
                    (
                        _TermSpan(start=start, end=end, source=surface, order=order),
                        official_en,
                    )
                )
            start = source.find(surface, start + 1)
    if not found:
        return []
    index = RequestContextIndex(
        source,
        paragraphs=paragraph_ranges(source),
        entities=_context_entities(mentions, surfaces, excluded_sources),
    )
    admitted = [
        span
        for span, official_en in found
        if evaluate_ambiguous_mention(
            index, span.start, span.end, source=span.source, en=official_en
        ).admitted_as_low_constraint
    ]
    admitted.sort(key=lambda item: (item.start, -item.end, item.source))
    return admitted


def _candidates_for(
    entries: Sequence[TermEntry], *, include_id: bool = False
) -> tuple[ReviewCandidate, ...]:
    grouped: dict[tuple[str, str, str], list[ReviewSource]] = {}
    first_entry: dict[tuple[str, str, str], TermEntry] = {}
    for entry in entries:
        key = (entry.zh, entry.en, entry.category)
        first_entry.setdefault(key, entry)
        sources = grouped.setdefault(key, [])
        source = ReviewSource(source_file=entry.source_file, source_id=entry.source_id)
        if source not in sources:
            sources.append(source)
    candidates: list[ReviewCandidate] = []
    for zh, en, category in grouped:
        candidate_sources = tuple(grouped[(zh, en, category)])
        candidates.append(
            ReviewCandidate(
                zh=zh,
                en=en,
                category=category,
                sources=candidate_sources,
                candidate_id=(
                    _candidate_id(zh, en, category, candidate_sources)
                    if include_id
                    else None
                ),
            )
        )
    candidates.sort(
        key=lambda candidate: (
            CATEGORY_ORDER.get(candidate.category, 999),
            _source_priority(
                first_entry[(candidate.zh, candidate.en, candidate.category)]
            ),
            len(candidate.zh),
            candidate.en,
            candidate.zh,
        )
    )
    return tuple(candidates)


_sentence_ranges_v2 = sentence_ranges_v2
_core = segment_core


def _coerce_alignment_span(name: str, item: object, text: str) -> ReviewSpan:
    if not isinstance(item, dict) or set(item) != {"start", "end", "text"}:
        raise ReviewRequestError("invalid_request", f"{name} span is not valid")
    start = item.get("start")
    end = item.get("end")
    span_text = item.get("text")
    if type(start) is not int or type(end) is not int:  # bool is not an offset
        raise ReviewRequestError("invalid_request", f"{name} offsets must be integers")
    if start < 0 or start >= end or end > len(text):
        raise ReviewRequestError("invalid_request", f"{name} span is out of bounds")
    if not isinstance(span_text, str) or text[start:end] != span_text:
        raise ReviewRequestError("invalid_request", f"{name} span text is stale")
    return ReviewSpan(start=start, end=end, text=span_text)


def _coerce_alignments(
    items: object,
    source: str,
    target: str,
    mentions: Sequence[_TermSpan],
) -> tuple[ReviewAlignment, ...]:
    if not isinstance(items, Sequence) or isinstance(items, (str, bytes, bytearray)):
        raise ReviewRequestError("invalid_request", "alignments must be an array")
    if len(items) > MAX_ALIGNMENTS:
        raise ReviewRequestError(
            "invalid_request", f"alignments exceeds {MAX_ALIGNMENTS} entries"
        )
    alignments: list[ReviewAlignment] = []
    previous_source_end = -1
    previous_target_end = -1
    for item in items:
        if not isinstance(item, dict) or set(item) != {"source", "target"}:
            raise ReviewRequestError("invalid_request", "alignment keys are not valid")
        source_span = _coerce_alignment_span("source", item["source"], source)
        target_value = item["target"]
        target_span = (
            None
            if target_value is None
            else _coerce_alignment_span("target", target_value, target)
        )
        if source_span.start < previous_source_end:
            raise ReviewRequestError(
                "invalid_request", "alignment source spans overlap or are unordered"
            )
        if target_span is not None and target_span.start < previous_target_end:
            raise ReviewRequestError(
                "invalid_request", "alignment target spans overlap or are unordered"
            )
        for mention in mentions:
            if (
                mention.start < source_span.start < mention.end
                or mention.start < source_span.end < mention.end
            ):
                raise ReviewRequestError(
                    "invalid_request", "alignment source boundary cuts a term mention"
                )
        previous_source_end = source_span.end
        if target_span is not None:
            previous_target_end = target_span.end
        alignments.append(ReviewAlignment(source=source_span, target=target_span))
    return tuple(alignments)


def _mapped_alignment(
    mention: _TermSpan,
    alignments: Sequence[ReviewAlignment],
) -> ReviewAlignment | None:
    """The alignment whose source span holds the whole mention, if any.

    Alignments are validated to be ordered and non-overlapping, so only the
    last one starting at or before the mention can contain it; one binary
    search replaces walking every alignment for every mention.
    """
    position = bisect.bisect_right(
        alignments, mention.start, key=lambda alignment: alignment.source.start
    ) - 1
    if position < 0:
        return None
    alignment = alignments[position]
    if alignment.source.start <= mention.start and mention.end <= alignment.source.end:
        return alignment
    return None


def _mapped_target_range(
    mention: _TermSpan,
    alignments: Sequence[ReviewAlignment],
) -> tuple[int, int] | None:
    alignment = _mapped_alignment(mention, alignments)
    if alignment is None or alignment.target is None:
        return None
    return (alignment.target.start, alignment.target.end)


def _paragraph_pairing(source: str, target: str) -> tuple[ReviewAlignment, ...]:
    """Pair regions by paragraph when the two sentence counts differ.

    A translation often writes a list marker the source does not ("I." for
    "一、"), so the sentence counts differ although every paragraph still
    answers its own. Paragraph regions are the segmentation-v1 ones, and when
    both sides have the same number of them, paragraph i pairs with paragraph
    i. When the numbers differ only because the translation moved blank lines
    (same non-empty lines, nested paragraph cuts, and no merged-and-split
    line, in the sense of ``structural_checks.check_paragraph_structure``),
    the target paragraphs are regrouped by the source line counts instead.
    Those ranges are offsets into the submitted target, which is never
    rewritten here, so every offset this function returns still points at the
    text the caller sent. Inside a pair whose sentence counts agree the
    sentences pair one to one, exactly as on the equal-count path. Inside a
    pair whose counts still differ the whole paragraph is one region, because
    the sentence order no longer says which mention answers which occurrence.
    A different number of paragraphs that is not regroupable that way, or a
    side with none, maps nothing.
    """
    source_paragraphs = paragraph_ranges(source)
    if not source_paragraphs:
        return ()
    target_paragraphs = paragraph_ranges(target)
    if len(source_paragraphs) != len(target_paragraphs):
        regrouped = regrouped_answer_paragraph_ranges(source, target)
        if regrouped is None:
            return ()
        target_paragraphs = list(regrouped)
    regions: list[ReviewAlignment] = []
    for (s_lo, s_hi), (t_lo, t_hi) in zip(
        source_paragraphs, target_paragraphs, strict=True
    ):
        source_sentences = _review_sentence_ranges_v2(source[s_lo:s_hi])
        target_sentences = _review_sentence_ranges_v2(target[t_lo:t_hi])
        if len(source_sentences) == len(target_sentences):
            for (a, b), (c, d) in zip(
                source_sentences, target_sentences, strict=True
            ):
                regions.append(
                    ReviewAlignment(
                        source=_span_at(source, s_lo + a, s_lo + b),
                        target=_span_at(target, t_lo + c, t_lo + d),
                    )
                )
        else:
            regions.append(
                ReviewAlignment(
                    source=_span_at(source, s_lo, s_hi),
                    target=_span_at(target, t_lo, t_hi),
                )
            )
    return tuple(regions)


def _sentence_index(ranges: Sequence[tuple[int, int]], start: int) -> int | None:
    """Index of the range holding ``start``; ``ranges`` is ordered and disjoint.

    A start exactly at the end of the last range still belongs to it, which is
    why the binary search falls back to that boundary instead of answering
    ``None``.
    """
    if not ranges:
        return None
    position = bisect.bisect_right(ranges, start, key=lambda item: item[0]) - 1
    if position >= 0:
        lo, hi = ranges[position]
        if lo <= start < hi:
            return position
    if start == ranges[-1][1]:
        return len(ranges) - 1
    return None


def _find_occurrences(text: str, needle: str) -> list[tuple[int, int]]:
    if not needle:
        return []
    found: list[tuple[int, int]] = []
    start = 0
    while True:
        index = text.find(needle, start)
        if index == -1:
            break
        end = index + len(needle)
        if _ascii_word_boundaries_ok(text, index, end, needle):
            found.append((index, end))
        start = index + 1
    return found


def _find_occurrences_v2(
    text: str, needle: str, *, single_character_name: bool = False
) -> list[tuple[int, int]]:
    """Qualify an occurrence in its full target context, before range filtering.

    Single-character Chinese resonator names cannot be satisfied by their
    character occurring in an ordinary compound. Source mention collection
    remains intentionally conservative; applying its entire whitelist to
    targets would discard supported true-name contexts such as 与椿组队.
    Other single-character forms (祂) and multicharacter policy are unchanged.
    """
    found: list[tuple[int, int]] = []
    for start, end in _find_occurrences(text, needle):
        if crosses_cjk_word_boundary(text, start, end):
            continue
        if single_character_name and single_character_compound_at(text, start, end):
            continue
        found.append((start, end))
    return found


def _official_form(candidate: ReviewCandidate, direction: str) -> str:
    return candidate.en if direction == "en" else candidate.zh


def _candidate_forms(
    candidates: Sequence[ReviewCandidate], direction: str
) -> tuple[str, ...]:
    """Every official form of every candidate, in candidate order."""
    return tuple(
        dict.fromkeys(_official_form(candidate, direction) for candidate in candidates)
    )


def _target_occurrences(
    candidates: Sequence[ReviewCandidate],
    direction: str,
    forms: Sequence[str],
    *,
    find: Callable[..., Sequence[tuple[int, int]]] = _find_occurrences_v2,
    zh_hant_variants: Mapping[tuple[str, str], Sequence[str]] | None = None,
    selected: ReviewCandidate | None = None,
) -> Callable[[str, str], list[tuple[int, int]]]:
    """Return the one qualified-occurrence finder review-v2 uses on a target.

    The judge and the repeat guard both read targets through this, so a form
    that counts as an occurrence for one counts for the other. ``forms`` are
    the forms being searched for: a bounded English plural or singular variant
    that is itself one of them stays exact. ``find`` is the raw occurrence
    scanner; the occurrence model passes its memoized one so a spelling is
    located once per request. ``zh_hant_variants`` maps a canonical
    ``(zh, en)`` pair to native Traditional spellings that mean it; only a
    Chinese target reads it, so the English direction is unchanged. An
    explicitly selected candidate restricts the variants to its own pair.
    """
    # Restrict compound qualification to actual one-character resonator
    # candidate forms, both automatic and selected and in elsewhere search.
    # Selection does not make a substring an occurrence of the chosen name.
    single_character_names = {
        candidate.zh for candidate in candidates
        if direction == "zh" and candidate.category == "resonator"
        and len(candidate.zh) == 1 and _is_cjk_character(candidate.zh)
    }

    # direction == "en": the target may spell an official English form as its
    # bounded singular/plural variant ("Resonators", "Waveworn Phenomenon",
    # "Main Quest"), and the span then covers the whole inflected word. A
    # variant that is itself another candidate's exact form stays exact, so an
    # ambiguous dictionary keeps its existing exact-form verdicts.
    #
    # Names take the plural-only rule: reversing a name would manufacture a
    # different proper noun, so the speaker "Mars" must never accept the month
    # "Mar" and "Wishes" must never accept "Wish". Every other category also
    # accepts the singular, because a Chinese term is just as often translated
    # in the singular (海蚀 -> "Waveworn Phenomenon").
    #
    # The whole candidate set, not just the forms this mention asserts, owns
    # the exact spellings: after selecting "Wave", its plural "Waves" is still
    # the other candidate's official form and must not become an inflection of
    # the chosen one.
    all_candidate_forms = frozenset(_candidate_forms(candidates, direction))
    name_forms = {
        _official_form(candidate, direction)
        for candidate in candidates
        if candidate.category in _PLURAL_ONLY_CATEGORIES
    }
    plural_variants = {
        form: (
            tuple(
                variant
                for variant in (
                    plural_forms(form)
                    if form in name_forms
                    else number_variants(form)
                )
                if variant not in all_candidate_forms
            )
            if direction == "en"
            else ()
        )
        for form in forms
    }

    def occurrences(text: str, form: str) -> list[tuple[int, int]]:
        # The first hit list is copied because inflections extend it; the
        # memoized scanner may hand back the same list for the same spelling.
        found = list(
            find(text, form, single_character_name=form in single_character_names)
        )
        variants = plural_variants.get(form, ())
        for variant in variants:
            found.extend(find(text, variant))
        # A native zh-Hant spelling is an occurrence of the same simplified
        # form, qualified by the same word-boundary and one-character rules.
        # Only the Chinese target direction reads it; English is unchanged.
        if direction == "zh" and zh_hant_variants:
            single_character = form in single_character_names
            if selected is not None:
                pairs: tuple[tuple[str, str], ...] = (
                    ((selected.zh, selected.en),) if selected.zh == form else ()
                )
            else:
                pairs = tuple(
                    dict.fromkeys(
                        (candidate.zh, candidate.en)
                        for candidate in candidates
                        if candidate.zh == form
                    )
                )
            for pair in pairs:
                for variant in zh_hant_variants.get(pair, ()):
                    found.extend(
                        find(text, variant, single_character_name=single_character)
                    )
        # Running prose keeps an official leading "The" lowercase; only that article is relaxed.
        if direction == "en":
            for spelled in (form, *variants):
                if spelled.startswith("The "):
                    found.extend(find(text, "t" + spelled[1:]))
        return sorted(found)

    return occurrences


def _selected_candidate(
    candidates: Sequence[ReviewCandidate], resolution: ReviewResolution | None
) -> ReviewCandidate | None:
    """The candidate an ``official_pair`` resolution names, if any."""
    if resolution is None or resolution.choice != CHOICE_OFFICIAL_PAIR:
        return None
    selected = next(
        (c for c in candidates if c.candidate_id == resolution.candidate_id), None
    )
    if selected is None:
        raise ReviewRequestError(
            "invalid_request",
            "official_pair candidate_id is not current for this mention",
        )
    return selected


def _asserted_forms(
    candidates: Sequence[ReviewCandidate],
    direction: str,
    resolution: ReviewResolution | None,
    automatic_term_excluded: bool,
    *,
    excluded_surfaces: frozenset[str] = frozenset(),
) -> tuple[str, ...]:
    """The official forms a mention asserts; see ``_OccurrenceModel``.

    An ``official_pair`` naming no current candidate asserts nothing here;
    the judge rejects that request. Without an explicit resolution, a
    candidate whose Chinese surface is an excluded ordinary word asserts
    nothing, exactly as lookup drops it from the Hant pre-exclusion sources;
    the candidate stays in the finding for the user to select.
    """
    if resolution is not None:
        if resolution.choice == CHOICE_NOT_A_TERM:
            return ()
        if resolution.choice == CHOICE_OFFICIAL_PAIR:
            for candidate in candidates:
                if candidate.candidate_id == resolution.candidate_id:
                    return (_official_form(candidate, direction),)
            return ()
    if automatic_term_excluded:
        return ()
    active = tuple(
        candidate
        for candidate in candidates
        if candidate.zh not in excluded_surfaces
    )
    return _candidate_forms(active, direction)


class _ContainmentIndex:
    """Answers whether a span lies strictly inside one of a fixed span set."""

    def __init__(self, spans: Iterable[tuple[int, int]]) -> None:
        # Sorted by start, longer first; reach[i] is the furthest end among
        # the first i spans. Every span before a key either starts earlier or
        # starts there and ends later, so it strictly contains that span
        # exactly when it reaches at least as far.
        ordered = sorted(set(spans), key=lambda span: (span[0], -span[1]))
        self._keys = [(start, -end) for start, end in ordered]
        self._reach = [-1]
        for _start, end in ordered:
            self._reach.append(max(self._reach[-1], end))

    def strictly_contains(self, span: tuple[int, int]) -> bool:
        position = bisect.bisect_left(self._keys, (span[0], -span[1]))
        return self._reach[position] >= span[1]


class _OccurrenceModel:
    """The one set of target occurrences review-v2 credits to a mention.

    The rule, on every mapping path:

    - A mention asserts the forms ``_asserted_forms`` gives it: every
      candidate's form while unresolved, only the selected candidate's form
      after ``official_pair``, none after ``not_a_term`` or as an unresolved
      ordinary word. Each form also answers to its bounded inflection.
    - Those forms, and only those, are what the mention is judged on, what it
      claims in its mapped region, and what it reserves.
    - An occurrence qualifies on the full target (word boundaries, the
      one-character name rule, inflection) and is available unless it lies
      strictly inside an occurrence of a form some mention reserves, or of a
      longer form among the mention's own candidates whatever is selected:
      the longest match wins ("Echo" inside a reserved "Echo Set" is not an
      Echo, nor inside its own candidate "Echo Set" after "Echo" is chosen).
      Another mention's unselected candidates reserve nothing.
      Equal spans stay available to every form that reaches them, so an
      exact "Echoes" and the plural of "Echo" compete for it.
    - A resolution on the shorter mention changes only what that mention
      asserts and reserves. It never releases a span a longer mention still
      reserves: confirming 声骸 = Echo while 声骸套装 asserts "Echo Set"
      leaves the inner Echo unavailable, so a missing 声骸 is a conflict.
    - The dictionary supplies enclosing forms too. A longer official target
      form owns its span even when the source never mentioned it, so the
      "Echo" of a target "Echo Set" is never a standalone 声骸 hit
      (``_TargetSurfaceLookup.find_spans``). Ordinary-word exclusions and a
      dismissed term keep their surfaces out of that set: neither may create a
      reserved span out of a word the review already treats as prose.
    - On a Chinese target, a native ``zh-Hant`` spelling is an occurrence of
      the simplified form it unambiguously belongs to (same owners, same
      form). It is found in the original target coordinates, so it competes,
      claims and reserves exactly like the simplified spelling and the
      longest-match rule still sees the longer Hant form.

    The judge, its elsewhere veto and the repeat guard all read occurrences
    here, so none of them can disagree about which spans a mention could take.
    """

    def __init__(
        self,
        target: str,
        direction: str,
        reserving: Iterable[tuple[Sequence[ReviewCandidate], tuple[str, ...]]],
        *,
        dictionary_spans: frozenset[tuple[int, int]] = frozenset(),
        zh_hant_variants: Mapping[tuple[str, str], Sequence[str]] | None = None,
    ) -> None:
        self._target = target
        self._direction = direction
        self._zh_hant_variants = zh_hant_variants or {}
        # Every qualified occurrence located for this request, by spelling and
        # by whether the one-character name rule applied. The three readers
        # below ask for the same spellings repeatedly, so one scan per spelling
        # serves them all.
        self._located: dict[tuple[str, bool], tuple[tuple[int, int], ...]] = {}
        asserted: set[tuple[int, int]] = set()
        for candidates, forms in reserving:
            finder = _target_occurrences(
                candidates,
                direction,
                forms,
                find=self._find,
                zh_hant_variants=self._zh_hant_variants,
            )
            for form in forms:
                asserted.update(finder(target, form))
        self._asserted = _ContainmentIndex(asserted)
        self._dictionary = _ContainmentIndex(dictionary_spans)
        self._own: dict[str, _ContainmentIndex] = {}
        self._cache: dict[
            tuple[str, tuple[str, ...], str, ReviewCandidate | None],
            list[tuple[int, int]],
        ] = {}

    def _find(
        self, text: str, needle: str, *, single_character_name: bool = False
    ) -> tuple[tuple[int, int], ...]:
        """Qualified occurrences of one spelling, located once per request."""
        if text is not self._target:
            raise ValueError("the occurrence model reads only its own target")
        key = (needle, single_character_name)
        found = self._located.get(key)
        if found is None:
            found = tuple(
                _find_occurrences_v2(
                    text, needle, single_character_name=single_character_name
                )
            )
            self._located[key] = found
        return found

    def claimed_by_mention(
        self,
        span: tuple[int, int],
        surface: str,
        candidates: Sequence[ReviewCandidate],
    ) -> bool:
        """Whether a span the review cannot credit is enclosed by a term it knows.

        Two different enclosures look the same in the occurrence list. If the
        longer candidate belongs to this mention, or a sibling mention asserts
        that longer form, the review itself has established the longer term as
        what the source meant, so a missing shorter term is a real omission and
        a conflict. If the longer form merely exists in the dictionary, nothing
        in the source claimed it, and the text may legitimately use that other
        term; the finding then goes to a reader instead.
        """
        return self._asserted.strictly_contains(
            span
        ) or self._own_candidates(surface, candidates).strictly_contains(span)

    def _own_candidates(
        self, surface: str, candidates: Sequence[ReviewCandidate]
    ) -> _ContainmentIndex:
        """Occurrences of every form among the mention's own candidates."""
        index = self._own.get(surface)
        if index is None:
            forms = _candidate_forms(candidates, self._direction)
            finder = _target_occurrences(
                candidates,
                self._direction,
                forms,
                find=self._find,
                zh_hant_variants=self._zh_hant_variants,
            )
            index = _ContainmentIndex(
                span for form in forms for span in finder(self._target, form)
            )
            self._own[surface] = index
        return index

    def qualified(
        self,
        candidates: Sequence[ReviewCandidate],
        forms: Sequence[str],
        form: str,
        *,
        selected: ReviewCandidate | None = None,
    ) -> list[tuple[int, int]]:
        """Qualified occurrences of ``form`` under a mention's candidates."""
        finder = _target_occurrences(
            candidates,
            self._direction,
            forms,
            find=self._find,
            zh_hant_variants=self._zh_hant_variants,
            selected=selected,
        )
        return finder(self._target, form)

    def occurrences(
        self,
        surface: str,
        candidates: Sequence[ReviewCandidate],
        forms: tuple[str, ...],
        *,
        selected: ReviewCandidate | None = None,
    ) -> Callable[[str, str], list[tuple[int, int]]]:
        """Available occurrences of one of ``forms`` for a mention of surface."""
        qualified = _target_occurrences(
            candidates,
            self._direction,
            forms,
            find=self._find,
            zh_hant_variants=self._zh_hant_variants,
            selected=selected,
        )

        def available(text: str, form: str) -> list[tuple[int, int]]:
            if text is not self._target:
                raise ValueError("the occurrence model reads only its own target")
            key = (surface, forms, form, selected)
            found = self._cache.get(key)
            if found is None:
                own = self._own_candidates(surface, candidates)
                found = [
                    span
                    for span in qualified(text, form)
                    if not self._asserted.strictly_contains(span)
                    and not self._dictionary.strictly_contains(span)
                    and not own.strictly_contains(span)
                ]
                self._cache[key] = found
            return list(found)

        return available

    def claim(
        self,
        surface: str,
        candidates: Sequence[ReviewCandidate],
        forms: tuple[str, ...],
        region: tuple[int, int],
    ) -> frozenset[tuple[int, int]]:
        """Every span in region that one of a mention's asserted forms can take.

        Used spans are deliberately not subtracted: the claim describes the
        region, not how far the review has got.
        """
        available = self.occurrences(surface, candidates, forms)
        lo, hi = region
        return frozenset(
            span
            for form in forms
            for span in available(self._target, form)
            if lo <= span[0] and span[1] <= hi
        )


# Above this many mentions in one region the exact assignment search is
# skipped and the cheaper per-claim bound decides ambiguity.
_MAX_MATCHING_MENTIONS = 8


def _non_overlapping_count(spans: frozenset[tuple[int, int]]) -> int:
    """How many of these spans can be taken at once without overlapping."""
    count = 0
    last_end = -1
    for start, end in sorted(spans, key=lambda span: (span[1], span[0])):
        if start >= last_end:
            count += 1
            last_end = end
    return count


def _ambiguous_claims(claims: Sequence[frozenset[tuple[int, int]]]) -> list[bool]:
    """Mark every claim whose region cannot say which occurrence it owns.

    A claim is the set of available target spans one mention could take
    (see ``_OccurrenceModel``). Claims whose spans overlap, directly or
    through another claim, form one group: an exact "Echoes" and the plural
    of "Echo" reach for the same span. A group is ambiguous when its members
    cannot all be placed on distinct, non-overlapping occurrences, and then
    every member is, so no mention is credited with an occurrence another one
    may own. Counting distinct spans per claim is not enough: a mention with
    two official forms present can take either, so it does not compete with a
    neighbour that can take only one of them.

    A mention that can take no span at all competes with nobody and is never
    ambiguous; its judge reports the missing occurrence itself.

    Mentions of one term carry the same claim, so the work runs per distinct
    claim, and grouping is a sweep over spans sorted by start: a paragraph
    with hundreds of mentions stays linear-logarithmic.
    """
    active = [index for index, claim in enumerate(claims) if claim]
    flagged = [False] * len(claims)
    if not active:
        return flagged
    kinds: dict[frozenset[tuple[int, int]], int] = {}
    kind_of = [kinds.setdefault(claims[index], len(kinds)) for index in active]

    parent = list(range(len(kinds)))

    def find(index: int) -> int:
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index

    def join(left: int, right: int) -> None:
        parent[find(left)] = find(right)

    kept = list(kinds)
    owners: dict[tuple[int, int], list[int]] = {}
    for kind, claim in enumerate(kept):
        for span in claim:
            owners.setdefault(span, []).append(kind)
    reach, reach_kind = -1, -1
    for span in sorted(owners):
        first, *others = owners[span]
        for other in others:
            join(first, other)
        if span[0] < reach:
            # The span reaching furthest so far starts no later and ends
            # after this start, so the two overlap.
            join(first, reach_kind)
        if span[1] > reach:
            reach, reach_kind = span[1], first

    # One entry per mention, duplicates included: two mentions of one term
    # carry the same claim and still compete for the same occurrence.
    group_claims: dict[int, list[frozenset[tuple[int, int]]]] = {}
    for position, kind in enumerate(kind_of):
        group_claims.setdefault(find(kind), []).append(claims[active[position]])
    ambiguous_groups: set[int] = set()
    for group, members_claims in group_claims.items():
        reachable = _matching_size(members_claims)
        if reachable is None:
            # The search ran out of budget: keep the conservative reading that
            # a claim shorter than the group is under-supplied.
            if any(
                0 < _non_overlapping_count(claim) < len(members_claims)
                for claim in members_claims
            ):
                ambiguous_groups.add(group)
            continue
        if reachable < len(members_claims):
            ambiguous_groups.add(group)
    for position, kind in enumerate(kind_of):
        if find(kind) in ambiguous_groups:
            flagged[active[position]] = True
    return flagged


def _matching_size(
    claims: Sequence[frozenset[tuple[int, int]]],
) -> int | None:
    """How many of these claims can be satisfied at once, or None if too big.

    The crude "claim shorter than the group" test marks a mention ambiguous
    even when a compatible assignment exists: one mention with two official
    forms present (it reports needs_review anyway) and another with one do not
    compete for the same span when the first can take the other form. What
    matters is whether every competing mention can be placed on a distinct,
    non-overlapping occurrence.
    """
    if not claims:
        return 0
    if len(claims) > _MAX_MATCHING_MENTIONS:
        # Hundreds of mentions in one region is the pathological case the
        # per-claim bound already handles; a full search would cost more than
        # the answer is worth.
        return None
    assigned = _allocate_occurrences(
        [sorted(claim, key=lambda span: (span[0], span[1])) for claim in claims],
        budget=4000,
    )
    if assigned is None:
        return None
    return sum(1 for span in assigned if span is not None)


def _span_at(text: str, start: int, end: int) -> ReviewSpan:
    return ReviewSpan(start=start, end=end, text=text[start:end])


def _elsewhere_has_form(
    target: str,
    sentence: tuple[int, int],
    forms: Sequence[str],
    *,
    occurrences: Callable[[str, str], list[tuple[int, int]]] = _find_occurrences,
) -> bool:
    lo, hi = sentence
    for form in forms:
        for start, end in occurrences(target, form):
            if start < lo or end > hi:
                return True
    return False


def _spans_overlap(left: tuple[int, int], right: tuple[int, int]) -> bool:
    return left[0] < right[1] and right[0] < left[1]


def _span_available(span: tuple[int, int], used: set[tuple[int, int]]) -> bool:
    return all(not _spans_overlap(span, taken) for taken in used)


def _next_unused(
    occurrences: Sequence[tuple[int, int]], used: set[tuple[int, int]]
) -> tuple[int, int] | None:
    for span in occurrences:
        if _span_available(span, used):
            return span
    return None


def _term_finding(
    finding_id: str,
    source_span: ReviewSpan,
    candidates: tuple[ReviewCandidate, ...],
    verdict: str,
    *,
    target: str = "",
    span: tuple[int, int] | None = None,
    reason: str | None = None,
) -> ReviewFinding:
    return ReviewFinding(
        id=finding_id,
        verdict=verdict,
        rule_id=RULE_TERM_PAIR,
        source_span=source_span,
        target_span=_span_at(target, span[0], span[1]) if span is not None else None,
        candidates=candidates,
        reason=reason,
    )


def _first_mismatch_span(
    in_region: dict[str, list[tuple[int, int]]],
    chosen_form: str,
    used_target: set[tuple[int, int]] | None = None,
) -> tuple[int, int] | None:
    for form, hits in in_region.items():
        if form == chosen_form or not hits:
            continue
        found = hits[0] if used_target is None else _next_unused(hits, used_target)
        if found is not None:
            return found
    return None


def _judge_mention(
    *,
    source: str,
    target: str,
    direction: str,
    mention: _TermSpan,
    candidates: tuple[ReviewCandidate, ...],
    source_sentences: Sequence[tuple[int, int]],
    target_sentences: Sequence[tuple[int, int]],
    used_target: set[tuple[int, int]],
    resolution: ReviewResolution | None,
) -> ReviewFinding:
    finding_id = mention_id(mention.start, mention.end, mention.source)
    source_span = _span_at(source, mention.start, mention.end)

    def finding(verdict: str, span: tuple[int, int] | None = None) -> ReviewFinding:
        return _term_finding(finding_id, source_span, candidates, verdict, target=target, span=span)

    source_index = _sentence_index(source_sentences, mention.start)
    corresponding = (
        target_sentences[source_index]
        if source_index is not None and source_index < len(target_sentences)
        else None
    )

    if resolution is not None and resolution.choice == CHOICE_NOT_A_TERM:
        return finding(VERDICT_NOT_EVALUATED)

    selected: ReviewCandidate | None = None
    if resolution is not None and resolution.choice == CHOICE_OFFICIAL_PAIR:
        selected = next(
            (c for c in candidates if c.zh == resolution.zh and c.en == resolution.en),
            None,
        )
        if selected is None:
            raise ReviewRequestError(
                "invalid_request", "official_pair is not a candidate of this mention"
            )

    forms = (
        (_official_form(selected, direction),)
        if selected is not None
        else _candidate_forms(candidates, direction)
    )
    if corresponding is None:
        return finding(VERDICT_NOT_EVALUATED)

    lo, hi = corresponding
    region = target[lo:hi]
    in_region: dict[str, list[tuple[int, int]]] = {}
    appearing: list[str] = []
    for form in forms:
        local = [
            (lo + start, lo + end)
            for start, end in _find_occurrences(region, form)
            if _span_available((lo + start, lo + end), used_target)
        ]
        in_region[form] = local
        if local:
            appearing.append(form)

    if selected is not None:
        chosen_form = _official_form(selected, direction)
        hit = _next_unused(in_region.get(chosen_form, ()), used_target)
        if hit is not None:
            used_target.add(hit)
            return finding(VERDICT_VERIFIED, hit)
        if _elsewhere_has_form(target, corresponding, forms):
            return finding(VERDICT_NOT_EVALUATED)
        return finding(
            VERDICT_CONFLICT, _first_mismatch_span(in_region, chosen_form, used_target)
        )

    if len(appearing) > 1:
        hit = _next_unused(in_region[appearing[0]], used_target)
        if hit is not None:
            used_target.add(hit)
        return finding(VERDICT_NEEDS_REVIEW, hit)

    if appearing:
        hit = _next_unused(in_region[appearing[0]], used_target)
        if hit is not None:
            used_target.add(hit)
            return finding(VERDICT_VERIFIED, hit)

    if _elsewhere_has_form(target, corresponding, forms):
        return finding(VERDICT_NOT_EVALUATED)
    return finding(VERDICT_NEEDS_REVIEW)


def _lowercase_ordinary_hit(
    target: str,
    forms: Sequence[str],
    region: tuple[int, int],
    direction: str,
    candidates: Sequence[ReviewCandidate],
) -> bool:
    """Whether the mapped region spells the term as an ordinary lowercase word.

    An official English form is capitalized because it names the game's
    concept. A target that writes the same word in lowercase is using it as
    an ordinary noun, and the source mention asserts no terminology
    constraint: 升级 -> "upgrade the core", 核心 -> "the planet's core". Both
    spellings count, including the regular singular and plural of each
    (upgrade/upgrades, core/cores), because the ordinary use chooses its own
    number.

    Names are excluded (resonator, speaker): a lowercase spelling of a proper
    name is a casing decision, not evidence that the sentence means an
    ordinary word, and `_PLURAL_ONLY_CATEGORIES` already governs those.
    """
    if direction != "en" or not candidates or not forms:
        return False
    if any(
        candidate.category in _PLURAL_ONLY_CATEGORIES for candidate in candidates
    ):
        return False
    if any(form != form.capitalize() for form in forms):
        return False
    lo, hi = region
    for form in forms:
        lowered = form.lower()
        spellings = {lowered, *number_variants(lowered), *plural_forms(lowered)}
        for spelling in spellings:
            if not spelling or spelling == form:
                continue
            for start, end in _find_occurrences(target, spelling):
                if lo <= start and end <= hi:
                    return True
    return False


def _allocate_occurrences(
    candidates: Sequence[Sequence[tuple[int, int]]],
    *,
    budget: int = 20000,
) -> list[tuple[int, int] | None] | None:
    """Give each competing mention one span, no two assigned spans overlapping.

    Taking the first free span mention by mention is not enough: the official
    forms "Red Echo" and "Echo Red" inside "Echo Red Echo Red. Red Echo."
    interleave, so a left-to-right sweep can spend the span the next mention
    needs while a compatible assignment exists. The search therefore tries
    the mentions most constrained first (fewest candidate spans) and
    backtracks until every mention is placed, leaving a mention unassigned
    when none of its spans is free. The node budget bounds the worst case:
    exhausting it returns ``None``, and every caller then credits no span at
    all, so a pathological region degrades to an unassessed entry instead of
    a long request or an invented owner. A search that finishes inside the
    budget without a complete assignment returns the partial one that assigns
    the most mentions, whose assigned spans still never overlap.

    ``candidates[i]`` holds mention i's available spans in reading order.
    """
    assigned: list[tuple[int, int] | None] = [None] * len(candidates)
    order = sorted(range(len(candidates)), key=lambda index: (len(candidates[index]), index))
    # Assigned spans never overlap, so keeping their starts sorted makes the
    # conflict test one binary search instead of a scan of every taken span.
    taken: list[tuple[int, int]] = []
    starts: list[int] = []
    best_count = 0
    best_assigned: list[tuple[int, int] | None] = list(assigned)
    nodes = 0

    def conflicts(span: tuple[int, int]) -> bool:
        position = bisect.bisect_left(starts, span[0])
        if position and taken[position - 1][1] > span[0]:
            return True
        return position < len(taken) and taken[position][0] < span[1]

    def place(position: int, count: int) -> bool:
        nonlocal nodes, best_count, best_assigned
        remaining = len(order) - position
        # Even assigning every mention still to come would not beat the best
        # partial assignment already recorded, so this subtree cannot matter.
        if count + remaining <= best_count:
            return False
        if count > best_count:
            best_count = count
            best_assigned = list(assigned)
        if remaining == 0:
            # Every position is decided: only placing all of them is the
            # complete assignment the search is looking for.
            return count == len(order)
        nodes += 1
        if nodes > budget:
            return False
        index = order[position]
        for span in candidates[index]:
            if conflicts(span):
                continue
            slot = bisect.bisect_left(starts, span[0])
            starts.insert(slot, span[0])
            taken.insert(slot, span)
            assigned[index] = span
            if place(position + 1, count + 1):
                return True
            taken.pop(slot)
            starts.pop(slot)
            assigned[index] = None
        # No span of this mention is free: keep the mentions already placed
        # instead of failing the whole assignment, and look for more further
        # on so the partial assignment is the largest one.
        return place(position + 1, count)

    if not place(0, 0):
        return None if nodes > budget else best_assigned
    return assigned


def _judge_mention_v2(
    *,
    source: str,
    target: str,
    direction: str,
    mention: _TermSpan,
    candidates: tuple[ReviewCandidate, ...],
    corresponding: tuple[int, int] | None,
    assigned: tuple[int, int] | None,
    resolution: ReviewResolution | None,
    occurrence_model: _OccurrenceModel,
    automatic_term_excluded: bool = False,
    ambiguous_repeat: bool = False,
    excluded_surfaces: frozenset[str] = frozenset(),
) -> ReviewFinding:
    """Judge one mention against its mapped target range.

    ``assigned`` is the occurrence the region's allocation gave this mention
    (see ``_allocate_occurrences``); the judge never takes one itself, so a
    mention cannot be credited with an occurrence another mention needs.

    ``ambiguous_repeat`` is set when the mapped region holds fewer qualified
    occurrences than the mentions that could take them: it cannot say which
    mention an occurrence answers, so the mention is left unassessed instead
    of being credited or blamed.
    """
    finding_id = _span_mention_id(source, mention.start, mention.end)
    source_span = _span_at(source, mention.start, mention.end)

    def finding(
        verdict: str, span: tuple[int, int] | None = None, *, reason: str | None = None
    ) -> ReviewFinding:
        return _term_finding(
            finding_id, source_span, candidates, verdict,
            target=target, span=span, reason=reason,
        )

    if resolution is not None and resolution.choice == CHOICE_NOT_A_TERM:
        return finding(VERDICT_NOT_EVALUATED, reason=REASON_NOT_A_TERM)

    selected = _selected_candidate(candidates, resolution)

    if resolution is None and automatic_term_excluded:
        return finding(VERDICT_NOT_EVALUATED, reason=REASON_ORDINARY_WORD)

    forms = _asserted_forms(
        candidates,
        direction,
        resolution,
        automatic_term_excluded,
        excluded_surfaces=excluded_surfaces,
    )
    occurrences = occurrence_model.occurrences(
        mention.source, candidates, forms, selected=selected
    )

    if corresponding is None:
        return finding(VERDICT_NOT_EVALUATED, reason=REASON_NO_TARGET_REGION)
    if ambiguous_repeat:
        return finding(VERDICT_NOT_EVALUATED, reason=REASON_AMBIGUOUS_REPEAT)

    lo, hi = corresponding
    in_region: dict[str, list[tuple[int, int]]] = {}
    appearing: list[str] = []
    for form in forms:
        local = [span for span in occurrences(target, form) if lo <= span[0] and span[1] <= hi]
        in_region[form] = local
        if local:
            appearing.append(form)

    if selected is not None:
        chosen_form = _official_form(selected, direction)
        if assigned is not None:
            return finding(VERDICT_VERIFIED, assigned)
        if in_region.get(chosen_form):
            return finding(VERDICT_NEEDS_REVIEW)
        qualified_spans = [
            span
            for span in occurrence_model.qualified(
                candidates, forms, chosen_form, selected=selected
            )
            if lo <= span[0] and span[1] <= hi
        ]
        if qualified_spans:
            enclosed_by_mention = any(
                occurrence_model.claimed_by_mention(span, mention.source, candidates)
                for span in qualified_spans
            )
            return finding(VERDICT_CONFLICT if enclosed_by_mention else VERDICT_NEEDS_REVIEW)
        if _elsewhere_has_form(target, corresponding, forms, occurrences=occurrences):
            return finding(VERDICT_NOT_EVALUATED, reason=REASON_FOUND_OUTSIDE_REGION)
        return finding(VERDICT_CONFLICT, _first_mismatch_span(in_region, chosen_form))

    if len(appearing) > 1:
        first_hits = in_region[appearing[0]]
        return finding(VERDICT_NEEDS_REVIEW, first_hits[0] if first_hits else None)
    if assigned is not None:
        return finding(VERDICT_VERIFIED, assigned)
    if _elsewhere_has_form(target, corresponding, forms, occurrences=occurrences):
        return finding(VERDICT_NOT_EVALUATED, reason=REASON_FOUND_OUTSIDE_REGION)
    if _lowercase_ordinary_hit(target, forms, corresponding, direction, candidates):
        return finding(VERDICT_NOT_EVALUATED, reason=REASON_ORDINARY_WORD)
    return finding(VERDICT_NEEDS_REVIEW)


def _index_resolutions_by_id(
    resolutions: Sequence[ReviewResolution],
) -> dict[str, ReviewResolution]:
    by_id: dict[str, ReviewResolution] = {}
    for resolution in resolutions:
        if resolution.mention_id in by_id:
            raise ReviewRequestError("invalid_request", "duplicate resolution mention_id")
        by_id[resolution.mention_id] = resolution
    return by_id


def _finalize_review_report(
    *,
    source_revision: str,
    target_revision: str,
    rule_version: str,
    dictionary: ReviewDictionary,
    findings: Sequence[ReviewFinding],
    by_id: dict[str, ReviewResolution],
    seen_resolution_ids: set[str],
    matcher_revision: str | None = None,
) -> ReviewReport:
    if set(by_id) - seen_resolution_ids:
        raise ReviewRequestError(
            "invalid_request", "resolution mention_id does not match a finding"
        )
    evaluated = sum(
        1
        for item in findings
        if item.verdict in {VERDICT_VERIFIED, VERDICT_CONFLICT, VERDICT_NEEDS_REVIEW}
    )
    not_evaluated = 1 + sum(
        1 for item in findings if item.verdict == VERDICT_NOT_EVALUATED
    )
    return ReviewReport(
        source_revision=source_revision,
        target_revision=target_revision,
        rule_version=rule_version,
        matcher_revision=matcher_revision,
        dictionary=dictionary,
        coverage=ReviewCoverage(
            evaluated=evaluated,
            not_evaluated=not_evaluated,
            rules=(RULE_TERM_PAIR, RULE_SENTENCE_MEANING),
        ),
        findings=tuple(findings),
        truncated=False,
    )


def review_pair(
    service: TermService,
    source: str,
    target: str,
    direction: str,
    resolutions: Sequence[object] = (),
    *,
    review_version: str = RULE_VERSION,
    alignments: object = None,
    resolution_context: object = None,
    require_matcher_revision: bool = True,
    ambiguous_mentions: bool = False,
) -> ReviewReport:
    """Review a pair under the explicitly selected additive protocol.

    ``ambiguous_mentions`` is the ``ambiguous-mention-v1`` opt-in of review-v2.
    Off (the default) the report is exactly the one review-v2 gave before the
    feature existed.
    """
    if review_version == RULE_VERSION:
        if (
            alignments is not None
            or resolution_context is not None
            or ambiguous_mentions
        ):
            raise ReviewRequestError(
                "invalid_request", "review-v1 does not accept v2 request fields"
            )
        return _review_pair_v1(service, source, target, direction, resolutions)
    if review_version == RULE_VERSION_V2:
        return _review_pair_v2(
            service,
            source,
            target,
            direction,
            resolutions,
            alignments=alignments,
            resolution_context=resolution_context,
            require_matcher_revision=require_matcher_revision,
            ambiguous_mentions=ambiguous_mentions,
        )
    raise ReviewRequestError("invalid_request", "review_version is not supported")


def _review_pair_v1(
    service: TermService,
    source: str,
    target: str,
    direction: str,
    resolutions: Sequence[object],
) -> ReviewReport:
    """The frozen v1 path; keep its reads, segmentation, and choices unchanged."""
    source = _validate_side("source", source)
    target = _validate_side("target", target)
    direction = _validate_direction(direction)
    parsed_resolutions = tuple(_coerce_resolution(item) for item in resolutions)
    snapshot = service.review_snapshot()
    dictionary = ReviewDictionary(
        schema_version=snapshot.metadata.get("schema_version"),
        source_commit=snapshot.metadata.get("source_commit"),
        term_count=snapshot.term_count,
    )
    review_index = _review_index_for(snapshot)
    surfaces = review_index.surfaces
    mentions = review_index.collect_mentions(source)
    source_sentences = _sentence_ranges(source)
    target_sentences = _sentence_ranges(target)
    used_target: set[tuple[int, int]] = set()
    findings: list[ReviewFinding] = []
    seen_resolution_ids: set[str] = set()
    by_id = _index_resolutions_by_id(parsed_resolutions)
    for mention in mentions:
        candidates = _candidates_for(surfaces[mention.source])
        finding_id = mention_id(mention.start, mention.end, mention.source)
        mention_resolution = by_id.get(finding_id)
        if mention_resolution is not None:
            seen_resolution_ids.add(finding_id)
        findings.append(
            _judge_mention(
                source=source, target=target, direction=direction,
                mention=mention, candidates=candidates,
                source_sentences=source_sentences, target_sentences=target_sentences,
                used_target=used_target, resolution=mention_resolution,
            )
        )
    return _finalize_review_report(
        source_revision=text_revision(source),
        target_revision=text_revision(target),
        rule_version=RULE_VERSION,
        dictionary=dictionary,
        findings=findings,
        by_id=by_id,
        seen_resolution_ids=seen_resolution_ids,
    )


def _review_pair_v2(
    service: TermService,
    source: str,
    target: str,
    direction: str,
    resolutions: Sequence[object],
    *,
    alignments: object,
    resolution_context: object,
    require_matcher_revision: bool,
    ambiguous_mentions: bool = False,
) -> ReviewReport:
    source = _validate_side("source", source)
    target = _validate_side("target", target)
    direction = _validate_direction(direction)
    parsed_resolutions = tuple(_coerce_resolution_v2(item) for item in resolutions)

    snapshot = service.review_snapshot()
    entries = snapshot.entries
    dictionary_revision = (
        snapshot.revision
        if snapshot.revision is not None
        else _dictionary_revision(entries)
    )
    dictionary = ReviewDictionary(
        schema_version=snapshot.metadata.get("schema_version"),
        source_commit=snapshot.metadata.get("source_commit"),
        term_count=snapshot.term_count,
        revision=dictionary_revision,
    )
    matcher_revision = _review_matcher_revision(snapshot)
    current_source_revision = text_revision(source)
    if parsed_resolutions:
        if resolution_context is None:
            raise ReviewRequestError(
                "invalid_request", "nonempty resolutions require resolution_context"
            )
        context = _coerce_resolution_context(resolution_context)
        if (
            context.source_revision != current_source_revision
            or context.rule_version != RULE_VERSION_V2
            or context.dictionary_revision != dictionary_revision
            or (
                (require_matcher_revision or context.matcher_revision is not None)
                and context.matcher_revision != matcher_revision
            )
        ):
            raise ReviewRequestError("invalid_request", "resolution_context is stale")
    elif resolution_context is not None:
        _coerce_resolution_context(resolution_context)

    review_index = _review_index_for(snapshot)
    surfaces = review_index.surfaces
    # A derived name is a contextual reference, never a constraint: its Chinese
    # surface is usually an everyday word (教学楼, 能量袋) and no official row
    # pairs it in a context that tells the two apart. Review therefore treats
    # it like an ordinary-word exclusion instead of reporting a miss.
    base_exclusions = (
        _automatic_term_exclusions_for(snapshot)
        | review_index.reference_only_sources
    )
    automatic_exclusions = base_exclusions
    if review_index.zh_hant_owners:
        # A native Hant alias inherits its simplified owner's ordinary-word or
        # derived-name policy, exactly as translation locking decides it. The
        # base set is request-independent, so the expansion is cached per
        # dictionary snapshot instead of walking every Hant row again.
        automatic_exclusions = base_exclusions | _hant_exclusions_for(
            snapshot, review_index, base_exclusions
        )
    mentions = review_index.collect_mentions(
        source,
        apply_v2_gates=True,
        # The English side of an en->zh review is the source, so that is where
        # a plural English term must still be recognized. The zh->en source is
        # Chinese and its plural gap is on the target side instead.
        allow_plural_inflection=direction == "zh",
        # The source side reads the same NFKC spelling channel as plain
        # translation, so a surface stored with "·" also mentions where the
        # submitted text spells the separator "・".
        allow_nfkc_spelling=True,
        # The plural pass must skip the same ordinary words: sentence locking
        # removes excluded surfaces before selecting spans, so a possessive
        # "Its" is never an "It" mention.
        excluded_sources=automatic_exclusions,
        # review-v2 reads native zh-Hant source surfaces too; review-v1 keeps
        # its frozen simplified/English scanner.
        include_hant=True,
    )
    if alignments is None:
        source_sentences = _review_sentence_ranges_v2(source)
        target_sentences = _review_sentence_ranges_v2(target)
        if len(source_sentences) == len(target_sentences):
            mappings = tuple(
                ReviewAlignment(
                    source=_span_at(source, source_range[0], source_range[1]),
                    target=_span_at(target, target_range[0], target_range[1]),
                )
                for source_range, target_range in zip(
                    source_sentences, target_sentences, strict=True
                )
            )
        else:
            # Paragraph pairing still splits a paragraph whose sentence counts
            # agree into one-to-one sentence regions. Each such sentence is an
            # anchor: a mention's occurrence has to fall inside its own region,
            # and one that appears only in another sentence is reported as
            # found outside the region rather than credited. Inside one region
            # the wording stays free, so "Echo of Jinhsi" still answers a
            # source sentence naming both terms in the opposite order.
            mappings = _paragraph_pairing(source, target)
    else:
        mappings = _coerce_alignments(alignments, source, target, mentions)

    findings: list[ReviewFinding] = []
    seen_resolution_ids: set[str] = set()
    by_id = _index_resolutions_by_id(parsed_resolutions)

    # ambiguous-mention-v1: a well-supported ambiguous name is reported as
    # not_evaluated with its candidates. Only an explicit resolution moves it
    # into the judged set; left alone it asserts, claims, and reserves nothing.
    unresolved_ambiguous: list[_TermSpan] = []
    if ambiguous_mentions:
        resolved_ambiguous: list[_TermSpan] = []
        for candidate_span in _ambiguous_mention_spans(
            source, surfaces, mentions, automatic_exclusions,
            single_char_resonators=review_index.single_char_resonators,
        ):
            if _span_mention_id(source, candidate_span.start, candidate_span.end) in by_id:
                resolved_ambiguous.append(candidate_span)
            else:
                unresolved_ambiguous.append(candidate_span)
        if resolved_ambiguous:
            mentions = sorted(
                [*mentions, *resolved_ambiguous],
                key=lambda item: (item.start, -item.end, item.source),
            )

    candidates_by_surface = {
        mention.source: _candidates_for(surfaces[mention.source], include_id=True)
        for mention in mentions
    }
    mention_resolutions = [
        by_id.get(_span_mention_id(source, m.start, m.end)) for m in mentions
    ]
    # Only a Hant-only alias inherits per-owner exclusions. An exact source
    # keeps the original surface-level rule, so excluding the Chinese 声骸
    # never gates an English "Echo" mention.
    owner_exclusions = tuple(
        automatic_exclusions
        if review_index.is_zh_hant_alias(mention.source)
        else frozenset()
        for mention in mentions
    )
    asserted = [
        _asserted_forms(
            candidates_by_surface[mention.source], direction, res,
            mention.source in automatic_exclusions,
            excluded_surfaces=excluded,
        )
        for mention, res, excluded in zip(
            mentions, mention_resolutions, owner_exclusions, strict=True
        )
    ]
    unasserted_forms = {
        _official_form(candidate, direction)
        for mention, res in zip(mentions, mention_resolutions, strict=True)
        if mention.source in automatic_exclusions
        or (res is not None and res.choice == CHOICE_NOT_A_TERM)
        for candidate in candidates_by_surface[mention.source]
    }
    excluded_dictionary_forms: frozenset[str] | set[str] = (
        automatic_exclusions | unasserted_forms if unasserted_forms else automatic_exclusions
    )
    target_lookup = (
        review_index.target_lookup_en if direction == "en" else review_index.target_lookup_zh
    )
    if direction == "zh" and unasserted_forms:
        # A shared alias can have one owner in the fixed exclusions and another
        # in the user's not-a-term choice, so `all` is judged against the union;
        # only aliases the reverse index reaches from the new forms are read.
        excluded_dictionary_forms = set(excluded_dictionary_forms) | (
            review_index.excluded_zh_hant(
                excluded_dictionary_forms, reachable_from=unasserted_forms
            )
        )
    occurrence_model = _OccurrenceModel(
        target,
        direction,
        [
            (candidates_by_surface[mention.source], forms)
            for mention, forms in zip(mentions, asserted, strict=True)
            if forms
        ],
        dictionary_spans=target_lookup.find_spans(target, excluded_dictionary_forms),
        zh_hant_variants=(
            review_index.zh_hant_variants if direction == "zh" else None
        ),
    )

    regions = [_mapped_target_range(mention, mappings) for mention in mentions]
    by_region: dict[tuple[int, int], list[int]] = {}
    for index, region in enumerate(regions):
        if region is not None and asserted[index]:
            by_region.setdefault(region, []).append(index)

    ambiguous: set[int] = set()
    for region, indexes in by_region.items():
        region_claims = [
            occurrence_model.claim(
                mentions[idx].source,
                candidates_by_surface[mentions[idx].source],
                asserted[idx],
                region,
            )
            for idx in indexes
        ]
        for idx, flagged in zip(indexes, _ambiguous_claims(region_claims), strict=True):
            if flagged:
                ambiguous.add(idx)

    assigned: list[tuple[int, int] | None] = [None] * len(mentions)
    for region, indexes in by_region.items():
        lo, hi = region
        competitors: list[int] = []
        competing_spans: list[list[tuple[int, int]]] = []
        for index in indexes:
            if index in ambiguous:
                continue
            forms = asserted[index]
            mention_candidates = candidates_by_surface[mentions[index].source]
            available = occurrence_model.occurrences(
                mentions[index].source,
                mention_candidates,
                forms,
                selected=_selected_candidate(
                    mention_candidates, mention_resolutions[index]
                ),
            )
            per_form = {
                form: [span for span in available(target, form) if lo <= span[0] and span[1] <= hi]
                for form in forms
            }
            appearing = [form for form in forms if per_form[form]]
            if len(appearing) == 1:
                competitors.append(index)
                competing_spans.append(per_form[appearing[0]])
        if not competitors:
            continue
        allocated = _allocate_occurrences(competing_spans) or [None] * len(competing_spans)
        for index, span in zip(competitors, allocated, strict=True):
            assigned[index] = span

    for index, (mention, mention_resolution) in enumerate(
        zip(mentions, mention_resolutions, strict=True)
    ):
        if mention_resolution is not None:
            seen_resolution_ids.add(_span_mention_id(source, mention.start, mention.end))
        findings.append(
            _judge_mention_v2(
                source=source, target=target, direction=direction,
                mention=mention, candidates=candidates_by_surface[mention.source],
                corresponding=regions[index], assigned=assigned[index],
                resolution=mention_resolution, occurrence_model=occurrence_model,
                automatic_term_excluded=mention.source in automatic_exclusions,
                ambiguous_repeat=index in ambiguous,
                excluded_surfaces=owner_exclusions[index],
            )
        )

    for unresolved in unresolved_ambiguous:
        findings.append(
            _term_finding(
                _span_mention_id(source, unresolved.start, unresolved.end),
                _span_at(source, unresolved.start, unresolved.end),
                _candidates_for(surfaces[unresolved.source], include_id=True),
                VERDICT_NOT_EVALUATED,
                reason=REASON_AMBIGUOUS_MENTION,
            )
        )

    return _finalize_review_report(
        source_revision=current_source_revision,
        target_revision=text_revision(target),
        rule_version=RULE_VERSION_V2,
        matcher_revision=matcher_revision,
        dictionary=dictionary,
        findings=findings,
        by_id=by_id,
        seen_resolution_ids=seen_resolution_ids,
    )
