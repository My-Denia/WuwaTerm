"""Interruption recovery for full-data deployments.

These tests simulate the kill/power-loss window the EXIT-trap rollback
cannot cover: a durable full-transaction journal is planted in the phase the
interruption landed in, the harness state is set to exactly that phase's
on-disk reality, and `vps-update.sh --recover-full` must restore the
recorded previous binding (or confirm an already-published one) by OBSERVED
state, never by journal phase alone.

Everything here runs against ISOLATED fake-docker harnesses with real
durable file operations; one test sends a real SIGKILL to the updater's
process group after the candidate database has been durably promoted and
before the next phase marker is written. A refused or failing recovery in
these tests says nothing about any production host; it exercises the
recovery tooling only.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import signal
import subprocess
from pathlib import Path

import pytest

from _deploy_harness import (
    ALT_IMAGE as API_ALT_IMAGE,
    API_ROLLBACK_REF,
    BOT_ROLLBACK_REF,
    FULL_JOURNAL as JOURNAL_RELPATH,
    NEW_COMMIT,
    NEW_IMAGE,
    OLD_COMMIT,
    OLD_DEPLOYED,
    OLD_IMAGE,
    OLD_REF,
    TXN,
    UNKNOWN_COMMIT,
    UNKNOWN_IMAGE,
    actions as _actions,
    docker_commands as _commands,
    docker_lines as _docker_log,
    make_checkout as _make_deploy_harness,
    run_script,
    surface as _surface,
    terms_hash,
    tool_hash as _tool_hash,
    wait_for_barrier,
    write_daemon as _write_full_fake_docker,
    write_python_wrapper as _write_full_fake_python,
)

__all__ = [
    "API_ALT_IMAGE",
    "API_ROLLBACK_REF",
    "BOT_ROLLBACK_REF",
    "JOURNAL_RELPATH",
    "NEW_COMMIT",
    "NEW_IMAGE",
    "OLD_COMMIT",
    "OLD_DEPLOYED",
    "OLD_IMAGE",
    "OLD_REF",
    "TXN",
    "UNKNOWN_IMAGE",
    "_actions",
    "_docker_log",
    "_journal",
    "_plant",
    "_run_mode",
    "_run_recover",
    "_set_db",
    "_started_reality",
    "_surface",
    "_write_full_fake_docker",
    "_write_full_fake_python",
    "full_harness",
]


def _journal(
    root: Path,
    *,
    phase: str,
    old_db_sha: str | None,
    db_backup: str = "none",
    old_pointer_present: bool = True,
    old_pointer: str = OLD_COMMIT,
    source_commit: str = NEW_COMMIT,
    new_db_sha: str,
    candidate_rel: str,
    bot_id: str | None = None,
    api_id: str | None = OLD_IMAGE,
    bot_ref: str | None = None,
    api_ref: str | None = OLD_REF,
    bot_running: bool = False,
    api_running: bool = True,
    tool_hash: str | None = None,
) -> dict:
    return {
        "schema_version": 2,
        "transaction_id": TXN,
        "source_commit": source_commit,
        "phase": phase,
        "old_pointer_present": old_pointer_present,
        "old_pointer": old_pointer if old_pointer_present else None,
        "old_manifest_path": f".deployments/{old_pointer}.json" if old_pointer_present else None,
        "db_backup": db_backup,
        "old_db_sha256": old_db_sha,
        "new_db_sha256": new_db_sha,
        "candidate_path": candidate_rel,
        "new_manifest_path": f".deployments/{source_commit}.json",
        "old_bot_image_id": bot_id,
        "old_bot_ref": bot_ref,
        "old_bot_running": bot_running,
        "old_api_image_id": api_id,
        "old_api_ref": api_ref,
        "old_api_running": api_running,
        "rollback_image_ref": BOT_ROLLBACK_REF,
        "rollback_api_image_ref": API_ROLLBACK_REF,
        "target_image_ref": f"wuwaterm-runtime:{source_commit}",
        "target_image_id": NEW_IMAGE,
        "target_image_digest": NEW_IMAGE,
        "target_image_revision": source_commit,
        "tool_hash": tool_hash if tool_hash is not None else _tool_hash(root),
        "updated_utc": "2026-10-17T00:00:00+00:00",
    }


def _plant(root: Path, payload: dict) -> Path:
    path = root / JOURNAL_RELPATH
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    path.chmod(0o600)
    return path


def _run_recover(root: Path, env: dict) -> subprocess.CompletedProcess:
    return run_script(root, env, "--recover-full")


def _run_mode(root: Path, env: dict, mode: list[str]) -> subprocess.CompletedProcess:
    return run_script(
        root,
        env,
        *mode,
        drop=("FULL_KILL_BARRIER_FILE", "FULL_KILL_RELEASE_FILE", "FULL_KILL_PID_FILE"),
    )


def _plant_tx(
    root: Path, *, phase: str, old_hash: str | None, backup_rel: str, new_bytes: bytes | None = None, **kw
) -> Path:
    new_sha = hashlib.sha256(new_bytes).hexdigest() if new_bytes is not None else "0" * 64
    return _plant(root, _journal(
        root, phase=phase, old_db_sha=old_hash, db_backup=backup_rel, new_db_sha=new_sha,
        candidate_rel=f"data/candidates/terms.{TXN}.db", **kw,
    ))


def _set_surfaces(root: Path, *, image: str, ref: str, bot_running: bool, api_running: bool) -> None:
    _surface(root, "bot", image=image, ref=ref, running=bot_running)
    _surface(root, "api", image=image, ref=ref, running=api_running)


def _set_db(root: Path, content: bytes | None) -> None:
    path = root / "data" / "terms.db"
    if content is None:
        path.unlink(missing_ok=True)
    else:
        path.write_bytes(content)


def _write_new_manifest(root: Path, *, backup_path: str = "none") -> None:
    from scripts.deployment_manifest import build_manifest, write_manifest

    write_manifest(
        root / ".deployments" / f"{NEW_COMMIT}.json",
        build_manifest(
            source_commit=NEW_COMMIT,
            image_ref=f"wuwaterm-runtime:{NEW_COMMIT}",
            image_id=NEW_IMAGE,
            image_digest=NEW_IMAGE,
            image_revision=NEW_COMMIT,
            db_path=root / "data" / "terms.db",
            db_display_path="data/terms.db",
            backup_path=backup_path,
            deployment_utc="2026-10-17T00:00:00Z",
        ),
    )


def _set_pointer(root: Path, commit: str) -> None:
    pointer = root / ".deploy_commit"
    pointer.chmod(0o644)
    pointer.write_text(f"{commit}\n", encoding="ascii")


@pytest.fixture()
def full_harness(tmp_path):
    root, env, old_hash, new_hash = _make_deploy_harness(tmp_path)
    old_bytes = (root / "data" / "terms.db").read_bytes()
    new_bytes = (root / "data" / "candidate-seed.db").read_bytes()
    backup_rel = f"data/deployment-backups/terms.{TXN}.{old_hash}.db"
    backup = root / backup_rel
    backup.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(root / "data" / "terms.db", backup)
    _surface(root, "bot", image=OLD_IMAGE, ref=OLD_REF, running=False)
    _surface(root, "api", image=OLD_IMAGE, ref=OLD_REF, running=True)
    # The interrupted deployment already tagged the old API surface for rollback.
    (root / f"tag-{BOT_ROLLBACK_REF}").write_text(f"{OLD_IMAGE}\n", encoding="ascii")
    (root / f"tag-{API_ROLLBACK_REF}").write_text(f"{OLD_IMAGE}\n", encoding="ascii")
    return root, env, old_hash, new_hash, old_bytes, new_bytes, backup_rel


def _old_binding_restored(root: Path, old_hash: str) -> None:
    assert terms_hash(root) == old_hash
    assert (root / ".deploy_commit").read_text(encoding="ascii") == f"{OLD_COMMIT}\n"
    assert not (root / JOURNAL_RELPATH).exists()


# --- the original kill window, with a real process-group SIGKILL ------------


def test_sigkill_after_durable_promotion_before_phase_marker(full_harness):
    """The audit's exact window: candidate DB durably promoted, marker not
    yet written, updater SIGKILLed. Recovery must restore the recorded old
    binding from the journal - no operator guessing about which backup fits.
    """

    root, env, old_hash, new_hash, _old_bytes, new_bytes, _backup_rel = (
        full_harness
    )
    barrier = root / "kill-barrier"
    release = root / "kill-release"  # never created: the kill IS the release
    pid_file = root / "kill-pid"
    env["FULL_KILL_BARRIER_FILE"] = str(barrier)
    env["FULL_KILL_RELEASE_FILE"] = str(release)
    env["FULL_KILL_PID_FILE"] = str(pid_file)

    process = subprocess.Popen(
        ["sh", str(root / "deploy" / "vps-update.sh")],
        cwd=root,
        env=env,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    try:
        wait_for_barrier(barrier, process, "promotion barrier", timeout=20.0)
        assert pid_file.exists()

        # Observed state at the kill: the live database IS the promoted
        # candidate, and the journal has NOT advanced past "armed".
        assert hashlib.sha256(
            (root / "data" / "terms.db").read_bytes()
        ).hexdigest() == new_hash
        journal = json.loads((root / JOURNAL_RELPATH).read_text(encoding="utf-8"))
        assert journal["phase"] == "armed"
        assert journal["new_db_sha256"] == new_hash

        os.killpg(process.pid, signal.SIGKILL)
        _out, _err = process.communicate(timeout=30)
        assert process.returncode == -signal.SIGKILL

        # The durable record survived the kill; the marker never advanced.
        journal_after = json.loads(
            (root / JOURNAL_RELPATH).read_text(encoding="utf-8")
        )
        assert journal_after["phase"] == "armed"
        # The marker command never ran.
        assert not any(
            "full_update.py phase promoted" in line for line in _actions(root)
        )
        assert hashlib.sha256(
            (root / "data" / "terms.db").read_bytes()
        ).hexdigest() == new_hash

        result = _run_recover(root, env)
        assert result.returncode == 0, result.stderr
        _old_binding_restored(root, old_hash)
        # Old API surface is back on its recorded image id and rollback ref;
        # the stopped legacy bot was left untouched.
        assert (root / "api-image").read_text(encoding="ascii").strip() == OLD_IMAGE
        assert (root / "api-ref").read_text(encoding="ascii").strip() == journal_after[
            "rollback_api_image_ref"
        ]
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)
            process.communicate(timeout=30)


# --- recovery by observed phase reality -------------------------------------


def test_killed_after_stop_recovers_without_touching_database(full_harness):
    root, env, old_hash, _nh, _ob, _nb, backup_rel = full_harness
    _plant_tx(root, phase="armed", old_hash=old_hash, backup_rel=backup_rel)
    _surface(root, "api", image=OLD_IMAGE, ref=OLD_REF, running=False)
    assert _run_recover(root, env).returncode == 0
    _old_binding_restored(root, old_hash)
    assert (root / "bot-running").read_text(encoding="ascii").strip() == "false"
    assert (root / "api-running").read_text(encoding="ascii").strip() == "true"
    assert (root / "api-ref").read_text(encoding="ascii").strip() == API_ROLLBACK_REF


def test_killed_after_db_promote_restores_verified_backup(full_harness):
    root, env, old_hash, _nh, _ob, new_bytes, backup_rel = full_harness
    _plant_tx(root, phase="promoted", old_hash=old_hash, backup_rel=backup_rel, new_bytes=new_bytes)
    _set_db(root, new_bytes)
    _surface(root, "api", image=OLD_IMAGE, ref=OLD_REF, running=False)
    assert _run_recover(root, env).returncode == 0
    _old_binding_restored(root, old_hash)
    assert (root / "api-ref").read_text(encoding="ascii").strip() == API_ROLLBACK_REF
    assert any(" up -d " in line and API_ROLLBACK_REF in line for line in _docker_log(root))


def test_missing_database_restores_verified_backup_before_restart(full_harness):
    root, env, old_hash, _nh, _ob, _nb, backup_rel = full_harness
    _plant_tx(root, phase="promoted", old_hash=old_hash, backup_rel=backup_rel)
    _set_db(root, None)
    _set_surfaces(root, image=OLD_IMAGE, ref=OLD_REF, bot_running=False, api_running=False)
    assert _run_recover(root, env).returncode == 0
    _old_binding_restored(root, old_hash)


def test_unknown_live_database_refuses_and_keeps_journal(full_harness):
    root, env, old_hash, _nh, _ob, _nb, backup_rel = full_harness
    _plant_tx(root, phase="promoted", old_hash=old_hash, backup_rel=backup_rel)
    _set_db(root, b"somebody else's database")
    _set_surfaces(root, image=OLD_IMAGE, ref=OLD_REF, bot_running=False, api_running=False)
    result = _run_recover(root, env)
    assert result.returncode == 1 and "full_recovery_unresolved" in result.stderr
    assert (root / JOURNAL_RELPATH).exists() and (root / "data" / "terms.db").read_bytes() == b"somebody else's database"


def test_killed_after_start_quiesces_then_restores(full_harness):
    root, env, old_hash, _nh, _ob, new_bytes, backup_rel = full_harness
    _plant_tx(root, phase="started", old_hash=old_hash, backup_rel=backup_rel, new_bytes=new_bytes)
    _set_db(root, new_bytes)
    _set_surfaces(root, image=NEW_IMAGE, ref=f"wuwaterm-runtime:{NEW_COMMIT}", bot_running=True, api_running=True)
    assert _run_recover(root, env).returncode == 0
    _old_binding_restored(root, old_hash)
    assert (root / "api-image").read_text(encoding="ascii").strip() == OLD_IMAGE
    assert (root / "api-ref").read_text(encoding="ascii").strip() == API_ROLLBACK_REF
    actions = _actions(root)
    assert next(i for i, line in enumerate(actions) if " stop wuwaterm-api" in line) < next(
        i for i, line in enumerate(actions) if " up -d " in line
    )


def test_published_transaction_rolls_back_to_old_binding(full_harness):
    root, env, old_hash, _nh, _ob, new_bytes, backup_rel = full_harness
    _plant_tx(root, phase="published", old_hash=old_hash, backup_rel=backup_rel, new_bytes=new_bytes)
    _set_db(root, new_bytes)
    _set_surfaces(root, image=NEW_IMAGE, ref=f"wuwaterm-runtime:{NEW_COMMIT}", bot_running=True, api_running=True)
    _write_new_manifest(root, backup_path=backup_rel)
    assert _run_recover(root, env).returncode == 0
    _old_binding_restored(root, old_hash)


def test_committed_binding_is_confirmed_from_observed_state(full_harness):
    from scripts.deployment_manifest import publish_commit_pointer

    root, env, old_hash, _nh, _ob, new_bytes, backup_rel = full_harness
    _plant_tx(root, phase="committed", old_hash=old_hash, backup_rel=backup_rel, new_bytes=new_bytes)
    _set_db(root, new_bytes)
    _set_surfaces(root, image=NEW_IMAGE, ref=f"wuwaterm-runtime:{NEW_COMMIT}", bot_running=True, api_running=True)
    publish_commit_pointer(root / ".deploy_commit", NEW_COMMIT)
    _write_new_manifest(root, backup_path=backup_rel)
    assert _run_recover(root, env).returncode == 0
    assert (root / ".deploy_commit").read_text(encoding="ascii") == f"{NEW_COMMIT}\n"
    assert (root / "data" / "terms.db").read_bytes() == new_bytes and not (root / JOURNAL_RELPATH).exists()
    assert not any(" stop " in line for line in _docker_log(root))


def test_recovery_is_reentrant_after_interrupted_rollback(full_harness):
    root, env, old_hash, _nh, _ob, new_bytes, backup_rel = full_harness
    _plant_tx(root, phase="started", old_hash=old_hash, backup_rel=backup_rel, new_bytes=new_bytes)
    _set_db(root, new_bytes)
    _set_surfaces(root, image=NEW_IMAGE, ref=f"wuwaterm-runtime:{NEW_COMMIT}", bot_running=True, api_running=True)
    env["FULL_RECOVERY_FAIL_UP_ONCE"] = "1"
    assert _run_recover(root, env).returncode == 1
    assert (root / JOURNAL_RELPATH).exists()
    assert hashlib.sha256((root / "data" / "terms.db").read_bytes()).hexdigest() == old_hash
    assert (root / "api-running").read_text(encoding="ascii").strip() == "false"
    assert _run_recover(root, env).returncode == 0
    _old_binding_restored(root, old_hash)
    assert (root / "api-running").read_text(encoding="ascii").strip() == "true"


def test_first_deploy_restores_recorded_absence(full_harness):
    root, env, _oh, _nh, _ob, new_bytes, _br = full_harness
    (root / ".deploy_commit").unlink()
    (root / ".deployments" / f"{OLD_COMMIT}.json").unlink()
    _plant_tx(
        root, phase="started", old_hash=None, backup_rel="none", new_bytes=new_bytes,
        old_pointer_present=False, bot_id=None, api_id=None, bot_ref=None, api_ref=None,
        bot_running=False, api_running=False,
    )
    _set_db(root, new_bytes)
    _set_surfaces(root, image=NEW_IMAGE, ref=f"wuwaterm-runtime:{NEW_COMMIT}", bot_running=True, api_running=True)
    assert _run_recover(root, env).returncode == 0
    assert not (root / "data" / "terms.db").exists() and not (root / ".deploy_commit").exists()
    assert not (root / JOURNAL_RELPATH).exists() and not any(" up -d " in line for line in _docker_log(root))


def test_per_surface_images_restore_exactly(full_harness):
    root, env, old_hash, _nh, _ob, _nb, backup_rel = full_harness
    _plant_tx(root, phase="armed", old_hash=old_hash, backup_rel=backup_rel, bot_id=OLD_IMAGE, bot_ref=OLD_REF, api_id=API_ALT_IMAGE)
    (root / f"tag-{BOT_ROLLBACK_REF}").write_text(f"{OLD_IMAGE}\n", encoding="ascii")
    (root / f"tag-{API_ROLLBACK_REF}").write_text(f"{API_ALT_IMAGE}\n", encoding="ascii")
    _surface(root, "bot", image=OLD_IMAGE, ref=OLD_REF, running=False)
    _surface(root, "api", image=API_ALT_IMAGE, ref=OLD_REF, running=False)
    assert _run_recover(root, env).returncode == 0
    _old_binding_restored(root, old_hash)
    assert (root / "api-image").read_text(encoding="ascii").strip() == API_ALT_IMAGE
    assert (root / "api-ref").read_text(encoding="ascii").strip() == API_ROLLBACK_REF


def test_previously_stopped_surface_is_not_started(full_harness):
    root, env, old_hash, _nh, _ob, new_bytes, backup_rel = full_harness
    _plant_tx(root, phase="started", old_hash=old_hash, backup_rel=backup_rel, new_bytes=new_bytes, api_running=False)
    _set_db(root, new_bytes)
    _surface(root, "api", image=NEW_IMAGE, ref=f"wuwaterm-runtime:{NEW_COMMIT}", running=True)
    assert _run_recover(root, env).returncode == 0
    _old_binding_restored(root, old_hash)
    assert (root / "api-running").read_text(encoding="ascii").strip() == "false"
    assert not [line for line in _docker_log(root) if " up -d " in line and "wuwaterm-api" in line]


# --- fail-closed observed-binding matrix ------------------------------------


def test_unknown_pointer_is_unresolved_and_keeps_journal(full_harness):
    root, env, old_hash, _new_hash, _ob, new_bytes, backup_rel = full_harness
    _plant(root, _journal(
        root, phase="promoted", old_db_sha=old_hash, db_backup=backup_rel,
        new_db_sha=hashlib.sha256(new_bytes).hexdigest(),
        candidate_rel=f"data/candidates/terms.{TXN}.db",
    ))
    _set_db(root, new_bytes)
    _set_pointer(root, UNKNOWN_COMMIT)

    result = _run_recover(root, env)

    assert result.returncode == 1
    assert "full_recovery_unresolved" in result.stderr
    assert (root / JOURNAL_RELPATH).exists()
    assert not _docker_log(root), "no mutation is allowed on an unknown binding"


@pytest.mark.parametrize("services_state", ["old", "missing"])
def test_new_pointer_without_new_services_is_unresolved(full_harness, services_state):
    """Pointer+manifest+DB on NEW must refuse when services are still OLD or absent."""
    root, env, _old_hash, _new_hash, _ob, new_bytes, _backup_rel = full_harness
    _plant(root, _journal(
        root, phase="committed", old_db_sha=None, db_backup="none",
        new_db_sha=hashlib.sha256(new_bytes).hexdigest(),
        candidate_rel=f"data/candidates/terms.{TXN}.db",
    ))
    _set_db(root, new_bytes)
    _set_pointer(root, NEW_COMMIT)
    _write_new_manifest(root)
    running = services_state == "old"
    present = services_state == "old"
    _surface(root, "bot", image=OLD_IMAGE, ref=OLD_REF, running=running, present=present)
    _surface(root, "api", image=OLD_IMAGE, ref=OLD_REF, running=running, present=present)

    result = _run_recover(root, env)

    assert result.returncode == 1
    assert "full_recovery_unresolved" in result.stderr
    assert (root / JOURNAL_RELPATH).exists()
    assert (root / "data" / "terms.db").read_bytes() == new_bytes
    if services_state == "old":
        assert (root / "bot-image").read_text(encoding="ascii").strip() == OLD_IMAGE


@pytest.mark.parametrize(
    "mutate",
    (
        "corrupt_json",
        "symlink",
        "extra_key",
        "missing_key",
        "running_is_string",
        "running_is_int",
        "absolute_candidate",
        "bad_backup_hash",
        "bogus_phase",
    ),
)
def test_journal_shape_and_type_negatives_refuse_before_mutation(
    full_harness, mutate
):
    root, env, old_hash, _new_hash, _ob, new_bytes, backup_rel = full_harness
    candidate_rel = f"data/candidates/terms.{TXN}.db"
    payload = _journal(
        root, phase="promoted", old_db_sha=old_hash, db_backup=backup_rel,
        new_db_sha=hashlib.sha256(new_bytes).hexdigest(),
        candidate_rel=candidate_rel,
    )
    if mutate == "extra_key":
        payload["surprise"] = True
    elif mutate == "missing_key":
        del payload["tool_hash"]
    elif mutate == "running_is_string":
        payload["old_bot_running"] = "yes"
    elif mutate == "running_is_int":
        payload["old_api_running"] = 1
    elif mutate == "absolute_candidate":
        payload["candidate_path"] = "/etc/passwd"
    elif mutate == "bad_backup_hash":
        payload["db_backup"] = f"data/deployment-backups/terms.{TXN}.{'f' * 64}.db"
    elif mutate == "bogus_phase":
        payload["phase"] = "sideways"
    path = _plant(root, payload)
    _set_db(root, new_bytes)
    if mutate == "corrupt_json":
        path.write_text("{ not json\n", encoding="utf-8")
    elif mutate == "symlink":
        target = root / "foreign-journal.json"
        target.write_text("{}\n", encoding="ascii")
        path.unlink()
        path.symlink_to(target)
    before = None if mutate == "symlink" else path.read_bytes()

    result = _run_recover(root, env)

    assert result.returncode == 1
    assert "invalid_full_journal" in result.stderr
    if mutate == "symlink":
        assert path.is_symlink()
    else:
        assert path.read_bytes() == before
    assert not _docker_log(root), mutate


@pytest.mark.parametrize("case", ["tampered", "missing", "unconfined"])
def test_backup_integrity_and_confinement_refuse_before_mutation(full_harness, tmp_path, case):
    root, env, old_hash, _nh, _ob, new_bytes, backup_rel = full_harness
    _plant_tx(root, phase="promoted", old_hash=old_hash, backup_rel=backup_rel, new_bytes=new_bytes)
    _set_db(root, new_bytes)
    _set_surfaces(root, image=NEW_IMAGE, ref=f"wuwaterm-runtime:{NEW_COMMIT}", bot_running=True, api_running=True)
    if case == "tampered":
        (root / backup_rel).write_bytes(b"tampered backup")
        expected = "full_recovery_backup_missing"
    elif case == "missing":
        (root / backup_rel).unlink()
        expected = "full_recovery_backup_missing"
    else:
        outside = tmp_path / "outside-backups"
        outside.mkdir()
        shutil.copy2(root / backup_rel, outside / "terms.db")
        (root / backup_rel).unlink()
        (root / "data" / "deployment-backups").rmdir()
        (root / "data" / "deployment-backups").symlink_to(outside, target_is_directory=True)
        expected = "full_journal_path_unconfined"

    result = _run_recover(root, env)
    assert result.returncode == 1 and expected in result.stderr
    assert (root / JOURNAL_RELPATH).exists() and (root / "data" / "terms.db").read_bytes() == new_bytes
    assert not any(" stop " in line or " up -d " in line for line in _docker_log(root))
    assert (root / "bot-running").read_text(encoding="ascii").strip() == "true"
    assert (root / "api-running").read_text(encoding="ascii").strip() == "true"
    if case == "unconfined":
        assert (tmp_path / "outside-backups" / "terms.db").read_bytes() != b""


def test_tool_drift_refuses_recovery_and_keeps_journal(full_harness):
    root, env, old_hash, _nh, _ob, new_bytes, backup_rel = full_harness
    _plant_tx(root, phase="promoted", old_hash=old_hash, backup_rel=backup_rel, new_bytes=new_bytes)
    with open(root / "scripts" / "full_update.py", "a", encoding="utf-8") as fh:
        fh.write("# local drift\n")
    _set_db(root, new_bytes)
    result = _run_recover(root, env)
    assert result.returncode == 1 and "full_recovery_tool_mismatch" in result.stderr
    assert (root / JOURNAL_RELPATH).exists() and (root / "data" / "terms.db").read_bytes() == new_bytes


@pytest.mark.parametrize(("phase", "mode", "expected_err"), (
    ("promoted", [], "refusing full deployment"),
    ("committed", [], "requires recovery"),
    ("promoted", ["--runtime-only"], "full_recovery_required"),
    ("promoted", ["--recover-runtime"], "full_recovery_required"),
))
def test_full_journal_refuses_deployments_and_runtime_modes(full_harness, phase, mode, expected_err):
    root, env, old_hash, _nh, _ob, new_bytes, backup_rel = full_harness
    _plant_tx(root, phase=phase, old_hash=old_hash, backup_rel=backup_rel, new_bytes=new_bytes)
    _set_db(root, new_bytes)
    result = _run_mode(root, env, mode)
    assert result.returncode == 1 and expected_err in result.stderr
    assert "requires recovery" in result.stderr or "full_recovery_required" in result.stderr
    assert (root / JOURNAL_RELPATH).exists() and not _docker_log(root)


def test_ordinary_rollback_clears_journal_through_binding_verifier(full_harness):
    root, env, old_hash, _nh, _ob, _nb, _br = full_harness
    env["WUWATERM_FAIL_STEP"] = "start"
    assert _run_mode(root, env, []).returncode == 97
    assert not (root / JOURNAL_RELPATH).exists()
    assert hashlib.sha256((root / "data" / "terms.db").read_bytes()).hexdigest() == old_hash
    assert (root / ".deploy_commit").read_text(encoding="ascii") == f"{OLD_COMMIT}\n"
    assert (root / "bot-image").read_text(encoding="ascii").strip() == OLD_IMAGE


def _started_reality(full_harness):
    root, env, old_hash, new_hash, _ob, new_bytes, backup_rel = full_harness
    _plant_tx(root, phase="started", old_hash=old_hash, backup_rel=backup_rel, new_bytes=new_bytes)
    _set_db(root, new_bytes)
    _surface(root, "bot", image=OLD_IMAGE, ref=OLD_REF, running=False)
    _surface(root, "api", image=NEW_IMAGE, ref=f"wuwaterm-runtime:{NEW_COMMIT}", running=True)
    return root, env, old_hash, new_hash, new_bytes


@pytest.mark.parametrize("case", ["unknown_service", "drifted_tag"])
def test_preflight_service_and_tag_refuse_before_mutation(full_harness, case):
    root, env, _oh, _nh, new_bytes = _started_reality(full_harness)
    if case == "unknown_service":
        _surface(root, "api", image=UNKNOWN_IMAGE, ref="unrelated-runtime:unrelated", running=True)
    else:
        (root / f"tag-{API_ROLLBACK_REF}").write_text(f"{UNKNOWN_IMAGE}\n", encoding="ascii")
    result = _run_recover(root, env)
    assert result.returncode == 1 and "full_recovery_unresolved" in result.stderr
    assert (root / JOURNAL_RELPATH).exists() and (root / "data" / "terms.db").read_bytes() == new_bytes
    assert not any(" stop " in line or " up -d " in line for line in _docker_log(root))
    assert (root / "api-image").read_text(encoding="ascii").strip() == (UNKNOWN_IMAGE if case == "unknown_service" else NEW_IMAGE)


def test_mixed_partial_transition_is_admissible(full_harness):
    root, env, old_hash, _nh, _nb = _started_reality(full_harness)
    _surface(root, "api", image=OLD_IMAGE, ref=OLD_REF, running=False)
    assert _run_recover(root, env).returncode == 0
    _old_binding_restored(root, old_hash)
    assert (root / "api-image").read_text(encoding="ascii").strip() == OLD_IMAGE


@pytest.mark.parametrize("mode", ["inspect_fail", "invalid_running"])
def test_unobservable_surface_blocks_recovery_before_stop(full_harness, mode):
    if mode == "inspect_fail":
        root, env, _oh, new_hash, _ob, new_bytes, _br = full_harness
        (root / ".deploy_commit").unlink()
        (root / ".deployments" / f"{OLD_COMMIT}.json").unlink()
        _plant_tx(
            root, phase="started", old_hash=None, backup_rel="none", new_bytes=new_bytes,
            old_pointer_present=False, bot_id=None, api_id=None, bot_ref=None, api_ref=None,
            bot_running=False, api_running=False,
        )
        _set_db(root, new_bytes)
        _surface(root, "api", image=NEW_IMAGE, ref=f"wuwaterm-runtime:{NEW_COMMIT}", running=True)
        fake_docker = root.parent / "bin" / "docker"
        needle = 'if [ "${1:-}" = inspect ]; then\n'
        fake_docker.write_text(
            fake_docker.read_text(encoding="utf-8").replace(
                needle, needle + '  echo "Cannot connect to the Docker daemon" >&2\n  exit 1\n'
            ),
            encoding="utf-8",
        )
    else:
        root, env, _oh, _nh, new_bytes = _started_reality(full_harness)
        (root / "api-running").write_text("maybe\n", encoding="ascii")

    result = _run_recover(root, env)
    assert result.returncode == 1 and "full_recovery_unobservable" in result.stderr
    assert (root / JOURNAL_RELPATH).exists() and (root / "data" / "terms.db").read_bytes() == new_bytes
    assert not any(" stop " in line or " up -d " in line for line in _docker_log(root))
    assert (root / "api-running").read_text(encoding="ascii").strip() == ("true" if mode == "inspect_fail" else "maybe")


def test_old_manifest_symlink_refuses_before_stop(full_harness, tmp_path):
    root, env, _oh, _nh, new_bytes = _started_reality(full_harness)
    outside = tmp_path / "outside-manifest.json"
    manifest = root / ".deployments" / f"{OLD_COMMIT}.json"
    shutil.copy2(manifest, outside)
    manifest.chmod(0o644)
    manifest.unlink()
    manifest.symlink_to(outside)
    result = _run_recover(root, env)
    assert result.returncode == 1 and "full_journal_path_unconfined" in result.stderr
    assert (root / JOURNAL_RELPATH).exists() and not any(" stop " in line for line in _docker_log(root))
    assert (root / "api-running").read_text(encoding="ascii").strip() == "true" and (root / "data" / "terms.db").read_bytes() == new_bytes


# --- equal old/new database preimages ----------------------------------------


def test_equal_old_new_hashes_deploy_and_confirm(full_harness):
    """A byte-identical candidate (equal old/new hashes) is a valid data
    update: the deploy promotes, confirms and clears the record."""

    root, env, old_hash, _new_hash, old_bytes, _nb, _backup_rel = full_harness
    (root / "data" / "candidate-seed.db").write_bytes(old_bytes)

    result = _run_mode(root, env, [])

    assert result.returncode == 0, result.stderr
    assert not (root / JOURNAL_RELPATH).exists()
    assert (root / ".deploy_commit").read_text(encoding="ascii") == f"{NEW_COMMIT}\n"
    assert hashlib.sha256(
        (root / "data" / "terms.db").read_bytes()
    ).hexdigest() == old_hash


def test_equal_old_new_hashes_recovery_confirms_new(full_harness):
    from scripts.deployment_manifest import publish_commit_pointer

    root, env, old_hash, _new_hash, old_bytes, _nb, backup_rel = full_harness
    _plant(root, _journal(
        root, phase="committed", old_db_sha=old_hash, db_backup=backup_rel,
        new_db_sha=old_hash,  # equal preimages are valid
        candidate_rel=f"data/candidates/terms.{TXN}.db",
    ))
    _set_db(root, old_bytes)
    _surface(root, "bot", image=NEW_IMAGE,
             ref=f"wuwaterm-runtime:{NEW_COMMIT}", running=True)
    _surface(root, "api", image=NEW_IMAGE,
             ref=f"wuwaterm-runtime:{NEW_COMMIT}", running=True)
    publish_commit_pointer(root / ".deploy_commit", NEW_COMMIT)
    _write_new_manifest(root, backup_path=backup_rel)

    result = _run_recover(root, env)

    assert result.returncode == 0, result.stderr
    assert not (root / JOURNAL_RELPATH).exists()
    assert (root / ".deploy_commit").read_text(encoding="ascii") == f"{NEW_COMMIT}\n"
    assert (root / "data" / "terms.db").read_bytes() == old_bytes


# --- shell EXIT rollback uses the shared verified restoration ----------------


def test_rollback_with_corrupt_backup_leaves_live_database(full_harness):
    """R4: a backup corrupted after preparation must not be promoted over
    the known live database. The EXIT trap's verified restoration refuses
    before replacing; the record is kept for --recover-full."""

    root, env, old_hash, _new_hash, _ob, new_bytes, _backup_rel = full_harness
    env["WUWATERM_FAIL_STEP"] = "start"
    env["FULL_CORRUPT_BACKUP"] = "1"

    result = _run_mode(root, env, [])

    assert result.returncode == 97, result.stderr
    assert "verified database restoration failed" in result.stderr
    assert "old database content was not restored" in result.stderr
    assert (root / JOURNAL_RELPATH).exists()
    # The promoted (new) database is untouched: unverified bytes never
    # replaced it.
    assert (root / "data" / "terms.db").read_bytes() == new_bytes
    assert old_hash != hashlib.sha256(new_bytes).hexdigest()
    # Services were quiesced by the trap and no rollback start happened
    # (the deploy's own new-image `up` earlier in the log is expected).
    assert (root / "bot-running").read_text(encoding="ascii").strip() == "false"
    assert (root / "api-running").read_text(encoding="ascii").strip() == "false"
    assert not any(
        " up -d " in line and "rollback" in line for line in _docker_log(root)
    )


def _fail_running_inspects(root: Path, service: str, times: int) -> None:
    """Make the first N State.Running inspects of one surface a daemon error.

    Later inspects keep the fake daemon's real running flag. This is the
    transient first-query failure, not proven absence.
    """

    fake = root.parent / "bin" / "docker"
    script = fake.read_text(encoding="utf-8")
    needle = 'if [ "${1:-}" = inspect ]; then\n'
    assert script.count(needle) == 1
    marker = f"fail-running-{service}"
    inject = (
        f'  if [ "$service" = "{service}" ]; then\n'
        '    case "$*" in\n'
        '      *State.Running*)\n'
        '        count=0\n'
        f'        if [ -f "$FAKE_DEPLOY_ROOT/{marker}" ]; then '
        f'count=$(cat "$FAKE_DEPLOY_ROOT/{marker}"); fi\n'
        f'        if [ "$count" -lt {times} ]; then\n'
        f'          printf "%s\\n" "$((count + 1))" > '
        f'"$FAKE_DEPLOY_ROOT/{marker}"\n'
        '          echo "Cannot connect to the Docker daemon" >&2\n'
        '          exit 1\n'
        '        fi\n'
        '        ;;\n'
        '    esac\n'
        '  fi\n'
    )
    fake.write_text(script.replace(needle, needle + inject, 1), encoding="utf-8")


@pytest.mark.parametrize("service", ["api"])
def test_transient_running_inspect_failure_restores_the_real_old_state(
    full_harness, service
):
    """A first running-state inspect that fails, then succeeds, must not be
    stored as stopped. After a later injected failure, recovery restarts the
    surface that was actually running."""

    root, env, old_hash, _new_hash, _ob, _new_bytes, _backup_rel = full_harness
    _fail_running_inspects(root, service, 1)
    env["WUWATERM_FAIL_STEP"] = "start"

    result = _run_mode(root, env, [])

    assert result.returncode == 97, result.stderr
    assert "not recording it as stopped" not in result.stderr
    assert int((root / f"fail-running-{service}").read_text(encoding="ascii")) == 1
    assert not (root / JOURNAL_RELPATH).exists()
    assert hashlib.sha256(
        (root / "data" / "terms.db").read_bytes()
    ).hexdigest() == old_hash
    assert (root / f"{service}-running").read_text(encoding="ascii").strip() == "true"
    rollback_ups = [
        line for line in _docker_log(root)
        if "up -d" in line and "rollback" in line
    ]
    assert any(
        line.endswith("wuwaterm-api") and "rollback-api-" in line
        for line in rollback_ups
    ), rollback_ups


@pytest.mark.parametrize("service", ["bot", "api"])
def test_unconfirmed_running_state_refuses_before_mutation(full_harness, service):
    """If running state cannot be confirmed, do not record stopped, stop a
    service, write a journal, or clear a recovery basis."""

    root, env, old_hash, _new_hash, _ob, _new_bytes, _backup_rel = full_harness
    _fail_running_inspects(root, service, 9)

    result = _run_mode(root, env, [])

    assert result.returncode == 1, result.stderr
    assert "not recording it as stopped" in result.stderr
    assert not (root / JOURNAL_RELPATH).exists()
    assert hashlib.sha256(
        (root / "data" / "terms.db").read_bytes()
    ).hexdigest() == old_hash
    assert (root / "api-running").read_text(encoding="ascii").strip() == "true"
    assert not any(" stop " in line for line in _docker_log(root))


# --- a retired surface: stopped before, stopped after -----------------------
#
# The owner host no longer serves Telegram from the in-Core bot; the standalone
# product does. The new-binding verifier used to require BOTH containers
# running, so the shape that publishes correctly was the shape that could not
# be certified, and every release ended with an armed journal and a manual
# `--recover-full`.


def _published_new_binding(root: Path, *, new_bytes: bytes) -> None:
    from scripts.deployment_manifest import publish_commit_pointer

    _set_db(root, new_bytes)
    publish_commit_pointer(root / ".deploy_commit", NEW_COMMIT)
    _write_new_manifest(root, backup_path="legacy")


def test_a_stopped_surface_is_confirmed_on_the_new_binding(full_harness):
    root, env, old_hash, _new_hash, _ob, new_bytes, backup_rel = full_harness
    _plant(root, _journal(
        root, phase="committed", old_db_sha=old_hash, db_backup=backup_rel,
        new_db_sha=hashlib.sha256(new_bytes).hexdigest(),
        candidate_rel=f"data/candidates/terms.{TXN}.db",
        bot_running=False,
    ))
    _published_new_binding(root, new_bytes=new_bytes)
    _surface(root, "bot", image=NEW_IMAGE,
             ref=f"wuwaterm-runtime:{NEW_COMMIT}", running=False)
    _surface(root, "api", image=NEW_IMAGE,
             ref=f"wuwaterm-runtime:{NEW_COMMIT}", running=True)

    result = _run_recover(root, env)

    assert result.returncode == 0, result.stdout + result.stderr
    # Recovery reports on stderr now: stdout carries the outcome line the
    # settlement reads, not a log the shell parses.
    assert "confirmed on the new binding" in result.stderr
    assert not (root / JOURNAL_RELPATH).exists()
    assert not any(" stop " in line for line in _docker_log(root))


def test_a_surface_the_journal_recorded_stopped_is_not_certified_running(full_harness):
    """Symmetry with the old side: the recorded running state is compared.

    A container on the right image that is running when the journal says it was
    stopped is a binding this transaction did not publish, so recovery must not
    certify it.
    """
    root, env, old_hash, _new_hash, _ob, new_bytes, backup_rel = full_harness
    _plant(root, _journal(
        root, phase="committed", old_db_sha=old_hash, db_backup=backup_rel,
        new_db_sha=hashlib.sha256(new_bytes).hexdigest(),
        candidate_rel=f"data/candidates/terms.{TXN}.db",
        api_running=False,
    ))
    _published_new_binding(root, new_bytes=new_bytes)
    _surface(root, "api", image=NEW_IMAGE,
             ref=f"wuwaterm-runtime:{NEW_COMMIT}", running=True)

    result = _run_recover(root, env)

    assert result.returncode == 1, result.stdout + result.stderr
    assert "full_recovery_unresolved" in result.stderr
    assert (root / JOURNAL_RELPATH).exists()


def test_a_full_deployment_publishes_without_touching_stopped_legacy_bot(full_harness):
    """End to end: stopped legacy wuwaterm-bot stays untouched while API upgrades."""
    root, env, old_hash, _new_hash, _ob, new_bytes, _backup_rel = full_harness
    _surface(root, "bot", image=OLD_IMAGE, ref=OLD_REF, running=False)
    _surface(root, "api", image=OLD_IMAGE, ref=OLD_REF, running=True)

    result = _run_mode(root, env, [])

    assert result.returncode == 0, result.stdout + result.stderr
    assert "docker rm wuwaterm-bot" in result.stderr
    commands = _commands(root)
    assert any(" build wuwaterm-api" in c for c in commands), commands
    assert not [c for c in commands if c.endswith(" wuwaterm")], commands
    assert not [c for c in commands if "exec -T wuwaterm " in c]
    assert (root / "bot-running").read_text(encoding="ascii").strip() == "false"
    assert (root / "bot-image").read_text(encoding="ascii").strip() == OLD_IMAGE
    assert (root / "bot-ref").read_text(encoding="ascii").strip() == OLD_REF
    assert (root / "api-running").read_text(encoding="ascii").strip() == "true"
    assert (root / "api-image").read_text(encoding="ascii").strip() == NEW_IMAGE
    assert not (root / JOURNAL_RELPATH).exists()
    assert (root / ".deploy_commit").read_text(encoding="ascii") == f"{NEW_COMMIT}\n"
    assert "deployment api surface: running" in result.stdout
    assert "deployment legacy bot: stopped" in result.stdout

    again = _run_recover(root, env)

    assert again.returncode == 0, again.stdout + again.stderr
    assert "no full transaction to recover" in again.stderr


def test_a_first_deployment_does_not_start_the_inline_bot_beside_the_product(full_harness):
    """No recorded pointer: a first deployment starts wuwaterm-api only."""
    root, env, _old_hash, _new_hash, _ob, _nb, _backup_rel = full_harness
    (root / ".deploy_commit").unlink()
    _surface(root, "telegram", image=OLD_IMAGE, ref="wuwaterm-telegram:0.2.8", running=True)
    _surface(root, "bot", image=OLD_IMAGE, ref=OLD_REF, running=False, present=False)
    _surface(root, "api", image=OLD_IMAGE, ref=OLD_REF, running=False, present=False)
    (root / "api-present").write_text("1\n", encoding="ascii")
    env["FAKE_DEPLOY_ROOT"] = str(root)

    result = _run_mode(root, env, [])

    assert result.returncode == 0, result.stdout + result.stderr
    commands = _commands(root)
    assert not [c for c in commands if c.endswith(" wuwaterm")], commands
    assert not (root / "bot-present").exists()
    assert (root / "api-running").read_text(encoding="ascii").strip() == "true"
    assert "deployment api surface: running" in result.stdout


# --- a first deployment must confirm a serving API ---------------------------
#
# With no recorded pointer there is no previous running state to inherit, and
# the API is the surface the deployment exists to bring up. The retired-bot
# exception stays: the inline bot may be absent on a host that serves Telegram
# from the standalone product. The API may not.

_FIRST_DEPLOY_REF = f"wuwaterm-runtime:{NEW_COMMIT}"


def _first_deployment_awaiting_confirmation(root: Path, new_bytes: bytes) -> None:
    _plant(root, _journal(
        root, phase="committed", old_db_sha=None, db_backup="none",
        old_pointer_present=False,
        new_db_sha=hashlib.sha256(new_bytes).hexdigest(),
        candidate_rel=f"data/candidates/terms.{TXN}.db",
        bot_id=None, api_id=None, bot_ref=None, api_ref=None,
        bot_running=False, api_running=False,
    ))
    _published_new_binding(root, new_bytes=new_bytes)


@pytest.mark.parametrize(
    "api_state", ["stopped", "absent", "running-old-image"]
)
def test_a_first_deployment_confirms_only_a_running_api(full_harness, api_state):
    root, env, _old_hash, _new_hash, _ob, new_bytes, _backup_rel = full_harness
    _first_deployment_awaiting_confirmation(root, new_bytes)
    _surface(root, "bot", image=NEW_IMAGE, ref=_FIRST_DEPLOY_REF,
             running=False, present=False)
    if api_state == "stopped":
        _surface(root, "api", image=NEW_IMAGE, ref=_FIRST_DEPLOY_REF,
                 running=False)
    elif api_state == "absent":
        _surface(root, "api", image=NEW_IMAGE, ref=_FIRST_DEPLOY_REF,
                 running=False, present=False)
    else:
        _surface(root, "api", image=OLD_IMAGE, ref=OLD_REF, running=True)

    result = _run_recover(root, env)

    assert result.returncode == 1, result.stdout + result.stderr
    assert "full_recovery_unresolved" in result.stderr
    # The record survives: an operator still has the transaction to recover.
    assert (root / JOURNAL_RELPATH).exists()
    assert (root / ".deploy_commit").read_text(encoding="ascii") == f"{NEW_COMMIT}\n"


def test_a_first_deployment_with_an_absent_bot_and_serving_api_confirms(
    full_harness,
):
    """Positive control: the retired-bot exception is not narrowed."""
    root, env, _old_hash, _new_hash, _ob, new_bytes, _backup_rel = full_harness
    _first_deployment_awaiting_confirmation(root, new_bytes)
    _surface(root, "bot", image=NEW_IMAGE, ref=_FIRST_DEPLOY_REF,
             running=False, present=False)
    _surface(root, "api", image=NEW_IMAGE, ref=_FIRST_DEPLOY_REF, running=True)

    result = _run_recover(root, env)

    assert result.returncode == 0, result.stdout + result.stderr
    # Recovery reports on stderr now: stdout carries the outcome line the
    # settlement reads, not a log the shell parses.
    assert "confirmed on the new binding" in result.stderr
    assert not (root / JOURNAL_RELPATH).exists()
    assert not any(" stop " in line for line in _docker_log(root))
