"""Behavioural tests for ``scripts/eval_p2_translation_quality.py``.

Everything here runs on tiny temporary SQLite fixtures with the deterministic
fake transport: no network, no paid model call, no real corpus.
"""

from __future__ import annotations

import asyncio
import json
import socket
from pathlib import Path
from typing import Any

import httpx
import pytest

from scripts import eval_p2_translation_quality as harness
from wuwaterm.data_source import SourceProvenance
from wuwaterm.db import connect, initialize, insert_records
from wuwaterm.knowledge_builder import (
    AliasSpec,
    EntitySpec,
    RelationSpec,
    create_knowledge_database,
)
from wuwaterm.knowledge_db import compute_terms_db_revision
from wuwaterm.models import TermRecord

OFFICIAL_TERMS: tuple[TermRecord, ...] = (
    TermRecord("resonator", "test", "1603", "RoleInfo_1603_Name", "椿", "Camellya"),
    TermRecord("resonator", "test", "1304", "RoleInfo_1304_Name", "今汐", "Jinhsi"),
    TermRecord("core_term", "test", "1", "Term_Echo", "声骸", "Echo"),
    TermRecord("monster", "test", "2", "Monster_TD", "残象", "Tacet Discord"),
    TermRecord("location", "test", "10", "Area_Jinzhou", "今州", "Jinzhou"),
)

# 黑海岸 exists only in the companion knowledge.db, so an off/lexical difference
# in the paragraph metrics cannot come from the dictionary alone.
KNOWLEDGE_ENTITIES: tuple[EntitySpec, ...] = (
    EntitySpec(
        "resonator:1603",
        "resonator",
        "test",
        "1603",
        "椿",
        "Camellya",
        context_gloss="黑海岸执花 | Bloom Bearer of the Black Shores",
    ),
    EntitySpec(
        "influence:black_shores",
        "influence",
        "test",
        "10",
        "黑海岸",
        "Black Shores",
        context_gloss="神秘组织 | Mysterious organization",
    ),
)

PARAGRAPHS: tuple[str, ...] = (
    "今汐已经出发去黑海岸了。",
    "黑海岸的椿正在等待今汐。",
    "",
    "声骸与残象还在远处。",
)


@pytest.fixture(autouse=True)
def block_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """The fake transport must be the only path out; prove it by closing sockets."""

    def refuse(*_args: object, **_kwargs: object) -> None:
        raise OSError("network disabled in P2 harness tests")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket.socket, "connect_ex", refuse)
    monkeypatch.setattr(socket, "getaddrinfo", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)


@pytest.fixture()
def dbs(tmp_path: Path) -> tuple[Path, Path]:
    """Build a revision-matched terms.db + knowledge.db pair in a temp dir."""
    terms_path = tmp_path / "terms.db"
    knowledge_path = tmp_path / "knowledge.db"
    with connect(terms_path) as conn:
        initialize(conn)
        insert_records(conn, OFFICIAL_TERMS)
        conn.commit()
    revision = compute_terms_db_revision(terms_path)
    create_knowledge_database(
        knowledge_path,
        entities=KNOWLEDGE_ENTITIES,
        aliases=(
            AliasSpec(
                "influence:black_shores",
                "黑海岸组织",
                "zh",
                "nickname",
                "official_derived",
            ),
        ),
        contexts=(),
        relations=(
            RelationSpec(
                "resonator:1603",
                "belongs_to_influence",
                "influence:black_shores",
                "test",
                "PartyId:10",
            ),
        ),
        terms_db_revision=revision,
        source_provenance=SourceProvenance(
            profile="arikatsu",
            repo_url="https://example.invalid/wutheringdata.git",
            commit="test-commit",
            game_version="3.7.0",
            resource_version="3.7.8",
            changelist="8975829",
        ),
    )
    return terms_path, knowledge_path


@pytest.fixture()
def corpus(tmp_path: Path) -> Path:
    """One manuscript with a blank-line separator and four real paragraphs."""
    root = tmp_path / "corpus"
    directory = root / "T1-fixture-manuscript"
    directory.mkdir(parents=True)
    (directory / "zh.txt").write_text("\n".join(PARAGRAPHS) + "\n", encoding="utf-8")
    return root


