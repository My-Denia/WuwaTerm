"""Dictionary-first term lookup, unified immutable snapshots, and fuzzy matching."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import sqlite3
import sys
import threading
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Any, Literal

from .constants import (
    CATEGORY_ORDER,
    FREE_TEXT_LOCK_EXCLUSIONS_KEY,
    FREE_TEXT_LOCK_ZH_EXCLUSIONS_KEY,
    LOCALIZED_TERM_LANGS,
)
from .db import row_to_entry
from .exclusion_metadata import (
    parse_free_text_lock_exclusions,
    parse_free_text_zh_lock_exclusions,
)
from .fuzzy_index import FuzzyIndex, source_priority as _source_priority
from .models import (
    LocalizedMatchKind,
    LocalizedTermCandidate,
    LocalizedTermEntry,
    LookupCandidate,
    LookupResult,
    TermEntry,
)
from .name_boundary import NameBoundary
from .normalize import normalize_text
from .skill_references import SkillReference, skill_references
from .term_classification import (
    derived_context_gated_sources,
    derived_reference_only_sources as derived_reference_only_sources,
    generic_speaker_system_label_sources,
    is_derived_name_entry as is_derived_name_entry,
    select_preferred_exact_entry,
)
from .term_matching import (
    ReferenceCandidates,
    SoftCasingReferenceIndex,
    TermSpanMatcher,
    admissible_nfkc_spellings,
    case_variant_sources,
    exact_lockable_source_records,
    is_cjk_character,
    is_eligible_lockable,
    model_reference_candidates,
    soft_casing_reference_index,
)

LOGGER = logging.getLogger(__name__)

# Languages a localized exact lookup may be asked in. Explicit on purpose: a
# query's script cannot decide it (a Chinese name written in kanji is also a
# valid Japanese surface), so the caller states which language it typed.
LocalizedSourceLang = Literal["zh", "en", "ja", "ko"]
LOCALIZED_SOURCE_LANGS: tuple[LocalizedSourceLang, ...] = ("zh", "en", "ja", "ko")
# How GET /v1/terms/localized answers: only exact normalized equality (the
# original contract), or the ordered exact/prefix/contains candidate tiers.
LocalizedMatchMode = Literal["exact", "candidates"]
LOCALIZED_MATCH_MODES: tuple[LocalizedMatchMode, ...] = ("exact", "candidates")
# Answer-size ceiling shared by /v1/terms and /v1/terms/localized.
TERM_MATCH_LIMIT = 5


class LocalizedTermsUnavailableError(RuntimeError):
    """The mounted dictionary has no readable Japanese/Korean surfaces.

    Raised for a database built before schema 3 (no ``term_localizations``
    table) and for any read failure of that side table. The Chinese/English
    dictionary is unaffected: callers keep serving it and withdraw only the
    localized capability.
    """


def preferred_exact_entry(service: TermService, query: str) -> TermEntry | None:
    """Return the exact hit a fixed substitution may restore, if any.

    An established row wins over a derived one, so a name the builder derived
    never displaces the meaning the dictionary already paired. Remaining
    candidates stay available to dictionary lookup; only deterministic
    whole-input translation picks one.
    """
    result = service.lookup_exact(query, limit=sys.maxsize)
    if not result.exact or result.best is None:
        return None
    return select_preferred_exact_entry(result.candidates)


def free_text_exclusions(
    metadata: Mapping[str, str],
    *,
    logger: logging.Logger | None = None,
) -> frozenset[str]:
    """Return the union of both exclusion keys, failing open per key.

    The English and Chinese metadata keys are read independently: a missing
    key is the normal state of a database built without the official corpus
    or before that key existed, and an invalid value is logged with one
    warning naming that key and excludes nothing from it, while the other
    key still applies.
    """
    active_logger = LOGGER if logger is None else logger
    surfaces: set[str] = set()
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
            active_logger.warning(
                "ignoring invalid %s metadata; every dictionary surface stays lockable",
                key,
            )
            continue
        surfaces.update(surface for surface, _occurrences, _aligned in rows)
    return frozenset(surfaces)


class ReviewSnapshotCache:
    """Thread-safe lazy cache for immutable derived review structures on one snapshot."""

    __slots__ = (
        "lock",
        "derived_reference_only",
        "name_boundary",
        "review_index",
        "auto_exclusions_entry",
        "matcher_revision",
        "hant_exclusions",
    )

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.derived_reference_only: frozenset[str] | None = None
        self.name_boundary: NameBoundary | None = None
        self.review_index: object = None
        self.auto_exclusions_entry: (
            tuple[tuple[str | None, str | None], frozenset[str]] | None
        ) = None
        # (Hant attribution revision, composed matcher revision).
        self.matcher_revision: tuple[str, str] | None = None
        # (base exclusion set, Hant aliases inheriting it).
        self.hant_exclusions: tuple[frozenset[str], frozenset[str]] | None = None


@dataclass(frozen=True)
class ReviewSnapshot:
    """One transaction's complete dictionary basis for pair review."""

    metadata: dict[str, str]
    entries: tuple[TermEntry, ...]
    revision: str | None = None
    # Native zh-Hant rows read in the same transaction as the entries, and
    # their Hant-only attribution digest. Empty/None on a schema-2 database or
    # one built without Traditional Chinese surfaces, which keeps every
    # existing review basis byte-identical.
    zh_hant_surfaces: tuple[tuple[int, str, str], ...] = ()
    zh_hant_revision: str | None = None
    derived_cache: ReviewSnapshotCache | None = field(
        default=None, repr=False, compare=False
    )

    @property
    def term_count(self) -> int:
        return len(self.entries)


@dataclass(frozen=True)
class DictionaryIdentity:
    """Authoritative cryptographic dictionary identity and matching provenance.

    Deliberately excludes filesystem paths, credentials and chat identifiers.
    """

    revision: str
    schema_version: str | None
    source_commit: str | None
    source_game_version: str | None
    term_count: int


