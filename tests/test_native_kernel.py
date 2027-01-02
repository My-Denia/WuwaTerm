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
        lambda: term_matching.TermSpanMatcher.build((("声骸", ("声骸", "Echo")),), uninflected=frozenset()),
        lambda: review._ReviewIndex.build(())._review_scanner(False),
        lambda: document_anchor.extract_established_renderings("心", "Heart"),
    ):
        with pytest.raises(RuntimeError, match="wuwaterm-text-kernel"):
            call()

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


def test_loader_rejects_wheel_without_document_planning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Core 1.0.0's wheel satisfies the previous checks but cannot resume a document.
    legacy = SimpleNamespace(
        GatedTermMatcher=SimpleNamespace(select_projected_spans_batch=object),
        paired_tag_integrity=object,
        attribute_signature=object,
    )
    monkeypatch.setattr(native_kernel, "_native_module_cache", native_kernel._UNSET)
    monkeypatch.setitem(sys.modules, "_wuwaterm_text_kernel", legacy)
    with pytest.raises(RuntimeError, match="0\\.4\\.7 or newer"):
        native_kernel.load_native_module()


def test_paired_tag_integrity_pyo3_contract() -> None:
    check = native_kernel.paired_tag_integrity
    assert check("<b><i>x</i></b>", "<b><i>y</i></b>") is True
    assert check("<b><i>x</i></b>", "<b>x</b><i>y</i>") is False
    assert check("plain text", "<b>x</b>") is None
    assert check("<ano=聲態>甲</ano>", "<ano=reading>甲</ano>") is True
    # Attribute order is part of the existing exact contract.
    assert check("<te href=1 alt=2>x</te>", "<te alt=2 href=1>x</te>") is False


def test_attribute_signature_pyo3_contract() -> None:
    # The ano reading is the one localizable attribute value; everything
    # else is exact.
    assert native_kernel.attribute_signature("ano", "=讀音 kind=note") == (
        "ano kind=note"
    )
    assert native_kernel.attribute_signature("ano", " kind=note") == " kind=note"
    assert native_kernel.attribute_signature("te", " href=1") == " href=1"


