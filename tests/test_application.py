"""Unit tests for the protocol-neutral application layer."""

from __future__ import annotations

import asyncio
import concurrent.futures
import dataclasses
import inspect
import logging
import re
import sqlite3
from pathlib import Path

import httpx
import pytest

from tests._product_test_helpers import (
    ScriptedLlm,
    add_terms,
    clear_llm_env,
    enable_llm_env,
    exclusion_metadata_json,
    llm_json_response,
    run_sqlite_probe,
    set_metadata_value,
)
from wuwaterm.application import (
    ERROR_INPUT_TOO_LONG,
    ERROR_LLM_BUDGET_EXHAUSTED,
    ERROR_LLM_UNAVAILABLE,
    KIND_ERROR,
    KIND_EXACT,
    KIND_FUZZY,
    KIND_LLM,
    KIND_NOOP,
    MAX_DOCUMENT_ANCHOR_ESTABLISHED_RENDERINGS,
    TRANSLATION_ERROR_CODES,
    DictionaryIdentity,
    EstablishedRendering,
    MarkupTranslation,
    ServiceMetadata,
    SlidingWindowRateLimiter,
    TranslationJob,
    TranslationOutcome,
    build_term_service,
    build_translator,
    dictionary_identity,
    error_code_for_llm_reason,
    fuzzy_dictionary_answer,
    input_too_long_message,
    lookup_exact_terms,
    lookup_terms,
    probe_database,
    review_pair,
    service_metadata,
    split_plain_text,
    translate_request_async,
)
from wuwaterm.db import connect
from wuwaterm.models import TermRecord
from wuwaterm.sentence import BUDGET_EXHAUSTED_NOTICE, TRANSLATION_UNAVAILABLE_NOTICE, LLMTranslationError, SentenceTranslator
from wuwaterm.translation_policy import LLM_INPUT_CHAR_LIMIT


def build_pair(db_path: Path, **translator_kwargs) -> tuple[object, SentenceTranslator]:
    return build_term_service(db_path), build_translator(db_path, **translator_kwargs)


def enable_mock_llm(monkeypatch, calls, response_factory) -> None:
    enable_llm_env(monkeypatch)

    async def fake_call(locked_text, locks, html_mode=False, to_chinese=False, timeout_seconds=30.0, transport=None, references=()):
        calls.append((locked_text, locks))
        for ref in references:
            locked_text = locked_text.replace(ref.source, ref.zh if to_chinese else ref.en)
        return response_factory(locked_text, locks)

    monkeypatch.setattr("wuwaterm.sentence._call_llm_async", fake_call)


def _llm_failure_diagnostic_type():
    import wuwaterm.sentence as sentence_module

    diagnostic_type = getattr(sentence_module, "LLMFailureDiagnostic", None)
    assert diagnostic_type is not None, "LLMFailureDiagnostic candidate is missing"
    return diagnostic_type


def _run_job(service, translator, text: str, *, job_kwargs: dict | None = None, **req_kwargs):
    return asyncio.run(translate_request_async(service, translator, TranslationJob(text=text, **(job_kwargs or {})), **req_kwargs))


# --------------------------------------------------------------------------
# Dictionary-first stages
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "forced_to_chinese", "expected_kind", "expected_text", "expected_direction", "expected_to_zh"),
    [
        ("   ", None, KIND_NOOP, None, None, None),
        ("声骸", None, KIND_EXACT, "Echo", "en", False),
        ("  encore  ", None, KIND_EXACT, "安可", "zh", True),
        ("Echo", True, KIND_EXACT, "声骸", "zh", True),
        ("Echo", None, KIND_EXACT, "声骸", "zh", True),
    ],
)
def test_dictionary_first_stages(sample_db, text, forced_to_chinese, expected_kind, expected_text, expected_direction, expected_to_zh):
    service, translator = build_pair(sample_db)
    outcome = _run_job(service, translator, text, job_kwargs={"forced_to_chinese": forced_to_chinese})
    assert outcome.kind == expected_kind
    if expected_kind == KIND_NOOP:
        assert outcome.error_code is None and outcome.text
    else:
        assert outcome.text == expected_text
    if expected_direction is not None:
        assert outcome.direction == expected_direction
    if expected_to_zh is not None:
        assert outcome.to_chinese is expected_to_zh


def test_direction_script_ratio_handles_mixed_script_inputs(monkeypatch, sample_db):
    from wuwaterm.application import _resolve_to_chinese

    assert _resolve_to_chinese("今汐的Echo和Resonator技能很强", None) is False
    assert _resolve_to_chinese("Explain 声骸 in this Echo build rotation.", None) is True
    assert _resolve_to_chinese("aaaa声", None) is False
    assert _resolve_to_chinese("aaaaa声", None) is True

    service, translator = build_pair(sample_db)
    enable_mock_llm(monkeypatch, [], lambda locked_text, _locks: f"中文说明：{locked_text}")
    outcome = _run_job(service, translator, "Explain 声骸 in this Echo team rotation setup.")
    assert outcome.kind == KIND_LLM and outcome.to_chinese is True and "声骸" in outcome.text

    assert translator.prepare_text("今汐：好！") == "Jinhsi: 好!"
    speaker = _run_job(service, translator, "今汐：好！")
    assert speaker.kind == KIND_LLM and speaker.to_chinese is False


def test_model_receives_original_dialogue_and_counts_raw_spacing(monkeypatch, sample_db):
    service, translator = build_pair(sample_db)
    calls = []
    enable_mock_llm(monkeypatch, calls, lambda _text, _locks: "Translated.")
    source = "今汐：  「好！」\r\n\r\n再见。"
    assert _run_job(service, translator, source).kind == KIND_LLM
    assert calls == [(source, ())]
    assert _run_job(service, translator, source, input_limit=len(source) - 1).error_code == ERROR_INPUT_TOO_LONG
    assert len(calls) == 1


def test_fuzzy_pinyin_answer_and_length_gate(monkeypatch, sample_db):
    service, translator = build_pair(sample_db)
    calls: list[tuple[str, object]] = []
    enable_mock_llm(monkeypatch, calls, lambda _lt, _locks: "model answer")

    hit = _run_job(service, translator, "shenghai")
    assert hit.kind == KIND_FUZZY and hit.text == "声骸"

    forced = _run_job(service, translator, "shenghai", job_kwargs={"forced_to_chinese": False})
    assert forced.kind == KIND_FUZZY and forced.text == "Echo"
    assert not calls

    miss = _run_job(service, translator, "he")
    assert miss.kind != KIND_FUZZY and miss.kind == KIND_LLM and len(calls) == 1


def test_plain_english_words_are_not_hijacked_by_pinyin_fuzzy(monkeypatch, sample_db):
    add_terms(
        sample_db,
        [
            TermRecord("speaker", "Talk.json", "s1", "S1", "伊尔萨", "Irsa"),
            TermRecord("item", "Item.json", "i1", "I1", "夜色织成的梦", "A Dream Spun from Night"),
            TermRecord("item", "Item.json", "i2", "I2", "寒地星苔", "Frostwort"),
            TermRecord("item", "Item.json", "i3", "I3", "大堂中机器人", "Lobby Robot"),
            TermRecord("speaker", "Talk.json", "s2", "S2", "阴狠的男人", "Ruthless Man"),
            TermRecord("echo", "Echo.json", "e1", "E1", "车刃镰", "Carapace"),
            TermRecord("resonator", "RoleInfo.json", "r1", "R1", "长离", "Changli"),
            TermRecord("resonator", "RoleInfo.json", "r2", "R2", "秧秧", "Yangyang"),
        ],
    )
    with connect(sample_db) as conn:
        conn.execute(
            "INSERT INTO terms(category, source_file, source_id, text_key, zh, en, zh_norm, en_norm, pinyin, pinyin_abbrev, priority) "
            "VALUES ('speaker', 'Talk.json', 'ascii1', 'Ascii1', 'N.A.N.A.', 'N.A.N.A.', 'n.a.n.a.', 'n.a.n.a.', 'nana', 'nana', 8)"
        )
        conn.commit()

    service, translator = build_pair(sample_db)
    calls: list[tuple[str, object]] = []
    enable_mock_llm(monkeypatch, calls, lambda lt, _locks: f"llm:{lt}")

    for word in ("yes", "hand", "want", "data", "here", "nana"):
        out = _run_job(service, translator, word)
        assert out.kind == KIND_LLM, f"{word!r} unexpectedly hijacked to {out!r}"
        assert out.text == f"llm:{word}"
    assert len(calls) == 6

    calls.clear()
    for query, expected_kind, expected_text in (
        ("jinxi", KIND_FUZZY, "今汐"),
        ("shenghai", KIND_FUZZY, "声骸"),
        ("shengha", KIND_FUZZY, "声骸"),
        ("Jinhsi", KIND_EXACT, "今汐"),
        ("Changli", KIND_EXACT, "长离"),
        ("Yangyang", KIND_EXACT, "秧秧"),
        ("Echo", KIND_EXACT, "声骸"),
    ):
        out = _run_job(service, translator, query)
        assert (out.kind, out.text) == (expected_kind, expected_text)
    assert not calls


