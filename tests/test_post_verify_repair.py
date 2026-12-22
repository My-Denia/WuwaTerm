"""Deterministic post-verify check and its one bounded corrective call.

The checker is the request's own term evidence plus Layer-1 structure
checks. Only a high-confidence defect earns a retry, the retry is one minimal
call, and an answer that does not strictly improve is thrown away so a valid
draft can never become a failure.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import re

import httpx
import pytest

from wuwaterm import request_trace
from wuwaterm.db import connect, initialize, insert_records
from wuwaterm.domain_knowledge import DomainKnowledgeCandidate
from wuwaterm.knowledge_runtime import DomainKnowledgeCandidatesResult
from wuwaterm.llm_transport import LLMTranslationError
from wuwaterm.models import TermRecord
from wuwaterm.normalize import layout_text
from wuwaterm.protected_text import ProtectedStructure, ProtectedText
from wuwaterm.sentence import (
    SentenceTranslator,
    _hard_repair_skeleton,
    _offered_expected_terms,
)
from wuwaterm.term_preparation import TermOccurrence, TermReference
from wuwaterm.translation_plan import OperationExecutionBudget


@pytest.fixture(autouse=True)
def _llm_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WUWATERM_OPENAI_BASE_URL", "https://llm.example.test/v1")
    monkeypatch.setenv("WUWATERM_OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("WUWATERM_OPENAI_MODEL", "fixture")
    monkeypatch.setenv("WUWATERM_TRANSLATION_THINKING_ZH_EN", "omit")
    monkeypatch.setenv("WUWATERM_TRANSLATION_THINKING_EN_ZH", "omit")


def _record(zh: str, en: str, category: str = "resonator") -> TermRecord:
    return TermRecord(
        category=category,
        source_file="fixture.json",
        source_id=f"{zh}:{en}",
        text_key=f"{zh}:{en}",
        zh=zh,
        en=en,
    )


def _translator(
    tmp_path,
    records,
    answers,
    *,
    name="post-verify.db",
):
    path = tmp_path / name
    with connect(path) as conn:
        initialize(conn)
        conn.executemany(
            "INSERT INTO metadata(key, value) VALUES (?, ?)",
            (("schema_version", "synthetic-v1"), ("source_commit", "fixture")),
        )
        insert_records(conn, records)
        conn.commit()
    calls: list[dict] = []
    scripted = list(answers)

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        calls.append(payload)
        answer = scripted[min(len(calls) - 1, len(scripted) - 1)]
        if callable(answer):
            answer = answer(payload)
        return httpx.Response(200, json={"choices": [{"message": {"content": answer}}]})

    translator = SentenceTranslator(
        path, llm_transport=httpx.MockTransport(handler)
    )
    return translator, calls


def _translate(translator, text: str, *, to_chinese: bool = True) -> str:
    async def run() -> str:
        try:
            return await translator.translate_async(text, to_chinese=to_chinese)
        finally:
            await translator.aclose()

    return asyncio.run(run())


def _traced(translator, call):
    """Run ``call`` inside one request trace and return ``(result, trace)``."""
    async def run():
        trace = request_trace.start()
        try:
            result = await call()
        finally:
            request_trace.reset()
            await translator.aclose()
        return result, trace

    return asyncio.run(run())


def test_number_defects_name_the_value_and_excess(tmp_path):
    # The event-announcement shape: the source states each rarity once, the
    # draft restates it before and inside the list. Layer 1 flags one extra
    # occurrence per value, and each stays its own defect (not one deduped
    # "number_unexpected" line), so fixing only one of them is still a strict
    # decrease and the partial fix is kept.
    source = "5-Star Resonator and 4-Star Resonator: available now."
    draft = "5星共鸣者及4星共鸣者的5星共鸣者，4星共鸣者"
    retry = "5星共鸣者及4星共鸣者的4星共鸣者"
    translator, calls = _translator(tmp_path, (), (draft, retry))

    baseline = translator._deterministic_translation_defects(
        source, draft, to_chinese=True, expected_terms=()
    )
    after = translator._deterministic_translation_defects(
        source, retry, to_chinese=True, expected_terms=()
    )
    assert [item.rule_id for item in baseline] == [
        "number_unexpected",
        "number_unexpected",
    ]
    assert len(after) == 1

    assert _translate(translator, source) == retry
    assert len(calls) == 2
    repair_system = calls[1]["messages"][0]["content"]
    # The repair line names the number and the kernel's exact excess instead
    # of only the rule id, and it never claims a total it cannot know.
    assert "number_unexpected" in repair_system
    assert "「5」 appears 1 time more in the draft than in the source" in repair_system
    assert "「4」 appears 1 time more in the draft than in the source" in repair_system


def test_number_repair_that_raises_a_layer1_count_is_reverted(tmp_path):
    # Fewer defects overall, but one Layer-1 rule now fires more often: the
    # retry restored two missing numbers and duplicated the extra one. The
    # rule id was already present, so only the per-rule count guard can reject
    # it; both a plain total-count check and the old rule-id set check keep it.
    source = "Deal 350 damage, gain 20% ATK, and restore 15 HP."
    draft = "造成伤害，获得攻击力，恢复15点生命，15点。"
    retry = "造成350点伤害，获得20%攻击力，恢复15点生命，15点，15点。"
    translator, calls = _translator(tmp_path, (), (draft, retry))

    baseline = translator._deterministic_translation_defects(
        source, draft, to_chinese=True, expected_terms=()
    )
    after = translator._deterministic_translation_defects(
        source, retry, to_chinese=True, expected_terms=()
    )
    assert (len(baseline), len(after)) == (3, 2)
    assert (
        sum(item.rule_id == "number_unexpected" for item in baseline),
        sum(item.rule_id == "number_unexpected" for item in after),
    ) == (1, 2)

    assert _translate(translator, source) == draft
    assert len(calls) == 2


@pytest.mark.parametrize(
    ("source", "draft"),
    [
        ("Encore!", "返场！"),
        ("Echoes in the valley.", "山谷中的回声。"),
        ("Traces of rain remain.", "还残留着雨痕。"),
    ],
)
def test_multi_sense_words_never_trigger_a_repair(tmp_path, source, draft):
    # These surfaces are game terms and ordinary English at once. Without other
    # game-domain evidence in the source, leaving them translated as ordinary
    # English is correct, so the checker must stay quiet: one call only.
    translator, calls = _translator(
        tmp_path,
        (
            _record("安可", "Encore"),
            _record("声骸", "Echo", category="echo"),
            _record("印象", "Trace", category="core_term"),
        ),
        (draft,),
    )

    assert _translate(translator, source) == draft
    assert len(calls) == 1


def test_polysemous_preferred_reference_is_judged_per_occurrence_context(tmp_path):
    # The same surface appears in ordinary prose and in game prose. A game
    # marker elsewhere in the document must not turn an untranslated proper-name
    # use into a defect, and an already translated occurrence must not trigger
    # a rewrite either.
    rover = _record("漂泊者", "Rover", category="core_term")
    no_repair_cases = [
        (
            "Resonators train at dawn.\n\nThe museum labels its model Rover.",
            "共鸣者清晨训练。\n\n博物馆把它的模型命名为 Rover。",
        ),
        (
            "Resonators train at dawn.\n\nThe museum labels its model Rover.\n\nRover nods.",
            "共鸣者清晨训练。\n\n博物馆把它的模型命名为 Rover。\n\n漂泊者点点头。",
        ),
        ("The museum labels its model Rover.", "博物馆把它的模型命名为 Rover。"),
        (
            "Resonators train at dawn.\n\nRover nods.",
            "共鸣者清晨训练。\n\n漂泊者点点头。",
        ),
        (
            "Resonators train at dawn. The museum labels its model Rover.",
            "共鸣者清晨训练。博物馆把它的模型命名为 Rover。",
        ),
        (
            "The museum labels its model Rover. Resonators train at dawn.",
            "博物馆把它的模型命名为 Rover。共鸣者清晨训练。",
        ),
        # Unequal sentence counts give no reliable alignment; the checker must
        # not guess which source occurrence the Chinese belongs to.
        (
            "The Resonator Rover nods. The museum labels its model Rover.",
            "共鸣者 Rover 和博物馆把它的模型命名为 漂泊者。",
        ),
    ]
    for index, (source, draft) in enumerate(no_repair_cases):
        translator, calls = _translator(
            tmp_path,
            (rover,),
            (draft,),
            name=f"polysemous-ordinary-{index}.db",
        )
        assert _translate(translator, source) == draft
        assert len(calls) == 1

    # A local game marker still repairs a missing game-name translation.
    translator, calls = _translator(
        tmp_path,
        (rover,),
        (
            "共鸣者 Rover 点点头。",
            "共鸣者漂泊者点点头。",
        ),
        name="polysemous-local-game.db",
    )
    assert _translate(translator, "The Resonator Rover nods.") == "共鸣者漂泊者点点头。"
    assert len(calls) == 2
    assert "untranslated game term Rover" in calls[1]["messages"][0]["content"]

    # Semicolon-separated clauses follow the same clause boundary for both
    # context checks and alignment: fixing only the game clause is accepted.
    semicolon_source = "The Resonator Rover nods; the museum labels its model Rover."
    semicolon_draft = "共鸣者 Rover 点点头；博物馆把它的模型命名为 Rover。"
    semicolon_retry = "共鸣者漂泊者点点头；博物馆把它的模型命名为 Rover。"
    translator, calls = _translator(
        tmp_path,
        (rover,),
        (semicolon_draft, semicolon_retry),
        name="polysemous-semicolon-clauses.db",
    )
    assert _translate(translator, semicolon_source) == semicolon_retry
    assert len(calls) == 2

    # Two game-context occurrences with one translated repair the missing one.
    source = (
        "The Resonator Rover nods. Rover attacks in Jinzhou.\n\n"
        "The museum labels its model Rover."
    )
    translator, calls = _translator(
        tmp_path,
        (rover,),
        (
            "共鸣者漂泊者点点头。Rover 在锦州发起攻击。\n\n"
            "博物馆把它的模型命名为 Rover。",
            "共鸣者漂泊者点点头。漂泊者在锦州发起攻击。\n\n"
            "博物馆把它的模型命名为 Rover。",
        ),
        name="polysemous-two-game-positions.db",
    )
    assert _translate(translator, source) == (
        "共鸣者漂泊者点点头。漂泊者在锦州发起攻击。\n\n"
        "博物馆把它的模型命名为 Rover。"
    )
    assert len(calls) == 2

    # A malicious retry that fixes the missing game sentence while also
    # translating the preserved ordinary-name sentence must be rejected.
    draft = (
        "共鸣者漂泊者点点头。Rover 在锦州发起攻击。\n\n"
        "博物馆把它的模型命名为 Rover。"
    )
    malicious_retry = (
        "共鸣者漂泊者点点头。漂泊者在锦州发起攻击。\n\n"
        "博物馆把它的模型命名为 漂泊者。"
    )
    translator, calls = _translator(
        tmp_path,
        (rover,),
        (draft, malicious_retry),
        name="polysemous-malicious-retry.db",
    )
    assert _translate(translator, source) == draft
    assert len(calls) == 2

    # The same overwrite after merging the first two sentences loses sentence
    # alignment; the retry must still be rejected instead of using a whole-text
    # count that mistakes the museum translation for a second game occurrence.
    merged_retry = (
        "共鸣者漂泊者点点头，Rover 在锦州发起攻击。\n\n"
        "博物馆把它的模型命名为 漂泊者。"
    )
    translator, calls = _translator(
        tmp_path,
        (rover,),
        (draft, merged_retry),
        name="polysemous-merged-overwrite-retry.db",
    )
    assert _translate(translator, source) == draft
    assert len(calls) == 2

    # An initial draft that already merged the first two sentences has lost
    # alignment for the mixed contexts; whole-text counts must neither start a
    # repair nor accept a retry that only translates the museum sentence.
    merged_draft = (
        "共鸣者漂泊者点点头，Rover 在锦州发起攻击。\n\n"
        "博物馆把它的模型命名为 Rover。"
    )
    museum_only_retry = (
        "共鸣者漂泊者点点头，Rover 在锦州发起攻击。\n\n"
        "博物馆把它的模型命名为 漂泊者。"
    )
    translator, calls = _translator(
        tmp_path,
        (rover,),
        (merged_draft, museum_only_retry),
        name="polysemous-merged-malicious-retry.db",
    )
    assert _translate(translator, source) == merged_draft
    assert len(calls) == 1

    # Pure out-of-domain matrix: transliterated/verbatim name forms with
    # aligned/merged retries. Correct number repairs are accepted; lost source
    # names and newly added official translations are judged independently.
    weigh_source = "The museum labels its model Rover. It weighs 350 kg."
    for form_label, name_form in (
        ("transliterated", "罗孚"),
        ("verbatim", "Rover"),
    ):
        for alignment_label, merged in (
            ("aligned", False),
            ("merged", True),
        ):
            draft = f"博物馆把模型命名为{name_form}。它重达公斤。"
            if merged:
                kept_retry = f"博物馆把模型命名为{name_form}，重达350公斤。"
                overwrite_retry = "博物馆把模型命名为漂泊者，重达350公斤。"
            else:
                kept_retry = f"博物馆把模型命名为{name_form}。它重达350公斤。"
                overwrite_retry = "博物馆把模型命名为漂泊者。它重达350公斤。"
            for outcome_label, retry, accepted in (
                ("kept", kept_retry, True),
                ("overwrite", overwrite_retry, False),
            ):
                translator, calls = _translator(
                    tmp_path,
                    (rover,),
                    (draft, retry),
                    name=(
                        "polysemous-out-of-domain-"
                        f"{form_label}-{alignment_label}-{outcome_label}.db"
                    ),
                )
                assert _translate(translator, weigh_source) == (
                    retry if accepted else draft
                )
                assert len(calls) == 2

    # Initial draft already merged for the pure out-of-domain source: the same
    # independent name-loss/official-growth protection still applies, while a
    # correct number repair is accepted.
    for form_label, name_form in (
        ("transliterated", "罗孚"),
        ("verbatim", "Rover"),
    ):
        merged_draft = f"博物馆把模型命名为{name_form}，重达公斤。"
        for outcome_label, retry, accepted in (
            ("kept", f"博物馆把模型命名为{name_form}，重达350公斤。", True),
            ("overwrite", "博物馆把模型命名为漂泊者，重达350公斤。", False),
        ):
            translator, calls = _translator(
                tmp_path,
                (rover,),
                (merged_draft, retry),
                name=(
                    "polysemous-out-of-domain-initial-merged-"
                    f"{form_label}-{outcome_label}.db"
                ),
            )
            assert _translate(translator, weigh_source) == (
                retry if accepted else merged_draft
            )
            assert len(calls) == 2

    # Mixed context with a hard number defect: equivalent aligned/merged draft
    # and retry combinations keep correct number repairs and reject overwrites.
    mixed_source = (
        "The Resonator Rover nods. The museum labels its model Rover. "
        "It weighs 350 kg."
    )
    mixed_draft_aligned = "共鸣者 Rover 点点头。博物馆把模型命名为罗孚。它重达公斤。"
    mixed_draft_merged = "共鸣者 Rover 点点头。博物馆把模型命名为罗孚，重达公斤。"
    mixed_cases = (
        (
            "aligned-kept-aligned",
            mixed_draft_aligned,
            "共鸣者 Rover 点点头。博物馆把模型命名为罗孚。它重达350公斤。",
            True,
        ),
        (
            "aligned-kept-merged",
            mixed_draft_aligned,
            "共鸣者 Rover 点点头。博物馆把模型命名为罗孚，重达350公斤。",
            True,
        ),
        (
            "aligned-overwrite-aligned",
            mixed_draft_aligned,
            "共鸣者 Rover 点点头。博物馆把模型命名为漂泊者。它重达350公斤。",
            False,
        ),
        (
            "aligned-overwrite-merged",
            mixed_draft_aligned,
            "共鸣者 Rover 点点头。博物馆把模型命名为漂泊者，重达350公斤。",
            False,
        ),
        (
            "merged-kept-merged",
            mixed_draft_merged,
            "共鸣者 Rover 点点头。博物馆把模型命名为罗孚，重达350公斤。",
            True,
        ),
        (
            "merged-overwrite-merged",
            mixed_draft_merged,
            "共鸣者 Rover 点点头。博物馆把模型命名为漂泊者，重达350公斤。",
            False,
        ),
    )
    for label, draft, retry, accepted in mixed_cases:
        translator, calls = _translator(
            tmp_path,
            (rover,),
            (draft, retry),
            name=f"polysemous-mixed-weigh-{label}.db",
        )
        assert _translate(translator, mixed_source) == (
            retry if accepted else draft
        )
        assert len(calls) == 2

    # Same mixed context without a paragraph boundary: a term-review retry
    # that merges clauses must be rejected instead of letting abstention accept
    # an overwritten name or a still-missing game translation.
    for label, tight_source, tight_draft, tight_retry in (
        (
            "tight-two-clauses",
            "The Resonator Rover nods. The museum labels its model Rover.",
            "共鸣者 Rover 点点头。博物馆把模型命名为罗孚。",
            "共鸣者 Rover 点点头，博物馆把模型命名为漂泊者。",
        ),
        (
            "tight-merged-game-clauses",
            (
                "The Resonator Rover nods. Rover attacks in Jinzhou. "
                "The museum labels its model Rover."
            ),
            (
                "共鸣者漂泊者点点头。Rover 在锦州发起攻击。"
                "博物馆把它的模型命名为 Rover。"
            ),
            (
                "共鸣者漂泊者点点头，Rover 在锦州发起攻击。"
                "博物馆把它的模型命名为 漂泊者。"
            ),
        ),
    ):
        translator, calls = _translator(
            tmp_path,
            (rover,),
            (tight_draft, tight_retry),
            name=f"polysemous-{label}.db",
        )
        assert _translate(translator, tight_source) == tight_draft
        assert len(calls) == 2

    # The clearly alignable reverse mix is not accepted as protected prose:
    # the game sentence still carries Latin Rover and must be repaired.
    aligned_source = "The Resonator Rover nods. The museum labels its model Rover."
    aligned_draft = "共鸣者 Rover 点点头。博物馆把它的模型命名为 漂泊者。"
    aligned_retry = "共鸣者漂泊者点点头。博物馆把它的模型命名为 Rover。"
    translator, calls = _translator(
        tmp_path,
        (rover,),
        (aligned_draft, aligned_retry),
        name="polysemous-aligned-reverse.db",
    )
    assert _translate(translator, aligned_source) == aligned_retry
    assert len(calls) == 2


def test_real_defect_triggers_one_repair_and_keeps_the_improved_answer(tmp_path):
    translator, calls = _translator(
        tmp_path,
        (_record("今汐", "Jinhsi"),),
        ("共鸣者出现了。", "今汐出现了。"),
    )

    assert _translate(translator, "The Resonator Jinhsi appears.") == "今汐出现了。"
    assert len(calls) == 2


def test_repair_that_introduces_a_new_structure_error_is_reverted(tmp_path):
    # The draft loses a number and an official term; the retry fixes both but
    # invents a template field. The defect count strictly drops, so only the
    # new Layer-1 error can reject it. The draft stays.
    source = "Jinhsi dealt 350 damage to Ciaccona."
    draft = "今汐造成了伤害。"
    retry = "今汐对夏空造成了 350 点伤害{0}。"
    translator, calls = _translator(
        tmp_path,
        (_record("今汐", "Jinhsi"), _record("夏空", "Ciaccona")),
        (draft, retry),
    )

    # Direct required request evidence: the draft's official-term loss is half
    # of what the retry trades against, and its defect line names the target.
    expected = _offered_expected_terms(
        source,
        (
            _reference(source, "Jinhsi", "今汐"),
            _reference(source, "Ciaccona", "夏空"),
        ),
    )
    assert expected
    baseline = translator._deterministic_translation_defects(
        source, draft, to_chinese=True, expected_terms=expected
    )
    after = translator._deterministic_translation_defects(
        source, retry, to_chinese=True, expected_terms=expected
    )
    assert len(after) < len(baseline)
    assert set(after) - set(baseline)
    assert any("official: 夏空" in item.message for item in baseline)

    assert _translate(translator, source) == draft
    assert len(calls) == 2
    # Under the ledger these contextual names are preferred review evidence;
    # beside a hard number defect they stay out of the forced defect line and
    # the retry is still rejected for inventing a template field.
    repair_system = calls[1]["messages"][0]["content"]
    assert "number_missing" in repair_system
    assert "They are guidance, not confirmed errors." not in repair_system


def test_segment_spends_at_most_two_llm_calls(tmp_path):
    # A retry that is just as defective is dropped, and it earns no second
    # retry either: the shared segment budget is one corrective call on top of
    # the first attempt.
    translator, calls = _translator(
        tmp_path,
        (_record("今汐", "Jinhsi"),),
        ("共鸣者出现了。", "共鸣者又出现了。"),
    )

    assert _translate(translator, "The Resonator Jinhsi appears.") == "共鸣者出现了。"
    assert len(calls) == 2


def test_a_speaker_only_term_never_triggers_a_body_repair(tmp_path):
    # "Jin" is recorded only as a speaker label, while the body names the
    # resonator 瑾. The draft is correct, so the checker must stay quiet
    # instead of reporting a missing official term and rewriting 瑾 -> 矜.
    translator, calls = _translator(
        tmp_path,
        (_record("矜", "Jin", category="speaker"),),
        ("瑾出现了。", "矜出现了。"),
    )

    assert _translate(translator, "Jin appears.") == "瑾出现了。"
    assert len(calls) == 1


def test_a_speaker_term_with_a_body_sense_still_reports_a_real_miss(tmp_path):
    # The same surface is also a body term: only an all-speaker candidate set
    # is exempt, so a genuinely missing official form still earns one repair.
    translator, calls = _translator(
        tmp_path,
        (_record("矜", "Jin", category="speaker"), _record("瑾", "Jin")),
        ("金出现了。", "瑾出现了。"),
    )

    assert _translate(translator, "Jin appears.") == "瑾出现了。"
    assert len(calls) == 2


# --- Term evidence: tag spans and longer offered names -----------------------
#
# These judge the request evidence directly: the references are what the
# preparation would hand the model for the same source text, and only knowledge
# retrieval is replaced because the companion knowledge database is not part of
# this fixture.


def _offered(
    source: str,
    surface: str,
    zh: str,
    *,
    tier: str = "exact_alias",
    spans: tuple[tuple[int, int], ...] | None = None,
    entity_id: str = "term:750059",
) -> DomainKnowledgeCandidate:
    start = source.index(surface)
    return DomainKnowledgeCandidate(
        entity_id=entity_id,
        source_surface=surface,
        zh=zh,
        en=surface,
        entity_type="term",
        trust_tier="official_authoritative",
        retrieval_channel="lexical_alias",
        score=1.0,
        matched_source_spans=(
            ((start, start + len(surface)),) if spans is None else spans
        ),
        evidence_tier=tier,
    )


def _reference(
    source: str,
    surface: str,
    zh: str,
    *,
    category: str = "weapon",
    reason: str = "",
    spans: tuple[tuple[int, int], ...] | None = None,
) -> TermReference:
    """The reference a request carries for one dictionary surface."""
    if spans is None:
        found: list[tuple[int, int]] = []
        start = source.find(surface)
        while start >= 0:
            found.append((start, start + len(surface)))
            start = source.find(surface, start + 1)
        spans = tuple(found)
    return TermReference(
        source=surface,
        zh=zh,
        en=surface,
        category=category,
        occurrences=tuple(
            TermOccurrence(start=start, end=end, matched_text=source[start:end])
            for start, end in spans
        ),
        reason=reason,
    )


def _term_messages(
    translator,
    source: str,
    target: str,
    offered: tuple[DomainKnowledgeCandidate, ...] = (),
    references: tuple[TermReference, ...] = (),
) -> list[str]:
    return [
        defect.message
        for defect in translator._deterministic_translation_defects(
            source,
            target,
            to_chinese=True,
            expected_terms=_offered_expected_terms(source, references),
            offered_names=offered,
        )
        if defect.rule_id in ("missing_term", "untranslated_term")
    ]


def test_a_term_inside_an_inline_tag_is_not_a_body_miss(tmp_path):
    translator, _calls = _translator(
        tmp_path, (_record("符文", "Rune", category="weapon"),), ()
    )
    tagged = "The <ano=Rune>sky</ano> is clear."
    assert (
        _term_messages(
            translator,
            tagged,
            "The <ano=Rune>天空</ano> 晴朗。",
            references=(_reference(tagged, "Rune", "符文"),),
        )
        == []
    )
    # The same word in body prose still earns the concrete defect, exactly
    # once: the tagged occurrence is filtered before the message dedup, so it
    # neither hides nor duplicates the real one. The filter is positional, not
    # a whole-word pass.
    tagged_body = "The <ano=Rune>sky</ano> hides a Rune."
    assert _term_messages(
        translator,
        tagged_body,
        "<ano=Rune>天空</ano>藏着秘密。",
        references=(_reference(tagged_body, "Rune", "符文"),),
    ) == ["missing official term Rune (official: 符文)"]
    asyncio.run(translator.aclose())


def test_a_short_term_inside_a_longer_offered_name_is_not_demanded_again(tmp_path):
    translator, _calls = _translator(
        tmp_path, (_record("棱镜", "Prism", category="weapon"),), ()
    )
    source = "The Prisms of Fate are safe."
    references = (_reference(source, "Prisms", "棱镜"),)
    offered = (_offered(source, "Prisms of Fate", "宿镜"),)

    # The longer official name is translated here and the short term's own
    # official Chinese is not part of it: the short word is covered.
    assert (
        _term_messages(translator, source, "宿镜安然无恙。", offered, references)
        == []
    )
    # Both exact tiers count; a partial hit is source evidence, not a name.
    exact_surface = (
        _offered(source, "Prisms of Fate", "宿镜", tier="exact_surface"),
    )
    assert (
        _term_messages(translator, source, "宿镜安然无恙。", exact_surface, references)
        == []
    )
    partial = (_offered(source, "Prisms of Fate", "宿镜", tier="partial_surface"),)
    assert _term_messages(translator, source, "宿镜安然无恙。", partial, references) == [
        "missing official term Prisms (official: 棱镜)"
    ]
    # The longer name's translation is not in the answer, and no knowledge
    # base keeps today's behavior.
    assert _term_messages(translator, source, "安然无恙。", offered, references) == [
        "missing official term Prisms (official: 棱镜)"
    ]
    assert _term_messages(translator, source, "宿镜安然无恙。", references=references) == [
        "missing official term Prisms (official: 棱镜)"
    ]
    # An independent occurrence of the same short word is still a miss: the
    # exemption is the recorded span, not the surface, so the second Prisms is
    # never inferred from the first. The message names that occurrence's exact
    # surface, the matched plural, not the official singular form.
    with_independent = "The Prisms of Fate are safe. Bring me the Prisms."
    independent_offered = (_offered(with_independent, "Prisms of Fate", "宿镜"),)
    assert _term_messages(
        translator,
        with_independent,
        "宿镜安然无恙。给我一面镜子。",
        independent_offered,
        (_reference(with_independent, "Prisms", "棱镜"),),
    ) == ["missing official term Prisms (official: 棱镜)"]
    asyncio.run(translator.aclose())


def test_offered_name_spans_follow_the_lf_view_and_every_recorded_occurrence(
    tmp_path,
):
    translator, _calls = _translator(
        tmp_path, (_record("棱镜", "Prism", category="weapon"),), ()
    )
    source = "\r\nThe Prisms of Fate are safe. Another Prisms of Fate waits."
    assert layout_text(source) != source
    first = source.index("Prisms of Fate")
    second = source.index("Prisms of Fate", first + 1)
    spans = (
        (first, first + len("Prisms of Fate")),
        (second, second + len("Prisms of Fate")),
    )
    offered = (_offered(source, "Prisms of Fate", "宿镜", spans=spans),)
    references = (_reference(source, "Prisms", "棱镜"),)
    # Both occurrences are covered, so the CRLF shift and the second span are
    # mapped correctly: an identity mapping or a single span would leave one.
    assert (
        _term_messages(
            translator, source, "宿镜安然无恙。又一面宿镜在等。", offered, references
        )
        == []
    )
    # A recorded span that covers only part of the surface is not the complete
    # name and cannot cover the short word.
    short_span = (
        _offered(
            source, "Prisms of Fate", "宿镜", spans=((first, first + len("Prisms")),)
        ),
    )
    assert _term_messages(
        translator, source, "宿镜安然无恙。又一面宿镜在等。", short_span, references
    ) == ["missing official term Prisms (official: 棱镜)"]
    # A slice clips an out-of-range end and can still match the full name.
    # Such a span cannot verify an occurrence.
    at_end = "\r\nPrisms of Fate"
    clipped = (
        _offered(at_end, "Prisms of Fate", "宿镜", spans=((2, len(at_end) + 5),)),
    )
    assert _term_messages(
        translator,
        at_end,
        "宿镜安然无恙。",
        clipped,
        (_reference(at_end, "Prisms", "棱镜"),),
    ) == ["missing official term Prisms (official: 棱镜)"]
    asyncio.run(translator.aclose())


def test_a_compatible_long_translation_does_not_withdraw_the_short_term(tmp_path):
    # The short term's official form is a substring of the longer Chinese but
    # not a term in the answer: the ordinary check still fails, and the longer
    # name must not excuse that. ASCII forms are the only shape where the
    # substring and term readings differ observably.
    translator, _calls = _translator(
        tmp_path, (_record("Lumi", "Prism", category="weapon"),), ()
    )
    source = "The Prisms of Fate are safe."
    offered = (_offered(source, "Prisms of Fate", "Lumina"),)

    assert _term_messages(
        translator,
        source,
        "Lumina 安然无恙。",
        offered,
        (_reference(source, "Prisms", "Lumi"),),
    ) == ["missing official term Prisms (official: Lumi)"]
    asyncio.run(translator.aclose())


def test_a_removed_reference_is_no_longer_demanded(tmp_path):
    # The request is the only evidence: the dictionary still holds Prism and
    # the source still writes Prisms, but once the preparation no longer
    # offers the term the post-verify check must not invent it back.
    translator, _calls = _translator(
        tmp_path, (_record("棱镜", "Prism", category="weapon"),), ()
    )
    source = "The Prisms of Fate are safe."
    references = (_reference(source, "Prisms", "棱镜"),)
    assert _term_messages(
        translator, source, "宿镜安然无恙。", references=references
    ) == ["missing official term Prisms (official: 棱镜)"]
    assert _term_messages(translator, source, "宿镜安然无恙。") == []
    asyncio.run(translator.aclose())


def test_identity_and_empty_targets_are_not_demanded(tmp_path):
    # The prompt drops a reference whose target is empty or is the source
    # itself (a speaker rewrite such as QUEEN = QUEEN), so the model never saw
    # it; the checker must judge that same evidence, not the raw rows.
    translator, _calls = _translator(tmp_path, (), ())
    source = "In Jinzhou, QUEEN appears."
    translated = "在锦州，女王出现了。"
    assert _term_messages(
        translator,
        source,
        translated,
        references=(_reference(source, "QUEEN", "QUEEN"),),
    ) == []
    assert _term_messages(
        translator,
        source,
        translated,
        references=(_reference(source, "QUEEN", ""),),
    ) == []
    # A renderable target at the same position is still required.
    assert _term_messages(
        translator,
        source,
        "在锦州，她出现了。",
        references=(_reference(source, "QUEEN", "女王"),),
    ) == ["missing official term QUEEN (official: 女王)"]
    asyncio.run(translator.aclose())


def test_a_split_full_name_withdraws_a_conflicting_fragment(tmp_path):
    # The tag cuts Fusion Cube, so the request evidence holds only Fusion
    # (热熔), which conflicts with the complete official name 聚变魔方. The
    # joined-text match may withdraw that fragment; it never demands the full
    # name it was not given.
    source = ProtectedText(
        ("News: ", "Fusion", " Cube."),
        (ProtectedStructure("<b>"), ProtectedStructure("</b>")),
    )
    placeholders = re.findall(
        r"__WUWA_HTML_[0-9a-f]{16}_\d{4}__", source.for_model()
    )
    translator, calls = _translator(
        tmp_path,
        (
            _record("热熔", "Fusion", category="weapon"),
            _record("聚变魔方", "Fusion Cube", category="weapon"),
        ),
        (f"新闻：{placeholders[0]}聚变魔方{placeholders[1]}。",),
    )
    assert "聚变魔方" in _translate_protected(translator, source).render()
    assert len(calls) == 1


def test_an_entity_split_name_withdraws_a_conflicting_fragment(tmp_path):
    # A Telegram entity such as &#x27; is a structure too, so the apostrophe
    # of Young Changli's Mirage splits the name. Mirage = 蜃境状态 conflicts
    # with the complete name, so it is withdrawn instead of forcing a rewrite.
    source = ProtectedText(
        ("Status: Young Changli", "s Mirage"),
        (ProtectedStructure("&#x27;", "'"),),
    )
    placeholder = re.findall(
        r"__WUWA_HTML_[0-9a-f]{16}_\d{4}__", source.for_model()
    )[0]
    translator, calls = _translator(
        tmp_path,
        (
            _record("蜃境状态", "Mirage", category="weapon"),
            _record("幼年长离的幻影", "Young Changli's Mirage", category="weapon"),
        ),
        (f"状态：幻影{placeholder}",),
    )
    assert "幻影" in _translate_protected(translator, source).render()
    assert len(calls) == 1


def test_a_split_full_name_does_not_hide_an_independent_occurrence(tmp_path):
    # The first Fusion is a fragment of the split Fusion Cube and is withdrawn;
    # the last one is independent and untranslated, so it is still reported
    # and repaired.
    source = ProtectedText(
        ("The ", "Fusion", " Cube boosts Fusion."),
        (ProtectedStructure("<b>"), ProtectedStructure("</b>")),
    )
    placeholders = re.findall(
        r"__WUWA_HTML_[0-9a-f]{16}_\d{4}__", source.for_model()
    )
    translator, calls = _translator(
        tmp_path,
        (
            _record("热熔", "Fusion", category="weapon"),
            _record("聚变魔方", "Fusion Cube", category="weapon"),
        ),
        (
            f"这个{placeholders[0]}聚变魔方{placeholders[1]}增强了。",
            f"这个{placeholders[0]}聚变魔方{placeholders[1]}增强了热熔。",
        ),
    )
    assert "热熔" in _translate_protected(translator, source).render()
    assert len(calls) == 2
    assert "- Fusion (official: 热熔)" in calls[1]["messages"][0]["content"]


def _offer_kb(translator, surface: str, zh: str) -> None:
    """Replace only knowledge retrieval, keeping the request's real spans."""

    def retrieve(prepared_text: str, **_kwargs) -> DomainKnowledgeCandidatesResult:
        return DomainKnowledgeCandidatesResult(
            candidates=(_offered(prepared_text, surface, zh),),
            knowledge_revision=None,
        )

    translator.retrieve_domain_knowledge_with_revision = retrieve


