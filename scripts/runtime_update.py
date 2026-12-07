#!/usr/bin/env python3
# WUWATERM-LEGACY-ADMISSION-FINGERPRINT: v2
"""Transactional runtime-only updater for the two serving containers.

This path deliberately keeps ``data/terms.db`` out of the transaction.  It
updates the runtime image and the immutable deployment pointer while treating
the existing database as a read-only binding that must remain byte-identical.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

CODE_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(CODE_ROOT))
sys.path.insert(0, str(CODE_ROOT / "src"))
sys.dont_write_bytecode = True

from scripts import deployment_admission  # noqa: E402
from scripts.deployment_manifest import (  # noqa: E402
    DataIdentity,
    ManifestError,
    build_manifest,
    file_stat_identity,
    has_sqlite_sidecars,
    normalize_kb_env_path,
    read_data_identity,
    read_db_provenance,
    resolve_env_kb_setting,
    validate_kb_relpath,
    verify_commit_pointer,
    verify_manifest,
    write_manifest,
)
from scripts.full_update import full_journal_exists  # noqa: E402


# Where data/, .deployments/ and .deploy_commit live: the checkout itself, or
# the base directory above `releases/rN`.
ROOT = deployment_admission.state_root(CODE_ROOT)

COMMIT_RE = re.compile(r"^[0-9a-f]{40}$")
IMAGE_ID_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
JOURNAL_NAME = ".runtime-transaction.json"
# The record gained `old_bot_present`. Closed (`committed` / `rolled_back`)
# records remain in `.deployments/`, so `_load_journal` accepts both
# `JOURNAL_KEYS` and `LEGACY_JOURNAL_KEYS` so upgraded hosts do not deadlock on
# admission or `--check-runtime-journal`. An open record without
# `old_bot_present` still demands recovery, and `_recovery` refuses it as
# `recovery_tool_mismatch` alongside `tool_hash` so `scripts/legacy_recovery.py`
# restores the tool of its own source commit.
JOURNAL_SCHEMA_VERSION = 1
RUNTIME_BACKUP_SENTINEL = "none"
SERVICES = ("wuwaterm-api",)
CONTAINERS = {"wuwaterm-api": "wuwaterm-api"}
LEGACY_BOT_CONTAINER = "wuwaterm-bot"
# The journal keeps the historical old_bot_* keys so upgraded hosts can still
# read closed pre-decoupling records, while new transactions only manage
# wuwaterm-api and refuse to run while a legacy wuwaterm-bot container is up.
_SURFACE_RUNNING_KEYS = {
    "wuwaterm-api": "old_api_running",
}
JOURNAL_KEYS = {
    "schema_version",
    "mode",
    "status",
    "phase",
    "transaction_id",
    "source_commit",
    "target_image_ref",
    "target_image_id",
    "target_image_digest",
    "target_image_revision",
    "old_pointer",
    "old_manifest_path",
    "old_image_ref",
    "old_image_id",
    "old_bot_present",
    "old_bot_running",
    "old_api_running",
    "rollback_image_ref",
    "db_sha256",
    "db_stat",
    "tool_hash",
}
LEGACY_JOURNAL_KEYS = JOURNAL_KEYS - {"old_bot_present"}
DUAL_DB_JOURNAL_KEYS = JOURNAL_KEYS | {"knowledge_db"}
KB_JOURNAL_KEYS = frozenset({"path", "sha256", "stat", "terms_db_revision", "active"})
_CONTAINER_KB_PROBE_SCRIPT = """
import hashlib, os, sqlite3, sys
from contextlib import closing
from pathlib import Path
from wuwaterm.knowledge_db import (
    EXPECTED_KB_ALL_TABLES,
    KB_SCHEMA_VERSION,
    KnowledgeBaseReader,
)

expected_path_raw, expected_sha, expected_rev = sys.argv[1], sys.argv[2], sys.argv[3]
env_raw = (os.environ.get("WUWATERM_API_KNOWLEDGE_DB_PATH") or "").strip()
if not env_raw:
    raise SystemExit(2)
expected_path = Path(expected_path_raw)
env_path = Path(env_raw)
if not env_path.is_absolute():
    env_path = Path("/app") / env_path
if expected_path.is_symlink() or not expected_path.is_file():
    raise SystemExit(3)
if env_path.resolve() != expected_path.resolve():
    raise SystemExit(4)
if any(
    expected_path.with_name(expected_path.name + suffix).exists()
    or expected_path.with_name(expected_path.name + suffix).is_symlink()
    for suffix in ("-wal", "-shm", "-journal")
):
    raise SystemExit(5)
digest = hashlib.sha256()
with expected_path.open("rb") as stream:
    for chunk in iter(lambda: stream.read(1024 * 1024), b""):
        digest.update(chunk)
if digest.hexdigest() != expected_sha:
    raise SystemExit(6)
uri = f"{expected_path.resolve().as_uri()}?mode=ro&immutable=1"
with closing(sqlite3.connect(uri, uri=True)) as conn:
    conn.execute("PRAGMA query_only = ON;")
    integrity = tuple(str(row[0]) for row in conn.execute("PRAGMA integrity_check"))
    if integrity != ("ok",):
        raise SystemExit(7)
    tables = {
        str(row[0])
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
    }
    if tables != EXPECTED_KB_ALL_TABLES:
        raise SystemExit(8)
    meta = {
        str(row[0]): str(row[1])
        for row in conn.execute(
            "SELECT key, value FROM kb_metadata WHERE key IN ('kb_schema_version', 'terms_db_revision')"
        )
    }
    if meta.get("kb_schema_version") != KB_SCHEMA_VERSION:
        raise SystemExit(9)
    if meta.get("terms_db_revision") != expected_rev:
        raise SystemExit(10)
with KnowledgeBaseReader(expected_path, expected_terms_db_revision=expected_rev):
    pass
""".strip()
EXPECTED_DB_SCHEMA = {
    "metadata": (
        ("key", "TEXT", 0, 1),
        ("value", "TEXT", 1, 0),
    ),
    "terms": (
        ("id", "INTEGER", 0, 1),
        ("category", "TEXT", 1, 0),
        ("source_file", "TEXT", 1, 0),
        ("source_id", "TEXT", 1, 0),
        ("text_key", "TEXT", 1, 0),
        ("zh", "TEXT", 1, 0),
        ("en", "TEXT", 1, 0),
        ("zh_norm", "TEXT", 1, 0),
        ("en_norm", "TEXT", 1, 0),
        ("pinyin", "TEXT", 1, 0),
        ("pinyin_abbrev", "TEXT", 1, 0),
        ("priority", "INTEGER", 1, 0),
    ),
}
EXPECTED_DB_INDEXES = {
    "metadata": {"sqlite_autoindex_metadata_1": (1, "pk")},
    "terms": {
        "idx_terms_category": (0, "c"),
        "idx_terms_pinyin": (0, "c"),
        "idx_terms_en_norm": (0, "c"),
        "idx_terms_zh_norm": (0, "c"),
        "sqlite_autoindex_terms_1": (1, "u"),
    },
}
# Machine-readable recovery outcome, the same one-line grammar
# `scripts/full_update.py` prints for `recover --settle-result`:
# `settle-result v1 kind=<kind> pointer=<absent|present:SHA>`. The runtime
# record has no `no-journal` answer (a missing record is not a recovery), so
# the kinds here are `old-verified` (the rollback this run completed),
# `new-verified` (the committed binding it re-proved) and `failed`, which
# always accompanies a non-zero exit.
SETTLE_RESULT_PREFIX = "settle-result v1"

_settle_result = False
_termination_requested = False
_in_rollback = False
_termination_signal: int | None = None


class RuntimeUpdateError(RuntimeError):
    """An intentionally terse, non-sensitive transaction failure."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _on_termination(signum: int, _frame: object) -> None:
    global _termination_requested, _termination_signal
    if _in_rollback:
        return
    _termination_requested = True
    _termination_signal = signum


def _check_termination() -> None:
    if _termination_requested:
        raise RuntimeUpdateError("interrupted")


def _subprocess_options(
    *, env: dict[str, str] | None = None, timeout: float = 300.0
) -> dict[str, Any]:
    options: dict[str, Any] = {
        "cwd": CODE_ROOT,
        "env": env,
        "text": True,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
    }
    # FD 9 is held by vps-update.sh. Passing it to every external child keeps
    # the deployment lock held if this process dies while Docker is mutating.
    if os.name == "posix":
        options["pass_fds"] = (9,)
        options["start_new_session"] = True
    return options


def _terminate_process(process: subprocess.Popen[str]) -> tuple[str, str]:
    if os.name == "posix":
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            return process.communicate(timeout=5.0)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            return process.communicate()
    process.kill()
    return process.communicate()


def _execute(
    command: list[str], *, env: dict[str, str] | None = None, timeout: float = 300.0
) -> tuple[int, str, str]:
    process = subprocess.Popen(command, **_subprocess_options(env=env, timeout=timeout))
    deadline = time.monotonic() + timeout
    try:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(command, timeout)
            try:
                stdout, stderr = process.communicate(timeout=min(1.0, remaining))
                break
            except subprocess.TimeoutExpired:
                if _termination_requested and not _in_rollback:
                    _terminate_process(process)
                    raise RuntimeUpdateError("interrupted") from None
    except subprocess.TimeoutExpired:
        stdout, stderr = _terminate_process(process)
        raise RuntimeUpdateError("command_timeout") from None
    return process.returncode, stdout, stderr