def dictionary_revision(entries: Sequence[TermEntry]) -> str:
    """Return the deterministic SHA-256 identity of the dictionary entries."""
    rows = sorted(
        (
            entry.category,
            entry.source_file,
            entry.source_id,
            entry.text_key,
            entry.zh,
            entry.en,
            entry.pinyin,
            entry.pinyin_abbrev,
        )
        for entry in entries
    )
    payload = json.dumps(
        ("wuwaterm-review-dictionary-v1", rows),
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def zh_hant_attribution_revision(
    entries: Sequence[TermEntry],
    zh_hant_surfaces: Sequence[tuple[int, str, str]],
) -> str | None:
    """SHA-256 of the native ``zh-Hant`` attribution, or ``None`` when absent.

    One row per Hant surface with the stable identity of the term it belongs
    to (never the volatile ``terms.id``), so renumbering the dictionary leaves
    it unchanged while a surface, its owner or the set of owners moves it.
    Japanese/Korean rows never enter: callers pass only ``lang = 'zh-Hant'``
    rows, so localizing those languages cannot expire a review or a cached
    translation.
    """
    if not zh_hant_surfaces:
        return None
    by_id = {entry.id: entry for entry in entries}
    rows: list[tuple[str, str, str, str, str, str, str]] = []
    for term_id, surface, _normalized in zh_hant_surfaces:
        if not surface or "\n" in surface:
            continue
        entry = by_id.get(term_id)
        if entry is None or not entry.zh or not entry.en:
            continue
        rows.append(
            (
                entry.category,
                entry.source_file,
                entry.source_id,
                entry.text_key,
                entry.zh,
                entry.en,
                surface,
            )
        )
    if not rows:
        return None
    rows.sort()
    payload = json.dumps(
        ("wuwaterm-zh-hant-attribution-v1", rows),
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


@dataclass(frozen=True)
class LockableSnapshot:
    """Immutable term-locking, reference, and Aho-Corasick bundle for one revision."""

    rows: tuple[tuple[str, tuple[str, str, str]], ...]
    eligible_lockable: tuple[tuple[str, tuple[str, str]], ...]
    source_categories: Mapping[str, str]
    nfkc_spellings: frozenset[str]
    reference_only_sources: frozenset[str]
    context_gated_reference_only_sources: frozenset[str]
    reference_candidates: ReferenceCandidates
    skill_references: tuple[SkillReference, ...]
    # Native ``zh-Hant`` surfaces that the matcher gate treats as official
    # even though they are neither canonical surface of their pair.
    hant_official_sources: frozenset[str]
    matcher: TermSpanMatcher
    soft_sources: frozenset[str]
    extended_lockable: tuple[tuple[str, tuple[str, str]], ...]
    soft_casing_index: SoftCasingReferenceIndex
    _extended_matcher_lock: threading.Lock = field(
        default_factory=threading.Lock, repr=False, compare=False
    )
    _extended_matcher_cache: list[TermSpanMatcher] = field(
        default_factory=list, repr=False, compare=False
    )

    def as_source_tuple(
        self,
    ) -> tuple[
        tuple[tuple[str, tuple[str, str, str]], ...],
        frozenset[str],
        frozenset[str],
        frozenset[str],
        ReferenceCandidates,
        tuple[SkillReference, ...],
    ]:
        return (
            self.rows,
            self.nfkc_spellings,
            self.reference_only_sources,
            self.context_gated_reference_only_sources,
            self.reference_candidates,
            self.skill_references,
        )

    def extended_matcher(self) -> TermSpanMatcher:
        """Lazily build and cache the Aho-Corasick matcher including soft sources."""
        if not self.soft_sources:
            return self.matcher
        if self._extended_matcher_cache:
            return self._extended_matcher_cache[0]
        with self._extended_matcher_lock:
            if not self._extended_matcher_cache:
                self._extended_matcher_cache.append(
                    TermSpanMatcher.build(
                        self.extended_lockable,
                        nfkc_spellings=self.nfkc_spellings,
                        include_plural=True,
                        official_equivalent_sources=self.hant_official_sources,
                        name_boundary=self.matcher.name_boundary,
                    )
                )
            return self._extended_matcher_cache[0]


class LockableSurfaces(tuple):
    """Eligible locking surfaces carrying their one-character subset.

    Every consumer already treats the lockable set as an immutable tuple:
    iteration, unpacking, equality, concatenation and the id-keyed matcher
    cache all keep working on a tuple subclass. The single-character CJK
    surfaces are a request-invariant slice of that same sequence, so indexing
    them once when the dictionary snapshot is built removes a full-dictionary
    scan from each preparation pass that only cares about one-character
    names, and the index dies with the snapshot instead of living in a
    process-wide cache.
    """

    # A tuple subclass cannot declare nonempty slots, so the index lives in
    # the instance dict a subclass without ``__slots__`` gets. The annotation
    # only tells type checkers the attribute exists.
    single_char_sources: tuple[tuple[str, tuple[str, str]], ...]
    excluded_sources: frozenset[str]

    def __new__(
        cls,
        items: Sequence[tuple[str, tuple[str, str]]],
        *,
        single_char_sources: tuple[tuple[str, tuple[str, str]], ...] = (),
        excluded_sources: frozenset[str] = frozenset(),
    ) -> LockableSurfaces:
        self = tuple.__new__(cls, items)
        self.single_char_sources = single_char_sources
        self.excluded_sources = excluded_sources
        return self


def _exact_entry_order(entry: TermEntry) -> tuple[object, ...]:
    """Stable exact-lookup rank shared by the zh-Hant index and its sources."""
    return (
        CATEGORY_ORDER.get(entry.category, 999),
        len(entry.zh),
        entry.category,
        entry.source_file,
        entry.source_id,
        entry.id,
    )


def zh_hant_source_records(
    entries: Sequence[TermEntry],
    zh_hant_surfaces: Sequence[tuple[int, str, str]],
) -> dict[str, tuple[TermEntry, ...]]:
    """Group native ``zh-Hant`` surfaces by the entries that carry them.

    The side table stores one row per term and language, so a surface shared by
    several senses arrives as several owners. Each group is ordered exactly
    like :meth:`DictionarySnapshot.zh_hant_exact_index`, which makes the first
    owner the same row exact lookup ranks first. One pass over the rows and one
    sort per shared surface: no entry is rescanned per surface.
    """
    if not zh_hant_surfaces:
        return {}
    by_id = {entry.id: entry for entry in entries}
    grouped: dict[str, list[TermEntry]] = {}
    for term_id, surface, _normalized in zh_hant_surfaces:
        if not surface or "\n" in surface:
            continue
        entry = by_id.get(term_id)
        if entry is None or not entry.zh or not entry.en:
            continue
        grouped.setdefault(surface, []).append(entry)
    return {
        surface: tuple(sorted(owners, key=_exact_entry_order))
        for surface, owners in grouped.items()
    }


def _lowest_category(current: str | None, category: str) -> str:
    """Keep the higher-ranked category when one surface carries several."""
    if current is None or CATEGORY_ORDER.get(category, 999) < CATEGORY_ORDER.get(
        current, 999
    ):
        return category
    return current


def _merge_zh_hant_reference_candidates(
    candidates: ReferenceCandidates,
    hant_owners: Mapping[str, tuple[TermEntry, ...]],
    sources: Mapping[str, tuple[str, str, str]],
    excluded: frozenset[str],
) -> ReferenceCandidates:
    """Offer every competing meaning one native ``zh-Hant`` surface can carry.

    An exact simplified/English source keeps its owner in ``sources``; when a
    traditional alias means something else, both pairs meet here and the
    existing ambiguity rule turns the span into a reference instead of a hard
    lock of the wrong translation. Surfaces with a single meaning add nothing,
    so the common 1:1 case costs no extra candidate table.
    """
    if not hant_owners:
        return candidates
    merged: dict[str, dict[tuple[str, str], str]] = {
        surface: {(zh, en): category for zh, en, category in choices}
        for surface, choices in candidates.items()
    }
    # Single-meaning surfaces wait until every competing pair is merged: their
    # English fallback must be judged against the final table, not the one from
    # before a traditional alias added a pair under that English key.
    pending: list[tuple[str, dict[tuple[str, str], str]]] = []
    for surface, owners in hant_owners.items():
        if surface in excluded:
            continue
        owner = sources.get(surface)
        if owner is None or not is_eligible_lockable(surface, owner):
            continue
        pairs: dict[tuple[str, str], str] = {(owner[0], owner[1]): owner[2]}
        for entry in owners:
            if entry.zh in excluded or not is_eligible_lockable(
                surface, (entry.zh, entry.en, entry.category)
            ):
                continue
            pair = (entry.zh, entry.en)
            pairs[pair] = _lowest_category(pairs.get(pair), entry.category)
        if len(pairs) < 2:
            pending.append((surface, pairs))
            continue
        bucket = merged.setdefault(surface, {})
        for pair, category in pairs.items():
            bucket[pair] = _lowest_category(bucket.get(pair), category)
    for surface, pairs in pending:
        english = next(iter(pairs))[1]
        if all(pair in pairs for pair in merged.get(english, {})):
            # One meaning, and the English fallback in ``_span_decision`` can
            # only lend it the same pair: registering it would buy nothing.
            continue
        bucket = merged.setdefault(surface, {})
        for pair, category in pairs.items():
            bucket[pair] = _lowest_category(bucket.get(pair), category)
    return {
        surface: tuple((zh, en, category) for (zh, en), category in bucket.items())
        for surface, bucket in merged.items()
    }


def build_lockable_snapshot(
    metadata: Mapping[str, str],
    entries: Sequence[TermEntry],
    *,
    logger: logging.Logger | None = None,
    reference_only: frozenset[str] | None = None,
    zh_hant_surfaces: Sequence[tuple[int, str, str]] = (),
    name_boundary: NameBoundary | None = None,
) -> LockableSnapshot:
    """Build an immutable :class:`LockableSnapshot` from one dictionary view.

    ``zh_hant_surfaces`` are the native Traditional Chinese ``(term_id,
    surface, normalized)`` rows of ``term_localizations``. They extend span
    matching only: each resolves to the same official ``(zh, en)`` pair as its
    simplified row, so ``en -> zh`` keeps emitting ``entry.zh``. The default
    empty sequence keeps every existing caller's behavior unchanged.
    """
    exact_sources = exact_lockable_source_records(entries)
    hant_owners = zh_hant_source_records(entries, zh_hant_surfaces)
    base_excluded = free_text_exclusions(
        metadata, logger=logger
    ) | generic_speaker_system_label_sources(entries)
    # Exclusion is keyed by surface. A traditional alias inherits its
    # simplified owner's exclusion, but a surface an exact row already owns
    # keeps that row's policy: one ordinary-word alias must not withdraw an
    # established lock.
    excluded = base_excluded | {
        surface
        for surface, owners in hant_owners.items()
        if surface not in exact_sources
        and all(owner.zh in base_excluded for owner in owners)
    }
    pre_exclusion_sources = dict(exact_sources)
    hant_official: set[str] = set()
    for surface, owners in hant_owners.items():
        if surface in excluded:
            continue
        for entry in owners:
            if entry.zh in excluded:
                continue
            pre_exclusion_sources.setdefault(
                surface, (entry.zh, entry.en, entry.category)
            )
            # A surface only the zh-Hant table owns is official for this pair
            # although it is neither canonical surface. The matcher gate has to
            # hear that; the selected span still reports the canonical pair.
            if surface not in exact_sources:
                hant_official.add(surface)
            break
    hant_official_sources = frozenset(hant_official)
    sources = dict(pre_exclusion_sources)
    # Case variants come after every exact source, so an exact surface
    # always keeps its own record and wins equal-length overlaps. They are
    # computed before exclusions are removed, so an excluded surface still
    # blocks a variant equal to it and still counts for casefold ambiguity.
    variants = case_variant_sources(pre_exclusion_sources, excluded)
    # Same pre-exclusion snapshot: a spelling collision or exclusion still
    # counts even when one of the colliding surfaces is later removed.
    nfkc_spellings = admissible_nfkc_spellings(
        pre_exclusion_sources, variants, excluded
    )
    for surface in excluded:
        sources.pop(surface, None)
    for variant, official in variants:
        sources.setdefault(variant, official)

    rows = tuple(sources.items())
    eligible_rows: list[tuple[str, tuple[str, str]]] = []
    single_char_rows: list[tuple[str, tuple[str, str]]] = []
    for source, official in rows:
        if not is_eligible_lockable(source, official):
            continue
        pair = (official[0], official[1])
        eligible_rows.append((source, pair))
        if len(source) == 1 and is_cjk_character(source):
            single_char_rows.append((source, pair))
    eligible_lockable = LockableSurfaces(
        eligible_rows, single_char_sources=tuple(single_char_rows), excluded_sources=excluded
    )
    source_categories = MappingProxyType(
        {source: official[2] for source, official in rows}
    )
    resolved_reference_only = (
        reference_only
        if reference_only is not None
        else derived_reference_only_sources(entries)
    )
    context_gated = derived_context_gated_sources(
        entries, reference_only=resolved_reference_only
    )
    # A traditional alias is only as safe as its simplified owner: inherit
    # reference-only and paragraph gating, again without touching a surface an
    # exact row already owns.
    hant_reference_only = frozenset(
        surface
        for surface, owners in hant_owners.items()
        if surface not in exact_sources
        and surface not in excluded
        and any(owner.zh in resolved_reference_only for owner in owners)
    )
    hant_context_gated = frozenset(
        surface
        for surface, owners in hant_owners.items()
        if surface not in exact_sources
        and surface not in excluded
        and any(owner.zh in context_gated for owner in owners)
    )
    # A traditional surface with no exact simplified/English owner that means
    # several things must not be hard-locked by the no-model path: it keeps the
    # source text and, when a model is present, every official pair as a
    # candidate. A surface an exact row owns keeps that row's policy instead.
    hant_ambiguous = frozenset(
        surface
        for surface, owners in hant_owners.items()
        if surface not in exact_sources
        and surface not in excluded
        and len({(owner.zh, owner.en) for owner in owners}) > 1
    )
    resolved_reference_only = (
        resolved_reference_only | hant_reference_only | hant_ambiguous
    )
    context_gated = context_gated | hant_context_gated
    candidates = _merge_zh_hant_reference_candidates(
        model_reference_candidates(
            entries,
            sources,
            excluded,
            pre_exclusion_sources=pre_exclusion_sources,
        ),
        hant_owners,
        sources,
        excluded,
    )
    skills = skill_references(entries, set(pre_exclusion_sources), excluded)
    matcher = TermSpanMatcher.build(
        eligible_lockable,
        nfkc_spellings=nfkc_spellings,
        include_plural=True,
        official_equivalent_sources=hant_official_sources,
        name_boundary=name_boundary or NameBoundary(entries, zh_hant_surfaces),
    )
    eligible_keys = {source for source, _official in eligible_lockable}
    soft_sources = frozenset(candidates.keys() - eligible_keys) if candidates else frozenset()
    if soft_sources:
        extended_lockable = eligible_lockable + tuple(
            (source, (choices[0][0], choices[0][1]))
            for source, choices in candidates.items()
            if source in soft_sources and choices
        )
    else:
        extended_lockable = eligible_lockable
    return LockableSnapshot(
        rows=rows,
        eligible_lockable=eligible_lockable,
        source_categories=source_categories,
        nfkc_spellings=nfkc_spellings,
        reference_only_sources=resolved_reference_only,
        context_gated_reference_only_sources=context_gated,
        reference_candidates=candidates,
        skill_references=skills,
        hant_official_sources=hant_official_sources,
        matcher=matcher,
        soft_sources=soft_sources,
        extended_lockable=extended_lockable,
        soft_casing_index=soft_casing_reference_index(entries, excluded),
    )


def _build_exact_index(
    entries: tuple[TermEntry, ...],
) -> Mapping[str, tuple[TermEntry, ...]]:
    """Group entries by normalized surface, pre-ordered for exact lookup.

    Reproduces the retired exact-lookup statement's row order,
    ``ORDER BY priority, length(zh), category, source_file, source_id``. The
    stored ``terms.priority`` column is ``CATEGORY_ORDER[category]`` (see
    :func:`wuwaterm.db.insert_records`), so that tie-break is derivable from the
    entry alone and no extra column is carried here. ``length()`` counts
    characters, which is what ``len()`` counts too. The row id settles keys the
    statement left fully tied: SQLite answered those from whichever plan it
    happened to pick (two-index OR union or table scan), so this index pins
    table order instead of inheriting a plan.

    One hit is shared by both normalized sides: a surface that is both some
    ``zh_norm`` and some ``en_norm`` appears once, exactly as the ``OR`` in that
    statement returned the row once.
    """
    ordered = sorted(
        entries,
        key=lambda entry: (
            CATEGORY_ORDER.get(entry.category, 999),
            len(entry.zh),
            entry.category,
            entry.source_file,
            entry.source_id,
            entry.id,
        ),
    )
    grouped: dict[str, list[TermEntry]] = {}
    for entry in ordered:
        zh_norm = normalize_text(entry.zh)
        grouped.setdefault(zh_norm, []).append(entry)
        en_norm = normalize_text(entry.en)
        if en_norm != zh_norm:
            grouped.setdefault(en_norm, []).append(entry)
    return MappingProxyType(
        {surface: tuple(rows) for surface, rows in grouped.items()}
    )


def _build_zh_hant_exact_index(
    entries: tuple[TermEntry, ...],
    zh_hant_surfaces: tuple[tuple[int, str, str], ...],
) -> Mapping[str, tuple[TermEntry, ...]]:
    """Normalized native ``zh-Hant`` surface -> entries, in exact order."""
    if not zh_hant_surfaces:
        return MappingProxyType({})
    by_id = {entry.id: entry for entry in entries}
    grouped: dict[str, list[TermEntry]] = {}
    for term_id, _surface, normalized in zh_hant_surfaces:
        if not normalized:
            continue
        entry = by_id.get(term_id)
        if entry is None:
            continue
        grouped.setdefault(normalized, []).append(entry)
    return MappingProxyType(
        {
            surface: tuple(sorted(rows, key=_exact_entry_order))
            for surface, rows in grouped.items()
        }
    )


class DictionarySnapshot:
    """Unified immutable snapshot for a single committed dictionary revision.

    All derived views — cryptographic :class:`DictionaryIdentity`,
    :class:`ReviewSnapshot`, the normalized exact-lookup index, and
    :class:`LockableSnapshot` (including the compiled Aho-Corasick
    :class:`TermSpanMatcher`) — are derived deterministically from this single
    atomic SQLite read and cached on the snapshot instance. In-flight requests
    holding a snapshot reference stay isolated while newer requests advance to
    a fresh snapshot on WAL commit or atomic file replacement.
    """

    __slots__ = (
        "_storage_stamp",
        "_metadata",
        "_entries",
        "_zh_hant_surfaces",
        "_zh_hant_revision",
        "_zh_hant_revision_ready",
        "_localized_terms_available",
        "_derived_lock",
        "_dictionary_identity",
        "_exact_index",
        "_zh_hant_exact_index",
        "_fuzzy_index",
        "_lockable_snapshot",
        "_review_cache",
    )

    def __init__(
        self,
        *,
        storage_stamp: tuple[object, ...],
        metadata: Mapping[str, str],
        entries: tuple[TermEntry, ...],
        zh_hant_surfaces: tuple[tuple[int, str, str], ...] = (),
        localized_terms_available: bool = False,
    ) -> None:
        self._storage_stamp = storage_stamp
        self._metadata: Mapping[str, str] = MappingProxyType(dict(metadata))
        self._entries = entries
        self._zh_hant_surfaces = zh_hant_surfaces
        self._zh_hant_revision: str | None = None
        self._zh_hant_revision_ready = False
        # Read in the same transaction as everything else on this snapshot, so
        # one request can never see a table of one revision and terms of
        # another, and a transient read error is never cached past its read.
        self._localized_terms_available = localized_terms_available
        self._derived_lock = threading.Lock()
        self._dictionary_identity: DictionaryIdentity | None = None
        self._exact_index: Mapping[str, tuple[TermEntry, ...]] | None = None
        self._zh_hant_exact_index: Mapping[str, tuple[TermEntry, ...]] | None = None
        self._fuzzy_index: FuzzyIndex | None = None
        self._lockable_snapshot: LockableSnapshot | None = None
        self._review_cache = ReviewSnapshotCache()

    @property
    def storage_stamp(self) -> tuple[object, ...]:
        return self._storage_stamp

    @property
    def metadata(self) -> Mapping[str, str]:
        return self._metadata

    @property
    def entries(self) -> tuple[TermEntry, ...]:
        return self._entries

    @property
    def term_count(self) -> int:
        return len(self._entries)

    @property
    def zh_hant_surfaces(self) -> tuple[tuple[int, str, str], ...]:
        """Native ``(term_id, surface, normalized)`` Traditional Chinese rows."""
        return self._zh_hant_surfaces

    @property
    def zh_hant_revision(self) -> str | None:
        """Hant-only attribution digest of this snapshot, or ``None`` without rows.

        Japanese/Korean surfaces are deliberately absent, so localizing them
        cannot expire a review basis or a cached translation. Computed at most
        once per snapshot.
        """
        if not self._zh_hant_revision_ready:
            with self._derived_lock:
                if not self._zh_hant_revision_ready:
                    self._zh_hant_revision = zh_hant_attribution_revision(
                        self._entries, self._zh_hant_surfaces
                    )
                    self._zh_hant_revision_ready = True
        return self._zh_hant_revision

    @property
    def localized_terms_available(self) -> bool:
        """Whether this revision carries readable Japanese/Korean surfaces."""
        return self._localized_terms_available

    @property
    def dictionary_identity(self) -> DictionaryIdentity:
        identity = self._dictionary_identity
        if identity is not None:
            return identity
        with self._derived_lock:
            if self._dictionary_identity is None:
                self._dictionary_identity = DictionaryIdentity(
                    revision=dictionary_revision(self._entries),
                    schema_version=self._metadata.get("schema_version"),
                    source_commit=self._metadata.get("source_commit"),
                    source_game_version=self._metadata.get("source_game_version"),
                    term_count=len(self._entries),
                )
            return self._dictionary_identity

    @property
    def derived_reference_only_sources(self) -> frozenset[str]:
        cached = self._review_cache.derived_reference_only
        if cached is not None:
            return cached
        with self._review_cache.lock:
            cached = self._review_cache.derived_reference_only
            if cached is None:
                cached = derived_reference_only_sources(self._entries)
                self._review_cache.derived_reference_only = cached
            return cached

    @property
    def name_boundary(self) -> NameBoundary:
        """The cut-name rule translation matching and review-v2 share."""
        cached = self._review_cache.name_boundary
        if cached is not None:
            return cached
        with self._review_cache.lock:
            cached = self._review_cache.name_boundary
            if cached is None:
                cached = NameBoundary(self._entries, self._zh_hant_surfaces)
                self._review_cache.name_boundary = cached
            return cached

    @property
    def review_snapshot(self) -> ReviewSnapshot:
        """Return a ReviewSnapshot with an isolated copy of metadata."""
        identity = self.dictionary_identity
        return ReviewSnapshot(
            metadata=dict(self._metadata),
            entries=self._entries,
            revision=identity.revision,
            zh_hant_surfaces=self._zh_hant_surfaces,
            zh_hant_revision=self.zh_hant_revision,
            derived_cache=self._review_cache,
        )

    @property
    def exact_index(self) -> Mapping[str, tuple[TermEntry, ...]]:
        """Normalized ``zh_norm``/``en_norm`` surface -> entries, in exact order."""
        index = self._exact_index
        if index is not None:
            return index
        with self._derived_lock:
            if self._exact_index is None:
                self._exact_index = _build_exact_index(self._entries)
            return self._exact_index

    @property
    def zh_hant_exact_index(self) -> Mapping[str, tuple[TermEntry, ...]]:
        """Normalized native ``zh-Hant`` surface -> entries, in exact order."""
        index = self._zh_hant_exact_index
        if index is not None:
            return index
        with self._derived_lock:
            if self._zh_hant_exact_index is None:
                self._zh_hant_exact_index = _build_zh_hant_exact_index(
                    self._entries, self._zh_hant_surfaces
                )
            return self._zh_hant_exact_index

    @property
    def fuzzy_index(self) -> FuzzyIndex:
        index = self._fuzzy_index
        if index is not None:
            return index
        with self._derived_lock:
            if self._fuzzy_index is None:
                self._fuzzy_index = FuzzyIndex.build(self._entries)
            return self._fuzzy_index

    def lockable_snapshot(
        self, *, logger: logging.Logger | None = None
    ) -> LockableSnapshot:
        bundle = self._lockable_snapshot
        if bundle is not None:
            return bundle
        with self._derived_lock:
            if self._lockable_snapshot is None:
                self._lockable_snapshot = build_lockable_snapshot(
                    self._metadata,
                    self._entries,
                    logger=logger,
                    reference_only=self.derived_reference_only_sources,
                    zh_hant_surfaces=self._zh_hant_surfaces,
                    name_boundary=self.name_boundary,
                )
            return self._lockable_snapshot

    def warm(self, *, logger: logging.Logger | None = None) -> DictionarySnapshot:
        """Materialize all derived indices and matchers on this snapshot."""
        _ = self.dictionary_identity
        _ = self.review_snapshot
        _ = self.exact_index
        _ = self.zh_hant_exact_index
        _ = self.fuzzy_index
        _ = self.lockable_snapshot(logger=logger)
        return self


def _stat_tuple(path: Path) -> tuple[int, int, int, int, int]:
    st = os.stat(path)
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def _optional_stat_tuple(path: Path) -> tuple[int, int, int, int, int] | None:
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def _connect_readonly(path: Path) -> sqlite3.Connection:
    """Open a ``?mode=ro`` SQLite connection.

    Reads the main database file without writing to it (in WAL mode SQLite may
    still open or initialize the ``-wal``/``-shm`` sidecar files when reading).
    """
    resolved = path.resolve(strict=False)
    conn = sqlite3.connect(
        f"{resolved.as_uri()}?mode=ro",
        uri=True,
        isolation_level=None,
        check_same_thread=False,
    )
    conn.row_factory = sqlite3.Row
    return conn


def _maybe_recover_hot_journal(path: Path, exc: sqlite3.OperationalError) -> bool:
    """Recover a crashed DELETE-mode hot rollback journal via a one-shot ``?mode=rw`` open.

    Only activates when a ``?mode=ro`` read failed with a readonly error, no
    ``-wal`` file exists, and a non-empty ``<db>-journal`` file is present.
    Read-only files/directories and WAL databases are never modified; if
    recovery cannot open read-write, returns ``False`` so the caller re-raises
    the original error.
    """
    if "readonly" not in str(exc).lower():
        return False
    resolved = path.resolve(strict=False)
    wal_resolved = Path(f"{resolved}-wal")
    wal_direct = Path(f"{path}-wal")
    if wal_resolved.exists() or (wal_direct != wal_resolved and wal_direct.exists()):
        return False
    journal_stat = _optional_stat_tuple(Path(f"{resolved}-journal"))
    if journal_stat is None or journal_stat[2] <= 0:
        return False
    if not os.access(resolved.parent, os.W_OK) or not os.access(resolved, os.W_OK):
        return False
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(
            f"{resolved.as_uri()}?mode=rw",
            uri=True,
            isolation_level=None,
            check_same_thread=False,
        )
        conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
        return True
    except sqlite3.Error:
        return False
    finally:
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass


def _read_validation_probe(
    path: Path,
) -> tuple[tuple[tuple[str, str], ...], int, int]:
    """Read metadata provenance and terms (count, max(id)) in one ``?mode=ro`` snapshot."""
    for attempt in range(2):
        conn = _connect_readonly(path)
        retry_exc: sqlite3.OperationalError | None = None
        try:
            conn.execute("BEGIN DEFERRED")
            try:
                metadata_rows = conn.execute(
                    "SELECT key, value FROM metadata ORDER BY key"
                ).fetchall()
                stats_row = conn.execute(
                    "SELECT COUNT(*), COALESCE(MAX(id), 0) FROM terms"
                ).fetchone()
                conn.execute("COMMIT")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
        except sqlite3.OperationalError as exc:
            if attempt == 0:
                retry_exc = exc
            else:
                raise
        else:
            provenance = tuple((row["key"], row["value"]) for row in metadata_rows)
            count = int(stats_row[0]) if stats_row is not None else 0
            max_id = int(stats_row[1]) if stats_row is not None else 0
            return provenance, count, max_id
        finally:
            conn.close()
        if retry_exc is not None:
            if _maybe_recover_hot_journal(path, retry_exc):
                continue
            raise retry_exc
    raise AssertionError("unreachable")


def _has_localized_terms(conn: sqlite3.Connection) -> bool:
    """Whether the localization table exists and holds at least one row.

    A schema-2 database has no such table and answers False: the dictionary is
    still complete, only the localized capability is absent.
    """
    try:
        return (
            conn.execute("SELECT 1 FROM term_localizations LIMIT 1").fetchone()
            is not None
        )
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc).lower():
            return False
        raise


def _read_zh_hant_surfaces(
    conn: sqlite3.Connection,
) -> tuple[tuple[int, str, str], ...]:
    """Read native ``zh-Hant`` rows in the snapshot transaction.

    Each row is ``(term_id, surface, normalized)``: the exact surface feeds the
    lockable matcher, the normalized one the exact lookup index. A database
    without ``term_localizations`` (schema 2) or without ``zh-Hant`` rows
    returns an empty tuple instead of failing.
    """
    try:
        rows = conn.execute(
            "SELECT term_id, surface, normalized FROM term_localizations "
            "WHERE lang = 'zh-Hant'"
        ).fetchall()
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc).lower():
            return ()
        raise
    return tuple((int(row[0]), str(row[1]), str(row[2])) for row in rows)


