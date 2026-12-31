"""Consolidated PyO3 native-contract and runtime-alignment suite.

Runs whenever the ``_wuwaterm_text_kernel`` extension is installed. Covers:
- Unicode scalar predicates (``isspace``, ``isdigit``, ``latin_word_ranges``):
  full 1,112,064-scalar sweep under ``WUWATERM_FULL_UNICODE_SWEEP=1`` (CI's
  Python 3.12 leg), or boundary/delta ranges on 3.11
- All 40 ``contracts/segmentation-v1.json`` fixtures + ``pair_segments_with_gaps``
- Multi-pattern Aho-Corasick ``TermScanner`` against an independent naive
  ``str.find()`` oracle (overlaps, duplicates, astral emojis, >4096 BTreeMap)
- ``GatedTermMatcher`` batch/single consistency and FST ``LexiconGate`` wiring
- ``ReviewScanner`` contract and error handling
"""

from __future__ import annotations

from bisect import bisect_right
import hashlib
import json
import os
from pathlib import Path
import subprocess
from typing import Iterable, Sequence
import unicodedata

import pytest

from wuwaterm import (
    cjk_span,
    lookup,
    native_kernel,
    segmentation,
)
from wuwaterm.models import TermEntry
from wuwaterm.native_kernel import (
    build_review_scanner,
    latin_word_ranges,
)
from wuwaterm.review import _ReviewIndex
from wuwaterm.term_matching import (
    TermSpanMatcher,
    exact_lockable_sources,
)

ROOT = Path(__file__).resolve().parents[1]
FIXTURE_PATH = ROOT / "contracts" / "segmentation-v1.json"
STRUCTURED_FORMATS_FIXTURE_PATH = (
    ROOT / "contracts" / "structured-formats-v1" / "cases.json"
)
SUBTITLE_QA_FIXTURE_PATH = ROOT / "contracts" / "structured-formats-v1" / "qa_cases.json"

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
    ("ﬁre", ("火焰", "fire")),
    ("椿·蕾", ("椿·蕾", "Camellya: Bud")),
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
    "fire and 椿・蕾",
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


def test_native_pairing_reads_only_displayed_cells_on_the_inspected_snapshot():
    mod = _require_native_module()
    doc, _ = mod.manuscript(json.dumps(dict(op="open", key="a" * 32, source="甲🌙\n甲", target="A\nA")), None)
    (left, right), proposals, together, todo = doc.pairing()
    assert together and proposals == 2 and todo == [(0, 0), (0, 1)]
    assert len(left) == len(right) == 2 and left.first_row(None) == 0
    assert left.first_row(2) == right.first_row(2) == 1
    assert left[1] == {"span": [3, 4], "kind": "proposal", "other": 1}
    with pytest.raises(IndexError):
        right[2]
    assert doc.review_links() == []
    confirmed, _ = mod.manuscript('{"op":"confirm_order"}', doc)
    assert confirmed.review_links() == [(0, [0, 2], [0, 1], True), (1, [3, 4], [2, 3], True)]
    rules = dict(direction="en", terms=[], official_pairs=[])
    assert not doc.consistency(json.dumps(rules))
    review = confirmed.consistency(json.dumps(rules))
    assert review.position(1) == 1 and review.position(2) is None
    assert len(review) == 2 and review[1] == (1, [3, 4], [2, 3], True)
    with pytest.raises(IndexError):
        review[2]
    snapshot = dict(rules, segments=[dict(source=s, target="A", protected=True) for s in ("甲🌙", "甲")])
    scan = mod.lqa_scan_v1_json(json.dumps(dict(snapshot, include_positions=True)))
    assert json.loads(review.scan()) == json.loads(scan)
    selection = dict(source="甲", replacement="B", segment_indices="matching")
    plan = mod.lqa_plan_v1_json(json.dumps(dict(selection, snapshot=snapshot)))
    assert json.loads(review.plan(json.dumps(selection))) == json.loads(plan)
    with pytest.raises(ValueError, match="invalid_request"):
        confirmed.consistency(json.dumps(snapshot))
    assert confirmed.pairing()[0][0].first_row(None) is None
    assert left[1]["kind"] == "proposal"
    assert doc.receipts() == confirmed.receipts() == []
    draft, _ = mod.manuscript(json.dumps(dict(op="open", key="b" * 32, source="甲", target="")), None)
    landed, _ = mod.manuscript('{"op":"reuse","matches":[[[0,1],null,"A"]]}', draft)
    _, response = mod.manuscript('{"op":"receipt","start":0}', landed)
    assert landed.receipts() == [json.loads(response)[1]["receipt"]]


