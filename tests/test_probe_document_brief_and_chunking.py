"""The document-brief and chunking probes: budgets, filtering and isolation.

The probes are research tooling under ``scripts/``, but their guarantees are
the ones a later production change would inherit: a model may not invent an
entity, an unconfirmed rendering may not become authority, and a short text
may not pay for a document pass. These tests pin exactly those.
"""

from __future__ import annotations


import pytest

from scripts import probe_chunking, probe_document_brief as brief_probe
from wuwaterm.segmentation import segment_text


# ---------------------------------------------------------------------------
# DocumentBrief: strict parsing and deterministic anti-hallucination filter
# ---------------------------------------------------------------------------


def test_brief_validation_drops_invented_entities_and_unattested_targets() -> None:
    text = "散华：「你好。」\n今汐：「嗯。」\n"
    candidates = brief_probe.collect_entity_candidates(
        text, glossary=(("散华", "Sanhua", "official"),)
    )
    payload = {
        "genre": "character_notes",
        "register": "mixed",
        "topic": "  two   spaces  ",
        "entity_resolutions": [
            {"source": "散华", "target": "Sanhua", "status": "resolved"},
            {"source": "月影", "target": "Moonshadow", "status": "resolved"},
            {"source": "今汐", "target": "Jinhsi", "status": "resolved"},
            {"source": "散华", "target": "", "status": "uncertain"},
        ],
        "knowledge_needs": ["你好。", "不存在的跨度"],
        "speaker_narration_map": {"散华": "speaker", "幽灵": "speaker"},
        "pronoun_and_gender_constraints": {
            "散华": "she",
            "月影": "she",
            "今汐": "female",
        },
        "semantic_guardrails": ["共鸣能力 is not a combat skill"],
    }

    validation = brief_probe.validate_brief(
        payload, candidates=candidates, source_text=text
    )

    assert [row.source for row in validation.brief.entity_resolutions] == ["散华"]
    assert validation.brief.entity_resolutions[0].target == "Sanhua"
    assert validation.brief.topic == "two spaces"
    assert validation.brief.knowledge_needs == ("你好。",)
    assert validation.brief.speaker_narration_map == (
        brief_probe.SpeakerNote("散华", "speaker"),
    )
    assert dict(
        (row.entity, row.gender)
        for row in validation.brief.pronoun_and_gender_constraints
    ) == {"散华": "she", "今汐": "unspecified"}
    reasons = {row.reason for row in validation.rejected}
    assert {
        "unknown_entity",
        "unattested_target",
        "duplicate_entity",
        "span_not_in_document",
        "marker_not_in_document",
        "not_in_enum",
    } <= reasons
    assert validation.brief.token_estimate <= brief_probe.BRIEF_MAX_TOKENS


def test_auto_ledger_rows_never_widen_brief_candidates() -> None:
    text = "散华：「你好。」\n"
    leaked = brief_probe.collect_entity_candidates(
        text, glossary=(("散华", "Shanhua", "auto"),)
    )
    sanhua = next(item for item in leaked if item.source == "散华")
    assert sanhua.allowed_targets == ()

    payload = {
        "genre": "story",
        "register": "neutral",
        "topic": "t",
        "entity_resolutions": [
            {"source": "散华", "target": "Shanhua", "status": "resolved"}
        ],
    }
    rejected = brief_probe.validate_brief(
        payload, candidates=leaked, source_text=text
    )
    assert rejected.brief.entity_resolutions == ()
    assert [row.reason for row in rejected.rejected] == ["unattested_target"]

    official = brief_probe.collect_entity_candidates(
        text, glossary=(("散华", "Sanhua", "official"),)
    )
    accepted = brief_probe.validate_brief(
        {**payload, "entity_resolutions": [
            {"source": "散华", "target": "Sanhua", "status": "resolved"}
        ]},
        candidates=official,
        source_text=text,
    )
    assert accepted.brief.entity_resolutions[0].target == "Sanhua"
    assert brief_probe.accepted_entry_count(accepted.brief) == 1


