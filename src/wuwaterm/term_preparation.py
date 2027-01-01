"""Prepare selected terms for translation without owning the model or database.

Plain and protected text share span decisions and placeholder numbering. The
caller supplies a dictionary snapshot and controls whether prepared plain text
may use its admissible NFKC spellings.
"""

from __future__ import annotations

import bisect
import secrets
from collections.abc import Sequence
from dataclasses import dataclass

from .normalize import has_cjk, match_view
from .protected_text import PLACEHOLDER_PREFIX, ProtectedText
from .term_matching import GlossaryReference
from .term_matching import TermSpan, TermSpanMatcher

TermReference = GlossaryReference
Lock = tuple[str, str, str]


class _ShiftMap:
    """Prefix sums of placeholder replacements for O(log n) coordinate shifts.

    A replacement pairs the source end offset of a locked span with the length
    delta the placeholder added at that offset. Selected spans are ordered and
    disjoint, so the offsets rise and a coordinate's model position is the sum
    of the deltas at or before it. Keeping the running total once answers every
    later lookup with one binary search instead of another linear sum.
    """

    __slots__ = ("_edges", "_cumulative")

    def __init__(self, replacements: Sequence[tuple[int, int]]) -> None:
        edges: list[int] = []
        cumulative: list[int] = []
        total = 0
        for edge, delta in replacements:
            total += delta
            edges.append(edge)
            cumulative.append(total)
        self._edges = edges
        self._cumulative = cumulative

    def at(self, position: int) -> int:
        """Total delta applied at or before ``position``."""
        index = bisect.bisect_right(self._edges, position) - 1
        return self._cumulative[index] if index >= 0 else 0

    def shifted(self, position: int) -> int:
        """Model-text coordinate of a source coordinate."""
        return position + self.at(position)


@dataclass(frozen=True)
class PreparedTerms:
    locked_text: str
    locks: tuple[Lock, ...]


def new_placeholder_prefix(source_text: str) -> str:
    while True:
        prefix = f"{PLACEHOLDER_PREFIX}TERM_{secrets.token_hex(8)}_"
        if prefix not in source_text:
            return prefix


def _span_matches_surface_set(span: TermSpan, surfaces: frozenset[str]) -> bool:
    """Return whether ``span`` or its canonical English surface belongs to ``surfaces``."""
    if not surfaces:
        return False
    if span.source in surfaces:
        return True
    return (
        span.source != span.official[0]
        and not has_cjk(span.source)
        and span.official[1] in surfaces
    )


def without_cut_names(text: str, matcher: TermSpanMatcher) -> str:
    """Mask withdrawn dictionary names without changing retrieval offsets."""
    if not has_cjk(text):
        return text
    normalized, original, _ = match_view(text)
    if normalized == text:
        spans = matcher.select_spans(
            text, text, 0, allow_plural_inflection=False,
            nfkc_spellings=matcher.nfkc_spellings, withdrawn=True,
        )
    else:
        spans, = matcher.select_projected_spans_batch(
            normalized, text, original, [(0, len(normalized))],
            getattr(matcher.lockable, "excluded_sources", frozenset()),
            allow_plural_inflection=False, nfkc_spellings=matcher.nfkc_spellings,
            withdrawn=True,
        )
    if not spans:
        return text
    masked = list(text)
    for span in spans:
        start, end = span.start, span.end
        if original:
            start, end = original[start], original[end]
        masked[start:end] = "\ufffc" * (end - start)
    return "".join(masked)


def _substitute(
    text: str, spans: Sequence[TermSpan], reference_only: frozenset[str],
    prefix: str, locks: list[Lock],
) -> str:
    parts: list[str] = []
    start = 0
    for span in spans:
        if _span_matches_surface_set(span, reference_only):
            continue
        placeholder = f"{prefix}{len(locks):04d}__"
        parts.extend((text[start:span.start], placeholder))
        locks.append((placeholder, *span.official))
        start = span.end
    parts.append(text[start:])
    return "".join(parts)


def prepare_term_segment(
    text: str, *, matcher: TermSpanMatcher, reference_only: frozenset[str],
    allow_plural_inflection: bool, nfkc_spellings: frozenset[str],
    placeholder_prefix: str,
) -> PreparedTerms:
    """Substitute only deterministic dictionary matches for offline translation."""
    spans = matcher.select_spans(
        text, text, 0, allow_plural_inflection=allow_plural_inflection,
        nfkc_spellings=nfkc_spellings,
    )
    locks: list[Lock] = []
    result = _substitute(text, spans, reference_only, placeholder_prefix, locks)
    return PreparedTerms(result, tuple(locks))


def prepare_protected_terms(
    protected: ProtectedText, *, matcher: TermSpanMatcher, reference_only: frozenset[str],
    allow_plural_inflection: bool, nfkc_spellings: frozenset[str],
    placeholder_prefix: str,
) -> PreparedTerms:
    """Scan visible runs together so word boundaries see through markup."""
    context: list[str] = []
    segments: list[tuple[str, int]] = []
    offset = 0
    for index, segment in enumerate(protected.visible_segments):
        segments.append((segment, offset))
        context.append(segment)
        offset += len(segment)
        if index < len(protected.structures):
            visible = protected.structures[index].visible_context
            context.append(visible)
            offset += len(visible)
    batches = matcher.select_spans_batch(
        "".join(context), segments, allow_plural_inflection=allow_plural_inflection,
        nfkc_spellings=nfkc_spellings,
    )
    locks: list[Lock] = []
    replaced = tuple(
        _substitute(segment, spans, reference_only, placeholder_prefix, locks)
        for segment, spans in zip(protected.visible_segments, batches, strict=True)
    )
    return PreparedTerms(protected.for_model(replaced), tuple(locks))
