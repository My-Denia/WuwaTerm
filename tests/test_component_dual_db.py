"""Comprehensive unit tests for Core PR C4 dual-DB full-update, recovery, and runtime v6 protection."""
from __future__ import annotations

import copy
import errno
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import stat
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

import component_full as full  # noqa: E402
import component_full_db as full_db  # noqa: E402
import component_journal_full as journal_full  # noqa: E402
import component_journal_runtime as runtime  # noqa: E402
import component_operations as operations  # noqa: E402
import component_terminal_full as terminal_full  # noqa: E402
import component_transaction as transaction  # noqa: E402
import deployment_admission as admission  # noqa: E402
import product_manifest as manifest  # noqa: E402
from wuwaterm.knowledge_db import compute_terms_db_revision  # noqa: E402
from test_component_full import (  # noqa: E402
    _make_companion_kb,
    _setup_api_prepare_fixture,
)
from test_product_manifest import make_database  # noqa: E402


def _make_terms_with_entry(path: Path, *, term_zh: str, source_commit: str = "a" * 40) -> dict:
    """Create a distinct valid terms.db with a controlled term row and source_commit."""
    if path.exists():
        path.unlink()
    make_database(path)
    with sqlite3.connect(path) as conn:
        conn.execute("UPDATE metadata SET value = ? WHERE key = 'source_commit'", (source_commit,))
        conn.execute(
            "INSERT INTO terms(category, source_file, source_id, text_key, zh, en, zh_norm, en_norm, "
            "pinyin, pinyin_abbrev, priority) "
            "VALUES ('item', 'ItemInfo.json', '1', 'item_1', ?, ?, ?, ?, 'ceshi', 'cs', 50)",
            (term_zh, f"Term {term_zh}", term_zh, f"term {term_zh}"),
        )
        conn.commit()
    binding, _ = manifest.read_database_snapshot(path)
    return binding


def _make_kb_for_terms(
    kb_path: Path,
    terms_path: Path,
    *,
    source_commit: str = "a" * 40,
    extra_marker: str = "v1",
) -> tuple[dict, dict]:
    """Create a valid 12-table companion knowledge.db matching ``terms_path``."""
    rev = compute_terms_db_revision(terms_path, immutable=True)
    _make_companion_kb(kb_path, rev, source_commit=source_commit)
    with sqlite3.connect(kb_path) as conn:
        conn.execute("INSERT INTO kb_entities(id) VALUES (?)", (abs(hash(extra_marker)) % 100000 + 1,))
        conn.commit()
    return manifest.read_knowledge_database_snapshot(kb_path)


def _dual_swap_fixture(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    mode: str = "swap",
    single_file_mount: bool = False,
) -> tuple[Path, dict]:
    """Build a real-filesystem schema-6 FULL journal prepared via ``full.prepare``."""
    root = tmp_path / f"dual-{mode}"
    root.mkdir(parents=True, exist_ok=True)
    request = {"selection": "none", "artifacts": {}, "recipes": {}}

    kb_mode = "none" if mode == "install" else "match"
    root, cand_terms, ctx = _setup_api_prepare_fixture(
        root, monkeypatch, kb_env_value="/app/data/knowledge.db", kb_revision_mode=kb_mode,
    )
    data_dir = root / "data"
    live_terms = data_dir / "terms.db"
    live_kb = data_dir / "knowledge.db"

    # Make candidate terms distinct from live terms so old vs new sha256/revision differ.
    _make_terms_with_entry(cand_terms, term_zh="新术语")
    cand_kb_src: Path | None = None
    if mode == "swap":
        # Existing live KB matches old terms; incoming candidate KB matches new terms.
        _make_kb_for_terms(live_kb, live_terms, extra_marker="old-kb")
        cand_kb_src = root / "incoming-candidate.knowledge.db"
        _make_kb_for_terms(cand_kb_src, cand_terms, extra_marker="new-kb")
    elif mode == "install":
        if live_kb.exists():
            live_kb.unlink()
        cand_kb_src = root / "incoming-candidate.knowledge.db"
        _make_kb_for_terms(cand_kb_src, cand_terms, extra_marker="installed-kb")
    elif mode == "keep":
        # Make live KB match candidate terms (same terms content, matching revision).
        _make_terms_with_entry(live_terms, term_zh="新术语")
        _make_kb_for_terms(live_kb, cand_terms, extra_marker="kept-kb")
        # Refresh recorded old manifest database binding to match updated live_terms.
        old_binding, _ = manifest.read_database_snapshot(live_terms)
        import component_terminal as plain_terminal
        prev_raw, prev_record = plain_terminal.verify_terminal_for_full4(root, compose_path=ctx["compose_path"])
        prev_record["target"]["manifest"]["database"] = old_binding
        prev_record["before"]["manifest"]["database"] = old_binding
    elif mode == "degrade":
        _make_kb_for_terms(live_kb, live_terms, extra_marker="stale-kb")

    if single_file_mount:
        import component_operations as plain_ops
        orig_observed = plain_ops._observed

        def observed_single_file(cid, snap, key):
            obs = orig_observed(cid, snap, key)
            obs["recipe"]["mounts"] = [
                {"host": str(live_terms), "container": "/app/data/terms.db", "read_only": True},
                {"host": str(live_kb), "container": "/app/data/knowledge.db", "read_only": True},
                {"host": str(root / "state-api"), "container": "/app/state-api", "read_only": False},
            ]
            return obs

        monkeypatch.setattr(plain_ops, "_observed", observed_single_file)

    journal = full.prepare(
        root,
        cand_terms,
        request,
        compose_path=ctx["compose_path"],
        candidate_kb=cand_kb_src,
        allow_knowledge_degrade=(mode == "degrade"),
    )
    assert journal["schema_version"] == full.FULL6_SCHEMA_VERSION
    assert journal["knowledge"]["mode"] == mode
    assert journal["target"]["manifest"]["schema_version"] == manifest.DUAL_DB_MANIFEST_SCHEMA_VERSION
    return root, journal


# ------------------------------------------------------------------ 6-row matrix & preflight guards


