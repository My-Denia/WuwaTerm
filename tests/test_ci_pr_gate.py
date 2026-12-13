"""Pin the pull request summary gate in scripts/ci_pr_gate.py."""

from __future__ import annotations

from scripts import ci_pr_gate

JOBS = (
    "native-wheel",
    "test",
    "lock",
    "web-contract",
    "windows-contract",
    "telegram-contract",
    "historical-windows",
    "package",
    "deploy-boundary",
    "docs-check",
    "metadata-check",
)
FLAGS = (
    "native",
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


def _needs(epoch="split", flags=None, results=None, omit=()):
    flags = flags or {}
    results = results or {}
    outputs = {"source_epoch": epoch}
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
    assert ci_pr_gate.check(_needs(flags={"web": "true"}, results={"web-contract": "success"})) == []
    errors = ci_pr_gate.check(_needs(flags={"web": "true"}))
    assert any("web-contract was selected but ended 'skipped'" in error for error in errors)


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


def test_split_source_requires_the_windows_contract_and_skips_the_recipe():
    errors = ci_pr_gate.check(_needs(flags={"windows": "true"}))
    assert any("API to Windows contract was selected but ended 'skipped'" in error for error in errors)
    assert ci_pr_gate.check(
        _needs(flags={"windows": "true"}, results={"windows-contract": "success"})
    ) == []
    errors = ci_pr_gate.check(_needs(results={"historical-windows": "success"}))
    assert any("historical Windows validation ended 'success'" in error for error in errors)


def test_legacy_source_requires_the_historical_recipe():
    assert ci_pr_gate.check(
        _needs(epoch="legacy", results={"historical-windows": "success"})
    ) == []
    errors = ci_pr_gate.check(_needs(epoch="legacy"))
    assert any("historical Windows validation ended 'skipped'" in error for error in errors)
    errors = ci_pr_gate.check(
        _needs(epoch="legacy", results={"historical-windows": "success", "windows-contract": "success"})
    )
    assert any("API to Windows contract ended 'success'" in error for error in errors)
