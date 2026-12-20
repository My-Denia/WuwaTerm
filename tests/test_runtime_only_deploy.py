"""Focused transaction tests for the explicit runtime-only deployment path."""

from __future__ import annotations

import hashlib
import json
import os
import signal
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

from _deploy_harness import (
    ALT_COMMIT,
    ALT_IMAGE as ALT_RUNTIME_IMAGE_ID,
    NEW_COMMIT,
    NEW_IMAGE as NEW_RUNTIME_IMAGE_ID,
    NEXT_COMMIT,
    OLD_COMMIT,
    OLD_IMAGE as OLD_RUNTIME_IMAGE_ID,
    deployment_db,
    make_runtime_checkout,
    run_locked_script,
    run_script,
    snapshot_database as _snapshot_database,
    snapshot_dual_db as _snapshot_dual_db,
    snapshot_file as _snapshot_file,
    wait_for_barrier,
    write_daemon as _write_runtime_fake_docker,
)
from scripts.deployment_manifest import (
    build_manifest,
    publish_commit_pointer,
    write_manifest,
)

__all__ = ["OLD_RUNTIME_IMAGE_ID", "_write_runtime_fake_docker"]


@pytest.fixture()
def runtime_harness(tmp_path):
    return make_runtime_checkout(tmp_path)


def _run_runtime(root: Path, env: dict[str, str], *, recover: bool = False):
    return run_script(root, env, "--recover-runtime" if recover else "--runtime-only")


def _run_full(root: Path, env: dict[str, str]):
    return run_script(root, env)


def _spawn_runtime(root: Path, env: dict[str, str]) -> subprocess.Popen[str]:
    return subprocess.Popen(
        ["sh", str(root / "deploy" / "vps-update.sh"), "--runtime-only"],
        cwd=root,
        env=env,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )


def _wait_recover_unlocked(root: Path, env: dict[str, str], *, timeout: float = 15.0):
    deadline = time.monotonic() + timeout
    while True:
        result = _run_runtime(root, env, recover=True)
        if result.returncode != 75:
            return result
        if time.monotonic() >= deadline:
            pytest.fail("orphaned child did not release lock")
        time.sleep(0.05)


def _cleanup_barrier_process(
    proc: subprocess.Popen[str],
    release_file: Path | None = None,
    child_pid_file: Path | None = None,
    *,
    kill_child: bool = False,
) -> None:
    if release_file is not None:
        release_file.write_text("release\n", encoding="ascii")
    if proc.poll() is None:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        proc.wait(timeout=10)
    if child_pid_file is not None and child_pid_file.exists():
        try:
            child_pid = int(child_pid_file.read_text(encoding="ascii"))
        except ValueError:
            return
        if kill_child:
            try:
                os.kill(child_pid, signal.SIGKILL)
            except (ProcessLookupError, OSError):
                pass
            return
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            try:
                os.kill(child_pid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.05)
        else:
            try:
                os.killpg(child_pid, signal.SIGKILL)
            except ProcessLookupError:
                pass


def _publish_runtime_binding(
    root: Path, *, commit: str, image_id: str, backup_path: str = "none"
) -> None:
    manifest = build_manifest(
        source_commit=commit,
        image_ref=f"wuwaterm-runtime:{commit}",
        image_id=image_id,
        image_digest=image_id,
        image_revision=commit,
        db_path=root / "data" / "terms.db",
        db_display_path="data/terms.db",
        backup_path=backup_path,
        deployment_utc="2026-01-01T00:00:00Z",
    )
    write_manifest(root / ".deployments" / f"{commit}.json", manifest)
    publish_commit_pointer(root / ".deploy_commit", commit)
    (root / "api-image").write_text(f"{image_id}\n", encoding="ascii")
    (root / "api-ref").write_text(f"wuwaterm-runtime:{commit}\n", encoding="ascii")
    (root / "api-running").write_text("true\n", encoding="ascii")