def _translate_protected(translator, source: ProtectedText) -> ProtectedText:
    async def run() -> ProtectedText:
        try:
            return await translator.translate_protected_async(source, to_chinese=True)
        finally:
            await translator.aclose()

    return asyncio.run(run())


def test_the_offered_name_reaches_the_plain_post_verify_path(tmp_path):
    # Without the filter the review's plural rule flags Prisms as missing 棱镜
    # and spends the corrective call, so the one-call assertion fails exactly
    # when the candidates are not wired through to the checker.
    translator, calls = _translator(
        tmp_path,
        (_record("棱镜", "Prism", category="weapon"),),
        ("宿镜安然无恙。",),
    )
    _offer_kb(translator, "Prisms of Fate", "宿镜")

    assert _translate(translator, "The Prisms of Fate are safe.") == "宿镜安然无恙。"
    assert len(calls) == 1

    # An independent short occurrence is repaired: the repair prompt names it,
    # so the one call above is the exemption and not a silent no-op.
    translator, calls = _translator(
        tmp_path,
        (_record("棱镜", "Prism", category="weapon"),),
        ("宿镜安然无恙。给我一面镜子。", "宿镜安然无恙。给我一面棱镜。"),
        name="post-verify-independent.db",
    )
    _offer_kb(translator, "Prisms of Fate", "宿镜")

    assert (
        _translate(translator, "The Prisms of Fate are safe. Bring me a Prism.")
        == "宿镜安然无恙。给我一面棱镜。"
    )
    assert len(calls) == 2
    repair_system = calls[1]["messages"][0]["content"]
    assert "- Prism (official: 棱镜)" in repair_system
    assert "- Prisms (official:" not in repair_system


