"""Behavioural tests for the W1-3 retrieval-paradigm and model-ceiling probes."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import httpx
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


def test_external_vectors_change_rebuilds_cache(tmp_path: Path) -> None:
    cards = _write_cards(tmp_path / "cards.jsonl")
    source = rp.load_cards_from_jsonl(cards)
    vectors_path = tmp_path / "vectors.jsonl"
    index_dir = tmp_path / "index"

    def write_vectors(primary: list[int]) -> None:
        rows = []
        for card in source.cards:
            vector = primary if card.entity_id == "resonator:100" else [0, 0, 0, 0, 1, 0, 0, 0]
            rows.append(
                json.dumps(
                    {"entity_id": card.entity_id, "vector": vector, "scale": 1.0},
                    ensure_ascii=False,
                )
            )
        vectors_path.write_text("\n".join(rows) + "\n", encoding="utf-8")

    write_vectors([1, 0, 0, 0, 0, 0, 0, 0])
    config = rp.IndexConfig(dense_dim=8, token_dim=4, vectors_path=vectors_path)
    index1 = rp.RetrievalIndex(source, index_dir, config)
    try:
        index1.ensure_dense_loaded()
        manifest1 = json.loads((index_dir / "manifest.json").read_text(encoding="utf-8"))
        resonator_idx = index1.by_id["resonator:100"]
        old_blob = index1._dense_vectors[resonator_idx]
        assert manifest1["vector_source"] == "precomputed_jsonl"
        assert manifest1["encoder"] == "hash_char_ngram_v1"
        assert manifest1["vectors_sha256"]
        old_sha = manifest1["vectors_sha256"]
    finally:
        index1.close()

    write_vectors([0, 1, 0, 0, 0, 0, 0, 0])
    index2 = rp.RetrievalIndex(
        source, index_dir, rp.IndexConfig(dense_dim=8, token_dim=4, vectors_path=vectors_path)
    )
    try:
        index2.ensure_dense_loaded()
        manifest2 = json.loads((index_dir / "manifest.json").read_text(encoding="utf-8"))
        resonator_idx = index2.by_id["resonator:100"]
        assert manifest2["vectors_sha256"] != old_sha
        assert index2._dense_vectors[resonator_idx] != old_blob
    finally:
        index2.close()


def test_all_paradigms_dense_load_ms_excludes_sparse_queries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cards = _write_cards(tmp_path / "cards.jsonl")
    cases = _cases(tmp_path / "cases.json")
    values = iter(
        [
            0.0,  # start_load
            0.1,  # load_ms_sparse
            1.0, 1.1, 1.2, 1.3, 1.4, 1.5,  # P1 timed queries (sparse group)
            2.0, 2.1, 2.2, 2.3, 2.4, 2.5,  # P2 timed queries (sparse group)
            3.0,  # dense_load_started
            3.1,  # dense load finished
            4.0, 4.1, 4.2, 4.3, 4.4, 4.5,  # P3 timed queries
            5.0, 5.1, 5.2, 5.3, 5.4, 5.5,  # P4 timed queries
        ]
    )
    monkeypatch.setattr(
        rp, "time", SimpleNamespace(perf_counter=lambda: next(values))
    )
    out = tmp_path / "all-load-ms.json"
    rc = rp.main(
        [
            "--cases",
            str(cases),
            "--cards",
            str(cards),
            "--index-dir",
            str(tmp_path / "index"),
            "--paradigm",
            "all",
            "--iterations",
            "1",
            "--json-out",
            str(out),
        ]
    )
    assert rc == 0
    report = json.loads(out.read_text(encoding="utf-8"))
    by_name = {item["name"]: item for item in report["paradigms"]}
    assert by_name["p1"]["performance"]["load_ms"] == 100.0
    assert by_name["p2"]["performance"]["load_ms"] == 100.0
    # Sparse load 100 ms + dense load 100 ms; P1/P2 query times are excluded.
    assert by_name["p3"]["performance"]["load_ms"] == 200.0
    assert by_name["p4"]["performance"]["load_ms"] == 200.0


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
        rss_delta_mib=120.0,
        latency_p95_ms=80.0,
        index_disk_bytes=1024 * 1024,
        latency_samples=10,
        resource_group="p3_p4_with_dense_int8",
    )
    assert go["resource_verdict"] == "Go"
    assert go["resource_group"] == "p3_p4_with_dense_int8"
    assert "dev_net_must_fix_benefit_pending_w1_4" in go["production_default_gate"]
    no_rss = rp.evaluate_vps_gate(
        rss_delta_mib=120.1,
        latency_p95_ms=10.0,
        index_disk_bytes=0,
        latency_samples=10,
    )
    assert no_rss["resource_verdict"] == "No-Go"
    no_latency = rp.evaluate_vps_gate(
        rss_delta_mib=10.0,
        latency_p95_ms=80.1,
        index_disk_bytes=0,
        latency_samples=10,
    )
    assert no_latency["resource_verdict"] == "No-Go"
    no_samples = rp.evaluate_vps_gate(
        rss_delta_mib=1.0,
        latency_p95_ms=0.0,
        index_disk_bytes=0,
        latency_samples=0,
    )
    assert no_samples["resource_verdict"] == "No-Go"
    assert no_samples["latency_gate"] == "fail"
    assert no_samples["sample_gate"] == "fail"
    assert no_samples["sample_error"] == "no_latency_samples"
    assert no_samples["production_default_gate"] == "resource_no_go"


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
    assert report["paradigms"][0]["vps_gate"]["latency_samples"] == 3
    assert report["paradigms"][0]["performance"]["resource_group"] == "p3_p4_with_dense_int8"

    all_out = tmp_path / "all.json"
    rc = rp.main(
        [
            "--cases",
            str(cases),
            "--cards",
            str(cards),
            "--index-dir",
            str(tmp_path / "index"),
            "--paradigm",
            "all",
            "--iterations",
            "1",
            "--json-out",
            str(all_out),
        ]
    )
    assert rc == 0
    all_report = json.loads(all_out.read_text(encoding="utf-8"))
    by_name = {item["name"]: item for item in all_report["paradigms"]}
    for name in ("p1", "p2"):
        perf = by_name[name]["performance"]
        assert perf["resource_group"] == "p1_p2_fts_only"
        assert perf["dense_index_loaded"] is False
        assert set(perf["index_artifacts"]) == {"fts5"}
        assert by_name[name]["vps_gate"]["resource_group"] == "p1_p2_fts_only"
        assert by_name[name]["vps_gate"]["latency_samples"] == 3
    for name in ("p3", "p4"):
        perf = by_name[name]["performance"]
        assert perf["resource_group"] == "p3_p4_with_dense_int8"
        assert perf["dense_index_loaded"] is True
        assert {"fts5", "dense", "tokens"} <= set(perf["index_artifacts"])
        assert by_name[name]["vps_gate"]["resource_group"] == "p3_p4_with_dense_int8"
    assert by_name["p1"]["performance"]["index_disk_bytes"] < by_name["p4"]["performance"]["index_disk_bytes"]
    assert by_name["p1"]["vps_gate"]["latency_samples"] == 3

    bad_out = tmp_path / "zero-iterations.json"
    rc = rp.main(
        [
            "--cases",
            str(cases),
            "--cards",
            str(cards),
            "--index-dir",
            str(tmp_path / "index"),
            "--paradigm",
            "p1",
            "--iterations",
            "0",
            "--json-out",
            str(bad_out),
        ]
    )
    assert rc == 2
    assert not bad_out.exists()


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
            "--max-estimated-tokens",
            "200000",
            "--max-output-tokens",
            "64",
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
    assert budget["max_output_tokens"] == 64
    assert budget["token_cap_enforced"] is True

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

    token_fail_out = tmp_path / "budget-token-fail.json"
    rc = ceiling.main(
        [
            "--corpus",
            str(corpus),
            "--arms",
            "flash_direct",
            "--dry-run",
            "--max-requests",
            "10",
            "--max-estimated-tokens",
            "1",
            "--json-out",
            str(token_fail_out),
        ]
    )
    assert rc == 2
    token_fail = json.loads(token_fail_out.read_text(encoding="utf-8"))
    assert token_fail["within_budget"] is False
    assert token_fail["within_tokens"] is False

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

    # Live execution without a positive token cap fails closed before any request.
    rc = ceiling.main(
        [
            "--corpus",
            str(corpus),
            "--arms",
            "flash_direct",
            "--execute",
            "--max-requests",
            "4",
            "--out-dir",
            str(tmp_path / "live-no-cap"),
        ]
    )
    assert rc == 2
    assert not (tmp_path / "live-no-cap" / "results.jsonl").exists()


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
            max_estimated_tokens=100000,
            max_output_tokens=20,
            max_retries=0,
            dry_run=True,
        )
        assert budget["worst_case_requests"] == len(docs) * len(arms)
        assert budget["within_budget"] is True
        assert budget["token_cap_enforced"] is True
    finally:
        prompts.close()


def test_ceiling_decision_rule() -> None:
    def records(
        flash: int, strong_direct: int, strong_kn: int, *, docs: tuple[str, ...] = ("d1", "d2")
    ) -> list[dict[str, object]]:
        rows: list[dict[str, object]] = []
        for doc_id in docs:
            rows.extend(
                [
                    {"doc_id": doc_id, "arm": "flash_g4_l1_l3", "must_fix_count": flash},
                    {"doc_id": doc_id, "arm": "strong_direct", "must_fix_count": strong_direct},
                    {"doc_id": doc_id, "arm": "strong_l1_l3", "must_fix_count": strong_kn},
                ]
            )
        return rows

    narrow = ceiling.compute_decision(records(5, 4, 4))
    assert narrow["decision"] == "narrow_to_l1_and_prefer_strong"
    assert narrow["conclusion_zh"] == "知识层收窄至 L1 + 推荐强模型"
    assert narrow["comparisons"]["strong_direct_vs_flash_g4_l1_l3"]["strong_direct_not_worse"] is True
    assert narrow["comparisons"]["strong_l1_l3_vs_strong_direct"]["below_25_percent"] is True

    # Exactly 25% (4 -> 3) must not slip below the threshold via float rounding.
    exactly_25 = ceiling.compute_decision(
        records(4, 4, 3, docs=("d1",))
    )
    comparison = exactly_25["comparisons"]["strong_l1_l3_vs_strong_direct"]
    assert comparison["reduction_ratio"] == 0.25
    assert comparison["below_25_percent"] is False
    assert exactly_25["decision"] == "keep_strong_l1_l3"

    just_under_25 = ceiling.compute_decision(
        [
            {"doc_id": "d1", "arm": "flash_g4_l1_l3", "must_fix_count": 5},
            {"doc_id": "d1", "arm": "strong_direct", "must_fix_count": 5},
            {"doc_id": "d1", "arm": "strong_l1_l3", "must_fix_count": 4},
        ]
    )
    assert just_under_25["comparisons"]["strong_l1_l3_vs_strong_direct"]["below_25_percent"] is True
    assert just_under_25["decision"] == "narrow_to_l1_and_prefer_strong"

    keep_flash = ceiling.compute_decision(records(2, 3, 2))
    assert keep_flash["decision"] == "keep_flash_l1_l3"

    keep_strong = ceiling.compute_decision(records(5, 4, 2))
    assert keep_strong["decision"] == "keep_strong_l1_l3"

    insufficient = ceiling.compute_decision(
        [{"doc_id": "d1", "arm": "strong_direct", "must_fix_count": 1}]
    )
    assert insufficient["decision"] == "insufficient_data"


def test_ceiling_review_budget_and_max_output_cap(tmp_path: Path) -> None:
    docs = ceiling.load_corpus(_write_corpus(tmp_path / "corpus.jsonl"))
    cards = _write_cards(tmp_path / "cards.jsonl")
    arms = [
        ceiling.ARM_SPECS["flash_g4_l1_l3"],
        ceiling.ARM_SPECS["flash_g4_l1_l3_semantic_review"],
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
        curated={},
        max_knowledge_chars=600,
        flash_model="flash-test",
        strong_model="strong-test",
        allow_offline_fallback=True,
        docs_by_id={doc.id: doc for doc in docs},
    )
    try:
        budget = ceiling.precheck_budget(
            docs,
            arms,
            prompts,
            max_requests=20,
            max_estimated_tokens=100000,
            max_output_tokens=64,
            max_retries=0,
            dry_run=True,
        )
        semantic = [
            row for row in budget["per_document"] if row["arm"] == arms[1].name
        ]
        assert len(semantic) == len(docs)
        for row in semantic:
            assert row["translation_attempts"] == 1
            assert row["review_calls"] == 1
            assert row["calls"] == 2
            assert row["translation_prompt_tokens_estimate"] > 0
            assert row["review_prompt_tokens_estimate"] > 0
            assert row["completion_tokens_estimate"] == 2 * 64
            assert row["prompt_tokens_estimate"] == (
                row["translation_prompt_tokens_estimate"]
                + row["review_prompt_tokens_estimate"]
            )
        direct_arm = arms[0]
        direct_built, _ = prompts.build(docs[0], direct_arm)
        direct_row = next(
            row
            for row in budget["per_document"]
            if row["doc_id"] == "doc-1" and row["arm"] == direct_arm.name
        )
        assert direct_row["translation_prompt_tokens_estimate"] == ceiling.upper_bound_messages_tokens(
            direct_built.messages
        )
        assert ceiling.estimate_semantic_review_prompt_tokens(
            docs[0], "knowledge " * 50, 64
        ) > ceiling.estimate_semantic_review_prompt_tokens(docs[0], "", 64)
        lock_restore = ceiling.LockRestore(
            (("__T__", "长术语", "very long restored term"),), to_en=True
        )
        assert ceiling.estimate_semantic_review_prompt_tokens(
            docs[0], "", 64, lock_restore=lock_restore
        ) > ceiling.estimate_semantic_review_prompt_tokens(docs[0], "", 64)
        with pytest.raises(ceiling.CeilingProbeError):
            ceiling.precheck_budget(
                docs,
                arms,
                prompts,
                max_requests=20,
                max_estimated_tokens=100000,
                max_output_tokens=0,
                max_retries=0,
                dry_run=True,
            )
    finally:
        prompts.close()


class _StaticPromptMatrix:
    def __init__(self, prompts: dict[str, ceiling.BuiltPrompt]):
        self.prompts = prompts

    def build(
        self, doc: ceiling.CeilingDoc, arm: ceiling.ArmSpec
    ) -> tuple[ceiling.BuiltPrompt, str]:
        return self.prompts[arm.name], ""


def test_ceiling_g4_placeholder_restore_and_first_pass_before_review(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    doc = ceiling.CeilingDoc(id="d1", source="今汐是令尹。", direction="zh->en")
    arm = ceiling.ARM_SPECS["flash_g4_l1_l3_semantic_review"]
    lock = ("__WUWA_TERM_TEST__", "今汐", "Jinhsi")
    built = ceiling.BuiltPrompt(
        messages=[
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "今汐是令尹。"},
        ],
        metadata={"assembly": "test"},
        lock_restore=ceiling.LockRestore((lock,), to_en=True),
    )
    prompts = _StaticPromptMatrix({arm.name: built})
    endpoint = ceiling.ModelEndpoint("flash", "http://localhost:1/v1", "m")
    calls: list[dict[str, object]] = []

    def fake_call(
        endpoint_obj: ceiling.ModelEndpoint,
        messages: list[dict[str, str]],
        *,
        timeout_seconds: float,
        max_output_tokens: int,
    ) -> dict[str, object]:
        calls.append({"messages": messages, "max_output_tokens": max_output_tokens})
        if len(calls) == 1:
            assert max_output_tokens == 128
            return {
                "content": "__WUWA_TERM_TEST__ 是令尹。",
                "prompt_tokens": 10,
                "completion_tokens": 5,
                "total_tokens": 15,
                "latency_ms": 1.0,
                "response_model": "m",
            }
        payload = json.loads(messages[-1]["content"])
        assert payload["draft"] == "Jinhsi 是令尹。"
        assert "__WUWA_TERM_TEST__" not in json.dumps(payload, ensure_ascii=False)
        return {
            "content": "Jinhsi 是今州令尹。",
            "prompt_tokens": 12,
            "completion_tokens": 4,
            "total_tokens": 16,
            "latency_ms": 1.0,
            "response_model": "m",
        }

    monkeypatch.setattr(ceiling, "call_chat_completion", fake_call)
    budget = ceiling.LiveBudget(max_requests=5, max_total_tokens=10000)
    records = ceiling.execute_matrix(
        docs=[doc],
        arms=[arm],
        prompts=prompts,
        endpoints={"flash": endpoint},
        budget=budget,
        timeout_seconds=1.0,
        max_retries=0,
        max_output_tokens=128,
        out_dir=tmp_path,
    )
    record = records[0]
    assert record["failed"] is False
    assert record["first_pass_output"] == "Jinhsi 是令尹。"
    assert record["final_output"] == "Jinhsi 是今州令尹。"
    assert record["llm_calls"] == 2
    assert len(calls) == 2
    assert budget.requests == 2
    assert budget.total_tokens == 31

    def missing_lock_call(
        endpoint_obj: ceiling.ModelEndpoint,
        messages: list[dict[str, str]],
        *,
        timeout_seconds: float,
        max_output_tokens: int,
    ) -> dict[str, object]:
        calls.append({"messages": messages, "max_output_tokens": max_output_tokens})
        return {
            "content": "没有占位符。",
            "prompt_tokens": 10,
            "completion_tokens": 3,
            "total_tokens": 13,
            "latency_ms": 1.0,
            "response_model": "m",
        }

    calls.clear()
    monkeypatch.setattr(ceiling, "call_chat_completion", missing_lock_call)
    budget2 = ceiling.LiveBudget(max_requests=5, max_total_tokens=10000)
    records2 = ceiling.execute_matrix(
        docs=[doc],
        arms=[arm],
        prompts=prompts,
        endpoints={"flash": endpoint},
        budget=budget2,
        timeout_seconds=1.0,
        max_retries=0,
        max_output_tokens=128,
        out_dir=tmp_path,
    )
    failed = records2[0]
    assert failed["failed"] is True
    assert failed["error_code"] == "placeholder_restore_failed"
    assert failed["final_output"] == ""
    assert failed["first_pass_output"] is None
    assert failed["llm_calls"] == 1
    assert len(calls) == 1
    assert budget2.requests == 1


def test_ceiling_request_accounting_and_sanitized_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    doc1 = ceiling.CeilingDoc(id="d1", source="first", direction="zh->en")
    doc2 = ceiling.CeilingDoc(id="d2", source="second", direction="zh->en")
    arm = ceiling.ARM_SPECS["flash_direct"]
    built = ceiling.BuiltPrompt(
        messages=[{"role": "user", "content": "first"}],
        metadata={"assembly": "direct"},
    )
    prompts = _StaticPromptMatrix({arm.name: built})
    endpoint = ceiling.ModelEndpoint("flash", "http://localhost:1/v1", "m")
    calls: list[int] = []
    fake_ip = ".".join(("198", "51", "100", "7"))

    def failing_call(
        endpoint_obj: ceiling.ModelEndpoint,
        messages: list[dict[str, str]],
        *,
        timeout_seconds: float,
        max_output_tokens: int,
    ) -> dict[str, object]:
        calls.append(1)
        raise RuntimeError(
            f"POST https://api.example.invalid/v1/chat?api_key=secret {fake_ip} failed"
        )

    monkeypatch.setattr(ceiling, "call_chat_completion", failing_call)
    budget = ceiling.LiveBudget(max_requests=5, max_total_tokens=10000)
    record = ceiling.execute_matrix(
        docs=[doc1],
        arms=[arm],
        prompts=prompts,
        endpoints={"flash": endpoint},
        budget=budget,
        timeout_seconds=1.0,
        max_retries=0,
        max_output_tokens=64,
        out_dir=tmp_path,
    )[0]
    assert budget.requests == 1
    assert len(calls) == 1
    assert record["failed"] is True
    assert record["error_code"] == "RuntimeError"
    detail = str(record["error_detail"])
    assert "https://" not in detail
    assert "api.example.invalid" not in detail
    assert "secret" not in detail
    assert fake_ip not in detail
    assert "<redacted-url>" in detail

    calls.clear()

    def good_call(
        endpoint_obj: ceiling.ModelEndpoint,
        messages: list[dict[str, str]],
        *,
        timeout_seconds: float,
        max_output_tokens: int,
    ) -> dict[str, object]:
        calls.append(1)
        return {
            "content": "translated",
            "prompt_tokens": 1,
            "completion_tokens": 1,
            "total_tokens": 2,
            "latency_ms": 1.0,
            "response_model": "m",
        }

    monkeypatch.setattr(ceiling, "call_chat_completion", good_call)
    tight = ceiling.LiveBudget(max_requests=5, max_total_tokens=200)
    with pytest.raises(ceiling.BudgetError):
        ceiling.execute_matrix(
            docs=[doc1, doc2],
            arms=[arm],
            prompts=prompts,
            endpoints={"flash": endpoint},
            budget=tight,
            timeout_seconds=1.0,
            max_retries=0,
            max_output_tokens=60,
            out_dir=tmp_path,
        )
    assert len(calls) == 1
    assert tight.requests == 1


def test_ceiling_byte_upper_bound_reservation_and_unverified_usage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    messages = [
        {"role": "system", "content": "系统说明"},
        {"role": "user", "content": "abc"},
    ]
    expected_bound = (
        sum(
            len(str(msg["role"]).encode("utf-8"))
            + len(str(msg["content"]).encode("utf-8"))
            + 16
            for msg in messages
        )
        + 32
    )
    assert ceiling.upper_bound_messages_tokens(messages) == expected_bound
    assert ceiling.upper_bound_messages_tokens([]) == 0

    captured: dict[str, object] = {}

    class NoUsageResponse:
        status_code = 200

        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, object]:
            return {
                "choices": [{"message": {"content": "ok"}}],
                "model": "m",
            }

    class FakeClient:
        def __init__(self, *args: object, **kwargs: object) -> None:
            pass

        def __enter__(self) -> "FakeClient":
            return self

        def __exit__(self, *args: object) -> bool:
            return False

        def post(
            self,
            url: str,
            headers: dict[str, str] | None = None,
            json: dict[str, object] | None = None,
        ) -> NoUsageResponse:
            captured["payload"] = json
            return NoUsageResponse()

    monkeypatch.setattr(httpx, "Client", FakeClient)
    result = ceiling.call_chat_completion(
        ceiling.ModelEndpoint("flash", "http://localhost:8080/v1", "m"),
        messages,
        timeout_seconds=1.0,
        max_output_tokens=64,
    )
    assert result["usage_unverified"] is True
    assert result["prompt_tokens"] == expected_bound
    assert result["completion_tokens"] == 64
    assert result["total_tokens"] == expected_bound + 64
    payload = captured["payload"]
    assert isinstance(payload, dict)
    assert payload["max_tokens"] == 64

    long_doc = ceiling.CeilingDoc(id="long", source="x" * 200, direction="zh->en")
    arm = ceiling.ARM_SPECS["flash_direct"]
    built = ceiling.BuiltPrompt(
        messages=[
            {"role": "user", "content": "x" * 200},
        ],
        metadata={"assembly": "direct"},
    )
    prompts = _StaticPromptMatrix({arm.name: built})
    endpoint = ceiling.ModelEndpoint("flash", "http://localhost:1/v1", "m")
    bound = ceiling.upper_bound_messages_tokens(built.messages)
    assert bound == len("user") + 200 + 16 + 32
    calls: list[dict[str, object]] = []

    def good_call(
        endpoint_obj: ceiling.ModelEndpoint,
        request_messages: list[dict[str, str]],
        *,
        timeout_seconds: float,
        max_output_tokens: int,
    ) -> dict[str, object]:
        calls.append(
            {
                "messages": request_messages,
                "max_output_tokens": max_output_tokens,
            }
        )
        return {
            "content": "translated",
            "prompt_tokens": 10,
            "completion_tokens": 5,
            "total_tokens": 15,
            "latency_ms": 1.0,
            "response_model": "m",
            "usage_unverified": False,
        }

    monkeypatch.setattr(ceiling, "call_chat_completion", good_call)
    tight = ceiling.LiveBudget(max_requests=5, max_total_tokens=500)
    with pytest.raises(ceiling.BudgetError):
        ceiling.execute_matrix(
            docs=[long_doc, ceiling.CeilingDoc(id="long2", source="y", direction="zh->en")],
            arms=[arm],
            prompts=prompts,
            endpoints={"flash": endpoint},
            budget=tight,
            timeout_seconds=1.0,
            max_retries=0,
            max_output_tokens=64,
            out_dir=tmp_path,
        )
    assert len(calls) == 1
    assert tight.requests == 1
    assert tight.reserved_tokens == bound + 64
    assert tight.total_tokens == 15

    def unverified_call(
        endpoint_obj: ceiling.ModelEndpoint,
        request_messages: list[dict[str, str]],
        *,
        timeout_seconds: float,
        max_output_tokens: int,
    ) -> dict[str, object]:
        return {
            "content": "ok",
            "prompt_tokens": bound,
            "completion_tokens": 64,
            "total_tokens": bound + 64,
            "latency_ms": 1.0,
            "response_model": "m",
            "usage_unverified": True,
        }

    monkeypatch.setattr(ceiling, "call_chat_completion", unverified_call)
    budget2 = ceiling.LiveBudget(max_requests=5, max_total_tokens=500)
    record = ceiling.execute_matrix(
        docs=[long_doc],
        arms=[arm],
        prompts=prompts,
        endpoints={"flash": endpoint},
        budget=budget2,
        timeout_seconds=1.0,
        max_retries=0,
        max_output_tokens=64,
        out_dir=tmp_path,
    )[0]
    assert record["usage_unverified"] is True
    assert record["total_tokens"] == bound + 64
    assert record["calls"][0]["usage_unverified"] is True
    assert budget2.total_tokens == bound + 64
    assert budget2.reserved_tokens == bound + 64


def test_ceiling_post_send_failure_records_reserved_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    doc = ceiling.CeilingDoc(id="d1", source="source", direction="zh->en")
    arm = ceiling.ARM_SPECS["flash_direct"]
    built = ceiling.BuiltPrompt(
        messages=[{"role": "user", "content": "x" * 100}],
        metadata={"assembly": "direct"},
    )
    prompts = _StaticPromptMatrix({arm.name: built})
    endpoint = ceiling.ModelEndpoint("flash", "http://localhost:1/v1", "m")
    bound = ceiling.upper_bound_messages_tokens(built.messages)
    max_output_tokens = 64
    expected = bound + max_output_tokens

    for failure in (TimeoutError("timed out"), ValueError("response JSON parse failed")):
        calls: list[int] = []

        def failing_call(
            endpoint_obj: ceiling.ModelEndpoint,
            messages: list[dict[str, str]],
            *,
            timeout_seconds: float,
            max_output_tokens: int,
            _failure: BaseException = failure,
        ) -> dict[str, object]:
            calls.append(1)
            raise _failure

        monkeypatch.setattr(ceiling, "call_chat_completion", failing_call)
        budget = ceiling.LiveBudget(max_requests=5, max_total_tokens=10000)
        record = ceiling.execute_matrix(
            docs=[doc],
            arms=[arm],
            prompts=prompts,
            endpoints={"flash": endpoint},
            budget=budget,
            timeout_seconds=1.0,
            max_retries=0,
            max_output_tokens=max_output_tokens,
            out_dir=tmp_path,
        )[0]
        assert len(calls) == 1
        assert budget.requests == 1
        assert budget.reserved_tokens == expected
        assert budget.total_tokens == expected
        assert record["failed"] is True
        assert record["prompt_tokens"] == bound
        assert record["completion_tokens"] == max_output_tokens
        assert record["total_tokens"] == expected
        assert record["usage_unverified"] is True
        assert record["error_code"] == type(failure).__name__
        assert record["error_detail"]
        assert record["calls"][0]["total_tokens"] == expected
        assert record["calls"][0]["prompt_tokens"] == bound
        assert record["calls"][0]["completion_tokens"] == max_output_tokens
        assert record["calls"][0]["usage_unverified"] is True
        assert record["calls"][0]["error_code"] == type(failure).__name__


def test_ceiling_call_chat_completion_sends_max_tokens(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}

    class FakeResponse:
        status_code = 200

        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, object]:
            return {
                "choices": [{"message": {"content": "ok"}}],
                "usage": {"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4},
                "model": "m",
            }

    class FakeClient:
        def __init__(self, *args: object, **kwargs: object) -> None:
            pass

        def __enter__(self) -> "FakeClient":
            return self

        def __exit__(self, *args: object) -> bool:
            return False

        def post(
            self,
            url: str,
            headers: dict[str, str] | None = None,
            json: dict[str, object] | None = None,
        ) -> FakeResponse:
            captured["url"] = url
            captured["payload"] = json
            return FakeResponse()

    monkeypatch.setattr(httpx, "Client", FakeClient)
    result = ceiling.call_chat_completion(
        ceiling.ModelEndpoint("flash", "http://localhost:8080/v1", "m"),
        [{"role": "user", "content": "hi"}],
        timeout_seconds=1.0,
        max_output_tokens=123,
    )
    assert result["content"] == "ok"
    payload = captured["payload"]
    assert isinstance(payload, dict)
    assert payload["max_tokens"] == 123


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
            row["must_fix_count"] = 4
        elif row["arm"] == "flash_g4_l1_l3":
            row["must_fix_count"] = 5
        elif row["arm"] == "strong_l1_l3":
            row["must_fix_count"] = 4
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
    decision = json.loads((tmp_path / "import-cli" / "decision.json").read_text(encoding="utf-8"))
    assert decision["decision"] == "narrow_to_l1_and_prefer_strong"
