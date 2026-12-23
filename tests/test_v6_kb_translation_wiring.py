"""KB v6 structured evidence on the translation path.

Every artifact here is a real SQLite ``knowledge.db`` built by the real
builder from a three-language source, with a real ``terms.db`` beside it, and
every assertion goes through the real reader, runtime and plan pipeline.
Nothing mocks an admission, shield or dossier decision.
"""

from __future__ import annotations

import json
import re
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from tests.conftest import make_terms_db
from tests.test_knowledge_base import (
    _provenance,
    _write_structured_wutheringdata,
)
from wuwaterm.knowledge_db import KnowledgeBaseReader, compute_terms_db_revision
from wuwaterm.domain_knowledge import (
    DomainKnowledgeCandidate,
    StructuredEntityFact,
    domain_knowledge_prompt_token_budget,
    estimate_prompt_tokens,
    has_query_domain_context,
)
from wuwaterm.knowledge_builder import build_knowledge_database
from wuwaterm.knowledge_runtime import KnowledgeRuntime
from wuwaterm.lookup import TermService
from wuwaterm.models import TermRecord
from wuwaterm.sentence import SentenceTranslator
from wuwaterm.translation_plan import (
    TranslationPlan,
    assemble_request_evidence,
    build_translation_prompt,
    render_compact_domain_knowledge,
)
import wuwaterm.knowledge_runtime as kr_mod
import wuwaterm.translation_plan as tp


@pytest.fixture()
def v6_artifact(tmp_path: Path) -> tuple[Path, Path]:
    """A real v6 ``knowledge.db`` bound to a real ``terms.db``."""
    terms_db = tmp_path / "terms.db"
    revision = make_terms_db(
        terms_db,
        records=(
            TermRecord("resonator", "fixture", "1", "1", "清风", "Qingfeng"),
            TermRecord("skill", "fixture", "2", "2", "风刃", "Gale Edge"),
        ),
    )
    root = _write_structured_wutheringdata(tmp_path / "structured")
    kb_path = tmp_path / "knowledge.db"
    build_knowledge_database(
        root,
        kb_path,
        terms_db_revision=revision,
        source_provenance=_provenance(),
    )
    return kb_path, terms_db


def _translator(terms_db: Path, kb_path: Path) -> SentenceTranslator:
    return SentenceTranslator(terms_db, knowledge_db_path=kb_path)


def _add_outfit_dossier(kb_path: Path) -> None:
    """Add one real outfit card and its owner relation to the built archive."""
    with closing(sqlite3.connect(kb_path)) as conn:
        raw = conn.execute(
            "SELECT relations_json FROM kb_dossiers WHERE card_id = 'role:1001'"
        ).fetchone()
        assert raw is not None
        relations = json.loads(raw[0])
        relations.append(
            {
                "type": "has_outfit",
                "target": "skin:9001",
                "label_zh": "云水间",
                "label_en": "Cloudwater",
            }
        )
        conn.execute(
            "UPDATE kb_dossiers SET relations_json = ? WHERE card_id = 'role:1001'",
            (json.dumps(relations, ensure_ascii=False),),
        )
        conn.execute(
            "INSERT INTO kb_dossiers(card_id, entity_id, entity_type, field_role, "
            "name_zh, name_hant, name_en, pronoun, relations_json, summary, card_json) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                "skin:9001",
                "resonator:1001",
                "outfit",
                "outfit",
                "云水间",
                "雲水間",
                "Cloudwater",
                "",
                "[]",
                "",
                "{}",
            ),
        )
        conn.commit()


def _within_compact_budget(body: str, source: str) -> bool:
    """The documented render budget: 15% of source tokens, or the short floor."""
    if estimate_prompt_tokens(body) <= domain_knowledge_prompt_token_budget(source):
        return True
    return len(source) <= 120 and len(body) <= 120


