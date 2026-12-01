from __future__ import annotations

import copy
import errno
import hashlib
import importlib
import os
from pathlib import Path
import signal
import shutil
import stat
import subprocess
import sys
import time

import pytest

from scripts import component_full as full
from scripts import component_runtime as runtime
from scripts import component_state as state
from scripts import component_transaction as transaction
from scripts import product_manifest as manifest
from test_component_runtime import journal as runtime_fixture
from test_product_manifest import make_database


def patch_transaction_operation(monkeypatch, transaction_module, name, value):
    """Patch a shared operation at both its caller and its implementation."""
    import component_operations as operations

    monkeypatch.setattr(transaction_module, name, value)
    if hasattr(operations, name):
        monkeypatch.setattr(operations, name, value)


@pytest.fixture
def full_journal(tmp_path: Path) -> dict:
    sample = runtime_fixture.__wrapped__(tmp_path)
    identifier = sample["transaction_id"]
    previous_id = "20261106T100000Z-" + "1" * 32
    predecessor_id = "20261106T103000Z-" + "2" * 32
    previous = copy.deepcopy(sample["target"]["manifest"])
    previous["deployment_id"] = previous_id
    target = copy.deepcopy(previous)
    target["deployment_id"] = identifier
    candidate_path = f".deployments/component-full-candidates/{identifier}.db"
    candidate = copy.deepcopy(previous["database"])
    candidate.update(path=str(tmp_path / candidate_path), sha256="c" * 64)
    target["database"] = {**candidate, "path": previous["database"]["path"]}
    source = copy.deepcopy(sample["source"])
    source["compose"] = {"path": ".deployments/component-compose-" + "d" * 64, "sha256": "d" * 64}
    permissions = {"mode": 0o600, "uid": 1000, "gid": 1000}
    old_hash = previous["database"]["sha256"]
    backup = (f"data/deployment-backups/terms.{identifier[:16]}-{int(identifier[17:], 16)}."
              f"{old_hash}.db")
    stage = str(Path(previous["database"]["path"]).parent / f".component-full-promote-{identifier}.db")
    restore = str(Path(previous["database"]["path"]).parent / f".component-full-restore-{identifier}.db")
    before_containers = copy.deepcopy(sample["before"]["containers"])
    return {
        "schema_version": 3, "kind": "component-full", "transaction_id": identifier,
        "action": "update", "status": "active", "phase": "prepared", "source": source,
        "predecessor": runtime.predecessor_reference("runtime", predecessor_id, b"terminal\n"),
        "selection": [],
        "before": {"manifest": previous, "topology": copy.deepcopy(previous["components"]),
                   "containers": before_containers},
        "target": {"manifest": target, "containers": copy.deepcopy(before_containers)},
        "database": {
            "old": {"binding": previous["database"], "stat": sample["database"]["stat"],
                    "permissions": permissions},
            "candidate": {"path": candidate_path, "binding": candidate, "stat": sample["database"]["stat"],
                          "verification": copy.deepcopy(full._VERIFY)},
            "backup": {"path": backup, "sha256": old_hash, "stat": None, "permissions": permissions},
            "stage": {"path": stage, "sha256": candidate["sha256"], "stat": None, "permissions": permissions},
            "restore": {"path": restore, "sha256": old_hash, "stat": None, "permissions": permissions},
            "promoted_stat": None, "restored_stat": None,
        },
        "api_identity": sample["api_identity"], "migrations": {"status": "pending", "items": []},
        "pointers": {
            "old": {".deploy_commit": {"present": True, "bytes": source["commit"] + "\n"},
                    ".deploy_current": {"present": True, "bytes": previous_id + "\n"}},
            "target": {".deploy_commit": {"present": True, "bytes": source["commit"] + "\n"},
                       ".deploy_current": {"present": True, "bytes": identifier + "\n"}},
        },
        "manifest": {"deployment_id": identifier, "path": f".deployments/products/{identifier}.json",
                     "sha256": hashlib.sha256(full.manifest._encode(target)).hexdigest()},
    }


def test_full_journal_binds_owned_candidate_backup_stage_and_predecessor(full_journal: dict) -> None:
    assert full.validate_journal(full_journal) is full_journal
    assert full_journal["selection"] == []
    assert full_journal["migrations"] == {"status": "pending", "items": []}


def test_full4_prepared_record_and_full3_predecessor_remain_readable(full_journal: dict) -> None:
    assert full.validate_journal(full_journal)["schema_version"] == 3
    successor = copy.deepcopy(full_journal)
    successor["schema_version"] = 4
    assert full.validate_journal(successor) is successor
    successor["phase"] = "rollback-untouched"
    assert full.validate_journal(successor) is successor
    old = copy.deepcopy(successor)
    old["schema_version"] = 3
    with pytest.raises(full.FullError, match="old schema"):
        full.validate_journal(old)
    successor["phase"] = "prepared"
    successor["migrations"] = {"status": "planned", "items": [{"kind": "chat-settings"}]}
    with pytest.raises(full.FullError):
        full.validate_journal(successor)


def test_full4_copy_evidence_tracks_one_reserved_inode_through_rename(tmp_path: Path) -> None:
    from test_component_state_endpoint import captured, request

    root = tmp_path / "state"
    root.mkdir()
    source, destination = root / "source", root / "destination"
    source.write_bytes(b"fixture copy payload")
    identifier = "20261106T110000Z-" + "3" * 32
    stage = root / f".component-full-{identifier}-channel-replies.forward"

    def observe(path: Path) -> dict:
        payload = request(root, path, kind="channel-replies")
        payload["mounts"][0]["host"] = str(root)
        return captured(payload)

    origin, target = observe(source), observe(destination)
    binding = {"schema_version": 2, "operation": "state-copy", "transaction_id": identifier,
               "state_kind": "channel-replies", "direction": "forward",
               "source_endpoint_sha256": full._endpoint_hash(origin),
               "destination_before_sha256": full._endpoint_hash(target),
               "image_id": target["image_id"], "image_revision": target["image_revision"], "user": target["user"],
               "recipe_sha256": target["recipe_sha256"], "mounts_sha256": "a" * 64,
               "stage_path": str(stage), "stage_parent_identity": target["writer"]["parent_identity"],
               "expected_raw_sha256": origin["referent"]["sha256"]}
    progress = {"binding": binding, "phase": "intent", "stage_before": observe(stage),
                "reservation": None, "staged": None, "published": None, "discard": None}
    kwargs = {"journal_id": identifier, "state_kind": "channel-replies", "direction": "forward",
              "source": origin, "destination": target, "image": target}
    full._copy_progress_v4(progress, **kwargs)
    stage.touch(mode=0o600)
    progress.update(phase="reserved", reservation=observe(stage))
    full._copy_progress_v4(progress, **kwargs)
    stage.write_bytes(source.read_bytes())
    progress.update(phase="staged", staged=observe(stage))
    full._copy_progress_v4(progress, **kwargs)
    replacement = root / "replacement"
    replacement.write_bytes(source.read_bytes())
    os.replace(replacement, stage)
    altered = copy.deepcopy(progress)
    altered["staged"] = observe(stage)
    with pytest.raises(full.FullError, match="staged contents differ"):
        full._copy_progress_v4(altered, **kwargs)
    stage.unlink()
    # Preserve the original reserved inode for the publication check.
    # The previous stage was deliberately replaced, so make a fresh reservation.
    stage.touch(mode=0o600)
    progress.update(phase="reserved", reservation=observe(stage), staged=None)
    stage.write_bytes(source.read_bytes())
    progress.update(phase="staged", staged=observe(stage))
    os.replace(stage, destination)
    progress.update(phase="published", published=observe(destination))
    full._copy_progress_v4(progress, **kwargs)
    replacement.write_bytes(source.read_bytes())
    os.replace(replacement, destination)
    altered = copy.deepcopy(progress)
    altered["published"] = observe(destination)
    with pytest.raises(full.FullError, match="published endpoint differs"):
        full._copy_progress_v4(altered, **kwargs)


def test_full4_writer_comparison_distinguishes_reply_aliases(tmp_path: Path) -> None:
    from test_component_state_endpoint import captured, request

    root = tmp_path / "state"
    root.mkdir()
    (root / "referent").write_bytes(b"shared")
    (root / "first").symlink_to("referent")
    (root / "second").symlink_to("referent")

    def observe(path: Path, kind: str) -> dict:
        payload = request(root, path, kind=kind)
        payload["mounts"][0]["host"] = str(root)
        return captured(payload)

    settings_first = observe(root / "first", "chat-settings")
    settings_second = observe(root / "second", "chat-settings")
    replies_first = observe(root / "first", "channel-replies")
    replies_second = observe(root / "second", "channel-replies")
    assert full._same_writer_view(settings_first, settings_second)
    assert not full._same_writer_view(replies_first, replies_second)
    (root / "replacement").write_bytes(b"shared")
    os.replace(root / "replacement", root / "referent")
    assert not full._same_writer_view(replies_first, observe(root / "first", "channel-replies"))


def test_full4_reply_shutdown_replacement_retains_original_chain_and_referent(tmp_path: Path) -> None:
    from test_component_state_endpoint import captured, request

    root = tmp_path / "state"
    root.mkdir()
    referent, middle, entry = root / "referent", root / "middle", root / "entry"
    referent.write_bytes(b"original")
    middle.symlink_to("referent")
    entry.symlink_to("middle")

    def observe(path: Path) -> dict:
        payload = request(root, path, kind="channel-replies")
        payload["mounts"][0]["host"] = str(root)
        return captured(payload)

    before = observe(entry)
    replacement = root / "replacement"
    replacement.write_bytes(b"progressed")
    os.replace(replacement, entry)
    stopped = observe(entry)
    assert not full._same_endpoint_route(before, stopped)
    assert full._same_endpoint_route(before, stopped, allow_reply_replacement=True)
    proof = {"links": [observe(middle)], "referent": observe(referent)}
    full._retained_reply_proof(before, proof)
    held = referent.open("rb")
    try:
        referent.unlink()
        referent.write_bytes(b"original")
        altered = {"links": [observe(middle)], "referent": observe(referent)}
        with pytest.raises(full.FullError, match="retained reply"):
            full._retained_reply_proof(before, altered)
    finally:
        held.close()


def test_full4_quiescent_reply_transition_requires_retained_proof(tmp_path: Path) -> None:
    from test_component_state_endpoint import bind, captured, request

    old_root, new_root = tmp_path / "old", tmp_path / "new"
    old_root.mkdir()
    new_root.mkdir()
    referent, entry, target = old_root / "referent", old_root / "entry", new_root / "target"
    referent.write_bytes(b"original")
    entry.symlink_to("referent")
    mounts = [bind(old_root, str(old_root)), bind(new_root, str(new_root))]

    def observe(path: Path) -> dict:
        return captured(request(path.parent, path, kind="channel-replies", mounts=mounts))

    original, destination = observe(entry), observe(target)
    replacement = old_root / "replacement"
    replacement.write_bytes(b"progressed")
    os.replace(replacement, entry)
    stopped = observe(entry)
    item = {"kind": "channel-replies", "action": "copy-if-absent", "old_endpoint": original,
            "new_endpoint": destination, "legacy_endpoint": original, "quiescent_old_endpoint": stopped,
            "quiescent_new_endpoint": destination, "quiescent_legacy_endpoint": stopped,
            "retained_reply_proof": {"links": [], "referent": observe(referent)}}
    full._validate_quiescent_v4(item)
    altered = copy.deepcopy(item)
    altered["retained_reply_proof"] = None
    with pytest.raises(full.FullError, match="retained referent proof"):
        full._validate_quiescent_v4(altered)
    assert referent.read_bytes() == b"original" and entry.read_bytes() == b"progressed"


def test_full4_journal_progress_cannot_skip_reservation_or_rebind_a_claim() -> None:
    item = {"kind": "channel-replies", "action": "copy-if-absent", "old_endpoint": {"id": "old"},
            "new_endpoint": {"id": "new"}, "legacy_endpoint": {"id": "legacy"},
            "quiescent_old_endpoint": {"id": "old-stopped"}, "quiescent_new_endpoint": {"id": "new-stopped"},
            "quiescent_legacy_endpoint": {"id": "legacy-stopped"}, "retained_reply_proof": None,
            "compatibility": None, "forward": None, "forward_old_readback": None,
            "progressed_endpoint": None, "rollback_compatibility": None, "rollback": None, "cleanup": None}
    before = {"items": [item]}
    pending = copy.deepcopy(before)
    pending["items"][0]["compatibility"] = {"status": "pending", "raw_sha256": "a" * 64,
                                           "old_canonical_sha256": None, "new_canonical_sha256": None,
                                           "old_writeable": True, "clock": 123}
    full._advance_migrations_v4(before, pending)
    completed = copy.deepcopy(pending)
    completed["items"][0]["compatibility"].update(status="complete", old_canonical_sha256="b" * 64,
                                                  new_canonical_sha256="b" * 64)
    full._advance_migrations_v4(pending, completed)
    altered = copy.deepcopy(completed)
    altered["items"][0]["compatibility"]["clock"] += 1
    with pytest.raises(full.FullError, match="binding changed"):
        full._advance_migrations_v4(pending, altered)
    intent = copy.deepcopy(completed)
    intent["items"][0]["forward"] = {"binding": {"source": "bound"}, "phase": "intent", "stage_before": None,
                                    "reservation": None, "staged": None, "published": None, "discard": None}
    full._advance_migrations_v4(completed, intent)
    skipped = copy.deepcopy(intent)
    skipped["items"][0]["forward"]["phase"] = "staged"
    with pytest.raises(full.FullError, match="skipped or regressed"):
        full._advance_migrations_v4(intent, skipped)
    changed = copy.deepcopy(intent)
    changed["items"][0]["forward"]["binding"]["source"] = "other"
    with pytest.raises(full.FullError, match="binding changed"):
        full._advance_migrations_v4(intent, changed)


def test_full4_discard_requires_durable_absence_readback(tmp_path: Path) -> None:
    from test_component_state_copy_v4 import accepted, capture, setup_copy

    request, stage, _, _ = setup_copy(tmp_path, kind="channel-replies")
    binding, origin, target = request["binding"], request["source_endpoint"], request["destination_before"]
    absent = capture(stage, "channel-replies", request["mounts"])
    progress = {"binding": binding, "phase": "intent", "stage_before": absent,
                "reservation": None, "staged": None, "published": None, "discard": None}
    kwargs = {"journal_id": binding["transaction_id"], "state_kind": "channel-replies", "direction": "forward",
              "source": origin, "destination": target, "image": target}
    full._copy_progress_v4(progress, **kwargs)
    reserved, _ = accepted(request)
    progress.update(phase="reserved", reservation=reserved["endpoint"])
    request.update(action="write", phase="reserved", reservation=reserved["endpoint"])
    staged, _ = accepted(request)
    progress.update(phase="staged", staged=staged["endpoint"],
                    discard={"phase": "intent", "copy_phase": "staged", "stage_after": None})
    full._copy_progress_v4(progress, **kwargs)
    request.update(action="discard", phase="intent", staged=staged["endpoint"],
                   discard={"binding_sha256": request["binding_sha256"], "copy_phase": "staged"})
    removed, _ = accepted(request)
    progress["discard"].update(phase="removed", stage_after=removed["endpoint"])
    full._copy_progress_v4(progress, **kwargs)
    altered = copy.deepcopy(progress)
    altered["discard"]["stage_after"] = staged["endpoint"]
    with pytest.raises(full.FullError, match="discarded stage"):
        full._copy_progress_v4(altered, **kwargs)


def test_full4_quiescent_record_refuses_a_different_source_with_equal_bytes(tmp_path: Path) -> None:
    from test_component_state_copy_v4 import capture, setup_copy

    request, _, _, _ = setup_copy(tmp_path, kind="channel-replies")
    source, target = request["source_endpoint"], request["destination_before"]
    item = {"kind": "channel-replies", "action": "copy-if-absent", "old_endpoint": source,
            "new_endpoint": target, "legacy_endpoint": source, "quiescent_old_endpoint": source,
            "quiescent_new_endpoint": target, "quiescent_legacy_endpoint": source, "retained_reply_proof": None}
    full._validate_quiescent_v4(item)
    alternative = tmp_path / "source/other.json"
    alternative.write_bytes(Path(request["read_path"]).read_bytes())
    altered = copy.deepcopy(item)
    altered["quiescent_legacy_endpoint"] = capture(alternative, "channel-replies", request["mounts"],
                                                  require_writer=False)
    assert altered["quiescent_legacy_endpoint"]["referent"]["sha256"] == source["referent"]["sha256"]
    with pytest.raises(full.FullError, match="stopped endpoint route"):
        full._validate_quiescent_v4(altered)
    partial = copy.deepcopy(item)
    partial["quiescent_new_endpoint"] = None
    with pytest.raises(full.FullError, match="incomplete"):
        full._validate_quiescent_v4(partial)


