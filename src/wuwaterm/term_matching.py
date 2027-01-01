"""Pure dictionary-surface admission and term span selection.

The builder and sentence translation use the same exact default. Prepared
plain and protected translation and review-v2's source side may opt into the
admissible NFKC and middle-dot spellings of a dictionary surface.
"""

from __future__ import annotations

import re
import threading
import unicodedata
from collections import OrderedDict, defaultdict, deque
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

from .cjk_span import (
    fold_hant,
    SINGLE_CHAR_NAME_MENTION,
    classify_single_character_mention,
    native_lexicon_gate,
)
from .constants import CATEGORY_ORDER
from .domain_knowledge import TrustTier
from .english_plural import (
    admits_number_inflection,
    plural_forms,
    plural_suffix_candidates as _plural_suffix_candidates,
)
from .models import TermEntry
from .name_boundary import NameBoundary
from .native_kernel import TermScanner, build_gated_matcher
from .normalize import is_cjk_character
from .term_classification import is_derived_name_entry


ReferenceCandidates = dict[str, tuple[tuple[str, str, str], ...]]


def uninflected_english_surfaces(entries: Iterable[TermEntry]) -> frozenset[str]:
    """English surfaces that stay exact because they only name people."""
    by_surface: dict[str, set[str]] = {}
    for entry in entries:
        if entry.en and "\n" not in entry.en and "\n" not in entry.zh:
            by_surface.setdefault(entry.en, set()).add(entry.category)
    return frozenset(
        surface
        for surface, categories in by_surface.items()
        if not admits_number_inflection(categories)
    )


@dataclass(frozen=True)
class SourceSpan:
    start: int
    end: int
    source: str


@dataclass(frozen=True)
class TermSpan(SourceSpan):
    official: tuple[str, str]
    order: int


def reference_span_admitted(
    span: SourceSpan, context_text: str, context_offset: int
) -> bool:
    """Apply review's one-character admission to an already selected span.

    A one-character dictionary surface is eligible, but only the surrounding
    text can say whether this occurrence names someone: 欢迎椿 does, the 椿
    inside 红椿蕊 does not. Translation and review consult the same helper, so
    whichever name reaches the model is also the name review reports.
    """
    return (
        len(span.source) != 1
        or not is_cjk_character(span.source)
        or classify_single_character_mention(
            context_text, context_offset + span.start, context_offset + span.end
        )
        == SINGLE_CHAR_NAME_MENTION
    )


def _is_ascii_word_char(char: str) -> bool:
    return char.isascii() and char.isalnum()


def is_eligible_lockable(source: str, official: tuple[str, str, str]) -> bool:
    return (
        (
            len(source) >= 2
            or (
                len(source) == 1
                and source == official[0]
                and official[2] == "resonator"
                and is_cjk_character(source)
            )
        )
        and bool(official[0])
        and bool(official[1])
        and "\n" not in official[0]
        and "\n" not in official[1]
    )


_MIDDLE_DOTS = ("\u00b7", "\u30fb", "\uff65")
_ANY_MIDDLE_DOT = frozenset(_MIDDLE_DOTS)


def _nfkc_spelling(source: str) -> str:
    """Return the pure NFKC spelling of a dictionary surface.

    ``normalize_text`` also removes every space and casefolds, which would
    compare different text. Prepared input keeps its spacing and case, so only
    the NFKC step describes how a raw surface can occur there: fullwidth
    punctuation, compatibility ideographs and other ``NFKC`` folds are the
    original channel this spelling has always carried.
    """
    return unicodedata.normalize("NFKC", source)


def _written_with_dot(spelling: str, dot: str) -> str:
    """Return ``spelling`` with every middle dot written as ``dot``."""
    for existing in _MIDDLE_DOTS:
        spelling = spelling.replace(existing, dot)
    return spelling


def spelling_candidates(source: str) -> tuple[str, ...]:
    """Return the spellings beside the exact surface that the channel locates.

    The pure NFKC spelling is always a candidate of its own: fullwidth
    punctuation, compatibility ideographs and other NFKC folds keep their
    original channel, including a name whose dots are not all the same
    character. A base string that contains a middle dot also yields the same
    string written with each dot as ``·``, ``・`` or halfwidth ``･``, once for
    the raw surface and once for its NFKC spelling; prepared text folds ``･``
    into ``・`` while protected and reviewed text stay raw. The rewritings are
    uniform and never combined.
    """
    if source.isascii():
        return ()
    prepared = _nfkc_spelling(source)
    if prepared == source and _ANY_MIDDLE_DOT.isdisjoint(source):
        return ()
    candidates: list[str] = [] if prepared == source else [prepared]
    bases = (source,) if prepared == source else (source, prepared)
    for base in bases:
        if _ANY_MIDDLE_DOT.isdisjoint(base):
            continue
        for dot in _MIDDLE_DOTS:
            spelling = _written_with_dot(base, dot)
            if spelling != source and spelling not in candidates:
                candidates.append(spelling)
    return tuple(candidates)


