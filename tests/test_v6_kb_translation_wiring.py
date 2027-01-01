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
from dataclasses import replace
from pathlib import Path

import pytest

from tests.conftest import make_knowledge_db, make_terms_db
from tests.test_knowledge_base import (
    _provenance,
    _write_structured_wutheringdata,
)
from wuwaterm.application import ContextBefore, TranslationContext
from wuwaterm.document_anchor import DocumentAnchor
from wuwaterm.knowledge_db import KnowledgeBaseReader, compute_terms_db_revision
from wuwaterm.domain_knowledge import (
    DomainKnowledgeCandidate,
    StructuredEntityFact,
    has_query_domain_context,
    prepare_prompt_domain_knowledge_candidates,
)
from wuwaterm.knowledge_builder import AliasSpec, EntitySpec, build_knowledge_database
from wuwaterm.knowledge_runtime import KnowledgeRuntime
from wuwaterm.lookup import TermService
from wuwaterm.models import TermRecord
from wuwaterm.sentence import SentenceTranslator
from wuwaterm.termbase import UserGlossaryReference
from wuwaterm.translation_plan import (
    build_translation_prompt,
    render_compact_domain_knowledge,
)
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
            TermRecord("core_term", "fixture", "3", "3", "谐度破坏", "Tune Break"),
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


def test_runtime_projects_v6_dossiers_and_phrases(v6_artifact) -> None:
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
        assert not any(
            hint.startswith(("ability:", "outfit:", "ref:")) for hint in role_hints
        )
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
        # Only admitted phrases can suppress a nested fragment.
        admitted = prepare_prompt_domain_knowledge_candidates("鸣潮中风卫队巡查官守护此处。", phrases)
        assert {candidate.zh for candidate in admitted} == {"风卫队巡查官"}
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


def test_generic_labels_need_independent_evidence_in_the_prompt(tmp_path: Path) -> None:
    terms, kb = tmp_path / "terms.db", tmp_path / "knowledge.db"
    revision = make_terms_db(terms, records=(
        TermRecord("resonator", "fixture", "1001", "1", "今汐", "Jinhsi"),
        TermRecord("core_term", "BinData/questtype/questmaintype.json", "1",
                   "QuestType_1_MainTypeName", "潮汐任务", "Main Quests"),
        TermRecord("core_term", "fixture", "2", "QuestType_2_MainTypeName", "纪闻任务", "Side Quests"),
        TermRecord("core_term", "fixture", "3", "QuestType_3_MainTypeName", "伴星任务", "Companion Stories"),
    ))
    tip = "loading_tip:610101"
    make_knowledge_db(
        kb, terms_db_revision=revision,
        entities=[EntitySpec(tip, "lore_tip", "fixture", "610101", "摄影棚", "Photo Studio")],
        aliases=[AliasSpec(tip, "攝影棚", "zh", "official_zh_hant")],
    )
    with closing(sqlite3.connect(kb)) as conn:
        conn.executemany(
            "INSERT INTO kb_surface_prior VALUES (?, ?, ?, 'loading_tip', 0, 2, 0)",
            [("摄影棚", "Hans", tip), ("攝影棚", "Hant", tip)],
        )
        conn.executemany("INSERT INTO kb_phrases VALUES (?, ?, ?, ?, ?)", [
            ("正剧", "Main Story", 42, 0.94382, 12.67),
            ("潮汐任务", "Main Quest", 848, 0.953345, 8.37),
            ("恒谐", "Tune Concord", 57, 1.0, 12.4),
        ])
        conn.commit()

    translator = _translator(terms, kb)

    def check(
        text: str, expected: set[str], *, to_chinese: bool = True,
        context: TranslationContext | None = None,
    ) -> None:
        _, plan = translator.plan_translation(text, to_chinese=to_chinese, context=context)
        assert plan is not None
        built = build_translation_prompt(plan)
        assert {r.zh for r in built.rendered_references.items} == expected
        for zh, en in (("摄影棚", "Photo Studio"), ("正剧", "Main Story"), ("潮汐任务", "Main Quests")):
            assert ((zh if to_chinese else en) in built.messages[0]["content"]) == (zh in expected)

    try:
        check("动作捕捉摄影棚里有很多设备。", set(), to_chinese=False)
        check("今汐登場。\n\n攝影棚有三十六台攝影機。", {"今汐"}, to_chinese=False)
        check("鳴潮中打開攝影棚。", {"摄影棚"}, to_chinese=False)
        check("Jinhsi uses Tune Concord in her main story.", {"今汐", "恒谐"})
        check("Jinhsi opens the Main Story menu.", {"今汐", "正剧"})
        check("These Main Quests are called Archon Quests in the main story.", set())
        check("Genshin Impact has Main Quests and Side Quests.", set())
        check("Main Quest and Tune Concord.", set())
        check("Jinhsi appears in the Main Quests.", {"今汐", "潮汐任务"})
        check("Wuthering Waves has a Main Quest.", {"潮汐任务"})
        check("新版本新增了一个潮汐任务和伴星任务。", {"潮汐任务", "伴星任务"}, to_chinese=False)
        heading = "## Main Quests\nTwo new acts unlock after maintenance."
        check(heading, set(), context=TranslationContext(document_anchor=DocumentAnchor(topic="原神")))
        for context in (
            TranslationContext(document_anchor=DocumentAnchor(topic="鸣潮")),
            TranslationContext(before=ContextBefore("Jinhsi arrives.", "今汐登场。")),
        ):
            check(heading, {"潮汐任务"}, context=context)
        check(heading, {"潮汐任务", "维护"}, context=TranslationContext(user_glossary_references=(
            UserGlossaryReference("1", "maintenance", "维护", "zh", "preferred_term"),
        )))
    finally:
        translator.close_knowledge_reader()


