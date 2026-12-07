from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sqlite3
import stat
import subprocess
import sys
import tempfile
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
from wuwaterm.db import SCHEMA_VERSION  # noqa: E402
from wuwaterm.knowledge_db import (  # noqa: E402
    EXPECTED_KB_ALL_TABLES,
    KB_SCHEMA_VERSION,
    KnowledgeBaseError,
    compute_terms_db_revision,
)

# Where data/, .deployments/ and .deploy_commit live: the checkout itself, or
# the base directory above `releases/rN`.
ROOT = deployment_admission.state_root(CODE_ROOT)


MANIFEST_SCHEMA_VERSION = 1
COMMIT_RE = re.compile(r"^[0-9a-f]{40}$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
BACKUP_DEPLOYMENT_ID_RE = re.compile(r"^[0-9A-Za-z_-]{1,128}$")
KB_FORBIDDEN_SUBDIRS = frozenset({"candidates", "deployment-backups", "wutheringdata"})
SQLITE_SIDECAR_SUFFIXES = ("-wal", "-shm", "-journal")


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
    return any(
        sidecar.exists() and not os.access(sidecar, os.R_OK)
        for sidecar in sqlite_sidecars(source)
    )


def _docker_sqlite_backup_to_file(source: Path, destination_file: Path) -> None:
    source_dir = source.parent.resolve()
    inspect_proc = subprocess.run(
        [
            "docker",
            "inspect",
            "--format",
            "{{.State.Running}}\t{{.Config.Image}}\t{{json .Mounts}}",
            "wuwaterm-api",
        ],
        capture_output=True,
        text=True,
        timeout=15.0,
        check=False,
    )
    command: list[str] | None = None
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
                    "docker",
                    "exec",
                    "wuwaterm-api",
                    "python",
                    "-c",
                    _CONTAINER_SQLITE_BACKUP_SCRIPT,
                    f"/app/state-api/{source.name}",
                ]
            elif container_image:
                command = [
                    "docker",
                    "run",
                    "--rm",
                    "--entrypoint",
                    "python",
                    "-v",
                    f"{source_dir}:/backup-src",
                    container_image,
                    "-c",
                    _CONTAINER_SQLITE_BACKUP_SCRIPT,
                    f"/backup-src/{source.name}",
                ]
    if command is None:
        image_ref = os.environ.get("WUWATERM_RUNTIME_IMAGE", "").strip()
        if not image_ref:
            raise ManifestError(
                f"sqlite source is not readable on host and no runtime container/image is available: {source}"
            )
        command = [
            "docker",
            "run",
            "--rm",
            "--entrypoint",
            "python",
            "-v",
            f"{source_dir}:/backup-src",
            image_ref,
            "-c",
            _CONTAINER_SQLITE_BACKUP_SCRIPT,
            f"/backup-src/{source.name}",
        ]
    try:
        with destination_file.open("wb") as dst_stream:
            proc = subprocess.run(
                command,
                stdout=dst_stream,
                stderr=subprocess.PIPE,
                timeout=60.0,
                check=False,
            )
    except OSError as exc:
        raise ManifestError(f"sqlite container backup failed: {exc}") from exc
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise ManifestError(
            "sqlite container backup failed" + (f": {err}" if err else "")
        )


def backup_sqlite(
    source: Path,
    backup_dir: Path,
    deployment_id: str,
) -> Path | None:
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
        fd, tmp_name = tempfile.mkstemp(
            prefix=f".devices.{deployment_id}.",
            suffix=".db.tmp",
            dir=backup_dir,
        )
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


def read_db_provenance(
    path: Path, *, require_active_profile: bool = True, immutable: bool = False
) -> dict[str, str]:
    if not path.is_file():
        raise ManifestError(f"database is missing: {path}")
    if immutable and path.is_symlink():
        raise ManifestError(f"database must not be a symlink: {path}")
    if immutable and any(
        path.with_name(path.name + suffix).exists()
        or path.with_name(path.name + suffix).is_symlink()
        for suffix in ("-wal", "-shm", "-journal")
    ):
        raise ManifestError(f"database sidecar exists: {path}")
    database_uri = f"{path.resolve().as_uri()}?mode=ro"
    if immutable:
        database_uri += "&immutable=1"
    try:
        with closing(
            sqlite3.connect(database_uri, uri=True)
        ) as conn:
            rows = conn.execute("SELECT key, value FROM metadata ORDER BY key").fetchall()
    except sqlite3.Error as exc:
        raise ManifestError(f"cannot read database provenance: {exc}") from exc
    metadata = {str(key): str(value) for key, value in rows}
    missing = [key for key in PROVENANCE_KEYS if not metadata.get(key)]
    if missing:
        raise ManifestError(
            f"database provenance is incomplete: {', '.join(missing)}"
        )
    if not require_active_profile:
        # Historical manifests must remain verifiable after a later source pin
        # or schema upgrade. The manifest's exact recorded provenance, not the
        # current checkout's constants, is authoritative for that readback.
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
        if value is None:
            if not metadata.get(key):
                raise ManifestError(f"database metadata {key} is missing")
        elif metadata.get(key) != value:
            raise ManifestError(
                f"database metadata {key} mismatch: expected {value!r}, "
                f"got {metadata.get(key)!r}"
            )
    return {key: metadata[key] for key in PROVENANCE_KEYS}


