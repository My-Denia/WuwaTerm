"""Project document choices and personal references into one unit's context."""

from __future__ import annotations

from bisect import bisect_right
from collections.abc import Sequence
from dataclasses import dataclass
from operator import attrgetter

from . import semantic_review_contract as contract
from .segmentation import Segment
from .semantic_review import Precedent
from .termbase import (
    MAX_USER_GLOSSARY_REFERENCES,
    UserGlossaryReference,
    reference_within_bounds,
)
from .text_spans import WHITESPACE, find_surface, simple_fold
from .translation_plan import (
    MAX_MEMORY_REFERENCES,
    MemoryReference,
    MemoryReferenceMatchKind,
)


@dataclass(frozen=True)
class Choice:
    start: int
    end: int
    choice: str
    rendering: str | None = None


@dataclass(frozen=True)
class Example:
    start: int
    end: int
    source: str
    target: str
    match_kind: MemoryReferenceMatchKind


# ECMAScript whitespace includes the byte order mark.
_SPACE = WHITESPACE | {"\ufeff"}
_TRIM = "".join(_SPACE)


def _snippet(source: str, span: Choice, sentences: list[tuple[int, int]]) -> str:
    """Keep the containing sentence, centring a bounded window on long spans."""
    limit = contract.MAX_PRECEDENT_SNIPPET_SCALARS
    i = bisect_right(sentences, (span.start, len(source))) - 1
    if i >= 0 and span.end <= sentences[i][1]:
        lo, hi = sentences[i]
    else:
        lo, hi = max(0, span.start - limit), min(len(source), span.end + limit)
    while lo < span.start and source[lo] in _SPACE:
        lo += 1
    while hi > span.end and source[hi - 1] in _SPACE:
        hi -= 1
    left = (limit - (span.end - span.start)) // 2
    lo = max(lo, min(span.start - left, hi - limit))
    return source[lo : min(hi, lo + limit)]


def _earlier_choices(
    segments: Sequence[Segment],
    index: int,
    choices: tuple[Choice, ...],
) -> list[tuple[Choice, int]]:
    """Valid choices wholly inside an earlier segment, nearest occurrence first."""
    if not choices or not 0 < index < len(segments):
        return []
    limit = segments[index].core_start
    valid: list[tuple[Choice, int]] = []
    for item in choices:
        if not (0 <= item.start < item.end <= limit):
            continue
        if item.end - item.start > contract.MAX_PRECEDENT_SURFACE_SCALARS:
            continue
        if item.choice not in contract.PRECEDENT_CHOICES:
            continue
        if item.choice == "not_a_term":
            if item.rendering is not None:
                continue
        elif (
            not item.rendering
            or len(item.rendering) > contract.MAX_PRECEDENT_RENDERING_SCALARS
        ):
            continue
        earlier = (
            bisect_right(segments, item.start, hi=index, key=attrgetter("core_start"))
            - 1
        )
        if earlier < 0 or item.end > segments[earlier].core_end:
            continue
        valid.append((item, earlier))
    valid.sort(key=lambda pair: (-pair[0].end, -pair[0].start))
    return valid


def select_explicit_renderings(
    source: str,
    segments: Sequence[Segment],
    index: int,
    choices: tuple[Choice, ...],
) -> tuple[tuple[str, str], ...]:
    """Earlier human rendering choices, nearest occurrence first."""
    return tuple(
        (source[item.start : item.end], item.rendering)
        for item, _ in _earlier_choices(segments, index, choices)
        if item.choice != "not_a_term" and item.rendering
    )


def select_precedents(
    source: str,
    segments: Sequence[Segment],
    index: int,
    choices: tuple[Choice, ...],
    sentences: list[tuple[int, int]],
) -> tuple[Precedent, ...]:
    """Prefer recurring surfaces, then the nearest earlier occurrence per decision."""
    valid = _earlier_choices(segments, index, choices)
    if not valid:
        return ()
    current = segments[index]
    core = source[current.core_start : current.core_end]
    found: dict[tuple[str, str, str | None], tuple[Choice, int]] = {}
    for item, earlier in valid:
        key = (source[item.start : item.end], item.choice, item.rendering)
        found.setdefault(key, (item, earlier))

    # Only compute snippets for the selected occurrences. Sentence boundaries
    # belong to the whole document, even when a unit cuts through a sentence.

    def priority(key: tuple[str, str, str | None]) -> tuple[bool, int, int]:
        item, _ = found[key]
        return key[0] not in core, -item.end, -item.start

    result = []
    for key in sorted(found, key=priority)[: contract.MAX_PRECEDENTS]:
        item, earlier = found[key]
        offset = segments[earlier].core_start
        result.append(
            Precedent(
                key[0],
                item.choice,
                item.rendering,
                _snippet(source, item, sentences),
                earlier,
                item.start - offset,
                item.end - offset,
            )
        )
    return tuple(result)


def select_glossary(
    core: str, to_chinese: bool, glossary: tuple[UserGlossaryReference, ...]
) -> tuple[UserGlossaryReference, ...]:
    """Order by first match, preserving local termbase order for ties."""
    if not core or not glossary:
        return ()
    text = simple_fold(core)
    direction = "zh" if to_chinese else "en"
    matches = []
    for entry in glossary:
        if entry.direction != direction or not reference_within_bounds(entry):
            continue
        if not all(
            field.strip(_TRIM) for field in (entry.id, entry.source, entry.target)
        ):
            continue
        start = find_surface(text, simple_fold(entry.source))
        if start >= 0:
            matches.append((start, entry))
    selected: dict[str, UserGlossaryReference] = {}
    for _, entry in sorted(matches, key=lambda hit: hit[0]):
        selected.setdefault(entry.source.strip(_TRIM).lower(), entry)
        if len(selected) == MAX_USER_GLOSSARY_REFERENCES:
            break
    return tuple(selected.values())


def select_examples(
    segment: Segment, examples: tuple[Example, ...]
) -> tuple[MemoryReference, ...]:
    """Keep editor paragraph priority when translation units split or join paragraphs."""
    result = []
    for item in examples:
        if item.start < segment.end and segment.start < item.end:
            result.append(MemoryReference(item.source, item.target, item.match_kind))
            if len(result) == MAX_MEMORY_REFERENCES:
                break
    return tuple(result)
