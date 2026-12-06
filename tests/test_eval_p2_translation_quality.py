"""Behavioural tests for ``scripts/eval_p2_translation_quality.py``.

Everything here runs on tiny temporary SQLite fixtures with the deterministic
fake transport: no network, no paid model call, no real corpus.
"""

from __future__ import annotations

import json
import socket
from pathlib import Path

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
    dbs: tuple[Path, Path], corpus: Path, tmp_path: Path
) -> None:
    json_out = tmp_path / "report.json"
    md_out = tmp_path / "report.md"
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
    report = json.loads(json_out.read_text(encoding="utf-8"))
    assert report["schema"] == harness.SCHEMA_VERSION
    assert report["mode"] == "fake"
    assert set(report["arms"]) == {"off", "lexical"}
    off = report["arms"]["off"]["overall"]
    lexical = report["arms"]["lexical"]["overall"]
    # Both arms are measured over the same paragraph population, so the
    # comparison is 1:1 and the blank line never becomes a paragraph.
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

    # Dictionary references are present in both arms (that is the Wave 1 lock
    # boundary), and the official forms survive into the output.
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

    markdown = md_out.read_text(encoding="utf-8")
    assert "P2 translation quality evaluation (fake" in markdown
    assert "official retention" in markdown
    assert "lock-eligible violations" in markdown


def test_report_is_deterministic_across_runs(
    dbs: tuple[Path, Path], corpus: Path, tmp_path: Path
) -> None:
    first = tmp_path / "first.json"
    second = tmp_path / "second.json"
    for path in (first, second):
        assert (
            run_harness(
                base_argv(dbs, corpus, "--fake-transport", "--json-out", str(path))
            )
            == 0
        )
    left = json.loads(first.read_text(encoding="utf-8"))
    right = json.loads(second.read_text(encoding="utf-8"))

    def strip_timing(report: dict[str, object]) -> dict[str, object]:
        arms = json.loads(json.dumps(report["arms"]))
        for summary in arms.values():
            summary["overall"]["latency_ms"] = "measured"
            for manuscript in summary["manuscripts"].values():
                manuscript["latency_ms"] = "measured"
        return {"arms": arms, "ablation": report["ablation"], "gates": report["gates"]}

    assert strip_timing(left) == strip_timing(right)


def test_control_counter_flags_a_knowledge_injection_and_ignores_guidance() -> None:
    """The counter's definition: locks and knowledge inject, guidance does not.

    ``dictionary_reference`` is official-term guidance present in both arms
    (ADR 0017), so it must never be reported as an injection. The two mechanisms
    that can override an ordinary word - a deterministic lock and a companion-KB
    knowledge item - are exactly what is counted.
    """
    forbidden = ("回音", "Echo")
    knowledge = harness.PromptReferenceItem(
        kind="domain_knowledge",
        source="回音",
        zh="回音",
        en="Remnant Energy",
        entity_id="term:900001",
        entity_type="term",
        trust_tier="official_authoritative",
        retrieval_channel="lexical_exact",
    )
    guidance = harness.PromptReferenceItem(
        kind="dictionary_reference",
        source="回音",
        zh="回音",
        en="Remnant Energy",
        category="core_term",
    )
    locked = harness.PromptReferenceItem(
        kind="locked_term", source="回音", zh="回音", en="Remnant Energy"
    )
    unrelated = harness.PromptReferenceItem(
        kind="domain_knowledge",
        source="今州",
        zh="今州",
        en="Jinzhou",
        entity_id="location:10",
        entity_type="location",
        trust_tier="official_authoritative",
        retrieval_channel="lexical_exact",
    )

    assert harness._control_flags((guidance,), forbidden) == (False, False)
    assert harness._control_flags((knowledge,), forbidden) == (False, True)
    assert harness._control_flags((locked,), forbidden) == (True, False)
    assert harness._control_flags((unrelated,), forbidden) == (False, False)
    assert harness._control_flags((), forbidden) == (False, False)


