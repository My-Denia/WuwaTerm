from __future__ import annotations

from types import SimpleNamespace

import pytest

from wuwaterm import native_gate, native_kernel, segmentation, structural_checks, text_spans


def test_missing_native_kernel_raises_clear_runtime_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Retired pure-Python modules fail closed with install guidance when the extension is absent."""
    monkeypatch.setattr(native_gate, "_native_module_cache", None)
    for call in (
        lambda: text_spans.paragraph_ranges("甲。"),
        lambda: segmentation.segment_text("甲。"),
        lambda: structural_checks.check_segment_structure("甲", "A"),
        lambda: native_kernel.scalar_to_utf16("hello", 1),
    ):
        with pytest.raises(RuntimeError, match="wuwaterm-text-kernel"):
            call()
    for call in (
        lambda: native_kernel.segment_text("甲。", prefer_native=False),
        lambda: native_kernel.scalar_to_utf16("hello", 1, prefer_native=False),
        lambda: structural_checks.check_segment_structure("甲", "A", prefer_native=False),
        lambda: structural_checks.check_segments_batch([], prefer_native=False),
    ):
        with pytest.raises(RuntimeError, match="retired"):
            call()
    assert structural_checks.is_blank(" \u200b\u3000") is True
    assert structural_checks.is_blank("甲") is False
    assert segmentation.alignments_leave_gaps("   ", "   ", [{"source": {"start": 0, "end": 1, "text": " "}, "target": None}]) is False
    assert segmentation.alignments_leave_gaps("甲。", "A.", None) is False
    native_kernel.reset_native_kernel_cache()


def test_native_coordinates_limit_validation_and_gap_pairing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("WUWATERM_DISABLE_NATIVE_KERNEL", raising=False)
    native_kernel.reset_native_kernel_cache()
    if not native_kernel.native_kernel_available():
        pytest.skip("_wuwaterm_text_kernel extension not installed")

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
            segmentation.segment_text("甲。", limit=bad_limit)
        with pytest.raises(ValueError, match="limit must be positive"):
            segmentation.pair_segments("甲。", "A.", limit=bad_limit)
        with pytest.raises(ValueError, match="limit must be positive"):
            segmentation.pair_segments_with_gaps("甲。", "A.", limit=bad_limit)

    gap_pairs, gap_version = segmentation.pair_segments_with_gaps(
        "甲。\n\n乙。\n\n丙。",
        "A.\n\nC.",
        1800,
        [
            {"source": {"start": 0, "end": 2, "text": "甲。"}, "target": {"start": 0, "end": 2, "text": "A."}},
            {"source": {"start": 8, "end": 10, "text": "丙。"}, "target": {"start": 4, "end": 6, "text": "C."}},
        ],
    )
    assert gap_version == segmentation.GAP_SEGMENTATION_VERSION
    assert [p.status for p in gap_pairs] == ["ready", "untranslated", "ready"]
    assert segmentation.alignments_leave_gaps(
        "甲。\n\n乙。\n\n丙。",
        "A.\n\nC.",
        [
            {"source": {"start": 0, "end": 2, "text": "甲。"}, "target": {"start": 0, "end": 2, "text": "A."}},
            {"source": {"start": 8, "end": 10, "text": "丙。"}, "target": {"start": 4, "end": 6, "text": "C."}},
        ],
    ) is True
    assert segmentation.alignments_leave_gaps(
        "甲。",
        "A.",
        [{"source": {"start": 0, "end": 2, "text": "甲。"}, "target": {"start": 0, "end": 2, "text": "A."}}],
    ) is False
    plain_pairs, plain_version = segmentation.pair_segments_with_gaps("甲。", "A.")
    assert plain_version == segmentation.SEGMENTATION_VERSION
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
