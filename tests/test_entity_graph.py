"""Tests for 1-hop EntityGraph disambiguation and TranslationPlan/SentenceTranslator KB wiring."""

from __future__ import annotations

import asyncio
import json
import logging
import tracemalloc
from contextlib import closing
from pathlib import Path

import httpx
import pytest

from tests.test_api_semantic_review import configure_llm
from wuwaterm.application import (
    DocumentAnchor,
    TranslationContext,
    build_translator,
)
from wuwaterm.data_source import SourceProvenance
from wuwaterm.db import connect, initialize, insert_records
from wuwaterm.domain_knowledge import (
    DomainKnowledgeCandidate,
)
from wuwaterm.knowledge_builder import (
    AliasSpec,
    EntitySpec,
    RelationSpec,
    create_knowledge_database,
)
from wuwaterm.knowledge_db import (
    DEFAULT_GRAPH_BOOST_PER_ANCHOR,
    KnowledgeBaseReader,
    compute_terms_db_revision,
)
from wuwaterm.models import TermRecord
from wuwaterm.sentence import SentenceTranslator
from wuwaterm.translation_plan import (
    TranslationPlan,
    build_translation_prompt,
)


def _provenance() -> SourceProvenance:
    return SourceProvenance(
        profile="arikatsu",
        repo_url="https://example.invalid/wutheringdata.git",
        commit="deadbeef1234567890",
        game_version="3.7.0",
        resource_version="3.7.8",
        changelist="8975829",
    )


ROLE_FILE = "BinData/role/roleinfo.json"
SKILL_FILE = "BinData/skill/skill.json"
INFLUENCE_FILE = "BinData/influence/influence.json"
TERM_FILE = "BinData/Term/termconfig.json"


def _cand(entity_id: str, surface: str, en: str, entity_type: str, *, zh: str | None = None,
          score: float = 0.04, channel: str = "lexical_alias", trust: str = "official_authoritative",
          gloss: str = "", requires_domain_context: bool = False) -> DomainKnowledgeCandidate:
    """A retrieval candidate as the retriever hands it over: never a lock."""
    return DomainKnowledgeCandidate(
        entity_id=entity_id,
        source_surface=surface,
        zh=surface if zh is None else zh,
        en=en,
        entity_type=entity_type,
        trust_tier=trust,
        retrieval_channel=channel,
        score=score,
        context_gloss=gloss,
        evidence_tier="exact_surface",
        requires_domain_context=requires_domain_context,
    )


def _terms_db(path: Path, records) -> Path:
    """A terms database carrying only ``records`` and the two required metadata rows."""
    with closing(connect(path)) as conn:
        initialize(conn)
        conn.executemany(
            "INSERT INTO metadata(key, value) VALUES (?, ?)",
            (("schema_version", "2"), ("source_commit", "test-commit")),
        )
        insert_records(conn, records)
        conn.commit()
    return path


def _make_terms_and_kb(
    tmp_path: Path,
    *,
    mismatch_revision: bool = False,
) -> tuple[Path, Path, str]:
    terms_path = _terms_db(tmp_path / "terms.db", [
        TermRecord("resonator", "fixture", "1", "1", "今汐", "Jinhsi"),
        TermRecord("location", "fixture", "2", "2", "黑海岸", "Black Shores"),
    ])

    rev = compute_terms_db_revision(terms_path)
    kb_rev = ("0" * 64) if mismatch_revision else rev
    kb_path = tmp_path / "knowledge.db"
    create_knowledge_database(
        kb_path,
        entities=[
            EntitySpec("resonator:1603", "resonator", ROLE_FILE, "1603", "椿", "Camellya",
                       context_gloss="黑海岸执花"),
            EntitySpec("influence:10", "influence", INFLUENCE_FILE, "10", "黑海岸", "Black Shores"),
            EntitySpec("skill:160301", "skill", SKILL_FILE, "160301", "执花", "Bloom Bearer"),
            EntitySpec("element:1", "element", "BinData/element_info/elementinfo.json", "1", "冷凝", "Glacio",
                       context_gloss="冷凝属性"),
            EntitySpec("term:850086", "term", TERM_FILE, "850086", "夜归", "Midnight Rangers",
                       context_gloss="守卫今州边疆的部队"),
            EntitySpec("resonator:1", "resonator", ROLE_FILE, "1", "今汐", "Jinhsi"),
        ],
        aliases=[AliasSpec("term:850086", "夜归军团", "zh", "te_anchor", "official_derived")],
        contexts=[],
        relations=[
            RelationSpec("resonator:1603", "belongs_to_influence", "influence:10", ROLE_FILE, "PartyId:10"),
            RelationSpec("resonator:1603", "has_skill", "skill:160301", SKILL_FILE, "SkillId:160301"),
        ],
        terms_db_revision=kb_rev,
        source_provenance=_provenance(),
    )
    return terms_path, kb_path, rev