def test_translation_short_circuit_still_refuses_pinyin_abbreviations(monkeypatch, sample_db):
    service, translator = build_pair(sample_db)
    calls: list[tuple[str, object]] = []
    enable_mock_llm(monkeypatch, calls, lambda lt, _locks: f"llm:{lt}")

    # The initials matcher answers explicit dictionary lookups ...
    assert service.lookup("gmz").best.entry.zh == "共鸣者"
    assert service.lookup("sh").best.entry.zh == "声骸"
    # ... while the translation short-circuit keeps handing the same strings to
    # the model, so a chat message cannot be answered with an initials guess.
    for word in ("gmz", "sh"):
        assert fuzzy_dictionary_answer(service, word, to_chinese=True) is None
        out = _run_job(service, translator, word)
        assert (out.kind, out.text) == (KIND_LLM, f"llm:{word}")
    assert len(calls) == 2


def test_input_over_limit_and_splitting(monkeypatch, sample_db):
    service, translator = build_pair(sample_db)
    over = _run_job(service, translator, "中" * (LLM_INPUT_CHAR_LIMIT + 1))
    assert over.kind == KIND_ERROR and over.error_code == ERROR_INPUT_TOO_LONG and over.error_code in TRANSLATION_ERROR_CODES
    assert over.text == input_too_long_message(LLM_INPUT_CHAR_LIMIT)

    # The default 4,500-scalar execution window translates a 3,500-scalar
    # manuscript in one call; segmentation-v1 itself stays at SEGMENT_LIMIT.
    monkeypatch.delenv("WUWATERM_TRANSLATION_SEGMENT_LIMIT", raising=False)
    from wuwaterm.segmentation import SEGMENT_LIMIT

    assert SEGMENT_LIMIT == 1800
    calls: list[tuple[str, object]] = []
    enable_mock_llm(monkeypatch, calls, lambda lt, _locks: f"<{len(lt)}>")
    single_out = _run_job(service, translator, "设" * 3500, input_limit=LLM_INPUT_CHAR_LIMIT * 4)
    assert single_out.kind == KIND_LLM and single_out.text == "<3500>"
    assert [len(t) for t, _ in calls] == [3500]

    monkeypatch.setenv("WUWATERM_TRANSLATION_SEGMENT_LIMIT", "1800")
    calls.clear()
    enable_mock_llm(monkeypatch, calls, lambda _lt, _locks: "chunk")
    long_text = "\n".join("句子" * 100 for _ in range(20))
    assert len(long_text) > LLM_INPUT_CHAR_LIMIT
    split_out = _run_job(service, translator, long_text, input_limit=LLM_INPUT_CHAR_LIMIT * 4)
    assert split_out.kind == KIND_LLM and len(calls) > 1 and split_out.text == "\n".join(["chunk"] * len(calls))

    calls.clear()
    enable_mock_llm(monkeypatch, calls, lambda lt, _locks: f"<{len(lt)}>")
    seen_limits: list[int] = []
    no_lb = _run_job(
        service, translator, "拓" * (LLM_INPUT_CHAR_LIMIT + 5),
        input_limit=LLM_INPUT_CHAR_LIMIT * 4,
        splitter=lambda _t, lim: (seen_limits.append(lim), ["alpha", "beta"])[1],
    )
    assert seen_limits == [] and no_lb.kind == KIND_LLM and [len(t) for t, _ in calls] == [1800, 205]
    assert no_lb.text == "<1800><205>" and "\n" not in no_lb.text


def test_long_text_keeps_every_separator_and_sends_the_previous_segment(monkeypatch, sample_db):
    service, translator = build_pair(sample_db)
    enable_llm_env(monkeypatch)
    monkeypatch.setenv("WUWATERM_TRANSLATION_SEGMENT_LIMIT", "1800")
    seen: list[tuple[str, object]] = []

    async def fake_call(locked_text, _locks, html_mode=False, to_chinese=False, timeout_seconds=30.0, transport=None, references=(), context=None):
        seen.append((locked_text, context))
        return f"  T{len(seen)}a\n\nT{len(seen)}b\n" if "\n\n" in locked_text else f"  T{len(seen)}\n"

    monkeypatch.setattr("wuwaterm.sentence._call_llm_async", fake_call)
    text = "甲" * 1000 + "\n\n" + "乙" * 1000 + "\n \n\n" + "丙" * 300
    outcome = _run_job(service, translator, text, input_limit=LLM_INPUT_CHAR_LIMIT * 4)
    assert outcome.text == "T1\n\nT2a\n\nT2b" and len(seen) == 2
    assert [locked for locked, _ in seen] == ["甲" * 1000, "乙" * 1000 + "\n \n\n" + "丙" * 300]
    assert seen[0][1].before is None and seen[1][1].before.source == "甲" * 400 and seen[1][1].before.target == "T1"


def test_long_text_derives_a_document_anchor_per_segment_but_not_for_one(monkeypatch, sample_db):
    import wuwaterm.application as app_mod

    service, translator = build_pair(sample_db)
    enable_llm_env(monkeypatch)
    seen: list[object] = []

    async def fake_call(locked_text, _locks, html_mode=False, to_chinese=False, timeout_seconds=30.0, transport=None, references=(), context=None):
        seen.append(context)
        return "T"

    monkeypatch.setattr("wuwaterm.sentence._call_llm_async", fake_call)

    asyncio.run(app_mod._translate_long_plain_text(translator, "Jinhsi appears in Nimbus Sanctum.", to_chinese=False, segment_limit=1800))
    assert [ctx.document_anchor for ctx in seen] == [None]

    seen.clear()
    text = "\n\n".join([
        "The guide opens. " + "Jinhsi meets Jinhsi here. " * 40,
        "Jinhsi returns. " * 60,
        "Rinascita waits. " * 60,
    ])
    asyncio.run(app_mod._translate_long_plain_text(translator, text, to_chinese=False, segment_limit=1800))
    anchors = [ctx.document_anchor for ctx in seen]
    assert len(anchors) == 3 and anchors[0] is None
    assert anchors[1] is not None and "Jinhsi" in anchors[1].active_entities
    assert anchors[2] is not None


def test_long_text_carries_established_renderings_across_segments():
    import wuwaterm.application as app_mod

    seen_anchors: list[object] = []
    replies = iter(
        [
            "Hsin, Jinhsi, Shorekeeper, Changli, Echo, Resonance Chain and Camellya opened the journey.",
            "Then Hsin spoke again at length by the gate.",
            "Hsin waited as the road continued beyond the gate at dawn.",
        ]
    )
    # Deliberately unfiltered confirmed output: six routine multi-character
    # official pairs ahead of the fragile single-character pair. The anchor
    # ordering must still keep （心， Hsin) inside the six-slot budget.
    unfiltered_pairs = (
        ("今汐", "Jinhsi"),
        ("守岸人", "Shorekeeper"),
        ("长离", "Changli"),
        ("声骸", "Echo"),
        ("共鸣链", "Resonance Chain"),
        ("椿", "Camellya"),
        ("心", "Hsin"),
    )

    class FakeTranslator:
        async def translate_async(self, text, **_kwargs):
            seen_anchors.append(_kwargs.get("context").document_anchor)
            return next(replies)

        def confirmed_official_renderings(self, text, translated, *, to_chinese):
            if "心" in text and "Hsin" in translated:
                return unfiltered_pairs
            return ()

    text = "\n\n".join(
        [
            "心0链开启旅程，今汐守岸人长离声骸共鸣链椿居前方。" * 50,
            "心再次开口说话，心站在队伍前方。" * 80,
            "第三段继续，心仍在队伍前方等待。" * 80,
        ]
    )
    outcome = asyncio.run(
        app_mod._translate_long_plain_text(FakeTranslator(), text, to_chinese=False, segment_limit=1800)  # type: ignore[arg-type]
    )
    assert outcome.kind == KIND_LLM
    assert len(seen_anchors) == 3
    assert seen_anchors[0] is None
    for anchor in seen_anchors[1:]:
        renderings = anchor.established_renderings  # type: ignore[attr-defined]
        assert renderings[0] == EstablishedRendering("心", "Hsin", "human")
        assert len(renderings) <= MAX_DOCUMENT_ANCHOR_ESTABLISHED_RENDERINGS
        assert all(rendering.authority == "human" for rendering in renderings)