def _run(
    command: list[str], *, env: dict[str, str] | None = None, timeout: float = 300.0
) -> str:
    try:
        returncode, stdout, _stderr = _execute(
            command, env=env, timeout=timeout
        )
    except OSError:
        raise RuntimeUpdateError("command_unavailable") from None
    if returncode != 0:
        raise RuntimeUpdateError("command_failed")
    _check_termination()
    return stdout.strip()


def _run_quiet(
    command: list[str], *, env: dict[str, str] | None = None, timeout: float = 300.0
) -> bool:
    try:
        returncode, _stdout, _stderr = _execute(
            command, env=env, timeout=timeout
        )
    except (OSError, RuntimeUpdateError):
        return False
    if returncode != 0:
        return False
    _check_termination()
    return True


def _run_output(
    command: list[str], *, env: dict[str, str] | None = None, allow_empty: bool = False
) -> str:
    output = _run(command, env=env, timeout=60.0)
    if "\n" in output or not output:
        if allow_empty and not output:
            return output
        raise RuntimeUpdateError("invalid_command_output")
    return output


def _commit(value: object) -> str:
    if type(value) is not str or not COMMIT_RE.fullmatch(value):
        raise RuntimeUpdateError("invalid_commit")
    return value


def _image_id(value: object) -> str:
    if type(value) is not str or not IMAGE_ID_RE.fullmatch(value):
        raise RuntimeUpdateError("invalid_image_id")
    return value


def _journal_path() -> Path:
    return ROOT / ".deployments" / JOURNAL_NAME


def _require_held_lock() -> None:
    try:
        deployment_admission.require_lock(ROOT)
    except deployment_admission.AdmissionError:
        raise RuntimeUpdateError("deployment_lock_missing") from None


def _fsync_directory(path: Path) -> None:
    flags = os.O_RDONLY
    if hasattr(os, "O_DIRECTORY"):
        flags |= os.O_DIRECTORY
    fd = os.open(path, flags)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    encoded = (json.dumps(payload, ensure_ascii=True, sort_keys=True, indent=2) + "\n").encode(
        "ascii"
    )
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    temporary_path = Path(temporary)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary_path, 0o600)
        os.replace(temporary_path, path)
        _fsync_directory(path.parent)
    finally:
        temporary_path.unlink(missing_ok=True)


def _set_journal(journal: dict[str, Any], *, phase: str, status: str | None = None) -> None:
    journal["phase"] = phase
    if status is not None:
        journal["status"] = status
    _write_json_atomic(_journal_path(), journal)