def test_the_offered_name_reaches_the_protected_post_verify_path(tmp_path):
    # The longer name is split by a structure in the model text. Its recorded
    # span is in visible-text coordinates, so the exemption must not assume
    # that raw markup offsets equal visible ones.
    source = ProtectedText(
        ("The Prisms ", "of Fate are safe."),
        (ProtectedStructure("<b>"),),
    )
    placeholders = re.findall(
        r"__WUWA_HTML_[0-9a-f]{16}_\d{4}__", source.for_model()
    )
    draft = f"{placeholders[0]}宿镜安然无恙。"
    translator, calls = _translator(
        tmp_path,
        (_record("棱镜", "Prism", category="weapon"),),
        (draft,),
    )
    _offer_kb(translator, "Prisms of Fate", "宿镜")

    final = _translate_protected(translator, source)
    assert final.render() == "<b>宿镜安然无恙。"
    assert len(calls) == 1


def test_a_split_kb_name_accepts_any_admitted_translation(tmp_path):
    # One English name, two official entries with different ids. The first
    # answer may use either one: a request that gave both must not demand the
    # other, and a request that gave none names them on a single repair line.
    source = ProtectedText(
        ("", "Energy", " Hub stands."),
        (ProtectedStructure("<b>"), ProtectedStructure("</b>")),
    )
    placeholders = re.findall(
        r"__WUWA_HTML_[0-9a-f]{16}_\d{4}__", source.for_model()
    )
    candidates = (
        _offered(
            "Energy Hub stands.", "Energy Hub", "能源中心", entity_id="area:1505"
        ),
        _offered(
            "Energy Hub stands.", "Energy Hub", "蓄能中枢", entity_id="area:3207"
        ),
    )

    def offer(translator) -> None:
        def retrieve(
            _prepared_text: str, **_kwargs
        ) -> DomainKnowledgeCandidatesResult:
            return DomainKnowledgeCandidatesResult(
                candidates=candidates, knowledge_revision=None
            )

        translator.retrieve_domain_knowledge_with_revision = retrieve

    translator, calls = _translator(
        tmp_path,
        (),
        (f"{placeholders[0]}能源中心{placeholders[1]}矗立着。",),
    )
    offer(translator)
    assert _translate_protected(translator, source).render() == (
        "<b>能源中心</b>矗立着。"
    )
    assert len(calls) == 1

    translator, calls = _translator(
        tmp_path,
        (),
        (f"{placeholders[0]}能量枢纽{placeholders[1]}矗立着。",),
        name="post-verify-kb-alternatives.db",
    )
    offer(translator)
    # Optional KB background never triggers a forced term repair when the
    # draft uses an admitted translation alternative.
    assert _translate_protected(translator, source).render() == (
        "<b>能量枢纽</b>矗立着。"
    )
    assert len(calls) == 1


