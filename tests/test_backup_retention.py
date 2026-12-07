"""data/deployment-backups keeps the newest five snapshots after a full deploy.

A snapshot is every file that carries one deployment id (deploy/backup-retention.sh).
The real vps-update.sh runs against the fake-docker harness of test_deploy_scripts.
"""
from __future__ import annotations

from contextlib import closing
import hashlib
import os
import re
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from scripts.deployment_manifest import ManifestError, backup_sqlite
from test_deploy_scripts import _make_deploy_harness

ROOT = Path(__file__).resolve().parents[1]
SHA = "a" * 64
ID = re.compile(r"(\d{8}T\d{6}Z-\d+)\.(?:[0-9a-f]{64}\.db|json|deploy_commit)$")


@pytest.fixture()
def backups(tmp_path):
    root, env, *_ = _make_deploy_harness(tmp_path)
    (root / "data" / "deployment-backups").mkdir()
    return root, env, root / "data" / "deployment-backups"


def snapshot(directory: Path, snapshot_id: str, mtime: int = 0) -> set[str]:
    names = {f"terms.{snapshot_id}.{SHA}.db", f"db-diff.{snapshot_id}.json", f"{snapshot_id}.deploy_commit"}
    for name in names:
        (directory / name).write_text(name)
        os.utime(directory / name, (mtime, mtime))
    return names


def snapshot_ids(directory: Path) -> set[str]:
    return {m.group(1) for e in os.scandir(directory)
            if e.is_file(follow_symlinks=False) and (m := ID.search(e.name))}


def deploy(root: Path, env: dict, clock: str | None = None) -> subprocess.CompletedProcess:
    if clock:  # the id of this deployment, so that its own snapshot sorts first or last
        date = Path(env["PATH"].split(os.pathsep)[0]) / "date"
        date.write_text(
            f'#!/bin/sh\n[ "$*" = "-u +%Y%m%dT%H%M%SZ" ] && echo {clock} || exec {shutil.which("date")} "$@"\n'
        )
        date.chmod(0o755)
    result = subprocess.run(["sh", str(root / "deploy" / "vps-update.sh")], cwd=root, env=env,
                            text=True, capture_output=True, timeout=60, check=False)
    assert result.returncode == 0, result.stderr
    return result


def test_full_deploy_keeps_the_five_newest_snapshots_and_touches_nothing_else(backups):
    root, env, directory = backups
    old = [f"2026010{day}T120000Z-{day}00" for day in range(1, 8)]
    # The newest ids get the oldest mtimes: only the id may decide.
    names = {i: snapshot(directory, i, mtime=10_000 - 100 * n) for n, i in enumerate(old)}
    others = {"notes.txt", "terms.db.manual", "20260101T120000Z.deploy_commit",
              "db-diff.20260101T120000Z-100.json.bak", f"terms.20260101T120000Z-100.{SHA[:8]}.db"}
    for name in others:
        (directory / name).write_text(name)
    outside = root / "outside.txt"
    outside.write_text("keep")
    (directory / "20250102T000000Z-2.deploy_commit").symlink_to(outside)
    (directory / f"terms.20250101T000000Z-1.{SHA}.db").mkdir()
    others |= {"20250102T000000Z-2.deploy_commit", f"terms.20250101T000000Z-1.{SHA}.db"}

    result = deploy(root, env)

    present = set(os.listdir(directory))
    new = present - others - set().union(*names.values())
    assert len(snapshot_ids(directory)) == 5
    assert len(new) == 3
    assert present == others | new | set().union(*(names[i] for i in old[3:]))
    assert outside.read_text() == "keep"
    assert "backup retention: removed" in result.stdout and f"terms.{old[0]}.{SHA}.db" in result.stdout


@pytest.mark.parametrize(
    ("clock", "dropped"),
    [(None, {"20260101T000000Z-9", "20251201T000000Z-1"}),
     # A clock set back: this deployment's own snapshot is the oldest by id and still survives.
     ("19990101T000000Z", {"20251201T000000Z-1"})],
)
def test_snapshots_sort_by_id_with_the_pid_as_a_number_and_the_new_one_survives(backups, clock, dropped):
    root, env, directory = backups
    # One timestamp, three pids that order differently as text (9 > 10 > 100) and as numbers.
    old = ["20260301T000000Z-1", "20260201T000000Z-1", "20260101T000000Z-9",
           "20260101T000000Z-10", "20260101T000000Z-100", "20251201T000000Z-1"]
    for n, i in enumerate(old):
        snapshot(directory, i, mtime=10_000 - 100 * n)

    deploy(root, env, clock)

    left = snapshot_ids(directory)
    new = left - set(old)
    assert len(new) == 1 and (clock is None or new.pop().startswith("1999"))
    assert set(old) - left == dropped
    assert len(left) == 5 + (clock is not None)