def test_auto_harvest_never_pollutes_later_segment_anchors(monkeypatch):
    import wuwaterm.application as app_mod

    monkeypatch.delenv("WUWATERM_TRANSLATION_DOCUMENT_BRIEF", raising=False)
    seen: list[object] = []
    replies = iter(
        [
            'Shanhua: "Long time no see."\n',
            "Sanhua appears again.\n",
        ]
    )

    class FakeTranslator:
        async def translate_async(self, text, **kwargs):
            seen.append(kwargs.get("context"))
            return next(replies)

        def confirmed_official_terms(self, text, translated, *, to_chinese):
            return app_mod.ConfirmedOfficialTerms()

    text = "\n\n".join(
        [
            "散华：「好久不见了。」\n" + "场景描述。" * 200,
            "散华再次出现。\n" + "场景描述。" * 200,
        ]
    )
    outcome = asyncio.run(
        app_mod._translate_long_plain_text(  # type: ignore[arg-type]
            FakeTranslator(), text, to_chinese=False, segment_limit=1800
        )
    )
    assert outcome.kind == KIND_LLM and len(seen) == 2
    assert seen[0].document_anchor is None and seen[0].doc_state is None  # type: ignore[attr-defined]
    anchor = seen[1].document_anchor  # type: ignore[attr-defined]
    assert anchor is not None
    assert anchor.established_renderings == ()
    assert all(rendering.target != "Shanhua" for rendering in anchor.established_renderings)


def test_segment_limit_env_override_and_default_window(monkeypatch):
    import wuwaterm.application as app_mod

    monkeypatch.delenv("WUWATERM_TRANSLATION_SEGMENT_LIMIT", raising=False)
    assert app_mod.DEFAULT_TRANSLATION_SEGMENT_LIMIT == 4500
    assert app_mod.resolve_translation_segment_limit() == 4500
    assert app_mod.resolve_translation_segment_limit(1800) == 1800
    with pytest.raises(ValueError):
        app_mod.resolve_translation_segment_limit(399)
    with pytest.raises(ValueError):
        app_mod.resolve_translation_segment_limit(12001)
    with pytest.raises(ValueError):
        app_mod.resolve_translation_segment_limit(True)
    monkeypatch.setenv("WUWATERM_TRANSLATION_SEGMENT_LIMIT", "3000")
    assert app_mod.resolve_translation_segment_limit() == 3000
    monkeypatch.setenv("WUWATERM_TRANSLATION_SEGMENT_LIMIT", "not-a-number")
    assert app_mod.resolve_translation_segment_limit() == 4500
    monkeypatch.setenv("WUWATERM_TRANSLATION_SEGMENT_LIMIT", "300")
    assert app_mod.resolve_translation_segment_limit() == 4500

    calls: list[str] = []

    class FakeTranslator:
        async def translate_async(self, text, **kwargs):
            calls.append(text)
            return "译文"

    monkeypatch.delenv("WUWATERM_TRANSLATION_SEGMENT_LIMIT", raising=False)
    text = "长文内容。" * 700
    assert len(text) == 3500
    outcome = asyncio.run(
        app_mod._translate_long_plain_text(  # type: ignore[arg-type]
            FakeTranslator(), text, to_chinese=False
        )
    )
    assert outcome.kind == KIND_LLM and outcome.text == "译文"
    assert calls == [text]

    monkeypatch.setenv("WUWATERM_TRANSLATION_SEGMENT_LIMIT", "1800")
    calls.clear()
    split_outcome = asyncio.run(
        app_mod._translate_long_plain_text(  # type: ignore[arg-type]
            FakeTranslator(), text, to_chinese=False
        )
    )
    assert split_outcome.kind == KIND_LLM and len(calls) == 2
    assert "".join(calls) == text


def test_document_brief_opt_in_injects_validated_doc_state(monkeypatch):
    import json

    import wuwaterm.application as app_mod
    from wuwaterm.application import (
        BRIEF_MAX_TOKENS,
        BRIEF_WIRE_MAX_TOKENS,
        DocLedgerEntry,
        TranslationContext,
        UserGlossaryReference,
    )

    monkeypatch.setenv("WUWATERM_TRANSLATION_DOCUMENT_BRIEF", "on")
    seen: list[object] = []
    brief_calls: list[tuple[list[dict[str, str]], dict[str, object]]] = []

    brief_answer = {
        "genre": "character_notes",
        "register": "mixed",
        "topic": "散华手记",
        "entity_resolutions": [
            {"source": "散华", "target": "Sanhua", "status": "resolved"},
            {"source": "月影", "target": "Moonshadow", "status": "resolved"},
            {"source": "今汐", "target": "", "status": "uncertain"},
            {"source": "散华", "target": "", "status": "none"},
        ],
        "knowledge_needs": ["散华", "不存在的跨度"],
        "speaker_narration_map": {"散华": "speaker", "幽灵": "speaker"},
        "pronoun_and_gender_constraints": {"散华": "female", "月影": "she"},
        "semantic_guardrails": [
            "共鸣技能 is a Resonator ability, not a combat skill"
        ],
    }

    class FakeTranslator:
        async def complete_chat_async(self, messages, **kwargs):
            brief_calls.append((messages, kwargs))
            return json.dumps(brief_answer, ensure_ascii=False)

        async def translate_async(self, text, **kwargs):
            seen.append(kwargs.get("context"))
            return f"译文{len(seen)}"

    text = "\n\n".join(
        [
            "散华：「好久不见了。」\n今汐：「我也在。」\n" + "风从旧灯塔吹过。" * 40,
            "散华再次出现。\n" + "潮声在远处回响。" * 40,
        ]
    )
    glossary = (
        UserGlossaryReference(
            id="g1",
            source="散华",
            target="Sanhua",
            direction="en",
            kind="community_term",
        ),
    )
    outcome = asyncio.run(
        app_mod._translate_long_plain_text(  # type: ignore[arg-type]
            FakeTranslator(),
            text,
            to_chinese=False,
            context=TranslationContext(user_glossary_references=glossary),
            segment_limit=400,
        )
    )
    assert outcome.kind == KIND_LLM and len(seen) >= 2
    assert len(brief_calls) == 1
    messages, request_kwargs = brief_calls[0]
    assert request_kwargs["purpose"] == "document_brief"
    # The wire budget leaves room for hidden reasoning; the validated brief is
    # still trimmed to the strict prompt budget afterwards.
    assert request_kwargs["max_tokens"] == BRIEF_WIRE_MAX_TOKENS == 2048
    assert request_kwargs["extra_body"] == {"thinking": {"type": "disabled"}}
    assert BRIEF_MAX_TOKENS == 400
    assert request_kwargs["response_format"] == {"type": "json_object"}
    assert messages[0]["role"] == "system"
    assert "document_brief" in messages[1]["content"]
    assert "散华" in messages[1]["content"]
    expected_entry = DocLedgerEntry("散华", "Sanhua", "user")
    for context in seen:
        state = context.doc_state  # type: ignore[attr-defined]
        assert state is not None
        assert (state.genre, state.register, state.topic) == (
            "character_notes",
            "mixed",
            "散华手记",
        )
        assert dict(state.speakers_narration_map) == {"散华": "speaker"}
        assert state.renderings == (expected_entry,)
        assert state.authoritative_renderings() == (expected_entry,)
        assert state.unresolved == ("今汐",)
    second_anchor = seen[1].document_anchor  # type: ignore[attr-defined]
    assert second_anchor is not None
    assert EstablishedRendering("散华", "Sanhua", "human") in second_anchor.established_renderings

    # Default off: the same request makes no brief call and injects no state.
    monkeypatch.delenv("WUWATERM_TRANSLATION_DOCUMENT_BRIEF", raising=False)
    seen.clear()
    brief_calls.clear()
    off_outcome = asyncio.run(
        app_mod._translate_long_plain_text(  # type: ignore[arg-type]
            FakeTranslator(),
            text,
            to_chinese=False,
            context=TranslationContext(user_glossary_references=glossary),
            segment_limit=400,
        )
    )
    assert off_outcome.kind == KIND_LLM and brief_calls == []
    assert all(context.doc_state is None for context in seen)  # type: ignore[attr-defined]