def test_single_source_markup_pyo3_contract() -> None:
    ph = "__WUWA_TERM_0123456789abcdef_0000__"
    tokens = native_kernel.extract_markup_tokens(
        f"{ph} {{player}} <color=Red>hi</color> <SapTag=1>x</SapTag> %1$s"
    )
    assert [(tok, kind) for _, _, tok, kind in tokens] == [
        (ph, 0),
        ("{player}", 2),
        ("<color=Red>", 1),
        ("</color>", 1),
        ("%1$s", 2),
    ]
    assert [tok for _, _, tok in native_kernel.extract_internal_placeholders(f"{{{ph}}} {ph}")] == [
        ph,
        ph,
    ]
    assert native_kernel.is_gender_switch("{Male=他;Female=她}") is True
    assert native_kernel.is_gender_switch("{Male=他；Female=她}") is True
    assert native_kernel.is_gender_switch("{Player}") is False
    assert native_kernel.extract_tags("{<b>x}") == ["<b>"]
    assert native_kernel.same_tag_repair_body(
        "<b>{x}</b>", "{<b>x}", "<b>{x}</b>"
    ) is True
    assert native_kernel.same_tag_repair_body(
        "<b>甲</b>", "<b>A</b> <Traveler>", "A <Traveler>"
    ) is True
    assert native_kernel.same_tag_repair_body(
        "<b>甲</b>", "<b>A</b> <Traveler>", "A <Guide>"
    ) is False
    assert native_kernel.hidden_markup_ranges(
        "a <SapTag=1>1</SapTag> {Cus:Sap,S=x} {0}"
    ) == [(2, 12), (13, 22), (23, 36), (37, 40)]
    assert native_kernel.hidden_markup_ranges(
        "x {Cus:Sap,S=stack P=stacks SapTag=0} {0}"
    ) == [(2, 37), (38, 41)]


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
    for scalar, offset in enumerate((0, 2, 3, 4, 6)):
        assert native_kernel.scalar_to_utf16(astral, scalar) == offset
    for offset, scalar in enumerate((0, 0, 1, 2, 3, 3, 4)):
        assert native_kernel.utf16_to_scalar(astral, offset) == scalar

    # ASCII fast path & bounds validation
    assert native_kernel.scalar_to_utf16("hello", 3) == 3
    assert native_kernel.utf16_to_scalar("hello", 99) == 5
    with pytest.raises(ValueError):
        native_kernel.scalar_to_utf16("hello", -1)
    with pytest.raises(ValueError):
        native_kernel.utf16_to_scalar("hello", -1)

    source, target = "甲。\n\n乙。\n\n丙。", "A.\n\nC."
    alignments = [
        {"source": {"start": 0, "end": 2, "text": "甲。"}, "target": {"start": 0, "end": 2, "text": "A."}},
        {"source": {"start": 8, "end": 10, "text": "丙。"}, "target": {"start": 4, "end": 6, "text": "C."}},
    ]
    gap_pairs, gap_version = segmentation.pair_segments_with_gaps(source, target, 1800, alignments)
    assert gap_version == segmentation.GAP_SEGMENTATION_VERSION
    assert [p.status for p in gap_pairs] == ["ready", "untranslated", "ready"]
    assert segmentation.alignments_leave_gaps(source, target, alignments) is True
    assert segmentation.alignments_leave_gaps("甲。", "A.", alignments[:1]) is False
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
    real_scanner, scanner_calls = index._review_scanner(True), []
    monkeypatch.setitem(
        index._scanners,
        False,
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


def test_manuscript_session_typed_operations_and_state_roundtrip() -> None:
    kernel = pytest.importorskip("_wuwaterm_text_kernel")
    session = kernel.ManuscriptSession("1" * 32, "甲🌙", "")
    before = session.save_state_json(True)
    step = session.edit_text("source", 1, 1, "乙")
    assert step["delta"]["changed_units"] == [0]
    assert step["info"] == session.info()
    assert step["stats"] == session.unit_stats()
    assert session.step_unit("source", 1, 0) == {
        "source_start": 0, "source_end": 3, "target_start": None,
        "target_end": None, "index": 0, "count": 1,
    }
    branch = session.fork()
    branch.begin_group()
    branch.edit_text("source", 1, 1, "a")
    grouped = branch.edit_text("source", 2, 2, "b")
    branch.end_group()
    assert branch.undo()["step_id"] == step["step_id"]
    assert branch.save_state_json(True) == session.save_state_json(True)
    assert branch.redo_to(grouped["step_id"])["stats"]["source_chars"] == 5
    assert session.focus("source", 2)["row"]["source"] == [0, 3]
    assert session.reading("source", 0) is None
    assert session.unit_stats()["source_non_ws_chars"] == 3
    assert session.review_slice(0, 1)["pairs"][0][1] == "untranslated"
    assert len(session.review_hashes(0, 1)[0][0]) == 64
    assert len(session.review_keys()) == 1
    assert session.info()["resumable"] and session.overview()["insert"]
    assert session.delivery_check() == {}
    assert session.review_keys_for_ranges([[[0, 3], [0, 0]]]) == session.review_keys()
    assert session.review_keys_for_ranges([]) == []
    undone = session.undo_to(0)
    assert undone["review"] == {
        "window_count": 1,
        "changed_windows": [0],
        "window_structural_change": False,
    }
    assert undone["splices"] == [("source", 1, 2, "")]
    assert session.save_state_json(True) == before
    assert session.redo()["step_id"] == step["step_id"]
    saved = session.save_state_json(False)
    restored = kernel.ManuscriptSession.from_v8_state("2" * 32, "甲乙🌙", "", saved)
    assert restored.save_state_json(False) == saved
    decision = restored.mark_step()
    assert decision["tx_id"] == decision["step_id"] == 1
    assert decision["can_undo"] is True and decision["can_redo"] is False
    assert decision["evicted_tx_ids"] == [] and decision["splices"] == []
    undone = restored.undo()
    assert undone["tx_id"] == decision["tx_id"] and undone["can_redo"] is True
    assert restored.mark_step()["truncated_tx_ids"] == [decision["tx_id"]]
    assert restored.save_state_json(False) == saved


def test_manuscript_session_delivery_hints_follow_edits() -> None:
    kernel = pytest.importorskip("_wuwaterm_text_kernel")
    text = "同" * 32
    session = kernel.ManuscriptSession.open_json(
        json.dumps(
            {
                "op": "open",
                "key": "1" * 32,
                "source": text,
                "target": text,
                "units": [
                    {"start": 0, "end": 32, "left": 0, "right": 32, "drafted": True}
                ],
            }
        )
    )
    assert session.info()["unchanged"]["target"] == [0, 32]
    for op in ("info", "overview", "delivery_check"):
        assert getattr(session, op)() == json.loads(
            session.request_json(json.dumps({"op": op}))
        )
    session.edit_text("source", 32, 32, "新")
    assert session.delivery_check() == {}
    assert session.overview()["notices"] == [{"kind": "changed", "first": 1, "last": 1}]
    session.undo()
    assert session.delivery_check()["unchanged"] == session.info()["unchanged"]


def test_manuscript_pairing_and_receipts_follow_session_history() -> None:
    kernel = pytest.importorskip("_wuwaterm_text_kernel")
    session = kernel.ManuscriptSession("a" * 32, "甲🌙\n甲", "A\nA")

    def query(op: str):
        return json.loads(session.request_json(json.dumps({"op": op})))

    preview = query("pairing")
    assert preview["together"] and preview["proposals"] == 2
    assert preview["attention"] == [[0, 0], [0, 1]]
    left, right = preview["lanes"]
    assert len(left) == len(right) == 2
    assert left[1] == {"span": [3, 4], "kind": "proposal", "other": 1}
    assert query("review_links") == []
    assert query("confirm_order")["splices"] == []
    assert query("review_links") == [[0, [0, 2], [0, 1], True], [1, [3, 4], [2, 3], True]]
    assert query("pairing")["attention"] == []
    assert query("receipts") == []
    assert session.undo()["splices"] == []
    assert query("pairing") == preview
    assert query("review_links") == []

    draft = kernel.ManuscriptSession("b" * 32, "甲", "")
    draft.request_json('{"op":"reuse","matches":[[[0,1],null,"A"]]}')
    receipt = json.loads(draft.request_json('{"op":"receipt","start":0}'))
    assert json.loads(draft.request_json('{"op":"receipts"}')) == [receipt["receipt"]]
    draft.undo()
    assert json.loads(draft.request_json('{"op":"receipts"}')) == []


def test_manuscript_undo_splices_distinguish_empty_text_from_unchanged() -> None:
    kernel = pytest.importorskip("_wuwaterm_text_kernel")
    session = kernel.ManuscriptSession("c" * 32, "甲🌙", "A")
    session.request_json('{"op":"confirm_order"}')
    session.edit_text("target", 0, 1, "")
    session.edit_text("source", 0, 1, "乙")
    assert session.undo()["splices"] == [("source", 0, 1, "甲")]
    assert session.undo()["splices"] == [("target", 0, 0, "A")]
    assert session.redo()["splices"] == [("target", 0, 1, "")]


def test_manuscript_session_incremental_slices_utf16_and_state_digest() -> None:
    kernel = pytest.importorskip("_wuwaterm_text_kernel")
    session = kernel.ManuscriptSession("d" * 32, "甲🌙乙🚀丙", "A🌊B")

    stats = session.unit_stats()
    assert stats["source_chars"] == 5 and stats["source_utf16"] == 7
    assert stats["target_chars"] == 3 and stats["target_utf16"] == 4
    assert session.text_len("source") == 5
    assert session.text_len_utf16("source") == 7
    assert session.read_text("source") == "甲🌙乙🚀丙"
    assert session.read_slice("source", 1, 4) == "🌙乙🚀"
    assert session.read_slice("source", 2) == "乙🚀丙"
    assert session.read_slice("source", 2, 2) == ""
    with pytest.raises(ValueError):
        session.read_slice("source", 4, 2)
    with pytest.raises(ValueError):
        session.read_slice("source", 0, 6)

    # Exact UTF-16 <-> scalar mapping & fail-closed mid-surrogate rejection.
    expected_u16 = [0, 1, 3, 4, 6, 7]
    for scalar, u16 in enumerate(expected_u16):
        assert session.scalar_to_utf16("source", scalar) == u16
        assert session.utf16_to_scalar("source", u16) == scalar
    for bad in (2, 5, 8):
        with pytest.raises(ValueError):
            session.utf16_to_scalar("source", bad)
    with pytest.raises(ValueError):
        session.scalar_to_utf16("source", 6)

    # state_digest tracks edits, metadata changes, undo, and v8 state restore.
    digest0 = session.state_digest()
    assert len(digest0) == 64
    session.mark_step()
    assert session.state_digest() == digest0
    session.undo()

    with pytest.raises(ValueError):
        session.edit_utf16("source", 2, 3, "X")
    assert session.state_digest() == digest0

    step = session.edit_utf16("source", 1, 4, "🌊")
    assert step["stats"]["source_chars"] == 4 and step["stats"]["source_utf16"] == 6
    assert session.read_text("source") == "甲🌊🚀丙"
    digest1 = session.state_digest()
    assert digest1 != digest0

    saved = session.save_state_json(True)
    restored = kernel.ManuscriptSession.from_v8_state(
        "e" * 32, "甲🌊🚀丙", "A🌊B", saved
    )
    assert restored.state_digest() == digest1

    undone = session.undo()
    assert undone["splices"] == [("source", 1, 2, "🌙乙")]
    assert undone["utf16_splices"] == [
        {"side": "source", "from_u16": 1, "to_u16": 3, "text": "🌙乙"}
    ]
    assert session.state_digest() == digest0

    # JSON op: "edit" with coord: "utf16"
    session.request_json(
        json.dumps(
            {
                "op": "edit",
                "coord": "utf16",
                "edits": [{"side": "target", "start": 1, "end": 3, "text": "X"}],
            }
        )
    )
    assert session.read_text("target") == "AXB"
    assert session.text_len("target") == session.text_len_utf16("target") == 3
    session.undo()
    assert session.state_digest() == digest0


def test_manuscript_session_state_rev_dirty_and_utf16_batch() -> None:
    kernel = pytest.importorskip("_wuwaterm_text_kernel")
    session = kernel.ManuscriptSession("f" * 32, "hello", "今🌙汐")

    assert session.state_rev() == 0
    assert session.is_dirty() is True
    session.mark_saved()
    assert session.is_dirty() is False

    # No-op edits do not advance state_rev or dirty the session.
    session.edit_utf16("source", 0, 1, "h")
    assert session.state_rev() == 0
    assert session.is_dirty() is False

    # Equal-length replacement advances state_rev immediately and restores on undo.
    session.edit_utf16("source", 0, 1, "j")
    rev_jello = session.state_rev()
    assert rev_jello > 0
    assert session.is_dirty() is True
    session.undo()
    assert session.state_rev() == 0
    assert session.is_dirty() is False
    session.redo()
    assert session.state_rev() == rev_jello
    assert session.is_dirty() is True

    # mark_saved breaks typing coalescing across the save boundary.
    step_a = session.edit_utf16("source", 5, 5, "a", coalesce=True)
    step_b = session.edit_utf16("source", 6, 6, "b", coalesce=True)
    assert step_b["step_id"] == step_a["step_id"]
    rev_saved = session.state_rev()
    session.mark_saved()
    assert session.is_dirty() is False
    step_c = session.edit_utf16("source", 7, 7, "c", coalesce=True)
    assert step_c["step_id"] != step_b["step_id"]
    assert session.state_rev() > rev_saved
    assert session.is_dirty() is True
    session.undo()
    assert session.state_rev() == rev_saved
    assert session.is_dirty() is False

    # fork() carries state_rev and saved baseline independently.
    branch = session.fork()
    assert branch.state_rev() == rev_saved
    assert branch.is_dirty() is False
    branch.edit_utf16("target", 0, 1, "椿")
    assert branch.is_dirty() is True
    assert session.is_dirty() is False
    branch.undo()
    assert branch.is_dirty() is False

    session.clear_saved()
    assert session.is_dirty() is True

    # edit_utf16_with_flags supports pasted/inferred/coalesce flags and fails closed on split surrogates.
    session.mark_saved()
    with pytest.raises(ValueError):
        session.edit_utf16_with_flags("target", 2, 3, "X", pasted=True)
    assert session.is_dirty() is False
    session.edit_utf16_with_flags("target", 0, 4, "甲🌊乙", pasted=True)
    assert session.read_text("target") == "甲🌊乙"
    assert session.is_dirty() is True
    session.undo()
    assert session.read_text("target") == "今🌙汐"
    assert session.is_dirty() is False

    # edit_batch_utf16 resolves sequential UTF-16 coordinates atomically.
    with pytest.raises(ValueError):
        session.edit_batch_utf16([])
    with pytest.raises(ValueError):
        session.edit_batch_utf16([("target", 1, 3, "A"), ("target", 99, 100, "B")])
    assert session.read_text("target") == "今🌙汐"
    assert session.is_dirty() is False

    # Replace 🌙 (UTF-16 1..3) with "A" (shifts "汐" to UTF-16 2..3), then replace "汐" with "🚀".
    batched = session.edit_batch_utf16(
        [("target", 1, 3, "A"), ("target", 2, 3, "🚀")],
        coalesce=False,
    )
    assert session.read_text("target") == "今A🚀"
    assert batched["stats"]["target_chars"] == 3
    assert batched["stats"]["target_utf16"] == 4
    assert session.is_dirty() is True

    undone = session.undo()
    assert session.read_text("target") == "今🌙汐"
    assert session.is_dirty() is False
    assert len(undone["utf16_splices"]) == 2
    session.redo()
    assert session.read_text("target") == "今A🚀"
    assert session.is_dirty() is True