def test_full4_applied_copy_requires_old_reader_published_readback(tmp_path: Path) -> None:
    from test_component_state_copy_v4 import accepted, capture, publish_request, setup_copy

    root = tmp_path / "copy"
    root.mkdir()
    request, stage, _, _ = setup_copy(root, kind="channel-replies")
    source, target, binding = request["source_endpoint"], request["destination_before"], request["binding"]
    old_mounts = copy.deepcopy(request["mounts"])
    old_mounts[0]["read_only"] = False
    old = capture(Path(request["read_path"]), "channel-replies", old_mounts)
    stage_before = capture(stage, "channel-replies", request["mounts"])
    reserved, _ = accepted(request)
    request.update(action="write", phase="reserved", reservation=reserved["endpoint"])
    staged, _ = accepted(request)
    publish_request(request, staged["endpoint"])
    published, _ = accepted(request)
    compatibility = {"status": "complete", "raw_sha256": source["referent"]["sha256"],
                     "old_canonical_sha256": "b" * 64, "new_canonical_sha256": "b" * 64,
                     "old_writeable": True, "clock": 123}
    item = {"kind": "channel-replies", "action": "copy-if-absent", "old_endpoint": old,
            "new_endpoint": target, "legacy_endpoint": source, "quiescent_old_endpoint": old,
            "quiescent_new_endpoint": target, "quiescent_legacy_endpoint": source, "retained_reply_proof": None,
            "compatibility": compatibility, "forward_old_readback": None,
            "forward": {"binding": binding, "phase": "published", "stage_before": stage_before,
                        "reservation": reserved["endpoint"], "staged": staged["endpoint"],
                        "published": published["endpoint"], "discard": None},
            "progressed_endpoint": None, "rollback_compatibility": None, "rollback": None, "cleanup": None}
    second_root = tmp_path / "same"
    second_root.mkdir()
    second_request, _, _, _ = setup_copy(second_root, kind="chat-settings")
    second_mounts = copy.deepcopy(second_request["mounts"])
    second_mounts[0]["read_only"] = False
    shared = capture(Path(second_request["read_path"]), "chat-settings", second_mounts)
    second = {"kind": "chat-settings", "action": "none", "old_endpoint": shared, "new_endpoint": shared,
              "legacy_endpoint": None, "quiescent_old_endpoint": shared, "quiescent_new_endpoint": shared,
              "quiescent_legacy_endpoint": None, "retained_reply_proof": None,
              "compatibility": {**compatibility, "raw_sha256": shared["referent"]["sha256"]},
              "forward": None, "forward_old_readback": None, "progressed_endpoint": None,
              "rollback_compatibility": None, "rollback": None, "cleanup": None}
    component = {"recipe": {"sha256": old["recipe_sha256"]},
                 "image": {"id": old["image_id"], "revision": old["image_revision"]}}
    kwargs = {"journal_id": binding["transaction_id"], "before": {"telegram": component},
              "target": {"telegram": component}}
    with pytest.raises(full.FullError, match="old reader"):
        full._migrations_v4({"status": "applied", "items": [item, second]}, **kwargs)
    item["forward_old_readback"] = {"source_endpoint_sha256": full._endpoint_hash(published["endpoint"]),
                                    "raw_sha256": source["referent"]["sha256"], "canonical_sha256": "b" * 64,
                                    "old_writeable": True, "clock": 123}
    full._migrations_v4({"status": "applied", "items": [item, second]}, **kwargs)
    item["forward_old_readback"]["source_endpoint_sha256"] = "0" * 64
    with pytest.raises(full.FullError, match="old native reader"):
        full._migrations_v4({"status": "applied", "items": [item, second]}, **kwargs)


def test_full4_validate_existing_compares_active_state_not_stale_legacy_file(tmp_path: Path) -> None:
    from test_component_state_copy_v4 import setup_copy

    root = tmp_path / "retained"
    root.mkdir()
    request, _, _, _ = setup_copy(root, kind="chat-settings", direction="rollback")
    active, stale = request["destination_before"], request["source_endpoint"]
    assert active["referent"]["sha256"] != stale["referent"]["sha256"]
    second_root = tmp_path / "other"
    second_root.mkdir()
    second_request, _, _, _ = setup_copy(second_root, kind="channel-replies", direction="rollback")
    shared = second_request["destination_before"]
    # An earlier relocation left the active state in place; a stale legacy file still exists beside it.
    item = {"kind": "chat-settings", "action": "validate-existing", "old_endpoint": active,
            "new_endpoint": active, "legacy_endpoint": stale, "quiescent_old_endpoint": active,
            "quiescent_new_endpoint": active, "quiescent_legacy_endpoint": stale, "retained_reply_proof": None,
            "compatibility": {"status": "pending", "raw_sha256": active["referent"]["sha256"],
                              "old_canonical_sha256": None, "new_canonical_sha256": None,
                              "old_writeable": True, "clock": 123},
            "forward": None, "forward_old_readback": None, "progressed_endpoint": None,
            "rollback_compatibility": None, "rollback": None, "cleanup": None}
    second = {**item, "kind": "channel-replies", "action": "none", "old_endpoint": shared,
              "new_endpoint": shared, "legacy_endpoint": None, "quiescent_old_endpoint": shared,
              "quiescent_new_endpoint": shared, "quiescent_legacy_endpoint": None,
              "compatibility": {**item["compatibility"], "raw_sha256": shared["referent"]["sha256"]}}
    component = {"recipe": {"sha256": active["recipe_sha256"]},
                 "image": {"id": active["image_id"], "revision": active["image_revision"]}}
    kwargs = {"journal_id": request["binding"]["transaction_id"], "before": {"telegram": component},
              "target": {"telegram": component}}

    assert full._compatibility_source_v4(item) is active
    assert full._compatibility_source_v4({**item, "action": "none"}) is active
    assert full._compatibility_source_v4({**item, "action": "copy-if-absent"}) is stale
    full._migrations_v4({"status": "planned", "items": [item, second]}, **kwargs)
    # The writer records the source selected by action; the stale file's hash must not satisfy the validator.
    wrong = copy.deepcopy(item)
    wrong["compatibility"]["raw_sha256"] = stale["referent"]["sha256"]
    with pytest.raises(full.FullError, match="source content differs"):
        full._migrations_v4({"status": "planned", "items": [wrong, second]}, **kwargs)


def test_database_classification_distinguishes_equal_content_by_recorded_inode(full_journal: dict) -> None:
    from scripts import component_full_db as full_db

    old = full_journal["database"]["old"]
    live = Path(old["binding"]["path"])
    permissions = full_db.permissions(live)
    for name in ("old", "backup", "stage", "restore"):
        full_journal["database"][name]["permissions"] = copy.deepcopy(permissions)
    candidate = full_journal["database"]["candidate"]
    candidate["binding"]["sha256"] = old["binding"]["sha256"]
    full_journal["target"]["manifest"]["database"]["sha256"] = old["binding"]["sha256"]
    full_journal["database"]["stage"]["sha256"] = old["binding"]["sha256"]
    full_journal["manifest"]["sha256"] = hashlib.sha256(
        full.manifest._encode(full_journal["target"]["manifest"])).hexdigest()
    assert full.classify_database(full_journal)[0] == "old"
    stage = Path(full_journal["database"]["stage"]["path"])
    shutil.copy2(live, stage)
    full_journal["database"]["stage"]["stat"] = full.manifest.read_database_snapshot(stage)[1]
    os.replace(stage, live)
    assert full.classify_database(full_journal)[0] == "new"
    restored = Path(full_journal["database"]["restore"]["path"])
    shutil.copy2(live, restored)
    full_journal["database"]["restore"]["stat"] = full.manifest.read_database_snapshot(restored)[1]
    os.replace(restored, live)
    assert full.classify_database(full_journal)[0] == "restored"


@pytest.mark.parametrize("expected_state,stage_name", [("new", "stage"), ("restored", "restore")])
def test_renamed_live_database_requires_directory_sync_before_acceptance(
    tmp_path: Path, full_journal: dict, monkeypatch: pytest.MonkeyPatch, expected_state: str, stage_name: str,
) -> None:
    from scripts import component_full_db as full_db

    old = full_journal["database"]["old"]
    live = Path(old["binding"]["path"])
    permissions = full_db.permissions(live)
    for name in ("old", "backup", "stage", "restore"):
        full_journal["database"][name]["permissions"] = copy.deepcopy(permissions)
    backup = tmp_path / full_journal["database"]["backup"]["path"]
    backup.parent.mkdir(parents=True)
    shutil.copy2(live, backup)
    full_journal["database"]["backup"]["stat"] = full.manifest.read_database_snapshot(backup)[1]
    if expected_state == "new":
        full_journal["database"]["candidate"]["binding"]["sha256"] = old["binding"]["sha256"]
        full_journal["target"]["manifest"]["database"]["sha256"] = old["binding"]["sha256"]
        full_journal["database"]["stage"]["sha256"] = old["binding"]["sha256"]
        full_journal["manifest"]["sha256"] = hashlib.sha256(
            full.manifest._encode(full_journal["target"]["manifest"])).hexdigest()
    stage = Path(full_journal["database"][stage_name]["path"])
    shutil.copy2(live, stage)
    full_journal["database"][stage_name]["stat"] = full.manifest.read_database_snapshot(stage)[1]
    os.replace(stage, live)
    state, observed = full.classify_database(full_journal)
    assert state == expected_state and observed is not None
    recorded_name = "promoted_stat" if expected_state == "new" else "restored_stat"
    full_journal["database"][recorded_name] = observed
    original_fsync = os.fsync
    stopped = []
    monkeypatch.setattr(full, "_all_readers_stopped", lambda *_args, **_kwargs: stopped.append(True))
    replay = full._promote_database if expected_state == "new" else full._restore_database

    def fail_directory(fd: int) -> None:
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError(errno.EIO, "synthetic directory sync failure")
        original_fsync(fd)

    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", fail_directory)
        with pytest.raises(full.FullError, match="could not be synced"):
            replay(tmp_path, full_journal, compose_path=Path("/unused-compose"))
    assert stopped == [True]
    assert full.classify_database(full_journal) == (expected_state, observed)
    synced = []

    def track_directory(fd: int) -> None:
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            synced.append(os.readlink(f"/proc/self/fd/{fd}"))
        original_fsync(fd)

    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", track_directory)
        replay(tmp_path, full_journal, compose_path=Path("/unused-compose"))
    assert synced == [str(live.parent)]
    assert stopped == [True, True, True]
    assert full.classify_database(full_journal) == (expected_state, observed)


def test_disjoint_rollback_source_gets_only_its_bound_cross_mount(tmp_path: Path) -> None:
    old_dir, new_dir = tmp_path / "old", tmp_path / "new"
    old_dir.mkdir()
    new_dir.mkdir()
    source = new_dir / "replies.json"
    source.write_text("{}", encoding="ascii")
    identifier = "20261106T110000Z-" + "3" * 32
    journal = {"kind": "component-full", "phase": "rollback-copyback", "transaction_id": identifier,
               "migrations": {"items": [{"old_target_path": str(old_dir / "replies.json"),
                                          "new_target_path": str(source)}]}}
    snapshot = {"mounts": [{"host": str(old_dir), "container": "/app/state", "read_only": False}]}
    mapped, mounts = state._probe_path(journal, snapshot, str(source))
    assert mapped.startswith("/run/wuwaterm-full-cross-" + identifier + "-")
    extra = next(item for item in mounts if item["host"] == str(new_dir))
    assert extra["read_only"] is True and extra["inode"] == new_dir.stat().st_ino
    with pytest.raises(state.StateError, match="read-only"):
        state._probe_path(journal, snapshot, str(source), writable=True)
    with pytest.raises(state.StateError):
        state._probe_path(journal, snapshot, str(new_dir / "other.json"))
    journal["phase"] = "state-migrate"
    with pytest.raises(state.StateError):
        state._probe_path(journal, snapshot, str(source))


@pytest.mark.parametrize("mutate", [
    lambda j: j["predecessor"].update(journal_sha256="bad"),
    lambda j: j["source"].pop("compose"),
    lambda j: j["database"]["candidate"].update(path=".deployments/other.db"),
    lambda j: j["database"]["candidate"]["verification"].update(exact_hits_exit=1),
    lambda j: j["database"]["backup"].update(path="data/deployment-backups/other.db"),
    lambda j: j["database"]["backup"]["permissions"].update(mode=0o644),
    lambda j: j["database"]["stage"].update(path="/tmp/other.db"),
    lambda j: j["target"]["containers"]["api"].update(id="f" * 64),
    lambda j: j["pointers"]["target"][".deploy_current"].update(bytes="bad\n"),
    lambda j: j.update(status="committed", phase="committed"),
    lambda j: j.update(unknown=True),
])
def test_full_journal_refuses_unbound_or_changed_fields(full_journal: dict, mutate) -> None:
    # Avoid aliasing permissions or manifest dictionaries across mutation targets.
    altered = copy.deepcopy(full_journal)
    altered["database"]["backup"]["permissions"] = copy.deepcopy(altered["database"]["backup"]["permissions"])
    mutate(altered)
    with pytest.raises(full.FullError):
        full.validate_journal(altered)


def test_runtime_to_full_handoff_requires_exact_immutable_archive(tmp_path: Path, full_journal: dict) -> None:
    fixture_root = tmp_path / "other"
    fixture_root.mkdir()
    previous = runtime_fixture.__wrapped__(fixture_root)
    current = full_journal["before"]["manifest"]
    identifier = current["deployment_id"]
    previous.update(transaction_id=identifier, action="adopt", status="committed", phase="committed", selection=[])
    previous["before"]["topology"] = copy.deepcopy(current["components"])
    previous["before"]["containers"] = copy.deepcopy(full_journal["before"]["containers"])
    previous["target"] = {"manifest": copy.deepcopy(current), "containers": copy.deepcopy(previous["before"]["containers"])}
    previous["database"] = {key: copy.deepcopy(full_journal["database"]["old"][key]) for key in ("binding", "stat")}
    previous["pointers"]["target"][".deploy_current"]["bytes"] = identifier + "\n"
    previous["manifest"] = {"deployment_id": identifier, "path": f".deployments/products/{identifier}.json",
                            "sha256": hashlib.sha256(full.manifest._encode(current)).hexdigest()}
    runtime.validate_journal(previous)
    raw = full.manifest._encode(previous)
    full_journal["predecessor"] = runtime.predecessor_reference("runtime", identifier, raw)
    with full.manifest._directory(tmp_path, (".deployments", "component-runtime-history"), create=True) as directory:
        full.manifest._write_file(directory, identifier + ".json", raw, reuse=False)
    full.verify_handoff(tmp_path, successor_kind="full", successor=full_journal,
                        predecessor=previous, predecessor_raw=raw)
    full.verify_predecessor(tmp_path, successor_kind="full", successor=full_journal)
    archive = tmp_path / full_journal["predecessor"]["archive_path"]
    archive.chmod(0o600)
    with pytest.raises(full.FullError, match="cannot be verified"):
        full.verify_predecessor(tmp_path, successor_kind="full", successor=full_journal)


