"""Thin FFI façade for segmentation-v1 and gap-tolerant segmentation-v1-gaps.

Cuts a long text into pieces that fit one model request and pairs a source
text with its translation for semantic review. The rules and their reasons
are in docs/segmentation-v1.md; the shared fixtures in
contracts/segmentation-v1.json pin the Rust ``_wuwaterm_text_kernel``
implementation's behaviour.

All offsets are Unicode scalar indices (Python str indices).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from . import native_kernel as _native_kernel
from .text_spans import WHITESPACE as WHITESPACE

SEGMENTATION_VERSION = "segmentation-v1"
GAP_SEGMENTATION_VERSION = "segmentation-v1-gaps"
SEGMENT_LIMIT = 1800
HARD_CUT_WINDOW = 200
BOUNDARY_PUNCTUATION = "，、；：,;:"

STATUS_READY = "ready"
STATUS_NEEDS_MANUAL_SPLIT = "needs_manual_split"
STATUS_UNTRANSLATED = "untranslated"
STATUS_UNPAIRED_TARGET = "unpaired_target"


@dataclass(frozen=True)
class Segment:
    start: int
    end: int
    core_start: int
    core_end: int
    hard_cut: bool

    def to_dict(self) -> dict[str, object]:
        return {
            "start": self.start,
            "end": self.end,
            "core_start": self.core_start,
            "core_end": self.core_end,
            "hard_cut": self.hard_cut,
        }


@dataclass(frozen=True)
class Region:
    start: int
    end: int
    core_start: int
    core_end: int

    def to_dict(self) -> dict[str, int]:
        return {
            "start": self.start,
            "end": self.end,
            "core_start": self.core_start,
            "core_end": self.core_end,
        }


@dataclass(frozen=True)
class SegmentPair:
    index: int
    status: str
    hard_cut: bool
    source: Region
    target: Region

    def to_dict(self) -> dict[str, object]:
        return {
            "index": self.index,
            "status": self.status,
            "hard_cut": self.hard_cut,
            "source": self.source.to_dict(),
            "target": self.target.to_dict(),
        }


def _validate_limit(limit: int) -> None:
    if isinstance(limit, bool) or limit <= 0:
        raise ValueError("limit must be positive")


def _materialize_pairs(
    rows: Sequence[
        tuple[int, str, bool, tuple[int, int, int, int], tuple[int, int, int, int]]
    ],
) -> list[SegmentPair]:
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


def segment_text(
    text: str, limit: int = SEGMENT_LIMIT, *, prefer_native: bool = True
) -> list[Segment]:
    """Cut ``text`` into segments of at most ``limit`` scalars of core."""
    _validate_limit(limit)
    mod = _native_kernel.require_native_module(prefer_native=prefer_native)
    return [Segment(*row) for row in mod.segment_text(text, limit)]


def pair_segments(
    source: str,
    target: str,
    limit: int = SEGMENT_LIMIT,
    alignments: Sequence[Mapping[str, object]] | None = None,
    *,
    prefer_native: bool = True,
) -> list[SegmentPair]:
    """Pair source and target text for semantic review."""
    _validate_limit(limit)
    mod = _native_kernel.require_native_module(prefer_native=prefer_native)
    return _materialize_pairs(mod.pair_segments(source, target, limit, alignments))


def alignments_leave_gaps(
    source: str,
    target: str,
    alignments: Sequence[Mapping[str, object]] | None,
) -> bool:
    """Return True when explicit alignments leave non-WS text outside every span."""
    if not alignments:
        return False
    if all(ch in WHITESPACE for ch in source) and all(ch in WHITESPACE for ch in target):
        return False
    _pairs, version = pair_segments_with_gaps(source, target, SEGMENT_LIMIT, alignments)
    return version == GAP_SEGMENTATION_VERSION


def pair_segments_with_gaps(
    source: str,
    target: str,
    limit: int = SEGMENT_LIMIT,
    alignments: Sequence[Mapping[str, object]] | None = None,
    *,
    prefer_native: bool = True,
) -> tuple[list[SegmentPair], str]:
    """Gap-tolerant bilingual pairing returning ``(pairs, version)``."""
    _validate_limit(limit)
    mod = _native_kernel.require_native_module(prefer_native=prefer_native)
    rows, version = mod.pair_segments_with_gaps(source, target, limit, alignments)
    return _materialize_pairs(rows), str(version)