def test_split_surface_keeps_the_fragment_translation_among_alternatives():
    # Knowledge-base candidates are optional background evidence: they may
    # withdraw a short dictionary requirement but never create one.
    source = "Energy Hub stands."
    complete = _offered(source, "Energy Hub", "能源中心")
    fragment = dataclasses.replace(
        complete, entity_id="area:2", en="Energy Hub Core", zh="能源中心核心"
    )
    terms = _offered_expected_terms(source, (), (0, 6), (complete, fragment))
    assert terms == ()


def test_each_position_is_judged_on_its_own_longer_name(tmp_path):
    # One short surface at two positions: the first is covered by an offered
    # knowledge-base name, the second by a name the tag split. Neither covers
    # the other position, so the two kinds of evidence must be combined per
    # position, not as two whole-term alternatives.
    source = ProtectedText(
        ("Fusion Burst and ", "Fusion", " Cube."),
        (ProtectedStructure("<b>"), ProtectedStructure("</b>")),
    )
    placeholders = re.findall(
        r"__WUWA_HTML_[0-9a-f]{16}_\d{4}__", source.for_model()
    )
    translator, calls = _translator(
        tmp_path,
        (
            _record("热熔", "Fusion", category="weapon"),
            _record("聚变魔方", "Fusion Cube", category="weapon"),
        ),
        (f"聚变爆发和{placeholders[0]}聚变魔方{placeholders[1]}。",),
    )
    _offer_kb(translator, "Fusion Burst", "聚变爆发")

    assert _translate_protected(translator, source).render() == (
        "聚变爆发和<b>聚变魔方</b>。"
    )
    assert len(calls) == 1