def test_runtime_projects_v6_dossiers_senses_and_phrases(v6_artifact) -> None:
    kb_path, terms_db = v6_artifact
    service = TermService(terms_db)
    runtime = KnowledgeRuntime(kb_path)
    try:
        result = runtime.query_candidates_with_revision(
            service, "清风挥出风刃。", source_to_chinese=False
        )
        assert result.knowledge_revision
        role_hints = [
            fact.hint
            for fact in result.structured_facts
            if fact.entity_id == "resonator:1001"
        ]
        assert any("pronoun: she/her" in hint for hint in role_hints)
        assert any("ability: Gale Edge" in hint for hint in role_hints)
        assert any(hint.startswith("senses: ") for hint in (
            fact.hint for fact in result.structured_facts
        ))
        # Facts are separate from the candidate field contract and never come
        # from a synthesized phrase id.
        assert all(
            not hasattr(candidate, "dossier_hint")
            for candidate in result.candidates
        )
        assert all(
            not fact.entity_id.startswith("official_phrase:")
            for fact in result.structured_facts
        )
        # The caller's caps still hold after the structured supplement.
        capped = runtime.query_candidates_with_revision(
            service,
            "鸣潮中风卫队巡查官守护此处。",
            max_candidates=1,
            source_to_chinese=False,
        ).candidates
        assert len(capped) == 1
        capped_scalars = runtime.query_candidates_with_revision(
            service,
            "鸣潮中风卫队巡查官守护此处。",
            max_candidates=2,
            max_scalars=50,
            source_to_chinese=False,
        ).candidates
        assert len(capped_scalars) <= 2
        assert (
            sum(
                len(c.source_surface)
                + len(c.zh)
                + len(c.en)
                + len(c.context_gloss)
                for c in capped_scalars
            )
            <= 50
        )

        phrase_result = runtime.query_candidates_with_revision(
            service, "鸣潮中风卫队巡查官守护此处。", source_to_chinese=False
        )
        phrases = [
            candidate
            for candidate in phrase_result.candidates
            if candidate.entity_type == "official_phrase"
        ]
        assert any(
            candidate.zh == "风卫队巡查官"
            and candidate.en.casefold() == "wind guard inspector"
            for candidate in phrases
        )
        # Fragment rows covered by a kept longer occurrence stay out.
        assert not any(candidate.zh == "风卫队" for candidate in phrases)
    finally:
        runtime.close()
        service.close()


def test_official_phrase_requires_domain_context(v6_artifact) -> None:
    kb_path, terms_db = v6_artifact
    service = TermService(terms_db)
    runtime = KnowledgeRuntime(kb_path)
    try:
        in_game = runtime.query_candidates_with_revision(
            service,
            "In Wuthering Waves I met the wind guard inspector.",
            source_to_chinese=True,
        )
        phrase = next(
            candidate
            for candidate in in_game.candidates
            if candidate.entity_type == "official_phrase"
        )
        # A phrase never manufactures domain context for itself or for a
        # homograph sharing the sentence.
        homograph = DomainKnowledgeCandidate(
            entity_id="term:order",
            source_surface="Order",
            zh="命令",
            en="Order",
            entity_type="term",
            trust_tier="official_authoritative",
            retrieval_channel="lexical_alias",
            score=1.0,
            evidence_tier="exact_surface",
        )
        ordinary = "I met the wind guard inspector and gave the order."
        assert has_query_domain_context(ordinary, (phrase,)) is False
        assert has_query_domain_context(ordinary, (phrase, homograph)) is False
    finally:
        runtime.close()
        service.close()


