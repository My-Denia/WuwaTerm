#!/usr/bin/env python3
"""Durable journal, admission gate and recovery for full-data deployments."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import signal
import sys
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
    ABSENT_DOCKER_RE,
    COMMIT_RE,
    SETTLE_RESULT_PREFIX,
    SHA256_RE,
    ManifestError,
    compute_tool_hash,
    confine_kb_path,
    confine_relpath,
    discard_sqlite_sidecars,
    docker_runtime_env,
    docker_surface_state,
    durable_remove,
    durable_replace,
    execute_with_fd9,
    has_sqlite_sidecars,
    human_log,
    live_file_state,
    load_json_dict,
    publish_commit_pointer,
    read_kb_terms_db_revision,
    read_pointer_state,
    report_settle_failure,
    require_commit,
    require_held_lock,
    require_image_id,
    resolve_env_kb_setting,
    resolve_knowledge_db_relpath as _resolve_knowledge_db_relpath,
    run_output_with_fd9,
    run_with_fd9,
    sha256_file,
    validate_kb_relpath,
    verify_commit_pointer,
    verify_manifest,
    write_json_atomic,
)
from wuwaterm.knowledge_db import KnowledgeBaseError, compute_terms_db_revision  # noqa: E402

ROOT = deployment_admission.state_root(CODE_ROOT)

TRANSACTION_ID_RE = re.compile(r"^[0-9]{8}T[0-9]{6}Z-[0-9]+$")
CANDIDATE_RE = re.compile(r"^data/candidates/terms\.([0-9]{8}T[0-9]{6}Z-[0-9]+)\.db$")
BACKUP_RE = re.compile(r"^data/deployment-backups/terms\.([0-9]{8}T[0-9]{6}Z-[0-9]+)\.([0-9a-f]{64})\.db$")
KB_CANDIDATE_RE = re.compile(r"^data/candidates/knowledge\.([0-9]{8}T[0-9]{6}Z-[0-9]+)\.db$")
KB_BACKUP_RE = re.compile(r"^data/deployment-backups/knowledge\.([0-9]{8}T[0-9]{6}Z-[0-9]+)\.([0-9a-f]{64})\.db$")
ROLLBACK_API_REF_RE = re.compile(r"^wuwaterm-runtime:rollback-api-([0-9]{8}T[0-9]{6}Z-[0-9]+)$")

JOURNAL_NAME = ".full-transaction.json"
JOURNAL_SCHEMA_VERSION = 2
PHASES = ("armed", "promoted", "started", "published", "committed")
SERVICES = ("wuwaterm-api",)
CONTAINERS = {"wuwaterm-api": "wuwaterm-api"}
SURFACE_KEYS = {
    "wuwaterm-api": ("old_api_image_id", "old_api_ref", "old_api_running", "rollback_api_image_ref"),
}
JOURNAL_KEYS = {
    "schema_version", "transaction_id", "source_commit", "phase",
    "old_pointer_present", "old_pointer", "old_manifest_path",
    "db_backup", "old_db_sha256", "new_db_sha256", "candidate_path", "new_manifest_path",
    "old_api_image_id", "old_api_ref", "old_api_running",
    "rollback_api_image_ref",
    "target_image_ref", "target_image_id", "target_image_digest", "target_image_revision",
    "tool_hash", "updated_utc",
}
OPTIONAL_JOURNAL_KEYS = {"knowledge_db"}
KB_JOURNAL_KEYS = {"path", "old_sha256", "new_sha256", "backup_path", "candidate_path", "terms_db_revision"}

_settle_result = False
_termination_requested = False


class FullUpdateError(RuntimeError):
    """An intentionally terse, non-sensitive transaction failure."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _on_termination(signum: int, _frame: object) -> None:
    global _termination_requested
    _termination_requested = True


def _is_interrupted() -> bool:
    return _termination_requested


def _check_termination() -> None:
    if _termination_requested:
        raise FullUpdateError("interrupted")


def _execute(
    command: list[str], *, env: dict[str, str] | None = None, timeout: float = 300.0
) -> tuple[int, str, str]:
    return execute_with_fd9(
        command, cwd=CODE_ROOT, env=env, timeout=timeout,
        is_interrupted=_is_interrupted, error_factory=FullUpdateError,
    )


def _run(command: list[str], *, env: dict[str, str] | None = None, timeout: float = 300.0) -> str:
    return run_with_fd9(
        command, cwd=CODE_ROOT, env=env, timeout=timeout,
        is_interrupted=_is_interrupted, error_factory=FullUpdateError,
    )


def _run_output(command: list[str], *, timeout: float = 60.0) -> str:
    return run_output_with_fd9(
        command, cwd=CODE_ROOT, timeout=timeout,
        is_interrupted=_is_interrupted, error_factory=FullUpdateError,
    )


def _require_held_lock() -> None:
    require_held_lock(ROOT, FullUpdateError, "deployment_lock_missing")


def _journal_path() -> Path:
    return ROOT / ".deployments" / JOURNAL_NAME


def full_journal_exists() -> bool:
    """True when a full-transaction journal is present in ANY shape."""
    path = _journal_path()
    return path.exists() or path.is_symlink()


def _write_journal_atomic(payload: dict[str, Any]) -> None:
    path = _journal_path()
    if not path.parent.is_dir() or path.parent.is_symlink():
        raise FullUpdateError("invalid_full_journal")
    write_json_atomic(path, payload, mode=0o600)


def _now_utc() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _commit(value: object) -> str:
    return require_commit(value, FullUpdateError, "invalid_full_journal")


def _image_id(value: object) -> str:
    return require_image_id(value, FullUpdateError, "invalid_full_journal")


def _optional_image_id(value: object) -> str | None:
    return None if value is None else _image_id(value)


def _surface_ref(value: object) -> str | None:
    if value is None:
        return None
    if type(value) is not str or not value or len(value) > 200 or any(ch.isspace() for ch in value):
        raise FullUpdateError("invalid_full_journal")
    return value


def _is_sha256(value: object) -> bool:
    return type(value) is str and SHA256_RE.fullmatch(value) is not None


def _validate_kb_relpath(value: object, *, error_code: str = "invalid_full_journal") -> str:
    try:
        return validate_kb_relpath(value)
    except ManifestError:
        raise FullUpdateError(error_code) from None


def resolve_knowledge_db_relpath(root: Path | None = None) -> str | None:
    """Determine whether companion ``knowledge.db`` is managed and return its relative path."""
    base = ROOT if root is None else root
    try:
        return _resolve_knowledge_db_relpath(base)
    except ManifestError:
        raise FullUpdateError("invalid_kb_path") from None


def _kb_drift_refusal(detail: str) -> None:
    print(
        f"refusing full-data update: {detail}. "
        "Full recovery verifies the previous manifest's knowledge_database binding. "
        "Restore the matching knowledge.db, or deploy a new commit with "
        "`--runtime-only` first to bind the current knowledge.db (or with "
        "`WUWATERM_API_KNOWLEDGE_DB_PATH=` to explicitly disable it) before running "
        "a subsequent full update.",
        file=sys.stderr,
    )
    raise FullUpdateError("knowledge_database_drift")


