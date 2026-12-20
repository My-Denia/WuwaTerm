"""Production DocumentBrief, deterministic validation and confirmed-only ledger."""

from __future__ import annotations

import json

import pytest

from wuwaterm.document_anchor import (
    MAX_DOCUMENT_ANCHOR_ESTABLISHED_RENDERINGS,
    MAX_DOCUMENT_ANCHOR_RENDERING_SIDE_SCALARS,
    MAX_DOCUMENT_ANCHOR_SCALARS,
    RENDERING_AUTHORITY_HUMAN,
    DocumentAnchor,
    EstablishedRendering,
    build_document_anchor,
)
from wuwaterm.document_brief import (
    BRIEF_MAX_TOKENS,
    BriefParseError,
    BriefValidation,
    DocLedger,
    DocumentBrief,
    bounded_established_renderings,
    build_brief_prompt,
    clip_brief_document,
    collect_entity_candidates,
    needs_document_brief,
    parse_brief_json,
    to_doc_state,
    validate_brief,
)
from wuwaterm.evidence import DocLedgerEntry, DocState


# ---------------------------------------------------------------------------
# Strict parsing and deterministic anti-hallucination
# ---------------------------------------------------------------------------


def test_brief_parser_is_strict_and_keeps_unknown_keys_out_of_the_claim() -> None:
    with pytest.raises(BriefParseError):
        parse_brief_json('```json\n{"topic": "x"}\n```')
    with pytest.raises(BriefParseError):
        parse_brief_json('{"topic": "x"} trailing')
    with pytest.raises(BriefParseError):
        parse_brief_json('{"topic": "x", "topic": "y"}')
    with pytest.raises(BriefParseError):
        parse_brief_json('{"topic": "x", "bad": NaN}')
    with pytest.raises(BriefParseError):
        parse_brief_json('{"topic": "x", "bad": Infinity}')
    with pytest.raises(BriefParseError):
        parse_brief_json('["not", "an", "object"]')
    with pytest.raises(BriefParseError):
        parse_brief_json("")
    assert parse_brief_json('{"topic": "x", "future_field": 1}') == {
        "topic": "x",
        "future_field": 1,
    }


