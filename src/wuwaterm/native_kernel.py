"""Thin Python bridge to the required Rust text kernel ``_wuwaterm_text_kernel``.

This module is a zero-internal-import leaf of the pure matching stack so every
core text module (``text_spans``, ``segmentation``, ``structural_checks``,
``cjk_span``, ``term_matching``, ``review``, ``document_anchor``) can delegate
unconditionally to the compiled PyO3 extension.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator, Sequence
import importlib
import json
from types import ModuleType
from typing import Any, cast
import unicodedata

_NATIVE_MODULE_NAME = "_wuwaterm_text_kernel"
# The Rust kernel ships Python 3.12's Unicode 15.0.0 `str.isdigit()` table and
# accepts the running runtime's delta for any other Unicode database.
RUST_DIGIT_UNICODE_VERSION = "15.0.0"

# `_is_latin_word_char` ranges for Unicode 15.0. A runtime with an older
# database drops the codepoints it has not assigned yet (Unicode 14 lacks
# U+1DF25..U+1DF2A); a newer one gets one exact scan.
_LATIN_WORD_RANGES: tuple[tuple[int, int], ...] = (
    (0x0030, 0x0039),
    (0x0041, 0x005A),
    (0x0061, 0x007A),
    (0x00C0, 0x00D6),
    (0x00D8, 0x00F6),
    (0x00F8, 0x02AF),
    (0x1D00, 0x1D25),
    (0x1D62, 0x1D65),
    (0x1D6B, 0x1D77),
    (0x1D79, 0x1D9A),
    (0x1E00, 0x1EFF),
    (0x2090, 0x209C),
    (0x2184, 0x2184),
    (0x2C60, 0x2C7C),
    (0x2C7E, 0x2C7F),
    (0xA722, 0xA76F),
    (0xA771, 0xA787),
    (0xA78B, 0xA7CA),
    (0xA7D0, 0xA7D1),
    (0xA7D3, 0xA7D3),
    (0xA7D5, 0xA7D9),
    (0xA7F5, 0xA7F7),
    (0xA7FA, 0xA7FF),
    (0xAB30, 0xAB5A),
    (0xAB60, 0xAB64),
    (0xAB66, 0xAB68),
    (0xFB00, 0xFB06),
    (0x1DF00, 0x1DF1E),
    (0x1DF25, 0x1DF2A),
)
_LATIN_TABLE_UNICODE_VERSION = (15, 0, 0)

_UNSET = object()
_native_module_cache: ModuleType | None | object = _UNSET
_latin_word_ranges_cache: list[tuple[int, int]] | None = None


def load_native_module() -> ModuleType | None:
    """Import and cache ``_wuwaterm_text_kernel``, or return None if absent."""
    global _native_module_cache
    if _native_module_cache is _UNSET:
        try:
            mod: ModuleType | None = importlib.import_module(_NATIVE_MODULE_NAME)
        except ImportError:
            mod = None
        if mod is not None:
            matcher = getattr(mod, "GatedTermMatcher", None)
            if not callable(
                getattr(matcher, "select_projected_spans_batch", None)
            ) or not callable(
                getattr(mod, "paired_tag_integrity", None)
            ) or not callable(getattr(mod, "attribute_signature", None)):
                raise RuntimeError(
                    "Incompatible wuwaterm-text-kernel extension. Install the matching "
                    "native wheel (0.4.2 or newer) from the same Core release with "
                    "`pip install --force-reinstall wuwaterm_text_kernel-*-cp311-abi3-*.whl` "
                    "or rebuild with `maturin develop --release "
                    "-m crates/wuwaterm-text-kernel-py/Cargo.toml`."
                )
            configure_native_digit_table(mod)
        _native_module_cache = mod
    assert _native_module_cache is not _UNSET
    return _native_module_cache  # type: ignore[return-value]


def require_native_module() -> ModuleType:
    """Return the compiled ``_wuwaterm_text_kernel`` extension or raise RuntimeError."""
    mod = load_native_module()
    if mod is None:
        raise RuntimeError(
            "_wuwaterm_text_kernel native extension (wuwaterm-text-kernel) is required; "
            "install both release wheels together (`pip install wuwaterm-*.whl "
            "wuwaterm_text_kernel-*-cp311-abi3-*.whl`) or build from source with "
            "`maturin develop --release -m crates/wuwaterm-text-kernel-py/Cargo.toml`."
        )
    return mod


def paired_tag_integrity(source: str, target: str) -> bool | None:
    """Check whether ``target`` keeps the tags ``source`` proves are paired.

    Returns ``None`` when the source has no valid open/close pair (the caller
    can skip a repair call), ``True`` when the target is faithful, and
    ``False`` when it is definitively damaged: a pair is lost, mismatched,
    duplicated or re-nested, or a complete source has unexplained target
    markup.

    Sibling subtrees may reorder. Attributes are compared exactly, except that
    ``ano``'s localizable reading is dropped. Standalone placeholders,
    ordinary angle brackets, self-closing tags and unpaired text are not
    pairs. A fragment only judges pairs wholly present in its source, so
    cross-segment tags are validated on the reassembled full text. This is
    independent of ``structure-check-v1``.

    An older native wheel without this symbol is rejected when the extension
    loads (see :func:`load_native_module`), so this bridge only forwards the
    kernel's ``Option<bool>`` answer.
    """
    mod = require_native_module()
    return cast(bool | None, cast(Any, mod).paired_tag_integrity(source, target))


def attribute_signature(name: str, rest: str) -> str:
    """One tag's attribute text, with ``ano``'s localizable reading dropped.

    Every other tag, attribute, its order, spacing and quoting are returned
    exactly as written. This is the kernel's own rule for the paired-tag tree,
    shared here so the translation layer compares ``ano`` tokens without a
    second reading-boundary parser.
    """
    mod = require_native_module()
    return cast(str, cast(Any, mod).attribute_signature(name, rest))


def runtime_digit_codepoints() -> frozenset[int]:
    """Return every scalar the running Python counts as ``str.isdigit()``."""
    return frozenset(cp for cp in range(0x110000) if chr(cp).isdigit())


def compress_ranges(codepoints: Iterable[int]) -> list[tuple[int, int]]:
    """Compress sorted codepoints into inclusive, disjoint ranges."""
    ranges: list[list[int]] = []
    for cp in sorted(codepoints):
        if ranges and cp == ranges[-1][1] + 1:
            ranges[-1][1] = cp
        else:
            ranges.append([cp, cp])
    return [(lo, hi) for lo, hi in ranges]


def configure_native_digit_table(mod: ModuleType) -> None:
    """Install the running Python's ``str.isdigit()`` delta into the Rust kernel.

    The Rust core freezes Python 3.12's Unicode 15.0.0 table. Python 3.11
    reports Unicode 14.0.0, where Kawi U+11F50..U+11F59 and Nag Mundari
    U+1E4F0..U+1E4F9 are not digits, so the delta is derived from the runtime
    itself and installed once.
    """
    configure = getattr(mod, "set_digit_overrides", None)
    frozen = getattr(mod, "digit_ranges", None)
    if not callable(configure) or not callable(frozen):
        return
    if unicodedata.unidata_version == RUST_DIGIT_UNICODE_VERSION:
        return
    frozen_codepoints = {
        cp for lo, hi in frozen() for cp in range(int(lo), int(hi) + 1)
    }
    runtime_codepoints = runtime_digit_codepoints()
    configure(
        compress_ranges(runtime_codepoints - frozen_codepoints),
        compress_ranges(frozen_codepoints - runtime_codepoints),
    )


def reset_native_kernel_cache() -> None:
    """Clear the cached native module handle (primarily for tests)."""
    global _native_module_cache
    _native_module_cache = _UNSET


def native_kernel_available() -> bool:
    """Return True when the compiled Rust PyO3 extension is loaded."""
    return load_native_module() is not None


def _unicode_version() -> tuple[int, ...]:
    return tuple(int(part) for part in unicodedata.unidata_version.split("."))


def latin_word_ranges() -> list[tuple[int, int]]:
    """Return the runtime's ``_is_latin_word_char`` ranges as sorted intervals.

    The table is pinned to Unicode 15.0. On that database (or an older one)
    only the pinned ranges need checking, which is cheap. A newer database may
    have added Latin letters outside them, so it gets one exact scan.
    """
    global _latin_word_ranges_cache
    if _latin_word_ranges_cache is not None:
        return _latin_word_ranges_cache
    if _unicode_version() <= _LATIN_TABLE_UNICODE_VERSION:
        found = set()
        for lo, hi in _LATIN_WORD_RANGES:
            for cp in range(lo, hi + 1):
                ch = chr(cp)
                if unicodedata.category(ch) == "Cn":
                    continue
                if (ch.isascii() and ch.isalnum()) or (
                    ch.isalpha() and unicodedata.name(ch, "").startswith("LATIN ")
                ):
                    found.add(cp)
    else:
        found = set()
        for cp in range(0x110000):
            ch = chr(cp)
            if (ch.isascii() and ch.isalnum()) or (
                ch.isalpha() and unicodedata.name(ch, "").startswith("LATIN ")
            ):
                found.add(cp)
    _latin_word_ranges_cache = compress_ranges(found)
    return _latin_word_ranges_cache


def scalar_to_utf16(text: str, scalar: int) -> int:
    """Convert a Unicode scalar offset in ``text`` to a UTF-16 code-unit offset."""
    if scalar < 0:
        raise ValueError("scalar offset must be non-negative")
    mod = require_native_module()
    return cast(int, mod.scalar_to_utf16(text, scalar))


def utf16_to_scalar(text: str, utf16: int) -> int:
    """Convert a UTF-16 code-unit offset to the Unicode scalar offset at or before it."""
    if utf16 < 0:
        raise ValueError("utf16 offset must be non-negative")
    mod = require_native_module()
    return cast(int, mod.utf16_to_scalar(text, utf16))


def build_lexicon_gate(
    words_text: str,
    *,
    single_name_compounds: Iterable[str] = (),
    everyday_standalone: Iterable[str] = (),
    honorifics: Iterable[str] = (),
    particles: Iterable[str] = (),
    name_followers: Iterable[str] = (),
) -> Any:
    """Build the shared Rust FST lexicon gate."""
    mod = require_native_module()
    return mod.LexiconGate(
        words_text,
        list(single_name_compounds),
        list(everyday_standalone),
        list(honorifics),
        list(particles),
        list(name_followers),
        latin_word_ranges(),
    )


class _ReadOnce:
    """Rows handed to the kernel while they are made, so they never all live at once.

    The binding accepts any object with the sequence protocol and iterates it once.
    """

    def __init__(self, rows: Iterable[Any]) -> None:
        self._rows = rows

    def __iter__(self) -> Iterator[Any]:
        return iter(self._rows)

    def __getitem__(self, index: int) -> Any:
        raise TypeError("rows are read once, in order")


def build_gated_matcher(
    patterns: Iterable[
        tuple[str, tuple[int, int, int, str, tuple[str, str], str]]
    ],
    lexicon_gate: Any,
) -> Any:
    """Build the Rust gated term matcher."""
    mod = require_native_module()
    return mod.GatedTermMatcher(_ReadOnce(patterns), lexicon_gate)


def harvest_established_renderings(
    source_text: str,
    target_text: str,
    *,
    official_pairs: Sequence[tuple[str, str]] = (),
    already_established: Sequence[tuple[str, str]] = (),
) -> tuple[tuple[str, str], ...] | None:
    """Harvest one finished segment's renderings in the shared Rust kernel.

    ``anchor_extract_v1_json`` is the single implementation of the
    ``established-renderings-v1`` contract, shared with the WASM client. The
    returned pairs are the unbounded harvest; the document anchor's own caps
    are applied by its caller. ``None`` means the kernel rejected the request
    as over its documented limit -- 2000 pairs per side, 65536 bytes of
    segment text, or 8 MiB of encoded JSON -- which the caller treats as
    "nothing established here".
    """
    mod = require_native_module()
    request = {
        "segments": [
            {
                "source_text": source_text,
                "target_text": target_text,
                "official_pairs": [list(pair) for pair in official_pairs],
                "already_established": [
                    list(pair) for pair in already_established
                ],
            }
        ]
    }
    response = json.loads(
        mod.anchor_extract_v1_json(json.dumps(request, ensure_ascii=False))
    )
    if not response.get("ok"):
        code = response.get("error", {}).get("code")
        if code in ("anchor_limit", "request_limit"):
            return None
        raise RuntimeError(f"anchor_extract_v1_json failed: {code}")
    return tuple(
        (str(source), str(target))
        for source, target in response["data"][0]["renderings"]
    )


def build_review_scanner(
    patterns: Iterable[tuple[str, int, int, str, int]],
    lexicon_gate: Any,
) -> Any:
    """Build the Rust batch review scanner.

    Each row is ``(matched_surface, review_kind, order, canonical_surface,
    one_char_mode)`` using ``wuwaterm.review`` kind codes (0=exact, 1=plural,
    2=nfkc).
    """
    mod = require_native_module()
    return mod.ReviewScanner(_ReadOnce(patterns), lexicon_gate)


class TermScanner:
    """Multi-pattern exact term scanner backed by Rust ``TermAutomaton``.

    Preserves exact overlapping emissions, dictionary surface order priority,
    and Unicode scalar ``[start, end)`` coordinates.
    """

    def __init__(self, surfaces: Sequence[str]) -> None:
        mod = require_native_module()
        impl: object = mod.TermAutomaton(list(surfaces))
        self._impl: object = impl
        self._find_all: Callable[[str], list[tuple[int, int, int]]] = getattr(
            impl, "find_all"
        )
        self._scan_and_select: Callable[[str], list[tuple[int, int, int]]] = getattr(
            impl, "scan_and_select"
        )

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