def _check_old_manifest_kb_consistency(
    *, expected_kb_relpath: str | None = None, expected_old_kb_sha: str | None = None, require_backup_match: bool = False
) -> None:
    present, old_pointer = read_pointer_state(ROOT)
    if not present or old_pointer is None:
        return
    manifest_rel = f".deployments/{old_pointer}.json"
    try:
        old_manifest_path = _confined(manifest_rel)
        old_payload = json.loads(old_manifest_path.read_text(encoding="utf-8"))
    except (FullUpdateError, OSError, ValueError):
        return
    if type(old_payload) is not dict or "knowledge_database" not in old_payload:
        return
    old_kb = old_payload.get("knowledge_database")
    if type(old_kb) is not dict:
        _kb_drift_refusal("previous manifest has malformed knowledge_database section")
    try:
        recorded_rel = validate_kb_relpath(old_kb.get("path"))
    except ManifestError:
        _kb_drift_refusal("previous manifest has invalid knowledge_database path")
    recorded_sha, recorded_rev = old_kb.get("sha256"), old_kb.get("terms_db_revision")
    if not _is_sha256(recorded_sha) or not _is_sha256(recorded_rev):
        _kb_drift_refusal("previous manifest has invalid knowledge_database digest or revision")
    try:
        env_state, env_relpath = resolve_env_kb_setting(ROOT)
    except ManifestError:
        raise FullUpdateError("invalid_kb_path") from None
    if env_state == "configured" and env_relpath != recorded_rel:
        _kb_drift_refusal(
            f".env WUWATERM_API_KNOWLEDGE_DB_PATH ({env_relpath}) differs from previous manifest knowledge_database.path ({recorded_rel})"
        )
    if expected_kb_relpath is not None and expected_kb_relpath != recorded_rel:
        _kb_drift_refusal(
            f"transaction knowledge_db path ({expected_kb_relpath}) differs from previous manifest knowledge_database.path ({recorded_rel})"
        )
    if require_backup_match and expected_old_kb_sha != recorded_sha:
        _kb_drift_refusal("backed-up knowledge database hash does not match previous manifest")
    try:
        live_kb = confine_kb_path(ROOT, recorded_rel, require_file=True)
    except ManifestError as exc:
        _kb_drift_refusal(str(exc))
    if has_sqlite_sidecars(live_kb):
        _kb_drift_refusal(f"knowledge database sidecar exists at {recorded_rel}")
    try:
        live_sha = sha256_file(live_kb)
        live_rev = read_kb_terms_db_revision(live_kb, immutable=True)
    except (ManifestError, OSError) as exc:
        _kb_drift_refusal(f"cannot verify knowledge database at {recorded_rel}: {exc}")
    if live_sha != recorded_sha or live_rev != recorded_rev:
        _kb_drift_refusal(f"live knowledge database at {recorded_rel} no longer matches previous manifest {manifest_rel}")


def _validate_backup_and_candidate(
    backup_val: object, old_sha: object, new_sha: object, candidate_val: object,
    *, backup_re: re.Pattern[str], candidate_re: re.Pattern[str],
    transaction_id: str | None = None, require_new_sha: bool = True,
) -> None:
    if type(backup_val) is not str:
        raise FullUpdateError("invalid_full_journal")
    if backup_val == "none":
        if old_sha is not None:
            raise FullUpdateError("invalid_full_journal")
    else:
        if not _is_sha256(old_sha):
            raise FullUpdateError("invalid_full_journal")
        match = backup_re.fullmatch(backup_val)
        if match is None or match.group(2) != old_sha or (transaction_id is not None and match.group(1) != transaction_id):
            raise FullUpdateError("invalid_full_journal")
    if require_new_sha and not _is_sha256(new_sha):
        raise FullUpdateError("invalid_full_journal")
    if type(candidate_val) is not str:
        raise FullUpdateError("invalid_full_journal")
    cand_match = candidate_re.fullmatch(candidate_val)
    if cand_match is None or (transaction_id is not None and cand_match.group(1) != transaction_id):
        raise FullUpdateError("invalid_full_journal")


def _validate_journal(payload: object) -> dict[str, Any]:
    if type(payload) is not dict or not (JOURNAL_KEYS <= set(payload) <= (JOURNAL_KEYS | OPTIONAL_JOURNAL_KEYS)):
        raise FullUpdateError("invalid_full_journal")
    if type(payload["schema_version"]) is not int or payload["schema_version"] != JOURNAL_SCHEMA_VERSION:
        raise FullUpdateError("invalid_full_journal")
    transaction_id = payload["transaction_id"]
    if type(transaction_id) is not str or not TRANSACTION_ID_RE.fullmatch(transaction_id):
        raise FullUpdateError("invalid_full_journal")
    source_commit = _commit(payload["source_commit"])
    if type(payload["phase"]) is not str or payload["phase"] not in PHASES:
        raise FullUpdateError("invalid_full_journal")
    if type(payload["old_pointer_present"]) is not bool:
        raise FullUpdateError("invalid_full_journal")
    if payload["old_pointer_present"]:
        old_pointer = _commit(payload["old_pointer"])
        if payload["old_manifest_path"] != f".deployments/{old_pointer}.json":
            raise FullUpdateError("invalid_full_journal")
    elif payload["old_pointer"] is not None or payload["old_manifest_path"] is not None:
        raise FullUpdateError("invalid_full_journal")
    _validate_backup_and_candidate(
        payload["db_backup"], payload["old_db_sha256"], payload["new_db_sha256"], payload["candidate_path"],
        backup_re=BACKUP_RE, candidate_re=CANDIDATE_RE, transaction_id=transaction_id,
    )
    if payload["new_manifest_path"] != f".deployments/{source_commit}.json":
        raise FullUpdateError("invalid_full_journal")
    image_id = _optional_image_id(payload["old_api_image_id"])
    ref = _surface_ref(payload["old_api_ref"])
    if type(payload["old_api_running"]) is not bool or (image_id is None) != (ref is None) or (image_id is None and payload["old_api_running"]):
        raise FullUpdateError("invalid_full_journal")
    if type(payload["rollback_api_image_ref"]) is not str:
        raise FullUpdateError("invalid_full_journal")
    match = ROLLBACK_API_REF_RE.fullmatch(payload["rollback_api_image_ref"])
    if match is None or match.group(1) != transaction_id:
        raise FullUpdateError("invalid_full_journal")
    if payload["target_image_ref"] != f"wuwaterm-runtime:{source_commit}":
        raise FullUpdateError("invalid_full_journal")
    _image_id(payload["target_image_id"])
    if type(payload["target_image_digest"]) is not str or not payload["target_image_digest"]:
        raise FullUpdateError("invalid_full_journal")
    if payload["target_image_revision"] != source_commit or not _is_sha256(payload["tool_hash"]):
        raise FullUpdateError("invalid_full_journal")
    updated_utc = payload["updated_utc"]
    if type(updated_utc) is not str:
        raise FullUpdateError("invalid_full_journal")
    try:
        parsed = datetime.fromisoformat(updated_utc.replace("Z", "+00:00"))
    except ValueError:
        raise FullUpdateError("invalid_full_journal") from None
    if parsed.tzinfo is None:
        raise FullUpdateError("invalid_full_journal")
    if "knowledge_db" in payload:
        kb = payload["knowledge_db"]
        if type(kb) is not dict or set(kb) != KB_JOURNAL_KEYS:
            raise FullUpdateError("invalid_full_journal")
        _validate_kb_relpath(kb["path"])
        _validate_backup_and_candidate(
            kb["backup_path"], kb["old_sha256"], kb["new_sha256"], kb["candidate_path"],
            backup_re=KB_BACKUP_RE, candidate_re=KB_CANDIDATE_RE, transaction_id=transaction_id,
        )
        if not _is_sha256(kb["terms_db_revision"]):
            raise FullUpdateError("invalid_full_journal")
    return payload