def admissible_nfkc_spellings(
    sources: dict[str, tuple[str, str, str]],
    variants: list[tuple[str, tuple[str, str, str]]],
    excluded: frozenset[str],
) -> frozenset[str]:
    """Return every spelling the runtime may locate beside the exact surfaces.

    Prepared text is NFKC while dictionary surfaces are stored raw, so a
    surface such as ``镜锁妄世，心照红尘`` never occurs in prepared text, and a
    surface stored with ``·`` never occurs where the text writes ``・`` or
    ``･``. ``spelling_candidates`` closes both gaps. Each candidate is
    admitted on its own spelling, never through the surface that produced it:

    - neither the surface nor the spelling is excluded, so a spelling change
      cannot bypass either exclusion metadata key;
    - the spelling restores exactly one official pair: every surface that
      offers it, any exact surface it spells and any synthesized case
      variant it equals restore the same pair. A different-official
      collision adds no candidate instead of choosing a new winner by
      iteration order, and it blocks only the colliding spelling: the same
      surface keeps its other spellings.

    The runtime's prepared plain-text and protected paths and review-v2's
    source side consult this set; the selector's default and the builder's
    corpus measurement keep exact matching.
    """
    # Only candidate spellings are indexed; an exact surface is looked up when
    # a candidate spells it, so the map stays the size of the changed surfaces
    # rather than the whole dictionary.
    owners: dict[str, set[tuple[str, str]]] = {}
    offered: set[str] = set()
    for source, official in sources.items():
        for spelling in spelling_candidates(source):
            owners.setdefault(spelling, set()).add((official[0], official[1]))
            if source not in excluded:
                offered.add(spelling)
    for surface, official in variants:
        owners.setdefault(surface, set()).add((official[0], official[1]))
    admitted: set[str] = set()
    for spelling in offered:
        pairs = owners[spelling]
        exact = sources.get(spelling)
        if exact is not None:
            pairs = pairs | {(exact[0], exact[1])}
        if len(pairs) == 1 and spelling not in excluded:
            admitted.add(spelling)
    return frozenset(admitted)


# Categories whose English surfaces also lock when typed all-lowercase or
# all-caps. On the 3.7 dictionary resonator surfaces almost never appear in
# another casing in official English text, while speaker, item, skill and
# core_term surfaces often are ordinary words in other casings (It, Wish,
# Focus, Echo). Other categories keep exact-surface matching.
CASE_VARIANT_CATEGORIES = frozenset({"resonator"})


def _is_latin_surface(text: str) -> bool:
    """Whether ``text`` carries a Latin letter and no Chinese character."""
    if text.isascii():
        return any(map(str.isalpha, text))
    return not any(map(is_cjk_character, text)) and any(
        char.isalpha() and unicodedata.name(char, "").startswith("LATIN ")
        for char in text
    )


def _same_casefold(
    names: Iterable[str], sources: Mapping[str, tuple[str, str, str]]
) -> Iterator[tuple[str, str, tuple[str, str, str]]]:
    """Yield ``(key, surface, official)`` for every surface spelled like one of ``names``.

    Only the few names that may gain a synthesized casing ask who else owns
    their casefold key, so the rest of the dictionary is never grouped by it.
    """
    keys = {name.casefold() for name in names}
    for surface, official in sources.items():
        key = surface.casefold()
        if key in keys:
            yield key, surface, official


def case_variant_sources(
    sources: dict[str, tuple[str, str, str]],
    excluded: frozenset[str] = frozenset(),
) -> list[tuple[str, tuple[str, str, str]]]:
    """Return lowercase/uppercase surfaces for case-variant category names.

    A variant is the exact Unicode lower() or upper() of an eligible English
    surface, never a mixed casing. ``sources`` maps each surface to the record
    it already locks to, so a variant inherits exactly the record its official
    casing restores; lower-priority rows sharing that same surface never lock
    and do not block it. Distinct surfaces in any category that share a
    casefold key but lock to different (zh, en) records get no variant, and a
    variant that is itself a dictionary source is left to that exact entry.
    A surface in ``excluded`` gets no variant but still counts for both checks.
    """
    names = [
        (source, official)
        for source, official in sources.items()
        if official[2] in CASE_VARIANT_CATEGORIES
        and source == official[1]
        and source not in excluded
    ]
    records_by_key: dict[str, set[tuple[str, str]]] = {}
    for key, source, official in _same_casefold(
        (name for name, _official in names), sources
    ):
        if is_eligible_lockable(source, official) and _is_latin_surface(source):
            records_by_key.setdefault(key, set()).add((official[0], official[1]))

    variants: list[tuple[str, tuple[str, str, str]]] = []
    emitted: set[str] = set()
    for source, official in names:
        if len(records_by_key.get(source.casefold(), ())) != 1:
            continue
        for variant in (source.lower(), source.upper()):
            if (
                variant != source
                # Do not synthesize this ordinary word as a name alias.
                and variant != "encore"
                and len(variant) == len(source)
                and variant not in sources
                and variant not in emitted
            ):
                emitted.add(variant)
                variants.append((variant, official))
    return variants


def _is_latin_word_char(char: str) -> bool:
    return _is_ascii_word_char(char) or (
        char.isalpha() and unicodedata.name(char, "").startswith("LATIN ")
    )


def has_latin_word_boundaries(text: str, start: int, end: int) -> bool:
    """Reject a Latin-script match glued to surrounding Latin letters or digits.

    Used by case-variant matching and by occurrence scanning of derived
    soft-casing surfaces so ``tuner`` does not match inside ``retuner`` or
    ``tuners``. Adjacent CJK text stays allowed.
    """
    if start > 0 and _is_latin_word_char(text[start - 1]):
        return False
    if end < len(text) and _is_latin_word_char(text[end]):
        return False
    return True