def test_context_phrase_uses_only_whole_occurrences_in_the_current_source() -> None:
    title = DomainKnowledgeCandidate(
        "official_phrase:正剧:Main Story", "Main Story", "正剧", "Main Story",
        "official_phrase", "official_authoritative", "lexical_alias", 1.94,
    )
    for spans in ((), ((0, 3),), ((300, 310),)):
        context = TranslationContext(domain_knowledge_candidates=(
            replace(title, matched_source_spans=spans),
        ))
        for source, allowed in (
            ("Wuthering Waves has a main story.", False),
            ("Wuthering Waves: Main Story and a main story.", False),
            ("the Wuthering Waves Main Story menu and main storyboards", True),
        ):
            built = build_translation_prompt(tp.TranslationPlan(
                source, source, source, (), (), to_chinese=True, context=context,
            ))
            assert ("正剧" in built.messages[0]["content"]) == allowed
            assert bool(built.rendered_references.items) == allowed
            if allowed:
                assert built.domain_knowledge_render is not None
                hit, = built.domain_knowledge_render.selected_candidates
                start = source.index("Main Story")
                assert hit.matched_source_spans == ((start, start + len("Main Story")),)


def test_distinctive_mechanic_supports_only_local_nonordinary_phrases(v6_artifact) -> None:
    kb_path, terms_db = v6_artifact
    with closing(sqlite3.connect(kb_path)) as conn:
        conn.executemany(
            "INSERT OR REPLACE INTO kb_phrases(phrase_zh, phrase_en, support, dice, pmi) "
            "VALUES (?, ?, 120, 0.98, 11.3)",
            [
                ("谐度干涉", "Tune Interference"),
                ("偏谐值", "Off-Tune Buildup"),
                ("闪避", "Dodge"),
                ("技能", "Skill"),
            ],
        )
        conn.commit()

    translator = _translator(terms_db, kb_path)
    try:
        for source, to_chinese, expected in (
            ("谐度破坏触发谐度干涉，增加偏谐值。闪避技能。", False, {"谐度干涉", "偏谐值"}),
            ("谐度破坏。\n\n谐度干涉增加偏谐值。", False, set()),
            ("闪避技能，谐度干涉增加偏谐值。", False, set()),
            ("Tune Break triggers Tune Interference.", True, {"谐度干涉"}),
        ):
            _, plan = translator.plan_translation(source, to_chinese=to_chinese)
            assert plan is not None and plan.domain_knowledge_render is not None
            assert {
                c.zh for c in plan.domain_knowledge_render.selected_candidates
                if c.entity_type == "official_phrase"
            } == expected
    finally:
        translator.close_knowledge_reader()