def test_entity_graph_one_hop_boosts_anchored_candidate_and_ignores_everyday_words(
    tmp_path: Path,
):
    _terms_path, kb_path, rev = _make_terms_and_kb(tmp_path)

    with KnowledgeBaseReader(kb_path, expected_terms_db_revision=rev) as reader:
        # Positive 1-hop disambiguation: 黑海岸 + 执花 anchor boosts 椿 (Camellya)
        sentence = "黑海岸的椿施放了执花。"
        no_graph, no_graph_out = reader.query_with_diagnostics(
            sentence,
            locked_surfaces=("黑海岸",),
            use_graph=False,
        )
        with_graph, with_graph_out = reader.query_with_diagnostics(
            sentence,
            locked_surfaces=("黑海岸",),
            use_graph=True,
        )
        assert no_graph_out.triggered_count == 0
        assert with_graph_out.triggered_count >= 1
        assert "resonator:1603" in with_graph_out.boosted_entity_ids

        no_graph_camellya = next(c for c in no_graph if c.entity_id == "resonator:1603")
        with_graph_camellya = next(
            c for c in with_graph if c.entity_id == "resonator:1603"
        )
        assert with_graph_camellya.score > no_graph_camellya.score
        assert with_graph_camellya.lock_eligible is False
        assert "[1-hop:" in with_graph_camellya.context_gloss

        # Negative everyday sentence: 香椿炒蛋 has 0 graph triggers and empty candidates
        everyday_cands, everyday_out = reader.query_with_diagnostics(
            "今天晚饭吃香椿炒蛋。",
            use_graph=True,
        )
        assert everyday_out.triggered_count == 0
        assert everyday_cands == ()

        # Even if an unrelated anchor surface is passed externally, ordinary-word
        # single-char CJK ("香椿炒蛋") is NEVER boosted and NEVER returned.
        anchored_everyday_cands, anchored_everyday_out = reader.query_with_diagnostics(
            "今天晚饭吃香椿炒蛋。",
            anchor_surfaces=("黑海岸",),
            use_graph=True,
        )
        assert anchored_everyday_out.triggered_count == 0
        assert anchored_everyday_cands == ()