def test_fewer_than_five_snapshots_are_left_alone(backups):
    root, env, directory = backups
    kept = snapshot(directory, "20260101T120000Z-1") | snapshot(directory, "20260102T120000Z-2")

    result = deploy(root, env)

    assert kept <= set(os.listdir(directory)) and len(snapshot_ids(directory)) == 3
    assert "backup retention: removed" not in result.stdout


@pytest.mark.parametrize("kind", ["missing", "empty"])
def test_a_missing_or_empty_directory_is_a_no_op(tmp_path, kind):
    target = tmp_path / kind
    if kind == "empty":
        target.mkdir()
    result = subprocess.run(
        ["sh", "-c", '. "$1"; backup_retention_prune "$2" 5 x', "sh",
         str(ROOT / "deploy" / "backup-retention.sh"), str(target)],
        text=True, capture_output=True, check=False)
    assert (result.returncode, result.stdout, result.stderr) == (0, "", "")


def _run_with_fd9_lock(root: Path, env: dict[str, str], command: list[str]) -> subprocess.CompletedProcess[str]:
    lock_path = root / ".deployments" / ".deployment.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    runner = (
        "import fcntl, os, subprocess, sys; "
        "fd = os.open(sys.argv[1], os.O_RDWR | os.O_CREAT, 0o600); "
        "os.dup2(fd, 9) if fd != 9 else None; "
        "os.close(fd) if fd != 9 else None; "
        "fcntl.flock(9, fcntl.LOCK_EX | fcntl.LOCK_NB); "
        "proc = subprocess.run(sys.argv[2:], pass_fds=(9,), capture_output=True, text=True, check=False); "
        "sys.stdout.write(proc.stdout); sys.stderr.write(proc.stderr); "
        "raise SystemExit(proc.returncode)"
    )
    return subprocess.run(
        [sys.executable, "-B", "-c", runner, str(lock_path), *command],
        cwd=root,
        env=env,
        text=True,
        capture_output=True,
        timeout=30,
        check=False,
    )


def _create_wal_devices_db(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=5.0)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE devices (id TEXT PRIMARY KEY, status TEXT NOT NULL)")
    conn.execute("INSERT INTO devices (id, status) VALUES (?, ?)", ("dev-1", "active"))
    conn.commit()
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    # Committed transaction kept in -wal (uncheckpointed) while connection remains open.
    conn.execute("INSERT INTO devices (id, status) VALUES (?, ?)", ("dev-2", "revoked"))
    conn.commit()
    return conn


def test_backup_sqlite_hot_backup_wal_uncheckpointed_and_permissions(tmp_path):
    root, env, *_ = _make_deploy_harness(tmp_path)
    devices_db = root / "state-api" / "devices.db"
    backup_dir = root / "state-api" / "backups"
    deployment_id = "20261207T120000Z-42"

    writer = _create_wal_devices_db(devices_db)
    try:
        wal_path = devices_db.with_name("devices.db-wal")
        assert wal_path.is_file() and wal_path.stat().st_size > 0

        result = _run_with_fd9_lock(
            root,
            env,
            [
                sys.executable,
                "-B",
                "scripts/deployment_manifest.py",
                "backup-sqlite",
                "--source",
                "state-api/devices.db",
                "--backup-dir",
                "state-api/backups",
                "--deployment-id",
                deployment_id,
            ],
        )
    finally:
        writer.close()

    assert result.returncode == 0, result.stderr
    printed = result.stdout.strip()
    backup_path = root / printed
    assert backup_path.parent == backup_dir
    assert (backup_dir.stat().st_mode & 0o777) == 0o700
    assert (backup_path.stat().st_mode & 0o777) == 0o600

    digest = hashlib.sha256(backup_path.read_bytes()).hexdigest()
    assert backup_path.name == f"devices.{deployment_id}.{digest}.db"

    with closing(sqlite3.connect(f"{backup_path.resolve().as_uri()}?mode=ro&immutable=1", uri=True)) as conn:
        assert conn.execute("PRAGMA quick_check").fetchall() == [("ok",)]
        rows = conn.execute("SELECT id, status FROM devices ORDER BY id").fetchall()
    assert rows == [("dev-1", "active"), ("dev-2", "revoked")]


