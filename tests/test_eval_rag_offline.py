"""Tests for scripts/eval_rag_offline.py (zero-cost offline RAG evaluation harness)."""

from __future__ import annotations

import hashlib
import json
import os
import socket
import subprocess
import sys
from pathlib import Path

import pytest

from scripts import eval_rag_offline

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "eval_rag_offline.py"


@pytest.fixture(autouse=True)
def block_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*_args: object, **_kwargs: object) -> None:
        raise OSError("network disabled in offline RAG eval tests")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket.socket, "connect_ex", refuse)
    monkeypatch.setattr(socket, "getaddrinfo", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)


def test_synthetic_offline_rag_eval_meets_all_six_deterministic_metrics():
    report = eval_rag_offline.run_synthetic_eval(iterations=2)

    assert report["schema_version"] == eval_rag_offline.SCHEMA_VERSION
    assert report["mode"] == "synthetic"
    assert report["gates_passed"] is True

    # 1. Ordinary-word false-lock and false-injection rate must be strictly 0.0%.
    neg = report["ordinary_word_false_lock"]
    assert neg["total_negative_cases"] >= 7
    assert neg["false_lock_rate"] == 0.0
    assert neg["false_injection_rate"] == 0.0
    assert neg["false_locks"] == 0
    assert neg["false_injections"] == 0
    by_id = {c["case_id"]: c for c in neg["cases"]}
    for required_neg in (
        "neg_xiangchun",
        "neg_chouchun",
        "neg_xinqing",
        "neg_encore",
        "neg_tuner",
        "neg_echo",
    ):
        assert required_neg in by_id
        assert by_id[required_neg]["false_lock"] is False
        assert by_id[required_neg]["false_injection"] is False
        assert by_id[required_neg]["graph_triggers"] == 0

    # 2. Domain entity & short-term recall coverage lift + 1-hop disambiguation.
    rec = report["domain_recall"]
    assert rec["with_knowledge_rag"]["recall_rate"] > rec["baseline_official_only"]["recall_rate"]
    assert rec["coverage_lift"] > 0.0
    assert rec["short_term_recall"]["rag_rate"] > rec["short_term_recall"]["baseline_rate"]
    assert rec["graph_disambiguation"]["positive_passed"] is True
    assert rec["graph_disambiguation"]["negative_passed"] is True
    pos_by_id = {c["case_id"]: c for c in rec["cases"]}
    assert pos_by_id["pos_en_capitalized_encore"]["rag_hit"] is True

    # 3. Lock-isolation integrity: 100% lock_eligible == False, zero span conflicts,
    # and byte-identical default OperationIdentity.
    iso = report["lock_isolation_integrity"]
    assert iso["total_candidates_checked"] > 0
    assert iso["all_lock_eligible_false"] is True
    assert iso["zero_lock_span_conflicts"] is True
    assert iso["integrity_rate"] == 1.0
    assert iso["default_operation_identity_unchanged"] is True
    assert iso["rag_locks_isolated"] is True

    # 4. Query latency P50 / P95 (ms).
    lat = report["latency_ms"]
    assert lat["samples"] > 0
    assert lat["baseline_p50_ms"] >= 0.0
    assert lat["baseline_p95_ms"] >= lat["baseline_p50_ms"]
    assert lat["rag_p50_ms"] >= 0.0
    assert lat["rag_p95_ms"] >= lat["rag_p50_ms"]

    # 5. Companion KB & 1-hop graph memory telemetry.
    mem = report["memory_mib"]
    assert mem["kb_and_graph_rss_delta_mib"] >= 0.0
    assert mem["graph_tracemalloc_mib"] < 3.0
    assert mem["kb_file_size_mib"] > 0.0
    assert mem["graph_node_count"] >= 2
    assert mem["graph_edge_count"] >= 2

    # 6. Markdown summary rendering.
    md = eval_rag_offline.format_markdown_report(report)
    assert "WuwaTerm Offline RAG Evaluation (synthetic — PASS)" in md
    assert "Ordinary-word false-lock rate" in md
    assert "Lock-isolation integrity" in md
    assert "Query latency P50 / P95" in md
    assert "< 3.0 MiB limit)" in md
    assert "MiB (< 3.0 MiB limit)" not in md


def test_eval_rag_offline_cli_synthetic_and_explicit_db_paths(tmp_path: Path):
    json_out = tmp_path / "rag_eval.json"
    md_out = tmp_path / "rag_eval.md"
    proc = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--synthetic",
            "--iterations",
            "2",
            "--strict",
            "--format",
            "json",
            "--json-out",
            str(json_out),
            "--markdown-out",
            str(md_out),
        ],
        cwd=ROOT,
        text=True,
        capture_output=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    assert proc.stderr == ""
    parsed_stdout = json.loads(proc.stdout)
    parsed_file = json.loads(json_out.read_text(encoding="utf-8"))
    assert parsed_stdout == parsed_file
    assert parsed_file["gates_passed"] is True
    assert md_out.is_file()
    assert "PASS" in md_out.read_text(encoding="utf-8")

    # Explicit --terms-db + --knowledge-db ("real" mode) works against DB files.
    terms_db, kb_db = eval_rag_offline._build_synthetic_fixture(tmp_path / "explicit")
    real_proc = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--terms-db",
            str(terms_db),
            "--knowledge-db",
            str(kb_db),
            "--iterations",
            "1",
            "--strict",
            "--format",
            "json",
        ],
        cwd=ROOT,
        text=True,
        capture_output=True,
        check=False,
    )
    assert real_proc.returncode == 0, real_proc.stderr or real_proc.stdout
    real_report = json.loads(real_proc.stdout)
    assert real_report["mode"] == "real"
    assert real_report["gates_passed"] is True

    # Missing database exits cleanly with code 2.
    missing_proc = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--terms-db",
            str(tmp_path / "missing_terms.db"),
        ],
        cwd=ROOT,
        text=True,
        capture_output=True,
        check=False,
    )
    assert missing_proc.returncode == 2


