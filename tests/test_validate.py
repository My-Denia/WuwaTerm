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


def test_list_prints_every_step_without_executing(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """--list prints each step and its failure meaning; runner must never be called."""
    runner_mock = MagicMock()
    monkeypatch.setattr(validate.subprocess, "run", runner_mock)

    ret = validate.main(["--list"])
    assert ret == 0
    runner_mock.assert_not_called()

    captured = capsys.readouterr()
    for step in validate.SERVER_STEPS:
        assert step.name in captured.out
        assert step.meaning in captured.out
        assert f"python {' '.join(step.argv)}" in captured.out


def test_list_with_quick_excludes_pytest(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """--list combined with --quick prints only fast gates and executes nothing."""
    runner_mock = MagicMock()
    monkeypatch.setattr(validate.subprocess, "run", runner_mock)

    ret = validate.main(["--list", "--quick"])
    assert ret == 0
    runner_mock.assert_not_called()

    captured = capsys.readouterr()
    assert "pytest" not in captured.out
    assert "typing" in captured.out
    assert "ruff" in captured.out


def test_list_with_only_prints_target_step_only(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """--list combined with --only prints only that target step and executes nothing."""
    runner_mock = MagicMock()
    monkeypatch.setattr(validate.subprocess, "run", runner_mock)

    ret = validate.main(["--list", "--only", "typing"])
    assert ret == 0
    runner_mock.assert_not_called()

    captured = capsys.readouterr()
    assert "typing" in captured.out
    assert "pytest" not in captured.out
    assert "ruff" not in captured.out


def test_quick_excludes_pytest_suite_and_preserves_fast_gates(monkeypatch: pytest.MonkeyPatch) -> None:
    """--quick excludes the slow test suite while keeping all fast gates including typing."""
    executed_commands: list[list[str]] = []

    def fake_run(command: list[str], cwd: Path, check: bool = False) -> subprocess.CompletedProcess[str]:
        executed_commands.append(command)
        return subprocess.CompletedProcess(args=command, returncode=0)

    monkeypatch.setattr(validate.subprocess, "run", fake_run)

    ret = validate.main(["--quick"])
    assert ret == 0

    expected_fast_names = [
        "hygiene",
        "architecture",
        "api-contract",
        "release-manifest",
        "ruff",
        "typing",
    ]
    assert len(executed_commands) == len(expected_fast_names)

    for command, expected_step in zip(executed_commands, expected_fast_names):
        assert command[0] == sys.executable
        matching = [s for s in validate.SERVER_STEPS if s.name == expected_step][0]
        assert command[1:] == matching.argv

    # Ensure pytest step was never executed
    assert not any("-m" in cmd and "pytest" in cmd for cmd in executed_commands)


def test_quick_with_cov_fails_with_clear_message_and_runs_nothing(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """--quick combined with --cov is rejected by argument parsing; no steps run."""
    runner_mock = MagicMock()
    monkeypatch.setattr(validate.subprocess, "run", runner_mock)

    with pytest.raises(SystemExit) as exc_info:
        validate.main(["--quick", "--cov"])

    assert exc_info.value.code != 0
    runner_mock.assert_not_called()

    captured = capsys.readouterr()
    assert "--cov cannot be combined with --quick" in captured.err


def test_only_non_pytest_with_cov_fails_and_runs_nothing(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """--cov combined with --only on a non-pytest step is rejected; no steps run."""
    runner_mock = MagicMock()
    monkeypatch.setattr(validate.subprocess, "run", runner_mock)

    with pytest.raises(SystemExit) as exc_info:
        validate.main(["--only", "ruff", "--cov"])

    assert exc_info.value.code != 0
    runner_mock.assert_not_called()

    captured = capsys.readouterr()
    assert "--cov cannot be combined with --only 'ruff'" in captured.err


def test_only_runs_just_the_named_step(monkeypatch: pytest.MonkeyPatch) -> None:
    """--only <step> runs solely that step."""
    executed_commands: list[list[str]] = []

    def fake_run(command: list[str], cwd: Path, check: bool = False) -> subprocess.CompletedProcess[str]:
        executed_commands.append(command)
        return subprocess.CompletedProcess(args=command, returncode=0)

    monkeypatch.setattr(validate.subprocess, "run", fake_run)

    ret = validate.main(["--only", "ruff"])
    assert ret == 0
    assert len(executed_commands) == 1
    assert executed_commands[0] == [sys.executable, "-m", "ruff", "check", "."]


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


def test_cov_appends_coverage_arguments_only_to_pytest(monkeypatch: pytest.MonkeyPatch) -> None:
    """--cov adds coverage args and alters failure meaning only for pytest."""
    executed_commands: list[list[str]] = []

    def fake_run(command: list[str], cwd: Path, check: bool = False) -> subprocess.CompletedProcess[str]:
        executed_commands.append(command)
        return subprocess.CompletedProcess(args=command, returncode=0)

    monkeypatch.setattr(validate.subprocess, "run", fake_run)

    ret = validate.main(["--cov"])
    assert ret == 0

    assert len(executed_commands) == len(validate.SERVER_STEPS)

    for step, cmd in zip(validate.SERVER_STEPS, executed_commands):
        assert cmd[0] == sys.executable
        if step.name == "pytest":
            assert cmd[1:] == ["-m", "pytest", "--cov=src", "--cov-report=term-missing"]
        else:
            assert cmd[1:] == step.argv
            assert "--cov=src" not in cmd
            assert "--cov-report=term-missing" not in cmd


def test_cov_with_only_pytest_appends_coverage_arguments(monkeypatch: pytest.MonkeyPatch) -> None:
    """--only pytest --cov appends coverage flags."""
    executed_commands: list[list[str]] = []

    def fake_run(command: list[str], cwd: Path, check: bool = False) -> subprocess.CompletedProcess[str]:
        executed_commands.append(command)
        return subprocess.CompletedProcess(args=command, returncode=0)

    monkeypatch.setattr(validate.subprocess, "run", fake_run)

    ret = validate.main(["--only", "pytest", "--cov"])
    assert ret == 0
    assert len(executed_commands) == 1
    assert executed_commands[0] == [
        sys.executable,
        "-m",
        "pytest",
        "--cov=src",
        "--cov-report=term-missing",
    ]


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


def test_parallel_flag_applies_the_xdist_scheduler_to_pytest_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """--parallel passes `-n auto --dist loadfile` to pytest and to nothing else."""
    executed_commands: list[list[str]] = []

    def fake_run(command: list[str], cwd: Path, check: bool = False) -> subprocess.CompletedProcess[str]:
        executed_commands.append(command)
        return subprocess.CompletedProcess(args=command, returncode=0)

    monkeypatch.setattr(validate.subprocess, "run", fake_run)

    ret = validate.main(["--parallel"])
    assert ret == 0

    for step, cmd in zip(validate.SERVER_STEPS, executed_commands):
        if step.name == "pytest":
            assert cmd[1:] == [
                "-m",
                "pytest",
                "-n",
                "auto",
                "--dist",
                "loadfile",
            ]
        else:
            assert cmd[1:] == step.argv


def test_parallel_accepts_the_stealing_scheduler(monkeypatch: pytest.MonkeyPatch) -> None:
    """`--parallel=worksteal` is the scheduler the deployment suite asks for."""
    executed_commands: list[list[str]] = []

    def fake_run(command: list[str], cwd: Path, check: bool = False) -> subprocess.CompletedProcess[str]:
        executed_commands.append(command)
        return subprocess.CompletedProcess(args=command, returncode=0)

    monkeypatch.setattr(validate.subprocess, "run", fake_run)

    ret = validate.main(["--only", "pytest", "--parallel=worksteal"])
    assert ret == 0
    assert executed_commands == [
        [sys.executable, "-m", "pytest", "-n", "auto", "--dist", "worksteal"]
    ]


def test_parallel_rejects_an_unknown_scheduler(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A scheduler xdist does not have is refused by the parser, not by pytest."""
    runner_mock = MagicMock()
    monkeypatch.setattr(validate.subprocess, "run", runner_mock)

    with pytest.raises(SystemExit) as exc_info:
        validate.main(["--parallel=loadscopeish"])

    assert exc_info.value.code != 0
    runner_mock.assert_not_called()


def test_suite_fast_replaces_the_marker_expression_with_both_exclusions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`--suite fast` keeps the default cross-component exclusion and adds its own.

    A command-line `-m` replaces the `addopts` one rather than adding to it, so
    the whole expression has to be written out or the cross-component tests
    come back and fail for want of a checkout they do not have.
    """
    executed_commands: list[list[str]] = []

    def fake_run(command: list[str], cwd: Path, check: bool = False) -> subprocess.CompletedProcess[str]:
        executed_commands.append(command)
        return subprocess.CompletedProcess(args=command, returncode=0)

    monkeypatch.setattr(validate.subprocess, "run", fake_run)

    ret = validate.main(["--only", "pytest", "--suite", "fast"])
    assert ret == 0
    assert executed_commands == [
        [
            sys.executable,
            "-m",
            "pytest",
            "-m",
            "not cross_component and not deploy_subprocess",
        ]
    ]


def test_suite_fast_composes_with_coverage_and_parallel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The CI baseline leg passes all three and each one reaches pytest."""
    executed_commands: list[list[str]] = []

    def fake_run(command: list[str], cwd: Path, check: bool = False) -> subprocess.CompletedProcess[str]:
        executed_commands.append(command)
        return subprocess.CompletedProcess(args=command, returncode=0)

    monkeypatch.setattr(validate.subprocess, "run", fake_run)

    ret = validate.main(
        ["--only", "pytest", "--cov", "--suite", "fast", "--parallel"]
    )
    assert ret == 0
    assert executed_commands == [
        [
            sys.executable,
            "-m",
            "pytest",
            "-m",
            "not cross_component and not deploy_subprocess",
            "-n",
            "auto",
            "--dist",
            "loadfile",
            "--cov=src",
            "--cov-report=term-missing",
        ]
    ]


def test_suite_deploy_selects_only_the_marked_modules(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`--suite deploy` is the other half of `--suite fast`, not a subset of it."""
    executed_commands: list[list[str]] = []

    def fake_run(command: list[str], cwd: Path, check: bool = False) -> subprocess.CompletedProcess[str]:
        executed_commands.append(command)
        return subprocess.CompletedProcess(args=command, returncode=0)

    monkeypatch.setattr(validate.subprocess, "run", fake_run)

    ret = validate.main(["--only", "pytest", "--suite", "deploy", "--parallel=worksteal"])
    assert ret == 0
    assert executed_commands == [
        [
            sys.executable,
            "-m",
            "pytest",
            "-m",
            "not cross_component and deploy_subprocess",
            "-n",
            "auto",
            "--dist",
            "worksteal",
        ]
    ]


def test_workers_overrides_the_process_count(monkeypatch: pytest.MonkeyPatch) -> None:
    """`--workers N` is how the deployment suite asks for more than one per CPU."""
    executed_commands: list[list[str]] = []

    def fake_run(command: list[str], cwd: Path, check: bool = False) -> subprocess.CompletedProcess[str]:
        executed_commands.append(command)
        return subprocess.CompletedProcess(args=command, returncode=0)

    monkeypatch.setattr(validate.subprocess, "run", fake_run)

    ret = validate.main(["--only", "pytest", "--parallel", "--workers", "8"])
    assert ret == 0
    assert executed_commands == [
        [sys.executable, "-m", "pytest", "-n", "8", "--dist", "loadfile"]
    ]


def test_workers_without_parallel_fails_and_runs_nothing(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A process count for a serial run is a mistake, not a silent no-op."""
    runner_mock = MagicMock()
    monkeypatch.setattr(validate.subprocess, "run", runner_mock)

    with pytest.raises(SystemExit) as exc_info:
        validate.main(["--workers", "8"])

    assert exc_info.value.code != 0
    runner_mock.assert_not_called()
    assert "--workers needs --parallel" in capsys.readouterr().err


def test_selected_steps_leave_the_suite_selection_alone_by_default() -> None:
    """Without the flags, the pytest command is exactly the declared one."""
    args = argparse.Namespace(only=None, quick=False, cov=False, parallel=False, suite="all")
    steps = validate.selected_steps(args)
    assert [step.argv for step in steps] == [step.argv for step in validate.SERVER_STEPS]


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


def test_deploy_subprocess_marker_is_registered_for_strict_markers() -> None:
    """`--strict-markers` makes an unregistered auto-marker a collection error."""
    import tomllib

    config = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    markers = config["tool"]["pytest"]["ini_options"]["markers"]
    assert any(marker.startswith("deploy_subprocess:") for marker in markers)
    assert validate.SUITE_SELECTION["fast"] == (
        "not cross_component and not deploy_subprocess"
    )


def test_all_steps_pass_reports_summary_and_passes(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """When every step succeeds, validate prints progress and returns 0."""
    executed: list[list[str]] = []

    def fake_run(command: list[str], cwd: Path, check: bool = False) -> subprocess.CompletedProcess[str]:
        executed.append(command)
        return subprocess.CompletedProcess(args=command, returncode=0)

    monkeypatch.setattr(validate.subprocess, "run", fake_run)

    ret = validate.main([])
    assert ret == 0
    assert len(executed) == len(validate.SERVER_STEPS)

    captured = capsys.readouterr()
    assert f"validate: {len(validate.SERVER_STEPS)} steps passed" in captured.out
    for i, step in enumerate(validate.SERVER_STEPS, start=1):
        assert f"[{i}/{len(validate.SERVER_STEPS)}] {step.name}:" in captured.out