def test_legacy_tail_is_absent_without_a_previous_segment() -> None:
    ledger = brief_probe.DocLedger("legacy_tail")
    assert ledger.context_for_next().before is None
    assert ledger.context_for_next("上一段", "previous segment").before is not None


def test_probe_context_bounds_renderings_to_the_anchor_cap() -> None:
    ledger = brief_probe.DocLedger("auto_advisory")
    for index in range(12):
        ledger.record(f"官方{index}", f"Official{index}", "official")
    for index in range(8):
        ledger.record(f"自动{index}", f"Auto{index}", "auto")
    assert len(ledger.authoritative()) == 12
    assert len(ledger.advisory()) == 8
    context = probe_chunking.build_probe_context(ledger, "", "")
    assert context.document_anchor is not None
    assert (
        len(context.document_anchor.established_renderings)
        == probe_chunking.MAX_DOCUMENT_ANCHOR_ESTABLISHED_RENDERINGS
    )


def test_brief_parser_is_strict() -> None:
    with pytest.raises(brief_probe.BriefParseError):
        brief_probe.parse_brief_json('```json\n{"topic": "x"}\n```')
    with pytest.raises(brief_probe.BriefParseError):
        brief_probe.parse_brief_json('{"topic": "x"} trailing')
    with pytest.raises(brief_probe.BriefParseError):
        brief_probe.parse_brief_json('{"topic": "x", "topic": "y"}')
    with pytest.raises(brief_probe.BriefParseError):
        brief_probe.parse_brief_json('["not", "an", "object"]')
    assert brief_probe.parse_brief_json('{"topic": "x"}') == {"topic": "x"}


# ---------------------------------------------------------------------------
# DocLedger: authority isolation across segments
# ---------------------------------------------------------------------------


def test_auto_off_stops_a_bad_auto_rendering_from_polluting_the_next_segment() -> None:
    sources = (
        "散华：「好久不见了。」\n",
        "散华再次出现。\n",
    )
    translations = (
        'Shanhua: "Long time no see."\n',
        "Sanhua appears again.\n",
    )

    legacy = brief_probe.run_ledger_simulation(
        sources, translations, mode="legacy_tail"
    )
    off = brief_probe.run_ledger_simulation(sources, translations, mode="auto_off")
    advisory = brief_probe.run_ledger_simulation(
        sources, translations, mode="auto_advisory"
    )

    # Today: the wrong first-segment guess is authoritative, so the correct
    # second-segment translation is reported as a hard violation.
    assert legacy.authoritative_entries == 1
    assert legacy.hard_violations >= 1
    assert legacy.before_chars > 0

    # auto_off: nothing automatic crosses, and no raw tail crosses either.
    assert off.authoritative_entries == 0
    assert off.hard_violations == 0
    assert off.before_chars == 0

    # auto_advisory: the same pair is visible as a hint and warned about,
    # never enforced.
    assert advisory.authoritative_entries == 0
    assert advisory.advisory_entries == 1
    assert advisory.hard_violations == 0
    assert advisory.advisory_warnings >= 1


def test_official_rendering_beats_a_later_auto_one_in_every_mode() -> None:
    for mode in brief_probe.LEDGER_MODES:
        ledger = brief_probe.DocLedger(mode)
        ledger.record("散华", "Sanhua", "official")
        ledger.record("散华", "Shanhua", "auto")
        assert [(row.source, row.target) for row in ledger.authoritative()] == [
            ("散华", "Sanhua")
        ]


# ---------------------------------------------------------------------------
# Trigger: short text pays nothing
# ---------------------------------------------------------------------------


def test_short_single_segment_text_needs_no_brief() -> None:
    text = "散华看了一眼。"
    assert len(segment_text(text)) == 1
    assert brief_probe.needs_document_brief(text) is False
    assert brief_probe.needs_document_brief("字" * 1499) is False
    assert brief_probe.needs_document_brief("字" * 1501) is True

    # Planning is what happens before a request: no plan means no call.
    plans = brief_probe.plan_brief_requests(
        [brief_probe.Document("short", text)],
        modes=["auto_off"],
        glossary=(),
        target_language="English",
        max_prompt_tokens=14_000,
        max_requests=40,
    )
    assert plans == ()