_KIND_EXACT = 0
_KIND_NFKC = 1
_KIND_PLURAL = 2
_KIND_PROJECTED = 3

# (kind, order, match_len, span_source, official, gate_text)
# - EXACT:  span_source == surface, gate_text == surface
# - NFKC:   span_source == raw surface, gate_text == candidate spelling
# - PLURAL: span_source == inflected surface, gate_text == base surface
# - PROJECTED: raw owner, gated on the folded spelling and verified against source
_ACPattern = tuple[int, int, int, str, tuple[str, str], str]


class TermSpanMatcher:
    """Immutable Rust-backed gated Aho-Corasick term span matcher.

    Compiled once per dictionary snapshot (or cached by lockable tuple
    identity for standalone callers) to scan text in native Rust
    ``GatedTermMatcher`` while preserving exact, NFKC-spelling,
    plural-inflection, ``exact_bounds`` priority, boundary-gate, and global
    longest non-overlapping selection semantics of :func:`select_term_spans`.

    With a ``name_boundary`` a selected name that cuts a longer, unrecorded
    name (卡洛 in 卡洛娅) is withdrawn here, before any caller sees the span.
    ``withdrawn=True`` asks for exactly those spans instead, for a reader that
    searches the text by other means.
    """

    __slots__ = (
        "_native",
        "lockable",
        "nfkc_spellings",
        "include_plural",
        "uninflected",
        "name_boundary",
        "pattern_count",
        "state_count",
    )

    def __init__(
        self,
        *,
        lockable: tuple[tuple[str, tuple[str, str]], ...],
        nfkc_spellings: frozenset[str],
        include_plural: bool,
        uninflected: frozenset[str],
        native: Any,
        name_boundary: NameBoundary | None = None,
    ) -> None:
        self.lockable = lockable
        self.nfkc_spellings = nfkc_spellings
        self.include_plural = include_plural
        self.uninflected = uninflected
        self.name_boundary = name_boundary
        self._native = native
        self.pattern_count = int(native.pattern_count())
        self.state_count = int(native.state_count())

    @classmethod
    def build(
        cls,
        lockable: tuple[tuple[str, tuple[str, str]], ...],
        *,
        nfkc_spellings: frozenset[str] = frozenset(),
        include_plural: bool = True,
        uninflected: frozenset[str],
        official_equivalent_sources: frozenset[str] = frozenset(),
        name_boundary: NameBoundary | None = None,
    ) -> TermSpanMatcher:
        """Compile one matcher for ``lockable``.

        ``official_equivalent_sources`` names lockable surfaces that are
        official spellings of their canonical pair without being either
        canonical surface; native ``zh-Hant`` rows are their only producer.
        The native gate calls a pattern official when the matched text equals
        one of its official surfaces, and only an official surface skips the
        Latin-alias boundary rule. Naming such a source as its own Chinese
        surface makes the gate answer official for it, while
        :meth:`_rows_to_spans` still reports the canonical pair from
        ``lockable``.
        """
        def rows() -> Iterator[tuple[str, _ACPattern]]:
            for order, (source, official) in enumerate(lockable):
                if not source:
                    continue
                # The gate only asks whether the matched spelling is one of
                # these two, so the owner's own surface stands for both.
                exact = (
                    (source, "")
                    if source in official or source in official_equivalent_sources
                    else ("", "")
                )
                yield source, (_KIND_EXACT, order, len(source), source, exact, "")
                # Unlike a compatibility alias, a literal owner can compete
                # even when several dictionary surfaces fold to this spelling.
                folded = _nfkc_spelling(source)
                if folded != source:
                    yield folded, (
                        _KIND_PROJECTED, order, len(folded), source, exact, folded
                    )
                if nfkc_spellings:
                    for spelling in spelling_candidates(source):
                        if spelling in nfkc_spellings:
                            yield spelling, (
                                _KIND_NFKC, order, len(spelling), source, official, spelling
                            )
                if include_plural and source not in uninflected and official[1] not in uninflected:
                    for suffix in _plural_suffix_candidates(source, official):
                        inflected = source + suffix
                        yield inflected, (
                            _KIND_PLURAL, order, len(inflected), inflected, (source, ""), source
                        )

        native = build_gated_matcher(rows(), native_lexicon_gate())
        return cls(
            lockable=lockable,
            nfkc_spellings=nfkc_spellings,
            include_plural=include_plural,
            uninflected=uninflected,
            native=native,
            name_boundary=name_boundary,
        )

    def can_serve(
        self,
        *,
        allow_plural_inflection: bool,
        nfkc_spellings: frozenset[str],
        uninflected: frozenset[str],
    ) -> bool:
        if allow_plural_inflection and (
            not self.include_plural
            or (uninflected is not self.uninflected and uninflected != self.uninflected)
        ):
            return False
        if not nfkc_spellings:
            return True
        if (
            nfkc_spellings is self.nfkc_spellings
            or nfkc_spellings == self.nfkc_spellings
        ):
            return True
        return nfkc_spellings <= self.nfkc_spellings

    def _native_nfkc_filter(self, nfkc_spellings: frozenset[str]) -> set[str] | None:
        if (
            nfkc_spellings
            and nfkc_spellings is not self.nfkc_spellings
            and nfkc_spellings != self.nfkc_spellings
        ):
            return set(nfkc_spellings)
        return None

    def _rows_to_spans(
        self,
        rows: Iterable[tuple[int, int, int, str]],
        context_text: str,
        context_offset: int,
        withdrawn: bool,
    ) -> list[TermSpan]:
        lockable = self.lockable
        boundary = self.name_boundary
        if boundary is None:
            if withdrawn:
                return []
        else:
            rows = [
                row
                for row in rows
                if boundary.cuts_longer_name(
                    context_text, context_offset + row[0], context_offset + row[1]
                )
                is withdrawn
            ]
        return [
            TermSpan(
                start=int(start),
                end=int(end),
                source=str(source),
                official=lockable[int(order)][1],
                order=int(order),
            )
            for start, end, order, source in rows
        ]

    def select_spans(
        self,
        text: str,
        context_text: str,
        context_offset: int,
        *,
        allow_plural_inflection: bool = False,
        nfkc_spellings: frozenset[str] = frozenset(),
        withdrawn: bool = False,
    ) -> list[TermSpan]:
        if not text or self.pattern_count == 0:
            return []
        rows = self._native.select_spans(
            text,
            context_text,
            context_offset,
            allow_plural_inflection,
            bool(nfkc_spellings),
            self._native_nfkc_filter(nfkc_spellings),
        )
        return self._rows_to_spans(rows, context_text, context_offset, withdrawn)

    def select_spans_batch(
        self,
        context_text: str,
        segments: Sequence[tuple[str, int]],
        *,
        allow_plural_inflection: bool = False,
        nfkc_spellings: frozenset[str] = frozenset(),
        withdrawn: bool = False,
    ) -> list[list[TermSpan]]:
        """Select term spans across multiple segments sharing ``context_text``."""
        if not segments:
            return []
        if self.pattern_count == 0 or not any(text for text, _offset in segments):
            return [[] for _ in segments]
        batch_rows = self._native.select_spans_batch(
            context_text,
            list(segments),
            allow_plural_inflection,
            bool(nfkc_spellings),
            self._native_nfkc_filter(nfkc_spellings),
        )
        return [
            self._rows_to_spans(rows, context_text, offset, withdrawn)
            for rows, (_text, offset) in zip(batch_rows, segments, strict=True)
        ]

    def select_projected_spans_batch(
        self,
        context_text: str,
        source: str,
        boundaries: Mapping[int, int],
        segments: Sequence[tuple[int, int]],
        excluded: frozenset[str],
        *,
        allow_plural_inflection: bool,
        nfkc_spellings: frozenset[str],
        withdrawn: bool = False,
    ) -> list[list[TermSpan]]:
        """Admit literal and normalized hits before the native overlap decision."""
        rows = self._native.select_projected_spans_batch(
            context_text,
            source,
            list(boundaries.items()),
            list(segments),
            set(excluded),
            allow_plural_inflection,
            bool(nfkc_spellings),
            self._native_nfkc_filter(nfkc_spellings),
        )
        return [
            self._rows_to_spans(batch, context_text, start, withdrawn)
            for batch, (start, _end) in zip(rows, segments, strict=True)
        ]


