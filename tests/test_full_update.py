"""End-to-end tests for the unified ``terms.db`` + companion ``knowledge.db`` lifecycle.

Covers:
1. ``wuwaterm.cli build-kb`` + ``scripts/verify_knowledge_db.py`` real build & check;
2. ``scripts/full_update.py resolve-kb`` path resolution and fail-closed confinement;
3. Unified ``deploy/vps-update.sh`` promotion of ``terms.db`` + ``knowledge.db``
   bound to the same ``terms_db_revision``, including manifest recording;
4. Pre-stop fail-closed rejection when candidate ``knowledge.db`` mismatches
   candidate ``terms.db`` revision;
5. Post-promotion failure rolling back BOTH ``terms.db`` and ``knowledge.db``
   (including cleaning up a newly introduced ``knowledge.db`` when none existed);
6. ``--recover-full`` interruption recovery for paired ``terms.db`` + ``knowledge.db``
   transactions and backward compatibility with legacy single-DB journals/flows;
7. Backup retention pruning companion ``knowledge.<id>.<sha>.db`` snapshots.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from _deploy_harness import (
    ALT_COMMIT,
    ALT_IMAGE as ALT_RUNTIME_IMAGE_ID,
    API_ROLLBACK_REF,
    FULL_JOURNAL as JOURNAL_RELPATH,
    NEW_COMMIT,
    NEW_IMAGE,
    OLD_COMMIT,
    OLD_IMAGE,
    REPO as ROOT,
    TXN,
    make_checkout,
    run_deployment as _run_vps_update,
    run_locked_script,
    run_script,
    surface as _surface,
    terms_hash,
)
from scripts import full_update
from scripts.deployment_manifest import (
    ManifestError,
    build_manifest,
    publish_commit_pointer,
    verify_manifest,
    write_manifest,
)
from scripts.verify_knowledge_db import main as verify_kb_main
from scripts.verify_knowledge_db import verify_knowledge_database
from test_full_deploy_recovery import _journal, _plant
from test_knowledge_base import _build_synthetic_wutheringdata, _provenance
from wuwaterm.cli import main as cli_main
from wuwaterm.knowledge_builder import build_knowledge_database
from wuwaterm.knowledge_db import compute_terms_db_revision


def _build_matching_kb(
    data_dir: Path, kb_path: Path, terms_db_path: Path
) -> tuple[str, str]:
    build_knowledge_database(
        data_dir,
        kb_path,
        terms_db_path=terms_db_path,
        source_provenance=_provenance(),
    )
    kb_sha = hashlib.sha256(kb_path.read_bytes()).hexdigest()
    rev = compute_terms_db_revision(terms_db_path)
    return kb_sha, rev


def _augment_harness_with_kb(
    tmp_path: Path,
    *,
    enable_in_env: bool = True,
    seed_old_kb: bool = True,
    env_kb_value: str = "/app/data/knowledge.db",
    mismatch_candidate_kb: bool = False,
) -> dict[str, object]:
    root, env, old_db_hash, new_db_hash = make_checkout(tmp_path)

    synth_data = _build_synthetic_wutheringdata(tmp_path / "synth-wutheringdata")
    old_terms = root / "data" / "terms.db"
    new_terms = root / "data" / "candidate-seed.db"

    old_kb_hash: str | None = None
    old_rev = compute_terms_db_revision(old_terms)
    new_rev = compute_terms_db_revision(new_terms)
    assert old_rev != new_rev

    # Always prebuild the old and new companion KB seeds from the same synthetic data
    old_kb_seed = root / "data" / "old-kb-seed.db"
    old_kb_seed_hash, _ = _build_matching_kb(synth_data, old_kb_seed, old_terms)

    new_kb_seed = root / "data" / "candidate-kb-seed.db"
    target_terms_for_candidate_kb = old_terms if mismatch_candidate_kb else new_terms
    new_kb_hash, _ = _build_matching_kb(
        synth_data, new_kb_seed, target_terms_for_candidate_kb
    )

    kb_rel = (
        "data/" + env_kb_value[len("/app/data/") :]
        if env_kb_value.startswith("/app/data/")
        else env_kb_value
    )
    live_kb = root / kb_rel
    if seed_old_kb:
        live_kb.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(old_kb_seed, live_kb)
        old_kb_hash = old_kb_seed_hash

    if enable_in_env:
        env_file = root / ".env"
        env_text = env_file.read_text(encoding="utf-8")
        env_file.write_text(
            env_text + f"WUWATERM_API_KNOWLEDGE_DB_PATH={env_kb_value}\n",
            encoding="utf-8",
        )
        env_file.chmod(0o600)

    return {
        "root": root,
        "env": env,
        "old_db_hash": old_db_hash,
        "new_db_hash": new_db_hash,
        "old_kb_hash": old_kb_hash,
        "new_kb_hash": new_kb_hash,
        "old_rev": old_rev,
        "new_rev": new_rev,
        "kb_rel": kb_rel,
        "live_kb": live_kb,
        "synth_data": synth_data,
    }


def test_cli_build_kb_and_verify_knowledge_db_end_to_end(
    tmp_path: Path, monkeypatch, capsys
):
    from wuwaterm.constants import get_source_profile
    from wuwaterm.db import create_database
    from wuwaterm.models import TermRecord

    data_dir = _build_synthetic_wutheringdata(tmp_path / "wutheringdata")
    terms_db = tmp_path / "terms.db"
    kb_db = tmp_path / "knowledge.db"
    profile = get_source_profile("arikatsu")
    create_database(
        terms_db,
        [
            TermRecord(
                category="resonator",
                source_file="roleinfo.json",
                source_id="1603",
                text_key="RoleInfo_1603_Name",
                zh="椿",
                en="Camellya",
            )
        ],
        source_profile=profile,
        source_provenance=_provenance(),
    )

    monkeypatch.setattr(
        "wuwaterm.knowledge_builder.inspect_data_source",
        lambda _root, _profile: _provenance(),
    )

    rc = cli_main(
        [
            "build-kb",
            "--data-dir",
            str(data_dir),
            "--db",
            str(kb_db),
            "--terms-db",
            str(terms_db),
            "--profile",
            "arikatsu",
            "--atomic",
        ]
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "built " in out and "entities" in out and str(kb_db) in out

    verify_rc = verify_kb_main([str(kb_db), "--terms-db", str(terms_db)])
    assert verify_rc == 0
    verify_out = capsys.readouterr().out
    expected_rev = compute_terms_db_revision(terms_db)
    assert f"terms_db_revision\t{expected_rev}" in verify_out


def test_resolve_kb_path_env_existing_file_and_confinement(tmp_path: Path):
    root = tmp_path / "deploy"
    (root / "data").mkdir(parents=True)
    env_file = root / ".env"
    env_file.write_text("#WUWATERM_API_KNOWLEDGE_DB_PATH=/app/data/knowledge.db\n")

    assert full_update.resolve_knowledge_db_relpath(root) is None

    # Existing data/knowledge.db activates companion lifecycle even without .env knob.
    (root / "data" / "knowledge.db").write_bytes(b"kb")
    assert full_update.resolve_knowledge_db_relpath(root) == "data/knowledge.db"
    (root / "data" / "knowledge.db").unlink()

    # Configured /app/data/... path activates companion lifecycle before file exists.
    env_file.write_text("WUWATERM_API_KNOWLEDGE_DB_PATH=/app/data/kb/custom.db\n")
    assert full_update.resolve_knowledge_db_relpath(root) == "data/kb/custom.db"

    # Quoted value and export prefix are handled without shell execution.
    env_file.write_text('export WUWATERM_API_KNOWLEDGE_DB_PATH="/app/data/knowledge.db"\n')
    assert full_update.resolve_knowledge_db_relpath(root) == "data/knowledge.db"

    # Unquoted value with Docker Compose-style trailing inline comment is stripped.
    env_file.write_text("WUWATERM_API_KNOWLEDGE_DB_PATH=/app/data/knowledge.db # companion kb\n")
    assert full_update.resolve_knowledge_db_relpath(root) == "data/knowledge.db"

    # Explicit empty assignment disables companion management even if data/knowledge.db exists.
    (root / "data" / "knowledge.db").write_bytes(b"kb")
    env_file.write_text("WUWATERM_API_KNOWLEDGE_DB_PATH=\n")
    assert full_update.resolve_knowledge_db_relpath(root) is None
    env_file.write_text("WUWATERM_API_KNOWLEDGE_DB_PATH= # explicitly disabled\n")
    assert full_update.resolve_knowledge_db_relpath(root) is None
    (root / "data" / "knowledge.db").unlink()

    # Paths outside /app/data/, pointing to terms.db, or escaping via .. are refused.
    for bad in (
        "/tmp/knowledge.db",
        "/app/data/terms.db",
        "/app/data/../state/knowledge.db",
        "/app/data/candidates/knowledge.db",
        "/app/data/deployment-backups/knowledge.db",
    ):
        env_file.write_text(f"WUWATERM_API_KNOWLEDGE_DB_PATH={bad}\n")
        with pytest.raises(full_update.FullUpdateError, match="invalid_kb_path"):
            full_update.resolve_knowledge_db_relpath(root)

    # Symlinked data/knowledge.db is refused fail-closed.
    env_file.write_text("")
    outside = tmp_path / "outside.db"
    outside.write_bytes(b"outside")
    (root / "data" / "knowledge.db").symlink_to(outside)
    with pytest.raises(full_update.FullUpdateError, match="invalid_kb_path"):
        full_update.resolve_knowledge_db_relpath(root)


def test_vps_update_unified_promote_updates_terms_and_kb_and_records_manifest(
    tmp_path: Path,
):
    ctx = _augment_harness_with_kb(tmp_path, enable_in_env=True, seed_old_kb=True)
    root: Path = ctx["root"]  # type: ignore[assignment]
    env: dict[str, str] = ctx["env"]  # type: ignore[assignment]
    live_kb: Path = ctx["live_kb"]  # type: ignore[assignment]

    result = _run_vps_update(root, env)

    assert result.returncode == 0, result.stdout + result.stderr
    assert hashlib.sha256((root / "data" / "terms.db").read_bytes()).hexdigest() == ctx["new_db_hash"]
    assert hashlib.sha256(live_kb.read_bytes()).hexdigest() == ctx["new_kb_hash"]
    assert (root / ".deploy_commit").read_text(encoding="ascii") == f"{NEW_COMMIT}\n"
    assert not (root / JOURNAL_RELPATH).exists()
    assert f"deployment knowledge database sha256: {ctx['new_kb_hash']}" in result.stdout

    counts, meta = verify_knowledge_database(live_kb, terms_db_path=root / "data" / "terms.db")
    assert counts and meta["terms_db_revision"] == ctx["new_rev"]

    docker_lines = (root / "docker.log").read_text(encoding="utf-8").splitlines()
    verify_kb_calls = [line for line in docker_lines if "wuwaterm-builder verify-kb" in line]
    assert len(verify_kb_calls) == 2, verify_kb_calls
    assert "WUWATERM_DB_PATH=/app/data/candidates/terms." in verify_kb_calls[0]
    assert (
        "WUWATERM_DB_PATH=/app/data/terms.db" in verify_kb_calls[1]
        and "WUWATERM_KNOWLEDGE_DB_PATH=/app/data/knowledge.db" in verify_kb_calls[1]
    )
    actions_text = (root / "actions.log").read_text(encoding="utf-8")
    assert "python3 scripts/verify_knowledge_db.py" not in actions_text

    manifest_path = root / ".deployments" / f"{NEW_COMMIT}.json"
    payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert payload["schema_version"] == 1
    assert "knowledge_database" in payload
    kb_entry = payload["knowledge_database"]
    assert kb_entry["path"] == "data/knowledge.db"
    assert kb_entry["sha256"] == ctx["new_kb_hash"]
    assert kb_entry["terms_db_revision"] == ctx["new_rev"]
    assert kb_entry["backup_path"].startswith("data/deployment-backups/knowledge.")
    assert (root / kb_entry["backup_path"]).is_file()
    assert (
        hashlib.sha256((root / kb_entry["backup_path"]).read_bytes()).hexdigest()
        == ctx["old_kb_hash"]
    )

    # Manifest verification passes with the matching pair and rejects a tampered KB.
    verify_manifest(
        manifest_path,
        source_commit=NEW_COMMIT,
        image_id=NEW_IMAGE,
        image_digest=NEW_IMAGE,
        db_path=root / "data" / "terms.db",
        immutable=True,
        kb_path=live_kb,
    )
    with pytest.raises(ManifestError, match="knowledge_database"):
        verify_manifest(
            manifest_path,
            source_commit=NEW_COMMIT,
            image_id=NEW_IMAGE,
            image_digest=NEW_IMAGE,
            db_path=root / "data" / "terms.db",
            immutable=True,
            kb_path=root / kb_entry["backup_path"],
        )


def test_vps_update_auto_manages_existing_knowledge_db_without_env_knob(tmp_path: Path):
    ctx = _augment_harness_with_kb(tmp_path, enable_in_env=False, seed_old_kb=True)
    root: Path = ctx["root"]  # type: ignore[assignment]
    env: dict[str, str] = ctx["env"]  # type: ignore[assignment]
    live_kb: Path = ctx["live_kb"]  # type: ignore[assignment]

    result = _run_vps_update(root, env)

    assert result.returncode == 0, result.stdout + result.stderr
    assert hashlib.sha256(live_kb.read_bytes()).hexdigest() == ctx["new_kb_hash"]
    verify_knowledge_database(live_kb, terms_db_path=root / "data" / "terms.db")


def _assert_rollback_kept_old(root: Path, ctx: dict[str, object], *, check_kb: bool = True) -> None:
    live_kb: Path = ctx["live_kb"]  # type: ignore[assignment]
    assert terms_hash(root) == ctx["old_db_hash"]
    assert (root / ".deploy_commit").read_text(encoding="ascii") == f"{OLD_COMMIT}\n"
    assert (root / "running-image").read_text(encoding="ascii").strip() == OLD_IMAGE
    assert not (root / JOURNAL_RELPATH).exists()
    if check_kb:
        assert hashlib.sha256(live_kb.read_bytes()).hexdigest() == ctx["old_kb_hash"]
        verify_knowledge_database(live_kb, terms_db_path=root / "data" / "terms.db")


def test_vps_update_rejects_mismatched_candidate_kb_before_stopping_container(tmp_path: Path):
    ctx = _augment_harness_with_kb(tmp_path, enable_in_env=True, seed_old_kb=True, mismatch_candidate_kb=True)
    root, env = ctx["root"], ctx["env"]
    result = _run_vps_update(root, env)
    assert result.returncode != 0 and "terms_db_revision mismatch" in result.stderr
    _assert_rollback_kept_old(root, ctx)
    docker_lines = (root / "docker.log").read_text(encoding="utf-8").splitlines()
    assert not any("stop wuwaterm" in line or "up -d" in line for line in docker_lines)


@pytest.mark.parametrize(("seed_old_kb", "env_key", "env_val", "expected_rc", "err_match"), [
    (True, "WUWATERM_FAIL_STEP", "smoke", 97, None),
    (True, "WUWATERM_FAIL_STEP", "manifest", 97, None),
    (True, "WUWATERM_FAIL_STEP", "pointer", 97, None),
    (True, "FAKE_POST_PROMOTE_VERIFY_KB_FAIL", "1", None, "injected post-promote verify-kb failure"),
    (False, "WUWATERM_FAIL_STEP", "smoke", 97, None),
])
def test_vps_update_post_promote_failure_rolls_back_both_terms_and_kb(
    tmp_path: Path, seed_old_kb, env_key, env_val, expected_rc, err_match
):
    ctx = _augment_harness_with_kb(tmp_path, enable_in_env=True, seed_old_kb=seed_old_kb)
    root: Path = ctx["root"]  # type: ignore[assignment]
    env = {**dict(ctx["env"]), env_key: env_val}  # type: ignore[arg-type]
    live_kb: Path = ctx["live_kb"]  # type: ignore[assignment]
    result = _run_vps_update(root, env)
    if expected_rc is not None:
        assert result.returncode == expected_rc, result.stdout + result.stderr
    else:
        assert result.returncode != 0
    if err_match:
        assert err_match in result.stderr
    if not seed_old_kb:
        assert not live_kb.exists()
    _assert_rollback_kept_old(root, ctx, check_kb=seed_old_kb)


def test_recover_full_rolls_back_and_confirms_paired_terms_and_kb(tmp_path: Path):
    ctx = _augment_harness_with_kb(tmp_path, enable_in_env=True, seed_old_kb=True)
    root: Path = ctx["root"]  # type: ignore[assignment]
    env: dict[str, str] = ctx["env"]  # type: ignore[assignment]
    live_kb: Path = ctx["live_kb"]  # type: ignore[assignment]
    _surface(root, "api", image=NEW_IMAGE, ref=f"wuwaterm-runtime:{NEW_COMMIT}", running=True)
    (root / f"tag-{API_ROLLBACK_REF}").write_text(f"{OLD_IMAGE}\n", encoding="ascii")

    old_db_hash = str(ctx["old_db_hash"])
    new_db_hash = str(ctx["new_db_hash"])
    old_kb_hash = str(ctx["old_kb_hash"])
    new_kb_hash = str(ctx["new_kb_hash"])
    new_rev = str(ctx["new_rev"])

    db_backup_rel = f"data/deployment-backups/terms.{TXN}.{old_db_hash}.db"
    kb_backup_rel = f"data/deployment-backups/knowledge.{TXN}.{old_kb_hash}.db"
    (root / db_backup_rel).parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(root / "data" / "terms.db", root / db_backup_rel)
    shutil.copy2(live_kb, root / kb_backup_rel)

    # Simulate crash after both DBs were promoted and API started, before pointer moved.
    shutil.copy2(root / "data" / "candidate-seed.db", root / "data" / "terms.db")
    shutil.copy2(root / "data" / "candidate-kb-seed.db", live_kb)

    payload = _journal(
        root,
        phase="started",
        old_db_sha=old_db_hash,
        db_backup=db_backup_rel,
        new_db_sha=new_db_hash,
        candidate_rel=f"data/candidates/terms.{TXN}.db",
    )
    payload["knowledge_db"] = {
        "path": "data/knowledge.db",
        "old_sha256": old_kb_hash,
        "new_sha256": new_kb_hash,
        "backup_path": kb_backup_rel,
        "candidate_path": f"data/candidates/knowledge.{TXN}.db",
        "terms_db_revision": new_rev,
    }
    _plant(root, payload)

    rec = run_script(root, env, "--recover-full")
    assert rec.returncode == 0, rec.stdout + rec.stderr
    assert terms_hash(root) == old_db_hash
    assert hashlib.sha256(live_kb.read_bytes()).hexdigest() == old_kb_hash
    assert (root / ".deploy_commit").read_text(encoding="ascii") == f"{OLD_COMMIT}\n"
    assert not (root / JOURNAL_RELPATH).exists()
    verify_knowledge_database(live_kb, terms_db_path=root / "data" / "terms.db")

    # Now test committed-side confirmation with paired terms.db + knowledge.db.
    shutil.copy2(root / "data" / "candidate-seed.db", root / "data" / "terms.db")
    shutil.copy2(root / "data" / "candidate-kb-seed.db", live_kb)
    _surface(root, "api", image=NEW_IMAGE, ref=f"wuwaterm-runtime:{NEW_COMMIT}", running=True)
    publish_commit_pointer(root / ".deploy_commit", NEW_COMMIT)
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
            backup_path=db_backup_rel,
            deployment_utc="2026-10-17T00:00:00Z",
            kb_path=live_kb,
            kb_display_path="data/knowledge.db",
            kb_backup_path=kb_backup_rel,
        ),
    )
    payload["phase"] = "committed"
    _plant(root, payload)

    confirm = run_script(root, env, "--recover-full")
    assert confirm.returncode == 0, confirm.stdout + confirm.stderr
    assert "confirmed on the new binding" in confirm.stderr
    assert terms_hash(root) == new_db_hash
    assert hashlib.sha256(live_kb.read_bytes()).hexdigest() == new_kb_hash
    assert not (root / JOURNAL_RELPATH).exists()


def test_single_db_flow_remains_fully_compatible_when_kb_disabled_and_absent(
    tmp_path: Path,
):
    root, env, _old_hash, new_hash = make_checkout(tmp_path)
    assert not (root / "data" / "knowledge.db").exists()

    result = _run_vps_update(root, env)

    assert result.returncode == 0, result.stdout + result.stderr
    assert hashlib.sha256((root / "data" / "terms.db").read_bytes()).hexdigest() == new_hash
    assert not (root / "data" / "knowledge.db").exists()
    manifest = json.loads((root / ".deployments" / f"{NEW_COMMIT}.json").read_text(encoding="utf-8"))
    assert "knowledge_database" not in manifest
    docker_log = (root / "docker.log").read_text(encoding="utf-8")
    assert "build-kb" not in docker_log
    assert "verify-kb" not in docker_log


def test_backup_retention_prunes_companion_knowledge_db_backups(tmp_path: Path):
    directory = tmp_path / "backups"
    directory.mkdir()
    sha = "b" * 64
    ids = [f"2026010{day}T120000Z-{day}00" for day in range(1, 8)]
    for snap_id in ids:
        for name in (
            f"terms.{snap_id}.{sha}.db",
            f"knowledge.{snap_id}.{sha}.db",
            f"db-diff.{snap_id}.json",
            f"{snap_id}.deploy_commit",
        ):
            (directory / name).write_text(name, encoding="ascii")

    res = subprocess.run(
        [
            "sh",
            "-c",
            '. "$1"; backup_retention_prune "$2" 5 "$3"',
            "sh",
            str(ROOT / "deploy" / "backup-retention.sh"),
            str(directory),
            ids[-1],
        ],
        text=True,
        capture_output=True,
        check=False,
    )
    assert res.returncode == 0, res.stderr
    remaining = set(os.listdir(directory))
    # Oldest 2 snapshots (including their knowledge.*.db backups) removed; newest 5 kept.
    for dropped in ids[:2]:
        assert f"terms.{dropped}.{sha}.db" not in remaining
        assert f"knowledge.{dropped}.{sha}.db" not in remaining
    for kept in ids[2:]:
        assert f"terms.{kept}.{sha}.db" in remaining
        assert f"knowledge.{kept}.{sha}.db" in remaining


# --- old-manifest KB drift preflight & recovery exits (C1 / MY-534) ---------


def _bind_old_manifest_with_kb(
    root: Path,
    kb_path: Path,
    *,
    kb_display_path: str = "data/knowledge.db",
    image_id: str = OLD_IMAGE,
) -> dict[str, object]:
    old_manifest_path = root / ".deployments" / f"{OLD_COMMIT}.json"
    old_manifest_path.chmod(0o600)
    payload = build_manifest(
        source_commit=OLD_COMMIT,
        image_ref="wuwaterm-runtime:old",
        image_id=image_id,
        image_digest=image_id,
        image_revision=OLD_COMMIT,
        db_path=root / "data" / "terms.db",
        db_display_path="data/terms.db",
        backup_path="legacy",
        deployment_utc="2026-07-15T00:00:00Z",
        immutable=True,
        kb_path=kb_path,
        kb_display_path=kb_display_path,
        kb_backup_path="legacy-kb",
    )
    old_manifest_path.write_text(
        json.dumps(payload, ensure_ascii=True, sort_keys=True, indent=2) + "\n",
        encoding="utf-8",
    )
    old_manifest_path.chmod(0o444)
    return payload


def _mutate_kb_inplace(kb_path: Path) -> str:
    """Change KB bytes while keeping schema and terms_db_revision valid (like an in-place rebuild)."""
    import sqlite3

    with sqlite3.connect(kb_path) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO kb_metadata(key, value) VALUES ('rebuilt_marker', '2026-12-01T00:00:00Z')"
        )
        conn.commit()
    return hashlib.sha256(kb_path.read_bytes()).hexdigest()


def _run_full_update_locked(
    root: Path, env: dict[str, str], *args: str
) -> subprocess.CompletedProcess[str]:
    return run_locked_script(root, root, env, root / "scripts" / "full_update.py", *args)


def _run_resolve_kb_locked(root: Path, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return _run_full_update_locked(root, env, "resolve-kb")


@pytest.mark.parametrize("drift_mode", ["in_place_rebuild", "disabled_after_drift", "env_path_differs"])
def test_full_update_resolve_kb_rejects_old_manifest_kb_drift_before_candidates_or_backups(
    tmp_path: Path, drift_mode: str
):
    ctx = _augment_harness_with_kb(tmp_path, enable_in_env=True, seed_old_kb=True)
    root: Path = ctx["root"]  # type: ignore[assignment]
    env: dict[str, str] = dict(ctx["env"])  # type: ignore[arg-type]
    live_kb: Path = ctx["live_kb"]  # type: ignore[assignment]
    _bind_old_manifest_with_kb(root, live_kb)

    if drift_mode in ("in_place_rebuild", "disabled_after_drift"):
        _mutate_kb_inplace(live_kb)
    else:
        alt_kb = root / "data" / "kb" / "alt.db"
        alt_kb.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(live_kb, alt_kb)
    if drift_mode != "in_place_rebuild":
        kb_val = "" if drift_mode == "disabled_after_drift" else "/app/data/kb/alt.db"
        (root / ".env").write_text(f"TELEGRAM_BOT_TOKEN=x\nWUWATERM_API_KNOWLEDGE_DB_PATH={kb_val}\n", encoding="utf-8")
        (root / ".env").chmod(0o600)

    direct = _run_resolve_kb_locked(root, env)
    assert direct.returncode != 0 and direct.stdout == "" and "knowledge_database_drift" in direct.stderr

    result = _run_vps_update(root, env)
    assert result.returncode != 0 and "knowledge_database_drift" in result.stderr and "restoring previous database" not in result.stderr
    assert not (root / JOURNAL_RELPATH).exists()
    assert not any((root / "data" / sub).exists() and list((root / "data" / sub).glob("*")) for sub in ("candidates", "deployment-backups"))
    dlog = (root / "docker.log").read_text(encoding="utf-8") if (root / "docker.log").exists() else ""
    assert "stop wuwaterm-api" not in dlog and "up -d" not in dlog
    actions = (root / "actions.log").read_text(encoding="utf-8") if (root / "actions.log").exists() else ""
    assert "rollback-clear" not in actions and (root / ".deploy_commit").read_text(encoding="ascii") == f"{OLD_COMMIT}\n"


def test_full_update_prepare_rechecks_kb_drift_during_build_and_retains_candidates_and_backups(tmp_path: Path):
    ctx = _augment_harness_with_kb(tmp_path, enable_in_env=True, seed_old_kb=True)
    root: Path = ctx["root"]  # type: ignore[assignment]
    env: dict[str, str] = dict(ctx["env"])  # type: ignore[arg-type]
    _bind_old_manifest_with_kb(root, ctx["live_kb"])  # type: ignore[arg-type]

    fake_docker = root.parent / "bin" / "docker"
    docker_text = fake_docker.read_text(encoding="utf-8")
    assert "*'build-kb --atomic'*)" in docker_text
    fake_docker.write_text(
        docker_text.replace(
            "*'build-kb --atomic'*)\n",
            "*'build-kb --atomic'*)\n"
            '    python3 -c "import sqlite3,sys; c=sqlite3.connect(sys.argv[1]); '
            "c.execute(\\\"INSERT OR REPLACE INTO kb_metadata(key,value) VALUES ('mid_build','1')\\\"); "
            'c.commit(); c.close()" "$FAKE_DEPLOY_ROOT/data/knowledge.db"\n',
            1,
        ),
        encoding="utf-8",
    )
    fake_docker.chmod(0o755)

    result = _run_vps_update(root, env)
    assert result.returncode != 0 and "knowledge_database_drift" in result.stderr
    assert not (root / JOURNAL_RELPATH).exists()
    dlog = (root / "docker.log").read_text(encoding="utf-8")
    assert "stop wuwaterm-api" not in dlog and "up -d" not in dlog
    assert (root / ".deploy_commit").read_text(encoding="ascii") == f"{OLD_COMMIT}\n"
    assert hashlib.sha256((root / "data" / "terms.db").read_bytes()).hexdigest() == ctx["old_db_hash"]
    for folder, pat in (("candidates", "terms.*.db"), ("candidates", "knowledge.*.db"),
                        ("deployment-backups", "terms.*.db"), ("deployment-backups", "knowledge.*.db")):
        assert len(list((root / "data" / folder).glob(pat))) == 1


@pytest.mark.parametrize("exit_path", ["rebind_current_kb", "explicit_disable_kb"])
def test_runtime_only_rebind_or_disable_exit_enables_subsequent_full_update_and_recovery(tmp_path: Path, exit_path: str):
    ctx = _augment_harness_with_kb(tmp_path, enable_in_env=True, seed_old_kb=True)
    root: Path = ctx["root"]  # type: ignore[assignment]
    env: dict[str, str] = dict(ctx["env"])  # type: ignore[arg-type]
    live_kb: Path = ctx["live_kb"]  # type: ignore[assignment]
    (root / "state-api").mkdir(exist_ok=True)
    _bind_old_manifest_with_kb(root, live_kb, image_id=OLD_IMAGE)

    rebuilt_kb_sha = _mutate_kb_inplace(live_kb)
    if exit_path == "explicit_disable_kb":
        (root / ".env").write_text("TELEGRAM_BOT_TOKEN=x\nWUWATERM_API_KNOWLEDGE_DB_PATH=\n", encoding="utf-8")
        (root / ".env").chmod(0o600)

    direct_refusal = _run_resolve_kb_locked(root, env)
    assert direct_refusal.returncode != 0 and "knowledge_database_drift" in direct_refusal.stderr

    env.update({"PYTHONPATH": "", "RUNTIME_FAKE_HEAD_COMMIT": ALT_COMMIT, "RUNTIME_FAKE_REMOTE_COMMIT": ALT_COMMIT})
    assert run_script(root, env, "--runtime-only").returncode == 0
    assert (root / ".deploy_commit").read_text(encoding="ascii") == f"{ALT_COMMIT}\n"
    alt_manifest = json.loads((root / ".deployments" / f"{ALT_COMMIT}.json").read_text(encoding="utf-8"))
    assert (alt_manifest["knowledge_database"]["sha256"] == rebuilt_kb_sha) if exit_path == "rebind_current_kb" else ("knowledge_database" not in alt_manifest)

    env.update({"RUNTIME_FAKE_HEAD_COMMIT": NEW_COMMIT, "RUNTIME_FAKE_REMOTE_COMMIT": NEW_COMMIT})
    resolved = _run_resolve_kb_locked(root, env)
    assert resolved.returncode == 0
    assert resolved.stdout.strip() == ("data/knowledge.db" if exit_path == "rebind_current_kb" else "")

    _surface(root, "api", image=NEW_IMAGE, ref=f"wuwaterm-runtime:{NEW_COMMIT}", running=True)
    (root / f"tag-{API_ROLLBACK_REF}").write_text(f"{ALT_RUNTIME_IMAGE_ID}\n", encoding="ascii")

    old_db_hash, new_db_hash = str(ctx["old_db_hash"]), str(ctx["new_db_hash"])
    db_backup_rel, db_candidate_rel = f"data/deployment-backups/terms.{TXN}.{old_db_hash}.db", f"data/candidates/terms.{TXN}.db"
    (root / db_backup_rel).parent.mkdir(parents=True, exist_ok=True)
    (root / db_candidate_rel).parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(root / "data" / "terms.db", root / db_backup_rel)
    shutil.copy2(root / "data" / "candidate-seed.db", root / db_candidate_rel)

    prepare_args = [
        "prepare", "--transaction-id", TXN, "--source-commit", NEW_COMMIT,
        "--old-pointer-present", "1", "--old-pointer", ALT_COMMIT,
        "--db-backup", db_backup_rel, "--old-db-sha", old_db_hash, "--candidate-path", db_candidate_rel,
        "--old-api-image-id", ALT_RUNTIME_IMAGE_ID,
        "--old-api-ref", f"wuwaterm-runtime:{ALT_COMMIT}",
        "--old-api-running", "true",
        "--rollback-api-image-ref", API_ROLLBACK_REF,
        "--target-image-ref", f"wuwaterm-runtime:{NEW_COMMIT}", "--target-image-id", NEW_IMAGE,
        "--target-image-digest", NEW_IMAGE, "--target-image-revision", NEW_COMMIT,
    ]
    if exit_path == "rebind_current_kb":
        kb_backup_rel = f"data/deployment-backups/knowledge.{TXN}.{rebuilt_kb_sha}.db"
        kb_candidate_rel = f"data/candidates/knowledge.{TXN}.db"
        shutil.copy2(live_kb, root / kb_backup_rel)
        shutil.copy2(root / "data" / "candidate-kb-seed.db", root / kb_candidate_rel)
        prepare_args.extend(["--kb-path", "data/knowledge.db", "--kb-backup", kb_backup_rel,
                             "--old-kb-sha", rebuilt_kb_sha, "--kb-candidate-path", kb_candidate_rel])

    assert _run_full_update_locked(root, env, *prepare_args).returncode == 0
    journal = json.loads((root / JOURNAL_RELPATH).read_text(encoding="utf-8"))
    assert journal["phase"] == "armed" and journal["old_pointer"] == ALT_COMMIT
    assert journal["source_commit"] == NEW_COMMIT and journal["new_db_sha256"] == new_db_hash
    if exit_path == "rebind_current_kb":
        assert journal["knowledge_db"]["path"] == "data/knowledge.db"
        assert journal["knowledge_db"]["old_sha256"] == rebuilt_kb_sha and journal["knowledge_db"]["new_sha256"] == str(ctx["new_kb_hash"])
    else:
        assert "knowledge_db" not in journal

    shutil.copy2(root / db_candidate_rel, root / "data" / "terms.db")
    if exit_path == "rebind_current_kb":
        shutil.copy2(root / kb_candidate_rel, live_kb)
    assert _run_full_update_locked(root, env, "phase", "started").returncode == 0

    rec = run_script(root, env, "--recover-full")
    assert rec.returncode == 0 and "rolled back to the previous binding" in rec.stderr
    assert not (root / JOURNAL_RELPATH).exists() and (root / ".deploy_commit").read_text(encoding="ascii") == f"{ALT_COMMIT}\n"
    assert hashlib.sha256((root / "data" / "terms.db").read_bytes()).hexdigest() == old_db_hash
    if exit_path == "rebind_current_kb":
        assert hashlib.sha256(live_kb.read_bytes()).hexdigest() == rebuilt_kb_sha


def test_prepare_discards_candidates_an_unrecorded_earlier_run_left_behind(tmp_path: Path):
    """A run killed between building its candidate and arming the record leaves
    a whole database copy under `data/candidates/` that no journal references and
    no later transaction reuses. The next `prepare` owns those files, keeps the
    candidate it was given, and repeating the same prepare changes nothing.
    """
    root, env, old_db_hash, new_db_hash = make_checkout(tmp_path)
    backup_rel = f"data/deployment-backups/terms.{TXN}.{old_db_hash}.db"
    candidate_rel = f"data/candidates/terms.{TXN}.db"
    orphans = [
        root / "data" / "candidates" / "terms.20261016T000000Z-77.db",
        root / "data" / "candidates" / "knowledge.20261016T000000Z-77.db",
    ]
    for relpath in (backup_rel, candidate_rel):
        (root / relpath).parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(root / "data" / "terms.db", root / backup_rel)
    for path in [root / candidate_rel, *orphans]:
        shutil.copy2(root / "data" / "candidate-seed.db", path)

    prepare_args = [
        "prepare", "--transaction-id", TXN, "--source-commit", NEW_COMMIT,
        "--old-pointer-present", "1", "--old-pointer", OLD_COMMIT,
        "--db-backup", backup_rel, "--old-db-sha", old_db_hash, "--candidate-path", candidate_rel,
        "--old-api-image-id", OLD_IMAGE, "--old-api-ref", f"wuwaterm-runtime:{OLD_COMMIT}",
        "--old-api-running", "true", "--rollback-api-image-ref", API_ROLLBACK_REF,
        "--target-image-ref", f"wuwaterm-runtime:{NEW_COMMIT}", "--target-image-id", NEW_IMAGE,
        "--target-image-digest", NEW_IMAGE, "--target-image-revision", NEW_COMMIT,
    ]

    first = _run_full_update_locked(root, env, *prepare_args)
    assert first.returncode == 0, first.stderr
    assert not any(orphan.exists() for orphan in orphans)
    assert hashlib.sha256((root / candidate_rel).read_bytes()).hexdigest() == new_db_hash
    assert (root / JOURNAL_RELPATH).exists()

    # The same shape the killed run left behind, one more time: the sweep is
    # idempotent and the candidate it validates is never a sweep target.
    (root / JOURNAL_RELPATH).unlink()
    for orphan in orphans:
        shutil.copy2(root / "data" / "candidate-seed.db", orphan)
    second = _run_full_update_locked(root, env, *prepare_args)
    assert second.returncode == 0, second.stderr
    assert not any(orphan.exists() for orphan in orphans)
    assert (root / candidate_rel).is_file()