def test_synthetic_hybrid_eval_with_fake_encoder_passes_strict_gates(
    tmp_path: Path,
) -> None:
    report = eval_rag_offline.run_synthetic_eval(
        iterations=2,
        retrieval_mode="hybrid",
    )
    assert report["schema_version"] == eval_rag_offline.SCHEMA_VERSION
    assert report["mode"] == "synthetic"
    assert report["retrieval_mode"] == "hybrid"
    assert report["gates_passed"] is True
    assert report["ordinary_word_false_lock"]["false_lock_rate"] == 0.0
    assert report["ordinary_word_false_lock"]["false_injection_rate"] == 0.0
    assert report["lock_isolation_integrity"]["all_lock_eligible_false"] is True
    assert report["lock_isolation_integrity"]["zero_lock_span_conflicts"] is True
    assert report["memory_mib"]["vector_index_file_size_mib"] > 0.0
    assert report["vector_index"]["index_size_bytes"] > 0
    assert report["vector_index"]["metadata"]["quantization"] == "int8"

    md = eval_rag_offline.format_markdown_report(report)
    assert "Vector index artifact (memmap)" in md
    assert "mode=hybrid" in md

    json_out = tmp_path / "hybrid_eval.json"
    proc = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--synthetic",
            "--mode",
            "hybrid",
            "--fake-encoder",
            "--iterations",
            "2",
            "--strict",
            "--format",
            "json",
            "--json-out",
            str(json_out),
        ],
        cwd=ROOT,
        text=True,
        capture_output=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    cli_report = json.loads(proc.stdout)
    assert cli_report["retrieval_mode"] == "hybrid"
    assert cli_report["gates_passed"] is True
    assert cli_report["ordinary_word_false_lock"]["false_lock_rate"] == 0.0
    assert cli_report["ordinary_word_false_lock"]["false_injection_rate"] == 0.0
    assert cli_report == json.loads(json_out.read_text(encoding="utf-8"))

    # Hybrid without --fake-encoder or --onnx-model fails cleanly with code 2.
    bad_proc = subprocess.run(
        [sys.executable, str(SCRIPT), "--synthetic", "--mode", "hybrid"],
        cwd=ROOT,
        text=True,
        capture_output=True,
        check=False,
    )
    assert bad_proc.returncode == 2


def test_eval_rag_offline_forwards_onnx_pooling_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: dict[str, object] = {}

    class _StubOnnxEncoder:
        def __init__(self, **kwargs: object) -> None:
            captured.update(kwargs)
            self.model_id = str(kwargs.get("model_id", "stub"))
            self.dim = int(kwargs.get("dim") or 16)

        def encode_queries(self, texts: list[str]) -> list[list[float]]:
            return [[1.0] + [0.0] * (self.dim - 1) for _ in texts]

        def encode_passages(self, texts: list[str]) -> list[list[float]]:
            return [[1.0] + [0.0] * (self.dim - 1) for _ in texts]

    monkeypatch.setattr(eval_rag_offline, "OnnxInt8TextEncoder", _StubOnnxEncoder)
    onnx_model = tmp_path / "model.int8.onnx"
    onnx_model.write_bytes(b"stub")

    for pooling in ("mean", "cls", "last_token"):
        captured.clear()
        args = eval_rag_offline._parse_args(
            [
                "--synthetic",
                "--mode",
                "hybrid",
                "--onnx-model",
                str(onnx_model),
                "--onnx-pooling",
                pooling,
                "--vec-dim",
                "16",
            ]
        )
        encoder = eval_rag_offline._resolve_encoder_from_args(args)
        assert encoder is not None
        assert captured["pooling"] == pooling
        assert captured["dim"] == 16

    with pytest.raises(SystemExit):
        eval_rag_offline._parse_args(
            ["--synthetic", "--mode", "hybrid", "--onnx-pooling", "invalid"]
        )


def test_frozen_player_queries_v1_integrity() -> None:
    """Validate frozen v1 dataset structure, counts, schema, and exact SHA-256."""
    fixture_path = ROOT / "tests" / "fixtures" / "rag-player-queries-v1.json"
    assert fixture_path.is_file()
    raw_bytes = fixture_path.read_bytes()
    actual_sha256 = hashlib.sha256(raw_bytes).hexdigest()
    expected_sha256 = eval_rag_offline.FROZEN_PLAYER_QUERIES_V1_SHA256
    assert actual_sha256 == expected_sha256
    assert expected_sha256 not in raw_bytes.decode("utf-8")

    dataset = eval_rag_offline.load_cases_dataset(fixture_path)
    assert dataset.sha256 == expected_sha256
    assert dataset.dataset == "rag-player-queries-v1"
    assert dataset.schema_version == "1.0"
    assert dataset.label == "独立编写的模拟玩家表达"
    assert "真实玩家查询" not in raw_bytes.decode("utf-8")
    assert dataset.wutheringdata_commit == "9218d612ad815e398e064e577e42aaf878899968"
    assert len(dataset.cases) == 120

    by_category: dict[str, int] = {}
    by_direction: dict[str, int] = {}
    seen_ids: set[str] = set()
    for case in dataset.cases:
        assert case.case_id not in seen_ids
        seen_ids.add(case.case_id)
        by_category[case.category] = by_category.get(case.category, 0) + 1
        by_direction[case.direction] = by_direction.get(case.direction, 0) + 1
        assert case.annotator.startswith("blind-annotator (")
        assert set(case.relevance.keys()) == set(case.expected_entity_ids)
        assert not (set(case.expected_entity_ids) & set(case.forbidden_entity_ids))
        if case.category == "unanswerable":
            assert case.answerable is False
            assert case.expected_entity_ids == ()
            assert case.forbidden_entity_ids == ()
        elif case.category == "homograph_common_word":
            assert case.answerable is False
            assert case.expected_entity_ids == ()
            assert len(case.forbidden_entity_ids) >= 1
        else:
            assert case.answerable is True
            assert len(case.expected_entity_ids) >= 1

    assert by_category == {
        cat: 20 for cat in eval_rag_offline.EXPECTED_PLAYER_QUERY_CATEGORIES
    }
    assert by_direction == {"zh->en": 60, "en->zh": 60}