def _load_journal(path: Path | None = None) -> dict[str, Any]:
    path = _journal_path() if path is None else path
    if not path.is_file() or path.is_symlink():
        raise RuntimeUpdateError("invalid_journal")
    try:
        payload = json.loads(path.read_text(encoding="ascii"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        raise RuntimeUpdateError("invalid_journal") from None
    if type(payload) is not dict or set(payload) not in (
        JOURNAL_KEYS,
        LEGACY_JOURNAL_KEYS,
        DUAL_DB_JOURNAL_KEYS,
    ):
        raise RuntimeUpdateError("invalid_journal")
    if type(payload["schema_version"]) is not int or payload["schema_version"] != JOURNAL_SCHEMA_VERSION:
        raise RuntimeUpdateError("invalid_journal")
    if type(payload["mode"]) is not str or payload["mode"] != "runtime-only":
        raise RuntimeUpdateError("invalid_journal")
    if type(payload["status"]) is not str or payload["status"] not in {
        "active",
        "unresolved",
        "rolled_back",
        "committed",
    }:
        raise RuntimeUpdateError("invalid_journal")
    if type(payload["phase"]) is not str or payload["phase"] not in {
        "prepared",
        "rollback_tag",
        "image_build",
        "image_ready",
        "stopping",
        "starting",
        "health",
        "manifest",
        "pointer",
        "rollback_quiesce",
        "rollback_restore",
        "recovery_rollback_tag",
        "rollback_pointer",
        "rolled_back",
        "committed",
        "recovery_quiesce",
        "recovery_restore",
        "recovery_pointer",
        "recovered",
        "unresolved",
    }:
        raise RuntimeUpdateError("invalid_journal")
    _commit(payload["source_commit"])
    _commit(payload["old_pointer"])
    if type(payload["old_manifest_path"]) is not str:
        raise RuntimeUpdateError("invalid_journal")
    old_manifest_name = payload["old_manifest_path"].split("/")[-1]
    if not old_manifest_name.endswith(".json"):
        raise RuntimeUpdateError("invalid_journal")
    _commit(old_manifest_name.removesuffix(".json"))
    if type(payload["transaction_id"]) is not str or not re.fullmatch(
        r"[0-9a-f]{12}-[0-9]+", payload["transaction_id"]
    ):
        raise RuntimeUpdateError("invalid_journal")
    if payload["target_image_ref"] != f"wuwaterm-runtime:{payload['source_commit']}":
        raise RuntimeUpdateError("invalid_journal")
    if payload["target_image_revision"] != payload["source_commit"]:
        raise RuntimeUpdateError("invalid_journal")
    _image_id(payload["old_image_id"])
    _image_id(payload["target_image_id"])
    if (
        type(payload["old_bot_running"]) is not bool
        or type(payload["old_api_running"]) is not bool
    ):
        raise RuntimeUpdateError("invalid_journal")
    if "old_bot_present" in payload:
        if type(payload["old_bot_present"]) is not bool:
            raise RuntimeUpdateError("invalid_journal")
        # A running container is a present one; the two records cannot disagree.
        if payload["old_bot_running"] and not payload["old_bot_present"]:
            raise RuntimeUpdateError("invalid_journal")
    if type(payload["target_image_digest"]) is not str or not payload["target_image_digest"]:
        raise RuntimeUpdateError("invalid_journal")
    if type(payload["db_sha256"]) is not str or not re.fullmatch(
        r"[0-9a-f]{64}", payload["db_sha256"]
    ):
        raise RuntimeUpdateError("invalid_journal")
    if type(payload["db_stat"]) is not dict or set(payload["db_stat"]) != {
        "ino",
        "size",
        "mtime_ns",
        "ctime_ns",
    }:
        raise RuntimeUpdateError("invalid_journal")
    if any(
        type(payload["db_stat"][key]) is not int
        or payload["db_stat"][key] < 0
        for key in payload["db_stat"]
    ):
        raise RuntimeUpdateError("invalid_journal")
    if type(payload["old_manifest_path"]) is not str or payload["old_manifest_path"] != (
        f".deployments/{payload['old_pointer']}.json"
    ):
        raise RuntimeUpdateError("invalid_journal")
    if type(payload["old_image_ref"]) is not str or type(payload["target_image_ref"]) is not str:
        raise RuntimeUpdateError("invalid_journal")
    if type(payload["rollback_image_ref"]) is not str or not re.fullmatch(
        r"wuwaterm-runtime:rollback-runtime-[0-9a-f]{12}-[0-9]+",
        payload["rollback_image_ref"],
    ):
        raise RuntimeUpdateError("invalid_journal")
    if type(payload["tool_hash"]) is not str or not re.fullmatch(
        r"[0-9a-f]{64}", payload["tool_hash"]
    ):
        raise RuntimeUpdateError("invalid_journal")
    if "knowledge_db" in payload:
        kb = payload["knowledge_db"]
        if type(kb) is not dict or set(kb) != KB_JOURNAL_KEYS:
            raise RuntimeUpdateError("invalid_journal")
        try:
            validate_kb_relpath(kb["path"])
        except ManifestError:
            raise RuntimeUpdateError("invalid_journal") from None
        if type(kb["sha256"]) is not str or not re.fullmatch(r"[0-9a-f]{64}", kb["sha256"]):
            raise RuntimeUpdateError("invalid_journal")
        if type(kb["stat"]) is not dict or set(kb["stat"]) != {
            "ino",
            "size",
            "mtime_ns",
            "ctime_ns",
        }:
            raise RuntimeUpdateError("invalid_journal")
        if any(
            type(kb["stat"][key]) is not int or kb["stat"][key] < 0
            for key in kb["stat"]
        ):
            raise RuntimeUpdateError("invalid_journal")
        if type(kb["terms_db_revision"]) is not str or not re.fullmatch(
            r"[0-9a-f]{64}", kb["terms_db_revision"]
        ):
            raise RuntimeUpdateError("invalid_journal")
        if type(kb["active"]) is not bool:
            raise RuntimeUpdateError("invalid_journal")
    return payload


def _tool_hash() -> str:
    digest = hashlib.sha256()
    for relative in (
        "deploy/vps-update.sh",
        "deploy/docker-compose.yml",
        "scripts/deployment_manifest.py",
        "scripts/runtime_update.py",
        "scripts/deployment_admission.py",
    ):
        path = CODE_ROOT / relative
        if not path.is_file() or path.is_symlink():
            raise RuntimeUpdateError("tool_missing")
        digest.update(relative.encode("ascii"))
        digest.update(path.read_bytes())
    return digest.hexdigest()


def _db_stat(path: Path) -> dict[str, int]:
    return file_stat_identity(path)


def _has_sidecars(path: Path) -> bool:
    return has_sqlite_sidecars(path)


def _database_snapshot(*, kb_relpath: str | None = None) -> DataIdentity:
    data_root = ROOT / "data"
    if not data_root.is_dir() or data_root.is_symlink():
        raise RuntimeUpdateError("invalid_database")
    path = data_root / "terms.db"
    if not path.is_file() or path.is_symlink():
        raise RuntimeUpdateError("invalid_database")
    if _has_sidecars(path):
        raise RuntimeUpdateError("database_sidecar")
    try:
        before_stat = _db_stat(path)
        read_db_provenance(path, immutable=True)
        database_uri = f"{path.resolve().as_uri()}?mode=ro&immutable=1"
        connection = sqlite3.connect(database_uri, uri=True)
        try:
            integrity = tuple(
                str(row[0]) for row in connection.execute("PRAGMA integrity_check")
            )
            tables = tuple(
                str(row[0])
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name"
                )
            )
            schema_errors = []
            for table, expected_columns in EXPECTED_DB_SCHEMA.items():
                actual_columns = tuple(
                    (
                        str(row[1]),
                        str(row[2]),
                        int(row[3]),
                        int(row[5]),
                    )
                    for row in connection.execute(f"PRAGMA table_info({table})")
                )
                if actual_columns != expected_columns:
                    schema_errors.append(table)
                actual_indexes = {
                    str(row[1]): (int(row[2]), str(row[3]))
                    for row in connection.execute(f"PRAGMA index_list({table})")
                }
                if actual_indexes != EXPECTED_DB_INDEXES[table]:
                    schema_errors.append(f"{table}:indexes")
        finally:
            connection.close()
    except (OSError, sqlite3.Error, ManifestError):
        raise RuntimeUpdateError("invalid_database") from None
    if (
        integrity != ("ok",)
        or tables != ("metadata", "terms")
        or schema_errors
    ):
        raise RuntimeUpdateError("invalid_database")
    try:
        identity = read_data_identity(ROOT, kb_relpath=kb_relpath)
    except ManifestError as exc:
        raise RuntimeUpdateError(exc.code or "invalid_database") from None
    if before_stat != identity.terms_stat:
        raise RuntimeUpdateError("database_changed")
    if _has_sidecars(path):
        raise RuntimeUpdateError("database_sidecar")
    return identity


def _assert_database_unchanged(snapshot: DataIdentity) -> None:
    kb_relpath = snapshot.knowledge.relpath if snapshot.knowledge is not None else None
    current = _database_snapshot(kb_relpath=kb_relpath)
    if (
        current.terms_sha256 != snapshot.terms_sha256
        or current.terms_stat != snapshot.terms_stat
    ):
        raise RuntimeUpdateError("database_changed")
    if snapshot.knowledge is not None:
        if current.knowledge is None or current.knowledge != snapshot.knowledge:
            raise RuntimeUpdateError("knowledge_database_changed")


def _git_preflight() -> str:
    if _run_output(
        ["git", "status", "--porcelain", "--untracked-files=all"], allow_empty=True
    ):
        raise RuntimeUpdateError("dirty_checkout")
    _run(["git", "fetch", "--quiet", "origin", "main:refs/remotes/origin/main"])
    head = _commit(_run_output(["git", "rev-parse", "HEAD"]))
    remote = _commit(_run_output(["git", "rev-parse", "refs/remotes/origin/main"]))
    if head != remote:
        raise RuntimeUpdateError("head_mismatch")
    return head


def _docker_inspect(fmt: str, container: str) -> str:
    return _run_output(["docker", "inspect", "--format", fmt, container])


def _image_inspect(fmt: str, reference: str) -> str:
    return _run_output(["docker", "image", "inspect", "--format", fmt, reference])


def _container_binding(
    service: str,
    *,
    expected_ref: str,
    expected_image_id: str,
    expected_revision: str,
) -> None:
    if _docker_inspect("{{.State.Running}}", service) != "true":
        raise RuntimeUpdateError("service_not_running")
    _container_image_binding(
        service,
        expected_ref=expected_ref,
        expected_image_id=expected_image_id,
        expected_revision=expected_revision,
    )


def _container_image_binding(
    service: str,
    *,
    expected_ref: str,
    expected_image_id: str,
    expected_revision: str,
) -> None:
    """Image, reference, mount and revision checks, without a running state.

    A stopped surface still has to carry the release its deployment published,
    so the same checks apply; only the "is it running" part is separate.
    """

    actual_id = _image_id(_docker_inspect("{{.Image}}", service))
    actual_ref = _docker_inspect("{{.Config.Image}}", service)
    if actual_id != expected_image_id or actual_ref != expected_ref:
        raise RuntimeUpdateError("service_binding_mismatch")
    mounts_raw = _docker_inspect("{{json .Mounts}}", service)
    try:
        mounts = json.loads(mounts_raw)
    except (TypeError, json.JSONDecodeError):
        raise RuntimeUpdateError("mount_mismatch") from None
    if type(mounts) is not list or any(type(item) is not dict for item in mounts):
        raise RuntimeUpdateError("mount_mismatch")
    data_mounts = [item for item in mounts if item.get("Destination") == "/app/data"]
    if len(data_mounts) != 1:
        raise RuntimeUpdateError("mount_mismatch")
    mount = data_mounts[0]
    data_root = str((ROOT / "data").resolve())
    if not (
        mount.get("Type") == "bind"
        and mount.get("Source") == data_root
        and mount.get("Destination") == "/app/data"
        and mount.get("RW") is False
        and mount.get("Mode") == "ro"
    ):
        raise RuntimeUpdateError("mount_mismatch")
    revision = _image_inspect(
        "{{index .Config.Labels \"org.opencontainers.image.revision\"}}",
        expected_ref,
    )
    if revision != expected_revision:
        raise RuntimeUpdateError("image_revision_mismatch")


def _image_binding(reference: str) -> tuple[str, str, str]:
    image_id = _image_id(_image_inspect("{{.Id}}", reference))
    revision = _commit(
        _image_inspect("{{index .Config.Labels \"org.opencontainers.image.revision\"}}", reference)
    )
    try:
        digest = _image_inspect(
            "{{if .RepoDigests}}{{index .RepoDigests 0}}{{else}}{{.Id}}{{end}}",
            reference,
        )
    except RuntimeUpdateError:
        digest = image_id
    if not digest:
        digest = image_id
    return image_id, digest, revision


def _observe(container: str, fmt: str) -> str | None:
    """One `docker inspect` field, or None when the daemon PROVES absence.

    A nonzero answer is only absence when the daemon says the object does not
    exist. Any other failure is an observation failure: this module refuses
    rather than recording an unreadable surface as stopped.
    """

    try:
        returncode, stdout, stderr = _execute(
            ["docker", "inspect", "--format", fmt, container]
        )
    except OSError:
        raise RuntimeUpdateError("command_unavailable") from None
    if returncode != 0:
        if re.search(r"no such (?:object|container)", stderr, re.IGNORECASE):
            return None
        raise RuntimeUpdateError("inspect_failed")
    return stdout.strip()


def _surface_state(container: str) -> tuple[bool, str, str] | None:
    """Observed (running, image id, Config.Image), or None when absent."""

    running = _observe(container, "{{.State.Running}}")
    if running is None:
        return None
    if running not in ("true", "false"):
        raise RuntimeUpdateError("invalid_command_output")
    image = _observe(container, "{{.Image}}")
    reference = _observe(container, "{{.Config.Image}}")
    if not image or not reference:
        raise RuntimeUpdateError("invalid_command_output")
    return running == "true", _image_id(image), reference


def _observed_surfaces() -> dict[str, tuple[bool, str, str] | None]:
    return {service: _surface_state(CONTAINERS[service]) for service in SERVICES}


def _present_surfaces() -> dict[str, bool]:
    """Which surface objects exist right now, running or not."""

    return {
        service: _surface_state(CONTAINERS[service]) is not None
        for service in SERVICES
    }


def _health_surface(_journal: dict[str, Any]) -> str:
    """The running API container that mounts the terminology database read-only."""

    return "wuwaterm-api"


def _preflight_legacy_bot() -> bool:
    """Inspect any legacy in-Core wuwaterm-bot container before mutating state.

    A running legacy wuwaterm-bot fails closed with migration guidance to the
    standalone WuwaTerm-Telegram product. A stopped legacy container is left
    untouched with a manual-cleanup notice so wuwaterm-api upgrades proceed
    without depending on a Compose `wuwaterm` service.
    """

    bot_state = _surface_state(LEGACY_BOT_CONTAINER)
    if bot_state is None:
        return False
    if bot_state[0]:
        print(
            "refusing runtime-only deployment: legacy wuwaterm-bot container is "
            "running; stop it and migrate to standalone WuwaTerm-Telegram "
            "(https://github.com/My-Denia/WuwaTerm-Telegram) before upgrading.",
            file=sys.stderr,
        )
        raise RuntimeUpdateError("legacy_bot_running")
    _human(
        "note: stopped legacy wuwaterm-bot container detected; leaving it "
        "untouched while upgrading wuwaterm-api "
        "(you can remove it manually with: docker rm wuwaterm-bot)"
    )
    return True


def _recorded_presence(journal: dict[str, Any]) -> dict[str, bool]:
    """Which managed surface objects existed when the transaction began.

    The API is the sole managed surface, so it was present by construction.
    Open historical journals written before `old_bot_present` still fail as
    `recovery_tool_mismatch` so historical-source recovery handles them.
    """

    if "old_bot_present" not in journal:
        raise RuntimeUpdateError("recovery_tool_mismatch")
    if journal["old_bot_running"]:
        raise RuntimeUpdateError("recovery_tool_mismatch")
    return {"wuwaterm-api": True}


def _surface_flags(journal: dict[str, Any]) -> dict[str, bool]:
    """Which surfaces this transaction is responsible for running."""

    return {service: journal[_SURFACE_RUNNING_KEYS[service]] for service in SERVICES}


def _assert_running_surface(
    service: str, *, expected_ref: str, expected_image_id: str, expected_revision: str
) -> None:
    _container_binding(
        CONTAINERS[service],
        expected_ref=expected_ref,
        expected_image_id=expected_image_id,
        expected_revision=expected_revision,
    )


def _assert_bound_surface(
    service: str,
    running: bool,
    *,
    expected_ref: str,
    expected_image_id: str,
    expected_revision: str,
) -> None:
    """Verify the binding; require the running state only where it was recorded."""

    if running:
        _assert_running_surface(
            service,
            expected_ref=expected_ref,
            expected_image_id=expected_image_id,
            expected_revision=expected_revision,
        )
        return
    _container_image_binding(
        CONTAINERS[service],
        expected_ref=expected_ref,
        expected_image_id=expected_image_id,
        expected_revision=expected_revision,
    )


def _assert_surfaces(
    journal: dict[str, Any],
    *,
    expected_ref: str,
    expected_image_id: str,
    expected_revision: str,
) -> None:
    """Verify each surface against the state this transaction recorded.

    The deployment never decides which surfaces serve, and it never decides
    which ones exist: it preserves what it found. So a surface recorded
    RUNNING must run exactly the expected image and reference, one recorded
    STOPPED must not be running - while its object, if it exists at all,
    already carries the new binding - and one recorded ABSENT must still be
    absent. The API is the surface the HTTP contract lives on, so it must be
    running; a host that retired the in-Core bot is a supported shape, a host
    with no API is not.
    """

    if "old_bot_present" not in journal:
        raise RuntimeUpdateError("recovery_tool_mismatch")
    if journal["old_bot_running"]:
        raise RuntimeUpdateError("recovery_tool_mismatch")
    flags = _surface_flags(journal)
    present = _recorded_presence(journal)
    observed = _observed_surfaces()
    for service in SERVICES:
        state = observed[service]
        if state is None:
            if present[service]:
                raise RuntimeUpdateError("service_not_running")
            continue
        if not present[service]:
            # Recorded absent, but an object is there: nothing this
            # transaction did explains it, so the recorded shape is unproven.
            raise RuntimeUpdateError("service_state_mismatch")
        if state[1] != expected_image_id or state[2] != expected_ref:
            raise RuntimeUpdateError("service_binding_mismatch")
        if state[0] != flags[service]:
            raise RuntimeUpdateError("service_state_mismatch")
        if not state[0] and service == "wuwaterm-api":
            raise RuntimeUpdateError("service_not_running")
        _assert_bound_surface(
            service,
            state[0],
            expected_ref=expected_ref,
            expected_image_id=expected_image_id,
            expected_revision=expected_revision,
        )


def _assert_published_surfaces(
    *, expected_ref: str, expected_image_id: str, expected_revision: str
) -> dict[str, bool]:
    """Verify every PRESENT surface carries the published binding.

    Returns which surfaces are running. Used before a mutation and by the
    idempotent path, where there is no journal to compare a recorded state
    against: what is certified is that nothing present runs anything else.
    """

    observed = _observed_surfaces()
    flags: dict[str, bool] = {}
    for service in SERVICES:
        state = observed[service]
        if state is None:
            if service == "wuwaterm-api":
                raise RuntimeUpdateError("service_not_running")
            flags[service] = False
            continue
        if state[1] != expected_image_id or state[2] != expected_ref:
            raise RuntimeUpdateError("service_binding_mismatch")
        _assert_bound_surface(
            service,
            state[0],
            expected_ref=expected_ref,
            expected_image_id=expected_image_id,
            expected_revision=expected_revision,
        )
        flags[service] = state[0]
    if not flags["wuwaterm-api"]:
        raise RuntimeUpdateError("service_not_running")
    return flags


def _observed_service_ref(allowed_refs: set[str]) -> tuple[str, dict[str, bool]]:
    """The published reference this host serves from, plus its running flags.

    Only surface references matter here, and only a RUNNING surface serves;
    a stopped or absent surface cannot name the published release by itself.
    """

    observed = _observed_surfaces()
    refs = {
        state[2]
        for state in observed.values()
        if state is not None
    }
    running = {service: bool(state and state[0]) for service, state in observed.items()}
    if not any(running.values()):
        raise RuntimeUpdateError("service_not_running")
    if not refs or refs - allowed_refs:
        raise RuntimeUpdateError("service_binding_mismatch")
    serving = {state[2] for state in observed.values() if state is not None and state[0]}
    if len(serving) != 1:
        raise RuntimeUpdateError("service_binding_mismatch")
    return serving.pop(), running


def _assert_directories() -> None:
    deployments = ROOT / ".deployments"
    if not deployments.is_dir() or deployments.is_symlink():
        raise RuntimeUpdateError("deployment_metadata_missing")
    env_file = ROOT / ".env"
    if (
        not env_file.is_file()
        or env_file.is_symlink()
        or env_file.stat().st_mode & 0o777 != 0o600
    ):
        raise RuntimeUpdateError("invalid_env_permissions")
    for relative in ("state", "state-api"):
        path = ROOT / relative
        if not path.is_dir() or path.is_symlink():
            raise RuntimeUpdateError("state_directory_missing")
    if (ROOT / "state" / "api" / "devices.db").exists():
        raise RuntimeUpdateError("legacy_device_store")


def _manifest(path: Path, *, immutable: bool = True) -> dict[str, Any]:
    if not path.is_file() or path.is_symlink():
        raise RuntimeUpdateError("invalid_manifest")
    if path.stat().st_mode & 0o222:
        raise RuntimeUpdateError("invalid_manifest")
    try:
        payload = json.loads(path.read_text(encoding="ascii"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        raise RuntimeUpdateError("invalid_manifest") from None
    if type(payload) is not dict:
        raise RuntimeUpdateError("invalid_manifest")
    return payload


def _verify_existing_manifest(
    path: Path,
    *,
    source_commit: str,
    db_path: Path,
    immutable: bool = True,
    kb_path: Path | None = None,
    require_no_kb: bool = False,
) -> dict[str, Any]:
    payload = _manifest(path, immutable=immutable)
    image = payload.get("image")
    if type(image) is not dict:
        raise RuntimeUpdateError("invalid_manifest")
    image_id = _image_id(image.get("id"))
    try:
        verify_manifest(
            path,
            source_commit=source_commit,
            image_id=image_id,
            image_digest=image.get("digest"),
            db_path=db_path,
            immutable=immutable,
            kb_path=kb_path,
            require_no_kb=require_no_kb,
        )
        if "knowledge_database" in payload:
            validate_kb_relpath(payload["knowledge_database"]["path"])
    except (ManifestError, RuntimeUpdateError, KeyError, TypeError):
        raise RuntimeUpdateError("invalid_manifest") from None
    return payload


def _resolve_runtime_kb_binding(
    old_manifest: dict[str, Any], *, announce: bool = True
) -> tuple[str | None, bool]:
    """Separate KB management from container KB usage across the five-row matrix."""
    try:
        env_state, env_relpath = resolve_env_kb_setting(ROOT)
    except ManifestError as exc:
        raise RuntimeUpdateError(exc.code or "invalid_kb_path") from None

    old_kb_section = old_manifest.get("knowledge_database")
    old_kb_relpath: str | None = None
    if old_kb_section is not None:
        if type(old_kb_section) is not dict:
            raise RuntimeUpdateError("invalid_manifest")
        try:
            old_kb_relpath = validate_kb_relpath(old_kb_section.get("path"))
        except ManifestError:
            raise RuntimeUpdateError("invalid_manifest") from None

    if env_state == "configured":
        assert env_relpath is not None
        if announce and old_kb_relpath is not None and old_kb_relpath != env_relpath:
            _human(
                f"note: companion knowledge database path changed from "
                f"{old_kb_relpath} to {env_relpath}"
            )
        return env_relpath, True
    if env_state == "unset":
        if old_kb_relpath is not None:
            return old_kb_relpath, False
        return None, False
    return None, False


def _assert_env_kb_binding_unchanged(
    old_manifest: dict[str, Any], journal: dict[str, Any]
) -> None:
    """Reject before stopping services if ``.env`` KB config drifted during build."""
    try:
        current_relpath, current_active = _resolve_runtime_kb_binding(
            old_manifest, announce=False
        )
    except RuntimeUpdateError:
        raise RuntimeUpdateError("knowledge_database_env_mismatch") from None
    kb_info = journal.get("knowledge_db")
    expected_relpath = kb_info["path"] if kb_info is not None else None
    expected_active = bool(kb_info is not None and kb_info["active"])
    if (current_relpath, current_active) != (expected_relpath, expected_active):
        raise RuntimeUpdateError("knowledge_database_env_mismatch")


def _assert_container_kb_env_binding(service: str, journal: dict[str, Any]) -> None:
    """Verify the running container's actual KB env matches the transaction journal."""
    raw_env = _docker_inspect("{{json .Config.Env}}", CONTAINERS[service])
    try:
        entries = json.loads(raw_env)
    except (TypeError, json.JSONDecodeError):
        raise RuntimeUpdateError("knowledge_database_env_mismatch") from None
    if type(entries) is not list or any(type(item) is not str for item in entries):
        raise RuntimeUpdateError("knowledge_database_env_mismatch")
    observed_raw: str | None = None
    for entry in entries:
        if entry.startswith("WUWATERM_API_KNOWLEDGE_DB_PATH="):
            observed_raw = entry.split("=", 1)[1].strip()
    kb_info = journal.get("knowledge_db")
    expected_active = bool(kb_info is not None and kb_info["active"])
    if not expected_active:
        if observed_raw:
            raise RuntimeUpdateError("knowledge_database_env_mismatch")
        return
    assert kb_info is not None
    if not observed_raw:
        raise RuntimeUpdateError("knowledge_database_env_mismatch")
    try:
        observed_relpath = normalize_kb_env_path(observed_raw)
    except ManifestError:
        raise RuntimeUpdateError("knowledge_database_env_mismatch") from None
    if observed_relpath != kb_info["path"]:
        raise RuntimeUpdateError("knowledge_database_env_mismatch")


def _journal_from_preflight(
    *,
    source_commit: str,
    old_pointer: str,
    old_manifest: dict[str, Any],
    db_snapshot: DataIdentity,
    kb_active: bool,
    old_bot_present: bool,
    old_bot_running: bool,
    old_api_running: bool,
    target_manifest: dict[str, Any] | None = None,
) -> dict[str, Any]:
    image = old_manifest.get("image")
    if type(image) is not dict:
        raise RuntimeUpdateError("invalid_manifest")
    old_image_id = _image_id(image.get("id"))
    old_ref = image.get("ref")
    if type(old_ref) is not str or not old_ref:
        raise RuntimeUpdateError("invalid_manifest")
    transaction_id = f"{source_commit[:12]}-{os.getpid()}"
    target_ref = f"wuwaterm-runtime:{source_commit}"
    target_image = (
        target_manifest.get("image") if target_manifest is not None else None
    )
    if type(target_image) is not dict:
        target_image = {
            "ref": target_ref,
            "id": old_image_id,
            "digest": old_image_id,
            "revision": source_commit,
        }
    if any(type(target_image.get(key)) is not str for key in ("ref", "id", "digest", "revision")):
        raise RuntimeUpdateError("invalid_manifest")
    if target_image["ref"] != target_ref:
        raise RuntimeUpdateError("manifest_binding_mismatch")
    journal: dict[str, Any] = {
        "schema_version": JOURNAL_SCHEMA_VERSION,
        "mode": "runtime-only",
        "status": "active",
        "phase": "prepared",
        "transaction_id": transaction_id,
        "source_commit": source_commit,
        "target_image_ref": target_image["ref"],
        "target_image_id": _image_id(target_image["id"]),
        "target_image_digest": target_image["digest"],
        "target_image_revision": _commit(target_image["revision"]),
        "old_pointer": old_pointer,
        "old_manifest_path": f".deployments/{old_pointer}.json",
        "old_image_ref": old_ref,
        "old_image_id": old_image_id,
        "old_bot_present": old_bot_present,
        "old_bot_running": old_bot_running,
        "old_api_running": old_api_running,
        "rollback_image_ref": f"wuwaterm-runtime:rollback-runtime-{transaction_id}",
        "db_sha256": db_snapshot.terms_sha256,
        "db_stat": db_snapshot.terms_stat,
        "tool_hash": _tool_hash(),
    }
    if db_snapshot.knowledge is not None:
        journal["knowledge_db"] = {
            "path": db_snapshot.knowledge.relpath,
            "sha256": db_snapshot.knowledge.sha256,
            "stat": db_snapshot.knowledge.stat,
            "terms_db_revision": db_snapshot.knowledge.terms_db_revision,
            "active": bool(kb_active),
        }
    return journal


def _compose(
    *args: str, env: dict[str, str] | None = None, timeout: float = 300.0
) -> None:
    _run(
        ["docker", "compose", "-f", "deploy/docker-compose.yml", *args],
        env=env,
        timeout=timeout,
    )


def _compose_ok(
    *args: str, env: dict[str, str] | None = None, timeout: float = 300.0
) -> bool:
    return _run_quiet(
        ["docker", "compose", "-f", "deploy/docker-compose.yml", *args],
        env=env,
        timeout=timeout,
    )


def _ensure_rollback_alias(journal: dict[str, Any], *, phase: str) -> None:
    binding = _current_image_exists(journal["rollback_image_ref"])
    if binding is None:
        _set_journal(journal, phase=phase, status="unresolved")
        _run(
            [
                "docker",
                "image",
                "tag",
                journal["old_image_id"],
                journal["rollback_image_ref"],
            ]
        )
        binding = _image_binding(journal["rollback_image_ref"])
    rollback_id, _rollback_digest, rollback_revision = binding
    if (
        rollback_id != journal["old_image_id"]
        or rollback_revision != journal["old_pointer"]
    ):
        raise RuntimeUpdateError("rollback_image_mismatch")


def _runtime_env(reference: str, *, source_commit: str | None = None) -> dict[str, str]:
    env = os.environ.copy()
    if source_commit is None:
        source_commit = reference.rsplit(":", 1)[-1]
    env["SOURCE_COMMIT"] = _commit(source_commit)
    env["WUWATERM_RUNTIME_IMAGE"] = reference
    return env


def _local_health(
    *,
    db_service: str,
    knowledge_db: dict[str, Any] | None = None,
    check_container_kb: bool = False,
) -> None:
    # All checks execute inside the running container and never call
    # Telegram, a provider, or a model endpoint. The database check rides on a
    # RUNNING surface mounting /app/data read-only.
    _compose(
        "exec",
        "-T",
        "wuwaterm-api",
        "python",
        "-c",
        "import os, time, urllib.error, urllib.request; port=os.environ.get('WUWATERM_API_PORT', '8788'); valid=port.isdigit() and len(port) <= 5 and 1 <= int(port) <= 65535; deadline=time.monotonic() + 60; ok=False\nif valid:\n    while time.monotonic() < deadline:\n        try:\n            r=urllib.request.urlopen('http://127.0.0.1:' + port + '/readyz', timeout=5); ok=(r.status == 200); break\n        except (OSError, urllib.error.URLError):\n            time.sleep(1)\nraise SystemExit(0 if ok else 1)",
    )
    _compose(
        "exec",
        "-T",
        db_service,
        "python",
        "-c",
        "import os; raise SystemExit(0 if os.path.isfile('/app/data/terms.db') else 1)",
    )
    if check_container_kb and knowledge_db is not None:
        container_kb_path = "/app/" + knowledge_db["path"]
        _compose(
            "exec",
            "-T",
            db_service,
            "python",
            "-c",
            _CONTAINER_KB_PROBE_SCRIPT,
            container_kb_path,
            knowledge_db["sha256"],
            knowledge_db["terms_db_revision"],
        )


def _start_surfaces(
    flags: dict[str, bool], present: dict[str, bool], reference: str, *, source_commit: str
) -> None:
    """Bring each surface to the state the transaction recorded.

    A surface recorded as running is re-created on `reference`; one recorded
    as stopped is re-created STOPPED (`compose create`), so a released image
    reference still moves with the deployment without the surface serving; one
    that was absent stays absent. Both records come from the journal, so a
    stopped surface a failed replacement removed is re-created even though it
    is missing right now.
    """

    env = _runtime_env(reference, source_commit=source_commit)
    for service in SERVICES:
        if flags[service]:
            _compose("up", "-d", "--no-build", "--force-recreate", service, env=env)
        elif present[service]:
            _compose(
                "create",
                "--no-build",
                "--force-recreate",
                "--pull",
                "never",
                service,
                env=env,
            )


def _pointer(path: Path) -> str:
    try:
        payload = path.read_bytes()
    except OSError:
        raise RuntimeUpdateError("invalid_pointer") from None
    try:
        value = payload.decode("ascii")
    except UnicodeDecodeError:
        raise RuntimeUpdateError("invalid_pointer") from None
    if (
        not value.endswith("\n")
        or value.count("\n") != 1
        or not COMMIT_RE.fullmatch(value[:-1])
    ):
        raise RuntimeUpdateError("invalid_pointer")
    return value[:-1]


def _publish_pointer(commit: str) -> None:
    _run(
        [
            # deploy/vps-update.sh exports the 3.11+ interpreter it selected.
            os.environ.get("WUWATERM_DEPLOY_PYTHON") or "python3",
            "scripts/deployment_manifest.py",
            "publish-pointer",
            "--path",
            # The child runs in the code checkout; a release keeps the pointer
            # in its shared state directory, so name it absolutely there.
            ".deploy_commit" if ROOT == CODE_ROOT else str(ROOT / ".deploy_commit"),
            "--source-commit",
            commit,
        ]
    )


def _backup_device_db(deployment_id: str) -> None:
    source = (
        "state-api/devices.db"
        if ROOT == CODE_ROOT
        else str(ROOT / "state-api" / "devices.db")
    )
    backup_dir = (
        "state-api/backups"
        if ROOT == CODE_ROOT
        else str(ROOT / "state-api" / "backups")
    )
    _run(
        [
            os.environ.get("WUWATERM_DEPLOY_PYTHON") or "python3",
            "scripts/deployment_manifest.py",
            "backup-sqlite",
            "--source",
            source,
            "--backup-dir",
            backup_dir,
            "--deployment-id",
            deployment_id,
        ]
    )


def _prune_device_backups(deployment_id: str) -> None:
    backup_dir = (
        "state-api/backups"
        if ROOT == CODE_ROOT
        else str(ROOT / "state-api" / "backups")
    )
    retention_script = CODE_ROOT / "deploy" / "backup-retention.sh"
    if not retention_script.is_file():
        print(
            "warning: device backup retention did not finish; older snapshots were left in place",
            file=sys.stderr,
        )
        return
    try:
        returncode, _stdout, _stderr = _execute(
            [
                "sh",
                "-c",
                '. "$1"; backup_retention_prune "$2" 5 "$3"',
                "sh",
                str(retention_script),
                backup_dir,
                deployment_id,
            ],
            timeout=60.0,
        )
    except (OSError, RuntimeUpdateError):
        returncode = 1
    if returncode != 0:
        print(
            "warning: device backup retention did not finish; older snapshots were left in place",
            file=sys.stderr,
        )


def _verify_pointer(commit: str) -> None:
    try:
        verify_commit_pointer(ROOT / ".deploy_commit", commit)
    except ManifestError:
        raise RuntimeUpdateError("pointer_mismatch") from None


def _verify_target_kb_manifest_binding(
    manifest: dict[str, Any],
    *,
    kb_relpath: str | None,
    kb_sha256: str | None,
    kb_revision: str | None,
) -> None:
    if kb_relpath is None:
        if "knowledge_database" in manifest:
            raise RuntimeUpdateError("manifest_binding_mismatch")
        return
    kb_section = manifest.get("knowledge_database")
    if (
        type(kb_section) is not dict
        or kb_section.get("path") != kb_relpath
        or kb_section.get("sha256") != kb_sha256
        or kb_section.get("terms_db_revision") != kb_revision
        or kb_section.get("backup_path") != RUNTIME_BACKUP_SENTINEL
    ):
        raise RuntimeUpdateError("manifest_binding_mismatch")


def _create_manifest(journal: dict[str, Any], db_path: Path) -> None:
    target_path = ROOT / ".deployments" / f"{journal['source_commit']}.json"
    kb_info = journal.get("knowledge_db")
    kb_relpath = kb_info["path"] if kb_info is not None else None
    kb_path = (ROOT / kb_relpath) if kb_relpath is not None else None
    if target_path.exists():
        try:
            existing = _verify_existing_manifest(
                target_path,
                source_commit=journal["source_commit"],
                db_path=db_path,
                immutable=True,
                kb_path=kb_path,
                require_no_kb=kb_path is None,
            )
        except RuntimeUpdateError:
            raise RuntimeUpdateError("manifest_binding_mismatch") from None
        image = existing.get("image")
        if type(image) is not dict or any(
            image.get(key) != journal[f"target_image_{key}"]
            for key in ("ref", "id", "digest", "revision")
        ):
            raise RuntimeUpdateError("manifest_binding_mismatch")
        if existing.get("backup_path") != RUNTIME_BACKUP_SENTINEL:
            raise RuntimeUpdateError("manifest_binding_mismatch")
        _verify_target_kb_manifest_binding(
            existing,
            kb_relpath=kb_relpath,
            kb_sha256=kb_info["sha256"] if kb_info is not None else None,
            kb_revision=kb_info["terms_db_revision"] if kb_info is not None else None,
        )
        return
    try:
        payload = build_manifest(
            source_commit=journal["source_commit"],
            image_ref=journal["target_image_ref"],
            image_id=journal["target_image_id"],
            image_digest=journal["target_image_digest"],
            image_revision=journal["target_image_revision"],
            db_path=db_path,
            db_display_path="data/terms.db",
            backup_path=RUNTIME_BACKUP_SENTINEL,
            deployment_utc=datetime.now(timezone.utc)
            .isoformat(timespec="seconds")
            .replace("+00:00", "Z"),
            immutable=True,
            kb_path=kb_path,
            kb_display_path=kb_relpath,
            kb_backup_path=RUNTIME_BACKUP_SENTINEL if kb_path is not None else None,
        )
        write_manifest(target_path, payload)
    except (ManifestError, OSError):
        raise RuntimeUpdateError("manifest_failed") from None
    verified = _verify_existing_manifest(
        target_path,
        source_commit=journal["source_commit"],
        db_path=db_path,
        immutable=True,
        kb_path=kb_path,
        require_no_kb=kb_path is None,
    )
    _verify_target_kb_manifest_binding(
        verified,
        kb_relpath=kb_relpath,
        kb_sha256=kb_info["sha256"] if kb_info is not None else None,
        kb_revision=kb_info["terms_db_revision"] if kb_info is not None else None,
    )


def _attempt_quiesce() -> bool:
    try:
        return _compose_ok("stop", *SERVICES, timeout=60.0)
    except Exception:
        return False


def _handle_pre_activation_failure(
    journal: dict[str, Any],
    db_snapshot: DataIdentity,
    old_manifest: dict[str, Any],
    current_old_ref: str,
) -> None:
    """Close a failure before the first stop without restarting services."""

    global _in_rollback, _termination_requested
    previous_in_rollback = _in_rollback
    previous_termination_requested = _termination_requested
    _in_rollback = True
    _termination_requested = False
    try:
        _assert_database_unchanged(db_snapshot)
        if _pointer(ROOT / ".deploy_commit") != journal["old_pointer"]:
            raise RuntimeUpdateError("pointer_changed")
        current_manifest = _verify_existing_manifest(
            ROOT / journal["old_manifest_path"],
            source_commit=journal["old_pointer"],
            db_path=ROOT / "data" / "terms.db",
            immutable=True,
        )
        if current_manifest != old_manifest:
            raise RuntimeUpdateError("manifest_changed")
        _assert_surfaces(
            journal,
            expected_ref=current_old_ref,
            expected_image_id=journal["old_image_id"],
            expected_revision=journal["old_pointer"],
        )
        _assert_database_unchanged(db_snapshot)
        _set_journal(journal, phase="rolled_back", status="rolled_back")
        return
    except Exception:
        # The old binding could not be proven unchanged. Stop both surfaces and
        # leave an unresolved journal rather than recreating or claiming safety.
        try:
            _set_journal(journal, phase="unresolved", status="unresolved")
        except Exception:
            pass
        _attempt_quiesce()
    finally:
        _in_rollback = previous_in_rollback
        _termination_requested = previous_termination_requested


def _restore_old(
    journal: dict[str, Any],
    db_snapshot: DataIdentity,
    *,
    stop_first: bool,
    old_manifest_has_kb: bool = False,
) -> None:
    global _in_rollback, _termination_requested
    _in_rollback = True
    _termination_requested = False
    try:
        _set_journal(journal, phase="rollback_quiesce", status="unresolved")
        if stop_first and not _compose_ok("stop", *SERVICES, timeout=60.0):
            raise RuntimeUpdateError("rollback_stop_failed")
        _assert_database_unchanged(db_snapshot)
        _set_journal(journal, phase="rollback_restore")
        _ensure_rollback_alias(journal, phase="rollback_tag")
        _start_surfaces(
            _surface_flags(journal),
            _recorded_presence(journal),
            journal["rollback_image_ref"],
            source_commit=journal["old_pointer"],
        )
        _assert_surfaces(
            journal,
            expected_ref=journal["rollback_image_ref"],
            expected_image_id=journal["old_image_id"],
            expected_revision=journal["old_pointer"],
        )
        _assert_container_kb_env_binding("wuwaterm-api", journal)
        kb_info = journal.get("knowledge_db")
        _local_health(
            db_service=_health_surface(journal),
            knowledge_db=kb_info,
            check_container_kb=old_manifest_has_kb and bool(kb_info and kb_info["active"]),
        )
        _assert_database_unchanged(db_snapshot)
        if _pointer(ROOT / ".deploy_commit") != journal["old_pointer"]:
            _set_journal(journal, phase="rollback_pointer")
            _publish_pointer(journal["old_pointer"])
            _verify_pointer(journal["old_pointer"])
        _set_journal(journal, phase="rolled_back", status="rolled_back")
    except Exception:
        # A rollback failure must never be reported as recovered. Persist
        # unresolved intent, then make a best-effort final quiesce of both
        # services. The caller retains the nonzero result.
        try:
            _set_journal(journal, phase="rollback_quiesce", status="unresolved")
        except Exception:
            pass
        _attempt_quiesce()
        raise
    finally:
        _in_rollback = False


def _current_image_exists(reference: str) -> tuple[str, str, str] | None:
    try:
        returncode, _stdout, _stderr = _execute(
            ["docker", "image", "inspect", "--format", "{{.Id}}", reference],
        )
    except (OSError, RuntimeUpdateError):
        raise RuntimeUpdateError("image_inspect_failed") from None
    if returncode != 0:
        return None
    _check_termination()
    return _image_binding(reference)


def _idempotent_target(
    source_commit: str,
    db_snapshot: DataIdentity,
    pointer: str,
    *,
    committed_journal: dict[str, Any] | None = None,
) -> bool:
    if pointer != source_commit:
        return False
    path = ROOT / ".deployments" / f"{source_commit}.json"
    if not path.is_file():
        raise RuntimeUpdateError("pointer_without_manifest")

    if committed_journal is not None:
        kb_info = committed_journal.get("knowledge_db")
        kb_relpath = kb_info["path"] if kb_info is not None else None
        kb_path = (ROOT / kb_relpath) if kb_relpath is not None else None
        payload = _verify_existing_manifest(
            path,
            source_commit=source_commit,
            db_path=ROOT / "data" / "terms.db",
            immutable=True,
            kb_path=kb_path,
            require_no_kb=kb_path is None,
        )
        if kb_info is not None:
            _verify_target_kb_manifest_binding(
                payload,
                kb_relpath=kb_info["path"],
                kb_sha256=kb_info["sha256"],
                kb_revision=kb_info["terms_db_revision"],
            )
        image = payload["image"]
        _assert_published_surfaces(
            expected_ref=image["ref"],
            expected_image_id=_image_id(image["id"]),
            expected_revision=source_commit,
        )
        _assert_container_kb_env_binding("wuwaterm-api", committed_journal)
        _assert_database_unchanged(db_snapshot)
        return True

    payload = _verify_existing_manifest(
        path,
        source_commit=source_commit,
        db_path=ROOT / "data" / "terms.db",
        immutable=True,
    )
    try:
        env_state, env_relpath = resolve_env_kb_setting(ROOT)
    except ManifestError as exc:
        raise RuntimeUpdateError(exc.code or "invalid_kb_path") from None

    verify_snapshot = db_snapshot
    if "knowledge_database" not in payload:
        if env_state == "configured":
            _human(
                "note: same-commit manifest has no knowledge_database binding; "
                "leaving immutable manifest unchanged"
            )
    else:
        kb_section = payload["knowledge_database"]
        recorded_rel = kb_section["path"]
        if env_state == "disabled":
            raise RuntimeUpdateError("knowledge_database_drift")
        if env_state == "configured" and env_relpath != recorded_rel:
            raise RuntimeUpdateError("knowledge_database_drift")
        try:
            verify_snapshot = _database_snapshot(kb_relpath=recorded_rel)
        except RuntimeUpdateError as exc:
            if exc.code.startswith("knowledge_database_") or exc.code in (
                "invalid_kb_path",
                "invalid_knowledge_database",
            ):
                raise RuntimeUpdateError("knowledge_database_drift") from None
            raise
        if (
            verify_snapshot.knowledge is None
            or verify_snapshot.knowledge.sha256 != kb_section["sha256"]
            or verify_snapshot.knowledge.terms_db_revision != kb_section["terms_db_revision"]
        ):
            raise RuntimeUpdateError("knowledge_database_drift")

    image = payload["image"]
    _assert_published_surfaces(
        expected_ref=image["ref"],
        expected_image_id=_image_id(image["id"]),
        expected_revision=source_commit,
    )
    _assert_database_unchanged(verify_snapshot)
    return True


def _check_runtime_journal() -> int:
    """Admission gate for the FULL updater: no unresolved runtime record.

    A full data deployment must never run across an unresolved runtime-only
    transaction. Untrusted shapes (symlink, malformed, schema drift) refuse
    as well: nobody has proven them closed. Journals already closed with a
    verified binding (committed, rolled_back) do not block a later full
    deployment.
    """

    path = _journal_path()
    if path.is_symlink():
        raise RuntimeUpdateError("invalid_journal")
    if not path.exists():
        return 0
    journal = _load_journal()
    if journal["status"] in {"active", "unresolved"}:
        raise RuntimeUpdateError("recovery_required")
    if journal["status"] not in {"committed", "rolled_back"}:
        raise RuntimeUpdateError("invalid_journal")
    return 0


def _new_deployment() -> int:
    source_commit = _git_preflight()
    _assert_directories()
    db_path = ROOT / "data" / "terms.db"
    terms_snapshot = _database_snapshot()
    pointer = _pointer(ROOT / ".deploy_commit")

    journal_path = _journal_path()
    existing: dict[str, Any] | None = None
    if journal_path.is_symlink():
        raise RuntimeUpdateError("invalid_journal")
    if journal_path.exists():
        existing = _load_journal()
        if existing["status"] in {"active", "unresolved"}:
            raise RuntimeUpdateError("recovery_required")
    legacy_bot_present = _preflight_legacy_bot()
    if _idempotent_target(source_commit, terms_snapshot, pointer):
        return 0

    old_manifest_path = ROOT / ".deployments" / f"{pointer}.json"
    old_manifest = _verify_existing_manifest(
        old_manifest_path,
        source_commit=pointer,
        db_path=db_path,
        immutable=True,
    )
    bind_kb_relpath, kb_active = _resolve_runtime_kb_binding(old_manifest)
    if bind_kb_relpath is not None:
        db_snapshot = _database_snapshot(kb_relpath=bind_kb_relpath)
        if (
            db_snapshot.terms_sha256 != terms_snapshot.terms_sha256
            or db_snapshot.terms_stat != terms_snapshot.terms_stat
        ):
            raise RuntimeUpdateError("database_changed")
    else:
        db_snapshot = terms_snapshot

    target_manifest_path = ROOT / ".deployments" / f"{source_commit}.json"
    target_manifest: dict[str, Any] | None = None
    if target_manifest_path.exists():
        if existing is None or existing["status"] != "rolled_back":
            raise RuntimeUpdateError("recovery_required")
        kb_path = (ROOT / bind_kb_relpath) if bind_kb_relpath is not None else None
        try:
            target_manifest = _verify_existing_manifest(
                target_manifest_path,
                source_commit=source_commit,
                db_path=db_path,
                immutable=True,
                kb_path=kb_path,
                require_no_kb=kb_path is None,
            )
        except RuntimeUpdateError:
            raise RuntimeUpdateError("manifest_binding_mismatch") from None
        if target_manifest.get("backup_path") != RUNTIME_BACKUP_SENTINEL:
            raise RuntimeUpdateError("manifest_binding_mismatch")
        _verify_target_kb_manifest_binding(
            target_manifest,
            kb_relpath=bind_kb_relpath,
            kb_sha256=db_snapshot.knowledge.sha256 if db_snapshot.knowledge is not None else None,
            kb_revision=db_snapshot.knowledge.terms_db_revision if db_snapshot.knowledge is not None else None,
        )
        target_image = target_manifest["image"]
        target_id, _target_digest, target_revision = _image_binding(target_image["ref"])
        if target_id != target_image["id"] or target_revision != source_commit:
            raise RuntimeUpdateError("manifest_binding_mismatch")

    allowed_old_refs = {old_manifest["image"]["ref"]}
    if (
        existing is not None
        and existing["status"] == "rolled_back"
        and existing["old_pointer"] == pointer
        and existing["old_image_id"] == old_manifest["image"]["id"]
        and existing["old_image_ref"] == old_manifest["image"]["ref"]
    ):
        allowed_old_refs.add(existing["rollback_image_ref"])
    current_old_ref, running = _observed_service_ref(allowed_old_refs)
    if not running["wuwaterm-api"]:
        raise RuntimeUpdateError("service_not_running")
    _assert_published_surfaces(
        expected_ref=current_old_ref,
        expected_image_id=_image_id(old_manifest["image"]["id"]),
        expected_revision=pointer,
    )
    present = _present_surfaces()
    old_bot_running = False
    old_api_running = running["wuwaterm-api"]
    journal = _journal_from_preflight(
        source_commit=source_commit,
        old_pointer=pointer,
        old_manifest=old_manifest,
        db_snapshot=db_snapshot,
        kb_active=kb_active,
        old_bot_present=legacy_bot_present,
        old_bot_running=old_bot_running,
        old_api_running=old_api_running,
        target_manifest=target_manifest,
    )
    _set_journal(journal, phase="prepared", status="active")
    activation_attempted = False
    stop_completed = False
    new_started = False
    old_manifest_has_kb = "knowledge_database" in old_manifest
    try:
        _set_journal(journal, phase="rollback_tag")
        _ensure_rollback_alias(journal, phase="rollback_tag")
        if target_manifest is not None:
            target = _image_binding(journal["target_image_ref"])
        else:
            _set_journal(journal, phase="image_build")
            _compose("build", "wuwaterm-api", env=_runtime_env(journal["target_image_ref"]))
            target = _image_binding(journal["target_image_ref"])
        target_id, target_digest, target_revision = target
        if target_revision != source_commit:
            raise RuntimeUpdateError("image_revision_mismatch")
        journal["target_image_id"] = target_id
        journal["target_image_digest"] = target_digest
        journal["target_image_revision"] = target_revision
        _set_journal(journal, phase="image_ready")
        _assert_env_kb_binding_unchanged(old_manifest, journal)
        device_backup_id = (
            datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + f"-{os.getpid()}"
        )
        _backup_device_db(device_backup_id)
        _set_journal(journal, phase="stopping")
        activation_attempted = True
        _compose("stop", *SERVICES)
        stop_completed = True
        _assert_database_unchanged(db_snapshot)
        _set_journal(journal, phase="starting")
        new_started = True
        _start_surfaces(
            _surface_flags(journal),
            present,
            journal["target_image_ref"],
            source_commit=source_commit,
        )
        _assert_surfaces(
            journal,
            expected_ref=journal["target_image_ref"],
            expected_image_id=journal["target_image_id"],
            expected_revision=source_commit,
        )
        _assert_container_kb_env_binding("wuwaterm-api", journal)
        _set_journal(journal, phase="health")
        kb_info = journal.get("knowledge_db")
        _local_health(
            db_service=_health_surface(journal),
            knowledge_db=kb_info,
            check_container_kb=bool(kb_info and kb_info["active"]),
        )
        _assert_database_unchanged(db_snapshot)
        _set_journal(journal, phase="manifest")
        _create_manifest(journal, db_path)
        _set_journal(journal, phase="pointer")
        _publish_pointer(source_commit)
        _verify_pointer(source_commit)
        _assert_database_unchanged(db_snapshot)
        _set_journal(journal, phase="committed", status="committed")
    except RuntimeUpdateError:
        if not activation_attempted:
            _handle_pre_activation_failure(
                journal, db_snapshot, old_manifest, current_old_ref
            )
        else:
            try:
                _restore_old(
                    journal,
                    db_snapshot,
                    stop_first=stop_completed or new_started,
                    old_manifest_has_kb=old_manifest_has_kb,
                )
            except RuntimeUpdateError:
                _set_journal(journal, phase="unresolved", status="unresolved")
                raise
        raise
    except Exception:
        if not activation_attempted:
            _handle_pre_activation_failure(
                journal, db_snapshot, old_manifest, current_old_ref
            )
        else:
            try:
                _restore_old(
                    journal,
                    db_snapshot,
                    stop_first=stop_completed or new_started,
                    old_manifest_has_kb=old_manifest_has_kb,
                )
            except Exception:
                _set_journal(journal, phase="unresolved", status="unresolved")
                raise RuntimeUpdateError("internal_error") from None
        raise RuntimeUpdateError("internal_error") from None
    _prune_device_backups(device_backup_id)
    return 0


def _human(text: str) -> None:
    """Human log line: stdout normally, stderr while the result owns stdout."""

    print(text, file=sys.stderr if _settle_result else sys.stdout)


def _settle_pointer_token() -> str:
    """The deployment pointer as the outcome line names it."""

    path = ROOT / ".deploy_commit"
    if not path.exists() and not path.is_symlink():
        return "absent"
    return f"present:{_pointer(path)}"


def _report_settle_failure() -> None:
    """A failed recovery keeps its exit status and claims no outcome."""

    if _settle_result:
        print(f"{SETTLE_RESULT_PREFIX} kind=failed")


def _recovery() -> str:
    """Recover from the record; the returned kind is the side this run settled."""
    journal = _load_journal()
    if journal["status"] == "rolled_back":
        raise RuntimeUpdateError("no_recovery_needed")
    if "old_bot_present" not in journal:
        raise RuntimeUpdateError("recovery_tool_mismatch")
    if journal["old_bot_running"]:
        raise RuntimeUpdateError("recovery_tool_mismatch")
    if _run_output(
        ["git", "status", "--porcelain", "--untracked-files=all"], allow_empty=True
    ):
        raise RuntimeUpdateError("dirty_checkout")
    head = _commit(_run_output(["git", "rev-parse", "HEAD"]))
    if head != journal["source_commit"]:
        raise RuntimeUpdateError("recovery_tool_mismatch")
    if _tool_hash() != journal["tool_hash"]:
        raise RuntimeUpdateError("recovery_tool_mismatch")
    _assert_directories()
    kb_info = journal.get("knowledge_db")
    kb_relpath = kb_info["path"] if kb_info is not None else None
    if journal["status"] == "committed":
        # The transaction committed its health check, manifest and pointer
        # before the process died; only the release link can still be
        # unsettled. Re-prove the committed binding from observation and
        # report a finished transaction: nothing is stopped or restarted, and
        # a binding that no longer matches the record is not certified.
        db_snapshot = _database_snapshot(kb_relpath=kb_relpath)
        if (
            db_snapshot.terms_sha256 != journal["db_sha256"]
            or db_snapshot.terms_stat != journal["db_stat"]
        ):
            raise RuntimeUpdateError("database_changed")
        if kb_info is not None and (
            db_snapshot.knowledge is None
            or db_snapshot.knowledge.sha256 != kb_info["sha256"]
            or db_snapshot.knowledge.stat != kb_info["stat"]
            or db_snapshot.knowledge.terms_db_revision != kb_info["terms_db_revision"]
        ):
            raise RuntimeUpdateError("knowledge_database_changed")
        if not _idempotent_target(
            journal["source_commit"],
            db_snapshot,
            _pointer(ROOT / ".deploy_commit"),
            committed_journal=journal,
        ):
            raise RuntimeUpdateError("invalid_pointer")
        _human("runtime-only transaction already committed; nothing to restore")
        return "new-verified"
    global _in_rollback, _termination_requested
    _in_rollback = True
    _termination_requested = False
    try:
        db_snapshot = _database_snapshot(kb_relpath=kb_relpath)
        if (
            db_snapshot.terms_sha256 != journal["db_sha256"]
            or db_snapshot.terms_stat != journal["db_stat"]
        ):
            raise RuntimeUpdateError("database_changed")
        if kb_info is not None and (
            db_snapshot.knowledge is None
            or db_snapshot.knowledge.sha256 != kb_info["sha256"]
            or db_snapshot.knowledge.stat != kb_info["stat"]
            or db_snapshot.knowledge.terms_db_revision != kb_info["terms_db_revision"]
        ):
            raise RuntimeUpdateError("knowledge_database_changed")
        old_manifest_path = ROOT / journal["old_manifest_path"]
        old_manifest = _verify_existing_manifest(
            old_manifest_path,
            source_commit=journal["old_pointer"],
            db_path=ROOT / "data" / "terms.db",
            immutable=True,
        )
        old_image = old_manifest.get("image")
        if (
            type(old_image) is not dict
            or old_image["ref"] != journal["old_image_ref"]
            or old_image["id"] != journal["old_image_id"]
            or old_image["revision"] != journal["old_pointer"]
        ):
            raise RuntimeUpdateError("invalid_journal")
        _ensure_rollback_alias(journal, phase="recovery_rollback_tag")
        _set_journal(journal, phase="recovery_quiesce", status="unresolved")
        if not _compose_ok("stop", *SERVICES, timeout=60.0):
            raise RuntimeUpdateError("recovery_stop_failed")
        _set_journal(journal, phase="recovery_restore")
        _start_surfaces(
            _surface_flags(journal),
            _recorded_presence(journal),
            journal["rollback_image_ref"],
            source_commit=journal["old_pointer"],
        )
        _assert_surfaces(
            journal,
            expected_ref=journal["rollback_image_ref"],
            expected_image_id=journal["old_image_id"],
            expected_revision=journal["old_pointer"],
        )
        _assert_container_kb_env_binding("wuwaterm-api", journal)
        _local_health(
            db_service=_health_surface(journal),
            knowledge_db=kb_info,
            check_container_kb=("knowledge_database" in old_manifest and bool(kb_info and kb_info["active"])),
        )
        pointer = _pointer(ROOT / ".deploy_commit")
        if pointer != journal["old_pointer"]:
            if pointer != journal["source_commit"]:
                raise RuntimeUpdateError("invalid_pointer")
            _set_journal(journal, phase="recovery_pointer")
            _publish_pointer(journal["old_pointer"])
            _verify_pointer(journal["old_pointer"])
        _assert_database_unchanged(db_snapshot)
        _set_journal(journal, phase="recovered", status="rolled_back")
        return "old-verified"
    except Exception:
        try:
            _set_journal(journal, phase="unresolved", status="unresolved")
        except Exception:
            pass
        _attempt_quiesce()
        raise
    finally:
        _in_rollback = False


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--runtime-only", action="store_true")
    group.add_argument("--recover-runtime", action="store_true")
    group.add_argument("--check-runtime-journal", action="store_true")
    parser.add_argument("--settle-result", action="store_true")
    args = parser.parse_args(argv)
    global _settle_result
    _settle_result = bool(args.settle_result)
    try:
        deployment_admission.admit_legacy(ROOT)
    except deployment_admission.AdmissionError as exc:
        print(f"deployment admission refused: {exc}", file=sys.stderr)
        return 1
    if args.check_runtime_journal:
        try:
            return _check_runtime_journal()
        except RuntimeUpdateError as exc:
            print(f"runtime-only deployment failed: {exc.code}", file=sys.stderr)
            return 1
    signal.signal(signal.SIGINT, _on_termination)
    signal.signal(signal.SIGTERM, _on_termination)
    if hasattr(signal, "SIGHUP"):
        signal.signal(signal.SIGHUP, _on_termination)
    try:
        # An interrupted full-data update leaves the live database and the
        # pointer on opposite sides of a transaction this mode must not
        # touch. ANY outstanding full journal - including one whose phase
        # marker says committed - refuses admission until the explicit full
        # recovery has verified the observed binding and cleared it.
        if full_journal_exists():
            raise RuntimeUpdateError("full_recovery_required")
        if args.runtime_only:
            return _new_deployment()
        kind = _recovery()
        if _settle_result:
            print(f"{SETTLE_RESULT_PREFIX} kind={kind} pointer={_settle_pointer_token()}")
        return 0
    except RuntimeUpdateError as exc:
        print(f"runtime-only deployment failed: {exc.code}", file=sys.stderr)
        _report_settle_failure()
        if os.environ.get("WUWATERM_RUNTIME_TRACEBACK"):
            traceback.print_exc()
        return 1
    except Exception:
        print("runtime-only deployment failed: internal_error", file=sys.stderr)
        _report_settle_failure()
        if os.environ.get("WUWATERM_RUNTIME_TRACEBACK"):
            traceback.print_exc()
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