def _load_journal() -> dict[str, Any]:
    path = _journal_path()
    if not path.parent.is_dir() or path.parent.is_symlink():
        raise FullUpdateError("invalid_full_journal")
    return _validate_journal(load_json_dict(path, FullUpdateError, "invalid_full_journal"))


def _confined(relative: object) -> Path:
    return confine_relpath(
        ROOT, relative, FullUpdateError,
        invalid_code="invalid_full_journal", unconfined_code="full_journal_path_unconfined",
    )


def _tool_hash() -> str:
    return compute_tool_hash(CODE_ROOT, "scripts/full_update.py", FullUpdateError)


def _require_tool_match(journal: dict[str, Any]) -> None:
    if journal["tool_hash"] != _tool_hash():
        raise FullUpdateError("full_recovery_tool_mismatch")


def _image_inspect(fmt: str, reference: str) -> str:
    return _run_output(["docker", "image", "inspect", "--format", fmt, reference])


def _image_ref_id(reference: str) -> str:
    try:
        returncode, stdout, stderr = _execute(["docker", "image", "inspect", "--format", "{{.Id}}", reference], timeout=60.0)
    except OSError:
        raise FullUpdateError("full_recovery_unobservable") from None
    if returncode != 0:
        if ABSENT_DOCKER_RE.search(stderr):
            raise FullUpdateError("full_recovery_unresolved")
        raise FullUpdateError("full_recovery_unobservable")
    value = stdout.strip()
    if not value or "\n" in value:
        raise FullUpdateError("full_recovery_unobservable")
    return value


def _container_state(container: str) -> tuple[bool, str, str] | None:
    return docker_surface_state(
        container,
        cwd=CODE_ROOT,
        fail_code="full_recovery_unobservable",
        bad_output_code="full_recovery_unobservable",
        is_interrupted=_is_interrupted,
        error_factory=FullUpdateError,
    )


def _compose(*args: str, env: dict[str, str] | None = None, timeout: float = 300.0) -> None:
    _run(["docker", "compose", "-f", "deploy/docker-compose.yml", *args], env=env, timeout=timeout)


def _live_db_state(journal: dict[str, Any]) -> str:
    data_dir = ROOT / "data"
    if data_dir.is_symlink():
        return "unknown"
    return live_file_state(data_dir / "terms.db", journal["old_db_sha256"], journal["new_db_sha256"])


def _live_kb_state(journal: dict[str, Any]) -> str:
    kb_info = journal["knowledge_db"]
    if (ROOT / "data").is_symlink():
        return "unknown"
    try:
        path = _confined(kb_info["path"])
    except FullUpdateError:
        return "unknown"
    return live_file_state(path, kb_info["old_sha256"], kb_info["new_sha256"])


def _verify_kb_revision_binding(
    db_path: Path, kb_path: Path, expected_revision: str, *, error_code: str
) -> None:
    try:
        kb_rev = read_kb_terms_db_revision(kb_path, immutable=True)
        terms_rev = compute_terms_db_revision(db_path, immutable=True)
    except (ManifestError, KnowledgeBaseError, OSError):
        raise FullUpdateError(error_code) from None
    if kb_rev != expected_revision or terms_rev != expected_revision:
        raise FullUpdateError(error_code)


def _manifest_kb_path(payload: dict[str, Any]) -> Path | None:
    if "knowledge_database" not in payload:
        return None
    kb_section = payload.get("knowledge_database")
    if not isinstance(kb_section, dict):
        raise FullUpdateError("full_recovery_unresolved")
    return _confined(_validate_kb_relpath(kb_section.get("path"), error_code="full_recovery_unresolved"))


def _classify(journal: dict[str, Any]) -> str:
    present, value = read_pointer_state(ROOT)
    if present:
        if value is None:
            return "unknown"
        if value == journal["source_commit"]:
            return "shared" if (journal["old_pointer_present"] and value == journal["old_pointer"]) else "new"
        if journal["old_pointer_present"] and value == journal["old_pointer"]:
            return "old"
        return "unknown"
    return "unknown" if journal["old_pointer_present"] else "old"


def _verify_new_binding(journal: dict[str, Any]) -> None:
    present, value = read_pointer_state(ROOT)
    if not present or value != journal["source_commit"]:
        raise FullUpdateError("full_recovery_unresolved")
    db_path = ROOT / "data" / "terms.db"
    if _live_db_state(journal) not in ("new", "both"):
        raise FullUpdateError("full_recovery_unresolved")
    kb_path: Path | None = None
    if "knowledge_db" in journal:
        if _live_kb_state(journal) not in ("new", "both"):
            raise FullUpdateError("full_recovery_unresolved")
        kb_info = journal["knowledge_db"]
        kb_path = _confined(kb_info["path"])
        _verify_kb_revision_binding(db_path, kb_path, kb_info["terms_db_revision"], error_code="full_recovery_unresolved")
    manifest_path = _confined(journal["new_manifest_path"])
    if not manifest_path.is_file():
        raise FullUpdateError("full_recovery_unresolved")
    try:
        verify_manifest(
            manifest_path, source_commit=journal["source_commit"], image_id=journal["target_image_id"],
            image_digest=journal["target_image_digest"], db_path=db_path, immutable=True, kb_path=kb_path,
        )
    except ManifestError:
        raise FullUpdateError("full_recovery_unresolved") from None
    for service in SERVICES:
        image_key, _ref_key, running_key, _rollback_key = SURFACE_KEYS[service]
        state = _container_state(CONTAINERS[service])
        if journal["old_pointer_present"]:
            if journal[image_key] is None:
                if state is not None:
                    raise FullUpdateError("full_recovery_unresolved")
                continue
            if state is None or state[0] != journal[running_key] or state[1] != journal["target_image_id"] or state[2] != journal["target_image_ref"]:
                raise FullUpdateError("full_recovery_unresolved")
            continue
        if service == "wuwaterm-api":
            if state is None or not state[0] or state[1] != journal["target_image_id"] or state[2] != journal["target_image_ref"]:
                raise FullUpdateError("full_recovery_unresolved")
            continue
        if state is not None and (state[1] != journal["target_image_id"] or state[2] != journal["target_image_ref"]):
            raise FullUpdateError("full_recovery_unresolved")
    revision = _image_inspect('{{index .Config.Labels "org.opencontainers.image.revision"}}', journal["target_image_ref"])
    if revision != journal["source_commit"]:
        raise FullUpdateError("full_recovery_unresolved")