def test_locked_entity_still_gets_background_dossier_facts(v6_artifact) -> None:
    kb_path, terms_db = v6_artifact
    _add_outfit_dossier(kb_path)
    translator = _translator(terms_db, kb_path)
    try:
        source = "Qingfeng uses Gale Edge."
        _exact, plan = translator.plan_translation(source, to_chinese=True)
        assert plan is not None and plan.evidence_ledger is not None
        built = build_translation_prompt(plan)
        assert built.rendered_references.knowledge_revision == plan.knowledge_revision
        system = built.messages[0]["content"]
        # The locked/referenced character keeps its dossier slots even though
        # it is excluded from soft KB candidates.
        assert "Qingfeng — 性别: 女" in system
        assert "共鸣能力: 风刃" in system
        assert "衣装: 云水间" in system
        # Background never repeats the official source=target line.
        assert len(re.findall(r"Qingfeng\s*=\s*清风", system)) == 1

        background = [
            mention
            for mention in plan.evidence_ledger.mentions
            if mention.mention_id.startswith("structured_background:")
        ]
        assert background
        assert all(
            mention.obligation == "optional" for mention in background
        )
        defects = translator._deterministic_translation_defects(
            source,
            "清风使用了风刃。",
            to_chinese=True,
            expected_terms=(),
            evidence_ledger=plan.evidence_ledger,
            domain_knowledge_render=plan.domain_knowledge_render,
        )
        # The outfit name was only background: omitting it is not a defect.
        assert not any(defect.rule_id == "missing_term" for defect in defects)

        # An uncertain name position cannot authorize the dossier by itself;
        # the admitted occurrence in the text still can.
        _exact, uncertain_plan = translator.plan_translation(
            "Qingfeng Voss uses Gale Edge.", to_chinese=True
        )
        assert uncertain_plan is not None and uncertain_plan.evidence_ledger is not None
        assert not [
            mention
            for mention in uncertain_plan.evidence_ledger.mentions
            if mention.mention_id.startswith("structured_background:")
            and mention.surface == "Qingfeng"
        ]
        uncertain_built = build_translation_prompt(uncertain_plan)
        assert "Qingfeng — 性别" not in uncertain_built.messages[0]["content"]
        assert not [
            item
            for item in uncertain_built.rendered_references.items
            if item.kind == "domain_knowledge" and item.source == "Qingfeng"
        ]

        # The other direction keeps the same rule: on the hard-lock/placeholder
        # path the background facts are English only, and a locked skill never
        # echoes its own rendering back as a fact.
        _exact, plan_en = translator.plan_translation(
            "清风挥出风刃。", to_chinese=False
        )
        assert plan_en is not None and plan_en.domain_knowledge_render is not None
        assert plan_en.locks or plan_en.references
        render_en = plan_en.domain_knowledge_render
        assert render_en.background_facts
        for fact in render_en.background_facts:
            assert not any("\u3400" <= char <= "\u9fff" for char in fact.hint)
        assert any(
            "pronoun: she/her" in fact.hint
            for fact in render_en.background_facts
        )
        assert not any(
            fact.surface == "风刃" and fact.hint.startswith("skill:")
            for fact in render_en.background_facts
        )
    finally:
        translator.close_knowledge_reader()


def test_completely_evicted_background_leaves_no_kb_revision() -> None:
    source = "TermA " + "a" * 1494
    anchored = StructuredEntityFact(
        entity_id="resonator:1001",
        surface="TermA",
        hint="ability: " + "长" * 200,
        anchored=True,
    )
    evidence = assemble_request_evidence(
        source_text=source, to_chinese=True, structured_facts=(anchored,)
    )
    assert evidence.domain_knowledge.background_facts == ()
    plan = TranslationPlan(
        source_text=source,
        prepared_text=source,
        locked_text=source,
        locks=(),
        references=(),
        to_chinese=True,
        evidence_ledger=evidence.ledger,
        domain_knowledge_render=evidence.domain_knowledge,
        knowledge_revision="a" * 64,
    )
    built = build_translation_prompt(plan)
    assert built.rendered_references.knowledge_revision is None


@pytest.fixture()
def titled_artifact(v6_artifact):
    """Add one official entry named 图鉴 with the given English renderings."""
    kb_path, terms_db = v6_artifact

    def add(entity_type: str, gloss: str, renderings: tuple[str, ...]):
        with closing(sqlite3.connect(kb_path)) as conn:
            conn.execute(
                "INSERT INTO kb_entities VALUES (?,?,?,?,?,?,?,?,?,?)",
                ("extra:1", entity_type, "fixture", "1", "图鉴", "Gallery",
                 "图鉴", "gallery", "official_authoritative", gloss),
            )
            conn.execute(
                "INSERT INTO kb_aliases(entity_id, alias_surface, alias_norm, lang, "
                "alias_kind, trust_tier) VALUES (?,?,?,?,?,?)",
                ("extra:1", "图鉴", "图鉴", "zh", "test_alias", "official_authoritative"),
            )
            conn.executemany(
                "INSERT INTO kb_senses VALUES (?,?,?,?,?,?,?,?)",
                [
                    ("图鉴", en, "ui_label", "fixture", 1, len(renderings) > 1, 0, "")
                    for en in renderings
                ],
            )
            # The phrase table may hold the same pair; it must not bring it back.
            conn.execute(
                "INSERT INTO kb_phrases VALUES (?,?,?,?,?)", ("图鉴", "gallery", 9, 1, 9)
            )
            conn.commit()
        return kb_path, terms_db

    return add


