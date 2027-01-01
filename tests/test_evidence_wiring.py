"""Reader evidence and explicit knowledge query admission."""

from __future__ import annotations

import dataclasses


from wuwaterm.domain_knowledge import (
    DomainKnowledgeCandidate,
    evaluate_knowledge_admission,
    prepare_prompt_domain_knowledge_candidates,
)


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


def test_prompt_admission_drops_alias_covered_by_complete_official_pair() -> None:
    source = "漂泊者驾驶科考摩托。"
    covered_start = source.index("摩托")
    weak_alias, complete = _motorbike_candidates(
        source, ((covered_start, covered_start + 2),)
    )
    selected = prepare_prompt_domain_knowledge_candidates(
        source, (weak_alias, complete)
    )
    assert [c.entity_id for c in selected] == ["loading_tip:201107"]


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
