"""KB v6 structured evidence on the translation path.

Every artifact here is a real SQLite ``knowledge.db`` built by the real
builder from a three-language source, and every assertion goes through the
real reader, runtime and plan pipeline. Nothing mocks an admission or shield
decision.
"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from tests.test_knowledge_base import (
    _build_synthetic_terms_db,
    _provenance,
    _write_structured_wutheringdata,
)
from wuwaterm.domain_knowledge import (
    DomainKnowledgeCandidate,
    domain_knowledge_prompt_token_budget,
    estimate_prompt_tokens,
)
from wuwaterm.knowledge_builder import build_knowledge_database
from wuwaterm.knowledge_runtime import KnowledgeRuntime
from wuwaterm.lookup import TermService
from wuwaterm.sentence import SentenceTranslator
from wuwaterm.translation_plan import (
    DOMAIN_KNOWLEDGE_HEADER,
    TranslationPlan,
    build_translation_prompt,
    render_compact_domain_knowledge,
)
import wuwaterm.knowledge_runtime as kr_mod
import wuwaterm.translation_plan as tp


@pytest.fixture()
def v6_artifact(tmp_path: Path) -> tuple[Path, Path]:
    """A real v6 ``knowledge.db`` bound to a real synthetic ``terms.db``."""
    terms_db = tmp_path / "terms.db"
    revision = _build_synthetic_terms_db(terms_db)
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


def _candidate_by_id(
    candidates: tuple[DomainKnowledgeCandidate, ...], entity_id: str
) -> DomainKnowledgeCandidate:
    return next(item for item in candidates if item.entity_id == entity_id)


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
        role = _candidate_by_id(result.candidates, "resonator:1001")
        assert "pronoun: she/her" in role.dossier_hint
        assert "ability: Gale Edge" in role.dossier_hint
        skill = _candidate_by_id(result.candidates, "skill:5001")
        assert skill.sense_hint.startswith("senses: ")
        # A phrase that duplicates an admitted entity pair is not offered twice.
        assert not any(
            candidate.entity_type == "official_phrase"
            and (candidate.zh, candidate.en.casefold())
            == (skill.zh, skill.en.casefold())
            for candidate in result.candidates
        )

        phrase_result = runtime.query_candidates_with_revision(
            service, "风卫队巡查官守护此处。", source_to_chinese=False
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
        assert (
            translator.knowledge_runtime.is_negative_shield(
                translator.service, "声优甲"
            )
            == "hard"
        )
        _exact, plan = translator.plan_translation(
            "清风在鸣潮中遇见声优甲。", to_chinese=False
        )
        assert plan is not None
        built = build_translation_prompt(plan)
        system = built.messages[0]["content"]
        assert "清风=Qingfeng" in system
        assert "声优甲" not in system
        assert not any(
            "声优甲" in {item.source, item.zh, item.en}
            for item in built.rendered_references.items
        )
    finally:
        translator.close_knowledge_reader()


def test_hints_render_in_one_target_language_only(v6_artifact) -> None:
    kb_path, terms_db = v6_artifact
    translator = _translator(terms_db, kb_path)
    try:
        _exact, to_zh = translator.plan_translation(
            "Qingfeng uses Gale Edge.", to_chinese=True
        )
        assert to_zh is not None and to_zh.domain_knowledge_render is not None
        zh_body = to_zh.domain_knowledge_render.body
        assert "性别: 女" in zh_body
        assert "共鸣能力: 风刃" in zh_body
        assert "ability:" not in zh_body and "pronoun:" not in zh_body
        assert _within_compact_budget(zh_body, "Qingfeng uses Gale Edge.")

        _exact, to_en = translator.plan_translation(
            "清风挥出风刃。", to_chinese=False
        )
        assert to_en is not None and to_en.domain_knowledge_render is not None
        en_body = to_en.domain_knowledge_render.body
        assert "pronoun: she/her" in en_body
        assert "性别:" not in en_body and "共鸣能力:" not in en_body
        assert _within_compact_budget(en_body, "清风挥出风刃。")
    finally:
        translator.close_knowledge_reader()


def test_hints_obey_the_compact_budget_and_never_leave_stale_references() -> None:
    long_source = "a" * 1500
    budget = domain_knowledge_prompt_token_budget(long_source)
    assert budget == 56
    hinted = DomainKnowledgeCandidate(
        entity_id="term:hinted",
        source_surface="TermA",
        zh="甲" * 28,
        en="TermA",
        entity_type="term",
        trust_tier="official_authoritative",
        retrieval_channel="lexical_alias",
        score=1.0,
        dossier_hint="ability: " + "长" * 80,
        evidence_tier="exact_surface",
    )
    render = render_compact_domain_knowledge(
        (hinted,), to_chinese=True, source_text=long_source
    )
    assert "TermA=" in render.body
    assert "ability:" not in render.body
    assert estimate_prompt_tokens(render.body) <= budget
    assert [item.entity_id for item in render.references] == ["term:hinted"]

    oversized = DomainKnowledgeCandidate(
        entity_id="term:oversized",
        source_surface="TermB",
        zh="乙" * 120,
        en="TermB",
        entity_type="term",
        trust_tier="official_authoritative",
        retrieval_channel="lexical_alias",
        score=1.0,
        dossier_hint="ability: " + "长" * 80,
        evidence_tier="exact_surface",
    )
    dropped = render_compact_domain_knowledge(
        (oversized,), to_chinese=True, source_text=long_source
    )
    assert dropped.lines == () and dropped.references == () and dropped.block == ""
    plan = TranslationPlan(
        source_text=long_source,
        prepared_text=long_source,
        locked_text=long_source,
        locks=(),
        references=(),
        to_chinese=True,
        domain_knowledge_candidates=(oversized,),
        knowledge_revision="a" * 64,
    )
    built = build_translation_prompt(plan)
    assert built.rendered_references.knowledge_revision is None
    assert DOMAIN_KNOWLEDGE_HEADER not in built.messages[0]["content"]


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
            "清风挥出风刃。", to_chinese=False
        )
        assert plan is not None and plan.domain_knowledge_render is not None
        assert all(
            not candidate.dossier_hint and not candidate.sense_hint
            for candidate in plan.domain_knowledge_candidates
        )
        assert not any(
            candidate.entity_type == "official_phrase"
            for candidate in plan.domain_knowledge_candidates
        )
        assert "清风=Qingfeng" in plan.domain_knowledge_render.body
    finally:
        translator.close_knowledge_reader()


def test_optional_v6_hints_never_upgrade_to_a_missing_term(v6_artifact) -> None:
    kb_path, terms_db = v6_artifact
    translator = _translator(terms_db, kb_path)
    try:
        _exact, plan = translator.plan_translation(
            "Qingfeng is a Wind Guard Inspector.", to_chinese=True
        )
        assert plan is not None and plan.evidence_ledger is not None
        ledger = plan.evidence_ledger
        assert ledger.required_post_verify_mentions() == ()
        assert ledger.preferred_review_mentions() == ()
        defects = translator._deterministic_translation_defects(
            "Qingfeng is a Wind Guard Inspector.",
            "清风看向远方。",
            to_chinese=True,
            expected_terms=(),
            evidence_ledger=ledger,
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

    monkeypatch.setattr(tp, "prepare_prompt_domain_knowledge_candidates", counted_prepare)
    try:
        _exact, plan = translator.plan_translation(
            "清风挥出风刃。", to_chinese=False
        )
        assert plan is not None and plan.evidence_ledger is not None
        assert calls == 1
    finally:
        translator.close_knowledge_reader()