# Row order shared with the Chinese/English exact index: the stored priority,
# then the shortest Chinese surface, then fully stable tie-breaks ending on the
# row id. ``length()`` counts characters, the same unit the index orders by.
_LOCALIZED_ORDER_BY = (
    "t.priority, length(t.zh), t.category, t.source_file, t.source_id, t.id"
)


def _localized_zh_hant_scan() -> tuple[str, str, tuple[object, ...]]:
    """SQL scan over native ``zh-Hant`` surfaces stored in ``term_localizations``."""
    return (
        "FROM term_localizations AS l INDEXED BY idx_localizations_lookup "
        "JOIN terms AS t ON t.id = l.term_id "
        "WHERE l.lang = 'zh-Hant' AND ",
        "l.normalized",
        (),
    )


def _localized_scan(
    source_lang: LocalizedSourceLang,
) -> tuple[str, str, tuple[object, ...]]:
    """SQL source clause, normalized-surface expression, and bound parameters.

    Japanese/Korean read the side table through ``idx_localizations_lookup``;
    Chinese/English read ``terms`` through its own normalized index. ``INDEXED
    BY`` names that index explicitly: the exact and prefix tiers are equality
    and range probes it serves best, and the contains tier's ``instr()``
    predicate is otherwise planned as a full table scan, while a scan of the
    covering index filters on the indexed column before touching the table.
    """
    if source_lang in LOCALIZED_TERM_LANGS:
        return (
            "FROM term_localizations AS l INDEXED BY idx_localizations_lookup "
            "JOIN terms AS t ON t.id = l.term_id "
            "WHERE l.lang = ? AND ",
            "l.normalized",
            (source_lang,),
        )
    is_chinese = source_lang == "zh"
    return (
        "FROM terms AS t INDEXED BY "
        + ("idx_terms_zh_norm" if is_chinese else "idx_terms_en_norm")
        + " WHERE ",
        "t.zh_norm" if is_chinese else "t.en_norm",
        (),
    )


