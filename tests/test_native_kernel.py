from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from wuwaterm import native_gate, native_kernel, segmentation, text_spans

ROOT = Path(__file__).resolve().parents[1]
FIXTURE_PATH = ROOT / "contracts" / "segmentation-v1.json"


def _load_fixture() -> dict[str, object]:
    return json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))


def test_python_fallback_matches_all_segmentation_v1_contracts(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WUWATERM_DISABLE_NATIVE_KERNEL", "1")
    native_kernel.reset_native_kernel_cache()

    assert native_kernel.native_kernel_available() is False
    assert native_kernel.kernel_backend() == "python"

    fixture = _load_fixture()
    limit = int(fixture["limit"])  # type: ignore[arg-type]

    for case in fixture["segment_cases"]:  # type: ignore[attr-defined]
        got = [s.to_dict() for s in native_kernel.segment_text(case["text"], limit)]
        assert got == case["segments"], case["name"]

    for case in fixture["pair_cases"]:  # type: ignore[attr-defined]
        if "error" in case:
            with pytest.raises(ValueError):
                native_kernel.pair_segments(
                    case["source"],
                    case["target"],
                    limit,
                    alignments=case.get("alignments"),
                )
        else:
            got = [
                p.to_dict()
                for p in native_kernel.pair_segments(
                    case["source"],
                    case["target"],
                    limit,
                    alignments=case.get("alignments"),
                )
            ]
            assert got == case["pairs"], case["name"]


def test_text_spans_and_utf16_coordinates_python_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WUWATERM_DISABLE_NATIVE_KERNEL", "1")
    native_kernel.reset_native_kernel_cache()

    sample = "  1. First item. 3.7 和 3²．5。下一句。\n\n乙。  "
    assert native_kernel.segment_core(sample, 0, len(sample)) == text_spans.segment_core(
        sample, 0, len(sample)
    )
    assert native_kernel.paragraph_ranges(sample) == text_spans.paragraph_ranges(sample)
    assert native_kernel.sentence_ranges(sample) == text_spans.sentence_ranges(sample)
    assert native_kernel.sentence_ranges_v2(sample) == text_spans.sentence_ranges_v2(sample)
    assert native_kernel.review_sentence_ranges_v2(
        sample
    ) == text_spans.review_sentence_ranges_v2(sample)

    # Astral / surrogate UTF-16 roundtrip
    astral = "🌊椿A🚀"
    assert native_kernel.scalar_to_utf16(astral, 0) == 0
    assert native_kernel.scalar_to_utf16(astral, 1) == 2
    assert native_kernel.scalar_to_utf16(astral, 2) == 3
    assert native_kernel.scalar_to_utf16(astral, 3) == 4
    assert native_kernel.scalar_to_utf16(astral, 4) == 6
    assert native_kernel.utf16_to_scalar(astral, 0) == 0
    assert native_kernel.utf16_to_scalar(astral, 1) == 0
    assert native_kernel.utf16_to_scalar(astral, 2) == 1
    assert native_kernel.utf16_to_scalar(astral, 5) == 3
    assert native_kernel.utf16_to_scalar(astral, 6) == 4

    # ASCII fast path & bounds validation
    assert native_kernel.scalar_to_utf16("hello", 3) == 3
    assert native_kernel.utf16_to_scalar("hello", 99) == 5
    with pytest.raises(ValueError):
        native_kernel.scalar_to_utf16("hello", -1)
    with pytest.raises(ValueError):
        native_kernel.utf16_to_scalar("hello", -1)

    for bad_limit in (0, -1, False):
        with pytest.raises(ValueError, match="limit must be positive"):
            native_kernel.segment_text("甲。", limit=bad_limit)
        with pytest.raises(ValueError, match="limit must be positive"):
            native_kernel.pair_segments("甲。", "A.", limit=bad_limit)
        with pytest.raises(ValueError, match="limit must be positive"):
            native_kernel.pair_segments_with_gaps("甲。", "A.", limit=bad_limit)

    gap_pairs, gap_version = native_kernel.pair_segments_with_gaps(
        "甲。\n\n乙。\n\n丙。",
        "A.\n\nC.",
        1800,
        [
            {"source": {"start": 0, "end": 2, "text": "甲。"}, "target": {"start": 0, "end": 2, "text": "A."}},
            {"source": {"start": 8, "end": 10, "text": "丙。"}, "target": {"start": 4, "end": 6, "text": "C."}},
        ],
    )
    assert gap_version == native_kernel.GAP_SEGMENTATION_VERSION
    assert [p.status for p in gap_pairs] == ["ready", "untranslated", "ready"]
    plain_pairs, plain_version = native_kernel.pair_segments_with_gaps("甲。", "A.")
    assert plain_version == native_kernel.SEGMENTATION_VERSION
    assert len(plain_pairs) == 1


def test_term_scanner_overlaps_priority_and_empty_inputs(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WUWATERM_DISABLE_NATIVE_KERNEL", "1")
    native_kernel.reset_native_kernel_cache()

    surfaces = ["声骸", "声骸技能", "技能", "ab", "bab", ""]
    scanner = native_kernel.TermScanner(surfaces)
    assert scanner.backend == "python"
    assert scanner.pattern_count == len([surface for surface in surfaces if surface])
    assert scanner.state_count > 1

    text = "🌊使用声骸技能ababa✨"
    raw = sorted(scanner.find_all(text))
    assert raw == [
        (3, 5, 0),
        (3, 7, 1),
        (5, 7, 2),
        (7, 9, 3),
        (8, 11, 4),
        (9, 11, 3),
    ]
    assert scanner.scan_and_select(text) == [(3, 7, 1), (8, 11, 4)]
    assert scanner.find_all("") == []
    assert native_kernel.TermScanner([]).find_all(text) == []


def test_mismatched_native_digit_table_falls_back_to_python(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When the native isdigit() table disagrees with the running runtime,
    digit-dependent segmentation/spans must fall back to pure Python."""
    monkeypatch.delenv("WUWATERM_DISABLE_NATIVE_KERNEL", raising=False)
    native_kernel.reset_native_kernel_cache()

    called_native: list[str] = []

    def _boom(name: str):
        def _fn(*_args, **_kwargs):
            called_native.append(name)
            raise AssertionError(f"native {name} should not run on mismatched Unicode runtime")

        return _fn

    def _disagreeing_isdigit(ch: str) -> bool:
        # Claim the opposite of the running runtime for the Kawi probe, so the
        # mismatch holds on Unicode 14, 15 and 16 runtimes alike.
        if ch == "\U00011f50":
            return not ch.isdigit()
        return ch.isdigit()

    fake_mod = SimpleNamespace(
        is_py_isdigit=_disagreeing_isdigit,
        sentence_ranges_v2=_boom("sentence_ranges_v2"),
        review_sentence_ranges_v2=_boom("review_sentence_ranges_v2"),
        segment_text=_boom("segment_text"),
        pair_segments=_boom("pair_segments"),
        scalar_to_utf16=lambda t, s: native_kernel.scalar_to_utf16(t, s, prefer_native=False),
    )
    monkeypatch.setattr(native_gate, "_native_module_cache", fake_mod)
    monkeypatch.setattr(native_gate.unicodedata, "unidata_version", "14.0.0")
    monkeypatch.setattr(native_gate, "_digit_parity_cache", None)

    for sample in ("\U00011f50.1", "\U0001e4f0.1"):
        assert len(sample) == 3
        assert native_kernel.sentence_ranges_v2(sample) == text_spans.sentence_ranges_v2(sample)
        assert native_kernel.review_sentence_ranges_v2(
            sample
        ) == text_spans.review_sentence_ranges_v2(sample)
        assert native_kernel.segment_text(sample, limit=2) == segmentation.segment_text(
            sample, limit=2
        )
        assert native_kernel.pair_segments(sample, sample, limit=2) == segmentation.pair_segments(
            sample, sample, limit=2
        )
    assert called_native == []
    # Non-isdigit operations still use native module normally.
    assert native_kernel.scalar_to_utf16("🌊A", 1) == 2

    native_kernel.reset_native_kernel_cache()


def test_legacy_wheel_adapter_compatibility(monkeypatch: pytest.MonkeyPatch) -> None:
    """Adapter falls back to list[str] and flat 8-tuples for older installed wheels."""
    monkeypatch.delenv("WUWATERM_DISABLE_NATIVE_KERNEL", raising=False)
    native_kernel.reset_native_kernel_cache()

    seen: dict[str, object] = {}

    class _LegacyLexiconGate:
        # Older wheel: no `fst_bytes`, requires list[str] rather than str.
        def __init__(self, words, *_rest):
            if not isinstance(words, list):
                raise TypeError("legacy LexiconGate expects list[str]")
            seen["words"] = words

    class _LegacyGatedTermMatcher:
        # Older wheel: no `select_spans_batch`, requires flat 8-tuples.
        def __init__(self, rows, _gate):
            if not rows or len(rows[0]) != 8:
                raise TypeError("legacy GatedTermMatcher expects flat 8-tuples")
            seen["rows"] = rows

    fake_mod = SimpleNamespace(
        LexiconGate=_LegacyLexiconGate,
        GatedTermMatcher=_LegacyGatedTermMatcher,
    )
    monkeypatch.setattr(native_gate, "_native_module_cache", fake_mod)

    gate = native_gate.build_lexicon_gate("回声\n骸骨\n")
    assert isinstance(gate, _LegacyLexiconGate)
    assert seen["words"] == ["回声", "骸骨"]

    matcher = native_gate.build_gated_matcher(
        [("声骸", (0, 0, 2, "声骸", ("声骸", "Echo"), "声骸"))],
        gate,
    )
    assert isinstance(matcher, _LegacyGatedTermMatcher)
    assert seen["rows"] == [("声骸", 0, 0, 2, "声骸", "声骸", "Echo", "声骸")]

    native_kernel.reset_native_kernel_cache()


def test_native_review_scanner_wires_review_v2_without_dual_automaton(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from wuwaterm import cjk_span, lookup, review
    from wuwaterm.models import TermEntry

    monkeypatch.delenv("WUWATERM_DISABLE_NATIVE_KERNEL", raising=False)
    native_kernel.reset_native_kernel_cache()
    if not native_kernel.native_kernel_available():
        pytest.skip("_wuwaterm_text_kernel extension not installed")
    monkeypatch.setattr(cjk_span, "_NATIVE_GATE", None)
    monkeypatch.setattr(cjk_span, "_NATIVE_GATE_TRIED", False)
    entries = (
        TermEntry(1, "resonator", "SyntheticCharacters.json", "c1", "c1", "今汐", "Jinhsi", "", ""),
        TermEntry(2, "resonator", "SyntheticCharacters.json", "c2", "c2", "椿", "Camellya", "", ""),
        TermEntry(3, "item", "SyntheticItems.json", "i1", "i1", "声骸", "Echo", "", ""),
    )
    source, target = "欢迎椿，今汐使用声骸，红椿蕊在声骸中。" * 4, "Welcome Camellya, Jinhsi uses Echo, Camellia bud in Echo." * 4
    nat_snap = lookup.ReviewSnapshot({}, entries, derived_cache=lookup.ReviewSnapshotCache())
    index = review._review_index_for(nat_snap)
    assert index._scanner is not None and index._automaton_cache is None
    real_scanner, scanner_calls = index._scanner, []
    monkeypatch.setattr(index, "_scanner", SimpleNamespace(collect_mentions=lambda t, v2, pl, nf, ex: (scanner_calls.append(v2), real_scanner.collect_mentions(t, v2, pl, nf, ex))[1]))
    orig_boundary, boundary_calls = review.crosses_cjk_word_boundary, [0]
    monkeypatch.setattr(review, "crosses_cjk_word_boundary", lambda t, s, e: (boundary_calls.__setitem__(0, boundary_calls[0] + int(t == source)), orig_boundary(t, s, e))[1])
    actual = review.review_pair(SimpleNamespace(review_snapshot=lambda: nat_snap), source, target, "en", review_version=review.RULE_VERSION_V2)  # type: ignore[arg-type]
    assert scanner_calls == [True] and boundary_calls[0] == 0

    monkeypatch.setenv("WUWATERM_DISABLE_NATIVE_KERNEL", "1")
    native_kernel.reset_native_kernel_cache()
    monkeypatch.setattr(cjk_span, "_NATIVE_GATE", None)
    monkeypatch.setattr(cjk_span, "_NATIVE_GATE_TRIED", True)
    py_snap = lookup.ReviewSnapshot({}, entries, derived_cache=lookup.ReviewSnapshotCache())
    assert actual == review.review_pair(SimpleNamespace(review_snapshot=lambda: py_snap), source, target, "en", review_version=review.RULE_VERSION_V2)  # type: ignore[arg-type]
    native_kernel.reset_native_kernel_cache()