def test_a_delivered_complete_name_is_not_forced_to_change(tmp_path):
    # Two complete names for the same English span: 热熔方块 is compatible
    # with the fragment (热熔) and 聚变魔方 is not. The answer delivered the
    # second, a legitimate official name: demanding the fragment would force
    # it to change, so it is withdrawn even though a compatible name exists.
    source = ProtectedText(
        ("News: ", "Fusion", " Cube."),
        (ProtectedStructure("<b>"), ProtectedStructure("</b>")),
    )
    placeholders = re.findall(
        r"__WUWA_HTML_[0-9a-f]{16}_\d{4}__", source.for_model()
    )
    translator, calls = _translator(
        tmp_path,
        (
            _record("热熔", "Fusion", category="weapon"),
            _record("热熔方块", "Fusion Cube", category="weapon"),
            _record("聚变魔方", "Fusion Cube", category="weapon"),
        ),
        (f"新闻：{placeholders[0]}聚变魔方{placeholders[1]}。",),
    )

    assert "聚变魔方" in _translate_protected(translator, source).render()
    assert len(calls) == 1


def test_a_compatible_complete_name_keeps_the_fragment_requirement(tmp_path):
    # Not every complete name conflicts with the fragment (热熔方块 contains
    # 热熔), and none is delivered: the fragment stays a requirement and the
    # repair may still add it.
    source = ProtectedText(
        ("News: ", "Fusion", " Cube."),
        (ProtectedStructure("<b>"), ProtectedStructure("</b>")),
    )
    placeholders = re.findall(
        r"__WUWA_HTML_[0-9a-f]{16}_\d{4}__", source.for_model()
    )
    translator, calls = _translator(
        tmp_path,
        (
            _record("热熔", "Fusion", category="weapon"),
            _record("热熔方块", "Fusion Cube", category="weapon"),
            _record("聚变魔方", "Fusion Cube", category="weapon"),
        ),
        (
            f"新闻：{placeholders[0]}魔法方块{placeholders[1]}。",
            f"新闻：{placeholders[0]}热熔方块{placeholders[1]}。",
        ),
    )

    assert "热熔方块" in _translate_protected(translator, source).render()
    assert len(calls) == 2


def _reference_only_record(zh: str, en: str, key: str) -> TermRecord:
    """A derived name row: its surfaces are references, never hard locks."""
    return TermRecord(
        category="term",
        source_file="BinData/role/roletag.json",
        source_id=key,
        text_key=key,
        zh=zh,
        en=en,
    )


def test_a_reference_only_full_name_still_withdraws_a_fragment(tmp_path):
    # The complete name is reference-only (a derived row), so it is optional
    # guidance; the withdrawal side must still see it, or a correctly
    # translated name gets repaired into the literal short fragment.
    source = ProtectedText(
        ("Lamplight in ", "Mirage", " glows."),
        (ProtectedStructure("<b>"), ProtectedStructure("</b>")),
    )
    placeholders = re.findall(
        r"__WUWA_HTML_[0-9a-f]{16}_\d{4}__", source.for_model()
    )
    translator, calls = _translator(
        tmp_path,
        (
            _record("蜃境状态", "Mirage", category="resonator"),
            _reference_only_record("灯影", "Lamplight in Mirage", "fixture:ro:1"),
        ),
        (f"{placeholders[0]}灯影{placeholders[1]}发光。",),
    )

    assert "灯影" in _translate_protected(translator, source).render()
    assert len(calls) == 1


def test_a_delivered_dictionary_name_withdraws_the_kb_alternative(tmp_path):
    # The KB's complete name differs from the dictionary's, and the answer used
    # the dictionary's official translation. At the same complete position a
    # delivered official name must not be forced to change.
    source = ProtectedText(
        ("", "Gang", " Member."),
        (ProtectedStructure("<b>"), ProtectedStructure("</b>")),
    )
    placeholders = re.findall(
        r"__WUWA_HTML_[0-9a-f]{16}_\d{4}__", source.for_model()
    )
    translator, calls = _translator(
        tmp_path,
        (
            _record("帮派", "Gang", category="weapon"),
            _record("帮派成员", "Gang Member", category="weapon"),
        ),
        (f"{placeholders[0]}帮派成员{placeholders[1]}。",),
    )
    _offer_kb(translator, "Gang Member", "帮派打手")

    assert "帮派成员" in _translate_protected(translator, source).render()
    assert len(calls) == 1


