"""Prove source admission binds the current consumer contract, not history."""

from __future__ import annotations

import copy
import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("ci_source_epoch", ROOT / "scripts/ci_source_epoch.py")
epoch = importlib.util.module_from_spec(spec)
spec.loader.exec_module(epoch)

# A main commit from the retired bundled-client interval. It carries neither
# contracts/windows-ref.txt nor the current pins, so it is no longer admitted.
LAST_BUNDLED = "64e293cf53ba9106a4a67639fd5c6b0857e6c384"


def git(*args, env=None, input=None):
    return subprocess.run(["git", *args], cwd=ROOT, env=env, input=input,
                          capture_output=True, text=True, check=True).stdout.strip()


@pytest.fixture
def config():
    return epoch.load_config((ROOT / "contracts" / "ci-source-epochs.json").read_bytes())


@pytest.fixture
def temporary_git_objects(tmp_path, monkeypatch):
    """Create synthetic commits in isolated test objects, never a checkout/ref."""
    obj = tmp_path / "objects"
    obj.mkdir()
    common = Path(git("rev-parse", "--git-common-dir"))
    if not common.is_absolute():
        common = (ROOT / common).resolve()
    monkeypatch.setenv("GIT_OBJECT_DIRECTORY", str(obj))
    monkeypatch.setenv("GIT_ALTERNATE_OBJECT_DIRECTORIES", str(common / "objects"))
    monkeypatch.setenv("GIT_INDEX_FILE", str(tmp_path / "index"))
    monkeypatch.setenv("GIT_AUTHOR_NAME", "test")
    monkeypatch.setenv("GIT_AUTHOR_EMAIL", "test@example.invalid")
    monkeypatch.setenv("GIT_COMMITTER_NAME", "test")
    monkeypatch.setenv("GIT_COMMITTER_EMAIL", "test@example.invalid")

    def commit(tree, *parents):
        args = ["commit-tree", tree]
        for parent in parents:
            args.extend(("-p", parent))
        return git(*args, input="fixture\n")

    def change_tree(source, path, content=None):
        git("read-tree", source)
        if content is None:
            git("update-index", "--force-remove", "--", path)
        else:
            blob = git("hash-object", "-w", "--stdin", input=content)
            git("update-index", "--add", "--cacheinfo", f"100644,{blob},{path}")
        return git("write-tree")

    return commit, change_tree


def test_current_main_is_admitted_with_the_committed_pins(config):
    result = epoch.resolve(git("rev-parse", "HEAD"), config)
    assert result["web_repository"] == "My-Denia/WuwaTerm"
    assert result["web_revision"] == (ROOT / "contracts" / "web-ref.txt").read_text().strip()
    assert result["web_root"] == "web"
    assert result["windows_revision"] == (ROOT / "contracts" / "windows-ref.txt").read_text().strip()
    assert result["required_jobs"][-2:] == ["API to Windows contract", "API to Telegram contract"]
    assert set(config["jobs"]["common"]) <= set(result["required_jobs"])


def test_retired_bundled_source_is_not_admitted(config):
    with pytest.raises(ValueError):
        epoch.resolve(LAST_BUNDLED, config)


def test_non_commit_and_malformed_source_are_rejected(config):
    with pytest.raises(ValueError):
        epoch.resolve("0" * 40, config)
    with pytest.raises(ValueError):
        epoch.resolve("not-a-sha", config)
    with pytest.raises(ValueError):
        epoch.resolve(git("rev-parse", "HEAD^{tree}"), config)


def test_wrong_consumer_pin_is_rejected(config, temporary_git_objects):
    commit, change_tree = temporary_git_objects
    source = commit(change_tree("HEAD", "contracts/web-ref.txt", "0" * 40 + "\n"), "HEAD")
    with pytest.raises(ValueError, match="wrong source Web pin"):
        epoch.resolve(source, config)
    source = commit(change_tree("HEAD", "contracts/windows-ref.txt", "0" * 40 + "\n"), "HEAD")
    with pytest.raises(ValueError, match="wrong source Windows pin"):
        epoch.resolve(source, config)