def _verify_old_binding(journal: dict[str, Any]) -> None:
    present, value = read_pointer_state(ROOT)
    if journal["old_pointer_present"]:
        if not present or value != journal["old_pointer"]:
            raise FullUpdateError("full_recovery_unresolved")
    elif present:
        raise FullUpdateError("full_recovery_unresolved")
    expected_db = "old" if journal["old_db_sha256"] is not None else "absent"
    # A residual sidecar means SQLite may replay those pages into the file the
    # next reader opens, so a binding proven over it is not the binding this
    # record describes - a recorded absence included.
    if _live_db_state(journal) not in (expected_db, "both") or has_sqlite_sidecars(
        ROOT / "data" / "terms.db"
    ):
        raise FullUpdateError("full_recovery_unresolved")
    if "knowledge_db" in journal:
        kb_info = journal["knowledge_db"]
        expected_kb = "old" if kb_info["old_sha256"] is not None else "absent"
        if _live_kb_state(journal) not in (expected_kb, "both") or has_sqlite_sidecars(
            _confined(kb_info["path"])
        ):
            raise FullUpdateError("full_recovery_unresolved")
    if journal["old_pointer_present"]:
        manifest_path = _confined(journal["old_manifest_path"])
        if not manifest_path.is_file():
            raise FullUpdateError("full_recovery_unresolved")
        verify_id = _preflight_old_manifest(journal, manifest_path)
        old_payload = load_json_dict(manifest_path, FullUpdateError, "full_recovery_unresolved")
        old_kb_path = _manifest_kb_path(old_payload)
        try:
            if journal["old_db_sha256"] is not None:
                verify_manifest(
                    manifest_path, source_commit=journal["old_pointer"], image_id=verify_id,
                    image_digest=None, db_path=ROOT / "data" / "terms.db", immutable=True, kb_path=old_kb_path,
                )
            verify_commit_pointer(ROOT / ".deploy_commit", journal["old_pointer"])
        except (ManifestError, OSError, ValueError, KeyError, TypeError):
            raise FullUpdateError("full_recovery_unresolved") from None
    for service in SERVICES:
        image_key, ref_key, running_key, rollback_key = SURFACE_KEYS[service]
        state = _container_state(CONTAINERS[service])
        if journal[image_key] is None:
            if state is not None:
                raise FullUpdateError("full_recovery_unresolved")
            continue
        if (
            state is None or state[0] != journal[running_key]
            or state[1] != journal[image_key] or state[2] not in (journal[ref_key], journal[rollback_key])
        ):
            raise FullUpdateError("full_recovery_unresolved")


def _certify_published_binding() -> str:
    present, value = read_pointer_state(ROOT)
    if not present:
        raise FullUpdateError("published_nothing_deployed")
    if value is None:
        raise FullUpdateError("full_recovery_unresolved")
    manifest_path = _confined(f".deployments/{value}.json")
    payload = load_json_dict(manifest_path, FullUpdateError, "full_recovery_unresolved")
    try:
        image = payload["image"]
        if type(image) is not dict:
            raise ValueError
        image_id = _image_id(image["id"])
        reference = image["ref"]
        if type(reference) is not str or not reference:
            raise ValueError
        kb_path = _manifest_kb_path(payload)
        verify_manifest(
            manifest_path, source_commit=value, image_id=image_id, image_digest=None,
            db_path=ROOT / "data" / "terms.db", immutable=True, kb_path=kb_path,
        )
    except (OSError, ValueError, KeyError, TypeError, ManifestError):
        raise FullUpdateError("full_recovery_unresolved") from None
    serving = 0
    for service in SERVICES:
        state = _container_state(CONTAINERS[service])
        if state is None:
            continue
        if state[1] != image_id:
            raise FullUpdateError("full_recovery_unresolved")
        if state[2] != reference and _image_ref_id(state[2]) != image_id:
            raise FullUpdateError("full_recovery_unresolved")
        if state[0]:
            serving += 1
    if not serving:
        raise FullUpdateError("full_recovery_unresolved")
    return value


def _verify_backup_file(backup_rel: str, expected_sha: str) -> None:
    backup = _confined(backup_rel)
    if not backup.is_file():
        raise FullUpdateError("full_recovery_backup_missing")
    try:
        if sha256_file(backup) != expected_sha:
            raise FullUpdateError("full_recovery_backup_missing")
    except OSError:
        raise FullUpdateError("full_recovery_backup_missing") from None


def _preflight_journal_paths(journal: dict[str, Any]) -> None:
    if journal["old_db_sha256"] is not None:
        _verify_backup_file(journal["db_backup"], journal["old_db_sha256"])
    if "knowledge_db" in journal:
        kb_info = journal["knowledge_db"]
        _confined(kb_info["path"])
        if kb_info["old_sha256"] is not None:
            _verify_backup_file(kb_info["backup_path"], kb_info["old_sha256"])
    if journal["old_pointer_present"]:
        manifest = _confined(journal["old_manifest_path"])
        if not manifest.is_file():
            raise FullUpdateError("full_recovery_unresolved")
        _preflight_old_manifest(journal, manifest)


def _preflight_old_manifest(journal: dict[str, Any], path: Path) -> str:
    payload = load_json_dict(path, FullUpdateError, "full_recovery_unresolved")
    image, database = payload.get("image"), payload.get("database")
    recorded_id = journal["old_api_image_id"]
    if (
        payload.get("schema_version") != 1
        or payload.get("source_commit") != journal["old_pointer"]
        or not isinstance(image, dict)
        or image.get("revision") != journal["old_pointer"]
        or (recorded_id is not None and image.get("id") != recorded_id)
        or not isinstance(database, dict)
        or journal["old_db_sha256"] is None
        or database.get("sha256") != journal["old_db_sha256"]
    ):
        raise FullUpdateError("full_recovery_unresolved")
    if "knowledge_database" in payload and "knowledge_db" in journal:
        old_kb_section = payload.get("knowledge_database")
        kb_info = journal["knowledge_db"]
        if not isinstance(old_kb_section, dict) or kb_info["old_sha256"] is None or old_kb_section.get("sha256") != kb_info["old_sha256"]:
            raise FullUpdateError("full_recovery_unresolved")
    return _image_id(image["id"])


def _assert_admissible_surface(journal: dict[str, Any], service: str, state: tuple[bool, str, str] | None) -> None:
    if state is None:
        return
    image_key, ref_key, _running_key, rollback_key = SURFACE_KEYS[service]
    image_id, reference = state[1], state[2]
    known = (
        (journal[image_key] is not None and image_id == journal[image_key] and reference in (journal[ref_key], journal[rollback_key])),
        (image_id == journal["target_image_id"] and reference == journal["target_image_ref"]),
    )
    if not any(known):
        raise FullUpdateError("full_recovery_unresolved")