def test_term_review_post_expiry_is_a_local_timeout(tmp_path, monkeypatch):
    draft = "共鸣者出现了。"
    translator, _ = _translator(tmp_path, (_record("今汐", "Jinhsi"),), (draft,))
    translator.llm_timeout_seconds = 0.1
    translator.llm_max_transient_retries = 2
    budget = OperationExecutionBudget.for_segments(1, timeout_seconds=20)
    calls = 0

    async def handler(request):
        nonlocal calls
        calls += 1
        if calls > 1:
            await asyncio.Event().wait()
        return httpx.Response(200, json={"choices": [{"message": {"content": draft}}]})

    monkeypatch.setattr(translator, "_llm_transport", httpx.MockTransport(handler))
    result, trace = _traced(
        translator,
        lambda: asyncio.wait_for(translator.translate_async(
            "The Resonator Jinhsi appears.", to_chinese=True,
            execution_budget=budget, propagate_errors=True,
        ), 2),
    )
    assert result == draft
    assert calls == 2
    assert trace.llm_outcomes == {"ok": 1, "timeout": 1}
    assert not trace.cancelled
    assert trace.stage == request_trace.STAGE_INIT


@pytest.mark.parametrize(
    ("remaining", "calls_left", "cancelled", "reason"),
    [
        (20, 0, False, "operation_budget"),
        (12, 1, False, "timeout"),
        (0, 1, False, "timeout"),
        (0, 0, True, "cancelled"),
    ],
)
def test_post_verify_never_delivers_number_loss_on_budget_stop(
    tmp_path, remaining, calls_left, cancelled, reason
):
    translator, calls = _translator(tmp_path, (), ())
    budget = OperationExecutionBudget.for_segments(
        1, timeout_seconds=remaining, max_corrective_calls=calls_left,
    )
    if cancelled:
        budget.cancel()

    async def verify_draft():
        with pytest.raises(LLMTranslationError) as error:
            await translator._post_verified_translation(
                "Deal 350 damage.", "造成伤害。", to_chinese=True, before_llm_call=None,
                expected_terms=(), budget=budget.segment_budget(), execution_budget=budget,
            )
        assert error.value.reason == reason

    _, trace = _traced(translator, verify_draft)
    assert trace.cancelled is cancelled
    assert trace.budget_exhausted == int(reason == "operation_budget")
    assert not calls


@pytest.mark.parametrize("case", ["queue", "short", "cancel", "number", "tag"])
def test_document_deadline_only_preserves_a_complete_term_draft(tmp_path, monkeypatch, case):
    source = "The Resonator Jinhsi appears."
    if case == "number":
        source = "Jinhsi dealt 350 damage."
    elif case == "tag":
        source = "The Resonator <te href=1>Jinhsi</te> appears."
    draft = "共鸣者出现了。"
    translator, calls = _translator(tmp_path, (_record("今汐", "Jinhsi"),), (draft,))
    translator.llm_timeout_seconds = 0.1 if case != "cancel" else 45.0
    now = [0.0]
    budget = OperationExecutionBudget.for_segments(1, timeout_seconds=20, clock=lambda: now[0])
    entered = asyncio.Event()

    class Slots(asyncio.Semaphore):
        async def acquire(self):
            if calls:
                entered.set()
                if case == "short":
                    now[0] = 6.0  # Below the 15 s admission minimum, still above headroom.
                else:
                    await asyncio.Event().wait()
            return await super().acquire()

    slots = Slots(1)
    monkeypatch.setattr(translator, "_current_llm_slots", lambda: slots)

    async def scenario():
        task = asyncio.create_task(translator.translate_async(
            source, to_chinese=True, execution_budget=budget, propagate_errors=True
        ))
        await asyncio.wait_for(entered.wait(), 2)
        if case == "cancel":
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        elif case in ("number", "tag"):
            with pytest.raises(LLMTranslationError) as error:
                await asyncio.wait_for(task, 2)
            assert error.value.reason in ("timeout", "invalid_response")
        else:
            assert await asyncio.wait_for(task, 2) == draft

    _, trace = _traced(translator, scenario)
    assert trace.stage == (
        request_trace.STAGE_LLM_SLOT_WAIT if case == "cancel" else request_trace.STAGE_INIT
    )
    assert len(calls) == 1
    assert budget.calls_used == 1


def test_a_pure_missing_term_gets_the_conditional_review(tmp_path):
    translator, calls = _translator(
        tmp_path,
        (_record("今汐", "Jinhsi"),),
        ("共鸣者出现了。", "今汐出现了。"),
    )

    assert _translate(translator, "The Resonator Jinhsi appears.") == "今汐出现了。"
    assert len(calls) == 2
    repair_system = calls[1]["messages"][0]["content"]
    assert "They are guidance, not confirmed errors." in repair_system
    assert "- Jinhsi (official: 今汐)" in repair_system
    assert "A deterministic checker flagged these defects" not in repair_system


def test_the_term_review_keeps_an_ordinary_meaning_and_counts_it_retained(tmp_path):
    draft = "架子上的那面镜子落灰了。"
    translator, calls = _translator(
        tmp_path,
        (_record("棱镜", "Prism", category="weapon"),),
        (draft,),
    )

    result, trace = _traced(
        translator,
        lambda: translator.translate_async(
            "The Prism on the shelf is dusty.", to_chinese=True
        ),
    )

    assert result == draft
    assert len(calls) == 2
    assert "They are guidance, not confirmed errors." in calls[1]["messages"][0]["content"]
    assert trace.post_verify_repair_attempts == 1
    assert trace.post_verify_repair_succeeded == 0
    assert trace.post_verify_repair_retained == 1


def test_a_term_review_without_a_strict_improvement_falls_back_to_the_draft(tmp_path):
    translator, calls = _translator(
        tmp_path,
        (_record("今汐", "Jinhsi"),),
        ("她出现了。", "他出现了。"),
    )

    result, trace = _traced(
        translator,
        lambda: translator.translate_async("Jinhsi appears.", to_chinese=True),
    )

    assert result == "她出现了。"
    assert len(calls) == 2
    assert trace.post_verify_repair_attempts == 1
    assert trace.post_verify_repair_succeeded == 0
    assert trace.post_verify_repair_retained == 0


def test_a_mixed_defect_set_keeps_the_original_repair_request(tmp_path):
    translator, calls = _translator(
        tmp_path,
        (_record("今汐", "Jinhsi"),),
        ("她造成了伤害。", "今汐造成了 350 点伤害。"),
    )

    assert _translate(translator, "Jinhsi dealt 350 damage.") == "今汐造成了 350 点伤害。"
    assert len(calls) == 2
    repair_system = calls[1]["messages"][0]["content"]
    assert "A deterministic checker flagged these defects" in repair_system
    assert "They are guidance, not confirmed errors." not in repair_system


def test_the_protected_term_review_counts_an_unchanged_answer_as_retained(tmp_path):
    source = ProtectedText(
        ("", "Jinhsi appears.", ""),
        (ProtectedStructure("<b>"), ProtectedStructure("</b>")),
    )
    placeholders = re.findall(
        r"__WUWA_HTML_[0-9a-f]{16}_\d{4}__", source.for_model()
    )
    draft = f"{placeholders[0]}她出现了。{placeholders[1]}"
    translator, calls = _translator(
        tmp_path,
        (_record("今汐", "Jinhsi"),),
        (draft,),
    )

    final, trace = _traced(
        translator,
        lambda: translator.translate_protected_async(source, to_chinese=True),
    )

    assert final.render() == "<b>她出现了。</b>"
    assert len(calls) == 2
    assert "They are guidance, not confirmed errors." in calls[1]["messages"][0]["content"]
    assert trace.post_verify_repair_attempts == 1
    assert trace.post_verify_repair_succeeded == 0
    assert trace.post_verify_repair_retained == 1


def test_an_uncertain_name_position_is_protected_from_retry_overwrite(tmp_path):
    # "Alpha" is a real name twice and a quoted spelling once. That position is
    # only uncertain, not preferred, but its span stays in the position
    # evidence: a corrective retry may fix the two real names and must keep the
    # uncertain spelling as written, so the retry that translates it too is
    # rejected.
    alpha = _record("阿尔法", "Alpha", category="core_term")
    source = (
        "The Resonator Alpha nods. The exhibit labels its model \u201cAlpha\u201d. "
        "Alpha attacks in Jinzhou."
    )
    draft = (
        "共鸣者 Alpha 点点头。展览把它的模型命名为 \u201cAlpha\u201d。"
        "Alpha 在锦州发起攻击。"
    )
    kept_retry = (
        "共鸣者阿尔法点点头。展览把它的模型命名为 \u201cAlpha\u201d。"
        "阿尔法在锦州发起攻击。"
    )
    overwrite_retry = (
        "共鸣者阿尔法点点头。展览把它的模型命名为 \u201c阿尔法\u201d。"
        "阿尔法在锦州发起攻击。"
    )

    translator, calls = _translator(
        tmp_path,
        (alpha,),
        (draft, kept_retry),
        name="uncertain-position-kept.db",
    )
    assert _translate(translator, source) == kept_retry
    assert len(calls) == 2

    translator, calls = _translator(
        tmp_path,
        (alpha,),
        (draft, overwrite_retry),
        name="uncertain-position-overwrite.db",
    )
    assert _translate(translator, source) == draft
    assert len(calls) == 2