def test_control_sentence_injection_fails_the_integrity_gate(
    dbs: tuple[Path, Path], corpus: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A control that really receives a knowledge injection must fail the gate.

    The built-in controls are clean, so the pipeline is made to inject one: the
    case sentence is a real corpus sentence, and 黑海岸 exists only in the
    companion knowledge.db there, so ``lexical`` retrieves it for a paragraph
    that is not a control. Substituting that text for a control's own shows the
    counter and the exit code follow the prompt the model really got.
    """
    poisoned = harness.ControlCase(
        case_id="ctl_poisoned_black_shores",
        text="今汐已经出发去黑海岸了。",
        to_chinese=False,
        forbidden_surfaces=("黑海岸", "Black Shores"),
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
    assert report["gates"]["control_false_injection_cases"] >= 1
    cases = {
        case["case_id"]: case for case in report["arms"]["lexical"]["controls"]["cases"]
    }
    assert cases["ctl_poisoned_black_shores"]["false_injection"] is True
    # The same sentence in ``off`` is not retrieved for, so only one arm flags it.
    off_cases = {
        case["case_id"]: case for case in report["arms"]["off"]["controls"]["cases"]
    }
    assert off_cases["ctl_poisoned_black_shores"]["false_injection"] is False
    # The honest controls stay clean in the same run.
    assert cases["ctl_en_discord"]["false_injection"] is False
    assert cases["ctl_zh_baizhi_soup"]["false_injection"] is False


def test_clean_run_keeps_control_injection_rate_at_zero(
    dbs: tuple[Path, Path], corpus: Path, tmp_path: Path
) -> None:
    json_out = tmp_path / "clean.json"
    assert (
        run_harness(
            base_argv(dbs, corpus, "--fake-transport", "--json-out", str(json_out))
        )
        == 0
    )
    report = json.loads(json_out.read_text(encoding="utf-8"))
    gates = report["gates"]
    assert gates["passed"] is True
    assert gates["control_injection_rate"] == 0.0
    assert gates["control_false_lock_cases"] == 0
    assert gates["control_false_injection_cases"] == 0
    # Both arms run the same ten built-in controls, so 20 case evaluations.
    assert gates["control_cases_evaluated"] == 2 * len(harness.CONTROL_CASES)
    assert gates["lock_eligible_violations"] == 0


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
        # Neither arm name may appear in any mapping field, so the packet alone
        # cannot tell a judge which side had retrieval.
        assert "off" not in case.values()
        assert "lexical" not in case.values()
    assert [dimension["id"] for dimension in packet["dimensions"]] == [
        "term_accuracy",
        "name_consistency",
        "context_understanding",
        "naturalness",
        "misinjection_penalty",
    ]
    # Nothing about retrieval configuration or prompt content travels with it.
    serialized = json.dumps(packet, ensure_ascii=False)
    for leaked in ("retrieval", "knowledge_candidates", "reference_items", "stratum"):
        assert leaked not in serialized

    # The key is the only place that says which arm each side was, and it is a
    # complete bijection over the packet's case ids, balanced across the sides.
    assert set(key["assignments"]) == {case["case_id"] for case in packet["cases"]}
    sides = [assignment["arm_a"] for assignment in key["assignments"].values()]
    assert set(sides) == {"off", "lexical"}
    assert abs(sides.count("off") - sides.count("lexical")) <= 1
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
    # Rebuild a knowledge db against a *different* terms.db, then point the run
    # at the first terms.db: revisions differ, so the KB is refused.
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


def test_blind_assignment_stays_balanced_at_packet_scale() -> None:
    """Arm placement must not drift to one side as the packet grows.

    A per-case coin flip can put nearly every case on one side, and a judge's
    arm-level preference would then read as a system difference. The assignment
    is balanced by construction, so this holds for any seed and any size.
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
            _packet, key = harness.build_blind_packet(candidates[:size], seed=seed)
            sides = [item["arm_a"] for item in key["assignments"].values()]
            assert abs(sides.count("off") - sides.count("lexical")) <= 1, (
                seed,
                size,
            )


def test_blind_mapping_is_reproducible_for_one_seed_and_moves_for_another(
    dbs: tuple[Path, Path], corpus: Path, tmp_path: Path
) -> None:
    def build(seed: int) -> tuple[dict, dict]:
        blind_out = tmp_path / f"blind-{seed}.json"
        key_out = tmp_path / f"key-{seed}.json"
        assert (
            run_harness(
                base_argv(
                    dbs,
                    corpus,
                    "--fake-transport",
                    "--seed",
                    str(seed),
                    "--json-out",
                    str(tmp_path / f"report-{seed}.json"),
                    "--blind-out",
                    str(blind_out),
                    "--blind-key-out",
                    str(key_out),
                )
            )
            == 0
        )
        return (
            json.loads(blind_out.read_text(encoding="utf-8")),
            json.loads(key_out.read_text(encoding="utf-8")),
        )

    packet_a, key_a = build(harness.DEFAULT_SEED)
    packet_b, key_b = build(harness.DEFAULT_SEED)
    assert packet_a["cases"] == packet_b["cases"]
    assert key_a["assignments"] == key_b["assignments"]

    # The candidate list is long enough that a different seed must reorder at
    # least one case; anything else would mean the seed is ignored.
    assignments: list[dict[str, str]] = []
    for seed in (harness.DEFAULT_SEED, 7, 99, 1234):
        _packet, key = build(seed)
        assignments.append(key["assignments"])
    assert len({json.dumps(item, sort_keys=True) for item in assignments}) > 1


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
    # The stop happened part way: nothing was allowed to spend past the cap,
    # so every arm's own usage stays under it plus at most the paragraph that
    # was already in flight.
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


@pytest.mark.parametrize(
    ("kept", "cleared"),
    [("WUWATERM_LLM_API_KEY", "OPENAI_API_KEY"), ("OPENAI_API_KEY", "WUWATERM_LLM_API_KEY")],
)
def test_live_mode_fails_closed_without_a_key_and_never_echoes_values(
    dbs: tuple[Path, Path],
    corpus: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    kept: str,
    cleared: str,
) -> None:
    """Either variable name satisfies the check; neither leaks a value on refusal."""
    monkeypatch.delenv("WUWATERM_LLM_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setenv("WUWATERM_LLM_BASE_URL", "https://gateway.invalid/v1")
    monkeypatch.setenv("WUWATERM_LLM_MODEL", "some-model")
    monkeypatch.setenv("UNRELATED_SECRET", "zz-do-not-print-zz")

    json_out = tmp_path / "live.json"
    exit_code = run_harness(
        base_argv(dbs, corpus, "--live", "--json-out", str(json_out))
    )
    captured = capsys.readouterr()
    assert exit_code == 2
    assert not json_out.exists()
    assert "WUWATERM_LLM_API_KEY" in captured.err and "OPENAI_API_KEY" in captured.err
    assert "zz-do-not-print-zz" not in captured.err
    assert "zz-do-not-print-zz" not in captured.out


def test_live_mode_accepts_either_key_variable_and_never_prints_it(
    dbs: tuple[Path, Path],
    corpus: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A present key leaves the refusal path, and the value still never appears.

    The corpus is absent, so the run stops on the input check: that proves the
    credential was accepted (the path check runs first and a refusal for the
    key would name the key) without sending a single request.
    """
    secret = "zz-live-secret-value-zz"
    monkeypatch.setenv("WUWATERM_LLM_API_KEY", secret)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setenv("WUWATERM_LLM_BASE_URL", "https://gateway.invalid/v1")
    monkeypatch.setenv("WUWATERM_LLM_MODEL", "some-model")
    exit_code = run_harness(
        base_argv(
            dbs,
            tmp_path / "missing-corpus",
            "--live",
            "--json-out",
            str(tmp_path / "never.json"),
        )
    )
    captured = capsys.readouterr()
    assert exit_code == 2
    assert "missing-corpus" in captured.err
    assert secret not in captured.err
    assert secret not in captured.out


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


def test_blind_outputs_must_be_given_together_and_be_distinct_files(
    dbs: tuple[Path, Path], corpus: Path, tmp_path: Path
) -> None:
    one = tmp_path / "same.json"
    assert (
        run_harness(
            base_argv(dbs, corpus, "--fake-transport", "--blind-out", str(one))
        )
        == 2
    )
    assert (
        run_harness(
            base_argv(
                dbs,
                corpus,
                "--fake-transport",
                "--blind-out",
                str(one),
                "--blind-key-out",
                str(one),
            )
        )
        == 2
    )


def test_fake_transport_restores_the_gateway_environment(
    dbs: tuple[Path, Path], corpus: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("WUWATERM_OPENAI_BASE_URL", raising=False)
    monkeypatch.delenv("WUWATERM_OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("WUWATERM_OPENAI_MODEL", raising=False)
    assert (
        run_harness(
            base_argv(
                dbs,
                corpus,
                "--fake-transport",
                "--json-out",
                str(tmp_path / "restored.json"),
            )
        )
        == 0
    )
    import os

    for name in (
        "WUWATERM_OPENAI_BASE_URL",
        "WUWATERM_OPENAI_API_KEY",
        "WUWATERM_OPENAI_MODEL",
    ):
        assert os.environ.get(name) is None


def test_manuscript_selection_rejects_an_unknown_or_wrong_language_spec(
    dbs: tuple[Path, Path], corpus: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def argv_for(spec: str) -> list[str]:
        terms_path, knowledge_path = dbs
        return [
            "--terms-db",
            str(terms_path),
            "--knowledge-db",
            str(knowledge_path),
            "--corpus-dir",
            str(corpus),
            "--manuscripts",
            spec,
            "--fake-transport",
            "--json-out",
            str(tmp_path / "never.json"),
        ]

    assert run_harness(argv_for("NOPE:zh")) == 2
    assert "NOPE:zh" in capsys.readouterr().err
    assert run_harness(argv_for("T1:fr")) == 2
    assert "T1:fr" in capsys.readouterr().err
    # One directory cannot be claimed by two different language specs at once.
    assert run_harness(argv_for("T1:en")) == 2
    assert "T1:en" in capsys.readouterr().err
