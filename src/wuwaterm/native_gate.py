"""Optional Rust bindings for term gating and the pinned CJK lexicon.

This module is the leaf of the matching stack: it imports no other
``wuwaterm`` module, so ``cjk_span`` can consult the native gate while
``native_kernel`` keeps its Aho-Corasick fallback.

Every entry point returns ``None`` when the optional
``_wuwaterm_text_kernel`` extension is absent or
``WUWATERM_DISABLE_NATIVE_KERNEL=1`` is set, and callers keep their
pure-Python path.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
import importlib
import os
from types import ModuleType
from typing import Any
import unicodedata

_NATIVE_MODULE_NAME = "_wuwaterm_text_kernel"
_DISABLE_ENV = "WUWATERM_DISABLE_NATIVE_KERNEL"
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

_UNSET = object()
_native_module_cache: ModuleType | None | object = _UNSET
_latin_word_ranges_cache: list[tuple[int, int]] | None = None


def _is_native_disabled() -> bool:
    raw = os.environ.get(_DISABLE_ENV, "").strip().lower()
    return raw in {"1", "true", "yes", "on"}


def _import_native_module() -> ModuleType | None:
    global _native_module_cache
    if _native_module_cache is _UNSET:
        try:
            mod: ModuleType | None = importlib.import_module(_NATIVE_MODULE_NAME)
        except ImportError:
            mod = None
        if mod is not None:
            configure_native_digit_table(mod)
        _native_module_cache = mod
    assert _native_module_cache is not _UNSET
    return _native_module_cache  # type: ignore[return-value]


def load_native_module() -> ModuleType | None:
    if _is_native_disabled():
        return None
    return _import_native_module()


def require_native_module(*, prefer_native: bool = True) -> ModuleType:
    """Return the compiled ``_wuwaterm_text_kernel`` extension or raise RuntimeError.

    Used by modules whose pure-Python implementations have been retired
    (``text_spans``, ``segmentation``, ``structural_checks``). Not disabled by
    ``WUWATERM_DISABLE_NATIVE_KERNEL`` because no Python fallback remains.
    Passing ``prefer_native=False`` fails closed with ``RuntimeError``.
    """
    if not prefer_native:
        raise RuntimeError(
            "pure-Python fallback for text_spans, segmentation, structural_checks, "
            "and UTF-16 coordinates has been retired; _wuwaterm_text_kernel is the "
            "sole implementation."
        )
    mod = _import_native_module()
    if mod is None:
        raise RuntimeError(
            "_wuwaterm_text_kernel native extension is required; install the "
            "wuwaterm-text-kernel cp311-abi3 wheel or build it with "
            "`maturin develop --release -m crates/wuwaterm-text-kernel-py/Cargo.toml`."
        )
    return mod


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
    """Return True when the optional Rust PyO3 extension is loaded and enabled."""
    return load_native_module() is not None


def kernel_backend(*, prefer_native: bool = True) -> str:
    """Return the active backend name (``'native'`` or ``'python'``)."""
    if prefer_native and load_native_module() is not None:
        return "native"
    return "python"


_LATIN_TABLE_UNICODE_VERSION = (15, 0, 0)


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


def build_lexicon_gate(
    words_text: str,
    *,
    single_name_compounds: Iterable[str] = (),
    everyday_standalone: Iterable[str] = (),
    honorifics: Iterable[str] = (),
    particles: Iterable[str] = (),
    name_followers: Iterable[str] = (),
) -> Any | None:
    """Build the shared native lexicon gate, or None without the extension.

    Newer FST-backed wheels expose ``fst_bytes`` and accept ``words_text``
    directly as a single string; older wheels expect a ``list[str]``.
    """
    mod = load_native_module()
    gate_class = getattr(mod, "LexiconGate", None) if mod is not None else None
    if gate_class is None:
        return None
    words_arg: str | list[str] = (
        words_text
        if hasattr(gate_class, "fst_bytes")
        else [line for line in words_text.splitlines() if line]
    )
    return gate_class(
        words_arg,
        list(single_name_compounds),
        list(everyday_standalone),
        list(honorifics),
        list(particles),
        list(name_followers),
        latin_word_ranges(),
    )


def build_gated_matcher(
    patterns: Sequence[
        tuple[str, tuple[int, int, int, str, tuple[str, str], str]]
    ],
    lexicon_gate: Any | None,
) -> Any | None:
    """Build the native gated term matcher, or None without the extension.

    Newer wheels expose ``select_spans_batch`` and accept the nested pattern
    tuples directly; older wheels require flattened 8-tuples.
    """
    mod = load_native_module()
    matcher_class = getattr(mod, "GatedTermMatcher", None) if mod is not None else None
    if matcher_class is None or lexicon_gate is None:
        return None
    if hasattr(matcher_class, "select_spans_batch"):
        return matcher_class(patterns, lexicon_gate)
    rows = [
        (
            surface,
            kind,
            order,
            match_len,
            span_source,
            official[0],
            official[1],
            gate_text,
        )
        for surface, (
            kind,
            order,
            match_len,
            span_source,
            official,
            gate_text,
        ) in patterns
    ]
    return matcher_class(rows, lexicon_gate)


def build_review_scanner(
    patterns: Sequence[tuple[str, int, int, str, int]],
    lexicon_gate: Any | None,
) -> Any | None:
    """Build the native batch review scanner, or None without the extension.

    Each row is ``(matched_surface, review_kind, order, canonical_surface,
    one_char_mode)`` using ``wuwaterm.review`` kind codes (0=exact, 1=plural,
    2=nfkc).
    """
    mod = load_native_module()
    scanner_class = getattr(mod, "ReviewScanner", None) if mod is not None else None
    if scanner_class is None or lexicon_gate is None:
        return None
    return scanner_class(patterns, lexicon_gate)


def build_term_automaton(surfaces: Iterable[str]) -> Any | None:
    """Build the native multi-pattern scanner, or None without the extension.

    ``TermAutomaton`` enumerates ``surfaces`` in order, so ``find_all`` reports
    each match's input index as its ``order`` and a caller resolves its own
    payloads by that index. ``surfaces`` is consumed only when the extension
    is enabled, so a disabled runtime never materializes the list.
    """
    mod = load_native_module()
    automaton_class = getattr(mod, "TermAutomaton", None) if mod is not None else None
    if automaton_class is None:
        return None
    return automaton_class(list(surfaces))
