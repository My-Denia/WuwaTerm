"""Pin the pull request path routing in scripts/ci_change_routing.py."""

from __future__ import annotations

from scripts import ci_change_routing as routing


def _selected(result):
    return {key for key, value in result.items() if key != "mode" and value}


def test_docs_only_selects_the_docs_gate():
    result = routing.route(["docs/validation.md", "README.md"])
    assert result["mode"] == "docs"
    assert _selected(result) == {"docs"}


def test_metadata_only_selects_the_metadata_gate():
    result = routing.route(["contracts/products.json"])
    assert result["mode"] == "metadata"
    assert _selected(result) == {"metadata"}


def test_docs_and_metadata_together_run_both_light_gates():
    result = routing.route(["README.md", "docs/products.md"])
    assert result["mode"] == "docs-and-metadata"
    assert _selected(result) == {"docs", "metadata"}


def test_openapi_selects_every_consumer_contract():
    result = routing.route(["docs/api/openapi.json"])
    assert {"test", "lock", "web", "windows", "telegram"} <= _selected(result)


def test_web_pin_selects_only_the_web_contract_and_metadata():
    result = routing.route(["contracts/web-ref.txt"])
    assert _selected(result) == {"native", "web", "metadata"}


def test_shared_protocol_module_selects_every_contract():
    for path in (
        "src/wuwaterm/review.py",
        "src/wuwaterm/segmentation.py",
        "src/wuwaterm/structural_checks.py",
        "src/wuwaterm/prompt_references.py",
        "src/wuwaterm/termbase.py",
        "src/wuwaterm_api/app.py",
    ):
        result = routing.route([path])
        assert {"web", "windows", "telegram"} <= _selected(result), path


def test_internal_module_skips_the_contracts():
    result = routing.route(["src/wuwaterm/builder.py"])
    assert _selected(result) == {"native", "test", "lock"}


def test_crates_change_skips_the_contracts():
    result = routing.route(["crates/wuwaterm-text-kernel/src/lib.rs"])
    assert _selected(result) == {"native", "test", "lock"}


def test_contract_test_selects_its_consumer():
    result = routing.route(["tests/test_windows_contract.py"])
    assert _selected(result) == {"native", "test", "lock", "windows"}


def test_runtime_dual_db_test_selects_the_container_job():
    result = routing.route(["tests/test_runtime_dual_db_docker.py"])
    assert _selected(result) == {"native", "test", "lock", "deploy"}


def test_other_protocol_pin_selects_every_contract():
    result = routing.route(["contracts/segmentation-v1.json"])
    assert {"web", "windows", "telegram"} <= _selected(result)


def test_receipt_policy_selects_everything():
    result = routing.route(["contracts/ci-source-epochs.json"])
    assert result["mode"] == "full"
    assert _selected(result) == set(routing.JOB_FLAGS) - {"docs", "metadata"}


def test_packaging_change_selects_package_and_deploy():
    result = routing.route(["pyproject.toml"])
    assert _selected(result) == {"native", "test", "lock", "package", "deploy"}


def test_deploy_change_selects_the_container_boundary():
    result = routing.route(["deploy/Dockerfile"])
    assert _selected(result) == {"native", "lock", "deploy"}


def test_ci_change_selects_the_packaging_and_deploy_boundary():
    result = routing.route([".github/workflows/ci.yml"])
    assert _selected(result) == {"native", "lock", "package", "deploy"}


def test_unknown_path_selects_everything():
    result = routing.route(["SECURITY.md"])
    assert result["mode"] == "full"
    assert _selected(result) == set(routing.JOB_FLAGS) - {"docs", "metadata"}


def test_empty_diff_selects_everything():
    result = routing.route([])
    assert result["mode"] == "full"
    assert _selected(result) == set(routing.JOB_FLAGS) - {"docs", "metadata"}


def test_docs_mixed_with_code_does_not_run_the_docs_gate():
    result = routing.route(["README.md", "src/wuwaterm/builder.py"])
    assert result["mode"] == "changes"
    assert result["docs"] is False
    assert result["metadata"] is False
    assert result["native"] and result["test"] and result["lock"]