_LOCALIZED_COLUMNS = "SELECT t.id, t.zh, t.en, t.category "


def _localized_exact_statement(
    source_lang: LocalizedSourceLang, normalized: str
) -> tuple[str, tuple[object, ...]]:
    """The exact normalized-equality query for one source language."""
    base, surface, params = _localized_scan(source_lang)
    return (
        _LOCALIZED_COLUMNS + base + f"{surface} = ? ORDER BY {_LOCALIZED_ORDER_BY}",
        (*params, normalized),
    )


def _prefix_upper_bound(normalized: str) -> str | None:
    """Smallest string above every string that starts with ``normalized``.

    The range ``normalized <= value < bound`` is exactly the prefix set under
    SQLite's BINARY collation, which compares UTF-8 bytes in Unicode scalar
    order, so the bound is the last scalar incremented by one with the suffix
    dropped. A prefix ending in U+10FFFF has no successor (the maximum scalar
    can always be appended again), so ``None`` means an open-ended range. The
    UTF-16 surrogate range U+D800..U+DFFF is skipped: those code points are
    not valid UTF-8 scalars, so no stored surface can start with one and a
    bound naming one cannot even be bound to a SQLite parameter (a query
    ending in U+D7FF would otherwise land there).
    """
    prefix = list(normalized)
    while prefix and prefix[-1] == "\U0010ffff":
        prefix.pop()
    if not prefix:
        return None
    next_cp = ord(prefix[-1]) + 1
    if 0xD800 <= next_cp <= 0xDFFF:
        next_cp = 0xE000
    prefix[-1] = chr(next_cp)
    return "".join(prefix)