def test_native_undo_reads_only_modified_texts_and_distinguishes_empty():
    apply = _require_native_module().manuscript
    doc, _ = apply(json.dumps(dict(op="open", key="c" * 32, source="甲🌙", target="A")), None)
    paired, _ = apply('{"op":"confirm_order"}', doc)
    assert paired.changed_texts(doc) == (None, None)
    cleared, _ = apply('{"op":"edit","edits":[{"side":"target","start":0,"end":1,"text":""}]}', paired)
    assert paired.changed_texts(cleared) == (None, "A")
    assert cleared.changed_texts(paired) == (None, "")
    edited, _ = apply('{"op":"edit","edits":[{"side":"source","start":0,"end":1,"text":"乙"}]}', cleared)
    assert edited.changed_texts(cleared) == ("乙🌙", None)
    assert doc.changed_texts(edited) == ("甲🌙", "A")


def _require_native_module():
    native_kernel.reset_native_kernel_cache()
    mod = native_kernel.load_native_module()
    if mod is None:
        pytest.skip("_wuwaterm_text_kernel native extension is not installed")
    return mod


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


def _py_select_longest_non_overlapping(
    matches: Sequence[tuple[int, int, int]],
    surfaces: Sequence[str],
) -> list[tuple[int, int, int]]:
    ordered = sorted(
        matches,
        key=lambda item: (-(item[1] - item[0]), item[2], item[0], surfaces[item[2]]),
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


def _full_unicode_sweep() -> bool:
    # One gate for full-plane traversal in this file. CI sets it only on the
    # Python 3.12 leg; other legs sample the boundary ranges instead.
    return os.environ.get("WUWATERM_FULL_UNICODE_SWEEP") == "1"


def _sampled_codepoints() -> list[int]:
    """Representative boundary/delta codepoints covering every parity range."""
    return [
        cp
        for lo, hi in _UNICODE_PARITY_RANGES
        for cp in range(lo, hi + 1)
        if not (0xD800 <= cp <= 0xDFFF)
    ]


def test_unicode_scalar_predicates_match_runtime() -> None:
    """``isspace()`` / ``isdigit()`` parity against the active Python runtime.

    The full 1,112,064-scalar sweep runs only when ``_full_unicode_sweep()``
    is on (CI: the 3.12 leg); otherwise the boundary/delta ranges above stand
    in for it, so the 3.11 leg still exercises every predicate path.
    """
    mod = _require_native_module()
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
    for ch, flag in zip(scalars, flags, strict=True):
        assert bool(flag & 1) == ch.isspace(), f"isspace U+{ord(ch):04X}"
        assert bool(flag & 2) == ch.isdigit(), f"isdigit U+{ord(ch):04X}"


def test_latin_word_ranges_match_runtime() -> None:
    """Latin word ranges agree with the runtime's own definition.

    Full-plane sweep only under ``_full_unicode_sweep()`` (CI: 3.12 leg);
    otherwise every range edge (lo-1/lo/hi/hi+1), the shared boundary
    ranges, and the ASCII/Latin-1 block stand in for it.
    """
    _require_native_module()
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


def test_segmentation_contracts_and_gap_pairing_native() -> None:
    _require_native_module()
    fixture = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    limit = int(fixture["limit"])

    for case in fixture["segment_cases"]:
        got = [s.to_dict() for s in segmentation.segment_text(case["text"], limit)]
        assert got == case["segments"], case["name"]

    for case in fixture["pair_cases"]:
        alignments = case.get("alignments")
        if "error" in case:
            with pytest.raises(ValueError):
                segmentation.pair_segments(
                    case["source"], case["target"], limit, alignments=alignments
                )
            with pytest.raises(ValueError):
                segmentation.pair_segments_with_gaps(
                    case["source"], case["target"], limit, alignments=alignments
                )
        else:
            got = [
                p.to_dict()
                for p in segmentation.pair_segments(
                    case["source"], case["target"], limit, alignments=alignments
                )
            ]
            assert got == case["pairs"], case["name"]
            gap_pairs, gap_version = segmentation.pair_segments_with_gaps(
                case["source"], case["target"], limit, alignments=alignments
            )
            if gap_version == segmentation.SEGMENTATION_VERSION:
                assert [p.to_dict() for p in gap_pairs] == case["pairs"], case["name"]
            else:
                assert gap_version == segmentation.GAP_SEGMENTATION_VERSION, case["name"]
                assert gap_pairs, case["name"]

    # Explicit gap topologies: source-only, target-only, both-sides, null-target + target gap,
    # and null-target + trailing gap.
    gap_cases: list[tuple[str, str, list[dict[str, object]], list[str]]] = [
        (
            "甲。\n\n乙。\n\n丙。",
            "A.\n\nC.",
            [
                {"source": {"start": 0, "end": 2, "text": "甲。"}, "target": {"start": 0, "end": 2, "text": "A."}},
                {"source": {"start": 8, "end": 10, "text": "丙。"}, "target": {"start": 4, "end": 6, "text": "C."}},
            ],
            ["ready", "untranslated", "ready"],
        ),
        (
            "甲。\n\n丙。",
            "A.\n\nExtra.\n\nC.",
            [
                {"source": {"start": 0, "end": 2, "text": "甲。"}, "target": {"start": 0, "end": 2, "text": "A."}},
                {"source": {"start": 4, "end": 6, "text": "丙。"}, "target": {"start": 12, "end": 14, "text": "C."}},
            ],
            ["ready", "unpaired_target", "ready"],
        ),
        (
            "甲。\n\n乙。\n\n丙。",
            "A.\n\nB.\n\nC.",
            [
                {"source": {"start": 0, "end": 2, "text": "甲。"}, "target": {"start": 0, "end": 2, "text": "A."}},
                {"source": {"start": 8, "end": 10, "text": "丙。"}, "target": {"start": 8, "end": 10, "text": "C."}},
            ],
            ["ready", "needs_manual_split", "ready"],
        ),
        (
            "甲。\n\n乙。\n\n丙。\n\n丁。",
            "A.\n\nMid.\n\nD.",
            [
                {"source": {"start": 0, "end": 2, "text": "甲。"}, "target": {"start": 0, "end": 2, "text": "A."}},
                {"source": {"start": 4, "end": 6, "text": "乙。"}, "target": None},
                {"source": {"start": 12, "end": 14, "text": "丁。"}, "target": {"start": 10, "end": 12, "text": "D."}},
            ],
            ["ready", "needs_manual_split", "ready"],
        ),
        (
            "甲。\n\n乙。\n\n丙。",
            "A.\n\nC.",
            [
                {"source": {"start": 0, "end": 2, "text": "甲。"}, "target": {"start": 0, "end": 2, "text": "A."}},
                {"source": {"start": 4, "end": 6, "text": "乙。"}, "target": None},
            ],
            ["ready", "needs_manual_split"],
        ),
    ]
    for src, tgt, alignments, expected_statuses in gap_cases:
        pairs, version = segmentation.pair_segments_with_gaps(src, tgt, limit, alignments)
        assert version == segmentation.GAP_SEGMENTATION_VERSION
        assert [p.status for p in pairs] == expected_statuses
        assert "".join(src[p.source.start : p.source.end] for p in pairs) == src
        assert "".join(tgt[p.target.start : p.target.end] for p in pairs) == tgt


def test_term_scanner_and_long_btreemap_selection() -> None:
    _require_native_module()
    surfaces = ["声骸", "声骸技能", "技能", "ab", "bab", "ab", "🌊术语", "术语", ""]
    native_scanner = native_kernel.TermScanner(surfaces)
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
        naive_raw = _py_find_all_naive(surfaces, text)
        naive_selected = _py_select_longest_non_overlapping(naive_raw, surfaces)
        assert sorted(native_scanner.find_all(text)) == sorted(naive_raw), text[:40]
        assert native_scanner.scan_and_select(text) == naive_selected, text[:40]

    # Optional real corpus & dictionary check against independent naive str.find()
    real_docs = _load_real_corpus()
    db_path = _discover_census_db()
    if db_path is not None and real_docs:
        from wuwaterm.lookup import TermService

        lockable = exact_lockable_sources(TermService(db_path).entries())
        real_surfaces = [s for s, _ in lockable]
        nat_real = native_kernel.TermScanner(real_surfaces)
        for name, doc in real_docs:
            naive_real = _py_select_longest_non_overlapping(
                _py_find_all_naive(real_surfaces, doc), real_surfaces
            )
            assert nat_real.scan_and_select(doc) == naive_real, name


def test_native_gate_batch_select_spans_and_snapshot_wiring() -> None:
    _require_native_module()
    gate = cjk_span.native_lexicon_gate()
    assert gate.word_count() == cjk_span.LEXICON_COUNT
    assert gate.fst_bytes() > 0

    snapshot = lookup.build_lockable_snapshot({}, (_entry(1, "resonator", "椿", "Camellya"),))
    assert snapshot.matcher._native is not None

    joined_parts = [t for t in GATE_TEXTS if t]
    context_doc = " | ".join(joined_parts)
    segments: list[tuple[str, int]] = []
    offset = 0
    for part in joined_parts:
        segments.append((part, offset))
        offset += len(part) + 3

    for nfkc in (frozenset(), frozenset({"fire", "椿・蕾"})):
        matcher = TermSpanMatcher.build(LOCKABLE, nfkc_spellings=nfkc, include_plural=True, uninflected=frozenset())
        for allow_plural in (False, True):
            batch_spans = matcher.select_spans_batch(
                context_doc,
                segments,
                allow_plural_inflection=allow_plural,
                nfkc_spellings=nfkc,
            )
            assert len(batch_spans) == len(segments)
            matched_sources = {sp.source for spans in batch_spans for sp in spans}
            assert ("ﬁre" in matched_sources) is bool(nfkc)
            assert ("椿·蕾" in matched_sources) is True
            nfkc_seg_sources = {sp.source for sp in batch_spans[-1]}
            assert ("椿·蕾" in nfkc_seg_sources) is bool(nfkc)
            for (seg_text, seg_off), got_spans in zip(segments, batch_spans, strict=True):
                single_spans = matcher.select_spans(
                    seg_text,
                    context_doc,
                    seg_off,
                    allow_plural_inflection=allow_plural,
                    nfkc_spellings=nfkc,
                )
                assert got_spans == single_spans


def test_projected_candidates_require_complete_source_boundaries() -> None:
    _require_native_module()
    matcher = TermSpanMatcher.build((("株)店", ("株)店", "Partial")), ("店铺", ("店铺", "Shop"))), uninflected=frozenset())
    # The longer match starts inside the expansion of ㈱. Reject it before
    # selecting overlaps, so it cannot suppress the valid shorter term.
    def scan(boundaries, segments):
        return matcher.select_projected_spans_batch(
            "(株)店铺", "㈱店铺", boundaries, segments, frozenset(),
            allow_plural_inflection=False, nfkc_spellings=frozenset(),
        )

    mapping = {0: 0, 3: 1, 4: 2, 5: 3}
    spans, = scan(mapping, [(0, 5)])
    assert [(s.start, s.end, s.source) for s in spans] == [(3, 5, "店铺")]
    with pytest.raises(ValueError, match="boundary map"):
        scan({0: 0, 3: 4, 5: 3}, [(0, 5)])
    with pytest.raises(ValueError, match="unaligned query segment"):
        scan(mapping, [(1, 5)])


def test_review_scanner_contract_and_error_handling() -> None:
    _require_native_module()
    gate = cjk_span.native_lexicon_gate()
    with pytest.raises(ValueError, match="unknown review pattern kind"):
        build_review_scanner([("声骸", 99, 0, "声骸", 0)], gate)

    index = _ReviewIndex.build(REVIEW_ENTRIES)
    assert index.collect_mentions("") == []

    # review-v2 gates: 欢迎椿 admitted, 香椿 matches the longer term, 红椿蕊 vetoed, 回声骸骨 vetoed.
    v2_mentions = index.collect_mentions(
        "欢迎椿来到，香椿和红椿蕊，回声骸骨里的声骸，椿・蕾与New Echoes and Resonators",
        apply_v2_gates=True,
        allow_plural_inflection=True,
        allow_nfkc_spelling=True,
    )
    assert [m.source for m in v2_mentions] == [
        "椿",
        "香椿",
        "声骸",
        "椿·蕾",
        "Echoes",
        "Resonator",
    ]

    # Exclusions withhold matching NFKC spellings and plural inflections.
    excluded_mentions = index.collect_mentions(
        "椿・蕾与New Echoes and Resonators",
        apply_v2_gates=True,
        allow_plural_inflection=True,
        allow_nfkc_spelling=True,
        excluded_sources=frozenset({"椿・蕾", "Resonator"}),
    )
    excluded_sources_found = [m.source for m in excluded_mentions]
    assert "椿·蕾" not in excluded_sources_found
    assert "Resonator" not in excluded_sources_found
    assert "Echoes" in excluded_sources_found

    # review-v1 keeps cross-word spans without v2 CJK boundary veto.
    v1_mentions = index.collect_mentions("回声骸骨里的声骸", apply_v2_gates=False)
    assert [m.source for m in v1_mentions] == ["声骸", "声骸"]


def test_personal_translation_memory_pyo3_round_trip() -> None:
    mod = _require_native_module()
    assert "wuwaterm-tm-v1" in mod.KERNEL_CAPABILITIES
    raw = (ROOT / "crates/wuwaterm-text-kernel/tests/tm-v1.json").read_bytes().decode()
    parsed = json.loads(mod.tm_dispatch(json.dumps({"op": "parse", "raw": raw})))
    assert parsed == {"ok": True, "data": json.loads(raw)}
    request = json.dumps({"op": "format", "file": parsed["data"]})
    assert json.loads(mod.tm_dispatch(request)) == {"ok": True, "data": raw}


def test_structured_formats_v1_pyo3_contract_and_parity() -> None:
    """Verify `structured-formats-v1` golden fixtures and limits via PyO3."""
    mod = _require_native_module()
    assert mod.STRUCTURED_FORMATS_VERSION == "structured-formats-v1"
    assert "structured-formats-v1" in mod.KERNEL_CAPABILITIES
    assert mod.MAX_STRUCTURED_FILE_BYTES == 1_048_576
    assert mod.MAX_STRUCTURED_SEGMENTS == 512
    assert mod.MAX_JSON_DEPTH == 64
    assert mod.MAX_AUTO_ALIGNMENTS == 64

    fixture = json.loads(STRUCTURED_FORMATS_FIXTURE_PATH.read_text(encoding="utf-8"))
    assert fixture["version"] == mod.STRUCTURED_FORMATS_VERSION

    suites = (
        ("parse", fixture["parse_cases"], mod.formats_parse_v1),
        ("export", fixture["export_cases"], mod.formats_export_v1),
        ("validate", fixture["validate_cases"], mod.formats_validate_slots_v1),
        ("rfc4180_parse", fixture["rfc4180_parse_cases"], mod.rfc4180_parse_rows_v1),
        ("rfc4180_format", fixture["rfc4180_format_cases"], mod.rfc4180_format_rows_v1),
    )
    for suite_name, cases, fn in suites:
        for case in cases:
            case_label = f"{suite_name}/{case['name']}"
            resp = json.loads(fn(json.dumps(case["request"], ensure_ascii=False)))
            if "expect_error" in case:
                assert resp["ok"] is False, (case_label, resp)
                for key, exp_val in case["expect_error"].items():
                    assert resp["error"].get(key) == exp_val, (case_label, key, resp)
            else:
                assert resp["ok"] is True, (case_label, resp)
                assert resp["data"]["format_version"] == mod.STRUCTURED_FORMATS_VERSION
                for key, exp_val in case["expect"].items():
                    assert resp["data"].get(key) == exp_val, (case_label, key, resp)

    # Verify SHA-256 digests match Python hashlib and error responses never echo raw text.
    sample = "1\n00:00:01,000 --> 00:00:03,000\n今汐\n"
    parsed = json.loads(mod.formats_parse_v1(json.dumps({"raw": sample, "kind": "srt"})))
    assert parsed["ok"] is True
    assert parsed["data"]["raw_sha256"] == hashlib.sha256(sample.encode("utf-8")).hexdigest()
    assert (
        parsed["data"]["source_slots_sha256"]
        == hashlib.sha256("今汐".encode("utf-8")).hexdigest()
    )

    sentinel = "PYO3_SECRET_SENTINEL_7391"
    bad_resp_text = mod.formats_parse_v1(json.dumps({"raw": sentinel, "kind": "srt"}))
    assert sentinel not in bad_resp_text
    assert json.loads(bad_resp_text) == {
        "ok": False,
        "error": {"code": "structured_invalid_srt"},
    }


def test_subtitle_qa_and_proofsheet_pyo3_contract() -> None:
    """Verify `subtitle-qa-v1` and `proofsheet-export-v1` golden fixtures."""
    mod = _require_native_module()
    assert mod.SUBTITLE_QA_VERSION == "subtitle-qa-v1"
    assert mod.PROOFSHEET_EXPORT_VERSION == "proofsheet-export-v1"
    assert "subtitle-qa-v1" in mod.KERNEL_CAPABILITIES
    assert "proofsheet-export-v1" in mod.KERNEL_CAPABILITIES
    assert mod.PROOFSHEET_SRT_COLUMNS == 12
    assert mod.PROOFSHEET_SLOT_COLUMNS == 5
    assert mod.MAX_SEGMENT_NOTES == 512
    assert mod.MAX_SEGMENT_NOTE_BYTES == 1024
    assert mod.SUBTITLE_QA_RULES[0] == "invalid_duration"
    assert "untranslated_cue" in mod.SUBTITLE_QA_RULES

    fixture = json.loads(SUBTITLE_QA_FIXTURE_PATH.read_text(encoding="utf-8"))
    assert fixture["version"] == mod.SUBTITLE_QA_VERSION
    assert fixture["proofsheet_version"] == mod.PROOFSHEET_EXPORT_VERSION

    suites = (
        (
            "qa",
            fixture["qa_cases"],
            mod.formats_srt_qa_v1,
            "qa_version",
            mod.SUBTITLE_QA_VERSION,
        ),
        (
            "proofsheet",
            fixture["proofsheet_cases"],
            mod.formats_export_proofsheet_v1,
            "proofsheet_version",
            mod.PROOFSHEET_EXPORT_VERSION,
        ),
    )
    for suite_name, cases, fn, version_key, version in suites:
        for case in cases:
            case_label = f"{suite_name}/{case['name']}"
            request = json.dumps(case["request"], ensure_ascii=False)
            resp = json.loads(fn(request))
            if "expect_error" in case:
                assert resp["ok"] is False, (case_label, resp)
                for key, exp_val in case["expect_error"].items():
                    assert resp["error"].get(key) == exp_val, (case_label, key, resp)
            else:
                assert resp["ok"] is True, (case_label, resp)
                assert resp["data"][version_key] == version, (case_label, resp)
                for key, exp_val in case["expect"].items():
                    assert resp["data"].get(key) == exp_val, (case_label, key, resp)

    # A non-finite threshold must fail closed: `json.dumps` emits a bare NaN
    # literal, which the kernel refuses instead of reading it as "disabled".
    nan_response = json.loads(
        mod.formats_srt_qa_v1(
            json.dumps(
                {
                    "raw": "1\n00:00:01,000 --> 00:00:03,000\n今汐\n",
                    "kind": "srt",
                    "target": "",
                    "preset": "cjk_standard",
                    "thresholds": {"max_cps": float("nan")},
                }
            )
        )
    )
    assert nan_response["ok"] is False
    assert nan_response["error"]["code"] == "structured_invalid_request"

    # Both endpoints stay raw-text-free on failure.
    sentinel = "PYO3_QA_SECRET_SENTINEL_4391"
    for handler, request in (
        (mod.formats_srt_qa_v1, {"raw": sentinel, "preset": "cjk_standard", "target": ""}),
        (mod.formats_export_proofsheet_v1, {"raw": sentinel, "target": ""}),
    ):
        response = handler(json.dumps(request))
        assert sentinel not in response, response
        assert json.loads(response)["ok"] is False


def test_native_document_review_contracts() -> None:
    from wuwaterm.document_anchor import (
        build_document_anchor,
        extract_established_renderings,
    )

    mod = _require_native_module()
    contracts = ROOT / "contracts"
    review = json.loads(
        (contracts / "consistency-lqa-v1/cases.json").read_text(encoding="utf-8")
    )
    assert mod.CONSISTENCY_LQA_VERSION == review["version"]
    assert mod.DOCUMENT_ANCHOR_EXTRACT_VERSION == "document-anchor-extract-v1"
    assert mod.CONSISTENCY_LQA_VERSION in mod.KERNEL_CAPABILITIES
    assert mod.DOCUMENT_ANCHOR_EXTRACT_VERSION in mod.KERNEL_CAPABILITIES
    handlers = {
        "anchorExtract": mod.anchor_extract_v1_json,
        "lqaScan": mod.lqa_scan_v1_json,
        "lqaPlan": mod.lqa_plan_v1_json,
    }
    for case in review["cases"]:
        response = handlers[case["method"]](json.dumps(case["request"]))
        assert json.loads(response) == case["expected"], case["name"]

    cases = json.loads(
        (contracts / "established-renderings-v1.json").read_text(encoding="utf-8")
    )["cases"]
    cases.extend(review["anchor_cases"])
    fields = ("source_text", "target_text", "official_pairs", "already_established")
    segments = [{k: c[k] for k in fields if k in c} for c in cases]
    batch = json.loads(mod.anchor_extract_v1_json(json.dumps({"segments": segments})))
    assert batch["ok"]
    for case, segment, item in zip(cases, segments, batch["data"], strict=True):
        pairs = extract_established_renderings(**segment)
        reference = [list(pair) for pair in pairs]
        assert item["renderings"] == reference == case["expected"], case["name"]
        anchor = build_document_anchor(established_renderings=pairs)
        bounded = [list(entry.as_pair()) for entry in anchor.established_renderings]
        expected = case.get("bounded_expected", reference)
        assert item["bounded"] == bounded == expected, case["name"]