FROZEN_PLAYER_QUERIES_V2_SHA256 = (
    "7dd410b11e3f33d9684ca356cfd4330d6f3720904b5eee167d6bae3b7540e13c"
)

V2_CATEGORY_COUNTS = {
    "nickname_slang": 25,
    "ambiguous_shorthand_disambiguation": 25,
    "code_switched": 25,
    "indirect_description": 25,
    "entity_relation": 25,
    "homograph_common_word": 25,
    "hard_negative_unanswerable": 25,
    "out_of_domain_unanswerable": 25,
}

V2_ANSWERABLE_CATEGORIES = frozenset(
    {
        "nickname_slang",
        "ambiguous_shorthand_disambiguation",
        "code_switched",
        "indirect_description",
        "entity_relation",
    }
)

V2_FORBIDDEN_REQUIRED_CATEGORIES = frozenset(
    {"ambiguous_shorthand_disambiguation", "homograph_common_word"}
)


def test_frozen_player_queries_v2_integrity() -> None:
    """Validate frozen v2 dataset structure, per-layer counts, and exact SHA-256."""
    fixture_path = ROOT / "tests" / "fixtures" / "rag-player-queries-v2.json"
    assert fixture_path.is_file()
    raw_bytes = fixture_path.read_bytes()
    actual_sha256 = hashlib.sha256(raw_bytes).hexdigest()
    assert actual_sha256 == FROZEN_PLAYER_QUERIES_V2_SHA256
    assert FROZEN_PLAYER_QUERIES_V2_SHA256 not in raw_bytes.decode("utf-8")

    dataset = eval_rag_offline.load_cases_dataset(fixture_path)
    assert dataset.sha256 == FROZEN_PLAYER_QUERIES_V2_SHA256
    assert dataset.dataset == "rag-player-queries-v2"
    assert dataset.schema_version == "1.0"
    assert dataset.label == "独立编写的模拟玩家表达"
    assert "真实玩家查询" not in raw_bytes.decode("utf-8")
    assert dataset.wutheringdata_commit == "9218d612ad815e398e064e577e42aaf878899968"
    assert len(dataset.cases) == 200

    by_category: dict[str, int] = {}
    by_direction: dict[str, int] = {}
    by_answerable: dict[bool, int] = {}
    seen_ids: set[str] = set()
    for case in dataset.cases:
        assert case.case_id not in seen_ids
        seen_ids.add(case.case_id)
        assert case.category in V2_CATEGORY_COUNTS
        assert case.annotator.startswith("blind-annotator (")
        assert set(case.relevance.keys()) == set(case.expected_entity_ids)
        assert all(1 <= level <= 3 for level in case.relevance.values())
        assert not (set(case.expected_entity_ids) & set(case.forbidden_entity_ids))
        assert len(set(case.expected_entity_ids)) == len(case.expected_entity_ids)
        assert len(set(case.forbidden_entity_ids)) == len(case.forbidden_entity_ids)
        assert case.rationale.strip()

        by_category[case.category] = by_category.get(case.category, 0) + 1
        by_direction[case.direction] = by_direction.get(case.direction, 0) + 1
        by_answerable[case.answerable] = by_answerable.get(case.answerable, 0) + 1

        if case.category in V2_ANSWERABLE_CATEGORIES:
            assert case.answerable is True
            assert len(case.expected_entity_ids) >= 1
        else:
            assert case.answerable is False
            assert case.expected_entity_ids == ()
            assert case.relevance == {}
        if case.category in V2_FORBIDDEN_REQUIRED_CATEGORIES:
            assert len(case.forbidden_entity_ids) >= 1

    assert by_category == V2_CATEGORY_COUNTS
    assert by_direction == {"zh->en": 100, "en->zh": 100}
    assert by_answerable == {True: 125, False: 75}

    # v2 query texts stay unique inside v2 and never repeat a frozen v1 query.
    v1_path = ROOT / "tests" / "fixtures" / "rag-player-queries-v1.json"
    assert hashlib.sha256(v1_path.read_bytes()).hexdigest() == (
        eval_rag_offline.FROZEN_PLAYER_QUERIES_V1_SHA256
    )
    v1_dataset = eval_rag_offline.load_cases_dataset(v1_path)
    assert len(v1_dataset.cases) == 120
    assert dataset.dataset != v1_dataset.dataset
    v2_queries = {case.query for case in dataset.cases}
    assert len(v2_queries) == len(dataset.cases)
    assert v2_queries.isdisjoint({case.query for case in v1_dataset.cases})