def _localized_tier_statements(
    source_lang: LocalizedSourceLang, normalized: str
) -> Iterator[tuple[LocalizedMatchKind, str, tuple[object, ...]]]:
    """The ordered match tiers of one candidate lookup: exact, prefix, contains.

    Every statement is deliberately unbounded. The caller streams one in
    batches and stops at ``limit`` distinct meanings, because a SQL ``LIMIT``
    would count raw rows instead of meanings. The prefix range uses B-tree
    bounds rather than ``LIKE``, so ``%`` and ``_`` in a query stay literal.
    Contains is skipped for a one-scalar query, which would match an unbounded
    share of the dictionary. It only runs once the stronger tiers are exhausted,
    so position 1 (a prefix, equality included) is asked away with ``> 1``:
    those rows are already consumed, and filtering them in the index scan saves
    the table lookup and sort for every repeated prefix hit.

    For ``source_lang == "zh"``, each tier checks canonical ``terms.zh_norm``
    first and then native ``zh-Hant`` surfaces in ``term_localizations``, so
    Traditional Chinese input hits the authoritative simplified/English pair
    without changing the ``localized-terms-candidates-v1`` wire contract.
    """
    scans = [_localized_scan(source_lang)]
    if source_lang == "zh":
        scans.append(_localized_zh_hant_scan())

    for base, surface, params in scans:
        yield (
            "exact",
            _LOCALIZED_COLUMNS + base + f"{surface} = ? ORDER BY {_LOCALIZED_ORDER_BY}",
            (*params, normalized),
        )

    upper = _prefix_upper_bound(normalized)
    for base, surface, params in scans:
        order = f"length({surface}), {_LOCALIZED_ORDER_BY}"
        if upper is None:
            yield (
                "prefix",
                _LOCALIZED_COLUMNS + base + f"{surface} > ? ORDER BY {order}",
                (*params, normalized),
            )
        else:
            yield (
                "prefix",
                _LOCALIZED_COLUMNS
                + base
                + f"{surface} > ? AND {surface} < ? ORDER BY {order}",
                (*params, normalized, upper),
            )

    if len(normalized) >= 2:
        for base, surface, params in scans:
            order = f"length({surface}), {_LOCALIZED_ORDER_BY}"
            yield (
                "contains",
                _LOCALIZED_COLUMNS + base + f"instr({surface}, ?) > 1 ORDER BY {order}",
                (*params, normalized),
            )