def read_kb_terms_db_revision(path: Path, *, immutable: bool = False) -> str:
    """Read ``kb_metadata.terms_db_revision`` from a companion ``knowledge.db``."""
    if not path.is_file():
        raise ManifestError(f"knowledge database is missing: {path}")
    if immutable and path.is_symlink():
        raise ManifestError(f"knowledge database must not be a symlink: {path}")
    if immutable and any(
        path.with_name(path.name + suffix).exists()
        or path.with_name(path.name + suffix).is_symlink()
        for suffix in ("-wal", "-shm", "-journal")
    ):
        raise ManifestError(f"knowledge database sidecar exists: {path}")
    database_uri = f"{path.resolve().as_uri()}?mode=ro"
    if immutable:
        database_uri += "&immutable=1"
    try:
        with closing(sqlite3.connect(database_uri, uri=True)) as conn:
            rows = conn.execute(
                "SELECT key, value FROM kb_metadata WHERE key IN "
                "('kb_schema_version', 'terms_db_revision')"
            ).fetchall()
    except sqlite3.Error as exc:
        raise ManifestError(f"cannot read knowledge database metadata: {exc}") from exc
    metadata = {str(key): str(value) for key, value in rows}
    if metadata.get("kb_schema_version") != KB_SCHEMA_VERSION:
        raise ManifestError(
            "knowledge database schema version mismatch: "
            f"expected {KB_SCHEMA_VERSION!r}, got {metadata.get('kb_schema_version')!r}"
        )
    revision = metadata.get("terms_db_revision", "")
    if not SHA256_RE.fullmatch(revision):
        raise ManifestError("knowledge database terms_db_revision is missing or invalid")
    return revision


def file_stat_identity(path: Path) -> dict[str, int]:
    """Read immutable file identity metadata without following symlinks."""
    st = path.stat(follow_symlinks=False)
    return {
        "ino": st.st_ino,
        "size": st.st_size,
        "mtime_ns": st.st_mtime_ns,
        "ctime_ns": st.st_ctime_ns,
    }


def sqlite_sidecars(path: Path) -> tuple[Path, ...]:
    return tuple(path.with_name(path.name + suffix) for suffix in SQLITE_SIDECAR_SUFFIXES)


def has_sqlite_sidecars(path: Path) -> bool:
    return any(sidecar.exists() or sidecar.is_symlink() for sidecar in sqlite_sidecars(path))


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
    if len(parts) < 2 or any(part in ("", ".", "..") for part in parts):
        raise ManifestError("invalid knowledge database path", code="invalid_kb_path")
    if value == "data/terms.db" or parts[1] in KB_FORBIDDEN_SUBDIRS:
        raise ManifestError("invalid knowledge database path", code="invalid_kb_path")
    if any(value.endswith(suffix) for suffix in SQLITE_SIDECAR_SUFFIXES):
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
            if end != -1:
                trailing = value[end + 1 :].strip()
                if not trailing or trailing.startswith("#"):
                    value = value[1:end].strip()
        elif value.startswith("#"):
            value = ""
        else:
            value = re.split(r"\s+#", value, maxsplit=1)[0].strip()
        result = value
    return result


parse_env_var = _parse_env_var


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
            raise ManifestError(
                f"knowledge database parent is not a directory: {validated}",
                code="invalid_kb_path",
            )
    if require_file:
        if not current.exists():
            raise ManifestError(
                f"knowledge database is missing: {validated}",
                code="knowledge_database_missing",
            )
        if not current.is_file():
            raise ManifestError(
                f"knowledge database is not a regular file: {validated}",
                code="invalid_knowledge_database",
            )
    elif current.exists() and not current.is_file():
        raise ManifestError(
            f"knowledge database path is not a regular file: {validated}",
            code="invalid_kb_path",
        )
    return current