def test_entity_graph_resident_memory_stays_under_3_mib(tmp_path: Path):
    """Opening a 5,000-edge knowledge.db and running 1-hop SQL stays far below 3 MiB."""
    terms_path = _terms_db(tmp_path / "terms.db", [TermRecord("resonator", "fixture", "0", "0", "实体0", "Entity 0")])
    rev = compute_terms_db_revision(terms_path)
    kb_path = tmp_path / "large_graph.db"
    entities = [
        EntitySpec(f"entity:{idx}", "resonator" if idx % 2 == 0 else "skill", ROLE_FILE, str(idx), f"实体{idx}", f"Entity {idx}")
        for idx in range(3000)
    ]
    relations = [
        RelationSpec(f"entity:{idx % 1500}", "has_skill", f"entity:{1500 + (idx % 1500)}", SKILL_FILE, f"e:{idx}")
        for idx in range(5000)
    ]
    create_knowledge_database(
        kb_path, entities=entities, aliases=[], contexts=[], relations=relations,
        terms_db_revision=rev, source_provenance=_provenance(),
    )

    tracemalloc.start()
    try:
        before = tracemalloc.take_snapshot()
        with KnowledgeBaseReader(kb_path, expected_terms_db_revision=rev) as reader:
            _ = reader.query_with_diagnostics("Entity 0", use_graph=True)
            after = tracemalloc.take_snapshot()
    finally:
        tracemalloc.stop()

    alloc_bytes = sum(max(0, s.size_diff) for s in after.compare_to(before, "lineno"))
    alloc_mib = alloc_bytes / (1024.0 * 1024.0)
    assert alloc_mib < 3.0, f"KnowledgeBaseReader allocated {alloc_mib:.3f} MiB (>= 3.0 MiB)"


def test_sentence_translator_optional_kb_mount_and_safe_degradation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
):
    terms_path, kb_path, _rev = _make_terms_and_kb(tmp_path)
    configure_llm(monkeypatch, semantic_enabled=False)
    monkeypatch.setenv("WUWATERM_OPENAI_MODEL", "kb-wiring-test-model")
    monkeypatch.setenv("WUWATERM_TRANSLATION_THINKING_ZH_EN", "disabled")

    captured: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        captured.append(body)
        return httpx.Response(
            200, json={"choices": [{"message": {"content": "Translated output."}}]}
        )

    # 1. Default translator (knowledge_db_path=None): zero KB injection.
    default_tr = SentenceTranslator(
        terms_path, llm_transport=httpx.MockTransport(handler)
    )
    # 2. Opt-in translator with matching knowledge.db mounted.
    kb_tr = build_translator(terms_path, knowledge_db_path=kb_path)
    kb_tr._llm_transport = httpx.MockTransport(handler)

    def unexpected_graph(*_args, **_kwargs):
        pytest.fail("translation must not run 1-hop lookup graph queries")

    monkeypatch.setattr(KnowledgeBaseReader, "_boost_candidates_sql", unexpected_graph)
    try:
        _e0, default_plan = default_tr.plan_translation(
            "夜归释放了冷凝技能。", to_chinese=False
        )
        _e1, kb_plan = kb_tr.plan_translation(
            "夜归释放了冷凝技能。", to_chinese=False
        )
        assert default_plan is not None and kb_plan is not None
        assert default_plan.knowledge_revision is None
        assert default_plan.locks == kb_plan.locks == ()
        assert sum(ref.entity_id is not None for ref in kb_plan.references) >= 2
        kb_spec = kb_tr.build_request_spec(kb_plan)
        assert "<high_confidence_terms>\n" not in kb_spec.system_prompt
        assert "<high_confidence_terms>\n" in kb_spec.user_prompt
        assert "Glacio" in kb_spec.user_prompt
        assert "Midnight Rangers" in kb_spec.user_prompt

        # End-to-end async wire call sends soft KB context without turning it into locks.
        out = asyncio.run(
            kb_tr.translate_async(
                "黑海岸的椿施放了执花。",
                to_chinese=False,
                context=TranslationContext(
                    document_anchor=DocumentAnchor(
                        topic="黑海岸", active_entities=("黑海岸",)
                    )
                ),
            )
        )
        assert out == "Translated output."
        assert len(captured) == 1
        wire_user = captured[0]["messages"][1]["content"]
        assert "<high_confidence_terms>\n" in wire_user
        assert "Camellya" in wire_user
        assert "[1-hop:" not in wire_user
    finally:
        asyncio.run(default_tr.aclose())
        asyncio.run(kb_tr.aclose())

    # 3. Missing knowledge.db degrades safely without blocking translation or leaking path.
    missing_kb = tmp_path / "does_not_exist_secret_dir" / "knowledge.db"
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="wuwaterm.sentence"):
        missing_tr = SentenceTranslator(
            terms_path,
            llm_transport=httpx.MockTransport(handler),
            knowledge_db_path=missing_kb,
        )
        try:
            _ex, plan_missing = missing_tr.plan_translation(
                "夜归释放了冷凝技能。", to_chinese=False
            )
            assert plan_missing is not None
            assert plan_missing.knowledge_revision is None
            out_missing = asyncio.run(
                missing_tr.translate_async("夜归释放了冷凝技能。", to_chinese=False)
            )
            assert out_missing == "Translated output."
        finally:
            asyncio.run(missing_tr.aclose())
    assert any("missing" in rec.message for rec in caplog.records)
    assert all("does_not_exist_secret_dir" not in rec.message for rec in caplog.records)

    # 4. Revision-mismatched knowledge.db degrades safely with sanitized warning.
    bad_dir = tmp_path / "mismatch_case"
    bad_dir.mkdir()
    bad_terms, bad_kb, _ = _make_terms_and_kb(bad_dir, mismatch_revision=True)
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="wuwaterm.sentence"):
        mismatch_tr = SentenceTranslator(
            bad_terms,
            llm_transport=httpx.MockTransport(handler),
            knowledge_db_path=bad_kb,
        )
        try:
            _ex, plan_bad = mismatch_tr.plan_translation(
                "夜归释放了冷凝技能。", to_chinese=False
            )
            assert plan_bad is not None
            assert plan_bad.knowledge_revision is None
        finally:
            asyncio.run(mismatch_tr.aclose())
    assert any("terms_db_revision mismatch" in rec.message for rec in caplog.records)
    assert all(str(bad_kb) not in rec.message for rec in caplog.records)