def _preflight_old_side(journal: dict[str, Any]) -> None:
    _preflight_journal_paths(journal)
    if _live_db_state(journal) not in ("old", "new", "both", "absent"):
        raise FullUpdateError("full_recovery_unresolved")
    if "knowledge_db" in journal and _live_kb_state(journal) not in ("old", "new", "both", "absent"):
        raise FullUpdateError("full_recovery_unresolved")
    for service in SERVICES:
        _assert_admissible_surface(journal, service, _container_state(CONTAINERS[service]))
        image_key, _ref_key, _running_key, rollback_key = SURFACE_KEYS[service]
        if journal[image_key] and _image_ref_id(journal[rollback_key]) != journal[image_key]:
            raise FullUpdateError("full_recovery_unresolved")


def _restore_single_file(
    *, target_path: Path, live_state: str, old_sha: str | None, backup_rel: str, transaction_id: str
) -> None:
    if has_sqlite_sidecars(target_path):
        # SQLite replays a residual write-ahead log over whatever bytes appear
        # under it, so a restore must never create, replace or bless the base
        # file while one exists: the bytes this function verifies would be the
        # wrong content before the container ever opened it.
        # `_restore_old_binding` discards them once every managed surface is
        # proven stopped.
        raise FullUpdateError("full_recovery_unresolved")
    if old_sha is not None:
        _verify_backup_file(backup_rel, old_sha)
        backup = _confined(backup_rel)
        if live_state not in ("old", "new", "both", "absent"):
            raise FullUpdateError("full_recovery_unresolved")
        if live_state in ("new", "absent"):
            target_path.parent.mkdir(parents=True, exist_ok=True)
            temporary = target_path.with_name(f"{target_path.name}.recovery-{transaction_id}.tmp")
            if temporary.exists() or temporary.is_symlink():
                durable_remove(temporary)
            try:
                shutil.copyfile(backup, temporary)
                if sha256_file(temporary) != old_sha:
                    raise FullUpdateError("full_recovery_restore_failed")
                durable_replace(temporary, target_path)
                if sha256_file(target_path) != old_sha:
                    raise FullUpdateError("full_recovery_restore_failed")
            except OSError:
                raise FullUpdateError("full_recovery_restore_failed") from None
    elif live_state == "new":
        durable_remove(target_path)
        if target_path.exists() or target_path.is_symlink():
            raise FullUpdateError("full_recovery_restore_failed")
    elif live_state != "absent":
        raise FullUpdateError("full_recovery_unresolved")


def _restore_database(journal: dict[str, Any]) -> None:
    db_path = ROOT / "data" / "terms.db"
    db_state = _live_db_state(journal)
    allowed = ("old", "new", "both", "absent") if journal["old_db_sha256"] is not None else ("new", "absent")
    if db_state not in allowed:
        raise FullUpdateError("full_recovery_unresolved")

    kb_path: Path | None = None
    kb_state = "absent"
    kb_info: dict[str, Any] | None = None
    if "knowledge_db" in journal:
        kb_info = journal["knowledge_db"]
        kb_path = _confined(kb_info["path"])
        kb_state = _live_kb_state(journal)
        if kb_info["old_sha256"] is not None:
            if kb_state not in ("old", "new", "both", "absent"):
                raise FullUpdateError("full_recovery_unresolved")
            _verify_backup_file(kb_info["backup_path"], kb_info["old_sha256"])
        elif kb_state not in ("new", "absent"):
            raise FullUpdateError("full_recovery_unresolved")

    _restore_single_file(
        target_path=db_path, live_state=db_state, old_sha=journal["old_db_sha256"],
        backup_rel=journal["db_backup"], transaction_id=journal["transaction_id"],
    )
    if kb_info is not None and kb_path is not None:
        _restore_single_file(
            target_path=kb_path, live_state=kb_state, old_sha=kb_info["old_sha256"],
            backup_rel=kb_info["backup_path"], transaction_id=journal["transaction_id"],
        )


def _managed_db_paths(journal: dict[str, Any]) -> tuple[Path, ...]:
    """The database files this transaction owns, live, in restore order."""
    paths = [ROOT / "data" / "terms.db"]
    if "knowledge_db" in journal:
        paths.append(_confined(journal["knowledge_db"]["path"]))
    return tuple(paths)


def _discard_orphan_sidecars(journal: dict[str, Any]) -> None:
    """Drop a killed writer's residual write-ahead files before restoring.

    Restoring under a residual ``-wal``/``-shm`` would let SQLite replay those
    pages over the restored bytes, so the sidecars go first. This is only sound
    once every managed surface is proven stopped, which the caller does: the
    serving runtime opens both dictionaries read-only, so a sidecar left behind
    is the interrupted build/promotion's, never a live writer's pending data.
    """
    for path in _managed_db_paths(journal):
        discard_sqlite_sidecars(path, FullUpdateError, "full_recovery_unresolved")


def _restore_nonrunning_surface(journal: dict[str, Any], service: str) -> None:
    image_key, ref_key, _running_key, rollback_key = SURFACE_KEYS[service]
    state = _container_state(CONTAINERS[service])
    _assert_admissible_surface(journal, service, state)
    if state is not None and state[0]:
        raise FullUpdateError("full_recovery_stop_failed")
    if journal[image_key] is None:
        if state is not None:
            _run(["docker", "rm", CONTAINERS[service]])
            if _container_state(CONTAINERS[service]) is not None:
                raise FullUpdateError("full_recovery_restore_failed")
        return
    if state is not None and state[1] == journal[image_key] and state[2] in (journal[ref_key], journal[rollback_key]):
        return
    if _image_ref_id(journal[rollback_key]) != journal[image_key]:
        raise FullUpdateError("full_recovery_unresolved")
    _compose(
        "create", "--no-build", "--force-recreate", "--pull", "never", service,
        env=docker_runtime_env(journal[rollback_key], source_commit=journal["old_pointer"]),
    )
    state = _container_state(CONTAINERS[service])
    if state is None or state[0] or state[1] != journal[image_key] or state[2] != journal[rollback_key]:
        raise FullUpdateError("full_recovery_restore_failed")