def resolve_env_kb_setting(root: Path) -> tuple[str, str | None]:
    """Return ``('configured', relpath)``, ``('disabled', None)``, or ``('unset', None)``."""
    raw = _parse_env_var(root / ".env", "WUWATERM_API_KNOWLEDGE_DB_PATH")
    if raw is None:
        return "unset", None
    if not raw:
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


def read_knowledge_identity(
    root: Path,
    relpath: str,
    *,
    expected_terms_revision: str | None = None,
) -> KnowledgeIdentity:
    """Read and verify companion ``knowledge.db`` identity without modifying any file."""
    kb_path = confine_kb_path(root, relpath, require_file=True)
    if has_sqlite_sidecars(kb_path):
        raise ManifestError(
            f"knowledge database sidecar exists: {relpath}",
            code="knowledge_database_sidecar",
        )
    try:
        before_stat = file_stat_identity(kb_path)
    except OSError as exc:
        raise ManifestError(
            f"cannot stat knowledge database: {exc}",
            code="invalid_knowledge_database",
        ) from None
    database_uri = f"{kb_path.resolve().as_uri()}?mode=ro&immutable=1"
    try:
        with closing(sqlite3.connect(database_uri, uri=True)) as conn:
            # Do not run PRAGMA integrity_check on the host: host SQLite may
            # lack the FTS5 trigram tokenizer and raise `no such tokenizer` on
            # valid auto-managed KBs. Read only sqlite_master and kb_metadata
            # here; full integrity and KnowledgeBaseReader checks run inside
            # the runtime container when active=True.
            tables = {
                str(row[0])
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }
            if tables != EXPECTED_KB_ALL_TABLES:
                raise ManifestError(
                    "knowledge database table schema mismatch",
                    code="knowledge_database_schema_mismatch",
                )
            rows = conn.execute(
                "SELECT key, value FROM kb_metadata WHERE key IN "
                "('kb_schema_version', 'terms_db_revision')"
            ).fetchall()
    except ManifestError:
        raise
    except sqlite3.Error as exc:
        raise ManifestError(
            f"cannot read knowledge database metadata: {exc}",
            code="invalid_knowledge_database",
        ) from None
    metadata = {str(key): str(value) for key, value in rows}
    if metadata.get("kb_schema_version") != KB_SCHEMA_VERSION:
        raise ManifestError(
            "knowledge database schema version mismatch",
            code="knowledge_database_schema_mismatch",
        )
    revision = metadata.get("terms_db_revision", "")
    if not SHA256_RE.fullmatch(revision):
        raise ManifestError(
            "knowledge database terms_db_revision is missing or invalid",
            code="invalid_knowledge_database",
        )
    if expected_terms_revision is not None and revision != expected_terms_revision:
        raise ManifestError(
            "knowledge database terms_db_revision mismatch against terms.db",
            code="knowledge_database_revision_mismatch",
        )
    try:
        digest = sha256_file(kb_path)
        after_stat = file_stat_identity(kb_path)
    except OSError as exc:
        raise ManifestError(
            f"cannot hash knowledge database: {exc}",
            code="invalid_knowledge_database",
        ) from None
    if before_stat != after_stat:
        raise ManifestError(
            "knowledge database changed while reading identity",
            code="knowledge_database_changed",
        )
    if has_sqlite_sidecars(kb_path):
        raise ManifestError(
            f"knowledge database sidecar appeared: {relpath}",
            code="knowledge_database_sidecar",
        )
    return KnowledgeIdentity(
        relpath=relpath,
        sha256=digest,
        stat=after_stat,
        terms_db_revision=revision,
    )


