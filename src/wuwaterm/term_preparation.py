"""Prepare offline dictionary substitutions and mask withdrawn names."""

from __future__ import annotations

import secrets
from dataclasses import dataclass

from .normalize import has_cjk, match_view
from .protected_text import PLACEHOLDER_PREFIX
from .term_matching import GlossaryReference, TermSpan, TermSpanMatcher

TermReference = GlossaryReference
Lock = tuple[str, str, str]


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
    parts: list[str] = []
    start = 0
    for span in spans:
        if _span_matches_surface_set(span, reference_only):
            continue
        placeholder = f"{placeholder_prefix}{len(locks):04d}__"
        parts.extend((text[start:span.start], placeholder))
        locks.append((placeholder, *span.official))
        start = span.end
    parts.append(text[start:])
    return PreparedTerms("".join(parts), tuple(locks))