def _restore_old_binding(journal: dict[str, Any]) -> None:
    _preflight_old_side(journal)
    if any((st := _container_state(CONTAINERS[s])) is not None and st[0] for s in SERVICES):
        try:
            _compose("stop", *SERVICES, timeout=120.0)
        except FullUpdateError:
            raise FullUpdateError("full_recovery_stop_failed") from None
        if any((st := _container_state(CONTAINERS[s])) is not None and st[0] for s in SERVICES):
            raise FullUpdateError("full_recovery_stop_failed")
    _check_termination()
    _discard_orphan_sidecars(journal)
    _restore_database(journal)
    _check_termination()

    pointer_path = ROOT / ".deploy_commit"
    present, value = read_pointer_state(ROOT)
    if journal["old_pointer_present"]:
        if present and value == journal["source_commit"]:
            if pointer_path.is_symlink():
                raise FullUpdateError("full_recovery_unresolved")
            publish_commit_pointer(pointer_path, journal["old_pointer"])
            try:
                verify_commit_pointer(pointer_path, journal["old_pointer"])
            except ManifestError:
                raise FullUpdateError("full_recovery_unresolved") from None
        elif not present or value != journal["old_pointer"]:
            raise FullUpdateError("full_recovery_unresolved")
    elif present and value == journal["source_commit"]:
        durable_remove(pointer_path)
        if pointer_path.exists() or pointer_path.is_symlink():
            raise FullUpdateError("full_recovery_restore_failed")
    elif present:
        raise FullUpdateError("full_recovery_unresolved")
    _check_termination()

    for service in SERVICES:
        image_key, _ref_key, running_key, rollback_key = SURFACE_KEYS[service]
        if journal[running_key] and journal[image_key]:
            if _image_ref_id(journal[rollback_key]) != journal[image_key]:
                raise FullUpdateError("full_recovery_unresolved")
            _compose(
                "up", "-d", "--no-build", "--force-recreate", service,
                env=docker_runtime_env(journal[rollback_key], source_commit=journal["old_pointer"]),
            )
        else:
            _restore_nonrunning_surface(journal, service)
    _check_termination()
    _verify_old_binding(journal)


def _clear_journal(journal: dict[str, Any]) -> None:
    relpaths = [journal["candidate_path"]]
    if "knowledge_db" in journal:
        relpaths.append(journal["knowledge_db"]["candidate_path"])
    for rel in relpaths:
        try:
            cand = _confined(rel)
            if cand.exists() or cand.is_symlink():
                durable_remove(cand)
        except FullUpdateError:
            pass
    durable_remove(_journal_path())


def cmd_resolve_kb(_args: argparse.Namespace) -> int:
    _require_held_lock()
    relpath = resolve_knowledge_db_relpath()
    _check_old_manifest_kb_consistency()
    if relpath is not None:
        print(relpath)
    return 0


def _discard_orphan_candidates(transaction_id: str) -> None:
    """Drop candidate databases an earlier run built but never recorded.

    A run killed between building its candidate and writing the record leaves a
    whole database copy under `data/candidates/` that no journal references and
    no later transaction reuses, because every run carries its own transaction
    id. `prepare` owns those files: it holds the deployment lock and refuses to
    arm while any record exists, so nothing else can be building here. Backups
    are never discarded — they are the preimages recovery restores.
    """
    directory = ROOT / "data" / "candidates"
    if not directory.is_dir() or directory.is_symlink():
        return
    for entry in directory.iterdir():
        if entry.is_symlink() or not entry.is_file():
            continue
        relpath = f"data/candidates/{entry.name}"
        match = CANDIDATE_RE.fullmatch(relpath) or KB_CANDIDATE_RE.fullmatch(relpath)
        if match is None or match.group(1) == transaction_id:
            continue
        durable_remove(entry)


def cmd_prepare(args: argparse.Namespace) -> int:
    _require_held_lock()
    if full_journal_exists():
        raise FullUpdateError("full_journal_exists")
    transaction_id, source_commit = args.transaction_id, args.source_commit
    if not TRANSACTION_ID_RE.fullmatch(transaction_id) or not COMMIT_RE.fullmatch(source_commit):
        raise FullUpdateError("invalid_full_journal")
    if args.target_image_ref != f"wuwaterm-runtime:{source_commit}":
        raise FullUpdateError("invalid_full_journal")
    _image_id(args.target_image_id)
    if not args.target_image_digest or args.target_image_revision != source_commit:
        raise FullUpdateError("invalid_full_journal")
    if args.rollback_api_image_ref != f"wuwaterm-runtime:rollback-api-{transaction_id}":
        raise FullUpdateError("invalid_full_journal")

    old_pointer_present = args.old_pointer_present == "1"
    old_pointer = args.old_pointer if old_pointer_present else None
    if old_pointer is not None and not COMMIT_RE.fullmatch(old_pointer):
        raise FullUpdateError("invalid_full_journal")
    old_db_sha = None if args.old_db_sha == "none" else args.old_db_sha
    _validate_backup_and_candidate(
        args.db_backup, old_db_sha, None, args.candidate_path,
        backup_re=BACKUP_RE, candidate_re=CANDIDATE_RE, require_new_sha=False,
    )

    kb_args = (args.kb_path, args.kb_backup, args.old_kb_sha, args.kb_candidate_path)
    kb_enabled = any(item is not None for item in kb_args)
    kb_journal: dict[str, Any] | None = None
    kb_relpath = ""
    old_kb_sha: str | None = None
    if kb_enabled:
        if any(item is None for item in kb_args):
            raise FullUpdateError("invalid_full_journal")
        kb_relpath = _validate_kb_relpath(args.kb_path)
        old_kb_sha = None if args.old_kb_sha == "none" else args.old_kb_sha
        _validate_backup_and_candidate(
            args.kb_backup, old_kb_sha, None, args.kb_candidate_path,
            backup_re=KB_BACKUP_RE, candidate_re=KB_CANDIDATE_RE, require_new_sha=False,
        )

    api_id = None if args.old_api_image_id == "none" else args.old_api_image_id
    api_ref = None if args.old_api_ref == "none" else args.old_api_ref
    if api_id is None and api_ref is not None:
        raise FullUpdateError("invalid_full_journal")
    if api_id is not None:
        _image_id(api_id)
        if api_ref is None or not api_ref or len(api_ref) > 200:
            raise FullUpdateError("invalid_full_journal")
    api_running = args.old_api_running == "true"
    if api_id is None and api_running:
        raise FullUpdateError("invalid_full_journal")

    if old_pointer_present and not api_running:
        raise FullUpdateError("no_serving_surface")

    present, value = read_pointer_state(ROOT)
    if old_pointer_present:
        if not present or value != old_pointer:
            raise FullUpdateError("pointer_mismatch")
        if not _confined(f".deployments/{old_pointer}.json").is_file():
            raise FullUpdateError("old_manifest_missing")
        _check_old_manifest_kb_consistency(
            expected_kb_relpath=kb_relpath if kb_enabled else None,
            expected_old_kb_sha=old_kb_sha if kb_enabled else None,
            require_backup_match=kb_enabled,
        )
    elif present:
        raise FullUpdateError("pointer_mismatch")

    candidate = _confined(args.candidate_path)
    if not candidate.is_file():
        raise FullUpdateError("invalid_full_journal")
    new_db_sha = sha256_file(candidate)
    if args.db_backup != "none":
        backup = _confined(args.db_backup)
        if not backup.is_file() or sha256_file(backup) != old_db_sha:
            raise FullUpdateError("backup_verification_failed")

    if kb_enabled:
        _confined(kb_relpath)
        kb_candidate = _confined(args.kb_candidate_path)
        if not kb_candidate.is_file():
            raise FullUpdateError("invalid_full_journal")
        try:
            terms_rev = compute_terms_db_revision(candidate, immutable=True)
            kb_rev = read_kb_terms_db_revision(kb_candidate, immutable=True)
        except (ManifestError, KnowledgeBaseError, OSError):
            raise FullUpdateError("kb_revision_mismatch") from None
        if kb_rev != terms_rev:
            raise FullUpdateError("kb_revision_mismatch")
        new_kb_sha = sha256_file(kb_candidate)
        if args.kb_backup != "none":
            kb_backup_file = _confined(args.kb_backup)
            if not kb_backup_file.is_file() or sha256_file(kb_backup_file) != old_kb_sha:
                raise FullUpdateError("backup_verification_failed")
        kb_journal = {
            "path": kb_relpath,
            "old_sha256": old_kb_sha,
            "new_sha256": new_kb_sha,
            "backup_path": args.kb_backup,
            "candidate_path": args.kb_candidate_path,
            "terms_db_revision": terms_rev,
        }

    new_manifest = _confined(f".deployments/{source_commit}.json")
    if new_manifest.exists() or new_manifest.is_symlink():
        payload = load_json_dict(new_manifest, FullUpdateError, "manifest_binding_mismatch")
        image, database = payload.get("image"), payload.get("database")
        if (
            not isinstance(image, dict)
            or not isinstance(database, dict)
            or payload.get("source_commit") != source_commit
            or image.get("ref") != args.target_image_ref
            or image.get("id") != args.target_image_id
            or image.get("digest") != args.target_image_digest
            or image.get("revision") != source_commit
            or database.get("sha256") != new_db_sha
        ):
            raise FullUpdateError("manifest_binding_mismatch")
        if kb_journal is not None:
            manifest_kb = payload.get("knowledge_database")
            if (
                not isinstance(manifest_kb, dict)
                or manifest_kb.get("path") != kb_journal["path"]
                or manifest_kb.get("sha256") != kb_journal["new_sha256"]
                or manifest_kb.get("terms_db_revision") != kb_journal["terms_db_revision"]
            ):
                raise FullUpdateError("manifest_binding_mismatch")
        elif "knowledge_database" in payload:
            raise FullUpdateError("manifest_binding_mismatch")

    journal: dict[str, Any] = {
        "schema_version": JOURNAL_SCHEMA_VERSION,
        "transaction_id": transaction_id,
        "source_commit": source_commit,
        "phase": "armed",
        "old_pointer_present": old_pointer_present,
        "old_pointer": old_pointer,
        "old_manifest_path": f".deployments/{old_pointer}.json" if old_pointer_present else None,
        "db_backup": args.db_backup,
        "old_db_sha256": old_db_sha,
        "new_db_sha256": new_db_sha,
        "candidate_path": args.candidate_path,
        "new_manifest_path": f".deployments/{source_commit}.json",
        "old_api_image_id": api_id,
        "old_api_ref": api_ref,
        "old_api_running": api_running,
        "rollback_api_image_ref": args.rollback_api_image_ref,
        "target_image_ref": args.target_image_ref,
        "target_image_id": args.target_image_id,
        "target_image_digest": args.target_image_digest,
        "target_image_revision": args.target_image_revision,
        "tool_hash": _tool_hash(),
        "updated_utc": _now_utc(),
    }
    if kb_journal is not None:
        journal["knowledge_db"] = kb_journal
    _validate_journal(journal)
    _discard_orphan_candidates(transaction_id)
    _write_journal_atomic(journal)
    print("full transaction journal prepared")
    return 0