def test_lowercase_ordinary_english_words_blocked_in_retrieval_graph_and_render_gate(
    tmp_path: Path,
):
    terms_path = _terms_db(tmp_path / "terms.db", [
        TermRecord("location", "fixture", "10", "Area_10", "黑海岸", "Black Shores"),
    ])
    rev = compute_terms_db_revision(terms_path)
    kb_path = tmp_path / "knowledge.db"
    create_knowledge_database(
        kb_path,
        entities=[
            EntitySpec("resonator:1203", "resonator", ROLE_FILE, "1203", "安可", "Encore",
                       context_gloss="黑海岸成员安可 | Encore of the Black Shores"),
            EntitySpec("term:850082", "term", TERM_FILE, "850082", "声骸", "Echo",
                       context_gloss="残象声骸 | Echo frequency"),
            EntitySpec("item:500001", "item", "BinData/item/iteminfo.json", "500001", "调谐器", "Tuner",
                       context_gloss="调谐声骸副词条 | Tunes Echo sub-stats"),
            EntitySpec("influence:10", "influence", INFLUENCE_FILE, "10", "黑海岸", "Black Shores"),
            EntitySpec("skill:120301", "skill", SKILL_FILE, "120301", "咩咩大暴走", "Cosmos Rave"),
        ],
        aliases=[
            AliasSpec("resonator:1203", "Encore", "en", "nickname", "official_derived"),
            AliasSpec("term:850082", "Echo", "en", "te_anchor", "official_derived"),
            AliasSpec("item:500001", "Tuner", "en", "te_anchor", "official_derived"),
        ],
        contexts=[],
        relations=[
            RelationSpec("resonator:1203", "belongs_to_influence", "influence:10", ROLE_FILE, "PartyId:10"),
            RelationSpec("resonator:1203", "has_skill", "skill:120301", SKILL_FILE, "SkillId:120301"),
            RelationSpec("term:850082", "references_term", "item:500001", TERM_FILE, "Term:850082"),
        ],
        terms_db_revision=rev,
        source_provenance=_provenance(),
    )

    with KnowledgeBaseReader(kb_path, expected_terms_db_revision=rev) as reader:
        # 1. Lowercase ordinary English sentences: zero injection & zero 1-hop triggers.
        for sentence in (
            "The audience applauded loudly and asked for an encore.",
            "We heard a faint echo across the quiet mountain valley.",
            "He borrowed a clip-on guitar tuner before rehearsal.",
        ):
            cands, graph_out = reader.query_with_diagnostics(sentence, use_graph=True)
            assert cands == (), (sentence, cands)
            assert graph_out.triggered_count == 0, (sentence, graph_out)
            assert graph_out.anchor_entity_ids == frozenset(), (sentence, graph_out)

        # 2. Capitalized positive game context recalls Encore normally.
        pos_cands, _pos_graph = reader.query_with_diagnostics(
            "Encore and Aalto report to the Black Shores.",
            locked_surfaces=("Black Shores",),
            use_graph=True,
        )
        assert any(c.entity_id == "resonator:1203" for c in pos_cands), pos_cands
        assert all(c.lock_eligible is False for c in pos_cands)

    # 4. Secondary render gate blocks forged low-confidence lowercase encore candidates.
    def forged(surface: str) -> DomainKnowledgeCandidate:
        return _cand("resonator:1203", surface, "Encore", "resonator", zh="安可", score=0.5,
                     trust="official_derived", gloss="黑海岸成员安可")

    forged_lower, forged_title = forged("encore"), forged("Encore")
    text = "The audience asked for an encore."
    plan_forged = TranslationPlan(
        source_text=text,
        prepared_text=text,
        locked_text=text,
        locks=(),
        references=(),
        to_chinese=True,
        context=TranslationContext(
            domain_knowledge_candidates=(forged_lower, forged_title)
        ),
    )
    built = build_translation_prompt(plan_forged)
    assert "<reference>\n" not in built.messages[0]["content"]
    assert "<reference>\n" not in built.messages[1]["content"]
    assert "黑海岸成员安可" not in built.messages[1]["content"]


