"""Consolidated PyO3 vs pure-Python differential parity suite.

Runs whenever the optional ``_wuwaterm_text_kernel`` extension is installed
(the ``Rust Text Kernel`` CI workflow); pure-Python CI skips these tests
cleanly. Covers:
- Unicode scalar predicates (``isspace`` & ``isdigit``): the full
  1,112,064-scalar sweep runs only under ``WUWATERM_FULL_UNICODE_SWEEP=1``
  (CI's Python 3.12 leg); the 3.11 leg samples boundary/delta ranges
- All 40 ``contracts/segmentation-v1.json`` fixtures + ``pair_segments_with_gaps``
- 200 seeded Unicode stress/fuzz texts + 40 dynamic bilingual pairs
- Multi-pattern Aho-Corasick (overlaps, duplicates, astral emojis, >4096 BTreeMap path)
- ``GatedTermMatcher`` (single & ``select_spans_batch``) and FST ``LexiconGate`` helpers
- ``_ReviewIndex`` ordered ``iter_matches`` and batch ``ReviewScanner.collect_mentions``
- Optional real dictionary & manuscript corpus parity when ``data/`` is present
"""

from __future__ import annotations

from bisect import bisect_right
from contextlib import contextmanager
import json
import os
from pathlib import Path
import random
import subprocess
from typing import Iterable, Iterator
import unicodedata

import pytest

from wuwaterm import (
    application,
    cjk_span,
    lookup,
    native_kernel,
    segmentation,
    structural_checks,
    text_spans,
)
from wuwaterm.english_plural import plural_forms
from wuwaterm.models import TermEntry
from wuwaterm.native_gate import (
    build_gated_matcher,
    build_review_scanner,
    latin_word_ranges,
)
from wuwaterm.review import (
    _NativeReviewAutomaton,
    _ReviewIndex,
    _v2_one_character_eligible,
    _winning_entry,
)
from wuwaterm.term_matching import (
    AhoCorasickAutomaton,
    TermSpanMatcher,
    exact_lockable_sources,
)

ROOT = Path(__file__).resolve().parents[1]
FIXTURE_PATH = ROOT / "contracts" / "segmentation-v1.json"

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