def test_backup_sqlite_returns_zero_and_none_when_source_missing(tmp_path):
    root, env, *_ = _make_deploy_harness(tmp_path)
    result = _run_with_fd9_lock(
        root,
        env,
        [
            sys.executable,
            "-B",
            "scripts/deployment_manifest.py",
            "backup-sqlite",
            "--source",
            "state-api/devices.db",
            "--backup-dir",
            "state-api/backups",
            "--deployment-id",
            "20261207T120000Z-43",
        ],
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "none"
    assert not (root / "state-api" / "backups").exists()


def test_backup_sqlite_rejects_symlink_backup_dir(tmp_path):
    root, env, *_ = _make_deploy_harness(tmp_path)
    devices_db = root / "state-api" / "devices.db"
    writer = _create_wal_devices_db(devices_db)
    writer.close()

    outside = tmp_path / "outside"
    outside.mkdir()
    symlink_dir = root / "state-api" / "backups"
    symlink_dir.symlink_to(outside, target_is_directory=True)

    result = _run_with_fd9_lock(
        root,
        env,
        [
            sys.executable,
            "-B",
            "scripts/deployment_manifest.py",
            "backup-sqlite",
            "--source",
            "state-api/devices.db",
            "--backup-dir",
            "state-api/backups",
            "--deployment-id",
            "20261207T120000Z-44",
        ],
    )
    assert result.returncode != 0
    assert list(outside.iterdir()) == []

    with pytest.raises(ManifestError):
        backup_sqlite(devices_db, symlink_dir, "20261207T120000Z-44")
    assert list(outside.iterdir()) == []


def test_devices_backup_retention_prunes_old_snapshots_and_keeps_protected(tmp_path):
    backup_dir = tmp_path / "state-api" / "backups"
    backup_dir.mkdir(parents=True)
    old_ids = [f"2026010{day}T120000Z-{day}0" for day in range(1, 7)]
    for snap_id in old_ids:
        (backup_dir / f"devices.{snap_id}.{SHA}.db").write_text(snap_id, encoding="ascii")
    # Set-back clock id (oldest by timestamp) must still survive when passed as PROTECTED_ID.
    protected_id = "19990101T000000Z-99"
    (backup_dir / f"devices.{protected_id}.{SHA}.db").write_text(protected_id, encoding="ascii")

    result = subprocess.run(
        [
            "sh",
            "-c",
            '. "$1"; backup_retention_prune "$2" 5 "$3"',
            "sh",
            str(ROOT / "deploy" / "backup-retention.sh"),
            str(backup_dir),
            protected_id,
        ],
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    remaining = set(os.listdir(backup_dir))
    expected = {f"devices.{snap_id}.{SHA}.db" for snap_id in old_ids[1:]} | {
        f"devices.{protected_id}.{SHA}.db"
    }
    assert remaining == expected


def test_full_deploy_hot_backups_devices_db_isolated_and_rollback_does_not_overwrite(tmp_path):
    root, env, *_ = _make_deploy_harness(tmp_path / "success")
    devices_db = root / "state-api" / "devices.db"
    device_backups = root / "state-api" / "backups"
    device_backups.mkdir(parents=True)
    old_ids = [f"2026010{day}T120000Z-{day}" for day in range(1, 7)]
    for snap_id in old_ids:
        (device_backups / f"devices.{snap_id}.{SHA}.db").write_text(snap_id, encoding="ascii")

    writer = _create_wal_devices_db(devices_db)
    try:
        result = deploy(root, env)
    finally:
        writer.close()

    assert not list((root / "data" / "deployment-backups").glob("devices.*.db"))
    kept_files = sorted(device_backups.iterdir())
    assert len(kept_files) == 5
    assert (device_backups.stat().st_mode & 0o777) == 0o700
    old_names = {f"devices.{snap_id}.{SHA}.db" for snap_id in old_ids}
    new_files = [p for p in kept_files if p.name not in old_names]
    assert len(new_files) == 1
    assert (new_files[0].stat().st_mode & 0o777) == 0o600
    assert {p.name for p in kept_files} == {
        f"devices.{snap_id}.{SHA}.db" for snap_id in old_ids[2:]
    } | {new_files[0].name}
    with closing(sqlite3.connect(f"{new_files[0].resolve().as_uri()}?mode=ro&immutable=1", uri=True)) as conn:
        assert conn.execute("PRAGMA quick_check").fetchall() == [("ok",)]
        assert conn.execute("SELECT id, status FROM devices ORDER BY id").fetchall() == [
            ("dev-1", "active"),
            ("dev-2", "revoked"),
        ]
    assert "backup retention: removed" in result.stdout

    # Rollback after DB promotion failure must never overwrite state-api/devices.db.
    rb_root, rb_env, *_ = _make_deploy_harness(tmp_path / "rollback")
    rb_devices_db = rb_root / "state-api" / "devices.db"
    rb_writer = _create_wal_devices_db(rb_devices_db)
    rb_writer.execute("INSERT INTO devices (id, status) VALUES (?, ?)", ("dev-live", "revoked-in-window"))
    rb_writer.commit()
    rb_writer.close()
    before_stat = rb_devices_db.stat()
    rb_env["WUWATERM_FAIL_STEP"] = "smoke"
    failed = subprocess.run(
        ["sh", str(rb_root / "deploy" / "vps-update.sh")],
        cwd=rb_root,
        env=rb_env,
        text=True,
        capture_output=True,
        timeout=60,
        check=False,
    )
    assert failed.returncode == 97
    after_stat = rb_devices_db.stat()
    assert (after_stat.st_ino, after_stat.st_mtime_ns) == (before_stat.st_ino, before_stat.st_mtime_ns)
    with closing(sqlite3.connect(f"{rb_devices_db.resolve().as_uri()}?mode=ro", uri=True)) as conn:
        assert conn.execute("SELECT id, status FROM devices ORDER BY id").fetchall() == [
            ("dev-1", "active"),
            ("dev-2", "revoked"),
            ("dev-live", "revoked-in-window"),
        ]
    assert len(list((rb_root / "state-api" / "backups").glob("devices.*.db"))) == 1


def test_backup_sqlite_falls_back_to_container_when_host_lacks_read_permission(
    monkeypatch, tmp_path
):
    if os.geteuid() == 0:
        pytest.skip("root bypasses POSIX 0000 read checks")
    root, env, *_ = _make_deploy_harness(tmp_path)
    devices_db = root / "state-api" / "devices.db"
    writer = _create_wal_devices_db(devices_db)
    writer.close()

    shadow_copy = tmp_path / "container-devices.db"
    shutil.copy2(devices_db, shadow_copy)
    devices_db.chmod(0o000)

    fake_bin = Path(env["PATH"].split(os.pathsep)[0])
    fake_docker = fake_bin / "docker"
    fake_docker.write_text(
        "#!/bin/sh\n"
        "set -eu\n"
        'if [ "$1" = inspect ]; then\n'
        f"  printf 'true\\twuwaterm-runtime:old\\t[{{\"Type\":\"bind\",\"Source\":\"{devices_db.parent}\",\"Destination\":\"/app/state-api\"}}]\\n'\n"
        "  exit 0\n"
        "fi\n"
        'if [ "$1" = exec ] && [ "$2" = wuwaterm-api ]; then\n'
        "  shift 4\n"
        '  script="$1"\n'
        f'  exec "{sys.executable}" -c "$script" "{shadow_copy}"\n'
        "fi\n"
        "exit 2\n",
        encoding="utf-8",
    )
    fake_docker.chmod(0o755)
    monkeypatch.setenv("PATH", env["PATH"])

    try:
        backup_path = backup_sqlite(
            devices_db,
            root / "state-api" / "backups",
            "20261207T120000Z-55",
        )
    finally:
        devices_db.chmod(0o600)

    assert backup_path is not None and backup_path.is_file()
    assert (backup_path.stat().st_mode & 0o777) == 0o600
    with closing(
        sqlite3.connect(f"{backup_path.resolve().as_uri()}?mode=ro&immutable=1", uri=True)
    ) as conn:
        assert conn.execute("PRAGMA quick_check").fetchall() == [("ok",)]
        assert conn.execute("SELECT id, status FROM devices ORDER BY id").fetchall() == [
            ("dev-1", "active"),
            ("dev-2", "revoked"),
        ]