def test_entity_graph_degree_damping_and_controlled_one_hop_neighbor_generation(tmp_path: Path):
    import math

    terms_path = _terms_db(tmp_path / "terms.db", [TermRecord("resonator", "fixture", "1304", "1304", "今汐", "Jinhsi")])
    rev = compute_terms_db_revision(terms_path)
    kb_path = tmp_path / "graph_rules.db"
    entities = [
        EntitySpec("resonator:1304", "resonator", ROLE_FILE, "1304", "今汐", "Jinhsi"),
        EntitySpec("skill:130401", "skill", SKILL_FILE, "130401", "岁主降临", "Incarnation Strike"),
        EntitySpec("resonant_chain:13041", "resonant_chain", SKILL_FILE, "13041", "龙吟初鸣", "Dragon's Chant"),
        EntitySpec("weapon:21010026", "weapon", ROLE_FILE, "21010026", "时和岁稔", "Ages of Harvest"),
        EntitySpec("weapon_reson:21010026", "weapon_passive", ROLE_FILE, "21010026", "岁时丰稔", "Bountiful Harvest"),
        EntitySpec("area:3", "area", ROLE_FILE, "3", "今州城", "Jinzhou"),
        EntitySpec("area:301", "area", ROLE_FILE, "301", "今州边城", "Jinzhou Outskirts"),
        EntitySpec("area:35", "area", ROLE_FILE, "35", "今州中枢", "Jinzhou Central"),
        EntitySpec("country:1", "country", ROLE_FILE, "1", "瑝珑", "Huanglong"),
        EntitySpec("sonata_fetter:102", "sonata_fetter", ROLE_FILE, "102", "凌冽决断之心", "Frosty Resolve"),
        EntitySpec("sonata_fetter:105", "sonata_fetter", ROLE_FILE, "105", "凌冽决断之心", "Frosty Resolve"),
        EntitySpec("element:5", "element", ROLE_FILE, "5", "衍射", "Spectro"),
        EntitySpec("role_tag:2", "role_tag", ROLE_FILE, "2", "主力输出", "Main Damage Dealer"),
        EntitySpec("term:850002", "term", TERM_FILE, "850002", "韶光", "Incandescence"),
        EntitySpec("monster:310000010", "monster", ROLE_FILE, "310000010", "啸叫种残象", "Whisperin TD"),
        EntitySpec("weapon:discord", "weapon", ROLE_FILE, "discord", "异响空灵", "Discord"),
        EntitySpec("weapon_reson:discord", "weapon_passive", ROLE_FILE, "discord", "空灵回响", "Discordant Note"),
    ]
    relations = [
        RelationSpec("skill:130401", "skill_of", "resonator:1304", SKILL_FILE, "e1"),
        RelationSpec("resonant_chain:13041", "chain_of", "resonator:1304", SKILL_FILE, "e2"),
        RelationSpec("weapon_reson:21010026", "passive_of", "weapon:21010026", ROLE_FILE, "e3"),
        RelationSpec("weapon_reson:discord", "passive_of", "weapon:discord", ROLE_FILE, "e4"),
        RelationSpec("area:301", "child_of_area", "area:3", ROLE_FILE, "e5"),
        RelationSpec("area:3", "child_of_area", "area:35", ROLE_FILE, "e6"),
        RelationSpec("area:3", "in_country", "country:1", ROLE_FILE, "e7"),
        RelationSpec("sonata_fetter:102", "same_sonata_group", "sonata_fetter:105", ROLE_FILE, "e8"),
        RelationSpec("resonator:1304", "has_element", "element:5", ROLE_FILE, "e9"),
        RelationSpec("resonator:1304", "has_role_tag", "role_tag:2", ROLE_FILE, "e10"),
        RelationSpec("skill:130401", "mentions_term", "term:850002", SKILL_FILE, "e11"),
        RelationSpec("monster:310000010", "inhabits_area", "area:3", ROLE_FILE, "e12"),
    ]
    for idx in range(39):
        eid = f"resonator:9{idx:03d}"
        entities.append(EntitySpec(eid, "resonator", ROLE_FILE, f"9{idx:03d}", f"测试角色{idx}", f"Dummy {idx}"))
        relations.append(RelationSpec(eid, "has_element", "element:5", ROLE_FILE, f"d{idx}"))

    create_knowledge_database(
        kb_path, entities=entities, aliases=[], contexts=[], relations=relations,
        terms_db_revision=rev, source_provenance=_provenance(),
    )

    with KnowledgeBaseReader(kb_path, expected_terms_db_revision=rev) as reader:
        degs = reader._query_relation_degrees(["element:5", "skill:130401"])
        assert degs["element:5"] == 40
        assert degs["skill:130401"] == 2

        # 1. Degree damping: low-degree anchor gets full boost; high-degree hub is damped.
        target_cand = _cand("resonator:1304", "今汐", "Jinhsi", "resonator", score=0.05)
        low_deg_out, _ = reader._boost_candidates_sql("今汐和岁主降临", [target_cand], anchor_surfaces=("岁主降临",))
        hub_out, _ = reader._boost_candidates_sql("今汐和衍射", [target_cand], anchor_surfaces=("衍射",))
        low_delta = low_deg_out.candidates[0].score - target_cand.score
        hub_delta = hub_out.candidates[0].score - target_cand.score
        assert low_delta == pytest.approx(DEFAULT_GRAPH_BOOST_PER_ANCHOR)
        assert hub_delta == pytest.approx(DEFAULT_GRAPH_BOOST_PER_ANCHOR / math.log2(2 + max(0, 40 - 4)))
        assert hub_delta < low_delta

        # 2. skill_of -> resonator works, while mentions_term is forbidden.
        skill_anchor = _cand("skill:130401", "岁主降临", "Incarnation Strike", "skill", score=0.04)
        skill_nbs, _ = reader._generate_neighbors_sql("岁主降临的效果是什么", [skill_anchor], has_domain_context=True, weapon_subtypes=())
        assert [c.entity_id for c in skill_nbs] == ["resonator:1304"]
        assert skill_nbs[0].retrieval_channel == "graph_neighbor"
        assert skill_nbs[0].evidence_tier == "graph_neighbor"
        assert skill_nbs[0].lock_eligible is False
        assert skill_nbs[0].matched_source_spans == ()
        assert skill_nbs[0].graph_anchor_count == 1
        assert skill_nbs[0].score < skill_anchor.score

        # 3. Reverse skill_of / forbidden has_element / has_role_tag NEVER expand from resonator.
        res_nbs, _ = reader._generate_neighbors_sql("今汐配队攻略", [target_cand], has_domain_context=True, weapon_subtypes=())
        assert res_nbs == ()

        # 4. Bidirectional passive_of (weapon <-> weapon_passive).
        wp_anchor = _cand("weapon:21010026", "时和岁稔", "Ages of Harvest", "weapon", score=0.04)
        wp_nbs, _ = reader._generate_neighbors_sql("时和岁稔的被动效果", [wp_anchor], has_domain_context=True, weapon_subtypes=())
        assert [c.entity_id for c in wp_nbs] == ["weapon_reson:21010026"]

        passive_anchor = _cand("weapon_reson:21010026", "岁时丰稔", "Bountiful Harvest", "weapon_passive", score=0.04)
        passive_nbs, _ = reader._generate_neighbors_sql("岁时丰稔是哪把武器", [passive_anchor], has_domain_context=True, weapon_subtypes=())
        assert [c.entity_id for c in passive_nbs] == ["weapon:21010026"]

        # 5. Area upward child_of_area + unique-parent 1-step in_country fallback (never downward).
        sub_area_anchor = _cand("area:301", "今州边城", "Jinzhou Outskirts", "area", score=0.04)
        sub_area_nbs, _ = reader._generate_neighbors_sql("今州边城在哪个国家", [sub_area_anchor], has_domain_context=True, weapon_subtypes=())
        assert [c.entity_id for c in sub_area_nbs] == ["area:3", "country:1"]

        parent_anchor = _cand("area:35", "今州中枢", "Jinzhou Central", "area", score=0.04)
        assert reader._generate_neighbors_sql("今州中枢在哪里", [parent_anchor], has_domain_context=True, weapon_subtypes=())[0] == ()

        # 6. Bidirectional same_sonata_group (2pc <-> 5pc).
        sonata_2pc = _cand("sonata_fetter:102", "凌冽决断之心", "Frosty Resolve", "sonata_fetter", score=0.04)
        sonata_nbs, _ = reader._generate_neighbors_sql("凌冽决断之心套装效果", [sonata_2pc], has_domain_context=True, weapon_subtypes=())
        assert [c.entity_id for c in sonata_nbs] == ["sonata_fetter:105"]

        # 7. Homograph-suppressed everyday sentence triggers 0 neighbor candidates.
        homograph_weapon = _cand("weapon:discord", "Discord", "Discord", "weapon", zh="异响空灵", requires_domain_context=True)
        assert (
            reader._generate_neighbors_sql(
                "Hop into the Discord voice call.", [homograph_weapon], has_domain_context=False, weapon_subtypes=()
            )[0]
            == ()
        )