def test_cross_kind_handoff_syncs_successor_before_removing_predecessor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    directory = tmp_path / ".deployments"
    directory.mkdir()
    previous = directory / runtime.JOURNAL_NAME
    successor = directory / full.JOURNAL_NAME
    previous.write_bytes(b"exact predecessor")
    successor.write_bytes(b"exact successor")
    kwargs = {"previous_name": runtime.JOURNAL_NAME, "previous_raw": b"exact predecessor",
              "successor_name": full.JOURNAL_NAME, "successor_raw": b"exact successor"}
    original = os.fsync

    def fail_before_unlink(fd: int) -> None:
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError(errno.EIO, "synthetic directory sync failure")
        original(fd)

    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", fail_before_unlink)
        with pytest.raises(full.manifest.ManifestError, match="synthetic directory sync failure") as error:
            full._sync_handoff_markers(tmp_path, **kwargs)
        assert isinstance(error.value.__cause__, OSError) and error.value.__cause__.errno == errno.EIO
    assert previous.read_bytes() == b"exact predecessor" and successor.read_bytes() == b"exact successor"
    calls = []

    def fail_after_unlink(fd: int) -> None:
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            calls.append(os.readlink(f"/proc/self/fd/{fd}"))
            if len(calls) == 2:
                raise OSError(errno.EIO, "synthetic post-unlink sync failure")
        original(fd)

    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", fail_after_unlink)
        with pytest.raises(full.manifest.ManifestError, match="synthetic post-unlink sync failure") as error:
            full._sync_handoff_markers(tmp_path, **kwargs)
        assert isinstance(error.value.__cause__, OSError) and error.value.__cause__.errno == errno.EIO
    assert calls == [str(directory), str(directory)] and not previous.exists()
    assert successor.read_bytes() == b"exact successor"
    full._sync_handoff_markers(tmp_path, **{**kwargs, "previous_raw": None})
    assert successor.read_bytes() == b"exact successor" and not previous.exists()