def test_six_row_matrix_and_conflict_refusals(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    request = {"selection": "none", "artifacts": {}, "recipes": {}}

    # Row 1: single-DB + no --candidate-kb -> v3 manifest & v5 journal.
    r1 = tmp_path / "row1"
    r1.mkdir()
    r1, cand1, ctx1 = _setup_api_prepare_fixture(r1, monkeypatch, kb_env_value=None, kb_revision_mode="none")
    j1 = full.prepare(r1, cand1, request, compose_path=ctx1["compose_path"])
    assert j1["schema_version"] == full.SCHEMA_VERSION
    assert j1["target"]["manifest"]["schema_version"] == manifest.MANIFEST_SCHEMA_VERSION
    assert "knowledge" not in j1
    assert "knowledge_database" not in j1["target"]["manifest"]

    # Row 2: single-DB + --candidate-kb -> refused and candidate discarded.
    r2 = tmp_path / "row2"
    r2.mkdir()
    r2, cand2, ctx2 = _setup_api_prepare_fixture(r2, monkeypatch, kb_env_value=None, kb_revision_mode="none")
    cand2_kb = r2 / "cand.knowledge.db"
    _make_kb_for_terms(cand2_kb, cand2)
    with pytest.raises(full.CompanionKnowledgeFullError, match="single-DB"):
        full.prepare(r2, cand2, request, compose_path=ctx2["compose_path"], candidate_kb=cand2_kb)
    assert list((r2 / ".deployments" / "component-full-candidates").iterdir()) == []

    # Conflict: --candidate-kb + --allow-knowledge-degrade -> refused immediately.
    with pytest.raises(full.CompanionKnowledgeFullError, match="cannot be combined"):
        full.prepare(
            r2, cand2, request, compose_path=ctx2["compose_path"],
            candidate_kb=cand2_kb, allow_knowledge_degrade=True,
        )

    # Row 3a (swap) and Row 3b (install) including single-file bind mount.
    _, j_swap = _dual_swap_fixture(tmp_path, monkeypatch, mode="swap", single_file_mount=True)
    assert j_swap["knowledge"]["mode"] == "swap"
    assert j_swap["knowledge"]["old"] is not None
    assert j_swap["knowledge"]["backup"] is not None
    assert j_swap["knowledge"]["restore"] is not None

    _, j_install = _dual_swap_fixture(tmp_path, monkeypatch, mode="install", single_file_mount=True)
    assert j_install["knowledge"]["mode"] == "install"
    assert j_install["knowledge"]["old"] is None
    assert j_install["knowledge"]["backup"] is None
    assert j_install["knowledge"]["restore"] is None
    assert j_install["knowledge"]["stage"] is not None

    # Row 4 (keep) and Row 5 (degrade).
    _, j_keep = _dual_swap_fixture(tmp_path, monkeypatch, mode="keep")
    assert j_keep["knowledge"]["mode"] == "keep"
    assert j_keep["target"]["manifest"]["knowledge_database"] == j_keep["knowledge"]["old"]["binding"]

    _, j_degrade = _dual_swap_fixture(tmp_path, monkeypatch, mode="degrade")
    assert j_degrade["knowledge"]["mode"] == "degrade"
    assert j_degrade["target"]["manifest"]["knowledge_database"] is None


def test_candidate_kb_refuses_mismatched_revision_source_commit_sidecars_and_disk_space(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    request = {"selection": "none", "artifacts": {}, "recipes": {}}
    root = tmp_path / "cand-checks"
    root.mkdir()
    root, cand_terms, ctx = _setup_api_prepare_fixture(
        root, monkeypatch, kb_env_value="/app/data/knowledge.db", kb_revision_mode="match",
    )
    _make_terms_with_entry(cand_terms, term_zh="不同术语")
    bad_kb = root / "bad.knowledge.db"

    # Wrong terms_db_revision -> refused and both candidates discarded.
    _make_companion_kb(bad_kb, "0" * 64)
    with pytest.raises(full.CompanionKnowledgeFullError, match="terms_db_revision"):
        full.prepare(root, cand_terms, request, compose_path=ctx["compose_path"], candidate_kb=bad_kb)
    assert list((root / ".deployments" / "component-full-candidates").iterdir()) == []

    # Wrong source_commit -> refused and both candidates discarded.
    rev = compute_terms_db_revision(cand_terms, immutable=True)
    _make_companion_kb(bad_kb, rev, source_commit="b" * 40)
    with pytest.raises(full.CompanionKnowledgeFullError, match="source_commit"):
        full.prepare(root, cand_terms, request, compose_path=ctx["compose_path"], candidate_kb=bad_kb)
    assert list((root / ".deployments" / "component-full-candidates").iterdir()) == []

    # Sidecar on candidate KB -> refused.
    good_kb = root / "good.knowledge.db"
    _make_kb_for_terms(good_kb, cand_terms)
    wal = Path(str(good_kb) + "-wal")
    wal.write_bytes(b"wal")
    with pytest.raises(full.FullError):
        full.prepare(root, cand_terms, request, compose_path=ctx["compose_path"], candidate_kb=good_kb)
    wal.unlink()
    assert list((root / ".deployments" / "component-full-candidates").iterdir()) == []

    # Insufficient disk space -> refused before journal publication.
    import component_full_db as running_db

    monkeypatch.setattr(running_db, "_available_bytes", lambda _dir: 1024)
    with pytest.raises(full.FullError):
        full.prepare(root, cand_terms, request, compose_path=ctx["compose_path"], candidate_kb=good_kb)
    assert list((root / ".deployments" / "component-full-candidates").iterdir()) == []


# ------------------------------------------------------------------ switch order, crash windows & recovery


def test_swap_promotes_kb_before_terms_and_rollback_restores_terms_before_kb_including_old_new(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, journal = _dual_swap_fixture(tmp_path, monkeypatch, mode="swap")
    live_terms = Path(journal["database"]["old"]["binding"]["path"])
    live_kb = Path(journal["knowledge"]["old"]["binding"]["path"])
    old_terms_bytes = live_terms.read_bytes()
    old_kb_bytes = live_kb.read_bytes()

    journal_writes: list[dict] = []
    monkeypatch.setattr(full, "_write_journal", lambda r, j: journal_writes.append(copy.deepcopy(full.validate_journal(j))))
    monkeypatch.setattr(full, "_all_readers_stopped", lambda *a, **kw: None)

    # Backup + stage both DBs.
    full._prepare_backup(root, journal)
    full._prepare_stage(root, journal, compose_path=root / "docker-compose")
    assert journal["database"]["backup"]["stat"] is not None
    assert journal["knowledge"]["backup"]["stat"] is not None
    assert journal["database"]["stage"]["stat"] is not None
    assert journal["knowledge"]["stage"]["stat"] is not None

    # Record exact os.replace order during promotion: KB MUST be replaced before terms.
    replace_order: list[str] = []
    real_replace = os.replace

    def tracked_replace(src, dst, **kwargs):
        replace_order.append(str(dst))
        return real_replace(src, dst, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", tracked_replace)
        full._promote_database(root, journal, compose_path=root / "docker-compose")

    assert replace_order == ["knowledge.db", "terms.db"]
    assert full.classify_database(journal)[0] == "new"
    assert full.classify_knowledge(journal)[0] == "new"

    # Now restore: terms MUST be replaced before KB.
    restore_order: list[str] = []

    def tracked_restore_replace(src, dst, **kwargs):
        restore_order.append(str(dst))
        return real_replace(src, dst, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", tracked_restore_replace)
        full._restore_database(root, journal, compose_path=root / "docker-compose")

    assert restore_order == ["terms.db", "knowledge.db"]
    assert full.classify_database(journal)[0] == "restored"
    assert full.classify_knowledge(journal)[0] == "restored"
    assert live_terms.read_bytes() == old_terms_bytes
    assert live_kb.read_bytes() == old_kb_bytes

    # Repeated idempotent restore leaves everything intact without extra replaces.
    extra_replaces: list[str] = []
    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", lambda s, d, **kw: extra_replaces.append(str(d)) or real_replace(s, d, **kw))
        full._restore_database(root, journal, compose_path=root / "docker-compose")
    assert extra_replaces == []


def test_old_terms_new_kb_crash_window_still_restores_kb_unconditionally(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Interrupt right after KB promote (terms=old, kb=new); rollback must NOT early-return."""
    root, journal = _dual_swap_fixture(tmp_path, monkeypatch, mode="swap")
    live_kb = Path(journal["knowledge"]["old"]["binding"]["path"])
    old_kb_bytes = live_kb.read_bytes()
    old_terms_stat = manifest.verify_database_binding(journal["database"]["old"]["binding"])

    monkeypatch.setattr(full, "_write_journal", lambda r, j: full.validate_journal(copy.deepcopy(j)))
    monkeypatch.setattr(full, "_all_readers_stopped", lambda *a, **kw: None)

    full._prepare_backup(root, journal)
    full._prepare_stage(root, journal, compose_path=root / "docker-compose")

    # Crash right after KB os.replace, BEFORE KB fsync/journal write and BEFORE terms promote!
    real_replace = os.replace

    def fail_on_terms(src, dst, **kwargs):
        if str(dst) == "terms.db":
            raise OSError(errno.EIO, "simulated crash between KB promote and terms promote")
        return real_replace(src, dst, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", fail_on_terms)
        with pytest.raises((OSError, manifest.ManifestError), match="simulated crash"):
            full._promote_database(root, journal, compose_path=root / "docker-compose")

    assert full.classify_database(journal)[0] == "old"
    assert full.classify_knowledge(journal)[0] == "new"

    # Rollback MUST restore KB even though terms is already "old".
    full._restore_database(root, journal, compose_path=root / "docker-compose")
    assert full.classify_database(journal)[0] == "old"
    assert manifest.verify_database_binding(journal["database"]["old"]["binding"]) == old_terms_stat
    assert full.classify_knowledge(journal)[0] == "restored"
    assert live_kb.read_bytes() == old_kb_bytes


def test_new_terms_old_kb_illegal_pair_transitions_to_unresolved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, journal = _dual_swap_fixture(tmp_path, monkeypatch, mode="swap")
    live_terms = Path(journal["database"]["old"]["binding"]["path"])
    writes: list[dict] = []
    monkeypatch.setattr(full, "_write_journal", lambda r, j: writes.append(copy.deepcopy(full.validate_journal(j))))
    monkeypatch.setattr(full, "_all_readers_stopped", lambda *a, **kw: None)

    full._prepare_backup(root, journal)
    full._prepare_stage(root, journal, compose_path=root / "docker-compose")

    # Externally force illegal (new terms, old kb) pair by replacing terms alone.
    os.replace(journal["database"]["stage"]["path"], live_terms)
    assert full.classify_database(journal)[0] == "new"
    assert full.classify_knowledge(journal)[0] == "old"
    assert full._is_illegal_pair(journal, "new", "old") is True

    with pytest.raises(full.FullError, match="illegal"):
        full._restore_database(root, journal, compose_path=root / "docker-compose")
    assert journal["status"] == "unresolved"
    assert journal["phase"] == "unresolved"
    assert writes[-1]["status"] == "unresolved"


def test_kb_rename_before_fsync_and_before_journal_write_windows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, journal = _dual_swap_fixture(tmp_path, monkeypatch, mode="swap")
    live_kb = Path(journal["knowledge"]["old"]["binding"]["path"])
    monkeypatch.setattr(full, "_write_journal", lambda r, j: full.validate_journal(copy.deepcopy(j)))
    monkeypatch.setattr(full, "_all_readers_stopped", lambda *a, **kw: None)

    full._prepare_backup(root, journal)
    full._prepare_stage(root, journal, compose_path=root / "docker-compose")

    # Window 1: KB stage was renamed over live_kb, but directory fsync failed before promoted_stat was written.
    os.replace(journal["knowledge"]["stage"]["path"], live_kb)
    assert journal["knowledge"]["promoted_stat"] is None
    assert full.classify_knowledge(journal)[0] == "new"

    original_fsync = os.fsync

    def fail_dir_fsync(fd: int) -> None:
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError(errno.EIO, "synthetic kb dir sync failure")
        original_fsync(fd)

    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", fail_dir_fsync)
        with pytest.raises(full.FullError, match="could not be synced"):
            full._promote_knowledge_database(root, journal, compose_path=root / "docker-compose")

    # After directory fsync recovers, replay records promoted_stat cleanly.
    full._promote_knowledge_database(root, journal, compose_path=root / "docker-compose")
    assert journal["knowledge"]["promoted_stat"] is not None

    # Window 2: KB restored to live_kb, verify restored state checks exact recorded inode.
    full._restore_database(root, journal, compose_path=root / "docker-compose")
    assert full.classify_knowledge(journal)[0] == "restored"
    recorded_inode = journal["knowledge"]["restored_stat"]["inode"]

    # Replace restored file with a copy (different inode, same bytes) -> MUST fail closed!
    rogue = live_kb.parent / "rogue-kb.db"
    shutil.copy2(live_kb, rogue)
    os.replace(rogue, live_kb)
    assert live_kb.stat().st_ino != recorded_inode
    with pytest.raises(full.FullError, match="inode"):
        full.classify_knowledge(journal)


def test_install_rollback_removes_only_matching_recorded_install_and_never_deletes_foreign_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Part A: recorded install is cleanly removed on rollback and idempotent on repeat.
    root, journal = _dual_swap_fixture(tmp_path, monkeypatch, mode="install")
    live_kb = Path(journal["target"]["manifest"]["knowledge_database"]["path"])
    monkeypatch.setattr(full, "_write_journal", lambda r, j: full.validate_journal(copy.deepcopy(j)))
    monkeypatch.setattr(full, "_all_readers_stopped", lambda *a, **kw: None)

    full._prepare_backup(root, journal)
    full._prepare_stage(root, journal, compose_path=root / "docker-compose")
    full._promote_database(root, journal, compose_path=root / "docker-compose")
    assert live_kb.exists()
    assert full.classify_knowledge(journal)[0] == "new"

    full._restore_database(root, journal, compose_path=root / "docker-compose")
    assert not live_kb.exists()
    assert full.classify_knowledge(journal)[0] == "old"
    # Second restore is idempotent.
    full._restore_database(root, journal, compose_path=root / "docker-compose")
    assert not live_kb.exists()

    # Part B: a foreign file at target path (different inode / bytes) is NEVER deleted.
    root2, journal2 = _dual_swap_fixture(tmp_path / "foreign", monkeypatch, mode="install")
    live_kb2 = Path(journal2["target"]["manifest"]["knowledge_database"]["path"])
    full._prepare_backup(root2, journal2)
    full._prepare_stage(root2, journal2, compose_path=root2 / "docker-compose")
    # Write a foreign copy with identical bytes (different inode, not promoted from stage)
    shutil.copy2(journal2["knowledge"]["stage"]["path"], live_kb2)
    assert live_kb2.stat().st_ino != journal2["knowledge"]["stage"]["stat"]["inode"]
    with pytest.raises(full.FullError, match="inode|cannot be safely removed"):
        full._restore_database(root2, journal2, compose_path=root2 / "docker-compose")
    assert live_kb2.exists(), "rollback must never delete a foreign file whose identity was not installed by this transaction"


@pytest.mark.parametrize("mode", ["keep", "degrade"])
def test_keep_and_degrade_refuse_external_kb_tampering_and_permission_drift(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str,
) -> None:
    root, journal = _dual_swap_fixture(tmp_path, monkeypatch, mode=mode)
    live_kb = Path(journal["knowledge"]["old"]["binding"]["path"])
    monkeypatch.setattr(full, "_write_journal", lambda r, j: full.validate_journal(copy.deepcopy(j)))
    monkeypatch.setattr(full, "_all_readers_stopped", lambda *a, **kw: None)

    # Untouched: restore succeeds cleanly.
    full._restore_database(root, journal, compose_path=root / "docker-compose")

    # Permission drift -> refused!
    orig_mode = stat.S_IMODE(live_kb.stat().st_mode)
    live_kb.chmod(0o600 if orig_mode != 0o600 else 0o644)
    with pytest.raises(full.FullError):
        full.classify_knowledge(journal)
    with pytest.raises(full.FullError):
        full._restore_database(root, journal, compose_path=root / "docker-compose")
    live_kb.chmod(orig_mode)

    # External overwrite -> refused!
    other = live_kb.parent / "other.db"
    shutil.copy2(live_kb, other)
    os.replace(other, live_kb)
    with pytest.raises(full.FullError):
        full.classify_knowledge(journal)
    with pytest.raises(full.FullError):
        full._restore_database(root, journal, compose_path=root / "docker-compose")


def test_container_side_kb_verification_detects_stale_inode_and_verifies_absence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, journal = _dual_swap_fixture(tmp_path, monkeypatch, mode="swap")
    live_kb = Path(journal["knowledge"]["old"]["binding"]["path"])
    kb_binding, kb_stat = manifest.read_knowledge_database_snapshot(live_kb)
    observed = {
        "container": {"id": "a" * 64, "running": True},
        "kb_container_path": "/app/data/knowledge.db",
    }

    class FakeProc:
        def __init__(self, payload: dict, rc: int = 0) -> None:
            self.returncode = rc
            self.stdout = json.dumps(payload).encode("ascii")

    good_payload = {
        "sha256": kb_binding["sha256"],
        "device": kb_stat["device"],
        "inode": kb_stat["inode"],
        "kb_schema_version": kb_binding["kb_schema_version"],
        "terms_db_revision": kb_binding["terms_db_revision"],
        "source_commit": kb_binding["provenance"]["source_commit"],
    }
    monkeypatch.setattr(full.subprocess, "run", lambda *a, **kw: FakeProc(good_payload))
    full._reader_kb_view(
        root, observed, kb_container_path="/app/data/knowledge.db",
        expected_binding=kb_binding, expected_stat=kb_stat,
    )

    # Stale bind-mount inode inside container -> refused!
    stale_payload = {**good_payload, "inode": kb_stat["inode"] + 1}
    monkeypatch.setattr(full.subprocess, "run", lambda *a, **kw: FakeProc(stale_payload))
    with pytest.raises(full.FullError, match="different knowledge database"):
        full._reader_kb_view(
            root, observed, kb_container_path="/app/data/knowledge.db",
            expected_binding=kb_binding, expected_stat=kb_stat,
        )

    # Absence check on rolled-back install.
    monkeypatch.setattr(full.subprocess, "run", lambda *a, **kw: FakeProc({"exists": False}))
    full._reader_kb_absent(root, observed, kb_container_path="/app/data/knowledge.db")
    monkeypatch.setattr(full.subprocess, "run", lambda *a, **kw: FakeProc({"exists": True}))
    with pytest.raises(full.FullError, match="still observes a removed knowledge database"):
        full._reader_kb_absent(root, observed, kb_container_path="/app/data/knowledge.db")


# ------------------------------------------------------------------ runtime v6 protection & degraded null preservation


def test_runtime_v6_verify_data_protects_kb_stat_and_mount_and_degraded_stays_null(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    data = tmp_path / "data"
    data.mkdir()
    terms = data / "terms.db"
    kb = data / "knowledge.db"
    terms_binding = _make_terms_with_entry(terms, term_zh="初始术语")
    terms_stat = manifest.verify_database_binding(terms_binding)
    kb_binding, kb_stat = _make_kb_for_terms(kb, terms)

    obs = {
        "container": {"id": "a" * 64},
        "recipe": {
            "mounts": [{"host": str(data), "container": "/app/data", "read_only": True}],
            "working_dir": "/app",
        },
        "path_settings": {
            "WUWATERM_DB_PATH": "/app/data/terms.db",
            "WUWATERM_API_STATE_DIR": None,
            "WUWATERM_API_DEVICE_DB_PATH": None,
        },
    }
    v6_runtime_journal = {
        "schema_version": runtime.RUNTIME6_SCHEMA_VERSION,
        "kind": "component-runtime",
        "database": {"binding": terms_binding, "stat": terms_stat},
        "knowledge_database": {"binding": kb_binding, "stat": kb_stat},
        "api_identity": None,
    }
    monkeypatch.setattr(
        operations.observe, "_inspect",
        lambda _cid: {"Config": {"Env": ["WUWATERM_API_KNOWLEDGE_DB_PATH=/app/data/knowledge.db"]}},
    )
    operations._verify_data(v6_runtime_journal, [obs])

    # Mount drift (env unset or wrong path) -> refused!
    monkeypatch.setattr(operations.observe, "_inspect", lambda _cid: {"Config": {"Env": []}})
    with pytest.raises(operations.TransactionError, match="knowledge database mount"):
        operations._verify_data(v6_runtime_journal, [obs])

    # Restore env, test inode-only drift (same bytes, new inode -> TransactionError) and byte drift (ManifestError).
    monkeypatch.setattr(
        operations.observe, "_inspect",
        lambda _cid: {"Config": {"Env": ["WUWATERM_API_KNOWLEDGE_DB_PATH=/app/data/knowledge.db"]}},
    )
    clone = data / "clone-kb.db"
    shutil.copy2(kb, clone)
    os.replace(clone, kb)
    with pytest.raises(operations.TransactionError, match="knowledge database stat"):
        operations._verify_data(v6_runtime_journal, [obs])

    other = data / "other-kb.db"
    _make_kb_for_terms(other, terms, extra_marker="drifted")
    os.replace(other, kb)
    with pytest.raises(manifest.ManifestError, match="knowledge database differs"):
        operations._verify_data(v6_runtime_journal, [obs])

    # Degraded runtime v6 journal (knowledge_database: None):
    # - When WUWATERM_API_KNOWLEDGE_DB_PATH is set and an unexpected KB file exists on disk -> REFUSED!
    degraded_journal = copy.deepcopy(v6_runtime_journal)
    degraded_journal["knowledge_database"] = None
    with pytest.raises(operations.TransactionError, match="degraded deployment unexpectedly has a companion knowledge database"):
        operations._verify_data(degraded_journal, [obs])

    # - Even a SQLite sidecar at the configured degraded path -> REFUSED!
    kb.unlink()
    wal = Path(str(kb) + "-wal")
    wal.write_bytes(b"wal")
    with pytest.raises(operations.TransactionError, match="degraded knowledge database path cannot be verified"):
        operations._verify_data(degraded_journal, [obs])
    wal.unlink()

    # - When configured target path is strictly absent (no file, no sidecar) -> ACCEPTED!
    operations._verify_data(degraded_journal, [obs])

    # - When WUWATERM_API_KNOWLEDGE_DB_PATH is explicitly disabled -> ACCEPTED even if unrelated file exists!
    _make_kb_for_terms(kb, terms)
    monkeypatch.setattr(operations.observe, "_inspect", lambda _cid: {"Config": {"Env": []}})
    operations._verify_data(degraded_journal, [obs])


def test_runtime_v6_container_kb_probe_covers_directory_single_file_and_degraded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Runtime v6 reuses the container-side KB probe for bound and degraded API containers."""
    data = tmp_path / "data"
    data.mkdir()
    terms = data / "terms.db"
    kb = data / "knowledge.db"
    terms_binding = _make_terms_with_entry(terms, term_zh="运行时术语")
    terms_stat = manifest.verify_database_binding(terms_binding)
    kb_binding, kb_stat = _make_kb_for_terms(kb, terms)

    class FakeProc:
        def __init__(self, payload: dict, rc: int = 0) -> None:
            self.returncode = rc
            self.stdout = json.dumps(payload).encode("ascii")

    good_payload = {
        "sha256": kb_binding["sha256"],
        "device": kb_stat["device"],
        "inode": kb_stat["inode"],
        "kb_schema_version": kb_binding["kb_schema_version"],
        "terms_db_revision": kb_binding["terms_db_revision"],
        "source_commit": kb_binding["provenance"]["source_commit"],
    }

    for mounts in (
        [{"host": str(data), "container": "/app/data", "read_only": True}],
        [
            {"host": str(terms), "container": "/app/data/terms.db", "read_only": True},
            {"host": str(kb), "container": "/app/data/knowledge.db", "read_only": True},
        ],
    ):
        obs = {
            "container": {"id": "a" * 64, "running": True},
            "recipe": {"mounts": mounts, "working_dir": "/app"},
            "path_settings": {
                "WUWATERM_DB_PATH": "/app/data/terms.db",
                "WUWATERM_API_STATE_DIR": None,
                "WUWATERM_API_DEVICE_DB_PATH": None,
            },
        }
        v6_bound = {
            "schema_version": runtime.RUNTIME6_SCHEMA_VERSION,
            "kind": "component-runtime",
            "database": {"binding": terms_binding, "stat": terms_stat},
            "knowledge_database": {"binding": kb_binding, "stat": kb_stat},
            "api_identity": None,
        }
        monkeypatch.setattr(
            operations.observe, "_inspect",
            lambda _cid: {"Config": {"Env": ["WUWATERM_API_KNOWLEDGE_DB_PATH=/app/data/knowledge.db"]}},
        )
        monkeypatch.setattr(operations.subprocess, "run", lambda *a, **kw: FakeProc(good_payload))
        operations._verify_api_kb_runtime_view(tmp_path, v6_bound, obs)

        # Stale inode inside container (e.g. unremounted single-file bind mount) -> refused!
        monkeypatch.setattr(
            operations.subprocess, "run",
            lambda *a, **kw: FakeProc({**good_payload, "inode": kb_stat["inode"] + 9}),
        )
        with pytest.raises(operations.TransactionError, match="different knowledge database"):
            operations._verify_api_kb_runtime_view(tmp_path, v6_bound, obs)

        # Wrong terms_db_revision inside container -> refused!
        monkeypatch.setattr(
            operations.subprocess, "run",
            lambda *a, **kw: FakeProc({**good_payload, "terms_db_revision": "0" * 64}),
        )
        with pytest.raises(operations.TransactionError, match="different knowledge database"):
            operations._verify_api_kb_runtime_view(tmp_path, v6_bound, obs)

    # Degraded runtime v6 container-side probe: refuses host file OR container-visible file.
    obs_deg = {
        "container": {"id": "a" * 64, "running": True},
        "recipe": {
            "mounts": [{"host": str(data), "container": "/app/data", "read_only": True}],
            "working_dir": "/app",
        },
        "path_settings": {
            "WUWATERM_DB_PATH": "/app/data/terms.db",
            "WUWATERM_API_STATE_DIR": None,
            "WUWATERM_API_DEVICE_DB_PATH": None,
        },
    }
    v6_deg = {
        "schema_version": runtime.RUNTIME6_SCHEMA_VERSION,
        "kind": "component-runtime",
        "database": {"binding": terms_binding, "stat": terms_stat},
        "knowledge_database": None,
        "api_identity": None,
    }
    monkeypatch.setattr(
        operations.observe, "_inspect",
        lambda _cid: {"Config": {"Env": ["WUWATERM_API_KNOWLEDGE_DB_PATH=/app/data/knowledge.db"]}},
    )
    # Unexpected file on host -> refused before exec.
    with pytest.raises(operations.TransactionError, match="degraded deployment unexpectedly has a companion knowledge database"):
        operations._verify_api_kb_runtime_view(tmp_path, v6_deg, obs_deg)

    # Host file absent, but container still observes a file -> refused!
    kb.unlink()
    monkeypatch.setattr(operations.subprocess, "run", lambda *a, **kw: FakeProc({"exists": True}))
    with pytest.raises(operations.TransactionError, match="still observes a removed knowledge database"):
        operations._verify_api_kb_runtime_view(tmp_path, v6_deg, obs_deg)

    # Host file absent AND container sees no file -> passes!
    monkeypatch.setattr(operations.subprocess, "run", lambda *a, **kw: FakeProc({"exists": False}))
    operations._verify_api_kb_runtime_view(tmp_path, v6_deg, obs_deg)


def test_full6_degraded_without_old_refuses_unexpected_kb_file_on_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """FULL6 degrade with old=None refuses an unexpected KB file or sidecar on disk."""
    root = tmp_path / "deg-old-none"
    root.mkdir()
    request = {"selection": "none", "artifacts": {}, "recipes": {}}
    root, cand_terms, ctx = _setup_api_prepare_fixture(
        root, monkeypatch, kb_env_value="/app/data/knowledge.db", kb_revision_mode="none",
    )
    live_kb = root / "data" / "knowledge.db"
    assert not live_kb.exists()
    journal = full.prepare(
        root, cand_terms, request, compose_path=ctx["compose_path"], allow_knowledge_degrade=True,
    )
    assert journal["knowledge"]["mode"] == "degrade" and journal["knowledge"]["old"] is None
    assert full.classify_knowledge(journal, kb_host_path=live_kb) == ("degraded", None)

    # Unexpected KB file appears on disk -> classify_knowledge refuses!
    _make_kb_for_terms(live_kb, cand_terms)
    with pytest.raises(full.FullError, match="degraded deployment unexpectedly has a companion knowledge database"):
        full.classify_knowledge(journal, kb_host_path=live_kb)

    # Remove file, drop a WAL sidecar -> classify_knowledge refuses!
    live_kb.unlink()
    wal = Path(str(live_kb) + "-wal")
    wal.write_bytes(b"wal")
    with pytest.raises(full.FullError, match="degraded knowledge database path cannot be verified"):
        full.classify_knowledge(journal, kb_host_path=live_kb)
    wal.unlink()
    assert full.classify_knowledge(journal, kb_host_path=live_kb) == ("degraded", None)


def test_full_lifecycle_install_to_runtime_v6_and_degraded_runtime_null(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify full v4 install -> runtime v6 preservation & degraded v4 -> runtime v6 stays null."""
    from test_component_refresh import COMPOSE, NEW_ID, OLD_ID, Deployment, _prepare_api_update

    # 1. Bound v4 manifest -> runtime prepare_update emits runtime v6 preserving KB binding.
    root_bound = tmp_path / "bound"
    root_bound.mkdir()
    rec = Deployment(root_bound, monkeypatch, telegram=False)
    kb_path = rec.root / "knowledge.db"
    kb_binding, kb_stat = _make_kb_for_terms(
        kb_path, rec.root / "terms.db", source_commit=rec.database["provenance"]["source_commit"],
    )
    raw_old = rec.containers[OLD_ID]
    raw_old["Config"]["Env"].append("WUWATERM_API_KNOWLEDGE_DB_PATH=/app/data/knowledge.db")
    raw_old["Mounts"].append({
        "Type": "bind", "Source": str(kb_path), "Destination": "/app/data/knowledge.db",
        "RW": False, "Mode": "ro", "Propagation": "rprivate",
    })
    rec.environment["wuwaterm-api"] = list(raw_old["Config"]["Env"])
    adopted = rec.journal()
    snap = manifest.read_recipe_snapshot(rec.root, adopted["target"]["manifest"]["components"]["api"]["recipe"]["sha256"])
    snap["mounts"] = sorted(
        [*snap["mounts"], {"host": str(kb_path), "container": "/app/data/knowledge.db", "read_only": True}],
        key=lambda item: item["container"],
    )
    sp, sd = manifest.write_recipe_snapshot(rec.root, snap)
    rec_recipe = {k: snap[k] for k in manifest._RECIPE_FIELDS}
    rec_recipe.update(snapshot_path=sp, sha256=sd)
    adopted["target"]["manifest"]["components"]["api"]["recipe"] = rec_recipe
    adopted["before"]["topology"]["api"]["recipe"] = copy.deepcopy(rec_recipe)
    adopted["manifest"]["sha256"] = hashlib.sha256(manifest._encode(adopted["target"]["manifest"])).hexdigest()
    mpath = rec.root / adopted["manifest"]["path"]
    mpath.chmod(0o600)
    mpath.write_bytes(manifest._encode(adopted["target"]["manifest"]))
    mpath.chmod(0o400)
    rec.journal_path.write_bytes(manifest._encode(adopted))

    # Upgrade to schema-3 completed-artifact first, then simulate committed FULL6 v4 manifest.
    upd = _prepare_api_update(rec, monkeypatch)
    transaction.write_initial_journal(rec.root, upd, predecessor_raw=rec.journal_path.read_bytes(), compose_path=COMPOSE)
    raw = rec.containers.pop(OLD_ID)
    raw.update(Id=NEW_ID, Image="sha256:" + "9" * 64)
    raw["Config"]["Hostname"] = NEW_ID[:12]
    raw["Config"]["Labels"][operations.observe.TRANSACTION_LABEL] = upd["transaction_id"]
    rec.containers[NEW_ID] = raw
    upd["target"]["containers"]["api"].update(
        id=NEW_ID, name="wuwaterm-api", running=True, started_at="2026-11-07T00:00:00Z", restart_count=0,
    )
    manifest.write_manifest(rec.root, upd["target"]["manifest"])
    for name, val in upd["pointers"]["target"].items():
        (rec.root / name).write_text(val["bytes"], encoding="ascii")
    upd.update(status="committed", phase="committed")
    transaction._write_journal(rec.root, upd)

    # Commit FULL6 v4 (keep) on top.
    prev_raw = rec.journal_path.read_bytes()
    prev_j = rec.journal()
    hist_dir = rec.root / ".deployments" / "component-runtime-history"
    hist_dir.mkdir(parents=True, exist_ok=True)
    hfile = hist_dir / (prev_j["transaction_id"] + ".json")
    hfile.write_bytes(prev_raw)
    hfile.chmod(0o400)
    rec.journal_path.unlink()

    v4_id = "20261106T120000Z-" + "7" * 32
    prev_m = copy.deepcopy(prev_j["target"]["manifest"])
    v4_m = copy.deepcopy(prev_m)
    v4_m["schema_version"] = 4
    v4_m["deployment_id"] = v4_id
    v4_m["knowledge_database"] = kb_binding
    manifest.write_manifest(rec.root, v4_m)
    db_path = Path(prev_m["database"]["path"])
    db_stat = manifest.verify_database_binding(prev_m["database"])
    db_perms = full_db.permissions(db_path)
    backup_rel = f"data/deployment-backups/terms.{v4_id[:16]}-{int(v4_id[17:], 16)}.{prev_m['database']['sha256']}.db"
    backup_path = rec.root / backup_rel
    backup_path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(db_path, backup_path)
    f6 = {
        "schema_version": 6, "kind": "component-full", "transaction_id": v4_id,
        "action": "update", "status": "committed", "phase": "committed",
        "source": copy.deepcopy(rec.source),
        "predecessor": runtime.predecessor_reference("runtime", prev_j["transaction_id"], prev_raw),
        "selection": [],
        "before": {"manifest": prev_m, "topology": copy.deepcopy(prev_m["components"]),
                   "containers": copy.deepcopy(prev_j["target"]["containers"])},
        "target": {"manifest": v4_m, "containers": copy.deepcopy(prev_j["target"]["containers"])},
        "database": {
            "old": {"binding": prev_m["database"], "stat": db_stat, "permissions": db_perms},
            "candidate": {"path": f".deployments/component-full-candidates/{v4_id}.db",
                          "binding": {**prev_m["database"], "path": str(rec.root / f".deployments/component-full-candidates/{v4_id}.db")},
                          "stat": db_stat, "verification": copy.deepcopy(journal_full._VERIFY)},
            "backup": {"path": backup_rel, "sha256": prev_m["database"]["sha256"], "permissions": db_perms,
                       "stat": manifest.verify_database_binding({**prev_m["database"], "path": str(backup_path)})},
            "stage": {"path": str(db_path.parent / f".component-full-promote-{v4_id}.db"),
                      "sha256": prev_m["database"]["sha256"], "stat": db_stat, "permissions": db_perms},
            "restore": {"path": str(db_path.parent / f".component-full-restore-{v4_id}.db"),
                        "sha256": prev_m["database"]["sha256"], "stat": None, "permissions": db_perms},
            "promoted_stat": db_stat, "restored_stat": None,
        },
        "knowledge": {
            "mode": "keep",
            "old": {"binding": kb_binding, "stat": kb_stat, "permissions": full_db.permissions(kb_path)},
            "candidate": None, "backup": None, "stage": None, "restore": None,
            "promoted_stat": None, "restored_stat": None,
        },
        "api_identity": prev_m["api_identity"],
        "migrations": {"status": "not-applicable", "items": []},
        "pointers": {
            "old": copy.deepcopy(prev_j["pointers"]["target"]),
            "target": {".deploy_commit": copy.deepcopy(prev_j["pointers"]["target"][".deploy_commit"]),
                       ".deploy_current": {"present": True, "bytes": v4_id + "\n"}},
        },
        "manifest": {"deployment_id": v4_id, "path": f".deployments/products/{v4_id}.json",
                     "sha256": hashlib.sha256(manifest._encode(v4_m)).hexdigest()},
    }
    journal_full.validate_journal(f6)
    (rec.root / ".deployments" / admission.COMPONENT_FULL).write_bytes(manifest._encode(f6))
    (rec.root / ".deploy_current").write_text(v4_id + "\n", encoding="ascii")

    # Verify terminal FULL6 record passes terminal verification (including container-side KB probe)!
    class _FakeExec:
        def __init__(self, payload: dict) -> None:
            self.returncode = 0
            self.stdout = json.dumps(payload).encode("ascii")

    bound_probe_calls: list[list[str]] = []

    def _bound_exec(cmd, *a, **kw):
        bound_probe_calls.append(list(cmd))
        return _FakeExec({
            "sha256": kb_binding["sha256"],
            "device": kb_stat["device"],
            "inode": kb_stat["inode"],
            "kb_schema_version": kb_binding["kb_schema_version"],
            "terms_db_revision": kb_binding["terms_db_revision"],
            "source_commit": kb_binding["provenance"]["source_commit"],
        })

    monkeypatch.setattr(operations.subprocess, "run", _bound_exec)
    assert terminal_full.verify_terminal(rec.root, compose_path=COMPOSE) is not None
    assert bound_probe_calls and bound_probe_calls[-1][-1] == "/app/data/knowledge.db"

    # Now prepare a runtime API update on top of the v4/FULL6 record -> MUST emit runtime v6 preserving KB!
    runtime_v6 = _prepare_api_update(rec, monkeypatch)
    assert runtime_v6["schema_version"] == runtime.RUNTIME6_SCHEMA_VERSION
    assert runtime_v6["target"]["manifest"]["schema_version"] == manifest.DUAL_DB_MANIFEST_SCHEMA_VERSION
    assert runtime_v6["target"]["manifest"]["knowledge_database"] == kb_binding
    assert runtime_v6["knowledge_database"] == {"binding": kb_binding, "stat": kb_stat}
    assert runtime_v6["predecessor"]["kind"] == "full"

    # 2. Degraded v4 manifest -> runtime prepare_update refuses unexpected KB file and keeps null when clean!
    import component_prepare as prepare_mod

    root_deg = tmp_path / "degraded"
    root_deg.mkdir()
    rec_d = Deployment(root_deg, monkeypatch, telegram=False)
    raw_d0 = rec_d.containers[OLD_ID]
    raw_d0["Config"]["Env"].append("WUWATERM_API_KNOWLEDGE_DB_PATH=/app/data/knowledge.db")
    raw_d0["Mounts"].append({
        "Type": "bind", "Source": str(rec_d.root), "Destination": "/app/data",
        "RW": False, "Mode": "ro", "Propagation": "rprivate",
    })
    rec_d.environment["wuwaterm-api"] = list(raw_d0["Config"]["Env"])
    adopted_d = rec_d.journal()
    snap_d = manifest.read_recipe_snapshot(
        rec_d.root, adopted_d["target"]["manifest"]["components"]["api"]["recipe"]["sha256"],
    )
    snap_d["mounts"] = sorted(
        [*snap_d["mounts"], {"host": str(rec_d.root), "container": "/app/data", "read_only": True}],
        key=lambda item: item["container"],
    )
    sp_d, sd_d = manifest.write_recipe_snapshot(rec_d.root, snap_d)
    rec_recipe_d = {k: snap_d[k] for k in manifest._RECIPE_FIELDS}
    rec_recipe_d.update(snapshot_path=sp_d, sha256=sd_d)
    adopted_d["target"]["manifest"]["components"]["api"]["recipe"] = rec_recipe_d
    adopted_d["before"]["topology"]["api"]["recipe"] = copy.deepcopy(rec_recipe_d)
    adopted_d["manifest"]["sha256"] = hashlib.sha256(manifest._encode(adopted_d["target"]["manifest"])).hexdigest()
    mpath_d0 = rec_d.root / adopted_d["manifest"]["path"]
    mpath_d0.chmod(0o600)
    mpath_d0.write_bytes(manifest._encode(adopted_d["target"]["manifest"]))
    mpath_d0.chmod(0o400)
    rec_d.journal_path.write_bytes(manifest._encode(adopted_d))

    upd_d = _prepare_api_update(rec_d, monkeypatch)
    transaction.write_initial_journal(rec_d.root, upd_d, predecessor_raw=rec_d.journal_path.read_bytes(), compose_path=COMPOSE)
    raw_d = rec_d.containers.pop(OLD_ID)
    raw_d.update(Id=NEW_ID, Image="sha256:" + "9" * 64)
    raw_d["Config"]["Hostname"] = NEW_ID[:12]
    raw_d["Config"]["Labels"][operations.observe.TRANSACTION_LABEL] = upd_d["transaction_id"]
    rec_d.containers[NEW_ID] = raw_d
    upd_d["target"]["containers"]["api"].update(
        id=NEW_ID, name="wuwaterm-api", running=True, started_at="2026-11-07T00:00:00Z", restart_count=0,
    )
    manifest.write_manifest(rec_d.root, upd_d["target"]["manifest"])
    for name, val in upd_d["pointers"]["target"].items():
        (rec_d.root / name).write_text(val["bytes"], encoding="ascii")
    upd_d.update(status="committed", phase="committed")
    transaction._write_journal(rec_d.root, upd_d)

    prev_raw_d = rec_d.journal_path.read_bytes()
    prev_jd = rec_d.journal()
    hist_d = rec_d.root / ".deployments" / "component-runtime-history"
    hist_d.mkdir(parents=True, exist_ok=True)
    hf = hist_d / (prev_jd["transaction_id"] + ".json")
    hf.write_bytes(prev_raw_d)
    hf.chmod(0o400)
    rec_d.journal_path.unlink()

    v4_deg_id = "20261106T130000Z-" + "8" * 32
    prev_md = copy.deepcopy(prev_jd["target"]["manifest"])
    v4_md = copy.deepcopy(prev_md)
    v4_md["schema_version"] = 4
    v4_md["deployment_id"] = v4_deg_id
    v4_md["knowledge_database"] = None
    manifest.write_manifest(rec_d.root, v4_md)
    db_path_d = Path(prev_md["database"]["path"])
    db_stat_d = manifest.verify_database_binding(prev_md["database"])
    db_perms_d = full_db.permissions(db_path_d)
    backup_rel_d = f"data/deployment-backups/terms.{v4_deg_id[:16]}-{int(v4_deg_id[17:], 16)}.{prev_md['database']['sha256']}.db"
    backup_path_d = rec_d.root / backup_rel_d
    backup_path_d.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(db_path_d, backup_path_d)
    f6_d = copy.deepcopy(f6)
    f6_d.update(
        transaction_id=v4_deg_id,
        source=copy.deepcopy(rec_d.source),
        predecessor=runtime.predecessor_reference("runtime", prev_jd["transaction_id"], prev_raw_d),
        before={"manifest": prev_md, "topology": copy.deepcopy(prev_md["components"]),
                "containers": copy.deepcopy(prev_jd["target"]["containers"])},
        target={"manifest": v4_md, "containers": copy.deepcopy(prev_jd["target"]["containers"])},
        database={
            "old": {"binding": prev_md["database"], "stat": db_stat_d, "permissions": db_perms_d},
            "candidate": {"path": f".deployments/component-full-candidates/{v4_deg_id}.db",
                          "binding": {**prev_md["database"], "path": str(rec_d.root / f".deployments/component-full-candidates/{v4_deg_id}.db")},
                          "stat": db_stat_d, "verification": copy.deepcopy(journal_full._VERIFY)},
            "backup": {"path": backup_rel_d, "sha256": prev_md["database"]["sha256"], "permissions": db_perms_d,
                       "stat": manifest.verify_database_binding({**prev_md["database"], "path": str(backup_path_d)})},
            "stage": {"path": str(db_path_d.parent / f".component-full-promote-{v4_deg_id}.db"),
                      "sha256": prev_md["database"]["sha256"], "stat": db_stat_d, "permissions": db_perms_d},
            "restore": {"path": str(db_path_d.parent / f".component-full-restore-{v4_deg_id}.db"),
                        "sha256": prev_md["database"]["sha256"], "stat": None, "permissions": db_perms_d},
            "promoted_stat": db_stat_d, "restored_stat": None,
        },
        knowledge={"mode": "degrade", "old": None, "candidate": None, "backup": None,
                   "stage": None, "restore": None, "promoted_stat": None, "restored_stat": None},
        api_identity=prev_md["api_identity"],
        pointers={"old": copy.deepcopy(prev_jd["pointers"]["target"]),
                  "target": {".deploy_commit": copy.deepcopy(prev_jd["pointers"]["target"][".deploy_commit"]),
                             ".deploy_current": {"present": True, "bytes": v4_deg_id + "\n"}}},
        manifest={"deployment_id": v4_deg_id, "path": f".deployments/products/{v4_deg_id}.json",
                  "sha256": hashlib.sha256(manifest._encode(v4_md)).hexdigest()},
    )
    journal_full.validate_journal(f6_d)
    (rec_d.root / ".deployments" / admission.COMPONENT_FULL).write_bytes(manifest._encode(f6_d))
    (rec_d.root / ".deploy_current").write_text(v4_deg_id + "\n", encoding="ascii")

    # 2a. With target KB path strictly absent on disk and in container, runtime update succeeds and stays degraded (null).
    monkeypatch.setattr(operations.subprocess, "run", lambda *a, **kw: _FakeExec({"exists": False}))
    runtime_v6_deg = _prepare_api_update(rec_d, monkeypatch)
    assert runtime_v6_deg["schema_version"] == runtime.RUNTIME6_SCHEMA_VERSION
    assert runtime_v6_deg["target"]["manifest"]["schema_version"] == manifest.DUAL_DB_MANIFEST_SCHEMA_VERSION
    assert runtime_v6_deg["target"]["manifest"]["knowledge_database"] is None
    assert runtime_v6_deg["knowledge_database"] is None

    # 2b. If an unexpected KB file appears at WUWATERM_API_KNOWLEDGE_DB_PATH on a degraded host -> REFUSED!
    unexpected_kb = rec_d.root / "knowledge.db"
    _make_kb_for_terms(
        unexpected_kb, db_path_d, source_commit=rec_d.database["provenance"]["source_commit"],
    )
    with pytest.raises(prepare_mod.PrepareError) as exc_info:
        _prepare_api_update(rec_d, monkeypatch)
    chain: list[str] = []
    cur: BaseException | None = exc_info.value
    while cur is not None:
        chain.append(str(cur))
        cur = cur.__cause__
    assert any("degraded deployment unexpectedly has a companion knowledge database" in msg for msg in chain)

    # Once the unexpected KB file is removed, runtime update succeeds again keeping null.
    unexpected_kb.unlink()
    runtime_v6_deg_clean = _prepare_api_update(rec_d, monkeypatch)
    assert runtime_v6_deg_clean["schema_version"] == runtime.RUNTIME6_SCHEMA_VERSION
    assert runtime_v6_deg_clean["target"]["manifest"]["knowledge_database"] is None
    assert runtime_v6_deg_clean["knowledge_database"] is None


def test_untouched_early_recovery_verifies_both_terms_and_knowledge_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, journal = _dual_swap_fixture(tmp_path, monkeypatch, mode="swap")
    live_kb = Path(journal["knowledge"]["old"]["binding"]["path"])

    monkeypatch.setattr(full, "_guard_readers", lambda *a, **kw: {})
    monkeypatch.setattr(operations, "_verify_live_topology", lambda *a, **kw: None)
    monkeypatch.setattr(operations, "_exact_pointers", lambda *a, **kw: None)
    monkeypatch.setattr(operations, "_require_target_manifest_absent", lambda *a, **kw: None)

    # Both DBs untouched -> early untouched recovery verification succeeds.
    full._verify_untouched_recovery(root, journal, compose_path=root / "docker-compose")

    # Mutate live KB permissions -> untouched recovery verification refuses.
    orig_mode = stat.S_IMODE(live_kb.stat().st_mode)
    live_kb.chmod(0o600 if orig_mode != 0o600 else 0o644)
    with pytest.raises(full.FullError):
        full._verify_untouched_recovery(root, journal, compose_path=root / "docker-compose")
    live_kb.chmod(orig_mode)

    # Replace live KB with another file -> untouched recovery verification refuses.
    rogue = live_kb.parent / "rogue-untouched.db"
    shutil.copy2(live_kb, rogue)
    os.replace(rogue, live_kb)
    with pytest.raises(full.FullError):
        full._verify_untouched_recovery(root, journal, compose_path=root / "docker-compose")


def test_swap_backup_stage_and_restore_replay_windows_are_idempotent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Crash right after backup/stage/restore file writes (before journal write) replays safely."""
    root, journal = _dual_swap_fixture(tmp_path, monkeypatch, mode="swap")
    live_terms = Path(journal["database"]["old"]["binding"]["path"])
    live_kb = Path(journal["knowledge"]["old"]["binding"]["path"])
    old_terms_bytes = live_terms.read_bytes()
    old_kb_bytes = live_kb.read_bytes()

    monkeypatch.setattr(full, "_all_readers_stopped", lambda *a, **kw: None)

    # 1. Fail journal write right after KB backup is created, then replay _prepare_backup.
    write_count = 0

    def fail_on_second_write(_r, j):
        nonlocal write_count
        full.validate_journal(copy.deepcopy(j))
        write_count += 1
        if write_count == 2:
            raise OSError(errno.EIO, "crash before kb backup journal commit")

    with monkeypatch.context() as patch:
        patch.setattr(full, "_write_journal", fail_on_second_write)
        with pytest.raises(OSError, match="crash before kb backup journal commit"):
            full._prepare_backup(root, journal)
    # Replaying _prepare_backup with backup.stat still None reuses the existing verified backup!
    journal["knowledge"]["backup"]["stat"] = None
    monkeypatch.setattr(full, "_write_journal", lambda _r, j: full.validate_journal(copy.deepcopy(j)))
    full._prepare_backup(root, journal)
    assert journal["knowledge"]["backup"]["stat"] is not None

    # 2. Fail journal write right after KB stage is created, then replay _prepare_stage.
    stage_writes = 0

    def fail_on_stage_write(_r, j):
        nonlocal stage_writes
        full.validate_journal(copy.deepcopy(j))
        stage_writes += 1
        if stage_writes == 2:
            raise OSError(errno.EIO, "crash before kb stage journal commit")

    with monkeypatch.context() as patch:
        patch.setattr(full, "_write_journal", fail_on_stage_write)
        with pytest.raises(OSError, match="crash before kb stage journal commit"):
            full._prepare_stage(root, journal, compose_path=root / "docker-compose")
    journal["knowledge"]["stage"]["stat"] = None
    full._prepare_stage(root, journal, compose_path=root / "docker-compose")
    assert journal["knowledge"]["stage"]["stat"] is not None

    # 3. Promote both, then crash before recording restored_stat during restore, then replay.
    full._promote_database(root, journal, compose_path=root / "docker-compose")
    restore_writes = 0

    def fail_on_kb_restored_write(_r, j):
        nonlocal restore_writes
        full.validate_journal(copy.deepcopy(j))
        restore_writes += 1
        if restore_writes == 4:
            raise OSError(errno.EIO, "crash before kb restored_stat journal commit")

    with monkeypatch.context() as patch:
        patch.setattr(full, "_write_journal", fail_on_kb_restored_write)
        with pytest.raises(OSError, match="crash before kb restored_stat journal commit"):
            full._restore_database(root, journal, compose_path=root / "docker-compose")
    assert live_terms.read_bytes() == old_terms_bytes
    assert live_kb.read_bytes() == old_kb_bytes
    journal["knowledge"]["restored_stat"] = None
    full._restore_database(root, journal, compose_path=root / "docker-compose")
    assert journal["knowledge"]["restored_stat"] is not None


def test_full6_terminal_verify_health_and_retirement_run_container_kb_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """FULL6 terminal verify, health, and retirement all execute the container-side KB probe."""
    from test_component_refresh import COMPOSE, NEW_ID, OLD_ID, Deployment, _prepare_api_update

    class FakeProc:
        def __init__(self, payload: dict, rc: int = 0) -> None:
            self.returncode = rc
            self.stdout = json.dumps(payload).encode("ascii")

    # 1. Bound FULL6 (single-file bind mount) with retained old API container:
    #    verify_terminal, terminal_health, and retire_committed all enforce container KB view.
    root_b = tmp_path / "full6-bound"
    root_b.mkdir()
    rec = Deployment(root_b, monkeypatch, telegram=False)
    kb_path = rec.root / "knowledge.db"
    kb_binding, kb_stat = _make_kb_for_terms(
        kb_path, rec.root / "terms.db", source_commit=rec.database["provenance"]["source_commit"],
    )
    raw_old = rec.containers[OLD_ID]
    raw_old["Config"]["Env"].append("WUWATERM_API_KNOWLEDGE_DB_PATH=/app/data/knowledge.db")
    raw_old["Mounts"].append({
        "Type": "bind", "Source": str(kb_path), "Destination": "/app/data/knowledge.db",
        "RW": False, "Mode": "ro", "Propagation": "rprivate",
    })
    rec.environment["wuwaterm-api"] = list(raw_old["Config"]["Env"])
    adopted = rec.journal()
    snap = manifest.read_recipe_snapshot(
        rec.root, adopted["target"]["manifest"]["components"]["api"]["recipe"]["sha256"],
    )
    snap["mounts"] = sorted(
        [*snap["mounts"], {"host": str(kb_path), "container": "/app/data/knowledge.db", "read_only": True}],
        key=lambda item: item["container"],
    )
    sp, sd = manifest.write_recipe_snapshot(rec.root, snap)
    rec_recipe = {k: snap[k] for k in manifest._RECIPE_FIELDS}
    rec_recipe.update(snapshot_path=sp, sha256=sd)
    adopted["target"]["manifest"]["components"]["api"]["recipe"] = rec_recipe
    adopted["before"]["topology"]["api"]["recipe"] = copy.deepcopy(rec_recipe)
    adopted["manifest"]["sha256"] = hashlib.sha256(manifest._encode(adopted["target"]["manifest"])).hexdigest()
    mpath = rec.root / adopted["manifest"]["path"]
    mpath.chmod(0o600)
    mpath.write_bytes(manifest._encode(adopted["target"]["manifest"]))
    mpath.chmod(0o400)
    rec.journal_path.write_bytes(manifest._encode(adopted))

    upd = _prepare_api_update(rec, monkeypatch)
    prev_raw = rec.journal_path.read_bytes()
    prev_j = rec.journal()
    hist_dir = rec.root / ".deployments" / "component-runtime-history"
    hist_dir.mkdir(parents=True, exist_ok=True)
    hf = hist_dir / (prev_j["transaction_id"] + ".json")
    hf.write_bytes(prev_raw)
    hf.chmod(0o400)
    rec.journal_path.unlink()

    v4_id = upd["transaction_id"]
    prev_m = copy.deepcopy(prev_j["target"]["manifest"])
    v4_m = copy.deepcopy(upd["target"]["manifest"])
    v4_m["schema_version"] = 4
    v4_m["deployment_id"] = v4_id
    v4_m["knowledge_database"] = kb_binding
    manifest.write_manifest(rec.root, v4_m)

    # Create target API (running) + retained old API (stopped) for retirement testing.
    retained_name = operations._retained_name({"transaction_id": v4_id}, "api")
    old_raw = rec.containers[OLD_ID]
    new_raw = copy.deepcopy(old_raw)
    new_raw.update(Id=NEW_ID, Image="sha256:" + "9" * 64, Name="/wuwaterm-api")
    new_raw["Config"]["Hostname"] = NEW_ID[:12]
    new_raw["Config"]["Labels"][operations.observe.TRANSACTION_LABEL] = v4_id
    old_raw["Name"] = "/" + retained_name
    old_raw["State"]["Running"] = False
    rec.containers[NEW_ID] = new_raw

    db_path = Path(prev_m["database"]["path"])
    db_stat = manifest.verify_database_binding(prev_m["database"])
    db_perms = full_db.permissions(db_path)
    backup_rel = f"data/deployment-backups/terms.{v4_id[:16]}-{int(v4_id[17:], 16)}.{prev_m['database']['sha256']}.db"
    backup_path = rec.root / backup_rel
    backup_path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(db_path, backup_path)

    target_containers = copy.deepcopy(prev_j["target"]["containers"])
    target_containers["api"].update(
        id=NEW_ID, image_id="sha256:" + "9" * 64, name="wuwaterm-api",
        running=True, started_at="2026-11-07T00:00:00Z", restart_count=0,
        transaction_label=v4_id,
    )
    f6 = {
        "schema_version": 6, "kind": "component-full", "transaction_id": v4_id,
        "action": "update", "status": "committed", "phase": "committed",
        "source": copy.deepcopy(rec.source),
        "predecessor": runtime.predecessor_reference("runtime", prev_j["transaction_id"], prev_raw),
        "selection": ["api"],
        "before": {"manifest": prev_m, "topology": copy.deepcopy(prev_m["components"]),
                   "containers": copy.deepcopy(prev_j["target"]["containers"])},
        "target": {"manifest": v4_m, "containers": target_containers},
        "database": {
            "old": {"binding": prev_m["database"], "stat": db_stat, "permissions": db_perms},
            "candidate": {"path": f".deployments/component-full-candidates/{v4_id}.db",
                          "binding": {**prev_m["database"], "path": str(rec.root / f".deployments/component-full-candidates/{v4_id}.db")},
                          "stat": db_stat, "verification": copy.deepcopy(journal_full._VERIFY)},
            "backup": {"path": backup_rel, "sha256": prev_m["database"]["sha256"], "permissions": db_perms,
                       "stat": manifest.verify_database_binding({**prev_m["database"], "path": str(backup_path)})},
            "stage": {"path": str(db_path.parent / f".component-full-promote-{v4_id}.db"),
                      "sha256": prev_m["database"]["sha256"], "stat": db_stat, "permissions": db_perms},
            "restore": {"path": str(db_path.parent / f".component-full-restore-{v4_id}.db"),
                        "sha256": prev_m["database"]["sha256"], "stat": None, "permissions": db_perms},
            "promoted_stat": db_stat, "restored_stat": None,
        },
        "knowledge": {
            "mode": "keep",
            "old": {"binding": kb_binding, "stat": kb_stat, "permissions": full_db.permissions(kb_path)},
            "candidate": None, "backup": None, "stage": None, "restore": None,
            "promoted_stat": None, "restored_stat": None,
        },
        "api_identity": prev_m["api_identity"],
        "migrations": {"status": "not-applicable", "items": []},
        "pointers": {
            "old": copy.deepcopy(prev_j["pointers"]["target"]),
            "target": {".deploy_commit": copy.deepcopy(prev_j["pointers"]["target"][".deploy_commit"]),
                       ".deploy_current": {"present": True, "bytes": v4_id + "\n"}},
        },
        "manifest": {"deployment_id": v4_id, "path": f".deployments/products/{v4_id}.json",
                     "sha256": hashlib.sha256(manifest._encode(v4_m)).hexdigest()},
    }
    journal_full.validate_journal(f6)
    (rec.root / ".deployments" / admission.COMPONENT_FULL).write_bytes(manifest._encode(f6))
    (rec.root / ".deploy_current").write_text(v4_id + "\n", encoding="ascii")

    good_kb_payload = {
        "sha256": kb_binding["sha256"],
        "device": kb_stat["device"],
        "inode": kb_stat["inode"],
        "kb_schema_version": kb_binding["kb_schema_version"],
        "terms_db_revision": kb_binding["terms_db_revision"],
        "source_commit": kb_binding["provenance"]["source_commit"],
    }
    monkeypatch.setattr(operations, "_ready", lambda _cid: None)

    # Stale inode in container -> verify_terminal, terminal_health, and retire_committed ALL refuse!
    monkeypatch.setattr(
        operations.subprocess, "run",
        lambda *a, **kw: FakeProc({**good_kb_payload, "inode": kb_stat["inode"] + 7}),
    )
    with pytest.raises(terminal_full.FullError):
        terminal_full.verify_terminal(rec.root, compose_path=COMPOSE)
    with pytest.raises(operations.TransactionError, match="different knowledge database"):
        terminal_full.terminal_health(rec.root, f6)
    with pytest.raises(terminal_full.FullError):
        terminal_full.retire_committed(rec.root, f6, compose_path=COMPOSE)
    assert OLD_ID in rec.containers

    # Matching container KB probe -> verify_terminal, terminal_health, and retire_committed ALL pass!
    probe_calls: list[list[str]] = []

    def _good_probe(cmd, *a, **kw):
        probe_calls.append(list(cmd))
        return FakeProc(good_kb_payload)

    monkeypatch.setattr(operations.subprocess, "run", _good_probe)

    def _fake_delete_docker(method: str, path: str, body=None, *, accepted=(200,)):
        assert method == "DELETE" and path.startswith("/containers/")
        cid = path.split("/containers/", 1)[1].split("?", 1)[0]
        rec.containers.pop(cid, None)
        return None

    monkeypatch.setattr(operations, "_docker", _fake_delete_docker)
    monkeypatch.setattr(operations, "_container_present", lambda cid: cid in rec.containers)
    assert terminal_full.verify_terminal(rec.root, compose_path=COMPOSE) is not None
    assert terminal_full.terminal_health(rec.root, f6)["api"] == "ready"
    assert terminal_full.retire_committed(rec.root, f6, compose_path=COMPOSE) is True
    assert OLD_ID not in rec.containers
    assert len(probe_calls) >= 4

    # 2. Degraded FULL6 (mode="degrade", old=None): container still seeing a file -> refused!
    root_d = tmp_path / "full6-degraded"
    root_d.mkdir()
    rec_d = Deployment(root_d, monkeypatch, telegram=False)
    raw_d = rec_d.containers[OLD_ID]
    raw_d["Config"]["Env"].append("WUWATERM_API_KNOWLEDGE_DB_PATH=/app/data/knowledge.db")
    raw_d["Mounts"].append({
        "Type": "bind", "Source": str(rec_d.root), "Destination": "/app/data",
        "RW": False, "Mode": "ro", "Propagation": "rprivate",
    })
    rec_d.environment["wuwaterm-api"] = list(raw_d["Config"]["Env"])
    adopted_d = rec_d.journal()
    snap_d = manifest.read_recipe_snapshot(
        rec_d.root, adopted_d["target"]["manifest"]["components"]["api"]["recipe"]["sha256"],
    )
    snap_d["mounts"] = sorted(
        [*snap_d["mounts"], {"host": str(rec_d.root), "container": "/app/data", "read_only": True}],
        key=lambda item: item["container"],
    )
    sp_d, sd_d = manifest.write_recipe_snapshot(rec_d.root, snap_d)
    rec_recipe_d = {k: snap_d[k] for k in manifest._RECIPE_FIELDS}
    rec_recipe_d.update(snapshot_path=sp_d, sha256=sd_d)
    adopted_d["target"]["manifest"]["components"]["api"]["recipe"] = rec_recipe_d
    adopted_d["before"]["topology"]["api"]["recipe"] = copy.deepcopy(rec_recipe_d)
    adopted_d["manifest"]["sha256"] = hashlib.sha256(manifest._encode(adopted_d["target"]["manifest"])).hexdigest()
    mpath_d = rec_d.root / adopted_d["manifest"]["path"]
    mpath_d.chmod(0o600)
    mpath_d.write_bytes(manifest._encode(adopted_d["target"]["manifest"]))
    mpath_d.chmod(0o400)
    rec_d.journal_path.write_bytes(manifest._encode(adopted_d))

    upd_d = _prepare_api_update(rec_d, monkeypatch)
    transaction.write_initial_journal(
        rec_d.root, upd_d, predecessor_raw=rec_d.journal_path.read_bytes(), compose_path=COMPOSE,
    )
    raw_d2 = rec_d.containers.pop(OLD_ID)
    raw_d2.update(Id=NEW_ID, Image="sha256:" + "9" * 64)
    raw_d2["Config"]["Hostname"] = NEW_ID[:12]
    raw_d2["Config"]["Labels"][operations.observe.TRANSACTION_LABEL] = upd_d["transaction_id"]
    rec_d.containers[NEW_ID] = raw_d2
    upd_d["target"]["containers"]["api"].update(
        id=NEW_ID, name="wuwaterm-api", running=True, started_at="2026-11-07T00:00:00Z", restart_count=0,
    )
    manifest.write_manifest(rec_d.root, upd_d["target"]["manifest"])
    for name, val in upd_d["pointers"]["target"].items():
        (rec_d.root / name).write_text(val["bytes"], encoding="ascii")
    upd_d.update(status="committed", phase="committed")
    transaction._write_journal(rec_d.root, upd_d)

    prev_raw_d = rec_d.journal_path.read_bytes()
    prev_jd = rec_d.journal()
    hist_d = rec_d.root / ".deployments" / "component-runtime-history"
    hist_d.mkdir(parents=True, exist_ok=True)
    hfd = hist_d / (prev_jd["transaction_id"] + ".json")
    hfd.write_bytes(prev_raw_d)
    hfd.chmod(0o400)
    rec_d.journal_path.unlink()

    v4_deg_id = "20261106T140000Z-" + "9" * 32
    prev_md = copy.deepcopy(prev_jd["target"]["manifest"])
    v4_md = copy.deepcopy(prev_md)
    v4_md["schema_version"] = 4
    v4_md["deployment_id"] = v4_deg_id
    v4_md["knowledge_database"] = None
    manifest.write_manifest(rec_d.root, v4_md)
    db_path_d = Path(prev_md["database"]["path"])
    db_stat_d = manifest.verify_database_binding(prev_md["database"])
    db_perms_d = full_db.permissions(db_path_d)
    backup_rel_d = f"data/deployment-backups/terms.{v4_deg_id[:16]}-{int(v4_deg_id[17:], 16)}.{prev_md['database']['sha256']}.db"
    backup_path_d = rec_d.root / backup_rel_d
    backup_path_d.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(db_path_d, backup_path_d)
    f6_deg = copy.deepcopy(f6)
    f6_deg.update(
        transaction_id=v4_deg_id,
        source=copy.deepcopy(rec_d.source),
        predecessor=runtime.predecessor_reference("runtime", prev_jd["transaction_id"], prev_raw_d),
        selection=[],
        before={"manifest": prev_md, "topology": copy.deepcopy(prev_md["components"]),
                "containers": copy.deepcopy(prev_jd["target"]["containers"])},
        target={"manifest": v4_md, "containers": copy.deepcopy(prev_jd["target"]["containers"])},
        database={
            "old": {"binding": prev_md["database"], "stat": db_stat_d, "permissions": db_perms_d},
            "candidate": {"path": f".deployments/component-full-candidates/{v4_deg_id}.db",
                          "binding": {**prev_md["database"], "path": str(rec_d.root / f".deployments/component-full-candidates/{v4_deg_id}.db")},
                          "stat": db_stat_d, "verification": copy.deepcopy(journal_full._VERIFY)},
            "backup": {"path": backup_rel_d, "sha256": prev_md["database"]["sha256"], "permissions": db_perms_d,
                       "stat": manifest.verify_database_binding({**prev_md["database"], "path": str(backup_path_d)})},
            "stage": {"path": str(db_path_d.parent / f".component-full-promote-{v4_deg_id}.db"),
                      "sha256": prev_md["database"]["sha256"], "stat": db_stat_d, "permissions": db_perms_d},
            "restore": {"path": str(db_path_d.parent / f".component-full-restore-{v4_deg_id}.db"),
                        "sha256": prev_md["database"]["sha256"], "stat": None, "permissions": db_perms_d},
            "promoted_stat": db_stat_d, "restored_stat": None,
        },
        knowledge={"mode": "degrade", "old": None, "candidate": None, "backup": None,
                   "stage": None, "restore": None, "promoted_stat": None, "restored_stat": None},
        api_identity=prev_md["api_identity"],
        pointers={"old": copy.deepcopy(prev_jd["pointers"]["target"]),
                  "target": {".deploy_commit": copy.deepcopy(prev_jd["pointers"]["target"][".deploy_commit"]),
                             ".deploy_current": {"present": True, "bytes": v4_deg_id + "\n"}}},
        manifest={"deployment_id": v4_deg_id, "path": f".deployments/products/{v4_deg_id}.json",
                  "sha256": hashlib.sha256(manifest._encode(v4_md)).hexdigest()},
    )
    journal_full.validate_journal(f6_deg)
    (rec_d.root / ".deployments" / admission.COMPONENT_FULL).write_bytes(manifest._encode(f6_deg))
    (rec_d.root / ".deploy_current").write_text(v4_deg_id + "\n", encoding="ascii")

    # Host file absent, container still reports exists=True -> both verify_terminal & terminal_health REFUSE!
    monkeypatch.setattr(operations.subprocess, "run", lambda *a, **kw: FakeProc({"exists": True}))
    with pytest.raises(terminal_full.FullError):
        terminal_full.verify_terminal(rec_d.root, compose_path=COMPOSE)
    with pytest.raises(operations.TransactionError, match="still observes a removed knowledge database"):
        terminal_full.terminal_health(rec_d.root, f6_deg)

    # Host file absent AND container reports exists=False -> both PASS!
    monkeypatch.setattr(operations.subprocess, "run", lambda *a, **kw: FakeProc({"exists": False}))
    assert terminal_full.verify_terminal(rec_d.root, compose_path=COMPOSE) is not None
    assert terminal_full.terminal_health(rec_d.root, f6_deg)["api"] == "ready"


def test_runtime_v6_telegram_only_update_and_recovery_probe_running_api_kb(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Telegram-only runtime v6 _other_api / _recover_telegram enforce running API container KB probe."""
    data = tmp_path / "data"
    data.mkdir()
    terms = data / "terms.db"
    kb = data / "knowledge.db"
    terms_binding = _make_terms_with_entry(terms, term_zh="电报独更术语")
    terms_stat = manifest.verify_database_binding(terms_binding)
    kb_binding, kb_stat = _make_kb_for_terms(kb, terms)

    class FakeProc:
        def __init__(self, payload: dict, rc: int = 0) -> None:
            self.returncode = rc
            self.stdout = json.dumps(payload).encode("ascii")

    api_id = "a" * 64
    tg_id = "b" * 64
    api_container = {
        "id": api_id,
        "image_id": "sha256:" + "1" * 64,
        "project": "wuwaterm",
        "service": "wuwaterm-api",
        "name": "wuwaterm-api",
        "running": True,
        "started_at": "2026-11-07T00:00:00Z",
        "restart_count": 0,
        "transaction_label": None,
    }
    api_snap = {
        "project": "wuwaterm",
        "service": "wuwaterm-api",
        "mounts": [{"host": str(data), "container": "/app/data", "read_only": True}],
        "working_dir": "/app",
    }
    api_obs = {
        "container": dict(api_container),
        "recipe": {
            "mounts": [{"host": str(data), "container": "/app/data", "read_only": True}],
            "working_dir": "/app",
        },
        "path_settings": {
            "WUWATERM_DB_PATH": "/app/data/terms.db",
            "WUWATERM_API_STATE_DIR": None,
            "WUWATERM_API_DEVICE_DB_PATH": None,
        },
    }
    good_kb_payload = {
        "sha256": kb_binding["sha256"],
        "device": kb_stat["device"],
        "inode": kb_stat["inode"],
        "kb_schema_version": kb_binding["kb_schema_version"],
        "terms_db_revision": kb_binding["terms_db_revision"],
        "source_commit": kb_binding["provenance"]["source_commit"],
    }

    journal_bound = {
        "schema_version": runtime.RUNTIME6_SCHEMA_VERSION,
        "kind": "component-runtime",
        "transaction_id": "20261107T000000Z-" + "c" * 32,
        "status": "rolled_back",
        "phase": "rolled-back",
        "selection": ["telegram"],
        "before": {
            "topology": {"api": {"recipe": {"sha256": "0" * 64}}, "telegram": {"recipe": {"sha256": "1" * 64}}},
            "containers": {
                "api": dict(api_container),
                "telegram": {"id": tg_id, "name": "wuwaterm-telegram", "running": True},
            },
        },
        "target": {"containers": {"api": dict(api_container), "telegram": {"id": None}}},
        "database": {"binding": terms_binding, "stat": terms_stat},
        "knowledge_database": {"binding": kb_binding, "stat": kb_stat},
        "api_identity": None,
    }

    monkeypatch.setattr(operations, "_snapshot", lambda _r, _c: api_snap)
    monkeypatch.setattr(operations, "_inventory", lambda _p, _s: [{"Id": api_id}])
    monkeypatch.setattr(operations, "_observed", lambda _cid, _s, _k: api_obs)
    monkeypatch.setattr(operations, "_recipe_matches", lambda _o, _s: None)
    monkeypatch.setattr(
        operations.observe, "_inspect",
        lambda _cid: {"Config": {"Env": ["WUWATERM_API_KNOWLEDGE_DB_PATH=/app/data/knowledge.db"]}},
    )

    # 1. Bound runtime v6 Telegram-only _other_api:
    #    passes when container view matches; refuses when container sees stale inode or wrong revision.
    probe_calls: list[list[str]] = []

    def _bound_probe(cmd, *a, **kw):
        probe_calls.append(list(cmd))
        return FakeProc(good_kb_payload)

    monkeypatch.setattr(operations.subprocess, "run", _bound_probe)
    operations._other_api(tmp_path, journal_bound, b"\x00" * 32)
    assert len(probe_calls) == 1 and probe_calls[0][2] == api_id

    monkeypatch.setattr(
        operations.subprocess, "run",
        lambda *a, **kw: FakeProc({**good_kb_payload, "inode": kb_stat["inode"] + 5}),
    )
    with pytest.raises(operations.TransactionError, match="different knowledge database"):
        operations._other_api(tmp_path, journal_bound, b"\x00" * 32)

    # 2. Degraded runtime v6 Telegram-only _other_api:
    #    refuses unexpected host KB file AND refuses container-visible KB file; passes when both absent.
    journal_deg = copy.deepcopy(journal_bound)
    journal_deg["knowledge_database"] = None
    with pytest.raises(operations.TransactionError, match="degraded deployment unexpectedly has a companion knowledge database"):
        operations._other_api(tmp_path, journal_deg, b"\x00" * 32)

    kb.unlink()
    monkeypatch.setattr(operations.subprocess, "run", lambda *a, **kw: FakeProc({"exists": True}))
    with pytest.raises(operations.TransactionError, match="still observes a removed knowledge database"):
        operations._other_api(tmp_path, journal_deg, b"\x00" * 32)

    monkeypatch.setattr(operations.subprocess, "run", lambda *a, **kw: FakeProc({"exists": False}))
    operations._other_api(tmp_path, journal_deg, b"\x00" * 32)

    # 3. _recover_telegram() calls _actual_telegram() -> _other_api(), enforcing container KB probe on recovery!
    tg_old = {"container": {"id": tg_id, "name": "wuwaterm-telegram", "running": True}}
    monkeypatch.setattr(transaction, "_check_pointers", lambda *a, **kw: None)

    def _actual_tg_calling_other_api(root, journal, compose_path, *, initial=False):
        operations._other_api(root, journal, b"\x00" * 32)
        return tg_old, None

    monkeypatch.setattr(transaction, "_actual_telegram", _actual_tg_calling_other_api)
    # Degraded recovery passes when container sees absent KB:
    monkeypatch.setattr(operations.subprocess, "run", lambda *a, **kw: FakeProc({"exists": False}))
    res = transaction._recover_telegram(tmp_path, journal_deg, tmp_path / "docker-compose")
    assert res["status"] == "rolled_back" and res["already_restored"] is True

    # Degraded recovery refuses when container still sees unexpected KB:
    monkeypatch.setattr(operations.subprocess, "run", lambda *a, **kw: FakeProc({"exists": True}))
    with pytest.raises(operations.TransactionError, match="still observes a removed knowledge database"):
        transaction._recover_telegram(tmp_path, journal_deg, tmp_path / "docker-compose")
