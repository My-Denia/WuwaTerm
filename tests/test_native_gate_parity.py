"""Differential parity between the pure-Python matcher and the Rust gate.

Runs only where the optional ``_wuwaterm_text_kernel`` extension is installed
(the ``Rust Text Kernel`` workflow); the rest of CI keeps the pure-Python
suite. The cases are chosen for the decisions that can actually diverge:
overlaps, plurals, middle dots, single-character names, markup, emoji, CRLF and
a context window that differs from the matched text.

The reference side must stay pure Python: ``cjk_span`` itself delegates to the
native gate when the extension is loaded, so every reference call runs with
that delegation disabled. The native side is a counting proxy, so a test fails
if it stops crossing into Rust instead of passing by name.
"""

from __future__ import annotations

from contextlib import contextmanager
from typing import Iterator

import pytest

from wuwaterm import cjk_span
from wuwaterm.native_gate import build_gated_matcher
from wuwaterm.term_matching import TermSpanMatcher

LOCKABLE = (
    ("声骸", ("声骸", "Echo")),
    ("声骸技能", ("声骸技能", "Echo Skill")),
    ("Echo", ("声骸", "Echo")),
    ("Echo Skill", ("声骸技能", "Echo Skill")),
    ("椿", ("椿", "Camellya")),
    ("心", ("心", "Hsin")),
    ("黑海岸", ("黑海岸", "The Black Shores")),
    ("Black Shores", ("黑海岸", "The Black Shores")),
    ("海蚀", ("海蚀", "Waveworn Phenomenon")),
    ("Waveworn Phenomenon", ("海蚀", "Waveworn Phenomenon")),
    ("共鸣者", ("共鸣者", "Resonator")),
    ("Resonator", ("共鸣者", "Resonator")),
)

TEXTS = (
    "🌊使用声骸技能ababa✨",
    "New Echoes and Echo Skill",
    "回声骸骨里的声骸",
    "欢迎椿来到，香椿和红椿蕊不是同一个人",
    "椿·蕾与心·蕾，还有她的心很痛",
    "<SapTag>椿</SapTag>却没有回应",
    "3.7 和 3²．5。下一句。",
    "CRLF\r\n第二行 Echoes\r\n",
    "The Black Shores·黑海岸",
    "共鸣者共鸣者共鸣者",
    "Ｅｃｈｏ　Ｓｋｉｌｌ",
    "",
)


@contextmanager
def _pure_python_lexicon() -> Iterator[None]:
    """Disable cjk_span's native delegation, including its cached gate."""
    gate, tried = cjk_span._NATIVE_GATE, cjk_span._NATIVE_GATE_TRIED
    cjk_span._NATIVE_GATE = None
    cjk_span._NATIVE_GATE_TRIED = True
    try:
        yield
    finally:
        cjk_span._NATIVE_GATE = gate
        cjk_span._NATIVE_GATE_TRIED = tried


def _native_gate():
    gate = cjk_span.native_lexicon_gate()
    if gate is None:
        pytest.skip("_wuwaterm_text_kernel native extension is not installed")
    return gate


class _CountingMatcher:
    """Proxy that records real crossings into the PyO3 matcher."""

    def __init__(self, inner: object) -> None:
        self._inner = inner
        self.calls = 0

    def pattern_count(self) -> int:
        return int(self._inner.pattern_count())  # type: ignore[attr-defined]

    def state_count(self) -> int:
        return int(self._inner.state_count())  # type: ignore[attr-defined]

    def select_spans(self, *args: object) -> object:
        self.calls += 1
        return self._inner.select_spans(*args)  # type: ignore[attr-defined]


def _native_matcher(
    gate: object, *, nfkc_spellings: frozenset[str], include_plural: bool
) -> tuple[TermSpanMatcher, _CountingMatcher]:
    counted: list[_CountingMatcher] = []

    def factory(patterns):
        proxy = _CountingMatcher(build_gated_matcher(patterns, gate))
        counted.append(proxy)
        return proxy

    matcher = TermSpanMatcher.build(
        LOCKABLE,
        nfkc_spellings=nfkc_spellings,
        include_plural=include_plural,
        native_factory=factory,
    )
    (proxy,) = counted
    return matcher, proxy