def test_uncertain_position_protection_is_anchored_to_the_preserved_name(tmp_path):
    # Whole-sentence same-name counts cannot tell a repair of the real name
    # from an overwrite of the preserved compound head. The protection counts
    # only the anchored spelling (here the name before its continuation).
    alpha = _record("阿尔法", "Alpha")
    source = "Alpha met Alpha Voss."
    draft = "Alpha 见到了 Alpha Voss。"
    kept_retry = "阿尔法见到了 Alpha Voss。"
    corrupt_retry = "Alpha 见到了 阿尔法 Voss。"
    anchor_gone_retry = "Alpha 见到了阿尔法·沃斯。"

    translator, calls = _translator(
        tmp_path,
        (alpha,),
        (draft, kept_retry),
        name="anchored-protection-kept.db",
    )
    assert _translate(translator, source) == kept_retry
    assert len(calls) == 2

    for label, retry in (
        ("corrupt", corrupt_retry),
        ("anchor-gone", anchor_gone_retry),
    ):
        translator, calls = _translator(
            tmp_path,
            (alpha,),
            (draft, retry),
            name=f"anchored-protection-{label}.db",
        )
        assert _translate(translator, source) == draft
        assert len(calls) == 2


def test_transliterated_uncertain_position_is_not_overwritten_by_the_official_name(tmp_path):
    # A pure out-of-domain clause has no admitted official sense to
    # distinguish, so #635's whole-clause check still applies: keeping the
    # transliteration while fixing the number is accepted, replacing it with
    # the official name is not.
    alpha = _record("阿尔法", "Alpha")
    source = "The exhibit labels its model \u201cAlpha\u201d. It weighs 350 kg."
    draft = "展览把模型命名为\u201c阿尔伐\u201d。它重达公斤。"
    kept_retry = "展览把模型命名为\u201c阿尔伐\u201d。它重达350公斤。"
    overwrite_retry = "展览把模型命名为\u201c阿尔法\u201d。它重达350公斤。"
    other_quotes_retry = "展览把模型命名为\u300c阿尔法\u300d。它重达350公斤。"
    straight_quotes_retry = '展览把模型命名为"阿尔法"。它重达350公斤。'

    translator, calls = _translator(
        tmp_path,
        (alpha,),
        (draft, kept_retry),
        name="transliterated-position-kept.db",
    )
    assert _translate(translator, source) == kept_retry
    assert len(calls) == 2

    for label, retry in (
        ("overwritten", overwrite_retry),
        ("other-quotes", other_quotes_retry),
        ("straight-quotes", straight_quotes_retry),
    ):
        translator, calls = _translator(
            tmp_path,
            (alpha,),
            (draft, retry),
            name=f"transliterated-position-{label}.db",
        )
        assert _translate(translator, source) == draft
        assert len(calls) == 2


def test_two_quoted_positions_are_paired_by_clause_order(tmp_path):
    # Aggregating both quoted runs hides a swap: the first becomes source and
    # the second becomes official while the totals stay equal. Pairing by
    # position rejects the swap and accepts a retry that only fixes the first.
    alpha = _record("阿尔法", "Alpha")
    source = "Alpha inspected the model labeled \u201cAlpha\u201d. It weighs 350 kg."
    # The swap case starts from the first quoted run already official and the
    # second still source, so the totals are unchanged when they trade places.
    swap_draft = (
        "\u201c阿尔法\u201d检查了标为\u201cAlpha\u201d的模型。它重达公斤。"
    )
    swapped_retry = (
        "\u201cAlpha\u201d检查了标为\u201c阿尔法\u201d的模型。它重达350公斤。"
    )
    # The accepted case starts from two source spellings and only fixes the
    # first one.
    first_only_draft = (
        "\u201cAlpha\u201d检查了标为\u201cAlpha\u201d的模型。它重达公斤。"
    )
    first_only_retry = (
        "\u201c阿尔法\u201d检查了标为\u201cAlpha\u201d的模型。它重达350公斤。"
    )

    translator, calls = _translator(
        tmp_path,
        (alpha,),
        (swap_draft, swapped_retry),
        name="two-quotes-swapped.db",
    )
    assert _translate(translator, source) == swap_draft
    assert len(calls) == 2

    translator, calls = _translator(
        tmp_path,
        (alpha,),
        (first_only_draft, first_only_retry),
        name="two-quotes-first-only.db",
    )
    assert _translate(translator, source) == first_only_retry
    assert len(calls) == 2


def test_an_unidentifiable_name_position_keeps_number_repairs_only(tmp_path):
    # The surname is transliterated on both sides, so the protected position
    # cannot be located. A number-only repair leaves the protected clause
    # unchanged and is accepted; adding the official name in the same retry is
    # a name change #635 can still see and must reject.
    alpha = _record("阿尔法", "Alpha")
    source = "Alpha Voss signed the report. It weighs 350 kg."
    draft = "阿尔伐·沃斯签了报告。它重达公斤。"
    number_retry = "阿尔伐·沃斯签了报告。它重达350公斤。"
    name_retry = "阿尔法·沃斯签了报告。它重达350公斤。"

    translator, calls = _translator(
        tmp_path,
        (alpha,),
        (draft, number_retry),
        name="unidentifiable-position-number.db",
    )
    assert _translate(translator, source) == number_retry
    assert len(calls) == 2

    translator, calls = _translator(
        tmp_path,
        (alpha,),
        (draft, name_retry),
        name="unidentifiable-position-name.db",
    )
    assert _translate(translator, source) == draft
    assert len(calls) == 2

    # Same rule when the surname is transliterated on both sides: an identity
    # swap keeps the official-name total equal, so only the clause skeleton
    # can tell it apart from the pure number repair.
    swap_source = "Alpha met Alpha Voss. It weighs 350 kg."
    swap_draft = "阿尔法见到了阿尔伐·沃斯。它重达公斤。"
    swapped_retry = "阿尔伐见到了阿尔法·沃斯。它重达350公斤。"
    number_retry = "阿尔法见到了阿尔伐·沃斯。它重达350公斤。"

    translator, calls = _translator(
        tmp_path,
        (alpha,),
        (swap_draft, swapped_retry),
        name="unidentifiable-position-swapped.db",
    )
    assert _translate(translator, swap_source) == swap_draft
    assert len(calls) == 2

    translator, calls = _translator(
        tmp_path,
        (alpha,),
        (swap_draft, number_retry),
        name="unidentifiable-position-number-same-clause.db",
    )
    assert _translate(translator, swap_source) == number_retry
    assert len(calls) == 2

    # Layout punctuation and a printf placeholder are hard-repair syntax, not
    # name changes: a sentence break may become a comma and a space may move.
    layout_retry = "阿尔法见到了阿尔伐·沃斯，它重达 350 公斤。"
    translator, calls = _translator(
        tmp_path,
        (alpha,),
        (swap_draft, layout_retry),
        name="unidentifiable-position-layout.db",
    )
    assert _translate(translator, swap_source) == layout_retry
    assert len(calls) == 2

    percent_source = "Alpha Voss signed %s."
    percent_draft = "阿尔伐·沃斯签了。"
    percent_retry = "阿尔伐·沃斯签了%s。"
    percent_overwrite = "阿尔法·沃斯签了%s。"

    translator, calls = _translator(
        tmp_path,
        (alpha,),
        (percent_draft, percent_retry),
        name="unidentifiable-position-printf.db",
    )
    assert _translate(translator, percent_source) == percent_retry
    assert len(calls) == 2

    translator, calls = _translator(
        tmp_path,
        (alpha,),
        (percent_draft, percent_overwrite),
        name="unidentifiable-position-printf-name.db",
    )
    assert _translate(translator, percent_source) == percent_draft
    assert len(calls) == 2


def test_hard_repair_skeleton_reuses_the_shared_format_scanners():
    assert _hard_repair_skeleton(
        "阿尔法{{name}}见到<b>贝塔</b>。"
    ) == _hard_repair_skeleton("阿尔法见到贝塔。")
    assert _hard_repair_skeleton("阿尔法签了。") == _hard_repair_skeleton(
        "阿尔法签了%s。"
    )
    assert _hard_repair_skeleton(
        "散华见到了桑华。它重达公斤。"
    ) == _hard_repair_skeleton("散华见到了桑华，它重达 350 公斤。")
    assert _hard_repair_skeleton(
        "散华见到了桑华。"
    ) != _hard_repair_skeleton("桑华见到了散华。")
    # Ordinary comparison text is not a tag and stays part of the skeleton.
    assert _hard_repair_skeleton("x < y > z") != _hard_repair_skeleton("x < w > z")


