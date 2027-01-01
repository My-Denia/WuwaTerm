"""Pin the pull request summary gate in scripts/ci_pr_gate.py."""

from __future__ import annotations

from scripts import ci_pr_gate

JOBS = (
    "native-wheel",
    "pyo3-extension",
    "test",
    "lock",
    "web-contract",
    "windows-contract",
    "telegram-contract",
    "package",
    "deploy-boundary",
    "docs-check",
    "metadata-check",
)
FLAGS = (
    "native",
    "parity",
    "test",
    "lock",
    "web",
    "windows",
    "telegram",
    "package",
    "deploy",
    "docs",
    "metadata",
)


def _needs(flags=None, results=None, omit=()):
    flags = flags or {}
    results = results or {}
    outputs = {}
    for flag in FLAGS:
        if flag not in omit:
            outputs[f"route_{flag}"] = flags.get(flag, "false")
    needs = {
        "source": {
            "result": results.get("source", "success"),
            "outputs": outputs,
        }
    }
    for job in JOBS:
        needs[job] = {"result": results.get(job, "skipped")}
    return needs


def test_unselected_jobs_may_be_skipped():
    assert ci_pr_gate.check(_needs()) == []


def test_selected_job_must_succeed():
    for flag, job in (("web", "web-contract"), ("parity", "pyo3-extension")):
        assert ci_pr_gate.check(_needs(flags={flag: "true"}, results={job: "success"})) == []
        errors = ci_pr_gate.check(_needs(flags={flag: "true"}))
        assert any(f"{job} was selected but ended 'skipped'" in error for error in errors)


def test_unselected_job_failure_is_reported():
    errors = ci_pr_gate.check(_needs(results={"web-contract": "failure"}))
    assert any("web-contract was not selected but ended 'failure'" in error for error in errors)


def test_selected_job_that_ran_anyway_is_accepted():
    assert ci_pr_gate.check(_needs(results={"package": "success"})) == []


def test_missing_routing_flag_is_reported():
    errors = ci_pr_gate.check(_needs(omit=("native",)))
    assert any("route_native is None" in error for error in errors)


def test_source_failure_is_reported():
    errors = ci_pr_gate.check(_needs(results={"source": "failure"}))
    assert any("source ended 'failure'" in error for error in errors)


def test_windows_contract_follows_its_routing_flag():
    assert ci_pr_gate.check(
        _needs(flags={"windows": "true"}, results={"windows-contract": "success"})
    ) == []
    errors = ci_pr_gate.check(_needs(flags={"windows": "true"}))
    assert any("windows-contract was selected but ended 'skipped'" in error for error in errors)
    assert ci_pr_gate.check(_needs(results={"windows-contract": "success"})) == []


def test_pure_web_pr_skips_native_wheel_and_web_contract_cleanly():
    needs = _needs(flags={"native": "false", "web": "false"})
    needs["source"]["outputs"]["route_mode"] = "none"
    assert ci_pr_gate.check(needs) == []