def test_two_hop_country_fallback_reports_empty_direct_anchor_entity_ids(tmp_path: Path):
    """2-hop area -> parent_area -> country fallback must keep ADR 0025 direct-only anchor_entity_ids."""
    terms_path = _terms_db(tmp_path / "terms.db", [TermRecord("location", "fixture", "1", "1", "今州边城", "Jinzhou")])
    rev = compute_terms_db_revision(terms_path)
    kb_path = tmp_path / "two_hop_country.db"
    create_knowledge_database(
        kb_path,
        entities=[
            EntitySpec("area:a", "area", ROLE_FILE, "a", "今州边城", "Jinzhou"),
            EntitySpec("area:b", "area", ROLE_FILE, "b", "今州城", "Jinzhou City"),
            EntitySpec("country:c", "country", ROLE_FILE, "c", "瑝珑", "Huanglong"),
        ],
        aliases=[],
        contexts=[],
        relations=[
            RelationSpec("area:a", "child_of_area", "area:b", ROLE_FILE, "e1"),
            RelationSpec("area:b", "in_country", "country:c", ROLE_FILE, "e2"),
        ],
        terms_db_revision=rev,
        source_provenance=_provenance(),
    )

    with KnowledgeBaseReader(kb_path, expected_terms_db_revision=rev) as reader:
        hits = reader.query_with_evidence("Jinzhou", max_candidates=5)
        by_id = {hit.entity_id: hit for hit in hits}
        assert set(by_id) == {"area:a", "area:b", "country:c"}
        assert by_id["area:b"].retrieval_channel == "graph_neighbor"
        assert by_id["area:b"].match_reason.graph_boosted is True
        assert by_id["area:b"].match_reason.anchor_entity_ids == ("area:a",)
        assert by_id["country:c"].retrieval_channel == "graph_neighbor"
        assert by_id["country:c"].match_reason.graph_boosted is True
        assert by_id["country:c"].match_reason.anchor_entity_ids == ()


