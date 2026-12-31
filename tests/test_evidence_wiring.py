"""Wiring tests for the knowledge lines one request carries.

Knowledge candidates are admitted and rendered once, and that render is what the
prompt bytes, ``prompt_references`` and ``kb_revision`` all report. Also covers
the mixed-script source-relative compact KB budget.
"""

from __future__ import annotations

import dataclasses

import pytest

from wuwaterm.domain_knowledge import (
    DomainKnowledgeCandidate,
    StructuredEntityFact,
    evaluate_knowledge_admission,
    prepare_prompt_domain_knowledge_candidates,
)
from wuwaterm.term_preparation import TermOccurrence, TermReference
from wuwaterm.translation_plan import (
    RequestPolicy,
    TranslationPlan,
    find_surface_span,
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


def test_single_knowledge_admission_and_prompt_references_one_to_one(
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

    # Rebuilding a plan that already carries the render executes no second
    # admission pass and keeps the same prompt references.
    with_render = dataclasses.replace(
        plan, domain_knowledge_render=built.domain_knowledge_render
    )
    rebuilt = build_translation_prompt(with_render)
    assert calls == 1
    assert rebuilt.rendered_references == built.rendered_references

    system = built.messages[0]["content"]
    records = built.rendered_references.items
    assert len([r for r in records if r.kind == "locked_term"]) == 1
    assert len([r for r in records if r.kind == "domain_knowledge"]) == 1
    assert [
        (r.source, r.zh) for r in records if r.kind == "dictionary_reference"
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
    spec = build_translation_request_spec(with_render, policy=RequestPolicy(), model="m")
    assert spec.rendered_prompt_references == built.rendered_references


def _motorbike_candidates(
    source: str, alias_spans: tuple[tuple[int, int], ...]
) -> tuple[DomainKnowledgeCandidate, DomainKnowledgeCandidate]:
    complete_start = source.index("科考摩托")
    weak_alias = DomainKnowledgeCandidate(
        entity_id="monster:330000020",
        source_surface="摩托",
        zh="燎照之骑",
        en="Inferno Rider",
        entity_type="monster",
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
    assert by_id["monster:330000020"].matched_source_spans == (
        (independent_start, independent_start + 2),
    )

    built = build_translation_prompt(_kb_plan(source, (weak_alias, complete)))
    assert "科考摩托=Expedition Motorbike" in built.messages[0]["content"]
    assert "摩托=Inferno Rider" in built.messages[0]["content"]


def test_echo_description_is_searchable_but_cannot_take_the_only_name_slot() -> None:
    source = "漂泊者驾驶科考摩托，后来换成摩托。"
    start = source.rindex("摩托")
    monster, complete = _motorbike_candidates(source, ((start, start + 2),))
    skill = dataclasses.replace(
        monster,
        entity_id="echo_skill:280002",
        entity_type="echo_skill",
        zh="幻形为燎照之骑，对敌人造成热熔伤害",
        en="Transform into Inferno Rider and deal Fusion DMG",
        score=1.0,
    )
    candidates = (skill, monster, complete)
    lookup = evaluate_knowledge_admission(source, candidates)
    assert any(c.entity_id == skill.entity_id for c in lookup.candidates)
    selected = prepare_prompt_domain_knowledge_candidates(
        source, candidates, max_candidates=1
    )
    assert [c.entity_id for c in selected] == [monster.entity_id]
    prompt = build_translation_prompt(_kb_plan(source, candidates)).messages[0]["content"]
    assert "摩托=Inferno Rider" in prompt
    assert skill.en not in prompt


def test_prompt_context_gate_filters_before_render() -> None:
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
    assert render is not None
    assert render.selected_candidates == ()
    assert render.block == ""


def test_only_local_corroborated_titles_support_exploration_tools() -> None:
    def admitted(text: str) -> set[str]:
        candidates = tuple(
            dataclasses.replace(
                _kb_candidate(text, name, zh, kind, entity_id=name, gloss=""),
                score=1.85, requires_domain_context=True,
            )
            for name, zh, kind in (
                ("Nightmare's End", "梦魇终局", "official_phrase"),
                ("Matrix Mimic", "矩阵拟态", "official_phrase"),
                ("Sensor", "感知", "exploration_tool"),
            ) if name in text
        )
        built = build_translation_prompt(_kb_plan(text, candidates, to_chinese=True))
        render = built.domain_knowledge_render
        assert render is not None
        return {c.source_surface for c in render.selected_candidates}

    titles = "Nightmare's End and Matrix Mimic"
    assert "Sensor" in admitted(f"Use Sensor for {titles}.")
    assert "Sensor" not in admitted(f"{titles}.\n\nUse Sensor.")
    assert not admitted("Use Sensor for Nightmare's End.")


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
    assert [
        item.entity_id
        for item in ns18_built.domain_knowledge_render.selected_candidates
    ] == ["monster:340000020"]
    assert "Bell Turtle=鸣钟之龟" in ns18_built.domain_knowledge_render.body
    assert "Heron=" not in ns18_built.domain_knowledge_render.body


def test_entity_gloss_never_reaches_prompt_or_reference() -> None:
    source = "鸣潮 Focus 在此。"
    start = source.index("Focus")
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
        matched_source_spans=((start, start + 5),),
        evidence_tier="exact_surface",
        requires_domain_context=True,
    )
    built = build_translation_prompt(_kb_plan(source, (focus,), to_chinese=True))
    render = built.domain_knowledge_render
    assert render is not None
    assert render.lines == ("Focus=专注 [skill]",)
    assert [reference.gloss for reference in render.references] == [None]


def test_background_facts_and_kb_entries_render_one_line_and_one_reference_each() -> None:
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
    facts = tuple(
        StructuredEntityFact(
            entity_id=f"resonator:{1000 + index}",
            surface=name,
            hint=f"pronoun: she/her {index} " + "x" * 40,
            anchored=True,
        )
        for index, name in enumerate(names)
    )
    render = render_compact_domain_knowledge(
        (motorbike,), to_chinese=False, source_text=source, structured_facts=facts
    )
    assert "科考摩托=Expedition Motorbike" in render.body
    assert [c.entity_id for c in render.selected_candidates] == ["loading_tip:201107"]
    assert render.background_facts
    # Prompt lines, references, selected candidates and background facts stay 1:1.
    assert len(render.lines) == len(render.references)
    assert len(render.references) == len(render.background_facts) + len(
        render.selected_candidates
    )

    # A 150-char segment keeps both the anchored dossier and the entity line.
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


def test_compact_knowledge_block_preserves_ambiguity() -> None:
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
            evidence_tier="exact_alias",
        ),
    )
    rendered = render_compact_domain_knowledge(
        ambiguous, to_chinese=True, source_text=source
    ).block
    assert "Forte=共鸣能力 / 旋律 [skill/lore]" in rendered
    assert "共鸣能力" in rendered and "旋律" in rendered
    assert "[0]" not in rendered


def test_ascii_plural_surface_span_uses_whole_word_boundary() -> None:
    assert find_surface_span(
        "Resonators stand.", ("Resonator", "Resonators")
    ) == (0, 10)


def test_repeated_lock_confirms_one_background_fact_without_authorizing_a_bare_mention() -> None:
    facts = (
        StructuredEntityFact("role:1", "Jinhsi", "hint one", anchored=True),
        StructuredEntityFact("role:2", "Jin", "hint two", anchored=True),
    )
    render = tp.assemble_domain_knowledge(
        source_text="Jinhsi met Jinhsi. Jin arrived.",
        locks=(("<T1>", "今汐", "Jinhsi"), ("<T2>", "今汐", "Jinhsi")),
        to_chinese=True,
        structured_facts=facts,
    )
    assert render.block.count("hint one") == 1
    assert "hint two" not in render.block
