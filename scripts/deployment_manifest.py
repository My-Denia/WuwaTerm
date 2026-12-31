from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import signal
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

CODE_ROOT = Path(__file__).resolve().parents[1]
sys.dont_write_bytecode = True
sys.path.insert(0, str(CODE_ROOT))
sys.path.insert(0, str(CODE_ROOT / "src"))

from scripts import deployment_admission  # noqa: E402
from wuwaterm.constants import get_source_profile  # noqa: E402
from wuwaterm.db import LEGACY_SCHEMA_VERSIONS, SCHEMA_VERSION  # noqa: E402
from wuwaterm.knowledge_db import (  # noqa: E402
    EXPECTED_KB_ATOMIC_TABLES,
    EXPECTED_KB_CORE_TABLES,
    EXPECTED_KB_LEGACY_TABLES,
    EXPECTED_KB_STRUCTURED_TABLES,
    KB_BUILDER_VERSION,
    KB_PARALLEL_CORPUS_ABSENT,
    KB_PARALLEL_CORPUS_INCLUDED,
    KB_PARALLEL_CORPUS_METADATA_KEY,
    KB_SCHEMA_VERSION,
    KnowledgeBaseError,
    compute_kb_feature_fingerprint,
    compute_terms_db_revision,
)

# Where data/, .deployments/ and .deploy_commit live: the checkout itself, or
# the base directory above `releases/rN`.
ROOT = deployment_admission.state_root(CODE_ROOT)