@pytest.mark.parametrize("position", ["before-link", "after-link"])
def test_full_successor_publication_has_one_link_after_process_death(tmp_path: Path, position: str) -> None:
    directory = tmp_path / ".deployments"
    directory.mkdir()
    previous = directory / runtime.JOURNAL_NAME
    previous.write_bytes(b"exact predecessor")
    code = r'''
import os,signal,sys
sys.path.insert(0,sys.argv[1]); import component_full as full
directory=os.open(sys.argv[2],os.O_RDONLY|os.O_DIRECTORY|os.O_CLOEXEC); original=os.link
def paused(*args,**kwargs):
 if sys.argv[3]=='before-link': os.kill(os.getpid(),signal.SIGSTOP)
 original(*args,**kwargs)
 if sys.argv[3]=='after-link': os.kill(os.getpid(),signal.SIGSTOP)
os.link=paused
full._publish_initial_full_journal(directory,b'exact successor')
'''
    command = [sys.executable, "-I", "-B", "-c", code, str(Path(full.__file__).resolve().parent),
               str(directory), position]
    child = subprocess.Popen(command, env={"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"},
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            waited, status = os.waitpid(child.pid, os.WNOHANG | os.WUNTRACED)
            if waited:
                assert os.WIFSTOPPED(status), "successor publisher exited before its link boundary"
                break
            time.sleep(0.01)
        else:
            raise AssertionError("successor publisher did not reach its link boundary")
        os.kill(child.pid, signal.SIGKILL)
        assert child.wait(timeout=10) == -signal.SIGKILL
    finally:
        if child.returncode is None:
            child.kill()
            child.wait(timeout=10)
        child.communicate(timeout=10)
    target = directory / full.JOURNAL_NAME
    assert previous.read_bytes() == b"exact predecessor"
    assert {entry.name for entry in directory.iterdir()} == (
        {runtime.JOURNAL_NAME, full.JOURNAL_NAME} if position == "after-link" else {runtime.JOURNAL_NAME})
    if position == "after-link":
        assert target.read_bytes() == b"exact successor" and target.stat().st_nlink == 1
        assert target.stat().st_mode & 0o777 == 0o600
        full._sync_handoff_markers(tmp_path, previous_name=runtime.JOURNAL_NAME,
                                   previous_raw=b"exact predecessor", successor_name=full.JOURNAL_NAME,
                                   successor_raw=b"exact successor")
        assert target.read_bytes() == b"exact successor" and not previous.exists()


def test_full_to_runtime_handoff_checks_successor_preimage(tmp_path: Path, full_journal: dict) -> None:
    previous = copy.deepcopy(full_journal)
    previous.update(status="committed", phase="committed")
    stat = previous["database"]["old"]["stat"]
    previous["database"]["backup"]["stat"] = stat
    previous["database"]["stage"]["stat"] = stat
    previous["database"]["promoted_stat"] = stat
    absent = {"present": False, "sha256": None, "stat": None}
    compatible = {"raw_sha256": None, "old_canonical_sha256": None, "new_canonical_sha256": None,
                  "old_writeable": True, "clock": 1}
    previous["migrations"] = {"status": "applied", "items": [
        {"kind": kind, "action": "none", "old_effective_path": "/app/state/" + kind,
         "new_effective_path": "/app/state/" + kind, "old_target_path": "/srv/state/" + kind,
         "new_target_path": "/srv/state/" + kind, "old_legacy_path": None, "new_legacy_path": None,
         "old_preimage": absent, "new_preimage": absent, "forward_stage": None, "forward_stage_preimage": None,
         "created": None, "compatibility": compatible,
         "rollback_compatibility": None, "copyback": None}
        for kind in ("chat-settings", "channel-replies")
    ]}
    fixture_root = tmp_path / "other"
    fixture_root.mkdir()
    successor = runtime_fixture.__wrapped__(fixture_root)
    identifier = "20261106T120000Z-" + "3" * 32
    successor.update(schema_version=4, transaction_id=identifier, source=copy.deepcopy(previous["source"]))
    current = copy.deepcopy(previous["target"]["manifest"])
    target = copy.deepcopy(current)
    target["deployment_id"] = identifier
    successor["before"] = {"manifest": current, "topology": copy.deepcopy(current["components"]),
                           "containers": copy.deepcopy(previous["target"]["containers"])}
    records = copy.deepcopy(successor["before"]["containers"])
    records["api"].update(id=None, name=None, started_at=None, restart_count=None, transaction_label=identifier)
    successor["target"] = {"manifest": target, "containers": records}
    successor["database"]["binding"] = copy.deepcopy(current["database"])
    successor["pointers"]["old"] = copy.deepcopy(previous["pointers"]["target"])
    successor["pointers"]["target"][".deploy_current"]["bytes"] = identifier + "\n"
    successor["manifest"] = {"deployment_id": identifier, "path": f".deployments/products/{identifier}.json",
                             "sha256": hashlib.sha256(full.manifest._encode(target)).hexdigest()}
    raw = full.manifest._encode(previous)
    successor["predecessor"] = runtime.predecessor_reference("full", previous["transaction_id"], raw)
    with full.manifest._directory(tmp_path, (".deployments", "component-full-history"), create=True) as directory:
        full.manifest._write_file(directory, previous["transaction_id"] + ".json", raw, reuse=False)
    full.verify_handoff(tmp_path, successor_kind="runtime", successor=successor,
                        predecessor=previous, predecessor_raw=raw)
    full.verify_predecessor(tmp_path, successor_kind="runtime", successor=successor)
    successor["before"]["containers"]["telegram"]["id"] = "f" * 64
    successor["target"]["containers"]["telegram"]["id"] = "f" * 64
    with pytest.raises(full.FullError, match="container binding differs"):
        full.verify_handoff(tmp_path, successor_kind="runtime", successor=successor,
                            predecessor=previous, predecessor_raw=raw)


def _null_adoption_pair(tmp_path: Path) -> tuple[dict, dict]:
    """Build two complete runtime records around an unadopted winner."""
    previous = copy.deepcopy(runtime_fixture.__wrapped__(tmp_path))
    previous.update(schema_version=4, action="adopt", selection=[], predecessor=None,
                    status="rolled_back", phase="rolled-back")
    digest = "d" * 64
    previous["source"]["compose"] = {"path": f".deployments/component-compose-{digest}", "sha256": digest}
    previous["target"]["containers"] = copy.deepcopy(previous["before"]["containers"])
    _retarget_adoption(previous, "20261106T100000Z-" + "1" * 32)
    runtime.validate_journal(previous)
    successor = copy.deepcopy(previous)
    successor.update(status="active", phase="prepared")
    _retarget_adoption(successor, "20261106T110000Z-" + "2" * 32)
    successor["predecessor"] = runtime.predecessor_reference(
        "runtime", previous["transaction_id"], full.manifest._encode(previous))
    runtime.validate_journal(successor)
    return previous, successor


def _retarget_adoption(record: dict, identifier: str) -> None:
    record["transaction_id"] = identifier
    record["target"]["manifest"]["deployment_id"] = identifier
    record["pointers"]["target"][".deploy_current"]["bytes"] = identifier + "\n"
    record["manifest"] = {"deployment_id": identifier, "path": f".deployments/products/{identifier}.json",
                          "sha256": hashlib.sha256(full.manifest._encode(record["target"]["manifest"])).hexdigest()}


def _archive_runtime(root: Path, previous: dict) -> bytes:
    raw = full.manifest._encode(previous)
    with full.manifest._directory(root, (".deployments", "component-runtime-history"), create=True) as directory:
        full.manifest._write_file(directory, previous["transaction_id"] + ".json", raw, reuse=False)
    return raw


def _different_adoption_source(record: dict) -> None:
    source = record["source"]
    source.update(commit="c" * 40, tree="d" * 40, tool_bytes_sha256="e" * 64)
    source_id = runtime.source_tool_identity(source["commit"], source["tree"], source["tool_bytes_sha256"])
    source["source_tool_sha256"] = source_id
    source["capsule"]["path"] = ".deployments/component-source-" + source_id
    source["bootstrap"]["path"] = ".deployments/component-bootstrap-" + source_id
    source["compose"] = {"path": ".deployments/component-compose-" + "f" * 64, "sha256": "f" * 64}
    record["target"]["manifest"]["operations"].update(source_commit=source["commit"], source_tree=source["tree"],
                                                     source_tool_sha256=source_id)
    record["pointers"]["target"][".deploy_commit"]["bytes"] = source["commit"] + "\n"
    _retarget_adoption(record, record["transaction_id"])


@pytest.mark.parametrize("status,phase", [("active", "prepared"), ("unresolved", "prepared"),
                                         ("rolled_back", "rolled-back"), ("committed", "committed")])
def test_rolled_back_unadopted_handoff_accepts_lifecycle_and_fresh_observations(
    tmp_path: Path, status: str, phase: str,
) -> None:
    previous, successor = _null_adoption_pair(tmp_path)
    raw = _archive_runtime(tmp_path, previous)
    successor.update(status=status, phase=phase)
    _different_adoption_source(successor)
    for location in (successor["before"]["containers"], successor["target"]["containers"]):
        location["api"].update(running=False, started_at="2026-11-06T12:00:00.123456789Z", restart_count=7)
    runtime.validate_journal(successor)
    assert successor["source"] != previous["source"]
    full.verify_handoff(tmp_path, successor_kind="runtime", successor=successor,
                        predecessor=previous, predecessor_raw=raw)
    full.verify_predecessor(tmp_path, successor_kind="runtime", successor=successor)


@pytest.mark.parametrize("change", ["topology", "provenance", "recipe-reference", "database", "database-stat",
                                    "api-identity", "old-pointer", "component-absent", "container-id",
                                    "container-image", "container-project", "container-service", "container-name",
                                    "container-label"])
def test_rolled_back_unadopted_handoff_refuses_changed_preimage(tmp_path: Path, change: str) -> None:
    previous, successor = _null_adoption_pair(tmp_path)
    raw = _archive_runtime(tmp_path, previous)
    topology = successor["before"]["topology"]
    if change == "topology":
        topology["api"]["version"] = "0.7.1"
        topology["api"]["core"]["version"] = "0.7.1"
    elif change == "provenance":
        topology["api"]["provenance"]["build_receipt_sha256"] = "f" * 64
    elif change == "recipe-reference":
        topology["api"]["recipe"].update(sha256="f" * 64, snapshot_path=".deployments/product-recipes/" + "f" * 64 + ".json")
    elif change == "database":
        successor["database"]["binding"]["sha256"] = "f" * 64
        successor["target"]["manifest"]["database"] = copy.deepcopy(successor["database"]["binding"])
    elif change == "database-stat":
        successor["database"]["stat"]["inode"] += 1
    elif change == "api-identity":
        successor["api_identity"]["inode"] += 1
        successor["target"]["manifest"]["api_identity"] = copy.deepcopy(successor["api_identity"])
    elif change == "old-pointer":
        successor["pointers"]["old"][".deploy_commit"] = {"present": False, "bytes": None}
    elif change == "component-absent":
        topology["api"] = None
        successor["api_identity"] = None
        successor["target"]["manifest"]["api_identity"] = None
        successor["before"]["containers"]["api"] = None
        successor["target"]["containers"]["api"] = None
    elif change in ("container-image", "container-project", "container-service"):
        if change == "container-image":
            key, value = "image_id", "sha256:" + "f" * 64
            topology["api"]["image"].update(id=value, digest=value)
        else:
            key = change.removeprefix("container-")
            value = "different-" + key
            topology["api"]["recipe"][key] = value
        for location in (successor["before"]["containers"], successor["target"]["containers"]):
            location["api"][key] = value
    else:
        key, value = {"container-id": ("id", "f" * 64), "container-name": ("name", "other-api"),
                      "container-label": ("transaction_label", "20261106T090000Z-" + "3" * 32)}[change]
        for location in (successor["before"]["containers"], successor["target"]["containers"]):
            location["api"][key] = value
    successor["target"]["manifest"]["components"] = copy.deepcopy(topology)
    _retarget_adoption(successor, successor["transaction_id"])
    runtime.validate_journal(successor)
    with pytest.raises(full.FullError, match="preimage differs|container binding differs"):
        full.verify_handoff(tmp_path, successor_kind="runtime", successor=successor,
                            predecessor=previous, predecessor_raw=raw)
    with pytest.raises(full.FullError, match="preimage differs|container binding differs"):
        full.verify_predecessor(tmp_path, successor_kind="runtime", successor=successor)


@pytest.mark.parametrize("change", ["active", "schema2", "schema3", "update"])
def test_null_handoff_refuses_other_predecessor_records(tmp_path: Path, change: str) -> None:
    previous, successor = _null_adoption_pair(tmp_path)
    if change == "active":
        previous.update(status="active", phase="prepared")
    elif change.startswith("schema"):
        previous["schema_version"] = int(change[-1])
        previous.pop("predecessor")
        if change == "schema2":
            previous["source"].pop("compose")
    else:
        previous.update(action="update", selection=["api"])
        previous["target"]["containers"]["api"].update(id=None, name=None, started_at=None,
                                                         restart_count=None, transaction_label=previous["transaction_id"])
        previous["schema_version"] = 3
        previous.pop("predecessor")
    runtime.validate_journal(previous)
    raw = _archive_runtime(tmp_path, previous)
    successor["predecessor"] = runtime.predecessor_reference("runtime", previous["transaction_id"], raw)
    with pytest.raises(full.FullError):
        full.verify_handoff(tmp_path, successor_kind="runtime", successor=successor,
                            predecessor=previous, predecessor_raw=raw)


@pytest.mark.parametrize("damage", ["missing", "changed", "writable"])
def test_null_handoff_requires_exact_immutable_archive(tmp_path: Path, damage: str) -> None:
    previous, successor = _null_adoption_pair(tmp_path)
    if damage != "missing":
        _archive_runtime(tmp_path, previous)
        archive = tmp_path / successor["predecessor"]["archive_path"]
        archive.chmod(0o600)
        if damage == "changed":
            archive.write_bytes(full.manifest._encode(previous) + b" ")
            archive.chmod(0o400)
    with pytest.raises(full.FullError):
        full.verify_predecessor(tmp_path, successor_kind="runtime", successor=successor)


def test_null_handoff_repeated_failures_and_committed_retry_to_update(tmp_path: Path) -> None:
    first, second = _null_adoption_pair(tmp_path)
    _archive_runtime(tmp_path, first)
    second.update(status="rolled_back", phase="rolled-back")
    second_raw = _archive_runtime(tmp_path, second)
    full.verify_predecessor(tmp_path, successor_kind="runtime", successor=second)
    third = copy.deepcopy(second)
    third.update(status="active", phase="prepared")
    _retarget_adoption(third, "20261106T120000Z-" + "3" * 32)
    third["predecessor"] = runtime.predecessor_reference("runtime", second["transaction_id"], second_raw)
    full.verify_predecessor(tmp_path, successor_kind="runtime", successor=third)
    third.update(status="committed", phase="committed")
    third_raw = _archive_runtime(tmp_path, third)
    update = copy.deepcopy(third)
    update.update(status="active", phase="prepared", action="update", selection=["api"])
    _retarget_adoption(update, "20261106T130000Z-" + "4" * 32)
    update["before"] = {"manifest": copy.deepcopy(third["target"]["manifest"]),
                        "topology": copy.deepcopy(third["target"]["manifest"]["components"]),
                        "containers": copy.deepcopy(third["target"]["containers"])}
    update["target"]["containers"]["api"].update(id=None, name=None, started_at=None, restart_count=None,
                                                  transaction_label=update["transaction_id"])
    update["pointers"]["old"] = copy.deepcopy(third["pointers"]["target"])
    update["predecessor"] = runtime.predecessor_reference("runtime", third["transaction_id"], third_raw)
    runtime.validate_journal(update)
    full.verify_predecessor(tmp_path, successor_kind="runtime", successor=update)


def test_null_handoff_refuses_runtime_update_and_full_successors(tmp_path: Path, full_journal: dict) -> None:
    fixture_root = tmp_path / "adoption"
    fixture_root.mkdir()
    previous, successor = _null_adoption_pair(fixture_root)
    raw = _archive_runtime(tmp_path, previous)
    update = copy.deepcopy(successor)
    update.update(action="update", selection=["api"])
    update["before"] = {"manifest": copy.deepcopy(previous["target"]["manifest"]),
                        "topology": copy.deepcopy(previous["target"]["manifest"]["components"]),
                        "containers": copy.deepcopy(previous["target"]["containers"])}
    update["target"]["containers"]["api"].update(id=None, name=None, started_at=None, restart_count=None,
                                                  transaction_label=update["transaction_id"])
    update["pointers"]["old"] = copy.deepcopy(previous["pointers"]["target"])
    runtime.validate_journal(update)
    with pytest.raises(full.FullError):
        full.verify_handoff(tmp_path, successor_kind="runtime", successor=update,
                            predecessor=previous, predecessor_raw=raw)
    full_journal["predecessor"] = runtime.predecessor_reference("runtime", previous["transaction_id"], raw)
    full.validate_journal(full_journal)
    with pytest.raises(full.FullError):
        full.verify_handoff(tmp_path, successor_kind="full", successor=full_journal,
                            predecessor=previous, predecessor_raw=raw)


def _v5_preimage(sha: str | None = "a" * 64) -> dict:
    return ({"present": False, "sha256": None, "stat": None} if sha is None else
            {"present": True, "sha256": sha, "stat": {"device": 1, "inode": 2, "size": 1,
                                                      "mtime_ns": 3, "ctime_ns": 4}})


def _v5_compatibility(raw: str = "a" * 64) -> dict:
    return {"raw_sha256": raw, "old_canonical_sha256": "b" * 64, "new_canonical_sha256": "b" * 64,
            "old_writeable": True, "clock": 7}


def _v5_item(kind: str = "chat-settings", action: str = "copy-if-absent", **changes) -> dict:
    copy_pending = action == "copy-if-absent"
    item = {
        "kind": kind, "action": action,
        "old_effective_path": f"/app/data/{kind}", "new_effective_path": f"/app/data/{kind}",
        "old_target_path": f"/srv/w/data/{kind}", "new_target_path": f"/srv/w/data/{kind}",
        "old_legacy_path": f"/srv/w/data/legacy-{kind}" if copy_pending else None,
        "new_legacy_path": f"/srv/w/data/legacy-{kind}" if copy_pending else None,
        "old_preimage": None, "new_preimage": None, "legacy_preimage": None,
        "compatibility": None, "rollback_compatibility": None,
    }
    item.update(changes)
    return item


def _legacy_component(component: dict) -> dict:
    """Restate a schema-2 fixture component as the legacy image schema 3 allows."""
    restated = copy.deepcopy(component)
    revision = restated["source"]["revision_claim"]
    restated["image"]["revision"] = revision
    restated["core"] = {**restated["core"], "revision_claim": revision}
    restated["provenance"] = {"kind": "legacy-image", "legacy_manifest_sha256": "e" * 64,
                              "wheel_identity": "unavailable", "lock_identity": "unavailable"}
    return restated


def _schema5_journal(full_journal: dict, *, status: str = "active", phase: str = "prepared",
                     migrations: dict | None = None) -> dict:
    journal = copy.deepcopy(full_journal)
    journal["schema_version"] = 5
    journal["status"] = status
    journal["phase"] = phase
    for name in ("before", "target"):
        if journal[name]["manifest"] is not None:
            journal[name]["manifest"]["schema_version"] = 3
            journal[name]["manifest"]["components"] = {
                key: None if value is None else _legacy_component(value)
                for key, value in journal[name]["manifest"]["components"].items()}
    journal["before"]["topology"] = copy.deepcopy(journal["before"]["manifest"]["components"])
    journal["manifest"]["sha256"] = hashlib.sha256(manifest._encode(journal["target"]["manifest"])).hexdigest()
    journal["migrations"] = migrations or {"status": "pending", "items": []}
    return journal


def test_full_schemas_three_four_five_stay_readable_and_six_is_refused(full_journal: dict) -> None:
    assert full.validate_journal(copy.deepcopy(full_journal))["schema_version"] == 3
    four = copy.deepcopy(full_journal)
    four["schema_version"] = 4
    assert full.validate_journal(four)["schema_version"] == 4
    five = _schema5_journal(full_journal)
    assert full.validate_journal(five)["schema_version"] == 5
    assert full.SCHEMA_VERSION == 5 and full.FULL4_SCHEMA_VERSION == 4 and full.PREVIOUS_SCHEMA_VERSION == 3
    for bad in (2, 6):
        altered = copy.deepcopy(full_journal)
        altered["schema_version"] = bad
        with pytest.raises(full.FullError):
            full.validate_journal(altered)


def test_schema5_migrations_record_preimages_without_any_copy_claim(full_journal: dict) -> None:
    applied = {"status": "applied", "items": [
        _v5_item("chat-settings", old_preimage=_v5_preimage(), new_preimage=_v5_preimage(None),
                 legacy_preimage=_v5_preimage(), compatibility=_v5_compatibility()),
        _v5_item("channel-replies", action="none", old_preimage=_v5_preimage(),
                 new_preimage=_v5_preimage(), compatibility=_v5_compatibility())]}
    assert full.validate_journal(_schema5_journal(full_journal, migrations=applied))["migrations"]["status"] == "applied"
    # Every staging, created-target and copy-back field is outside schema 5.
    for field, value in (("forward_stage", "/srv/w/data/.stage"), ("forward_stage_preimage", _v5_preimage()),
                         ("created", {"sha256": "c" * 64, "stat": {"device": 1, "inode": 2, "size": 1,
                                                                   "mtime_ns": 3, "ctime_ns": 4}}),
                         ("copyback", {"phase": "intent"})):
        stamped = {"status": "applied", "items": [
            _v5_item("chat-settings", old_preimage=_v5_preimage(), new_preimage=_v5_preimage(None),
                     legacy_preimage=_v5_preimage(), compatibility=_v5_compatibility(), **{field: value}),
            _v5_item("channel-replies", action="none", old_preimage=_v5_preimage(),
                     new_preimage=_v5_preimage(), compatibility=_v5_compatibility())]}
        with pytest.raises(full.FullError):
            full.validate_journal(_schema5_journal(full_journal, migrations=stamped))
    # A changed effective or target path is relocation, not a preserved state.
    for key, value in (("new_target_path", "/srv/w/state/chat-settings"),
                       ("new_effective_path", "/app/state/chat-settings")):
        relocated = {"status": "planned", "items": [
            _v5_item("chat-settings", old_preimage=_v5_preimage(), new_preimage=_v5_preimage(),
                     compatibility=_v5_compatibility(), **{key: value}),
            _v5_item("channel-replies", action="none", old_preimage=_v5_preimage(),
                     new_preimage=_v5_preimage(), compatibility=_v5_compatibility())]}
        with pytest.raises(full.FullError, match="relocation"):
            full.validate_journal(_schema5_journal(full_journal, migrations=relocated))
    # Applied state needs the stopped preimages and the reader comparison.
    incomplete = {"status": "applied", "items": [
        _v5_item("chat-settings", action="none", old_preimage=_v5_preimage(), new_preimage=_v5_preimage()),
        _v5_item("channel-replies", action="none", old_preimage=_v5_preimage(),
                 new_preimage=_v5_preimage(), compatibility=_v5_compatibility())]}
    with pytest.raises(full.FullError):
        full.validate_journal(_schema5_journal(full_journal, migrations=incomplete))
    # A pending native copy needs an absent target and a present legacy file.
    restated = {"status": "applied", "items": [
        _v5_item("chat-settings", old_preimage=_v5_preimage(), new_preimage=_v5_preimage(),
                 legacy_preimage=_v5_preimage(), compatibility=_v5_compatibility()),
        _v5_item("channel-replies", action="none", old_preimage=_v5_preimage(),
                 new_preimage=_v5_preimage(), compatibility=_v5_compatibility())]}
    with pytest.raises(full.FullError):
        full.validate_journal(_schema5_journal(full_journal, migrations=restated))


def test_schema5_rollback_keeps_progressed_state_with_native_evidence(full_journal: dict) -> None:
    restored = {"status": "restored", "items": [
        _v5_item("chat-settings", old_preimage=_v5_preimage(), new_preimage=_v5_preimage(None),
                 legacy_preimage=_v5_preimage(), compatibility=_v5_compatibility(),
                 rollback_compatibility=_v5_compatibility()),
        _v5_item("channel-replies", action="validate-existing", old_preimage=_v5_preimage(),
                 new_preimage=_v5_preimage(), compatibility=_v5_compatibility(),
                 rollback_compatibility=_v5_compatibility())]}
    journal = _schema5_journal(full_journal, status="rolled_back", phase="rolled-back", migrations=restored)
    assert full.validate_journal(journal)["migrations"]["status"] == "restored"
    # A rollback that kept bytes must prove the old reader accepts them.
    missing = copy.deepcopy(restored)
    missing["items"][1]["rollback_compatibility"] = None
    with pytest.raises(full.FullError, match="no native evidence"):
        full.validate_journal(_schema5_journal(full_journal, status="rolled_back", phase="rolled-back",
                                               migrations=missing))
    # A native-pending copy that never happened has no bytes to compare.
    nothing = {"status": "restored", "items": [
        _v5_item("chat-settings", old_preimage=_v5_preimage(), new_preimage=_v5_preimage(None),
                 legacy_preimage=_v5_preimage(), compatibility=_v5_compatibility()),
        _v5_item("channel-replies", action="none", old_preimage=_v5_preimage(),
                 new_preimage=_v5_preimage(), compatibility=_v5_compatibility(),
                 rollback_compatibility=_v5_compatibility())]}
    assert full.validate_journal(_schema5_journal(full_journal, status="rolled_back", phase="rolled-back",
                                                  migrations=nothing))["status"] == "rolled_back"
    # Copy-back is a FULL4 phase and cannot be claimed by schema 5.
    with pytest.raises(full.FullError):
        full.validate_journal(_schema5_journal(full_journal, status="rolled_back", phase="rolled-back",
                                               migrations={"status": "copyback", "items": restored["items"]}))
    # A committed schema-5 record needs the reader comparison, not a copy ledger.
    committed = {"status": "applied", "items": [
        _v5_item("chat-settings", old_preimage=_v5_preimage(), new_preimage=_v5_preimage(None),
                 legacy_preimage=_v5_preimage(), compatibility=_v5_compatibility()),
        _v5_item("channel-replies", action="none", old_preimage=_v5_preimage(),
                 new_preimage=_v5_preimage(), compatibility=_v5_compatibility())]}
    record = _schema5_journal(full_journal, status="committed", phase="committed", migrations=committed)
    record["database"]["backup"]["stat"] = record["database"]["old"]["stat"]
    record["database"]["stage"]["stat"] = record["database"]["old"]["stat"]
    record["database"]["promoted_stat"] = record["database"]["old"]["stat"]
    assert full.validate_journal(record)["status"] == "committed"


def test_schema5_journal_observations_only_grow(full_journal: dict) -> None:
    # The first plan may fill an empty pending record; after that only evidence
    # appears.
    full._advance_migrations_v5({"status": "pending", "items": []},
                                {"status": "planned", "items": [
                                    _v5_item("chat-settings"), _v5_item("channel-replies", action="none")]})
    planned = {"status": "planned", "items": [
        _v5_item("chat-settings", new_preimage=_v5_preimage(None)),
        _v5_item("channel-replies", action="none")]}
    applied = copy.deepcopy(planned)
    applied["status"] = "applied"
    for item in applied["items"]:
        item["old_preimage"] = _v5_preimage()
        item["new_preimage"] = _v5_preimage(None) if item["action"] == "copy-if-absent" else _v5_preimage()
        item["compatibility"] = _v5_compatibility()
        if item["action"] == "copy-if-absent":
            item["legacy_preimage"] = _v5_preimage()
    full._advance_migrations_v5(planned, applied)
    # A path, action or recorded observation may not change afterwards.
    for change in (lambda value: value["items"][0].update(new_target_path="/srv/w/state/x"),
                   lambda value: value["items"][0].update(old_preimage=_v5_preimage("c" * 64)),
                   lambda value: value["items"][0].update(legacy_preimage=None)):
        altered = copy.deepcopy(applied)
        change(altered)
        with pytest.raises(full.FullError):
            full._advance_migrations_v5(applied, altered)


def test_full_request_requires_one_artifact_per_selected_component() -> None:
    assert full._prepare_request({"selection": "both", "artifacts": {"api": "/a.json", "telegram": "/b.json"},
                                  "recipes": {}})[0] == ["api", "telegram"]
    assert full._prepare_request({"selection": "none", "artifacts": {}, "recipes": {}})[0] == []
    for bad in ({"selection": "api", "artifacts": {}, "recipes": {}},
                {"selection": "api", "artifacts": {"api": "/a.json", "telegram": "/b.json"}, "recipes": {}},
                {"selection": "api", "artifacts": {"api": "/a.json"}, "recipes": {"telegram": {}}},
                {"selection": "none", "artifacts": {"api": "/a.json"}, "recipes": {}},
                {"selection": "telegram", "receipts": {"telegram": "a" * 64}, "artifacts": {}, "recipes": {}}):
        with pytest.raises(full.FullError):
            full._prepare_request(bad)


@pytest.mark.parametrize("status", ["applied", "planned"])
def test_schema5_progressed_state_follows_a_retained_reply_link(tmp_path: Path, full_journal: dict,
                                                                monkeypatch: pytest.MonkeyPatch,
                                                                status: str) -> None:
    """A rollback compares the file a link names and never re-points the entry."""
    state_dir = tmp_path / "state"
    (state_dir / "refs").mkdir(parents=True)
    (state_dir / "refs" / "settings.json").write_bytes(b'{"allowed":[1]}')
    (state_dir / "refs" / "replies.json").write_bytes(b'{"channel":"c"}\n')
    settings = state_dir / "refs" / "settings.json"
    entry = state_dir / "channel_replies.json"
    entry.symlink_to("/app/state/refs/replies.json")
    recipe = {"mounts": [{"host": str(state_dir), "container": "/app/state", "read_only": False}]}
    # component_full imports its siblings through sys.path, so the top-level
    # module objects are the ones the verifier calls.
    import component_state as plain_state  # noqa: PLC0415
    import component_transaction as plain_transaction  # noqa: PLC0415

    journal = _schema5_journal(full_journal, phase="rollback-stop-readers")
    journal["migrations"] = {"status": status, "items": [
        _v5_item("chat-settings", "validate-existing", old_target_path=str(settings),
                 new_target_path=str(settings), old_preimage=_v5_preimage(), new_preimage=_v5_preimage(),
                 compatibility=_v5_compatibility()),
        _v5_item("channel-replies", "validate-existing", old_target_path=str(entry),
                 new_target_path=str(entry), old_preimage=_v5_preimage(), new_preimage=_v5_preimage(),
                 compatibility=_v5_compatibility())]}
    plans = tuple({"kinds": {item["kind"]: {"mapped_target": item["new_target_path"],
                                            "mapped_legacy": None, "migration": item["action"]}
                             for item in journal["migrations"]["items"]}} for _ in range(2))
    calls = []

    def canonical(root_path: Path, *, host_path: str, state_kind: str, **kwargs: object) -> dict:
        calls.append((host_path, state_kind))
        return {"raw_sha256": "a" * 64, "canonical_sha256": "a" * 64, "writer_can_replace": True}

    monkeypatch.setattr(full, "_guard_readers", lambda *args, **kwargs: None)
    monkeypatch.setattr(full, "_state_plans", lambda *args, **kwargs: plans)
    monkeypatch.setattr(full, "_write_journal", lambda *args, **kwargs: None)
    patch_transaction_operation(monkeypatch, plain_transaction, "_snapshot", lambda *args, **kwargs: recipe)
    monkeypatch.setattr(plain_state, "canonical", canonical)
    before = (entry.lstat().st_ino, os.readlink(entry), entry.lstat().st_mtime_ns)
    full._verify_progressed_state(tmp_path, journal, compose_path=tmp_path / "compose")
    # Both native readers parse the file the reply link names, so the entry is
    # handed to them exactly as planned and the rollback never re-points it.
    assert calls == [(str(settings), "chat-settings"), (str(settings), "chat-settings"),
                     (str(entry), "channel-replies"), (str(entry), "channel-replies")]
    assert (entry.lstat().st_ino, os.readlink(entry), entry.lstat().st_mtime_ns) == before
    assert journal["migrations"]["status"] == "restored"
    for item in journal["migrations"]["items"]:
        evidence = item["rollback_compatibility"]
        assert {key: value for key, value in evidence.items() if key != "clock"} == {
            "raw_sha256": "a" * 64, "old_canonical_sha256": "a" * 64, "new_canonical_sha256": "a" * 64,
            "old_writeable": True}
        assert type(evidence["clock"]) is int

    # A settings target that became a symlink is a shape the cutover never planned.
    settings.unlink()
    settings.symlink_to("/app/state/refs/other.json")
    with pytest.raises(full.FullError, match="settings target is a symlink"):
        full._verify_progressed_state(tmp_path, journal, compose_path=tmp_path / "compose")

    # A progressed target that disappeared is refused.
    settings.unlink()
    with pytest.raises(full.FullError, match="missing"):
        full._verify_progressed_state(tmp_path, journal, compose_path=tmp_path / "compose")


def test_schema5_full_retained_reply_symlink_resolves_and_progresses_end_to_end(
        tmp_path: Path, full_journal: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    """A schema-5 FULL journal with a retained reply symlink resolves through to the referent.

    ``state._state_probe_paths`` must resolve ``input_path`` to the referent
    regular file (``/app/state/refs/replies.json``) while leaving the writer as
    the symlink entry (``/app/state/channel_replies.json``).
    ``_snapshot_state_v5`` -> ``_migrate_state_v5`` -> ``_verify_progressed_state``
    all succeed end-to-end on the retained link without re-pointing or deleting it.
    """
    import component_state as plain_state  # noqa: PLC0415
    import component_transaction as plain_transaction  # noqa: PLC0415

    state_dir = tmp_path / "state"
    (state_dir / "refs").mkdir(parents=True)
    settings = state_dir / "refs" / "settings.json"
    settings.write_bytes(b'{"allowed":[1]}')
    replies = state_dir / "channel_replies.json"
    referent = state_dir / "refs" / "replies.json"
    referent.write_bytes(b'{"channel":"c"}\n')
    replies.symlink_to("/app/state/refs/replies.json")

    journal = _schema5_journal(full_journal, phase="state-snapshot")
    telegram = journal["before"]["topology"]["telegram"]
    recipe = {"mounts": [{"host": str(state_dir), "container": "/app/state", "read_only": False}],
              "image_id": telegram["image"]["id"], "working_dir": "/app"}

    journal["migrations"] = {"status": "planned", "items": [
        _v5_item("chat-settings", "validate-existing", old_target_path=str(settings),
                 new_target_path=str(settings)),
        _v5_item("channel-replies", "validate-existing", old_target_path=str(replies),
                 new_target_path=str(replies)),
    ]}

    # Direct check 1: _state_probe_paths resolves input_path to the referent, not the symlink
    read_path, writer_path, _ = plain_state._state_probe_paths(journal, recipe, str(replies))
    assert read_path == "/app/state/refs/replies.json"
    assert writer_path == "/app/state/channel_replies.json"

    # Direct check 2: end-to-end execution of snapshot -> migrate -> verify_progressed
    plans = tuple({"kinds": {
        item["kind"]: {
            "mapped_target": item["new_target_path"],
            "effective_path": item["new_effective_path"],
            "mapped_legacy": item["new_legacy_path"],
            "migration": item["action"],
        } for item in journal["migrations"]["items"]
    }} for _ in range(2))

    calls: list[dict] = []
    preimage_data = {"present": True, "sha256": "a" * 64,
                     "stat": {"device": 1, "inode": 2, "size": 1, "mtime_ns": 3, "ctime_ns": 4}}

    def probe(root_path: Path, journal_val: dict, **kwargs) -> dict:
        calls.append(kwargs)
        if kwargs["kind"] == "state-preimage":
            return preimage_data
        return {"raw_sha256": "a" * 64, "canonical_sha256": "a" * 64, "writer_can_replace": True}

    writes: list[dict] = []

    def write(root_path: Path, value: dict) -> None:
        writes.append(full.validate_journal(copy.deepcopy(value)))

    monkeypatch.setattr(full, "_guard_readers", lambda *args, **kwargs: None)
    monkeypatch.setattr(full, "_state_plans", lambda *args, **kwargs: plans)
    monkeypatch.setattr(full, "_write_journal", write)
    monkeypatch.setattr(full, "_all_readers_stopped", lambda *args, **kwargs: None)
    monkeypatch.setattr(full, "classify_database", lambda *args, **kwargs: ("old", None))
    monkeypatch.setattr(full, "_verify_backup", lambda *args, **kwargs: None)

    patch_transaction_operation(monkeypatch, plain_transaction, "_snapshot", lambda *args, **kwargs: recipe)
    patch_transaction_operation(monkeypatch, plain_transaction, "verify_artifact_component", lambda *args, **kwargs: None)

    monkeypatch.setattr(plain_state, "_journal_snapshot", lambda *args: (journal, telegram))
    monkeypatch.setattr(plain_state, "_image", lambda *args: {"Config": {"User": ""}})
    monkeypatch.setattr(plain_state, "_effective_user", lambda *args: "0:0")
    monkeypatch.setattr(plain_state, "_completed_plan_paths", lambda *args: {str(settings), str(replies)})
    monkeypatch.setattr(plain_state.manifest, "read_recipe_snapshot", lambda *args: recipe)
    monkeypatch.setattr(plain_state, "_execute", probe)

    before_stat = (replies.lstat().st_ino, os.readlink(replies), replies.lstat().st_mtime_ns)

    # 1. Snapshot
    full._snapshot_state_v5(tmp_path, journal, compose_path=tmp_path / "compose")
    assert all(item["compatibility"] is not None for item in journal["migrations"]["items"])
    assert journal["migrations"]["status"] == "planned"

    # 2. Migrate
    full._migrate_state_v5(tmp_path, journal, compose_path=tmp_path / "compose")
    assert journal["migrations"]["status"] == "applied"

    # 3. Rollback / verify progressed state
    journal["phase"] = "rollback-stop-readers"
    full._verify_progressed_state(tmp_path, journal, compose_path=tmp_path / "compose")
    assert journal["migrations"]["status"] == "restored"
    assert all(item["rollback_compatibility"] is not None for item in journal["migrations"]["items"])

    # Retained symlink on host was never replaced, re-pointed, or deleted
    assert (replies.lstat().st_ino, os.readlink(replies), replies.lstat().st_mtime_ns) == before_stat

    reply_calls = [c for c in calls if c.get("state_kind") == "channel-replies" or
                   c.get("input_path") == "/app/state/refs/replies.json"]
    assert len(reply_calls) > 0
    assert all(c["input_path"] == "/app/state/refs/replies.json" for c in reply_calls)
    canonical_reply_calls = [c for c in reply_calls if c["kind"] == "state-canonical"]
    assert all(c["canonical_writer"] == "/app/state/channel_replies.json" for c in canonical_reply_calls)


def _schema5_rollback_context(tmp_path: Path, full_journal: dict, monkeypatch: pytest.MonkeyPatch,
                              status: str, *, link_replies: bool = False) -> tuple[dict, list[dict]]:
    """Bind a stopped schema-5 rollback to real leaves and a validating writer.

    ``_write_journal`` is replaced only where it would admit a journal under
    FD9; the record itself still goes through ``validate_journal``, so any
    comparison persisted under a status that forbids it fails here.
    """
    state_dir = tmp_path / "state"
    (state_dir / "refs").mkdir(parents=True)
    settings = state_dir / "refs" / "settings.json"
    settings.write_bytes(b'{"allowed":[1]}')
    replies = state_dir / "channel_replies.json"
    (state_dir / "refs" / "replies.json").write_bytes(b'{"channel":"c"}\n')
    if link_replies:
        # A schema-5 reply entry the product never replaced stays a link, and
        # its preimage is still the referent's bytes both native readers parse.
        replies.symlink_to("/app/state/refs/replies.json")
    else:
        replies.write_bytes(b'{"channel":"c"}\n')
    recipe = {"mounts": [{"host": str(state_dir), "container": "/app/state", "read_only": False}]}
    journal = _schema5_journal(full_journal, phase="rollback-copyback")
    journal["migrations"] = {"status": status, "items": [
        _v5_item("chat-settings", "validate-existing", old_target_path=str(settings), new_target_path=str(settings),
                 old_preimage=_v5_preimage(), new_preimage=_v5_preimage(), compatibility=_v5_compatibility()),
        _v5_item("channel-replies", "validate-existing", old_target_path=str(replies), new_target_path=str(replies),
                 old_preimage=_v5_preimage(), new_preimage=_v5_preimage(),
                 compatibility=_v5_compatibility())]}
    plans = tuple({"kinds": {item["kind"]: {"mapped_target": item["new_target_path"], "mapped_legacy": None,
                                            "migration": item["action"]}
                            for item in journal["migrations"]["items"]}} for _ in range(2))

    def canonical(root_path: Path, *, host_path: str, state_kind: str, **kwargs: object) -> dict:
        # A retained reply entry is still a link on the host; only the container
        # namespace resolves the referent it names.
        assert Path(host_path).is_file() or Path(host_path).is_symlink()
        return {"raw_sha256": "a" * 64, "canonical_sha256": "a" * 64, "writer_can_replace": True}

    # component_full imports its siblings through sys.path, so the top-level
    # module objects are the ones the verifier calls.
    import component_state as plain_state  # noqa: PLC0415
    import component_transaction as plain_transaction  # noqa: PLC0415

    writes: list[dict] = []

    def write(root_path: Path, value: dict) -> None:
        writes.append(full.validate_journal(copy.deepcopy(value)))

    monkeypatch.setattr(full, "_guard_readers", lambda *args, **kwargs: None)
    monkeypatch.setattr(full, "_state_plans", lambda *args, **kwargs: plans)
    monkeypatch.setattr(full, "_write_journal", write)
    patch_transaction_operation(monkeypatch, plain_transaction, "_snapshot", lambda *args, **kwargs: recipe)
    monkeypatch.setattr(plain_state, "canonical", canonical)
    return journal, writes


def _v5_evidence() -> dict:
    return {"raw_sha256": "a" * 64, "old_canonical_sha256": "a" * 64, "new_canonical_sha256": "a" * 64,
            "old_writeable": True}


@pytest.mark.parametrize("link_replies", [False, True])
@pytest.mark.parametrize("status", ["applied", "planned"])
def test_schema5_rollback_persists_evidence_only_with_its_status(
        tmp_path: Path, full_journal: dict, monkeypatch: pytest.MonkeyPatch, status: str,
        link_replies: bool) -> None:
    """An applied or planned schema-5 record reconciles into a valid restored one.

    ``validate_journal`` refuses a rollback comparison while the record still
    says the state migration was applied, and the transition map has no way
    back from ``applied`` to ``planned``. The comparison therefore has to reach
    the journal in the same write as the ``restored`` status that permits it.
    """
    journal, writes = _schema5_rollback_context(tmp_path, full_journal, monkeypatch, status,
                                                link_replies=link_replies)
    replies = Path(journal["migrations"]["items"][1]["new_target_path"])
    before = (replies.lstat().st_ino, os.readlink(replies), replies.lstat().st_mtime_ns) if link_replies else None
    full._verify_progressed_state(tmp_path, journal, compose_path=tmp_path / "compose")
    assert journal["migrations"]["status"] == "restored"
    for item in journal["migrations"]["items"]:
        evidence = item["rollback_compatibility"]
        assert {key: value for key, value in evidence.items() if key != "clock"} == _v5_evidence()
        assert type(evidence["clock"]) is int
    if link_replies:
        # The retained reply link is compared through its referent, not re-pointed.
        assert (replies.lstat().st_ino, os.readlink(replies), replies.lstat().st_mtime_ns) == before
    # Every write this rollback makes is one its own validator accepts, and the
    # final one carries the transition that makes the comparison legal.
    assert writes and writes[-1]["migrations"]["status"] == "restored"
    assert all(item["rollback_compatibility"] is not None for item in writes[-1]["migrations"]["items"])
    for entry in writes:
        compared = any(item["rollback_compatibility"] is not None for item in entry["migrations"]["items"])
        assert not compared or entry["migrations"]["status"] in ("planned", "restored")
    if status == "applied":
        # Nothing may be journaled while the record forbids a comparison.
        assert len(writes) == 1
    else:
        # Each comparison is durable as it is made, and the status follows it.
        assert [entry["migrations"]["status"] for entry in writes] == ["planned", "planned", "restored"]
        assert writes[0]["migrations"]["items"][1]["rollback_compatibility"] is None


def test_schema5_applied_rollback_refuses_without_a_comparison_for_every_kind(
        tmp_path: Path, full_journal: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    """An applied record without evidence for every progressed kind refuses, never writes."""
    journal, writes = _schema5_rollback_context(tmp_path, full_journal, monkeypatch, "applied")
    monkeypatch.setattr(full, "_v5_rollback_evidence", lambda item: item["kind"] == "channel-replies")
    with pytest.raises(full.FullError, match="every retained state kind"):
        full._verify_progressed_state(tmp_path, journal, compose_path=tmp_path / "compose")
    assert writes == []


def test_schema5_rollback_evidence_accepts_a_stopped_absent_leaf() -> None:
    """An absent stopped leaf carries no bytes for either native reader to accept."""
    assert full._v5_rollback_evidence(
        _v5_item("chat-settings", "validate-existing", new_preimage=_v5_preimage(None)))
    # A migration that found no state file at all is reconciled the same way.
    assert full._v5_rollback_evidence(_v5_item("chat-settings", "none", new_preimage=_v5_preimage(None)))
    assert full._v5_rollback_evidence(_v5_item("chat-settings", rollback_compatibility=_v5_compatibility()))
    assert not full._v5_rollback_evidence(_v5_item("chat-settings", "validate-existing"))
    assert not full._v5_rollback_evidence(_v5_item("chat-settings", "validate-existing",
                                                   new_preimage=_v5_preimage()))
    assert not full._v5_rollback_evidence(_v5_item("channel-replies", "validate-existing",
                                                  new_preimage=_v5_preimage()))


# ------------------------------------- protocol-2 FULL route and refusal cleanup

def test_full4_endpoint_route_follows_the_record_schema(full_journal: dict) -> None:
    """Only the schema-4 cutover recorded FULL4's separate endpoint probes."""
    five = _schema5_journal(full_journal)
    four = _schema5_journal(full_journal)
    four["schema_version"] = full.FULL4_SCHEMA_VERSION
    three = copy.deepcopy(full_journal)
    assert (three["schema_version"], five["schema_version"]) == (
        full.PREVIOUS_SCHEMA_VERSION, full.SCHEMA_VERSION)
    assert (full._full4_endpoint_route(three), full._full4_endpoint_route(four),
            full._full4_endpoint_route(five)) == (False, True, False)


@pytest.fixture
def schema5_topology(tmp_path: Path, full_journal: dict,
                     monkeypatch: pytest.MonkeyPatch) -> tuple[Path, dict]:
    """A schema-5 preparation context with one real Telegram binding and no API."""
    journal = _schema5_journal(full_journal)
    data, state_dir = tmp_path / "data", tmp_path / "state"
    data.mkdir()
    state_dir.mkdir()
    database = make_database(data / "terms.db")
    component = journal["before"]["topology"]["telegram"]
    snapshot = manifest.read_recipe_snapshot(tmp_path, component["recipe"]["sha256"])
    snapshot["mounts"] = [{"host": str(data), "container": "/app/data", "read_only": True},
                          {"host": str(state_dir), "container": "/app/state", "read_only": False}]
    snapshot["environment_overrides"] = [
        {"name": "WUWATERM_DB_PATH", "mode": "literal", "value": "/app/data/terms.db"},
        {"name": "WUWATERM_STATE_DIR", "mode": "literal", "value": "/app/state"}]
    path, digest = manifest.write_recipe_snapshot(tmp_path, snapshot)
    component["recipe"] = {key: snapshot[key] for key in manifest._RECIPE_FIELDS}
    component["recipe"].update(snapshot_path=path, sha256=digest)
    journal["target"]["manifest"]["components"]["telegram"] = copy.deepcopy(component)
    for where in (journal["before"]["topology"], journal["before"]["containers"],
                  journal["target"]["manifest"]["components"], journal["target"]["containers"]):
        where["api"] = None
    journal.update(api_identity=None, selection=[])
    journal["target"]["manifest"]["api_identity"] = None
    record = journal["before"]["containers"]["telegram"]
    record.update(id="b" * 64, image_id=component["image"]["id"], running=True,
                  started_at="2026-11-06T11:00:00.123456789Z", restart_count=0,
                  project=snapshot["project"], service=snapshot["service"],
                  name="wuwaterm-telegram", transaction_label=None)
    journal["target"]["containers"]["telegram"] = copy.deepcopy(record)
    journal["database"]["old"]["binding"] = database
    journal["database"]["old"]["stat"] = manifest.verify_database_binding(database)
    context = copy.deepcopy(journal)
    # ``prepare`` verifies the installed topology from this reduced context.
    context["database"] = {"binding": database, "stat": manifest.verify_database_binding(database)}
    context["migrations"] = []
    actual = {"recipe": copy.deepcopy(snapshot), "container": copy.deepcopy(record),
              "path_settings": {"WUWATERM_DB_PATH": "/app/data/terms.db",
                                "WUWATERM_STATE_DIR": "/app/state",
                                "WUWATERM_SETTINGS_PATH": None,
                                "WUWATERM_CHANNEL_REPLY_INDEX_PATH": None}}
    patch_transaction_operation(monkeypatch, transaction, "_observed", lambda *args: copy.deepcopy(actual))
    patch_transaction_operation(monkeypatch, transaction, "_image", lambda *args: {"Config": {"Labels": {
        "org.opencontainers.image.revision": component["image"]["revision"]}}})
    patch_transaction_operation(monkeypatch, transaction, "_effective_environment", lambda *args: {})
    monkeypatch.setattr(transaction.observe, "_inspect", lambda *args: {"Config": {"Env": []}})
    patch_transaction_operation(monkeypatch, transaction, "_inventory", lambda *args: [{"Id": record["id"]}])
    return tmp_path, context


def test_schema5_full_preparation_uses_its_native_leaf_checks(
        schema5_topology: tuple[Path, dict]) -> None:
    """The schema-5 context never needs the FULL4 admission it never recorded."""
    root, context = schema5_topology
    with pytest.raises(transaction.TransactionError, match="requires an admitted FULL4 context"):
        transaction._verify_live_topology(root, context, which="before", compose_path=Path("/unused"),
                                          full4_endpoints=True)
    assert full._full4_endpoint_route(context) is False
    transaction._verify_live_topology(root, context, which="before", compose_path=Path("/unused"),
                                      full4_endpoints=full._full4_endpoint_route(context))
    # A schema-4 record keeps the FULL4 route it was admitted with.
    four = copy.deepcopy(context)
    four["schema_version"] = full.FULL4_SCHEMA_VERSION
    assert full._full4_endpoint_route(four) is True
    transaction._verify_live_topology(root, four, which="before", compose_path=Path("/unused"),
                                      full4_endpoints=full._full4_endpoint_route(four))


def test_schema5_runtime_predecessor_keeps_its_native_route(
        schema5_topology: tuple[Path, dict]) -> None:
    """A schema-5 runtime predecessor is read by its own leaf checks."""
    root, context = schema5_topology
    record = copy.deepcopy(context)
    record.update(kind="component-runtime", migrations=[])
    with pytest.raises(transaction.TransactionError, match="requires an admitted FULL4 context"):
        transaction._verify_live_topology(root, record, which="before", compose_path=Path("/unused"),
                                          allow_runtime_drift=True, full4_endpoints=True,
                                          _full4_runtime_predecessor=True)
    endpoints = transaction._full4_record_route(record, for_full4=True)
    assert endpoints is False
    transaction._verify_live_topology(root, record, which="before", compose_path=Path("/unused"),
                                      allow_runtime_drift=True, full4_endpoints=endpoints,
                                      _full4_runtime_predecessor=endpoints)
    for version in (2, 3, full.FULL4_SCHEMA_VERSION):
        assert transaction._full4_record_route({"schema_version": version}, for_full4=True) is True
    assert transaction._full4_record_route({"schema_version": full.SCHEMA_VERSION},
                                          for_full4=False) is False
    with pytest.raises(transaction.TransactionError, match="invalid FULL4 route selection"):
        transaction._full4_record_route({"schema_version": full.SCHEMA_VERSION}, for_full4=1)


def test_refused_preparation_never_keeps_an_undiscardable_candidate(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A refusal before any copy is silent, and a failed discard is never hidden."""
    # ``prepare`` imports the toolset by module name, so patch that module.
    running = importlib.import_module("component_full_db")
    full._discard_prepared_candidate(None)
    calls: list[tuple[Path, str]] = []
    monkeypatch.setattr(running, "discard_candidate", lambda root, identifier: calls.append((root, identifier)))
    identifier = "20261106T110000Z-" + "5" * 32
    full._discard_prepared_candidate((tmp_path, identifier))
    assert calls == [(tmp_path, identifier)]

    def refuse(*args: object) -> None:
        raise running.FullDatabaseError("candidate copy differs from its claim")

    monkeypatch.setattr(running, "discard_candidate", refuse)
    with pytest.raises(full.FullError, match="candidate copy could not be discarded"):
        full._discard_prepared_candidate((tmp_path, identifier))


@pytest.mark.parametrize("schema,for_full4,expected", [
    (full.SCHEMA_VERSION, True, False), (full.FULL4_SCHEMA_VERSION, True, True),
    (full.PREVIOUS_SCHEMA_VERSION, True, True), (full.SCHEMA_VERSION, False, False)])
def test_terminal_retirement_follows_the_record_schema(
        monkeypatch: pytest.MonkeyPatch, schema: int, for_full4: bool, expected: bool) -> None:
    """A FULL successor retires a schema-5 record through its own leaf checks."""
    monkeypatch.setattr(transaction.admission, "require_lock", lambda root: None)
    retired: list[bool] = []
    patch_transaction_operation(monkeypatch, transaction, "_retire_telegram",
                        lambda root, journal, *, for_full4=False: retired.append(for_full4) or False)
    journal = {"status": "committed", "selection": ["telegram"], "schema_version": schema}
    assert transaction._retire_committed(Path("/unused"), journal, for_full4=for_full4) is False
    assert retired == [expected]


def test_finish_handoff_keeps_its_published_entry_points() -> None:
    """Retiring a predecessor moved above admission; the entry points did not.

    ``component_handoff`` must stay free of ``deployment_admission`` so the
    admission layer can call the primitives, and the durable removal lives in
    ``component_handoff_finish``. The published names resolve to the same
    functions, and the removal is no longer defined beside the primitives.
    """
    from scripts import component_handoff
    from scripts import component_handoff_finish

    assert component_handoff_finish.__file__.endswith("component_handoff_finish.py")
    assert full.finish_handoff.__module__ == "component_handoff_finish"
    assert full.verify_handoff.__module__ == "component_handoff"
    assert full.verify_predecessor.__module__ == "component_handoff"
    assert not hasattr(component_handoff, "finish_handoff")


# ------------------------------------ companion knowledge.db consistency guard

def _make_companion_kb(
    kb_path: Path,
    terms_db_revision: str,
    *,
    schema_version: str = "1",
    source_commit: str = "a" * 40,
) -> Path:
    import sqlite3

    kb_path.parent.mkdir(parents=True, exist_ok=True)
    if kb_path.exists():
        kb_path.unlink()
    with sqlite3.connect(kb_path) as conn:
        conn.execute("CREATE TABLE kb_metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        for table in (
            "kb_entities", "kb_aliases", "kb_contexts", "kb_relations",
            "kb_fts_trigram", "kb_short_ngrams",
            "kb_fts_trigram_data", "kb_fts_trigram_idx", "kb_fts_trigram_content",
            "kb_fts_trigram_docsize", "kb_fts_trigram_config",
        ):
            conn.execute(f"CREATE TABLE {table} (id INTEGER PRIMARY KEY)")
        conn.executemany(
            "INSERT INTO kb_metadata (key, value) VALUES (?, ?)",
            [
                ("kb_schema_version", schema_version),
                ("terms_db_revision", terms_db_revision),
                ("source_profile", "arikatsu"),
                ("source_repo_url", "https://github.com/example/data.git"),
                ("source_commit", source_commit),
                ("source_game_version", "1.0"),
                ("source_resource_version", "1"),
                ("source_changelist", "1"),
            ],
        )
        conn.commit()
    return kb_path


def _api_observation(data_dir: Path, container_id: str = "a" * 64) -> dict:
    return {
        "container": {"id": container_id},
        "recipe": {
            "mounts": [{"host": str(data_dir), "container": "/app/data", "read_only": True}],
            "working_dir": "/app",
        },
    }


def test_verify_companion_knowledge_skips_when_unset_or_empty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import component_full_db as full_db  # noqa: PLC0415
    import component_observe as plain_observe  # noqa: PLC0415

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    candidate = data_dir / "candidate.db"
    make_database(candidate)
    actual = _api_observation(data_dir)

    for env_list in ([], ["WUWATERM_DB_PATH=/app/data/terms.db"], ["WUWATERM_API_KNOWLEDGE_DB_PATH="],
                     ["WUWATERM_API_KNOWLEDGE_DB_PATH=   "]):
        monkeypatch.setattr(plain_observe, "_inspect", lambda cid, e=env_list: {"Config": {"Env": e}})
        full_db.verify_companion_knowledge_compatibility(actual, candidate, allow_degrade=False)


def test_verify_companion_knowledge_accepts_matching_revision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import component_full_db as full_db  # noqa: PLC0415
    import component_observe as plain_observe  # noqa: PLC0415
    from wuwaterm.knowledge_db import compute_terms_db_revision  # noqa: PLC0415

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    candidate = data_dir / "candidate.db"
    make_database(candidate)
    revision = compute_terms_db_revision(candidate, immutable=True)
    _make_companion_kb(data_dir / "knowledge.db", revision)
    actual = _api_observation(data_dir)
    monkeypatch.setattr(
        plain_observe,
        "_inspect",
        lambda cid: {"Config": {"Env": ["WUWATERM_API_KNOWLEDGE_DB_PATH=/app/data/knowledge.db"]}},
    )
    full_db.verify_companion_knowledge_compatibility(actual, candidate, allow_degrade=False)


@pytest.mark.parametrize(
    "case",
    ["missing", "missing_revision", "mismatch", "corrupt", "sidecar", "symlink", "unmapped"],
)
def test_verify_companion_knowledge_fails_closed_and_degrades_when_allowed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], case: str
) -> None:
    import sqlite3
    import component_full_db as full_db  # noqa: PLC0415
    import component_observe as plain_observe  # noqa: PLC0415
    from wuwaterm.knowledge_db import compute_terms_db_revision  # noqa: PLC0415

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    candidate = data_dir / "candidate.db"
    make_database(candidate)
    revision = compute_terms_db_revision(candidate, immutable=True)
    kb_path = data_dir / "knowledge.db"
    env_value = "/app/data/knowledge.db"

    if case == "missing":
        pass
    elif case == "missing_revision":
        with sqlite3.connect(kb_path) as conn:
            conn.execute("CREATE TABLE kb_metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            conn.execute(
                "INSERT INTO kb_metadata (key, value) VALUES (?, ?)",
                ("kb_schema_version", "1"),
            )
            conn.commit()
    elif case == "mismatch":
        _make_companion_kb(kb_path, "0" * 64)
    elif case == "corrupt":
        kb_path.write_bytes(b"not-a-sqlite-db")
    elif case == "sidecar":
        _make_companion_kb(kb_path, revision)
        (data_dir / "knowledge.db-wal").write_bytes(b"wal")
    elif case == "symlink":
        other = tmp_path / "other.db"
        _make_companion_kb(other, revision)
        kb_path.symlink_to(other)
    elif case == "unmapped":
        env_value = "/unmounted/knowledge.db"

    actual = _api_observation(data_dir)
    monkeypatch.setattr(
        plain_observe,
        "_inspect",
        lambda cid: {"Config": {"Env": [f"WUWATERM_API_KNOWLEDGE_DB_PATH={env_value}"]}},
    )

    with pytest.raises(full_db.CompanionKnowledgeError) as exc_info:
        full_db.verify_companion_knowledge_compatibility(actual, candidate, allow_degrade=False)
    message = str(exc_info.value)
    assert "wuwaterm build-kb --data-dir <data-dir> --db " in message
    assert "--terms-db <candidate> --atomic" in message
    assert "--allow-knowledge-degrade" in message
    assert "vps-update.sh" not in message
    if case not in ("symlink", "unmapped"):
        assert str(kb_path) in message
    if case == "missing_revision":
        assert "unreadable or corrupt" in message
        assert "file is missing" not in message
    elif case == "missing":
        assert "file is missing" in message

    full_db.verify_companion_knowledge_compatibility(actual, candidate, allow_degrade=True)
    captured = capsys.readouterr()
    assert "--allow-knowledge-degrade" in captured.err
    assert "dictionary-only" in captured.err


def _setup_api_prepare_fixture(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    kb_env_value: str | None,
    kb_revision_mode: str = "match",
) -> tuple[Path, Path, dict]:
    """Wire a minimal real-DB + real-candidate-discard fixture for ``full.prepare``."""
    import component_full_db as full_db  # noqa: PLC0415
    import component_observe as plain_observe  # noqa: PLC0415
    import component_operations as plain_ops  # noqa: PLC0415
    import component_recovery as plain_recovery  # noqa: PLC0415
    import component_terminal as plain_terminal  # noqa: PLC0415
    import deployment_admission as plain_admission  # noqa: PLC0415
    from wuwaterm.knowledge_db import compute_terms_db_revision  # noqa: PLC0415

    root = tmp_path.resolve()
    base_journal = full_journal.__wrapped__(root)
    (root / ".deployments").mkdir(parents=True, exist_ok=True)
    data_dir = root / "data"
    data_dir.mkdir(exist_ok=True)
    state_api = root / "state-api"
    state_api.mkdir(exist_ok=True)
    devices_db = state_api / "devices.db"
    devices_db.write_bytes(b"devices")
    devices_stat = devices_db.stat()

    old_db_path = data_dir / "terms.db"
    old_db_binding = make_database(old_db_path)
    candidate_src = root / "incoming-candidate.db"
    make_database(candidate_src)
    cand_rev = compute_terms_db_revision(candidate_src, immutable=True)

    if kb_revision_mode == "match":
        _make_companion_kb(data_dir / "knowledge.db", cand_rev)
    elif kb_revision_mode == "mismatch":
        _make_companion_kb(data_dir / "knowledge.db", "f" * 64)

    journal = _schema5_journal(base_journal)
    old_manifest = copy.deepcopy(journal["before"]["manifest"])
    old_manifest["schema_version"] = manifest.MANIFEST_SCHEMA_VERSION
    old_manifest["database"] = old_db_binding
    old_manifest["api_identity"] = {
        "path": str(devices_db),
        "device": devices_stat.st_dev,
        "inode": devices_stat.st_ino,
    }
    old_manifest["components"]["telegram"] = None
    api_component = old_manifest["components"]["api"]
    api_component["provenance"] = {
        "kind": "completed-artifact",
        "bundle_sha256": "a" * 64,
        "acquisition_sha256": "b" * 64,
        "authority": "local-source",
        "native_image_id": api_component["image"]["id"],
    }
    snapshot = manifest.read_recipe_snapshot(root, api_component["recipe"]["sha256"])
    snapshot["mounts"] = [
        {"host": str(data_dir), "container": "/app/data", "read_only": True},
        {"host": str(state_api), "container": "/app/state-api", "read_only": False},
    ]
    snapshot["environment_overrides"] = [
        {"name": "WUWATERM_DB_PATH", "mode": "literal", "value": "/app/data/terms.db"},
        {"name": "WUWATERM_API_STATE_DIR", "mode": "literal", "value": "/app/state-api"},
    ]
    # In real Compose deployments WUWATERM_API_KNOWLEDGE_DB_PATH arrives via
    # env_file (.env), so it appears in the live container's Config.Env rather
    # than environment_overrides.
    env_list = [
        "WUWATERM_DB_PATH=/app/data/terms.db",
        "WUWATERM_API_STATE_DIR=/app/state-api",
    ]
    if kb_env_value is not None:
        env_list.append(f"WUWATERM_API_KNOWLEDGE_DB_PATH={kb_env_value}")
    snap_path, snap_digest = manifest.write_recipe_snapshot(root, snapshot)
    api_component["recipe"] = {key: snapshot[key] for key in manifest._RECIPE_FIELDS}
    api_component["recipe"].update(snapshot_path=snap_path, sha256=snap_digest)

    api_container = copy.deepcopy(journal["before"]["containers"]["api"])
    prior_record = {
        "kind": "component-runtime",
        "transaction_id": old_manifest["deployment_id"],
        "status": "committed",
        "target": {
            "manifest": old_manifest,
            "containers": {"api": api_container, "telegram": None},
        },
        "before": {
            "manifest": old_manifest,
            "containers": {"api": api_container, "telegram": None},
        },
    }
    predecessor_raw = b"terminal-predecessor\n"
    actual = {
        "container": copy.deepcopy(api_container),
        "recipe": copy.deepcopy(snapshot),
        "path_settings": {
            "WUWATERM_DB_PATH": "/app/data/terms.db",
            "WUWATERM_API_STATE_DIR": "/app/state-api",
            "WUWATERM_API_DEVICE_DB_PATH": None,
        },
    }
    source = copy.deepcopy(journal["source"])
    commit = source["commit"]
    tree = source["tree"]
    compose_path = root / "docker-compose"
    compose_path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")

    (root / ".deploy_commit").write_text(commit + "\n", encoding="utf-8")
    (root / ".deploy_current").write_text(old_manifest["deployment_id"] + "\n", encoding="utf-8")

    monkeypatch.setattr(plain_admission, "_physical_root", lambda p: root)
    monkeypatch.setattr(plain_admission, "require_lock", lambda p: None)
    monkeypatch.setattr(plain_admission, "admit_component", lambda *a, **kw: None)
    monkeypatch.setattr(full_db, "_verify_candidate", lambda r, p, i: dict(full_db.VERIFICATION))
    monkeypatch.setattr(full_db, "_verify_kb_file", lambda r, p, t, i: dict(full_db.KB_VERIFICATION))
    monkeypatch.setattr(plain_ops, "_compose_binary", lambda p: compose_path)
    monkeypatch.setattr(plain_terminal, "verify_terminal_for_full4", lambda r, compose_path: (predecessor_raw, prior_record))
    monkeypatch.setattr(plain_terminal, "_prepare_predecessor", lambda r, c, for_full4=True: predecessor_raw)
    monkeypatch.setattr(full.adoption, "inspect_deployment", lambda r: {"binding": "recorded", "manifest": old_manifest})
    monkeypatch.setattr(
        plain_recovery,
        "safe_git",
        lambda r, *args, **kw: (commit if "commit" in args[-1] else tree).encode("ascii"),
    )
    monkeypatch.setattr(plain_recovery, "_load_packager", lambda p: None)
    monkeypatch.setattr(plain_recovery, "_verify_clean_source", lambda r, c, t: None)
    monkeypatch.setattr(plain_recovery, "prepare_source", lambda r, c, t, compose_path: copy.deepcopy(source))
    monkeypatch.setattr(plain_recovery, "_verify_bound_compose", lambda r, s: compose_path)
    monkeypatch.setattr(plain_ops, "_snapshot", lambda r, c: copy.deepcopy(snapshot))
    monkeypatch.setattr(plain_ops, "_observed", lambda cid, s, k: copy.deepcopy(actual))
    monkeypatch.setattr(plain_ops, "_recipe_matches", lambda a, s: None)
    monkeypatch.setattr(plain_ops, "_same_container_binding", lambda a, b: True)
    monkeypatch.setattr(plain_ops, "_image", lambda iid: {"Config": {"Env": []}})
    monkeypatch.setattr(
        plain_ops,
        "_effective_environment",
        lambda s, img, cp, r: plain_ops._env_map(env_list),
    )
    monkeypatch.setattr(plain_observe, "_inspect", lambda cid: {"Config": {"Env": list(env_list)}})
    monkeypatch.setattr(plain_ops, "_verify_live_topology", lambda *a, **kw: None)
    return root, candidate_src, {"compose_path": compose_path}


def test_prepare_single_db_and_matching_companion_kb_succeed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    request = {"selection": "none", "artifacts": {}, "recipes": {}}

    root1 = tmp_path / "single"
    root1.mkdir()
    root1, cand1, ctx1 = _setup_api_prepare_fixture(
        root1, monkeypatch, kb_env_value=None, kb_revision_mode="none"
    )
    j1 = full.prepare(root1, cand1, request, compose_path=ctx1["compose_path"])
    assert j1["schema_version"] == full.SCHEMA_VERSION
    assert j1["phase"] == "prepared"

    root2 = tmp_path / "dual-ok"
    root2.mkdir()
    root2, cand2, ctx2 = _setup_api_prepare_fixture(
        root2, monkeypatch,
        kb_env_value="/app/data/knowledge.db", kb_revision_mode="match",
    )
    j2 = full.prepare(root2, cand2, request, compose_path=ctx2["compose_path"])
    assert j2["schema_version"] == full.FULL6_SCHEMA_VERSION
    assert j2["target"]["manifest"]["schema_version"] == manifest.DUAL_DB_MANIFEST_SCHEMA_VERSION
    assert j2["knowledge"]["mode"] == "keep"
    assert j2["phase"] == "prepared"


def test_prepare_mismatched_companion_kb_fails_closed_and_discards_candidate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    request = {"selection": "none", "artifacts": {}, "recipes": {}}
    root, cand, ctx = _setup_api_prepare_fixture(
        tmp_path, monkeypatch,
        kb_env_value="/app/data/knowledge.db", kb_revision_mode="mismatch",
    )

    with pytest.raises(full.CompanionKnowledgeFullError) as exc_info:
        full.prepare(root, cand, request, compose_path=ctx["compose_path"], allow_knowledge_degrade=False)
    msg = str(exc_info.value)
    expected_kb = str(root / "data" / "knowledge.db")
    assert "--candidate-kb" in msg
    assert expected_kb in msg
    assert "--allow-knowledge-degrade" in msg
    assert "vps-update.sh" not in msg
    # No journal was published and the prepared candidate + claim were completely discarded.
    assert not (root / ".deployments" / full.JOURNAL_NAME).exists()
    cand_dir = root / ".deployments" / "component-full-candidates"
    claims_dir = root / ".deployments" / "component-full-db-claims"
    assert not cand_dir.exists() or list(cand_dir.iterdir()) == []
    assert not claims_dir.exists() or list(claims_dir.iterdir()) == []

    # With explicit --allow-knowledge-degrade, preparation warns on stderr and emits schema-6 degrade.
    journal = full.prepare(
        root, cand, request, compose_path=ctx["compose_path"], allow_knowledge_degrade=True
    )
    captured = capsys.readouterr()
    assert "--allow-knowledge-degrade" in captured.err
    assert journal["schema_version"] == full.FULL6_SCHEMA_VERSION
    assert journal["target"]["manifest"]["schema_version"] == manifest.DUAL_DB_MANIFEST_SCHEMA_VERSION
    assert journal["target"]["manifest"]["knowledge_database"] is None
    assert journal["knowledge"]["mode"] == "degrade"
    assert journal["phase"] == "prepared"


def test_cli_full_update_forwards_allow_knowledge_degrade_and_surfaces_guidance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import component_deployment as deployment  # noqa: PLC0415
    import component_full as plain_full  # noqa: PLC0415
    import component_recovery as plain_recovery  # noqa: PLC0415

    seen: list[tuple[bool, Path | None]] = []
    monkeypatch.setattr(runtime.admission, "admit_component", lambda *a, **kw: None)
    monkeypatch.setattr(runtime, "capsule_execution_ready", lambda *, full=False: True)
    monkeypatch.setattr(plain_recovery, "_verify_bound_compose", lambda r, s: tmp_path / "compose")

    def fake_prepare(root, candidate_db, request, *, compose_path, expected_sha=None,
                     candidate_kb=None, allow_knowledge_degrade=False):
        seen.append((allow_knowledge_degrade, candidate_kb))
        if not allow_knowledge_degrade and candidate_kb is None:
            raise plain_full.CompanionKnowledgeFullError(
                "companion knowledge.db is incompatible with the candidate terms.db (terms_db_revision mismatch); "
                "either (1) build a matching knowledge.db for the candidate terms.db and pass "
                "`--candidate-kb <path>` to `full-update` (host target: /srv/data/knowledge.db), or "
                "(2) pass `--allow-knowledge-degrade` to proceed with dictionary-only degradation"
            )
        return {"transaction_id": "20261128T000000Z-" + "a" * 32, "source": {"commit": "a" * 40}}

    monkeypatch.setattr(plain_full, "prepare", fake_prepare)
    monkeypatch.setattr(plain_full, "update", lambda root, journal, compose_path: {"status": "committed"})

    base_argv = [
        "--root", str(tmp_path), "full-update",
        "--candidate-db", str(tmp_path / "cand.db"),
        "--compose-executable", str(tmp_path / "compose"),
    ]
    rc_fail = deployment.main(base_argv, runtime=runtime)
    err_fail = capsys.readouterr().err
    assert rc_fail == 1
    assert "--candidate-kb" in err_fail
    assert "--allow-knowledge-degrade" in err_fail
    assert "vps-update.sh" not in err_fail

    rc_ok = deployment.main([*base_argv, "--allow-knowledge-degrade"], runtime=runtime)
    out_ok = capsys.readouterr().out
    assert rc_ok == 0
    assert '"status": "committed"' in out_ok

    kb_arg = tmp_path / "cand-kb.db"
    rc_kb = deployment.main([*base_argv, "--candidate-kb", str(kb_arg)], runtime=runtime)
    out_kb = capsys.readouterr().out
    assert rc_kb == 0
    assert '"status": "committed"' in out_kb
    assert seen == [(False, None), (True, None), (False, kb_arg)]


def _kb_binding_v6(
    path: str,
    *,
    sha256: str = "a" * 64,
    source_commit: str = "a" * 40,
    terms_db_revision: str = "b" * 64,
) -> dict:
    return {
        "path": path,
        "sha256": sha256,
        "kb_schema_version": "1",
        "terms_db_revision": terms_db_revision,
        "provenance": {
            "kb_schema_version": "1",
            "terms_db_revision": terms_db_revision,
            "source_profile": "arikatsu",
            "source_repo_url": "https://github.com/example/data.git",
            "source_commit": source_commit,
            "source_game_version": "1.0",
            "source_resource_version": "1",
            "source_changelist": "1",
        },
    }


def _schema6_journal(
    full_journal: dict,
    *,
    mode: str = "swap",
    before_manifest_version: int = 4,
    before_degraded: bool = False,
    status: str = "active",
    phase: str = "prepared",
    migrations: dict | None = None,
    with_degrade_old: bool = True,
) -> dict:
    journal = _schema5_journal(full_journal, status=status, phase=phase, migrations=migrations)
    journal["schema_version"] = 6
    identifier = journal["transaction_id"]
    terms_path = Path(journal["database"]["old"]["binding"]["path"])
    kb_path = str(terms_path.parent / "knowledge.db")
    old_commit = journal["database"]["old"]["binding"]["provenance"]["source_commit"]
    new_commit = journal["database"]["candidate"]["binding"]["provenance"]["source_commit"]
    old_kb_binding = _kb_binding_v6(kb_path, sha256="c" * 64, source_commit=old_commit, terms_db_revision="1" * 64)
    new_kb_binding = _kb_binding_v6(kb_path, sha256="d" * 64, source_commit=new_commit, terms_db_revision="2" * 64)
    if mode == "keep":
        old_kb_binding = copy.deepcopy(new_kb_binding)
    perms = copy.deepcopy(journal["database"]["old"]["permissions"])
    stat_old = {"device": 1, "inode": 401, "size": 2048, "mtime_ns": 100, "ctime_ns": 100}
    stat_cand = {"device": 1, "inode": 402, "size": 4096, "mtime_ns": 200, "ctime_ns": 200}
    stat_copy = {"device": 1, "inode": 403, "size": 2048, "mtime_ns": 300, "ctime_ns": 300}
    stat_stage = {"device": 1, "inode": 404, "size": 4096, "mtime_ns": 400, "ctime_ns": 400}
    stat_prom = {"device": 1, "inode": 405, "size": 4096, "mtime_ns": 500, "ctime_ns": 500}
    cand_rel = f".deployments/component-full-candidates/{identifier}.knowledge.db"
    cand_abs = str(terms_path.parent.parent / cand_rel)
    cand_record = {
        "path": cand_rel,
        "binding": {**new_kb_binding, "path": cand_abs},
        "stat": stat_cand,
        "verification": {"verify_kb_exit": 0},
    }
    backup_path = (
        f"data/deployment-backups/knowledge.{identifier[:16]}-{int(identifier[17:], 16)}."
        f"{old_kb_binding['sha256']}.db"
    )
    stage_path = str(terms_path.parent / f".component-full-promote-kb-{identifier}.db")
    restore_path = str(terms_path.parent / f".component-full-restore-kb-{identifier}.db")

    # Configure before manifest version
    before_m = journal["before"]["manifest"]
    before_m["schema_version"] = before_manifest_version
    if before_manifest_version == 4:
        if mode == "install" or (mode == "degrade" and (before_degraded or not with_degrade_old)):
            before_m["knowledge_database"] = None
        else:
            before_m["knowledge_database"] = copy.deepcopy(old_kb_binding)
    else:
        before_m.pop("knowledge_database", None)

    # Configure target manifest (always v4 for full journal v6)
    target_m = journal["target"]["manifest"]
    target_m["schema_version"] = 4
    if mode == "degrade":
        target_m["knowledge_database"] = None
    elif mode == "keep":
        target_m["knowledge_database"] = copy.deepcopy(old_kb_binding)
    else:
        target_m["knowledge_database"] = copy.deepcopy(new_kb_binding)

    if mode == "swap":
        knowledge = {
            "mode": "swap",
            "old": {"binding": copy.deepcopy(old_kb_binding), "stat": stat_old, "permissions": copy.deepcopy(perms)},
            "candidate": cand_record,
            "backup": {"path": backup_path, "sha256": old_kb_binding["sha256"],
                       "stat": stat_copy if status == "committed" else None, "permissions": copy.deepcopy(perms)},
            "stage": {"path": stage_path, "sha256": new_kb_binding["sha256"],
                      "stat": stat_stage if status == "committed" else None, "permissions": copy.deepcopy(perms)},
            "restore": {"path": restore_path, "sha256": old_kb_binding["sha256"],
                        "stat": None, "permissions": copy.deepcopy(perms)},
            "promoted_stat": stat_prom if status == "committed" else None,
            "restored_stat": None,
        }
    elif mode == "install":
        knowledge = {
            "mode": "install",
            "old": None,
            "candidate": cand_record,
            "backup": None,
            "stage": {"path": stage_path, "sha256": new_kb_binding["sha256"],
                      "stat": stat_stage if status == "committed" else None, "permissions": copy.deepcopy(perms)},
            "restore": None,
            "promoted_stat": stat_prom if status == "committed" else None,
            "restored_stat": None,
        }
    elif mode == "keep":
        knowledge = {
            "mode": "keep",
            "old": {"binding": copy.deepcopy(old_kb_binding), "stat": stat_old, "permissions": copy.deepcopy(perms)},
            "candidate": None,
            "backup": None,
            "stage": None,
            "restore": None,
            "promoted_stat": None,
            "restored_stat": None,
        }
    elif mode == "degrade":
        has_old = (before_manifest_version == 4 and before_m["knowledge_database"] is not None) or (
            before_manifest_version in (2, 3) and with_degrade_old
        )
        knowledge = {
            "mode": "degrade",
            "old": ({"binding": copy.deepcopy(old_kb_binding), "stat": stat_old, "permissions": copy.deepcopy(perms)}
                    if has_old else None),
            "candidate": None,
            "backup": None,
            "stage": None,
            "restore": None,
            "promoted_stat": None,
            "restored_stat": None,
        }
    else:
        raise AssertionError(mode)

    journal["knowledge"] = knowledge
    if status == "committed":
        journal["database"]["backup"]["stat"] = copy.deepcopy(stat_copy)
        journal["database"]["stage"]["stat"] = copy.deepcopy(stat_stage)
        journal["database"]["promoted_stat"] = copy.deepcopy(stat_prom)
        journal["target"]["containers"]["api"] = copy.deepcopy(journal["before"]["containers"]["api"])
        if journal["target"]["containers"]["telegram"] is not None:
            journal["target"]["containers"]["telegram"] = copy.deepcopy(journal["before"]["containers"]["telegram"])
        journal["migrations"] = {
            "status": "applied",
            "items": [
                _v5_item("chat-settings", old_preimage=_v5_preimage(), new_preimage=_v5_preimage(None),
                         legacy_preimage=_v5_preimage(), compatibility=_v5_compatibility()),
                _v5_item("channel-replies", action="none", old_preimage=_v5_preimage(),
                         new_preimage=_v5_preimage(), compatibility=_v5_compatibility()),
            ],
        }
    journal["manifest"]["sha256"] = hashlib.sha256(manifest._encode(target_m)).hexdigest()
    return journal


def test_full_schema6_validates_all_four_modes_and_before_manifest_versions(full_journal: dict) -> None:
    assert full.SCHEMA_VERSION == 5
    assert full.FULL4_SCHEMA_VERSION == 4
    assert full.PREVIOUS_SCHEMA_VERSION == 3
    assert full.FULL6_SCHEMA_VERSION == 6
    assert full.PRESERVED_STATE_SCHEMA_VERSIONS == frozenset({5, 6})
    assert full.SCHEMA_VERSIONS == (3, 4, 5, 6)

    for mode in ("swap", "install", "keep", "degrade"):
        for before_ver in (2, 3, 4):
            active = _schema6_journal(full_journal, mode=mode, before_manifest_version=before_ver)
            assert full.validate_journal(active)["schema_version"] == 6
            committed = _schema6_journal(
                full_journal, mode=mode, before_manifest_version=before_ver,
                status="committed", phase="committed",
            )
            assert full.validate_journal(committed)["status"] == "committed"

    # degrade on v2/v3 with old=None and on v4 degraded with old=None both validate.
    for before_ver in (2, 3, 4):
        deg_no_old = _schema6_journal(
            full_journal, mode="degrade", before_manifest_version=before_ver,
            before_degraded=True, with_degrade_old=False,
        )
        assert full.validate_journal(deg_no_old)["knowledge"]["old"] is None

    # Unknown version 7 and version 2 remain refused.
    for bad in (2, 7):
        altered = copy.deepcopy(full_journal)
        altered["schema_version"] = bad
        with pytest.raises(full.FullError):
            full.validate_journal(altered)


@pytest.mark.parametrize("mode, mutate", [
    ("swap", lambda j: j["knowledge"].update(mode="unknown")),
    ("swap", lambda j: j.pop("knowledge")),
    ("swap", lambda j: j["knowledge"].update(old=None)),
    ("swap", lambda j: j["knowledge"].update(candidate=None)),
    ("swap", lambda j: j["knowledge"].update(backup=None)),
    ("swap", lambda j: j["knowledge"].update(stage=None)),
    ("swap", lambda j: j["knowledge"].update(restore=None)),
    ("swap", lambda j: j["target"]["manifest"].update(knowledge_database=None)),
    ("install", lambda j: j["knowledge"].update(old={"binding": j["target"]["manifest"]["knowledge_database"],
                                                     "stat": j["knowledge"]["candidate"]["stat"],
                                                     "permissions": j["database"]["old"]["permissions"]})),
    ("install", lambda j: j["knowledge"].update(backup={"path": "data/deployment-backups/knowledge.20261106T110000Z-1." + "a" * 64 + ".db",
                                                        "sha256": "a" * 64, "stat": None,
                                                        "permissions": j["database"]["old"]["permissions"]})),
    ("install", lambda j: j["knowledge"].update(restore={"path": "/tmp/r", "sha256": "a" * 64, "stat": None,
                                                         "permissions": j["database"]["old"]["permissions"]})),
    ("install", lambda j: j["knowledge"].update(restored_stat={"device": 1, "inode": 9, "size": 1, "mtime_ns": 1, "ctime_ns": 1})),
    ("keep", lambda j: j["knowledge"].update(promoted_stat={"device": 1, "inode": 9, "size": 1, "mtime_ns": 1, "ctime_ns": 1})),
    ("keep", lambda j: j["knowledge"].update(restored_stat={"device": 1, "inode": 9, "size": 1, "mtime_ns": 1, "ctime_ns": 1})),
    ("keep", lambda j: j["knowledge"].update(old=None)),
    ("keep", lambda j: j["target"]["manifest"]["knowledge_database"].update(sha256="f" * 64)),
    ("degrade", lambda j: j["knowledge"].update(promoted_stat={"device": 1, "inode": 9, "size": 1, "mtime_ns": 1, "ctime_ns": 1})),
    ("degrade", lambda j: j["knowledge"].update(restored_stat={"device": 1, "inode": 9, "size": 1, "mtime_ns": 1, "ctime_ns": 1})),
    ("degrade", lambda j: j["target"]["manifest"].update(knowledge_database=j["before"]["manifest"]["knowledge_database"])),
    ("degrade", lambda j: j["knowledge"].update(old=None)),
])
def test_full_schema6_rejects_invalid_mode_combinations(full_journal: dict, mode: str, mutate) -> None:
    journal = _schema6_journal(full_journal, mode=mode, before_manifest_version=4)
    mutate(journal)
    if journal["target"]["manifest"]["schema_version"] == 4:
        try:
            journal["manifest"]["sha256"] = hashlib.sha256(manifest._encode(journal["target"]["manifest"])).hexdigest()
        except Exception:
            pass
    with pytest.raises(full.FullError):
        full.validate_journal(journal)


def test_full_schema6_version_pairing_and_committed_stat_requirements(full_journal: dict) -> None:
    # Old journals (v3/v4/v5) must reject v4 manifest and must reject knowledge field.
    v5 = _schema5_journal(full_journal)
    v5_with_kb_key = copy.deepcopy(v5)
    v5_with_kb_key["knowledge"] = None
    with pytest.raises(full.FullError):
        full.validate_journal(v5_with_kb_key)

    v5_with_v4_target = copy.deepcopy(v5)
    v5_with_v4_target["target"]["manifest"]["schema_version"] = 4
    v5_with_v4_target["target"]["manifest"]["knowledge_database"] = None
    v5_with_v4_target["manifest"]["sha256"] = hashlib.sha256(
        manifest._encode(v5_with_v4_target["target"]["manifest"])
    ).hexdigest()
    with pytest.raises(full.FullError):
        full.validate_journal(v5_with_v4_target)

    # v6 must reject v3 target manifest.
    v6_bad_target = _schema6_journal(full_journal, mode="degrade", before_manifest_version=3)
    v6_bad_target["target"]["manifest"]["schema_version"] = 3
    v6_bad_target["target"]["manifest"].pop("knowledge_database")
    v6_bad_target["manifest"]["sha256"] = hashlib.sha256(
        manifest._encode(v6_bad_target["target"]["manifest"])
    ).hexdigest()
    with pytest.raises(full.FullError):
        full.validate_journal(v6_bad_target)

    # Committed swap requires backup.stat, stage.stat, promoted_stat and forbids restored_stat.
    for mutate in (
        lambda j: j["knowledge"]["backup"].update(stat=None),
        lambda j: j["knowledge"]["stage"].update(stat=None),
        lambda j: j["knowledge"].update(promoted_stat=None),
        lambda j: j["knowledge"].update(restored_stat={"device": 1, "inode": 9, "size": 1, "mtime_ns": 1, "ctime_ns": 1}),
    ):
        committed = _schema6_journal(full_journal, mode="swap", status="committed", phase="committed")
        mutate(committed)
        with pytest.raises(full.FullError):
            full.validate_journal(committed)

    # Committed install requires stage.stat and promoted_stat.
    for mutate in (
        lambda j: j["knowledge"]["stage"].update(stat=None),
        lambda j: j["knowledge"].update(promoted_stat=None),
    ):
        committed = _schema6_journal(full_journal, mode="install", status="committed", phase="committed")
        mutate(committed)
        with pytest.raises(full.FullError):
            full.validate_journal(committed)


def test_full_schema6_knowledge_advancement_is_monotonic_and_immutable(full_journal: dict) -> None:
    prev = _schema6_journal(full_journal, mode="swap", status="active", phase="prepared")
    nxt = copy.deepcopy(prev)
    stat_backup = {"device": 1, "inode": 701, "size": 2048, "mtime_ns": 10, "ctime_ns": 10}
    stat_stage = {"device": 1, "inode": 702, "size": 4096, "mtime_ns": 20, "ctime_ns": 20}
    stat_prom = {"device": 1, "inode": 703, "size": 4096, "mtime_ns": 30, "ctime_ns": 30}
    nxt["knowledge"]["backup"]["stat"] = stat_backup
    full._advance_knowledge_v6(prev["knowledge"], nxt["knowledge"])
    nxt2 = copy.deepcopy(nxt)
    nxt2["knowledge"]["stage"]["stat"] = stat_stage
    nxt2["knowledge"]["promoted_stat"] = stat_prom
    full._advance_knowledge_v6(nxt["knowledge"], nxt2["knowledge"])

    # Cannot change mode, old, candidate, copy bindings, or overwrite/clear observations.
    for mutate in (
        lambda k: k.update(mode="keep"),
        lambda k: k["old"]["binding"].update(sha256="f" * 64),
        lambda k: k["candidate"]["binding"].update(sha256="f" * 64),
        lambda k: k["backup"].update(sha256="f" * 64),
        lambda k: k["backup"].update(stat=None),
        lambda k: k["backup"].update(stat={**stat_backup, "inode": 999}),
        lambda k: k.update(promoted_stat=None),
        lambda k: k.update(promoted_stat={**stat_prom, "inode": 999}),
    ):
        bad = copy.deepcopy(nxt2["knowledge"])
        mutate(bad)
        with pytest.raises(full.FullError):
            full._advance_knowledge_v6(nxt2["knowledge"], bad)


def test_full_schema6_routing_and_write_entry_stays_old_format(full_journal: dict, tmp_path: Path, monkeypatch) -> None:
    import component_operations as operations
    import component_handoff as handoff
    import component_state as state
    import deployment_admission as admission

    assert operations._full4_record_route({"schema_version": 6}, for_full4=True) is False
    # v6 runtime update without predecessor must be refused by handoff.verify_predecessor
    with pytest.raises(handoff.FullError, match="no predecessor"):
        handoff.verify_predecessor(tmp_path, successor_kind="runtime",
                                   successor={"schema_version": 6, "action": "update", "predecessor": None})

    # Read-only helpers admitted for v6; mutating helpers refused.
    v6 = _schema6_journal(full_journal, mode="swap")
    ro_probe = {
        "schema_version": 5, "kind": "state-preimage", "transaction_kind": "full",
        "image_id": v6["before"]["topology"]["telegram"]["image"]["id"],
        "image_revision": v6["before"]["topology"]["telegram"]["image"]["revision"],
    }
    admission.refuse_inadmissible_state_probe(v6, ro_probe, "full")
    state.verify_schema5_probe_binding(v6, ro_probe)
    with pytest.raises(admission.AdmissionError, match="non-mutating"):
        admission.refuse_inadmissible_state_probe(
            v6, {**ro_probe, "kind": "state-copy-v4"}, "full",
        )

    # Public write_initial_journal accepts v6 in C4 and proceeds to conflict/predecessor admission.
    reached_conflicts: list[bool] = []
    monkeypatch.setattr(admission, "_physical_root", lambda p: p)
    monkeypatch.setattr(admission, "require_lock", lambda p: None)
    monkeypatch.setattr(admission, "_component_conflicts",
                        lambda p: reached_conflicts.append(True) or (_ for _ in ()).throw(
                            admission.AdmissionError("reached-v6-conflict-check")))
    monkeypatch.setattr(full, "CODE_ROOT", tmp_path)
    with pytest.raises(full.FullError):
        full.write_initial_journal(tmp_path, v6, predecessor_raw=b"{}", compose_path=tmp_path / "compose")
    assert reached_conflicts == [True]


def test_full_write_journal_advances_schema6_and_prepare_refuses_schema4(
    full_journal: dict, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import component_inspect as inspect_mod
    import component_operations as operations
    import component_recovery as recovery
    import component_terminal as terminal_ops
    import deployment_admission as admission

    root = tmp_path.resolve()
    deployments = root / ".deployments"
    deployments.mkdir(parents=True, exist_ok=True)
    v6 = _schema6_journal(full_journal, mode="swap", status="active", phase="prepared")
    v6["phase"] = "backup"
    journal_path = deployments / full.JOURNAL_NAME
    journal_path.write_bytes(manifest._encode(v6))

    monkeypatch.setattr(
        full, "_admit_current",
        lambda r, ident, src: (journal_path.read_bytes(), copy.deepcopy(full.load_journal(journal_path))),
    )
    # Valid monotonic advancement: fill backup.stat once and step to retain-rollback.
    advanced = copy.deepcopy(v6)
    advanced["phase"] = "retain-rollback"
    advanced["knowledge"]["backup"]["stat"] = {
        "device": 1, "inode": 801, "size": 2048, "mtime_ns": 10, "ctime_ns": 10,
    }
    full._write_journal(root, advanced)
    saved = full.load_journal(journal_path)
    assert saved["phase"] == "retain-rollback"
    assert saved["knowledge"]["backup"]["stat"]["inode"] == 801

    # Refuses overwriting already-recorded backup.stat on a subsequent write.
    mutated = copy.deepcopy(saved)
    mutated["phase"] = "stop-readers"
    mutated["knowledge"]["backup"]["stat"]["inode"] = 999
    with pytest.raises(full.FullError, match="backup observation changed"):
        full._write_journal(root, mutated)

    # Refuses v3/v4 copyback migration status on schema 6.
    copyback = copy.deepcopy(saved)
    copyback["migrations"]["status"] = "copyback"
    with pytest.raises(full.FullError):
        full._write_journal(root, copyback)

    # full.prepare accepts an installed v4 manifest in C4 (proceeding past schema check to git/source checks).
    v4_manifest = copy.deepcopy(v6["target"]["manifest"])
    previous = {"status": "committed", "target": {"manifest": v4_manifest, "containers": {"api": {}, "telegram": None}}}
    compose = root / "compose"
    compose.write_text("#!/bin/sh\n", encoding="utf-8")
    compose.chmod(0o700)
    reached_git: list[bool] = []
    monkeypatch.setattr(admission, "_physical_root", lambda p: p)
    monkeypatch.setattr(admission, "admit_component", lambda *a, **kw: None)
    monkeypatch.setattr(operations, "_compose_binary", lambda p: p)
    monkeypatch.setattr(terminal_ops, "verify_terminal_for_full4", lambda *a, **kw: (b"{}", previous))
    monkeypatch.setattr(terminal_ops, "_prepare_predecessor", lambda *a, **kw: b"{}")
    monkeypatch.setattr(inspect_mod, "inspect_deployment", lambda _r: {"binding": "recorded", "manifest": v4_manifest})
    monkeypatch.setattr(
        recovery, "safe_git",
        lambda *a, **kw: reached_git.append(True) or (_ for _ in ()).throw(recovery.RecoveryError("reached-git")),
    )
    with pytest.raises(full.FullError):
        full.prepare(
            root, root / "cand.db", {"selection": "none", "artifacts": {}, "recipes": {}},
            compose_path=compose,
        )
    assert reached_git == [True]