def test_native_gate_matches_python_selection() -> None:
    gate = _native_gate()
    nfkc_sets = (frozenset(), frozenset({"Ｅｃｈｏ", "Ｅｃｈｏ Ｓｋｉｌｌ"}))
    for nfkc in nfkc_sets:
        for include_plural in (False, True):
            native_matcher, proxy = _native_matcher(
                gate, nfkc_spellings=nfkc, include_plural=include_plural
            )
            for text in TEXTS:
                context = "前" + text + "后"
                for allow_plural in (False, True):
                    with _pure_python_lexicon():
                        assert cjk_span._native_gate() is None
                        expected = TermSpanMatcher.build(
                            LOCKABLE,
                            nfkc_spellings=nfkc,
                            include_plural=include_plural,
                        ).select_spans(
                            text,
                            context,
                            1,
                            allow_plural_inflection=allow_plural,
                            nfkc_spellings=nfkc,
                        )
                    before = proxy.calls
                    got = native_matcher.select_spans(
                        text,
                        context,
                        1,
                        allow_plural_inflection=allow_plural,
                        nfkc_spellings=nfkc,
                    )
                    assert got == expected, (text, nfkc, include_plural, allow_plural)
                    if text:
                        assert proxy.calls == before + 1


def test_native_lexicon_helpers_match_python() -> None:
    gate = _native_gate()
    for text in TEXTS:
        for start in range(len(text)):
            for end in range(start + 1, min(len(text), start + 9) + 1):
                with _pure_python_lexicon():
                    expected = (
                        cjk_span.crosses_cjk_word_boundary(text, start, end),
                        cjk_span.span_inside_known_word(text, start, end),
                        cjk_span.single_character_compound_at(text, start, end),
                        cjk_span.single_character_name_context_ok(text, start, end),
                    )
                assert (
                    bool(gate.crosses_cjk_word_boundary(text, start, end)),
                    bool(gate.span_inside_known_word(text, start, end)),
                    bool(gate.single_character_compound_at(text, start, end)),
                    bool(gate.single_character_name_context_ok(text, start, end)),
                ) == expected
            with _pure_python_lexicon():
                expected_kind = cjk_span.classify_single_character_mention(
                    text, start, start + 1
                )
            kind = int(gate.classify_single_character_mention(text, start, start + 1))
            assert (
                "ordinary_word",
                "name_mention",
                "ambiguous_mention",
            )[kind] == expected_kind


def test_lookup_snapshot_wiring_builds_the_native_matcher() -> None:
    from wuwaterm import lookup
    from wuwaterm.models import TermEntry

    _native_gate()
    entries = (
        TermEntry(
            id=1,
            category="resonator",
            source_file="parity",
            source_id="1",
            text_key="name",
            zh="椿",
            en="Camellya",
            pinyin="",
            pinyin_abbrev="",
        ),
    )
    snapshot = lookup.build_lockable_snapshot({}, entries)
    assert snapshot.matcher._native is not None


def test_latin_word_ranges_cover_the_runtime_table() -> None:
    from bisect import bisect_right
    import unicodedata

    from wuwaterm.native_gate import latin_word_ranges

    ranges = latin_word_ranges()
    starts = [lo for lo, _hi in ranges]

    def covered(cp: int) -> bool:
        idx = bisect_right(starts, cp) - 1
        return idx >= 0 and cp <= ranges[idx][1]

    for cp in range(0x110000):
        ch = chr(cp)
        if unicodedata.category(ch) == "Cn":
            continue
        expected = (ch.isascii() and ch.isalnum()) or (
            ch.isalpha() and unicodedata.name(ch, "").startswith("LATIN ")
        )
        assert covered(cp) == expected, hex(cp)