# Raw candidate rows read per batch. One normalized surface repeats across many
# source rows (53 measured), so a batch is deduplicated by meaning before the
# next one is pulled in and a wide prefix never lands in Python whole.
_LOCALIZED_FETCH_BATCH = 200


def _collect_localized_candidates(
    conn: sqlite3.Connection,
    source_lang: LocalizedSourceLang,
    normalized: str,
    limit: int,
) -> list[LocalizedTermCandidate]:
    """First ``limit`` distinct meanings across the ordered match tiers.

    A meaning already produced by a stronger tier keeps that tier: exact beats
    prefix beats contains. Within a tier the statement's own order decides,
    and the four surfaces are read in batches for the rows just fetched rather
    than one query per row.
    """
    matches: list[LocalizedTermCandidate] = []
    seen: set[tuple[str, str, str | None, str | None, str]] = set()
    surfaces: dict[int, dict[str, str]] = {}
    for match_kind, sql, params in _localized_tier_statements(source_lang, normalized):
        if len(matches) >= limit:
            break
        cursor = conn.execute(sql, params)
        while len(matches) < limit:
            rows = cursor.fetchmany(_LOCALIZED_FETCH_BATCH)
            if not rows:
                break
            term_ids = list(dict.fromkeys(int(row[0]) for row in rows))
            missing = [term_id for term_id in term_ids if term_id not in surfaces]
            if missing:
                found = _localized_surfaces(conn, missing)
                for term_id in missing:
                    surfaces[term_id] = found.get(term_id, {})
            for row in rows:
                localized = surfaces[int(row[0])]
                candidate = LocalizedTermCandidate(
                    zh=str(row[1]),
                    en=str(row[2]),
                    ja=localized.get("ja"),
                    ko=localized.get("ko"),
                    category=str(row[3]),
                    match_kind=match_kind,
                )
                identity = (
                    candidate.zh,
                    candidate.en,
                    candidate.ja,
                    candidate.ko,
                    candidate.category,
                )
                if identity in seen:
                    continue
                seen.add(identity)
                matches.append(candidate)
                if len(matches) >= limit:
                    break
    return matches


def _localized_lookup_rows(
    conn: sqlite3.Connection,
    source_lang: LocalizedSourceLang,
    normalized: str,
) -> list[sqlite3.Row]:
    """Every indexed exact match in one source language, in stable order.

    Deliberately unbounded: one surface can repeat across many source rows, and
    the caller deduplicates by meaning afterwards. A SQL ``LIMIT`` here would
    count raw rows instead of distinct meanings and silently drop a different
    sense that sits behind repeats of an earlier one (one measured surface has
    53 raw rows).
    """
    sql, params = _localized_exact_statement(source_lang, normalized)
    rows = conn.execute(sql, params).fetchall()
    if source_lang == "zh":
        base, surface, hant_params = _localized_zh_hant_scan()
        hant_sql = (
            _LOCALIZED_COLUMNS
            + base
            + f"{surface} = ? ORDER BY {_LOCALIZED_ORDER_BY}"
        )
        rows.extend(conn.execute(hant_sql, (*hant_params, normalized)).fetchall())
    return rows


# Bound on host parameters per statement, well under SQLite's historical
# 999-variable limit, so a surface shared by very many rows still reads.
_SURFACE_QUERY_CHUNK = 500


def _localized_surfaces(
    conn: sqlite3.Connection, term_ids: Sequence[int]
) -> dict[int, dict[str, str]]:
    """Localized JA/KO surfaces of the already-matched rows, by term id and lang."""
    unique_ids = list(dict.fromkeys(term_ids))
    surfaces: dict[int, dict[str, str]] = {}
    for start in range(0, len(unique_ids), _SURFACE_QUERY_CHUNK):
        chunk = unique_ids[start : start + _SURFACE_QUERY_CHUNK]
        placeholders = ",".join("?" for _ in chunk)
        rows = conn.execute(
            "SELECT term_id, lang, surface FROM term_localizations "
            f"WHERE term_id IN ({placeholders}) AND lang IN ('ja', 'ko')",
            tuple(chunk),
        ).fetchall()
        for row in rows:
            surfaces.setdefault(int(row[0]), {})[str(row[1])] = str(row[2])
    return surfaces


