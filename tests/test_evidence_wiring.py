"""Permanent wiring tests for the unified evidence ledger and compact cards.

These pin the four architecture invariants of the Wave 2 evidence slice:
single-admission ledger projection shared by prompt rendering and
``prompt_references``, obligation grading that keeps optional evidence out of
post-verify term repair, the source-relative compact KB prompt budget, and S1
``tag_binding`` entering the existing bounded repair loop.
"""

from __future__ import annotations

import asyncio
import dataclasses
from pathlib import Path

import pytest

from tests._product_test_helpers import ScriptedLlm, enable_llm_env
from tests.conftest import make_terms_db
from wuwaterm.domain_knowledge import (
    DomainKnowledgeCandidate,
    domain_knowledge_prompt_char_budget,
    estimate_prompt_tokens,
)
from wuwaterm.knowledge_runtime import DomainKnowledgeCandidatesResult
from wuwaterm.models import TermRecord
from wuwaterm.sentence import SentenceTranslator, _offered_expected_terms
from wuwaterm.term_preparation import TermOccurrence, TermReference
from wuwaterm.translation_plan import (
    DOMAIN_KNOWLEDGE_HEADER,
    TranslationPlan,
    _format_selected_domain_knowledge_block,
    build_translation_prompt,
    build_translation_request_spec,
    RequestPolicy,
)
import wuwaterm.translation_plan as tp


def _occurrence(source: str, surface: str) -> TermOccurrence:
    start = source.index(surface)
    return TermOccurrence(
        start=start,
        end=start + len(surface),
        matched_text=surface,
        segment_index=0,
        model_start=start,
        model_end=start + len(surface),
    )


def _kb_candidate(source: str, surface: str, zh: str, entity_type: str) -> DomainKnowledgeCandidate:
    start = source.index(surface)
    return DomainKnowledgeCandidate(
        entity_id=f"{entity_type}:1",
        source_surface=surface,
        zh=zh,
        en=surface,
        entity_type=entity_type,
        trust_tier="official_authoritative",
        retrieval_channel="lexical_alias",
        score=0.9,
        context_gloss="冰属性 | Ice element",
        matched_source_spans=((start, start + len(surface)),),
        evidence_tier="exact_surface",
    )


def test_evidence_ledger_single_admission_and_prompt_references_one_to_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = "Jinhsi hears an echo and gives Astrite to Camellya under Glacio."
    lock_placeholder = "__WUWA_TERM_0123456789abcdef_0000__"
    locked_text = source.replace("Astrite", lock_placeholder)
    references = (
        TermReference(
            source="Jinhsi",
            zh="今汐",
            en="Jinhsi",
            category="resonator",
            occurrences=(_occurrence(source, "Jinhsi"),),
            reason="contextual",
        ),
        TermReference(
            source="Camellya",
            zh="椿",
            en="Camellya",
            category="resonator",
            occurrences=(_occurrence(source, "Camellya"),),
            reason="contextual",
        ),
        TermReference(
            source="echo",
            zh="声骸",
            en="Echo",
            category="echo",
            occurrences=(_occurrence(source, "echo"),),
            reason="soft_casing",
        ),
    )
    candidate = _kb_candidate(source, "Glacio", "冷凝", "element")
    plan = TranslationPlan(
        source_text=source,
        prepared_text=source,
        locked_text=locked_text,
        locks=((lock_placeholder, "星声", "Astrite"),),
        references=references,
        to_chinese=True,
        domain_knowledge_candidates=(candidate,),
    )

    calls = 0
    real_prepare = tp.prepare_prompt_domain_knowledge_candidates

    def counted_prepare(*args, **kwargs):
        nonlocal calls
        calls += 1
        return real_prepare(*args, **kwargs)

    monkeypatch.setattr(tp, "prepare_prompt_domain_knowledge_candidates", counted_prepare)

    built = build_translation_prompt(plan)
    assert calls == 1
    ledger = built.evidence_ledger
    assert ledger is not None
    assert ledger.required_post_verify_mentions() == tuple(
        mention
        for mention in ledger.mentions
        if mention.obligation == "required"
    )
    assert [m.obligation for m in ledger.required_post_verify_mentions()] == ["required"]
    assert all(
        m.obligation == "optional"
        for m in ledger.mentions
        if m.surface in {"echo", "Glacio"}
    )
    assert all(
        m.obligation == "preferred"
        for m in ledger.mentions
        if m.surface in {"Jinhsi", "Camellya"}
    )

    # Rebuilding a plan that already carries the ledger executes no second
    # admission pass and keeps the same prompt references.
    with_ledger = dataclasses.replace(plan, evidence_ledger=ledger)
    rebuilt = build_translation_prompt(with_ledger)
    assert calls == 1
    assert rebuilt.rendered_references == built.rendered_references

    system = built.messages[0]["content"]
    records = built.rendered_references.items
    ledger_entries = ledger.prompt_reference_entries()
    unambiguous_entries = [
        entry for entry in ledger_entries if not entry.mention_id.startswith("ambiguous:")
    ]
    assert len(unambiguous_entries) == len(records)
    assert len([r for r in records if r.kind == "locked_term"]) == 1
    assert len([r for r in records if r.kind == "dictionary_reference"]) == 3
    assert len([r for r in records if r.kind == "domain_knowledge"]) == 1
    assert [(e.source, e.zh_hans) for e in unambiguous_entries if e.mention_id.startswith("dictionary_reference:")] == [
        ("Jinhsi", "今汐"),
        ("Camellya", "椿"),
        ("echo", "声骸"),
    ]
    assert "Jinhsi = 今汐" in system
    assert "Camellya = 椿" in system
    assert "echo = 声骸" in system
    assert "Glacio=冷凝" in system
    assert f"{lock_placeholder} = 星声" in system
    kb_record = next(r for r in records if r.kind == "domain_knowledge")
    assert (kb_record.source, kb_record.zh, kb_record.en) == ("Glacio", "冷凝", "Glacio")
    assert kb_record.entity_id == "element:1" and kb_record.trust_tier == "official_authoritative"
    # The ledger-derived request spec carries the same evidence ledger and
    # rendered reference projection without changing request identity logic.
    spec = build_translation_request_spec(with_ledger, policy=RequestPolicy(), model="m")
    assert spec.rendered_prompt_references == built.rendered_references