def test_dictionary_covered_long_phrases_do_not_crowd_out_reliable_short_phrases(
    tmp_path: Path,
) -> None:
    terms_db = tmp_path / "terms.db"
    covered_long_phrases = (
        ("共鸣解放终结技", "Resonance Liberation Finale"),
        ("共鸣技能强化态", "Resonance Skill Overdrive"),
        ("变奏技能协同击", "Intro Skill Coordination"),
        ("延奏技能增幅阵", "Outro Skill Amplification"),
        ("谐度破坏增幅", "Tune Break Boost"),
    )
    revision = make_terms_db(
        terms_db,
        records=(
            TermRecord("resonator", "fixture", "1", "1", "清风", "Qingfeng"),
            *(
                TermRecord("core_term", "fixture", str(idx), str(idx), zh, en)
                for idx, (zh, en) in enumerate(covered_long_phrases, start=10)
            ),
        ),
    )
    ordinary_words = ("Fate", "Order", "Harbor", "Mirror", "Garden", "Shadow", "Winter", "Thunder")
    root = _write_structured_wutheringdata(tmp_path / "structured")
    kb_path = tmp_path / "knowledge.db"
    build_knowledge_database(
        root,
        kb_path,
        terms_db_revision=revision,
        source_provenance=_provenance(),
    )
    with closing(sqlite3.connect(kb_path)) as conn:
        conn.executemany(
            "INSERT OR REPLACE INTO kb_phrases(phrase_zh, phrase_en, support, dice, pmi) "
            "VALUES (?, ?, ?, ?, ?)",
            [
                *(
                    (zh, en.casefold(), 120, 0.95, 11.0)
                    for zh, en in covered_long_phrases
                ),
                *((f"官方{en}", en, 200, 0.99, 11.0) for en in ordinary_words),
                ("恒谐", "Tune Concord", 57, 1.0, 12.4),
                ("恒谐", "tune concord", 10, 0.80, 9.0),
                ("共鸣模态", "Resonance Mode", 120, 0.98, 11.3),
                ("音感仪", "Rectifier", 71, 0.88, 11.7),
                ("暴击率", "crit rate", 180, 0.85, 10.2),
                ("谐度", "tune", 347, 0.63, 8.6),
                ("黑石", "tacetite", 283, 0.91, 9.7),
                ("老大", "boss", 152, 0.39, 8.5),
            ],
        )
        conn.execute(
            "INSERT OR REPLACE INTO kb_entities(entity_id, entity_type, source_file, "
            "source_id, zh, en, zh_norm, en_norm, trust_tier, context_gloss) "
            "VALUES ('term:tc_dmg', 'term', 'fixture', 'tc_dmg', '恒谐伤害', "
            "'Tune Concord DMG', '恒谐伤害', 'tuneconcorddmg', 'official_authoritative', '')"
        )
        conn.execute(
            "INSERT OR REPLACE INTO kb_aliases(entity_id, alias_surface, alias_norm, "
            "lang, alias_kind, trust_tier, lock_eligible) "
            "VALUES ('term:tc_dmg', '恒谐', '恒谐', 'zh', 'fragment', 'official_derived', 0)"
        )
        conn.commit()

    translator = _translator(terms_db, kb_path)
    try:
        source = (
            "Qingfeng uses Resonance Liberation Finale, Resonance Skill Overdrive, "
            "Intro Skill Coordination, Outro Skill Amplification, and Tune Break Boost "
            "with a Rectifier, Crit. Rate, and Tune Concord on Tune teams against a "
            "Tacetite-eating Boss. Players testing her rotation across longer "
            "encounters note that timing each swap around her energy window keeps the "
            "whole party cycling smoothly without dropping offensive uptime during "
            "extended combat phases or boss transitions across difficult stages. "
            "Consistent field positioning, measured stamina spending, and clear swap "
            "cues let the squad maintain steady tempo through multiple waves even when "
            "heavy enemy aggression forces defensive dodges or quick mid-combo cancels "
            "between cooldown cycles.\n\n"
            "This is a strong Resonance Mode option for Resonator teams that want "
            "flexible team building without relying on narrow synergies or "
            "high-investment copies."
        )
        _exact, plan = translator.plan_translation(source, to_chinese=True)
        assert plan is not None and plan.domain_knowledge_render is not None
        rendered = {
            (cand.source_surface, cand.zh)
            for cand in plan.domain_knowledge_render.selected_candidates
        }
        assert ("Tune Concord", "恒谐") in rendered
        assert ("Resonance Mode", "共鸣模态") in rendered
        assert ("Rectifier", "音感仪") in rendered
        assert ("Crit. Rate", "暴击率") in rendered
        assert ("Tune", "谐度") in rendered
        assert ("Tacetite", "黑石") in rendered
        assert ("Boss", "老大") not in rendered
        for _zh, en in covered_long_phrases:
            assert all(surf.casefold() != en.casefold() for surf, _ in rendered)

        # Eight higher-Dice words without game context do not use up the
        # candidate limit before the fitting term is looked at.
        _exact_plain, plan_plain = translator.plan_translation(
            f"Qingfeng fights with a Rectifier.\n\nThe old song names {', '.join(ordinary_words)}.",
            to_chinese=True,
        )
        assert plan_plain is not None and plan_plain.domain_knowledge_render is not None
        assert {
            cand.zh
            for cand in plan_plain.domain_knowledge_render.selected_candidates
            if cand.entity_type == "official_phrase"
        } == {"音感仪"}

        # A fragment alias ("恒谐" for "恒谐伤害") must not mask the complete
        # official phrase "恒谐=Tune Concord" on the same span, and case-insensitive
        # dedup preserves the table's official casing when rendering.
        _exact_zh, plan_zh = translator.plan_translation(
            "释放共鸣解放终结技触发恒谐。", to_chinese=False
        )
        assert plan_zh is not None and plan_zh.domain_knowledge_render is not None
        assert any(
            cand.source_surface == "恒谐" and cand.en == "Tune Concord"
            for cand in plan_zh.domain_knowledge_render.selected_candidates
        )
        assert any(
            "恒谐=Tune Concord" in line
            for line in plan_zh.domain_knowledge_render.lines
        )
    finally:
        translator.close_knowledge_reader()