def test_document_brief_malformed_answer_fails_open(monkeypatch):
    import wuwaterm.application as app_mod

    monkeypatch.setenv("WUWATERM_TRANSLATION_DOCUMENT_BRIEF", "on")
    seen: list[object] = []
    brief_calls: list[object] = []

    class FakeTranslator:
        async def complete_chat_async(self, messages, **kwargs):
            brief_calls.append(kwargs)
            return '```json\n{"topic": "x"}\n```'

        async def translate_async(self, text, **kwargs):
            seen.append(kwargs.get("context"))
            return "译文"

    text = "散华：「你好。」\n" + "背景描述。" * 100 + "\n\n散华再次出现。" + "背景描述。" * 100
    outcome = asyncio.run(
        app_mod._translate_long_plain_text(  # type: ignore[arg-type]
            FakeTranslator(), text, to_chinese=False, segment_limit=400
        )
    )
    assert outcome.kind == KIND_LLM
    assert len(brief_calls) == 1
    assert len(seen) >= 2
    assert all(context.doc_state is None for context in seen)  # type: ignore[attr-defined]


def test_document_brief_legacy_stub_gets_wire_budget_and_strict_validation(monkeypatch):
    import json

    import wuwaterm.application as app_mod

    monkeypatch.setenv("WUWATERM_TRANSLATION_DOCUMENT_BRIEF", "on")
    recorded: dict[str, object] = {}
    real_validate = app_mod.validate_brief

    def recording_validate(payload, **kwargs):
        validation = real_validate(payload, **kwargs)
        recorded["validate_max_tokens"] = kwargs.get("max_tokens")
        recorded["truncated"] = validation.truncated
        recorded["brief_tokens"] = validation.brief.token_estimate
        return validation

    monkeypatch.setattr(app_mod, "validate_brief", recording_validate)
    oversized_answer = {
        "genre": "story",
        "register": "neutral",
        "topic": "长文档",
        # 6 x 90 CJK scalars: far above the 400-token brief budget.
        "semantic_guardrails": [f"警示{i}：" + "警" * 90 for i in range(6)],
    }

    class LegacyStubTranslator:
        """An older stub whose completion signature has no extra_body."""

        async def complete_chat_async(
            self,
            messages,
            *,
            purpose,
            max_tokens=None,
            response_format=None,
            before_llm_call=None,
            execution_budget=None,
            llm_config=None,
        ):
            recorded["wire_max_tokens"] = max_tokens
            recorded["purpose"] = purpose
            return json.dumps(oversized_answer, ensure_ascii=False)

    state = asyncio.run(
        app_mod._maybe_document_brief(
            LegacyStubTranslator(),  # type: ignore[arg-type]
            "散华：「你好。」",
            to_chinese=False,
            multi_segment=True,
            segment_count=2,
            context=None,
            before_llm_call=None,
            execution_budget=app_mod.OperationExecutionBudget.for_segments(2),
            llm_config=None,
        )
    )
    assert state is not None
    assert recorded["purpose"] == "document_brief"
    assert recorded["wire_max_tokens"] == app_mod.BRIEF_WIRE_MAX_TOKENS == 2048
    # The strict validated budget is unchanged: the oversized answer is trimmed.
    assert recorded["validate_max_tokens"] == app_mod.BRIEF_MAX_TOKENS == 400
    assert recorded["truncated"] is True
    assert int(recorded["brief_tokens"]) <= 400  # type: ignore[arg-type]


def test_document_brief_validates_reference_only_official_pair(monkeypatch, tmp_path):
    import json

    import wuwaterm.application as app_mod
    from tests._product_test_helpers import make_terms_db
    from wuwaterm.models import TermRecord
    from wuwaterm.sentence import SentenceTranslator

    monkeypatch.setenv("WUWATERM_TRANSLATION_DOCUMENT_BRIEF", "on")
    db_path = make_terms_db(
        tmp_path / "brief-refs.db",
        [
            TermRecord(
                "core_term",
                "Textmaps/multi_text/MultiText.json",
                "Advertising_VersionTitle_34",
                "Advertising_VersionTitle_34",
                "测试标题丁",
                "Test Title Delta",
            )
        ],
    )
    translator = SentenceTranslator(db_path)
    text = "Test Title Delta is here. " * 80
    assert len(text) > 1500
    brief_calls: list[tuple[list[dict[str, str]], dict[str, object]]] = []

    async def complete_chat_async(messages, **kwargs):
        brief_calls.append((messages, kwargs))
        return json.dumps(
            {
                "genre": "game_notice",
                "register": "formal",
                "topic": "版本标题",
                "entity_resolutions": [
                    {
                        "source": "Test Title Delta",
                        "target": "测试标题丁",
                        "status": "resolved",
                    }
                ],
            },
            ensure_ascii=False,
        )

    monkeypatch.setattr(translator, "complete_chat_async", complete_chat_async)
    state = asyncio.run(
        app_mod._maybe_document_brief(
            translator,
            text,
            to_chinese=True,
            multi_segment=False,
            segment_count=2,
            context=None,
            before_llm_call=None,
            execution_budget=app_mod.OperationExecutionBudget.for_segments(2),
            llm_config=None,
        )
    )
    assert len(brief_calls) == 1
    assert state is not None
    assert app_mod.DocLedgerEntry("Test Title Delta", "测试标题丁", "official") in state.renderings
    payload = json.loads(brief_calls[0][0][1]["content"])
    candidate = next(
        item for item in payload["candidates"] if item["source"] == "Test Title Delta"
    )
    assert "测试标题丁" in candidate["known_targets"]


def test_segment_register_inherits_only_weak_segments():
    import wuwaterm.application as app_mod

    neutral = "他慢慢地走进了房间，看了一眼窗外的天空。"
    dialogue = "巡游者：站住。\n守岸人：退后，这里很危险。"
    assert app_mod._segment_register(neutral, explicit=None, document="dialogue") == "dialogue"
    # A segment with its own signal keeps it, and no document register (or an
    # explicit one) leaves the plan's derivation untouched.
    assert app_mod._segment_register(dialogue, explicit=None, document="dialogue") is None
    assert app_mod._segment_register(neutral, explicit="guide", document="dialogue") == "guide"
    assert app_mod._segment_register(neutral, explicit=None, document="general") is None


def test_routine_official_surfaces_never_take_anchor_slots():
    import wuwaterm.application as app_mod
    from wuwaterm.segmentation import SEGMENT_LIMIT
    from wuwaterm.sentence import ConfirmedOfficialTerms

    # As many routine official surfaces as the anchor has rendering slots, so
    # the squeeze this test is about actually happens: a first-pass harvest of
    # every one of them fills the cap exactly.
    routine = (
        "今汐",
        "守岸人",
        "长离",
        "声骸",
        "共鸣链",
        "折枝",
        "椿",
        "散华",
        "维里奈",
        "凌阳",
        "漂泊者",
        "秧秧",
    )
    assert len(routine) == MAX_DOCUMENT_ANCHOR_ESTABLISHED_RENDERINGS
    seen_anchors: list[object] = []
    first_reply = "\n".join(
        [
            "The team gathers.",
            "Jinxi: depart.",
            "Shorekeeper: wait.",
            "Changli: arrive.",
            "Echo: resonate.",
            "Resonance Chain: activate.",
            "Zhezhi: bloom.",
            "Camellya: blossom.",
            "Sanhua: withdraw.",
            "Verina: heal.",
            "Lingyang: climb.",
            "Rover: arrive.",
            "Yangyang: whisper.",
            "Hsin: arrived.",
            "Loning: open the gate.",
        ]
    )
    filler = "The tide sounds far away, and the traveler walks along the road."
    calls = 0

    class FakeTranslator:
        async def translate_async(self, text, **kwargs):
            nonlocal calls
            seen_anchors.append(kwargs.get("context").document_anchor)
            reply = first_reply if calls == 0 else filler
            calls += 1
            return reply

        def confirmed_official_terms(self, text, translated, *, to_chinese):
            # The opener's dictionary has not confirmed its routine terms yet,
            # so their first-pass harvest is established; the next segment
            # confirms them.
            if "洛宁" in text:
                return ConfirmedOfficialTerms(
                    context_sensitive=(("心", "Hsin"),)
                )
            return ConfirmedOfficialTerms(routine_surfaces=routine)

    source_filler = "潮声在远处回响，旅人沿山路前行。"
    # The opener is padded to just under one segment so it cannot merge with
    # the next paragraph: segment 0 must be exactly the opener, line for line.
    opener = "\n".join(
        [
            "队伍集合。" + source_filler * 105,
            "今汐：出发。",
            "守岸人：等候。",
            "长离：前来。",
            "声骸：共鸣。",
            "共鸣链：激活。",
            "折枝：盛开。",
            "椿：绽放。",
            "散华：退场。",
            "维里奈：治愈。",
            "凌阳：上山。",
            "漂泊者：到了。",
            "秧秧：低语。",
            "心：来了。",
            "洛宁：开门。",
        ]
    )
    assert len(opener) < SEGMENT_LIMIT
    text = "\n\n".join(
        [
            opener,
            "、".join(routine) + "在海岸等候。" + source_filler * 120,
            source_filler * 120,
        ]
    )
    asyncio.run(app_mod._translate_long_plain_text(FakeTranslator(), text, to_chinese=False, segment_limit=1800))  # type: ignore[arg-type]
    # The opener confirmed only the context-sensitive official pair; routine
    # surfaces and the automatic first-pass harvest never take anchor slots.
    first = seen_anchors[1].established_renderings  # type: ignore[attr-defined]
    assert EstablishedRendering("心", "Hsin", "human") in first
    assert all(rendering.source != "洛宁" for rendering in first)
    assert not any(rendering.source in routine for rendering in first)
    assert all(rendering.authority == "human" for rendering in first)
    # After the second segment, routine surfaces are discarded again and no
    # automatic harvest (Jinxi/Loning) appears.
    second = seen_anchors[2].established_renderings  # type: ignore[attr-defined]
    assert EstablishedRendering("心", "Hsin", "human") in second
    assert not any(rendering.source in routine for rendering in second)
    assert not any(
        rendering.source == "洛宁" or rendering.target in {"Jinxi", "Loning"}
        for rendering in second
    )
    assert all(rendering.authority == "human" for rendering in second)


