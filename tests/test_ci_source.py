"""Exercise bound CI receipts, their selected jobs, and release admission."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/verify_ci_source.py"
spec = importlib.util.spec_from_file_location("verify_ci_source", SCRIPT)
ci_source = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ci_source)

_epoch_spec = importlib.util.spec_from_file_location(
    "ci_source_epoch_fixture", ROOT / "scripts/ci_source_epoch.py"
)
epoch = importlib.util.module_from_spec(_epoch_spec)
_epoch_spec.loader.exec_module(epoch)
# Every object the real control policy reads, so the fixture repository can
# answer the resolver exactly as this checkout does.
SOURCE_FILES = (*epoch.COMMON_FILES, "contracts/ci-source-epochs.json", "scripts/ci_source_epoch.py")

SOURCE = "a" * 40
CONTROL = "b" * 40
REPOSITORY = "example/project"
DIGEST = "d" * 64


def _fixture(*, dispatch=True):
    event = "workflow_dispatch" if dispatch else "push"
    control = CONTROL if dispatch else SOURCE
    run = {
        "id": 42, "workflow_id": 17, "path": ".github/workflows/ci.yml",
        "status": "completed", "conclusion": "success", "event": event,
        "head_branch": "main", "head_sha": control, "run_attempt": 1,
        "repository": {"full_name": REPOSITORY},
        "head_repository": {"full_name": REPOSITORY},
    }
    policy = {
        "web_revision": "f" * 40,
        "windows_revision": "c" * 40,
        "web_repository": "My-Denia/WuwaTerm-Web",
        "windows_repository": "My-Denia/WuwaTerm-Windows",
        "required_jobs": sorted(ci_source.COMMON_JOBS) + [
            "API to Windows contract", "API to Telegram contract",
        ],
    }
    receipt = {
        "schema": 3, "source_commit": SOURCE, "control_commit": control,
        "run_id": 42, "run_attempt": 1, "event": event,
        "backend_scope": "full", "control_config_sha256": DIGEST, **policy,
    }
    jobs = [{"name": name, "status": "completed", "conclusion": "success"}
            for name in policy["required_jobs"]]
    return run, receipt, jobs, policy


@pytest.mark.parametrize("dispatch", [False, True])
def test_receipt_accepts_complete_bound_attempt(dispatch):
    run, receipt, jobs, policy = _fixture(dispatch=dispatch)
    assert ci_source.verify_record(run, jobs, receipt, 17, REPOSITORY, SOURCE, 42, DIGEST, policy) == run["head_sha"]


@pytest.mark.parametrize("case", [
    "old_schema", "missing_schema", "wrong_source", "wrong_run", "wrong_workflow", "wrong_workflow_path",
    "wrong_ref", "wrong_repository", "wrong_control", "failed_run", "cancelled_run", "incomplete_run",
    "wrong_event", "wrong_attempt", "zero_attempt", "incomplete_scope", "missing_config_digest",
    "wrong_config_digest", "wrong_web", "wrong_windows",
    "wrong_web_repository", "wrong_windows_repository", "missing_selected_job",
    "skipped_selected_job", "failed_selected_job", "missing_common_job", "skipped_common_job",
    "incomplete_job", "other_job_failed", "duplicate_job", "wrong_selected_job_set",
])
def test_receipt_rejects_identity_binding_and_job_failures(case):
    run, receipt, jobs, policy = _fixture()
    if case == "old_schema":
        receipt["schema"] = 2
    elif case == "missing_schema":
        del receipt["schema"]
    elif case == "wrong_source":
        receipt["source_commit"] = "c" * 40
    elif case == "wrong_run":
        receipt["run_id"] = 43
    elif case == "wrong_workflow":
        run["workflow_id"] = 18
    elif case == "wrong_workflow_path":
        run["path"] = ".github/workflows/other.yml"
    elif case == "wrong_ref":
        run["head_branch"] = "feature"
    elif case == "wrong_repository":
        run["head_repository"]["full_name"] = "other/project"
    elif case == "wrong_control":
        receipt["control_commit"] = "c" * 40
    elif case == "failed_run":
        run["conclusion"] = "failure"
    elif case == "cancelled_run":
        run["conclusion"] = "cancelled"
    elif case == "incomplete_run":
        run.update(status="in_progress", conclusion=None)
    elif case == "wrong_event":
        receipt["event"] = "push"
    elif case == "wrong_attempt":
        receipt["run_attempt"] = 2
    elif case == "zero_attempt":
        run["run_attempt"] = 0
    elif case == "incomplete_scope":
        receipt["backend_scope"] = "partial"
    elif case == "missing_config_digest":
        del receipt["control_config_sha256"]
    elif case == "wrong_config_digest":
        receipt["control_config_sha256"] = "c" * 64
    elif case == "wrong_web":
        receipt["web_revision"] = "c" * 40
    elif case == "wrong_windows":
        receipt["windows_revision"] = "a" * 40
    elif case == "wrong_web_repository":
        receipt["web_repository"] = "other/Web"
    elif case == "wrong_windows_repository":
        receipt["windows_repository"] = "other/Windows"
    elif case == "missing_selected_job":
        jobs.pop()
    elif case == "skipped_selected_job":
        jobs[-1]["conclusion"] = "skipped"
    elif case == "failed_selected_job":
        jobs[-1]["conclusion"] = "failure"
    elif case == "missing_common_job":
        jobs.pop(0)
    elif case == "skipped_common_job":
        jobs[0]["conclusion"] = "skipped"
    elif case == "incomplete_job":
        jobs[0].update(status="in_progress", conclusion=None)
    elif case == "other_job_failed":
        jobs.append({"name": "other", "status": "completed", "conclusion": "failure"})
    elif case == "duplicate_job":
        jobs.append(jobs[0].copy())
    elif case == "wrong_selected_job_set":
        receipt["required_jobs"] = receipt["required_jobs"][:-1]
    with pytest.raises(ValueError):
        ci_source.verify_record(run, jobs, receipt, 17, REPOSITORY, SOURCE, 42, DIGEST, policy)


@pytest.mark.parametrize(("selected", "accepted"), [
    (["API to Windows contract", "API to Telegram contract"], True),
    (["API to Windows contract"], False),
    (["API to Telegram contract"], False),
    ([], False),
    (["API to Windows contract", "API to Telegram contract", "other check"], False),
    (["API to Windows contract", "unrelated check"], False),
])
def test_selected_contract_jobs_are_a_closed_set(selected, accepted):
    _, _, _, policy = _fixture()
    policy["required_jobs"] = sorted(ci_source.COMMON_JOBS) + selected

    def verify() -> None:
        ci_source.require_selected_jobs(policy)

    if accepted:
        verify()
    else:
        with pytest.raises(ValueError):
            verify()


# The control graph is isolated in a temporary repository: this checkout's
# origin/main lags the pull request under test, so using it would reject every
# source a real dispatch admits and would break again on each pin move.
def _git(repo, *args, input=None):
    return subprocess.run(
        ["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
         "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null", *args],
        cwd=repo, input=input, check=True, capture_output=True, text=True,
    ).stdout.strip()


@pytest.fixture
def contract_repo(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "base.txt").write_text("base\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "base")
    parent = _git(repo, "rev-parse", "HEAD")
    for name in SOURCE_FILES:
        target = repo / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / name, target)
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "source")
    source = _git(repo, "rev-parse", "HEAD")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "control")
    control = _git(repo, "rev-parse", "HEAD")
    _git(repo, "update-ref", "refs/remotes/origin/main", control)
    # An equal-tree commit outside main's history: ancestry, not tree equality,
    # decides admission.
    side = _git(repo, "commit-tree", _git(repo, "rev-parse", f"{control}^{{tree}}"),
                "-p", parent, input="fixture\n")
    monkeypatch.chdir(repo)
    return SimpleNamespace(repo=repo, parent=parent, source=source, control=control, side=side)


def _override_control_config(monkeypatch, mutate=None, raw_override=None):
    config = json.loads((ROOT / "contracts/ci-source-epochs.json").read_bytes())
    if mutate:
        mutate(config)
    raw = raw_override if raw_override is not None else (json.dumps(config, sort_keys=True) + "\n").encode()
    original = subprocess.check_output

    def from_control(args, *a, **kw):
        if args[:2] == ["git", "show"] and args[2].endswith(":" + ci_source.CONFIG_PATH):
            return raw
        return original(args, *a, **kw)

    monkeypatch.setattr(subprocess, "check_output", from_control)


def test_control_object_policy_resolves_current_source(contract_repo):
    raw = (contract_repo.repo / "contracts" / "ci-source-epochs.json").read_bytes()
    for source in (contract_repo.control, contract_repo.source):
        digest, policy = ci_source.trusted_policy(contract_repo.control, source)
        assert digest == hashlib.sha256(raw).hexdigest()
        assert policy["web_repository"] == "My-Denia/WuwaTerm"
        assert policy["web_revision"] == (ROOT / "contracts" / "web-ref.txt").read_text().strip()
        assert policy["web_root"] == "web"
        assert policy["windows_revision"] == (ROOT / "contracts" / "windows-ref.txt").read_text().strip()
        assert policy["required_jobs"][-2:] == ["API to Windows contract", "API to Telegram contract"]


@pytest.mark.parametrize("missing", ["config", "resolver"])
def test_unavailable_control_objects_fail_closed(contract_repo, monkeypatch, missing):
    original = subprocess.check_output
    path = ci_source.CONFIG_PATH if missing == "config" else ci_source.RESOLVER_PATH

    def from_control(args, *a, **kw):
        if args[:2] == ["git", "show"] and args[2].endswith(":" + path):
            raise subprocess.CalledProcessError(128, args)
        return original(args, *a, **kw)

    monkeypatch.setattr(subprocess, "check_output", from_control)
    with pytest.raises(subprocess.CalledProcessError):
        ci_source.trusted_policy(contract_repo.control, contract_repo.source)


@pytest.mark.parametrize("bad_config", ["malformed", "missing_job", "wrong_web_pin"])
def test_invalid_or_mismatched_control_config_fails_closed(contract_repo, monkeypatch, bad_config):
    if bad_config == "malformed":
        _override_control_config(monkeypatch, raw_override=b"not json")
    elif bad_config == "missing_job":
        _override_control_config(monkeypatch, mutate=lambda c: c["jobs"].pop("telegram"))
    else:
        _override_control_config(monkeypatch, mutate=lambda c: c["consumers"].update(web_revision="f" * 40))
    with pytest.raises(subprocess.CalledProcessError):
        ci_source.trusted_policy(contract_repo.control, contract_repo.source)


def _assert_not_main_ancestor(control, source, rejected):
    with pytest.raises(subprocess.CalledProcessError) as error:
        ci_source.trusted_policy(control, source)
    assert error.value.cmd == ["git", "merge-base", "--is-ancestor", rejected, "origin/main"]


def test_unconnected_same_tree_is_rejected_in_both_positions(contract_repo):
    tree = _git(contract_repo.repo, "rev-parse", f"{contract_repo.side}^{{tree}}")
    assert tree == _git(contract_repo.repo, "rev-parse", f"{contract_repo.control}^{{tree}}")
    _assert_not_main_ancestor(contract_repo.control, contract_repo.side, contract_repo.side)
    _assert_not_main_ancestor(contract_repo.side, contract_repo.control, contract_repo.side)


@pytest.mark.parametrize("case", ["valid", "bad_digest", "job_skipped", "missing_receipt", "run_incomplete"])
def test_entire_verifier_queries_the_exact_attempt_and_receipt(contract_repo, monkeypatch, case):
    raw = (contract_repo.repo / "contracts" / "ci-source-epochs.json").read_bytes()
    digest, policy = ci_source.trusted_policy(contract_repo.control, contract_repo.source)
    assert digest == hashlib.sha256(raw).hexdigest()
    run, receipt, _, _ = _fixture()
    run.update(head_sha=contract_repo.control, run_attempt=2)
    receipt.update(policy, source_commit=contract_repo.source,
                   control_commit=contract_repo.control,
                   control_config_sha256=digest, run_attempt=2)
    jobs = [{"name": name, "status": "completed", "conclusion": "success"}
            for name in policy["required_jobs"]]
    if case == "bad_digest":
        receipt["control_config_sha256"] = "0" * 64
    elif case == "job_skipped":
        jobs[-1]["conclusion"] = "skipped"
    elif case == "run_incomplete":
        run.update(status="in_progress", conclusion=None)
    requests = []

    def gh_json(*args):
        requests.append(args[0])
        if args[0].endswith("/actions/workflows/ci.yml"):
            return {"id": 17}
        if "/attempts/2/jobs?" in args[0]:
            return [{"jobs": jobs}]
        if args[0].endswith("/actions/runs/42"):
            return run
        raise AssertionError(args)

    run_command = subprocess.run

    def command(args, *a, **kw):
        if args[:3] == ["gh", "run", "download"]:
            assert args[args.index("--name") + 1] == "validated-source-2"
            dest = Path(args[args.index("--dir") + 1])
            if case != "missing_receipt":
                (dest / "validated-source.json").write_text(json.dumps(receipt))
            return subprocess.CompletedProcess(args, 0)
        return run_command(args, *a, **kw)

    monkeypatch.setenv("GH_REPO", REPOSITORY)
    monkeypatch.setattr(ci_source, "gh_json", gh_json)
    monkeypatch.setattr(subprocess, "run", command)
    if case == "valid":
        ci_source.verify_source(contract_repo.source, "42")
    else:
        with pytest.raises(ValueError, match="Dispatch current CI on main"):
            ci_source.verify_source(contract_repo.source, "42")
    if case == "run_incomplete":
        assert not any("/attempts/" in request for request in requests)
    else:
        assert any("/actions/runs/42/attempts/2/jobs?" in request for request in requests)


def test_receipt_requires_the_selected_contracts_and_control_policy():
    workflow = yaml.load((ROOT / ".github/workflows/ci.yml").read_text(), Loader=yaml.BaseLoader)
    receipt = workflow["jobs"]["receipt"]
    assert {"source", "test", "lock", "web-contract", "windows-contract", "telegram-contract",
            "package", "deploy-boundary"} <= set(receipt["needs"])
    assert "historical-windows" not in receipt["needs"]
    gate = receipt["if"]
    assert "source_epoch" not in gate
    assert "needs.windows-contract.result == 'success'" in gate
    assert "needs.telegram-contract.result == 'success'" in gate
    writer = next(step for step in receipt["steps"] if step.get("name") == "Write source receipt")
    assert "config = load_config(raw)" in writer["run"]
    assert "resolve(os.environ['SOURCE_COMMIT'], config)" in writer["run"]
    assert "'schema': 3" in writer["run"]
    assert "hashlib.sha256(raw).hexdigest()" in writer["run"]
    assert "test \"$(git rev-parse HEAD)\" = \"$CONTROL_COMMIT\"" in writer["run"]


def test_consumer_contract_jobs_checkout_and_pass_their_pins():
    workflow = yaml.load((ROOT / ".github/workflows/ci.yml").read_text(), Loader=yaml.BaseLoader)
    jobs = workflow["jobs"]
    assert "client" not in jobs
    outputs = jobs["source"]["outputs"]
    assert outputs["web_repository"] == "${{ steps.contract.outputs.web_repository }}"
    assert outputs["web_root"] == "${{ steps.contract.outputs.web_root }}"
    web_steps = jobs["web-contract"]["steps"]
    web_checkout = next(step for step in web_steps
                        if step.get("with", {}).get("repository") == "${{ steps.web.outputs.repository }}")
    assert web_checkout["with"]["ref"] == "${{ steps.web.outputs.revision }}"
    assert web_checkout["with"]["sparse-checkout"] == "${{ steps.web.outputs.root }}"
    checkout = next(step for step in web_steps if step.get("with", {}).get("repository") == "My-Denia/WuwaTerm-Windows")
    assert checkout["with"]["ref"] == "${{ steps.web-windows.outputs.revision }}"
    read_pin = next(step for step in web_steps if step.get("id") == "web-windows")
    assert "steps.web.outputs.web_dir" in read_pin["run"]
    npm = next(step for step in web_steps if step.get("run") == "npm run test:contract"
               and step.get("working-directory") == "${{ steps.web.outputs.web_dir }}")
    assert npm["env"]["WUWATERM_WINDOWS_ROOT"] == "${{ github.workspace }}/windows"
    next(step for step in web_steps
         if step.get("run", "").startswith("python -m pytest -m cross_component")
         and step.get("env", {}).get("WUWATERM_WEB_ROOT") == "${{ steps.web.outputs.web_dir }}")
    same_commit = next(step for step in web_steps if step.get("run") == "npm run test:contract"
                       and step.get("working-directory") == "web")
    assert same_commit["env"]["WUWATERM_BACKEND_ROOT"] == "${{ github.workspace }}"
    assert any(step.get("with", {}).get("python-version") == "3.12" for step in web_steps)

    windows_steps = jobs["windows-contract"]["steps"]
    read_pin = next(step for step in windows_steps if step.get("id") == "windows")
    assert "contracts/windows-ref.txt" in read_pin["run"]
    checkout = next(step for step in windows_steps if step.get("with", {}).get("repository") == "My-Denia/WuwaTerm-Windows")
    assert checkout["with"]["ref"] == "${{ steps.windows.outputs.revision }}"
    contract = next(step for step in windows_steps if "tests/test_windows_contract.py" in step.get("run", ""))
    assert contract["env"]["WUWATERM_WINDOWS_ROOT"] == "${{ github.workspace }}/windows"

    telegram_steps = jobs["telegram-contract"]["steps"]
    read_pin = next(step for step in telegram_steps if step.get("id") == "telegram")
    assert "contracts/telegram-ref.txt" in read_pin["run"]
    checkout = next(step for step in telegram_steps
                    if step.get("with", {}).get("repository") == "My-Denia/WuwaTerm-Telegram")
    assert checkout["with"]["ref"] == "${{ steps.telegram.outputs.revision }}"
    assert "if" not in checkout
    contract = next(step for step in telegram_steps if "tests/test_telegram_contract.py" in step.get("run", ""))
    assert contract["env"]["WUWATERM_TELEGRAM_ROOT"] == "${{ github.workspace }}/telegram"
    assert re.fullmatch(r"[0-9a-f]{40}", (ROOT / "contracts/telegram-ref.txt").read_text().strip())
    assert jobs["telegram-contract"]["name"] == json.loads(
        (ROOT / "contracts/ci-source-epochs.json").read_bytes())["jobs"]["telegram"]


def _source_repo(path):
    def git(*args):
        return subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
            cwd=path, check=True, capture_output=True, text=True,
        ).stdout.strip()

    path.mkdir()
    git("init", "-q", "-b", "main")
    (path / "fixture.txt").write_text("fixture\n")
    git("add", ".")
    git("commit", "-qm", "main")
    main = git("rev-parse", "HEAD")
    git("update-ref", "refs/remotes/origin/main", main)
    git("remote", "add", "origin", str(path))
    git("checkout", "-qb", "candidate")
    git("commit", "-q", "--allow-empty", "-m", "candidate")
    return main, git("rev-parse", "HEAD")


def _guard_script(workflow, step_name):
    text = (ROOT / ".github/workflows" / workflow).read_text()
    steps = yaml.load(text, Loader=yaml.BaseLoader)["jobs"]["preflight"]["steps"]
    index = next(i for i, step in enumerate(steps) if step.get("name") == step_name)
    assert all("run" not in step for step in steps[:index]), "source code may run before the guard"
    return steps[index]["run"]


@pytest.mark.parametrize(("workflow", "step_name"), [
    ("release.yml", "Runs on main accept only main source"),
])
@pytest.mark.parametrize(("ref", "target", "allowed"), [
    ("refs/heads/main", "main", True),
    ("refs/heads/main", "candidate", False),
    ("refs/heads/candidate", "candidate", True),
])
def test_main_runs_execute_only_main_source(tmp_path, workflow, step_name, ref, target, allowed):
    repo = tmp_path / "repo"
    main, candidate = _source_repo(repo)
    output = tmp_path / "output"
    control = main if ref == "refs/heads/main" else candidate
    subprocess.run(["git", "checkout", "-q", "--detach", control], cwd=repo, check=True)
    result = subprocess.run(
        ["bash", "-c", _guard_script(workflow, step_name)], cwd=repo, capture_output=True, text=True,
        env={**os.environ, "TARGET": main if target == "main" else candidate, "DRY_RUN": "true",
             "CONTROL_REF": ref, "CONTROL_COMMIT": control, "GITHUB_OUTPUT": str(output)},
    )
    assert (result.returncode == 0) == allowed, result.stderr


def test_full_validator_checkouts_keep_history():
    workflow = yaml.load((ROOT / ".github/workflows/ci.yml").read_text(), Loader=yaml.BaseLoader)
    for job in ("test", "lock"):
        steps = workflow["jobs"][job]["steps"]
        checkout = next(step for step in steps if step.get("uses", "").startswith("actions/checkout@"))
        assert checkout.get("with", {}).get("fetch-depth") == "0", job