def read_data_identity(
    root: Path,
    *,
    kb_relpath: str | None = None,
    require_active_profile: bool = True,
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
        knowledge = read_knowledge_identity(
            root,
            kb_relpath,
            expected_terms_revision=terms_revision,
        )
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
) -> dict[str, Any]:
    if not COMMIT_RE.fullmatch(source_commit):
        raise ManifestError("source commit must be a 40-character lowercase hex SHA")
    if image_revision != source_commit:
        raise ManifestError(
            f"image revision mismatch: expected {source_commit}, got {image_revision}"
        )
    if not image_ref or not image_id or not image_digest:
        raise ManifestError("image ref, id and digest must be non-empty")
    _validate_timestamp(deployment_utc)
    metadata = read_db_provenance(db_path, immutable=immutable)
    payload: dict[str, Any] = {
        "schema_version": MANIFEST_SCHEMA_VERSION,
        "source_commit": source_commit,
        "image": {
            "ref": image_ref,
            "id": image_id,
            "digest": image_digest,
            "revision": image_revision,
        },
        "database": {
            "path": db_display_path,
            "sha256": sha256_file(db_path),
            "provenance": metadata,
        },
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
            raise ManifestError(
                "knowledge database terms_db_revision mismatch against terms.db"
            )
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
    required_top = {
        "schema_version",
        "source_commit",
        "image",
        "database",
        "deployment_utc",
        "backup_path",
    }
    allowed_top = required_top | {"knowledge_database"}
    if not (required_top <= set(payload) <= allowed_top):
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
    if database["provenance"] != read_db_provenance(
        db_path, require_active_profile=False, immutable=immutable
    ):
        raise ManifestError("manifest database provenance mismatch")

    if "knowledge_database" in payload:
        if require_no_kb:
            raise ManifestError("manifest unexpectedly includes knowledge_database")
        kb_section = payload["knowledge_database"]
        if not isinstance(kb_section, dict) or set(kb_section) != {
            "path",
            "sha256",
            "terms_db_revision",
            "backup_path",
        }:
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
            raise ManifestError(
                "manifest knowledge_database terms_db_revision mismatch against terms.db"
            )
        if kb_path is not None:
            if kb_section["sha256"] != sha256_file(kb_path):
                raise ManifestError("manifest knowledge_database hash mismatch")
            if (
                read_kb_terms_db_revision(kb_path, immutable=immutable)
                != kb_section["terms_db_revision"]
            ):
                raise ManifestError(
                    "manifest knowledge_database terms_db_revision mismatch"
                )
    elif kb_path is not None:
        raise ManifestError("manifest is missing knowledge_database binding")

    return payload


def write_manifest(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    encoded = (json.dumps(payload, ensure_ascii=True, sort_keys=True, indent=2) + "\n").encode()
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(tmp_path, 0o444)
        try:
            os.link(tmp_path, path)
        except FileExistsError:
            raise ManifestError(f"immutable deployment manifest already exists: {path}")
        _fsync_directory(path.parent)
    finally:
        tmp_path.unlink(missing_ok=True)


def publish_commit_pointer(path: Path, source_commit: str) -> None:
    if not COMMIT_RE.fullmatch(source_commit):
        raise ManifestError("source commit must be a 40-character lowercase hex SHA")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(f"{source_commit}\n".encode("ascii"))
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(tmp_path, 0o444)
        os.replace(tmp_path, path)
        _fsync_directory(path.parent)
    finally:
        tmp_path.unlink(missing_ok=True)


def verify_commit_pointer(path: Path, source_commit: str) -> None:
    try:
        actual = path.read_bytes()
    except OSError as exc:
        raise ManifestError(f"cannot read deployment pointer {path}: {exc}") from exc
    expected = f"{source_commit}\n".encode("ascii")
    if actual != expected:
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
        if args.command in (
            "create",
            "publish-pointer",
            "durable-replace",
            "durable-remove",
            "backup-sqlite",
        ):
            deployment_admission.admit_legacy(ROOT)
            if args.command == "durable-replace":
                paths: tuple[Path, ...] = (args.source, args.destination)
            elif args.command == "backup-sqlite":
                paths = (args.source, args.backup_dir)
            else:
                paths = (args.path,)
            if args.command == "create" and not args.immutable:
                # SQLite mode=ro can still write WAL shared memory. Treat its
                # database and companion files as potential write paths.
                paths += (args.db, *(args.db.with_name(args.db.name + suffix)
                                    for suffix in ("-wal", "-shm", "-journal")))
                if args.kb is not None:
                    paths += (args.kb, *(args.kb.with_name(args.kb.name + suffix)
                                         for suffix in ("-wal", "-shm", "-journal")))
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
                    expected_display = (
                        args.kb_display_path
                        if args.kb_display_path
                        else "data/knowledge.db"
                    )
                    if verified["knowledge_database"]["path"] != expected_display:
                        raise ManifestError("manifest knowledge_database path mismatch")
            else:
                write_manifest(args.path, payload)
        elif args.command == "verify":
            # A SQLite read-only connection can still create or update WAL
            # shared-memory files. CLI verification is lock-free and must not
            # write, so refuse sidecars and use SQLite's immutable read mode.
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
            result_path = backup_sqlite(
                source=args.source,
                backup_dir=args.backup_dir,
                deployment_id=args.deployment_id,
            )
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
