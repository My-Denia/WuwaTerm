"""Unicode-scalar sentence, core, and paragraph span helpers.

Thin FFI façade over the Rust ``_wuwaterm_text_kernel`` extension shared across
``segmentation``, ``review``, ``translation_plan``, and ``sentence`` so pure
text matching and plan construction never depend on SQLite-backed review or
dictionary storage. All offsets are Unicode scalar indices (Python ``str``
indices).
"""

from __future__ import annotations

import re
from typing import cast

from . import native_kernel as _native_kernel
from .normalize import LINE_BREAKS

# Clause delimiters shared across pure matching helpers. An ASCII `.` or `,`
# flanked by digits on both sides (`1.5`, `1,000`) is a decimal point or
# thousands separator rather than a clause break; trailing `.` / `,` after a
# number (`1.5. Next`, `1,000, Next`) still splits. Kept separate from
# ``sentence_ranges_v2`` so the segmentation-v1 contract cannot drift.
CLAUSE_END_RE = re.compile(r"(?<![0-9])[.,]|[.,](?![0-9])|[，;；。！!？?、\n\r]")

# Exactly the scalars of the spec (docs/segmentation-v1.md); str.isspace() has a
# different set.
WHITESPACE: frozenset[str] = frozenset(
    "\t\n\x0b\x0c\r \u00a0\u1680"
    + "".join(chr(code) for code in range(0x2000, 0x200B))
    + "\u2028\u2029\u202f\u205f\u3000"
)


def sentence_ranges(text: str) -> list[tuple[int, int]]:
    """V1 sentence ranges splitting on terminators and newlines."""
    return cast(list[tuple[int, int]], _native_kernel.require_native_module().sentence_ranges(text))


def sentence_ranges_v2(text: str) -> list[tuple[int, int]]:
    """V2 sentence ranges, keeping decimal punctuation inside a sentence."""
    return cast(
        list[tuple[int, int]], _native_kernel.require_native_module().sentence_ranges_v2(text)
    )


def review_sentence_ranges_v2(text: str) -> list[tuple[int, int]]:
    """Review-v2 sentence ranges: a list label does not end a sentence."""
    return cast(
        list[tuple[int, int]],
        _native_kernel.require_native_module().review_sentence_ranges_v2(text),
    )


def segment_core(text: str, start: int, end: int) -> tuple[int, int]:
    """Core of [start, end): WS trimmed; an all-WS region has core (start, start)."""
    return cast(
        tuple[int, int], _native_kernel.require_native_module().segment_core(text, start, end)
    )


def paragraph_ranges(text: str) -> list[tuple[int, int]]:
    """Paragraph regions; empty when the text has no non-WS scalar."""
    return cast(
        list[tuple[int, int]], _native_kernel.require_native_module().paragraph_ranges(text)
    )


_CLAUSE_BREAK_RE = re.compile(r"[;；]")


def clause_units(text: str) -> tuple[tuple[int, int], ...]:
    """Non-empty sentences and semicolon clauses as trimmed ranges.

    The shared view of "one clause" used by contextual position checks: a
    sentence from ``sentence_ranges_v2`` split again at ``;``/``；`` so a fix in
    one semicolon clause is judged against that clause alone.
    """
    units: list[tuple[int, int]] = []
    for start, end in sentence_ranges_v2(text):
        clause_start = start
        for match in _CLAUSE_BREAK_RE.finditer(text, start, end):
            core_start, core_end = segment_core(text, clause_start, match.start())
            if core_start < core_end:
                units.append((core_start, core_end))
            clause_start = match.end()
        core_start, core_end = segment_core(text, clause_start, end)
        if core_start < core_end:
            units.append((core_start, core_end))
    return tuple(units)


def paragraph_spans(
    text: str,
    *,
    single_newline_paragraphs: bool = False,
) -> tuple[tuple[int, int], ...]:
    """Group original line ranges, ignoring blank lines outside the body.

    Plain text without context uses line-level admission only when no blank
    line separates two non-empty lines. Context and protected requests keep
    single line breaks inside the same paragraph.
    """
    lines: list[tuple[int, int]] = []
    paragraphs: list[tuple[int, int]] = []
    offset = 0
    new_paragraph = True
    for line in text.splitlines(keepends=True):
        end = offset + len(line.rstrip(LINE_BREAKS))
        if line.isspace():
            new_paragraph = True
        else:
            if single_newline_paragraphs:
                lines.append((offset, end))
            if new_paragraph:
                paragraphs.append((offset, end))
            else:
                paragraphs[-1] = (paragraphs[-1][0], end)
            new_paragraph = False
        offset += len(line)
    if single_newline_paragraphs and len(paragraphs) == 1:
        return tuple(lines)
    return tuple(paragraphs) or ((0, len(text)),)