def test_anchor_rendering_support_prefers_a_name_that_recurs():
    """A confirmed name used in several finished segments keeps its slot.

    Fourteen names are confirmed, so the twelve-slot cap has to drop two. The
    three names that appear again later are the ones a following segment is
    likely to need, and the closing segment names nobody, so nothing else can
    outrank them but the support count itself.
    """
    import wuwaterm.application as app_mod
    from wuwaterm.segmentation import SEGMENT_LIMIT
    from wuwaterm.sentence import ConfirmedOfficialTerms

    names = (
        "甲乙",
        "丙丁",
        "戊己",
        "庚辛",
        "壬癸",
        "子丑",
        "寅卯",
        "辰巳",
        "午未",
        "申酉",
        "戌亥",
        "角亢",
        "氐房",
        "心尾",
    )
    assert len(names) > MAX_DOCUMENT_ANCHOR_ESTABLISHED_RENDERINGS
    source_filler = "潮声在远处回响，旅人沿山路前行。"
    seen_anchors: list[object] = []
    speaker: list[str] = []

    def block(name: str, index: int) -> str:
        # One paragraph, just under the segment limit, so the segmentation
        # cannot merge it with its neighbour and each block is one segment.
        text = f"队伍集合。{source_filler * 105}\n{name}：出发。"
        assert len(text) < SEGMENT_LIMIT
        speaker.append(f"Name{index}: depart.")
        return text

    blocks = [block(name, index) for index, name in enumerate(names)]
    # The first three speak again, which is what support counts.
    blocks.extend(block(name, index) for index, name in enumerate(names[:3]))
    blocks.append(source_filler * 105)
    targets = {name: f"Name{index}" for index, name in enumerate(names)}
    replies = iter(
        [f"The tide sounds far away.\n{line}" for line in speaker]
        + ["The tide sounds far away."]
    )

    class FakeTranslator:
        async def translate_async(self, text, **kwargs):
            seen_anchors.append(kwargs.get("context").document_anchor)
            return next(replies)

        def confirmed_official_terms(self, text, translated, *, to_chinese):
            for name, target in targets.items():
                if name in text:
                    return ConfirmedOfficialTerms(
                        context_sensitive=((name, target),)
                    )
            return ConfirmedOfficialTerms()

    asyncio.run(
        app_mod._translate_long_plain_text(  # type: ignore[arg-type]
            FakeTranslator(), "\n\n".join(blocks), to_chinese=False, segment_limit=1800
        )
    )
    kept = seen_anchors[-1].established_renderings  # type: ignore[attr-defined]
    assert len(kept) == MAX_DOCUMENT_ANCHOR_ESTABLISHED_RENDERINGS
    sources = [rendering.source for rendering in kept]
    # The recurring names come first: the one in the just-finished segment is
    # the previous-segment tier, the other two are the support tier.
    assert set(sources[:3]) == set(names[:3])
    # A name confirmed once and never used again is what the cap drops.
    assert names[-1] not in sources
    assert all(rendering.authority == "human" for rendering in kept)


def test_long_text_register_inheritance_wiring():
    import wuwaterm.application as app_mod
    from wuwaterm.application import TranslationContext
    from wuwaterm.translation_plan import detect_register

    calls: list[tuple[str, str | None]] = []

    class FakeTranslator:
        async def translate_async(self, text, **kwargs):
            calls.append((text, kwargs.get("context").register))
            return "译文。"

    dialogue = "巡游者：站住。\n守岸人：退后，这里很危险。"
    neutral = "他慢慢地走进了房间，看了一眼窗外的天空。"
    text = "\n\n".join([dialogue * 200, neutral * 200, dialogue * 200])
    asyncio.run(app_mod._translate_long_plain_text(FakeTranslator(), text, to_chinese=False, segment_limit=1800))  # type: ignore[arg-type]
    # Only segments without a strong local signal inherit; the rest keep
    # deriving their own register (None).
    assert {reg for core, reg in calls if detect_register(core) == "general"} == {"dialogue"}
    assert all(reg is None for core, reg in calls if detect_register(core) != "general")

    calls.clear()
    asyncio.run(
        app_mod._translate_long_plain_text(  # type: ignore[arg-type]
            FakeTranslator(),
            text,
            to_chinese=False,
            context=TranslationContext(register="guide"),
            segment_limit=1800,
        )
    )
    assert {reg for _core, reg in calls} == {"guide"}

    calls.clear()
    asyncio.run(app_mod._translate_long_plain_text(FakeTranslator(), neutral * 5, to_chinese=False, segment_limit=1800))  # type: ignore[arg-type]
    assert {reg for _core, reg in calls} == {None}


# --------------------------------------------------------------------------
# LLM path and error taxonomy
# --------------------------------------------------------------------------


def test_llm_path_miss_and_ordinary_encore(monkeypatch, sample_db):
    service, translator = build_pair(sample_db)
    calls: list[tuple[str, object]] = []
    enable_mock_llm(monkeypatch, calls, lambda _lt, _locks: "widget")
    miss = _run_job(service, translator, "foobar")
    assert miss.kind == KIND_LLM and miss.dictionary_miss is True and miss.text == "widget"

    calls.clear()
    enable_mock_llm(monkeypatch, calls, lambda lt, _locks: lt)
    text = "The audience asked for an encore."
    encore = _run_job(service, translator, text)
    assert encore.kind == KIND_LLM and calls == [(text, ())] and encore.text == text


@pytest.mark.parametrize(
    ("reason", "message", "expected_code"),
    [("upstream", TRANSLATION_UNAVAILABLE_NOTICE, ERROR_LLM_UNAVAILABLE), ("budget", BUDGET_EXHAUSTED_NOTICE, ERROR_LLM_BUDGET_EXHAUSTED)],
)
def test_llm_failure_maps_to_stable_error_codes(monkeypatch, sample_db, reason, message, expected_code):
    service, translator = build_pair(sample_db)
    enable_llm_env(monkeypatch)

    async def raiser(*_args, **_kwargs):
        raise LLMTranslationError(message, reason=reason)

    monkeypatch.setattr("wuwaterm.sentence._call_llm_async", raiser)
    outcome = _run_job(service, translator, "一个需要翻译的句子。")
    assert (outcome.kind, outcome.error_code, outcome.llm_failure.reason, outcome.llm_failure.detail) == (
        KIND_ERROR, expected_code, reason, "unspecified"
    )


