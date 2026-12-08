"""The recovery drill stays manual, and stays wired to the script it runs.

The drill builds a runtime image, interrupts a real cutover with SIGKILL and
owns the daemon's container names, so it must never run on a pull request: that
would put a real deployment drill on every change under `deploy/`. These
assertions keep the wiring honest - the job is reachable only from a dispatch
whose input asks for it, the steps that touch Docker run the script that exists,
and that script exposes the commands the workflow calls.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "selfhost-smoke.yml"
DRILL = ROOT / "scripts" / "drill_full_update_recovery.py"


def _workflow() -> dict:
    # BaseLoader: `on:` stays a plain key instead of YAML 1.1's boolean.
    return yaml.load(WORKFLOW.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)


def test_drill_runs_only_for_a_dispatch_that_asks_for_it():
    job = _workflow()["jobs"]["full-update-recovery-drill"]
    assert job["if"] == "github.event_name == 'workflow_dispatch' && inputs.recovery_drill"
    request = _workflow()["on"]["workflow_dispatch"]["inputs"]["recovery_drill"]
    assert request["type"] == "boolean"
    assert request["default"] == "true"


def test_docker_steps_run_the_drill_script_and_nothing_else():
    steps = {step["name"]: step for step in _workflow()["jobs"]["full-update-recovery-drill"]["steps"]}
    assert DRILL.is_file()
    # The job drills the ref it was dispatched from. Taking the `ref` input would
    # execute whatever ref a dispatch names in the default-branch scope, which is
    # the checkout the container-path job needs and this one does not.
    assert "ref" not in steps["Check out the source"]["with"]
    for name in (
        "Set up the release layout, the images and the first binding",
        "Cutover killed after publication, then --recover-full",
        "Cutover killed in the promotion window, then --recover-full",
    ):
        step = steps[name]
        assert "scripts/drill_full_update_recovery.py" in step["run"]
        # Every one of them is skipped when the ref predates the drill.
        assert step["if"] == "env.DRILL == 'run'"
    assert "--kill-at published" in steps["Cutover killed after publication, then --recover-full"]["run"]
    assert "--kill-at promoted" in steps["Cutover killed in the promotion window, then --recover-full"]["run"]
    cleanup = steps["Clean up"]
    assert cleanup["if"] == "always()"
    assert "drill_full_update_recovery.py cleanup" in cleanup["run"]


def test_the_drill_exposes_the_commands_the_workflow_calls():
    spec = importlib.util.spec_from_file_location("drill_full_update_recovery", DRILL)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    for command in ("cmd_setup", "cmd_scenario", "cmd_cutover", "cmd_cleanup"):
        assert callable(getattr(module, command))