def test_neighbor_generation_chunks_sql_variables_under_999_limit(tmp_path: Path):
    """Both 1-hop neighbor and parent-area fallback queries stay under SQLITE_LIMIT_VARIABLE_NUMBER=999."""
    import sqlite3

    seed_count = 520
    terms_path = _terms_db(tmp_path / "terms.db", [TermRecord("location", "fixture", "0", "0", "边城0", "SubArea0")])
    rev = compute_terms_db_revision(terms_path)
    kb_path = tmp_path / "chunked_neighbors.db"
    entities = [EntitySpec("country:1", "country", ROLE_FILE, "1", "瑝珑", "Huanglong")]
    relations: list[RelationSpec] = []
    candidates: list[DomainKnowledgeCandidate] = []
    for idx in range(seed_count):
        sub_id = f"area:sub_{idx:04d}"
        par_id = f"area:par_{idx:04d}"
        entities.append(EntitySpec(sub_id, "area", ROLE_FILE, f"s{idx}", f"边城{idx:04d}", f"SubArea{idx:04d}"))
        entities.append(EntitySpec(par_id, "area", ROLE_FILE, f"p{idx}", f"主城{idx:04d}", f"ParentArea{idx:04d}"))
        relations.append(RelationSpec(sub_id, "child_of_area", par_id, ROLE_FILE, f"c{idx}"))
        relations.append(RelationSpec(par_id, "in_country", "country:1", ROLE_FILE, f"ic{idx}"))
        candidates.append(
            _cand(sub_id, f"SubArea{idx:04d}", f"SubArea{idx:04d}", "area", zh=f"边城{idx:04d}", score=0.05 + idx * 1e-6)
        )
    create_knowledge_database(
        kb_path, entities=entities, aliases=[], contexts=[], relations=relations,
        terms_db_revision=rev, source_provenance=_provenance(),
    )

    with KnowledgeBaseReader(kb_path, expected_terms_db_revision=rev) as reader:
        reader._conn.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 999)
        text = " ".join(f"SubArea{idx:04d}" for idx in range(seed_count))
        nbs, nb_direct = reader._generate_neighbors_sql(
            text, candidates, has_domain_context=True, weapon_subtypes=()
        )
        assert len(nbs) == 4
        # Highest-scoring seed (sub_0519) wins globally across chunks; fallback country:1 has no direct anchor.
        assert nbs[0].entity_id == "area:par_0519"
        assert nb_direct.get("area:par_0519") == ("area:sub_0519",)
        assert "country:1" in {c.entity_id for c in nbs}
        assert "country:1" not in nb_direct
