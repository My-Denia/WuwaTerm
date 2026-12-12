"""Optional native Rust text-kernel loader with transparent pure-Python fallback.

This module provides a single pure-algorithm entry point for ``text_spans``,
``segmentation-v1``, Unicode scalar <-> UTF-16 coordinate conversion, and
multi-pattern Aho-Corasick term scanning.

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

from collections.abc import Iterable, Mapping, Sequence
import importlib
import os
from types import ModuleType
from typing import Literal
import unicodedata

from . import segmentation as _py_segmentation
from . import text_spans as _py_text_spans
from .segmentation import Region, SEGMENT_LIMIT, Segment, SegmentPair
from .term_matching import AhoCorasickAutomaton

BackendName = Literal["native", "python"]

_NATIVE_MODULE_NAME = "_wuwaterm_text_kernel"
_DISABLE_ENV = "WUWATERM_DISABLE_NATIVE_KERNEL"
# The Rust kernel ships Python 3.12's Unicode 15.0.0 `str.isdigit()` table and
# accepts the running runtime's delta for any other Unicode database.
_RUST_DIGIT_UNICODE_VERSION = "15.0.0"
_DIGIT_PARITY_PROBES = (
    "\U00011f50",
    "\U0001e4f0",
    "\u00b2",
    "\u00bd",
    "\u0660",
    "\uff10",
)

_UNSET = object()
_native_module_cache: ModuleType | None | object = _UNSET
_digit_parity_cache: bool | None = None


def _is_native_disabled() -> bool:
    raw = os.environ.get(_DISABLE_ENV, "").strip().lower()
    return raw in {"1", "true", "yes", "on"}


def _load_native_module() -> ModuleType | None:
    global _native_module_cache
    if _is_native_disabled():
        return None
    if _native_module_cache is _UNSET:
        try:
            mod: ModuleType | None = importlib.import_module(_NATIVE_MODULE_NAME)
        except ImportError:
            mod = None
        if mod is not None:
            _configure_native_digit_table(mod)
        _native_module_cache = mod
    assert _native_module_cache is not _UNSET
    return _native_module_cache  # type: ignore[return-value]


def _runtime_digit_codepoints() -> frozenset[int]:
    """Return every scalar the running Python counts as ``str.isdigit()``."""
    return frozenset(cp for cp in range(0x110000) if chr(cp).isdigit())


def _compress_ranges(codepoints: Iterable[int]) -> list[tuple[int, int]]:
    """Compress sorted codepoints into inclusive, disjoint ranges."""
    ranges: list[list[int]] = []
    for cp in sorted(codepoints):
        if ranges and cp == ranges[-1][1] + 1:
            ranges[-1][1] = cp
        else:
            ranges.append([cp, cp])
    return [(lo, hi) for lo, hi in ranges]


def _configure_native_digit_table(mod: ModuleType) -> None:
    """Install the running Python's ``str.isdigit()`` delta into the Rust kernel.

    The Rust core freezes Python 3.12's Unicode 15.0.0 table. Python 3.11
    reports Unicode 14.0.0, where Kawi U+11F50..U+11F59 and Nag Mundari
    U+1E4F0..U+1E4F9 are not digits, so the delta is derived from the runtime
    itself and installed once. Extensions without this hook keep the previous
    behavior: digit-dependent calls fall back to pure Python.
    """
    configure = getattr(mod, "set_digit_overrides", None)
    frozen = getattr(mod, "digit_ranges", None)
    if not callable(configure) or not callable(frozen):
        return
    if unicodedata.unidata_version == _RUST_DIGIT_UNICODE_VERSION:
        return
    frozen_codepoints = {
        cp for lo, hi in frozen() for cp in range(int(lo), int(hi) + 1)
    }
    runtime_codepoints = _runtime_digit_codepoints()
    configure(
        _compress_ranges(runtime_codepoints - frozen_codepoints),
        _compress_ranges(frozen_codepoints - runtime_codepoints),
    )


def _native_digit_parity_ok(mod: ModuleType) -> bool:
    """Return True only when the native kernel agrees with runtime ``isdigit()``."""
    global _digit_parity_cache
    if _digit_parity_cache is not None:
        return _digit_parity_cache
    is_py_isdigit = getattr(mod, "is_py_isdigit", None)
    if callable(is_py_isdigit):
        _digit_parity_cache = all(
            ch.isdigit() == bool(is_py_isdigit(ch)) for ch in _DIGIT_PARITY_PROBES
        )
    else:
        _digit_parity_cache = True
    return _digit_parity_cache


def _load_digit_safe_native_module(*, prefer_native: bool) -> ModuleType | None:
    """Return native module only when `isdigit()`-dependent calls are 100% parity-safe."""
    if not prefer_native:
        return None
    mod = _load_native_module()
    if mod is None or not _native_digit_parity_ok(mod):
        return None
    return mod


def reset_native_kernel_cache() -> None:
    """Clear the cached native-module and Unicode-parity probes (primarily for tests)."""
    global _native_module_cache, _digit_parity_cache
    _native_module_cache = _UNSET
    _digit_parity_cache = None


def native_kernel_available() -> bool:
    """Return True when the optional Rust PyO3 extension is loaded and enabled."""
    return _load_native_module() is not None


def kernel_backend(*, prefer_native: bool = True) -> BackendName:
    """Return the active backend name (``'native'`` or ``'python'``)."""
    if prefer_native and _load_native_module() is not None:
        return "native"
    return "python"


# ---------------------------------------------------------------------------
# Coordinate conversion (Unicode scalar <-> UTF-16 code units)
# ---------------------------------------------------------------------------


def scalar_to_utf16(text: str, scalar: int, *, prefer_native: bool = True) -> int:
    """Convert a Unicode scalar offset in ``text`` to a UTF-16 code-unit offset."""
    if scalar < 0:
        raise ValueError("scalar offset must be non-negative")
    mod = _load_native_module() if prefer_native else None
    if mod is not None:
        return int(mod.scalar_to_utf16(text, scalar))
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
        return int(mod.utf16_to_scalar(text, utf16))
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
        a, b = mod.segment_core(text, start, end)
        return int(a), int(b)
    return _py_text_spans.segment_core(text, start, end)


def paragraph_ranges(text: str, *, prefer_native: bool = True) -> list[tuple[int, int]]:
    """Paragraph regions; empty when ``text`` has no non-WS scalar."""
    mod = _load_native_module() if prefer_native else None
    if mod is not None:
        return [(int(a), int(b)) for a, b in mod.paragraph_ranges(text)]
    return _py_text_spans.paragraph_ranges(text)


def sentence_ranges(text: str, *, prefer_native: bool = True) -> list[tuple[int, int]]:
    """V1 sentence ranges splitting on terminators and newlines."""
    mod = _load_native_module() if prefer_native else None
    if mod is not None:
        return [(int(a), int(b)) for a, b in mod.sentence_ranges(text)]
    return _py_text_spans.sentence_ranges(text)


def sentence_ranges_v2(
    text: str, *, prefer_native: bool = True
) -> list[tuple[int, int]]:
    """V2 sentence ranges (segmentation-v1 contract: preserves decimal dots)."""
    mod = _load_digit_safe_native_module(prefer_native=prefer_native)
    if mod is not None:
        return [(int(a), int(b)) for a, b in mod.sentence_ranges_v2(text)]
    return _py_text_spans.sentence_ranges_v2(text)


def review_sentence_ranges_v2(
    text: str, *, prefer_native: bool = True
) -> list[tuple[int, int]]:
    """Review-v2 sentence ranges (also keeps list markers attached)."""
    mod = _load_digit_safe_native_module(prefer_native=prefer_native)
    if mod is not None:
        return [(int(a), int(b)) for a, b in mod.review_sentence_ranges_v2(text)]
    return _py_text_spans.review_sentence_ranges_v2(text)


def segment_text(
    text: str, limit: int = SEGMENT_LIMIT, *, prefer_native: bool = True
) -> list[Segment]:
    """Cut ``text`` into ``segmentation-v1`` segments of at most ``limit`` core scalars."""
    if isinstance(limit, bool) or limit <= 0:
        raise ValueError("limit must be positive")
    mod = _load_digit_safe_native_module(prefer_native=prefer_native)
    if mod is not None:
        return [
            Segment(int(s), int(e), int(cs), int(ce), bool(hc))
            for s, e, cs, ce, hc in mod.segment_text(text, limit)
        ]
    return _py_segmentation.segment_text(text, limit)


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
        rows = mod.pair_segments(source, target, limit, alignments)
        return [
            SegmentPair(
                index=int(idx),
                status=str(status),
                hard_cut=bool(hard_cut),
                source=Region(int(src[0]), int(src[1]), int(src[2]), int(src[3])),
                target=Region(int(tgt[0]), int(tgt[1]), int(tgt[2]), int(tgt[3])),
            )
            for idx, status, hard_cut, src, tgt in rows
        ]
    return _py_segmentation.pair_segments(source, target, limit, alignments)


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
            self._impl: object = mod.TermAutomaton(self._surfaces)
        else:
            self._backend = "python"
            self._impl = _PyTermAutomaton(self._surfaces)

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
        return list(getattr(self._impl, "find_all")(text))

    def scan_and_select(self, text: str) -> list[tuple[int, int, int]]:
        """Return globally selected longest non-overlapping ``(start, end, order)`` spans."""
        return list(getattr(self._impl, "scan_and_select")(text))