def test_live_brief_budgets_fail_closed_before_a_request() -> None:
    document = brief_probe.Document("long", "散华：" + "长文。" * 800)
    common = {
        "modes": ["auto_off", "auto_advisory"],
        "glossary": (),
        "target_language": "English",
    }
    with pytest.raises(SystemExit):
        brief_probe.plan_brief_requests(
            [document], max_prompt_tokens=100_000, max_requests=1, **common
        )
    with pytest.raises(SystemExit):
        brief_probe.plan_brief_requests(
            [document], max_prompt_tokens=1, max_requests=10, **common
        )
    plans = brief_probe.plan_brief_requests(
        [document], modes=["auto_off"], glossary=(),
        target_language="English", max_prompt_tokens=100_000, max_requests=1,
    )
    assert len(plans) == 1
    assert plans[0].mode == "auto_off"
    assert plans[0].prompt_tokens <= 100_000


# ---------------------------------------------------------------------------
# Chunking statistics
# ---------------------------------------------------------------------------


def test_four_window_statistics_are_accurate() -> None:
    # The first paragraph is longer than the base window, so it must be split;
    # the next ones are short enough to merge.
    text = (
        "第一段有一些内容。" * 300
        + "\n\n"
        + "第二段。" * 500
        + "\n\n"
        + "第三段。"
    )
    base = probe_chunking.analyze_window(text, 1800, system_prompt_tokens=100)
    assert base.window == 1800
    assert base.segments == base.calls + base.empty_core_segments
    assert base.calls == len(
        [row for row in segment_text(text, 1800) if row.core_end > row.core_start]
    )
    assert base.max_core <= 1800
    assert base.repeated_prompt_tokens == base.calls * 100
    assert base.prompt_token_savings_vs_base == 0
    assert base.boundary_retention_vs_base is None
    assert base.paragraphs == 3
    assert base.paragraphs_split >= 1

    base_starts = probe_chunking.segment_starts(text, 1800)
    previous_calls = base.calls
    for window in (3000, 4500, 6000):
        row = probe_chunking.analyze_window(
            text,
            window,
            base_starts=base_starts,
            base_repeated_prompt_tokens=base.repeated_prompt_tokens,
            system_prompt_tokens=100,
        )
        assert row.max_core <= window
        assert row.calls <= previous_calls
        assert row.prompt_token_savings_vs_base == (
            base.repeated_prompt_tokens - row.repeated_prompt_tokens
        )
        assert row.boundary_retention_vs_base is not None
        assert 0.0 <= row.boundary_retention_vs_base <= 1.0
        assert row.paragraphs == base.paragraphs
        previous_calls = row.calls


def test_window_gate_fails_a_timeout_and_stays_undecided_without_gold() -> None:
    fast = probe_chunking.summarize_latencies([1000.0, 2000.0, 3000.0])
    gate = probe_chunking.evaluate_window_gate(3000, fast, calls=3, baseline_calls=3)
    assert gate["status"] == "undecided"
    assert gate["quality_gate"].startswith("undecided")
    assert gate["p95_ok"] is True

    slow = probe_chunking.summarize_latencies(
        [46_000.0], timeouts=1
    )
    failed = probe_chunking.evaluate_window_gate(
        6000, slow, calls=1, baseline_calls=2
    )
    assert failed["status"] == "fail"
    assert failed["timeouts_ok"] is False
    assert failed["p95_ok"] is False

    measured = probe_chunking.evaluate_window_gate(
        3000, fast, calls=3, baseline_calls=3, quality_drop=0.4
    )
    assert measured["status"] == "pass"
    assert measured["required_fix_drop_ok"] is True

    errored = probe_chunking.summarize_latencies([1000.0], errors=1)
    failed_on_error = probe_chunking.evaluate_window_gate(
        3000, errored, calls=3, baseline_calls=3, quality_drop=0.5
    )
    assert failed_on_error["status"] == "fail"
    assert failed_on_error["errors"] == 1
    assert failed_on_error["errors_ok"] is False
