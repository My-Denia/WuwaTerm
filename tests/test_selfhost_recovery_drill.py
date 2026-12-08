"""The recovery drill stays manual and never checks out a ref a dispatch names.

The drill builds a runtime image, interrupts a real cutover with SIGKILL and
owns the daemon's container names, so it must never run on a pull request: that
would put a full deployment drill on every change under `deploy/`.
"""

from __future__ import annotations

from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "selfhost-smoke.yml"


def _workflow() -> dict:
    # BaseLoader: `on:` stays a plain key instead of YAML 1.1's boolean.
    return yaml.load(WORKFLOW.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)


def test_drill_runs_only_for_a_dispatch_that_asks_for_it():
    job = _workflow()["jobs"]["full-update-recovery-drill"]
    assert job["if"] == "github.event_name == 'workflow_dispatch' && inputs.recovery_drill"
    request = _workflow()["on"]["workflow_dispatch"]["inputs"]["recovery_drill"]
    assert request["type"] == "boolean"
    assert request["default"] == "true"
    # The drill proves the ref the operator dispatched. The `ref` input belongs
    # to the container-path job, and taking it here would execute whatever ref a
    # dispatch named in the default-branch scope.
    checkouts = [
        step for step in job["steps"] if step.get("uses", "").startswith("actions/checkout@")
    ]
    assert checkouts
    assert all("ref" not in step.get("with", {}) for step in checkouts)