_MATCHER_CACHE_LOCK = threading.Lock()
_MATCHER_CACHE_MAXSIZE = 8
# Kept as OrderedDict rather than cachetools.LRUCache because superset lookup
# scans entries in MRU-to-LRU order without mutating LRU recency for non-hits.
_MATCHER_CACHE: OrderedDict[
    tuple[int, frozenset[str], bool, frozenset[str]], TermSpanMatcher
] = OrderedDict()


def _get_or_build_matcher(
    lockable: tuple[tuple[str, tuple[str, str]], ...],
    *,
    allow_plural_inflection: bool,
    nfkc_spellings: frozenset[str],
    uninflected: frozenset[str],
) -> TermSpanMatcher:
    lockable_id = id(lockable)
    exact_key = (lockable_id, nfkc_spellings, allow_plural_inflection, uninflected)
    with _MATCHER_CACHE_LOCK:
        cached = _MATCHER_CACHE.get(exact_key)
        if cached is not None and cached.lockable is lockable:
            _MATCHER_CACHE.move_to_end(exact_key)
            return cached
        # Reuse a superset matcher already compiled for the same lockable tuple
        # (for example, one compiled with plural support serving a non-plural call).
        for key, candidate in reversed(_MATCHER_CACHE.items()):
            if (
                key[0] == lockable_id
                and candidate.lockable is lockable
                and candidate.can_serve(
                    allow_plural_inflection=allow_plural_inflection,
                    nfkc_spellings=nfkc_spellings,
                    uninflected=uninflected,
                )
            ):
                _MATCHER_CACHE.move_to_end(key)
                return candidate

    built = TermSpanMatcher.build(
        lockable,
        nfkc_spellings=nfkc_spellings,
        include_plural=allow_plural_inflection,
        uninflected=uninflected,
    )
    with _MATCHER_CACHE_LOCK:
        _MATCHER_CACHE[exact_key] = built
        _MATCHER_CACHE.move_to_end(exact_key)
        while len(_MATCHER_CACHE) > _MATCHER_CACHE_MAXSIZE:
            _MATCHER_CACHE.popitem(last=False)
    return built