def test_declared_truncation_never_becomes_a_translation_outcome(monkeypatch, sample_db):
    enable_llm_env(monkeypatch, base_url="http://model.test/v1")
    llm = ScriptedLlm(llm_json_response("Jinhsi equipped", finish_reason="length"))
    translator = SentenceTranslator(sample_db, llm_transport=llm.transport)
    outcome = _run_job(build_term_service(sample_db), translator, "今汐装备了声骸。")
    assert llm.calls == 1 and outcome.kind == KIND_ERROR and outcome.error_code == ERROR_LLM_UNAVAILABLE and outcome.error_code in TRANSLATION_ERROR_CODES
    assert (outcome.llm_failure.reason, outcome.llm_failure.detail, outcome.text) == ("invalid_response", "truncated_output", TRANSLATION_UNAVAILABLE_NOTICE)
    assert "Jinhsi equipped" not in outcome.text


def test_translation_outcome_llm_failure_is_non_wire_metadata():
    assert "llm_failure" in {f.name for f in dataclasses.fields(TranslationOutcome)}
    diagnostic = _llm_failure_diagnostic_type()("invalid_response", detail="missing_placeholder", expected_count=1, actual_count=0)
    legacy = TranslationOutcome(kind=KIND_ERROR, text="temporarily unavailable", to_chinese=True, error_code=ERROR_LLM_UNAVAILABLE)
    enriched = TranslationOutcome(kind=KIND_ERROR, text="temporarily unavailable", to_chinese=True, error_code=ERROR_LLM_UNAVAILABLE, llm_failure=diagnostic)
    assert enriched.llm_failure == diagnostic and enriched == legacy and "llm_failure" not in repr(enriched)


def test_llm_failure_diagnostics_redaction_and_precedence(monkeypatch, caplog, sample_db):
    service, translator = build_pair(sample_db)
    enable_mock_llm(monkeypatch, [], lambda *_args: "unused")
    secret = "provider=https://llm.invalid/token=diagnostic-secret"
    assert {"detail", "expected_count", "actual_count"}.issubset(inspect.signature(LLMTranslationError).parameters)

    async def fail_secret(*_args, **_kwargs):
        raise LLMTranslationError(TRANSLATION_UNAVAILABLE_NOTICE, reason=secret, detail="empty_output", expected_count=secret, actual_count=True)

    monkeypatch.setattr("wuwaterm.sentence._call_llm_async", fail_secret)
    with caplog.at_level(logging.WARNING, logger="wuwaterm.application"):
        out1 = _run_job(service, translator, "一个需要翻译的句子。")
    assert (out1.kind, out1.error_code, out1.llm_failure.reason, out1.llm_failure.detail, out1.llm_failure.expected_count, out1.llm_failure.actual_count) == (
        KIND_ERROR, ERROR_LLM_UNAVAILABLE, "unknown", "empty_output", None, None
    )
    assert "llm translation failed reason=unknown" in caplog.text and secret not in caplog.text

    err = LLMTranslationError(TRANSLATION_UNAVAILABLE_NOTICE, reason="upstream")
    err.diagnostic = _llm_failure_diagnostic_type()("budget", detail="empty_output")
    async def fail_diag(*_a, **_kw):
        raise err

    monkeypatch.setattr("wuwaterm.sentence._call_llm_async", fail_diag)
    out2 = _run_job(service, translator, "一个需要翻译的句子。")
    assert (out2.error_code, out2.llm_failure.reason, out2.llm_failure.detail) == (ERROR_LLM_UNAVAILABLE, "upstream", "unspecified")

    class LegacyReason(str):
        pass

    async def fail_legacy(*_a, **_kw):
        raise LLMTranslationError(BUDGET_EXHAUSTED_NOTICE, reason=LegacyReason("budget"))

    monkeypatch.setattr("wuwaterm.sentence._call_llm_async", fail_legacy)
    out3 = _run_job(service, translator, "一个需要翻译的诊断句子。")
    assert out3.error_code == ERROR_LLM_BUDGET_EXHAUSTED and out3.llm_failure.reason == "unknown"


def test_error_code_for_llm_reason():
    assert error_code_for_llm_reason("budget") == ERROR_LLM_BUDGET_EXHAUSTED
    for reason in ("timeout", "connect", "http", "rate_limit", None):
        assert error_code_for_llm_reason(reason) == ERROR_LLM_UNAVAILABLE


# --------------------------------------------------------------------------
# Markup hook injection
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("hook_result", "expected_kind", "expected_markup_used", "expected_text", "expected_error", "expected_calls"),
    [
        (MarkupTranslation(text="<b>rich</b>"), KIND_LLM, True, "<b>rich</b>", None, 0),
        (None, KIND_LLM, False, "plain answer", None, 1),
        (MarkupTranslation(fallback_to_plain=True), KIND_LLM, False, "plain answer", None, 1),
        (MarkupTranslation(message="upstream refused", error_code=ERROR_LLM_UNAVAILABLE), KIND_ERROR, False, "upstream refused", ERROR_LLM_UNAVAILABLE, 0),
        (MarkupTranslation(message="odd", error_code="teapot"), KIND_ERROR, False, "odd", ERROR_LLM_UNAVAILABLE, 0),
    ],
    ids=("hook-used", "no-hook", "fallback-to-plain", "hard-failure", "unknown-error-code"),
)
def test_markup_hook_contract(
    monkeypatch, sample_db, hook_result, expected_kind, expected_markup_used, expected_text, expected_error, expected_calls
):
    service, translator = build_pair(sample_db)
    calls: list[tuple[str, object]] = []
    enable_mock_llm(monkeypatch, calls, lambda _lt, _locks: "plain answer")
    seen: list[tuple[str, bool]] = []

    async def markup_translator(markup: str, *, to_chinese: bool) -> MarkupTranslation:
        seen.append((markup, to_chinese))
        assert hook_result is not None
        return hook_result

    outcome = _run_job(
        service, translator, "需要翻译的句子",
        job_kwargs={"markup": "<b>需要翻译的句子</b>"},
        markup_translator=None if hook_result is None else markup_translator,
    )
    assert outcome.kind == expected_kind and outcome.markup_used is expected_markup_used and outcome.text == expected_text
    assert outcome.error_code == expected_error and len(calls) == expected_calls
    if expected_error is not None:
        assert outcome.error_code in TRANSLATION_ERROR_CODES
    if hook_result is not None and hook_result.text == "<b>rich</b>":
        assert seen == [("<b>需要翻译的句子</b>", False)]


# --------------------------------------------------------------------------
# Splitter, lookup, metadata, budgets
# --------------------------------------------------------------------------


def test_split_plain_text_contracts():
    text = "\n".join(["short line", "x" * 25, "another"])
    chunks = split_plain_text(text, limit=10)
    assert chunks and all(len(c) <= 10 for c in chunks)
    assert "".join(c.replace("\n", "") for c in chunks) == text.replace("\n", "")
    assert split_plain_text("", limit=10) == []


@pytest.mark.parametrize("text", ["\n" * 50, "   ", "single", "a\n\nb", "x" * 40])
def test_split_plain_text_is_never_empty_for_non_empty_input(text: str):
    chunks = split_plain_text(text, limit=10)
    assert chunks and all(len(c) <= 10 for c in chunks)


def test_lookup_terms_exact_fuzzy_and_category_order(sample_db):
    service = build_term_service(sample_db)
    matches = lookup_exact_terms(service, "声骸")
    assert matches and (matches[0].zh, matches[0].en, matches[0].score) == ("声骸", "Echo", 100.0)
    assert lookup_exact_terms(service, "not-a-term") == []
    assert [(m.zh, m.en, m.category, m.score, m.reason) for m in lookup_terms(service, "jinxi")] == [("今汐", "Jinhsi", "resonator", 100.0, "pinyin")]

    rows = [
        ("core_term", "Shared Official"), ("resonator", "Shared Official"),
        ("weapon", "Weapon Official"), ("echo", "Echo Official"),
        ("skill", "Skill Official"), ("location", "Location Official"),
        ("item", "Item Official"), ("speaker", "Speaker Official"),
    ]
    add_terms(sample_db, [TermRecord(cat, f"{cat}.json", str(i), f"Ambiguous_{i}", "多义测试词", en) for i, (cat, en) in enumerate(rows)])
    assert [(m.category, m.en, m.score, m.reason) for m in lookup_terms(build_term_service(sample_db), "多义测试词")] == [
        ("core_term", "Shared Official", 100.0, "exact"),
        ("resonator", "Shared Official", 100.0, "exact"),
        ("weapon", "Weapon Official", 100.0, "exact"),
        ("echo", "Echo Official", 100.0, "exact"),
        ("skill", "Skill Official", 100.0, "exact"),
    ]


