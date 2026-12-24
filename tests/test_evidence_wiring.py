"""Permanent wiring tests for the unified evidence ledger and compact cards.

These pin the Wave 2 evidence invariants: single-assembly ledger and final KB
render result shared by prompt bytes, ``prompt_references``, ``kb_revision``
and post-verify; obligation grading that keeps optional evidence out of
post-verify repair and keeps preferred review out of forced mixed repairs;
mixed-script source-relative compact KB budget; and S1 ``tag_binding`` entering
the existing bounded repair loop only with confirmed unambiguous name pairs.
"""

from __future__ import annotations

import asyncio
import dataclasses
import re
from pathlib import Path

import pytest

from tests._product_test_helpers import ScriptedLlm, enable_llm_env
from tests.conftest import make_terms_db
from wuwaterm.domain_knowledge import (
    DomainKnowledgeCandidate,
    StructuredEntityFact,
    compact_domain_knowledge_char_cap,
    domain_knowledge_prompt_token_budget,
    estimate_prompt_tokens,
    prepare_prompt_domain_knowledge_candidates,
)
from wuwaterm.evidence import (
    CanonicalSourceView,
    EvidenceLedger,
    EvidenceMention,
    SenseCandidate,
)
from wuwaterm.knowledge_runtime import DomainKnowledgeCandidatesResult
from wuwaterm.models import TermRecord
from wuwaterm.sentence import SentenceTranslator, _offered_expected_terms
from wuwaterm.structural_checks import check_tag_binding
from wuwaterm.term_preparation import TermOccurrence, TermReference
from wuwaterm.translation_plan import (
    DOMAIN_KNOWLEDGE_HEADER,
    RequestPolicy,
    TranslationPlan,
    _find_surface_span,
    _format_selected_domain_knowledge_block,
    build_translation_prompt,
    build_translation_request_spec,
    render_compact_domain_knowledge,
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


def _kb_candidate(
    source: str,
    surface: str,
    zh: str,
    entity_type: str,
    *,
    entity_id: str | None = None,
    gloss: str = "冰属性 | Ice element",
) -> DomainKnowledgeCandidate:
    start = source.index(surface)
    return DomainKnowledgeCandidate(
        entity_id=entity_id or f"{entity_type}:1",
        source_surface=surface,
        zh=zh,
        en=surface,
        entity_type=entity_type,
        trust_tier="official_authoritative",
        retrieval_channel="lexical_alias",
        score=0.9,
        context_gloss=gloss,
        matched_source_spans=((start, start + len(surface)),),
        evidence_tier="exact_surface",
    )


def _ledger_with_mention(
    source: str,
    surface: str,
    *,
    en: str,
    obligation: str,
    reason: str = "contextual",
    mention_id_suffix: str = "",
    second_en: str | None = None,
) -> EvidenceLedger:
    view = CanonicalSourceView.from_source(source)
    start = source.index(surface)
    span = (start, start + len(surface))

    def _mention(index: int, target_en: str) -> EvidenceMention:
        sense = SenseCandidate(
            entity_id=f"dictionary:resonator:{surface}:{index}",
            entity_type="resonator",
            field_role="resonator",
            zh_hans="今汐",
            zh_hant="今汐",
            en=target_en,
        )
        return EvidenceMention(
            mention_id=(
                f"dictionary_reference:{reason or 'explicit'}:"
                f"{index:04d}:{start}:{start + len(surface)}{mention_id_suffix}"
            ),
            span=span,
            surface=source[start : start + len(surface)],
            script="zh-Hans" if any("\u3400" <= ch <= "\u9fff" for ch in surface) else "en",
            candidates=(sense,),
            linked_sense=sense,
            decision="linked",
            decided_by="exact_official",
            obligation=obligation,  # type: ignore[arg-type]
        )

    mentions = [_mention(0, en)]
    if second_en is not None:
        mentions.append(_mention(1, second_en))
    return EvidenceLedger(source_view=view, mentions=tuple(mentions))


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

    # Rebuilding a plan that already carries the assembly result executes no
    # second admission pass and keeps the same prompt references.
    with_ledger = dataclasses.replace(
        plan,
        evidence_ledger=ledger,
        domain_knowledge_render=built.domain_knowledge_render,
    )
    rebuilt = build_translation_prompt(with_ledger)
    assert calls == 1
    assert rebuilt.rendered_references == built.rendered_references

    system = built.messages[0]["content"]
    records = built.rendered_references.items
    admitted = [
        mention
        for mention in ledger.prompt_mentions()
        if not mention.mention_id.startswith("ambiguous:")
    ]
    assert len(admitted) == len(records)
    assert len([r for r in records if r.kind == "locked_term"]) == 1
    assert len([r for r in records if r.kind == "dictionary_reference"]) == 3
    assert len([r for r in records if r.kind == "domain_knowledge"]) == 1
    assert [
        (m.surface, m.linked_sense.zh_hans)
        for m in admitted
        if m.mention_id.startswith("dictionary_reference:")
    ] == [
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
    assert built.domain_knowledge_render is not None
    assert built.domain_knowledge_render.references == (kb_record,)
    spec = build_translation_request_spec(with_ledger, policy=RequestPolicy(), model="m")
    assert spec.rendered_prompt_references == built.rendered_references


def _english_source_with_terms(length: int = 1500) -> str:
    prefix = "TermA TermB "
    return prefix + "a" * (length - len(prefix))


def test_budget_trimmed_kb_render_matches_prompt_and_references_one_to_one() -> None:
    source = _english_source_with_terms(1500)
    budget = domain_knowledge_prompt_token_budget(source)
    assert budget == 56
    candidate_a = _kb_candidate(
        source, "TermA", "甲" * 28, "element", entity_id="element:a", gloss=""
    )
    candidate_b = _kb_candidate(
        source, "TermB", "乙" * 28, "element", entity_id="element:b", gloss=""
    )

    partial_plan = TranslationPlan(
        source_text=source,
        prepared_text=source,
        locked_text=source,
        locks=(),
        references=(),
        to_chinese=True,
        domain_knowledge_candidates=(candidate_a, candidate_b),
        knowledge_revision="a" * 64,
    )
    partial_built = build_translation_prompt(partial_plan)
    render = partial_built.domain_knowledge_render
    assert render is not None and partial_built.evidence_ledger is not None
    # The second Chinese row would exceed 15% of the English source's tokens;
    # only the first line, candidate and reference survive together.
    assert len(render.lines) == 1
    assert [c.entity_id for c in render.selected_candidates] == ["element:a"]
    assert len(render.references) == 1
    assert estimate_prompt_tokens(render.body) <= budget
    kb_items = [i for i in partial_built.rendered_references.items if i.kind == "domain_knowledge"]
    assert kb_items == list(render.references)
    system = partial_built.messages[0]["content"]
    assert DOMAIN_KNOWLEDGE_HEADER in system
    assert "TermA=" in system and "TermB=" not in system
    assert partial_built.rendered_references.knowledge_revision == "a" * 64
    ledger_kb = [
        m
        for m in partial_built.evidence_ledger.prompt_mentions()
        if m.mention_id.startswith("domain_knowledge:")
    ]
    assert [m.surface for m in ledger_kb] == ["TermA"]

    # Every KB row is too expensive for the same budget: prompt, references,
    # ledger evidence and kb_revision all drop the KB together.
    candidate_a_big = _kb_candidate(
        source, "TermA", "甲" * 60, "element", entity_id="element:a-big", gloss=""
    )
    candidate_b_big = _kb_candidate(
        source, "TermB", "乙" * 60, "element", entity_id="element:b-big", gloss=""
    )
    dropped_plan = dataclasses.replace(
        partial_plan, domain_knowledge_candidates=(candidate_a_big, candidate_b_big)
    )
    dropped_built = build_translation_prompt(dropped_plan)
    dropped_render = dropped_built.domain_knowledge_render
    assert dropped_render is not None and dropped_built.evidence_ledger is not None
    assert dropped_render.selected_candidates == ()
    assert dropped_render.lines == () and dropped_render.references == ()
    assert dropped_render.block == ""
    assert DOMAIN_KNOWLEDGE_HEADER not in dropped_built.messages[0]["content"]
    assert not any(
        item.kind == "domain_knowledge" for item in dropped_built.rendered_references.items
    )
    assert dropped_built.rendered_references.knowledge_revision is None
    assert not any(
        mention.mention_id.startswith("domain_knowledge:")
        for mention in dropped_built.evidence_ledger.prompt_mentions()
    )


@pytest.mark.parametrize("source_len", [1500, 4000])
def test_compact_knowledge_block_stays_within_mixed_token_budget(source_len: int) -> None:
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
    assert estimate_prompt_tokens(body) <= domain_knowledge_prompt_token_budget(source)
    assert len(body) <= compact_domain_knowledge_char_cap(source)
    assert len(body.splitlines()) >= 1
    assert all("=" in line for line in body.splitlines())


def _motorbike_candidates(
    source: str, alias_spans: tuple[tuple[int, int], ...]
) -> tuple[DomainKnowledgeCandidate, DomainKnowledgeCandidate]:
    complete_start = source.index("科考摩托")
    weak_alias = DomainKnowledgeCandidate(
        entity_id="echo_skill:280002",
        source_surface="摩托",
        zh="燎照之骑",
        en="Inferno Rider",
        entity_type="echo_skill",
        trust_tier="community_curated",
        retrieval_channel="lexical_alias",
        score=0.99,
        context_gloss="gloss!",
        matched_source_spans=alias_spans,
        evidence_tier="exact_alias",
        requires_domain_context=True,
    )
    complete = DomainKnowledgeCandidate(
        entity_id="loading_tip:201107",
        source_surface="科考摩托",
        zh="科考摩托",
        en="Expedition Motorbike",
        entity_type="lore_tip",
        trust_tier="official_authoritative",
        retrieval_channel="lexical_alias",
        score=0.95,
        matched_source_spans=((complete_start, complete_start + 4),),
        evidence_tier="exact_surface",
    )
    return weak_alias, complete


def _kb_plan(
    source: str,
    candidates: tuple[DomainKnowledgeCandidate, ...],
    *,
    to_chinese: bool = False,
) -> TranslationPlan:
    return TranslationPlan(
        source_text=source,
        prepared_text=source,
        locked_text=source,
        locks=(),
        references=(),
        to_chinese=to_chinese,
        domain_knowledge_candidates=candidates,
    )


def test_prompt_admission_drops_alias_covered_by_complete_official_pair() -> None:
    source = "漂泊者驾驶科考摩托。"
    covered_start = source.index("摩托")
    weak_alias, complete = _motorbike_candidates(
        source, ((covered_start, covered_start + 2),)
    )
    selected = prepare_prompt_domain_knowledge_candidates(
        source, (weak_alias, complete)
    )
    assert [candidate.entity_id for candidate in selected] == ["loading_tip:201107"]
    render = render_compact_domain_knowledge(
        selected, to_chinese=False, source_text=source
    )
    assert "科考摩托=Expedition Motorbike" in render.body
    assert "摩托=Inferno Rider" not in render.body
    assert len(render.lines) == len(render.references) == 1


def test_prompt_evidence_keeps_only_uncovered_alias_occurrence() -> None:
    source = "漂泊者驾驶科考摩托，后来换成摩托。"
    covered_start = source.index("摩托")
    independent_start = source.index("摩托", covered_start + 2)
    weak_alias, complete = _motorbike_candidates(
        source,
        (
            (covered_start, covered_start + 2),
            (independent_start, independent_start + 2),
        ),
    )
    selected = prepare_prompt_domain_knowledge_candidates(
        source, (weak_alias, complete)
    )
    by_id = {candidate.entity_id: candidate for candidate in selected}
    assert by_id["echo_skill:280002"].matched_source_spans == (
        (independent_start, independent_start + 2),
    )

    built = build_translation_prompt(_kb_plan(source, (weak_alias, complete)))
    render = built.domain_knowledge_render
    assert render is not None and built.evidence_ledger is not None
    assert "科考摩托=Expedition Motorbike" in built.messages[0]["content"]
    assert "摩托=Inferno Rider" in built.messages[0]["content"]
    weak_mentions = [
        mention
        for mention in built.evidence_ledger.prompt_mentions()
        if mention.mention_id.startswith("domain_knowledge:")
        and mention.surface == "摩托"
    ]
    assert [m.span for m in weak_mentions] == [
        (independent_start, independent_start + 2)
    ]


def test_prompt_context_gate_filters_before_render_and_ledger() -> None:
    source = "Resonator.\n\nSpeed and Counter are skills."

    def candidate(entity_id: str, surface: str, zh: str) -> DomainKnowledgeCandidate:
        start = source.index(surface)
        return DomainKnowledgeCandidate(
            entity_id=entity_id,
            source_surface=surface,
            zh=zh,
            en=surface,
            entity_type="term",
            trust_tier="official_authoritative",
            retrieval_channel="lexical_alias",
            score=0.9,
            matched_source_spans=((start, start + len(surface)),),
            evidence_tier="exact_alias",
            requires_domain_context=True,
        )
    speed = candidate("term:853702", "Speed", "迅捷")
    counter = candidate("term:853704", "Counter", "反伤")
    built = build_translation_prompt(
        _kb_plan(source, (speed, counter), to_chinese=True)
    )
    render = built.domain_knowledge_render
    assert render is not None and built.evidence_ledger is not None
    assert render.selected_candidates == ()
    assert render.block == ""
    assert not any(
        mention.mention_id.startswith("domain_knowledge:")
        for mention in built.evidence_ledger.prompt_mentions()
    )


def test_prompt_context_gate_uses_weak_and_strong_reference_positions() -> None:
    def counter_candidate(source: str) -> DomainKnowledgeCandidate:
        start = source.index("Counter")
        return DomainKnowledgeCandidate(
            entity_id="term:853704",
            source_surface="Counter",
            zh="反伤",
            en="Counter",
            entity_type="term",
            trust_tier="official_authoritative",
            retrieval_channel="lexical_alias",
            score=0.9,
            matched_source_spans=((start, start + len("Counter")),),
            evidence_tier="exact_alias",
            requires_domain_context=True,
        )

    cases = (
        ("Guard. Speed and Counter are skills.", "Guard", "哨兵", "Guard", "speaker", "contextual", "admitted", []),
        ("Guard.\n\nThe bodyguard checks Speed.", "Guard", "哨兵", "Guard", "speaker", "contextual", "admitted", []),
        ("Limbus Company: Overclocking. Counter is a skill.", "Overclocking", "超频", "Overclocking", "core_term", "soft_reference", "admitted", []),
        ("In Genshin Impact, Electro boosts Speed.", "Electro", "导电", "Electro", "core_term", "soft_reference", "admitted", []),
        ("In Genshin Impact, Electro boosts Speed.", "Electro", "导电", "Electro", "core_term", "contextual", "admitted", []),
        ("Waveplate. Counter is a skill.", "Waveplate", "结晶波片", "Waveplate", "core_term", "contextual", "admitted", []),
        ("Speed. Counter is a skill.", "Speed", "迅捷", "Speed", "core_term", "contextual", "admitted", []),
        ("Discord boosts Counter.", "Discord", "异响空灵", "Discord", "weapon", "soft_reference", "admitted", []),
        ("Ages of Harvest.\n\nCounter is a skill.", "Ages of Harvest", "时和岁稔", "Ages of Harvest", "weapon", "soft_reference", "admitted", []),
        ("Ages of Harvest boosts Counter.", "Ages of Harvest", "时和岁稔", "Ages of Harvest", "weapon", "soft_reference", "admitted", ["Counter"]),
        ("Jinhsi Voss uses Counter.", "Jinhsi", "今汐", "Jinhsi", "resonator", "contextual", "uncertain", []),
        ("Jinhsi. Counter is a skill.", "Jinhsi", "今汐", "Jinhsi", "resonator", "contextual", "admitted", ["Counter"]),
    )
    for source, surface, zh, en, category, reason, position, expected in cases:
        occurrence = dataclasses.replace(
            _occurrence(source, surface), position=position
        )
        reference = TermReference(
            source=surface,
            zh=zh,
            en=en,
            category=category,
            occurrences=(occurrence,),
            reason=reason,
        )
        candidates: list[DomainKnowledgeCandidate] = []
        if "Speed" in source and surface != "Speed":
            speed_start = source.index("Speed")
            candidates.append(
                DomainKnowledgeCandidate(
                    entity_id="term:853702",
                    source_surface="Speed",
                    zh="迅捷",
                    en="Speed",
                    entity_type="term",
                    trust_tier="official_authoritative",
                    retrieval_channel="lexical_alias",
                    score=0.9,
                    matched_source_spans=((speed_start, speed_start + len("Speed")),),
                    evidence_tier="exact_alias",
                    requires_domain_context=True,
                )
            )
        if "Counter" in source:
            candidates.append(counter_candidate(source))
        plan = TranslationPlan(
            source_text=source,
            prepared_text=source,
            locked_text=source,
            locks=(),
            references=(reference,),
            to_chinese=True,
            domain_knowledge_candidates=tuple(candidates),
        )
        built = build_translation_prompt(plan)
        render = built.domain_knowledge_render
        assert render is not None
        assert [item.source_surface for item in render.selected_candidates] == expected, source

    # Plain requests without explicit context keep single-newline line boundaries
    # (matching term_preparation), while explicit TranslationContext keeps single
    # line breaks inside one paragraph.
    from wuwaterm.application import TranslationContext

    newline_source = "Wuthering Waves\nDevelopment\nThe director spoke."
    dev_start = newline_source.index("Development")
    dev_cand = DomainKnowledgeCandidate(
        entity_id="official_phrase:天工:development",
        source_surface="Development",
        zh="天工",
        en="development",
        entity_type="official_phrase",
        trust_tier="official_authoritative",
        retrieval_channel="lexical_alias",
        score=-1.0,
        matched_source_spans=((dev_start, dev_start + len("Development")),),
        evidence_tier="exact_surface",
        requires_domain_context=True,
    )
    plain_nl = build_translation_prompt(
        _kb_plan(newline_source, (dev_cand,), to_chinese=True)
    )
    assert plain_nl.domain_knowledge_render is not None
    assert plain_nl.domain_knowledge_render.selected_candidates == ()

    ctx_source = "Wuthering Waves:\nCounter is a skill."
    ctx_built = build_translation_prompt(
        TranslationPlan(
            source_text=ctx_source,
            prepared_text=ctx_source,
            locked_text=ctx_source,
            locks=(),
            references=(),
            to_chinese=True,
            context=TranslationContext(),
            domain_knowledge_candidates=(counter_candidate(ctx_source),),
        )
    )
    assert ctx_built.domain_knowledge_render is not None
    assert [
        item.source_surface
        for item in ctx_built.domain_knowledge_render.selected_candidates
    ] == ["Counter"]

    # An unconfirmed/uncertain scoped reference in paragraph 2 must not mask
    # that paragraph's Counter occurrence via the global collision set.
    uncertain_cover_source = (
        "Wuthering Waves: Counter deals damage.\n\nThe shop has a Counter Display."
    )
    uncertain_display_occ = dataclasses.replace(
        _occurrence(uncertain_cover_source, "Counter Display"),
        position="uncertain",
    )
    uncertain_display_ref = TermReference(
        source="Counter Display",
        zh="反伤显示",
        en="Counter Display",
        category="resonator",
        occurrences=(uncertain_display_occ,),
        reason="contextual",
    )
    uncertain_cover_built = build_translation_prompt(
        TranslationPlan(
            source_text=uncertain_cover_source,
            prepared_text=uncertain_cover_source,
            locked_text=uncertain_cover_source,
            locks=(),
            references=(uncertain_display_ref,),
            to_chinese=True,
            domain_knowledge_candidates=(counter_candidate(uncertain_cover_source),),
        )
    )
    assert uncertain_cover_built.domain_knowledge_render is not None
    assert uncertain_cover_built.domain_knowledge_render.selected_candidates == ()

    # Gloss-grounded descriptive alias (Bell Turtle) renders for itself beside
    # same-paragraph game context without authorizing other context-gated terms.
    ns18_source = (
        "Should my sub-DPS hold Heron while the healer runs Bell Turtle for damage reduction?"
    )
    heron_start = ns18_source.index("Heron")
    turtle_start = ns18_source.index("Bell Turtle")
    heron_item = DomainKnowledgeCandidate(
        entity_id="monster:330000030",
        source_surface="Heron",
        zh="无常凶鹭",
        en="Impermanence Heron",
        entity_type="monster",
        trust_tier="community_curated",
        retrieval_channel="lexical_alias",
        score=0.9,
        context_gloss="Impermanence Heron attacks enemies.",
        matched_source_spans=((heron_start, heron_start + len("Heron")),),
        evidence_tier="exact_alias",
        requires_domain_context=True,
    )
    turtle_item = DomainKnowledgeCandidate(
        entity_id="monster:340000020",
        source_surface="Bell Turtle",
        zh="鸣钟之龟",
        en="Bell-Borne Geochelone",
        entity_type="monster",
        trust_tier="community_curated",
        retrieval_channel="lexical_alias",
        score=0.9,
        context_gloss=(
            "A torpid snapping turtle in the frozen lake, carrying an ancient bell on its back."
        ),
        matched_source_spans=((turtle_start, turtle_start + len("Bell Turtle")),),
        evidence_tier="exact_alias",
        requires_domain_context=True,
    )
    ns18_built = build_translation_prompt(
        _kb_plan(ns18_source, (heron_item, turtle_item), to_chinese=True)
    )
    assert ns18_built.domain_knowledge_render is not None
    assert ns18_built.evidence_ledger is not None
    assert [
        item.entity_id
        for item in ns18_built.domain_knowledge_render.selected_candidates
    ] == ["monster:340000020"]
    assert "Bell Turtle=鸣钟之龟" in ns18_built.domain_knowledge_render.body
    assert "Heron=" not in ns18_built.domain_knowledge_render.body
    assert [
        mention.surface
        for mention in ns18_built.evidence_ledger.prompt_mentions()
        if mention.mention_id.startswith("domain_knowledge:")
    ] == ["Bell Turtle"]


def test_kb_ledger_resolves_full_surface_span_from_truncated_probe_fragment() -> None:
    source = "甲" * 112 + "科考摩托"
    full_start = source.index("科考摩托")
    for spans in (
        ((full_start, full_start + 3), (full_start, full_start + 4)),
        ((full_start, full_start + 3),),
    ):
        candidate = DomainKnowledgeCandidate(
            entity_id="loading_tip:201107",
            source_surface="科考摩托",
            zh="科考摩托",
            en="Expedition Motorbike",
            entity_type="loading_tip",
            trust_tier="official_authoritative",
            retrieval_channel="lexical_alias",
            score=0.95,
            matched_source_spans=spans,
            evidence_tier="exact_surface",
        )
        built = build_translation_prompt(_kb_plan(source, (candidate,)))
        assert built.evidence_ledger is not None
        kb_mentions = [
            mention
            for mention in built.evidence_ledger.prompt_mentions()
            if mention.mention_id.startswith("domain_knowledge:")
        ]
        assert [mention.span for mention in kb_mentions] == [
            (full_start, full_start + 4)
        ]
        assert kb_mentions[0].surface == "科考摩托"


def test_compact_kb_budget_reserves_complete_pair_before_optional_gloss() -> None:
    # Minimal synthetic 39-token counterexample: the earlier surface's long
    # optional gloss used to render first and evict the later complete pair.
    source = "源" * 260
    assert domain_knowledge_prompt_token_budget(source) == 39
    early = DomainKnowledgeCandidate(
        entity_id="term:a",
        source_surface="TermA",
        zh="甲",
        en="TermA",
        entity_type="term",
        trust_tier="official_authoritative",
        retrieval_channel="lexical_alias",
        score=0.99,
        context_gloss="释义" * 8,
        evidence_tier="exact_surface",
        requires_domain_context=True,
    )
    later = DomainKnowledgeCandidate(
        entity_id="element:b",
        source_surface="TermB",
        zh="乙" * 30,
        en="TermB",
        entity_type="element",
        trust_tier="official_authoritative",
        retrieval_channel="lexical_alias",
        score=0.90,
        evidence_tier="exact_surface",
    )
    render = render_compact_domain_knowledge(
        (early, later), to_chinese=True, source_text=source
    )
    assert "TermB=" + "乙" * 30 in render.body
    assert "释义" * 8 not in render.body
    assert "[term]" in render.body
    assert [c.entity_id for c in render.selected_candidates] == ["term:a", "element:b"]
    assert estimate_prompt_tokens(render.body) <= 39


def test_translation_prompt_render_budget_keeps_late_complete_pair() -> None:
    # The upstream scalar cap admits both candidates; the render token budget
    # must still keep both base pairs before keeping the earlier long gloss.
    source = "TermA TermB " + "源" * 258
    assert domain_knowledge_prompt_token_budget(source) == 39
    early = DomainKnowledgeCandidate(
        entity_id="term:a",
        source_surface="TermA",
        zh="甲",
        en="TermA",
        entity_type="term",
        trust_tier="official_authoritative",
        retrieval_channel="lexical_alias",
        score=0.99,
        context_gloss="释义" * 8,
        matched_source_spans=((0, 5),),
        evidence_tier="exact_surface",
        requires_domain_context=True,
    )
    later = DomainKnowledgeCandidate(
        entity_id="element:b",
        source_surface="TermB",
        zh="乙" * 30,
        en="TermB",
        entity_type="element",
        trust_tier="official_authoritative",
        retrieval_channel="lexical_alias",
        score=0.90,
        matched_source_spans=((6, 11),),
        evidence_tier="exact_surface",
    )
    built = build_translation_prompt(
        _kb_plan(source, (early, later), to_chinese=True)
    )
    render = built.domain_knowledge_render
    assert render is not None
    assert [c.entity_id for c in render.selected_candidates] == [
        "term:a",
        "element:b",
    ]
    system = built.messages[0]["content"]
    assert "TermA=甲" in system
    assert "TermB=" + "乙" * 30 in system
    assert "释义" * 8 not in render.body
    assert "[term]" in render.body
    assert estimate_prompt_tokens(render.body) <= 39

    weak_later = dataclasses.replace(
        later, evidence_tier="exact_alias", trust_tier="community_curated"
    )
    # Without domain evidence a weak alias cannot authorize the
    # context-requiring earlier entry.
    weak_only_built = build_translation_prompt(
        _kb_plan(source, (early, weak_later), to_chinese=True)
    )
    weak_only_render = weak_only_built.domain_knowledge_render
    assert weak_only_render is not None
    assert "term:a" not in {
        candidate.entity_id for candidate in weak_only_render.selected_candidates
    }

    # With local game context the same two candidates still exercise render
    # priority: the weak later alias is not protected and loses to the gloss.
    marked_source = "TermA TermB " + "源" * 256 + " 鸣潮"
    assert domain_knowledge_prompt_token_budget(marked_source) == 39
    weak_built = build_translation_prompt(
        _kb_plan(marked_source, (early, weak_later), to_chinese=True)
    )
    weak_render = weak_built.domain_knowledge_render
    assert weak_render is not None and weak_built.evidence_ledger is not None
    assert [c.entity_id for c in weak_render.selected_candidates] == ["term:a"]
    weak_system = weak_built.messages[0]["content"]
    assert "TermA=甲" in weak_system
    assert "TermB=" not in weak_system
    assert "释义" * 8 in weak_render.body
    weak_mentions = [
        mention
        for mention in weak_built.evidence_ledger.prompt_mentions()
        if mention.mention_id.startswith("domain_knowledge:")
    ]
    assert len(weak_mentions) == 1
    assert weak_mentions[0].semantic_note == "释义" * 8


def test_translation_prompt_render_priority_does_not_add_shorter_weak_item() -> None:
    source = "TermA TermB TermC " + "源" * 256
    assert domain_knowledge_prompt_token_budget(source) == 39
    first = DomainKnowledgeCandidate(
        entity_id="term:a",
        source_surface="TermA",
        zh="甲",
        en="TermA",
        entity_type="term",
        trust_tier="official_authoritative",
        retrieval_channel="lexical_alias",
        score=0.99,
        context_gloss="释义" * 15,
        matched_source_spans=((0, 5),),
        evidence_tier="exact_surface",
        requires_domain_context=True,
    )
    complete = DomainKnowledgeCandidate(
        entity_id="element:b",
        source_surface="TermB",
        zh="译" * 20,
        en="TermB",
        entity_type="element",
        trust_tier="official_authoritative",
        retrieval_channel="lexical_alias",
        score=0.90,
        matched_source_spans=((6, 11),),
        evidence_tier="exact_surface",
    )
    weak = DomainKnowledgeCandidate(
        entity_id="echo_skill:weak",
        source_surface="TermC",
        zh="弱" * 6,
        en="TermC",
        entity_type="echo_skill",
        trust_tier="community_curated",
        retrieval_channel="lexical_alias",
        score=0.80,
        matched_source_spans=((12, 17),),
        evidence_tier="exact_alias",
    )
    built = build_translation_prompt(
        _kb_plan(source, (first, complete, weak), to_chinese=True)
    )
    render = built.domain_knowledge_render
    assert render is not None and built.evidence_ledger is not None
    assert [c.entity_id for c in render.selected_candidates] == [
        "term:a",
        "element:b",
    ]
    system = built.messages[0]["content"]
    assert "TermA=甲" in system
    assert "TermB=" + "译" * 20 in system
    assert "TermC=" not in system
    assert "释义" * 15 not in render.body
    assert estimate_prompt_tokens(render.body) <= 39
    kb_mentions = [
        mention
        for mention in built.evidence_ledger.prompt_mentions()
        if mention.mention_id.startswith("domain_knowledge:")
    ]
    assert {mention.linked_sense.entity_id for mention in kb_mentions if mention.linked_sense} == {
        "term:a",
        "element:b",
    }


def test_kb_reference_and_ledger_gloss_follow_rendered_text() -> None:
    long_source = "鸣潮 TermA " + "a" * 1492
    term_start = long_source.index("TermA")
    omitted = DomainKnowledgeCandidate(
        entity_id="term:omitted",
        source_surface="TermA",
        zh="甲",
        en="TermA",
        entity_type="term",
        trust_tier="official_authoritative",
        retrieval_channel="lexical_alias",
        score=0.9,
        context_gloss="很长的释义" * 20,
        matched_source_spans=((term_start, term_start + 5),),
        evidence_tier="exact_surface",
        requires_domain_context=True,
    )
    built = build_translation_prompt(
        _kb_plan(long_source, (omitted,), to_chinese=True)
    )
    render = built.domain_knowledge_render
    assert render is not None and built.evidence_ledger is not None
    assert "TermA=甲" in render.body
    assert "很长的释义" not in render.body
    assert render.references and render.references[0].gloss is None
    kb_mentions = [
        mention
        for mention in built.evidence_ledger.prompt_mentions()
        if mention.mention_id.startswith("domain_knowledge:")
    ]
    assert kb_mentions and kb_mentions[0].semantic_note is None

    short_source = "鸣潮 Focus 在此。"
    focus_start = short_source.index("Focus")
    focus = DomainKnowledgeCandidate(
        entity_id="skill:focus",
        source_surface="Focus",
        zh="专注",
        en="Focus",
        entity_type="skill",
        trust_tier="official_authoritative",
        retrieval_channel="lexical_alias",
        score=0.9,
        context_gloss="集中注意 | Focus attention",
        matched_source_spans=((focus_start, focus_start + 5),),
        evidence_tier="exact_surface",
        requires_domain_context=True,
    )
    kept = build_translation_prompt(_kb_plan(short_source, (focus,), to_chinese=True))
    kept_render = kept.domain_knowledge_render
    assert kept_render is not None and kept.evidence_ledger is not None
    assert "Focus=专注" in kept_render.body
    assert "集中注意" in kept_render.body
    assert kept_render.references and kept_render.references[0].gloss == "集中注意"
    kept_mentions = [
        mention
        for mention in kept.evidence_ledger.prompt_mentions()
        if mention.mention_id.startswith("domain_knowledge:")
    ]
    assert kept_mentions and kept_mentions[0].semantic_note == "集中注意"


def test_long_source_scales_the_char_cap_and_shares_it_with_unlocked_kb_entities() -> None:
    # A short source keeps the documented 400-scalar ceiling exactly; a long
    # manuscript paragraph scales up to 800, and an explicit caller cap wins.
    assert compact_domain_knowledge_char_cap("x" * 1500) == 400
    assert compact_domain_knowledge_char_cap("x" * 1501) == 400
    assert compact_domain_knowledge_char_cap("x" * 4000) == 800
    assert compact_domain_knowledge_char_cap("x" * 10000) == 800
    assert compact_domain_knowledge_char_cap("x" * 100, max_chars=500) == 500

    names = ["漂泊者", "今汐", "椿", "守岸人", "长离", "珂莱塔"]
    filler = "鸣潮世界的旅途见闻与风土记录。" * 400
    source = ((" ".join(names) + " " + filler)[:3900] + " " + "科考摩托 " * 6)[:4000]
    motorbike = DomainKnowledgeCandidate(
        entity_id="loading_tip:201107",
        source_surface="科考摩托",
        zh="科考摩托",
        en="Expedition Motorbike",
        entity_type="loading_tip",
        trust_tier="official_authoritative",
        retrieval_channel="lexical_alias",
        score=0.95,
        evidence_tier="exact_surface",
        matched_source_spans=((source.index("科考摩托"), source.index("科考摩托") + 4),),
    )
    # Six anchored dossier lines are longer than the short-form ceiling, so the
    # old first-come render spent the whole budget on them and dropped the
    # official KB entity.
    facts = tuple(
        StructuredEntityFact(
            entity_id=f"resonator:{1000 + index}",
            surface=name,
            hint=f"pronoun: she/her {index} " + "x" * 40,
            anchored=True,
            priority=index % 3,
        )
        for index, name in enumerate(names)
    )
    render = render_compact_domain_knowledge(
        (motorbike,), to_chinese=False, source_text=source, structured_facts=facts
    )
    assert "科考摩托=Expedition Motorbike" in render.body
    assert [c.entity_id for c in render.selected_candidates] == ["loading_tip:201107"]
    assert render.background_facts
    assert len(render.body) <= 800
    assert estimate_prompt_tokens(render.body) <= domain_knowledge_prompt_token_budget(source)
    # Prompt lines, references, selected candidates and background facts stay 1:1.
    assert len(render.lines) == len(render.references)
    assert len(render.references) == len(render.background_facts) + len(
        render.selected_candidates
    )

    # The same scenario below the long-source threshold still locks at 400.
    short_source = (" ".join(names) + " 科考摩托 " + "a" * 1400)[:1500]
    short_render = render_compact_domain_knowledge(
        (
            DomainKnowledgeCandidate(
                entity_id="loading_tip:201107",
                source_surface="科考摩托",
                zh="科考摩托",
                en="Expedition Motorbike",
                entity_type="loading_tip",
                trust_tier="official_authoritative",
                retrieval_channel="lexical_alias",
                score=0.95,
                evidence_tier="exact_surface",
                matched_source_spans=((short_source.index("科考摩托"), short_source.index("科考摩托") + 4),),
            ),
        ),
        to_chinese=False,
        source_text=short_source,
        structured_facts=facts,
    )
    assert len(short_render.body) <= 400

    # Below 1500 chars, when anchored dossier + ordinary entity candidate both
    # fit, both render and type tags never evict a dossier or another base line.
    mid_source = (
        "长离谈及角。" + "坐在窗前谈论今天发生的事情，一直到太阳下山才出门。" * 10
    )[:150]
    changli_fact = StructuredEntityFact(
        entity_id="resonator:1205",
        surface="长离",
        hint="pronoun: she/her; ability: Eternal Blaze; outfit: Laurel Nymph",
        anchored=True,
    )
    jue_cand = DomainKnowledgeCandidate(
        entity_id="monster:jue",
        source_surface="角",
        zh="角",
        en="Jué",
        entity_type="monster",
        trust_tier="official_authoritative",
        retrieval_channel="lexical_alias",
        score=0.04,
        evidence_tier="exact_surface",
        matched_source_spans=((4, 5),),
    )
    mid_render = render_compact_domain_knowledge(
        (jue_cand,),
        to_chinese=False,
        source_text=mid_source,
        structured_facts=(changli_fact,),
    )
    assert mid_render.background_facts
    assert any(line.startswith("长离 — ") for line in mid_render.lines)
    assert any(line.startswith("角=Jué") for line in mid_render.lines)


def test_english_source_with_chinese_knowledge_block_respects_mixed_budget() -> None:
    source = "a" * 1500
    assert estimate_prompt_tokens(source) == 375
    assert domain_knowledge_prompt_token_budget(source) == 56
    one_hundred_cjk = DomainKnowledgeCandidate(
        entity_id="term:cjk",
        source_surface="EnglishSurface",
        zh="知" * 100,
        en="EnglishSurface",
        entity_type="term",
        trust_tier="official_authoritative",
        retrieval_channel="lexical_alias",
        score=1.0,
        evidence_tier="exact_surface",
    )
    rendered = _format_selected_domain_knowledge_block(
        (one_hundred_cjk,), to_chinese=True, source_text=source
    )
    assert rendered == ""
    body = ""
    assert estimate_prompt_tokens(body) <= 56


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
    assert domain_knowledge_prompt_token_budget(short) == 1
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
            domain_knowledge_render=plan.domain_knowledge_render,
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


def test_ambiguous_preferred_pairs_never_bind_tags(tmp_path: Path) -> None:
    source = "<b>今汐</b>来了。"
    target = "Jinhsi <b>到了</b>。"
    # The scenario would flag if the pair were passed through.
    assert check_tag_binding(source, target, entity_pairs=(("今汐", "Jinhsi"),))
    db_path = tmp_path / "terms.db"
    make_terms_db(db_path)
    translator = SentenceTranslator(db_path)
    try:
        ambiguous_reason_ledger = _ledger_with_mention(
            source,
            "今汐",
            en="Jinhsi",
            obligation="preferred",
            reason="ambiguous_alternative",
        )
        multi_sense_ledger = _ledger_with_mention(
            source,
            "今汐",
            en="Jinhsi",
            obligation="preferred",
            reason="contextual",
            second_en="Jinhsi Prime",
        )
        for ledger in (ambiguous_reason_ledger, multi_sense_ledger):
            defects = translator._deterministic_translation_defects(
                source,
                target,
                to_chinese=False,
                expected_terms=(),
                evidence_ledger=ledger,
            )
            assert not any(defect.rule_id == "tag_binding" for defect in defects)
    finally:
        translator.close_knowledge_reader()


def test_generic_plural_inside_a_name_is_guidance_only_at_that_position() -> None:
    source = "We saw Silver Bells. Claim Bells now. We buy Bells and Keys. Silver Bell."
    spans = [match.span() for match in re.finditer(r"\bBells?\b", source)]
    reference = TermReference(
        source="Bell",
        en="Bell",
        zh="钟",
        category="core_term",
        reason="soft_reference",
        occurrences=tuple(
            TermOccurrence(start, end, source[start:end]) for start, end in spans
        ),
    )
    evidence = tp.assemble_request_evidence(
        source_text=source, references=(reference,), to_chinese=True
    )
    assert [(m.span, m.obligation) for m in evidence.ledger.prompt_mentions()] == [
        (spans[0], "optional"),
        (spans[1], "preferred"),
        (spans[2], "preferred"),
        (spans[3], "preferred"),
    ]


def test_preferred_reference_is_not_forced_beside_hard_defects(tmp_path: Path) -> None:
    db_path = tmp_path / "terms.db"
    make_terms_db(db_path)
    translator = SentenceTranslator(db_path)
    try:
        mixed_source = "Jinhsi dealt %s damage."
        preferred_ledger = _ledger_with_mention(
            mixed_source,
            "Jinhsi",
            en="Jinhsi",
            obligation="preferred",
            reason="contextual",
        )
        mixed_defects = translator._deterministic_translation_defects(
            mixed_source,
            "她造成了伤害。",
            to_chinese=True,
            expected_terms=(),
            evidence_ledger=preferred_ledger,
        )
        assert [d.rule_id for d in mixed_defects] == ["placeholder_missing"]
        assert not any(
            d.rule_id in ("missing_term", "untranslated_term", "preferred_reference")
            for d in mixed_defects
        )

        # A preferred mention alone cannot start a corrective call.
        pure_source = "Jinhsi appears."
        pure_ledger = _ledger_with_mention(
            pure_source,
            "Jinhsi",
            en="Jinhsi",
            obligation="preferred",
            reason="contextual",
        )
        pure_defects = translator._deterministic_translation_defects(
            pure_source,
            "她出现了。",
            to_chinese=True,
            expected_terms=(),
            evidence_ledger=pure_ledger,
        )
        assert not pure_defects
    finally:
        translator.close_knowledge_reader()


def test_ascii_plural_lock_span_uses_whole_word_boundary() -> None:
    source = "Resonators stand."
    placeholder = "__WUWA_TERM_0123456789abcdef_0000__"
    span = _find_surface_span(source, ("Resonator", "Resonators"))
    assert span == (0, 10)
    view = CanonicalSourceView.from_source(source)
    assert view.slice_source(span) == "Resonators"
    plan = TranslationPlan(
        source_text=source,
        prepared_text=source,
        locked_text=f"{placeholder} stand.",
        locks=((placeholder, "共鸣者", "Resonator"),),
        references=(),
        to_chinese=True,
    )
    built = build_translation_prompt(plan)
    assert built.evidence_ledger is not None
    locks = [
        mention
        for mention in built.evidence_ledger.mentions
        if mention.mention_id.startswith("locked_term:")
    ]
    assert len(locks) == 1
    assert locks[0].span == (0, 10)
    assert locks[0].surface == "Resonators"
    assert built.evidence_ledger.source_view.slice_source(locks[0].span) == "Resonators"


def test_hard_defect_fix_is_accepted_even_when_preferred_reappears(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    enable_llm_env(monkeypatch)
    db_path = tmp_path / "terms.db"
    make_terms_db(
        db_path,
        records=(TermRecord("resonator", "fixture", "1", "1", "今汐", "Jinhsi"),),
    )
    llm = ScriptedLlm("她造成了伤害。", "她造成了%s点伤害。")
    translator = SentenceTranslator(db_path, llm_transport=llm.transport)

    async def run() -> str:
        try:
            return await translator.translate_async(
                "Jinhsi dealt %s damage.", to_chinese=True, propagate_errors=True
            )
        finally:
            await translator.aclose()

    result = asyncio.run(run())
    assert result == "她造成了%s点伤害。"
    assert llm.calls == 2
    assert "placeholder_missing" in llm.system(1)