def test_validation_drops_hallucinations_and_forces_unspecified_gender() -> None:
    text = "散华：「你好。」\n今汐：「嗯。」\n"
    candidates = collect_entity_candidates(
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
    validation = validate_brief(payload, candidates=candidates, source_text=text)
    brief = validation.brief
    assert [row.source for row in brief.entity_resolutions] == ["散华"]
    assert brief.entity_resolutions[0].target == "Sanhua"
    assert brief.topic == "two spaces"
    assert brief.knowledge_needs == ("你好。",)
    assert brief.speaker_narration_map == (brief.speaker_narration_map[0],)
    assert brief.speaker_narration_map[0].marker == "散华"
    assert dict(
        (row.entity, row.gender) for row in brief.pronoun_and_gender_constraints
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
    assert brief.token_estimate <= BRIEF_MAX_TOKENS


def test_candidate_collection_only_accepts_confirmed_authorities() -> None:
    text = "散华：「你好。」\n"
    auto_only = collect_entity_candidates(
        text,
        glossary=(
            ("散华", "Shanhua", "auto"),
            ("散华", "Unknown", "auto_unconfirmed"),
            ("散华", "Human", "human"),
        ),
    )
    sanhua = next(item for item in auto_only if item.source == "散华")
    assert sanhua.allowed_targets == ()
    assert sanhua.authority_for("Shanhua") == ""

    confirmed = collect_entity_candidates(
        text,
        glossary=(
            ("散华", "Sanhua", "official"),
            ("散华", "Shanhua", "auto"),
            ("散华", "SanhuaUser", "user"),
        ),
    )
    candidate = next(item for item in confirmed if item.source == "散华")
    assert candidate.allowed_targets == ("Sanhua", "SanhuaUser")
    assert candidate.authority_for("Sanhua") == "official"
    assert candidate.authority_for("SanhuaUser") == "user"
    assert candidate.authority_for("Shanhua") == ""

    rejected = validate_brief(
        {
            "genre": "story",
            "register": "neutral",
            "topic": "t",
            "entity_resolutions": [
                {"source": "散华", "target": "Shanhua", "status": "resolved"}
            ],
        },
        candidates=auto_only,
        source_text=text,
    )
    assert rejected.brief.entity_resolutions == ()
    assert [row.reason for row in rejected.rejected] == ["unattested_target"]

    latin = collect_entity_candidates("Sanhua appears.")
    latin_candidate = next(item for item in latin if item.source == "Sanhua")
    assert latin_candidate.allowed_targets == ("Sanhua",)
    # Latin identity is allowed as a resolution target but is not confirmed.
    assert latin_candidate.authority_for("Sanhua") == ""


def test_brief_budget_trims_least_load_bearing_members_to_400_tokens() -> None:
    names = [f"源{i}号" for i in range(12)]
    text = "".join(f"「{name}」" for name in names) + "\n" + "内容。" * 30
    candidates = collect_entity_candidates(text)
    payload = {
        "genre": "community_guide",
        "register": "formal",
        "topic": "主" * 80,
        "entity_resolutions": [
            {"source": name, "target": "", "status": "uncertain"} for name in names
        ],
        "knowledge_needs": names[:8],
        "speaker_narration_map": {name: "speaker" for name in names[:8]},
        "pronoun_and_gender_constraints": {
            name: "unspecified" for name in names[:8]
        },
        "semantic_guardrails": ["规" * 100 for _ in range(6)],
    }
    validation = validate_brief(payload, candidates=candidates, source_text=text)
    assert validation.truncated is True
    assert validation.brief.token_estimate <= BRIEF_MAX_TOKENS
    assert len(validation.brief.semantic_guardrails) < 6
    # The accepted core fields survive; only least load-bearing members trim.
    assert validation.brief.genre == "community_guide"
    assert validation.brief.register == "formal"


# ---------------------------------------------------------------------------
# Evidence bridge
# ---------------------------------------------------------------------------


def test_to_doc_state_projects_confirmed_rows_and_unresolved_entities() -> None:
    text = "散华：「你好。」\n今汐：「嗯。」\n「月影」"
    candidates = collect_entity_candidates(
        text,
        glossary=(
            ("散华", "Sanhua", "official"),
            ("今汐", "Jinhsi", "user"),
        ),
    )
    payload = {
        "genre": "character_notes",
        "register": "mixed",
        "topic": "散华手记",
        "entity_resolutions": [
            {"source": "散华", "target": "Sanhua", "status": "resolved"},
            {"source": "今汐", "target": "Jinhsi", "status": "resolved"},
            {"source": "月影", "target": "", "status": "none"},
        ],
        "speaker_narration_map": {"散华": "speaker"},
        "pronoun_and_gender_constraints": {"散华": "she"},
    }
    validation = validate_brief(payload, candidates=candidates, source_text=text)
    state = to_doc_state(
        validation,
        candidates=candidates,
        renderings=(
            DocLedgerEntry("旧名", "Old", "auto_unconfirmed"),
            DocLedgerEntry("散华", "Shanhua", "auto_unconfirmed"),
        ),
    )
    assert isinstance(state, DocState)
    assert (state.genre, state.register, state.topic) == (
        "character_notes",
        "mixed",
        "散华手记",
    )
    assert dict(state.speakers_narration_map) == {"散华": "speaker"}
    assert state.unresolved == ("月影",)
    assert state.authoritative_renderings() == (
        DocLedgerEntry("散华", "Sanhua", "official"),
        DocLedgerEntry("今汐", "Jinhsi", "user"),
    )
    # An unconfirmed row remains graded as such and never becomes authority.
    assert DocLedgerEntry("旧名", "Old", "auto_unconfirmed") in state.renderings
    assert not any(
        row.source_surface == "旧名" for row in state.authoritative_renderings()
    )
    # A downgraded auto row for the same source cannot beat the official one.
    assert not any(
        row.source_surface == "散华" and row.target_rendering == "Shanhua"
        for row in state.authoritative_renderings()
    )


# ---------------------------------------------------------------------------
# Bounded anchor projection and confirmed-only ledger
# ---------------------------------------------------------------------------


def test_bounded_established_renderings_enforces_both_anchor_caps() -> None:
    entries = tuple(
        DocLedgerEntry(f"源{i}", f"Tgt{i}", "official") for i in range(13)
    )
    bounded = bounded_established_renderings(entries)
    assert len(bounded) == MAX_DOCUMENT_ANCHOR_ESTABLISHED_RENDERINGS == 12
    assert all(
        rendering.authority == RENDERING_AUTHORITY_HUMAN for rendering in bounded
    )
    anchor = DocumentAnchor(established_renderings=bounded)
    assert anchor.scalar_count <= MAX_DOCUMENT_ANCHOR_SCALARS
    with pytest.raises(ValueError):
        DocumentAnchor(
            established_renderings=tuple(
                EstablishedRendering(entry.source_surface, entry.target_rendering, "human")
                for entry in entries
            )
        )

    long_entries = tuple(
        DocLedgerEntry("源" * 60, "T" * 60, "user") for _ in range(8)
    )
    scalar_bounded = bounded_established_renderings(long_entries)
    assert 0 < len(scalar_bounded) <= 6
    assert sum(
        len(rendering.source) + len(rendering.target) for rendering in scalar_bounded
    ) <= MAX_DOCUMENT_ANCHOR_SCALARS
    assert all(
        len(rendering.source) <= MAX_DOCUMENT_ANCHOR_RENDERING_SIDE_SCALARS
        and len(rendering.target) <= MAX_DOCUMENT_ANCHOR_RENDERING_SIDE_SCALARS
        for rendering in scalar_bounded
    )
    # Occupied base budget leaves less room, and the anchor construct succeeds.
    topic = "专题"
    remaining_bounded = bounded_established_renderings(
        long_entries, used_scalars=len(topic)
    )
    with_base = DocumentAnchor(topic=topic, established_renderings=remaining_bounded)
    assert with_base.scalar_count <= MAX_DOCUMENT_ANCHOR_SCALARS
    assert bounded_established_renderings(long_entries, used_scalars=720) == ()

    mixed = bounded_established_renderings(
        (
            DocLedgerEntry("心", "Hsin", "auto_unconfirmed"),
            DocLedgerEntry("今汐", "Jinhsi", "official"),
            EstablishedRendering("长离", "Changli"),
        )
    )
    assert mixed == (EstablishedRendering("今汐", "Jinhsi", "human"),)
    assert bounded_established_renderings(None) == ()


def test_doc_ledger_suppresses_automatic_and_hands_off_confirmed_only() -> None:
    ledger = DocLedger(tail_scalars=5)
    ledger.record("心", "Hsin", "auto_unconfirmed")
    ledger.record("心", "Wrong", "auto")
    assert ledger.authoritative() == ()
    assert ledger.suppressed_auto_count == 2

    ledger.record("心", "Hsin", "official")
    ledger.record("心", "Other", "user")
    ledger.record("今汐", "Jinhsi", "user")
    ledger.record("散华", "Shanhua", "auto_unconfirmed")
    assert ledger.suppressed_auto_count == 3
    assert ledger.authoritative() == (
        DocLedgerEntry("心", "Hsin", "official"),
        DocLedgerEntry("今汐", "Jinhsi", "user"),
    )

    assert ledger.context_for_next().before is None
    context = ledger.context_for_next("abcdefg", "译文")
    assert context.before == ("cdefg", "译文")
    assert context.authoritative == ledger.authoritative()
    ledger.discard_sources(("心",))
    assert ledger.authoritative() == (DocLedgerEntry("今汐", "Jinhsi", "user"),)

    seeded = DocLedger.from_doc_state(
        DocState(
            renderings=(
                DocLedgerEntry("锁暝", "Suoming", "user"),
                DocLedgerEntry("长离", "Changli", "auto_unconfirmed"),
            )
        )
    )
    assert seeded.authoritative() == (DocLedgerEntry("锁暝", "Suoming", "user"),)
    assert seeded.suppressed_auto_count == 1
    assert DocLedger.from_doc_state(None).authoritative() == ()


def test_needs_document_brief_trigger_and_clipped_prompt() -> None:
    assert BRIEF_MAX_TOKENS == 400
    assert needs_document_brief("散华看了一眼。") is False
    assert needs_document_brief("字" * 1500) is False
    assert needs_document_brief("字" * 1501) is True
    assert needs_document_brief("短文。", multi_segment=True) is True
    assert needs_document_brief("字" * 1501, trigger_scalars=2000) is False

    clipped = clip_brief_document("甲" * 40_000, 100)
    assert len(clipped) == 100
    assert clipped.count("scalars clipped") == 1
    assert clip_brief_document(clipped, 100) == clipped

    # Entities in a clipped-out middle section never enter the candidate set.
    raw_with_middle = "甲" * 20_000 + "「中段实体」" + "乙" * 20_000
    visible = clip_brief_document(raw_with_middle, 200)
    assert "中段实体" not in visible
    assert all(
        candidate.source != "中段实体"
        for candidate in collect_entity_candidates(visible)
    )

    candidates = collect_entity_candidates("散华：「你好。」")
    raw_prompt_text = "散华：「你好。」" + "长文。" * 100
    messages = build_brief_prompt(
        raw_prompt_text,
        candidates,
        target_language="English",
        max_input_scalars=100,
        renderings=(
            DocLedgerEntry("散华", "Sanhua", "official"),
            DocLedgerEntry("散华", "Wrong", "auto_unconfirmed"),
        ),
    )
    assert [item["role"] for item in messages] == ["system", "user"]
    payload = json.loads(messages[1]["content"])
    assert payload["task"] == "document_brief"
    assert payload["target_language"] == "English"
    assert "scalars clipped" in payload["document"]
    assert len(payload["document"]) <= 100
    assert payload["candidates"]
    assert payload["confirmed_renderings"] == [
        {"source": "散华", "target": "Sanhua", "authority": "official"}
    ]
    # Passing already-clipped visible text does not clip it a second time.
    preclipped = build_brief_prompt(
        clipped, candidates, target_language="English", max_input_scalars=100
    )
    assert json.loads(preclipped[1]["content"])["document"] == clipped


def test_validation_handles_non_list_and_non_object_shapes() -> None:
    validation = validate_brief(
        {
            "genre": "unknown",
            "register": 3,
            "topic": 7,
            "entity_resolutions": "nope",
            "knowledge_needs": {"x": 1},
            "speaker_narration_map": ["not", "object"],
            "pronoun_and_gender_constraints": "nope",
            "semantic_guardrails": [1, ""],
        },
        candidates=(),
        source_text="短句",
    )
    brief = validation.brief
    assert isinstance(brief, DocumentBrief)
    assert (brief.genre, brief.register, brief.topic) == ("other", "neutral", "")
    assert brief.entity_resolutions == ()
    assert brief.knowledge_needs == ()
    assert brief.speaker_narration_map == ()
    assert brief.pronoun_and_gender_constraints == ()
    assert brief.semantic_guardrails == ()
    assert validation.rejected_count >= 8
    assert isinstance(validation, BriefValidation)


def test_build_document_anchor_accepts_bounded_projection_under_budget() -> None:
    entries = tuple(
        DocLedgerEntry(f"名{i}", f"Name{i}", "official") for i in range(20)
    )
    bounded = bounded_established_renderings(entries, used_scalars=120)
    anchor = build_document_anchor(
        topic="标" * 120,
        active_entities=("今汐", "心"),
        established_renderings=bounded,
    )
    assert anchor.scalar_count <= MAX_DOCUMENT_ANCHOR_SCALARS
    assert len(anchor.established_renderings) <= MAX_DOCUMENT_ANCHOR_ESTABLISHED_RENDERINGS