def test_verbatim_book_title_fragment_skips_soft_review_while_keeping_first_pass_supply(
    tmp_path,
):
    rift = _record("渊裂", "Rift", category="core_term")

    for index, (source, draft) in enumerate(
        (
            (
                'The anthology opens with "Ash Over Harbor, Rift", performed live.',
                "合集以现场版《Ash Over Harbor, Rift》开场。",
            ),
            (
                'Critics praised "Ash Over Harbor, Rift," for its pacing.',
                "评论界称赞《Ash Over Harbor, Rift》的节奏。",
            ),
            # Sentence merge inside one aligned paragraph still matches the
            # unique verbatim title in that paragraph.
            (
                'The album features "Ash Over Harbor, Rift". It topped charts.',
                "专辑收录了《Ash Over Harbor, Rift》，并登上榜首。",
            ),
        )
    ):
        translator, calls = _translator(
            tmp_path, (rift,), (draft,), name=f"work-title-ok-{index}.db"
        )
        assert _translate(translator, source) == draft
        assert len(calls) == 1
        assert "Rift = 渊裂" in calls[0]["messages"][0]["content"]


def test_verbatim_book_title_exemption_rejects_weak_and_full_name_shapes(tmp_path):
    rift = _record("渊裂", "Rift", category="core_term")
    lantern = _record("寒灯", "Lantern", category="resonator")

    cases = (
        # Quotes or bare copied English in target are not book-title marks.
        (
            'The anthology opens with "Ash Over Harbor, Rift".',
            "合集以“Ash Over Harbor, Rift”开场。",
        ),
        (
            'The anthology opens with "Ash Over Harbor, Rift".',
            "合集以 Ash Over Harbor, Rift 开场。",
        ),
        # Unquoted source prose cannot be exempted merely by target 《》.
        (
            "The anthology opens with Ash Over Harbor, Rift.",
            "合集以《Ash Over Harbor, Rift》开场。",
        ),
        # Altered or case-changed titles are not verbatim matches.
        (
            'The anthology opens with "Ash Over Harbor, Rift".',
            "合集以《Ash Over Harbor, Rift (Live)》开场。",
        ),
        (
            'The anthology opens with "Ash Over Harbor, Rift".',
            "合集以《ash over harbor, rift》开场。",
        ),
        # Single-word full titles and article-plus-term titles stay reviewed.
        (
            'The chapter is called "Rift".',
            "这一章名为《Rift》。",
        ),
        (
            'The chapter is called "The Rift".',
            "这一章名为《The Rift》。",
        ),
        # Lowercase prose sentences wrapped in 《》 stay reviewed.
        (
            'She whispered, "We must seal the Rift now."',
            "她低声说《We must seal the Rift now》。",
        ),
        # A title carrying another game marker or another official term stays reviewed.
        (
            'The trailer "Black Shores: Ash of Rift" premiered.',
            "预告片《Black Shores: Ash of Rift》首播。",
        ),
        (
            'The chronicle "Lantern and Silent Rift" premiered.',
            "编年史《Lantern and Silent Rift》首播。",
        ),
    )
    translator, _calls = _translator(
        tmp_path, (rift, lantern), ("unused",), name="work-title-reject.db"
    )
    for source, draft in cases:
        locked = translator._lock_terms_with_references(
            source,
            to_chinese=True,
            allow_plural_inflection=True,
            allow_nfkc_spelling=True,
        )
        expected = _offered_expected_terms(source, locked.references)
        defects = translator._deterministic_translation_defects(
            source, draft, to_chinese=True, expected_terms=expected
        )
        assert any(
            d.rule_id == "preferred_reference" and "Rift" in d.message
            for d in defects
        ), (source, draft, defects)

    # A known full official name or an internal official name offered only by
    # KB must never be skipped even when kept verbatim inside 《》 (including
    # CRLF inputs whose spans map into the LF review view).
    full_source = 'The story "Ash Over Harbor, Rift" unlocked.'
    full_draft = "故事《Ash Over Harbor, Rift》已解锁。"
    locked = translator._lock_terms_with_references(
        full_source,
        to_chinese=True,
        allow_plural_inflection=True,
        allow_nfkc_spelling=True,
    )
    expected = _offered_expected_terms(full_source, locked.references)
    for offered_kb in (
        (
            _offered(
                full_source,
                "Ash Over Harbor, Rift",
                "港烬渊裂",
                tier="exact_surface",
                entity_id="story:ash_over_harbor_rift",
            ),
        ),
        (
            _offered(
                full_source,
                "Harbor",
                "港湾",
                tier="exact_alias",
                entity_id="place:harbor",
            ),
        ),
    ):
        kb_defects = translator._deterministic_translation_defects(
            full_source,
            full_draft,
            to_chinese=True,
            expected_terms=expected,
            offered_names=offered_kb,
        )
        assert [d.rule_id for d in kb_defects] == ["preferred_reference"]

    crlf_source = 'Intro line.\r\n\r\nThe story "Ash Over Harbor, Rift" unlocked.'
    crlf_draft = "引言行。\n\n故事《Ash Over Harbor, Rift》已解锁。"
    crlf_locked = translator._lock_terms_with_references(
        crlf_source,
        to_chinese=True,
        allow_plural_inflection=True,
        allow_nfkc_spelling=True,
    )
    crlf_expected = _offered_expected_terms(crlf_source, crlf_locked.references)
    crlf_defects = translator._deterministic_translation_defects(
        crlf_source,
        crlf_draft,
        to_chinese=True,
        expected_terms=crlf_expected,
        offered_names=(
            _offered(
                crlf_source,
                "Harbor",
                "港湾",
                tier="exact_alias",
                entity_id="place:harbor",
            ),
        ),
    )
    assert [d.rule_id for d in crlf_defects] == ["preferred_reference"]


def test_verbatim_book_title_exemption_stays_per_position_and_preserves_hard_defects(
    tmp_path,
):
    rift = _record("渊裂", "Rift", category="core_term")

    # Another occurrence of the same term outside the preserved title still
    # triggers soft review and gets repaired.
    mixed_source = (
        'The soundtrack opens with "Ash Over Harbor, Rift".\n\n'
        "Later, the Rift reshapes the valley."
    )
    mixed_draft = (
        "原声带以《Ash Over Harbor, Rift》开场。\n\n"
        "后来，裂痕重塑了山谷。"
    )
    mixed_retry = (
        "原声带以《Ash Over Harbor, Rift》开场。\n\n"
        "后来，渊裂重塑了山谷。"
    )
    translator, calls = _translator(
        tmp_path, (rift,), (mixed_draft, mixed_retry), name="work-title-other-pos.db"
    )
    assert _translate(translator, mixed_source) == mixed_retry
    assert len(calls) == 2

    # Required obligation is never exempted even inside a verbatim 《》 title.
    req_source = 'The soundtrack opens with "Ash Over Harbor, Rift".'
    req_draft = "原声带以《Ash Over Harbor, Rift》开场。"
    req_start = req_source.index("Rift")
    req_expected = (
        _offered_expected_terms(
            req_source,
            (
                TermReference(
                    source="Rift",
                    zh="渊裂",
                    en="Rift",
                    category="core_term",
                    occurrences=(TermOccurrence(req_start, req_start + 4, "Rift"),),
                    reason="explicit",
                ),
            ),
        )
    )
    req_defects = translator._deterministic_translation_defects(
        req_source, req_draft, to_chinese=True, expected_terms=req_expected
    )
    assert [d.rule_id for d in req_defects] == ["missing_term"]

    # Hard Layer-1 defects (missing numbers) beside a preserved title stay active.
    num_source = 'The soundtrack "Ash Over Harbor, Rift" sold 42,000 copies.'
    num_draft = "原声带《Ash Over Harbor, Rift》销量极佳。"
    num_retry = "原声带《Ash Over Harbor, Rift》售出42,000份。"
    translator, calls = _translator(
        tmp_path, (rift,), (num_draft, num_retry), name="work-title-hard-defect.db"
    )
    assert _translate(translator, num_source) == num_retry
    assert len(calls) == 2

    # Misaligned clauses, cross-paragraph drift with equal total clause counts,
    # and mismatched counts fail closed (still trigger review).
    misaligned_cases = (
        (
            'Track one is "Ash Over Harbor, Rift". Track two is "Snow Over Cliff, Rift".',
            "第一首是“港烬裂痕”。第二首是《Ash Over Harbor, Rift》。",
        ),
        (
            'Intro. The song is "Ash Over Harbor, Rift".\n\nCredits.',
            "这是简介。\n\n歌曲是《Ash Over Harbor, Rift》。以下是演职员表。",
        ),
        (
            'Both "Ash Over Harbor, Rift" and "Ash Over Harbor, Rift" appear.',
            "《Ash Over Harbor, Rift》和“港烬裂痕”都出现了。",
        ),
    )
    for source, draft in misaligned_cases:
        locked = translator._lock_terms_with_references(
            source,
            to_chinese=True,
            allow_plural_inflection=True,
            allow_nfkc_spelling=True,
        )
        expected = _offered_expected_terms(source, locked.references)
        defects = translator._deterministic_translation_defects(
            source, draft, to_chinese=True, expected_terms=expected
        )
        assert any(d.rule_id == "preferred_reference" for d in defects), (
            source,
            draft,
            defects,
        )


def test_multiple_missing_paragraphs_still_repair_a_lost_number(tmp_path):
    source = "Start.\n\nCollect 27 stones.\n\nFinish."
    retry = "开始。\n\n收集27块石头。\n\n结束。"
    translator, calls = _translator(tmp_path, (), ("开始。", retry))
    assert _translate(translator, source) == retry
    assert len(calls) == 2
    assert "number_missing" in calls[1]["messages"][0]["content"]