def test_service_metadata_and_dictionary_identity_contracts(tmp_path: Path, sample_db):
    service = build_term_service(sample_db)
    meta = service_metadata(service)
    assert isinstance(meta, ServiceMetadata) and meta.term_count > 0 and meta.source_profile == "dimbreath_legacy" and meta.schema_version
    assert (meta.source_game_version, meta.source_resource_version, meta.source_changelist) == ("fixture-unavailable",) * 3
    assert "3.8.0" not in repr(meta) and str(sample_db) not in repr(meta) and "terms.db" not in repr(meta)

    identity = dictionary_identity(service)
    report = review_pair(service, "今汐", "Jinhsi", "en", review_version="review-v2")
    assert isinstance(identity, DictionaryIdentity) and re.fullmatch(r"[0-9a-f]{64}", identity.revision)
    assert (identity.revision, identity.schema_version, identity.source_commit, identity.source_game_version, identity.term_count) == (
        report.dictionary.revision, meta.schema_version, meta.source_commit, meta.source_game_version, meta.term_count
    ) and identity.term_count > 0
    assert str(sample_db) not in repr(identity) and "terms.db" not in repr(identity)

    mutated = tmp_path / "mutated.db"
    mutated.write_bytes(sample_db.read_bytes())
    m_svc = build_term_service(mutated)
    before = dictionary_identity(m_svc)
    with connect(mutated) as conn:
        row = conn.execute("SELECT id, en FROM terms ORDER BY id LIMIT 1").fetchone()
        assert row is not None
        conn.execute("UPDATE terms SET en = ? WHERE id = ?", (("X" if row["en"][0] != "X" else "Y") + row["en"][1:], row["id"]))
        conn.commit()
    after = dictionary_identity(m_svc)
    m_report = review_pair(m_svc, "今汐", "Jinhsi", "en", review_version="review-v2")
    assert (after.schema_version, after.source_commit, after.term_count) == (before.schema_version, before.source_commit, before.term_count)
    assert after.revision != before.revision and after.revision == m_report.dictionary.revision


def test_dictionary_identity_supports_concurrent_reads_and_preserves_in_process_read_locks(tmp_path: Path, sample_db):
    locked_db = tmp_path / "locked.db"
    locked_db.write_bytes(sample_db.read_bytes())
    service = build_term_service(locked_db)
    expected = dictionary_identity(service)

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        assert list(pool.map(lambda _: dictionary_identity(service), range(16))) == [expected] * 16

    reader = connect(locked_db)
    writer = sqlite3.connect(locked_db, timeout=0.0)
    try:
        reader.execute("BEGIN")
        assert reader.execute("SELECT COUNT(*) FROM terms").fetchone()[0] > 0

        for _step in (None, lambda: service.dictionary_identity()):
            if _step is not None:
                assert _step() == expected
            with pytest.raises(sqlite3.OperationalError, match="locked"):
                writer.execute("BEGIN EXCLUSIVE")
            rc, stderr = run_sqlite_probe(locked_db, "BEGIN EXCLUSIVE")
            assert rc != 0 and "locked" in stderr
    finally:
        reader.close()
        writer.close()

    with sqlite3.connect(locked_db, timeout=0.0) as after_release:
        after_release.execute("BEGIN EXCLUSIVE")
        after_release.rollback()


def test_probe_database_rate_limiter_translator_budgets_and_error_codes(tmp_path: Path, sample_db):
    assert probe_database(build_term_service(sample_db)) is True
    assert probe_database(build_term_service(tmp_path / "missing.db")) is False

    limiter = SlidingWindowRateLimiter(limit=2, window_seconds=60.0)
    assert limiter.allow("device-a", now=0.0) and limiter.allow("device-a", now=1.0) and not limiter.allow("device-a", now=2.0)
    assert limiter.allow("device-b", now=2.0) and limiter.allow("device-a", now=62.0)

    int_limiter = SlidingWindowRateLimiter(limit=1, window_seconds=60.0)
    assert int_limiter.allow(4242, now=0.0) and not int_limiter.allow(4242, now=1.0)

    translator = build_translator(sample_db, timeout=7.5, max_concurrency=3)
    assert (translator.llm_timeout_seconds, translator.llm_max_concurrency) == (7.5, 3)


def test_build_translator_uses_the_g4_translation_policy(sample_db):
    translator = build_translator(sample_db)
    try:
        locked = translator._lock_terms_with_references(
            "Echo joins the team.", to_chinese=True
        )
    finally:
        translator.close_knowledge_reader()
    # All-soft guidance: an official en->zh term is a reference, not a lock.
    assert locked.locks == ()
    assert [reference.source for reference in locked.references] == ["Echo"]


def test_build_translator_with_explicit_llm_config_keeps_soft_en_zh(sample_db):
    from wuwaterm.application import LlmRuntimeConfig

    translator = build_translator(
        sample_db,
        llm_config=LlmRuntimeConfig(
            base_url="https://explicit.example.invalid/v1",
            api_key="fixture",
            model="fixture",
        ),
    )
    try:
        assert translator._lock_terms_with_references(
            "Echo joins the team.", to_chinese=True
        ).locks == ()
    finally:
        translator.close_knowledge_reader()


@pytest.mark.parametrize("code", sorted(TRANSLATION_ERROR_CODES))
def test_error_codes_are_lowercase_snake_case(code: str):
    assert code == code.lower() and code.replace("_", "").isalpha()


def test_lowercase_resonator_name_reaches_the_pipeline_as_a_reference(monkeypatch, sample_db):
    add_terms(sample_db, [TermRecord("resonator", "fixture", "1", "1", "维米拉", "Velmira")])
    service, translator = build_pair(sample_db)
    calls: list[tuple[str, object]] = []
    enable_mock_llm(monkeypatch, calls, lambda lt, _locks: lt)
    outcome = _run_job(service, translator, "我把velmira练满了")
    assert outcome.kind == KIND_LLM and "velmira" in calls[0][0] and calls[0][1] == ()
    assert outcome.text == "我把Velmira练满了" and outcome.dictionary_miss is False


@pytest.mark.parametrize("excluded", [True, False])
def test_excluded_surfaces_count_as_dictionary_miss(monkeypatch, sample_db, excluded):
    add_terms(sample_db, [TermRecord("speaker", "fixture", "1", "1", "雷恩", "Wren"), TermRecord("speaker", "fixture", "2", "2", "布鲁克", "Brook")])
    if excluded:
        set_metadata_value(sample_db, "free_text_lock_exclusions", exclusion_metadata_json([("Brook", 12, 0), ("Wren", 12, 1)]))
    service, translator = build_pair(sample_db)
    calls: list[tuple[str, object]] = []
    enable_mock_llm(monkeypatch, calls, lambda lt, _locks: lt)
    outcome = _run_job(service, translator, "Wren/Brook")
    assert outcome.kind == KIND_LLM and calls[0] == ("Wren/Brook", ())
    assert outcome.text == ("Wren/Brook" if excluded else "雷恩/布鲁克") and outcome.dictionary_miss is excluded


@pytest.mark.parametrize(
    ("forced_to_chinese", "expected_locks", "expected_text", "expected_miss"),
    [(True, [], "共鸣者s", False), (False, [], "Resonators", True)],
)
def test_plural_reference_and_dictionary_miss_direction_contract(monkeypatch, sample_db, forced_to_chinese, expected_locks, expected_text, expected_miss):
    add_terms(sample_db, [TermRecord("resonator", "fixture", "3", "3", "共鸣者", "Resonator")])
    service, translator = build_pair(sample_db)
    calls: list[tuple[str, object]] = []
    enable_mock_llm(monkeypatch, calls, lambda lt, _locks: lt)
    outcome = _run_job(service, translator, "Resonators", job_kwargs={"forced_to_chinese": forced_to_chinese})
    assert outcome.kind == KIND_LLM
    assert [(zh, en) for _ph, zh, en in calls[0][1]] == expected_locks
    assert outcome.text == expected_text and outcome.dictionary_miss is expected_miss