def resolve_matcher(
    lockable: tuple[tuple[str, tuple[str, str]], ...],
    *,
    allow_plural_inflection: bool,
    nfkc_spellings: frozenset[str],
    uninflected: frozenset[str],
    matcher: TermSpanMatcher | None,
) -> TermSpanMatcher:
    if matcher is not None and matcher.can_serve(
        allow_plural_inflection=allow_plural_inflection,
        nfkc_spellings=nfkc_spellings,
        uninflected=uninflected,
    ):
        return matcher
    return _get_or_build_matcher(
        lockable,
        allow_plural_inflection=allow_plural_inflection,
        nfkc_spellings=nfkc_spellings,
        uninflected=uninflected,
    )


def select_term_spans(
    text: str,
    lockable: tuple[tuple[str, tuple[str, str]], ...],
    context_text: str,
    context_offset: int,
    *,
    allow_plural_inflection: bool = False,
    nfkc_spellings: frozenset[str] = frozenset(),
    uninflected: frozenset[str],
    matcher: TermSpanMatcher | None = None,
) -> list[TermSpan]:
    """Return the term spans ``text`` locks, ordered by start position.

    ``context_text`` is the surrounding visible text that ``text`` starts at
    ``context_offset`` in; plain text passes itself with offset 0.

    ``allow_plural_inflection`` is the C1 opt-in, default off: when true, a
    bounded trailing English plural (``s``/``es`` per
    ``_plural_suffix_candidates``) is admitted past the exact-surface match
    for exact English surfaces ending in an ASCII letter, with the suffix
    consumed into the span so restore replaces the inflected form whole.
    It is enabled only by the translation paths that already know the target
    is Chinese; every other caller (public ``lock_terms``, the builder's
    exclusion mining) keeps exact current behavior.

    ``nfkc_spellings`` is the runtime's explicit prepared-text opt-in,
    default empty: it holds admissible spellings, not surfaces. Each lockable
    surface contributes its :func:`spelling_candidates` that appear in the
    set, so the span covers the actual matched text while keeping the raw
    dictionary surface. The runtime supplies only spellings that are
    unambiguous and not excluded, decided on the spelling itself;
    the builder measurement and every other caller stay exact.

    ``matcher`` optionally supplies a pre-compiled :class:`TermSpanMatcher`
    owned by the caller's immutable dictionary snapshot, avoiding repeated
    automaton lookup or construction.
    """
    if not text or not lockable:
        return []
    active = resolve_matcher(
        lockable,
        allow_plural_inflection=allow_plural_inflection,
        nfkc_spellings=nfkc_spellings,
        uninflected=uninflected,
        matcher=matcher,
    )
    return active.select_spans(
        text,
        context_text,
        context_offset,
        allow_plural_inflection=allow_plural_inflection,
        nfkc_spellings=nfkc_spellings,
    )


def exact_lockable_source_records(
    entries: Iterable[TermEntry],
) -> dict[str, tuple[str, str, str]]:
    # Preserve an established surface's primary when derived candidates share
    # it. A derived row never displaces the row the dictionary already had;
    # the model path exposes competing pairs separately.
    sources: dict[str, tuple[str, str, str]] = {}
    for entry in sorted(entries, key=is_derived_name_entry):
        if "\n" in entry.zh or "\n" in entry.en:
            continue
        official = (entry.zh, entry.en, entry.category)
        if entry.zh:
            sources.setdefault(entry.zh, official)
        if entry.en:
            sources.setdefault(entry.en, official)
    return sources


def with_meaning(
    choices: tuple[tuple[str, str, str], ...], official: tuple[str, str, str]
) -> tuple[tuple[str, str, str], ...]:
    """``choices`` plus one official pair; a known pair keeps its highest-ranked category."""
    zh, en, category = official
    for index, (known_zh, known_en, known) in enumerate(choices):
        if known_zh == zh and known_en == en:
            if CATEGORY_ORDER.get(category, 999) < CATEGORY_ORDER.get(known, 999):
                return (*choices[:index], official, *choices[index + 1 :])
            return choices
    return (*choices, official)


