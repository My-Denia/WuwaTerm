"""Pure classification of derived vs. established dictionary entries.

This module sits in domain core with no database or lookup dependency so both
pure matching (``term_matching``) and dictionary lookup (``lookup``) share one
definition of derived name provenance and exact-hit preference without pulling
``db`` into the matching layer.
"""

from __future__ import annotations

from collections.abc import Iterable

from .constants import (
    ADVERTISING_VERSION_TITLE_RE,
    AREA_TITLE_KEY_RE,
    CATEGORY_ORDER,
    ARIKATSU_MULTITEXT_SOURCE_FILE,
    CONTEXT_GATED_SINGLE_WORD_EN_BIN_SOURCE_FILES,
    CORE_TERM_KEYS,
    ITEM_TIER_BASE_SOURCE_PREFIX,
    REFERENCE_ONLY_BIN_SOURCE_FILES,
)
from .models import TermEntry
from .normalize import normalize_prose_text, normalize_text


def _is_cjk_character(char: str) -> bool:
    return "\u3400" <= char <= "\u9fff"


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
    """Return whether ``entry`` needs contextual treatment inside prose.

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
    established_norms = {normalize_text(surface) for surface in established}
    return frozenset(
        surface
        for surface in derived
        if (any(map(_is_cjk_character, surface)) or surface in bidirectional_surfaces)
        and normalize_text(surface) not in established_norms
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
    and names, so they are not dropped when a paragraph mentions only them —
    except single-word English labels from
    ``CONTEXT_GATED_SINGLE_WORD_EN_BIN_SOURCE_FILES`` (e.g. ``Gallery``,
    ``Utilities``, ``Guidebook``), which otherwise fire in isolated non-game
    prose when capitalized.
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
            if entry.en and not (
                entry.source_file in CONTEXT_GATED_SINGLE_WORD_EN_BIN_SOURCE_FILES
                and not any(ch.isspace() for ch in entry.en)
            ):
                ungated_surfaces.add(entry.en)
    return reference_only - ungated_surfaces


# Speaker labels that name a role, a relation, a group or an interface
# element instead of a particular person, so ordinary prose uses the Chinese
# surface as a plain word and the label's English must not steer it (异常视界
# is not *The Eye*). review-v2 withholds every one of them from its automatic
# constraints, while translation references withhold only the system/interface
# labels: a role label is still a useful soft reference. The list stays
# explicit and small: an ordinary-word test over the pinned CJK lexicon also
# covers names (伤痕 = Scar, 白莲 = Baizhi) and drops them from references, and
# a label this list does not carry keeps its reference until it is verified
# the same way.
_GENERIC_SPEAKER_SYSTEM_LABELS = frozenset({"公告", "终端", "视界"})
_GENERIC_SPEAKER_ROLE_LABELS = frozenset(
    {"主角", "众人", "父母", "村民", "战士", "铁匠", "女人", "女孩", "怪物"}
)
_GENERIC_SPEAKER_LABELS = _GENERIC_SPEAKER_SYSTEM_LABELS | _GENERIC_SPEAKER_ROLE_LABELS


def _speaker_only_surfaces(
    entries: Iterable[TermEntry], labels: frozenset[str]
) -> frozenset[str]:
    """Return the labels this dictionary records only as speaker rows."""
    categories: dict[str, set[str]] = {}
    for entry in entries:
        if entry.zh in labels:
            categories.setdefault(entry.zh, set()).add(entry.category)
    return frozenset(
        surface
        for surface, surface_categories in categories.items()
        if surface_categories == {"speaker"}
    )


def generic_speaker_label_sources(
    entries: Iterable[TermEntry],
) -> frozenset[str]:
    """Return generic speaker labels the dictionary records only as speakers.

    review-v2 withholds every one of them from automatic term constraints; a
    name that is also an ordinary word, and a listed label another category
    also carries, stay admitted.
    """
    return _speaker_only_surfaces(entries, _GENERIC_SPEAKER_LABELS)


def generic_speaker_system_label_sources(
    entries: Iterable[TermEntry],
) -> frozenset[str]:
    """Return the system/interface labels among them, for translation references.

    Only these are withheld from the prompt: ``公告``, ``终端`` and ``视界``
    are interface text that ordinary prose uses as a plain noun, while a role
    label still works as a soft reference.
    """
    return _speaker_only_surfaces(entries, _GENERIC_SPEAKER_SYSTEM_LABELS)


def select_preferred_exact_entry(
    entries: tuple[TermEntry, ...], query: str, *, in_prose: bool
) -> TermEntry | None:
    """Preserve provenance and dictionary order when selecting one pair.

    Only established names can rewrite dialogue. Standalone names include
    directly paired BinData labels in their own category, after full terms.
    Synthesized bases and orphan titles are a fallback across categories.
    """
    if in_prose:
        entries = tuple(row for row in entries if not is_derived_name_entry(row))
    if len(entries) < 2:
        return entries[0] if entries else None

    # The lookup index ignores spaces. Prefer the matching spelling within
    # an equal rank, so "Duke" and "Du Ke" can still be distinct people.
    spelling = normalize_prose_text(query).casefold()

    def rank(row: TermEntry) -> tuple[bool, int, bool, bool]:
        contextual = is_derived_name_entry(row)
        return (
            contextual and row.source_file not in REFERENCE_ONLY_BIN_SOURCE_FILES,
            CATEGORY_ORDER.get(row.category, 999),
            contextual,
            all(normalize_prose_text(s).casefold() != spelling for s in (row.zh, row.en)),
        )

    return min(entries, key=rank)