GATE_TEXTS = (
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


REVIEW_ENTRIES = (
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
    _entry(11, "item", "火", "Fire"),
)

REVIEW_TEXTS = (
    "",
    "欢迎椿来到，香椿和红椿蕊不是同一个人",
    "声骸技能与声骸、共鸣者",
    "New Echoes and Echo Skill",
    "黑海岸与 Black Shores",
    "椿·蕾与椿・蕾",
    "🌊𠮷🌊心、心大人与火",
    "回声骸骨里的声骸",
    "CRLF\r\n第二行 声骸\r\n",
    ("欢迎椿来到，香椿是树；声骸技能与共鸣者。" * 80),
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


def _require_native_module(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("WUWATERM_DISABLE_NATIVE_KERNEL", raising=False)
    native_kernel.reset_native_kernel_cache()
    mod = native_kernel._load_native_module()
    if mod is None:
        pytest.skip("_wuwaterm_text_kernel native extension is not installed")
    return mod


def _require_native_gate(monkeypatch: pytest.MonkeyPatch):
    _require_native_module(monkeypatch)
    gate = cjk_span.native_lexicon_gate()
    if gate is None:
        pytest.skip("_wuwaterm_text_kernel native extension is not installed")
    return gate


def _data_dir_candidates() -> list[Path]:
    candidates = [ROOT / "data"]
    try:
        common = subprocess.check_output(
            ["git", "rev-parse", "--git-common-dir"],
            cwd=ROOT,
            text=True,
            stderr=subprocess.DEVNULL,
        ).strip()
        if common:
            primary = (ROOT / common).resolve().parent / "data"
            if primary != candidates[0]:
                candidates.append(primary)
    except (OSError, subprocess.SubprocessError):
        pass
    return candidates


def _load_real_corpus() -> list[tuple[str, str]]:
    for data_dir in _data_dir_candidates():
        corpus_dir = data_dir / "eval-corpus" / "wuwaterm-real-manuscripts-20261110"
        if not corpus_dir.is_dir():
            continue
        files = sorted(corpus_dir.glob("*/*.txt"))
        if files:
            return [
                (f"{path.parent.name}/{path.name}", path.read_text(encoding="utf-8"))
                for path in files
            ]
    return []


def _discover_census_db() -> Path | None:
    for data_dir in _data_dir_candidates():
        db_path = data_dir / "cjk-census-3.7.db"
        if db_path.is_file() and db_path.stat().st_size > 0:
            return db_path
    return None


def _py_find_all_naive(patterns: list[str], text: str) -> list[tuple[int, int, int]]:
    """Independent per-pattern ``str.find`` oracle (no shared AC code)."""
    matches: list[tuple[int, int, int]] = []
    for order, pat in enumerate(patterns):
        if not pat:
            continue
        start = text.find(pat)
        while start != -1:
            matches.append((start, start + len(pat), order))
            start = text.find(pat, start + 1)
    return matches


def _build_unicode_stress_cases(seed: int = 20261124, count: int = 200) -> list[str]:
    rng = random.Random(seed)
    ws_chars = sorted(text_spans.WHITESPACE)
    py_only_spaces = ["\u001c", "\u001d", "\u001e", "\u001f", "\u0085"]
    tokens = [
        "甲", "乙", "声骸", "椿", "。", "．", ".", "！", "？", "!", "?", "\n",
        "\r\n", "\r\n\r\n", "\n\u3000\n", "，", "、", "；", "：", ",", ";", ":",
        "1.", "12.", "IV.", "3.7", "3²．5", "３．７", "🌊", "✨", "Alpha", "Beta",
        "Echo", "Resonator", " ", "\t",
    ]
    cases = [
        "",
        "".join(ws_chars),
        "".join(py_only_spaces),
        "".join(py_only_spaces) + "。",
        "🌊✨。3.7 和 3²．5\n\u001c\u0085。\n\nIV. Item two.\n  12.\tTabbed label.",
        "甲" * 1900,
        ("甲" * 300 + "，") * 8,
        ("Alpha " * 320).strip(),
    ]
    while len(cases) < count:
        parts = []
        for _ in range(rng.randint(5, 90)):
            r = rng.random()
            if r < 0.15:
                parts.append(rng.choice(ws_chars))
            elif r < 0.05 + 0.15:
                parts.append(rng.choice(py_only_spaces))
            else:
                parts.append(rng.choice(tokens))
        if rng.random() < 0.12:
            parts.append("甲" * rng.randint(1805, 2200))
        cases.append("".join(parts))
    return cases[:count]


_UNICODE_PARITY_RANGES: tuple[tuple[int, int], ...] = (
    (0x0000, 0x0250),    # ASCII, Latin-1, Turkish İ/ı, superscripts, vulgar fractions
    (0x0660, 0x06FA),    # Arabic-Indic & Extended Arabic-Indic digits
    (0x2000, 0x2190),    # Spaces, Cf (ZWSP/Bidi), superscripts/subscripts, Roman Nl
    (0x2460, 0x24FF),    # Circled/enclosed No numbers
    (0x3000, 0x3300),    # Ideographic space, CJK numerals, compat symbols (㋀)
    (0xFF00, 0xFF60),    # Fullwidth digits/punctuation/letters
    (0x105B0, 0x105FF),  # Todhri letters (Unicode 16.0 word-char delta)
    (0x10D30, 0x10D50),  # Hanifi Rohingya (14.0) & Garay (16.0) Nd
    (0x116C0, 0x116E0),  # Takri (14.0) & Myanmar Extended-C (16.0) Nd
    (0x11F50, 0x11F60),  # Kawi Nd (15.0 delta over 14.0)
    (0x13430, 0x13445),  # Egyptian Hieroglyph Format Controls Cf (15.0 delta)
    (0x1CCE0, 0x1CD00),  # Outlined Digits (Unicode 16.0 NFKC delta)
    (0x1D2C0, 0x1D2D8),  # Kaktovik Numerals No (15.0 delta)
    (0x1D7CE, 0x1D800),  # Mathematical Bold/Double-Struck Nd
    (0x1E4F0, 0x1E500),  # Nag Mundari Nd (15.0 delta over 14.0)
    (0x1F100, 0x1F110),  # Enclosed Alphanumeric Supplement
    (0xE0000, 0xE0080),  # Tags Cf block
)

_STRUCTURE_CAT_CODE = {"Cf": 1, "Nd": 2, "No": 3, "Nl": 4}


def _full_unicode_sweep() -> bool:
    # One gate for every full-plane traversal in this file. CI sets it only
    # on the Python 3.12 leg; other legs sample the boundary ranges instead.
    # WUWATERM_FULL_UNICODE_PARITY is the pre-unification spelling.
    return (
        os.environ.get("WUWATERM_FULL_UNICODE_SWEEP") == "1"
        or os.environ.get("WUWATERM_FULL_UNICODE_PARITY") == "1"
    )


def _sampled_codepoints() -> list[int]:
    """Representative boundary/delta codepoints covering every parity range."""
    return [
        cp
        for lo, hi in _UNICODE_PARITY_RANGES
        for cp in range(lo, hi + 1)
        if not (0xD800 <= cp <= 0xDFFF)
    ]


def test_unicode_scalar_predicates_match_runtime(monkeypatch: pytest.MonkeyPatch) -> None:
    """isspace()/isdigit() and structure Cf/Nd/No/Nl category parity.

    The full 1,112,064-scalar sweep runs only when ``_full_unicode_sweep()``
    is on (CI: the 3.12 leg); otherwise the boundary/delta ranges above stand
    in for it, so the 3.11 leg still exercises every predicate path.
    """
    mod = _require_native_module(monkeypatch)
    assert native_kernel._load_digit_safe_native_module(prefer_native=True) is not None
    # Trigger one-time structure Unicode delta configuration on the active runtime.
    native_kernel.check_segment_structure("", "", prefer_native=True)

    full = _full_unicode_sweep()
    codepoints = (
        [cp for cp in range(0x110000) if not (0xD800 <= cp <= 0xDFFF)]
        if full
        else _sampled_codepoints()
    )
    scalars = [chr(cp) for cp in codepoints]
    joined = "".join(scalars)
    flags = mod.unicode_predicate_flags(joined)
    assert len(flags) == len(scalars)
    if full:
        assert len(scalars) == 1_112_064
    cat_flags = (
        mod.structure_category_flags(joined) if hasattr(mod, "structure_category_flags") else None
    )
    if cat_flags is not None:
        assert len(cat_flags) == len(scalars)
    for index, (ch, flag) in enumerate(zip(scalars, flags, strict=True)):
        assert bool(flag & 1) == ch.isspace(), f"isspace U+{ord(ch):04X}"
        assert bool(flag & 2) == ch.isdigit(), f"isdigit U+{ord(ch):04X}"
        if cat_flags is not None:
            expected = _STRUCTURE_CAT_CODE.get(unicodedata.category(ch), 0)
            assert cat_flags[index] == expected, (
                f"structure cat U+{ord(ch):04X}: {cat_flags[index]} != {expected}"
            )


def test_segmentation_contracts_and_gap_pairing_parity(monkeypatch: pytest.MonkeyPatch) -> None:
    _require_native_module(monkeypatch)
    fixture = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    limit = int(fixture["limit"])

    for case in fixture["segment_cases"]:
        got = [s.to_dict() for s in native_kernel.segment_text(case["text"], limit, prefer_native=True)]
        assert got == case["segments"], case["name"]

    for case in fixture["pair_cases"]:
        alignments = case.get("alignments")
        if "error" in case:
            with pytest.raises(ValueError):
                native_kernel.pair_segments(
                    case["source"], case["target"], limit, alignments=alignments, prefer_native=True
                )
            with pytest.raises(ValueError):
                native_kernel.pair_segments_with_gaps(
                    case["source"], case["target"], limit, alignments=alignments, prefer_native=True
                )
        else:
            got = [
                p.to_dict()
                for p in native_kernel.pair_segments(
                    case["source"], case["target"], limit, alignments=alignments, prefer_native=True
                )
            ]
            assert got == case["pairs"], case["name"]
            nat_gap = native_kernel.pair_segments_with_gaps(
                case["source"], case["target"], limit, alignments=alignments, prefer_native=True
            )
            py_gap = native_kernel.pair_segments_with_gaps(
                case["source"], case["target"], limit, alignments=alignments, prefer_native=False
            )
            assert nat_gap == py_gap, case["name"]

    # Explicit gap topologies: source-only, target-only, both-sides, null-target + target gap,
    # and oversized aligned span beside a gap.
    gap_cases = [
        (
            "甲。\n\n乙。\n\n丙。",
            "A.\n\nC.",
            [
                {"source": {"start": 0, "end": 2, "text": "甲。"}, "target": {"start": 0, "end": 2, "text": "A."}},
                {"source": {"start": 8, "end": 10, "text": "丙。"}, "target": {"start": 4, "end": 6, "text": "C."}},
            ],
        ),
        (
            "甲。\n\n丙。",
            "A.\n\nExtra.\n\nC.",
            [
                {"source": {"start": 0, "end": 2, "text": "甲。"}, "target": {"start": 0, "end": 2, "text": "A."}},
                {"source": {"start": 4, "end": 6, "text": "丙。"}, "target": {"start": 12, "end": 14, "text": "C."}},
            ],
        ),
        (
            "甲。\n\n乙。\n\n丙。",
            "A.\n\nB.\n\nC.",
            [
                {"source": {"start": 0, "end": 2, "text": "甲。"}, "target": {"start": 0, "end": 2, "text": "A."}},
                {"source": {"start": 8, "end": 10, "text": "丙。"}, "target": {"start": 8, "end": 10, "text": "C."}},
            ],
        ),
        (
            "甲。\n\n乙。\n\n丙。\n\n丁。",
            "A.\n\nMid.\n\nD.",
            [
                {"source": {"start": 0, "end": 2, "text": "甲。"}, "target": {"start": 0, "end": 2, "text": "A."}},
                {"source": {"start": 4, "end": 6, "text": "乙。"}, "target": None},
                {"source": {"start": 12, "end": 14, "text": "丁。"}, "target": {"start": 10, "end": 12, "text": "D."}},
            ],
        ),
        (
            "甲。\n\n乙。\n\n丙。",
            "A.\n\nC.",
            [
                {"source": {"start": 0, "end": 2, "text": "甲。"}, "target": {"start": 0, "end": 2, "text": "A."}},
                {"source": {"start": 4, "end": 6, "text": "乙。"}, "target": None},
            ],
        ),
    ]
    for src, tgt, alignments in gap_cases:
        nat_res = native_kernel.pair_segments_with_gaps(src, tgt, limit, alignments, prefer_native=True)
        py_res = native_kernel.pair_segments_with_gaps(src, tgt, limit, alignments, prefer_native=False)
        assert nat_res == py_res
        assert nat_res[1] == native_kernel.GAP_SEGMENTATION_VERSION


def test_fuzz_text_spans_and_dynamic_pairs_parity(monkeypatch: pytest.MonkeyPatch) -> None:
    _require_native_module(monkeypatch)
    real_docs = _load_real_corpus()
    stress = _build_unicode_stress_cases(seed=20261124, count=200)
    all_texts = [doc for _, doc in real_docs] + stress
    for idx, text in enumerate(all_texts):
        assert native_kernel.segment_core(text, 0, len(text), prefer_native=True) == text_spans.segment_core(text, 0, len(text)), idx
        assert native_kernel.paragraph_ranges(text, prefer_native=True) == text_spans.paragraph_ranges(text), idx
        assert native_kernel.sentence_ranges(text, prefer_native=True) == text_spans.sentence_ranges(text), idx
        assert native_kernel.sentence_ranges_v2(text, prefer_native=True) == text_spans.sentence_ranges_v2(text), idx
        assert native_kernel.review_sentence_ranges_v2(text, prefer_native=True) == text_spans.review_sentence_ranges_v2(text), idx
        assert native_kernel.segment_text(text, prefer_native=True) == segmentation.segment_text(text), idx

    by_name = dict(real_docs)
    pair_inputs: list[tuple[str, str]] = []
    for folder in (
        "A1-sanhua-developer-notes",
        "A2-danjin-developer-notes",
        "A3-v3.7-maintenance-notice",
        "A4-convene-jinhsi",
        "A5-convene-camellya",
    ):
        if f"{folder}/zh.txt" in by_name and f"{folder}/en.txt" in by_name:
            pair_inputs.append((by_name[f"{folder}/zh.txt"], by_name[f"{folder}/en.txt"]))
    rng = random.Random(9911)
    for _ in range(40):
        pair_inputs.append((rng.choice(stress), rng.choice(stress)))

    for idx, (src, tgt) in enumerate(pair_inputs):
        assert native_kernel.pair_segments(src, tgt, prefer_native=True) == segmentation.pair_segments(src, tgt), idx
        assert native_kernel.pair_segments_with_gaps(
            src, tgt, prefer_native=True
        ) == segmentation.pair_segments_with_gaps(src, tgt), idx


def test_term_scanner_and_long_btreemap_selection_parity(monkeypatch: pytest.MonkeyPatch) -> None:
    _require_native_module(monkeypatch)
    surfaces = ["声骸", "声骸技能", "技能", "ab", "bab", "ab", "🌊术语", "术语", ""]
    native_scanner = native_kernel.TermScanner(surfaces, prefer_native=True)
    py_scanner = native_kernel.TermScanner(surfaces, prefer_native=False)
    assert native_scanner.backend == "native"
    assert py_scanner.backend == "python"
    # Exact UTF-8 trie state count for unique non-empty surfaces (not memory_usage / 4).
    assert native_scanner.state_count == 39
    assert native_scanner._impl.memory_usage > 0  # type: ignore[attr-defined]

    texts = [
        "",
        "🌊使用声骸技能ababa✨🌊术语声骸",
        "abababa技能声骸技能",
        # > 4096 scalars exercises the BTreeMap fallback in select_non_overlapping
        ("甲" * 4200) + "声骸技能ababa🌊术语",
    ]
    for text in texts:
        naive = native_kernel.select_longest_non_overlapping(
            _py_find_all_naive(surfaces, text), surfaces
        )
        assert native_scanner.find_all(text) == py_scanner.find_all(text), text[:40]
        assert native_scanner.scan_and_select(text) == naive, text[:40]
        assert py_scanner.scan_and_select(text) == naive, text[:40]

    # Optional real corpus & dictionary parity against independent naive str.find()
    real_docs = _load_real_corpus()
    db_path = _discover_census_db()
    if db_path is not None and real_docs:
        from wuwaterm.lookup import TermService

        lockable = exact_lockable_sources(TermService(db_path).entries())
        real_surfaces = [s for s, _ in lockable]
        nat_real = native_kernel.TermScanner(real_surfaces, prefer_native=True)
        py_real = native_kernel.TermScanner(real_surfaces, prefer_native=False)
        for name, doc in real_docs:
            naive_real = native_kernel.select_longest_non_overlapping(
                _py_find_all_naive(real_surfaces, doc), real_surfaces
            )
            assert nat_real.scan_and_select(doc) == naive_real, name
            assert py_real.scan_and_select(doc) == naive_real, name


class _CountingMatcher:
    """Proxy that records real crossings into the PyO3 matcher."""

    def __init__(self, inner: object) -> None:
        self._inner = inner
        self.calls = 0
        self.batch_calls = 0

    def pattern_count(self) -> int:
        return int(self._inner.pattern_count())  # type: ignore[attr-defined]

    def state_count(self) -> int:
        return int(self._inner.state_count())  # type: ignore[attr-defined]

    def select_spans(self, *args: object) -> object:
        self.calls += 1
        return self._inner.select_spans(*args)  # type: ignore[attr-defined]

    def select_spans_batch(self, *args: object) -> object:
        self.batch_calls += 1
        return self._inner.select_spans_batch(*args)  # type: ignore[attr-defined]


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


def test_native_gate_and_batch_select_spans_parity(monkeypatch: pytest.MonkeyPatch) -> None:
    gate = _require_native_gate(monkeypatch)
    nfkc_sets = (frozenset(), frozenset({"Ｅｃｈｏ", "Ｅｃｈｏ Ｓｋｉｌｌ"}))
    for nfkc in nfkc_sets:
        for include_plural in (False, True):
            native_matcher, proxy = _native_matcher(
                gate, nfkc_spellings=nfkc, include_plural=include_plural
            )
            with _pure_python_lexicon():
                py_matcher = TermSpanMatcher.build(
                    LOCKABLE, nfkc_spellings=nfkc, include_plural=include_plural
                )
            for allow_plural in (False, True):
                for text in GATE_TEXTS:
                    context = "前" + text + "后"
                    with _pure_python_lexicon():
                        assert cjk_span._native_gate() is None
                        expected = py_matcher.select_spans(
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

                # Batch API parity over one joined context document
                joined_parts = [t for t in GATE_TEXTS if t]
                context_doc = " | ".join(joined_parts)
                segments: list[tuple[str, int]] = []
                offset = 0
                for part in joined_parts:
                    segments.append((part, offset))
                    offset += len(part) + 3
                want_nfkc = bool(nfkc)
                batch_rows = proxy.select_spans_batch(
                    context_doc,
                    segments,
                    allow_plural,
                    want_nfkc,
                    None,
                )
                assert len(batch_rows) == len(segments)
                for (seg_text, seg_off), got_rows in zip(segments, batch_rows, strict=True):
                    single_rows = proxy.select_spans(
                        seg_text, context_doc, seg_off, allow_plural, want_nfkc, None
                    )
                    assert got_rows == single_rows


def test_native_fst_lexicon_helpers_match_python(monkeypatch: pytest.MonkeyPatch) -> None:
    gate = _require_native_gate(monkeypatch)
    assert gate.word_count() == cjk_span.LEXICON_COUNT
    assert gate.fst_bytes() > 0

    for text in GATE_TEXTS:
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
                expected_kind = cjk_span.classify_single_character_mention(text, start, start + 1)
            kind = int(gate.classify_single_character_mention(text, start, start + 1))
            assert ("ordinary_word", "name_mention", "ambiguous_mention")[kind] == expected_kind


def test_lookup_snapshot_wiring(monkeypatch: pytest.MonkeyPatch) -> None:
    _require_native_gate(monkeypatch)
    snapshot = lookup.build_lockable_snapshot({}, (_entry(1, "resonator", "椿", "Camellya"),))
    assert snapshot.matcher._native is not None


def test_latin_word_ranges_match_runtime(monkeypatch: pytest.MonkeyPatch) -> None:
    """Latin word ranges agree with the runtime's own definition.

    Full-plane sweep only under ``_full_unicode_sweep()`` (CI: 3.12 leg);
    otherwise every range edge (lo-1/lo/hi/hi+1), the shared boundary
    ranges, and the ASCII/Latin-1 block stand in for it.
    """
    _require_native_gate(monkeypatch)
    ranges = latin_word_ranges()
    starts = [lo for lo, _hi in ranges]

    def covered(cp: int) -> bool:
        idx = bisect_right(starts, cp) - 1
        return idx >= 0 and cp <= ranges[idx][1]

    if _full_unicode_sweep():
        codepoints: Iterable[int] = range(0x110000)
    else:
        sampled = set(range(0x0250))
        for lo, hi in ranges:
            sampled.update((lo - 1, lo, hi, hi + 1))
        for lo, hi in _UNICODE_PARITY_RANGES:
            sampled.update((lo, lo + 1, hi - 1, hi))
        codepoints = sorted(
            cp for cp in sampled if 0 <= cp <= 0x10FFFF and not (0xD800 <= cp <= 0xDFFF)
        )
    for cp in codepoints:
        ch = chr(cp)
        if unicodedata.category(ch) == "Cn":
            continue
        expected = (ch.isascii() and ch.isalnum()) or (
            ch.isalpha() and unicodedata.name(ch, "").startswith("LATIN ")
        )
        assert covered(cp) == expected, hex(cp)


def test_review_automaton_and_batch_review_scanner_parity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gate = _require_native_gate(monkeypatch)
    native_index = _ReviewIndex.build(REVIEW_ENTRIES)
    assert isinstance(native_index._automaton, _NativeReviewAutomaton)

    # Build a ReviewScanner with the exact same pattern table and single-char modes.
    scanner_patterns: list[tuple[str, int, int, str, int]] = []
    for order, (surface, surface_entries) in enumerate(native_index.surfaces.items()):
        if len(surface) != 1:
            one_char_mode = 0
        else:
            winner = _winning_entry(surface_entries)
            one_char_mode = (
                1
                if surface == winner.zh
                and winner.category == "resonator"
                and "\u3400" <= surface <= "\u9fff"
                else 2
            )
        scanner_patterns.append((surface, 0, order, surface, one_char_mode))
    # Pull NFKC and plural variants from the native index's payloads to guarantee identical pattern set.
    seen_exact = {(p[0], p[1], p[2], p[3]) for p in scanner_patterns}
    mode_by_surface = {p[3]: p[4] for p in scanner_patterns}
    for payload in native_index._automaton._payloads:
        kind, order, _length, surface, matched = payload
        if (matched, kind, order, surface) not in seen_exact:
            scanner_patterns.append((matched, kind, order, surface, mode_by_surface[surface]))

    review_scanner = build_review_scanner(scanner_patterns, gate)
    assert review_scanner is not None
    with pytest.raises(ValueError, match="unknown review pattern kind"):
        build_review_scanner([("声骸", 99, 0, "声骸", 0)], gate)

    monkeypatch.setenv("WUWATERM_DISABLE_NATIVE_KERNEL", "1")
    python_index = _ReviewIndex.build(REVIEW_ENTRIES)
    assert type(python_index._automaton) is AhoCorasickAutomaton
    assert native_index._automaton.pattern_count == python_index._automaton.pattern_count

    # Verify fixtures exercise overlapping suffixes and duplicate surface payloads.
    assert "Echoes" in plural_forms("Echo")
    overlap = [outs for end, outs in python_index._automaton.iter_matches("香椿") if end == 2]
    assert len(overlap) == 1
    assert {payload[3] for payload in overlap[0]} >= {"香椿", "椿"}

    for text in REVIEW_TEXTS:
        # 1. Exact ordered iter_matches parity on TermAutomaton
        assert list(native_index._automaton.iter_matches(text)) == list(
            python_index._automaton.iter_matches(text)
        ), text

        # 2. Full ReviewScanner.collect_mentions parity (review-v1 and review-v2)
        for apply_v2 in (False, True):
            for allow_plural in (False, True):
                for allow_nfkc in (False, True):
                    for excluded in (frozenset(), frozenset({"声骸", "Echo", "椿・蕾"})):
                        with _pure_python_lexicon():
                            py_spans = python_index.collect_mentions(
                                text,
                                eligible=(
                                    (
                                        lambda s, e, surf, ents, t=text: (
                                            _v2_one_character_eligible(t, s, e, surf, ents)
                                            and not cjk_span.crosses_cjk_word_boundary(t, s, e)
                                        )
                                    )
                                    if apply_v2
                                    else None
                                ),
                                allow_plural_inflection=allow_plural,
                                allow_nfkc_spelling=allow_nfkc,
                                excluded_sources=excluded,
                            )
                        expected_rows = [(sp.start, sp.end, sp.order, sp.source) for sp in py_spans]
                        got_rows = review_scanner.collect_mentions(
                            text,
                            apply_v2,
                            allow_plural,
                            allow_nfkc,
                            set(excluded) if excluded else None,
                        )
                        assert got_rows == expected_rows, (
                            text,
                            apply_v2,
                            allow_plural,
                            allow_nfkc,
                            excluded,
                        )


_STRUCTURE_EDGE_PAIRS: tuple[tuple[str, str], ...] = (
    ("", "Anything 5"),
    (" \u200b\u3000", "non-empty"),
    ("原文 5 {0}", " \u200b\u3000"),
    ("第一段\n\n第二段", "One paragraph only."),
    ("一行\n两行", "One line."),
    ("a\r\nb\r\n\r\nc", "A\nB\n\nC"),
    ("第一段 {0}\n\n第二段 5", "Only {1} paragraph 6"),
    ("{Male=他;Female=她}来了", "{Male=He;Female=She} is here"),
    ("{{a}} %1$s %d __WUWA_TERM_0123456789abcdef_0001__", "{{a}} %1$s __WUWA_TERM_0123456789abcdef_0001__"),
    ("<b><i>x</i></b>", "<b><i>x</b></i>"),
    ("<a>x</a><a name='n'/>", "</a>x<a><a name='n'/>"),
    ("每2秒可触发1次", "triggered <SapTag=1>{1}</SapTag> {Cus:Sap,S=time P=times SapTag=1} every {0}s"),
    ("获得１,０００星声", "Obtain 1000 Astrite"),
    ("获得1.5万星声", "Obtain 15,000 Astrite"),
    ("1.5 million", "150万"),
    ("二〇二四年 百分之五十", "in 2024 50%"),
    ("Get twenty-one items and two hundred and five", "获得21个和205个"),
    ("1. 第一项\n2. 第二项\n(3) 第三项", "• First\n• Second\nThird"),
    ("①攻击 ②防御 ½ Ⅳ 面积10m² ㋀", "Attack 1 2 0.5 4 Area of 10 square meters 1"),
    ("100,200,3000", "100、200"),
    ("１００,２００．５", "100、200.5"),
    ("70<数量：A。30<数量<=70：B。", "More than 70: A. 30 to 70: B."),
    ("+20% 和 +20%", "20% and −20%"),
    ("🌊暴击率 +20%", "🌊CRIT Rate −20%"),
    ("S0 R1a 6链1精接", "S0 6链"),
    ("挑战39 挑战2 挑战4", "Challenge XXXIX LVIV_A_II"),
    ("我有1个苹果", "I’ve got an apple"),
    ("9" * 2000, "9" * 2000),
    ("9" * 2000, "亿" * 2000),
    ("持续10分钟", "Lasts 10 mİns"),
    ("1 million\U000105C0", "1000000"),
    ("\U0001CCF1", "1"),
    ("获得1个", "Get \U0001CCF1 item"),
    ("一点" + "一" * 28, "1." + "1" * 28),
    ("一点" + "九" * 28, "2"),
)


def test_structure_check_native_vs_python_parity(monkeypatch: pytest.MonkeyPatch) -> None:
    """Field-by-field Rust vs Python parity across all numeric-facts fixtures & edge rules."""
    mod = _require_native_module(monkeypatch)
    assert hasattr(mod, "check_segment_structure")
    assert hasattr(mod, "check_segments_batch")

    fixture_path = ROOT / "tests" / "fixtures" / "structure-numeric-facts.json"
    fixture = json.loads(fixture_path.read_text(encoding="utf-8"))
    pairs: list[tuple[str, str]] = []
    for case in fixture["cases"]:
        pairs.append((case["source"], case["target"]))
        pairs.append((case["target"], case["source"]))
    pairs.extend(_STRUCTURE_EDGE_PAIRS)

    for src, tgt in pairs:
        nat = native_kernel.check_segment_structure(src, tgt, prefer_native=True)
        py = structural_checks.check_segment_structure_python(src, tgt)
        assert nat == py, (src[:60], tgt[:60])

    batch_nat = native_kernel.check_segments_batch(pairs, prefer_native=True)
    batch_py = native_kernel.check_segments_batch(pairs, prefer_native=False)
    assert batch_nat == batch_py

    # Verify application.check_structure batch delegation matches pure-Python results.
    app_segments = [
        application.StructureCheckSegment(segment_id=f"seg-{i}", source=src, target=tgt)
        for i, (src, tgt) in enumerate(pairs[:32])
    ]
    app_nat = application.check_structure(app_segments)
    monkeypatch.setenv("WUWATERM_DISABLE_NATIVE_KERNEL", "1")
    native_kernel.reset_native_kernel_cache()
    app_py = application.check_structure(app_segments)
    assert app_nat == app_py