MANIFEST_SCHEMA_VERSION = 1
COMMIT_RE = re.compile(r"^[0-9a-f]{40}$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
IMAGE_ID_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
BACKUP_DEPLOYMENT_ID_RE = re.compile(r"^[0-9A-Za-z_-]{1,128}$")
KB_FORBIDDEN_SUBDIRS = frozenset({"candidates", "deployment-backups", "wutheringdata"})
SQLITE_SIDECAR_SUFFIXES = ("-wal", "-shm", "-journal")
STAT_KEYS = frozenset({"ino", "size", "mtime_ns", "ctime_ns"})
ABSENT_DOCKER_RE = re.compile(r"no such (?:object|container)", re.IGNORECASE)
SETTLE_RESULT_PREFIX = "settle-result v1"


class ManifestError(RuntimeError):
    def __init__(self, message: str, *, code: str | None = None):
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class KnowledgeIdentity:
    relpath: str
    sha256: str
    stat: dict[str, int]
    terms_db_revision: str
    kb_builder_version: str
    kb_feature_fingerprint: str


@dataclass(frozen=True)
class DataIdentity:
    terms_sha256: str
    terms_stat: dict[str, int]
    terms_revision: str
    terms_provenance: dict[str, str]
    knowledge: KnowledgeIdentity | None


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _fsync_directory(path: Path) -> None:
    flags = os.O_RDONLY
    if hasattr(os, "O_DIRECTORY"):
        flags |= os.O_DIRECTORY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(path, flags)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _fsync_file(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def durable_replace(source: Path, destination: Path) -> None:
    """Fsync, atomically replace, and durably publish a file."""
    source_parent = source.parent.resolve()
    destination_parent = destination.parent.resolve()
    _fsync_file(source)
    os.replace(source, destination)
    _fsync_directory(destination_parent)
    if source_parent != destination_parent:
        _fsync_directory(source_parent)


def durable_remove(path: Path) -> None:
    """Remove a file, if present, and fsync the containing directory."""
    try:
        path.unlink()
    except FileNotFoundError:
        return
    _fsync_directory(path.parent.resolve())


def write_bytes_atomic(
    path: Path, data: bytes, *, mode: int = 0o600, exclusive: bool = False
) -> None:
    """Write ``data`` to a temp file, fsync, chmod, publish via replace/link, and fsync dir."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(tmp_path, mode)
        if exclusive:
            os.link(tmp_path, path)
        else:
            os.replace(tmp_path, path)
        _fsync_directory(path.parent)
    finally:
        tmp_path.unlink(missing_ok=True)


def write_json_atomic(path: Path, payload: dict[str, Any], *, mode: int = 0o600) -> None:
    encoded = (json.dumps(payload, ensure_ascii=True, sort_keys=True, indent=2) + "\n").encode("ascii")
    write_bytes_atomic(path, encoded, mode=mode)


def load_json_dict(
    path: Path, error_factory: Callable[[str], Exception], code: str, *, encoding: str = "utf-8"
) -> dict[str, Any]:
    if not path.is_file() or path.is_symlink():
        raise error_factory(code)
    try:
        payload = json.loads(path.read_text(encoding=encoding))
    except (OSError, UnicodeError, json.JSONDecodeError):
        raise error_factory(code) from None
    if type(payload) is not dict:
        raise error_factory(code)
    return payload


def is_valid_stat_dict(value: object) -> bool:
    return (
        type(value) is dict
        and set(value) == STAT_KEYS
        and all(type(value[key]) is int and value[key] >= 0 for key in value)
    )


def require_commit(value: object, error_factory: Callable[[str], Exception], code: str) -> str:
    if type(value) is not str or not COMMIT_RE.fullmatch(value):
        raise error_factory(code)
    return value


def require_image_id(value: object, error_factory: Callable[[str], Exception], code: str) -> str:
    if type(value) is not str or not IMAGE_ID_RE.fullmatch(value):
        raise error_factory(code)
    return value


def confine_relpath(
    root: Path,
    relative: object,
    error_factory: Callable[[str], Exception],
    *,
    invalid_code: str,
    unconfined_code: str,
) -> Path:
    if type(relative) is not str or not relative:
        raise error_factory(invalid_code)
    parts = relative.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise error_factory(invalid_code)
    current = root.resolve()
    for part in parts:
        current = current / part
        if current.is_symlink():
            raise error_factory(unconfined_code)
    return current


def compute_tool_hash(
    code_root: Path, tool_relpath: str, error_factory: Callable[[str], Exception]
) -> str:
    digest = hashlib.sha256()
    for relative in (
        "deploy/vps-update.sh",
        "deploy/docker-compose.yml",
        "scripts/deployment_manifest.py",
        tool_relpath,
        "scripts/deployment_admission.py",
    ):
        path = code_root / relative
        if not path.is_file() or path.is_symlink():
            raise error_factory("tool_missing")
        digest.update(relative.encode("ascii"))
        digest.update(path.read_bytes())
    return digest.hexdigest()


def require_held_lock(root: Path, error_factory: Callable[[str], Exception], code: str) -> None:
    try:
        deployment_admission.require_lock(root)
    except deployment_admission.AdmissionError:
        raise error_factory(code) from None


def read_pointer_state(root: Path) -> tuple[bool, str | None]:
    """Return ``(present, commit_or_none)``; value is ``None`` when absent or unparseable."""
    path = root / ".deploy_commit"
    if path.is_symlink():
        return True, None
    try:
        payload = path.read_bytes()
    except FileNotFoundError:
        return False, None
    except OSError:
        return True, None
    try:
        value = payload.decode("ascii")
    except UnicodeDecodeError:
        return True, None
    if not value.endswith("\n") or value.count("\n") != 1 or not COMMIT_RE.fullmatch(value[:-1]):
        return True, None
    return True, value[:-1]


def live_file_state(path: Path, old_sha: str | None, new_sha: str) -> str:
    """Classify a live DB path against recorded old/new hashes.

    Residual SQLite sidecars do not hide the base file's own bytes: a writer
    killed mid-write leaves ``-wal``/``-shm`` behind, and which preimage the file
    itself carries is still answerable. Only a symlinked path is unclassifiable.
    A caller that writes through this path must discard those sidecars first
    (:func:`discard_sqlite_sidecars`); the immutable reads refuse a path with
    live sidecars on their own.
    """
    if path.is_symlink():
        return "unknown"
    if not path.exists():
        return "absent"
    if not path.is_file():
        return "unknown"
    try:
        digest = sha256_file(path)
    except OSError:
        return "unknown"
    old_match = old_sha is not None and digest == old_sha
    new_match = digest == new_sha
    if old_match and new_match:
        return "both"
    if old_match:
        return "old"
    if new_match:
        return "new"
    return "unknown"


def _subprocess_options(cwd: Path, env: dict[str, str] | None = None) -> dict[str, Any]:
    options: dict[str, Any] = {
        "cwd": cwd,
        "env": env,
        "text": True,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
    }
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


def execute_with_fd9(
    command: list[str],
    *,
    cwd: Path,
    env: dict[str, str] | None = None,
    timeout: float = 300.0,
    is_interrupted: Callable[[], bool],
    error_factory: Callable[[str], Exception],
) -> tuple[int, str, str]:
    process = subprocess.Popen(command, **_subprocess_options(cwd, env))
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
                if is_interrupted():
                    _terminate_process(process)
                    raise error_factory("interrupted") from None
    except subprocess.TimeoutExpired:
        _terminate_process(process)
        raise error_factory("command_timeout") from None
    return process.returncode, stdout, stderr


def run_with_fd9(
    command: list[str],
    *,
    cwd: Path,
    env: dict[str, str] | None = None,
    timeout: float = 300.0,
    is_interrupted: Callable[[], bool],
    error_factory: Callable[[str], Exception],
) -> str:
    try:
        returncode, stdout, _stderr = execute_with_fd9(
            command, cwd=cwd, env=env, timeout=timeout,
            is_interrupted=is_interrupted, error_factory=error_factory,
        )
    except OSError:
        raise error_factory("command_unavailable") from None
    if returncode != 0:
        raise error_factory("command_failed")
    if is_interrupted():
        raise error_factory("interrupted")
    return stdout.strip()


def run_output_with_fd9(
    command: list[str],
    *,
    cwd: Path,
    env: dict[str, str] | None = None,
    timeout: float = 60.0,
    allow_empty: bool = False,
    is_interrupted: Callable[[], bool],
    error_factory: Callable[[str], Exception],
) -> str:
    output = run_with_fd9(
        command, cwd=cwd, env=env, timeout=timeout,
        is_interrupted=is_interrupted, error_factory=error_factory,
    )
    if "\n" in output or not output:
        if allow_empty and not output:
            return output
        raise error_factory("invalid_command_output")
    return output


def docker_runtime_env(reference: str, *, source_commit: str | None = None) -> dict[str, str]:
    env = os.environ.copy()
    env["SOURCE_COMMIT"] = source_commit if source_commit is not None else "unknown"
    env["WUWATERM_RUNTIME_IMAGE"] = reference
    return env


def docker_surface_state(
    container: str,
    *,
    cwd: Path,
    fail_code: str,
    bad_output_code: str,
    is_interrupted: Callable[[], bool],
    error_factory: Callable[[str], Exception],
) -> tuple[bool, str, str] | None:
    """Return ``(running, image_id, Config.Image)``, or ``None`` when Docker proves absence."""
    try:
        returncode, stdout, stderr = execute_with_fd9(
            ["docker", "inspect", "--format", "{{.State.Running}}", container],
            cwd=cwd, timeout=60.0, is_interrupted=is_interrupted, error_factory=error_factory,
        )
    except OSError:
        raise error_factory(fail_code) from None
    if returncode != 0:
        if ABSENT_DOCKER_RE.search(stderr):
            return None
        raise error_factory(fail_code)
    running_raw = stdout.strip()
    if running_raw not in ("true", "false"):
        raise error_factory(bad_output_code)
    try:
        image = run_output_with_fd9(
            ["docker", "inspect", "--format", "{{.Image}}", container],
            cwd=cwd, is_interrupted=is_interrupted, error_factory=error_factory,
        )
        reference = run_output_with_fd9(
            ["docker", "inspect", "--format", "{{.Config.Image}}", container],
            cwd=cwd, is_interrupted=is_interrupted, error_factory=error_factory,
        )
    except Exception as exc:
        if getattr(exc, "code", None) == "interrupted":
            raise
        if getattr(exc, "code", None) in ("command_unavailable", "command_failed", "command_timeout"):
            raise error_factory(fail_code) from exc
        raise error_factory(bad_output_code) from exc
    return running_raw == "true", require_image_id(image, error_factory, bad_output_code), reference


def human_log(text: str, *, settle_result: bool) -> None:
    print(text, file=sys.stderr if settle_result else sys.stdout)


def report_settle_failure(*, settle_result: bool) -> None:
    if settle_result:
        print(f"{SETTLE_RESULT_PREFIX} kind=failed")


def _reject_symlink(path: Path, *, label: str) -> None:
    if path.is_symlink() or path.parent.is_symlink():
        raise ManifestError(f"{label} must not be or traverse a symlink: {path}")


_CONTAINER_SQLITE_BACKUP_SCRIPT = """
from contextlib import closing
import os
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path

source = Path(sys.argv[1])
if not source.is_file() or source.is_symlink():
    raise SystemExit(2)
fd, tmp_name = tempfile.mkstemp(prefix=".sqlite-bak-", suffix=".db")
os.close(fd)
tmp_path = Path(tmp_name)
try:
    os.chmod(tmp_path, 0o600)
    src_uri = f"{source.resolve().as_uri()}?mode=ro"
    with closing(sqlite3.connect(src_uri, uri=True, timeout=30.0)) as src_conn:
        with closing(sqlite3.connect(tmp_path, timeout=30.0)) as dst_conn:
            src_conn.backup(dst_conn)
    check_uri = f"{tmp_path.resolve().as_uri()}?mode=ro&immutable=1"
    with closing(sqlite3.connect(check_uri, uri=True)) as verify_conn:
        if verify_conn.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
            raise SystemExit(3)
    with tmp_path.open("rb") as stream:
        shutil.copyfileobj(stream, sys.stdout.buffer)
    sys.stdout.buffer.flush()
finally:
    tmp_path.unlink(missing_ok=True)
    for suffix in ("-wal", "-shm", "-journal"):
        tmp_path.with_name(tmp_path.name + suffix).unlink(missing_ok=True)
""".strip()


def _source_requires_container_backup(source: Path) -> bool:
    if not os.access(source, os.R_OK):
        return True
    return any(sidecar.exists() and not os.access(sidecar, os.R_OK) for sidecar in sqlite_sidecars(source))


def _docker_sqlite_backup_to_file(source: Path, destination_file: Path) -> None:
    source_dir = source.parent.resolve()
    try:
        inspect_proc = subprocess.run(
            ["docker", "inspect", "--format", "{{.State.Running}}\t{{.Config.Image}}\t{{json .Mounts}}", "wuwaterm-api"],
            capture_output=True, text=True, timeout=15.0, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ManifestError(f"sqlite container inspect failed: {exc}") from exc
    command: list[str] | None = None
    fallback_image = ""
    if inspect_proc.returncode == 0:
        parts = inspect_proc.stdout.strip().split("\t", 2)
        if len(parts) == 3:
            running_raw, container_image, mounts_raw = parts
            try:
                mounts = json.loads(mounts_raw)
            except (TypeError, json.JSONDecodeError):
                mounts = []
            has_matching_mount = isinstance(mounts, list) and any(
                isinstance(item, dict)
                and item.get("Destination") == "/app/state-api"
                and item.get("Type") == "bind"
                and item.get("Source")
                and Path(str(item["Source"])).resolve() == source_dir
                for item in mounts
            )
            if running_raw == "true" and has_matching_mount:
                command = [
                    "docker", "exec", "wuwaterm-api", "python", "-c",
                    _CONTAINER_SQLITE_BACKUP_SCRIPT, f"/app/state-api/{source.name}",
                ]
            elif container_image:
                fallback_image = container_image
    if command is None:
        image_ref = fallback_image or os.environ.get("WUWATERM_RUNTIME_IMAGE", "").strip()
        if not image_ref:
            raise ManifestError(
                f"sqlite source is not readable on host and no runtime container/image is available: {source}"
            )
        command = [
            "docker", "run", "--rm", "--entrypoint", "python",
            "-v", f"{source_dir}:/backup-src", image_ref,
            "-c", _CONTAINER_SQLITE_BACKUP_SCRIPT, f"/backup-src/{source.name}",
        ]
    try:
        with destination_file.open("wb") as dst_stream:
            proc = subprocess.run(command, stdout=dst_stream, stderr=subprocess.PIPE, timeout=60.0, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ManifestError(f"sqlite container backup failed: {exc}") from exc
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise ManifestError("sqlite container backup failed" + (f": {err}" if err else ""))


def backup_sqlite(source: Path, backup_dir: Path, deployment_id: str) -> Path | None:
    """Create a consistent hot backup of a SQLite database with mode 0600."""
    if not BACKUP_DEPLOYMENT_ID_RE.fullmatch(deployment_id):
        raise ManifestError("invalid deployment id for sqlite backup")
    _reject_symlink(backup_dir, label="backup directory")
    _reject_symlink(source, label="sqlite source")

    try:
        dir_stat = backup_dir.lstat()
    except FileNotFoundError:
        dir_stat = None
    except OSError as exc:
        raise ManifestError(f"cannot inspect backup directory {backup_dir}: {exc}") from exc
    if dir_stat is not None:
        if stat.S_ISLNK(dir_stat.st_mode):
            raise ManifestError(f"backup directory must not be a symlink: {backup_dir}")
        if not stat.S_ISDIR(dir_stat.st_mode):
            raise ManifestError(f"backup directory is not a directory: {backup_dir}")

    try:
        src_stat = source.lstat()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ManifestError(f"cannot inspect sqlite source {source}: {exc}") from exc
    if stat.S_ISLNK(src_stat.st_mode):
        raise ManifestError(f"sqlite source must not be a symlink: {source}")
    if not stat.S_ISREG(src_stat.st_mode):
        raise ManifestError(f"sqlite source is not a regular file: {source}")
    for sidecar in sqlite_sidecars(source):
        if sidecar.is_symlink():
            raise ManifestError(f"sqlite source sidecar must not be a symlink: {sidecar}")

    backup_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    post_dir_stat = backup_dir.lstat()
    if stat.S_ISLNK(post_dir_stat.st_mode) or not stat.S_ISDIR(post_dir_stat.st_mode):
        raise ManifestError(f"backup directory must be a regular directory: {backup_dir}")
    os.chmod(backup_dir, 0o700)

    old_umask = os.umask(0o177)
    try:
        fd, tmp_name = tempfile.mkstemp(prefix=f".devices.{deployment_id}.", suffix=".db.tmp", dir=backup_dir)
    finally:
        os.umask(old_umask)
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        os.chmod(tmp_path, 0o600)
        if _source_requires_container_backup(source):
            _docker_sqlite_backup_to_file(source, tmp_path)
        else:
            source_uri = f"{source.resolve().as_uri()}?mode=ro"
            old_umask = os.umask(0o177)
            try:
                with closing(sqlite3.connect(source_uri, uri=True, timeout=30.0)) as src_conn:
                    with closing(sqlite3.connect(tmp_path, timeout=30.0)) as dst_conn:
                        src_conn.backup(dst_conn)
            finally:
                os.umask(old_umask)
        os.chmod(tmp_path, 0o600)
        _fsync_file(tmp_path)
        check_uri = f"{tmp_path.resolve().as_uri()}?mode=ro&immutable=1"
        with closing(sqlite3.connect(check_uri, uri=True)) as verify_conn:
            rows = verify_conn.execute("PRAGMA quick_check").fetchall()
        if rows != [("ok",)]:
            raise ManifestError(f"sqlite backup quick_check failed: {rows!r}")
        digest = sha256_file(tmp_path)
        destination = backup_dir / f"devices.{deployment_id}.{digest}.db"
        if destination.exists() or destination.is_symlink():
            raise ManifestError(f"refusing to overwrite existing sqlite backup: {destination}")
        os.replace(tmp_path, destination)
        _fsync_directory(backup_dir)
        return destination
    except sqlite3.Error as exc:
        raise ManifestError(f"sqlite hot backup failed: {exc}") from exc
    finally:
        tmp_path.unlink(missing_ok=True)
        for sidecar in sqlite_sidecars(tmp_path):
            sidecar.unlink(missing_ok=True)


PROVENANCE_KEYS = (
    "schema_version",
    "source_profile",
    "source_repo_url",
    "source_commit",
    "source_game_version",
    "source_resource_version",
    "source_changelist",
    "wutheringdata_commit",
)


def _sqlite_ro_uri(path: Path, *, immutable: bool, label: str, code: str | None = None) -> str:
    if not path.is_file():
        raise ManifestError(f"{label} is missing: {path}", code=code)
    if immutable and path.is_symlink():
        raise ManifestError(f"{label} must not be a symlink: {path}", code=code)
    if immutable and has_sqlite_sidecars(path):
        raise ManifestError(f"{label} sidecar exists: {path}", code=code)
    uri = f"{path.resolve().as_uri()}?mode=ro"
    return uri + "&immutable=1" if immutable else uri


def read_db_provenance(
    path: Path,
    *,
    require_active_profile: bool = True,
    immutable: bool = False,
    allow_legacy_schema: bool = False,
) -> dict[str, str]:
    """Read and validate the dictionary's recorded provenance.

    ``allow_legacy_schema`` admits a schema-2 database (no localized side
    table) for callers that keep serving one unchanged, such as a runtime-only
    update. Every other check stays exact, and a full deployment keeps the
    default strict schema-3 requirement.
    """
    uri = _sqlite_ro_uri(path, immutable=immutable, label="database")
    try:
        with closing(sqlite3.connect(uri, uri=True)) as conn:
            rows = conn.execute("SELECT key, value FROM metadata ORDER BY key").fetchall()
    except sqlite3.Error as exc:
        raise ManifestError(f"cannot read database provenance: {exc}") from exc
    metadata = {str(key): str(value) for key, value in rows}
    missing = [key for key in PROVENANCE_KEYS if not metadata.get(key)]
    if missing:
        raise ManifestError(f"database provenance is incomplete: {', '.join(missing)}")
    if not require_active_profile:
        return {key: metadata[key] for key in PROVENANCE_KEYS}
    profile_name = metadata.get("source_profile", "")
    try:
        profile = get_source_profile(profile_name)
    except ValueError as exc:
        raise ManifestError(str(exc)) from exc
    expected = {
        "schema_version": SCHEMA_VERSION,
        "source_profile": profile.name,
        "source_repo_url": profile.repo_url,
        "source_commit": profile.pinned_commit,
        "source_game_version": profile.expected_game_version,
        "source_resource_version": profile.expected_resource_version,
        "source_changelist": profile.expected_changelist,
        "wutheringdata_commit": profile.pinned_commit,
    }
    for key, value in expected.items():
        if (
            key == "schema_version"
            and allow_legacy_schema
            and metadata.get(key) in LEGACY_SCHEMA_VERSIONS
        ):
            continue
        if value is None:
            if not metadata.get(key):
                raise ManifestError(f"database metadata {key} is missing")
        elif metadata.get(key) != value:
            raise ManifestError(
                f"database metadata {key} mismatch: expected {value!r}, got {metadata.get(key)!r}"
            )
    return {key: metadata[key] for key in PROVENANCE_KEYS}


def read_kb_terms_db_revision(path: Path, *, immutable: bool = False) -> str:
    """Read ``kb_metadata.terms_db_revision`` from a companion ``knowledge.db``."""
    uri = _sqlite_ro_uri(path, immutable=immutable, label="knowledge database")
    try:
        with closing(sqlite3.connect(uri, uri=True)) as conn:
            rows = conn.execute(
                "SELECT key, value FROM kb_metadata WHERE key IN ('kb_schema_version', 'terms_db_revision')"
            ).fetchall()
    except sqlite3.Error as exc:
        raise ManifestError(f"cannot read knowledge database metadata: {exc}") from exc
    metadata = {str(key): str(value) for key, value in rows}
    if metadata.get("kb_schema_version") != KB_SCHEMA_VERSION:
        raise ManifestError(
            f"knowledge database schema version mismatch: expected {KB_SCHEMA_VERSION!r}, got {metadata.get('kb_schema_version')!r}"
        )
    revision = metadata.get("terms_db_revision", "")
    if not SHA256_RE.fullmatch(revision):
        raise ManifestError("knowledge database terms_db_revision is missing or invalid")
    return revision


def file_stat_identity(path: Path) -> dict[str, int]:
    """Read immutable file identity metadata without following symlinks."""
    st = path.stat(follow_symlinks=False)
    return {"ino": st.st_ino, "size": st.st_size, "mtime_ns": st.st_mtime_ns, "ctime_ns": st.st_ctime_ns}


def sqlite_sidecars(path: Path) -> tuple[Path, ...]:
    return tuple(path.with_name(path.name + suffix) for suffix in SQLITE_SIDECAR_SUFFIXES)


def has_sqlite_sidecars(path: Path) -> bool:
    return any(sidecar.exists() or sidecar.is_symlink() for sidecar in sqlite_sidecars(path))


def discard_sqlite_sidecars(
    path: Path, error_factory: Callable[[str], Exception], code: str
) -> None:
    """Remove a stopped writer's residual ``-wal``/``-shm``/``-journal`` files.

    Call this only after proving that every process which opens ``path`` has
    stopped: a running writer's sidecar is pending data, while a killed writer's
    sidecar would be replayed by SQLite over the next bytes written to the base
    file. A sidecar that is a symlink is refused, never followed and never
    removed.
    """
    sidecars = sqlite_sidecars(path)
    for sidecar in sidecars:
        if sidecar.is_symlink():
            raise error_factory(code)
    for sidecar in sidecars:
        try:
            if not sidecar.exists():
                continue
            durable_remove(sidecar)
            if sidecar.exists() or sidecar.is_symlink():
                raise error_factory(code)
        except OSError:
            raise error_factory(code) from None


def validate_kb_relpath(value: object) -> str:
    """Validate a host-relative companion ``knowledge.db`` path under ``data/``."""
    if (
        type(value) is not str
        or not value
        or len(value) > 200
        or any(ch.isspace() or ord(ch) < 32 for ch in value)
        or not value.startswith("data/")
    ):
        raise ManifestError("invalid knowledge database path", code="invalid_kb_path")
    parts = value.split("/")
    if (
        len(parts) < 2
        or any(part in ("", ".", "..") for part in parts)
        or value == "data/terms.db"
        or parts[1] in KB_FORBIDDEN_SUBDIRS
        or any(value.endswith(suffix) for suffix in SQLITE_SIDECAR_SUFFIXES)
    ):
        raise ManifestError("invalid knowledge database path", code="invalid_kb_path")
    return value


def _parse_env_var(env_path: Path, key: str) -> str | None:
    """Read a single key from a ``.env`` file as plain data without shell evaluation."""
    if env_path.is_symlink() or not env_path.is_file():
        return None
    try:
        lines = env_path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError) as exc:
        raise ManifestError(f"cannot read env file {env_path}: {exc}", code="invalid_kb_path") from None
    result: str | None = None
    for raw_line in lines:
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        if "=" not in line:
            continue
        name, raw_value = line.split("=", 1)
        if name.strip() != key:
            continue
        value = raw_value.strip()
        if value and value[0] in ("'", '"'):
            quote = value[0]
            end = value.find(quote, 1)
            if end != -1 and (not value[end + 1 :].strip() or value[end + 1 :].strip().startswith("#")):
                value = value[1:end].strip()
        elif value.startswith("#"):
            value = ""
        else:
            value = re.split(r"\s+#", value, maxsplit=1)[0].strip()
        result = value
    return result


def normalize_kb_env_path(raw: str) -> str:
    """Normalize ``WUWATERM_API_KNOWLEDGE_DB_PATH`` to a validated host-relative ``data/...`` path."""
    if raw.startswith("/app/data/"):
        relpath = "data/" + raw[len("/app/data/") :]
    elif raw.startswith("data/"):
        relpath = raw
    else:
        raise ManifestError("invalid knowledge database path", code="invalid_kb_path")
    return validate_kb_relpath(relpath)


def confine_kb_path(root: Path, relpath: str, *, require_file: bool = False) -> Path:
    """Resolve ``relpath`` under ``root`` while rejecting symlinks and non-regular targets."""
    validated = validate_kb_relpath(relpath)
    parts = validated.split("/")
    current = root.resolve()
    for index, part in enumerate(parts):
        current = current / part
        if current.is_symlink():
            raise ManifestError(
                f"knowledge database path must not cross a symlink: {validated}",
                code="knowledge_database_symlink",
            )
        if index < len(parts) - 1 and current.exists() and not current.is_dir():
            raise ManifestError(f"knowledge database parent is not a directory: {validated}", code="invalid_kb_path")
    if require_file:
        if not current.exists():
            raise ManifestError(f"knowledge database is missing: {validated}", code="knowledge_database_missing")
        if not current.is_file():
            raise ManifestError(f"knowledge database is not a regular file: {validated}", code="invalid_knowledge_database")
    elif current.exists() and not current.is_file():
        raise ManifestError(f"knowledge database path is not a regular file: {validated}", code="invalid_kb_path")
    return current


def resolve_env_kb_setting(root: Path) -> tuple[str, str | None]:
    """Return ``('configured', relpath)``, ``('disabled', None)``, or ``('unset', None)``."""
    raw = _parse_env_var(root / ".env", "WUWATERM_API_KNOWLEDGE_DB_PATH")
    if raw is None:
        return "unset", None
    if raw.strip().lower() in ("", "off", "none", "disabled"):
        return "disabled", None
    relpath = normalize_kb_env_path(raw)
    confine_kb_path(root, relpath, require_file=False)
    return "configured", relpath


def resolve_knowledge_db_relpath(root: Path) -> str | None:
    """Resolve managed companion ``knowledge.db`` path under full-update semantics."""
    state, relpath = resolve_env_kb_setting(root)
    if state == "configured":
        return relpath
    if state == "disabled":
        return None
    default_kb = root / "data" / "knowledge.db"
    if (root / "data").is_symlink() or default_kb.is_symlink():
        raise ManifestError("invalid knowledge database path", code="invalid_kb_path")
    if not default_kb.exists():
        return None
    if not default_kb.is_file():
        raise ManifestError("invalid knowledge database path", code="invalid_kb_path")
    confine_kb_path(root, "data/knowledge.db", require_file=True)
    return "data/knowledge.db"


def _kb_table_shape_ok(tables: set[str], *, allow_v4: bool = False) -> bool:
    """Whether ``tables`` is a legal companion knowledge table shape.

    The parallel corpus is opt-in and the structured archive/mined tables are
    one optional group: both may be absent (an older artifact) but never
    partially present. ``allow_v4`` also recognizes the historical corpus
    shape without ShowTalk occurrences, only so the caller can report the
    rebuild it needs instead of a generic schema error.
    """
    present_structured = EXPECTED_KB_STRUCTURED_TABLES & tables
    if present_structured not in (frozenset(), EXPECTED_KB_STRUCTURED_TABLES):
        return False
    if tables & EXPECTED_KB_ATOMIC_TABLES not in (set(), EXPECTED_KB_ATOMIC_TABLES):
        return False
    base = tables - EXPECTED_KB_STRUCTURED_TABLES - EXPECTED_KB_ATOMIC_TABLES
    allowed = {EXPECTED_KB_LEGACY_TABLES, EXPECTED_KB_CORE_TABLES}
    if allow_v4:
        allowed.add(EXPECTED_KB_LEGACY_TABLES - {"dialogue_occurrence"})
    return base in allowed


def read_knowledge_identity(
    root: Path, relpath: str, *, expected_terms_revision: str | None = None
) -> KnowledgeIdentity:
    """Read and verify companion ``knowledge.db`` identity without modifying any file."""
    kb_path = confine_kb_path(root, relpath, require_file=True)
    if has_sqlite_sidecars(kb_path):
        raise ManifestError(f"knowledge database sidecar exists: {relpath}", code="knowledge_database_sidecar")
    try:
        before_stat = file_stat_identity(kb_path)
    except OSError as exc:
        raise ManifestError(f"cannot stat knowledge database: {exc}", code="invalid_knowledge_database") from None
    database_uri = f"{kb_path.resolve().as_uri()}?mode=ro&immutable=1"
    try:
        with closing(sqlite3.connect(database_uri, uri=True)) as conn:
            tables = {str(row[0]) for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
            # The parallel corpus is opt-in now, so both the full and the
            # corpus-free shape are current. A v4 artifact (corpus, no ShowTalk
            # occurrences) is recognized only to report the required rebuild.
            if not _kb_table_shape_ok(tables, allow_v4=True):
                raise ManifestError("knowledge database table schema mismatch", code="knowledge_database_schema_mismatch")
            rows = conn.execute(
                "SELECT key, value FROM kb_metadata WHERE key IN "
                "('kb_schema_version', 'terms_db_revision', 'kb_builder_version', "
                "'kb_feature_fingerprint', ?)",
                (KB_PARALLEL_CORPUS_METADATA_KEY,),
            ).fetchall()
    except ManifestError:
        raise
    except sqlite3.Error as exc:
        raise ManifestError(f"cannot read knowledge database metadata: {exc}", code="invalid_knowledge_database") from None
    metadata = {str(key): str(value) for key, value in rows}
    if metadata.get("kb_schema_version") != KB_SCHEMA_VERSION:
        raise ManifestError("knowledge database schema version mismatch", code="knowledge_database_schema_mismatch")
    corpus_marker = metadata.get(KB_PARALLEL_CORPUS_METADATA_KEY)
    if corpus_marker is not None:
        if corpus_marker not in (
            KB_PARALLEL_CORPUS_INCLUDED,
            KB_PARALLEL_CORPUS_ABSENT,
        ):
            raise ManifestError(
                "knowledge database has an unsupported "
                f"{KB_PARALLEL_CORPUS_METADATA_KEY}: {corpus_marker!r}",
                code="knowledge_database_schema_mismatch",
            )
        if (corpus_marker == KB_PARALLEL_CORPUS_INCLUDED) != ("parallel_text" in tables):
            raise ManifestError(
                f"knowledge database {KB_PARALLEL_CORPUS_METADATA_KEY}="
                f"{corpus_marker!r} disagrees with its table set",
                code="knowledge_database_schema_mismatch",
            )
    revision = metadata.get("terms_db_revision", "")
    if not SHA256_RE.fullmatch(revision):
        raise ManifestError("knowledge database terms_db_revision is missing or invalid", code="invalid_knowledge_database")
    if expected_terms_revision is not None and revision != expected_terms_revision:
        raise ManifestError(
            "knowledge database terms_db_revision mismatch against terms.db",
            code="knowledge_database_revision_mismatch",
        )
    # Builder identity is part of the artifact identity, not decoration: a
    # Core upgrade can change the builder contract (and with it the feature
    # fingerprint) while the upstream terms revision stays put, so a
    # revision-only check would admit a knowledge.db the new builder never
    # produced. Refuse here, in the one identity reader every runtime-only
    # admission goes through; the full deployment path rebuilds the artifact
    # and never reads the stale one back through this function.
    actual_builder_version = metadata.get("kb_builder_version", "")
    actual_fingerprint = metadata.get("kb_feature_fingerprint", "")
    if (
        actual_builder_version == KB_BUILDER_VERSION
        and not EXPECTED_KB_STRUCTURED_TABLES <= tables
    ):
        raise ManifestError(
            "knowledge database is missing its structured tables",
            code="knowledge_database_schema_mismatch",
        )
    if (
        actual_builder_version == KB_BUILDER_VERSION
        and "parallel_text" in tables
        and "dialogue_occurrence" not in tables
    ):
        raise ManifestError(
            "knowledge database parallel corpus is missing its dialogue occurrences",
            code="knowledge_database_schema_mismatch",
        )
    if not _kb_table_shape_ok(tables) and actual_builder_version in ("", KB_BUILDER_VERSION):
        raise ManifestError("knowledge database table schema mismatch", code="knowledge_database_schema_mismatch")
    expected_fingerprint = compute_kb_feature_fingerprint()
    if actual_fingerprint == expected_fingerprint and not EXPECTED_KB_ATOMIC_TABLES <= tables:
        raise ManifestError(
            "knowledge database is missing its atomic fact tables",
            code="knowledge_database_schema_mismatch",
        )
    if actual_builder_version != KB_BUILDER_VERSION or actual_fingerprint != expected_fingerprint:
        raise ManifestError(
            "knowledge.db builder identity drift: "
            f"kb_builder_version={actual_builder_version or 'missing'!r} "
            f"(expected {KB_BUILDER_VERSION!r}), "
            f"kb_feature_fingerprint={actual_fingerprint or 'missing'!r} "
            f"(expected {expected_fingerprint!r}); "
            "rebuild knowledge.db with the current builder via a coordinated "
            "full deployment before using --runtime-only",
            code="knowledge_database_builder_drift",
        )
    try:
        digest = sha256_file(kb_path)
        after_stat = file_stat_identity(kb_path)
    except OSError as exc:
        raise ManifestError(f"cannot hash knowledge database: {exc}", code="invalid_knowledge_database") from None
    if before_stat != after_stat:
        raise ManifestError("knowledge database changed while reading identity", code="knowledge_database_changed")
    if has_sqlite_sidecars(kb_path):
        raise ManifestError(f"knowledge database sidecar appeared: {relpath}", code="knowledge_database_sidecar")
    return KnowledgeIdentity(
        relpath=relpath,
        sha256=digest,
        stat=after_stat,
        terms_db_revision=revision,
        kb_builder_version=actual_builder_version,
        kb_feature_fingerprint=actual_fingerprint,
    )


def read_data_identity(
    root: Path,
    *,
    kb_relpath: str | None = None,
    require_active_profile: bool = True,
    allow_legacy_schema: bool = False,
) -> DataIdentity:
    """Read immutable identities of ``terms.db`` and optional companion ``knowledge.db``."""
    data_root = root / "data"
    if not data_root.is_dir() or data_root.is_symlink():
        raise ManifestError("data directory is missing or symlinked", code="invalid_database")
    terms_path = data_root / "terms.db"
    if not terms_path.is_file() or terms_path.is_symlink():
        raise ManifestError("terms database is missing or symlinked", code="invalid_database")
    if has_sqlite_sidecars(terms_path):
        raise ManifestError("terms database sidecar exists", code="database_sidecar")
    try:
        before_stat = file_stat_identity(terms_path)
        provenance = read_db_provenance(
            terms_path,
            require_active_profile=require_active_profile,
            immutable=True,
            allow_legacy_schema=allow_legacy_schema,
        )
        terms_revision = compute_terms_db_revision(terms_path, immutable=True)
        terms_sha256 = sha256_file(terms_path)
        after_stat = file_stat_identity(terms_path)
    except ManifestError as exc:
        if exc.code is not None:
            raise
        raise ManifestError(str(exc), code="invalid_database") from None
    except (OSError, sqlite3.Error, KnowledgeBaseError) as exc:
        raise ManifestError(str(exc), code="invalid_database") from None
    if before_stat != after_stat:
        raise ManifestError("terms database changed while reading identity", code="database_changed")
    if has_sqlite_sidecars(terms_path):
        raise ManifestError("terms database sidecar appeared", code="database_sidecar")

    knowledge: KnowledgeIdentity | None = None
    if kb_relpath is not None:
        knowledge = read_knowledge_identity(root, kb_relpath, expected_terms_revision=terms_revision)
        try:
            final_terms_stat = file_stat_identity(terms_path)
        except OSError:
            raise ManifestError("terms database changed while reading knowledge identity", code="database_changed") from None
        if final_terms_stat != after_stat:
            raise ManifestError("terms database changed while reading knowledge identity", code="database_changed")
        if has_sqlite_sidecars(terms_path):
            raise ManifestError("terms database sidecar appeared", code="database_sidecar")

    return DataIdentity(
        terms_sha256=terms_sha256,
        terms_stat=after_stat,
        terms_revision=terms_revision,
        terms_provenance=provenance,
        knowledge=knowledge,
    )


def _validate_timestamp(value: str) -> None:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ManifestError(f"invalid deployment timestamp: {value!r}") from exc
    if parsed.tzinfo is None:
        raise ManifestError("deployment timestamp must include a timezone")


def build_manifest(
    *,
    source_commit: str,
    image_ref: str,
    image_id: str,
    image_digest: str,
    image_revision: str,
    db_path: Path,
    db_display_path: str,
    backup_path: str,
    deployment_utc: str,
    immutable: bool = False,
    kb_path: Path | None = None,
    kb_display_path: str | None = None,
    kb_backup_path: str | None = None,
    allow_legacy_schema: bool = False,
) -> dict[str, Any]:
    if not COMMIT_RE.fullmatch(source_commit):
        raise ManifestError("source commit must be a 40-character lowercase hex SHA")
    if image_revision != source_commit:
        raise ManifestError(f"image revision mismatch: expected {source_commit}, got {image_revision}")
    if not image_ref or not image_id or not image_digest:
        raise ManifestError("image ref, id and digest must be non-empty")
    _validate_timestamp(deployment_utc)
    metadata = read_db_provenance(
        db_path, immutable=immutable, allow_legacy_schema=allow_legacy_schema
    )
    payload: dict[str, Any] = {
        "schema_version": MANIFEST_SCHEMA_VERSION,
        "source_commit": source_commit,
        "image": {"ref": image_ref, "id": image_id, "digest": image_digest, "revision": image_revision},
        "database": {"path": db_display_path, "sha256": sha256_file(db_path), "provenance": metadata},
        "deployment_utc": deployment_utc,
        "backup_path": backup_path,
    }
    if kb_path is not None:
        display = kb_display_path if kb_display_path else "data/knowledge.db"
        backup = kb_backup_path if kb_backup_path else "none"
        kb_revision = read_kb_terms_db_revision(kb_path, immutable=immutable)
        try:
            terms_revision = compute_terms_db_revision(db_path, immutable=immutable)
        except KnowledgeBaseError as exc:
            raise ManifestError(str(exc)) from exc
        if kb_revision != terms_revision:
            raise ManifestError("knowledge database terms_db_revision mismatch against terms.db")
        payload["knowledge_database"] = {
            "path": display,
            "sha256": sha256_file(kb_path),
            "terms_db_revision": kb_revision,
            "backup_path": backup,
        }
    return payload


def _load_manifest(path: Path) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ManifestError(f"cannot read deployment manifest {path}: {exc}") from exc
    if not isinstance(payload, dict):
        raise ManifestError("deployment manifest must be a JSON object")
    return payload


def verify_manifest(
    path: Path,
    *,
    source_commit: str,
    image_id: str,
    image_digest: str | None,
    db_path: Path,
    immutable: bool = False,
    kb_path: Path | None = None,
    require_no_kb: bool = False,
) -> dict[str, Any]:
    payload = _load_manifest(path)
    required_top = {"schema_version", "source_commit", "image", "database", "deployment_utc", "backup_path"}
    if not (required_top <= set(payload) <= (required_top | {"knowledge_database"})):
        raise ManifestError(f"manifest fields mismatch: got {sorted(payload)}")
    if payload["schema_version"] != MANIFEST_SCHEMA_VERSION:
        raise ManifestError("manifest schema version mismatch")
    if payload["source_commit"] != source_commit:
        raise ManifestError("manifest source commit mismatch")
    _validate_timestamp(str(payload["deployment_utc"]))

    image = payload.get("image")
    if not isinstance(image, dict) or set(image) != {"ref", "id", "digest", "revision"}:
        raise ManifestError("manifest image fields mismatch")
    if image["id"] != image_id:
        raise ManifestError("manifest image identity mismatch")
    if image_digest is not None and image["digest"] != image_digest:
        raise ManifestError("manifest image digest mismatch")
    if image["revision"] != source_commit:
        raise ManifestError("manifest image revision mismatch")

    database = payload.get("database")
    if not isinstance(database, dict) or set(database) != {"path", "sha256", "provenance"}:
        raise ManifestError("manifest database fields mismatch")
    if database["sha256"] != sha256_file(db_path):
        raise ManifestError("manifest database hash mismatch")
    if database["provenance"] != read_db_provenance(db_path, require_active_profile=False, immutable=immutable):
        raise ManifestError("manifest database provenance mismatch")

    if "knowledge_database" in payload:
        if require_no_kb:
            raise ManifestError("manifest unexpectedly includes knowledge_database")
        kb_section = payload["knowledge_database"]
        if not isinstance(kb_section, dict) or set(kb_section) != {"path", "sha256", "terms_db_revision", "backup_path"}:
            raise ManifestError("manifest knowledge_database fields mismatch")
        if (
            type(kb_section["path"]) is not str
            or not kb_section["path"]
            or type(kb_section["backup_path"]) is not str
            or not kb_section["backup_path"]
            or type(kb_section["sha256"]) is not str
            or not SHA256_RE.fullmatch(kb_section["sha256"])
            or type(kb_section["terms_db_revision"]) is not str
            or not SHA256_RE.fullmatch(kb_section["terms_db_revision"])
        ):
            raise ManifestError("manifest knowledge_database values invalid")
        try:
            terms_revision = compute_terms_db_revision(db_path, immutable=immutable)
        except KnowledgeBaseError as exc:
            raise ManifestError(str(exc)) from exc
        if kb_section["terms_db_revision"] != terms_revision:
            raise ManifestError("manifest knowledge_database terms_db_revision mismatch against terms.db")
        if kb_path is not None:
            if kb_section["sha256"] != sha256_file(kb_path):
                raise ManifestError("manifest knowledge_database hash mismatch")
            if read_kb_terms_db_revision(kb_path, immutable=immutable) != kb_section["terms_db_revision"]:
                raise ManifestError("manifest knowledge_database terms_db_revision mismatch")
    elif kb_path is not None:
        raise ManifestError("manifest is missing knowledge_database binding")

    return payload


def write_manifest(path: Path, payload: dict[str, Any]) -> None:
    encoded = (json.dumps(payload, ensure_ascii=True, sort_keys=True, indent=2) + "\n").encode()
    try:
        write_bytes_atomic(path, encoded, mode=0o444, exclusive=True)
    except FileExistsError:
        raise ManifestError(f"immutable deployment manifest already exists: {path}")


def publish_commit_pointer(path: Path, source_commit: str) -> None:
    if not COMMIT_RE.fullmatch(source_commit):
        raise ManifestError("source commit must be a 40-character lowercase hex SHA")
    write_bytes_atomic(path, f"{source_commit}\n".encode("ascii"), mode=0o444)


def verify_commit_pointer(path: Path, source_commit: str) -> None:
    try:
        actual = path.read_bytes()
    except OSError as exc:
        raise ManifestError(f"cannot read deployment pointer {path}: {exc}") from exc
    if actual != f"{source_commit}\n".encode("ascii"):
        raise ManifestError("deployment pointer readback mismatch")


def main() -> int:
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command", required=True)

    create = subparsers.add_parser("create")
    create.add_argument("--path", required=True, type=Path)
    create.add_argument("--source-commit", required=True)
    create.add_argument("--image-ref", required=True)
    create.add_argument("--image-id", required=True)
    create.add_argument("--image-digest", required=True)
    create.add_argument("--image-revision", required=True)
    create.add_argument("--db", required=True, type=Path)
    create.add_argument("--db-display-path", default="data/terms.db")
    create.add_argument("--backup-path", required=True)
    create.add_argument("--deployment-utc", required=True)
    create.add_argument("--kb", type=Path, default=None)
    create.add_argument("--kb-display-path", default=None)
    create.add_argument("--kb-backup-path", default="none")
    create.add_argument("--immutable", action="store_true")

    verify = subparsers.add_parser("verify")
    verify.add_argument("--path", required=True, type=Path)
    verify.add_argument("--source-commit", required=True)
    verify.add_argument("--image-id", required=True)
    verify.add_argument("--image-digest")
    verify.add_argument("--db", required=True, type=Path)
    verify.add_argument("--kb", type=Path, default=None)
    verify.add_argument("--immutable", action="store_true")

    publish_pointer = subparsers.add_parser("publish-pointer")
    publish_pointer.add_argument("--path", required=True, type=Path)
    publish_pointer.add_argument("--source-commit", required=True)

    replace_file = subparsers.add_parser("durable-replace")
    replace_file.add_argument("--source", required=True, type=Path)
    replace_file.add_argument("--destination", required=True, type=Path)

    remove_file = subparsers.add_parser("durable-remove")
    remove_file.add_argument("--path", required=True, type=Path)

    verify_pointer = subparsers.add_parser("verify-pointer")
    verify_pointer.add_argument("--path", required=True, type=Path)
    verify_pointer.add_argument("--source-commit", required=True)

    backup_sqlite_parser = subparsers.add_parser("backup-sqlite")
    backup_sqlite_parser.add_argument("--source", required=True, type=Path)
    backup_sqlite_parser.add_argument("--backup-dir", required=True, type=Path)
    backup_sqlite_parser.add_argument("--deployment-id", required=True)

    args = parser.parse_args()
    try:
        if args.command in ("create", "publish-pointer", "durable-replace", "durable-remove", "backup-sqlite"):
            deployment_admission.admit_legacy(ROOT)
            if args.command == "durable-replace":
                paths: tuple[Path, ...] = (args.source, args.destination)
            elif args.command == "backup-sqlite":
                paths = (args.source, args.backup_dir)
            else:
                paths = (args.path,)
            if args.command == "create" and not args.immutable:
                paths += (args.db, *sqlite_sidecars(args.db))
                if args.kb is not None:
                    paths += (args.kb, *sqlite_sidecars(args.kb))
            deployment_admission.require_root_paths(ROOT, *paths)
        if args.command == "create":
            payload = build_manifest(
                source_commit=args.source_commit,
                image_ref=args.image_ref,
                image_id=args.image_id,
                image_digest=args.image_digest,
                image_revision=args.image_revision,
                db_path=args.db,
                db_display_path=args.db_display_path,
                backup_path=args.backup_path,
                deployment_utc=args.deployment_utc,
                immutable=args.immutable,
                kb_path=args.kb,
                kb_display_path=args.kb_display_path,
                kb_backup_path=args.kb_backup_path,
            )
            if args.path.exists():
                verified = verify_manifest(
                    args.path,
                    source_commit=args.source_commit,
                    image_id=args.image_id,
                    image_digest=args.image_digest,
                    db_path=args.db,
                    immutable=args.immutable,
                    kb_path=args.kb,
                    require_no_kb=args.kb is None,
                )
                if args.kb is not None:
                    expected_display = args.kb_display_path if args.kb_display_path else "data/knowledge.db"
                    if verified["knowledge_database"]["path"] != expected_display:
                        raise ManifestError("manifest knowledge_database path mismatch")
            else:
                write_manifest(args.path, payload)
        elif args.command == "verify":
            verify_manifest(
                args.path,
                source_commit=args.source_commit,
                image_id=args.image_id,
                image_digest=args.image_digest,
                db_path=args.db,
                immutable=True,
                kb_path=args.kb,
            )
        elif args.command == "publish-pointer":
            publish_commit_pointer(args.path, args.source_commit)
        elif args.command == "durable-replace":
            durable_replace(args.source, args.destination)
        elif args.command == "durable-remove":
            durable_remove(args.path)
        elif args.command == "backup-sqlite":
            result_path = backup_sqlite(source=args.source, backup_dir=args.backup_dir, deployment_id=args.deployment_id)
            print("none" if result_path is None else str(result_path))
        else:
            verify_commit_pointer(args.path, args.source_commit)
    except deployment_admission.AdmissionError as exc:
        print(f"deployment admission refused: {exc}", file=sys.stderr)
        return 1
    except ManifestError as exc:
        print(f"deployment manifest error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