def test_service_capabilities_and_dictionary_fallback(monkeypatch, sample_db):
    from wuwaterm.application import (
        CAPABILITY_DICTIONARY_FALLBACK, CAPABILITY_DICTIONARY_IDENTITY, CAPABILITY_HYBRID_RAG,
        CAPABILITY_KNOWLEDGE_RETRIEVAL, CAPABILITY_LONG_TEXT_TRANSLATION, CAPABILITY_PROTECTED_TRANSLATION,
        CAPABILITY_STRUCTURE_CHECK, CAPABILITY_UNIFIED_SNAPSHOT, KIND_DICTIONARY_FALLBACK,
        ProtectedStructure, ProtectedTranslationJob, service_capabilities, translate_protected_request_async,
    )

    clear_llm_env(monkeypatch, extra=("WUWATERM_SEMANTIC_REVIEW_ENABLED",))
    caps_no_llm = service_capabilities()
    for present in (CAPABILITY_DICTIONARY_FALLBACK, CAPABILITY_DICTIONARY_IDENTITY, CAPABILITY_STRUCTURE_CHECK):
        assert present in caps_no_llm
    for absent in (CAPABILITY_PROTECTED_TRANSLATION, CAPABILITY_LONG_TEXT_TRANSLATION, CAPABILITY_KNOWLEDGE_RETRIEVAL, CAPABILITY_HYBRID_RAG, CAPABILITY_UNIFIED_SNAPSHOT):
        assert absent not in caps_no_llm
    assert all(re.fullmatch(r"^[a-z0-9][a-z0-9.-]{0,63}$", c) for c in caps_no_llm)

    service, translator = build_pair(sample_db)
    assert _run_job(service, translator, "今天使用了声骸").kind == KIND_LLM
    fallback_out = _run_job(service, translator, "今天使用了声骸", allow_dictionary_fallback=True)
    assert fallback_out.kind == KIND_DICTIONARY_FALLBACK and "Echo" in fallback_out.text

    protected_no_llm = asyncio.run(
        translate_protected_request_async(
            service, translator,
            ProtectedTranslationJob(visible_segments=("", "今天使用了声骸", ""), structures=(ProtectedStructure(""), ProtectedStructure("")), fallback_text="今天使用了声骸", fallback_to_plain=True),
        )
    )
    assert (protected_no_llm.kind, protected_no_llm.error_code, protected_no_llm.protected_used) == (KIND_ERROR, ERROR_LLM_UNAVAILABLE, False)

    enable_llm_env(monkeypatch)
    caps_with_llm = service_capabilities()
    assert CAPABILITY_PROTECTED_TRANSLATION in caps_with_llm and CAPABILITY_LONG_TEXT_TRANSLATION in caps_with_llm
    assert CAPABILITY_KNOWLEDGE_RETRIEVAL not in caps_with_llm and CAPABILITY_HYBRID_RAG not in caps_with_llm


def test_translate_protected_request_async_handles_success_and_fallback(monkeypatch, sample_db):
    from wuwaterm.application import ProtectedStructure, ProtectedTranslationJob, translate_protected_request_async

    service, _ = build_pair(sample_db)
    answers: list[str] = []
    llm = ScriptedLlm(responder=lambda _req, body, _idx: answers.pop(0) if answers else body["messages"][1]["content"])
    enable_llm_env(monkeypatch)
    translator = SentenceTranslator(sample_db, llm_transport=llm.transport)
    try:
        ok = asyncio.run(translate_protected_request_async(service, translator, ProtectedTranslationJob(visible_segments=("", "椿", " joins."), structures=(ProtectedStructure("", "香"), ProtectedStructure("")))))
        assert (ok.kind, ok.protected_used, ok.translated_segments, ok.text) == (KIND_LLM, True, ("", "椿", " joins."), "香椿 joins.")

        answers.append("corrupted without placeholders")
        strict_fail = asyncio.run(translate_protected_request_async(service, translator, ProtectedTranslationJob(visible_segments=("", "声骸", " test."), structures=(ProtectedStructure(""), ProtectedStructure("")), fallback_text="声骸 test.", fallback_to_plain=False)))
        assert (strict_fail.kind, strict_fail.error_code, strict_fail.protected_used) == (KIND_ERROR, ERROR_LLM_UNAVAILABLE, False)

        answers.extend(["corrupted without placeholders", "Plain fallback result."])
        recovered = asyncio.run(translate_protected_request_async(service, translator, ProtectedTranslationJob(visible_segments=("", "测试句子", "。"), structures=(ProtectedStructure(""), ProtectedStructure("")), fallback_text="测试句子。", fallback_to_plain=True)))
        assert (recovered.kind, recovered.protected_used, recovered.translated_segments, recovered.text) == (KIND_LLM, False, (), "Plain fallback result.")

        too_long = asyncio.run(translate_protected_request_async(service, translator, ProtectedTranslationJob(visible_segments=("中" * (LLM_INPUT_CHAR_LIMIT + 1),), structures=())))
        assert too_long.kind == KIND_ERROR and too_long.error_code == ERROR_INPUT_TOO_LONG
        expanded = ProtectedTranslationJob(
            visible_segments=("中" * LLM_INPUT_CHAR_LIMIT, ""),
            structures=(ProtectedStructure("<br>"),),
        )
        boundary = asyncio.run(translate_protected_request_async(service, translator, expanded))
        assert boundary.kind == KIND_LLM and boundary.translated_segments == expanded.visible_segments
    finally:
        asyncio.run(translator.aclose())


@pytest.mark.parametrize("half_configured", [False, True])
def test_translate_protected_request_async_refuses_without_spending_guard_or_transport(monkeypatch, sample_db, half_configured):
    from wuwaterm.application import ProtectedStructure, ProtectedTranslationJob, llm_configured, translate_protected_request_async

    clear_llm_env(monkeypatch)
    if half_configured:
        monkeypatch.setenv("WUWATERM_OPENAI_BASE_URL", "http://127.0.0.1:4000/v1")
        monkeypatch.setenv("WUWATERM_OPENAI_MODEL", "test-model")
    assert llm_configured() is False

    service, _ = build_pair(sample_db)
    guard_calls = 0
    def guard() -> None:  # pragma: no cover - must not run
        nonlocal guard_calls
        guard_calls += 1

    llm = ScriptedLlm(httpx.Response(500))
    translator = SentenceTranslator(sample_db, llm_transport=llm.transport)
    try:
        outcome = asyncio.run(
            translate_protected_request_async(
                service, translator,
                ProtectedTranslationJob(visible_segments=("", "今天使用了声骸", ""), structures=(ProtectedStructure(""), ProtectedStructure(""))),
                before_llm_call=guard,
            )
        )
        assert (outcome.kind, outcome.error_code, outcome.protected_used) == (KIND_ERROR, ERROR_LLM_UNAVAILABLE, False)
        assert guard_calls == 0 and llm.calls == 0
    finally:
        asyncio.run(translator.aclose())


def test_application_translate_and_semantic_review_accept_explicit_llm_config(monkeypatch, sample_db):
    import json

    from wuwaterm.application import (
        LlmRuntimeConfig,
        SemanticReviewJob,
        TranslationJob,
        build_translator,
        semantic_review_async,
        translate_request_async,
    )

    clear_llm_env(monkeypatch)
    secret = "sk-app-explicit-secret-42"
    cfg = LlmRuntimeConfig(
        base_url="https://app-explicit.example.invalid/v1/",
        api_key=secret,
        model="app-model",
        semantic_review_model="app-review-model",
        semantic_review_thinking="disabled",
    )

    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        body = json.loads(request.content)
        content = (
            '{"issues": []}'
            if body["model"] == "app-review-model"
            else "Jinhsi arrived today."
        )
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    service = build_term_service(sample_db)
    translator = build_translator(
        sample_db,
        service=service,
        llm_config=cfg,
    )
    translator._llm_transport = httpx.MockTransport(handler)
    async def _run():
        try:
            tr_outcome = await translate_request_async(
                service,
                translator,
                TranslationJob(text="今天到了这里。"),
            )
            sr_outcome = await semantic_review_async(
                service,
                translator,
                SemanticReviewJob(
                    source="今汐来了。",
                    target="Jinhsi arrived.",
                    direction="en",
                    explain_language="zh",
                ),
                request_id="app-explicit-sr-1",
            )
            return tr_outcome, sr_outcome
        finally:
            await translator.aclose()

    tr_outcome, sr_outcome = asyncio.run(_run())
    assert tr_outcome.kind == KIND_LLM and tr_outcome.text == "Jinhsi arrived today."
    assert sr_outcome.error_code is None and sr_outcome.status == "complete"
    assert [json.loads(req.content)["model"] for req in seen] == [
        "app-model",
        "app-review-model",
    ]
    assert [str(req.url) for req in seen] == [
        "https://app-explicit.example.invalid/v1/chat/completions"
    ] * 2
    assert [req.headers["Authorization"] for req in seen] == [f"Bearer {secret}"] * 2
    assert json.loads(seen[1].content)["thinking"] == {"type": "disabled"}
