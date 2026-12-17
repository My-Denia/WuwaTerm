from __future__ import annotations

import json
import sys
from types import SimpleNamespace

import pytest

from wuwaterm import (
    cjk_span,
    document_anchor,
    lookup,
    native_kernel,
    review,
    segmentation,
    structural_checks,
    term_matching,
    text_spans,
)
from wuwaterm.models import TermEntry


def test_old_wheel_fails_at_load_before_an_affected_translation(monkeypatch):
    legacy = SimpleNamespace(GatedTermMatcher=SimpleNamespace(select_spans_batch=object()))
    monkeypatch.setattr(native_kernel, "_native_module_cache", native_kernel._UNSET)
    monkeypatch.setitem(sys.modules, "_wuwaterm_text_kernel", legacy)
    with pytest.raises(RuntimeError, match="wuwaterm-text-kernel.*force-reinstall"):
        native_kernel.load_native_module()


def test_missing_native_kernel_raises_clear_runtime_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """All text-kernel modules fail closed with install guidance when the extension is absent."""
    monkeypatch.setattr(native_kernel, "_native_module_cache", None)
    monkeypatch.setattr(cjk_span, "_NATIVE_GATE", None)

    # Input validation still takes precedence over native extension lookup.
    for bad_limit in (0, -1, False):
        with pytest.raises(ValueError, match="limit must be positive"):
            segmentation.segment_text("甲。", limit=bad_limit)
        with pytest.raises(ValueError, match="limit must be positive"):
            segmentation.pair_segments("甲。", "A.", limit=bad_limit)
        with pytest.raises(ValueError, match="limit must be positive"):
            segmentation.pair_segments_with_gaps("甲。", "A.", limit=bad_limit)
    with pytest.raises(ValueError, match="non-negative"):
        native_kernel.scalar_to_utf16("hello", -1)
    with pytest.raises(ValueError, match="non-negative"):
        native_kernel.utf16_to_scalar("hello", -1)

    for call in (
        lambda: text_spans.paragraph_ranges("甲。"),
        lambda: segmentation.segment_text("甲。"),
        lambda: structural_checks.check_segment_structure("甲", "A"),
        lambda: native_kernel.paired_tag_integrity("<b>甲</b>", "A"),
        lambda: native_kernel.scalar_to_utf16("hello", 1),
        lambda: native_kernel.TermScanner(["声骸"]),
        lambda: cjk_span.crosses_cjk_word_boundary("回声骸骨", 1, 3),
        lambda: term_matching.TermSpanMatcher.build((("声骸", ("声骸", "Echo")),)),
        lambda: review._ReviewIndex.build(()),
        lambda: document_anchor.extract_established_renderings("心", "Heart"),
    ):
        with pytest.raises(RuntimeError, match="wuwaterm-text-kernel"):
            call()

    assert structural_checks.is_blank(" \u200b\u3000") is True
    assert structural_checks.is_blank("甲") is False
    assert (
        segmentation.alignments_leave_gaps(
            "   ",
            "   ",
            [{"source": {"start": 0, "end": 1, "text": " "}, "target": None}],
        )
        is False
    )
    assert segmentation.alignments_leave_gaps("甲。", "A.", None) is False
    native_kernel.reset_native_kernel_cache()


@pytest.mark.parametrize("result", [None, True, False])
def test_paired_tag_integrity_bridge_returns_kernel_state(
    monkeypatch: pytest.MonkeyPatch, result: bool | None
) -> None:
    calls: list[tuple[str, str]] = []

    class FakeKernel:
        @staticmethod
        def paired_tag_integrity(source: str, target: str) -> bool | None:
            calls.append((source, target))
            return result

    monkeypatch.setattr(native_kernel, "_native_module_cache", FakeKernel())
    assert native_kernel.paired_tag_integrity("<b>甲</b>", "甲") is result
    assert calls == [("<b>甲</b>", "甲")]


@pytest.mark.parametrize("result", ["match", 1])
def test_paired_tag_integrity_bridge_rejects_unknown_kernel_state(
    monkeypatch: pytest.MonkeyPatch, result: object
) -> None:
    class FakeKernel:
        @staticmethod
        def paired_tag_integrity(source: str, target: str) -> object:
            return result

    monkeypatch.setattr(native_kernel, "_native_module_cache", FakeKernel())
    with pytest.raises(RuntimeError, match="paired_tag_integrity returned"):
        native_kernel.paired_tag_integrity("<b>甲</b>", "<b>A</b>")


def test_paired_tag_integrity_bridge_requires_a_matching_wheel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The symbol is validated when the extension loads, like the matcher
    # capability beside it, so an old wheel fails before any translation.
    legacy = SimpleNamespace(
        GatedTermMatcher=SimpleNamespace(select_projected_spans_batch=object())
    )
    monkeypatch.setattr(native_kernel, "_native_module_cache", native_kernel._UNSET)
    monkeypatch.setitem(sys.modules, "_wuwaterm_text_kernel", legacy)
    with pytest.raises(RuntimeError, match="0\\.4\\.2 or newer"):
        native_kernel.load_native_module()