def model_reference_candidates(
    entries: Iterable[TermEntry],
    sources: dict[str, tuple[str, str, str]],
    excluded: frozenset[str],
    pre_exclusion_sources: dict[str, tuple[str, str, str]] | None = None,
    *,
    uninflected: frozenset[str],
) -> ReferenceCandidates:
    """Keep competing official pairs and soft casing of derived names.

    Exact owners and the free-text exclusions still win. Only derived names gain
    additional spellings here; they never enter deterministic locking.

    ``pre_exclusion_sources`` carries the pre-exclusion exact surface map so
    excluding one cased surface in a shared casefold key continues to block
    derived soft-spelling synthesis while keeping excluded surfaces out of
    lockable sources and reference candidates.

    A surface whose rows agree on ``(zh, en)`` has one meaning however many
    tables carry it: 今汐 appears in several tables and yields one reference
    line, keeping the highest ``CATEGORY_ORDER`` category. Different pairs
    stay separate candidates so the model chooses by context instead of a hard
    replacement.
    """
    ordered_entries = sorted(entries, key=is_derived_name_entry)
    folded_sources = (
        exact_lockable_source_records(ordered_entries)
        if pre_exclusion_sources is None
        else pre_exclusion_sources
    )
    candidates: ReferenceCandidates = {}
    for entry in ordered_entries:
        official = (entry.zh, entry.en, entry.category)
        alone = (official,)
        for surface in (entry.zh, entry.en):
            if (
                surface in sources
                and surface not in excluded
                and is_eligible_lockable(surface, official)
            ):
                known = candidates.get(surface)
                candidates[surface] = with_meaning(known, official) if known else alone

    derived = [
        entry
        for entry in ordered_entries
        if is_derived_name_entry(entry)
        and entry.en not in excluded
        and _is_latin_surface(entry.en)
    ]
    folded_owners: dict[str, set[tuple[str, str]]] = {}
    for mapping in (folded_sources, sources):
        for key, _surface, owner in _same_casefold((e.en for e in derived), mapping):
            folded_owners.setdefault(key, set()).add((owner[0], owner[1]))
    for entry in derived:
        if len(folded_owners.get(entry.en.casefold(), ())) > 1:
            continue
        # Include established meanings with the same original surface
        # (Tuner the speaker and Tuner the material), not one winner.
        meanings = candidates.get(
            entry.en, ((entry.zh, entry.en, entry.category),)
        )
        forms = (
            (entry.en,)
            if entry.en in uninflected
            else (entry.en, *plural_forms(entry.en))
        )
        for form in forms:
            for spelling in (form.lower(), form.upper()):
                if (
                    spelling == form
                    or spelling in sources
                    or spelling in folded_sources
                    or spelling in excluded
                    or len(spelling) != len(form)
                ):
                    continue
                for official in meanings:
                    if is_eligible_lockable(spelling, official):
                        candidates[spelling] = with_meaning(
                            candidates.get(spelling, ()), official
                        )
    return candidates


# A case-relaxed spelling is looked up per word sequence, never per character,
# so the scan cost follows the words in the text instead of the dictionary. A
# word keeps its internal apostrophe, so the ``re`` of ``they're`` is never a
# word of its own.
SOFT_CASING_MAX_WORDS = 6
_SOFT_CASING_WORD_RE = re.compile(r"[^\W_]+(?:['\u2019][^\W_]+)*")


@dataclass(frozen=True)
class SoftCasingMatch:
    """One case-relaxed occurrence of an official English spelling in text."""

    start: int
    end: int
    spelling: str
    pairs: tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class SoftCasingReferenceIndex:
    """Case-folded official English spellings, consulted per request segment.

    The runtime already carries an Aho-Corasick ``TermSpanMatcher`` for every
    exact and plural surface. Synthesizing every case-relaxed spelling of the
    dictionary into that automaton would double it, so this index answers the
    same question the other way around: the text's own word sequences are
    looked up, and only the spellings the text actually contains cost anything.

    A spelling never locks. It reaches the model as a reference, gated by the
    paragraph rules in ``term_preparation``.
    """

    spellings: Mapping[str, tuple[tuple[str, str], ...]]
    max_words: int

    def __bool__(self) -> bool:
        return bool(self.spellings)

    def matches(
        self,
        text: str,
        context_text: str | None = None,
        context_offset: int = 0,
    ) -> tuple[SoftCasingMatch, ...]:
        """Return every case-relaxed official spelling occurring in ``text``.

        Consecutive words only join into a phrase across a single space, so a
        match always lands on whole words and never inside ``retuner``. Both a
        phrase and its own prefix are returned when the dictionary holds both;
        the caller takes the longest because that is the existing span rule.

        ``context_text`` is the surrounding visible text that ``text`` starts at
        ``context_offset`` in (plain callers omit both and use ``text`` itself),
        because a segment boundary is not a word boundary: with ``<b>Echo</b>s``
        the visible segment holds ``Echo`` while the visible context reads
        ``Echos``, and only the context can see the glued ``s``. The same gate as
        every other non-exact spelling applies (``has_latin_word_boundaries``).
        """
        if not text or not self.spellings:
            return ()
        full_context = text if context_text is None else context_text
        words = [
            (match.start(), match.end(), match.group(0).casefold())
            for match in _SOFT_CASING_WORD_RE.finditer(text)
        ]
        found: list[SoftCasingMatch] = []
        for index, (start, _end, _word) in enumerate(words):
            parts: list[str] = []
            previous_end = 0
            for offset in range(self.max_words):
                position = index + offset
                if position >= len(words):
                    break
                word_start, word_end, folded = words[position]
                if offset and text[previous_end:word_start] != " ":
                    break
                previous_end = word_end
                parts.append(folded)
                pairs = self.spellings.get(" ".join(parts))
                if pairs is None:
                    continue
                if not has_latin_word_boundaries(
                    full_context,
                    context_offset + start,
                    context_offset + word_end,
                ):
                    continue
                found.append(
                    SoftCasingMatch(
                        start=start,
                        end=word_end,
                        spelling=text[start:word_end],
                        pairs=pairs,
                    )
                )
        return tuple(found)