def test_locked_entity_still_gets_background_dossier_facts(v6_artifact) -> None:
    kb_path, terms_db = v6_artifact
    _add_outfit_dossier(kb_path)
    translator = _translator(terms_db, kb_path)
    try:
        source = "Qingfeng uses Gale Edge."
        _exact, plan = translator.plan_translation(source, to_chinese=True)
        assert plan is not None and plan.domain_knowledge_render is not None
        built = build_translation_prompt(plan)
        assert built.rendered_references.knowledge_revision == plan.knowledge_revision
        system = built.messages[0]["content"]
        # The locked/referenced character keeps its pronoun/gender dossier slot
        # without non-pronoun fields (ability/outfit/ref).
        assert system.count("Qingfeng — 性别: 女") == 1
        assert "共鸣能力:" not in system
        assert "衣装:" not in system
        # Background never repeats the official source=target line.
        assert len(re.findall(r"Qingfeng\s*=\s*清风", system)) == 1

        assert plan.domain_knowledge_render.background_facts

        # An uncertain name position cannot authorize the dossier by itself;
        # the admitted occurrence in the text still can.
        _exact, uncertain_plan = translator.plan_translation(
            "Qingfeng Voss uses Gale Edge.", to_chinese=True
        )
        assert uncertain_plan is not None
        assert uncertain_plan.domain_knowledge_render is not None
        assert not [
            fact
            for fact in uncertain_plan.domain_knowledge_render.background_facts
            if fact.surface == "Qingfeng"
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
        assert [
            fact.hint for fact in render_en.background_facts if fact.entity_id == "resonator:1001"
        ] == ["pronoun: she/her"]
        assert not any(
            fact.surface == "风刃" and fact.hint.startswith("skill:")
            for fact in render_en.background_facts
        )
    finally:
        translator.close_knowledge_reader()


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


def test_a_candidate_hint_renders_on_its_line_and_in_its_reference() -> None:
    candidate = DomainKnowledgeCandidate(
        entity_id="term:a",
        source_surface="TermA",
        zh="甲",
        en="TermA",
        entity_type="term",
        trust_tier="official_authoritative",
        retrieval_channel="lexical_alias",
        score=1.0,
        evidence_tier="exact_surface",
        matched_source_spans=((0, 5),),
    )
    hint = StructuredEntityFact(entity_id="term:a", surface="TermA", hint="ability: X")
    render = render_compact_domain_knowledge(
        (candidate,), to_chinese=True, source_text="TermA", structured_facts=(hint,)
    )
    assert "ability: X" in render.body
    assert render.references[0].gloss == "ability: X"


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


def test_runtime_runs_no_second_prompt_admission(
    v6_artifact, monkeypatch: pytest.MonkeyPatch
) -> None:
    kb_path, terms_db = v6_artifact
    translator = _translator(terms_db, kb_path)
    calls = 0
    real_prepare = tp.prepare_prompt_domain_knowledge_candidates
    real_select = tp._prompt_reference_selections
    selections = 0

    def counted_select(*args, **kwargs):
        nonlocal selections
        selections += 1
        return real_select(*args, **kwargs)

    monkeypatch.setattr(tp, "_prompt_reference_selections", counted_select)

    def counted_prepare(*args, **kwargs):
        nonlocal calls
        calls += 1
        return real_prepare(*args, **kwargs)

    monkeypatch.setattr(
        tp, "prepare_prompt_domain_knowledge_candidates", counted_prepare
    )
    try:
        # Include an unlocked KB entity ("星辉") so ``assemble_domain_knowledge``
        # exercises the single prompt-admission call rather than short-circuiting
        # on an empty candidate list once dictionary-covered phrases are skipped.
        _exact, plan = translator.plan_translation(
            "清风在星辉下挥出风刃。", to_chinese=False
        )
        assert plan is not None
        build_translation_prompt(plan)
        assert calls == selections == 1
        build_translation_prompt(replace(plan, locked_text=plan.locked_text + "!"))
        assert selections == 2
    finally:
        translator.close_knowledge_reader()


def test_traditional_chinese_matches_simplified_kb_phrases_with_source_offsets(
    tmp_path: Path,
) -> None:
    terms_db = tmp_path / "terms.db"
    revision = make_terms_db(
        terms_db,
        records=(
            TermRecord(
                "core_term",
                "fixture",
                "1",
                "1",
                "震谐",
                "Tune Rupture",
                localizations=(("zh-Hant", "震諧"),),
            ),
            TermRecord(
                "core_term",
                "fixture",
                "2",
                "2",
                "共鸣者",
                "Resonator",
                localizations=(("zh-Hant", "共鳴者"),),
            ),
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
    with closing(sqlite3.connect(kb_path)) as conn:
        conn.executemany(
            "INSERT OR REPLACE INTO kb_phrases(phrase_zh, phrase_en, support, dice, pmi) "
            "VALUES (?, ?, ?, ?, ?)",
            [
                ("偏谐值", "off-tune", 203, 0.98, 10.5),
                ("恒谐", "tune concord", 57, 1.0, 12.4),
                ("集谐", "tune strain", 134, 0.99, 11.1),
                ("谐度破坏", "Tune Break", 90, 0.97, 10.9),
            ],
        )
        conn.commit()

    translator = _translator(terms_db, kb_path)
    try:
        hant_text = "鳴潮共鳴者使用偏諧值、恆諧、集諧與震諧。"
        _exact, plan = translator.plan_translation(hant_text, to_chinese=False)
        assert plan is not None and plan.domain_knowledge_render is not None
        by_en = {
            cand.en: cand
            for cand in plan.domain_knowledge_render.selected_candidates
        }
        assert set(by_en) >= {"off-tune", "tune concord", "tune strain"}
        for en, expected_surface in (
            ("off-tune", "偏諧值"),
            ("tune concord", "恆諧"),
            ("tune strain", "集諧"),
        ):
            cand = by_en[en]
            assert cand.source_surface == expected_surface
            assert cand.matched_source_spans
            start, end = cand.matched_source_spans[0]
            assert hant_text[start:end] == expected_surface

        # A non-homograph native zh-Hant KB alias (風靈 -> 风灵) counts as a
        # canonical official surface and authorizes phrases in the same paragraph.
        _exact, auth_plan = translator.plan_translation("風靈觸發偏諧值。", to_chinese=False)
        assert auth_plan is not None and auth_plan.domain_knowledge_render is not None
        assert any(
            cand.en == "off-tune" and cand.source_surface == "偏諧值"
            for cand in auth_plan.domain_knowledge_render.selected_candidates
        )

        # An everyday Traditional word (清風 -> 清风) is treated as homograph risk
        # and does not inject itself or authorize phrases without game context.
        _exact, plain_plan = translator.plan_translation(
            "清風拂過山谷並帶來偏諧值。", to_chinese=False
        )
        assert plain_plan is not None
        assert (
            plain_plan.domain_knowledge_render is None
            or plain_plan.domain_knowledge_render.selected_candidates == ()
        )

        # Mixed Traditional/Simplified occurrences of the same phrase split by
        # written surface so every span slices to source_surface and only the
        # grounded paragraph enters the prompt.
        for mixed_text, expected_surface in (
            ("這段只提偏諧值。\n\n第二段講鳴潮的偏谐值效果。", "偏谐值"),
            ("這段講鳴潮的偏諧值效果。\n\n第二段只提偏谐值。", "偏諧值"),
        ):
            _exact, mixed_plan = translator.plan_translation(mixed_text, to_chinese=False)
            assert mixed_plan is not None and mixed_plan.domain_knowledge_render is not None
            off_tune = [
                cand
                for cand in mixed_plan.domain_knowledge_render.selected_candidates
                if cand.en == "off-tune"
            ]
            assert len(off_tune) == 1
            cand = off_tune[0]
            assert cand.source_surface == expected_surface
            assert cand.matched_source_spans
            assert all(
                mixed_text[s:e] == cand.source_surface for s, e in cand.matched_source_spans
            )

        # The game named in Traditional covers the paragraphs after it as well.
        _exact, titled_plan = translator.plan_translation(
            "鳴潮攻略\n\n第二段只提諧度破壞。", to_chinese=False
        )
        assert titled_plan is not None and titled_plan.domain_knowledge_render is not None
        assert [
            cand.en for cand in titled_plan.domain_knowledge_render.selected_candidates
        ] == ["Tune Break"]

        # Both spellings of one phrase take a single candidate slot.
        both_text = "鳴潮的集諧、集谐與偏諧值。"
        found = translator._knowledge_runtime.query_candidates_with_revision(
            translator.service, both_text, source_to_chinese=False
        ).candidates
        assert {"集諧", "集谐", "偏諧值"} <= {cand.source_surface for cand in found}
        capped = prepare_prompt_domain_knowledge_candidates(both_text, found, max_candidates=2)
        assert {cand.en for cand in capped} == {"tune strain", "off-tune"}
    finally:
        translator.close_knowledge_reader()
