"""Optional native Rust text-kernel loader with transparent pure-Python fallback.

This module provides a single pure-algorithm entry point for ``text_spans``,
``segmentation-v1`` / ``segmentation-v1-gaps``, Unicode scalar <-> UTF-16
coordinate conversion, and multi-pattern Aho-Corasick term scanning.

If the optional compiled PyO3 extension ``_wuwaterm_text_kernel`` (built from
``crates/wuwaterm-text-kernel-py``) is installed and not disabled via
``WUWATERM_DISABLE_NATIVE_KERNEL=1``, calls delegate to the Rust kernel.
Otherwise every entry point transparently falls back to pure Python with
identical Unicode-scalar semantics and zero native build requirements.

The Rust core freezes Python 3.12's Unicode 15.0.0 ``str.isdigit()`` table.
On a runtime with a different Unicode database (Python 3.11 reports 14.0.0)
the difference is derived from the running interpreter and installed into the
kernel once, so the native path follows the runtime instead of being disabled.
The pure-Python Aho-Corasick fallback is the shared
``wuwaterm.term_matching.AhoCorasickAutomaton``, not a second implementation.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import Literal, cast

from . import native_gate as _native_gate
from . import segmentation as _py_segmentation
from . import structural_checks as _structural_checks
from . import text_spans as _py_text_spans
from .segmentation import (
    GAP_SEGMENTATION_VERSION as GAP_SEGMENTATION_VERSION,
    Region,
    SEGMENTATION_VERSION as SEGMENTATION_VERSION,
    SEGMENT_LIMIT,
    Segment,
    SegmentPair,
)
from .structural_checks import (
    STRUCTURE_CHECK_VERSION as STRUCTURE_CHECK_VERSION,
    SegmentStructureReport,
    StructureFinding as StructureFinding,
    StructureLayout as StructureLayout,
    StructureSpan as StructureSpan,
)
from .term_matching import AhoCorasickAutomaton

# Re-exported for the existing adapter API.
_DIGIT_PARITY_PROBES = _native_gate.DIGIT_PARITY_PROBES
_RUST_DIGIT_UNICODE_VERSION = _native_gate.RUST_DIGIT_UNICODE_VERSION
_compress_ranges = _native_gate.compress_ranges
_configure_native_digit_table = _native_gate.configure_native_digit_table
_load_digit_safe_native_module = _native_gate.load_digit_safe_native_module
_load_native_module = _native_gate.load_native_module
_native_digit_parity_ok = _native_gate.native_digit_parity_ok
_runtime_digit_codepoints = _native_gate.runtime_digit_codepoints
kernel_backend = _native_gate.kernel_backend
native_kernel_available = _native_gate.native_kernel_available
reset_native_kernel_cache = _native_gate.reset_native_kernel_cache

BackendName = Literal["native", "python"]


def scalar_to_utf16(text: str, scalar: int, *, prefer_native: bool = True) -> int:
    """Convert a Unicode scalar offset in ``text`` to a UTF-16 code-unit offset."""
    if scalar < 0:
        raise ValueError("scalar offset must be non-negative")
    mod = _load_native_module() if prefer_native else None
    if mod is not None:
        return cast(int, mod.scalar_to_utf16(text, scalar))
    if text.isascii():
        return min(scalar, len(text))
    u16 = 0
    for ch in text[:scalar]:
        u16 += 2 if ord(ch) > 0xFFFF else 1
    return u16


def utf16_to_scalar(text: str, utf16: int, *, prefer_native: bool = True) -> int:
    """Convert a UTF-16 code-unit offset to the Unicode scalar offset at or before it."""
    if utf16 < 0:
        raise ValueError("utf16 offset must be non-negative")
    mod = _load_native_module() if prefer_native else None
    if mod is not None:
        return cast(int, mod.utf16_to_scalar(text, utf16))
    if text.isascii():
        return min(utf16, len(text))
    u16_pos = 0
    scalar_pos = 0
    for ch in text:
        width = 2 if ord(ch) > 0xFFFF else 1
        if u16_pos + width > utf16:
            break
        u16_pos += width
        scalar_pos += 1
    return scalar_pos


# ---------------------------------------------------------------------------
# text_spans & segmentation-v1 wrappers
# ---------------------------------------------------------------------------


def segment_core(
    text: str, start: int, end: int, *, prefer_native: bool = True
) -> tuple[int, int]:
    """Core of ``[start, end)`` with spec whitespace trimmed."""
    mod = _load_native_module() if prefer_native else None
    if mod is not None:
        return cast(tuple[int, int], mod.segment_core(text, start, end))
    return _py_text_spans.segment_core(text, start, end)


def paragraph_ranges(text: str, *, prefer_native: bool = True) -> list[tuple[int, int]]:
    """Paragraph regions; empty when ``text`` has no non-WS scalar."""
    mod = _load_native_module() if prefer_native else None
    if mod is not None:
        return cast(list[tuple[int, int]], mod.paragraph_ranges(text))
    return _py_text_spans.paragraph_ranges(text)


def sentence_ranges(text: str, *, prefer_native: bool = True) -> list[tuple[int, int]]:
    """V1 sentence ranges splitting on terminators and newlines."""
    mod = _load_native_module() if prefer_native else None
    if mod is not None:
        return cast(list[tuple[int, int]], mod.sentence_ranges(text))
    return _py_text_spans.sentence_ranges(text)


def sentence_ranges_v2(
    text: str, *, prefer_native: bool = True
) -> list[tuple[int, int]]:
    """V2 sentence ranges (segmentation-v1 contract: preserves decimal dots)."""
    mod = _load_digit_safe_native_module(prefer_native=prefer_native)
    if mod is not None:
        return cast(list[tuple[int, int]], mod.sentence_ranges_v2(text))
    return _py_text_spans.sentence_ranges_v2(text)


def review_sentence_ranges_v2(
    text: str, *, prefer_native: bool = True
) -> list[tuple[int, int]]:
    """Review-v2 sentence ranges (also keeps list markers attached)."""
    mod = _load_digit_safe_native_module(prefer_native=prefer_native)
    if mod is not None:
        return cast(list[tuple[int, int]], mod.review_sentence_ranges_v2(text))
    return _py_text_spans.review_sentence_ranges_v2(text)


def segment_text(
    text: str, limit: int = SEGMENT_LIMIT, *, prefer_native: bool = True
) -> list[Segment]:
    """Cut ``text`` into ``segmentation-v1`` segments of at most ``limit`` core scalars."""
    if isinstance(limit, bool) or limit <= 0:
        raise ValueError("limit must be positive")
    mod = _load_digit_safe_native_module(prefer_native=prefer_native)
    if mod is not None:
        return [Segment(*row) for row in mod.segment_text(text, limit)]
    return _py_segmentation.segment_text(text, limit)


def _materialize_pairs(rows: Sequence[tuple[int, str, bool, tuple[int, int, int, int], tuple[int, int, int, int]]]) -> list[SegmentPair]:
    return [
        SegmentPair(
            index=idx,
            status=status,
            hard_cut=hard_cut,
            source=Region(*src),
            target=Region(*tgt),
        )
        for idx, status, hard_cut, src, tgt in rows
    ]


def pair_segments(
    source: str,
    target: str,
    limit: int = SEGMENT_LIMIT,
    alignments: Sequence[Mapping[str, object]] | None = None,
    *,
    prefer_native: bool = True,
) -> list[SegmentPair]:
    """Pair ``source`` and ``target`` text per ``segmentation-v1``."""
    if isinstance(limit, bool) or limit <= 0:
        raise ValueError("limit must be positive")
    mod = _load_digit_safe_native_module(prefer_native=prefer_native)
    if mod is not None:
        return _materialize_pairs(mod.pair_segments(source, target, limit, alignments))
    return _py_segmentation.pair_segments(source, target, limit, alignments)


def pair_segments_with_gaps(
    source: str,
    target: str,
    limit: int = SEGMENT_LIMIT,
    alignments: Sequence[Mapping[str, object]] | None = None,
    *,
    prefer_native: bool = True,
) -> tuple[list[SegmentPair], str]:
    """Gap-tolerant bilingual pairing returning ``(pairs, version)``."""
    if isinstance(limit, bool) or limit <= 0:
        raise ValueError("limit must be positive")
    mod = _load_digit_safe_native_module(prefer_native=prefer_native)
    native_fn = getattr(mod, "pair_segments_with_gaps", None) if mod is not None else None
    if native_fn is not None:
        rows, version = native_fn(source, target, limit, alignments)
        return _materialize_pairs(rows), str(version)
    return _py_segmentation.pair_segments_with_gaps(source, target, limit, alignments)


def check_segment_structure(
    source: str, target: str, *, prefer_native: bool = True
) -> SegmentStructureReport:
    """Layer 1 structure checks for one paired segment (``structure-check-v1``)."""
    return _structural_checks.check_segment_structure(
        source, target, prefer_native=prefer_native
    )


def check_segments_batch(
    segments: Sequence[tuple[str, str]], *, prefer_native: bool = True
) -> list[SegmentStructureReport]:
    """Batch Layer 1 structure checks across segments in a single FFI call."""
    return _structural_checks.check_segments_batch(segments, prefer_native=prefer_native)


# ---------------------------------------------------------------------------
# Aho-Corasick multi-pattern term scanner + WuwaTerm interval selection
# ---------------------------------------------------------------------------


class _PyTermAutomaton:
    """Pure-Python fallback backed by the shared ``term_matching`` automaton."""

    def __init__(self, surfaces: Sequence[str]) -> None:
        self._surfaces = tuple(surfaces)
        self._automaton: AhoCorasickAutomaton[tuple[int, int]] = (
            AhoCorasickAutomaton.build(
                (surface, (order, len(surface)))
                for order, surface in enumerate(self._surfaces)
                if surface
            )
        )

    @property
    def pattern_count(self) -> int:
        return self._automaton.pattern_count

    @property
    def state_count(self) -> int:
        return self._automaton.state_count

    def find_all(self, text: str) -> list[tuple[int, int, int]]:
        matches: list[tuple[int, int, int]] = []
        for end, outputs in self._automaton.iter_matches(text):
            for order, length in outputs:
                matches.append((end - length, end, order))
        return matches

    def scan_and_select(self, text: str) -> list[tuple[int, int, int]]:
        return select_longest_non_overlapping(self.find_all(text), self._surfaces)


def select_longest_non_overlapping(
    matches: Sequence[tuple[int, int, int]],
    surfaces: Sequence[str],
) -> list[tuple[int, int, int]]:
    """WuwaTerm global longest non-overlapping interval selection.

    Matches ``term_matching.select_term_spans`` tie-breaking:
    ``(-(end - start), order, start, surface)`` then sorted by ``start``.
    """
    ordered = sorted(
        matches,
        key=lambda item: (
            -(item[1] - item[0]),
            item[2],
            item[0],
            surfaces[item[2]],
        ),
    )
    selected: list[tuple[int, int, int]] = []
    occupied: list[tuple[int, int]] = []
    for start, end, order in ordered:
        if any(start < oe and os < end for os, oe in occupied):
            continue
        occupied.append((start, end))
        selected.append((start, end, order))
    selected.sort(key=lambda item: item[0])
    return selected


class TermScanner:
    """Multi-pattern exact term scanner backed by Rust PyO3 or pure Python.

    Preserves exact overlapping emissions, dictionary surface order priority,
    and Unicode scalar ``[start, end)`` coordinates across both backends.
    """

    def __init__(
        self, surfaces: Sequence[str], *, prefer_native: bool = True
    ) -> None:
        self._surfaces = list(surfaces)
        mod = _load_native_module() if prefer_native else None
        if mod is not None:
            self._backend: BackendName = "native"
            impl: object = mod.TermAutomaton(self._surfaces)
        else:
            self._backend = "python"
            impl = _PyTermAutomaton(self._surfaces)
        self._impl: object = impl
        self._find_all: Callable[[str], list[tuple[int, int, int]]] = getattr(impl, "find_all")
        self._scan_and_select: Callable[[str], list[tuple[int, int, int]]] = getattr(
            impl, "scan_and_select"
        )

    @property
    def backend(self) -> BackendName:
        return self._backend

    @property
    def pattern_count(self) -> int:
        return int(getattr(self._impl, "pattern_count"))

    @property
    def state_count(self) -> int:
        return int(getattr(self._impl, "state_count"))

    def find_all(self, text: str) -> list[tuple[int, int, int]]:
        """Return every exact overlapping occurrence as ``(start, end, order)``."""
        return self._find_all(text)

    def scan_and_select(self, text: str) -> list[tuple[int, int, int]]:
        """Return globally selected longest non-overlapping ``(start, end, order)`` spans."""
        return self._scan_and_select(text)
