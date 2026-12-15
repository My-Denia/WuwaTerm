"""Behavioural tests for the quality-v2 three-arm evaluation harness.

These tests pin the decisions that would silently invalidate a run if they
regressed: the worst-case request bound (and the refusal before any request),
the Dev/Holdout split, blind-export reversibility, the pre-registered judge
accounting, and credential hygiene. They deliberately do not call a model and
do not need the native segmentation kernel.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from scripts import eval_quality_v2 as ev


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _write_corpus(corpus_dir: Path, docs: list[dict[str, object]]) -> tuple[Path, Path]:
    corpus_dir.mkdir(parents=True, exist_ok=True)
    samples = []
    for index, doc in enumerate(docs, 1):
        doc.setdefault("id", f"doc-{index:04d}")
        doc.setdefault("sha256", ev.sha256_text(str(doc["source"])))
        samples.append(
            {
                "id": doc["id"],
                "sha256": doc["sha256"],
                "layer": doc.get("layer", "unseen_real"),
                "split": doc.get("split", "dev"),
                "direction": doc.get("direction", "zh->en"),
                "family": doc.get("family", f"family-{index}"),
                "text_class": doc.get("text_class", "test"),
                "chars": len(str(doc["source"])),
                "is_long_document": False,
                "overlap_band": "none",
            }
        )
    corpus_path = corpus_dir / "corpus.jsonl"
    ev.write_jsonl(corpus_path, docs)
    manifest = {
        "samples": samples,
        "manifest_sha256": ev.sha256_text(ev.canonical_json(samples)),
    }
    manifest_path = corpus_dir / "corpus_manifest.json"
    ev.write_json(manifest_path, manifest)
    return corpus_path, manifest_path


def _run_args(corpus: Path, manifest: Path, out_dir: Path, *extra: str) -> object:
    return ev.build_parser().parse_args(
        ["run", "--corpus", str(corpus), "--manifest", str(manifest), "--out-dir", str(out_dir), *extra]
    )


# ---------------------------------------------------------------------------
# 1. Worst-case budget: Core and Direct are bounded separately, and an
#    over-budget run refuses before building a transport.
# ---------------------------------------------------------------------------


def test_worst_case_bound_separates_core_and_direct_and_refuses_before_request(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(ev, "segment_texts", lambda text: ["a", "b", "c"])
    policy = ev.RequestPolicyConfig(max_retries=2, max_corrective_calls_per_segment=1)
    doc = {"id": "doc-1", "layer": "unseen_real", "source": "fits in one Direct request", "direction": "zh->en"}

    bound = ev.worst_case_for_document(doc, policy=policy)
    assert bound["segments"] == 3
    # Core-like arms pay one base call plus one corrective call per segment,
    # each retried up to (1 + retries) times.
    assert bound["core_arm_calls"] == 3 * (1 + 1) * (1 + 2) == 18
    # Direct has no corrective call: one call for a text that fits, times retries.
    assert bound["direct_arm_calls"] == 1 * (1 + 2) == 3
    assert bound["total"] == 2 * 18 + 3

    # The whole-corpus sum is checked before anything runs.
    with pytest.raises(ev.BudgetExceededError):
        ev.precheck_budget([doc], policy=policy, max_requests=bound["total"] - 1)
    relaxed = ev.precheck_budget([doc], policy=policy, max_requests=bound["total"], raise_on_exceed=False)
    assert relaxed["within_budget"] is True
    assert relaxed["per_arm"] == {"direct": 3, "prod": 18, "candidate": 18}

    corpus, manifest = _write_corpus(tmp_path / "corpus", [dict(doc)])
    out_dir = tmp_path / "out"

    def forbidden_transport() -> object:
        raise AssertionError("a transport was built before the budget check")

    monkeypatch.setattr(ev, "_echo_transport", forbidden_transport)
    args = _run_args(corpus, manifest, out_dir, "--dry-run", "--max-retries", "2", "--max-requests", str(bound["total"] - 1))
    with pytest.raises(ev.BudgetExceededError):
        ev.run_command(args)
    # The precheck report is written, the run is not.
    assert (out_dir / "budget_precheck.json").is_file()
    assert not (out_dir / "runs.jsonl").exists()


# ---------------------------------------------------------------------------
# 2. Corpus build: family-based Dev/Holdout split with zero leakage, old
#    fixture exclusion, de-identification, determinism.
# ---------------------------------------------------------------------------


def _textmap(path: Path, rows: list[tuple[str, str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps([{"Id": key, "Content": content} for key, content in rows], ensure_ascii=False),
        encoding="utf-8",
    )


def _build_test_sources(tmp_path: Path) -> ev.CorpusSources:
    posts = [
        "鸣潮 4.0 版本公告：今汐与长离将在今州议事厅会面。联系 https://example.invalid/x @someone",
        "本周活动开启，完成挑战可领取星声奖励，详情见频道置顶。",
        "The event runs until 12:00 UTC+8; bring your best Echo setup.",
    ]
    posts_path = tmp_path / "posts.jsonl"
    ev.write_jsonl(
        posts_path,
        [{"post_id": str(index), "post_date": "2026-01-01", "text": text} for index, text in enumerate(posts, 1)],
    )
    old_fixture = tmp_path / "old-fixture.json"
    old_fixture.write_text(json.dumps({"samples": [{"source": posts[0]}]}), encoding="utf-8")

    textmaps = tmp_path / "Textmaps"
    _textmap(
        textmaps / "en" / "activity" / "Activity.json",
        [("Quest_1_a", "Jinhsi cast Resonance Liberation for 120 damage."), ("Quest_2_a", "The Echo is not ready.")],
    )
    _textmap(
        textmaps / "zh-Hans" / "activity" / "Activity.json",
        [("Quest_1_a", "今汐施放共鸣解放，造成120点伤害。"), ("Quest_2_a", "声骸尚未准备好。")],
    )
    _textmap(
        textmaps / "en" / "multi_text_1sthalf" / "MultiText.json",
        [("Talk_1_a", "Rover: the Black Shores are quiet tonight."), ("Talk_2_a", "Changli waits at the gate.")],
    )
    _textmap(
        textmaps / "zh-Hans" / "multi_text_1sthalf" / "MultiText.json",
        [("Talk_1_a", "漂泊者：黑海岸今晚很安静。"), ("Talk_2_a", "长离在门口等候。")],
    )
    db_dir = tmp_path / "db"
    db_dir.mkdir()
    connection = sqlite3.connect(db_dir / "terms.db")
    try:
        connection.execute("CREATE TABLE terms (zh TEXT, en TEXT, category TEXT)")
        connection.executemany(
            "INSERT INTO terms VALUES (?, ?, ?)",
            [
                ("今汐", "Jinhsi", "resonator"),
                ("长离", "Changli", "resonator"),
                ("共鸣解放", "Resonance Liberation", "core_term"),
                ("声骸", "Echo", "core_term"),
                ("漂泊者", "Rover", "core_term"),
                ("黑海岸", "The Black Shores", "location"),
                ("星声", "Astrite", "item"),
            ],
        )
        connection.commit()
    finally:
        connection.close()
    return ev.CorpusSources(
        channel_posts=posts_path,
        channel_db_dir=db_dir,
        textmaps=textmaps,
        old_fixture=old_fixture,
        seed=7,
        max_official=12,
        max_long=0,
    )


def test_build_corpus_splits_without_leakage_and_is_deterministic(tmp_path: Path) -> None:
    sources = _build_test_sources(tmp_path)
    first = ev.build_corpus(sources, tmp_path / "out-a")
    second = ev.build_corpus(sources, tmp_path / "out-b")
    assert first == second, "same sources and seed must give the same manifest"

    integrity = first["integrity"]
    assert integrity["dev_holdout_shingle_leaks"] == 0
    assert integrity["dev_holdout_family_overlap"] == 0
    assert integrity["old_fixture_overlap"] == 0
    assert integrity["duplicate_source_hashes_within_split"] == 0
    assert integrity["private_identifiers_remaining"] == 0
    assert integrity["layers_without_dev_or_holdout"] == []
    for layer in ev.LAYERS:
        stats = first["layers"][layer]
        assert stats["total"] > 0
        assert stats["split_dev"] + stats["split_holdout"] == stats["total"]
    assert first["layers"]["unseen_real"]["split_dev"] > 0
    assert first["layers"]["unseen_real"]["split_holdout"] > 0

    docs = ev.read_jsonl(tmp_path / "out-a" / "corpus.jsonl")
    for layer in ev.LAYERS:
        layer_docs = [doc for doc in docs if doc["layer"] == layer]
        assert len({doc["sha256"] for doc in layer_docs}) == len(layer_docs)
    for digest in {doc["sha256"] for doc in docs}:
        assert len({doc["split"] for doc in docs if doc["sha256"] == digest}) == 1
    # The post that is already in the old fixture is excluded.
    assert not any("今汐与长离将在今州议事厅会面" in doc["source"] for doc in docs)
    # Channel posts are de-identified before they are frozen.
    for doc in docs:
        if doc["family"].startswith("channel-post:"):
            assert "http" not in doc["source"]
            assert "@someone" not in doc["source"]

    # Every family lives in exactly one split.
    family_splits: dict[str, set[str]] = {}
    for doc in docs:
        family_splits.setdefault(doc["family"], set()).add(doc["split"])
    assert all(len(splits) == 1 for splits in family_splits.values())

    # Manifest hashes are verifiable from the files.
    manifest = ev.read_json(tmp_path / "out-a" / "corpus_manifest.json")
    assert manifest["manifest_sha256"] == ev.sha256_text(ev.canonical_json(manifest["samples"]))
    ev._verify_corpus(tmp_path / "out-a" / "corpus.jsonl", tmp_path / "out-a" / "corpus_manifest.json")


# ---------------------------------------------------------------------------
# 3. Blind export: seeded shuffle, reversible key, no arm names in packets.
# ---------------------------------------------------------------------------


def test_blind_export_is_reversible_and_does_not_name_arms() -> None:
    runs = [
        {
            "doc_id": "doc-1",
            "arm": arm,
            "layer": "unseen_real",
            "direction": "zh->en",
            "final_output": f"output-of-{arm}",
            "first_pass_output": f"first-of-{arm}",
            "failed": False,
        }
        for arm in ev.ARMS
    ]
    packets, key = ev.export_blind(runs, seed=11)
    assert len(packets) == 1
    packet = packets[0]
    entry = key["documents"][packet["blind_id"]]
    assert sorted(entry["mapping"].values()) == sorted(ev.ARMS)
    for letter, arm in entry["mapping"].items():
        assert ev.unblind(key, packet["blind_id"], letter) == arm
        assert packet["candidates"][letter]["output"] == f"output-of-{arm}"
        assert packet["candidates"][letter]["first_pass_output"] == f"first-of-{arm}"
    packed = json.dumps(packets, ensure_ascii=False)
    for arm in ev.ARMS:
        assert f'"{arm}"' not in packed
    # Same seed, same shuffle.
    assert ev.export_blind(runs, seed=11) == (packets, key)


# ---------------------------------------------------------------------------
# 4. Pre-registered judge accounting: both-failed tie, half win, and human
#    versus model arbitration booked separately.
# ---------------------------------------------------------------------------


def test_aggregate_accounts_double_failure_and_separates_arbiters() -> None:
    key = {
        "documents": {
            "blind-0001": {"doc_id": "doc-1", "mapping": {"A": "direct", "B": "prod", "C": "candidate"}},
            "blind-0002": {"doc_id": "doc-2", "mapping": {"A": "direct", "B": "prod", "C": "candidate"}},
        }
    }
    judges = [
        # A:B -- judges disagree win/loss, a human arbiter resolves it.
        {"blind_id": "blind-0001", "judge_id": "j1", "verdicts": {"A:B": "A"}},
        {"blind_id": "blind-0001", "judge_id": "j2", "verdicts": {"A:B": "B"}},
        # A:C -- judges disagree win/loss, only a model arbiter is available.
        {"blind_id": "blind-0001", "judge_id": "j1", "verdicts": {"A:C": "A"}},
        {"blind_id": "blind-0001", "judge_id": "j2", "verdicts": {"A:C": "C"}},
        # B:C -- both judges call it a tie.
        {"blind_id": "blind-0001", "judge_id": "j1", "verdicts": {"B:C": "tie"}},
        {"blind_id": "blind-0001", "judge_id": "j2", "verdicts": {"B:C": "tie"}},
    ]
    arbitrations = [
        {"blind_id": "blind-0001", "pair": "A:B", "arbiter_kind": "human", "arbiter_id": "owner", "verdict": "A"},
        {"blind_id": "blind-0001", "pair": "A:B", "arbiter_kind": "model", "arbiter_id": "main", "verdict": "B"},
        {"blind_id": "blind-0001", "pair": "A:C", "arbiter_kind": "model", "arbiter_id": "main", "verdict": "A"},
    ]
    runs = [
        {"doc_id": "doc-1", "arm": arm, "failed": False} for arm in ev.ARMS
    ] + [
        {"doc_id": "doc-2", "arm": "direct", "failed": False},
        {"doc_id": "doc-2", "arm": "prod", "failed": True},
        {"doc_id": "doc-2", "arm": "candidate", "failed": True},
    ]
    corpus = [
        {"id": "doc-1", "layer": "unseen_real", "direction": "zh->en"},
        {"id": "doc-2", "layer": "official_bilingual", "direction": "en->zh"},
    ]
    report = ev.aggregate_judgments(
        key=key, judge_records=judges, arbitration_records=arbitrations, runs=runs, corpus=corpus, bootstrap=40
    )

    # The human arbiter wins over the model arbiter for A:B; A:C uses the model.
    assert report["arbitration_tally"] == {"human": 1, "model": 1}
    assert report["pair_status_counts"]["both_failed"] == 1
    assert report["pair_status_counts"]["single_fail"] == 2
    assert report["pair_status_counts"]["needs_arbitration"] == 2
    assert report["pair_status_counts"]["agreed"] == 1
    assert report["failure_pair_tally"] == {"candidate": 1, "prod": 1}

    documents = {row["doc_id"]: row for row in report["documents"]}
    # doc-1: A wins A:B (+1) and A:C (+1); B:C is a tie.
    assert documents["doc-1"]["direct"] == pytest.approx(1.0)
    assert documents["doc-1"]["prod"] == pytest.approx(-0.5)
    assert documents["doc-1"]["candidate"] == pytest.approx(-0.5)
    # doc-2: prod and candidate both fail against direct, and against each other.
    assert documents["doc-2"]["direct"] == pytest.approx(1.0)
    assert documents["doc-2"]["prod"] == pytest.approx(-0.5)
    assert documents["doc-2"]["candidate"] == pytest.approx(-0.5)

    overall = report["tables"]["overall"]
    assert overall["failure_rate"] == {"direct": 0.0, "prod": 0.5, "candidate": 0.5}
    assert overall["arms"]["direct"]["mean"] == pytest.approx(1.0)
    assert overall["arms"]["prod"]["mean"] == pytest.approx(-0.5)
    assert overall["arms"]["candidate"]["mean"] == pytest.approx(-0.5)
    # Stratified tables are present and document-equal.
    assert report["tables"]["official_bilingual"]["documents"] == 1
    assert report["tables"]["en_to_zh"]["documents"] == 1


def test_half_point_when_one_judge_wins_and_one_ties() -> None:
    assert ev.merge_judge_verdicts(1, 0) == (0.5, "half")
    assert ev.merge_judge_verdicts(-1, 0) == (-0.5, "half")
    assert ev.merge_judge_verdicts(1, -1) == (None, "needs_arbitration")
    assert ev.merge_judge_verdicts(1, 1) == (1.0, "agreed")
    assert ev.merge_judge_verdicts(None, 1) == (None, "missing_judge")


# ---------------------------------------------------------------------------
# 5. Credentials: in memory only, redacted in repr/public config, refused by
#    every result writer that would serialize them.
# ---------------------------------------------------------------------------


def test_api_key_never_reaches_repr_or_written_json(tmp_path: Path) -> None:
    api_key = "sk-test-SECRET-1234567890"
    models_json = tmp_path / "models.json"
    auth_json = tmp_path / "auth.json"
    models_json.write_text(
        json.dumps({"providers": {"opencode-go-2": {"baseUrl": "https://example.invalid/v1", "models": [{"id": "test-model"}]}}}),
        encoding="utf-8",
    )
    auth_json.write_text(json.dumps({"opencode-go-2": {"type": "api_key", "key": api_key}}), encoding="utf-8")
    config = ev.resolve_model_config(models_json=models_json, auth_json=auth_json, environ={})
    assert config.api_key.reveal() == api_key
    assert api_key not in repr(config)
    assert api_key not in str(config.api_key)
    assert api_key not in json.dumps(config.public())

    ev.assert_no_secret({"clean": "translation"})
    with pytest.raises(ev.SecretLeakError):
        ev.assert_no_secret({"leaked": api_key}, [config.api_key])
    with pytest.raises(ev.SecretLeakError):
        ev.assert_no_secret({"leaked": "prefix sk-abcdefgh1234 suffix"})

    # A record carrying the key in its output is refused before it is written.
    doc = {"id": "doc-1", "layer": "unseen_real", "split": "dev", "direction": "zh->en", "source": "今汐"}
    result = {
        "final_output": f"leaked {api_key}",
        "first_pass_output": None,
        "failed": False,
        "timeout": False,
        "error_code": None,
        "llm_calls": 1,
        "prompt_tokens": 1,
        "completion_tokens": 1,
        "total_tokens": 2,
        "e2e_latency_ms": 1.0,
        "response_models": ["test-model"],
    }
    record = ev._record_from_result(doc, "candidate", config, ev.RequestPolicyConfig(), result, [])
    with pytest.raises(ev.SecretLeakError):
        ev.assert_no_secret([record], [config.api_key])
    out = tmp_path / "runs.jsonl"
    clean = dict(record, final_output="今汐 = Jinhsi")
    ev.assert_no_secret([clean], [config.api_key])
    ev.write_jsonl(out, [clean])
    written = out.read_text(encoding="utf-8")
    assert api_key not in written
    assert "sk-" not in written
