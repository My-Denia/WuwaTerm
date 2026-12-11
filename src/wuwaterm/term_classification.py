"""Pure classification of derived vs. established dictionary entries.

This module sits in domain core with no database or lookup dependency so both
pure matching (``term_matching``) and dictionary lookup (``lookup``) share one
definition of derived name provenance and exact-hit preference without pulling
``db`` into the matching layer.
"""

from __future__ import annotations

from collections.abc import Iterable
from functools import lru_cache

from .constants import (
    ADVERTISING_VERSION_TITLE_RE,
    AREA_TITLE_KEY_RE,
    ARIKATSU_MULTITEXT_SOURCE_FILE,
    CORE_TERM_KEYS,
    ITEM_TIER_BASE_SOURCE_PREFIX,
    REFERENCE_ONLY_BIN_SOURCE_FILES,
)
from .cjk_span import is_ordinary_cjk_word
from .models import LookupCandidate, TermEntry
from .normalize import normalize_text


def _is_cjk_character(char: str) -> bool:
    return "\u3400" <= char <= "\u9fff"


@lru_cache(maxsize=65536)
def _normalized_surface(surface: str) -> str:
    """``normalize_text`` with a bounded cache for per-request surface checks."""
    return normalize_text(surface)


def _is_bidirectional_reference_only(entry: TermEntry) -> bool:
    """Return whether ``entry`` stays reference-only in both zh and en."""
    if entry.source_file in REFERENCE_ONLY_BIN_SOURCE_FILES:
        return True
    return (
        entry.source_file == ARIKATSU_MULTITEXT_SOURCE_FILE
        and entry.text_key not in CORE_TERM_KEYS
        and ADVERTISING_VERSION_TITLE_RE.fullmatch(entry.text_key) is not None
    )


def is_derived_name_entry(entry: TermEntry) -> bool:
    """Return whether the builder derived ``entry`` instead of reading a pair.

    Covers:
    - orphan ``Area_<n>_Title`` keys from ``MultiText.json`` (location);
    - uncurated ``Advertising_VersionTitle_<n>`` keys from ``MultiText.json``;
    - four-tier item family base pairs (``tier-base:<id>``);
    - reference-only BinData tables listed in ``REFERENCE_ONLY_BIN_SOURCE_FILES``.

    A curated ``CORE_TERM_KEYS`` row shares the TextMap source file and stays an
    ordinary row. Term matching, sentence preparation, lookup and pair review
    all read this one predicate, so a surface they must not force is identical
    across paths.
    """
    if entry.source_id.startswith(ITEM_TIER_BASE_SOURCE_PREFIX):
        return True
    if entry.source_file in REFERENCE_ONLY_BIN_SOURCE_FILES:
        return True
    if entry.source_file != ARIKATSU_MULTITEXT_SOURCE_FILE:
        return False
    if entry.text_key in CORE_TERM_KEYS:
        return False
    if ADVERTISING_VERSION_TITLE_RE.fullmatch(entry.text_key) is not None:
        return True
    return entry.category == "location" and AREA_TITLE_KEY_RE.fullmatch(
        entry.text_key
    ) is not None


def derived_reference_only_sources(entries: Iterable[TermEntry]) -> frozenset[str]:
    """Return the surfaces free text references but never locks.

    A derived name row's Chinese surface is often also an everyday word
    (教学楼 is any school's teaching building, 能量袋 any energy bag), and no
    official row pairs it in a context that tells the two apart. It stays in
    span selection, so it still owns its span and the model receives it as a
    contextual reference, but it never becomes a placeholder: without a model
    the text is left as written. A surface any other row also carries, also
    under lookup normalization, keeps that row's behavior. Version titles and
    reference-only BinData tables (``REFERENCE_ONLY_BIN_SOURCE_FILES``) are
    references on both sides so they never hard-replace ordinary prose; other
    derived English surfaces are not affected (en->zh still locks the exact
    "Academia Hall").
    """
    derived: set[str] = set()
    established: set[str] = set()
    bidirectional_surfaces: set[str] = set()
    for entry in entries:
        is_derived = is_derived_name_entry(entry)
        surfaces = derived if is_derived else established
        is_bidirectional = is_derived and _is_bidirectional_reference_only(entry)
        for surface in (entry.zh, entry.en):
            if surface:
                surfaces.add(surface)
                if is_bidirectional:
                    bidirectional_surfaces.add(surface)
    established_norms = {_normalized_surface(surface) for surface in established}
    return frozenset(
        surface
        for surface in derived
        if (any(map(_is_cjk_character, surface)) or surface in bidirectional_surfaces)
        and _normalized_surface(surface) not in established_norms
    )


def derived_context_gated_sources(
    entries: Iterable[TermEntry],
    *,
    reference_only: frozenset[str] | None = None,
) -> frozenset[str]:
    """Return derived common-noun surfaces that require paragraph-level official context.

    Orphan ``Area_<n>_Title`` locations (e.g. ``教学楼``) and four-tier item
    bases (e.g. ``能量袋``, ``能源核心``) share surfaces with everyday words, so
    they are only handed to the model as references inside a paragraph that
    also contains at least one non-derived official dictionary hit. Uncurated
    ``Advertising_VersionTitle_<n>`` rows and reference-only BinData tables
    remain reference-only (never hard-locked) but are official paired titles
    and names, so they are not dropped when a paragraph mentions only them.
    """
    if reference_only is None:
        reference_only = derived_reference_only_sources(entries)
    if not reference_only:
        return frozenset()
    ungated_surfaces: set[str] = set()
    for entry in entries:
        if _is_bidirectional_reference_only(entry):
            if entry.zh:
                ungated_surfaces.add(entry.zh)
            if entry.en:
                ungated_surfaces.add(entry.en)
    return reference_only - ungated_surfaces


def generic_speaker_label_sources(
    entries: Iterable[TermEntry],
) -> frozenset[str]:
    """Return ordinary Chinese surfaces recorded only as speaker labels.

    A surface whose every record is a ``speaker`` label and which is also
    an ordinary CJK word (``视界`` = *The Eye*, ``主角``, ``公告``) is a
    generic label, not a name the prose is using: offered as a reference
    it teaches the model the label's English, and review-v2 turns its
    ordinary uses into terminology findings. Translation references and
    review-v2 both exclude this set (one shared function); exact
    whole-input lookup and the plain-text speaker-prefix rewrite are
    unaffected. On the full dictionary (13,073 rows) 347 surfaces meet
    the condition, 47 of them already excluded by the official-corpus
    census, for a net 300 new exclusions. A surface any other category
    also carries (``偃师``) and a speaker name outside the ordinary-word
    slice stay admitted.
    """
    categories: dict[str, set[str]] = {}
    for entry in entries:
        if entry.zh:
            categories.setdefault(entry.zh, set()).add(entry.category)
    return frozenset(
        surface
        for surface, surface_categories in categories.items()
        if surface_categories == {"speaker"}
        and is_ordinary_cjk_word(surface)
    )


def select_preferred_exact_entry(
    candidates: Iterable[LookupCandidate],
) -> TermEntry | None:
    """Choose the exact hit a fixed substitution may restore, if any.

    An established row wins over a derived one so a builder-derived name never
    displaces an established dictionary pair. If every exact hit is derived,
    the first (highest-ranked) candidate is returned.
    """
    first: TermEntry | None = None
    for candidate in candidates:
        if first is None:
            first = candidate.entry
        if not is_derived_name_entry(candidate.entry):
            return candidate.entry
    return first