@pytest.mark.parametrize("lock_mode", ["available", "inherited", "contended"])
def test_runtime_helper_acquires_real_lock_before_admission(tmp_path, lock_mode):
    import fcntl

    root = tmp_path / "root"
    lock = root / ".deployments" / ".deployment.lock"
    lock.parent.mkdir(parents=True)
    code = r'''
import os, pathlib, sys
import scripts.runtime_update as runtime
root=pathlib.Path(sys.argv[1]); inherited=int(sys.argv[2])
runtime.ROOT=root
fd=inherited if inherited>=0 else os.open(root/'.deployments/.deployment.lock',os.O_RDWR)
if fd!=9: os.dup2(fd,9)
runtime._new_deployment=lambda: (print('admitted') or 0)
raise SystemExit(runtime.main(['--runtime-only']))
'''
    with lock.open("a+") as held:
        if lock_mode != "available":
            fcntl.flock(held.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        inherited = held.fileno() if lock_mode == "inherited" else -1
        result = subprocess.run(
            [sys.executable, "-c", code, str(root), str(inherited)],
            pass_fds=(held.fileno(),) if inherited >= 0 else (),
            capture_output=True, text=True, timeout=10, check=False,
        )
    if lock_mode == "contended":
        assert result.returncode != 0
        assert "admitted" not in result.stdout
        assert "deployment admission" in result.stderr
        assert "lock" in result.stderr
    else:
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == "admitted"


@pytest.mark.parametrize("lock_kind", ["current", "foreign", "replaced"])
def test_runtime_entry_validates_and_preserves_inherited_lock(runtime_harness, lock_kind):
    root, env, _old_hash, _new_hash = runtime_harness
    before = _snapshot_database(root)
    code = r'''
import fcntl, os, pathlib, subprocess, sys
root=pathlib.Path(sys.argv[1]); kind=sys.argv[2]
lock=root/'.deployments/.deployment.lock'
if kind=='foreign':
    lock=root.parent/'foreign/.deployments/.deployment.lock'
    lock.parent.mkdir(parents=True)
fd=os.open(lock,os.O_RDWR|os.O_CREAT|os.O_APPEND,0o600)
if fd!=9:
    os.dup2(fd,9);os.close(fd)
fcntl.flock(9,fcntl.LOCK_EX|fcntl.LOCK_NB)
if kind=='replaced':
    lock.unlink();lock.touch()
try:
    result=subprocess.run(['sh',str(root/'deploy/vps-update.sh'),'--runtime-only'],
                          pass_fds=(9,),capture_output=True,text=True,timeout=30)
    print(result.stdout,end='');print(result.stderr,end='',file=sys.stderr)
    raise SystemExit(result.returncode)
finally: os.close(9)
'''
    result = subprocess.run(
        [sys.executable, "-c", code, str(root), lock_kind],
        env=env, capture_output=True, text=True, timeout=40, check=False,
    )
    assert _snapshot_database(root) == before
    if lock_kind == "current":
        assert result.returncode == 0, result.stderr
        assert (root / ".deploy_commit").read_text().strip() == NEW_COMMIT
    else:
        assert result.returncode != 0
        assert not (root / "docker.log").exists()
        assert (root / ".deploy_commit").read_text().strip() == OLD_COMMIT


@pytest.mark.parametrize("journal_case", ["active", "unresolved", "malformed", "symlink"])
def test_full_mode_refuses_runtime_journal_before_docker(runtime_harness, journal_case):
    root, env, old_hash, _new_hash = runtime_harness
    journal = root / ".deployments" / ".runtime-transaction.json"
    if journal_case in ("active", "unresolved"):
        journal.write_text(json.dumps({"status": journal_case}) + "\n", encoding="ascii")
    elif journal_case == "malformed":
        journal.write_text("[]\n", encoding="ascii")
    else:
        target = root / "foreign-journal.json"
        target.write_text("{}\n", encoding="ascii")
        journal.symlink_to(target)
    before = _snapshot_database(root)
    result = _run_full(root, env)
    assert result.returncode != 0 and "refusing full deployment" in result.stderr
    assert _snapshot_database(root) == before and not (root / "docker.log").exists()
    assert hashlib.sha256((root / "data" / "terms.db").read_bytes()).hexdigest() == old_hash


def test_deployment_lock_and_metadata_symlink_rejected_before_docker(runtime_harness):
    root, env, _oh, _nh = runtime_harness
    before = _snapshot_database(root)
    (root / ".deployments" / ".deployment.lock").symlink_to(root / "data" / "terms.db")
    assert _run_runtime(root, env).returncode != 0
    assert _snapshot_database(root) == before and not (root / "docker.log").exists()

    (root / ".deployments" / ".deployment.lock").unlink()
    (root / ".deployments").rename(root / "real-deployments")
    ext = root / "external-deployments"
    ext.mkdir()
    (root / ".deployments").symlink_to(ext, target_is_directory=True)
    assert _run_runtime(root, env).returncode != 0
    assert _snapshot_database(root) == before and not (root / "docker.log").exists() and not (ext / ".deployment.lock").exists()


def test_runtime_only_success_has_no_data_commands_or_db_writes(runtime_harness):
    root, env, old_hash, _new_hash = runtime_harness
    before = _snapshot_database(root)

    result = _run_runtime(root, env)

    assert result.returncode == 0, result.stdout + result.stderr
    assert hashlib.sha256((root / "data" / "terms.db").read_bytes()).hexdigest() == old_hash
    assert _snapshot_database(root) == before
    actions = (root / "actions.log").read_text(encoding="utf-8")
    for forbidden in ("refresh-data", "build-db", "verify-db", "durable-replace", "terms.db.backup"):
        assert forbidden not in actions
    assert (root / ".deploy_commit").read_text(encoding="ascii") == f"{NEW_COMMIT}\n"
    manifest = json.loads(
        (root / ".deployments" / f"{NEW_COMMIT}.json").read_text(encoding="utf-8")
    )
    assert manifest["backup_path"] == "none"
    assert (root / "api-running").read_text(encoding="ascii").strip() == "true"


def test_runtime_only_prebuilt_image_skips_build_and_pulls_when_missing(runtime_harness):
    root, env, old_hash, _new_hash = runtime_harness
    env["RUNTIME_FAKE_PREBUILT_MISSING"] = "1"
    before = _snapshot_database(root)
    image_ref = f"ghcr.io/my-denia/wuwaterm:{NEW_COMMIT}"

    result = run_script(root, env, "--runtime-only", "--prebuilt-image", image_ref)

    assert result.returncode == 0, result.stdout + result.stderr
    assert hashlib.sha256((root / "data" / "terms.db").read_bytes()).hexdigest() == old_hash
    assert _snapshot_database(root) == before
    actions = (root / "actions.log").read_text(encoding="utf-8")
    assert " build wuwaterm-api" not in actions
    assert f"pull {image_ref}" in actions
    assert f"image tag {NEW_RUNTIME_IMAGE_ID} wuwaterm-runtime:{NEW_COMMIT}" in actions
    assert "_wuwaterm_text_kernel" in actions
    assert f"run --rm --entrypoint python {NEW_RUNTIME_IMAGE_ID}" in actions
    assert (root / ".deploy_commit").read_text(encoding="ascii") == f"{NEW_COMMIT}\n"
    manifest = json.loads(
        (root / ".deployments" / f"{NEW_COMMIT}.json").read_text(encoding="utf-8")
    )
    assert manifest["image"]["ref"] == f"wuwaterm-runtime:{NEW_COMMIT}"
    assert manifest["image"]["id"] == NEW_RUNTIME_IMAGE_ID
    assert (root / "api-running").read_text(encoding="ascii").strip() == "true"


def test_runtime_only_prebuilt_image_revision_mismatch_refused_before_activation(runtime_harness):
    root, env, _old_hash, _new_hash = runtime_harness
    before = _snapshot_database(root)
    serving = {p: _snapshot_file(root / p) for p in ("api-image", "api-ref", "api-running")}
    image_ref = f"ghcr.io/my-denia/wuwaterm:{ALT_COMMIT}"

    result = run_script(root, env, "--runtime-only", "--prebuilt-image", image_ref)

    assert result.returncode != 0
    assert "image_revision_mismatch" in result.stderr
    actions = (root / "actions.log").read_text(encoding="utf-8")
    assert " build wuwaterm-api" not in actions
    assert " stop wuwaterm-api" not in actions
    assert " up -d " not in actions
    assert {p: _snapshot_file(root / p) for p in serving} == serving
    assert _snapshot_database(root) == before
    assert (root / ".deploy_commit").read_text(encoding="ascii") == f"{OLD_COMMIT}\n"
    journal = json.loads((root / ".deployments/.runtime-transaction.json").read_text())
    assert journal["status"] == "rolled_back"


def test_runtime_only_prebuilt_image_stale_cached_tag_pulls_current(runtime_harness):
    root, env, old_hash, _new_hash = runtime_harness
    env["RUNTIME_FAKE_PREBUILT_STALE"] = "1"
    before = _snapshot_database(root)
    image_ref = "ghcr.io/my-denia/wuwaterm:0.22"

    result = run_script(root, env, "--runtime-only", "--prebuilt-image", image_ref)

    assert result.returncode == 0, result.stdout + result.stderr
    assert hashlib.sha256((root / "data" / "terms.db").read_bytes()).hexdigest() == old_hash
    assert _snapshot_database(root) == before
    actions = (root / "actions.log").read_text(encoding="utf-8")
    assert f"pull {image_ref}" in actions
    assert " build wuwaterm-api" not in actions
    assert f"run --rm --entrypoint python {NEW_RUNTIME_IMAGE_ID}" in actions
    assert (root / ".deploy_commit").read_text(encoding="ascii") == f"{NEW_COMMIT}\n"
    manifest = json.loads(
        (root / ".deployments" / f"{NEW_COMMIT}.json").read_text(encoding="utf-8")
    )
    assert manifest["image"]["id"] == NEW_RUNTIME_IMAGE_ID


def test_runtime_only_prebuilt_image_conflicting_target_manifest_leaves_canonical_tag(runtime_harness):
    root, env, _old_hash, _new_hash = runtime_harness
    env["FAKE_POINTER_DURABILITY_FAILURE"] = "1"
    assert _run_runtime(root, env).returncode != 0
    env.pop("FAKE_POINTER_DURABILITY_FAILURE")
    journal = json.loads((root / ".deployments/.runtime-transaction.json").read_text())
    assert journal["status"] == "rolled_back"
    target_manifest = json.loads((root / ".deployments" / f"{NEW_COMMIT}.json").read_text(encoding="utf-8"))
    assert target_manifest["image"]["id"] == NEW_RUNTIME_IMAGE_ID
    before_db = _snapshot_database(root)
    serving = {p: _snapshot_file(root / p) for p in ("api-image", "api-ref", "api-running")}
    canonical_tag = root / f"tag-wuwaterm-runtime:{NEW_COMMIT}"
    before_tag = _snapshot_file(canonical_tag)
    conflicting_id = "sha256:" + "4" * 64
    env.update(
        RUNTIME_FAKE_PREBUILT_IMAGE_ID=conflicting_id,
        RUNTIME_FAKE_PREBUILT_REVISION=NEW_COMMIT,
    )

    result = run_script(
        root, env, "--runtime-only", "--prebuilt-image", f"ghcr.io/my-denia/wuwaterm:{NEW_COMMIT}"
    )

    assert result.returncode != 0
    assert "manifest_binding_mismatch" in result.stderr
    assert _snapshot_file(canonical_tag) == before_tag
    actions = (root / "actions.log").read_text(encoding="utf-8")
    assert f"image tag {conflicting_id} wuwaterm-runtime:{NEW_COMMIT}" not in actions
    assert {p: _snapshot_file(root / p) for p in serving} == serving
    assert _snapshot_database(root) == before_db
    assert (root / ".deploy_commit").read_text(encoding="ascii") == f"{OLD_COMMIT}\n"


def test_runtime_only_builds_cached_runtime_target_when_missing(runtime_harness):
    root, env, _old_hash, _new_hash = runtime_harness
    env["RUNTIME_FAKE_TARGET_IMAGE_MISSING"] = "1"
    before = _snapshot_database(root)

    result = _run_runtime(root, env)

    assert result.returncode == 0, result.stdout + result.stderr
    assert _snapshot_database(root) == before
    actions = (root / "actions.log").read_text(encoding="utf-8")
    assert " build wuwaterm-api" in actions
    assert "wuwaterm-builder" not in actions
    assert (root / "target-image-created").exists()


def test_review_unmanifested_target_tag_is_rebuilt(runtime_harness):
    root, env, _old_hash, _new_hash = runtime_harness
    before = _snapshot_database(root)
    # The fake daemon reports an existing tag with the expected revision label,
    # but there is deliberately no immutable manifest binding it to a build.
    result = _run_runtime(root, env)
    assert result.returncode == 0, result.stderr
    assert " build wuwaterm-api" in (root / "actions.log").read_text()
    assert _snapshot_database(root) == before


@pytest.mark.parametrize("failure", ["TAG", "BUILD", "LABEL"])
def test_review_pre_activation_failure_preserves_old_services_and_retries(runtime_harness, failure):
    root, env, _old_hash, _new_hash = runtime_harness
    env["RUNTIME_FAKE_TARGET_IMAGE_MISSING"] = "1"
    env[f"RUNTIME_FAKE_{failure}_FAIL"] = "1"
    before = _snapshot_database(root)
    serving = {p: _snapshot_file(root / p) for p in ("api-image", "api-ref", "api-running")}
    failed = _run_runtime(root, env)
    assert failed.returncode != 0
    actions = (root / "actions.log").read_text()
    assert " stop wuwaterm-api" not in actions
    assert " up -d " not in actions
    assert {p: _snapshot_file(root / p) for p in serving} == serving
    assert _snapshot_database(root) == before
    journal = json.loads((root / ".deployments/.runtime-transaction.json").read_text())
    assert journal["status"] == "rolled_back"
    env.pop(f"RUNTIME_FAKE_{failure}_FAIL")
    retried = _run_runtime(root, env)
    assert retried.returncode == 0, retried.stderr
    assert _snapshot_database(root) == before


def test_review_pre_activation_database_drift_still_quiesces(runtime_harness):
    root, env, _old_hash, _new_hash = runtime_harness
    env.update(RUNTIME_FAKE_TARGET_IMAGE_MISSING="1", RUNTIME_FAKE_BUILD_FAIL="1",
               RUNTIME_FAKE_BUILD_CHANGE_DB="1")
    before = (root / "data/terms.db").read_bytes()
    result = _run_runtime(root, env)
    assert result.returncode != 0
    assert (root / "data/terms.db").read_bytes() == before + b"external-build-change"
    assert (root / "api-running").read_text().strip() == "false"
    journal = json.loads((root / ".deployments/.runtime-transaction.json").read_text())
    assert journal["status"] == "unresolved"


def test_review_closed_rollback_cannot_stop_later_full_deployment(runtime_harness):
    root, env, _old_hash, _new_hash = runtime_harness
    env["RUNTIME_FAKE_START"] = "api"
    assert _run_runtime(root, env).returncode != 0
    env.pop("RUNTIME_FAKE_START")
    journal_path = root / ".deployments/.runtime-transaction.json"
    assert json.loads(journal_path.read_text())["status"] == "rolled_back"
    # Simulate a subsequent authorized full deployment at the same source SHA.
    with sqlite3.connect(root / "data/terms.db") as connection:
        connection.execute("UPDATE terms SET priority = priority + 1")
    _publish_runtime_binding(
        root,
        commit=NEW_COMMIT,
        image_id=NEW_RUNTIME_IMAGE_ID,
        backup_path="full-deployment-fixture",
    )
    db_before = _snapshot_database(root)
    journal_before = journal_path.read_bytes()
    log_before = (root / "docker.log").read_bytes()
    result = _run_runtime(root, env, recover=True)
    assert result.returncode != 0
    assert "no_recovery_needed" in result.stderr
    assert (root / "docker.log").read_bytes() == log_before
    assert journal_path.read_bytes() == journal_before
    assert _snapshot_database(root) == db_before
    assert (root / "api-running").read_text().strip() == "true"


@pytest.mark.parametrize("entry", ["snapshot", "shell"])
def test_review_database_parent_symlink_is_rejected_before_open(runtime_harness, monkeypatch, entry):
    import scripts.runtime_update as runtime_update

    root, env, _old_hash, _new_hash = runtime_harness
    outside = root.parent / "outside-data"
    (root / "data").rename(outside)
    (root / "data").symlink_to(outside, target_is_directory=True)
    before = _snapshot_file(outside / "terms.db")
    if entry == "snapshot":
        monkeypatch.setattr(runtime_update, "ROOT", root)
        with pytest.raises(runtime_update.RuntimeUpdateError):
            runtime_update._database_snapshot()
    else:
        result = _run_runtime(root, env)
        assert result.returncode != 0
        assert not (root / "docker.log").exists()
    assert _snapshot_file(outside / "terms.db") == before


@pytest.mark.parametrize("case", [
    "extra_arg", "database_sidecar", "dangling_journal", "FAKE_GIT_DIRTY", "FAKE_GIT_HEAD_MISMATCH", "malformed_recover",
])
def test_runtime_only_preflight_refuses_before_docker(runtime_harness, case):
    root, env, old_hash, _nh = runtime_harness
    before = _snapshot_database(root)
    if case == "extra_arg":
        result = subprocess.run(
            ["sh", str(root / "deploy" / "vps-update.sh"), "--runtime-only", "extra"],
            cwd=root, env=env, text=True, capture_output=True, timeout=30, check=False,
        )
        assert result.returncode != 0 and ("unknown" in result.stderr or "argument" in result.stderr)
    elif case == "database_sidecar":
        sidecar = root / "data" / "terms.db-wal"
        sidecar.write_bytes(b"sqlite sidecar fixture")
        before = _snapshot_database(root)
        result = _run_runtime(root, env)
        assert result.returncode != 0 and "database_sidecar" in result.stderr and sidecar.read_bytes() == b"sqlite sidecar fixture"
    elif case == "dangling_journal":
        journal = root / ".deployments" / ".runtime-transaction.json"
        journal.symlink_to(root / "uncreated-journal.json")
        result = _run_runtime(root, env)
        assert result.returncode != 0 and "invalid_journal" in result.stderr and journal.is_symlink()
    elif case == "malformed_recover":
        (root / ".deployments" / ".runtime-transaction.json").write_text('{"mode":"runtime-only"}\n', encoding="ascii")
        result = _run_runtime(root, env, recover=True)
        assert result.returncode != 0 and "invalid_journal" in result.stderr and "Traceback" not in result.stderr
    else:
        env[case] = "1"
        result = _run_runtime(root, env)
        assert result.returncode != 0
    assert _snapshot_database(root) == before and not (root / "docker.log").exists()
    assert hashlib.sha256((root / "data" / "terms.db").read_bytes()).hexdigest() == old_hash
    assert (root / ".deploy_commit").read_text(encoding="ascii") == f"{OLD_COMMIT}\n"


def _assert_old_runtime(root: Path, before: dict, *, api_running: str | None = None) -> None:
    assert _snapshot_database(root) == before
    assert (root / ".deploy_commit").read_text(encoding="ascii") == f"{OLD_COMMIT}\n"
    assert (root / "api-image").read_text(encoding="ascii").strip() == OLD_RUNTIME_IMAGE_ID
    if api_running is not None:
        assert (root / "api-running").read_text(encoding="ascii").strip() == api_running


def test_runtime_only_same_commit_retry_is_idempotent(runtime_harness):
    root, env, _old_hash, _new_hash = runtime_harness
    assert _run_runtime(root, env).returncode == 0
    before_actions = (root / "actions.log").read_text(encoding="utf-8")
    before_db = _snapshot_database(root)
    second = _run_runtime(root, env)
    assert second.returncode == 0, second.stdout + second.stderr
    assert _snapshot_database(root) == before_db
    after_actions = (root / "actions.log").read_text(encoding="utf-8")
    assert after_actions.count(" stop ") == before_actions.count(" stop ")
    assert after_actions.count(" build ") == before_actions.count(" build ")
    assert (root / ".deploy_commit").read_text(encoding="ascii") == f"{NEW_COMMIT}\n"


@pytest.mark.parametrize(("extra_env", "check"), [
    ({"RUNTIME_FAKE_STOP": "api"}, "no_replace"),
    ({"RUNTIME_FAKE_START": "api"}, "partial_start"),
    ({"RUNTIME_FAKE_READINESS_FAIL": "1"}, "plain"),
    ({"FAKE_POINTER_DURABILITY_FAILURE": "1"}, "pointer"),
])
def test_runtime_only_failure_rolls_back_without_db_change(runtime_harness, extra_env, check):
    root, env, _old_hash, _new_hash = runtime_harness
    env.update(extra_env)
    before = _snapshot_database(root)
    assert _run_runtime(root, env).returncode != 0
    _assert_old_runtime(
        root, before,
        api_running="true" if check == "partial_start" else None,
    )
    if check == "no_replace":
        assert "durable-replace" not in (root / "actions.log").read_text(encoding="utf-8")
    elif check == "pointer":
        assert (root / ".deployments" / f"{NEW_COMMIT}.json").exists()


@pytest.mark.parametrize(("extra_env", "min_stops", "check_quiesced"), [
    ({"RUNTIME_FAKE_READINESS_FAIL": "1", "RUNTIME_FAKE_ROLLBACK_START": "api"}, 2, True),
    ({"RUNTIME_FAKE_READINESS_FAIL": "1", "RUNTIME_FAKE_ROLLBACK_STOP": "1"}, 3, False),
    ({"FAKE_POINTER_DURABILITY_FAILURE": "1", "RUNTIME_FAKE_ROLLBACK_READINESS_FAIL": "1"}, 0, True),
])
def test_runtime_only_rollback_failure_quiesces_and_stays_unresolved(runtime_harness, extra_env, min_stops, check_quiesced):
    root, env, _old_hash, _new_hash = runtime_harness
    env.update(extra_env)
    before = _snapshot_database(root)
    assert _run_runtime(root, env).returncode != 0
    assert _snapshot_database(root) == before
    assert json.loads((root / ".deployments" / ".runtime-transaction.json").read_text(encoding="ascii"))["status"] == "unresolved"
    if check_quiesced:
        assert (root / "api-running").read_text(encoding="ascii").strip() == "false"
    if min_stops:
        assert sum(" stop wuwaterm-api" in line for line in (root / "actions.log").read_text(encoding="utf-8").splitlines()) >= min_stops


def test_runtime_only_sigterm_leaves_recoverable_journal(runtime_harness):
    root, env, _old_hash, _new_hash = runtime_harness
    env.update({"RUNTIME_FAKE_BLOCK_PHASE": "start", "RUNTIME_FAKE_BLOCK_FILE": str(root / "start-ready"), "RUNTIME_FAKE_RELEASE_FILE": str(root / "start-release")})
    before = _snapshot_database(root)
    process = _spawn_runtime(root, env)
    try:
        wait_for_barrier(root / "start-ready", process, "start barrier", timeout=10.0)
        os.killpg(process.pid, signal.SIGTERM)
        (root / "start-release").write_text("release\n", encoding="ascii")
        returncode = process.wait(timeout=20)
        stdout, stderr = process.communicate()
    finally:
        _cleanup_barrier_process(process, root / "start-release")
    assert returncode != 0, stdout + stderr
    assert _snapshot_database(root) == before and (root / ".deploy_commit").read_text(encoding="ascii") == f"{OLD_COMMIT}\n"
    assert (root / ".deployments" / ".runtime-transaction.json").exists()


def test_runtime_only_recovery_does_not_require_fresh_main(runtime_harness):
    root, env, _old_hash, _new_hash = runtime_harness
    env.update({"RUNTIME_FAKE_START": "api", "RUNTIME_FAKE_ROLLBACK_READINESS_FAIL": "1"})
    before = _snapshot_database(root)
    assert _run_runtime(root, env).returncode != 0
    assert json.loads((root / ".deployments/.runtime-transaction.json").read_text())["status"] == "unresolved"
    env.update({"FAKE_GIT_REMOTE_UNREACHABLE": "1", "RUNTIME_FAKE_START": ""})
    env.pop("RUNTIME_FAKE_ROLLBACK_READINESS_FAIL")
    recovered = _run_runtime(root, env, recover=True)
    assert recovered.returncode == 0, recovered.stdout + recovered.stderr
    _assert_old_runtime(root, before)


def test_runtime_only_recovery_failure_attempts_final_quiesce(runtime_harness):
    root, env, _old_hash, _new_hash = runtime_harness
    env.update({"RUNTIME_FAKE_READINESS_FAIL": "1", "RUNTIME_FAKE_ROLLBACK_STOP": "1"})
    before = _snapshot_database(root)
    assert _run_runtime(root, env).returncode != 0
    stops_before = sum(" stop wuwaterm-api" in line for line in (root / "actions.log").read_text(encoding="utf-8").splitlines())
    assert _run_runtime(root, env, recover=True).returncode != 0
    assert _snapshot_database(root) == before
    assert json.loads((root / ".deployments" / ".runtime-transaction.json").read_text(encoding="ascii"))["status"] == "unresolved"
    stops_after = sum(" stop wuwaterm-api" in line for line in (root / "actions.log").read_text(encoding="utf-8").splitlines())
    assert stops_after >= stops_before + 2


def test_runtime_only_recovery_then_same_commit_retry_reuses_immutable_manifest(runtime_harness):
    root, env, _old_hash, _new_hash = runtime_harness
    env.update({"FAKE_POINTER_DURABILITY_FAILURE": "1", "RUNTIME_FAKE_ROLLBACK_READINESS_FAIL": "1"})
    assert _run_runtime(root, env).returncode != 0
    assert json.loads((root / ".deployments/.runtime-transaction.json").read_text())["status"] == "unresolved"
    target_manifest = root / ".deployments" / f"{NEW_COMMIT}.json"
    before_manifest = target_manifest.read_bytes()
    env.pop("RUNTIME_FAKE_ROLLBACK_READINESS_FAIL")
    assert _run_runtime(root, env, recover=True).returncode == 0
    env.pop("FAKE_POINTER_DURABILITY_FAILURE")
    builds_before = (root / "actions.log").read_text(encoding="utf-8").count(" build ")
    assert _run_runtime(root, env).returncode == 0
    assert target_manifest.read_bytes() == before_manifest and (root / ".deploy_commit").read_text(encoding="ascii") == f"{NEW_COMMIT}\n"
    assert (root / "actions.log").read_text(encoding="utf-8").count(" build ") == builds_before


def test_runtime_only_ignores_stale_rolled_back_journal_after_new_binding(runtime_harness):
    root, env, _old_hash, _new_hash = runtime_harness
    env.update({"FAKE_POINTER_DURABILITY_FAILURE": "1", "RUNTIME_FAKE_ROLLBACK_READINESS_FAIL": "1"})
    assert _run_runtime(root, env).returncode != 0
    assert json.loads((root / ".deployments/.runtime-transaction.json").read_text())["status"] == "unresolved"
    env.pop("RUNTIME_FAKE_ROLLBACK_READINESS_FAIL")
    assert _run_runtime(root, env, recover=True).returncode == 0
    _publish_runtime_binding(root, commit=ALT_COMMIT, image_id=ALT_RUNTIME_IMAGE_ID)
    env.pop("FAKE_POINTER_DURABILITY_FAILURE")
    env.update({"RUNTIME_FAKE_HEAD_COMMIT": NEXT_COMMIT, "RUNTIME_FAKE_REMOTE_COMMIT": NEXT_COMMIT})
    assert _run_runtime(root, env).returncode == 0
    assert (root / ".deploy_commit").read_text(encoding="ascii") == f"{NEXT_COMMIT}\n"


def test_runtime_only_lock_blocks_a_second_transaction(runtime_harness):
    root, env, _old_hash, _new_hash = runtime_harness
    env["RUNTIME_FAKE_BLOCK_PHASE"] = "start"
    env["RUNTIME_FAKE_BLOCK_FILE"] = str(root / "start-ready")
    env["RUNTIME_FAKE_RELEASE_FILE"] = str(root / "start-release")
    env["RUNTIME_FAKE_DONE_FILE"] = str(root / "start-done")
    first = _spawn_runtime(root, env)
    try:
        wait_for_barrier(root / "start-ready", first, "start barrier", timeout=10.0)
        before = (root / "actions.log").read_text(encoding="utf-8")
        second = _run_runtime(root, env)
        assert second.returncode != 0
        assert "already in progress" in second.stderr
        # The interpreter version probe and the read-only precheck are all
        # the refused second process may run.
        assert (root / "actions.log").read_text(encoding="utf-8") == (
            before
            + "python3 -c import sys; raise SystemExit(sys.version_info < (3, 11))\n"
            + "python3 -B scripts/deployment_admission.py legacy-precheck\n"
        )
        (root / "start-release").write_text("release\n", encoding="ascii")
        first_returncode = first.wait(timeout=30)
        stdout, stderr = first.communicate()
    finally:
        _cleanup_barrier_process(first, root / "start-release")
    assert first_returncode == 0, stdout + stderr
    assert (root / "start-done").exists()


def test_runtime_only_sigkill_child_keeps_lock_until_explicit_release(runtime_harness):
    root, env, _old_hash, _new_hash = runtime_harness
    env["RUNTIME_FAKE_BLOCK_PHASE"] = "start"
    env["RUNTIME_FAKE_BLOCK_FILE"] = str(root / "sigkill-ready")
    env["RUNTIME_FAKE_RELEASE_FILE"] = str(root / "sigkill-release")
    env["RUNTIME_FAKE_DONE_FILE"] = str(root / "sigkill-done")
    env["RUNTIME_FAKE_CHILD_PID_FILE"] = str(root / "sigkill-child-pid")
    process = _spawn_runtime(root, env)
    try:
        wait_for_barrier(root / "sigkill-ready", process, "SIGKILL barrier", timeout=10.0)
        os.kill(process.pid, signal.SIGKILL)
        process.wait(timeout=10)
        blocked = _run_runtime(root, env, recover=True)
        assert blocked.returncode != 0
        assert "already in progress" in blocked.stderr
        (root / "sigkill-release").write_text("release\n", encoding="ascii")
        deadline = time.monotonic() + 15
        while not (root / "sigkill-done").exists():
            if time.monotonic() >= deadline:
                pytest.fail("orphaned Docker child did not release")
            time.sleep(0.05)
        recovered = _wait_recover_unlocked(root, env)
    finally:
        _cleanup_barrier_process(
            process, root / "sigkill-release", root / "sigkill-child-pid", kill_child=True
        )
    assert recovered.returncode == 0, recovered.stdout + recovered.stderr
    assert (root / ".deploy_commit").read_text(encoding="ascii") == f"{OLD_COMMIT}\n"


def test_runtime_only_recovery_rebuilds_alias_after_sigkill_during_tag(runtime_harness):
    root, env, _old_hash, _new_hash = runtime_harness
    env["RUNTIME_FAKE_ROLLBACK_ALIAS_MISSING"] = "1"
    env["RUNTIME_FAKE_BLOCK_PHASE"] = "tag"
    env["RUNTIME_FAKE_BLOCK_FILE"] = str(root / "tag-ready")
    env["RUNTIME_FAKE_RELEASE_FILE"] = str(root / "tag-release")
    env["RUNTIME_FAKE_CHILD_PID_FILE"] = str(root / "tag-child-pid")
    process = _spawn_runtime(root, env)
    try:
        wait_for_barrier(root / "tag-ready", process, "tag barrier", timeout=10.0)
        child_pid = int((root / "tag-child-pid").read_text(encoding="ascii"))
        os.killpg(child_pid, signal.SIGKILL)
        os.killpg(process.pid, signal.SIGKILL)
        process.wait(timeout=10)
        journal = json.loads(
            (root / ".deployments" / ".runtime-transaction.json").read_text(encoding="ascii")
        )
        assert journal["phase"] == "rollback_tag"
        assert not (root / "rollback-tag-created").exists()
        env["RUNTIME_FAKE_BLOCK_PHASE"] = ""
        recovered = _run_runtime(root, env, recover=True)
    finally:
        _cleanup_barrier_process(process)
    assert recovered.returncode == 0, recovered.stdout + recovered.stderr
    assert (root / "rollback-tag-created").exists()
    assert (root / ".deploy_commit").read_text(encoding="ascii") == f"{OLD_COMMIT}\n"


def test_runtime_only_recovery_quiesces_after_external_db_change(runtime_harness):
    root, env, _old_hash, _new_hash = runtime_harness
    env["RUNTIME_FAKE_BLOCK_PHASE"] = "start"
    env["RUNTIME_FAKE_BLOCK_FILE"] = str(root / "db-ready")
    env["RUNTIME_FAKE_RELEASE_FILE"] = str(root / "db-release")
    env["RUNTIME_FAKE_DONE_FILE"] = str(root / "db-done")
    env["RUNTIME_FAKE_CHILD_PID_FILE"] = str(root / "db-child-pid")
    changed_snapshot = None
    process = _spawn_runtime(root, env)
    try:
        wait_for_barrier(root / "db-ready", process, "DB-change barrier", timeout=10.0)
        os.killpg(process.pid, signal.SIGKILL)
        process.wait(timeout=10)
        with sqlite3.connect(root / "data" / "terms.db") as connection:
            connection.execute(
                "UPDATE metadata SET value = ? WHERE key = ?",
                ("externally-changed", "source_commit"),
            )
            connection.commit()
        changed_snapshot = _snapshot_database(root)
        blocked = _run_runtime(root, env, recover=True)
        assert blocked.returncode == 75
        (root / "db-release").write_text("release\n", encoding="ascii")
        env["RUNTIME_FAKE_BLOCK_PHASE"] = ""
        recovery = _wait_recover_unlocked(root, env, timeout=20.0)
    finally:
        _cleanup_barrier_process(process, root / "db-release", root / "db-child-pid")
    assert recovery.returncode != 0
    assert changed_snapshot is not None
    assert _snapshot_database(root) == changed_snapshot
    journal = json.loads(
        (root / ".deployments" / ".runtime-transaction.json").read_text(encoding="ascii")
    )
    assert journal["status"] == "unresolved"
    assert (root / "api-running").read_text(encoding="ascii").strip() == "false"


def test_runtime_only_refuses_when_the_api_is_not_running(runtime_harness):
    root, env, old_hash, _nh = runtime_harness
    (root / "api-running").write_text("false\n", encoding="ascii")
    result = _run_runtime(root, env)
    assert result.returncode == 1 and "service_not_running" in result.stderr
    assert hashlib.sha256((root / "data" / "terms.db").read_bytes()).hexdigest() == old_hash


@pytest.mark.parametrize("status", ["committed", "rolled_back", "unresolved_running_bot"])
def test_v019_runtime_journal_with_old_bot_keys_is_accepted_read_only(runtime_harness, status):
    root, env, _oh, _nh = runtime_harness
    db = root / "data" / "terms.db"
    info = db.stat()
    commit = OLD_COMMIT if status == "committed" else NEW_COMMIT
    target_image_id = OLD_RUNTIME_IMAGE_ID if status == "committed" else NEW_RUNTIME_IMAGE_ID
    txn = f"{commit[:12]}-77"
    (root / ".deployments" / ".runtime-transaction.json").write_text(json.dumps({
        "schema_version": 1, "mode": "runtime-only",
        "status": "unresolved" if status == "unresolved_running_bot" else status,
        "phase": "committed" if status == "committed" else "stopping",
        "transaction_id": txn, "source_commit": commit,
        "target_image_ref": f"wuwaterm-runtime:{commit}", "target_image_id": target_image_id,
        "target_image_digest": target_image_id, "target_image_revision": commit,
        "old_pointer": OLD_COMMIT, "old_manifest_path": f".deployments/{OLD_COMMIT}.json",
        "old_image_ref": "wuwaterm-runtime:old", "old_image_id": OLD_RUNTIME_IMAGE_ID,
        "old_bot_present": status == "unresolved_running_bot",
        "old_bot_running": status == "unresolved_running_bot",
        "old_api_running": True,
        "rollback_image_ref": f"wuwaterm-runtime:rollback-runtime-{txn}",
        "db_sha256": hashlib.sha256(db.read_bytes()).hexdigest(),
        "db_stat": {"ino": info.st_ino, "size": info.st_size, "mtime_ns": info.st_mtime_ns, "ctime_ns": info.st_ctime_ns},
        "tool_hash": "0" * 64,
    }) + "\n", encoding="ascii")
    if status in {"committed", "rolled_back"}:
        res = _run_runtime(root, env)
        assert res.returncode == 0, res.stderr
        assert (root / ".deploy_commit").read_text(encoding="ascii") == f"{NEW_COMMIT}\n"
        rewritten = json.loads((root / ".deployments" / ".runtime-transaction.json").read_text(encoding="ascii"))
        assert "old_bot_present" not in rewritten and "old_bot_running" not in rewritten
    else:
        blocked = _run_runtime(root, env)
        assert blocked.returncode == 1 and "recovery_required" in blocked.stderr
        rec = _run_runtime(root, env, recover=True)
        assert rec.returncode == 1 and "recovery_tool_mismatch" in rec.stderr


# --- companion knowledge.db binding & protection (C1 / MY-534) --------------


def _seed_runtime_kb(
    root: Path,
    tmp_path: Path,
    *,
    kb_relpath: str = "data/knowledge.db",
    env_line: str | None = "WUWATERM_API_KNOWLEDGE_DB_PATH=/app/data/knowledge.db",
    bind_old_manifest: bool = True,
    old_manifest_kb_relpath: str | None = None,
    terms_db_for_kb: Path | None = None,
) -> tuple[Path, str, str]:
    """Create a synthetic companion knowledge.db and optionally bind it into .env and old manifest."""
    from test_knowledge_base import _build_synthetic_wutheringdata, _provenance
    from wuwaterm.knowledge_builder import build_knowledge_database
    from wuwaterm.knowledge_db import compute_terms_db_revision

    synth_data = tmp_path / "synth-wutheringdata-runtime"
    if not synth_data.exists():
        _build_synthetic_wutheringdata(synth_data)
    terms_db = root / "data" / "terms.db"
    target_kb = root / kb_relpath
    target_kb.parent.mkdir(parents=True, exist_ok=True)
    build_knowledge_database(
        synth_data,
        target_kb,
        terms_db_path=terms_db_for_kb or terms_db,
        source_provenance=_provenance(),
    )
    kb_sha = hashlib.sha256(target_kb.read_bytes()).hexdigest()
    terms_rev = compute_terms_db_revision(terms_db, immutable=True)

    if env_line is not None:
        env_file = root / ".env"
        env_text = env_file.read_text(encoding="utf-8")
        env_file.write_text(env_text + env_line + "\n", encoding="utf-8")
        env_file.chmod(0o600)

    if bind_old_manifest:
        old_kb_rel = old_manifest_kb_relpath or kb_relpath
        old_kb_file = root / old_kb_rel
        if not old_kb_file.exists():
            old_kb_file.parent.mkdir(parents=True, exist_ok=True)
            build_knowledge_database(
                synth_data,
                old_kb_file,
                terms_db_path=terms_db,
                source_provenance=_provenance(),
            )
        old_manifest_path = root / ".deployments" / f"{OLD_COMMIT}.json"
        old_manifest_path.chmod(0o600)
        old_manifest = build_manifest(
            source_commit=OLD_COMMIT,
            image_ref="wuwaterm-runtime:old",
            image_id=OLD_RUNTIME_IMAGE_ID,
            image_digest=OLD_RUNTIME_IMAGE_ID,
            image_revision=OLD_COMMIT,
            db_path=terms_db,
            db_display_path="data/terms.db",
            backup_path="legacy",
            deployment_utc="2026-07-15T00:00:00Z",
            immutable=True,
            kb_path=old_kb_file,
            kb_display_path=old_kb_rel,
            kb_backup_path="legacy-kb",
        )
        old_manifest_path.write_text(
            json.dumps(old_manifest, ensure_ascii=True, sort_keys=True, indent=2) + "\n",
            encoding="utf-8",
        )
        old_manifest_path.chmod(0o444)

    return target_kb, kb_sha, terms_rev


def test_deployment_manifest_exports_data_identity_and_env_parser(tmp_path: Path):
    from scripts.deployment_manifest import (
        DataIdentity,
        KnowledgeIdentity,
        _parse_env_var,
        read_data_identity,
    )
    from test_knowledge_base import _build_synthetic_wutheringdata, _provenance
    from wuwaterm.knowledge_builder import build_knowledge_database

    root = tmp_path / "host"
    (root / "data").mkdir(parents=True)
    terms_db = root / "data" / "terms.db"
    deployment_db(terms_db, "id")
    synth = _build_synthetic_wutheringdata(tmp_path / "synth")
    kb_db = root / "data" / "knowledge.db"
    build_knowledge_database(synth, kb_db, terms_db_path=terms_db, source_provenance=_provenance())
    env_file = root / ".env"
    env_file.write_text('export WUWATERM_API_KNOWLEDGE_DB_PATH="/app/data/knowledge.db" # cmt\n')
    assert _parse_env_var(env_file, "WUWATERM_API_KNOWLEDGE_DB_PATH") == "/app/data/knowledge.db"

    identity = read_data_identity(root, kb_relpath="data/knowledge.db")
    assert isinstance(identity, DataIdentity)
    assert isinstance(identity.knowledge, KnowledgeIdentity)
    assert identity.knowledge.relpath == "data/knowledge.db"
    assert identity.knowledge.sha256 == hashlib.sha256(kb_db.read_bytes()).hexdigest()
    assert identity.knowledge.terms_db_revision == identity.terms_revision
    assert set(identity.knowledge.stat) == {"ino", "size", "mtime_ns", "ctime_ns"}


_KB_MATRIX = [
    ("configured_no_old_kb", "data/knowledge.db", "WUWATERM_API_KNOWLEDGE_DB_PATH=/app/data/knowledge.db", False, None, True, True),
    ("configured_same_path", "data/knowledge.db", "WUWATERM_API_KNOWLEDGE_DB_PATH=/app/data/knowledge.db", True, None, True, True),
    ("configured_different_path", "data/kb/alt.db", "WUWATERM_API_KNOWLEDGE_DB_PATH=/app/data/kb/alt.db", True, "data/knowledge.db", True, True),
    ("unset_with_old_kb", "data/knowledge.db", None, True, None, True, False),
    ("unset_without_old_kb_stray_file", "data/knowledge.db", None, False, None, False, False),
    ("disabled_with_old_kb", "data/knowledge.db", "WUWATERM_API_KNOWLEDGE_DB_PATH=", True, None, False, False),
    ("disabled_off_with_old_kb", "data/knowledge.db", "WUWATERM_API_KNOWLEDGE_DB_PATH=off", True, None, False, False),
    ("disabled_without_old_kb", "data/knowledge.db", "WUWATERM_API_KNOWLEDGE_DB_PATH=", False, None, False, False),
]


@pytest.mark.parametrize(
    ("case", "kb_relpath", "env_line", "bind_old", "old_kb_rel", "expect_bound", "expect_active"),
    _KB_MATRIX,
    ids=[row[0] for row in _KB_MATRIX],
)
def test_runtime_only_kb_configuration_matrix(
    runtime_harness, tmp_path: Path, case, kb_relpath, env_line, bind_old, old_kb_rel, expect_bound, expect_active
):
    from scripts import runtime_update

    root, env, _old_hash, _new_hash = runtime_harness
    _, kb_sha, terms_rev = _seed_runtime_kb(
        root, tmp_path, kb_relpath=kb_relpath, env_line=env_line,
        bind_old_manifest=bind_old, old_manifest_kb_relpath=old_kb_rel,
    )
    before = _snapshot_dual_db(root, kb_relpath)
    result = _run_runtime(root, env)
    assert result.returncode == 0, result.stdout + result.stderr
    assert _snapshot_dual_db(root, kb_relpath) == before
    assert (root / ".deploy_commit").read_text(encoding="ascii") == f"{NEW_COMMIT}\n"

    manifest = json.loads((root / ".deployments" / f"{NEW_COMMIT}.json").read_text(encoding="utf-8"))
    journal = json.loads((root / ".deployments" / ".runtime-transaction.json").read_text(encoding="ascii"))
    assert journal["schema_version"] == 1 and journal["status"] == "committed"

    if expect_bound:
        assert manifest["knowledge_database"] == {
            "path": kb_relpath, "sha256": kb_sha, "terms_db_revision": terms_rev, "backup_path": "none",
        }
        assert set(journal["knowledge_db"]) == {"path", "sha256", "stat", "terms_db_revision", "active"}
        assert journal["knowledge_db"]["path"] == kb_relpath and journal["knowledge_db"]["sha256"] == kb_sha
        assert journal["knowledge_db"]["terms_db_revision"] == terms_rev and journal["knowledge_db"]["active"] is expect_active
    else:
        assert "knowledge_database" not in manifest and "knowledge_db" not in journal
        assert set(manifest) == {"schema_version", "source_commit", "image", "database", "deployment_utc", "backup_path"}
        assert set(journal) == runtime_update.JOURNAL_KEYS

    kb_probe_log = root / "kb-probe.log"
    assert (kb_probe_log.exists() and bool(kb_probe_log.read_text(encoding="utf-8").strip())) is expect_active
    if case == "configured_different_path":
        combined = result.stdout + result.stderr
        assert "data/knowledge.db" in combined and "data/kb/alt.db" in combined


@pytest.mark.parametrize(
    "defect",
    [
        "missing",
        "sidecar_wal",
        "sidecar_shm",
        "sidecar_journal",
        "symlink_file",
        "symlink_dir",
        "revision_mismatch",
        "schema_version_mismatch",
        "schema_missing_table",
    ],
)
def test_runtime_only_rejects_defective_kb_before_stop(runtime_harness, tmp_path: Path, defect: str):
    root, env, _old_hash, _new_hash = runtime_harness
    kb_rel = "data/kb/knowledge.db" if defect == "symlink_dir" else "data/knowledge.db"
    env_val = "/app/" + kb_rel
    terms_for_kb = root / "data" / "candidate-seed.db" if defect == "revision_mismatch" else None
    kb_path, _kb_sha, _terms_rev = _seed_runtime_kb(
        root, tmp_path,
        kb_relpath=kb_rel,
        env_line=f"WUWATERM_API_KNOWLEDGE_DB_PATH={env_val}",
        bind_old_manifest=False,
        terms_db_for_kb=terms_for_kb,
    )

    if defect == "missing":
        kb_path.unlink()
    elif defect == "sidecar_wal":
        kb_path.with_name(kb_path.name + "-wal").write_bytes(b"wal")
    elif defect == "sidecar_shm":
        kb_path.with_name(kb_path.name + "-shm").write_bytes(b"shm")
    elif defect == "sidecar_journal":
        kb_path.with_name(kb_path.name + "-journal").write_bytes(b"journal")
    elif defect == "symlink_file":
        outside = tmp_path / "outside-kb.db"
        kb_path.rename(outside)
        kb_path.symlink_to(outside)
    elif defect == "symlink_dir":
        outside_dir = tmp_path / "outside-kb-dir"
        kb_path.parent.rename(outside_dir)
        kb_path.parent.symlink_to(outside_dir, target_is_directory=True)
    elif defect == "schema_version_mismatch":
        with sqlite3.connect(kb_path) as conn:
            conn.execute("UPDATE kb_metadata SET value = '99' WHERE key = 'kb_schema_version'")
            conn.commit()
    elif defect == "schema_missing_table":
        with sqlite3.connect(kb_path) as conn:
            conn.execute("DROP TABLE kb_relations")
            conn.commit()

    before_terms = _snapshot_database(root)
    result = _run_runtime(root, env)

    assert result.returncode != 0
    assert _snapshot_database(root) == before_terms
    assert (root / ".deploy_commit").read_text(encoding="ascii") == f"{OLD_COMMIT}\n"
    assert not (root / ".deployments" / ".runtime-transaction.json").exists()
    docker_log = (root / "docker.log").read_text(encoding="utf-8") if (root / "docker.log").exists() else ""
    assert " stop " not in docker_log
    assert " up -d " not in docker_log


def test_runtime_only_same_commit_historical_manifest_without_kb_is_accepted_and_not_rewritten(
    runtime_harness, tmp_path: Path
):
    root, env, _old_hash, _new_hash = runtime_harness
    # Historical same-commit deployment without knowledge_database section.
    _seed_runtime_kb(
        root, tmp_path,
        env_line="WUWATERM_API_KNOWLEDGE_DB_PATH=/app/data/knowledge.db",
        bind_old_manifest=False,
    )
    env["RUNTIME_FAKE_HEAD_COMMIT"] = OLD_COMMIT
    env["RUNTIME_FAKE_REMOTE_COMMIT"] = OLD_COMMIT
    old_manifest_path = root / ".deployments" / f"{OLD_COMMIT}.json"
    manifest_bytes_before = old_manifest_path.read_bytes()
    before = _snapshot_dual_db(root)

    result = _run_runtime(root, env)

    assert result.returncode == 0, result.stdout + result.stderr
    assert old_manifest_path.read_bytes() == manifest_bytes_before
    assert "knowledge_database" not in json.loads(old_manifest_path.read_text(encoding="utf-8"))
    assert "knowledge" in (result.stdout + result.stderr).lower()
    assert _snapshot_dual_db(root) == before


@pytest.mark.parametrize("drift_kind", ["bytes_changed", "deleted", "disabled_in_env", "different_path_in_env"])
def test_runtime_only_same_commit_kb_drift_refuses_without_touching_service(
    runtime_harness, tmp_path: Path, drift_kind: str
):
    root, env, _old_hash, _new_hash = runtime_harness
    kb_path, _kb_sha, _terms_rev = _seed_runtime_kb(
        root, tmp_path,
        env_line="WUWATERM_API_KNOWLEDGE_DB_PATH=/app/data/knowledge.db",
        bind_old_manifest=True,
    )
    env["RUNTIME_FAKE_HEAD_COMMIT"] = OLD_COMMIT
    env["RUNTIME_FAKE_REMOTE_COMMIT"] = OLD_COMMIT

    if drift_kind == "bytes_changed":
        with sqlite3.connect(kb_path) as conn:
            conn.execute(
                "INSERT OR REPLACE INTO kb_metadata(key, value) VALUES ('rebuilt_marker', '2026-12-01T00:00:00Z')"
            )
            conn.commit()
    elif drift_kind == "deleted":
        kb_path.unlink()
    elif drift_kind == "disabled_in_env":
        env_file = root / ".env"
        env_file.write_text("TELEGRAM_BOT_TOKEN=x\nWUWATERM_API_KNOWLEDGE_DB_PATH=\n", encoding="utf-8")
        env_file.chmod(0o600)
    else:  # different_path_in_env
        alt_kb = root / "data" / "other.db"
        alt_kb.write_bytes(kb_path.read_bytes())
        env_file = root / ".env"
        env_file.write_text("TELEGRAM_BOT_TOKEN=x\nWUWATERM_API_KNOWLEDGE_DB_PATH=/app/data/other.db\n", encoding="utf-8")
        env_file.chmod(0o600)

    result = _run_runtime(root, env)

    assert result.returncode != 0
    assert "knowledge_database_drift" in result.stderr
    assert (root / "api-running").read_text(encoding="ascii").strip() == "true"
    assert (root / "api-image").read_text(encoding="ascii").strip() == OLD_RUNTIME_IMAGE_ID
    docker_log = (root / "docker.log").read_text(encoding="utf-8") if (root / "docker.log").exists() else ""
    assert " stop " not in docker_log
    assert " up -d " not in docker_log


@pytest.mark.parametrize("stage", ["build", "health"])
def test_runtime_only_detects_mid_transaction_kb_mutation_and_quiesces(
    runtime_harness, tmp_path: Path, stage: str
):
    root, env, _old_hash, _new_hash = runtime_harness
    _seed_runtime_kb(
        root, tmp_path,
        env_line="WUWATERM_API_KNOWLEDGE_DB_PATH=/app/data/knowledge.db",
        bind_old_manifest=True,
    )
    if stage == "build":
        env.update(RUNTIME_FAKE_TARGET_IMAGE_MISSING="1", RUNTIME_FAKE_BUILD_FAIL="1", RUNTIME_FAKE_BUILD_CHANGE_KB="1")
    else:
        env["RUNTIME_FAKE_HEALTH_CHANGE_KB"] = "1"

    result = _run_runtime(root, env)

    assert result.returncode != 0
    assert (root / "api-running").read_text(encoding="ascii").strip() == "false"
    journal = json.loads((root / ".deployments" / ".runtime-transaction.json").read_text(encoding="ascii"))
    assert journal["status"] == "unresolved"


@pytest.mark.parametrize("old_has_kb", [True, False])
def _assert_runtime_rolled_back(root: Path, before: dict, *, phase: str | None = None) -> None:
    assert _snapshot_dual_db(root) == before
    assert (root / ".deploy_commit").read_text(encoding="ascii") == f"{OLD_COMMIT}\n"
    assert (root / "api-image").read_text(encoding="ascii").strip() == OLD_RUNTIME_IMAGE_ID
    assert (root / "api-running").read_text(encoding="ascii").strip() == "true"
    journal = json.loads((root / ".deployments" / ".runtime-transaction.json").read_text(encoding="ascii"))
    assert journal["status"] == "rolled_back"
    if phase is not None:
        assert journal["phase"] == phase


@pytest.mark.parametrize("old_has_kb", [True, False])
def test_runtime_only_rollback_runs_container_kb_probe_only_when_old_manifest_bound_kb(
    runtime_harness, tmp_path: Path, old_has_kb: bool
):
    root, env, _old_hash, _new_hash = runtime_harness
    _seed_runtime_kb(root, tmp_path, env_line="WUWATERM_API_KNOWLEDGE_DB_PATH=/app/data/knowledge.db", bind_old_manifest=old_has_kb)
    env["RUNTIME_FAKE_KB_PROBE_FAIL"] = "1"
    before = _snapshot_dual_db(root)
    assert _run_runtime(root, env).returncode != 0
    _assert_runtime_rolled_back(root, before)
    probe_refs = (root / "kb-probe.log").read_text(encoding="utf-8").splitlines()
    assert any(NEW_COMMIT in ref for ref in probe_refs), probe_refs
    assert bool([ref for ref in probe_refs if "rollback" in ref]) is old_has_kb, probe_refs


@pytest.mark.parametrize("phase", ["stopping", "starting", "health", "manifest", "pointer"])
def test_runtime_only_dual_db_forced_interruption_and_recovery_all_phases(
    runtime_harness, tmp_path: Path, phase: str
):
    root, env, _old_hash, _new_hash = runtime_harness
    _seed_runtime_kb(root, tmp_path, env_line="WUWATERM_API_KNOWLEDGE_DB_PATH=/app/data/knowledge.db", bind_old_manifest=True)
    before = _snapshot_dual_db(root)
    fake_python = root.parent / "bin" / "python3"
    original_python_text = fake_python.read_text(encoding="utf-8")

    if phase in ("stopping", "starting", "health"):
        env.update({
            "RUNTIME_FAKE_BLOCK_PHASE": {"stopping": "stop", "starting": "start", "health": "health"}[phase],
            "RUNTIME_FAKE_BLOCK_FILE": str(root / f"{phase}-ready"),
            "RUNTIME_FAKE_RELEASE_FILE": str(root / f"{phase}-release"),
            "RUNTIME_FAKE_CHILD_PID_FILE": str(root / f"{phase}-child-pid"),
        })
    elif phase == "manifest":
        killer_script = tmp_path / "kill_at_manifest.py"
        killer_script.write_text(
            "import os, signal, sys\nsys.path[:0] = [os.getcwd(), os.path.join(os.getcwd(), 'src')]\n"
            "from scripts import runtime_update as r\n"
            "r.write_manifest = lambda *_a, **_kw: os.kill(os.getpid(), signal.SIGKILL)\n"
            "raise SystemExit(r.main(['--runtime-only']))\n",
            encoding="utf-8",
        )
        target = "  *'runtime_update.py --runtime-only'*)\n"
        assert target in original_python_text
        fake_python.write_text(
            original_python_text.replace(
                target,
                target + f'    exec "$real_python" "{killer_script}"\n',
            ),
            encoding="utf-8",
        )
        fake_python.chmod(0o755)
    else:
        target = f'  *"deployment_manifest.py publish-pointer --path .deploy_commit --source-commit {NEW_COMMIT}"*)\n'
        assert target in original_python_text
        fake_python.write_text(
            original_python_text.replace(
                target,
                target
                + '    printf ready > "$FAKE_DEPLOY_ROOT/pointer-ready"\n'
                + '    while [ ! -e "$FAKE_DEPLOY_ROOT/pointer-release" ]; do sleep 0.05; done\n',
            ),
            encoding="utf-8",
        )
        fake_python.chmod(0o755)

    proc = _spawn_runtime(root, env)
    try:
        if phase == "manifest":
            assert proc.wait(timeout=20) != 0
        else:
            wait_for_barrier(root / f"{phase}-ready", proc, f"{phase} barrier")
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait(timeout=10)
            (root / f"{phase}-release").write_text("release\n", encoding="ascii")
            _cleanup_barrier_process(proc, child_pid_file=root / f"{phase}-child-pid")
    finally:
        _cleanup_barrier_process(proc, root / f"{phase}-release")
        fake_python.write_text(original_python_text, encoding="utf-8")
        fake_python.chmod(0o755)

    journal = json.loads((root / ".deployments" / ".runtime-transaction.json").read_text(encoding="ascii"))
    assert journal["phase"] == phase and journal["status"] in ("active", "unresolved") and journal["schema_version"] == 1
    assert journal["knowledge_db"]["path"] == "data/knowledge.db" and journal["knowledge_db"]["active"] is True

    env.pop("RUNTIME_FAKE_BLOCK_PHASE", None)
    recovered = _wait_recover_unlocked(root, env)
    assert recovered.returncode == 0, recovered.stdout + recovered.stderr
    _assert_runtime_rolled_back(root, before, phase="recovered")


def test_runtime_only_recovery_refuses_when_kb_mutated_after_crash(runtime_harness, tmp_path: Path):
    root, env, _old_hash, _new_hash = runtime_harness
    kb_path, _, _ = _seed_runtime_kb(root, tmp_path, env_line="WUWATERM_API_KNOWLEDGE_DB_PATH=/app/data/knowledge.db", bind_old_manifest=True)
    env.update({
        "RUNTIME_FAKE_BLOCK_PHASE": "health",
        "RUNTIME_FAKE_BLOCK_FILE": str(root / "crash-ready"),
        "RUNTIME_FAKE_RELEASE_FILE": str(root / "crash-release"),
        "RUNTIME_FAKE_CHILD_PID_FILE": str(root / "crash-child-pid"),
    })
    proc = _spawn_runtime(root, env)
    try:
        wait_for_barrier(root / "crash-ready", proc, "health barrier")
        os.killpg(proc.pid, signal.SIGKILL)
        proc.wait(timeout=10)
    finally:
        _cleanup_barrier_process(proc, root / "crash-release")

    kb_path.write_bytes(kb_path.read_bytes() + b"external-corruption")
    corrupted = kb_path.read_bytes()
    env.pop("RUNTIME_FAKE_BLOCK_PHASE")
    assert _wait_recover_unlocked(root, env).returncode != 0
    assert kb_path.read_bytes() == corrupted and (root / "api-running").read_text(encoding="ascii").strip() == "false"
    assert json.loads((root / ".deployments" / ".runtime-transaction.json").read_text(encoding="ascii"))["status"] == "unresolved"


def test_runtime_only_target_manifest_retry_requires_exact_kb_binding(runtime_harness, tmp_path: Path):
    root, env, _old_hash, _new_hash = runtime_harness
    _, kb_sha, _ = _seed_runtime_kb(root, tmp_path, env_line="WUWATERM_API_KNOWLEDGE_DB_PATH=/app/data/knowledge.db", bind_old_manifest=True)
    env["FAKE_POINTER_DURABILITY_FAILURE"] = "1"
    assert _run_runtime(root, env).returncode != 0
    target_manifest = root / ".deployments" / f"{NEW_COMMIT}.json"
    assert target_manifest.exists() and json.loads(target_manifest.read_text(encoding="utf-8"))["knowledge_database"]["sha256"] == kb_sha
    env.pop("FAKE_POINTER_DURABILITY_FAILURE")

    env_file = root / ".env"
    saved_env = env_file.read_text(encoding="utf-8")
    env_file.write_text("TELEGRAM_BOT_TOKEN=x\nWUWATERM_API_KNOWLEDGE_DB_PATH=\n", encoding="utf-8")
    env_file.chmod(0o600)
    mismatch = _run_runtime(root, env)
    assert mismatch.returncode != 0 and "manifest_binding_mismatch" in mismatch.stderr

    env_file.write_text(saved_env, encoding="utf-8")
    env_file.chmod(0o600)
    before_builds = (root / "actions.log").read_text(encoding="utf-8").count(" build ")
    retried = _run_runtime(root, env)
    assert retried.returncode == 0, retried.stdout + retried.stderr
    assert (root / ".deploy_commit").read_text(encoding="ascii") == f"{NEW_COMMIT}\n"
    assert (root / "actions.log").read_text(encoding="utf-8").count(" build ") == before_builds


def test_runtime_only_container_kb_probe_script_validates_hash_schema_and_revision(tmp_path: Path):
    from scripts.runtime_update import _CONTAINER_KB_PROBE_SCRIPT
    from test_knowledge_base import _build_synthetic_wutheringdata, _provenance
    from wuwaterm.knowledge_builder import build_knowledge_database
    from wuwaterm.knowledge_db import compute_terms_db_revision

    terms_db = tmp_path / "terms.db"
    deployment_db(terms_db, "probe")
    kb_db = tmp_path / "knowledge.db"
    build_knowledge_database(_build_synthetic_wutheringdata(tmp_path / "synth"), kb_db, terms_db_path=terms_db, source_provenance=_provenance())
    kb_sha = hashlib.sha256(kb_db.read_bytes()).hexdigest()
    terms_rev = compute_terms_db_revision(terms_db, immutable=True)
    probe_env = {**os.environ, "WUWATERM_API_KNOWLEDGE_DB_PATH": str(kb_db)}

    def _run_probe(sha_arg: str, rev_arg: str, env_override: dict[str, str] | None = None):
        return subprocess.run(
            [sys.executable, "-c", _CONTAINER_KB_PROBE_SCRIPT, str(kb_db), sha_arg, rev_arg],
            env=env_override or probe_env, capture_output=True, text=True, check=False,
        )

    assert _run_probe(kb_sha, terms_rev).returncode == 0
    assert _run_probe("0" * 64, terms_rev).returncode != 0
    assert _run_probe(kb_sha, "f" * 64).returncode != 0
    assert _run_probe(kb_sha, terms_rev, {**os.environ, "WUWATERM_API_KNOWLEDGE_DB_PATH": str(tmp_path / "other.db")}).returncode != 0

    # Builder identity: a tampered copy carrying its own (matching) file hash
    # must still fail on the fingerprint, and the explicit caller-passed
    # builder identity the health check sends must pass on the good copy.
    from wuwaterm.knowledge_db import KB_BUILDER_VERSION, compute_kb_feature_fingerprint

    tampered_db = tmp_path / "knowledge-tampered.db"
    tampered_db.write_bytes(kb_db.read_bytes())
    conn = sqlite3.connect(tampered_db)
    try:
        conn.execute(
            "UPDATE kb_metadata SET value = ? WHERE key = 'kb_feature_fingerprint'",
            ("0" * 64,),
        )
        conn.commit()
    finally:
        conn.close()
    tampered_sha = hashlib.sha256(tampered_db.read_bytes()).hexdigest()
    tampered_env = {**os.environ, "WUWATERM_API_KNOWLEDGE_DB_PATH": str(tampered_db)}
    tampered = subprocess.run(
        [sys.executable, "-c", _CONTAINER_KB_PROBE_SCRIPT, str(tampered_db), tampered_sha, terms_rev],
        env=tampered_env, capture_output=True, text=True, check=False,
    )
    assert tampered.returncode != 0
    explicit = subprocess.run(
        [
            sys.executable, "-c", _CONTAINER_KB_PROBE_SCRIPT, str(kb_db), kb_sha, terms_rev,
            KB_BUILDER_VERSION, compute_kb_feature_fingerprint(),
        ],
        env=probe_env, capture_output=True, text=True, check=False,
    )
    assert explicit.returncode == 0

    # A v6 artifact missing all structured tables is rejected, while a real
    # v5 artifact (builder version 5) still reaches the builder-drift report.
    no_structured_db = tmp_path / "knowledge-no-structured.db"
    no_structured_db.write_bytes(kb_db.read_bytes())
    conn = sqlite3.connect(no_structured_db)
    try:
        for table in ("kb_dossiers", "kb_surface_prior", "kb_senses", "kb_phrases"):
            conn.execute(f"DROP TABLE {table}")
        conn.commit()
    finally:
        conn.close()
    no_structured_sha = hashlib.sha256(no_structured_db.read_bytes()).hexdigest()
    no_structured_env = {
        **os.environ, "WUWATERM_API_KNOWLEDGE_DB_PATH": str(no_structured_db)
    }
    no_structured = subprocess.run(
        [
            sys.executable, "-c", _CONTAINER_KB_PROBE_SCRIPT, str(no_structured_db),
            no_structured_sha, terms_rev, KB_BUILDER_VERSION,
            compute_kb_feature_fingerprint(),
        ],
        env=no_structured_env, capture_output=True, text=True, check=False,
    )
    assert no_structured.returncode == 8

    # Rollback into an older image whose knowledge_db module predates
    # KB_BUILDER_VERSION/compute_kb_feature_fingerprint: with the host-passed
    # identity the probe must not import those names at all, so it still
    # verifies the bound artifact instead of dying with ImportError.
    def _old_container_probe(argv: list[str], env: dict[str, str]):
        wrapper = (
            "import sys\n"
            "import wuwaterm.knowledge_db as kb_module\n"
            "kb_module.__dict__.pop('KB_BUILDER_VERSION', None)\n"
            "kb_module.__dict__.pop('compute_kb_feature_fingerprint', None)\n"
            # An older module also predates the structured tables in its
            # EXPECTED_KB_ALL_TABLES; the probe must still accept the bound v6
            # artifact by normalizing the optional tables away on both sides.
            "kb_module.__dict__['EXPECTED_KB_ALL_TABLES'] = frozenset(\n"
            "    name for name in kb_module.__dict__['EXPECTED_KB_ALL_TABLES']\n"
            "    if name not in {'kb_dossiers', 'kb_surface_prior', 'kb_senses', 'kb_phrases'}\n"
            ")\n"
            f"sys.argv = {argv!r}\n"
            f"exec(compile({_CONTAINER_KB_PROBE_SCRIPT!r}, '<probe>', 'exec'))\n"
        )
        return subprocess.run(
            [sys.executable, "-c", wrapper],
            env=env, capture_output=True, text=True, check=False,
        )

    probe_argv = [
        "-c", str(kb_db), kb_sha, terms_rev,
        KB_BUILDER_VERSION, compute_kb_feature_fingerprint(),
    ]
    old_module = _old_container_probe(probe_argv, probe_env)
    assert old_module.returncode == 0, old_module.stderr

    # A partially structured artifact is rejected even on the old-container
    # rollback path, where the expected table set predates the new tables.
    partial_db = tmp_path / "knowledge-partial.db"
    partial_db.write_bytes(kb_db.read_bytes())
    conn = sqlite3.connect(partial_db)
    try:
        conn.execute("DROP TABLE kb_senses")
        conn.execute("DROP TABLE kb_phrases")
        conn.commit()
    finally:
        conn.close()
    partial_sha = hashlib.sha256(partial_db.read_bytes()).hexdigest()
    partial = _old_container_probe(
        [
            "-c", str(partial_db), partial_sha, terms_rev,
            KB_BUILDER_VERSION, compute_kb_feature_fingerprint(),
        ],
        {**os.environ, "WUWATERM_API_KNOWLEDGE_DB_PATH": str(partial_db)},
    )
    assert partial.returncode == 8


@pytest.mark.parametrize(
    ("defect", "value"),
    [
        ("fingerprint", "0" * 64),
        ("builder", "999"),
        ("builder_v3", "3"),
        ("builder_v4", "4"),
        ("fingerprint_missing", None),
    ],
)
def test_read_knowledge_identity_rejects_stale_builder_identity(tmp_path: Path, defect: str, value: str | None):
    import scripts.deployment_manifest as dm
    from test_knowledge_base import _build_synthetic_wutheringdata, _provenance
    from wuwaterm.knowledge_builder import build_knowledge_database
    from wuwaterm.knowledge_db import (
        KB_BUILDER_VERSION,
        compute_kb_feature_fingerprint,
        compute_terms_db_revision,
    )

    root = tmp_path / "host"
    (root / "data").mkdir(parents=True)
    terms_db = root / "data" / "terms.db"
    deployment_db(terms_db, "id")
    kb_db = root / "data" / "knowledge.db"
    build_knowledge_database(
        _build_synthetic_wutheringdata(tmp_path / "synth"), kb_db,
        terms_db_path=terms_db, source_provenance=_provenance(),
        include_parallel_corpus=True,
    )
    terms_rev = compute_terms_db_revision(terms_db, immutable=True)

    # Same terms_db_revision + current builder identity: admitted, and the
    # identity carries the builder fields the caller bound the artifact by.
    identity = dm.read_knowledge_identity(root, "data/knowledge.db", expected_terms_revision=terms_rev)
    assert identity.terms_db_revision == terms_rev
    assert identity.kb_builder_version == KB_BUILDER_VERSION
    assert identity.kb_feature_fingerprint == compute_kb_feature_fingerprint()

    key = "kb_builder_version" if defect in ("builder", "builder_v3", "builder_v4") else "kb_feature_fingerprint"
    conn = sqlite3.connect(kb_db)
    try:
        if defect in ("builder_v3", "builder_v4"):
            conn.execute("DROP TABLE IF EXISTS dialogue_occurrence")
        if defect == "builder_v3":
            # Dropping the FTS5 virtual table also removes its shadow tables.
            conn.execute("DROP TABLE IF EXISTS parallel_fts")
            conn.execute("DROP TABLE IF EXISTS parallel_text")
            # Keep the artifact's marker consistent with the shape it now has.
            conn.execute(
                "UPDATE kb_metadata SET value = 'absent' WHERE key = 'parallel_corpus'"
            )
        if value is None:
            conn.execute("DELETE FROM kb_metadata WHERE key = ?", (key,))
        else:
            conn.execute("UPDATE kb_metadata SET value = ? WHERE key = ?", (value, key))
        conn.commit()
    finally:
        conn.close()

    with pytest.raises(dm.ManifestError) as excinfo:
        dm.read_knowledge_identity(root, "data/knowledge.db", expected_terms_revision=terms_rev)
    assert excinfo.value.code == "knowledge_database_builder_drift"
    message = str(excinfo.value)
    assert (
        "rebuild knowledge.db with the current builder via a coordinated "
        "full deployment before using --runtime-only"
    ) in message
    assert compute_kb_feature_fingerprint() in message
    if value is not None:
        assert value in message


def test_read_knowledge_identity_rejects_missing_structured_tables(tmp_path: Path):
    import scripts.deployment_manifest as dm
    from test_knowledge_base import _build_synthetic_wutheringdata, _provenance
    from wuwaterm.knowledge_builder import build_knowledge_database
    from wuwaterm.knowledge_db import compute_terms_db_revision

    root = tmp_path / "host"
    (root / "data").mkdir(parents=True)
    terms_db = root / "data" / "terms.db"
    deployment_db(terms_db, "id")
    kb_db = root / "data" / "knowledge.db"
    build_knowledge_database(
        _build_synthetic_wutheringdata(tmp_path / "synth"), kb_db,
        terms_db_path=terms_db, source_provenance=_provenance(),
    )
    terms_rev = compute_terms_db_revision(terms_db, immutable=True)
    conn = sqlite3.connect(kb_db)
    try:
        for table in ("kb_dossiers", "kb_surface_prior", "kb_senses", "kb_phrases"):
            conn.execute(f"DROP TABLE {table}")
        conn.commit()
    finally:
        conn.close()

    with pytest.raises(dm.ManifestError) as excinfo:
        dm.read_knowledge_identity(
            root, "data/knowledge.db", expected_terms_revision=terms_rev
        )
    assert excinfo.value.code == "knowledge_database_schema_mismatch"
    assert "structured tables" in str(excinfo.value)


def test_read_knowledge_identity_rejects_parallel_corpus_marker_conflict(tmp_path: Path):
    import scripts.deployment_manifest as dm
    from test_knowledge_base import _build_synthetic_wutheringdata, _provenance
    from wuwaterm.knowledge_builder import build_knowledge_database
    from wuwaterm.knowledge_db import compute_terms_db_revision

    root = tmp_path / "host"
    (root / "data").mkdir(parents=True)
    terms_db = root / "data" / "terms.db"
    deployment_db(terms_db, "id")
    kb_db = root / "data" / "knowledge.db"
    build_knowledge_database(
        _build_synthetic_wutheringdata(tmp_path / "synth"), kb_db,
        terms_db_path=terms_db, source_provenance=_provenance(),
    )
    terms_rev = compute_terms_db_revision(terms_db, immutable=True)

    conn = sqlite3.connect(kb_db)
    try:
        # A corpus-free artifact that claims it carries the corpus.
        conn.execute(
            "UPDATE kb_metadata SET value = 'included' WHERE key = 'parallel_corpus'"
        )
        conn.commit()
    finally:
        conn.close()

    with pytest.raises(dm.ManifestError) as excinfo:
        dm.read_knowledge_identity(
            root, "data/knowledge.db", expected_terms_revision=terms_rev
        )
    assert excinfo.value.code == "knowledge_database_schema_mismatch"
    assert "parallel_corpus" in str(excinfo.value)


def test_runtime_only_rejects_knowledge_db_with_stale_builder_fingerprint(runtime_harness, tmp_path: Path):
    from wuwaterm.knowledge_db import compute_kb_feature_fingerprint

    root, env, _old_hash, _new_hash = runtime_harness
    kb_path, _kb_sha, _terms_rev = _seed_runtime_kb(
        root, tmp_path,
        env_line="WUWATERM_API_KNOWLEDGE_DB_PATH=/app/data/knowledge.db",
        bind_old_manifest=True,
    )
    stale_fingerprint = "0" * 64
    conn = sqlite3.connect(kb_path)
    try:
        conn.execute(
            "UPDATE kb_metadata SET value = ? WHERE key = 'kb_feature_fingerprint'",
            (stale_fingerprint,),
        )
        conn.commit()
    finally:
        conn.close()

    result = _run_runtime(root, env)
    combined = result.stdout + result.stderr
    assert result.returncode != 0
    assert "knowledge_database_builder_drift" in combined
    assert stale_fingerprint in combined
    assert compute_kb_feature_fingerprint() in combined
    assert "rebuild knowledge.db" in combined
    # Refused at admission: no transaction was opened and nothing moved.
    assert (root / ".deploy_commit").read_text(encoding="ascii") == f"{OLD_COMMIT}\n"
    assert not (root / ".deployments" / ".runtime-transaction.json").exists()


def test_runtime_only_host_kb_identity_does_not_require_host_fts5_integrity_check(runtime_harness, tmp_path: Path, monkeypatch):
    import scripts.deployment_manifest as dm

    root, env, _old_hash, _new_hash = runtime_harness
    _, kb_sha, terms_rev = _seed_runtime_kb(root, tmp_path, env_line=None, bind_old_manifest=True)
    real_connect = sqlite3.connect

    class NoFts5Conn(sqlite3.Connection):
        def execute(self, sql, *args, **kwargs):
            if isinstance(sql, str) and "integrity_check" in sql.lower():
                if super().execute("SELECT 1 FROM sqlite_master WHERE sql LIKE '%USING fts5%' LIMIT 1").fetchone() is not None:
                    raise sqlite3.OperationalError("no such tokenizer: trigram")
            return super().execute(sql, *args, **kwargs)

    monkeypatch.setattr(dm.sqlite3, "connect", lambda *a, **kw: real_connect(*a, factory=NoFts5Conn, **kw))
    identity = dm.read_knowledge_identity(root, "data/knowledge.db", expected_terms_revision=terms_rev)
    assert identity.sha256 == kb_sha and identity.terms_db_revision == terms_rev

    fake_python = root.parent / "bin" / "python3"
    original_python_text = fake_python.read_text(encoding="utf-8")
    runner = tmp_path / "run_without_fts5.py"
    runner.write_text(
        "import os, sqlite3, sys\nsys.path[:0] = [os.getcwd(), os.path.join(os.getcwd(), 'src')]\n"
        "import scripts.deployment_manifest as dm\nreal_connect = sqlite3.connect\n"
        "class NoFts5Conn(sqlite3.Connection):\n    def execute(self, sql, *a, **kw):\n"
        "        if isinstance(sql, str) and 'integrity_check' in sql.lower() and "
        "super().execute(\"SELECT 1 FROM sqlite_master WHERE sql LIKE '%USING fts5%' LIMIT 1\").fetchone() is not None:\n"
        "            raise sqlite3.OperationalError('no such tokenizer: trigram')\n"
        "        return super().execute(sql, *a, **kw)\n"
        "dm.sqlite3.connect = lambda *a, **kw: real_connect(*a, factory=NoFts5Conn, **kw)\n"
        "from scripts import runtime_update as r\nraise SystemExit(r.main(['--runtime-only']))\n",
        encoding="utf-8",
    )
    fake_python.write_text(
        original_python_text.replace(
            'exec "$real_python" "$@"',
            f'case "$*" in *runtime_update.py*--runtime-only*) exec "$real_python" "{runner}" ;; esac\nexec "$real_python" "$@"',
        ),
        encoding="utf-8",
    )
    fake_python.chmod(0o755)
    try:
        result = _run_runtime(root, env)
    finally:
        fake_python.write_text(original_python_text, encoding="utf-8")
        fake_python.chmod(0o755)

    assert result.returncode == 0, result.stdout + result.stderr
    assert (root / ".deploy_commit").read_text(encoding="ascii") == f"{NEW_COMMIT}\n"
    assert json.loads((root / ".deployments" / f"{NEW_COMMIT}.json").read_text(encoding="utf-8"))["knowledge_database"]["sha256"] == kb_sha
    assert not (root / "kb-probe.log").exists()


@pytest.mark.parametrize("stage", ["build", "stop"])
def test_runtime_only_rejects_env_enabling_kb_mid_transaction(runtime_harness, tmp_path: Path, stage: str):
    root, env, _old_hash, _new_hash = runtime_harness
    _seed_runtime_kb(root, tmp_path, env_line=None, bind_old_manifest=False)
    original_env = (root / ".env").read_text(encoding="utf-8")
    before = _snapshot_dual_db(root)
    env["RUNTIME_FAKE_BUILD_ENABLE_KB" if stage == "build" else "RUNTIME_FAKE_STOP_ENABLE_KB"] = "1"

    result = _run_runtime(root, env)
    assert result.returncode != 0 and "knowledge_database_env_mismatch" in result.stderr
    assert _snapshot_dual_db(root) == before and not (root / ".deployments" / f"{NEW_COMMIT}.json").exists()
    assert (root / ".deploy_commit").read_text(encoding="ascii") == f"{OLD_COMMIT}\n"
    journal_path = root / ".deployments" / ".runtime-transaction.json"

    if stage == "build":
        _assert_runtime_rolled_back(root, before)
        actions = (root / "actions.log").read_text(encoding="utf-8")
        assert " stop wuwaterm-api" not in actions and " up -d " not in actions
        return

    assert json.loads(journal_path.read_text(encoding="ascii"))["status"] == "unresolved"
    assert (root / "api-running").read_text(encoding="ascii").strip() == "false"

    env.pop("RUNTIME_FAKE_STOP_ENABLE_KB", None)
    still_drifted = run_locked_script(root, root, env, root / "scripts" / "runtime_update.py", "--recover-runtime", "--settle-result")
    assert still_drifted.returncode != 0 and "knowledge_database_env_mismatch" in still_drifted.stderr
    assert "old-verified" not in still_drifted.stdout and "settle-result v1 kind=failed" in still_drifted.stdout
    assert (root / "api-running").read_text(encoding="ascii").strip() == "false"
    assert json.loads(journal_path.read_text(encoding="ascii"))["status"] == "unresolved"

    (root / ".env").write_text(original_env, encoding="utf-8")
    (root / ".env").chmod(0o600)
    recovered = run_locked_script(root, root, env, root / "scripts" / "runtime_update.py", "--recover-runtime", "--settle-result")
    assert recovered.returncode == 0 and f"settle-result v1 kind=old-verified pointer=present:{OLD_COMMIT}" in recovered.stdout
    _assert_runtime_rolled_back(root, before, phase="recovered")


def _open_wal_devices_db(devices_db: Path) -> sqlite3.Connection:
    writer = sqlite3.connect(devices_db, timeout=5.0)
    writer.execute("PRAGMA journal_mode=WAL")
    writer.execute("CREATE TABLE devices (id TEXT PRIMARY KEY, status TEXT NOT NULL)")
    writer.execute("INSERT INTO devices (id, status) VALUES (?, ?)", ("dev-rt-1", "active"))
    writer.commit()
    writer.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    writer.execute("INSERT INTO devices (id, status) VALUES (?, ?)", ("dev-rt-2", "revoked"))
    writer.commit()
    return writer


def test_runtime_only_hot_backups_devices_db_and_prunes_to_five(runtime_harness):
    from contextlib import closing

    root, env, _old_hash, _new_hash = runtime_harness
    backup_dir = root / "state-api" / "backups"
    backup_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    sha, old_ids = "a" * 64, [f"2026010{day}T120000Z-{day}" for day in range(1, 7)]
    for snap_id in old_ids:
        (backup_dir / f"devices.{snap_id}.{sha}.db").write_text(snap_id, encoding="ascii")

    with closing(_open_wal_devices_db(root / "state-api" / "devices.db")):
        result = _run_runtime(root, env)

    assert result.returncode == 0, result.stdout + result.stderr
    assert not list((root / "data" / "deployment-backups").glob("devices.*.db"))
    kept = sorted(backup_dir.iterdir())
    assert len(kept) == 5 and (backup_dir.stat().st_mode & 0o777) == 0o700
    old_names = {f"devices.{snap_id}.{sha}.db" for snap_id in old_ids}
    new_files = [p for p in kept if p.name not in old_names]
    assert len(new_files) == 1 and (new_files[0].stat().st_mode & 0o777) == 0o600
    assert {p.name for p in kept} == {f"devices.{snap_id}.{sha}.db" for snap_id in old_ids[2:]} | {new_files[0].name}
    with closing(sqlite3.connect(f"{new_files[0].resolve().as_uri()}?mode=ro&immutable=1", uri=True)) as conn:
        assert conn.execute("PRAGMA quick_check").fetchall() == [("ok",)]
        assert conn.execute("SELECT id, status FROM devices ORDER BY id").fetchall() == [("dev-rt-1", "active"), ("dev-rt-2", "revoked")]


def test_runtime_only_rollback_preserves_live_devices_db(runtime_harness):
    from contextlib import closing

    root, env, _old_hash, _new_hash = runtime_harness
    devices_db = root / "state-api" / "devices.db"
    backup_dir = root / "state-api" / "backups"
    backup_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    (backup_dir / f"devices.20260101T120000Z-1.{'a' * 64}.db").write_text("old", encoding="ascii")
    _open_wal_devices_db(devices_db).close()

    before_stat = devices_db.stat()
    env["RUNTIME_FAKE_START"] = "api"
    assert _run_runtime(root, env).returncode != 0
    assert json.loads((root / ".deployments" / ".runtime-transaction.json").read_text(encoding="ascii"))["status"] == "rolled_back"
    after_stat = devices_db.stat()
    assert (after_stat.st_ino, after_stat.st_mtime_ns) == (before_stat.st_ino, before_stat.st_mtime_ns)
    with closing(sqlite3.connect(f"{devices_db.resolve().as_uri()}?mode=ro", uri=True)) as conn:
        assert conn.execute("SELECT id, status FROM devices ORDER BY id").fetchall() == [("dev-rt-1", "active"), ("dev-rt-2", "revoked")]
    assert len(list(backup_dir.glob("devices.*.db"))) == 2