def _zh_prompt(kb_path: Path, terms_db: Path, text: str):
    translator = _translator(terms_db, kb_path)
    try:
        _exact, plan = translator.plan_translation(text, to_chinese=False)
        assert plan is not None
        return build_translation_prompt(plan)
    finally:
        translator.close_knowledge_reader()


@pytest.mark.parametrize(
    ("entity_type", "gloss", "renderings", "offered"),
    [
        ("exploration_tool", "", ("gallery", "index"), False),
        ("exploration_tool", "", ("gallery",), True),
        ("exploration_tool", "", ("gallery", "the “galleries”"), True),
        ("exploration_tool", "Lists every Echo.", ("gallery", "index"), True),
        ("area", "", ("gallery", "index"), True),
    ],
)
def test_bare_title_with_several_official_renderings_is_not_offered(
    titled_artifact, entity_type, gloss, renderings, offered
) -> None:
    built = _zh_prompt(
        *titled_artifact(entity_type, gloss, renderings), "清风在鸣潮中打开图鉴。"
    )
    assert ("gallery" in built.messages[0]["content"].casefold()) is offered
    assert (
        "Gallery" in {item.en for item in built.rendered_references.items}
    ) is offered


def test_a_dropped_title_leaves_its_budget_unused() -> None:
    def candidate(zh: str, en: str):
        return DomainKnowledgeCandidate(
            entity_id=f"lore_tip:{zh}",
            source_surface=zh,
            zh=zh,
            en=en,
            entity_type="lore_tip",
            trust_tier="official_authoritative",
            retrieval_channel="lexical_alias",
            score=1.0,
        )

    def lines(contested: frozenset[str]) -> tuple[str, ...]:
        return render_compact_domain_knowledge(
            (candidate("图鉴", "Gallery"), candidate("巡查官", "Inspector")),
            to_chinese=False,
            contested_titles=contested,
            source_text="打开图鉴，巡查官守护此处。" * 20,
            max_chars=len("图鉴=Gallery") + 4,
        ).lines

    # Only the title fits. Dropping it must not let the next candidate move up.
    assert lines(contested=frozenset()) == ("图鉴=Gallery",)
    assert lines(contested=frozenset({"lore_tip:图鉴"})) == ()


def test_hard_negative_shield_stays_out_of_prompt_and_references(
    v6_artifact,
) -> None:
    kb_path, terms_db = v6_artifact
    with closing(sqlite3.connect(kb_path)) as conn:
        conn.execute(
            "INSERT INTO kb_aliases(entity_id, alias_surface, alias_norm, lang, "
            "alias_kind, trust_tier, lock_eligible) VALUES (?,?,?,?,?,?,0)",
            ("term:850001", "声优甲", "声优甲", "zh", "test_alias", "official_derived"),
        )
        conn.commit()
    translator = _translator(terms_db, kb_path)
    try:
        with KnowledgeBaseReader(
            kb_path, expected_terms_db_revision=compute_terms_db_revision(terms_db)
        ) as reader:
            assert reader.is_negative_shield("声优甲") == "hard"
        _exact, plan = translator.plan_translation(
            "清风在鸣潮中遇见声优甲。", to_chinese=False
        )
        assert plan is not None
        built = build_translation_prompt(plan)
        system = built.messages[0]["content"]
        assert "清风 = Qingfeng" in system
        assert "声优甲" not in system
        assert not any(
            "声优甲" in {item.source, item.zh, item.en}
            for item in built.rendered_references.items
        )
    finally:
        translator.close_knowledge_reader()


