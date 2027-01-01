"""Reader evidence and explicit knowledge query admission."""

from __future__ import annotations

import dataclasses


from wuwaterm.domain_knowledge import (
    DomainKnowledgeCandidate,
    select_query_hits,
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


def test_echo_description_is_searchable_and_deduplicated() -> None:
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
    lookup = select_query_hits(source, (*candidates, skill), corroborated=True)
    assert [c.entity_id for c in lookup.candidates] == [skill.entity_id, monster.entity_id, complete.entity_id]