def test_paired_tag_integrity_pyo3_contract() -> None:
    mod = native_kernel.require_native_module()
    check = mod.paired_tag_integrity
    assert check("<b><i>x</i></b>", "<b><i>y</i></b>") is True
    assert check("<b><i>x</i></b>", "<b>x</b><i>y</i>") is False
    assert check("plain text", "<b>x</b>") is None
    assert check("<ano=聲態>甲</ano>", "<ano=reading>甲</ano>") is True
    # Attribute order is part of the existing exact contract.
    assert check("<te href=1 alt=2>x</te>", "<te alt=2 href=1>x</te>") is False


def test_anchor_harvest_bridge_sends_one_segment_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    requests: list[dict[str, object]] = []

    class FakeKernel:
        @staticmethod
        def anchor_extract_v1_json(request_json: str) -> str:
            requests.append(json.loads(request_json))
            return json.dumps(
                {
                    "ok": True,
                    "data": [
                        {
                            "headings": [[2, "配队思路"]],
                            "renderings": [["心", "Hsin"], ["洛宁", "Loning"]],
                            "bounded": [["心", "Hsin"]],
                        }
                    ],
                }
            )

    monkeypatch.setattr(native_kernel, "_native_module_cache", FakeKernel())
    assert native_kernel.harvest_established_renderings(
        "心：来了。",
        "Heart: here.",
        official_pairs=(("心", "Hsin"),),
        already_established=(("洛宁", "Loning"),),
    ) == (("心", "Hsin"), ("洛宁", "Loning"))
    assert requests == [
        {
            "segments": [
                {
                    "source_text": "心：来了。",
                    "target_text": "Heart: here.",
                    "official_pairs": [["心", "Hsin"]],
                    "already_established": [["洛宁", "Loning"]],
                }
            ]
        }
    ]

    def limit_kernel(code: str) -> object:
        class LimitKernel:
            @staticmethod
            def anchor_extract_v1_json(request_json: str) -> str:
                return json.dumps({"ok": False, "error": {"code": code}})

        return LimitKernel()

    # Both the inner harvest bound and the outer 8 MiB request bound degrade to
    # "nothing established" instead of failing the translation around them.
    for code in ("anchor_limit", "request_limit"):
        monkeypatch.setattr(native_kernel, "_native_module_cache", limit_kernel(code))
        assert native_kernel.harvest_established_renderings("心", "Heart") is None
    # Any other kernel rejection is a bug in the request, never swallowed.
    monkeypatch.setattr(
        native_kernel, "_native_module_cache", limit_kernel("invalid_request")
    )
    with pytest.raises(RuntimeError, match="invalid_request"):
        native_kernel.harvest_established_renderings("心", "Heart")


def test_native_coordinates_limit_validation_and_gap_pairing() -> None:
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


def test_term_scanner_overlaps_priority_and_empty_inputs() -> None:
    native_kernel.reset_native_kernel_cache()
    if not native_kernel.native_kernel_available():
        pytest.skip("_wuwaterm_text_kernel extension not installed")

    surfaces = ["声骸", "声骸技能", "技能", "ab", "bab", ""]
    scanner = native_kernel.TermScanner(surfaces)
    assert scanner.pattern_count == len(surfaces)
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


def test_native_review_scanner_wires_review_v2_without_dual_automaton(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    native_kernel.reset_native_kernel_cache()
    if not native_kernel.native_kernel_available():
        pytest.skip("_wuwaterm_text_kernel extension not installed")
    monkeypatch.setattr(cjk_span, "_NATIVE_GATE", None)
    entries = (
        TermEntry(1, "resonator", "SyntheticCharacters.json", "c1", "c1", "今汐", "Jinhsi", "", ""),
        TermEntry(2, "resonator", "SyntheticCharacters.json", "c2", "c2", "椿", "Camellya", "", ""),
        TermEntry(3, "item", "SyntheticItems.json", "i1", "i1", "声骸", "Echo", "", ""),
    )
    source = "欢迎椿，今汐使用声骸，红椿蕊在声骸中。" * 4
    target = "Welcome Camellya, Jinhsi uses Echo, Camellia bud in Echo." * 4
    snap = lookup.ReviewSnapshot({}, entries, derived_cache=lookup.ReviewSnapshotCache())
    index = review._review_index_for(snap)
    assert index._scanner is not None
    real_scanner, scanner_calls = index._scanner, []
    monkeypatch.setattr(
        index,
        "_scanner",
        SimpleNamespace(
            collect_mentions=lambda t, v2, pl, nf, ex: (
                scanner_calls.append(v2),
                real_scanner.collect_mentions(t, v2, pl, nf, ex),
            )[1]
        ),
    )
    orig_boundary, boundary_calls = review.crosses_cjk_word_boundary, [0]
    monkeypatch.setattr(
        review,
        "crosses_cjk_word_boundary",
        lambda t, s, e: (
            boundary_calls.__setitem__(0, boundary_calls[0] + int(t == source)),
            orig_boundary(t, s, e),
        )[1],
    )
    report = review.review_pair(
        SimpleNamespace(review_snapshot=lambda: snap),  # type: ignore[arg-type]
        source,
        target,
        "en",
        review_version=review.RULE_VERSION_V2,
    )
    assert scanner_calls == [True] and boundary_calls[0] == 0
    assert {f.source_span.text for f in report.findings} == {"椿", "今汐", "声骸"}
    assert len(report.findings) == 16