def test_hints_obey_the_compact_budget_and_never_leave_stale_references() -> None:
    source = "TermA " + "a" * 1494
    budget = domain_knowledge_prompt_token_budget(source)
    assert budget == 56
    candidate = DomainKnowledgeCandidate(
        entity_id="term:a",
        source_surface="TermA",
        zh="甲" * 28,
        en="TermA",
        entity_type="term",
        trust_tier="official_authoritative",
        retrieval_channel="lexical_alias",
        score=1.0,
        evidence_tier="exact_surface",
        matched_source_spans=((0, 5),),
    )
    oversized_hint = StructuredEntityFact(
        entity_id="term:a",
        surface="TermA",
        hint="ability: " + "长" * 80,
    )
    render = render_compact_domain_knowledge(
        (candidate,),
        to_chinese=True,
        source_text=source,
        structured_facts=(oversized_hint,),
    )
    assert "TermA=" in render.body
    assert "ability:" not in render.body
    assert estimate_prompt_tokens(render.body) <= budget
    assert len(render.references) == 1
    # The trimmed hint is absent from the reference gloss too.
    assert render.references[0].gloss is None

    evidence = assemble_request_evidence(
        source_text=source,
        to_chinese=True,
        domain_knowledge_candidates=(candidate,),
        structured_facts=(oversized_hint,),
    )
    kb_mentions = [
        mention
        for mention in evidence.ledger.mentions
        if mention.mention_id.startswith("domain_knowledge:")
    ]
    assert kb_mentions and kb_mentions[0].semantic_note is None

    kept_hint = StructuredEntityFact(
        entity_id="term:a", surface="TermA", hint="ability: X"
    )
    kept = render_compact_domain_knowledge(
        (candidate,),
        to_chinese=True,
        source_text=source,
        structured_facts=(kept_hint,),
    )
    assert "ability: X" in kept.body
    assert kept.references[0].gloss == "ability: X"

    # Nothing fits: no reference and no revision may survive.
    oversized = DomainKnowledgeCandidate(
        entity_id="term:b",
        source_surface="TermB",
        zh="乙" * 120,
        en="TermB",
        entity_type="term",
        trust_tier="official_authoritative",
        retrieval_channel="lexical_alias",
        score=1.0,
        evidence_tier="exact_surface",
        matched_source_spans=((0, 5),),
    )
    dropped = render_compact_domain_knowledge(
        (oversized,), to_chinese=True, source_text=source
    )
    assert dropped.lines == () and dropped.references == () and dropped.block == ""


def test_v5_artifact_without_structured_tables_degrades_to_base_lines(
    v6_artifact,
) -> None:
    kb_path, terms_db = v6_artifact
    with closing(sqlite3.connect(kb_path)) as conn:
        for table in ("kb_dossiers", "kb_surface_prior", "kb_senses", "kb_phrases"):
            conn.execute(f"DROP TABLE {table}")
        conn.commit()
    translator = _translator(terms_db, kb_path)
    try:
        _exact, plan = translator.plan_translation(
            "星辉与清风。", to_chinese=False
        )
        assert plan is not None and plan.domain_knowledge_render is not None
        assert not any(
            candidate.entity_type == "official_phrase"
            for candidate in plan.domain_knowledge_candidates
        )
        # The one non-locked entity still renders its base line.
        assert "星辉=Starlight" in plan.domain_knowledge_render.body
        assert plan.domain_knowledge_render.background_facts == ()
    finally:
        translator.close_knowledge_reader()


def test_optional_v6_hints_never_upgrade_to_a_missing_term(v6_artifact) -> None:
    kb_path, terms_db = v6_artifact
    translator = _translator(terms_db, kb_path)
    try:
        source = "Qingfeng is a Wind Guard Inspector."
        _exact, plan = translator.plan_translation(source, to_chinese=True)
        assert plan is not None and plan.evidence_ledger is not None
        defects = translator._deterministic_translation_defects(
            source,
            "清风看向远方。",
            to_chinese=True,
            expected_terms=(),
            evidence_ledger=plan.evidence_ledger,
            domain_knowledge_render=plan.domain_knowledge_render,
        )
        assert not any(
            defect.rule_id in ("missing_term", "untranslated_term")
            for defect in defects
        )
    finally:
        translator.close_knowledge_reader()


def test_runtime_runs_no_second_prompt_admission(
    v6_artifact, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert not hasattr(kr_mod, "prepare_prompt_domain_knowledge_candidates")
    kb_path, terms_db = v6_artifact
    translator = _translator(terms_db, kb_path)
    calls = 0
    real_prepare = tp.prepare_prompt_domain_knowledge_candidates

    def counted_prepare(*args, **kwargs):
        nonlocal calls
        calls += 1
        return real_prepare(*args, **kwargs)

    monkeypatch.setattr(
        tp, "prepare_prompt_domain_knowledge_candidates", counted_prepare
    )
    try:
        _exact, plan = translator.plan_translation(
            "清风挥出风刃。", to_chinese=False
        )
        assert plan is not None and plan.evidence_ledger is not None
        assert calls == 1
    finally:
        translator.close_knowledge_reader()
