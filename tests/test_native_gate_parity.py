"""Differential parity between the pure-Python matcher and the Rust gate.

Runs only where the optional ``_wuwaterm_text_kernel`` extension is installed
(the ``Rust Text Kernel`` workflow); the rest of CI keeps the pure-Python
suite. The cases are chosen for the decisions that can actually diverge:
overlaps, plurals, middle dots, single-character names, markup, emoji, CRLF and
a context window that differs from the matched text.
"""

from __future__ import annotations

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


def _native_gate():
    gate = cjk_span.native_lexicon_gate()
    if gate is None:
        pytest.skip("_wuwaterm_text_kernel native extension is not installed")
    return gate


def test_native_gate_matches_python_selection() -> None:
    gate = _native_gate()
    nfkc_sets = (frozenset(), frozenset({"Ｅｃｈｏ", "Ｅｃｈｏ Ｓｋｉｌｌ"}))
    for nfkc in nfkc_sets:
        for include_plural in (False, True):
            python_matcher = TermSpanMatcher.build(
                LOCKABLE, nfkc_spellings=nfkc, include_plural=include_plural
            )
            native_matcher = TermSpanMatcher.build(
                LOCKABLE,
                nfkc_spellings=nfkc,
                include_plural=include_plural,
                native_factory=lambda patterns: build_gated_matcher(patterns, gate),
            )
            for text in TEXTS:
                context = "前" + text + "后"
                for allow_plural in (False, True):
                    expected = python_matcher.select_spans(
                        text,
                        context,
                        1,
                        allow_plural_inflection=allow_plural,
                        nfkc_spellings=nfkc,
                    )
                    got = native_matcher.select_spans(
                        text,
                        context,
                        1,
                        allow_plural_inflection=allow_plural,
                        nfkc_spellings=nfkc,
                    )
                    assert got == expected, (text, nfkc, include_plural, allow_plural)


def test_native_batch_matches_python_per_item() -> None:
    gate = _native_gate()
    python_matcher = TermSpanMatcher.build(LOCKABLE)
    native_matcher = TermSpanMatcher.build(
        LOCKABLE,
        native_factory=lambda patterns: build_gated_matcher(patterns, gate),
    )
    items = [(text, "前" + text + "后", 1) for text in TEXTS]
    expected = [
        python_matcher.select_spans(text, context, offset)
        for text, context, offset in items
    ]
    assert native_matcher.select_spans_batch(items) == expected


def test_native_lexicon_helpers_match_python() -> None:
    gate = _native_gate()
    for text in TEXTS:
        for start in range(len(text)):
            for end in range(start + 1, min(len(text), start + 9) + 1):
                assert bool(gate.crosses_cjk_word_boundary(text, start, end)) == (
                    cjk_span.crosses_cjk_word_boundary(text, start, end)
                )
                assert bool(gate.span_inside_known_word(text, start, end)) == (
                    cjk_span.span_inside_known_word(text, start, end)
                )
                assert bool(gate.single_character_compound_at(text, start, end)) == (
                    cjk_span.single_character_compound_at(text, start, end)
                )
                assert bool(gate.single_character_name_context_ok(text, start, end)) == (
                    cjk_span.single_character_name_context_ok(text, start, end)
                )
            kind = int(gate.classify_single_character_mention(text, start, start + 1))
            assert (
                "ordinary_word",
                "name_mention",
                "ambiguous_mention",
            )[kind] == cjk_span.classify_single_character_mention(
                text, start, start + 1
            )


def test_latin_word_ranges_cover_the_runtime_table() -> None:
    import unicodedata

    from wuwaterm.native_gate import latin_word_ranges

    ranges = latin_word_ranges()
    for cp in range(0x110000):
        ch = chr(cp)
        expected = (ch.isascii() and ch.isalnum()) or (
            ch.isalpha() and unicodedata.name(ch, "").startswith("LATIN ")
        )
        if unicodedata.category(ch) == "Cn":
            continue
        got = any(lo <= cp <= hi for lo, hi in ranges)
        assert got == expected, hex(cp)