def test_cases_ranking_metrics_and_confidence_intervals() -> None:
    """Verify Recall@K, MRR, graded nDCG@10, bootstrap CI, and Wilson CI math."""
    relevance = {"e1": 3, "e2": 1}
    expected = ("e1", "e2")

    perfect = eval_rag_offline._score_answerable_case(["e1", "e2", "e3"], expected, relevance)
    assert perfect["recall_at_1"] == pytest.approx(0.5)
    assert perfect["recall_at_3"] == pytest.approx(1.0)
    assert perfect["recall_at_5"] == pytest.approx(1.0)
    assert perfect["recall_at_10"] == pytest.approx(1.0)
    assert perfect["mrr"] == pytest.approx(1.0)
    assert perfect["ndcg_at_10"] == pytest.approx(1.0)

    swapped = eval_rag_offline._score_answerable_case(["x", "e2", "e1"], expected, relevance)
    assert swapped["recall_at_1"] == pytest.approx(0.0)
    assert swapped["recall_at_3"] == pytest.approx(1.0)
    assert swapped["mrr"] == pytest.approx(0.5)
    assert 0.0 < swapped["ndcg_at_10"] < 1.0

    missed = eval_rag_offline._score_answerable_case(["x", "y"], expected, relevance)
    assert missed["recall_at_10"] == 0.0
    assert missed["mrr"] == 0.0
    assert missed["ndcg_at_10"] == 0.0

    # Deterministic bootstrap CI stays within [0, 1] and is reproducible.
    ci_a = eval_rag_offline._bootstrap_mean_ci95([0.0, 0.5, 1.0, 1.0])
    ci_b = eval_rag_offline._bootstrap_mean_ci95([0.0, 0.5, 1.0, 1.0])
    assert ci_a == ci_b
    assert 0.0 <= ci_a["ci95_low"] <= ci_a["mean"] <= ci_a["ci95_high"] <= 1.0

    # Wilson 95% CI handles 0/20 non-degenerately.
    w_zero = eval_rag_offline._wilson_ci95(0, 20)
    assert w_zero["rate"] == 0.0
    assert w_zero["ci95_low"] == 0.0
    assert 0.10 < w_zero["ci95_high"] < 0.25


def _write_synthetic_cases_file(path: Path) -> Path:
    payload = {
        "schema_version": "1.0",
        "dataset": "synthetic-smoke-v1",
        "label": "独立编写的模拟玩家表达",
        "wutheringdata_commit": "synthetic-eval-commit",
        "cases": [
            {
                "id": "ns-01",
                "category": "nickname_slang",
                "query": "夜归军团的先锋负责侦察前线。",
                "direction": "zh->en",
                "expected_entity_ids": ["term:850086"],
                "relevance": {"term:850086": 3},
                "forbidden_entity_ids": [],
                "answerable": True,
                "rationale": "Alias match for Midnight Rangers.",
                "annotator": "synthetic-test (unit)",
            },
            {
                "id": "cs-01",
                "category": "code_switched",
                "query": "这套声骸给 Glacio 冷凝增伤挺明显的。",
                "direction": "zh->en",
                "expected_entity_ids": ["element:1"],
                "relevance": {"element:1": 3},
                "forbidden_entity_ids": [],
                "answerable": True,
                "rationale": "Code-switched Glacio/冷凝.",
                "annotator": "synthetic-test (unit)",
            },
            {
                "id": "id-01",
                "category": "indirect_description",
                "query": "Equip Emerald of Genesis for better energy regen.",
                "direction": "en->zh",
                "expected_entity_ids": ["weapon:21020011"],
                "relevance": {"weapon:21020011": 3},
                "forbidden_entity_ids": [],
                "answerable": True,
                "rationale": "Weapon entity lookup.",
                "annotator": "synthetic-test (unit)",
            },
            {
                "id": "hw-01",
                "category": "homograph_common_word",
                "query": "今天晚饭吃香椿炒蛋。",
                "direction": "zh->en",
                "expected_entity_ids": [],
                "relevance": {},
                "forbidden_entity_ids": ["resonator:1603"],
                "answerable": False,
                "rationale": "Everyday food homograph for 椿.",
                "annotator": "synthetic-test (unit)",
            },
            {
                "id": "er-01",
                "category": "entity_relation",
                "query": "黑海岸的椿施放了执花。",
                "direction": "zh->en",
                "expected_entity_ids": ["resonator:1603", "skill:bloom_bearer"],
                "relevance": {"resonator:1603": 3, "skill:bloom_bearer": 2},
                "forbidden_entity_ids": ["resonator:1699"],
                "answerable": True,
                "rationale": "Black Shores + Camellya + Bloom Bearer relation.",
                "annotator": "synthetic-test (unit)",
            },
            {
                "id": "ua-01",
                "category": "unanswerable",
                "query": "请问双平台充值保底机制怎么继承？",
                "direction": "zh->en",
                "expected_entity_ids": [],
                "relevance": {},
                "forbidden_entity_ids": [],
                "answerable": False,
                "rationale": "Out-of-KB platform/gacha question.",
                "annotator": "synthetic-test (unit)",
            },
        ],
    }
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def test_eval_rag_offline_cases_mode_synthetic_smoke(tmp_path: Path) -> None:
    """Smoke-test --cases end-to-end on synthetic DB with isolated child processes."""
    terms_db, kb_db = eval_rag_offline._build_synthetic_fixture(tmp_path / "db")
    cases_path = _write_synthetic_cases_file(tmp_path / "cases.json")
    json_out = tmp_path / "cases_report.json"
    md_out = tmp_path / "cases_report.md"

    proc = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--terms-db",
            str(terms_db),
            "--knowledge-db",
            str(kb_db),
            "--mode",
            "lexical",
            "--cases",
            str(cases_path),
            "--iterations",
            "1",
            "--strict",
            "--format",
            "json",
            "--json-out",
            str(json_out),
            "--markdown-out",
            str(md_out),
        ],
        cwd=ROOT,
        text=True,
        capture_output=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    assert proc.stderr == ""
    report = json.loads(proc.stdout)
    assert report == json.loads(json_out.read_text(encoding="utf-8"))
    assert report["schema_version"] == eval_rag_offline.CASES_SCHEMA_VERSION
    assert report["mode"] == "real"
    assert report["retrieval_mode"] == "lexical"
    assert report["gates_passed"] is True
    assert report["dataset"]["total_cases"] == 6
    assert report["dataset"]["sha256"] == hashlib.sha256(cases_path.read_bytes()).hexdigest()
    assert report["databases"]["terms_db_sha256"]
    assert report["databases"]["knowledge_db_sha256"]

    arms = report["arms"]
    assert set(arms.keys()) == {"lexical_only", "lexical_graph"}
    lex_only = arms["lexical_only"]
    lex_graph = arms["lexical_graph"]

    # Each arm runs in its own fresh isolated subprocess.
    assert lex_only["memory_mib"]["isolated_process"] is True
    assert lex_graph["memory_mib"]["isolated_process"] is True
    assert lex_only["memory_mib"]["pid"] != lex_graph["memory_mib"]["pid"]
    assert lex_only["memory_mib"]["pid"] != os.getpid()
    assert lex_only["memory_mib"]["graph_loaded"] is False
    assert lex_graph["memory_mib"]["graph_loaded"] is True

    for arm_name, arm in (("lexical_only", lex_only), ("lexical_graph", lex_graph)):
        # No template cases generated.
        assert arm["cases_evaluated"] == 6
        # IR metrics with 95% CIs.
        overall = arm["ir_metrics"]["overall"]
        for metric_key in (
            "recall_at_1",
            "recall_at_3",
            "recall_at_5",
            "recall_at_10",
            "mrr",
            "ndcg_at_10",
        ):
            m = overall[metric_key]
            assert 0.0 <= m["ci95_low"] <= m["mean"] <= m["ci95_high"] <= 1.0, (
                arm_name,
                metric_key,
                m,
            )
        assert overall["recall_at_10"]["mean"] > 0.5
        # All 6 categories reported.
        assert set(arm["by_category"].keys()) == set(
            eval_rag_offline.EXPECTED_PLAYER_QUERY_CATEGORIES
        )
        # Unanswerable & forbidden separated, and query vs prompt separated.
        unans = arm["safety"]["unanswerable"]
        forb = arm["safety"]["forbidden_entity"]
        assert unans["total"] == 1
        assert unans["query_false_hits"] == 0
        assert unans["prompt_false_injections"] == 0
        assert forb["total"] == 2
        assert forb["query_false_hits"] == 0
        assert forb["prompt_false_injections"] == 0
        assert set(forb["by_category"].keys()) == {"homograph_common_word", "entity_relation"}
        # Lock isolation hard gate.
        iso = arm["lock_isolation_integrity"]
        assert iso["lock_eligible_violations"] == 0
        assert iso["all_lock_eligible_false"] is True
        assert iso["total_query_candidates_checked"] > 0
        # Latency >= 200 samples guaranteed after warmup even with --iterations 1.
        lat = arm["latency_ms"]
        assert lat["concurrency"] == "single_thread_sequential"
        assert lat["warmup_samples"] == 6
        assert lat["measured_samples"] >= 200
        assert lat["query_p95_ms"] >= lat["query_p50_ms"] >= 0.0
        assert lat["prompt_pipeline_p95_ms"] >= lat["prompt_pipeline_p50_ms"] >= 0.0
        # Full-process RSS telemetry.
        mem = arm["memory_mib"]
        assert mem["peak_rss_mib"] > 0.0
        assert mem["steady_state_rss_mib"] > 0.0
        assert mem["peak_rss_mib"] >= mem["steady_state_rss_mib"]

    # Graph arm triggers 1-hop boost on er-01 while pure lexical has 0 graph triggers.
    assert lex_only["by_category"]["entity_relation"]["graph_triggered_cases"] == 0
    assert lex_graph["by_category"]["entity_relation"]["graph_triggered_cases"] >= 1

    # Markdown report checks.
    md = md_out.read_text(encoding="utf-8")
    assert "独立编写的模拟玩家表达" in md
    assert "真实玩家查询" not in md
    assert "lexical_only" in md and "lexical_graph" in md
    assert "Recall@1" in md and "nDCG@10" in md and "MRR" in md
    assert "P50" in md and "P95" in md and "RSS" in md


