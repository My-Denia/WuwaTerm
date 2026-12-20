from __future__ import annotations

import asyncio
import gzip
import json
from dataclasses import asdict
from pathlib import Path

import httpx
import pytest

from scripts import eval_vs_direct as ev
from wuwaterm.constants import get_source_profile
from wuwaterm.data_source import SourceProvenance
from wuwaterm.db import create_database
from wuwaterm.knowledge_builder import EntitySpec, create_knowledge_database
from wuwaterm.lookup import TermService
from wuwaterm.models import TermRecord

DATASET_PATH = Path(__file__).resolve().parent / "fixtures" / "eval-vs-direct-v1.json"


def test_frozen_dataset_schema_balance_and_uniqueness(tmp_path: Path) -> None:
    samples = ev.load_dataset(DATASET_PATH)
    assert len(samples) == 48
    assert sum(1 for s in samples if s.direction == "zh->en") == 24
    assert sum(1 for s in samples if s.direction == "en->zh") == 24

    by_cat: dict[str, dict[str, int]] = {}
    for s in samples:
        counts = by_cat.setdefault(s.category, {"zh->en": 0, "en->zh": 0})
        counts[s.direction] += 1
    assert len(by_cat) == 6
    for category, counts in by_cat.items():
        assert counts == {"zh->en": 4, "en->zh": 4}, f"imbalanced category {category}"

    bad_file = tmp_path / "bad.json"
    bad_file.write_text(
        json.dumps([
            {"id": "dup", "category": "c", "direction": "zh->en", "source": "今汐", "forbidden_terms": [], "notes": ""},
            {"id": "dup", "category": "c", "direction": "en->zh", "source": "Jinhsi", "forbidden_terms": [], "notes": ""},
        ]),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="duplicate"):
        ev.load_dataset(bad_file)


