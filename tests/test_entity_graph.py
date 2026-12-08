"""Tests for 1-hop EntityGraph disambiguation and TranslationPlan/SentenceTranslator KB wiring."""

from __future__ import annotations

import asyncio
import json
import logging
import tracemalloc
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from tests.test_api_semantic_review import configure_llm
from wuwaterm.application import (
    ContextBefore,
    DocumentAnchor,
    TranslationContext,
    build_translator,
)
from wuwaterm.data_source import SourceProvenance
from wuwaterm.db import connect, initialize, insert_records
from wuwaterm.domain_knowledge import (
    DEFAULT_MAX_CANDIDATES,
    DomainKnowledgeCandidate,
    prepare_prompt_domain_knowledge_candidates,
)
from wuwaterm.entity_graph import EntityGraph, EntityNode
from wuwaterm.knowledge_builder import (
    AliasSpec,
    EntitySpec,
    RelationSpec,
    create_knowledge_database,
)
from wuwaterm.knowledge_db import KnowledgeBaseReader, compute_terms_db_revision
from wuwaterm.models import TermRecord
from wuwaterm.sentence import SentenceTranslator
from wuwaterm.term_preparation import TermReference
from wuwaterm.translation_plan import (
    DEFAULT_PROVIDER_PROFILE,
    DOMAIN_KNOWLEDGE_HEADER,
    DOMAIN_KNOWLEDGE_INSTRUCTION,
    RequestPolicy,
    TranslationPlan,
    build_translation_messages,
    build_translation_request_spec,
    render_context_instruction,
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
ITEM_FILE = "BinData/item/iteminfo.json"


def _spec(entity_id: str, entity_type: str, source_file: str, source_id: str, zh: str, en: str,
          *, gloss: str = "") -> EntitySpec:
    return EntitySpec(entity_id, entity_type, source_file, source_id, zh, en, context_gloss=gloss)


def _node(entity_id: str, entity_type: str, zh: str, en: str) -> EntityNode:
    return EntityNode(entity_id, entity_type, zh, en, "official_authoritative")


def _relation(src: str, relation_type: str, dst: str, source_file: str, evidence: str) -> RelationSpec:
    return RelationSpec(src, relation_type, dst, source_file, evidence)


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
            _spec("resonator:1603", "resonator", ROLE_FILE, "1603", "椿", "Camellya", gloss="黑海岸执花"),
            _spec("influence:10", "influence", INFLUENCE_FILE, "10", "黑海岸", "Black Shores"),
            _spec("skill:160301", "skill", SKILL_FILE, "160301", "执花", "Bloom Bearer"),
            _spec("element:1", "element", "BinData/element_info/elementinfo.json", "1", "冷凝", "Glacio",
                  gloss="冷凝属性"),
            _spec("term:850086", "term", TERM_FILE, "850086", "夜归", "Midnight Rangers",
                  gloss="守卫今州边疆的部队"),
            _spec("resonator:1", "resonator", ROLE_FILE, "1", "今汐", "Jinhsi"),
        ],
        aliases=[AliasSpec("term:850086", "夜归军团", "zh", "te_anchor", "official_derived")],
        contexts=[],
        relations=[
            _relation("resonator:1603", "belongs_to_influence", "influence:10", ROLE_FILE, "PartyId:10"),
            _relation("resonator:1603", "has_skill", "skill:160301", SKILL_FILE, "SkillId:160301"),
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
        graph = reader.entity_graph
        assert graph.node_count == 3
        assert graph.edge_count == 2
        assert {
            neighbor.entity_id for neighbor, _edge in graph.one_hop_neighbors("resonator:1603")
        } == {"influence:10", "skill:160301"}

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


def test_entity_graph_resident_memory_stays_under_3_mib():
    """Synthetic 5,000-edge graph must stay well below the 3 MiB memory ceiling."""
    nodes = [
        _node(f"entity:{idx}", "resonator" if idx % 2 == 0 else "skill", f"实体{idx}", f"Entity {idx}")
        for idx in range(3000)
    ]
    edges = [
        (f"entity:{idx % 1500}", "has_skill", f"entity:{1500 + (idx % 1500)}")
        for idx in range(5000)
    ]

    tracemalloc.start()
    try:
        before = tracemalloc.take_snapshot()
        graph = EntityGraph.from_edges(nodes=nodes, edges=edges)
        after = tracemalloc.take_snapshot()
    finally:
        tracemalloc.stop()

    assert graph.node_count == 3000
    assert graph.edge_count > 1000
    alloc_bytes = sum(max(0, s.size_diff) for s in after.compare_to(before, "lineno"))
    alloc_mib = alloc_bytes / (1024.0 * 1024.0)
    assert alloc_mib < 3.0, f"EntityGraph allocated {alloc_mib:.3f} MiB (>= 3.0 MiB)"


def test_default_empty_domain_knowledge_keeps_prompt_and_operation_identity_byte_identical():
    policy = RequestPolicy()
    text = "今汐使用冷凝攻击。"
    before = TranslationContext(before=ContextBefore(source="前文", target="Previous"))
    shared = dict(
        source_text=text,
        prepared_text=text,
        locked_text=text,
        locks=(),
        references=(TermReference(source="今汐", zh="今汐", en="Jinhsi", category="resonator"),),
        to_chinese=False,
        dictionary_identity="dict-rev-1",
    )
    base_plan = TranslationPlan(context=before, **shared)
    explicit_empty_plan = TranslationPlan(
        context=TranslationContext(
            before=ContextBefore(source="前文", target="Previous"),
            domain_knowledge_candidates=(),
        ),
        domain_knowledge_candidates=(),
        **shared,
    )

    spec_base = build_translation_request_spec(base_plan, policy=policy, model="m")
    spec_empty = build_translation_request_spec(
        explicit_empty_plan, policy=policy, model="m"
    )
    op_base = spec_base.operation_identity(policy, DEFAULT_PROVIDER_PROFILE)
    op_empty = spec_empty.operation_identity(policy, DEFAULT_PROVIDER_PROFILE)

    assert spec_base.messages == spec_empty.messages
    assert spec_base.wire_payload() == spec_empty.wire_payload()
    assert op_base.request.request_sha256 == op_empty.request.request_sha256
    assert op_base.operation_sha256 == op_empty.operation_sha256
    assert DOMAIN_KNOWLEDGE_HEADER not in spec_base.system_prompt
    assert DOMAIN_KNOWLEDGE_INSTRUCTION not in spec_base.system_prompt


def test_domain_knowledge_prompt_injection_enforces_secondary_gate_and_lock_isolation():
    glacio = _cand("element:1", "冷凝", "Glacio", "element", score=0.05, channel="short_ngram",
                   gloss="冷凝属性")
    locked_collision = _cand("resonator:1", "今汐", "Jinhsi", "resonator", score=0.09)
    ordinary_chun = _cand("resonator:1603", "椿", "Camellya", "resonator", score=0.08,
                          channel="short_ngram")
    spoofed = SimpleNamespace(
        entity_id="fake:1",
        source_surface="冷凝",
        zh="冷凝",
        en="Fake",
        entity_type="element",
        trust_tier="official_authoritative",
        retrieval_channel="short_ngram",
        score=9.9,
        context_gloss="",
        lock_eligible=True,
    )

    plan = TranslationPlan(
        source_text="今汐吃香椿并释放冷凝攻击。",
        prepared_text="今汐吃香椿并释放冷凝攻击。",
        locked_text="__WUWA_TERM_1111111111111111_0000__吃香椿并释放冷凝攻击。",
        locks=(("__WUWA_TERM_1111111111111111_0000__", "今汐", "Jinhsi"),),
        references=(),
        to_chinese=False,
        context=TranslationContext(
            domain_knowledge_candidates=(
                glacio,
                locked_collision,
                ordinary_chun,
                spoofed,  # type: ignore[arg-type]
            ),
        ),
    )

    messages = build_translation_messages(plan)
    sys_prompt = messages[0]["content"]
    user_prompt = messages[1]["content"]

    # Locks stay untouched; no candidate ever becomes a placeholder lock.
    assert len(plan.locks) == 1
    assert user_prompt == "__WUWA_TERM_1111111111111111_0000__吃香椿并释放冷凝攻击。"
    assert DOMAIN_KNOWLEDGE_INSTRUCTION in sys_prompt
    assert DOMAIN_KNOWLEDGE_HEADER in sys_prompt
    assert '"Glacio"' in sys_prompt
    # Locked collision, ordinary-word 椿 in 香椿, and spoofed lock_eligible=True are all dropped.
    kb_section = sys_prompt.split(DOMAIN_KNOWLEDGE_HEADER, 1)[1]
    assert '"Jinhsi"' not in kb_section
    assert '"Camellya"' not in kb_section
    assert '"Fake"' not in kb_section

    # Direct render_context_instruction without source_text still caps and drops spoofed entries.
    many = tuple(_cand(f"term:{i}", f"词{i}", f"T{i}", "term", score=1.0 - i * 0.01) for i in range(15))
    rendered = render_context_instruction(
        TranslationContext(domain_knowledge_candidates=(*many, spoofed)),  # type: ignore[arg-type]
        to_chinese=False,
    )
    assert rendered.count('"entity_type"') == DEFAULT_MAX_CANDIDATES
    assert '"Fake"' not in rendered

    # prepare_prompt_domain_knowledge_candidates rejects foreign objects cleanly.
    assert prepare_prompt_domain_knowledge_candidates("冷凝", [spoofed]) == ()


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
    try:
        _e0, default_plan = default_tr.plan_translation(
            "夜归释放了冷凝技能。", to_chinese=False
        )
        _e1, kb_plan = kb_tr.plan_translation(
            "夜归释放了冷凝技能。", to_chinese=False
        )
        assert default_plan is not None and kb_plan is not None
        assert default_plan.domain_knowledge_candidates == ()
        assert default_plan.locks == kb_plan.locks
        assert len(kb_plan.domain_knowledge_candidates) >= 2
        assert all(
            c.lock_eligible is False for c in kb_plan.domain_knowledge_candidates
        )
        kb_spec = kb_tr.build_request_spec(kb_plan)
        assert DOMAIN_KNOWLEDGE_HEADER in kb_spec.system_prompt
        assert "Glacio" in kb_spec.system_prompt
        assert "Midnight Rangers" in kb_spec.system_prompt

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
        wire_sys = captured[0]["messages"][0]["content"]
        assert DOMAIN_KNOWLEDGE_HEADER in wire_sys
        assert "Camellya" in wire_sys
        assert "[1-hop:" in wire_sys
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
            assert plan_missing.domain_knowledge_candidates == ()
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
            assert plan_bad.domain_knowledge_candidates == ()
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
            _spec("resonator:1203", "resonator", ROLE_FILE, "1203", "安可", "Encore",
                  gloss="黑海岸成员安可 | Encore of the Black Shores"),
            _spec("term:850082", "term", TERM_FILE, "850082", "声骸", "Echo",
                  gloss="残象声骸 | Echo frequency"),
            _spec("item:500001", "item", ITEM_FILE, "500001", "调谐器", "Tuner",
                  gloss="调谐声骸副词条 | Tunes Echo sub-stats"),
            _spec("influence:10", "influence", INFLUENCE_FILE, "10", "黑海岸", "Black Shores"),
            _spec("skill:120301", "skill", SKILL_FILE, "120301", "咩咩大暴走", "Cosmos Rave"),
        ],
        aliases=[
            AliasSpec("resonator:1203", "Encore", "en", "nickname", "official_derived"),
            AliasSpec("term:850082", "Echo", "en", "te_anchor", "official_derived"),
            AliasSpec("item:500001", "Tuner", "en", "te_anchor", "official_derived"),
        ],
        contexts=[],
        relations=[
            _relation("resonator:1203", "belongs_to_influence", "influence:10", ROLE_FILE, "PartyId:10"),
            _relation("resonator:1203", "has_skill", "skill:120301", SKILL_FILE, "SkillId:120301"),
            _relation("term:850082", "references_term", "item:500001", TERM_FILE, "Term:850082"),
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

    # 3. End-to-end SentenceTranslator plan_translation stays clean on lowercase encore.
    translator = SentenceTranslator(terms_path, knowledge_db_path=kb_path)
    try:
        _exact, neg_plan = translator.plan_translation(
            "The audience applauded loudly and asked for an encore.",
            to_chinese=True,
        )
        assert neg_plan is not None
        assert neg_plan.domain_knowledge_candidates == ()
        neg_msgs = build_translation_messages(neg_plan)
        assert DOMAIN_KNOWLEDGE_HEADER not in neg_msgs[0]["content"]
    finally:
        translator.close_knowledge_reader()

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
    sys_prompt = build_translation_messages(plan_forged)[0]["content"]
    assert DOMAIN_KNOWLEDGE_HEADER not in sys_prompt
    assert "黑海岸成员安可" not in sys_prompt
    assert prepare_prompt_domain_knowledge_candidates("", [forged_lower]) == ()
    assert (
        DOMAIN_KNOWLEDGE_HEADER
        not in render_context_instruction(
            TranslationContext(domain_knowledge_candidates=(forged_lower,)),
            to_chinese=True,
        )
    )


def test_entity_graph_degree_damping_and_controlled_one_hop_neighbor_generation():
    import math
    from wuwaterm.entity_graph import DEFAULT_GRAPH_BOOST_PER_ANCHOR

    # Build a graph with both a low-degree specific anchor (deg=2) and a
    # high-degree hub anchor (deg=40), plus all whitelisted and forbidden edge types.
    nodes = [
        _node("resonator:1304", "resonator", "今汐", "Jinhsi"),
        _node("skill:130401", "skill", "岁主降临", "Incarnation Strike"),
        _node("resonant_chain:13041", "resonant_chain", "龙吟初鸣", "Dragon's Chant"),
        _node("weapon:21010026", "weapon", "时和岁稔", "Ages of Harvest"),
        _node("weapon_reson:21010026", "weapon_passive", "岁时丰稔", "Bountiful Harvest"),
        _node("area:3", "area", "今州城", "Jinzhou"),
        _node("area:301", "area", "今州边城", "Jinzhou Outskirts"),
        _node("area:35", "area", "今州中枢", "Jinzhou Central"),
        _node("country:1", "country", "瑝珑", "Huanglong"),
        _node("sonata_fetter:102", "sonata_fetter", "凌冽决断之心", "Frosty Resolve"),
        _node("sonata_fetter:105", "sonata_fetter", "凌冽决断之心", "Frosty Resolve"),
        _node("element:5", "element", "衍射", "Spectro"),
        _node("role_tag:2", "role_tag", "主力输出", "Main Damage Dealer"),
        _node("term:850002", "term", "韶光", "Incandescence"),
        _node("monster:310000010", "monster", "啸叫种残象", "Whisperin TD"),
        _node("weapon:discord", "weapon", "异响空灵", "Discord"),
        _node("weapon_reson:discord", "weapon_passive", "空灵回响", "Discordant Note"),
    ]
    edges = [
        ("skill:130401", "skill_of", "resonator:1304"),
        ("resonant_chain:13041", "chain_of", "resonator:1304"),
        ("weapon_reson:21010026", "passive_of", "weapon:21010026"),
        ("weapon_reson:discord", "passive_of", "weapon:discord"),
        ("area:301", "child_of_area", "area:3"),
        ("area:3", "child_of_area", "area:35"),
        ("area:3", "in_country", "country:1"),
        ("sonata_fetter:102", "same_sonata_group", "sonata_fetter:105"),
        # Forbidden edges for neighbor generation:
        ("resonator:1304", "has_element", "element:5"),
        ("resonator:1304", "has_role_tag", "role_tag:2"),
        ("skill:130401", "mentions_term", "term:850002"),
        ("monster:310000010", "inhabits_area", "area:3"),
    ]
    # Add 39 dummy resonators attached to element:5 so element:5 has degree 40.
    for idx in range(39):
        eid = f"resonator:9{idx:03d}"
        nodes.append(_node(eid, "resonator", f"测试角色{idx}", f"Dummy {idx}"))
        edges.append((eid, "has_element", "element:5"))

    graph = EntityGraph.from_edges(nodes=nodes, edges=edges)
    assert graph.node_degree("element:5") == 40
    assert graph.node_degree("skill:130401") == 2

    # 1. Degree damping: low-degree anchor gets full boost; high-degree hub is damped.
    target_cand = _cand("resonator:1304", "今汐", "Jinhsi", "resonator", score=0.05)
    low_deg_out = graph.boost_candidates(
        "今汐和岁主降临", [target_cand], anchor_entity_ids=("skill:130401",)
    )
    hub_out = graph.boost_candidates(
        "今汐和衍射", [target_cand], anchor_entity_ids=("element:5",)
    )
    low_delta = low_deg_out.candidates[0].score - target_cand.score
    hub_delta = hub_out.candidates[0].score - target_cand.score
    assert low_delta == pytest.approx(DEFAULT_GRAPH_BOOST_PER_ANCHOR)
    assert hub_delta == pytest.approx(
        DEFAULT_GRAPH_BOOST_PER_ANCHOR / math.log2(2 + max(0, 40 - 4))
    )
    assert hub_delta < low_delta

    # 2. skill_of -> resonator works, while mentions_term is forbidden.
    skill_anchor = _cand("skill:130401", "岁主降临", "Incarnation Strike", "skill", score=0.04)
    skill_nbs = graph.generate_neighbor_candidates("岁主降临的效果是什么", [skill_anchor])
    assert [c.entity_id for c in skill_nbs] == ["resonator:1304"]
    assert skill_nbs[0].retrieval_channel == "graph_neighbor"
    assert skill_nbs[0].evidence_tier == "graph_neighbor"
    assert skill_nbs[0].lock_eligible is False
    assert skill_nbs[0].matched_source_spans == ()
    assert skill_nbs[0].graph_anchor_count == 1
    assert skill_nbs[0].score < skill_anchor.score

    # 3. Reverse skill_of / forbidden has_element / has_role_tag NEVER expand from resonator.
    res_nbs = graph.generate_neighbor_candidates("今汐配队攻略", [target_cand])
    assert res_nbs == ()

    # 4. Bidirectional passive_of (weapon <-> weapon_passive).
    wp_anchor = _cand("weapon:21010026", "时和岁稔", "Ages of Harvest", "weapon", score=0.04)
    wp_nbs = graph.generate_neighbor_candidates("时和岁稔的被动效果", [wp_anchor])
    assert [c.entity_id for c in wp_nbs] == ["weapon_reson:21010026"]

    passive_anchor = _cand("weapon_reson:21010026", "岁时丰稔", "Bountiful Harvest", "weapon_passive", score=0.04)
    passive_nbs = graph.generate_neighbor_candidates("岁时丰稔是哪把武器", [passive_anchor])
    assert [c.entity_id for c in passive_nbs] == ["weapon:21010026"]

    # 5. Area upward child_of_area + unique-parent 1-step in_country fallback (never downward).
    sub_area_anchor = _cand("area:301", "今州边城", "Jinzhou Outskirts", "area", score=0.04)
    sub_area_nbs = graph.generate_neighbor_candidates("今州边城在哪个国家", [sub_area_anchor])
    assert [c.entity_id for c in sub_area_nbs] == ["area:3", "country:1"]

    # Parent area:35 must NOT expand downward to area:3 or area:301.
    parent_anchor = _cand("area:35", "今州中枢", "Jinzhou Central", "area", score=0.04)
    assert graph.generate_neighbor_candidates("今州中枢在哪里", [parent_anchor]) == ()

    # 6. Bidirectional same_sonata_group (2pc <-> 5pc).
    sonata_2pc = _cand("sonata_fetter:102", "凌冽决断之心", "Frosty Resolve", "sonata_fetter", score=0.04)
    sonata_nbs = graph.generate_neighbor_candidates("凌冽决断之心套装效果", [sonata_2pc])
    assert [c.entity_id for c in sonata_nbs] == ["sonata_fetter:105"]

    # 7. Homograph-suppressed everyday sentence triggers 0 neighbor candidates.
    homograph_weapon = _cand("weapon:discord", "Discord", "Discord", "weapon", zh="异响空灵",
                             requires_domain_context=True)
    assert (
        graph.generate_neighbor_candidates(
            "Hop into the Discord voice call.",
            [homograph_weapon],
            has_domain_context=False,
        )
        == ()
    )