@pytest.mark.parametrize("source_len", [1500, 4000])
def test_compact_knowledge_block_stays_within_source_token_budget(source_len: int) -> None:
    source = ("源文内容 " * ((source_len + 4) // 5))[:source_len]
    candidates = tuple(
        DomainKnowledgeCandidate(
            entity_id=f"term:{index}",
            source_surface=f"词{index}",
            zh=f"译{index}",
            en=f"Term{index}",
            entity_type="term",
            trust_tier="official_authoritative",
            retrieval_channel="lexical_alias",
            score=1.0 - index * 0.01,
            context_gloss="很长的释义" * 20,
            evidence_tier="exact_surface",
        )
        for index in range(8)
    )
    rendered = _format_selected_domain_knowledge_block(
        candidates, to_chinese=True, source_text=source
    )
    assert rendered
    assert DOMAIN_KNOWLEDGE_HEADER in rendered
    body = rendered.split(DOMAIN_KNOWLEDGE_HEADER, 1)[1].strip()
    assert body
    budget = domain_knowledge_prompt_char_budget(source)
    assert len(body) <= budget
    assert estimate_prompt_tokens(body) <= 0.15 * estimate_prompt_tokens(source)
    assert len(body) <= 400
    # Several entries fit and each is one compact line.
    assert len(body.splitlines()) >= 1
    assert all("=" in line for line in body.splitlines())


def test_compact_knowledge_block_preserves_ambiguity_and_short_floor() -> None:
    source = "Forte 的作用"
    ambiguous = (
        DomainKnowledgeCandidate(
            entity_id="skill:1",
            source_surface="Forte",
            zh="共鸣能力",
            en="Forte",
            entity_type="skill",
            trust_tier="official_authoritative",
            retrieval_channel="lexical_alias",
            score=0.9,
            context_gloss="角色能力 | Character ability",
            evidence_tier="exact_surface",
        ),
        DomainKnowledgeCandidate(
            entity_id="term:2",
            source_surface="Forte",
            zh="旋律",
            en="Forte",
            entity_type="lore",
            trust_tier="official_derived",
            retrieval_channel="fts5_trigram",
            score=0.8,
            context_gloss="音乐旋律 | Musical melody",
            evidence_tier="exact_alias",
        ),
    )
    rendered = _format_selected_domain_knowledge_block(
        ambiguous, to_chinese=True, source_text=source
    )
    assert "Forte=共鸣能力 / 旋律 [skill/lore]" in rendered
    assert "共鸣能力" in rendered and "旋律" in rendered
    assert "[0]" not in rendered

    short = "短句。"
    candidate = DomainKnowledgeCandidate(
        entity_id="term:3",
        source_surface="短句",
        zh="短句译名",
        en="Short",
        entity_type="term",
        trust_tier="official_authoritative",
        retrieval_channel="lexical_alias",
        score=1.0,
        evidence_tier="exact_surface",
    )
    short_rendered = _format_selected_domain_knowledge_block(
        (candidate,), to_chinese=True, source_text=short
    )
    assert short_rendered
    assert domain_knowledge_prompt_char_budget(short) == 120
    short_body = short_rendered.split(DOMAIN_KNOWLEDGE_HEADER, 1)[1].strip()
    assert short_body and len(short_body) <= 120


def test_optional_soft_references_and_kb_candidates_never_trigger_missing_term(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = "The Resonator hears echoes in the ruins."
    db_path = tmp_path / "terms.db"
    make_terms_db(
        db_path,
        records=(TermRecord("echo", "fixture", "1", "1", "声骸", "Echo"),),
    )
    candidate = _kb_candidate(source, "ruins", "遗迹", "term")
    translator = SentenceTranslator(db_path)
    monkeypatch.setattr(
        translator,
        "retrieve_domain_knowledge_with_revision",
        lambda _text, *, locked, to_chinese, context=None, retrieval_mode=None: DomainKnowledgeCandidatesResult(
            candidates=(candidate,), knowledge_revision="a" * 64
        ),
    )
    try:
        _exact, plan = translator.plan_translation(source, to_chinese=True)
        assert plan is not None and plan.evidence_ledger is not None
        ledger = plan.evidence_ledger
        assert ledger.required_post_verify_mentions() == ()
        assert ledger.preferred_review_mentions() == ()
        assert {m.obligation for m in ledger.mentions} <= {"optional"}
        assert _offered_expected_terms(source, ledger=ledger) == ()
        draft = "共鸣者在废墟中听到回声。"
        defects = translator._deterministic_translation_defects(
            source,
            draft,
            to_chinese=True,
            expected_terms=(),
            evidence_ledger=ledger,
        )
        assert all(d.rule_id not in ("missing_term", "untranslated_term") for d in defects)
        assert defects == ()
    finally:
        translator.close_knowledge_reader()

    enable_llm_env(monkeypatch)
    llm = ScriptedLlm("共鸣者在废墟中听到回声。")
    wired = SentenceTranslator(db_path, llm_transport=llm.transport)
    monkeypatch.setattr(
        wired,
        "retrieve_domain_knowledge_with_revision",
        lambda _text, *, locked, to_chinese, context=None, retrieval_mode=None: DomainKnowledgeCandidatesResult(
            candidates=(candidate,), knowledge_revision="a" * 64
        ),
    )

    async def run() -> str:
        try:
            return await wired.translate_async(source, to_chinese=True)
        finally:
            await wired.aclose()

    result = asyncio.run(run())
    assert result == "共鸣者在废墟中听到回声。"
    # Neither the optional soft-casing reference nor the optional KB soft
    # candidate spends the bounded corrective call.
    assert llm.calls == 1


def test_tag_binding_defect_enters_the_bounded_repair_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    enable_llm_env(monkeypatch)
    db_path = tmp_path / "terms.db"
    make_terms_db(
        db_path,
        records=(TermRecord("resonator", "fixture", "1", "1", "共鸣者", "Resonator"),),
    )
    llm = ScriptedLlm(
        "5-Star <b>Resonator</b>",
        "<b>5-Star</b> Resonator",
    )
    translator = SentenceTranslator(db_path, llm_transport=llm.transport)

    baseline = translator._deterministic_translation_defects(
        "<b>5星</b>共鸣者",
        "5-Star <b>Resonator</b>",
        to_chinese=False,
        expected_terms=(),
    )
    assert any(defect.rule_id == "tag_binding" for defect in baseline)

    async def run() -> str:
        try:
            return await translator.translate_async(
                "<b>5星</b>共鸣者", to_chinese=False, propagate_errors=True
            )
        finally:
            await translator.aclose()

    assert asyncio.run(run()) == "<b>5-Star</b> Resonator"
    assert llm.calls == 2
    assert "tag_binding" in llm.system(1)
