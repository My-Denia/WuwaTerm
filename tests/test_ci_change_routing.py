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


def test_runtime_imported_modules_select_the_contracts():
    for path in (
        "src/wuwaterm/llm_transport.py",
        "src/wuwaterm/logging_utils.py",
        "src/wuwaterm/db.py",
        "src/wuwaterm/native_kernel.py",
        "src/wuwaterm/request_trace.py",
        "src/wuwaterm/translation_cache.py",
        "src/wuwaterm/cjk_words.txt",
        "src/wuwaterm/curated_aliases.json",
    ):
        result = routing.route([path])
        assert {"web", "windows", "telegram"} <= _selected(result), path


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
    assert _selected(result) == {
        "native", "test", "lock", "web", "windows", "telegram", "package", "deploy",
    }


def test_locked_dependency_change_selects_package_and_deploy():
    result = routing.route(["uv.lock"])
    assert _selected(result) == {"native", "test", "lock", "package", "deploy"}


def test_deploy_change_selects_the_container_boundary():
    result = routing.route(["deploy/Dockerfile"])
    assert _selected(result) == {"native", "lock", "deploy"}


def test_ci_change_selects_everything():
    result = routing.route([".github/workflows/ci.yml"])
    assert result["mode"] == "full"
    assert _selected(result) == set(routing.JOB_FLAGS) - {"docs", "metadata"}


def test_metadata_next_to_packaging_keeps_the_metadata_gate():
    result = routing.route(["contracts/products.json", "MANIFEST.in"])
    assert result["metadata"] is True
    assert result["package"] is True


def test_docs_next_to_a_pin_keep_the_docs_gate():
    result = routing.route(["README.md", "contracts/web-ref.txt"])
    assert result["docs"] is True
    assert result["web"] is True
    assert result["metadata"] is True


def test_test_infrastructure_selects_the_contracts():
    for path in ("tests/conftest.py", "tests/test_api.py", "tests/_product_test_helpers.py"):
        result = routing.route([path])
        assert {"web", "windows", "telegram"} <= _selected(result), path


def test_web_workspace_selects_no_core_job():
    result = routing.route(["web/app/page.tsx"])
    assert result["mode"] == "none"
    assert _selected(result) == set()


def test_web_contract_data_is_covered_by_web_ci_without_core_wheel():
    for path in ("web/contracts/backend-ref.txt", "web/contracts/windows-ref.txt", "web/contracts/manuscript-v8/SPEC.md"):
        result = routing.route([path])
        assert result["mode"] == "none", path
        assert _selected(result) == set(), path


def test_mixed_core_and_web_change_still_runs_web_contract():
    result = routing.route(["web/lib/workbench-document-ops.ts", "src/wuwaterm_api/app.py"])
    assert result["mode"] == "changes"
    assert {"native", "test", "lock", "web"} <= _selected(result)


def test_web_documentation_keeps_only_the_docs_gate():
    for path in (
        "web/README.md",
        "web/docs/self-hosting.md",
        "web/LICENSE",
        "web/licenses/third-party.txt",
    ):
        result = routing.route([path])
        assert result["web"] is False, path
        assert "native" not in _selected(result), path
        assert _selected(result) == {"docs"}, path


def test_web_ci_files_select_no_core_job():
    assert ".github/scripts/web-browser-shards.mjs" in routing.WEB_ROOT_FILES
    for path in sorted(routing.WEB_ROOT_FILES):
        result = routing.route([path])
        assert result["mode"] == "none", path
        assert _selected(result) == set(), path
        pushed = routing.route_push([path])
        assert pushed["mode"] == "none", path
        assert _selected(pushed) == set(), path


def test_web_workspace_and_web_ci_files_push_together():
    result = routing.route_push([
        "web/app/page.tsx",
        ".github/workflows/web.yml",
    ])
    assert result["mode"] == "none"
    assert _selected(result) == set()


def test_pure_web_push_routes_like_a_pull_request():
    result = routing.route_push(["web/app/page.tsx", "web/package-lock.json"])
    assert result["mode"] == "none"
    assert _selected(result) == set()


def test_mixed_or_empty_push_keeps_everything():
    for paths in ([], ["web/app/page.tsx", "src/wuwaterm/app.py"], ["src/wuwaterm/app.py"]):
        result = routing.route_push(paths)
        assert result["mode"] == "full", paths
        assert _selected(result) == set(routing.JOB_FLAGS) - {"docs", "metadata"}, paths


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