def test_dry_run_cli_and_reasoning_parity_and_blind_export(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    captured_payloads: list[tuple[str, dict[str, object]]] = []
    orig_factory = ev._build_dry_run_transport

    def recording_factory() -> httpx.AsyncBaseTransport:
        inner = orig_factory()
        orig_handle = inner.handle_async_request

        async def handle(request: httpx.Request) -> httpx.Response:
            arm, sample_id = ev._ACTIVE_CALL.get() or ("unknown", "unknown")
            captured_payloads.append((f"{arm}:{sample_id}", json.loads(request.content.decode("utf-8"))))
            return await orig_handle(request)

        inner.handle_async_request = handle  # type: ignore[method-assign]
        return inner

    monkeypatch.setattr(ev, "_build_dry_run_transport", recording_factory)

    json_out = tmp_path / "report.json"
    md_out = tmp_path / "report.md"
    blind_out = tmp_path / "blind.json"
    blind_key_out = tmp_path / "blind-key.json"
    frozen = ev.load_dataset(DATASET_PATH)
    subset = [s for s in frozen if s.direction == "zh->en"][:2]
    subset += [s for s in frozen if s.direction == "en->zh"][:2]
    dataset = tmp_path / "subset.json"
    dataset.write_text(
        json.dumps([asdict(s) for s in subset], ensure_ascii=False), encoding="utf-8"
    )
    rc = ev.main([
        "--dataset", str(dataset),
        "--dry-run",
        "--max-requests", "20",
        "--seed", "7",
        "--json-out", str(json_out),
        "--md-out", str(md_out),
        "--blind-out", str(blind_out),
        "--blind-key-out", str(blind_key_out),
    ])
    assert rc == 0

    report = json.loads(json_out.read_text(encoding="utf-8"))
    assert report["schema"] == "eval-vs-direct-report-v1"
    assert report["meta"]["dry_run"] is True
    assert report["meta"]["sample_count"] == 4
    # Two en->zh samples earn their one bounded post-verify repair.
    assert report["meta"]["total_requests"] == 10
    assert len(report["samples"]) == 4
    for arm in ev.ARMS:
        overall = report["arms"][arm]["overall"]
        assert overall["samples"] == 4
        assert overall["succeeded_samples"] == 4
        assert overall["failed_samples"] == 0
        assert overall["requests"] == (6 if arm == "wuwaterm_default" else 4)
        assert overall["total_tokens"] > 0
        assert overall["latency_ms_p95"] >= overall["latency_ms_p50"] >= 0.0
        assert overall["e2e_latency_ms_p95"] >= overall["e2e_latency_ms_p50"] >= 0.0
    diff = report["paired_diff"]
    assert diff["wins"] + diff["losses"] + diff["ties"] == 4

    by_call = dict(captured_payloads)
    for sample in subset:
        pa = by_call[f"direct_baseline:{sample.id}"]
        pb = by_call[f"wuwaterm_default:{sample.id}"]
        assert pa.get("thinking") == pb.get("thinking")
        assert pa.get("reasoning_effort") == pb.get("reasoning_effort")
        assert pa.get("temperature") == pb.get("temperature") == 0
        if sample.direction == "en->zh":
            # The lock protocol is paid for only by a request that carries a
            # lock placeholder; a reference-only en->zh prompt stays plain.
            has_lock = "__WUWA_TERM_" in pb["messages"][1]["content"]
            assert ("mandatory syntax" in pb["messages"][0]["content"]) is has_lock

    md_text = md_out.read_text(encoding="utf-8")
    assert "| Metric | Direct Baseline | WuwaTerm Default | Delta (B - A) |" in md_text
    assert "| zh->en | wuwaterm_default |" in md_text
    assert "| en->zh | wuwaterm_default |" in md_text

    blind_items = json.loads(blind_out.read_text(encoding="utf-8"))
    blind_keys = json.loads(blind_key_out.read_text(encoding="utf-8"))
    assert len(blind_items) == len(blind_keys) == 4
    assert all("direct_baseline" not in json.dumps(item) and "wuwaterm_default" not in json.dumps(item) for item in blind_items)
    by_id = {s["id"]: s for s in report["samples"]}
    for item, key in zip(blind_items, blind_keys, strict=True):
        assert item["blind_id"] == key["blind_id"]
        assert {key["candidate_a_arm"], key["candidate_b_arm"]} == {"direct_baseline", "wuwaterm_default"}
        sample = by_id[key["sample_id"]]
        assert item["candidate_a"] == sample[key["candidate_a_arm"]]["output"]
        assert item["candidate_b"] == sample[key["candidate_b_arm"]]["output"]


def test_deterministic_scorer_catches_term_conflict_false_lock_and_number_break(tmp_path: Path) -> None:
    db_path = tmp_path / "terms.db"
    prov = SourceProvenance("arikatsu", "https://example.invalid", "0" * 40, "3.7", "1", "1")
    create_database(
        db_path,
        [
            TermRecord(zh="今汐", en="Jinhsi", category="resonator", source_file="role.json", source_id="1304", text_key="R1"),
            TermRecord(zh="长离", en="Changli", category="resonator", source_file="role.json", source_id="1205", text_key="R2"),
            TermRecord(zh="椿", en="Camellya", category="resonator", source_file="role.json", source_id="1603", text_key="R3"),
            TermRecord(zh="共鸣解放", en="Resonance Liberation", category="core_term", source_file="term.json", source_id="1", text_key="T1"),
        ],
        source_profile=get_source_profile("arikatsu"),
        source_provenance=prov,
    )
    service = TermService(db_path)

    term_sample = ev.EvalSample("t1", "official_terms", "zh->en", "今汐与长离同行。", ("Jinhsi", "Changli"), (), "")
    miss_score = ev._score_sample(service, term_sample, "Changli traveled with Changli.")
    assert miss_score["review_v2"]["needs_review"] + miss_score["review_v2"]["conflict"] >= 1
    assert miss_score["expected_hits"] == 1

    neg_sample = ev.EvalSample("n1", "single_char_disambiguation", "zh->en", "清明采摘的香椿嫩芽拌豆腐很好吃。", (), ("Camellya",), "")
    assert ev._score_sample(service, neg_sample, "Fresh Camellya sprouts with tofu taste great.")["forbidden_hits"] == ["Camellya"]

    by_id = {s.id: s for s in ev.load_dataset(DATASET_PATH)}
    assert ev._score_sample(service, by_id["en-zh-schar-04"], "解决复杂工程缺陷时保持专心和冷静最为重要。")["forbidden_hits"] == []
    assert ev._score_sample(service, by_id["zh-en-lore-03"], "A clear echo rang through the cavern as the traveler paused.")["forbidden_hits"] == []

    num_sample = ev.EvalSample(
        "m1", "numbers_and_tags", "zh->en",
        "<color=#FFD700>椿</color>的共鸣解放倍率提高35%，消耗{0}点能量，冷却-2.5秒。",
        ("Camellya", "Resonance Liberation"), (), "",
    )
    broken_num = ev._score_sample(service, num_sample, "Camellya gains 35% Resonance Liberation scaling, uses 0 energy, cooldown 2.5s.")
    assert broken_num["structure_pass"] is False
    assert broken_num["structure_findings"]

    clean_num = ev._score_sample(service, num_sample, "<color=#FFD700>Camellya</color> gains 35% Resonance Liberation scaling, uses {0} energy, cooldown -2.5s.")
    assert clean_num["structure_pass"] is True
    assert clean_num["review_v2"]["verified"] >= 2


def test_budget_fuse_gzip_handling_attempt_counting_and_kb_fail_closed(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    inner_calls = 0
    orig_factory = ev._build_dry_run_transport

    def counting_factory() -> httpx.AsyncBaseTransport:
        inner = orig_factory()
        orig_handle = inner.handle_async_request

        async def counted_handle(request: httpx.Request) -> httpx.Response:
            nonlocal inner_calls
            inner_calls += 1
            return await orig_handle(request)

        inner.handle_async_request = counted_handle  # type: ignore[method-assign]
        return inner

    monkeypatch.setattr(ev, "_build_dry_run_transport", counting_factory)
    assert ev.main(["--dataset", str(DATASET_PATH), "--dry-run", "--max-requests", "5", "--json-out", str(tmp_path / "never.json")]) == 2
    assert inner_calls == 5
    assert not (tmp_path / "never.json").exists()

    # Verify gzip responses are not double-decompressed and failed attempts are still counted.
    attempt_idx = 0

    def gzip_and_retry_handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempt_idx
        attempt_idx += 1
        if attempt_idx == 1:
            raise httpx.ConnectError("simulated transient failure", request=request)
        raw = json.dumps({"choices": [{"message": {"content": "ok"}}], "usage": {"prompt_tokens": 3, "completion_tokens": 2}}).encode("utf-8")
        return httpx.Response(200, headers={"Content-Encoding": "gzip", "Content-Type": "application/json"}, content=gzip.compress(raw))

    transport = ev.BudgetedTransport(httpx.MockTransport(gzip_and_retry_handler), max_requests=3)

    async def probe_transport() -> dict[str, object]:
        async with httpx.AsyncClient(transport=transport) as client:
            with pytest.raises(httpx.ConnectError):
                await client.post("https://example.invalid/v1/chat/completions", json={})
            resp = await client.post("https://example.invalid/v1/chat/completions", json={})
            return resp.json()

    assert asyncio.run(probe_transport())["choices"][0]["message"]["content"] == "ok"
    assert transport.requests_made == 2
    assert len(transport.records) == 2

    # Per-sample failures (e.g. missing_placeholder) are recorded without aborting the run.
    def drop_placeholder_factory() -> httpx.AsyncBaseTransport:
        def handler(request: httpx.Request) -> httpx.Response:
            payload = json.loads(request.content.decode("utf-8"))
            text = str((payload.get("messages") or [{}])[-1].get("content") or "")
            arm, _ = ev._ACTIVE_CALL.get() or ("", "")
            # G4 leaves no term placeholder to drop, so the failing arm returns nothing.
            content = "" if arm == "wuwaterm_default" else text
            return httpx.Response(200, json={"choices": [{"message": {"content": content}, "finish_reason": "stop"}], "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}})
        return httpx.MockTransport(handler)

    monkeypatch.setattr(ev, "_build_dry_run_transport", drop_placeholder_factory)
    en_zh_sample = next(s for s in ev.load_dataset(DATASET_PATH) if s.id == "en-zh-term-01")
    one_ds = tmp_path / "one.json"
    one_ds.write_text(json.dumps([asdict(en_zh_sample)], ensure_ascii=False), encoding="utf-8")
    fail_report, _, _ = ev.run_evaluation(
        dataset_path=one_ds, dry_run=True, db_path=None, knowledge_db_path=None,
        base_url=None, model="deepseek-chat", max_requests=10,
    )
    assert fail_report["arms"]["direct_baseline"]["overall"]["failed_samples"] == 0
    assert fail_report["arms"]["wuwaterm_default"]["overall"]["failed_samples"] == 1
    assert fail_report["samples"][0]["wuwaterm_default"]["failed"] is True
    assert fail_report["samples"][0]["wuwaterm_default"]["error_code"] == "llm_unavailable"
    assert fail_report["paired_diff"]["losses"] == 1

    # Live mode requires an available, revision-matched knowledge.db (never silently off).
    db_path = tmp_path / "terms.db"
    prov = SourceProvenance("arikatsu", "https://example.invalid", "0" * 40, "3.7", "1", "1")
    create_database(
        db_path,
        [TermRecord(zh="今汐", en="Jinhsi", category="resonator", source_file="role.json", source_id="1304", text_key="R1")],
        source_profile=get_source_profile("arikatsu"),
        source_provenance=prov,
    )
    with pytest.raises(ValueError, match="knowledge"):
        ev.run_evaluation(
            dataset_path=DATASET_PATH, dry_run=False, db_path=db_path, knowledge_db_path=None,
            base_url="https://example.invalid/v1", model="deepseek-chat", max_requests=10,
        )
    bad_kb = tmp_path / "knowledge.db"
    create_knowledge_database(
        bad_kb, terms_db_revision="wrong-revision", source_provenance=prov,
        entities=[EntitySpec("resonator:1304", "resonator", "role.json", "1304", "今汐", "Jinhsi")],
        aliases=[], contexts=[], relations=[],
    )
    monkeypatch.setenv("WUWATERM_OPENAI_API_KEY", "test-key")
    with pytest.raises(ValueError, match="available matching knowledge.db"):
        ev.run_evaluation(
            dataset_path=DATASET_PATH, dry_run=False, db_path=db_path, knowledge_db_path=None,
            base_url="https://example.invalid/v1", model="deepseek-chat", max_requests=10,
        )