def cmd_phase(args: argparse.Namespace) -> int:
    _require_held_lock()
    if args.phase not in PHASES:
        raise FullUpdateError("invalid_full_journal")
    journal = _load_journal()
    _require_tool_match(journal)
    if PHASES.index(args.phase) <= PHASES.index(journal["phase"]):
        raise FullUpdateError("invalid_full_journal")
    if args.phase == "promoted":
        if _live_db_state(journal) not in ("new", "both"):
            raise FullUpdateError("promoted_db_mismatch")
        if "knowledge_db" in journal:
            if _live_kb_state(journal) not in ("new", "both"):
                raise FullUpdateError("promoted_kb_mismatch")
            kb_info = journal["knowledge_db"]
            _verify_kb_revision_binding(
                ROOT / "data" / "terms.db", _confined(kb_info["path"]),
                kb_info["terms_db_revision"], error_code="promoted_kb_mismatch",
            )
    elif args.phase == "published":
        manifest_path = _confined(journal["new_manifest_path"])
        if not manifest_path.is_file():
            raise FullUpdateError("manifest_binding_mismatch")
        kb_path = _confined(journal["knowledge_db"]["path"]) if "knowledge_db" in journal else None
        try:
            verify_manifest(
                manifest_path, source_commit=journal["source_commit"], image_id=journal["target_image_id"],
                image_digest=journal["target_image_digest"], db_path=ROOT / "data" / "terms.db",
                immutable=True, kb_path=kb_path,
            )
        except ManifestError:
            raise FullUpdateError("manifest_binding_mismatch") from None
    elif args.phase == "committed":
        present, value = read_pointer_state(ROOT)
        if not present or value != journal["source_commit"]:
            raise FullUpdateError("pointer_mismatch")
    journal["phase"] = args.phase
    journal["updated_utc"] = _now_utc()
    _validate_journal(journal)
    _write_journal_atomic(journal)
    print(f"full transaction phase: {args.phase}")
    return 0


def cmd_confirm(_args: argparse.Namespace) -> int:
    _require_held_lock()
    if not full_journal_exists():
        raise FullUpdateError("invalid_full_journal")
    journal = _load_journal()
    _require_tool_match(journal)
    _verify_new_binding(journal)
    _clear_journal(journal)
    print("full transaction confirmed on the new binding; journal cleared")
    return 0


def cmd_published(_args: argparse.Namespace) -> int:
    _require_held_lock()
    if full_journal_exists():
        raise FullUpdateError("full_recovery_required")
    try:
        commit = _certify_published_binding()
    except FullUpdateError as exc:
        if exc.code != "published_nothing_deployed":
            raise
        print("no deployment pointer: nothing is deployed", file=sys.stderr)
        return 10
    print(commit)
    return 0


def cmd_pointer(_args: argparse.Namespace) -> int:
    _require_held_lock()
    present, value = read_pointer_state(ROOT)
    if not present:
        print("no deployment pointer: nothing is deployed", file=sys.stderr)
        return 10
    if value is None:
        print("deployment pointer is unreadable", file=sys.stderr)
        return 1
    print(value)
    return 0


def cmd_rollback_clear(_args: argparse.Namespace) -> int:
    _require_held_lock()
    if not full_journal_exists():
        return 0
    journal = _load_journal()
    _require_tool_match(journal)
    _verify_old_binding(journal)
    _clear_journal(journal)
    print("rollback verified against the observed previous binding; journal cleared")
    return 0