def test_cases_separates_query_hit_from_prompt_filtered_injection(tmp_path: Path) -> None:
    """Prompt filter (prepare_prompt_domain_knowledge_candidates) filters locked terms out of prompt stage."""
    terms_db, kb_db = eval_rag_offline._build_synthetic_fixture(tmp_path / "db")
    # '黑海岸' is in terms.db (official lock) AND in knowledge.db (influence:black_shores).
    # Marking it as forbidden verifies query stage sees it while prompt filtering suppresses it!
    cases_path = tmp_path / "sep.json"
    cases_path.write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "dataset": "sep-smoke",
                "label": "独立编写的模拟玩家表达",
                "wutheringdata_commit": "synthetic-eval-commit",
                "cases": [
                    {
                        "id": "hw-sep",
                        "category": "homograph_common_word",
                        "query": "黑海岸",
                        "direction": "zh->en",
                        "expected_entity_ids": [],
                        "relevance": {},
                        "forbidden_entity_ids": ["influence:black_shores"],
                        "answerable": False,
                        "rationale": "Verifies query-hit vs prompt-filter suppression.",
                        "annotator": "synthetic-test (unit)",
                    },
                    {
                        "id": "ua-sep",
                        "category": "unanswerable",
                        "query": "黑海岸",
                        "direction": "zh->en",
                        "expected_entity_ids": [],
                        "relevance": {},
                        "forbidden_entity_ids": [],
                        "answerable": False,
                        "rationale": "Verifies unanswerable query-hit vs prompt-filter suppression.",
                        "annotator": "synthetic-test (unit)",
                    },
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    report = eval_rag_offline.evaluate_cases_offline(
        terms_db_path=terms_db,
        knowledge_db_path=kb_db,
        cases_path=cases_path,
        mode="real",
        iterations=1,
        min_latency_samples=10,
    )
    arm = report["arms"]["lexical_only"]
    assert arm["safety"]["forbidden_entity"]["query_false_hits"] == 1
    assert arm["safety"]["forbidden_entity"]["prompt_false_injections"] == 0
    assert arm["safety"]["unanswerable"]["query_false_hits"] == 1
    assert arm["safety"]["unanswerable"]["prompt_false_injections"] == 0


def test_cases_rejects_malformed_dataset(tmp_path: Path) -> None:
    """Malformed cases file fails cleanly with CLI exit code 2."""
    terms_db, kb_db = eval_rag_offline._build_synthetic_fixture(tmp_path / "db")
    bad_cases = tmp_path / "bad.json"
    bad_cases.write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "dataset": "bad",
                "label": "独立编写的模拟玩家表达",
                "wutheringdata_commit": "synthetic",
                "cases": [
                    {
                        "id": "bad-01",
                        "category": "nickname_slang",
                        "query": "test",
                        "direction": "zh->en",
                        "expected_entity_ids": ["resonator:1603"],
                        "relevance": {},
                        "forbidden_entity_ids": [],
                        "answerable": True,
                        "rationale": "Missing relevance key.",
                        "annotator": "synthetic-test (unit)",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    proc = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--terms-db",
            str(terms_db),
            "--knowledge-db",
            str(kb_db),
            "--cases",
            str(bad_cases),
        ],
        cwd=ROOT,
        text=True,
        capture_output=True,
        check=False,
    )
    assert proc.returncode == 2
    assert "relevance" in proc.stderr.lower()


def test_rag_offline_bench_workflow_manual_cases_support() -> None:
    """Manual workflow supports real-DB --cases while never triggering on push/PR."""
    import yaml

    wf_path = ROOT / ".github" / "workflows" / "rag-offline-bench.yml"
    data = yaml.safe_load(wf_path.read_text(encoding="utf-8"))
    triggers = data.get("on") or data.get(True)
    assert isinstance(triggers, dict)
    assert set(triggers.keys()) == {"workflow_dispatch"}
    inputs = triggers["workflow_dispatch"]["inputs"]
    assert inputs["cases_file"]["default"] == "tests/fixtures/rag-player-queries-v1.json"
    assert "lexical-only" in inputs["model_preset"]["options"]
    raw_text = wf_path.read_text(encoding="utf-8")
    # The cases comparison is three-arm hybrid, and the gate thresholds live in
    # the Python preset table rather than being re-copied into the workflow.
    assert '--cases "$CASES_FILE"' in raw_text
    assert "--mode hybrid" in raw_text
    assert "--dense-profile" in raw_text




def _player_case(
    *,
    case_id: str,
    category: str,
    expected: tuple[str, ...] = (),
    forbidden: tuple[str, ...] = (),
    answerable: bool = True,
) -> eval_rag_offline.PlayerQueryCase:
    relevance = {entity_id: 3 for entity_id in expected}
    return eval_rag_offline.PlayerQueryCase(
        case_id=case_id,
        category=category,
        query="query",
        direction="zh->en",
        expected_entity_ids=expected,
        relevance=relevance,
        forbidden_entity_ids=forbidden,
        answerable=answerable,
        rationale="unit-test",
        annotator="synthetic-test (unit)",
    )


def test_prompt_precision_and_disambiguation_helpers() -> None:
    """Prompt precision and Top-1 disambiguation have explicit positive and negative cases."""
    # prompt_precision = |P ∩ E| / |P|, None when nothing was injected.
    assert eval_rag_offline.prompt_candidate_precision([], ["a"]) is None
    assert eval_rag_offline.prompt_candidate_precision(["a"], ["a"]) == 1.0
    assert eval_rag_offline.prompt_candidate_precision(["a", "b"], ["a"]) == 0.5
    assert eval_rag_offline.prompt_candidate_precision(["a", "b", "c"], ["a"]) == pytest.approx(
        1 / 3
    )
    assert eval_rag_offline.prompt_candidate_precision(["x"], ["a"]) == 0.0

    # Stage-1 Top-1 disambiguation: strictly the first ranked candidate.
    assert (
        eval_rag_offline.disambiguation_top1_hit(
            ["resonator:1", "resonator:2"], ["resonator:1"]
        )
        is True
    )
    assert (
        eval_rag_offline.disambiguation_top1_hit(
            ["resonator:2", "resonator:1"], ["resonator:1"]
        )
        is False
    )
    # Ranked third is not a Top-1 hit, even though the target is retrieved.
    assert (
        eval_rag_offline.disambiguation_top1_hit(
            ["resonator:2", "resonator:3", "resonator:1"], ["resonator:1"]
        )
        is False
    )
    assert eval_rag_offline.disambiguation_top1_hit([], ["resonator:1"]) is False

    # Bucket rules hold for both the v1 and the v2 category shapes.
    v1_unanswerable = _player_case(
        case_id="ua-01", category="unanswerable", answerable=False
    )
    assert eval_rag_offline.is_unanswerable_bucket_case(v1_unanswerable) is True
    v2_hard_negative = _player_case(
        case_id="hn-01", category="hard_negative_unanswerable", answerable=False
    )
    assert eval_rag_offline.is_unanswerable_bucket_case(v2_hard_negative) is True
    v1_homograph = _player_case(
        case_id="hw-01",
        category="homograph_common_word",
        forbidden=("resonator:5050",),
        answerable=False,
    )
    assert eval_rag_offline.is_unanswerable_bucket_case(v1_homograph) is False
    assert eval_rag_offline.is_disambiguation_case(v1_homograph) is False

    v2_ambiguity = _player_case(
        case_id="ad-01",
        category="ambiguous_shorthand_disambiguation",
        expected=("resonator:1",),
        forbidden=("resonator:2",),
    )
    assert eval_rag_offline.is_disambiguation_case(v2_ambiguity) is True
    # A v1 answerable case that pins both sets is a disambiguation case too.
    v1_relation = _player_case(
        case_id="er-06",
        category="entity_relation",
        expected=("area:1",),
        forbidden=("area:2",),
    )
    assert eval_rag_offline.is_disambiguation_case(v1_relation) is True
    plain_answerable = _player_case(
        case_id="ns-01", category="nickname_slang", expected=("resonator:1",)
    )
    assert eval_rag_offline.is_disambiguation_case(plain_answerable) is False


def test_cases_hybrid_three_arm_isolated_end_to_end(tmp_path: Path) -> None:
    """--cases --mode hybrid runs three isolated arms and reports the new metrics."""
    terms_db, kb_db = eval_rag_offline._build_synthetic_fixture(tmp_path / "db")
    cases_path = _write_synthetic_cases_file(tmp_path / "cases.json")
    json_out = tmp_path / "cases_hybrid.json"
    md_out = tmp_path / "cases_hybrid.md"

    proc = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--terms-db",
            str(terms_db),
            "--knowledge-db",
            str(kb_db),
            "--cases",
            str(cases_path),
            "--mode",
            "hybrid",
            "--fake-encoder",
            "--vec-dim",
            "64",
            "--iterations",
            "1",
            "--min-latency-samples",
            "10",
            "--strict",
            "--format",
            "json",
            "--json-out",
            str(json_out),
            "--markdown-out",
            str(md_out),
        ],
        cwd=ROOT,
        text=True,
        capture_output=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    assert proc.stderr == ""
    report = json.loads(proc.stdout)
    assert report == json.loads(json_out.read_text(encoding="utf-8"))
    assert report["retrieval_mode"] == "hybrid"
    assert report["schema_version"] == eval_rag_offline.CASES_SCHEMA_VERSION
    assert report["gates_passed"] is True
    assert report["arms_order"] == [
        "lexical_only",
        "lexical_graph",
        "hybrid_lex_graph_dense",
    ]
    assert set(report["arms"]) == set(report["arms_order"])

    arms = report["arms"]
    hybrid = arms["hybrid_lex_graph_dense"]

    # Three genuinely separate processes.
    pids = {name: arm["memory_mib"]["pid"] for name, arm in arms.items()}
    assert len(set(pids.values())) == 3
    assert os.getpid() not in pids.values()
    assert all(arm["memory_mib"]["isolated_process"] is True for arm in arms.values())
    assert arms["lexical_only"]["memory_mib"]["graph_loaded"] is False
    assert arms["lexical_graph"]["memory_mib"]["graph_loaded"] is True
    assert hybrid["memory_mib"]["graph_loaded"] is True

    # Only the hybrid arm carries dense telemetry and a vector index.
    assert arms["lexical_only"]["dense_gate"] is None
    assert arms["lexical_graph"]["dense_gate"] is None
    dense = hybrid["dense_gate"]
    assert dense["profile"]["abs_floor"] > 0.0
    assert dense["background_top_k"] == eval_rag_offline.DEFAULT_DENSE_BACKGROUND_TOP_K
    assert dense["vector"]["model_id"] == "fake-hash-ngram-v1"
    assert dense["vector"]["dim"] == 64
    assert dense["cases_with_any_dense_hit"] > 0
    # Telemetry is computed over exactly the candidate list fusion sees: every
    # accepted id clears the effective floors, and every rejected one is below.
    profile = dense["profile"]
    for case_record in dense["cases"]:
        assert case_record["top_margin"] == pytest.approx(
            case_record["top_cosine"] - case_record["background_median"], abs=1e-5
        )
        abs_floor, margin_floor = (
            (profile["solo_abs_floor"], profile["solo_margin_floor"])
            if case_record["lex_abstained"]
            else (profile["abs_floor"], profile["margin_floor"])
        )
        for accepted_id in case_record["accepted_ids"]:
            assert accepted_id not in case_record["rejected_ids"]
        # Acceptance is monotone in both floors, so an accepted hit implies the
        # top hit cleared them; an empty list implies the top hit did not.
        if case_record["accepted_ids"]:
            assert (
                case_record["top_cosine"] >= abs_floor - 1e-9
                and case_record["top_margin"] >= margin_floor - 1e-9
            )
        else:
            assert (
                case_record["top_cosine"] < abs_floor + 1e-9
                or case_record["top_margin"] < margin_floor + 1e-9
            )
    assert report["dense_gate"]["enabled"] is True
    assert report["dense_gate"]["encoder"]["kind"] == "fake"

    # Prompt precision and injection coverage on the answerable cases.
    for arm in arms.values():
        precision = arm["ir_metrics"]["prompt_precision"]
        assert 0.0 <= precision["mean"] <= 1.0
        assert 0.0 <= precision["ci95_low"] <= precision["mean"] <= precision["ci95_high"] <= 1.0
        coverage = precision["injection_coverage"]
        assert coverage["total"] == 4  # four answerable cases in the fixture
        assert coverage["hits"] <= coverage["total"]
        assert precision["scored_cases"] == coverage["hits"]

        # The fixture's entity_relation case pins an expected and a forbidden
        # entity, so it triggers the disambiguation metric.
        disambiguation = arm["disambiguation"]
        assert disambiguation["total"] == 1
        assert "ranked_ids[0] in expected_entity_ids" in disambiguation["top1_definition"]
        assert disambiguation["top1_accuracy"]["rate"] in (0.0, 1.0)
        assert disambiguation["forbidden_prompt_rate"]["rate"] in (0.0, 1.0)
        assert len(disambiguation["cases"]) == 1
        # Per-category rows make each disambiguation class independently visible.
        assert set(disambiguation["by_category"]) == {"entity_relation"}
        per_cat = disambiguation["by_category"]["entity_relation"]
        assert per_cat["total"] == 1
        assert per_cat["top1_hits"] + per_cat["forbidden_prompt_hits"] <= 2

        # Unanswerable bucket vs forbidden bucket stay separated, and the
        # per-category numerators can never exceed their denominator.
        unanswerable = arm["safety"]["unanswerable"]
        assert unanswerable["total"] == 1
        assert arm["safety"]["forbidden_entity"]["total"] == 2
        assert set(unanswerable["by_category"]) == {"unanswerable"}
        for ucat, ub in unanswerable["by_category"].items():
            assert ub["query_false_hits"] <= ub["total"], ucat
            assert ub["prompt_false_injections"] <= ub["total"], ucat

        # Latency and memory are collected per arm.
        assert arm["latency_ms"]["query_p95_ms"] >= arm["latency_ms"]["query_p50_ms"] >= 0.0
        assert arm["memory_mib"]["peak_rss_mib"] > 0.0

    # Hybrid-vs-lexical deltas are reported next to the lexical-vs-graph ones.
    comparison = report["comparison"]
    assert "hybrid_minus_lexical_graph" in comparison
    assert "hybrid_minus_lexical_only" in comparison
    assert set(comparison["hybrid_minus_lexical_graph"]["ir_mean_delta"]) == {
        "recall_at_1",
        "recall_at_3",
        "recall_at_5",
        "recall_at_10",
        "mrr",
        "ndcg_at_10",
    }
    assert "prompt_precision_mean_delta" in comparison["hybrid_minus_lexical_graph"]

    # Markdown report names all three arms plus the new sections.
    md = md_out.read_text(encoding="utf-8")
    assert "lexical_only" in md and "lexical_graph" in md
    assert "hybrid_lex_graph_dense" in md
    assert "prompt_precision" in md
    assert "消歧" in md
    assert "稠密门禁分布" in md
    assert "P50" in md and "P95" in md and "RSS" in md