def soft_casing_reference_index(
    entries: Iterable[TermEntry],
    excluded: frozenset[str] = frozenset(),
    *,
    uninflected: frozenset[str],
) -> SoftCasingReferenceIndex:
    """Index established official English surfaces by case-folded spelling.

    Only an established row's own English surface participates: a derived name
    already reaches the model through ``model_reference_candidates``, and a
    surface in ``excluded`` is either an official-corpus census ordinary word
    or a system/interface generic speaker label, so it stays out of every
    channel as before.
    Each surface contributes itself and its bounded plural (``english_plural``
    is the single rule for that), so ``Waveplate`` covers ``waveplates``.

    Competing pairs under one folded spelling stay separate alternatives; the
    caller renders one reference line per meaning instead of choosing by
    iteration order.
    """
    spellings: dict[str, tuple[tuple[str, str], ...]] = {}
    max_words = 1
    for entry in entries:
        english = entry.en
        if not english or "\n" in english or english in excluded:
            continue
        if is_derived_name_entry(entry):
            continue
        if not _is_latin_surface(english):
            continue
        if not is_eligible_lockable(english, (entry.zh, entry.en, entry.category)):
            continue
        pair = (entry.zh, entry.en)
        forms = (
            (english,)
            if english in uninflected
            else (english, *plural_forms(english))
        )
        for form in forms:
            words = _SOFT_CASING_WORD_RE.findall(form)
            # A spelling is only referenced when its own words, joined the way
            # the scan joins them, rebuild it exactly. ``Type-S Restorative``
            # and ``No. 1`` would otherwise become the space spellings
            # ``type s restorative`` / ``no 1``, which match text the official
            # surface never matches.
            if (
                not words
                or len(words) > SOFT_CASING_MAX_WORDS
                or " ".join(words) != form
            ):
                continue
            key = " ".join(words).casefold()
            known = spellings.get(key, ())
            if pair not in known:
                spellings[key] = (*known, pair)
                max_words = max(max_words, len(words))
    return SoftCasingReferenceIndex(spellings=spellings, max_words=max_words)


def exact_lockable_sources(
    entries: Iterable[TermEntry],
) -> tuple[tuple[str, tuple[str, str]], ...]:
    """Return the eligible exact dictionary surfaces free text can lock.

    This is the runtime lockable set before case variants and free-text
    exclusions, in runtime order, for the builder's corpus measurement.
    """
    return tuple(
        (source, (official[0], official[1]))
        for source, official in exact_lockable_source_records(entries).items()
        if is_eligible_lockable(source, official)
    )


# Priority is stable across DB row orders. More specific labels win duplicate pairs.
_LABELS = (
    "共鸣者", "武器", "合鸣效果", "鸣潮任务分类", "技能类型", "属性", "游戏专词",
    "鸣潮地点", "声骸", "技能", "加载提示标题", "相机", "游戏道具", "角色/说话人",
    "游戏文献/设定", "探索工具", "外观", "称号", "属性词条", "角色标签", "势力",
    "生物", "界面/活动短语", "玩家常用词",
)
_CATEGORY_LABELS = {
    "resonator": "共鸣者", "weapon": "武器", "sonata_effect": "合鸣效果",
    "sonata_fetter": "合鸣效果", "element": "属性", "echo": "声骸", "monster": "声骸",
    "lore_tip": "加载提示标题", "camera": "相机", "item": "游戏道具", "lore_item": "游戏道具",
    "speaker": "角色/说话人", "mentioned_npc": "角色/说话人", "exploration_tool": "探索工具",
    "outfit": "外观", "player_title": "称号", "property": "属性词条", "role_tag": "角色标签",
    "influence": "势力", "animal": "生物", "official_phrase": "界面/活动短语",
    "community_expression": "玩家常用词",
    **dict.fromkeys(("location", "area", "geography", "country"), "鸣潮地点"),
    **dict.fromkeys(("lore_doc", "lore_story", "lore_term"), "游戏文献/设定"),
    **dict.fromkeys(("skill", "combat_skill", "resonance_ability", "resonant_chain", "weapon_passive"), "技能"),
}
_GRAMMAR = frozenset(("it", "everyone", "nearby", "talk", "旁边", "交谈", "众人"))


def _term_label(row: TermEntry) -> str:
    if row.category == "core_term":
        path = row.source_file.lower()
        if row.text_key.startswith("QuestType_") or "/questtype/" in path:
            return "鸣潮任务分类"
        if "skilltype.json" in path:
            return "技能类型"
        if "elementinfo.json" in path:
            return "属性"
    return _CATEGORY_LABELS.get(row.category, "游戏专词")


@dataclass(frozen=True, slots=True)
class GlossarySense:
    source: str
    target: str
    category: str
    label: str = ""
    entity_id: str | None = None
    trust_tier: TrustTier | None = None
    uppercase: bool = False
    canonical: str = ""


@dataclass(frozen=True, slots=True)
class GlossaryReference:
    source: str
    zh: str
    en: str
    category: str
    label: str
    entity_id: str | None = None
    trust_tier: TrustTier | None = None


def _apostrophes(text: str) -> str:
    return text.replace("’", "'").replace("‘", "'")


def _source_spans(raw: str, nfkc: str, *, casefold: bool) -> list[tuple[int, int]]:
    """Project each folded scalar back to its contributing source interval."""
    # NFKD(raw) and NFD(NFKC(raw)) have the same components. Canonical
    # reordering is stable for equal components, so consume each in source
    # order. This also handles composition across starters (Hangul Jamo).
    origins: dict[str, deque[int]] = defaultdict(deque)
    for index, char in enumerate(raw):
        for part in unicodedata.normalize("NFKD", char):
            origins[part].append(index)

    spans = []
    for char in nfkc:
        indices = [origins[part].popleft() for part in unicodedata.normalize("NFD", char)]
        span = min(indices), max(indices) + 1
        spans.extend([span] * (len(char.casefold()) if casefold else 1))
    return spans


