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
from . import text_spans as _py_text_spans
from .segmentation import (
    Region,
    SEGMENT_LIMIT,
    STATUS_NEEDS_MANUAL_SPLIT,
    STATUS_READY,
    STATUS_UNPAIRED_TARGET,
    STATUS_UNTRANSLATED,
    Segment,
    SegmentPair,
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

SEGMENTATION_VERSION = "segmentation-v1"
GAP_SEGMENTATION_VERSION = "segmentation-v1-gaps"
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


def _py_has_non_ws(text: str, start: int, end: int) -> bool:
    ws = _py_text_spans.WHITESPACE
    return any(ch not in ws for ch in text[start:end])


def _py_core_len(text: str, start: int, end: int) -> int:
    a, b = _py_text_spans.segment_core(text, start, end)
    return b - a


def _py_coerce_span(name: str, item: object, text: str) -> tuple[int, int]:
    if not isinstance(item, Mapping) or set(item) != {"start", "end", "text"}:
        raise ValueError(f"{name} span is not valid")
    start = item["start"]
    end = item["end"]
    if type(start) is not int or type(end) is not int:
        raise ValueError(f"{name} offsets must be integers")
    if start < 0 or start >= end or end > len(text):
        raise ValueError(f"{name} span is out of bounds")
    if not isinstance(item["text"], str) or text[start:end] != item["text"]:
        raise ValueError(f"{name} span text does not match the text")
    return start, end


def _py_pair_segments_with_gaps(
    source: str,
    target: str,
    limit: int,
    alignments: Sequence[Mapping[str, object]] | None,
) -> tuple[list[SegmentPair], str]:
    if alignments is not None and (
        not isinstance(alignments, Sequence)
        or isinstance(alignments, (str, bytes, bytearray))
    ):
        raise ValueError("alignments must be an array")
    if not alignments:
        return _py_segmentation.pair_segments(source, target, limit, alignments), SEGMENTATION_VERSION
    if not _py_has_non_ws(source, 0, len(source)) and not _py_has_non_ws(target, 0, len(target)):
        return _py_segmentation.pair_segments(source, target, limit, alignments), SEGMENTATION_VERSION

    src_spans: list[tuple[int, int]] = []
    tgt_spans: list[tuple[int, int] | None] = []
    prev_s = 0
    prev_t = 0
    for item in alignments:
        if not isinstance(item, Mapping) or set(item) != {"source", "target"}:
            raise ValueError("alignment keys are not valid")
        s_span = _py_coerce_span("source", item["source"], source)
        t_span = (
            None
            if item["target"] is None
            else _py_coerce_span("target", item["target"], target)
        )
        if s_span[0] < prev_s:
            raise ValueError("source spans are out of order or overlap")
        prev_s = s_span[1]
        if t_span is not None:
            if t_span[0] < prev_t:
                raise ValueError("target spans are out of order or overlap")
            prev_t = t_span[1]
        src_spans.append(s_span)
        tgt_spans.append(t_span)

    def _leaves_gaps() -> bool:
        pos = 0
        for start, end in src_spans:
            if _py_has_non_ws(source, pos, start):
                return True
            pos = end
        if _py_has_non_ws(source, pos, len(source)):
            return True
        pos = 0
        for span in tgt_spans:
            if span is None:
                continue
            if _py_has_non_ws(target, pos, span[0]):
                return True
            pos = span[1]
        return _py_has_non_ws(target, pos, len(target))

    if not _leaves_gaps():
        return _py_segmentation.pair_segments(source, target, limit, alignments), SEGMENTATION_VERSION

    def _gap_extent(text: str, start: int, end: int) -> tuple[int, int] | None:
        return _py_text_spans.segment_core(text, start, end) if _py_has_non_ws(text, start, end) else None

    n = len(src_spans)

    def _source_gap(k: int) -> tuple[int, int] | None:
        return _gap_extent(
            source,
            src_spans[k - 1][1] if k > 0 else 0,
            src_spans[k][0] if k < n else len(source),
        )

    items: list[tuple[str, tuple[int, int] | None, tuple[int, int] | None]] = []
    anchors = [i for i, span in enumerate(tgt_spans) if span is not None]
    prev = -1
    for b in [*anchors, n]:
        prev_tgt = tgt_spans[prev] if prev >= 0 else None
        b_tgt = tgt_spans[b] if b < n else None
        t_from = prev_tgt[1] if prev_tgt is not None else 0
        t_to = b_tgt[0] if b_tgt is not None else len(target)
        t_gap = _gap_extent(target, t_from, t_to)
        slots = list(range(prev + 1, b + 1))
        source_gaps = [k for k in slots if _source_gap(k) is not None]
        null_targets = b - prev - 1
        if t_gap is None:
            for k in slots:
                gap = _source_gap(k)
                if gap is not None:
                    items.append(("gap", gap, None))
                if k < b:
                    items.append(("aligned", src_spans[k], None))
        elif null_targets == 0 and len(source_gaps) <= 1:
            items.append(("gap", _source_gap(source_gaps[0]) if source_gaps else None, t_gap))
        else:
            items.append(
                (
                    "gap",
                    _gap_extent(
                        source,
                        src_spans[prev][1] if prev >= 0 else 0,
                        src_spans[b][0] if b < n else len(source),
                    ),
                    t_gap,
                )
            )
        if b < n:
            items.append(("aligned", src_spans[b], tgt_spans[b]))
        prev = b

    m = len(items)

    def _bounds(extents: Sequence[tuple[int, int] | None], length: int) -> list[int]:
        out = [0] * (m + 1)
        out[m] = length
        for i in range(m - 1, 0, -1):
            extent = extents[i]
            out[i] = extent[0] if extent is not None else out[i + 1]
        return out

    s_b = _bounds([it[1] for it in items], len(source))
    t_b = _bounds([it[2] for it in items], len(target))
    kept = [
        (items[i][0], (s_b[i], s_b[i + 1], t_b[i], t_b[i + 1]))
        for i in range(m)
        if _py_core_len(source, s_b[i], s_b[i + 1]) or _py_core_len(target, t_b[i], t_b[i + 1])
    ]

    def _sentence_pieces(text: str, start: int, end: int) -> list[tuple[int, int]]:
        cs, ce = _py_text_spans.segment_core(text, start, end)
        if cs == ce:
            return [(start, end)]
        ws = _py_text_spans.WHITESPACE
        cuts: list[int] = []
        for range_start, _range_end in _py_text_spans.sentence_ranges_v2(text[cs:ce])[1:]:
            p = cs + range_start
            while p < ce and text[p] in ws:
                p += 1
            if p < ce and p > (cuts[-1] if cuts else cs):
                cuts.append(p)
        bounds = [start, *cuts, end]
        return list(zip(bounds, bounds[1:], strict=False))

    def _fallback_cuts(text: str, a: int, b: int, k: int) -> list[int] | None:
        natural = _py_text_spans.WHITESPACE | frozenset(_py_segmentation.BOUNDARY_PUNCTUATION)
        window = _py_segmentation.HARD_CUT_WINDOW
        cuts: list[int] = []
        prev_cut = a
        n_len = b - a
        for i in range(1, k):
            t_i = a + (i * n_len) // k
            found = None
            for d in range(window + 1):
                for p in (t_i - d, t_i + d):
                    if a < p < b and p > prev_cut and text[p - 1] in natural:
                        found = p
                        break
                if found is not None:
                    break
            if found is None:
                return None
            cuts.append(found)
            prev_cut = found
        return cuts

    def _classify_aligned(ss: int, se: int, ts: int, te: int) -> list[tuple[str, bool, int, int, int, int]]:
        s_len = _py_core_len(source, ss, se)
        t_len = _py_core_len(target, ts, te)
        if s_len and not t_len:
            return [(STATUS_UNTRANSLATED, False, ss, se, ts, te)]
        if t_len and not s_len:
            return [(STATUS_UNPAIRED_TARGET, False, ss, se, ts, te)]
        if s_len <= limit and t_len <= limit:
            return [(STATUS_READY, False, ss, se, ts, te)]
        s_sents = _sentence_pieces(source, ss, se)
        t_sents = _sentence_pieces(target, ts, te)
        if len(s_sents) != len(t_sents):
            return [(STATUS_NEEDS_MANUAL_SPLIT, False, ss, se, ts, te)]
        out_pairs: list[tuple[str, bool, int, int, int, int]] = []
        for (sa, sb), (ta, tb) in zip(s_sents, t_sents, strict=True):
            if _py_core_len(source, sa, sb) <= limit and _py_core_len(target, ta, tb) <= limit:
                out_pairs.append((STATUS_READY, False, sa, sb, ta, tb))
                continue
            s_ca, s_cb = _py_text_spans.segment_core(source, sa, sb)
            t_ca, t_cb = _py_text_spans.segment_core(target, ta, tb)
            k_parts = max(-(-(s_cb - s_ca) // limit), -(-(t_cb - t_ca) // limit))
            s_cuts = _fallback_cuts(source, s_ca, s_cb, k_parts)
            t_cuts = _fallback_cuts(target, t_ca, t_cb, k_parts)
            if s_cuts is None or t_cuts is None:
                out_pairs.append((STATUS_NEEDS_MANUAL_SPLIT, False, sa, sb, ta, tb))
                continue
            s_bounds = [sa, *s_cuts, sb]
            t_bounds = [ta, *t_cuts, tb]
            fb: list[tuple[str, bool, int, int, int, int]] = []
            ok = True
            for idx_part in range(k_parts):
                p_sa, p_sb = s_bounds[idx_part], s_bounds[idx_part + 1]
                p_ta, p_tb = t_bounds[idx_part], t_bounds[idx_part + 1]
                if not (
                    0 < _py_core_len(source, p_sa, p_sb) <= limit
                    and 0 < _py_core_len(target, p_ta, p_tb) <= limit
                ):
                    ok = False
                    break
                fb.append((STATUS_READY, True, p_sa, p_sb, p_ta, p_tb))
            if ok:
                out_pairs.extend(fb)
            else:
                out_pairs.append((STATUS_NEEDS_MANUAL_SPLIT, False, sa, sb, ta, tb))
        return out_pairs

    raw_pairs: list[tuple[str, bool, int, int, int, int]] = []
    for k, (kind, r) in enumerate(kept):
        last = k + 1 >= len(kept)
        ss = 0 if k == 0 else r[0]
        se = len(source) if last else kept[k + 1][1][0]
        ts = 0 if k == 0 else r[2]
        te = len(target) if last else kept[k + 1][1][2]
        if kind == "aligned":
            raw_pairs.extend(_classify_aligned(ss, se, ts, te))
            continue
        s_len = _py_core_len(source, ss, se)
        t_len = _py_core_len(target, ts, te)
        status = (
            STATUS_NEEDS_MANUAL_SPLIT
            if s_len and t_len
            else STATUS_UNTRANSLATED
            if s_len
            else STATUS_UNPAIRED_TARGET
        )
        raw_pairs.append((status, False, ss, se, ts, te))

    merged: list[tuple[str, bool, int, int, int, int]] = []
    for pair in raw_pairs:
        if (
            merged
            and merged[-1][0] == STATUS_READY
            and pair[0] == STATUS_READY
            and not merged[-1][1]
            and not pair[1]
        ):
            s_a, _ = _py_text_spans.segment_core(source, merged[-1][2], merged[-1][3])
            _, s_b_end = _py_text_spans.segment_core(source, pair[2], pair[3])
            t_a, _ = _py_text_spans.segment_core(target, merged[-1][4], merged[-1][5])
            _, t_b_end = _py_text_spans.segment_core(target, pair[4], pair[5])
            if s_b_end - s_a <= limit and t_b_end - t_a <= limit:
                merged[-1] = (STATUS_READY, False, merged[-1][2], pair[3], merged[-1][4], pair[5])
                continue
        merged.append(pair)

    result: list[SegmentPair] = []
    for idx, (status, hard_cut, ss, se, ts, te) in enumerate(merged):
        s_core = _py_text_spans.segment_core(source, ss, se)
        t_core = _py_text_spans.segment_core(target, ts, te)
        result.append(
            SegmentPair(
                index=idx,
                status=status,
                hard_cut=hard_cut,
                source=Region(ss, se, *s_core),
                target=Region(ts, te, *t_core),
            )
        )
    return result, GAP_SEGMENTATION_VERSION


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
    return _py_pair_segments_with_gaps(source, target, limit, alignments)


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