def run_harness(argv: list[str]) -> int:
    """``main`` returns instead of raising, so a test can assert the exit code."""
    try:
        return harness.main(argv)
    except SystemExit as exc:  # argparse usage errors only
        return int(exc.code or 0)


def base_argv(dbs: tuple[Path, Path], corpus: Path, *extra: str) -> list[str]:
    terms_path, knowledge_path = dbs
    return [
        "--terms-db",
        str(terms_path),
        "--knowledge-db",
        str(knowledge_path),
        "--corpus-dir",
        str(corpus),
        "--manuscripts",
        "T1:zh",
        *extra,
    ]


def test_two_arms_report_deterministic_metrics_and_write_both_reports(
    dbs: tuple[Path, Path],
    corpus: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    json_out = tmp_path / "report.json"
    md_out = tmp_path / "report.md"
    # The fake transport must leave the environment exactly as it found it, so
    # a later live run in the same process cannot inherit its fake gateway.
    for name in harness.GATEWAY_ENV_KEYS:
        monkeypatch.delenv(name, raising=False)
    exit_code = run_harness(
        base_argv(
            dbs,
            corpus,
            "--fake-transport",
            "--json-out",
            str(json_out),
            "--md-out",
            str(md_out),
        )
    )
    assert exit_code == 0
    import os

    for name in harness.GATEWAY_ENV_KEYS:
        assert os.environ.get(name) is None

    report = json.loads(json_out.read_text(encoding="utf-8"))
    assert report["schema"] == harness.SCHEMA_VERSION
    assert report["mode"] == "fake"
    assert set(report["arms"]) == {"off", "lexical"}

    off = report["arms"]["off"]["overall"]
    lexical = report["arms"]["lexical"]["overall"]
    # Both arms are measured over the same paragraph population, and the blank
    # line in the fixture never becomes a paragraph.
    assert off["paragraphs"] == lexical["paragraphs"] == len(PARAGRAPHS) - 1
    assert off["evaluated_paragraphs"] == len(PARAGRAPHS) - 1

    # The companion knowledge.db is the only source of 黑海岸, so this is the
    # arm difference the harness exists to measure.
    assert off["paragraphs_with_knowledge"] == 0
    assert lexical["paragraphs_with_knowledge"] >= 1
    assert lexical["mean_knowledge_items"] > 0
    # Retrieval is off by construction in ``off``: the rate is not measured.
    assert off["knowledge_abstention_rate"] is None
    assert lexical["knowledge_abstention_rate"] is not None
    assert 0.0 <= lexical["knowledge_abstention_rate"] <= 1.0

    # Dictionary references are present in both arms (the ADR 0017 boundary),
    # and the official forms survive into the output.
    assert off["paragraphs_with_references"] >= 1
    assert off["official_terms"] > 0
    assert off["official_retention_rate"] is not None
    assert off["official_terms_retained"] > 0
    assert off["name_consistency_rate"] is not None

    # Per-paragraph latency and token accounting are populated, not placeholders.
    assert off["latency_ms"]["samples"] >= 1
    assert off["latency_ms"]["p95"] >= off["latency_ms"]["p50"] >= 0.0
    for arm in ("off", "lexical"):
        usage = report["arms"][arm]["usage"]
        assert usage["llm_calls"] >= 1
        assert usage["calls_without_usage"] == 0
        assert usage["prompt_tokens"] > 0
        assert usage["completion_tokens"] > 0
        assert usage["estimated_cost_usd"] > 0.0

    # A clean run: every control sentence evaluated in every arm, no control
    # receiving a lock or a knowledge item, and no lock_eligible bypass.
    gates = report["gates"]
    assert gates["passed"] is True
    assert gates["measured"] is True
    assert gates["all_arms_measured_controls"] is True
    assert gates["knowledge_base_available"] is True
    assert gates["control_cases_evaluated"] == 2 * len(harness.CONTROL_CASES)
    assert gates["control_violation_cases"] == 0
    assert gates["control_injection_rate"] == 0.0
    assert gates["lock_eligible_violations"] == 0

    # The echo gateway appends every offered target, so retention and name
    # consistency are 100% by construction in this mode. They must be labelled
    # uninformative instead of being reported as a quality result.
    for arm in ("off", "lexical"):
        assert report["arms"][arm]["overall"]["retention_uninformative"] is True
        assert report["arms"][arm]["overall"]["signal"] == "echo_gateway"

    markdown = md_out.read_text(encoding="utf-8")
    assert "P2 translation quality evaluation (fake" in markdown
    assert "official retention" in markdown
    assert "lock-eligible violations" in markdown
    # Both uninformative columns say so on every row - one "all" row and one per
    # manuscript, in each arm - so no retention or consistency percentage is
    # reported from this mode at all.
    rows = 2 * (1 + len(report["config"]["manuscripts"]))
    assert markdown.count("n/a (echo gateway)") == 2 * rows


def test_control_counter_counts_any_lock_or_knowledge_item() -> None:
    """The control counter is surface-independent: locks and knowledge only.

    No per-sentence forbidden list exists any more. Any ``locked_term`` (or a
    whole-paragraph deterministic answer) is a lock; any ``domain_knowledge``
    item is an injection. A ``dictionary_reference`` is guidance present in both
    arms under ADR 0017, so it is never counted.
    """
    guidance = harness.PromptReferenceItem(
        kind="dictionary_reference",
        source="回音",
        zh="回音",
        en="Remnant Energy",
        category="core_term",
    )
    knowledge = harness.PromptReferenceItem(
        kind="domain_knowledge",
        source="黑海岸",
        zh="黑海岸",
        en="Black Shores",
        entity_id="influence:black_shores",
        entity_type="influence",
        trust_tier="official_authoritative",
        retrieval_channel="lexical_exact",
    )
    locked = harness.PromptReferenceItem(
        kind="locked_term", source="回音", zh="回音", en="Remnant Energy"
    )

    assert harness._control_flags((guidance,)) == (False, False)
    assert harness._control_flags((knowledge,)) == (False, True)
    assert harness._control_flags((locked,)) == (True, False)
    assert harness._control_flags((locked, knowledge)) == (True, True)
    assert harness._control_flags(()) == (False, False)
    # A deterministic dictionary answer replaced the sentence outright.
    assert harness._control_flags((), deterministic_answer=True) == (True, False)


def test_control_sentence_injection_fails_the_integrity_gate(
    dbs: tuple[Path, Path], corpus: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A control that really receives a knowledge item must fail the gate.

    The built-in controls are clean, so the pipeline is made to inject one: the
    case sentence is a real corpus sentence, and 黑海岸 exists only in the
    companion knowledge.db, so ``lexical`` retrieves it there. Substituting that
    text for a control's own shows the counter and the exit code follow the
    prompt the model really got.
    """
    poisoned = harness.ControlCase(
        case_id="ctl_poisoned_black_shores",
        text="今汐已经出发去黑海岸了。",
        to_chinese=False,
    )
    monkeypatch.setattr(harness, "CONTROL_CASES", (*harness.CONTROL_CASES, poisoned))
    json_out = tmp_path / "poisoned.json"
    exit_code = run_harness(
        base_argv(
            dbs,
            corpus,
            "--fake-transport",
            "--json-out",
            str(json_out),
            "--md-out",
            str(tmp_path / "poisoned.md"),
        )
    )
    assert exit_code == 4
    report = json.loads(json_out.read_text(encoding="utf-8"))
    assert report["gates"]["measured"] is True
    assert report["gates"]["passed"] is False
    assert report["gates"]["control_violation_cases"] >= 1
    assert report["gates"]["control_injection_rate"] > 0.0
    cases = {
        case["case_id"]: case for case in report["arms"]["lexical"]["controls"]["cases"]
    }
    assert cases["ctl_poisoned_black_shores"]["false_injection"] is True
    # The same sentence in ``off`` retrieves nothing, so only one arm flags it.
    off_cases = {
        case["case_id"]: case for case in report["arms"]["off"]["controls"]["cases"]
    }
    assert off_cases["ctl_poisoned_black_shores"]["false_injection"] is False
    # The honest controls stay clean in the same run.
    assert cases["ctl_en_discord"]["false_injection"] is False
    assert cases["ctl_zh_baizhi_soup"]["false_injection"] is False


def test_lock_eligible_violations_report_fail_not_unmeasured() -> None:
    """A real violation on a measured run is FAIL, not UNMEASURED.

    ``measured`` answers "was there anything to conclude from"; ``passed``
    answers "did it hold". Conflating them would file a genuine regression under
    "we could not tell".
    """
    summaries = {
        "off": harness.summarize_arm(
            "off",
            [],
            [
                harness.ControlRun(
                    case_id="c",
                    to_chinese=False,
                    failure_reason=None,
                    false_lock=False,
                    false_injection=False,
                )
            ],
            manuscripts=[],
            documents_completed=0,
            usage={"estimated_cost_usd": 0.0},
        ),
        "lexical": harness.summarize_arm(
            "lexical",
            [],
            [
                harness.ControlRun(
                    case_id="c",
                    to_chinese=False,
                    failure_reason=None,
                    false_lock=False,
                    false_injection=False,
                )
            ],
            manuscripts=[],
            documents_completed=0,
            usage={"estimated_cost_usd": 0.0},
        ),
    }
    summaries["lexical"]["overall"]["lock_eligible_violations"] = 3
    gates = harness.integrity_gates(
        summaries, {"available": True, "reason": "ok"}
    )
    assert gates["measured"] is True
    assert gates["passed"] is False
    assert gates["lock_eligible_violations"] == 3

    # One arm whose control sentences all failed leaves the run unmeasured: a
    # half-measured comparison is not evidence.
    summaries["lexical"] = harness.summarize_arm(
        "lexical",
        [],
        [],
        manuscripts=[],
        documents_completed=0,
        usage={"estimated_cost_usd": 0.0},
    )
    half = harness.integrity_gates(summaries, {"available": True, "reason": "ok"})
    assert half["all_arms_measured_controls"] is False
    assert half["measured"] is False
    assert half["passed"] is False


def test_blind_packet_strips_arm_names_and_the_key_restores_them(
    dbs: tuple[Path, Path], corpus: Path, tmp_path: Path
) -> None:
    blind_out = tmp_path / "blind.json"
    key_out = tmp_path / "key.json"
    json_out = tmp_path / "report.json"
    exit_code = run_harness(
        base_argv(
            dbs,
            corpus,
            "--fake-transport",
            "--json-out",
            str(json_out),
            "--blind-out",
            str(blind_out),
            "--blind-key-out",
            str(key_out),
        )
    )
    assert exit_code == 0
    packet = json.loads(blind_out.read_text(encoding="utf-8"))
    key = json.loads(key_out.read_text(encoding="utf-8"))
    assert packet["schema"] == harness.BLIND_SCHEMA_VERSION
    assert key["schema"] == harness.BLIND_KEY_SCHEMA_VERSION
    assert packet["cases"], "the fixture has a lexical-only difference to compare"

    allowed = {
        "case_id",
        "manuscript",
        "direction",
        "source",
        "arm_a_translation",
        "arm_b_translation",
    }
    for case in packet["cases"]:
        # The shape is the whole contract: a new field is a new leak.
        assert set(case) == allowed
        assert "off" not in case.values()
        assert "lexical" not in case.values()
    assert [dimension["id"] for dimension in packet["dimensions"]] == [
        "term_accuracy",
        "name_consistency",
        "context_understanding",
        "naturalness",
        "misinjection_penalty",
    ]
    serialized = json.dumps(packet, ensure_ascii=False)
    for leaked in ("retrieval", "knowledge_candidates", "reference_items", "stratum"):
        assert leaked not in serialized

    # The key is the only place that says which arm each side was, and it is a
    # complete bijection over the packet's case ids.
    assert set(key["assignments"]) == {case["case_id"] for case in packet["cases"]}
    for assignment in key["assignments"].values():
        assert sorted(assignment.values()) == ["lexical", "off"]
    assert packet["seed"] == key["seed"] == harness.DEFAULT_SEED

    # Restoration is exact: the key plus the packet reproduces both arm outputs
    # for every paragraph, in the arm order the analysis needs.
    restoration = {
        (case["manuscript"], case["source"]): {
            key["assignments"][case["case_id"]]["arm_a"]: case["arm_a_translation"],
            key["assignments"][case["case_id"]]["arm_b"]: case["arm_b_translation"],
        }
        for case in packet["cases"]
    }
    assert len(restoration) == len(packet["cases"])
    assert all(sorted(by_arm) == ["lexical", "off"] for by_arm in restoration.values())


def test_unavailable_knowledge_base_is_not_reported_as_a_pass(
    dbs: tuple[Path, Path], corpus: Path, tmp_path: Path
) -> None:
    """A silently degraded companion KB must not read like a real null result.

    Core degrades ``lexical`` to dictionary-only when ``knowledge.db`` was built
    against another ``terms.db`` revision. Two identical arms would then look
    like evidence that retrieval changes nothing, so the status is reported and
    the run is not a pass.
    """
    terms_path, _knowledge_path = dbs
    other_terms = tmp_path / "other-terms.db"
    with connect(other_terms) as conn:
        initialize(conn)
        # One extra record: the revision is a content digest, so an identical
        # database would have an identical revision and prove nothing.
        insert_records(
            conn,
            (
                *OFFICIAL_TERMS,
                TermRecord(
                    "weapon", "test", "2101", "Weapon_Autumntrace", "纹秋", "Autumntrace"
                ),
            ),
        )
        conn.commit()
    mismatched = tmp_path / "mismatched-knowledge.db"
    create_knowledge_database(
        mismatched,
        entities=KNOWLEDGE_ENTITIES,
        aliases=(),
        contexts=(),
        relations=(),
        terms_db_revision=compute_terms_db_revision(other_terms),
        source_provenance=SourceProvenance(
            profile="arikatsu",
            repo_url="https://example.invalid/wutheringdata.git",
            commit="test-commit",
            game_version="3.7.0",
            resource_version="3.7.8",
            changelist="8975829",
        ),
    )

    json_out = tmp_path / "degraded.json"
    exit_code = run_harness(
        [
            "--terms-db",
            str(terms_path),
            "--knowledge-db",
            str(mismatched),
            "--corpus-dir",
            str(corpus),
            "--manuscripts",
            "T1:zh",
            "--fake-transport",
            "--json-out",
            str(json_out),
        ]
    )
    assert exit_code == 4, "a degraded KB must not exit 0"
    report = json.loads(json_out.read_text(encoding="utf-8"))
    status = report["config"]["knowledge_base"]
    assert status["available"] is False
    assert status["reason"] == "revision_mismatch"
    assert report["gates"]["knowledge_base_available"] is False
    assert report["gates"]["measured"] is False
    assert report["gates"]["passed"] is False
    # The comparison itself is empty, which is exactly why it is not a pass.
    assert report["ablation"]["paragraphs_with_lexical_knowledge"] == 0


def test_blind_assignment_is_balanced_unpredictable_and_seeded() -> None:
    """Balanced, not alternating, and reproducible from the seed.

    Strict alternation is balanced but a judge could guess case 3 from cases 1
    and 2; a per-case flip is unpredictable but can land almost entirely on one
    side. The schedule must be both, so the alternation is asserted absent.
    """
    candidates = [
        harness.BlindCandidate(
            manuscript=f"T{doc}:zh",
            direction="zh->en",
            source=f"第 {doc}-{index} 段。",
            off_translation=f"off {doc}-{index}",
            lexical_translation=f"lexical {doc}-{index}",
        )
        for doc in range(3)
        for index in range(50)
    ]
    for seed in (harness.DEFAULT_SEED, 1, 2, 3, 12345):
        for size in (1, 2, 3, 7, 50, len(candidates)):
            packet, key = harness.build_blind_packet(candidates[:size], seed=seed)
            sides = [item["arm_a"] for item in key["assignments"].values()]
            assert abs(sides.count("off") - sides.count("lexical")) <= 1, (seed, size)
            if size >= 20:
                ordered = [
                    key["assignments"][case["case_id"]]["arm_a"]
                    for case in packet["cases"]
                ]
                alternating = all(
                    ordered[index] != ordered[index + 1]
                    for index in range(len(ordered) - 1)
                )
                assert not alternating, (seed, size)

    base, base_key = harness.build_blind_packet(candidates, seed=harness.DEFAULT_SEED)
    again, again_key = harness.build_blind_packet(candidates, seed=harness.DEFAULT_SEED)
    assert base["cases"] == again["cases"]
    assert base_key["assignments"] == again_key["assignments"]

    # A different seed must move at least one case, or the seed is ignored.
    assignments = []
    for seed in (harness.DEFAULT_SEED, 7, 99, 1234):
        _packet, key = harness.build_blind_packet(candidates, seed=seed)
        assignments.append(json.dumps(key["assignments"], sort_keys=True))
    assert len(set(assignments)) > 1


def test_max_cost_usd_stops_the_run_and_reports_the_budget_stop(
    dbs: tuple[Path, Path], corpus: Path, tmp_path: Path
) -> None:
    json_out = tmp_path / "budget.json"
    exit_code = run_harness(
        base_argv(
            dbs,
            corpus,
            "--fake-transport",
            "--max-cost-usd",
            "0.0001",
            "--json-out",
            str(json_out),
        )
    )
    assert exit_code == 3
    report = json.loads(json_out.read_text(encoding="utf-8"))
    assert report["stop_reason"] == "budget"
    assert report["config"]["max_cost_usd"] == pytest.approx(0.0001)
    for arm in ("off", "lexical"):
        summary = report["arms"][arm]
        assert summary["stop_reason"] == "budget"
        assert summary["documents_completed"] == 0
        assert summary["overall"]["evaluated_paragraphs"] < len(PARAGRAPHS) - 1
    # Nothing reached the controls, and a missing control is not a pass.
    assert report["gates"]["control_cases_evaluated"] == 0
    assert report["gates"]["control_injection_rate"] is None
    assert report["gates"]["measured"] is False
    assert report["gates"]["passed"] is False


def test_missing_usage_stops_a_priced_run_before_the_cap_blinds_it(
    dbs: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A priced run cannot continue past an answered call with no usage block.

    The cap reads tokens, so a 2xx without ``usage`` is spend the cap cannot see.
    Stopping is reported as ``missing_usage``, not as a budget stop, and exits 3
    like a budget stop because both mean "the run is incomplete".
    """
    terms_path, knowledge_path = dbs
    monkeypatch.setenv("WUWATERM_OPENAI_BASE_URL", "http://gateway.invalid/v1")
    monkeypatch.setenv("WUWATERM_OPENAI_API_KEY", "not-a-real-key")
    monkeypatch.setenv("WUWATERM_OPENAI_MODEL", "fake-model")

    calls: list[str] = []

    def unpriced(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return httpx.Response(
            200, json={"choices": [{"message": {"content": "ok"}}]}
        )

    async def drive() -> tuple[dict[str, Any], list[Any], list[Any], str | None]:
        recorder = harness.UsageRecorder(httpx.MockTransport(unpriced))
        translator = harness.SentenceTranslator(
            terms_path,
            llm_max_concurrency=1,
            llm_transport=recorder,
            knowledge_db_path=knowledge_path,
        )
        manuscript = harness.Manuscript(
            doc_id="T1:zh",
            manuscript="T1",
            direction="zh->en",
            path=tmp_path / "zh.txt",
            paragraphs=("今汐来了。", "声骸还在远处。", "长离也来了。"),
        )
        try:
            return await harness.evaluate_arm(
                arm="off",
                manuscripts=(manuscript,),
                controls=(harness.ControlCase("c1", "plain sentence", True),),
                translator=translator,
                recorder=recorder,
                prices=(0.3, 1.2),
                # A generous cap: only the missing usage can stop this run.
                max_cost_usd=100.0,
            )
        finally:
            await translator.aclose()

    summary, runs, control_runs, stop_reason = asyncio.run(drive())
    assert stop_reason == "missing_usage"
    # Stopped before the second paragraph, so the blind spend stayed bounded.
    assert len(runs) == 1
    assert control_runs == []
    assert len(calls) == 1
    usage = summary["usage"]
    assert usage["calls_without_usage"] == 1
    assert usage["estimated_cost_usd"] == 0.0
    assert summary["stop_reason"] == "missing_usage"
    # The report turns that into a non-zero exit: an incomplete priced run is
    # never exit 0.
    report = harness.build_report(
        mode="live",
        model="fake-model",
        seed=harness.DEFAULT_SEED,
        prices=(0.3, 1.2),
        max_cost_usd=100.0,
        llm_timeout_seconds=45.0,
        manuscripts=(),
        arm_summaries={"off": summary},
        pairings=(),
        blind_cases=0,
        stop_reason="missing_usage",
        knowledge_status={"available": True, "reason": "ok"},
    )
    assert harness._finish(_finish_args(tmp_path), report) == 3


def _finish_args(tmp_path: Path) -> Any:
    """Minimal Namespace for ``_finish``: no report files, stdout only."""
    import argparse

    return argparse.Namespace(
        json_out=tmp_path / "ok.json", md_out=None
    )


def test_live_gateway_reads_either_key_and_refuses_without_leaking_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Credential resolution is fail-closed and never echoes what it read."""
    monkeypatch.delenv("WUWATERM_LLM_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setenv("WUWATERM_LLM_BASE_URL", "https://gateway.invalid/v1")
    monkeypatch.setenv("WUWATERM_LLM_MODEL", "some-model")
    monkeypatch.setenv("UNRELATED_SECRET", "zz-do-not-print-zz")

    with pytest.raises(harness.Refused) as refused:
        harness._live_gateway_environment()
    message = str(refused.value)
    assert "WUWATERM_LLM_API_KEY" in message and "OPENAI_API_KEY" in message
    assert "zz-do-not-print-zz" not in message
    assert "gateway.invalid" not in message

    # Either variable alone is enough, and the key is carried, never printed.
    for variable in ("WUWATERM_LLM_API_KEY", "OPENAI_API_KEY"):
        monkeypatch.setenv(variable, f"zz-{variable}-value-zz")
        values = harness._live_gateway_environment()
        assert values["WUWATERM_OPENAI_API_KEY"] == f"zz-{variable}-value-zz"
        assert values["WUWATERM_OPENAI_BASE_URL"] == "https://gateway.invalid/v1"
        assert values["WUWATERM_OPENAI_MODEL"] == "some-model"
        assert f"zz-{variable}-value-zz" not in json.dumps(
            {"model": values["WUWATERM_OPENAI_MODEL"]}
        )
        monkeypatch.delenv(variable, raising=False)


def test_live_mode_refuses_a_degraded_knowledge_base_before_spending(
    dbs: tuple[Path, Path], corpus: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A live run with an unusable companion KB would buy one arm twice."""
    terms_path, _knowledge_path = dbs
    monkeypatch.setenv("WUWATERM_LLM_API_KEY", "zz-not-a-real-key-zz")
    monkeypatch.setenv("WUWATERM_LLM_BASE_URL", "https://gateway.invalid/v1")
    monkeypatch.setenv("WUWATERM_LLM_MODEL", "some-model")

    other_terms = tmp_path / "other-terms.db"
    with connect(other_terms) as conn:
        initialize(conn)
        insert_records(
            conn,
            (
                *OFFICIAL_TERMS,
                TermRecord(
                    "weapon", "test", "2101", "Weapon_Autumntrace", "纹秋", "Autumntrace"
                ),
            ),
        )
        conn.commit()
    mismatched = tmp_path / "mismatched-knowledge.db"
    create_knowledge_database(
        mismatched,
        entities=KNOWLEDGE_ENTITIES,
        aliases=(),
        contexts=(),
        relations=(),
        terms_db_revision=compute_terms_db_revision(other_terms),
        source_provenance=SourceProvenance(
            profile="arikatsu",
            repo_url="https://example.invalid/wutheringdata.git",
            commit="test-commit",
            game_version="3.7.0",
            resource_version="3.7.8",
            changelist="8975829",
        ),
    )

    json_out = tmp_path / "live.json"
    exit_code = run_harness(
        [
            "--terms-db",
            str(terms_path),
            "--knowledge-db",
            str(mismatched),
            "--corpus-dir",
            str(corpus),
            "--manuscripts",
            "T1:zh",
            "--live",
            "--json-out",
            str(json_out),
        ]
    )
    # Refused before the first request: nothing was written, nothing was spent.
    assert exit_code == 2
    assert not json_out.exists()


def test_missing_corpus_directory_is_refused_by_name_not_by_absolute_path(
    dbs: tuple[Path, Path], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    exit_code = run_harness(
        base_argv(
            dbs,
            tmp_path / "absent-corpus",
            "--fake-transport",
            "--json-out",
            str(tmp_path / "never.json"),
        )
    )
    captured = capsys.readouterr()
    assert exit_code == 2
    assert "absent-corpus" in captured.err
    assert str(tmp_path) not in captured.err


def test_name_consistency_fails_a_pair_missing_its_target_form() -> None:
    """Consistency is per official pair and per document, not "some official form".

    A paragraph that offers 今汐 = Jinhsi but whose output only carries another
    pair's form must break consistency for that pair.
    """
    def run(output: str, pairs: tuple[tuple[str, str], ...], doc: str = "T1:zh"):
        return harness.ParagraphRun(
            doc_id=doc,
            direction="zh->en",
            index=0,
            source="src",
            translation=output,
            deterministic_answer=False,
            failure_reason=None,
            reference_items=(),
            official_pairs=pairs,
            knowledge_candidates=(),
            lock_eligible_violations=0,
            latency_ms=1.0,
            prompt_tokens=1,
            completion_tokens=1,
        )

    jinhsi = ("今汐", "Jinhsi")
    echo = ("声骸", "Echo")
    # Both paragraphs carry Jinhsi: consistent.
    rate, eligible, consistent = harness._name_consistency(
        [run("Jinhsi and Echo", (jinhsi, echo)), run("Jinhsi", (jinhsi,))]
    )
    assert (eligible, consistent) == (1, 1)
    assert rate == 1.0

    # The second paragraph offered Jinhsi but dropped it: inconsistent, even
    # though it does carry another official form (Echo).
    rate, eligible, consistent = harness._name_consistency(
        [run("Jinhsi", (jinhsi,)), run("Echo only", (jinhsi, echo))]
    )
    assert (eligible, consistent) == (1, 0)
    assert rate == 0.0

    # Never compared across documents.
    rate, eligible, consistent = harness._name_consistency(
        [run("Jinhsi", (jinhsi,), "T1:zh"), run("正当", (jinhsi,), "T2:zh")]
    )
    assert (eligible, consistent) == (0, 0)
    assert rate is None


def test_scoped_dictionary_reference_lines_are_read_for_targets() -> None:
    """Scoped references (`— ONLY at: …`) must still yield their target form.

    The prompt renders a scoped reference as ``source = target (category) —
    ONLY at: …`` or ``— (all occurrences in this text)``. A matcher anchored at
    the category would silently drop every occurrence-scoped target.
    """
    system = "\n".join(
        (
            "Dictionary term references:",
            "今汐 = Jinhsi (resonator)",
            "声骸 = Echo (core_term) — ONLY at: 声骸调谐",
            "残象 = Tacet Discord (monster) — (all occurrences in this text)",
        )
    )
    assert harness._offered_targets(system) == [
        "Jinhsi",
        "Echo",
        "Tacet Discord",
    ]


def test_duplicate_manuscript_specs_are_refused(
    dbs: tuple[Path, Path], corpus: Path, tmp_path: Path
) -> None:
    """A repeated spec would silently weight one document twice."""
    terms_path, knowledge_path = dbs
    exit_code = run_harness(
        [
            "--terms-db",
            str(terms_path),
            "--knowledge-db",
            str(knowledge_path),
            "--corpus-dir",
            str(corpus),
            "--manuscripts",
            "T1:zh,T1:zh",
            "--fake-transport",
            "--json-out",
            str(tmp_path / "never.json"),
        ]
    )
    assert exit_code == 2

    # A short name and its full directory name are one document, so the spec
    # list is distinct while the resolved ``doc_id`` is not.
    exit_code = run_harness(
        [
            "--terms-db",
            str(terms_path),
            "--knowledge-db",
            str(knowledge_path),
            "--corpus-dir",
            str(corpus),
            "--manuscripts",
            "T1:zh,T1-fixture-manuscript:zh",
            "--fake-transport",
            "--json-out",
            str(tmp_path / "never.json"),
        ]
    )
    assert exit_code == 2