class UnifiedLexiconScanner:
    """Two directional automata built once per validated dictionary/KB pair."""

    def __init__(
        self,
        entries: Sequence[TermEntry],
        traditional: Sequence[tuple[int, str, str]],
        exclusions: frozenset[str],
        knowledge: Iterable[tuple[bool, GlossarySense]] = (),
    ) -> None:
        excluded_en = {s.casefold() for s in exclusions}
        tables: tuple[dict[str, dict[str, GlossarySense]], ...] = ({}, {})

        def add(english: bool, sense: GlossarySense, *, single: bool = False) -> None:
            surface = _apostrophes(unicodedata.normalize("NFKC", sense.source)).strip()
            target = sense.target.strip()
            if target.startswith("【") and target.endswith("】") and len(target) > 2:
                target = target[1:-1]
            if not target or any(c in surface or c in target for c in "\r\n"):
                return
            if len(surface) < 2 and not (single and surface and is_cjk_character(surface)):
                return
            if english and not any(c.isalpha() for c in surface):
                return
            key = surface.casefold() if english else fold_hant(surface)
            if key in _GRAMMAR:
                return
            if sense.category in ("speaker", "item", "lore_item", "official_phrase"):
                if (key in excluded_en if english else surface in exclusions or key in exclusions):
                    return
            table = tables[english]
            if sense.category == "camera" and key not in table:
                return
            bucket = table.setdefault(key, {})
            if sense.category == "official_phrase" and bucket:
                if next(iter(bucket.values())).category != "official_phrase":
                    return
            label = sense.label or _CATEGORY_LABELS.get(sense.category, "游戏专词")
            target_key = target.casefold() if target.isascii() else fold_hant(target)
            old = bucket.get(target_key)
            if old is None or _LABELS.index(label) < _LABELS.index(old.label):
                bucket[target_key] = replace(
                    sense, source=surface, target=target, label=label,
                    uppercase=sense.uppercase and (old is None or old.uppercase),
                )

        categories: dict[str, set[str]] = {}
        by_id = {row.id: row for row in entries}
        for row in entries:
            label = _term_label(row)
            add(False, GlossarySense(row.zh, row.en, row.category, label, canonical=row.zh), single=row.category == "resonator")
            add(True, GlossarySense(row.en, row.zh, row.category, label, canonical=row.en))
            categories.setdefault(row.en, set()).add(row.category)
        for term_id, hant, _ in traditional:
            owner = by_id.get(term_id)
            if owner is None:
                continue
            add(False, GlossarySense(
                hant, owner.en, owner.category, _term_label(owner), canonical=owner.zh,
            ), single=owner.category == "resonator")
        for name, cats in categories.items():
            if not admits_number_inflection(cats):
                continue
            key = _apostrophes(unicodedata.normalize("NFKC", name)).strip().casefold()
            if key in tables[1]:
                for plural in plural_forms(name):
                    if plural.casefold() != key:
                        for base in tuple(tables[1][key].values()):
                            add(True, replace(base, source=plural))
        # The reader emits entities and aliases before camera senses and gap fillers.
        for english, sense in knowledge:
            add(english, sense, single=not english and sense.category == "resonator")

        # Equal-length overlaps use pattern order in the native selector.
        # Sort by folded spelling, independently of SQLite insertion order.
        self._scanners: list[TermScanner] = []
        self._senses: list[list[tuple[GlossarySense, ...]]] = []
        for table in tables:
            keys = sorted(table)
            self._scanners.append(TermScanner(keys))
            self._senses.append([
                tuple(sorted(table[key].values(), key=lambda s: (_LABELS.index(s.label), s.target)))
                for key in keys
            ])

    def scan(self, text: str, *, to_chinese: bool) -> tuple[GlossaryReference, ...]:
        raw = _apostrophes(text)
        nfkc = unicodedata.normalize("NFKC", raw)
        normalized = nfkc.casefold() if to_chinese else fold_hant(nfkc)
        # NFKC can compose and expand within the same string. Only after
        # ruling out NFKC changes is the length check sufficient: casefold
        # never contracts and fold_hant is one-to-one.
        spans = None
        if nfkc != raw or len(normalized) != len(nfkc):
            spans = _source_spans(raw, nfkc, casefold=to_chinese)
        seen: set[int] = set()
        result: list[GlossaryReference] = []
        for start, end, idx in self._scanners[to_chinese].scan_and_select(normalized):
            if idx in seen:
                continue
            if to_chinese:
                neighbors = normalized[max(0, start - 1):start] + normalized[end:end + 1]
                if any(ch.isascii() and ch.isalnum() for ch in neighbors):
                    continue
            if spans is None:
                source = raw[start:end]
            else:
                matched = spans[start:end]
                source = raw[min(a for a, _ in matched):max(b for _, b in matched)]
            choices = [
                s for s in self._senses[to_chinese][idx]
                if (not s.uppercase or source.isupper())
                and (not to_chinese or s.category != "official_phrase" or source[0].isupper())
            ]
            if choices:
                seen.add(idx)
                display = choices[0].source if to_chinese else source
                for sense in choices[:3]:
                    canonical = sense.canonical or display
                    zh, en = (sense.target, canonical) if to_chinese else (canonical, sense.target)
                    result.append(GlossaryReference(
                        display, zh, en, sense.category, sense.label, sense.entity_id, sense.trust_tier,
                    ))
        return tuple(result)