class TermService:
    def __init__(self, db_path: str | Path):
        self.db_path = Path(db_path)
        self._lock = threading.RLock()
        self._snapshot_stamp: tuple[object, ...] | None = None
        self._snapshot_cache: DictionarySnapshot | None = None
        self._version_conn: sqlite3.Connection | None = None
        self._version_inode: tuple[int, int] | None = None
        self._version_main_stat: tuple[int, int, int, int, int] | None = None
        self._version_data_version: int | None = None

    def _close_version_conn(self) -> None:
        conn = self._version_conn
        self._version_conn = None
        self._version_inode = None
        self._version_main_stat = None
        self._version_data_version = None
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass

    def close(self) -> None:
        """Release the cached snapshot and any idle DELETE-mode version handle."""
        with self._lock:
            self._snapshot_stamp = None
            self._snapshot_cache = None
            self._close_version_conn()

    def __del__(self) -> None:
        conn = getattr(self, "_version_conn", None)
        if conn is not None:
            self._version_conn = None
            try:
                conn.close()
            except Exception:
                pass

    def _sidecar_stats(
        self, path: Path
    ) -> tuple[
        tuple[int, int, int, int, int] | None,
        tuple[int, int, int, int, int] | None,
        tuple[int, int, int, int, int] | None,
        tuple[int, int, int, int, int] | None,
        bool,
    ]:
        wal_resolved = Path(f"{path}-wal")
        shm_resolved = Path(f"{path}-shm")
        wal_direct = Path(f"{self.db_path}-wal")
        shm_direct = Path(f"{self.db_path}-shm")
        wal_stat = _optional_stat_tuple(wal_resolved)
        shm_stat = _optional_stat_tuple(shm_resolved)
        wal_direct_stat = (
            _optional_stat_tuple(wal_direct) if wal_direct != wal_resolved else None
        )
        shm_direct_stat = (
            _optional_stat_tuple(shm_direct) if shm_direct != shm_resolved else None
        )
        has_wal_or_shm = (
            wal_stat is not None
            or shm_stat is not None
            or wal_direct_stat is not None
            or shm_direct_stat is not None
        )
        return wal_stat, shm_stat, wal_direct_stat, shm_direct_stat, has_wal_or_shm

    def _identity(self) -> tuple[object, ...]:
        """Storage identity for cache validation, matching provenance + WAL awareness."""
        with self._lock:
            path = self.db_path.resolve(strict=False)
            try:
                main_stat = _stat_tuple(path)
            except OSError:
                self._close_version_conn()
                self._snapshot_cache = None
                self._snapshot_stamp = None
                raise
            wal_stat, shm_stat, wal_direct_stat, shm_direct_stat, has_wal_or_shm = (
                self._sidecar_stats(path)
            )
            if has_wal_or_shm:
                self._close_version_conn()
            dv: int | None = None
            if (
                not has_wal_or_shm
                and self._version_conn is not None
                and self._version_inode == (main_stat[0], main_stat[1])
            ):
                try:
                    dv_row = self._version_conn.execute(
                        "PRAGMA data_version"
                    ).fetchone()
                    dv = int(dv_row[0]) if dv_row is not None else None
                except sqlite3.Error:
                    self._close_version_conn()
            probe = _read_validation_probe(path)
            return (
                str(path),
                main_stat,
                wal_stat,
                shm_stat,
                wal_direct_stat,
                shm_direct_stat,
                dv,
                probe,
            )

    def _read_snapshot_on_conn(
        self, conn: sqlite3.Connection, stamp: tuple[object, ...]
    ) -> tuple[DictionarySnapshot, str, int, tuple[tuple[tuple[str, str], ...], int, int]]:
        """Read journal_mode, metadata, terms, and data_version in one read transaction."""
        conn.execute("BEGIN DEFERRED")
        try:
            mode_row = conn.execute("PRAGMA journal_mode").fetchone()
            journal_mode = (
                str(mode_row[0]).lower() if mode_row is not None else "delete"
            )
            metadata_rows = conn.execute(
                "SELECT key, value FROM metadata ORDER BY key"
            ).fetchall()
            term_rows = conn.execute(
                """
                SELECT * FROM terms
                ORDER BY priority, zh_norm, en_norm, category, source_file, source_id
                """
            ).fetchall()
            localized_terms_available = _has_localized_terms(conn)
            zh_hant_surfaces = (
                _read_zh_hant_surfaces(conn) if localized_terms_available else ()
            )
            dv_row = conn.execute("PRAGMA data_version").fetchone()
            data_version = int(dv_row[0]) if dv_row is not None else 0
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        provenance = tuple((row["key"], row["value"]) for row in metadata_rows)
        max_id = max((int(row["id"]) for row in term_rows), default=0)
        probe = (provenance, len(term_rows), max_id)
        metadata = {row["key"]: row["value"] for row in metadata_rows}
        entries = tuple(row_to_entry(row) for row in term_rows)
        return (
            DictionarySnapshot(
                storage_stamp=stamp,
                metadata=metadata,
                entries=entries,
                zh_hant_surfaces=zh_hant_surfaces,
                localized_terms_available=localized_terms_available,
            ),
            journal_mode,
            data_version,
            probe,
        )

    def _read_snapshot_ephemeral(
        self, path: Path, stamp: tuple[object, ...]
    ) -> DictionarySnapshot:
        for attempt in range(2):
            conn = _connect_readonly(path)
            try:
                snapshot, _mode, _dv, _probe = self._read_snapshot_on_conn(conn, stamp)
                return snapshot
            except sqlite3.OperationalError as exc:
                conn.close()
                if attempt == 0 and _maybe_recover_hot_journal(path, exc):
                    continue
                raise
            finally:
                try:
                    conn.close()
                except sqlite3.Error:
                    pass
        raise AssertionError("unreachable")

    def snapshot(self) -> DictionarySnapshot:
        """Return the current immutable :class:`DictionarySnapshot`.

        In DELETE mode (no ``-wal``/``-shm`` sidecars), keeps an idle
        ``?mode=ro`` handle to validate cache hits via ``PRAGMA data_version``
        plus inode/stat checks, catching even same-second equal-length in-place
        ``UPDATE`` statements on coarse-timestamp filesystems without holding
        any file locks. Whenever ``-wal`` or ``-shm`` exists (or journal_mode
        is not DELETE), any idle handle is closed immediately and reads bypass
        caching through a short-lived ``?mode=ro`` connection.
        """
        with self._lock:
            snapshot: DictionarySnapshot | None = None
            recovered_hot_journal = False
            for _attempt in range(3):
                path = self.db_path.resolve(strict=False)
                try:
                    main_stat = _stat_tuple(path)
                except OSError:
                    self._close_version_conn()
                    self._snapshot_cache = None
                    self._snapshot_stamp = None
                    raise
                (
                    wal_stat,
                    shm_stat,
                    wal_direct_stat,
                    shm_direct_stat,
                    has_wal_or_shm,
                ) = self._sidecar_stats(path)

                if has_wal_or_shm:
                    self._close_version_conn()
                    self._snapshot_cache = None
                    self._snapshot_stamp = None
                    ephemeral_stamp: tuple[object, ...] = (
                        str(path),
                        main_stat,
                        wal_stat,
                        shm_stat,
                        wal_direct_stat,
                        shm_direct_stat,
                    )
                    return self._read_snapshot_ephemeral(path, ephemeral_stamp)

                inode = (main_stat[0], main_stat[1])
                if self._version_conn is not None:
                    if self._version_inode != inode:
                        self._close_version_conn()
                    else:
                        try:
                            dv_row = self._version_conn.execute(
                                "PRAGMA data_version"
                            ).fetchone()
                        except sqlite3.Error:
                            self._close_version_conn()
                        else:
                            dv = int(dv_row[0]) if dv_row is not None else -1
                            if (
                                dv == self._version_data_version
                                and main_stat == self._version_main_stat
                                and self._snapshot_cache is not None
                            ):
                                return self._snapshot_cache
                elif (
                    self._snapshot_cache is not None
                    and self._snapshot_stamp is not None
                ):
                    self._snapshot_cache = None
                    self._snapshot_stamp = None

                reused_conn = (
                    self._version_conn is not None
                    and self._version_inode == inode
                )
                candidate_conn = (
                    self._version_conn
                    if reused_conn and self._version_conn is not None
                    else _connect_readonly(path)
                )
                keep_conn = False
                retry_after_recovery = False
                try:
                    stamp_seed: tuple[object, ...] = (str(path), main_stat)
                    try:
                        snapshot, journal_mode, dv, _probe = (
                            self._read_snapshot_on_conn(candidate_conn, stamp_seed)
                        )
                    except sqlite3.Error as exc:
                        if reused_conn:
                            self._close_version_conn()
                            reused_conn = False
                            candidate_conn = _connect_readonly(path)
                            try:
                                snapshot, journal_mode, dv, _probe = (
                                    self._read_snapshot_on_conn(
                                        candidate_conn, stamp_seed
                                    )
                                )
                            except sqlite3.OperationalError as retry_exc:
                                try:
                                    candidate_conn.close()
                                except sqlite3.Error:
                                    pass
                                if (
                                    not recovered_hot_journal
                                    and _maybe_recover_hot_journal(path, retry_exc)
                                ):
                                    recovered_hot_journal = True
                                    retry_after_recovery = True
                                else:
                                    raise
                        elif isinstance(exc, sqlite3.OperationalError):
                            try:
                                candidate_conn.close()
                            except sqlite3.Error:
                                pass
                            if (
                                not recovered_hot_journal
                                and _maybe_recover_hot_journal(path, exc)
                            ):
                                recovered_hot_journal = True
                                retry_after_recovery = True
                            else:
                                raise
                        else:
                            raise

                    if retry_after_recovery:
                        continue
                    assert snapshot is not None

                    main_stat_after = _stat_tuple(path)
                    (
                        _wal_a,
                        _shm_a,
                        _wal_da,
                        _shm_da,
                        has_wal_or_shm_after,
                    ) = self._sidecar_stats(path)

                    if (
                        journal_mode == "delete"
                        and not has_wal_or_shm_after
                        and main_stat_after == main_stat
                    ):
                        try:
                            dv_after_row = candidate_conn.execute(
                                "PRAGMA data_version"
                            ).fetchone()
                            dv_after = (
                                int(dv_after_row[0])
                                if dv_after_row is not None
                                else -1
                            )
                        except sqlite3.Error:
                            continue
                        if dv_after == dv:
                            if (
                                not reused_conn
                                and self._version_conn is not candidate_conn
                            ):
                                self._close_version_conn()
                            self._version_conn = candidate_conn
                            self._version_inode = inode
                            self._version_main_stat = main_stat_after
                            self._version_data_version = dv
                            self._snapshot_stamp = (
                                str(path),
                                main_stat_after,
                                "delete",
                                dv,
                            )
                            self._snapshot_cache = snapshot
                            keep_conn = True
                            return snapshot
                        continue

                    # Non-DELETE mode (e.g. WAL) or sidecars appeared: never retain
                    # handle and never cache so WAL stays 100% fresh across checkpoints.
                    self._snapshot_cache = None
                    self._snapshot_stamp = None
                    if (
                        journal_mode != "delete"
                        or has_wal_or_shm_after
                    ):
                        return snapshot
                except BaseException:
                    self._snapshot_cache = None
                    self._snapshot_stamp = None
                    if not reused_conn:
                        self._close_version_conn()
                    raise
                finally:
                    if not keep_conn:
                        if reused_conn and self._version_conn is candidate_conn:
                            self._close_version_conn()
                        else:
                            try:
                                candidate_conn.close()
                            except sqlite3.Error:
                                pass

            assert snapshot is not None
            return snapshot

    def lookup(self, query: str, limit: int = 5) -> LookupResult:
        query = query.strip()
        if not query:
            return LookupResult(query=query, exact=False, candidates=())

        exact = self._exact(query)
        if exact:
            return LookupResult(
                query=query, exact=True, candidates=tuple(exact[:limit])
            )
        return LookupResult(
            query=query, exact=False, candidates=tuple(self._fuzzy(query, limit))
        )

    def lookup_exact(self, query: str, limit: int = 5) -> LookupResult:
        query = query.strip()
        if not query:
            return LookupResult(query=query, exact=False, candidates=())

        exact = self._exact(query)
        return LookupResult(
            query=query, exact=bool(exact), candidates=tuple(exact[:limit])
        )

    def term_text(self, query: str) -> str | None:
        result = self.lookup(query, limit=5)
        if not result.candidates:
            return None
        if result.exact:
            return result.candidates[0].entry.en
        return "\n".join(
            f"{candidate.entry.zh} -> {candidate.entry.en} [{candidate.entry.category}, {candidate.score:.0f}]"
            for candidate in result.candidates
        )

    def entries(self) -> list[TermEntry]:
        return list(self.snapshot().entries)

    def localized_terms_available(self) -> bool:
        """Whether this dictionary carries readable localized surfaces now.

        The answer belongs to the current :class:`DictionarySnapshot`, read in
        the same transaction as its terms, so it follows the same freshness
        rules as every other dictionary view and a schema-2 database simply
        answers False.
        """
        return self.snapshot().localized_terms_available

    def _localized_request(
        self, query: str, source_lang: LocalizedSourceLang, limit: int
    ) -> tuple[int, str] | None:
        """Validate one localized query; ``None`` for an empty query.

        Raises ``ValueError`` for an unknown language and
        :class:`LocalizedTermsUnavailableError` when the mounted dictionary has
        no readable localization table: an empty or absent side table cannot
        answer a localized query, and an empty result would read as "no such
        term".
        """
        if source_lang not in LOCALIZED_SOURCE_LANGS:
            raise ValueError(
                "source_lang must be one of " + ", ".join(LOCALIZED_SOURCE_LANGS)
            )
        bounded = max(1, min(int(limit), TERM_MATCH_LIMIT))
        query = query.strip()
        if not query:
            return None
        if not self.localized_terms_available():
            raise LocalizedTermsUnavailableError(
                "the mounted terms database carries no localized term data"
            )
        return bounded, normalize_text(query)

    def lookup_localized(
        self,
        query: str,
        source_lang: LocalizedSourceLang,
        limit: int = TERM_MATCH_LIMIT,
    ) -> list[LocalizedTermEntry]:
        """Exact cross-language term matches for an explicitly typed language.

        Reads through the ``terms`` indexes (Chinese/English) or
        ``idx_localizations_lookup`` (Japanese/Korean) one query at a time: the
        localization table is never loaded whole. Every match carries all four
        official surfaces the row has, with ``None`` for a language the source
        does not localize, and the order is deterministic (category priority,
        Chinese length, category, source file, source id, row id) so homonyms
        stay stable across requests.
        """
        prepared = self._localized_request(query, source_lang, limit)
        if prepared is None:
            return []
        bounded, normalized = prepared

        def read(conn: sqlite3.Connection) -> list[LocalizedTermEntry]:
            rows = _localized_lookup_rows(conn, source_lang, normalized)
            surfaces = _localized_surfaces(conn, [int(row[0]) for row in rows])
            matches: list[LocalizedTermEntry] = []
            seen: set[tuple[str, str, str | None, str | None, str]] = set()
            for row in rows:
                term_id = int(row[0])
                localized = surfaces.get(term_id, {})
                entry = LocalizedTermEntry(
                    zh=str(row[1]),
                    en=str(row[2]),
                    ja=localized.get("ja"),
                    ko=localized.get("ko"),
                    category=str(row[3]),
                )
                identity = (entry.zh, entry.en, entry.ja, entry.ko, entry.category)
                if identity in seen:
                    continue
                seen.add(identity)
                matches.append(entry)
                if len(matches) >= bounded:
                    break
            return matches

        return self._read_localized(read)

    def lookup_localized_candidates(
        self,
        query: str,
        source_lang: LocalizedSourceLang,
        limit: int = TERM_MATCH_LIMIT,
    ) -> list[LocalizedTermCandidate]:
        """Ordered cross-language candidates for a query typed in ``source_lang``.

        Exact matches come first, then normalized-prefix matches, then
        normalized-substring matches (only for a query of at least two
        scalars); each non-exact tier is ordered by the source surface length
        and then the same stable dictionary order exact lookup uses. Results
        are deduplicated by meaning across tiers, keeping the strongest tier,
        and bounded by ``limit``. The same read-only connection and hot-journal
        recovery as exact lookup serve this path, and no extra schema is
        needed.
        """
        prepared = self._localized_request(query, source_lang, limit)
        if prepared is None:
            return []
        bounded, normalized = prepared
        return self._read_localized(
            lambda conn: _collect_localized_candidates(
                conn, source_lang, normalized, bounded
            )
        )

    def _read_localized(self, reader: Callable[[sqlite3.Connection], Any]) -> Any:
        """Run one read-only localized read, recovering a hot journal once."""
        path = self.db_path.resolve(strict=False)
        for attempt in range(2):
            try:
                conn = _connect_readonly(path)
            except sqlite3.Error as exc:
                raise LocalizedTermsUnavailableError(str(exc)) from exc
            try:
                conn.execute("BEGIN DEFERRED")
                try:
                    result = reader(conn)
                    conn.execute("COMMIT")
                    return result
                except BaseException:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                    raise
            except sqlite3.OperationalError as exc:
                if "no such table" in str(exc).lower():
                    raise LocalizedTermsUnavailableError(
                        "the mounted terms database has no term_localizations table"
                    ) from exc
                if attempt == 0 and _maybe_recover_hot_journal(path, exc):
                    continue
                raise LocalizedTermsUnavailableError(str(exc)) from exc
            except sqlite3.Error as exc:
                # A corrupt or unreadable side table is an unavailable
                # capability, not an internal error: the rest of the
                # dictionary still serves.
                raise LocalizedTermsUnavailableError(str(exc)) from exc
            finally:
                conn.close()
        raise AssertionError("unreachable")

    def metadata(self) -> dict[str, str]:
        """Build-recorded key/value metadata (source repo, pinned commit, ...).

        Read-only; backs the /about diagnostics command.
        """
        return dict(self.snapshot().metadata)

    def term_count(self) -> int:
        """Total number of dictionary term rows."""
        return self.snapshot().term_count

    def review_snapshot(self) -> ReviewSnapshot:
        """Read review metadata and terms from one cached SQLite snapshot.

        The explicit transaction keeps the metadata, entries, revision, and
        derived count on one database view even if a database writer commits
        between queries.
        """
        return self.snapshot().review_snapshot

    def dictionary_identity(self) -> DictionaryIdentity:
        """Return the cached cryptographic dictionary identity for the current snapshot."""
        return self.snapshot().dictionary_identity

    def _exact(self, query: str) -> list[LookupCandidate]:
        # One normalization serves both sides: the surface is resolved against
        # the snapshot's zh_norm/en_norm key space, which is built in the row
        # order the retired per-call SQLite statement returned. Steady state is
        # therefore one dict probe against the cached revision, with freshness
        # still decided by snapshot()'s stat/PRAGMA data_version validation,
        # removing the per-call SQLite query and its duplicate stat/connection path.
        normalized = normalize_text(query)
        snapshot = self.snapshot()
        rows = snapshot.exact_index.get(normalized, ())
        if not rows:
            rows = snapshot.zh_hant_exact_index.get(normalized, ())
        if not rows:
            return []
        if len(rows) == 1:
            return [LookupCandidate(entry=rows[0], score=100.0, reason="exact")]
        candidates: list[LookupCandidate] = []
        seen: set[tuple[str, str, str]] = set()
        for entry in rows:
            key = (entry.zh, entry.en, entry.category)
            if key in seen:
                continue
            seen.add(key)
            candidates.append(LookupCandidate(entry=entry, score=100.0, reason="exact"))
        if len(candidates) > 1:
            candidates.sort(
                key=lambda c: (
                    CATEGORY_ORDER.get(c.entry.category, 999),
                    self._source_priority(c.entry),
                    len(c.entry.zh),
                    c.entry.en,
                    c.entry.source_id,
                )
            )
        return candidates

    def _fuzzy(self, query: str, limit: int) -> list[LookupCandidate]:
        return self.snapshot().fuzzy_index.search(query, limit=limit)

    @staticmethod
    def _source_priority(entry: TermEntry) -> int:
        return _source_priority(entry)
