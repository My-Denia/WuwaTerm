"""Differential parity for the review mention scanner.

Runs only where the optional ``_wuwaterm_text_kernel`` extension is installed
(the ``Rust Text Kernel`` workflow); the rest of CI skips it. The production
``_ReviewIndex`` is built twice from the same entries: once with the Rust
``TermAutomaton`` and once with the native path disabled. The test compares the
two automata's complete ordered ``iter_matches`` output, so a missing suffix
match or a reordered emission fails before ``collect_mentions`` can hide it.
The fixtures assert their own coverage: 香椿 and 椿 end at the same position,
and "Echoes" is both an exact surface and the plural of "Echo".
"""

from __future__ import annotations

import pytest

from wuwaterm.english_plural import plural_forms
from wuwaterm.models import TermEntry
from wuwaterm.review import _NativeReviewAutomaton, _ReviewIndex
from wuwaterm.term_matching import AhoCorasickAutomaton


def _entry(index: int, category: str, zh: str, en: str) -> TermEntry:
    return TermEntry(
        id=index,
        category=category,
        source_file="parity",
        source_id=str(index),
        text_key=f"Key_{index}",
        zh=zh,
        en=en,
        pinyin="",
        pinyin_abbrev="",
    )


ENTRIES = (
    _entry(1, "resonator", "椿", "Camellya"),
    _entry(2, "resonator", "香椿", "Toon"),
    _entry(3, "core_term", "声骸", "Echo"),
    _entry(4, "core_term", "声骸技能", "Echo Skill"),
    _entry(5, "resonator", "心", "Hsin"),
    _entry(6, "core_term", "黑海岸", "Black Shores"),
    _entry(7, "resonator", "椿·蕾", "Camellya: Bud"),
    _entry(8, "resonator", "𠮷", "Yoshi"),
    _entry(9, "core_term", "共鸣者", "Resonator"),
    _entry(10, "core_term", "回响叠加", "Echoes"),
)

TEXTS = (
    "",
    "欢迎椿来到，香椿和红椿蕊不是同一个人",
    "声骸技能与声骸、共鸣者",
    "New Echoes and Echo Skill",
    "黑海岸与 Black Shores",
    "椿·蕾与椿・蕾",
    "🌊𠮷🌊心",
    "CRLF\r\n第二行 声骸\r\n",
    ("欢迎椿来到，香椿是树；声骸技能与共鸣者。" * 80),
)


def _iter(automaton, text: str) -> list:
    return list(automaton.iter_matches(text))


def test_review_native_scan_matches_python(monkeypatch: pytest.MonkeyPatch) -> None:
    pytest.importorskip("_wuwaterm_text_kernel")
    native_index = _ReviewIndex.build(ENTRIES)
    assert isinstance(native_index._automaton, _NativeReviewAutomaton)

    monkeypatch.setenv("WUWATERM_DISABLE_NATIVE_KERNEL", "1")
    python_index = _ReviewIndex.build(ENTRIES)
    assert type(python_index._automaton) is AhoCorasickAutomaton

    assert native_index._automaton.pattern_count == python_index._automaton.pattern_count

    # The fixtures must really contain the cases the raw comparison guards.
    assert "Echoes" in plural_forms("Echo")
    overlap = [outs for end, outs in python_index._automaton.iter_matches("香椿") if end == 2]
    assert len(overlap) == 1
    assert {payload[3] for payload in overlap[0]} >= {"香椿", "椿"}
    same_match = [
        payload
        for end, outs in python_index._automaton.iter_matches("Echoes")
        if end == 6
        for payload in outs
        if payload[4] == "Echoes"
    ]
    assert {payload[3] for payload in same_match} == {"Echo", "Echoes"}

    for text in TEXTS:
        assert _iter(native_index._automaton, text) == _iter(
            python_index._automaton, text
        ), text