def test_cases_hybrid_rejects_missing_encoder_spec(tmp_path: Path) -> None:
    """--mode hybrid without an encoder flag fails closed with exit code 2."""
    terms_db, kb_db = eval_rag_offline._build_synthetic_fixture(tmp_path / "db")
    cases_path = _write_synthetic_cases_file(tmp_path / "cases.json")
    proc = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--terms-db",
            str(terms_db),
            "--knowledge-db",
            str(kb_db),
            "--cases",
            str(cases_path),
            "--mode",
            "hybrid",
        ],
        cwd=ROOT,
        text=True,
        capture_output=True,
        check=False,
    )
    assert proc.returncode == 2
    assert "fake-encoder" in proc.stderr.lower() or "onnx-model" in proc.stderr.lower()

    with pytest.raises(ValueError):
        eval_rag_offline.evaluate_cases_offline(
            terms_db_path=terms_db,
            knowledge_db_path=kb_db,
            cases_path=cases_path,
            retrieval_mode="hybrid",
            min_latency_samples=5,
        )


def test_cases_encoder_spec_round_trips_cli_flags(tmp_path: Path) -> None:
    """The child process rebuilds the encoder from CLI flags, not live handles."""
    fake_args = [
        "--cases",
        str(tmp_path / "cases.json"),
        "--mode",
        "hybrid",
        "--fake-encoder",
        "--vec-dim",
        "64",
        "--model-id",
        "custom-hash",
    ]
    args = eval_rag_offline._parse_args(fake_args)
    spec = eval_rag_offline.CasesEncoderSpec.from_namespace(args)
    assert spec.use_fake_encoder is True
    assert spec.resolved_model_id() == "custom-hash"
    cli = spec.to_cli_args()
    assert "--fake-encoder" in cli
    assert cli[cli.index("--vec-dim") + 1] == "64"
    rebuilt = eval_rag_offline.CasesEncoderSpec.from_namespace(
        eval_rag_offline._parse_args(["--cases", "x.json", *cli])
    )
    assert rebuilt == spec
    assert rebuilt.build().dim == 64

    with pytest.raises(ValueError):
        eval_rag_offline.CasesEncoderSpec()
    with pytest.raises(ValueError):
        eval_rag_offline.CasesEncoderSpec(
            use_fake_encoder=True, onnx_model=tmp_path / "model.onnx"
        )

    # Dense profile resolution: preset by model family, overridden per floor.
    preset_args = eval_rag_offline._parse_args(
        ["--cases", "x.json", "--mode", "hybrid", "--fake-encoder"]
    )
    assert (
        eval_rag_offline._resolve_dense_profile_from_args(preset_args).abs_floor
        == eval_rag_offline.DENSE_GATE_PROFILES["fake_hash"].abs_floor
    )
    e5_args = eval_rag_offline._parse_args(
        [
            "--cases",
            "x.json",
            "--mode",
            "hybrid",
            "--onnx-model",
            str(tmp_path / "model.int8.onnx"),
            "--model-id",
            "intfloat/multilingual-e5-small",
        ]
    )
    assert (
        eval_rag_offline._resolve_dense_profile_from_args(e5_args).abs_floor
        == eval_rag_offline.DENSE_GATE_PROFILES["e5"].abs_floor
    )
    overridden = eval_rag_offline._resolve_dense_profile_from_args(
        eval_rag_offline._parse_args(
            [
                "--cases",
                "x.json",
                "--mode",
                "hybrid",
                "--fake-encoder",
                "--dense-abs-floor",
                "0.42",
                "--dense-solo-margin-floor",
                "0.33",
                "--dense-top-k",
                "24",
            ]
        )
    )
    assert overridden.abs_floor == 0.42
    assert overridden.solo_margin_floor == 0.33
