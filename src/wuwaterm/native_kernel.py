"""Native Rust text-kernel façade and remaining Wave 3-2 Python fallback bridges.

``text_spans``, ``segmentation``, ``structural_checks``, and Unicode scalar <->
UTF-16 coordinate conversion delegate unconditionally to the compiled PyO3
extension ``_wuwaterm_text_kernel``. ``TermScanner`` and the lexicon/review
bridges in ``native_gate`` keep their pure-Python fallback under
``WUWATERM_DISABLE_NATIVE_KERNEL=1`` until Wave 3-2.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Literal, cast

from . import native_gate as _native_gate
from .segmentation import (
    GAP_SEGMENTATION_VERSION as GAP_SEGMENTATION_VERSION,
    Region as Region,
    SEGMENTATION_VERSION as SEGMENTATION_VERSION,
    SEGMENT_LIMIT as SEGMENT_LIMIT,
    Segment as Segment,
    SegmentPair as SegmentPair,
    pair_segments as pair_segments,
    pair_segments_with_gaps as pair_segments_with_gaps,
    segment_text as segment_text,
)
from .structural_checks import (
    STRUCTURE_CHECK_VERSION as STRUCTURE_CHECK_VERSION,
    SegmentStructureReport as SegmentStructureReport,
    StructureFinding as StructureFinding,
    StructureLayout as StructureLayout,
    StructureSpan as StructureSpan,
    check_segment_structure as check_segment_structure,
    check_segments_batch as check_segments_batch,
)
from .term_matching import AhoCorasickAutomaton
from .text_spans import (
    paragraph_ranges as paragraph_ranges,
    review_sentence_ranges_v2 as review_sentence_ranges_v2,
    segment_core as segment_core,
    sentence_ranges as sentence_ranges,
    sentence_ranges_v2 as sentence_ranges_v2,
)

# Re-exported for the existing adapter API.
_RUST_DIGIT_UNICODE_VERSION = _native_gate.RUST_DIGIT_UNICODE_VERSION
_compress_ranges = _native_gate.compress_ranges
_configure_native_digit_table = _native_gate.configure_native_digit_table
_load_native_module = _native_gate.load_native_module
_runtime_digit_codepoints = _native_gate.runtime_digit_codepoints
kernel_backend = _native_gate.kernel_backend
native_kernel_available = _native_gate.native_kernel_available
reset_native_kernel_cache = _native_gate.reset_native_kernel_cache

BackendName = Literal["native", "python"]


def scalar_to_utf16(text: str, scalar: int) -> int:
    """Convert a Unicode scalar offset in ``text`` to a UTF-16 code-unit offset."""
    if scalar < 0:
        raise ValueError("scalar offset must be non-negative")
    return cast(int, _native_gate.require_native_module().scalar_to_utf16(text, scalar))


def utf16_to_scalar(text: str, utf16: int) -> int:
    """Convert a UTF-16 code-unit offset to the Unicode scalar offset at or before it."""
    if utf16 < 0:
        raise ValueError("utf16 offset must be non-negative")
    return cast(int, _native_gate.require_native_module().utf16_to_scalar(text, utf16))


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
