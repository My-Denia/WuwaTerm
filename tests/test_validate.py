"""Tests for the repository validation entry point (scripts/validate.py).

Pins the gate sequence, CLI flags, failure propagation, and coverage arguments
cheaply with subprocess execution stubbed out. It also pins the two selections
CI runs and a contributor does not - the parallel scheduler and the fast suite -
including which modules the `deploy_subprocess` marker covers, because a typo
in that last one would quietly stop marking a file instead of failing.
"""

from __future__ import annotations

import argparse
import importlib.util
from pathlib import Path
import subprocess
import sys
from typing import Any
from unittest.mock import MagicMock

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _load_validate_module() -> Any:
    script_path = ROOT / "scripts" / "validate.py"
    spec = importlib.util.spec_from_file_location("scripts.validate", script_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load {script_path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


validate = _load_validate_module()


def test_server_steps_declared_sequence_and_structure() -> None:
    """The script defines the gate sequence and each step's metadata."""
    expected_order = [
        "hygiene",
        "architecture",
        "api-contract",
        "release-manifest",
        "ruff",
        "typing",
        "pytest",
    ]
    step_names = [step.name for step in validate.SERVER_STEPS]
    assert step_names == expected_order

    for step in validate.SERVER_STEPS:
        assert isinstance(step, validate.Step)
        assert step.name.strip() != ""
        assert step.meaning.strip() != ""
        assert len(step.argv) > 0
        assert step.cwd == validate.ROOT

    # The direct Python script paths must exist on disk relative to repo root.
    for step in validate.SERVER_STEPS:
        if step.argv[0].endswith(".py"):
            assert (validate.ROOT / step.argv[0]).is_file(), f"Missing script {step.argv[0]}"


@pytest.mark.parametrize("args, names", [
    ([], ["hygiene", "architecture", "api-contract", "release-manifest", "ruff", "typing", "pytest"]),
    (["--quick"], ["hygiene", "architecture", "api-contract", "release-manifest", "ruff", "typing"]),
    (["--only", "typing"], ["typing"]),
])
def test_list_prints_only_selected_steps(monkeypatch, capsys, args, names):
    executed = _capture_commands(monkeypatch)
    assert validate.main(["--list", *args]) == 0
    assert not executed
    out = capsys.readouterr().out
    for step in validate.SERVER_STEPS:
        if step.name in names:
            assert step.name in out
            assert step.meaning in out
            assert f"python {' '.join(step.argv)}" in out
        else:
            assert step.name not in out


@pytest.mark.parametrize("argv, message", [
    (["--quick", "--cov"], "--cov cannot be combined with --quick"),
    (["--only", "ruff", "--cov"], "--cov cannot be combined with --only 'ruff'"),
    (["--workers", "4"], "--workers needs --parallel"),
    (["--durations", "-1"], "--durations must be non-negative"),
    (["--quick", "--durations", "10"], "--durations cannot be combined with --quick"),
    (["--only", "ruff", "--durations", "10"], "--durations cannot be combined with --only 'ruff'"),
])
def test_incompatible_options_run_nothing(monkeypatch, capsys, argv, message):
    executed = _capture_commands(monkeypatch)
    with pytest.raises(SystemExit) as error:
        validate.main(argv)
    assert error.value.code == 2
    assert message in capsys.readouterr().err
    assert not executed


def test_only_runs_just_the_named_step(monkeypatch):
    executed = _capture_commands(monkeypatch)
    assert validate.main(["--only", "ruff"]) == 0
    assert executed == [[sys.executable, "-m", "ruff", "check", "."]]


def test_only_rejects_unknown_step_name(monkeypatch: pytest.MonkeyPatch) -> None:
    """--only with an unrecognized step name raises SystemExit and names known steps."""
    runner_mock = MagicMock()
    monkeypatch.setattr(validate.subprocess, "run", runner_mock)

    with pytest.raises(SystemExit) as exc_info:
        validate.main(["--only", "not-a-step"])

    assert "validate: unknown step 'not-a-step'" in str(exc_info.value)
    assert "known steps:" in str(exc_info.value)
    assert "hygiene" in str(exc_info.value)
    runner_mock.assert_not_called()


def test_failing_step_stops_run_names_step_and_propagates_exit_status(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A failing step stops execution immediately and surfaces the step name and exit code."""
    call_log: list[str] = []

    def fake_run(command: list[str], cwd: Path, check: bool = False) -> subprocess.CompletedProcess[str]:
        # Second step is 'architecture'
        if "scripts/check_architecture_boundaries.py" in command:
            call_log.append("architecture")
            return subprocess.CompletedProcess(args=command, returncode=42)
        call_log.append("hygiene")
        return subprocess.CompletedProcess(args=command, returncode=0)

    monkeypatch.setattr(validate.subprocess, "run", fake_run)

    ret = validate.main([])
    assert ret == 42
    assert call_log == ["hygiene", "architecture"]

    captured = capsys.readouterr()
    assert "validate: step 'architecture' FAILED with exit code 42" in captured.err
    arch_step = [s for s in validate.SERVER_STEPS if s.name == "architecture"][0]
    assert arch_step.meaning in captured.err


def test_failing_step_oserror_reports_and_returns_1(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """When a step cannot start (OSError), it prints the failure and returns 1."""
    def fake_run(command: list[str], cwd: Path, check: bool = False) -> subprocess.CompletedProcess[str]:
        raise FileNotFoundError("interpreter not found")

    monkeypatch.setattr(validate.subprocess, "run", fake_run)

    ret = validate.main([])
    assert ret == 1

    captured = capsys.readouterr()
    assert "validate: step 'hygiene' could not start: interpreter not found" in captured.err


def test_selected_steps_cov_updates_pytest_meaning_only() -> None:
    """selected_steps updates pytest failure meaning when cov=True."""
    args = argparse.Namespace(only=None, quick=False, cov=True)
    steps = validate.selected_steps(args)
    pytest_steps = [s for s in steps if s.name == "pytest"]
    assert len(pytest_steps) == 1
    assert pytest_steps[0].meaning == "the repository test suite is red or coverage falls below the floor"

    non_pytest_steps = [s for s in steps if s.name != "pytest"]
    for s in non_pytest_steps:
        original = [orig for orig in validate.SERVER_STEPS if orig.name == s.name][0]
        assert s.meaning == original.meaning


def _capture_commands(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """Record the commands validate would run, and run none of them."""
    executed: list[list[str]] = []

    def fake_run(command: list[str], cwd: Path, check: bool = False) -> subprocess.CompletedProcess[str]:
        executed.append(command)
        return subprocess.CompletedProcess(args=command, returncode=0)

    monkeypatch.setattr(validate.subprocess, "run", fake_run)
    return executed


@pytest.mark.parametrize(
    ("argv", "expected_pytest_argv"),
    [
        (["--quick"], None),
        (["--cov"], ["-m", "pytest", "--cov=src", "--cov-report=term-missing"]),
        (["--only", "pytest", "--cov"], ["-m", "pytest", "--cov=src", "--cov-report=term-missing"]),
        (["--parallel"], ["-m", "pytest", "-n", "auto", "--dist", "loadfile"]),
        (
            ["--only", "pytest", "--cov", "--suite", "fast", "--parallel", "--workers", "3"],
            ["-m", "pytest", "-m", "not cross_component and not deploy_subprocess",
             "-n", "3", "--dist", "loadfile", "--cov=src", "--cov-report=term-missing"],
        ),
        (
            ["--only", "pytest", "--suite", "deploy", "--parallel=worksteal",
             "--workers", "4", "--durations", "15"],
            ["-m", "pytest", "-m", "not cross_component and deploy_subprocess",
             "-n", "4", "--dist", "worksteal", "--durations=15"],
        ),
    ],
)
def test_selection_flags_shape_the_pytest_step_and_nothing_else(
    monkeypatch: pytest.MonkeyPatch, argv: list[str], expected_pytest_argv: list[str] | None
) -> None:
    """`--suite`, `--parallel` and `--workers` reach pytest and leave the gates."""
    executed = _capture_commands(monkeypatch)

    assert validate.main(argv) == 0

    expected_steps = [
        step for step in validate.SERVER_STEPS
        if ("--only" not in argv or step.name == "pytest")
        and ("--quick" not in argv or step.name != "pytest")
    ]
    assert len(executed) == len(expected_steps)
    for step, command in zip(expected_steps, executed):
        expected = expected_pytest_argv if step.name == "pytest" else step.argv
        assert command[0] == sys.executable
        assert command[1:] == expected, step.name


class _CollectedItem:
    """The two attributes `pytest_collection_modifyitems` touches."""

    def __init__(self, stem: str) -> None:
        self.path = ROOT / "tests" / f"{stem}.py"
        self.markers: list[Any] = []

    def add_marker(self, marker: Any) -> None:
        self.markers.append(marker)


def test_deploy_subprocess_marker_is_applied_by_module_and_names_real_files() -> None:
    """The marker covers exactly the listed deployment script modules."""
    from tests import conftest

    marked = _CollectedItem("test_deploy_scripts")
    untouched = _CollectedItem("test_sentence")

    conftest.pytest_collection_modifyitems([marked, untouched])

    assert [marker.name for marker in marked.markers] == ["deploy_subprocess"]
    assert untouched.markers == []
    missing = sorted(
        stem
        for stem in conftest.DEPLOY_SUBPROCESS_MODULES
        if not (ROOT / "tests" / f"{stem}.py").is_file()
    )
    assert missing == [], missing


def test_all_steps_pass_reports_summary_and_passes(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """When every step succeeds, validate prints progress and returns 0."""
    executed = _capture_commands(monkeypatch)
    ret = validate.main([])
    assert ret == 0
    assert len(executed) == len(validate.SERVER_STEPS)

    captured = capsys.readouterr()
    assert f"validate: {len(validate.SERVER_STEPS)} steps passed" in captured.out
    for i, step in enumerate(validate.SERVER_STEPS, start=1):
        assert f"[{i}/{len(validate.SERVER_STEPS)}] {step.name}:" in captured.out
