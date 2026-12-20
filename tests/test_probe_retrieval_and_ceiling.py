"""Behavioural tests for the W1-3 retrieval-paradigm and model-ceiling probes."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from scripts import eval_quality_v2 as ev
from scripts import probe_model_ceiling as ceiling
from scripts import probe_retrieval_paradigms as rp


def _write_cards(path: Path) -> Path:
    cards = [
        {
            "entity_id": "resonator:100",
            "entity_type": "resonator",
            "zh_hans": "今汐",
            "zh_hant": "今汐",
            "en": "Jinhsi",
            "field_role": "resonator",
            "semantic_summary": "今州令尹，衍射属性共鸣者。",
            "senses": [{"text": "今州令尹", "field_role": "role_bio"}],
            "relations": [
                {"type": "has_combat_skill", "target": "skill:200", "label_zh": "流光夕影", "label_en": "Trailing Lights of Eons"},
                {"type": "uses_weapon", "target": "weapon:400", "label_zh": "长刃", "label_en": "Broadblade"},
            ],
            "surface_prior": {"今汐": 1.0, "Jinhsi": 1.0},
        },
        {
            "entity_id": "skill:200",
            "entity_type": "skill",
            "zh_hans": "流光夕影",
            "zh_hant": "流光夕影",
            "en": "Trailing Lights of Eons",
            "field_role": "combat_skill",
            "semantic_summary": "共鸣技能，造成衍射伤害。",
            "senses": [{"text": "造成衍射伤害的共鸣技能", "field_role": "skill_desc"}],
            "relations": [{"type": "skill_of", "target": "resonator:100", "label_zh": "今汐", "label_en": "Jinhsi"}],
            "surface_prior": {"流光夕影": 1.0, "Trailing Lights of Eons": 1.0},
        },
        {
            "entity_id": "weapon:400",
            "entity_type": "weapon",
            "zh_hans": "苍鳞千嶂",
            "zh_hant": "蒼鱗千嶂",
            "en": "Verdant Summit",
            "field_role": "weapon",
            "semantic_summary": "一把五星长刃武器。",
            "senses": ["长刃武器"],
            "relations": [{"type": "uses_weapon", "target": "resonator:100"}],
            "surface_prior": {"苍鳞千嶂": 1.0, "Verdant Summit": 1.0},
        },
        {
            # W1-2 entity_card.v1 shape to keep the adapter honest.
            "schema_version": "wuwaterm.entity_card.v1",
            "card_id": "area:301",
            "entity_type": "area",
            "field_role": "area",
            "names": {"zh-Hans": "门厅", "zh-Hant": "門廳", "en": "Foyer"},
            "aliases": [],
            "semantics": [
                {
                    "field_role": "introduction",
                    "source_key": "Area_301",
                    "zh-Hans": "雾隐阁上层的门厅。",
                    "zh-Hant": "霧隱閣上層的門廳。",
                    "en": "The foyer on the upper floor of Fogveil Pagoda.",
                }
            ],
            "relations": [{"type": "child_of_area", "target": "area:300", "label_zh": "雾隐阁", "label_en": "Fogveil Pagoda"}],
            "metadata": {},
        },
        {
            "schema_version": "wuwaterm.entity_card.v1",
            "card_id": "area:302",
            "entity_type": "area",
            "field_role": "area",
            "names": {"zh-Hans": "门厅", "zh-Hant": "門廳", "en": "Foyer"},
            "aliases": [],
            "semantics": [
                {
                    "field_role": "introduction",
                    "source_key": "Area_302",
                    "zh-Hans": "雾隐阁下层的门厅。",
                    "zh-Hant": "霧隱閣下層的門廳。",
                    "en": "The foyer on the lower floor of Fogveil Pagoda.",
                }
            ],
            "relations": [],
            "metadata": {},
        },
        {
            "entity_id": "resonator:103",
            "entity_type": "resonator",
            "zh_hans": "无名",
            "zh_hant": "無名",
            "en": "Nameless",
            "field_role": "resonator",
            "semantic_summary": "测试低先验声优误挂实体。",
            "senses": [],
            "relations": [],
            "aliases": [{"text": "ghostvoice", "lang": "en", "field_role": "voice_actor", "prior": 0.05}],
            "surface_prior": {"ghostvoice": 0.05},
        },
    ]
    path.write_text(
        "\n".join(json.dumps(card, ensure_ascii=False) for card in cards) + "\n",
        encoding="utf-8",
    )
    return path


def _cases(path: Path) -> Path:
    payload = {
        "dataset": "probe-fixture",
        "cases": [
            {
                "id": "q-skill",
                "category": "entity_relation",
                "query": "「流光夕影」属于哪位衍射长刃共鸣者？",
                "answerable": True,
                "expected_entity_ids": ["resonator:100"],
                "relevance": {"resonator:100": 3},
                "forbidden_entity_ids": [],
            },
            {
                "id": "q-foyer",
                "category": "ambiguous",
                "query": "门厅在哪个区域？",
                "answerable": True,
                "expected_entity_ids": ["area:301"],
                "relevance": {"area:301": 3},
                "forbidden_entity_ids": ["area:302"],
            },
            {
                "id": "q-ghost",
                "category": "low_prior",
                "query": "The ghostvoice appears in a plain sentence.",
                "answerable": False,
                "expected_entity_ids": [],
                "relevance": {},
                "forbidden_entity_ids": ["resonator:103"],
            },
        ],
    }
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return path


@pytest.fixture()
def retrieval_fixture(tmp_path: Path) -> tuple[rp.RetrievalIndex, rp.RetrievalEngine]:
    cards = _write_cards(tmp_path / "cards.jsonl")
    source = rp.load_cards_from_jsonl(cards)
    index = rp.RetrievalIndex(source, tmp_path / "index", rp.IndexConfig())
    engine = rp.RetrievalEngine(index, min_surface_prior=0.35)
    try:
        yield index, engine
    finally:
        index.close()


def test_int8_quantization_dot_and_maxsim() -> None:
    component = 1.0 / (2.0 ** 0.5)
    vector, scale = rp.quantize_vector([component, 0.0, -component, 0.0])
    assert scale == pytest.approx(component / 127.0)
    assert vector == [127, 0, -127, 0]
    assert rp.int8_dot([127, 0], [127, 0]) == 16129
    assert rp.dequantized_cosine(vector, scale, vector, scale) == pytest.approx(1.0)
    orthogonal, oscale = rp.quantize_vector([0.0, 1.0, 0.0, 0.0])
    assert rp.dequantized_cosine(vector, scale, orthogonal, oscale) == pytest.approx(0.0)

    query_tokens = [(vector, scale), (orthogonal, oscale)]
    doc_a = [(vector, scale), (orthogonal, oscale)]
    doc_b = [(orthogonal, oscale)]
    # Query tokens: v1 matches full A (1.0) + B (0.0); v2 matches A (1.0) + B (1.0).
    assert rp.maxsim_score(query_tokens, doc_a) == pytest.approx(1.0)
    assert rp.maxsim_score(query_tokens, doc_b) == pytest.approx(0.5)
    assert rp.maxsim_score(query_tokens, []) == 0.0


def test_p1_anchor_graph_and_bm25(retrieval_fixture: tuple[rp.RetrievalIndex, rp.RetrievalEngine]) -> None:
    index, engine = retrieval_fixture
    result = engine.retrieve_p1("「流光夕影」属于哪位衍射长刃共鸣者？")
    assert "skill:200" in result.entity_ids
    assert "resonator:100" in result.entity_ids[:5]
    assert result.status == "resolved"
    assert result.supply
    skill_idx = index.by_id["skill:200"]
    resonator_idx = index.by_id["resonator:100"]
    weapon_idx = index.by_id["weapon:400"]
    graph_scores, paths = index.graph_expansion(
        "「流光夕影」", {skill_idx: 1.0}, max_hops=2
    )
    assert resonator_idx in graph_scores
    assert weapon_idx in graph_scores
    assert graph_scores[resonator_idx] > graph_scores[weapon_idx]
    assert resonator_idx in paths


def test_p2_demand_resolution_ambiguity_and_abstain(
    retrieval_fixture: tuple[rp.RetrievalIndex, rp.RetrievalEngine]
) -> None:
    _index, engine = retrieval_fixture
    resolved = engine.retrieve_p2("今汐的共鸣技能叫什么？")
    assert resolved.status == "resolved"
    assert "resonator:100" in resolved.entity_ids[:3]

    ambiguous = engine.retrieve_p2("门厅在哪个区域？")
    assert ambiguous.status == "ambiguous"
    assert "area:301" in ambiguous.entity_ids
    assert "area:302" in ambiguous.entity_ids

    abstain = engine.retrieve_p2("今天天气很好，适合散步。")
    assert abstain.status == "abstain"
    assert abstain.entity_ids == []


def test_p3_dense_and_late_interaction(
    retrieval_fixture: tuple[rp.RetrievalIndex, rp.RetrievalEngine]
) -> None:
    index, engine = retrieval_fixture
    result = engine.retrieve_p3("今汐 共鸣技能 流光夕影")
    assert result.entity_ids
    assert "resonator:100" in result.entity_ids[:5] or "skill:200" in result.entity_ids[:5]
    assert result.diagnostics["late_interaction"] is True
    dense_scores, query_tokens = index.dense_search("今汐 流光夕影")
    assert dense_scores
    assert query_tokens
    top_idx = max(dense_scores, key=dense_scores.get)
    li = index.late_interaction_scores([top_idx], query_tokens)
    assert li[top_idx] > 0.0


def test_p4_low_prior_noise_gate(
    retrieval_fixture: tuple[rp.RetrievalIndex, rp.RetrievalEngine]
) -> None:
    index, engine = retrieval_fixture
    assert index.gated_anchor_matches(
        "The ghostvoice appears in a plain sentence.",
        min_prior=0.35,
        domain_context=False,
    ) == []
    result = engine.retrieve_p4("The ghostvoice appears in a plain sentence.")
    assert "resonator:103" not in result.entity_ids
    assert result.status == "abstain"
    # A clear high-prior query still passes the gate.
    clear = engine.retrieve_p4("「流光夕影」属于哪位衍射长刃共鸣者？")
    assert "resonator:100" in clear.entity_ids[:5]
    assert clear.status == "resolved"


def test_metrics_and_vps_gate() -> None:
    cases = [
        {
            "id": "a",
            "category": "c",
            "answerable": True,
            "expected_entity_ids": ["e1"],
            "relevance": {"e1": 3.0},
            "forbidden_entity_ids": [],
        },
        {
            "id": "b",
            "category": "c",
            "answerable": False,
            "expected_entity_ids": [],
            "relevance": {},
            "forbidden_entity_ids": ["f1"],
        },
    ]
    results = [
        rp.RetrievalResult(
            entity_ids=["e1"],
            scores=[1.0],
            supply=[{"entity_id": "e1", "field_role": "identity", "layer": "L1", "text": "e1 | type | name"}],
            status="resolved",
        ),
        rp.RetrievalResult(
            entity_ids=["f1"],
            scores=[0.5],
            supply=[],
            status="resolved",
        ),
    ]
    metrics = rp.evaluate_results(cases, results)
    assert metrics["recall@1"] == 1.0
    assert metrics["mrr"] == 1.0
    assert metrics["forbidden_hit_rate@5"] == 1.0

    go = rp.evaluate_vps_gate(
        rss_delta_mib=120.0, latency_p95_ms=80.0, index_disk_bytes=1024 * 1024
    )
    assert go["resource_verdict"] == "Go"
    assert "dev_net_must_fix_benefit_pending_w1_4" in go["production_default_gate"]
    no_rss = rp.evaluate_vps_gate(
        rss_delta_mib=120.1, latency_p95_ms=10.0, index_disk_bytes=0
    )
    assert no_rss["resource_verdict"] == "No-Go"
    no_latency = rp.evaluate_vps_gate(
        rss_delta_mib=10.0, latency_p95_ms=80.1, index_disk_bytes=0
    )
    assert no_latency["resource_verdict"] == "No-Go"


def test_retrieval_cli_writes_report(tmp_path: Path) -> None:
    cards = _write_cards(tmp_path / "cards.jsonl")
    cases = _cases(tmp_path / "cases.json")
    out = tmp_path / "report.json"
    rc = rp.main(
        [
            "--cases",
            str(cases),
            "--cards",
            str(cards),
            "--index-dir",
            str(tmp_path / "index"),
            "--paradigm",
            "p4",
            "--iterations",
            "1",
            "--include-cases",
            "--json-out",
            str(out),
        ]
    )
    assert rc == 0
    report = json.loads(out.read_text(encoding="utf-8"))
    assert report["schema"] == rp.SCHEMA_VERSION
    assert report["paradigms"][0]["name"] == "p4"
    assert report["paradigms"][0]["vps_gate"]["resource_verdict"] in {"Go", "No-Go"}


# ---------------------------------------------------------------------------
# Model-ceiling probe
# ---------------------------------------------------------------------------


def _write_corpus(path: Path) -> Path:
    rows = [
        {
            "id": "doc-1",
            "source": "今汐是今州令尹，她的共鸣技能是流光夕影。",
            "direction": "zh->en",
            "layer": "unseen_real",
            "split": "dev",
        },
        {
            "id": "doc-2",
            "source": "Jinhsi leads Jinzhou and wields a broadblade.",
            "direction": "en->zh",
            "layer": "unseen_real",
            "split": "dev",
        },
    ]
    path.write_text(
        "\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n",
        encoding="utf-8",
    )
    return path


def test_ceiling_dry_run_budget_and_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    corpus = _write_corpus(tmp_path / "corpus.jsonl")
    budget_out = tmp_path / "budget.json"

    def fail_call(*args: object, **kwargs: object) -> dict[str, object]:
        raise AssertionError("dry-run must never call a model endpoint")

    monkeypatch.setattr(ceiling, "call_chat_completion", fail_call)
    rc = ceiling.main(
        [
            "--corpus",
            str(corpus),
            "--arms",
            "flash_direct",
            "strong_direct",
            "--dry-run",
            "--max-requests",
            "4",
            "--json-out",
            str(budget_out),
        ]
    )
    assert rc == 0
    budget = json.loads(budget_out.read_text(encoding="utf-8"))
    assert budget["schema"] == ceiling.SCHEMA_BUDGET
    assert budget["dry_run"] is True
    assert budget["worst_case_requests"] == 4
    assert budget["estimated_total_tokens"] > 0
    assert budget["within_budget"] is True
    assert budget["estimated_prompt_tokens"] > 0

    fail_out = tmp_path / "budget-fail.json"
    rc = ceiling.main(
        [
            "--corpus",
            str(corpus),
            "--arms",
            "flash_direct",
            "--dry-run",
            "--max-requests",
            "1",
            "--json-out",
            str(fail_out),
        ]
    )
    assert rc == 2
    fail_budget = json.loads(fail_out.read_text(encoding="utf-8"))
    assert fail_budget["within_budget"] is False
    assert fail_budget["worst_case_requests"] == 2

    # Without --dry-run or --execute nothing is sent either.
    rc = ceiling.main(
        [
            "--corpus",
            str(corpus),
            "--arms",
            "flash_direct",
            "--max-requests",
            "4",
        ]
    )
    assert rc == 2


def test_ceiling_knowledge_layers_and_curated_block(
    tmp_path: Path,
) -> None:
    corpus = _write_corpus(tmp_path / "corpus.jsonl")
    docs = ceiling.load_corpus(corpus)
    cards = _write_cards(tmp_path / "cards.jsonl")
    curated_path = tmp_path / "curated.jsonl"
    curated_path.write_text(
        json.dumps({"doc_id": "doc-1", "items": ["今汐 = Jinhsi（今州令尹）"]}, ensure_ascii=False)
        + "\n",
        encoding="utf-8",
    )
    curated = ceiling.load_curated_knowledge(curated_path)
    arms = [
        ceiling.ARM_SPECS["flash_g4_l1"],
        ceiling.ARM_SPECS["flash_g4_l1_l3"],
        ceiling.ARM_SPECS["flash_g4_curated13"],
    ]
    prompts = ceiling.PromptMatrix(
        docs=docs,
        arms=arms,
        terms_db=None,
        knowledge_db=None,
        cards=cards,
        mined_knowledge=None,
        hant_aliases=None,
        knowledge_index_dir=tmp_path / "index",
        curated=curated,
        max_knowledge_chars=600,
        flash_model="flash-test",
        strong_model="strong-test",
        allow_offline_fallback=True,
        docs_by_id={doc.id: doc for doc in docs},
    )
    try:
        l1, block_l1 = prompts.build(docs[0], arms[0])
        l13, block_l13 = prompts.build(docs[0], arms[1])
        cur, block_cur = prompts.build(docs[0], arms[2])
        assert l1.messages is not None and l13.messages is not None and cur.messages is not None
        assert "[L1 names/identity]" in block_l1
        assert "[L2 semantics/fields]" not in block_l1
        assert "[L2 semantics/fields]" in block_l13
        assert "[L3 relations]" in block_l13
        assert len(block_l13) >= len(block_l1)
        assert "Curated domain knowledge" in block_cur
        assert "今汐 = Jinhsi" in block_cur
        # Same knowledge layers are cached and stable across calls.
        _again, block_again = prompts.build(docs[0], arms[1])
        assert block_again == block_l13

        budget = ceiling.precheck_budget(
            docs,
            arms,
            prompts,
            max_requests=20,
            max_estimated_tokens=0,
            completion_tokens_per_call=20,
            max_retries=0,
            dry_run=True,
        )
        assert budget["worst_case_requests"] == len(docs) * len(arms)
        assert budget["within_budget"] is True
    finally:
        prompts.close()


def test_ceiling_decision_rule() -> None:
    def records(flash: float, strong_direct: float, strong_kn: float) -> list[dict[str, object]]:
        rows: list[dict[str, object]] = []
        for doc_id in ("d1", "d2"):
            rows.extend(
                [
                    {"doc_id": doc_id, "arm": "flash_g4_l1_l3", "must_fix_count": flash},
                    {"doc_id": doc_id, "arm": "strong_direct", "must_fix_count": strong_direct},
                    {"doc_id": doc_id, "arm": "strong_l1_l3", "must_fix_count": strong_kn},
                ]
            )
        return rows

    narrow = ceiling.compute_decision(records(4.0, 3.0, 2.8))
    assert narrow["decision"] == "narrow_to_l1_and_prefer_strong"
    assert narrow["conclusion_zh"] == "知识层收窄至 L1 + 推荐强模型"
    assert narrow["comparisons"]["strong_direct_vs_flash_g4_l1_l3"]["strong_direct_not_worse"] is True
    assert narrow["comparisons"]["strong_l1_l3_vs_strong_direct"]["below_25_percent"] is True

    keep_flash = ceiling.compute_decision(records(2.0, 3.0, 2.5))
    assert keep_flash["decision"] == "keep_flash_l1_l3"

    keep_strong = ceiling.compute_decision(records(5.0, 4.0, 2.0))
    assert keep_strong["decision"] == "keep_strong_l1_l3"

    insufficient = ceiling.compute_decision(
        [{"doc_id": "d1", "arm": "strong_direct", "must_fix_count": 1}]
    )
    assert insufficient["decision"] == "insufficient_data"


def test_ceiling_blind_export_and_import_compatibility(tmp_path: Path) -> None:
    corpus = _write_corpus(tmp_path / "corpus.jsonl")
    docs = {doc.id: doc for doc in ceiling.load_corpus(corpus)}
    records: list[dict[str, object]] = []
    outputs = {
        "flash_direct": "Jinhsi is the Magistrate of Jinzhou.",
        "flash_g4": "Jinhsi is the Magistrate of Jinzhou and her Resonance Skill is Trailing Lights of Eons.",
        "flash_g4_l1_l3": "Jinhsi, Magistrate of Jinzhou, wields Trailing Lights of Eons.",
        "strong_direct": "Jinhsi serves as Magistrate of Jinzhou.",
        "strong_l1_l3": "Jinhsi, Magistrate of Jinzhou, uses Trailing Lights of Eons.",
    }
    for doc in docs.values():
        for arm, output in outputs.items():
            records.append(
                ceiling.normalize_record(
                    {
                        "doc_id": doc.id,
                        "arm": arm,
                        "layer": doc.layer,
                        "split": doc.split,
                        "direction": doc.direction,
                        "source": doc.source,
                        "final_output": output,
                        "first_pass_output": output,
                        "llm_calls": 1,
                        "prompt_tokens": 100,
                        "completion_tokens": 30,
                        "total_tokens": 130,
                        "e2e_latency_ms": 123.0,
                        "failed": False,
                    }
                )
            )
    out_dir = tmp_path / "import-out"
    written = ceiling.write_blind_compatible_runs(records, out_dir)
    assert "flash_knowledge_layers" in written
    assert "strong_vs_flash_full" in written
    blind_path = out_dir / written["flash_knowledge_layers"]["path"]
    runs = ev.read_jsonl(blind_path)
    assert {row["arm"] for row in runs} == {"direct", "prod", "candidate"}
    packets, key = ev.export_blind(runs, seed=7)
    assert len(packets) == len(docs)
    assert all(len(packet["candidates"]) == 3 for packet in packets)
    assert len(key["documents"]) == len(docs)

    # The import CLI accepts the same normalized records and writes decision state.
    results_path = tmp_path / "raw-results.jsonl"
    rows = []
    for record in records:
        row = dict(record)
        if row["arm"] == "strong_direct":
            row["must_fix_count"] = 3
        elif row["arm"] == "flash_g4_l1_l3":
            row["must_fix_count"] = 4
        elif row["arm"] == "strong_l1_l3":
            row["must_fix_count"] = 2.8
        rows.append(row)
    results_path.write_text(
        "\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n",
        encoding="utf-8",
    )
    rc = ceiling.main(
        [
            "--import-results",
            str(results_path),
            "--out-dir",
            str(tmp_path / "import-cli"),
        ]
    )
    assert rc == 0
    assert (tmp_path / "import-cli" / "results.jsonl").is_file()
    assert (tmp_path / "import-cli" / "blind_mappings.json").is_file()
