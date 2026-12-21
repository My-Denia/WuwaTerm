"""Behavioural tests for the quality-v2 three-arm evaluation harness.

These tests pin the decisions that would silently invalidate a run if they
regressed: the worst-case request bound (and the refusal before any request),
the Dev/Holdout split, blind-export reversibility and sign handling, the
pre-registered judge accounting, source isolation, and credential hygiene.
They do not call a model and do not need the native segmentation kernel.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import sys
from pathlib import Path
from types import SimpleNamespace

import httpx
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
        doc.setdefault("split", "dev")
        doc.setdefault("layer", "unseen_real")
        doc.setdefault("direction", "zh->en")
        doc.setdefault("family", f"family-{index}")
        doc.setdefault("text_class", "test")
        doc.setdefault("sha256", ev.sha256_text(str(doc["source"])))
        samples.append(
            {
                "id": doc["id"],
                "sha256": doc["sha256"],
                "input_sha256": ev.sample_input_digest(doc),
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
        "schema": ev.MANIFEST_SCHEMA,
        "corpus_schema": ev.CORPUS_SCHEMA,
        "samples": samples,
        "manifest_sha256": ev.sha256_text(ev.canonical_json(samples)),
        "split_sha256": {split: ev.split_digest(samples, split) for split in ev.SPLITS},
    }
    manifest_path = corpus_dir / "corpus_manifest.json"
    ev.write_json(manifest_path, manifest)
    return corpus_path, manifest_path


def _run_args(corpus: Path, manifest: Path, out_dir: Path, *extra: str) -> object:
    return ev.build_parser().parse_args(
        ["run", "--corpus", str(corpus), "--manifest", str(manifest), "--out-dir", str(out_dir), *extra]
    )


def _record(doc_id: str, arm: str, *, failed: bool = False, output: str = "out") -> dict[str, object]:
    return {
        "doc_id": doc_id,
        "arm": arm,
        "layer": "unseen_real",
        "direction": "zh->en",
        "split": "dev",
        "source": "今汐",
        "final_output": output,
        "first_pass_output": output,
        "failed": failed,
        "llm_calls": 1,
        "total_tokens": 1,
    }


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
    args = _run_args(
        corpus,
        manifest,
        out_dir,
        "--dry-run",
        "--max-retries",
        "2",
        "--max-requests",
        str(bound["total"] - 1),
    )
    with pytest.raises(ev.BudgetExceededError):
        ev.run_command(args)
    # The precheck report is written, the run is not.
    assert (out_dir / "budget_precheck.json").is_file()
    assert not (out_dir / "runs.jsonl").exists()


# ---------------------------------------------------------------------------
# 2. Corpus build: family-based Dev/Holdout split with zero leakage, old
#    fixture exclusion, de-identification, determinism, full-input pinning.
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
    manifest_path = tmp_path / "out-a" / "corpus_manifest.json"
    manifest = ev.read_json(manifest_path)
    assert manifest["manifest_sha256"] == ev.sha256_text(ev.canonical_json(manifest["samples"]))
    ev._verify_corpus(tmp_path / "out-a" / "corpus.jsonl", manifest_path)

    # Changing a non-source input (direction) is caught even though the source
    # text and its SHA-256 are untouched.
    tampered = [dict(doc) for doc in docs]
    tampered[0]["direction"] = "en->zh" if tampered[0]["direction"] == "zh->en" else "zh->en"
    ev.write_jsonl(tmp_path / "out-a" / "corpus.jsonl", tampered)
    with pytest.raises(ev.EvalError, match="input SHA-256"):
        ev._verify_corpus(tmp_path / "out-a" / "corpus.jsonl", manifest_path)

    # The split is part of the pinned input too: moving a document from Dev to
    # Holdout changes what the corpus means.
    tampered = [dict(doc) for doc in docs]
    tampered[0]["split"] = "holdout" if tampered[0]["split"] == "dev" else "dev"
    ev.write_jsonl(tmp_path / "out-a" / "corpus.jsonl", tampered)
    with pytest.raises(ev.EvalError, match="input SHA-256"):
        ev._verify_corpus(tmp_path / "out-a" / "corpus.jsonl", manifest_path)

    # Duplicate and missing ids are rejected, not silently collapsed.
    ev.write_jsonl(tmp_path / "out-a" / "corpus.jsonl", [*docs, docs[0]])
    with pytest.raises(ev.EvalError, match="duplicate sample ids"):
        ev._verify_corpus(tmp_path / "out-a" / "corpus.jsonl", manifest_path)
    ev.write_jsonl(tmp_path / "out-a" / "corpus.jsonl", docs)
    extra_manifest = dict(manifest)
    extra_manifest["samples"] = [*manifest["samples"], {**manifest["samples"][0], "id": "not-in-corpus"}]
    extra_manifest["manifest_sha256"] = ev.sha256_text(ev.canonical_json(extra_manifest["samples"]))
    extra_path = tmp_path / "out-a" / "extra_manifest.json"
    ev.write_json(extra_path, extra_manifest)
    with pytest.raises(ev.EvalError, match="disagree on sample ids"):
        ev._verify_corpus(tmp_path / "out-a" / "corpus.jsonl", extra_path)


# ---------------------------------------------------------------------------
# 3. Blind export: seeded shuffle, reversible key, no arm names in packets.
# ---------------------------------------------------------------------------


def test_segment_evidence_keeps_empty_answers_and_separates_repairs_from_retries() -> None:
    from wuwaterm.sentence import POST_VERIFY_REPAIR_PREFIX

    replies = iter([
        (200, "unassigned"), (200, ""), (200, "repair"), (503, "ignored"), (200, "draft"), (200, "extra")
    ])

    def respond(request: httpx.Request) -> httpx.Response:
        status, content = next(replies)
        return httpx.Response(status, json={"choices": [{"message": {"content": content}}]})

    transport = ev.RecordingTransport(httpx.MockTransport(respond), max_requests=6)

    async def exercise() -> None:
        async with httpx.AsyncClient(transport=transport) as client:
            async def send(instruction: str = "") -> None:
                messages = [{"role": "system", "content": instruction}]
                await client.post("https://example.invalid", json={"messages": messages})

            await send(POST_VERIFY_REPAIR_PREFIX)
            transport.start_segment()
            transport.before_model_call()
            await send()
            transport.before_model_call()
            await send(POST_VERIFY_REPAIR_PREFIX)
            assert transport.single_response("repair") == ""
            transport.start_segment()  # dictionary hit, no HTTP request
            transport.start_segment()
            transport.before_model_call()
            await send()
            await send()
            transport.before_model_call()
            await send()

    asyncio.run(exercise())
    assert transport.single_response("whole document") is None
    assert [s["first_response_raw"] for s in transport.segments] == ["", None, "draft"]
    assert [s["corrective_requested"] for s in transport.segments] == [True, False, True]
    assert [(c["segment_index"], c["kind"]) for c in transport.calls] == [
        (None, "unknown"), (0, "translation"), (0, "corrective"),
        (2, "translation"), (2, "translation"), (2, "corrective"),
    ]


def test_blind_export_is_reversible_and_does_not_name_arms() -> None:
    runs = [_record("doc-1", arm, output=f"output-of-{arm}") for arm in ev.ARMS]
    runs[0]["first_pass_output"] = "private draft"
    runs[0]["segments"] = [
        {
            "first_response_raw": "draft",
            "segment_output": "edited",
            "corrective_requested": True,
            "arm": ev.ARMS[0],
            "model": "hidden-version",
        }
    ]
    packets, key = ev.export_blind(runs, seed=11)
    assert len(packets) == 1
    packet = packets[0]
    assert set(packet) == {"blind_id", "layer", "direction", "source", "candidates"}
    entry = key["documents"][packet["blind_id"]]
    assert sorted(entry["mapping"].values()) == sorted(ev.ARMS)
    assert entry["layer"] == "unseen_real"
    assert entry["direction"] == "zh->en"
    for letter, arm in entry["mapping"].items():
        assert ev.unblind(key, packet["blind_id"], letter) == arm
        assert packet["candidates"][letter] == {"output": f"output-of-{arm}"}
    packed = json.dumps(packets, ensure_ascii=False)
    for arm in ev.ARMS:
        assert f'"{arm}"' not in packed
    # Same seed, same shuffle.
    assert ev.export_blind(runs, seed=11) == (packets, key)


# ---------------------------------------------------------------------------
# 4. Judge accounting: sign follows the real arm, not the letter slot.
# ---------------------------------------------------------------------------


def test_aggregate_sign_follows_real_arm_mapping() -> None:
    key = {
        "documents": {
            "blind-0001": {
                "doc_id": "doc-1",
                "layer": "unseen_real",
                "direction": "zh->en",
                "split": "dev",
                "mapping": {"A": "candidate", "B": "prod", "C": "direct"},
                "failed": {arm: False for arm in ev.ARMS},
            },
            "blind-0002": {
                "doc_id": "doc-2",
                "layer": "official_bilingual",
                "direction": "en->zh",
                "split": "holdout",
                "mapping": {"A": "candidate", "B": "prod", "C": "direct"},
                "failed": {arm: False for arm in ev.ARMS},
            },
        }
    }
    judges = [
        # doc-1: candidate (A) beats prod (B) and direct (C); prod beats direct.
        {"blind_id": "blind-0001", "judge_id": "j1", "verdicts": {"A:B": "A", "A:C": "A", "B:C": "B"}},
        {"blind_id": "blind-0001", "judge_id": "j2", "verdicts": {"A:B": "A", "A:C": "A", "B:C": "B"}},
        # doc-2: A:B disagrees (win/loss) -> human arbiter says B (prod wins);
        # the other pairs are ties.
        {"blind_id": "blind-0002", "judge_id": "j1", "verdicts": {"A:B": "A", "A:C": "tie", "B:C": "tie"}},
        {"blind_id": "blind-0002", "judge_id": "j2", "verdicts": {"A:B": "B", "A:C": "tie", "B:C": "tie"}},
    ]
    arbitrations = [
        {"blind_id": "blind-0002", "pair": "A:B", "arbiter_kind": "human", "arbiter_id": "owner", "verdict": "B"},
        {"blind_id": "blind-0002", "pair": "A:B", "arbiter_kind": "model", "arbiter_id": "main", "verdict": "A"},
    ]
    report = ev.aggregate_judgments(
        key=key, judge_records=judges, arbitration_records=arbitrations, bootstrap=20
    )
    documents = {row["doc_id"]: row for row in report["documents"]}
    # The old letter-order bug would flip candidate to negative here.
    assert documents["doc-1"]["candidate"] == pytest.approx(1.0)
    assert documents["doc-1"]["prod"] == pytest.approx(0.0)
    assert documents["doc-1"]["direct"] == pytest.approx(-1.0)
    # Human arbitration wins over the model one and is booked by itself.
    assert documents["doc-2"]["candidate"] == pytest.approx(-0.5)
    assert documents["doc-2"]["prod"] == pytest.approx(0.5)
    assert documents["doc-2"]["direct"] == pytest.approx(0.0)
    assert report["arbitration_tally"] == {"human": 1}
    overall = report["tables"]["overall"]
    assert overall["arms"]["candidate"]["mean"] == pytest.approx(0.25)
    assert overall["arms"]["prod"]["mean"] == pytest.approx(0.25)
    assert overall["arms"]["direct"]["mean"] == pytest.approx(-0.5)

    # A verdict for a letter outside the judged pair is invalid, not a loss.
    with pytest.raises(ev.EvalError, match="not in the pair"):
        ev.aggregate_judgments(
            key=key,
            judge_records=[{"blind_id": "blind-0001", "judge_id": "j1", "verdicts": {"A:B": "C"}}],
            bootstrap=5,
        )


# ---------------------------------------------------------------------------
# 5. Failures and strata come from the key when runs are omitted.
# ---------------------------------------------------------------------------


def test_aggregate_uses_key_failures_and_metadata_without_runs() -> None:
    key = {
        "documents": {
            "blind-0001": {
                "doc_id": "doc-1",
                "layer": "official_bilingual",
                "direction": "en->zh",
                "split": "holdout",
                "mapping": {"A": "direct", "B": "prod", "C": "candidate"},
                "failed": {"direct": False, "prod": True, "candidate": True},
            }
        }
    }
    report = ev.aggregate_judgments(key=key, judge_records=[], bootstrap=10)
    document = report["documents"][0]
    assert document["layer"] == "official_bilingual"
    assert document["direction"] == "en->zh"
    # direct won both pairs, prod and candidate each lost one and tied the other.
    assert document["direct"] == pytest.approx(1.0)
    assert document["prod"] == pytest.approx(-0.5)
    assert document["candidate"] == pytest.approx(-0.5)
    assert report["pair_status_counts"]["both_failed"] == 1
    assert report["pair_status_counts"]["single_fail"] == 2
    assert report["failure_pair_tally"] == {"candidate": 1, "prod": 1}
    overall = report["tables"]["overall"]
    assert overall["failure_rate"] == {"direct": 0.0, "prod": 1.0, "candidate": 1.0}
    assert report["tables"]["official_bilingual"]["documents"] == 1
    assert report["tables"]["en_to_zh"]["documents"] == 1

    # Supplied runs must agree with the key, never silently override it.
    bad_runs = [_record("doc-1", arm, failed=False) for arm in ev.ARMS]
    with pytest.raises(ev.EvalError, match="disagree on failure"):
        ev.aggregate_judgments(key=key, judge_records=[], runs=bad_runs, bootstrap=10)
    # A corpus with different metadata is a contradiction too.
    bad_corpus = [{"id": "doc-1", "layer": "unseen_real", "direction": "zh->en"}]
    with pytest.raises(ev.EvalError, match="disagree on layer"):
        ev.aggregate_judgments(key=key, judge_records=[], corpus=bad_corpus, bootstrap=10)


def test_half_point_when_one_judge_wins_and_one_ties() -> None:
    assert ev.merge_judge_verdicts(1, 0) == (0.5, "half")
    assert ev.merge_judge_verdicts(-1, 0) == (-0.5, "half")
    assert ev.merge_judge_verdicts(1, -1) == (None, "needs_arbitration")
    assert ev.merge_judge_verdicts(1, 1) == (1.0, "agreed")
    assert ev.merge_judge_verdicts(None, 1) == (None, "missing_judge")


# ---------------------------------------------------------------------------
# 6. Credentials: memory only, redacted in repr/public config, refused by every
#    write entry point.
# ---------------------------------------------------------------------------


def test_write_entry_points_refuse_key_material(tmp_path: Path) -> None:
    # The registry guard is what is under test; the value is a marker, not a
    # credential, so no scanner has to guess whether it is real.
    marker = "-".join(["local", "test", "marker", "value"])
    ev.register_secret(ev.Secret(marker))

    json_path = tmp_path / "leak.json"
    with pytest.raises(ev.SecretLeakError):
        ev.write_json(json_path, {"output": marker})
    assert not json_path.exists()

    jsonl_path = tmp_path / "leak.jsonl"
    with pytest.raises(ev.SecretLeakError):
        ev.write_jsonl(jsonl_path, [{"ok": 1}, {"output": "prefix sk-abcdefgh12345 suffix"}])
    assert not jsonl_path.exists()

    clean_path = tmp_path / "clean.json"
    ev.write_json(clean_path, {"translation": "今汐 = Jinhsi"})
    assert clean_path.is_file()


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


def test_direct_arm_reports_no_memory_use(tmp_path: Path) -> None:
    doc = {
        "id": "doc-1",
        "layer": "user_memory_closed_loop",
        "split": "dev",
        "direction": "zh->en",
        "source": "今汐",
        "user_glossary_references": [{"source": "今汐", "target": "Jinxi"}],
        "entity_profiles": [{"name": "Jinhsi", "rendering": "Jinxi", "pronoun": "they"}],
    }
    result = {
        "final_output": "Jinxi",
        "first_pass_output": "Jinxi",
        "failed": False,
        "timeout": False,
        "error_code": None,
        "llm_calls": 1,
        "prompt_tokens": 1,
        "completion_tokens": 1,
        "total_tokens": 2,
        "e2e_latency_ms": 1.0,
        "response_models": ["m"],
    }
    config = ev.ModelConfig(base_url="https://dry.invalid/v1", model="m", api_key=ev.Secret(""))
    direct = ev._record_from_result(doc, "direct", config, ev.RequestPolicyConfig(), result, [])
    candidate = ev._record_from_result(doc, "candidate", config, ev.RequestPolicyConfig(), result, [])
    assert direct["memory_context_available"] is True
    assert direct["memory_context_used"] is False
    assert candidate["memory_context_used"] is True


# ---------------------------------------------------------------------------
# 7. Source isolation and dry-run dispatch.
# ---------------------------------------------------------------------------


def test_arm_worker_entry_verifies_its_src_and_runs_dry(tmp_path: Path) -> None:
    # The real worker entry (argument -> sys.path -> import check -> arm) with a
    # dry-run job and the fixture databases. No network is touched.
    terms_db, knowledge_db = ev._dry_run_databases(tmp_path)
    doc = {"id": "doc-1", "layer": "unseen_real", "direction": "zh->en", "source": "今汐", "split": "dev"}
    job = {
        "doc": doc,
        "terms_db": str(terms_db),
        "knowledge_db": str(knowledge_db),
        "model": "dry-model",
        "base_url": "https://dry.invalid/v1",
        "policy": ev.RequestPolicyConfig().public(),
        "timeout_seconds": 5.0,
        "max_requests": 2,
        "dry_run": True,
        "arm": "prod",
    }
    job_path, out_path = tmp_path / "job.json", tmp_path / "out.json"
    ev.write_json(job_path, job)
    rc = ev.arm_worker_main(SimpleNamespace(prod_src=str(ev.ROOT), job=str(job_path), out=str(out_path)))
    assert rc == 0
    record = ev.read_json(out_path)
    assert record["arm"] == "prod"
    assert record["failed"] is False
    assert record["final_output"] == "Jinhsi"

    # A checkout that is not a source tree fails before any request.
    with pytest.raises(ev.EvalError):
        ev.arm_worker_main(SimpleNamespace(prod_src=str(tmp_path / "nope"), job=str(job_path), out=str(out_path)))


def test_import_origin_rejects_a_foreign_tree(tmp_path: Path) -> None:
    assert ev.verify_import_origin("candidate", ev.ROOT / "src") == (ev.ROOT / "src" / "wuwaterm").resolve()
    with pytest.raises(ev.EvalError, match="imported wuwaterm from"):
        ev.verify_import_origin("candidate", tmp_path / "wrong")
    assert ev.prod_checkout_root(ev.ROOT) == ev.ROOT.resolve()
    assert ev.prod_checkout_root(ev.ROOT / "src") == ev.ROOT.resolve()
    with pytest.raises(ev.EvalError):
        ev.prod_checkout_root(tmp_path / "not-a-checkout")


def test_legacy_g4_options_only_fills_a_legacy_false_default() -> None:
    # The pinned prod checkout is a build whose G4 switches still default to
    # off, so the harness has to ask for them explicitly there. A build that
    # fixes the policy on, or no longer accepts the retired arguments, gets
    # nothing.
    import wuwaterm.sentence as sentence_module

    class LegacyDefaults:
        def __init__(
            self,
            *args: object,
            en_zh_soft_all: bool = False,
            post_verify_repair: bool = False,
            **kwargs: object,
        ) -> None:
            pass

    class AlreadyFixed:
        def __init__(
            self,
            *,
            en_zh_soft_all: bool = True,
            post_verify_repair: bool = True,
        ) -> None:
            pass

    assert ev._legacy_g4_options(LegacyDefaults) == {
        "en_zh_soft_all": True,
        "post_verify_repair": True,
    }
    assert ev._legacy_g4_options(AlreadyFixed) == {}
    assert ev._legacy_g4_options(sentence_module.SentenceTranslator) == {}


def test_dry_run_dispatch_shuffles_all_arms_and_never_uses_live_transport(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    docs = [
        {"id": f"doc-{index}", "layer": "unseen_real", "direction": "zh->en", "source": "今汐", "split": "dev"}
        for index in range(4)
    ]
    policy = ev.RequestPolicyConfig()
    budget = ev.precheck_budget(docs, policy=policy, max_requests=1000)
    order_seen: list[str] = []
    prod_dry_run: list[bool] = []

    async def fake_run_one_arm(doc, arm, **kwargs):
        order_seen.append(arm)
        assert isinstance(kwargs["inner_transport"], httpx.MockTransport)
        return _record(doc["id"], arm)

    def fake_run_prod(doc, **kwargs):
        order_seen.append("prod")
        prod_dry_run.append(bool(kwargs["dry_run"]))
        assert kwargs["model_config"].api_key.reveal() == "dry-run-key"
        return _record(doc["id"], "prod")

    monkeypatch.setattr(ev, "_run_one_arm", fake_run_one_arm)
    monkeypatch.setattr(ev, "_run_prod_document", fake_run_prod)
    monkeypatch.setattr(ev, "_live_transport", lambda: (_ for _ in ()).throw(AssertionError("live transport in dry run")))

    inner = ev._echo_transport()
    asyncio.run(
        ev._run_all_documents(
            docs,
            budget=budget,
            model_config=ev.ModelConfig(base_url="https://dry.invalid/v1", model="m", api_key=ev.Secret("dry-run-key")),
            policy=policy,
            terms_db=tmp_path / "terms.db",
            knowledge_db=tmp_path / "knowledge.db",
            inner=inner,
            timeout_seconds=1.0,
            prod_root=tmp_path / "fake-prod",
            prod_python=sys.executable,
            tmp_dir=tmp_path,
            seed=3,
            dry_run=True,
        )
    )
    assert prod_dry_run == [True] * len(docs)
    expected = [arm for doc in docs for arm in ev._arm_order(str(doc["id"]), 3)]
    assert order_seen == expected
    # The common shuffle is not "prod always first".
    assert any(order[0] != "prod" for order in (ev._arm_order(str(doc["id"]), 3) for doc in docs))


def test_prod_worker_job_forwards_dry_run_without_credentials(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    captured: dict[str, object] = {}

    def fake_run(command, **kwargs):
        job_path = Path(command[command.index("--job") + 1])
        out_path = Path(command[command.index("--out") + 1])
        captured["job"] = json.loads(job_path.read_text(encoding="utf-8"))
        captured["env"] = dict(kwargs["env"])
        out_path.write_text(json.dumps({"doc_id": "doc-1", "arm": "prod"}), encoding="utf-8")
        return SimpleNamespace(returncode=0, stderr="", stdout="")

    monkeypatch.setattr(ev.subprocess, "run", fake_run)
    doc = {"id": "doc-1", "layer": "unseen_real", "direction": "zh->en", "source": "今汐", "split": "dev"}
    record = ev._run_prod_document(
        doc,
        model_config=ev.ModelConfig(base_url="https://dry.invalid/v1", model="m", api_key=ev.Secret("")),
        policy=ev.RequestPolicyConfig(),
        terms_db=tmp_path / "terms.db",
        knowledge_db=tmp_path / "knowledge.db",
        prod_python=sys.executable,
        prod_root=tmp_path / "prod",
        timeout_seconds=1.0,
        max_requests=2,
        tmp_dir=tmp_path,
        dry_run=True,
    )
    assert record == {"doc_id": "doc-1", "arm": "prod"}
    assert captured["job"]["dry_run"] is True
    assert "WUWATERM_OPENAI_API_KEY" not in captured["env"]
    assert str((tmp_path / "prod" / "src").resolve()) in str(captured["env"]["PYTHONPATH"])


def test_core_arms_propagate_request_timeout_and_classify_internal_timeout(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    terms_db, knowledge_db = ev._dry_run_databases(tmp_path)
    from wuwaterm import application as application_module
    from wuwaterm.application import (
        ERROR_LLM_UNAVAILABLE,
        KIND_ERROR,
        TranslationOutcome,
    )
    from wuwaterm.llm_transport import LLMFailureDiagnostic

    doc = {
        "id": "doc-1",
        "layer": "unseen_real",
        "direction": "zh->en",
        "source": "今汐",
        "split": "dev",
    }
    model_config = ev.ModelConfig(
        base_url="https://dry.invalid/v1",
        model="m",
        api_key=ev.Secret("dry-run-key"),
    )
    policy = ev.RequestPolicyConfig()
    outcome_reason = {"value": "timeout"}
    seen_timeouts: list[float] = []
    seen_budgets: list[object] = []

    async def fake_translate_request(service, translator, job, **kwargs):
        seen_timeouts.append(float(translator.llm_timeout_seconds))
        seen_budgets.append(kwargs.get("execution_budget"))
        return TranslationOutcome(
            kind=KIND_ERROR,
            text="unavailable",
            error_code=ERROR_LLM_UNAVAILABLE,
            llm_failure=LLMFailureDiagnostic(outcome_reason["value"]),
        )

    monkeypatch.setattr(application_module, "translate_request_async", fake_translate_request)

    async def run_candidate(reason: str) -> dict:
        outcome_reason["value"] = reason
        return await ev._run_one_arm(
            doc,
            "candidate",
            model_config=model_config,
            policy=policy,
            terms_db=terms_db,
            knowledge_db=knowledge_db,
            inner_transport=ev._echo_transport(),
            timeout_seconds=7.5,
            max_requests=4,
        )

    timed = asyncio.run(run_candidate("timeout"))
    assert seen_timeouts[-1] == 7.5
    assert getattr(seen_budgets[-1], "timeout_seconds") == 7.5
    assert timed["timeout"] is True
    assert timed["failed"] is True
    assert timed["error_code"] == "llm_unavailable"
    assert timed["final_output"] == ""
    assert timed["request_timeout_seconds"] == 7.5
    assert timed["document_timeout_seconds"] == 7.5

    ordinary = asyncio.run(run_candidate("request"))
    assert ordinary["timeout"] is False
    assert ordinary["failed"] is True
    assert ordinary["error_code"] == "llm_unavailable"

    outcome_reason["value"] = "timeout"
    job = {
        "doc": doc,
        "terms_db": str(terms_db),
        "knowledge_db": str(knowledge_db),
        "model": "dry-model",
        "base_url": "https://dry.invalid/v1",
        "policy": policy.public(),
        "timeout_seconds": 9.5,
        "max_requests": 4,
        "dry_run": True,
        "arm": "prod",
    }
    job_path, out_path = tmp_path / "worker-job.json", tmp_path / "worker-out.json"
    ev.write_json(job_path, job)
    rc = ev.arm_worker_main(
        SimpleNamespace(prod_src=str(ev.ROOT), job=str(job_path), out=str(out_path))
    )
    assert rc == 0
    worker_record = ev.read_json(out_path)
    assert seen_timeouts[-1] == 9.5
    assert getattr(seen_budgets[-1], "timeout_seconds") == 9.5
    assert worker_record["timeout"] is True
    assert worker_record["failed"] is True
    assert worker_record["error_code"] == "llm_unavailable"
    assert worker_record["request_timeout_seconds"] == 9.5
    assert worker_record["document_timeout_seconds"] == 9.5


def test_direct_arm_classifies_client_timeout_without_rewriting_error_code(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ev._ensure_candidate_src()
    from wuwaterm.llm_transport import LLMTranslationError, TRANSLATION_UNAVAILABLE_NOTICE

    doc = {
        "id": "doc-1",
        "layer": "unseen_real",
        "direction": "zh->en",
        "source": "今汐",
        "split": "dev",
    }

    async def run_with_exception(factory) -> dict:
        async def fail(*args, **kwargs):
            raise factory()

        monkeypatch.setattr("wuwaterm.llm_transport.post_chat_completion", fail)
        return await ev._run_direct_arm(
            doc,
            model_config=ev.ModelConfig(
                base_url="https://example.invalid/v1", model="m", api_key=ev.Secret("")
            ),
            policy=ev.RequestPolicyConfig(),
            transport=ev.RecordingTransport(
                httpx.MockTransport(lambda request: httpx.Response(200, json={"choices": []})),
                max_requests=2,
            ),
            timeout_seconds=3.25,
        )

    timed = asyncio.run(
        run_with_exception(
            lambda: LLMTranslationError(TRANSLATION_UNAVAILABLE_NOTICE, reason="timeout")
        )
    )
    assert timed["timeout"] is True
    assert timed["failed"] is True
    assert timed["error_code"] == "LLMTranslationError"
    assert timed["request_timeout_seconds"] == 3.25
    assert timed["document_timeout_seconds"] is None

    ordinary = asyncio.run(
        run_with_exception(
            lambda: LLMTranslationError(TRANSLATION_UNAVAILABLE_NOTICE, reason="request")
        )
    )
    assert ordinary["timeout"] is False
    assert ordinary["failed"] is True
    assert ordinary["error_code"] == "LLMTranslationError"

    client_timeout = asyncio.run(
        run_with_exception(
            lambda: httpx.ReadTimeout(
                "slow", request=httpx.Request("POST", "https://example.invalid/v1")
            )
        )
    )
    assert client_timeout["timeout"] is True
    assert client_timeout["failed"] is True
    assert client_timeout["error_code"] == "ReadTimeout"


# ---------------------------------------------------------------------------
# 8. De-identification next to CJK, and hashed families.
# ---------------------------------------------------------------------------


def test_deidentify_chinese_adjacent_ids_and_family_hash(tmp_path: Path) -> None:
    assert ev.deidentify("编号12345678结束") == "编号[ID]结束"
    assert ev.deidentify("id9876543x") == "id[ID]x"
    assert ev.deidentify("伤害11266保持不变") == "伤害11266保持不变"  # 5 digits: game number, kept
    posts = tmp_path / "posts.jsonl"
    post_id = "987654321"
    ev.write_jsonl(
        posts,
        [{"post_id": post_id, "post_date": "2026-01-01", "text": "这是一条足够长的真实频道帖子，用于测试去标识化与家族名匿名化处理，内容覆盖多处细节与说明文字。"}],
    )
    samples, _skipped = ev._channel_samples(
        ev.CorpusSources(channel_posts=posts), [], set(), []
    )
    assert len(samples) == 1
    assert samples[0]["family"] == f"channel-post:{ev.sha256_text(post_id)[:12]}"
    assert post_id not in json.dumps(samples[0], ensure_ascii=False)


# ---------------------------------------------------------------------------
# 9. Direct arm: the before window is clearly read-only, and reassembly keeps
#    the original boundaries.
# ---------------------------------------------------------------------------


def test_direct_before_block_is_separate_and_reassembly_keeps_boundaries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pieces = [
        ev.DirectPiece("PRE0", "CORE0", "POST0"),
        ev.DirectPiece("PRE1", "CORE1", "POST1"),
    ]
    assert ev.reassemble_direct(pieces, ["T0", "T1"]) == "PRE0T0POST0PRE1T1POST1"

    message = ev.build_direct_user_message("PREVIOUS", "CURRENT")
    assert message.index("[Read-only preceding context") < message.index("PREVIOUS")
    assert message.index("PREVIOUS") < message.index("[Current paragraph")
    assert message.index("[Current paragraph") < message.index("CURRENT")
    assert message.count("CURRENT") == 1

    monkeypatch.setattr(ev, "segmentation_pieces", lambda text: pieces)
    monkeypatch.setattr(ev, "segment_texts", lambda text: [piece.core for piece in pieces])
    doc = {"id": "doc-1", "source": "x" * 2500, "direction": "zh->en"}
    inputs = ev.direct_request_inputs(doc, ev.RequestPolicyConfig())
    assert len(inputs) == 2
    assert "[Read-only preceding context" not in inputs[0]
    assert "[Read-only preceding context" in inputs[1]
    assert "CORE0" in inputs[1] and "CORE1" in inputs[1]
    assert inputs[1].count("CORE1") == 1

    answers = iter(["T0", "T1"])

    def respond(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"choices": [{"message": {"content": next(answers)}}]})

    async def complete(client, messages, **kwargs):
        response = await client.post("https://example.invalid", json={"messages": messages})
        return response.json()["choices"][0]["message"]["content"]

    monkeypatch.setattr("wuwaterm.llm_transport.post_chat_completion", complete)
    result = asyncio.run(
        ev._run_direct_arm(
            doc,
            model_config=ev.ModelConfig(base_url="https://example.invalid", model="m", api_key=ev.Secret("")),
            policy=ev.RequestPolicyConfig(),
            transport=ev.RecordingTransport(httpx.MockTransport(respond), max_requests=2),
            timeout_seconds=1.0,
        )
    )
    assert result["first_pass_output"] is None
    assert result["final_output"] == "PRE0T0POST0PRE1T1POST1"
    assert [s["first_response_raw"] for s in result["segments"]] == ["T0", "T1"]


# ---------------------------------------------------------------------------
# 10. Memory context actually carries entity profiles into the document anchor.
# ---------------------------------------------------------------------------


def test_generated_profile_survives_official_filter_and_enters_prompt() -> None:
    from wuwaterm.translation_plan import non_official_entity_profiles, render_context_instruction

    official_pool = [
        {
            "direction": "zh->en",
            "source": "今汐施放共鸣解放，造成120点伤害。",
            "reference": "Jinhsi cast Resonance Liberation for 120 damage.",
            "family": "textmap:Activity:1",
            "split_group": "textmap:Activity",
            "source_overlap": {"terms_db": 2, "knowledge_db": 0, "band": "low"},
            "expected_terms": [{"source": "今汐", "target": "Jinhsi", "category": "resonator"}],
        }
    ]
    probes = ev._memory_samples(official_pool, seed=1)
    probe = next(item for item in probes if item["entity_profiles"])
    assert probe["direction"] == "zh->en"  # inherited from the base sample

    context = ev._memory_context(probe)
    assert context is not None and context.document_anchor is not None
    official_surfaces = [probe["official_reference"]["target"], probe["official_reference"]["source"]]
    kept = non_official_entity_profiles(context.document_anchor.entity_profiles, official_surfaces)
    assert kept, "the generated profile must survive Core's official-surface filter"
    assert kept[0].pronoun or kept[0].address

    prompt = render_context_instruction(
        context,
        to_chinese=False,
        official_surfaces=official_surfaces,
    )
    assert kept[0].name in prompt
    assert (kept[0].pronoun or kept[0].address) in prompt


# ---------------------------------------------------------------------------
# 11. Strict corpus pins: a moved Dev/Holdout split or a shared family fails
#     closed before any request, not with a warning.
# ---------------------------------------------------------------------------


def test_verify_corpus_fails_closed_on_pins_and_split_leaks(tmp_path: Path) -> None:
    docs = [
        {"source": "今汐施放共鸣解放，造成120点伤害。", "split": "dev", "family": "shared-family"},
        {"source": "长离在门口等候，漂泊者即将到来。", "split": "holdout", "family": "shared-family"},
    ]
    corpus, manifest = _write_corpus(tmp_path / "corpus", [dict(doc) for doc in docs])
    # The same family on both sides of the split is an entity leak.
    with pytest.raises(ev.EvalError, match="split leaks"):
        ev._verify_corpus(corpus, manifest)

    clean_docs = [
        {"source": "今汐施放共鸣解放，造成120点伤害。", "split": "dev", "family": "family-a"},
        {"source": "长离在门口等候，漂泊者即将到来。", "split": "holdout", "family": "family-b"},
    ]
    corpus, manifest = _write_corpus(tmp_path / "clean", [dict(doc) for doc in clean_docs])
    ev._verify_corpus(corpus, manifest)
    manifest_data = ev.read_json(manifest)
    pinned = manifest_data["manifest_sha256"]

    # A manifest SHA that no longer matches its sample list is refused.
    tampered = dict(manifest_data)
    tampered["manifest_sha256"] = "0" * 64
    tampered_path = tmp_path / "clean" / "tampered-manifest.json"
    ev.write_json(tampered_path, tampered)
    with pytest.raises(ev.EvalError, match="manifest SHA-256"):
        ev._verify_corpus(corpus, tampered_path)

    # A moved split digest is refused even when the file's manifest SHA is fine.
    tampered = dict(manifest_data)
    tampered["split_sha256"] = dict(manifest_data["split_sha256"])
    tampered["split_sha256"]["holdout"] = "1" * 64
    ev.write_json(tampered_path, tampered)
    with pytest.raises(ev.EvalError, match="holdout split SHA-256"):
        ev._verify_corpus(corpus, tampered_path)

    # An external pin that disagrees with the manifest is refused.
    with pytest.raises(ev.EvalError, match="does not match the pinned"):
        ev._verify_corpus(corpus, manifest, expected_manifest_sha256="2" * 64)
    assert pinned == manifest_data["manifest_sha256"]


# ---------------------------------------------------------------------------
# 12. Burden: duplicate root causes collapse to one root, occurrences stay,
#     and the report carries densities, net gain and lookup burden.
# ---------------------------------------------------------------------------


def _burden_problem(**overrides: object) -> dict[str, object]:
    problem: dict[str, object] = {
        "severity": "must_fix",
        "root_cause_class": "official_name",
        "root_cause_id": "root-1",
        "occurrence_count": 1,
        "needs_lookup": True,
        "minimal_edit_chars": 2,
        "comparison_outcome": "unchanged",
    }
    problem.update(overrides)
    return problem


def test_burden_dedupes_roots_but_keeps_occurrences_and_lookup() -> None:
    corpus = [
        {"id": "doc-1", "source": "今汐" * 10, "layer": "unseen_real", "direction": "zh->en", "split": "dev"},
        {"id": "doc-2", "source": "长离" * 10, "layer": "unseen_real", "direction": "zh->en", "split": "dev"},
    ]
    annotations = [
        {
            "judge_id": "j1",
            "doc_id": "doc-1",
            "arm": "candidate",
            "problems": [
                _burden_problem(occurrence_count=3, comparison_outcome="broken_regression"),
                _burden_problem(occurrence_count=2, comparison_outcome="broken_regression"),
                _burden_problem(
                    root_cause_id="polish-1",
                    severity="polish",
                    root_cause_class="structure_tag",
                    needs_lookup=False,
                    occurrence_count=1,
                    comparison_outcome="unchanged",
                ),
            ],
        },
        {"judge_id": "j1", "doc_id": "doc-2", "arm": "candidate", "problems": []},
    ]
    report = ev.aggregate_burden(annotations, corpus=corpus, bootstrap=40)
    candidate = report["by_arm"]["candidate"]
    assert candidate["documents"] == 2
    assert candidate["source_non_empty_scalars"] == 40
    assert candidate["must_fix"]["root_causes_total"]["value"] == 1
    assert candidate["must_fix"]["occurrences_total"]["value"] == 5
    assert candidate["must_fix"]["root_causes_per_1k_source_scalars"]["value"] == pytest.approx(25.0)
    assert candidate["deliverable"]["zero_must_fix_rate"]["value"] == pytest.approx(0.5)
    assert candidate["deliverable"]["at_most_one_polish_rate"]["value"] == pytest.approx(1.0)
    assert candidate["deliverable"]["deliverable_rate"]["value"] == pytest.approx(0.5)
    assert candidate["comparison"]["by_root_causes"]["net_gain"]["value"] == -1
    assert candidate["comparison"]["by_occurrences"]["net_gain"]["value"] == -5
    assert candidate["comparison"]["by_root_causes"]["destruction_rate"]["value"] is None
    assert candidate["lookup_burden"]["must_fix_root_causes_total"]["value"] == 1
    assert candidate["lookup_burden"]["net_change_root_causes"]["value"] == -1
    assert candidate["lookup_burden"]["lookup_broken_regression_root_causes"]["value"] == 1
    assert candidate["minimal_edit_chars"]["note"].startswith("minimal character edit distance")
    assert candidate["efficiency"]["total_tokens"]["value"] is None
    assert candidate["deliverable"]["zero_must_fix_rate"]["ci95"] != [None, None]

    # The same root cause cannot flip its own classification between records.
    conflicting = [dict(annotations[0])]
    conflicting[0]["problems"] = [  # type: ignore[list-item]
        _burden_problem(comparison_outcome="broken_regression"),
        _burden_problem(comparison_outcome="improved"),
    ]
    with pytest.raises(ev.EvalError, match="conflicting comparison_outcome"):
        ev.aggregate_burden(conflicting, corpus=corpus, bootstrap=5)


# ---------------------------------------------------------------------------
# 13. Two judges: root-cause kappa gates the release and every divergence
#     lands in one of the four reconciliation buckets.
# ---------------------------------------------------------------------------


def _judge_rows(
    judge_id: str, problems: list[dict[str, object]]
) -> list[dict[str, object]]:
    return [
        {
            "judge_id": judge_id,
            "doc_id": "doc-1",
            "arm": "candidate",
            "problems": problems,
        }
    ]


def test_agreement_gate_and_divergence_reconciliation(tmp_path: Path) -> None:
    shared = [
        _burden_problem(root_cause_id=f"shared-{index}", comparison_outcome="unchanged")
        for index in range(8)
    ]
    judge_a = shared + [
        _burden_problem(
            root_cause_id="severity-mismatch",
            severity="must_fix",
        ),
        _burden_problem(
            root_cause_id="a-only-official",
            root_cause_class="attribution_reference",
            comparison_outcome="new_error",
        ),
        _burden_problem(
            root_cause_id="a-only-class",
            root_cause_class="semantic_mechanics",
            comparison_outcome="new_error",
        ),
    ]
    judge_b = shared + [
        _burden_problem(
            root_cause_id="severity-mismatch",
            severity="polish",
        ),
        _burden_problem(
            root_cause_id="b-only-class",
            root_cause_class="semantic_mechanics",
            comparison_outcome="new_error",
        ),
        _burden_problem(
            root_cause_id="b-only-faith",
            root_cause_class="faithfulness",
            needs_lookup=False,
            comparison_outcome="new_error",
        ),
    ]
    report = ev.score_agreement(_judge_rows("a", judge_a) + _judge_rows("b", judge_b))
    assert report["cohen_kappa"] < 0.6
    assert report["gate"]["passed"] is False
    assert report["counts"]["judge_a"]["must_fix_root_causes"] == 11
    assert report["counts"]["judge_b"]["must_fix_root_causes"] == 10
    assert set(report["divergence"]["by_category"]) == set(ev.DIVERGENCE_CATEGORIES)
    assert all(count > 0 for count in report["divergence"]["by_category"].values())
    assert report["divergence"]["total"] == sum(report["divergence"]["by_category"].values())

    # Two identical judges agree perfectly.
    identical = ev.score_agreement(_judge_rows("a", judge_a) + _judge_rows("b", judge_a))
    assert identical["cohen_kappa"] == pytest.approx(1.0)
    assert identical["gate"]["passed"] is True

    annotations = tmp_path / "judges.jsonl"
    ev.write_jsonl(
        annotations,
        _judge_rows("a", judge_a) + _judge_rows("b", judge_b),
    )
    out = tmp_path / "agreement.json"
    args = ev.build_parser().parse_args(
        ["score-agreement", "--annotations", str(annotations), "--out", str(out)]
    )
    assert ev.score_agreement_command(args) == 3
    assert ev.read_json(out)["gate"]["passed"] is False


# ---------------------------------------------------------------------------
# 14. Blind packets can carry one arm-independent official-fact card.
# ---------------------------------------------------------------------------


def test_export_blind_attaches_identical_official_facts(tmp_path: Path) -> None:
    terms_db = tmp_path / "terms.db"
    connection = sqlite3.connect(terms_db)
    try:
        connection.execute("CREATE TABLE terms (zh TEXT, en TEXT, category TEXT)")
        connection.executemany(
            "INSERT INTO terms VALUES (?, ?, ?)",
            [("今汐", "Jinhsi", "resonator"), ("长离", "Changli", "resonator")],
        )
        connection.commit()
    finally:
        connection.close()
    runs = [_record("doc-1", arm, output=f"out-{arm}") for arm in ev.ARMS]
    runs_path = tmp_path / "runs.jsonl"
    ev.write_jsonl(runs_path, runs)
    corpus_path = tmp_path / "corpus.jsonl"
    ev.write_jsonl(
        corpus_path,
        [{"id": "doc-1", "source": "今汐在长离的帮助下施放共鸣解放。"}],
    )
    packets: list[dict[str, object]] = []
    for seed in (5, 6):
        out = tmp_path / f"packets-{seed}.jsonl"
        key_out = tmp_path / f"key-{seed}.json"
        args = ev.build_parser().parse_args(
            [
                "export-blind",
                "--runs",
                str(runs_path),
                "--corpus",
                str(corpus_path),
                "--terms-db",
                str(terms_db),
                "--seed",
                str(seed),
                "--out",
                str(out),
                "--key-out",
                str(key_out),
            ]
        )
        assert ev.export_blind_command(args) == 0
        packet = ev.read_jsonl(out)[0]
        packets.append(packet)
        facts = packet["official_facts"]
        assert isinstance(facts, list)
        assert {fact["zh"] for fact in facts} == {"今汐", "长离"}
        key = ev.read_json(key_out)
        assert key["documents"][packet["blind_id"]]["official_facts_sha256"]
    # Arm shuffling changes the letters, not the official evidence.
    assert packets[0]["blind_id"] == packets[1]["blind_id"]
    assert packets[0]["official_facts"] == packets[1]["official_facts"]


# ---------------------------------------------------------------------------
# 15. Resolved defects leave the residual burden, stay deliverable and count
#     as net gain and lookup improvement.
# ---------------------------------------------------------------------------


def test_resolved_must_fix_is_deliverable_and_improves_net_gain_and_lookup() -> None:
    corpus = [
        {"id": "doc-1", "source": "今汐" * 10, "layer": "unseen_real", "direction": "zh->en", "split": "dev"},
    ]
    annotations = [
        {
            "judge_id": "j1",
            "doc_id": "doc-1",
            "arm": "candidate",
            "problems": [
                _burden_problem(
                    severity="resolved",
                    occurrence_count=2,
                    needs_lookup=True,
                    comparison_outcome="improved",
                )
            ],
        }
    ]
    report = ev.aggregate_burden(annotations, corpus=corpus, bootstrap=20)
    candidate = report["by_arm"]["candidate"]
    assert candidate["must_fix"]["root_causes_total"]["value"] == 0
    assert candidate["must_fix"]["occurrences_total"]["value"] == 0
    assert candidate["polish"]["root_causes_total"]["value"] == 0
    assert candidate["deliverable"]["zero_must_fix_rate"]["value"] == pytest.approx(1.0)
    assert candidate["deliverable"]["at_most_one_polish_rate"]["value"] == pytest.approx(1.0)
    assert candidate["deliverable"]["deliverable_rate"]["value"] == pytest.approx(1.0)
    assert candidate["comparison"]["by_root_causes"]["improved"]["value"] == 1
    assert candidate["comparison"]["by_root_causes"]["net_gain"]["value"] == 1
    assert candidate["comparison"]["by_root_causes"]["destruction_rate"]["value"] == pytest.approx(0.0)
    assert candidate["lookup_burden"]["must_fix_root_causes_total"]["value"] == 0
    assert candidate["lookup_burden"]["lookup_improved_root_causes"]["value"] == 1
    assert candidate["lookup_burden"]["net_change_root_causes"]["value"] == 1
    assert candidate["lookup_burden"]["net_change_root_causes"]["ci95"] == [1, 1]

    bad = [
        {
            **annotations[0],
            "problems": [
                _burden_problem(
                    severity="resolved",
                    needs_lookup=True,
                    comparison_outcome="unchanged",
                )
            ],
        }
    ]
    with pytest.raises(ev.EvalError, match="requires comparison_outcome 'improved'"):
        ev.aggregate_burden(bad, corpus=corpus, bootstrap=5)


# ---------------------------------------------------------------------------
# 16. Agreement: closed-grid kappa accepts high non-identical agreement;
#     root-cause class mismatch is a divergence; empty calibration fails.
# ---------------------------------------------------------------------------


def test_agreement_closed_grid_passes_high_nonidentical_agreement() -> None:
    records_a: list[dict[str, object]] = []
    records_b: list[dict[str, object]] = []
    for doc_index in range(10):
        doc_id = f"doc-{doc_index:02d}"
        problems_a: list[dict[str, object]] = []
        problems_b: list[dict[str, object]] = []
        for class_index, root_cause_class in enumerate(ev.ROOT_CAUSE_CLASSES):
            slot = doc_index * len(ev.ROOT_CAUSE_CLASSES) + class_index
            if slot < 24:
                problem = _burden_problem(
                    root_cause_id=f"shared-{slot}",
                    root_cause_class=root_cause_class,
                    needs_lookup=False,
                )
                problems_a.append(problem)
                problems_b.append(dict(problem))
            elif slot < 27:
                problems_a.append(
                    _burden_problem(
                        root_cause_id=f"a-{slot}",
                        root_cause_class=root_cause_class,
                        needs_lookup=False,
                    )
                )
            elif slot < 30:
                problems_b.append(
                    _burden_problem(
                        root_cause_id=f"b-{slot}",
                        root_cause_class=root_cause_class,
                        needs_lookup=False,
                    )
                )
        records_a.append(
            {"judge_id": "a", "doc_id": doc_id, "arm": "candidate", "problems": problems_a}
        )
        records_b.append(
            {"judge_id": "b", "doc_id": doc_id, "arm": "candidate", "problems": problems_b}
        )
    report = ev.score_agreement(records_a + records_b)
    assert report["grid_units"] == 60
    assert report["units"] == 30
    assert report["pair_agreement_rate"] == pytest.approx(0.9)
    assert report["cohen_kappa"] >= 0.6
    assert report["gate"]["passed"] is True
    assert report["root_cause_match_rate"] == pytest.approx(0.8)
    assert report["root_cause_f1"] == pytest.approx(round(48 / 54, 4))
    assert report["matched_unit_attribute_agreement_rate"] == pytest.approx(1.0)
    assert report["root_cause_id_counts"] == {
        "matched": 24,
        "only_a": 3,
        "only_b": 3,
        "union": 30,
    }


def test_agreement_class_mismatch_and_empty_set_fail_closed(tmp_path: Path) -> None:
    class_mismatch = (
        _judge_rows(
            "a",
            [
                _burden_problem(
                    root_cause_id="same-root",
                    root_cause_class="official_name",
                    needs_lookup=False,
                )
            ],
        )
        + _judge_rows(
            "b",
            [
                _burden_problem(
                    root_cause_id="same-root",
                    root_cause_class="faithfulness",
                    needs_lookup=False,
                )
            ],
        )
    )
    report = ev.score_agreement(class_mismatch)
    assert report["matched_unit_attribute_agreement_rate"] == pytest.approx(0.0)
    rows = report["divergence"]["rows"]
    assert len(rows) == 1
    assert rows[0]["category"] == "true_disagreement"

    empty_rows = _judge_rows("a", []) + _judge_rows("b", [])
    empty_report = ev.score_agreement(empty_rows)
    assert empty_report["units"] == 0
    assert empty_report["cohen_kappa"] is None
    assert empty_report["gate"]["passed"] is False
    annotations = tmp_path / "empty.jsonl"
    ev.write_jsonl(annotations, empty_rows)
    out = tmp_path / "empty-report.json"
    args = ev.build_parser().parse_args(
        ["score-agreement", "--annotations", str(annotations), "--out", str(out)]
    )
    assert ev.score_agreement_command(args) == 3
    assert ev.read_json(out)["gate"]["passed"] is False
    assert ev.read_json(out)["cohen_kappa"] is None


def test_agreement_unmatched_roots_ignore_matched_ids_and_conflict_fails_closed() -> None:
    shared = _burden_problem(
        root_cause_id="shared-root",
        root_cause_class="faithfulness",
        needs_lookup=False,
    )
    unilateral = _burden_problem(
        root_cause_id="new-root",
        root_cause_class="faithfulness",
        needs_lookup=False,
    )
    report = ev.score_agreement(
        _judge_rows("a", [shared, unilateral]) + _judge_rows("b", [shared])
    )
    rows = report["divergence"]["rows"]
    assert len(rows) == 1
    assert rows[0]["root_cause_id"] == "new-root"
    # The shared matched root must not make the new unilateral root look like a
    # counting/dedupe disagreement.
    assert rows[0]["category"] == "true_disagreement"

    conflicting = (
        _judge_rows(
            "a",
            [
                _burden_problem(
                    root_cause_id="conflict-root",
                    divergence_category="severity_threshold",
                )
            ],
        )
        + _judge_rows(
            "b",
            [
                _burden_problem(
                    root_cause_id="conflict-root",
                    divergence_category="true_disagreement",
                )
            ],
        )
    )
    with pytest.raises(ev.EvalError, match="conflicting divergence_category"):
        ev.score_agreement(conflicting)


# ---------------------------------------------------------------------------
# 17. Strict corpus verification: missing manifest fields and sample sha256
#     fields cannot bypass the split pin/leak checks.
# ---------------------------------------------------------------------------


def test_verify_corpus_rejects_missing_fields_and_ignores_sample_sha_bypass(
    tmp_path: Path,
) -> None:
    docs = [
        {"source": "今汐施放共鸣解放，造成120点伤害。", "split": "dev", "family": "family-a"},
        {"source": "长离在门口等候，漂泊者即将到来。", "split": "holdout", "family": "family-b"},
    ]
    corpus, manifest = _write_corpus(tmp_path / "corpus", [dict(doc) for doc in docs])
    ev._verify_corpus(corpus, manifest)

    # Removing a required v2 manifest field is refused, not ignored.
    manifest_data = ev.read_json(manifest)
    missing = dict(manifest_data)
    missing["samples"] = [dict(entry) for entry in manifest_data["samples"]]
    missing["samples"][0].pop("family")
    missing_path = tmp_path / "corpus" / "missing-field-manifest.json"
    ev.write_json(missing_path, missing)
    with pytest.raises(ev.EvalError, match="missing required field family"):
        ev._verify_corpus(corpus, missing_path)

    # A doc-level sha256 field that disagrees with the manifest is refused.
    corpus_docs = ev.read_jsonl(corpus)
    corpus_docs[0]["sha256"] = "f" * 64
    tampered_corpus = tmp_path / "corpus" / "tampered-sha-corpus.jsonl"
    ev.write_jsonl(tampered_corpus, corpus_docs)
    with pytest.raises(ev.EvalError, match="sha256 field disagreeing with the manifest"):
        ev._verify_corpus(tampered_corpus, manifest)

    # split_leak_report hashes the source itself and never trusts sample.sha256.
    fake_sha_samples = [
        {
            "id": "d1",
            "split": "dev",
            "family": "family-a",
            "sha256": "a" * 64,
            "source": "完全相同的源文用于检查跨分片泄漏。",
        },
        {
            "id": "d2",
            "split": "holdout",
            "family": "family-b",
            "sha256": "b" * 64,
            "source": "完全相同的源文用于检查跨分片泄漏。",
        },
    ]
    leaks = ev.split_leak_report(fake_sha_samples)
    assert leaks["dev_holdout_exact_source_leaks"] == 1


# ---------------------------------------------------------------------------
# 18. Fact card truncation keeps entities and terms before aliases and orders
#     by descending surface length within each type.
# ---------------------------------------------------------------------------


def test_fact_card_truncation_prioritizes_entities_terms_and_surface_length() -> None:
    source = "龍" * 200 + "潮" * 100 + "汐" * 60
    sources = {
        "schema": ev.FACT_CARD_SCHEMA,
        "terms": [
            ("潮" * (100 - index * 2), f"Term{index}", "category")
            for index in range(20)
        ],
        "kb_entities": [
            {
                "entity_id": f"entity-{index}",
                "entity_type": "item",
                "zh": "龍" * (200 - index * 5),
                "en": f"Entity{index}",
                "context_gloss": "",
                "trust_tier": "official_authoritative",
            }
            for index in range(20)
        ],
        "kb_aliases": [
            {
                "entity_id": f"entity-{index}",
                "alias_surface": "汐" * (60 - index),
                "lang": "zh",
                "alias_kind": "alias",
                "trust_tier": "community_curated",
            }
            for index in range(40)
        ],
        "cards": [],
    }
    facts = ev.build_fact_card(source, sources)
    assert len(facts) == 64
    assert [fact["kind"] for fact in facts[:20]] == ["entity"] * 20
    assert [fact["kind"] for fact in facts[20:40]] == ["term"] * 20
    assert [fact["kind"] for fact in facts[40:]] == ["alias"] * 24
    entity_lengths = [len(fact["zh"]) for fact in facts[:20]]
    term_lengths = [len(fact["zh"]) for fact in facts[20:40]]
    alias_lengths = [len(fact["surface"]) for fact in facts[40:]]
    assert entity_lengths == sorted(entity_lengths, reverse=True)
    assert term_lengths == sorted(term_lengths, reverse=True)
    assert alias_lengths == sorted(alias_lengths, reverse=True)
    assert alias_lengths[0] == 60