def _human(text: str) -> None:
    human_log(text, settle_result=_settle_result)


def _settle_pointer_token() -> str:
    present, value = read_pointer_state(ROOT)
    if not present:
        return "absent"
    return "invalid" if value is None else f"present:{value}"


def _settle(kind: str) -> int:
    if _settle_result:
        print(f"{SETTLE_RESULT_PREFIX} kind={kind} pointer={_settle_pointer_token()}")
    return 0


def _recovery_side(journal: dict[str, Any]) -> str:
    """The side this record describes, refusing a pointer it cannot have published.

    Observed state decides the outcome; the phase only rejects a binding this
    transaction cannot own. `published` is written after the new manifest was
    verified and `committed` only after the pointer was published and read back,
    so a pointer on the target commit before `published` was published by
    something else. The opposite observation is not a contradiction: one
    rollback drops the pointer and one interrupts a restart, and both legitimately
    leave the old pointer under any phase, so recovery must stay reentrant there.
    """
    phase, side = journal["phase"], _classify(journal)
    if side == "shared":
        # A redeploy of the source commit: previous and target binding are the
        # same commit, so the pointer never moves and every phase agrees.
        return side
    if side == "new" and phase not in ("published", "committed"):
        raise FullUpdateError("full_recovery_unresolved")
    return side


def _stops_a_surface_the_record_left_stopped(journal: dict[str, Any]) -> bool:
    """True when a surface this record recorded stopped is running anyway.

    Falling back from the target pointer stops whatever serves it. A surface
    that was recorded stopped was started by something outside this transaction,
    so stopping it would take out a service this record never owned.
    """
    for service in SERVICES:
        if journal[SURFACE_KEYS[service][2]]:
            continue
        state = _container_state(CONTAINERS[service])
        if state is not None and state[0]:
            return True
    return False


def cmd_recover(_args: argparse.Namespace) -> int:
    _require_held_lock()
    if not full_journal_exists():
        _human("no full transaction to recover")
        return _settle("no-journal")
    journal = _load_journal()
    _require_tool_match(journal)
    phase = journal["phase"]
    side = _recovery_side(journal)
    if side in ("new", "shared"):
        try:
            _verify_new_binding(journal)
        except FullUpdateError as exc:
            if exc.code != "full_recovery_unresolved":
                raise
            # The observed new binding is incomplete: its surface is not serving
            # the target image, or the database/manifest under the published
            # pointer is not the one this transaction promoted. While the record
            # still owns a previous binding, the deterministic outcome is to
            # return to it. Leaving the services down on a journal nothing can
            # clear is the deadlock.
            #
            # Two states have no previous binding to return to and keep the
            # record instead: a first deployment (nothing is recorded), and one
            # where falling back would stop a surface this record recorded
            # stopped - that service is not this transaction's to take down.
            if not journal["old_pointer_present"] or _stops_a_surface_the_record_left_stopped(
                journal
            ):
                raise
            _human(
                f"new binding does not verify at phase {phase}: "
                "restoring the recorded previous binding"
            )
        else:
            _clear_journal(journal)
            _human(f"full transaction confirmed on the new binding (phase {phase}); journal cleared")
            return _settle("new-verified")
    if side == "unknown":
        raise FullUpdateError("full_recovery_unresolved")
    _restore_old_binding(journal)
    _clear_journal(journal)
    _human(f"full transaction rolled back to the previous binding (phase {phase})")
    return _settle("old-verified")


def cmd_check(_args: argparse.Namespace) -> int:
    _require_held_lock()
    if full_journal_exists():
        raise FullUpdateError("full_recovery_required")
    return 0


def cmd_restore_db(_args: argparse.Namespace) -> int:
    _require_held_lock()
    if not full_journal_exists():
        raise FullUpdateError("invalid_full_journal")
    journal = _load_journal()
    _require_tool_match(journal)
    _preflight_journal_paths(journal)
    _restore_database(journal)
    print("verified database restoration complete")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)

    prepare = commands.add_parser("prepare")
    prepare.add_argument("--transaction-id", required=True)
    prepare.add_argument("--source-commit", required=True)
    prepare.add_argument("--old-pointer-present", required=True, choices=["0", "1"])
    prepare.add_argument("--old-pointer", required=True)
    prepare.add_argument("--db-backup", required=True)
    prepare.add_argument("--old-db-sha", required=True)
    prepare.add_argument("--candidate-path", required=True)
    prepare.add_argument("--kb-path", default=None)
    prepare.add_argument("--kb-backup", default=None)
    prepare.add_argument("--old-kb-sha", default=None)
    prepare.add_argument("--kb-candidate-path", default=None)
    prepare.add_argument("--old-api-image-id", required=True)
    prepare.add_argument("--old-api-ref", required=True)
    prepare.add_argument("--old-api-running", required=True, choices=["true", "false"])
    prepare.add_argument("--rollback-api-image-ref", required=True)
    prepare.add_argument("--target-image-ref", required=True)
    prepare.add_argument("--target-image-id", required=True)
    prepare.add_argument("--target-image-digest", required=True)
    prepare.add_argument("--target-image-revision", required=True)

    phase = commands.add_parser("phase")
    phase.add_argument("phase", choices=list(PHASES))
    for cmd in ("confirm", "rollback-clear", "restore-db", "check", "published", "pointer", "resolve-kb"):
        commands.add_parser(cmd)
    recover = commands.add_parser("recover")
    recover.add_argument("--settle-result", action="store_true")

    args = parser.parse_args(argv)
    global _settle_result
    _settle_result = bool(getattr(args, "settle_result", False))
    try:
        deployment_admission.admit_legacy(ROOT)
    except deployment_admission.AdmissionError as exc:
        print(f"deployment admission refused: {exc}", file=sys.stderr)
        return 1
    signal.signal(signal.SIGINT, _on_termination)
    signal.signal(signal.SIGTERM, _on_termination)
    if hasattr(signal, "SIGHUP"):
        signal.signal(signal.SIGHUP, _on_termination)
    handlers = {
        "prepare": cmd_prepare,
        "phase": cmd_phase,
        "confirm": cmd_confirm,
        "rollback-clear": cmd_rollback_clear,
        "recover": cmd_recover,
        "restore-db": cmd_restore_db,
        "check": cmd_check,
        "published": cmd_published,
        "pointer": cmd_pointer,
        "resolve-kb": cmd_resolve_kb,
    }
    try:
        return handlers[args.command](args)
    except FullUpdateError as exc:
        print(f"full-data transaction failed: {exc.code}", file=sys.stderr)
        report_settle_failure(settle_result=_settle_result)
        if os.environ.get("WUWATERM_RUNTIME_TRACEBACK"):
            traceback.print_exc()
        return 1
    except Exception:
        print("full-data transaction failed: internal_error", file=sys.stderr)
        report_settle_failure(settle_result=_settle_result)
        if os.environ.get("WUWATERM_RUNTIME_TRACEBACK"):
            traceback.print_exc()
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