@pytest.mark.parametrize(("repository", "root"), [
    ("My-Denia/WuwaTerm-Web", ""),
    ("My-Denia/WuwaTerm", "web"),
])
def test_web_binding_uses_the_recorded_consumer_root(
    config, temporary_git_objects, repository, root
):
    commit, change_tree = temporary_git_objects
    revision = "f" * 40
    source = commit(change_tree("HEAD", "contracts/web-ref.txt", revision + "\n"), "HEAD")
    merged = copy.deepcopy(config)
    merged["consumers"].update(web_repository=repository, web_revision=revision)

    result = epoch.resolve(source, epoch.load_config(json.dumps(merged).encode()))

    assert result["web_repository"] == repository
    assert result["web_revision"] == revision
    assert result["web_root"] == root


@pytest.mark.parametrize("path", [
    "contracts/windows-ref.txt", "contracts/telegram-ref.txt", "tests/test_windows_contract.py",
    "tests/test_telegram_contract.py", "scripts/check_package_public_interface.py",
])
def test_missing_required_contract_file_is_rejected(config, temporary_git_objects, path):
    commit, change_tree = temporary_git_objects
    source = commit(change_tree("HEAD", path), "HEAD")
    with pytest.raises(ValueError):
        epoch.resolve(source, config)


def test_web_workspace_must_carry_the_same_commit_contract_files(config, temporary_git_objects):
    commit, change_tree = temporary_git_objects
    source = commit(change_tree("HEAD", "web/tests/contracts/backend-source.mjs"), "HEAD")
    with pytest.raises(ValueError, match="web/tests/contracts/backend-source.mjs"):
        epoch.resolve(source, config)


def test_bundled_telegram_metadata_is_rejected(config, temporary_git_objects):
    commit, change_tree = temporary_git_objects
    pyproject = git("show", "HEAD:pyproject.toml")
    source = commit(change_tree("HEAD", "pyproject.toml",
                                pyproject + '\n[tool.fixture]\n'), "HEAD")
    assert epoch.resolve(source, config)
    with_extra = pyproject.replace(
        'api = [', 'telegram = ["python-telegram-bot>=22.7,<23"]\napi = [', 1
    )
    source = commit(change_tree("HEAD", "pyproject.toml", with_extra), "HEAD")
    with pytest.raises(ValueError, match="Telegram extra"):
        epoch.resolve(source, config)


@pytest.mark.parametrize("change", ["schema", "missing_web", "missing_windows", "wrong_repo",
                                    "wrong_web_repo", "common", "windows_job", "telegram_job"])
def test_invalid_control_config_is_rejected(config, change):
    broken = copy.deepcopy(config)
    if change == "schema":
        broken["schema"] = 1
    elif change == "missing_web":
        broken["consumers"].pop("web_revision")
    elif change == "missing_windows":
        broken["consumers"].pop("windows_revision")
    elif change == "wrong_repo":
        broken["consumers"]["windows_repository"] = "other/repo"
    elif change == "wrong_web_repo":
        broken["consumers"]["web_repository"] = "other/repo"
    elif change == "common":
        broken["jobs"]["common"].remove("API to Web contract")
    elif change == "windows_job":
        broken["jobs"]["windows"] = "API to Web contract"
    elif change == "telegram_job":
        broken["jobs"]["telegram"] = "other check"
    with pytest.raises(ValueError):
        epoch.load_config(json.dumps(broken).encode())
    with pytest.raises(ValueError):
        epoch.load_config(b"not json")


def test_resolve_cli(tmp_path):
    config_path = tmp_path / "config.json"
    config_path.write_bytes((ROOT / "contracts" / "ci-source-epochs.json").read_bytes())
    command = [sys.executable, str(ROOT / "scripts/ci_source_epoch.py"), "resolve",
               git("rev-parse", "HEAD"), "--config", str(config_path)]
    good = subprocess.run(command, cwd=ROOT, capture_output=True, text=True)
    assert good.returncode == 0, good.stderr
    assert json.loads(good.stdout)["required_jobs"][-2:] == [
        "API to Windows contract", "API to Telegram contract",
    ]
    bad = subprocess.run([command[0], command[1], "resolve", "not-a-sha",
                          "--config", str(config_path)],
                         cwd=ROOT, capture_output=True, text=True)
    assert bad.returncode != 0
    assert "CI source contract resolution failed" in bad.stderr
