#!/usr/bin/env python3
"""Full component/data transactions and their exact-source recovery records."""
from __future__ import annotations

import copy
from datetime import datetime, timezone
import hashlib
import os
from pathlib import Path
import secrets
import stat
import subprocess
import sys
import time
from typing import Any

CODE_ROOT = Path(__file__).resolve().parents[1]
sys.dont_write_bytecode = True
sys.path.insert(0, str(CODE_ROOT / "scripts"))
import component_recovery as recovery  # noqa: E402
import component_inspect as adoption  # noqa: E402
import component_adopt_probe as probe  # noqa: E402
import component_journal_runtime as runtime  # noqa: E402
import component_runtime as runtime_bridge  # noqa: E402
import product_manifest as manifest  # noqa: E402

import component_terminal as terminal_ops  # noqa: E402
from component_terminal_full import (  # noqa: E402
    verify_terminal as verify_terminal,
    terminal_health as terminal_health,
    retire_committed as retire_committed,
)

from component_handoff import (  # noqa: E402
    _verify_handoff_containers as _verify_handoff_containers,
    _verify_null_manifest_handoff as _verify_null_manifest_handoff,
    verify_handoff as verify_handoff,
    verify_predecessor as verify_predecessor,
    _sync_handoff_markers as _sync_handoff_markers,
)
from component_handoff_finish import finish_handoff as finish_handoff  # noqa: E402

from component_journal_full import (  # noqa: E402
    JOURNAL_NAME as JOURNAL_NAME,
    SCHEMA_VERSION as SCHEMA_VERSION,
    FULL4_SCHEMA_VERSION as FULL4_SCHEMA_VERSION,
    PREVIOUS_SCHEMA_VERSION as PREVIOUS_SCHEMA_VERSION,
    FULL6_SCHEMA_VERSION as FULL6_SCHEMA_VERSION,
    PRESERVED_STATE_SCHEMA_VERSIONS as PRESERVED_STATE_SCHEMA_VERSIONS,
    UNTOUCHED_ROLLBACK_SCHEMA_VERSIONS as UNTOUCHED_ROLLBACK_SCHEMA_VERSIONS,
    SCHEMA_VERSIONS as SCHEMA_VERSIONS,
    KNOWLEDGE_MODES as KNOWLEDGE_MODES,
    PHASES as PHASES,
    _BACKUP as _BACKUP,
    _KB_BACKUP as _KB_BACKUP,
    _VERIFY as _VERIFY,
    _KB_VERIFY as _KB_VERIFY,
    FullError as FullError,
    _fail as _fail,
    _full4_endpoint_route as _full4_endpoint_route,
    _optional_stat as _optional_stat,
    _optional_preimage as _optional_preimage,
    _permissions as _permissions,
    _migrations as _migrations,
    _V5_ITEM_KEYS as _V5_ITEM_KEYS,
    _compatibility_v5 as _compatibility_v5,
    _v5_rollback_evidence as _v5_rollback_evidence,
    _migrations_v5 as _migrations_v5,
    _endpoint_hash as _endpoint_hash,
    _same_writer_view as _same_writer_view,
    _same_endpoint_route as _same_endpoint_route,
    _cleanup_removed as _cleanup_removed,
    _retained_reply_proof as _retained_reply_proof,
    _validate_quiescent_v4 as _validate_quiescent_v4,
    _compatibility_source_v4 as _compatibility_source_v4,
    _compatibility_v4 as _compatibility_v4,
    _copy_progress_v4 as _copy_progress_v4,
    _migrations_v4 as _migrations_v4,
    validate_journal as validate_journal,
    load_journal as load_journal,
)


_FORWARD = (
    "prepared", "state-plan", "backup", "retain-rollback", "stop-readers", "state-snapshot",
    "state-migrate", "stage-db", "promote-db", "activate-readers", "actual-health-bindings",
    "immutable-manifest", "deploy-commit", "deploy-current", "committed",
)
_ROLLBACK = ("rollback-stop-readers", "rollback-copyback", "rollback-restore-db",
             "rollback-containers", "rollback-pointers", "rolled-back")


class CompanionKnowledgeFullError(FullError):
    """Non-secret operator guidance when companion knowledge.db blocks full-update."""


def _prepare_request(request: Any) -> tuple[list[str], dict[str, Any], dict[str, dict[str, Any]]]:
    """Validate one FULL request: completed artifacts, never producer receipts.

    A selection of ``none`` is a database-only transaction and must carry no
    artifact. Every selected component names exactly one registered acquisition;
    the recipe set stays a subset of the selection.
    """
    if type(request) is dict and set(request) == {"selection", "receipts", "recipes"}:
        request = {**request, "artifacts": {}}
    elif type(request) is dict and set(request) == {"selection", "artifacts", "recipes"}:
        request = {"selection": request["selection"], "receipts": {},
                   "artifacts": request["artifacts"], "recipes": request["recipes"]}
    if type(request) is not dict or set(request) != {"selection", "receipts", "artifacts", "recipes"}:
        _fail("full request is invalid")
    if request["receipts"] != {}:
        _fail("producer build receipts are protocol-1 inputs and cannot be used by this source")
    selections = {"none": [], "api": ["api"], "telegram": ["telegram"], "both": ["api", "telegram"]}
    selection = selections.get(request["selection"]) if type(request["selection"]) is str else None
    artifacts, recipes = request["artifacts"], request["recipes"]
    if selection is None or type(artifacts) is not dict or set(artifacts) != set(selection):
        _fail("one completed artifact is required for each selected component")
    if type(recipes) is not dict or not set(recipes).issubset(selection):
        _fail("recipes must refer only to selected images")
    if "api" in recipes:
        _fail("API target recipe changes are unsupported")
    for receipt_path in artifacts.values():
        if not isinstance(receipt_path, (str, Path)) or not os.fspath(receipt_path):
            _fail("artifact input must be an acquisition receipt path")
    return selection, artifacts, recipes


def _discard_prepared_candidate(prepared: tuple[Path, str] | None, *, include_kb: bool = False) -> None:
    """Remove the refused preparation's own unreferenced candidate copies.

    A refused ``full-update`` must leave no owned database copy behind: nothing
    references the candidates because the journal is published only after
    preparation succeeds.
    """
    if prepared is None:
        return
    root, identifier = prepared
    import component_full_db as full_db  # noqa: PLC0415

    first_error: Exception | None = None
    discards = (full_db.discard_candidate, full_db.discard_kb_candidate) if include_kb else (full_db.discard_candidate,)
    for discard in discards:
        try:
            discard(root, identifier)
        except full_db.FullDatabaseError as exc:
            if first_error is None:
                first_error = exc
    if first_error is not None:
        raise FullError("full transaction preparation was refused and its candidate copy could not be "
                        "discarded") from first_error


def _check_journal_disk_space(root: Path, journal: dict[str, Any]) -> None:
    """Verify sufficient free space for pending backups, stages, and rollback headroom."""
    import component_full_db as full_db  # noqa: PLC0415

    backup_dir = root / "data" / "deployment-backups"
    database = journal["database"]
    terms_dir = Path(database["old"]["binding"]["path"]).parent
    old_terms_size = database["old"]["stat"]["size"]
    cand_terms_size = database["candidate"]["stat"]["size"]
    requirements: list[tuple[Path, int]] = []
    if database["backup"]["stat"] is None:
        requirements.append((backup_dir, old_terms_size))
    if database["stage"]["stat"] is None and database["promoted_stat"] is None:
        requirements.append((terms_dir, cand_terms_size + old_terms_size))
    if journal["schema_version"] == FULL6_SCHEMA_VERSION:
        knowledge = journal["knowledge"]
        mode = knowledge["mode"]
        if mode == "swap":
            kb_dir = Path(knowledge["old"]["binding"]["path"]).parent
            old_kb_size = knowledge["old"]["stat"]["size"]
            cand_kb_size = knowledge["candidate"]["stat"]["size"]
            if knowledge["backup"]["stat"] is None:
                requirements.append((backup_dir, old_kb_size))
            if knowledge["stage"]["stat"] is None and knowledge["promoted_stat"] is None:
                requirements.append((kb_dir, cand_kb_size + old_kb_size))
        elif mode == "install":
            kb_dir = Path(journal["target"]["manifest"]["knowledge_database"]["path"]).parent
            cand_kb_size = knowledge["candidate"]["stat"]["size"]
            if knowledge["stage"]["stat"] is None and knowledge["promoted_stat"] is None:
                requirements.append((kb_dir, cand_kb_size))
    full_db.check_disk_space(requirements)


def prepare(root: Path, candidate_db: Path, request: dict[str, Any], *, compose_path: Path,
            expected_sha: str | None = None,
            allow_knowledge_degrade: bool = False,
            candidate_kb: Path | None = None) -> dict[str, Any]:
    """Construct a FULL5 (single-DB) or FULL6 (dual-DB) journal from the adopted deployment."""
    import component_build as build  # noqa: PLC0415
    import component_full_db as full_db  # noqa: PLC0415
    import component_observe as observe  # noqa: PLC0415
    import component_prepare as prepare_runtime  # noqa: PLC0415
    import component_operations as transaction  # noqa: PLC0415
    import component_wheel_build as wheel  # noqa: PLC0415
    import deployment_admission as admission  # noqa: PLC0415
    import package_recovery_source as capsule  # noqa: PLC0415

    prepared: tuple[Path, str] | None = None
    try:
        if candidate_kb is not None and allow_knowledge_degrade:
            raise CompanionKnowledgeFullError(
                "--candidate-kb and --allow-knowledge-degrade cannot be combined; "
                "pass either a verified --candidate-kb or --allow-knowledge-degrade"
            )
        root = admission._physical_root(root)
        admission.admit_component(root, operation="full-update", code_root=CODE_ROOT)
        selection, artifacts, recipes = _prepare_request(request)
        compose_path = transaction._compose_binary(compose_path)
        terminal = terminal_ops.verify_terminal_for_full4(root, compose_path=compose_path)
        if terminal is None:
            _fail("full update requires an adopted terminal deployment")
        predecessor_raw = terminal_ops._prepare_predecessor(root, compose_path, for_full4=True)
        terminal = terminal_ops.verify_terminal_for_full4(root, compose_path=compose_path)
        if terminal is None or terminal[0] != predecessor_raw:
            _fail("terminal predecessor changed during preparation")
        previous = terminal[1]
        committed = previous["status"] == "committed"
        old = previous["target"]["manifest"] if committed else previous["before"]["manifest"]
        prior_containers = previous["target"]["containers"] if committed else previous["before"]["containers"]
        current = adoption.inspect_deployment(root)
        if old is None or current["binding"] != "recorded" or current["manifest"] != old:
            _fail("current manifest differs from the adopted terminal deployment")
        if old["schema_version"] not in manifest.SUPPORTED_MANIFEST_SCHEMA_VERSIONS:
            _fail("full update requires a schema-2, schema-3, or schema-4 deployment")
        if any(old["components"][name] is None for name in selection):
            _fail("selected image belongs to an absent component")
        commit = recovery.safe_git(root, "rev-parse", "--verify", "HEAD^{commit}", lock_root=root).decode("ascii").strip()
        tree = recovery.safe_git(root, "rev-parse", "--verify", "HEAD^{tree}", lock_root=root).decode("ascii").strip()
        if expected_sha is not None and runtime._match(expected_sha, runtime._HEX40, "expected source commit") != commit:
            _fail("source commit differs from --expected-sha")
        recovery._load_packager(root / "scripts/package_recovery_source.py")
        recovery._verify_clean_source(root, commit, tree)
        source = recovery.prepare_source(root, commit, tree, compose_path=compose_path)
        compose_path = recovery._verify_bound_compose(root, source)
        old_stat = manifest.verify_database_binding(old["database"])
        old_permissions = full_db.permissions(Path(old["database"]["path"]))
        before: dict[str, Any] = {"api": None, "telegram": None}
        snapshots: dict[str, Any] = {}
        api_actual: dict[str, Any] | None = None
        key = os.urandom(32)
        for name in ("api", "telegram"):
            component = old["components"][name]
            if component is None:
                continue
            prior = prior_containers[name]
            if prior is None:
                _fail("terminal container record is missing")
            snapshot = transaction._snapshot(root, component)
            actual = transaction._observed(prior["id"], snapshot, key)
            transaction._recipe_matches(actual, snapshot)
            if not transaction._same_container_binding(actual["container"], prior):
                _fail("installed component binding changed")
            image = transaction._image(snapshot["image_id"])
            if (transaction._effective_environment(snapshot, image, compose_path, root) !=
                    transaction._env_map(observe._inspect(actual["container"]["id"])["Config"].get("Env"))):
                _fail("installed environment cannot be reproduced")
            before[name], snapshots[name] = actual["container"], snapshot
            if name == "api":
                api_actual = actual
        identifier = manifest.new_deployment_id()
        prepared = (root, identifier)
        candidate_path = Path(os.path.abspath(os.fspath(candidate_db)))
        candidate = full_db.prepare_candidate(root, candidate_path, identifier)
        try:
            kb_plan = full_db.plan_companion_knowledge(
                root,
                identifier,
                api_actual,
                old,
                candidate,
                old_permissions,
                candidate_kb=candidate_kb,
                allow_knowledge_degrade=allow_knowledge_degrade,
            )
        except full_db.CompanionKnowledgeError as exc:
            raise CompanionKnowledgeFullError(str(exc)) from exc
        target = copy.deepcopy(old)
        target.update(deployment_id=identifier,
                      deployment_utc=datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                      operations={"repository": "My-Denia/WuwaTerm", "source_commit": commit,
                                  "source_tree": tree, "source_tool_sha256": source["source_tool_sha256"]},
                      database={**candidate["binding"], "path": old["database"]["path"]})
        target_containers = copy.deepcopy(before)
        references: dict[str, tuple[Any, ...]] = {}
        target_manifest_version = (
            manifest.DUAL_DB_MANIFEST_SCHEMA_VERSION
            if kb_plan is not None
            else manifest.MANIFEST_SCHEMA_VERSION
        )
        for name in ("api", "telegram"):
            component = target["components"][name]
            if (component is not None and name not in selection
                    and component["provenance"]["kind"] not in manifest.PROVENANCE_KINDS[target_manifest_version]):
                _fail(f"unselected {name} provenance cannot be recorded in a schema-{target_manifest_version} manifest")
        target["schema_version"] = target_manifest_version
        if kb_plan is not None:
            target["knowledge_database"] = copy.deepcopy(kb_plan["target_kb"])
        else:
            target.pop("knowledge_database", None)
        for name in selection:
            facts, image, receipt, bundle = prepare_runtime.artifact_input(root, name, artifacts[name])
            image_id = facts["image"]["id"]
            if name in recipes:
                requested, inputs = prepare_runtime._render_recipe(root, recipes[name], image, compose_path)
                for path, identity in inputs.items():
                    if path in references and references[path] != identity:
                        _fail("Compose input changed between selected recipes")
                    references[path] = identity
            if name == "api":
                if name in recipes:
                    _fail("API target recipe changes are unsupported")
                snapshot = {**copy.deepcopy(snapshots[name]), "image_id": image_id}
            elif name == "telegram":
                # Counterexample 1: the legacy wrapper's effective DB path and
                # state bindings are translated, never re-derived.
                snapshot = prepare_runtime.translate_preserved_recipe(
                    copy.deepcopy(snapshots[name]), observe._inspect(before[name]["id"]), image)
            else:
                snapshot = {**copy.deepcopy(snapshots[name]), "image_id": image_id}
                manifest.validate_recipe_snapshot(snapshot)
                manifest.verify_poll_health_mount(
                    snapshot, effective_uid=int((snapshot["user"] or "0").split(":", 1)[0]))
            if name in recipes:
                prepare_runtime.refuse_target_recipe_change(snapshot, requested)
            path, digest = manifest.write_recipe_snapshot(root, snapshot)
            recipe = {key: snapshot[key] for key in manifest._RECIPE_FIELDS}
            recipe.update(snapshot_path=path, sha256=digest)
            built = {**facts, "recipe": recipe}
            manifest.verify_artifact_binding(name, built, receipt, bundle)
            target["components"][name] = built
            target_containers[name].update(id=None, image_id=image_id, project=snapshot["project"],
                                           service=snapshot["service"], name=None, started_at=None,
                                           restart_count=None, transaction_label=identifier)
        manifest.validate_manifest(target)
        old_pointers = {".deploy_commit": transaction._pointer(root, ".deploy_commit"),
                        ".deploy_current": transaction._pointer(root, ".deploy_current")}
        new_pointers = {".deploy_commit": {"present": True, "bytes": commit + "\n"},
                        ".deploy_current": {"present": True, "bytes": identifier + "\n"}}
        backup_name = (f"data/deployment-backups/terms.{identifier[:16]}-{int(identifier[17:], 16)}."
                       f"{old['database']['sha256']}.db")
        stage_name = str(Path(old["database"]["path"]).parent / f".component-full-promote-{identifier}.db")
        restore_name = str(Path(old["database"]["path"]).parent / f".component-full-restore-{identifier}.db")
        predecessor_kind = "full" if previous["kind"] == "component-full" else "runtime"
        journal_schema = FULL6_SCHEMA_VERSION if kb_plan is not None else SCHEMA_VERSION
        journal: dict[str, Any] = {
            "schema_version": journal_schema, "kind": "component-full", "transaction_id": identifier,
            "action": "update", "status": "active", "phase": "prepared", "source": source,
            "predecessor": runtime.predecessor_reference(predecessor_kind, previous["transaction_id"], terminal[0]),
            "selection": selection, "before": {"manifest": copy.deepcopy(old),
                "topology": copy.deepcopy(old["components"]), "containers": before},
            "target": {"manifest": target, "containers": target_containers},
            "database": {"old": {"binding": copy.deepcopy(old["database"]), "stat": old_stat,
                                 "permissions": old_permissions}, "candidate": candidate,
                         "backup": {"path": backup_name, "sha256": old["database"]["sha256"],
                                    "stat": None, "permissions": old_permissions},
                         "stage": {"path": stage_name, "sha256": candidate["binding"]["sha256"],
                                   "stat": None, "permissions": old_permissions},
                         "restore": {"path": restore_name, "sha256": old["database"]["sha256"],
                                     "stat": None, "permissions": old_permissions},
                         "promoted_stat": None, "restored_stat": None},
            "api_identity": copy.deepcopy(old["api_identity"]),
            "migrations": {"status": "pending" if old["components"]["telegram"] else "not-applicable", "items": []},
            "pointers": {"old": old_pointers, "target": new_pointers},
            "manifest": {"deployment_id": identifier, "path": f".deployments/products/{identifier}.json",
                         "sha256": hashlib.sha256(manifest._encode(target)).hexdigest()},
        }
        if kb_plan is not None:
            journal["knowledge"] = kb_plan["knowledge"]
        validate_journal(journal)
        _check_journal_disk_space(root, journal)
        context = copy.deepcopy(journal)
        context["database"] = {"binding": old["database"], "stat": old_stat}
        if kb_plan is not None and kb_plan["knowledge"]["old"] is not None:
            context["knowledge_database"] = {
                "binding": kb_plan["knowledge"]["old"]["binding"],
                "stat": kb_plan["knowledge"]["old"]["stat"],
            }
        context["migrations"] = []
        transaction._verify_live_topology(root, context, which="before", compose_path=compose_path,
                                          full4_endpoints=_full4_endpoint_route(journal))
        if any(adoption._compose_input(Path(path)) != identity for path, identity in references.items()):
            _fail("Compose input changed during preparation")
        latest = terminal_ops.verify_terminal_for_full4(root, compose_path=compose_path)
        if latest is None or latest[0] != terminal[0] or full_db.permissions(Path(old["database"]["path"])) != old_permissions:
            _fail("terminal deployment changed during full preparation")
        if kb_plan is not None and kb_plan["knowledge"]["old"] is not None:
            old_kb = kb_plan["knowledge"]["old"]
            if full_db.permissions(Path(old_kb["binding"]["path"])) != old_kb["permissions"]:
                _fail("companion knowledge database permissions changed during full preparation")
        return journal
    except FullError:
        _discard_prepared_candidate(prepared, include_kb=candidate_kb is not None)
        raise
    except (admission.AdmissionError, build.BuildError, wheel.WheelBuildError, capsule.CapsuleError,
            recovery.RecoveryError, runtime.JournalError, transaction.TransactionError, observe.ObservationError,
            manifest.ManifestError, full_db.FullDatabaseError, OSError, ValueError, TypeError, KeyError) as exc:
        _discard_prepared_candidate(prepared, include_kb=candidate_kb is not None)
        raise FullError("full transaction preparation was refused") from exc


def _verify_initial_preimage(root: Path, journal: dict[str, Any], predecessor: dict[str, Any],
                             predecessor_raw: bytes, *, compose_path: Path, run_verifier: bool) -> None:
    """Recheck the verified terminal winner and all FULL inputs before publish."""
    import component_full_db as full_db  # noqa: PLC0415
    import component_operations as transaction  # noqa: PLC0415

    journal = validate_journal(journal)
    if journal["status"] != "active" or journal["phase"] != "prepared":
        _fail("full successor is not prepared")
    kind = "full" if predecessor["kind"] == "component-full" else "runtime"
    if journal["predecessor"] != runtime.predecessor_reference(kind, predecessor["transaction_id"], predecessor_raw):
        _fail("full successor predecessor binding differs")
    won = "target" if predecessor["status"] == "committed" else "before"
    old = predecessor["target"]["manifest"] if won == "target" else predecessor["before"]["manifest"]
    records = predecessor[won]["containers"]
    pointers = predecessor["pointers"]["target" if won == "target" else "old"]
    if (old is None or journal["before"]["manifest"] != old or journal["before"]["topology"] != old["components"]
            or journal["pointers"]["old"] != pointers):
        _fail("full successor deployment preimage differs")
    for name in ("api", "telegram"):
        previous, current = records[name], journal["before"]["containers"][name]
        if (previous is None) != (current is None):
            _fail("full successor installation differs")
        if previous is not None and not transaction._same_container_binding(previous, current):
            _fail("full successor container binding differs")
    source = journal["source"]
    recovery._load_packager(CODE_ROOT / "scripts/package_recovery_source.py")
    recovery._verify_clean_source(root, source["commit"], source["tree"])
    if runtime.tool_bytes_identity(CODE_ROOT) != source["tool_bytes_sha256"]:
        _fail("full successor source tools changed")
    transaction._verify_saved_source(root, source)
    if recovery._verify_bound_compose(root, source) != compose_path:
        _fail("full successor Compose identity differs")
    if manifest.read_manifest(root, old["deployment_id"]) != old:
        _fail("full successor prior manifest differs")
    old_db = journal["database"]["old"]
    if (manifest.verify_database_binding(old_db["binding"]) != old_db["stat"]
            or full_db.permissions(Path(old_db["binding"]["path"])) != old_db["permissions"]):
        _fail("full successor database preimage differs")
    candidate = journal["database"]["candidate"]
    if run_verifier:
        full_db.verify_candidate(root, candidate, journal["transaction_id"])
    else:
        full_db._candidate_record(root, candidate, journal["transaction_id"])
    if journal["schema_version"] == FULL6_SCHEMA_VERSION:
        knowledge = journal["knowledge"]
        mode = knowledge["mode"]
        terms_cand_path = root / candidate["path"]
        if knowledge["old"] is not None:
            old_kb = knowledge["old"]
            if (manifest.verify_knowledge_database_binding(
                    old_kb["binding"], terms_path=old_db["binding"]["path"]) != old_kb["stat"]
                    or full_db.permissions(Path(old_kb["binding"]["path"])) != old_kb["permissions"]):
                _fail("full successor knowledge preimage differs")
        if mode == "install":
            install_target = Path(journal["target"]["manifest"]["knowledge_database"]["path"])
            with manifest._directory(install_target.parent, (), create=False) as directory:
                manifest._reject_sidecars(directory, install_target.name)
                if full_db._exists(directory, install_target.name):
                    _fail("full successor install knowledge target already exists")
        if knowledge["candidate"] is not None:
            if run_verifier:
                full_db.verify_kb_candidate(root, knowledge["candidate"], terms_cand_path, journal["transaction_id"])
            else:
                full_db._kb_candidate_record(root, knowledge["candidate"], journal["transaction_id"])
        if mode == "keep" and run_verifier:
            full_db._verify_kb_file(
                root, Path(knowledge["old"]["binding"]["path"]), terms_cand_path, journal["transaction_id"],
            )
    _check_journal_disk_space(root, journal)
    transaction._verify_old_topology(root, journal, compose_path=compose_path, predecessor_raw=predecessor_raw,
                                     allow_probe=False, database_binding_override=old_db["binding"])
    if "api" in journal["selection"]:
        transaction._verify_candidate(root, journal)
    if "telegram" in journal["selection"]:
        transaction._telegram_receipt(root, journal)
    transaction._require_target_manifest_absent(root, journal)
    transaction._exact_pointers(root, journal, "old")
    context = copy.deepcopy(journal)
    context["database"] = {"binding": old_db["binding"], "stat": old_db["stat"]}
    if journal["schema_version"] == FULL6_SCHEMA_VERSION and journal["knowledge"]["old"] is not None:
        context["knowledge_database"] = {
            "binding": journal["knowledge"]["old"]["binding"],
            "stat": journal["knowledge"]["old"]["stat"],
        }
    context["migrations"] = []
    transaction._verify_live_topology(root, context, which="before", compose_path=compose_path,
                                      full4_endpoints=_full4_endpoint_route(journal))


def _publish_initial_full_journal(directory: int, raw: bytes) -> None:
    """Publish a new FULL marker with one link and no parsed temporary."""
    manifest._publish_unnamed(directory, JOURNAL_NAME, raw, mode=0o600)


def write_initial_journal(root: Path, successor: dict[str, Any], *, predecessor_raw: bytes,
                          compose_path: Path) -> None:
    """Publish a FULL successor and retire only its exact terminal marker."""
    import deployment_admission as admission  # noqa: PLC0415

    try:
        root = admission._physical_root(root)
        if root != CODE_ROOT:
            _fail("full successor source and deployment roots differ")
        admission.require_lock(root)
        journal = validate_journal(copy.deepcopy(successor))
        admission._component_conflicts(root)
        terminal_verify = (terminal_ops.verify_terminal_for_full4
                           if journal["schema_version"] in UNTOUCHED_ROLLBACK_SCHEMA_VERSIONS
                           else terminal_ops.verify_terminal)
        terminal = terminal_verify(root, compose_path=compose_path)
        if terminal is None or terminal[0] != predecessor_raw:
            _fail("full terminal predecessor changed")
        previous = terminal[1]
        terminal_ops._predecessor_health(root, previous)
        checked = terminal_verify(root, compose_path=compose_path)
        if checked is None or checked[0] != predecessor_raw:
            _fail("full terminal changed during readiness")
        _verify_initial_preimage(root, journal, previous, predecessor_raw, compose_path=compose_path, run_verifier=True)
        raw = manifest._encode(journal)
        previous_kind = "full" if previous["kind"] == "component-full" else "runtime"
        previous_name = JOURNAL_NAME if previous_kind == "full" else runtime.JOURNAL_NAME
        with manifest._directory(root, (".deployments",), create=False) as directory:
            with manifest._directory(root, (".deployments", f"component-{previous_kind}-history"), create=True) as history:
                manifest._write_file(history, previous["transaction_id"] + ".json", predecessor_raw, reuse=True)
            checked = terminal_verify(root, compose_path=compose_path)
            if checked is None or checked[0] != predecessor_raw:
                _fail("full terminal changed after archival")
            _verify_initial_preimage(root, journal, previous, predecessor_raw, compose_path=compose_path, run_verifier=False)
            if runtime._read_regular(root / ".deployments" / previous_name) != predecessor_raw:
                _fail("full predecessor changed before publication")
            if previous_kind == "runtime":
                _publish_initial_full_journal(directory, raw)
            else:
                temporary = ".component-full-journal-" + secrets.token_hex(16)
                fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                             0o600, dir_fd=directory)
                try:
                    with os.fdopen(fd, "wb") as stream:
                        stream.write(raw)
                        stream.flush()
                        os.fsync(stream.fileno())
                    if runtime._read_regular(root / ".deployments" / JOURNAL_NAME) != predecessor_raw:
                        _fail("full predecessor changed during replacement")
                    os.replace(temporary, JOURNAL_NAME, src_dir_fd=directory, dst_dir_fd=directory)
                    os.fsync(directory)
                finally:
                    try:
                        os.unlink(temporary, dir_fd=directory)
                    except FileNotFoundError:
                        pass
            if runtime._read_regular(root / ".deployments" / JOURNAL_NAME) != raw:
                _fail("full successor readback differs")
            if previous_kind == "runtime":
                verify_handoff(root, successor_kind="full", successor=journal,
                               predecessor=previous, predecessor_raw=predecessor_raw)
                if runtime._read_regular(root / ".deployments" / runtime.JOURNAL_NAME) != predecessor_raw:
                    _fail("runtime predecessor changed before handoff removal")
                os.unlink(runtime.JOURNAL_NAME, dir_fd=directory)
                os.fsync(directory)
        if runtime._read_regular(root / ".deployments" / JOURNAL_NAME) != raw:
            _fail("full successor changed after publication")
    except FullError:
        raise
    except Exception as exc:
        raise FullError("full successor journal could not be published") from exc


def _admit_current(root: Path, identifier: str, source_id: str) -> tuple[bytes, dict[str, Any]]:
    import deployment_admission as admission  # noqa: PLC0415

    admission.require_lock(root)
    if root != CODE_ROOT:
        journal = admission.admit_full_recovery(root, transaction_id=identifier,
                                                source_tool_sha256=source_id, code_root=CODE_ROOT)
        raw = runtime._read_regular(root / ".deployments" / JOURNAL_NAME)
        if runtime._decode(raw) != journal:
            _fail("full journal changed after recovery admission")
    else:
        path = root / ".deployments" / JOURNAL_NAME
        raw = runtime._read_regular(path)
        journal = validate_journal(runtime._decode(raw))
        source = journal["source"]
        if journal["transaction_id"] != identifier or source["source_tool_sha256"] != source_id:
            _fail("full journal identity differs")
        recovery._load_packager(root / "scripts/package_recovery_source.py")
        recovery._verify_clean_source(root, source["commit"], source["tree"])
        if runtime.tool_bytes_identity(root) != source["tool_bytes_sha256"]:
            _fail("full journal source tools differ")
        recovery._verify_bootstrap(root, source)
        recovery._verify_capsule(root, source)
        recovery._verify_bound_compose(root, source)
        verify_predecessor(root, successor_kind="full", successor=journal)
        admission._component_conflicts(root, allowed_full_id=identifier)
        if runtime._read_regular(path) != raw:
            _fail("full journal changed during admission")
    if admission._present(root / ".deployments" / runtime.JOURNAL_NAME):
        _fail("full predecessor handoff requires recovery before mutation")
    for name, pattern in ((".deploy_commit", runtime._HEX40), (".deploy_current", runtime._DEPLOYMENT_ID)):
        current = runtime._read_pointer(root, name, pattern)
        actual = {"present": current is not None, "bytes": None if current is None else current + "\n"}
        if actual not in (journal["pointers"]["old"][name], journal["pointers"]["target"][name]):
            _fail("full transaction pointer drift")
    return raw, journal


def _advance_migrations_v4(previous: dict[str, Any], current: dict[str, Any]) -> None:
    if not previous["items"]:
        return
    old_items = {item["kind"]: item for item in previous["items"]}
    if set(old_items) != {item["kind"] for item in current["items"]}:
        _fail("full journal migration kinds changed")
    for item in current["items"]:
        old = old_items[item["kind"]]
        for key in ("kind", "action", "old_endpoint", "new_endpoint", "legacy_endpoint"):
            if old[key] != item[key]:
                _fail("full journal endpoint binding changed")
        for key in ("quiescent_old_endpoint", "quiescent_new_endpoint", "quiescent_legacy_endpoint",
                    "retained_reply_proof", "forward_old_readback", "progressed_endpoint"):
            if old[key] is not None and old[key] != item[key]:
                _fail("full journal endpoint observation changed")
        for key in ("compatibility", "rollback_compatibility"):
            prior, current_evidence = old[key], item[key]
            if prior is None:
                if current_evidence is not None and current_evidence["status"] != "pending":
                    _fail("native comparison must begin with a durable clock")
            elif (current_evidence is None or any(prior[field] != current_evidence[field]
                  for field in ("raw_sha256", "old_writeable", "clock"))
                  or (prior["status"] == "complete" and prior != current_evidence)):
                _fail("native comparison binding changed")
        phases = ("intent", "reserved", "writing", "staged", "publish-intent", "published")
        for key in ("forward", "rollback"):
            prior, next_copy = old[key], item[key]
            if prior is None:
                if next_copy is not None and next_copy["phase"] != "intent":
                    _fail("full copy must begin with durable intent")
                continue
            if next_copy is None or prior["binding"] != next_copy["binding"]:
                _fail("full copy binding changed")
            old_index, new_index = phases.index(prior["phase"]), phases.index(next_copy["phase"])
            if (new_index not in (old_index, old_index + 1)
                    or prior["discard"] is not None and new_index != old_index):
                _fail("full copy progress skipped or regressed")
            for field in ("stage_before", "reservation", "staged", "published"):
                if prior[field] is not None and prior[field] != next_copy[field]:
                    _fail("full copy durable observation changed")
            old_discard, new_discard = prior["discard"], next_copy["discard"]
            if old_discard is None:
                if new_discard is not None and new_discard["phase"] != "intent":
                    _fail("full discard must begin with durable intent")
            elif (new_discard is None or old_discard["copy_phase"] != new_discard["copy_phase"]
                  or (old_discard["phase"], new_discard["phase"]) not in (
                      ("intent", "intent"), ("intent", "removed"), ("removed", "removed"))
                  or old_discard["stage_after"] is not None and old_discard["stage_after"] != new_discard["stage_after"]):
                _fail("full discard progress changed")
        prior, cleanup = old["cleanup"], item["cleanup"]
        if prior is None:
            if cleanup is not None and cleanup["phase"] != "intent":
                _fail("full cleanup must begin with durable intent")
        else:
            if cleanup is None or any(prior[field] != cleanup[field] for field in (
                    "created_entry_claim_sha256", "post_stop_new_endpoint", "old_published_endpoint")):
                _fail("full cleanup binding changed")
            if prior["removed_endpoint"] is not None and prior["removed_endpoint"] != cleanup["removed_endpoint"]:
                _fail("full cleanup readback changed")
            if (prior["phase"], cleanup["phase"]) not in (("intent", "intent"), ("intent", "removed"),
                                                         ("removed", "removed")):
                _fail("full cleanup progress regressed")


def _advance_migrations_v5(previous: dict[str, Any], current: dict[str, Any]) -> None:
    """Allow only evidence to appear; never a path, action or copy claim."""
    if not previous["items"]:
        return
    previous_items = {item["kind"]: item for item in previous["items"]}
    if set(previous_items) != {item["kind"] for item in current["items"]}:
        _fail("full journal migration kinds changed")
    for item in current["items"]:
        old_item = previous_items[item["kind"]]
        for key in ("kind", "action", "old_effective_path", "new_effective_path", "old_target_path",
                    "new_target_path", "old_legacy_path", "new_legacy_path"):
            if old_item[key] != item[key]:
                _fail("full journal migration path binding changed")
        for key in ("old_preimage", "new_preimage", "legacy_preimage", "compatibility", "rollback_compatibility"):
            if old_item[key] is not None and old_item[key] != item[key]:
                _fail("full journal migration observation changed")


def _advance_knowledge_v6(previous: dict[str, Any], current: dict[str, Any]) -> None:
    """Enforce immutable identities and write-once observations on v6 knowledge state."""
    if previous["mode"] != current["mode"]:
        _fail("full journal knowledge mode changed")
    if previous["old"] != current["old"] or previous["candidate"] != current["candidate"]:
        _fail("full journal knowledge preimage changed")
    for name in ("backup", "stage", "restore"):
        old_entry, new_entry = previous[name], current[name]
        if (old_entry is None) != (new_entry is None):
            _fail(f"full journal knowledge {name} presence changed")
        if old_entry is not None:
            for key in ("path", "sha256", "permissions"):
                if old_entry[key] != new_entry[key]:
                    _fail(f"full journal knowledge {name} binding changed")
            if old_entry["stat"] is not None and old_entry["stat"] != new_entry["stat"]:
                _fail(f"full journal knowledge {name} observation changed")
    for name in ("promoted_stat", "restored_stat"):
        if previous[name] is not None and previous[name] != current[name]:
            _fail(f"full journal knowledge {name} observation changed")


def _write_journal(root: Path, value: dict[str, Any]) -> None:
    """Durably advance only one bound full journal under its existing FD9."""
    root = Path(root)
    journal = validate_journal(copy.deepcopy(value))
    raw_before, previous = _admit_current(root, journal["transaction_id"], journal["source"]["source_tool_sha256"])
    if previous["status"] in ("committed", "rolled_back"):
        _fail("terminal full transaction is immutable")
    old_phase, new_phase = previous["phase"], journal["phase"]
    forward = old_phase in _FORWARD and new_phase in _FORWARD and (
        _FORWARD.index(new_phase) in (_FORWARD.index(old_phase), _FORWARD.index(old_phase) + 1))
    rollback = old_phase in _ROLLBACK and new_phase in _ROLLBACK and (
        _ROLLBACK.index(new_phase) in (_ROLLBACK.index(old_phase), _ROLLBACK.index(old_phase) + 1))
    untouched = ((old_phase in ("prepared", "state-plan", "backup") and new_phase == "rollback-untouched")
                 or (old_phase == "rollback-untouched" and new_phase in ("rollback-untouched", "rolled-back")))
    if not (forward or rollback or untouched or new_phase == "rollback-stop-readers" or new_phase == "unresolved"):
        _fail("full journal phase transition is invalid")
    for key in ("schema_version", "kind", "transaction_id", "action", "source", "predecessor", "selection",
                "before", "api_identity", "pointers", "manifest"):
        if previous[key] != journal[key]:
            _fail("full journal immutable binding changed")
    if previous["target"]["manifest"] != journal["target"]["manifest"]:
        _fail("full journal target manifest changed")
    for name in ("api", "telegram"):
        old_record, new_record = previous["target"]["containers"][name], journal["target"]["containers"][name]
        if old_record is None:
            if new_record is not None:
                _fail("full journal installed an absent component")
            continue
        if new_record is None:
            _fail("full journal removed a component record")
        if old_record["id"] is not None and new_record["id"] != old_record["id"]:
            _fail("full journal target container ID changed")
        if (old_record["id"] is None and new_record["id"] is not None
                and new_phase not in ("activate-readers", "rollback-stop-readers")):
            _fail("full journal target appeared outside activation")
    old_db, new_db = previous["database"], journal["database"]
    if old_db["old"] != new_db["old"] or old_db["candidate"] != new_db["candidate"]:
        _fail("full journal database preimage changed")
    for name in ("backup", "stage", "restore"):
        for key in ("path", "sha256", "permissions"):
            if old_db[name][key] != new_db[name][key]:
                _fail("full journal database copy binding changed")
        if old_db[name]["stat"] is not None and old_db[name]["stat"] != new_db[name]["stat"]:
            _fail("full journal database copy observation changed")
    for name in ("promoted_stat", "restored_stat"):
        if old_db[name] is not None and old_db[name] != new_db[name]:
            _fail("full journal database observation changed")
    if journal["schema_version"] == FULL6_SCHEMA_VERSION:
        _advance_knowledge_v6(previous["knowledge"], journal["knowledge"])
    old_migrations, new_migrations = previous["migrations"], journal["migrations"]
    allowed_migration_status = {
        "not-applicable": {"not-applicable"}, "pending": {"pending", "planned"},
        "planned": {"planned", "applied", "copyback", "restored"}, "applied": {"applied", "copyback", "restored"},
        "copyback": {"copyback", "restored"}, "restored": {"restored"},
    }
    if new_migrations["status"] not in allowed_migration_status[old_migrations["status"]]:
        _fail("full journal migration transition is invalid")
    if journal["schema_version"] == FULL4_SCHEMA_VERSION:
        _advance_migrations_v4(old_migrations, new_migrations)
    elif journal["schema_version"] in PRESERVED_STATE_SCHEMA_VERSIONS:
        if new_migrations["status"] == "copyback":
            _fail(f"full journal: schema-{journal['schema_version']} transactions never copy state back")
        _advance_migrations_v5(old_migrations, new_migrations)
    elif journal["schema_version"] == PREVIOUS_SCHEMA_VERSION and old_migrations["items"]:
        previous_items = {item["kind"]: item for item in old_migrations["items"]}
        if set(previous_items) != {item["kind"] for item in new_migrations["items"]}:
            _fail("full journal migration kinds changed")
        for item in new_migrations["items"]:
            old_item = previous_items[item["kind"]]
            for key in ("kind", "action", "old_effective_path", "new_effective_path", "old_target_path",
                        "new_target_path", "old_legacy_path", "new_legacy_path", "forward_stage"):
                if old_item[key] != item[key]:
                    _fail("full journal migration path binding changed")
            for key in ("old_preimage", "new_preimage", "forward_stage_preimage", "created", "compatibility", "rollback_compatibility"):
                if old_item[key] is not None and old_item[key] != item[key]:
                    _fail("full journal migration observation changed")
            old_copyback, new_copyback = old_item["copyback"], item["copyback"]
            if old_copyback is not None:
                if new_copyback is None:
                    _fail("full journal copy-back intent disappeared")
                for key in ("source", "destination", "stage"):
                    if old_copyback[key] != new_copyback[key]:
                        _fail("full journal copy-back preimage changed")
                phases = ("intent", "published", "cleaned")
                if phases.index(new_copyback["phase"]) not in (
                    phases.index(old_copyback["phase"]), phases.index(old_copyback["phase"]) + 1
                ) or old_copyback["published"] is not None and old_copyback["published"] != new_copyback["published"]:
                    _fail("full journal copy-back observation changed")
                if old_copyback["stage_preimage"] is not None and old_copyback["stage_preimage"] != new_copyback["stage_preimage"]:
                    _fail("full journal copy-back stage observation changed")
    raw = manifest._encode(journal)
    with manifest._directory(root, (".deployments",), create=False) as directory:
        temporary = ".component-full-journal-" + secrets.token_hex(16)
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                     0o600, dir_fd=directory)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
            if runtime._read_regular(root / ".deployments" / JOURNAL_NAME) != raw_before:
                _fail("full journal changed before publication")
            os.replace(temporary, JOURNAL_NAME, src_dir_fd=directory, dst_dir_fd=directory)
            os.fsync(directory)
        finally:
            try:
                os.unlink(temporary, dir_fd=directory)
            except FileNotFoundError:
                pass
    if runtime._read_regular(root / ".deployments" / JOURNAL_NAME) != raw:
        _fail("full journal readback differs")


def _step(root: Path, journal: dict[str, Any], phase: str, *, status: str = "active") -> None:
    journal.update(phase=phase, status=status)
    _write_journal(root, journal)


def _same_renamed_file(before: dict[str, int], after: dict[str, int]) -> bool:
    # Linux may update ctime on rename; the inode, size and mtime remain bound.
    return all(before[key] == after[key] for key in ("device", "inode", "size", "mtime_ns"))


def classify_database(journal: dict[str, Any]) -> tuple[str, dict[str, int] | None]:
    """Classify only the journal's old, promoted, restored or absent DB."""
    import component_full_db as full_db  # noqa: PLC0415

    journal = validate_journal(journal)
    database = journal["database"]
    old = database["old"]
    live = Path(old["binding"]["path"])
    try:
        live.lstat()
    except FileNotFoundError:
        return "absent", None
    try:
        actual, db_stat = manifest.read_database_snapshot(live)
        if full_db.permissions(live) != old["permissions"]:
            _fail("full database ownership or mode changed")
        expected_new = journal["target"]["manifest"]["database"]
        is_old, is_new = actual == old["binding"], actual == expected_new
        if is_old and db_stat == old["stat"]:
            return "old", db_stat
        if is_old and database["restored_stat"] == db_stat:
            return "restored", db_stat
        if (is_old and database["restore"]["stat"] is not None
                and _same_renamed_file(database["restore"]["stat"], db_stat)):
            return "restored", db_stat
        if is_new and database["promoted_stat"] == db_stat:
            return "new", db_stat
        if is_new and database["stage"]["stat"] is not None and _same_renamed_file(database["stage"]["stat"], db_stat):
            return "new", db_stat
        _fail("full database contents or inode are not a recorded value")
    except FullError:
        raise
    except (manifest.ManifestError, full_db.FullDatabaseError, OSError, ValueError, TypeError) as exc:
        raise FullError("full database cannot be classified safely") from exc


def _sync_observed_database(journal: dict[str, Any], expected_state: str,
                            observed: dict[str, int] | None) -> dict[str, int]:
    """Finish a possibly interrupted live-DB rename before accepting it."""
    if expected_state not in ("new", "restored") or observed is None:
        _fail("database sync requires a recorded renamed inode")
    live = Path(journal["database"]["old"]["binding"]["path"])
    try:
        with manifest._directory(live.parent, (), create=False) as directory:
            manifest._reject_sidecars(directory, live.name)
            before = os.stat(live.name, dir_fd=directory, follow_symlinks=False)
            if not stat.S_ISREG(before.st_mode) or manifest._db_stat(before) != observed:
                _fail("live database changed before directory sync")
            os.fsync(directory)
            after = os.stat(live.name, dir_fd=directory, follow_symlinks=False)
            manifest._reject_sidecars(directory, live.name)
            if manifest._db_stat(after) != observed:
                _fail("live database changed during directory sync")
        state, checked = classify_database(journal)
        if state != expected_state or checked != observed:
            _fail("live database changed after directory sync")
        return checked
    except FullError:
        raise
    except (manifest.ManifestError, OSError, ValueError, TypeError) as exc:
        raise FullError("live database directory could not be synced") from exc


def _verify_backup(root: Path, journal: dict[str, Any]) -> Path:
    import component_full_db as full_db  # noqa: PLC0415

    old, backup = journal["database"]["old"], journal["database"]["backup"]
    if backup["stat"] is None:
        _fail("full database backup was not durably recorded")
    path = root / backup["path"]
    binding = {**old["binding"], "path": str(path)}
    if (manifest.verify_database_binding(binding) != backup["stat"]
            or full_db.permissions(path) != old["permissions"]):
        _fail("full database backup differs")
    return path


def _knowledge_host_path(journal: dict[str, Any]) -> Path | None:
    if journal["schema_version"] != FULL6_SCHEMA_VERSION:
        return None
    knowledge = journal["knowledge"]
    if knowledge["old"] is not None:
        return Path(knowledge["old"]["binding"]["path"])
    target_kb = journal["target"]["manifest"]["knowledge_database"]
    if target_kb is not None:
        return Path(target_kb["path"])
    return None


def classify_knowledge(journal: dict[str, Any]) -> tuple[str, dict[str, int] | None]:
    """Classify the schema-6 companion ``knowledge.db`` strictly by recorded identity."""
    import component_full_db as full_db  # noqa: PLC0415

    journal = validate_journal(journal)
    if journal["schema_version"] != FULL6_SCHEMA_VERSION:
        _fail("knowledge classification requires a schema-6 full journal")
    knowledge = journal["knowledge"]
    mode = knowledge["mode"]
    live = _knowledge_host_path(journal)
    if mode == "degrade":
        if knowledge["old"] is None:
            return "degraded", None
        assert live is not None
        try:
            actual, kb_stat = manifest.read_knowledge_database_snapshot(live)
            if (actual != knowledge["old"]["binding"]
                    or kb_stat != knowledge["old"]["stat"]
                    or full_db.permissions(live) != knowledge["old"]["permissions"]):
                _fail("degraded companion knowledge database was modified externally")
            return "degraded", kb_stat
        except FullError:
            raise
        except (manifest.ManifestError, full_db.FullDatabaseError, OSError, ValueError, TypeError) as exc:
            raise FullError("degraded companion knowledge database was modified or cannot be inspected") from exc
    if mode == "keep":
        assert live is not None
        old_kb = knowledge["old"]
        try:
            actual, kb_stat = manifest.read_knowledge_database_snapshot(live)
            if (actual != old_kb["binding"]
                    or kb_stat != old_kb["stat"]
                    or full_db.permissions(live) != old_kb["permissions"]):
                _fail("kept companion knowledge database was modified externally")
            return "kept", kb_stat
        except FullError:
            raise
        except (manifest.ManifestError, full_db.FullDatabaseError, OSError, ValueError, TypeError) as exc:
            raise FullError("kept companion knowledge database cannot be classified safely") from exc
    if mode == "install":
        assert live is not None
        try:
            with manifest._directory(live.parent, (), create=False) as directory:
                manifest._reject_sidecars(directory, live.name)
                try:
                    os.stat(live.name, dir_fd=directory, follow_symlinks=False)
                except FileNotFoundError:
                    return "old", None
        except (manifest.ManifestError, OSError) as exc:
            raise FullError("install knowledge database path cannot be inspected safely") from exc
        try:
            actual, kb_stat = manifest.read_knowledge_database_snapshot(live)
            if full_db.permissions(live) != knowledge["stage"]["permissions"]:
                _fail("installed knowledge database ownership or mode changed")
            expected_new = journal["target"]["manifest"]["knowledge_database"]
            if actual == expected_new and knowledge["promoted_stat"] == kb_stat:
                return "new", kb_stat
            if (actual == expected_new and knowledge["stage"]["stat"] is not None
                    and _same_renamed_file(knowledge["stage"]["stat"], kb_stat)):
                return "new", kb_stat
            _fail("installed knowledge database contents or inode are not a recorded value")
        except FullError:
            raise
        except (manifest.ManifestError, full_db.FullDatabaseError, OSError, ValueError, TypeError) as exc:
            raise FullError("installed knowledge database cannot be classified safely") from exc
    # mode == "swap"
    assert live is not None
    old_kb = knowledge["old"]
    try:
        live.lstat()
    except FileNotFoundError:
        return "absent", None
    try:
        actual, kb_stat = manifest.read_knowledge_database_snapshot(live)
        if full_db.permissions(live) != old_kb["permissions"]:
            _fail("full knowledge database ownership or mode changed")
        expected_new = journal["target"]["manifest"]["knowledge_database"]
        is_old, is_new = actual == old_kb["binding"], actual == expected_new
        if is_old and kb_stat == old_kb["stat"]:
            return "old", kb_stat
        if is_old and knowledge["restored_stat"] == kb_stat:
            return "restored", kb_stat
        if (is_old and knowledge["restore"]["stat"] is not None
                and _same_renamed_file(knowledge["restore"]["stat"], kb_stat)):
            return "restored", kb_stat
        if is_new and knowledge["promoted_stat"] == kb_stat:
            return "new", kb_stat
        if (is_new and knowledge["stage"]["stat"] is not None
                and _same_renamed_file(knowledge["stage"]["stat"], kb_stat)):
            return "new", kb_stat
        _fail("full knowledge database contents or inode are not a recorded value")
    except FullError:
        raise
    except (manifest.ManifestError, full_db.FullDatabaseError, OSError, ValueError, TypeError) as exc:
        raise FullError("full knowledge database cannot be classified safely") from exc


def _is_illegal_pair(journal: dict[str, Any], terms_state: str, kb_state: str) -> bool:
    """Report the forbidden ``(new terms, old knowledge)`` pair on dual-DB swap/install."""
    if journal["schema_version"] != FULL6_SCHEMA_VERSION:
        return False
    if journal["knowledge"]["mode"] not in ("swap", "install"):
        return False
    return terms_state == "new" and kb_state in ("old", "restored", "absent")


def _sync_observed_knowledge(journal: dict[str, Any], expected_state: str,
                             observed: dict[str, int] | None) -> dict[str, int]:
    """Finish a possibly interrupted live-KB rename before accepting it."""
    if expected_state not in ("new", "restored") or observed is None:
        _fail("knowledge database sync requires a recorded renamed inode")
    live = _knowledge_host_path(journal)
    if live is None:
        _fail("knowledge database path is absent")
    try:
        with manifest._directory(live.parent, (), create=False) as directory:
            manifest._reject_sidecars(directory, live.name)
            before = os.stat(live.name, dir_fd=directory, follow_symlinks=False)
            if not stat.S_ISREG(before.st_mode) or manifest._db_stat(before) != observed:
                _fail("live knowledge database changed before directory sync")
            os.fsync(directory)
            after = os.stat(live.name, dir_fd=directory, follow_symlinks=False)
            manifest._reject_sidecars(directory, live.name)
            if manifest._db_stat(after) != observed:
                _fail("live knowledge database changed during directory sync")
        state, checked = classify_knowledge(journal)
        if state != expected_state or checked != observed:
            _fail("live knowledge database changed after directory sync")
        return checked
    except FullError:
        raise
    except (manifest.ManifestError, OSError, ValueError, TypeError) as exc:
        raise FullError("live knowledge database directory could not be synced") from exc


def _verify_kb_backup(root: Path, journal: dict[str, Any]) -> Path:
    import component_full_db as full_db  # noqa: PLC0415

    knowledge = journal["knowledge"]
    old_kb, backup = knowledge["old"], knowledge["backup"]
    if old_kb is None or backup is None or backup["stat"] is None:
        _fail("full knowledge database backup was not durably recorded")
    path = root / backup["path"]
    binding = {**old_kb["binding"], "path": str(path)}
    if (manifest.verify_knowledge_database_binding(binding) != backup["stat"]
            or full_db.permissions(path) != old_kb["permissions"]):
        _fail("full knowledge database backup differs")
    return path


def _readers(root: Path, journal: dict[str, Any], *, compose_path: Path) -> dict[str, dict[str, Any]]:
    """Reconcile every installed reader and only its owned selected target."""
    import component_full_db as full_db  # noqa: PLC0415
    import component_observe as observe  # noqa: PLC0415
    import component_operations as transaction  # noqa: PLC0415

    key = os.urandom(32)
    result: dict[str, dict[str, Any]] = {}
    for name in ("api", "telegram"):
        old_component = journal["before"]["topology"][name]
        if old_component is None:
            continue
        before = journal["before"]["containers"][name]
        old_snapshot = transaction._snapshot(root, old_component)
        old = transaction._observed(before["id"], old_snapshot, key)
        transaction._recipe_matches(old, old_snapshot)
        actual = old["container"]
        for field in ("id", "image_id", "project", "service", "transaction_label", "restart_count"):
            if actual[field] != before[field]:
                _fail("full reader identity changed")
        allowed_names = {before["name"]}
        if name in journal["selection"]:
            allowed_names.add(transaction._retained_name(journal, name))
        if actual["name"] not in allowed_names or (not before["running"] and actual["running"]):
            _fail("full reader name or running state is not recorded")
        may_restart = (journal["phase"].startswith("rollback-") or journal["phase"] == "rolled-back"
                       or name not in journal["selection"] and journal["phase"] in (
                           "activate-readers", "actual-health-bindings", "immutable-manifest",
                           "deploy-commit", "deploy-current", "committed"))
        if actual["started_at"] != before["started_at"] and not may_restart:
            _fail("full reader started outside its recorded transition")
        old_image = transaction._image(old_snapshot["image_id"])
        if (old_image.get("Config", {}).get("Labels") or {}).get("org.opencontainers.image.revision") != old_component["image"]["revision"]:
            _fail("full reader image revision differs")
        if (transaction._effective_environment(old_snapshot, old_image, compose_path, root) !=
                transaction._env_map(observe._inspect(before["id"])["Config"].get("Env"))):
            _fail("full reader environment differs")
        target = None
        target_snapshot = None
        if name in journal["selection"]:
            target_component = journal["target"]["manifest"]["components"][name]
            target_snapshot = transaction._snapshot(root, target_component)
            old_scope = transaction._inventory(old_snapshot["project"], old_snapshot["service"])
            new_scope = (transaction._inventory(target_snapshot["project"], target_snapshot["service"])
                         if (old_snapshot["project"], old_snapshot["service"]) !=
                         (target_snapshot["project"], target_snapshot["service"]) else old_scope)
            candidates = []
            for item in new_scope:
                if item.get("Id") == before["id"]:
                    continue
                labels = item.get("Labels") or {}
                if type(labels) is not dict or labels.get(observe.TRANSACTION_LABEL) != journal["transaction_id"]:
                    _fail("full target inventory contains an unknown container")
                candidates.append(item.get("Id"))
            if len(candidates) > 1 or any(item.get("Id") not in {before["id"], *candidates} for item in old_scope):
                _fail("full reader inventory is ambiguous")
            recorded = journal["target"]["containers"][name]
            if recorded["id"] is not None and candidates and recorded["id"] != candidates[0]:
                _fail("full target container identity changed")
            if recorded["id"] is not None and not candidates and journal["phase"] not in (
                "rollback-containers", "rollback-pointers", "rolled-back",
            ):
                _fail("full target container disappeared")
            if candidates:
                target = transaction._observed(candidates[0], target_snapshot, key)
                transaction._recipe_matches(target, target_snapshot)
                target_record = target["container"]
                target_image = transaction._image(target_snapshot["image_id"])
                if ((target_image.get("Config", {}).get("Labels") or {}).get("org.opencontainers.image.revision")
                        != target_component["image"]["revision"]):
                    _fail("full target image revision differs")
                expected_env = transaction._effective_environment(target_snapshot, target_image, compose_path, root)
                if (target_record["name"] != transaction._target_name(journal, target_snapshot, name)
                        or target_record["transaction_label"] != journal["transaction_id"]
                        or (not before["running"] and target_record["running"])
                        or transaction._env_map(observe._inspect(target_record["id"])["Config"].get("Env")) != expected_env):
                    _fail("full target container binding differs")
                if recorded["id"] is None and target_record["running"]:
                    _fail("unrecorded full target is already running")
                if (recorded["started_at"] is not None and not journal["phase"].startswith("rollback-")
                        and (target_record["started_at"] != recorded["started_at"]
                             or target_record["restart_count"] != recorded["restart_count"])):
                    _fail("full target restarted outside its recorded transition")
                if actual["running"] and target_record["running"]:
                    _fail("old and target readers are both running")
        else:
            scope = transaction._inventory(old_snapshot["project"], old_snapshot["service"])
            if {item.get("Id") for item in scope} != {before["id"]}:
                _fail("unselected full reader inventory changed")
        api_kb_container_path: str | None = None
        for observation, snapshot in ((old, old_snapshot), (target, target_snapshot)):
            if observation is None:
                continue
            db_path = observation["path_settings"]["WUWATERM_DB_PATH"]
            if snapshot["command"] and snapshot["command"][:1] == ["--db"]:
                db_path = snapshot["command"][1]
            if db_path is None:
                _fail("full reader database path is missing")
            live = journal["database"]["old"]["binding"]["path"]
            try:
                mapped = observe.resolve_bind_path(observation["recipe"], db_path, writable=False)
            except observe.ObservationError:
                # A missing, recorded live file may be restored from backup.
                # Only the exact file-bind source is allowed to be absent;
                # all ancestors and all other mounts remain physical.
                matches = [mount for mount in observation["recipe"]["mounts"]
                           if mount.get("host") == live and mount.get("container") == db_path]
                if len(matches) != 1 or classify_database(journal)[0] != "absent":
                    raise
                with manifest._directory(Path(live).parent, (), create=False):
                    pass
                mapped = live
            if mapped != live:
                _fail("full reader database binding changed")
            if name == "api" and journal["api_identity"] is not None:
                settings = observation["path_settings"]
                device = settings["WUWATERM_API_DEVICE_DB_PATH"]
                if device is None and settings["WUWATERM_API_STATE_DIR"] is not None:
                    device = settings["WUWATERM_API_STATE_DIR"].rstrip("/") + "/devices.db"
                if (device is None or observe.resolve_bind_path(observation["recipe"], device, writable=True)
                        != journal["api_identity"]["path"]):
                    _fail("full API identity binding changed")
            if name == "api" and journal["schema_version"] == FULL6_SCHEMA_VERSION:
                try:
                    kb_cpath, kb_hpath = full_db.resolve_api_knowledge_path(
                        observation, allow_absent_single_file=True,
                    )
                except full_db.CompanionKnowledgeError as exc:
                    raise FullError("full API knowledge database binding changed") from exc
                if kb_cpath is None or kb_hpath is None:
                    _fail("full API knowledge database binding disappeared")
                expected_kb = _knowledge_host_path(journal)
                if expected_kb is not None and kb_hpath != str(expected_kb):
                    _fail("full API knowledge database binding changed")
                if expected_kb is None:
                    # Degraded with old=None: still enforce physical parent, no symlink, no sidecars.
                    kb_path_obj = Path(kb_hpath)
                    with manifest._directory(kb_path_obj.parent, (), create=False) as kb_dir:
                        manifest._reject_sidecars(kb_dir, kb_path_obj.name)
                        try:
                            kb_info = os.stat(kb_path_obj.name, dir_fd=kb_dir, follow_symlinks=False)
                        except FileNotFoundError:
                            pass
                        else:
                            if stat.S_ISLNK(kb_info.st_mode):
                                _fail("full API knowledge database path became a symlink")
                api_kb_container_path = kb_cpath
        entry_dict: dict[str, Any] = {"old": old, "old_snapshot": old_snapshot, "target": target,
                                      "target_snapshot": target_snapshot}
        if name == "api" and api_kb_container_path is not None:
            entry_dict["kb_container_path"] = api_kb_container_path
        result[name] = entry_dict
    identity = journal["api_identity"]
    if identity is not None:
        with manifest._directory(Path(identity["path"]).parent, (), create=False):
            pass
        info = Path(identity["path"]).stat(follow_symlinks=False)
        import stat as stat_module  # noqa: PLC0415
        if not stat_module.S_ISREG(info.st_mode) or (info.st_dev, info.st_ino) != (identity["device"], identity["inode"]):
            _fail("full API identity store changed")
    return result


def _all_readers_stopped(root: Path, journal: dict[str, Any], *, compose_path: Path) -> None:
    import component_observe as observe  # noqa: PLC0415

    readers = _readers(root, journal, compose_path=compose_path)
    for item in readers.values():
        for observed in (item["old"], item["target"]):
            if observed is None:
                continue
            state = observe._inspect(observed["container"]["id"])["State"]
            if (state.get("Running") is not False or state.get("Status") not in ("created", "exited")
                    or state.get("Dead") or state.get("Restarting")):
                _fail("all database readers must be stopped")


def _allowed_kb_states(journal: dict[str, Any], allowed_database_states: set[str]) -> set[str]:
    mode = journal["knowledge"]["mode"]
    if mode == "keep":
        return {"kept"}
    if mode == "degrade":
        return {"degraded"}
    if mode == "install":
        if allowed_database_states == {"old"}:
            return {"old"}
        if allowed_database_states == {"new"}:
            return {"new"}
        if allowed_database_states == {"old", "restored"}:
            return {"old"}
        return {"old", "new"}
    # swap
    if allowed_database_states == {"old"}:
        return {"old"}
    if allowed_database_states == {"new"}:
        return {"new"}
    if allowed_database_states == {"old", "restored"}:
        return {"old", "restored"}
    return {"old", "new", "restored", "absent"}


def _guard_readers(root: Path, journal: dict[str, Any], *, compose_path: Path,
                   allowed_database_states: set[str]) -> dict[str, dict[str, Any]]:
    import component_operations as transaction  # noqa: PLC0415

    readers = _readers(root, journal, compose_path=compose_path)
    state, _ = classify_database(journal)
    if state not in allowed_database_states:
        _fail("full database is outside the allowed transition state")
    if journal["database"]["backup"]["stat"] is not None:
        _verify_backup(root, journal)
    elif state != "old":
        _fail("full transition requires the recorded backup")
    if journal["schema_version"] == FULL6_SCHEMA_VERSION:
        kb_state, _ = classify_knowledge(journal)
        if _is_illegal_pair(journal, state, kb_state):
            _fail("full transition observed illegal (new terms, old knowledge) database state")
        if kb_state not in _allowed_kb_states(journal, allowed_database_states):
            _fail("full knowledge database is outside the allowed transition state")
        kb_backup = journal["knowledge"]["backup"]
        if kb_backup is not None:
            if kb_backup["stat"] is not None:
                _verify_kb_backup(root, journal)
            elif kb_state != "old":
                _fail("full transition requires the recorded knowledge backup")
    transaction._check_pointers(root, journal)
    return readers


def _state_plans(root: Path, journal: dict[str, Any], *, compose_path: Path) -> tuple[dict, dict] | None:
    import component_state as state  # noqa: PLC0415
    import component_operations as transaction  # noqa: PLC0415

    old = journal["before"]["topology"]["telegram"]
    if old is None:
        return None
    target = journal["target"]["manifest"]["components"]["telegram"]
    old_snapshot = transaction._snapshot(root, old)
    target_snapshot = transaction._snapshot(root, target)
    old_image = transaction._image(old_snapshot["image_id"])
    target_image = transaction._image(target_snapshot["image_id"])
    old_env = transaction._effective_environment(old_snapshot, old_image, compose_path, root)
    target_env = transaction._effective_environment(target_snapshot, target_image, compose_path, root)
    old_digest = old["provenance"].get("build_receipt_sha256")
    target_digest = target["provenance"].get("build_receipt_sha256")
    db_path = journal["database"]["old"]["binding"]["path"]
    old_plan = state.plan(root, receipt_sha256=old_digest, snapshot=old_snapshot, environment=old_env,
                          database_path=db_path, transaction_id=journal["transaction_id"])
    new_plan = state.plan(root, receipt_sha256=target_digest, snapshot=target_snapshot, environment=target_env,
                          database_path=db_path, transaction_id=journal["transaction_id"])
    return old_plan, new_plan


def _plan_state(root: Path, journal: dict[str, Any], *, compose_path: Path) -> None:
    if journal["schema_version"] == FULL4_SCHEMA_VERSION:
        _plan_state_v4(root, journal, compose_path=compose_path)
        return
    if journal["schema_version"] in PRESERVED_STATE_SCHEMA_VERSIONS:
        _plan_state_v5(root, journal, compose_path=compose_path)
        return
    if journal["schema_version"] != PREVIOUS_SCHEMA_VERSION:
        _fail("full journal: unsupported schema")
    plans = _state_plans(root, journal, compose_path=compose_path)
    if plans is None:
        return
    old_plan, new_plan = plans
    items = []
    for kind in ("chat-settings", "channel-replies"):
        old, new = old_plan["kinds"][kind], new_plan["kinds"][kind]
        if old["migration"] == "copy-if-absent":
            _fail("existing Telegram image would perform an unrecorded startup copy")
        relocating = old["mapped_target"] != new["mapped_target"]
        if relocating and (new["migration"] != "copy-if-absent" or new["mapped_legacy"] != old["mapped_target"]):
            _fail("Telegram state relocation is not the product's approved legacy copy")
        if not relocating and new["migration"] == "copy-if-absent":
            _fail("Telegram state copy is not a relocation")
        stage = (str(Path(new["mapped_target"]).parent /
                     f".component-full-{journal['transaction_id']}-{kind}.forward") if relocating else None)
        items.append({
            "kind": kind, "action": new["migration"], "old_effective_path": old["effective_path"],
            "new_effective_path": new["effective_path"], "old_target_path": old["mapped_target"],
            "new_target_path": new["mapped_target"], "old_legacy_path": old["mapped_legacy"],
            "new_legacy_path": new["mapped_legacy"], "old_preimage": None, "new_preimage": None,
            "forward_stage": stage, "forward_stage_preimage": None,
            "created": None, "compatibility": None, "rollback_compatibility": None, "copyback": None,
        })
    journal["migrations"] = {"status": "planned", "items": items}
    _write_journal(root, journal)


def _plan_state_v4(root: Path, journal: dict[str, Any], *, compose_path: Path) -> None:
    import component_state as state  # noqa: PLC0415
    import component_operations as transaction  # noqa: PLC0415

    plans = _state_plans(root, journal, compose_path=compose_path)
    if plans is None:
        return
    old_plan, new_plan = plans
    before = journal["before"]["topology"]["telegram"]
    target = journal["target"]["manifest"]["components"]["telegram"]
    old_snapshot, new_snapshot = transaction._snapshot(root, before), transaction._snapshot(root, target)
    old_env = transaction._effective_environment(old_snapshot, transaction._image(old_snapshot["image_id"]),
                                                 compose_path, root)
    new_env = transaction._effective_environment(new_snapshot, transaction._image(new_snapshot["image_id"]),
                                                 compose_path, root)
    identifier = journal["transaction_id"]
    items = []
    for kind in ("chat-settings", "channel-replies"):
        old, new = old_plan["kinds"][kind], new_plan["kinds"][kind]
        if old["migration"] == "copy-if-absent":
            _fail("existing Telegram image would perform an unrecorded startup copy")
        old_endpoint = state.endpoint(root, snapshot=old_snapshot, environment=old_env, state_kind=kind,
                                      effective_path=old["effective_path"], purpose="target", transaction_id=identifier)
        new_endpoint = state.endpoint(root, snapshot=new_snapshot, environment=new_env, state_kind=kind,
                                      effective_path=new["effective_path"], purpose="target", transaction_id=identifier)
        legacy_endpoint = (None if new["mapped_legacy"] is None else
                           state.endpoint(root, snapshot=new_snapshot, environment=new_env, state_kind=kind,
                                          effective_path=new["legacy_path"], purpose="legacy", transaction_id=identifier))
        items.append({"kind": kind, "action": new["migration"], "old_endpoint": old_endpoint,
                      "new_endpoint": new_endpoint, "legacy_endpoint": legacy_endpoint,
                      "quiescent_old_endpoint": None, "quiescent_new_endpoint": None,
                      "quiescent_legacy_endpoint": None, "retained_reply_proof": None, "compatibility": None,
                      "forward": None, "forward_old_readback": None,
                      "progressed_endpoint": None, "rollback_compatibility": None, "rollback": None,
                      "cleanup": None})
    journal["migrations"] = {"status": "planned", "items": items}
    _write_journal(root, journal)


def _plan_state_v5(root: Path, journal: dict[str, Any], *, compose_path: Path) -> None:
    """Record the stopped preimages the product itself may progress.

    Schema 5 never moves state: both plans must name one effective location and
    the product's own startup copy is only classified, never staged here.
    """
    import component_prepare as prepare_runtime  # noqa: PLC0415

    plans = _state_plans(root, journal, compose_path=compose_path)
    if plans is None:
        return
    old_plan, new_plan = plans
    try:
        prepare_runtime.verify_state_plan_equivalence(old_plan, new_plan)
    except prepare_runtime.PrepareError as exc:
        raise FullError(str(exc)) from exc
    items = []
    for kind in ("chat-settings", "channel-replies"):
        old, new = old_plan["kinds"][kind], new_plan["kinds"][kind]
        if old["mapped_target"] != new["mapped_target"] or old["effective_path"] != new["effective_path"]:
            _fail("Telegram state relocation is unsupported in schema-5 cutover")
        items.append({
            "kind": kind, "action": new["migration"], "old_effective_path": old["effective_path"],
            "new_effective_path": new["effective_path"], "old_target_path": old["mapped_target"],
            "new_target_path": new["mapped_target"], "old_legacy_path": old["mapped_legacy"],
            "new_legacy_path": new["mapped_legacy"], "old_preimage": None, "new_preimage": None,
            "legacy_preimage": None, "compatibility": None, "rollback_compatibility": None,
        })
    journal["migrations"] = {"status": "planned", "items": items}
    _write_journal(root, journal)


def _snapshot_state(root: Path, journal: dict[str, Any], *, compose_path: Path) -> None:
    if journal["schema_version"] == FULL4_SCHEMA_VERSION:
        _snapshot_state_v4(root, journal, compose_path=compose_path)
        return
    if journal["schema_version"] in PRESERVED_STATE_SCHEMA_VERSIONS:
        _snapshot_state_v5(root, journal, compose_path=compose_path)
        return
    if journal["schema_version"] != PREVIOUS_SCHEMA_VERSION:
        _fail("full journal: unsupported schema")
    import component_state as state  # noqa: PLC0415
    import component_operations as transaction  # noqa: PLC0415

    _guard_readers(root, journal, compose_path=compose_path, allowed_database_states={"old"})
    plans = _state_plans(root, journal, compose_path=compose_path)
    if plans is None:
        return
    old_plan, new_plan = plans
    before = journal["before"]["topology"]["telegram"]
    target = journal["target"]["manifest"]["components"]["telegram"]
    old_snapshot = transaction._snapshot(root, before)
    target_snapshot = transaction._snapshot(root, target)
    clock = int(time.time())
    for item in journal["migrations"]["items"]:
        old, new = old_plan["kinds"][item["kind"]], new_plan["kinds"][item["kind"]]
        if (old["mapped_target"] != item["old_target_path"] or new["mapped_target"] != item["new_target_path"]
                or old["effective_path"] != item["old_effective_path"] or new["effective_path"] != item["new_effective_path"]
                or old["mapped_legacy"] != item["old_legacy_path"] or new["mapped_legacy"] != item["new_legacy_path"]
                or old["migration"] == "copy-if-absent" or new["migration"] != item["action"]):
            _fail("Telegram state plan changed while stopping readers")
        item["old_preimage"] = state.preimage(root, image_id=before["image"]["id"],
                                               image_revision=before["image"]["revision"], snapshot=old_snapshot,
                                               host_path=item["old_target_path"], transaction_id=journal["transaction_id"])
        item["new_preimage"] = state.preimage(root, image_id=target["image"]["id"],
                                               image_revision=target["image"]["revision"], snapshot=target_snapshot,
                                               host_path=item["new_target_path"], transaction_id=journal["transaction_id"])
        relocating = item["old_target_path"] != item["new_target_path"]
        if relocating:
            if (item["action"] != "copy-if-absent" or not item["old_preimage"]["present"]
                    or item["new_preimage"]["present"] or item["new_legacy_path"] != item["old_target_path"]):
                _fail("Telegram state relocation preimages differ from the product plan")
        elif item["old_preimage"] != item["new_preimage"]:
            _fail("Telegram state differs across the retained binding")
        old_semantics = state.canonical(root, snapshot=old_snapshot, host_path=item["old_target_path"],
                                        transaction_id=journal["transaction_id"], state_kind=item["kind"], clock=clock)
        new_semantics = state.canonical(root, snapshot=target_snapshot, host_path=item["old_target_path"],
                                        transaction_id=journal["transaction_id"], state_kind=item["kind"], clock=clock)
        if (old_semantics["raw_sha256"] != item["old_preimage"]["sha256"]
                or new_semantics["raw_sha256"] != item["old_preimage"]["sha256"]
                or old_semantics["canonical_sha256"] != new_semantics["canonical_sha256"]
                or not old_semantics["writer_can_replace"]):
            _fail("Telegram native readers or old writer are incompatible")
        item["compatibility"] = {"raw_sha256": old_semantics["raw_sha256"],
                                 "old_canonical_sha256": old_semantics["canonical_sha256"],
                                 "new_canonical_sha256": new_semantics["canonical_sha256"],
                                 "old_writeable": True, "clock": clock}
        _guard_readers(root, journal, compose_path=compose_path, allowed_database_states={"old"})
    _write_journal(root, journal)


def _snapshot_state_v5(root: Path, journal: dict[str, Any], *, compose_path: Path) -> None:
    """Hash every stopped state leaf and prove both native readers agree."""
    import component_state as state  # noqa: PLC0415
    import component_operations as transaction  # noqa: PLC0415

    _guard_readers(root, journal, compose_path=compose_path, allowed_database_states={"old"})
    plans = _state_plans(root, journal, compose_path=compose_path)
    if plans is None:
        return
    old_plan, new_plan = plans
    before = journal["before"]["topology"]["telegram"]
    target = journal["target"]["manifest"]["components"]["telegram"]
    old_snapshot = transaction._snapshot(root, before)
    target_snapshot = transaction._snapshot(root, target)
    clock = int(time.time())
    identifier = journal["transaction_id"]
    for item in journal["migrations"]["items"]:
        old, new = old_plan["kinds"][item["kind"]], new_plan["kinds"][item["kind"]]
        if (old["mapped_target"] != item["old_target_path"] or new["mapped_target"] != item["new_target_path"]
                or old["effective_path"] != item["old_effective_path"]
                or new["effective_path"] != item["new_effective_path"]
                or old["mapped_legacy"] != item["old_legacy_path"]
                or new["mapped_legacy"] != item["new_legacy_path"]
                or new["migration"] != item["action"]):
            _fail("Telegram state plan changed while stopping readers")
        if item["old_target_path"] != item["new_target_path"]:
            _fail("Telegram state relocation is unsupported in schema-5 cutover")
        item["old_preimage"] = state.preimage(root, image_id=before["image"]["id"],
                                               image_revision=before["image"]["revision"], snapshot=old_snapshot,
                                               host_path=item["old_target_path"], transaction_id=identifier)
        item["new_preimage"] = state.preimage(root, image_id=target["image"]["id"],
                                               image_revision=target["image"]["revision"], snapshot=target_snapshot,
                                               host_path=item["new_target_path"], transaction_id=identifier)
        if item["old_preimage"] != item["new_preimage"]:
            _fail("Telegram state differs across the retained binding")
        if item["action"] == "copy-if-absent":
            if item["new_preimage"]["present"] or item["new_legacy_path"] is None:
                _fail("Telegram state copy has a target file or no legacy path")
            item["legacy_preimage"] = state.preimage(
                root, image_id=before["image"]["id"], image_revision=before["image"]["revision"],
                snapshot=old_snapshot, host_path=item["new_legacy_path"], transaction_id=identifier)
            if not item["legacy_preimage"]["present"]:
                _fail("Telegram state copy has no legacy file to read")
        elif item["new_legacy_path"] is not None and item["new_legacy_path"] != item["new_target_path"]:
            item["legacy_preimage"] = state.preimage(
                root, image_id=before["image"]["id"], image_revision=before["image"]["revision"],
                snapshot=old_snapshot, host_path=item["new_legacy_path"], transaction_id=identifier)
        old_semantics = state.canonical(root, snapshot=old_snapshot, host_path=item["old_target_path"],
                                        transaction_id=identifier, state_kind=item["kind"], clock=clock)
        new_semantics = state.canonical(root, snapshot=target_snapshot, host_path=item["old_target_path"],
                                        transaction_id=identifier, state_kind=item["kind"], clock=clock)
        if (old_semantics["raw_sha256"] != item["old_preimage"]["sha256"]
                or new_semantics["raw_sha256"] != item["old_preimage"]["sha256"]
                or old_semantics["canonical_sha256"] != new_semantics["canonical_sha256"]
                or not old_semantics["writer_can_replace"]):
            _fail("Telegram native readers or old writer are incompatible")
        item["compatibility"] = {"raw_sha256": old_semantics["raw_sha256"],
                                 "old_canonical_sha256": old_semantics["canonical_sha256"],
                                 "new_canonical_sha256": new_semantics["canonical_sha256"],
                                 "old_writeable": True, "clock": clock}
        _write_journal(root, journal)
        _guard_readers(root, journal, compose_path=compose_path, allowed_database_states={"old"})


def _snapshot_state_v4(root: Path, journal: dict[str, Any], *, compose_path: Path) -> None:
    import component_state as state  # noqa: PLC0415
    import component_state_endpoint as endpoint_module  # noqa: PLC0415
    import component_operations as transaction  # noqa: PLC0415

    _guard_readers(root, journal, compose_path=compose_path, allowed_database_states={"old"})
    _all_readers_stopped(root, journal, compose_path=compose_path)
    plans = _state_plans(root, journal, compose_path=compose_path)
    if plans is None:
        return
    old_plan, new_plan = plans
    old_component = journal["before"]["topology"]["telegram"]
    new_component = journal["target"]["manifest"]["components"]["telegram"]
    old_snapshot, new_snapshot = transaction._snapshot(root, old_component), transaction._snapshot(root, new_component)
    old_env = transaction._effective_environment(old_snapshot, transaction._image(old_snapshot["image_id"]),
                                                 compose_path, root)
    new_env = transaction._effective_environment(new_snapshot, transaction._image(new_snapshot["image_id"]),
                                                 compose_path, root)
    identifier = journal["transaction_id"]

    def observe(item: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any] | None]:
        kind = item["kind"]
        old = state.endpoint(root, snapshot=old_snapshot, environment=old_env, state_kind=kind,
                             effective_path=item["old_endpoint"]["effective_path"], purpose="target",
                             transaction_id=identifier)
        new = state.endpoint(root, snapshot=new_snapshot, environment=new_env, state_kind=kind,
                             effective_path=item["new_endpoint"]["effective_path"], purpose="target",
                             transaction_id=identifier)
        legacy = (None if item["legacy_endpoint"] is None else
                  state.endpoint(root, snapshot=new_snapshot, environment=new_env, state_kind=kind,
                                 effective_path=item["legacy_endpoint"]["effective_path"], purpose="legacy",
                                 transaction_id=identifier))
        return old, new, legacy

    for item in journal["migrations"]["items"]:
        old_plan_item, new_plan_item = old_plan["kinds"][item["kind"]], new_plan["kinds"][item["kind"]]
        if (old_plan_item["effective_path"] != item["old_endpoint"]["effective_path"]
                or new_plan_item["effective_path"] != item["new_endpoint"]["effective_path"]
                or old_plan_item["migration"] == "copy-if-absent" or new_plan_item["migration"] != item["action"]
                or (item["legacy_endpoint"] is not None
                    and new_plan_item["legacy_path"] != item["legacy_endpoint"]["effective_path"])):
            _fail("Telegram native plan changed before quiescence")
        old, new, legacy = observe(item)
        reply_replaced = (item["kind"] == "channel-replies" and item["old_endpoint"]["entry"]["type"] == "symlink"
                          and old["entry"]["type"] == "regular")
        if reply_replaced:
            proof = _capture_retained_reply_proof(root, journal, item, snapshot=old_snapshot, environment=old_env)
            if item["retained_reply_proof"] is not None and item["retained_reply_proof"] != proof:
                _fail("retained reply proof changed after recording")
            item["retained_reply_proof"] = proof
        if (not _same_endpoint_route(item["old_endpoint"], old, allow_reply_replacement=reply_replaced)
                or not _same_endpoint_route(item["new_endpoint"], new, allow_reply_replacement=reply_replaced)):
            _fail("Telegram endpoint route changed while stopping readers")
        if legacy is not None and not _same_endpoint_route(item["legacy_endpoint"], legacy,
                                                           allow_reply_replacement=reply_replaced):
            _fail("Telegram legacy endpoint route changed while stopping readers")
        if item["action"] == "copy-if-absent":
            if (legacy is None or not _same_writer_view(old, legacy) or not legacy["referent"]["present"]
                    or new["entry"]["type"] != "absent"):
                _fail("quiescent Telegram relocation differs from its old writer")
        elif not _same_writer_view(old, new):
            _fail("quiescent retained Telegram writer differs")
        for key, value in (("quiescent_old_endpoint", old), ("quiescent_new_endpoint", new),
                           ("quiescent_legacy_endpoint", legacy)):
            if item[key] is not None and item[key] != value:
                _fail("quiescent Telegram endpoint changed after recording")
            item[key] = value
    _write_journal(root, journal)

    for item in journal["migrations"]["items"]:
        source = _compatibility_source_v4(item)
        if item["compatibility"] is None:
            item["compatibility"] = {"status": "pending", "raw_sha256": source["referent"]["sha256"],
                                     "old_canonical_sha256": None, "new_canonical_sha256": None,
                                     "old_writeable": True, "clock": int(time.time())}
            _write_journal(root, journal)
        compatibility = item["compatibility"]
        if compatibility["status"] == "complete":
            continue
        old_source = item["quiescent_old_endpoint"]
        new_source = item["quiescent_legacy_endpoint"] if item["action"] == "copy-if-absent" else item["quiescent_new_endpoint"]
        old_result = state.canonical_endpoint(root, snapshot=old_snapshot, source=old_source,
                                              writer=old_source, state_kind=item["kind"],
                                              clock=compatibility["clock"], transaction_id=identifier)
        new_result = state.canonical_endpoint(root, snapshot=new_snapshot, source=new_source,
                                              writer=item["quiescent_new_endpoint"], state_kind=item["kind"],
                                              clock=compatibility["clock"], transaction_id=identifier)
        if (old_result["raw_sha256"] != compatibility["raw_sha256"]
                or new_result["raw_sha256"] != compatibility["raw_sha256"]
                or old_result["canonical_sha256"] != new_result["canonical_sha256"]):
            _fail("Telegram native reader semantics differ")
        old, new, legacy = observe(item)
        for recorded, observed in ((item["quiescent_old_endpoint"], old), (item["quiescent_new_endpoint"], new),
                                   (item["quiescent_legacy_endpoint"], legacy)):
            if recorded is not None:
                endpoint_module.require_unchanged(recorded, observed)
        if item["retained_reply_proof"] is not None and _capture_retained_reply_proof(
                root, journal, item, snapshot=old_snapshot, environment=old_env) != item["retained_reply_proof"]:
            _fail("retained reply referent changed during native comparison")
        compatibility.update(status="complete", old_canonical_sha256=old_result["canonical_sha256"],
                             new_canonical_sha256=new_result["canonical_sha256"])
        _write_journal(root, journal)
        _guard_readers(root, journal, compose_path=compose_path, allowed_database_states={"old"})


def _capture_retained_reply_proof(root: Path, journal: dict[str, Any], item: dict[str, Any], *,
                                  snapshot: dict[str, Any], environment: dict[str, str]) -> dict[str, Any]:
    import component_state as state  # noqa: PLC0415

    original = item["old_endpoint"]
    paths = [link["container_path"] for link in original["links"][1:]]
    captured = [state.endpoint(root, snapshot=snapshot, environment=environment, state_kind="channel-replies",
                               effective_path=path, purpose="retained", transaction_id=journal["transaction_id"])
                for path in paths]
    referent = state.endpoint(root, snapshot=snapshot, environment=environment, state_kind="channel-replies",
                              effective_path=original["referent"]["container_path"], purpose="retained",
                              transaction_id=journal["transaction_id"])
    proof = {"links": captured, "referent": referent}
    _retained_reply_proof(original, proof)
    return proof


def _verify_progressed_state(root: Path, journal: dict[str, Any], *, compose_path: Path) -> None:
    """Recheck latest state with both actual product readers before rollback."""
    import component_state as state  # noqa: PLC0415
    import component_operations as transaction  # noqa: PLC0415

    _guard_readers(root, journal, compose_path=compose_path,
                   allowed_database_states={"old", "new", "restored", "absent"})
    plans = _state_plans(root, journal, compose_path=compose_path)
    if plans is None:
        return
    old_plan, new_plan = plans
    old_component = journal["before"]["topology"]["telegram"]
    target_component = journal["target"]["manifest"]["components"]["telegram"]
    old_snapshot = transaction._snapshot(root, old_component)
    target_snapshot = transaction._snapshot(root, target_component)
    schema5 = journal["schema_version"] in PRESERVED_STATE_SCHEMA_VERSIONS
    for item in journal["migrations"]["items"]:
        old, new = old_plan["kinds"][item["kind"]], new_plan["kinds"][item["kind"]]
        if (old["mapped_target"] != item["old_target_path"]
                or new["mapped_target"] != item["new_target_path"]
                or old["mapped_legacy"] != item["old_legacy_path"]
                or new["mapped_legacy"] != item["new_legacy_path"]
                or (not schema5 and old["migration"] == "copy-if-absent")):
            _fail("progressed Telegram state is outside the retained binding")
        if item["old_target_path"] != item["new_target_path"] and item["action"] != "copy-if-absent":
            _fail("progressed Telegram relocation was not authorized")
        if schema5:
            if item["old_target_path"] != item["new_target_path"]:
                _fail("progressed Telegram relocation was not authorized")
            if item["old_preimage"] is None and item["new_preimage"] is None:
                # The forward state snapshot never ran, so this transaction
                # made no state claim and the rollback has nothing to compare.
                continue
            # A distinct legacy file is not the transaction's to change, even
            # though the product may have read it at startup.
            if (item["legacy_preimage"] is not None and item["new_legacy_path"] is not None
                    and item["new_legacy_path"] != item["new_target_path"]
                    and transaction._state_preimage(item["new_legacy_path"], leaf=True,
                                                    recipe=old_snapshot) != item["legacy_preimage"]):
                _fail("legacy Telegram state changed during the cutover")
            leaf = transaction._preserved_leaf(item["new_target_path"])
            if not leaf["present"]:
                if item["new_preimage"]["present"]:
                    _fail("recorded Telegram state is missing")
                continue
            if leaf["link"]:
                if item["kind"] != "channel-replies":
                    # Schema 5 names the settings referent, so a link here is a
                    # state shape the cutover never planned.
                    _fail("progressed Telegram settings target is a symlink")
                # A reply entry the product never replaced stays a link; the
                # rollback neither recreates nor re-points it. Both native
                # readers parse the file it names, so the retained referent is
                # compared through the same state probe as any other kept file.
        elif item["copyback"] is not None and item["copyback"]["phase"] == "cleaned":
            continue
        elif item["old_target_path"] != item["new_target_path"]:
            target_preimage = state.preimage(root, image_id=target_component["image"]["id"],
                                             image_revision=target_component["image"]["revision"], snapshot=target_snapshot,
                                             host_path=item["new_target_path"], transaction_id=journal["transaction_id"])
            if not target_preimage["present"]:
                if item["copyback"] is not None and item["copyback"]["phase"] in ("published", "cleaned"):
                    continue
                if item["created"] is not None or item["copyback"] is not None:
                    _fail("recorded relocated Telegram state is missing")
                continue
        prior = item["rollback_compatibility"]
        clock = int(time.time()) if prior is None else prior["clock"]
        source_path = item["new_target_path"]
        old_result = state.canonical(root, snapshot=old_snapshot, host_path=source_path,
                                     transaction_id=journal["transaction_id"], state_kind=item["kind"], clock=clock)
        new_result = state.canonical(root, snapshot=target_snapshot, host_path=source_path,
                                     transaction_id=journal["transaction_id"], state_kind=item["kind"], clock=clock)
        old_destination = (old_result if source_path == item["old_target_path"] else
                           state.canonical(root, snapshot=old_snapshot, host_path=item["old_target_path"],
                                           transaction_id=journal["transaction_id"], state_kind=item["kind"], clock=clock))
        if (old_result["raw_sha256"] != new_result["raw_sha256"]
                or old_result["canonical_sha256"] != new_result["canonical_sha256"]
                or not old_destination["writer_can_replace"]):
            _fail("progressed Telegram state is incompatible with its retained writer")
        evidence = {"raw_sha256": old_result["raw_sha256"], "old_canonical_sha256": old_result["canonical_sha256"],
                    "new_canonical_sha256": new_result["canonical_sha256"], "old_writeable": True, "clock": clock}
        if prior is not None and prior != evidence:
            _fail("progressed Telegram state changed after recorded compatibility")
        item["rollback_compatibility"] = evidence
        if not (schema5 and journal["migrations"]["status"] == "applied"):
            # Schema 5 refuses a recorded comparison while the state migration
            # still claims to be applied, and the transition map has no way
            # back from applied to planned. That comparison is journaled
            # together with the restored status below instead.
            _write_journal(root, journal)
            _guard_readers(root, journal, compose_path=compose_path,
                           allowed_database_states={"old", "new", "restored", "absent"})
    if schema5 and journal["migrations"]["items"]:
        if all(_v5_rollback_evidence(item) for item in journal["migrations"]["items"]):
            # The bytes stay where the product wrote them; only the native
            # reader evidence above is recorded, and no state is restored or
            # deleted. The comparison and the status that permits it become
            # durable in one write.
            journal["migrations"]["status"] = "restored"
            _write_journal(root, journal)
        elif journal["migrations"]["status"] == "applied":
            # Applied may only stay applied, and a rolled-back record must not
            # keep that claim, so every kind needs a comparison before this
            # can be journaled at all. Refuse instead of writing a comparison
            # the record cannot keep.
            _fail("progressed rollback cannot record a comparison for every retained state kind")


def _reconcile_forward_v4(root: Path, journal: dict[str, Any], item: dict[str, Any], *,
                          snapshot: dict[str, Any], environment: dict[str, str]) -> bool:
    """Reconcile a stopped forward stage; return whether publication occurred."""
    import component_state as state  # noqa: PLC0415

    progress = item["forward"]
    if progress is None:
        return False
    if progress["phase"] == "published":
        return True
    destination = item["quiescent_new_endpoint"]
    stage_path = str(Path(destination["writer"]["container_path"]).parent / Path(progress["binding"]["stage_path"]).name)
    stage = state.endpoint(root, snapshot=snapshot, environment=environment, state_kind=item["kind"],
                           effective_path=stage_path, purpose="stage", transaction_id=journal["transaction_id"])
    if progress["phase"] == "intent":
        if stage["entry"]["type"] == "absent":
            return False
        if progress["stage_before"] is None:
            _fail("unclaimed FULL4 stage appeared before its absence was recorded")
        reserved = state.copy_v4(root, journal["transaction_id"], item["kind"], direction="forward", action="reserve")
        progress.update(phase="reserved", reservation=reserved["endpoint"])
        _write_journal(root, journal)
    elif (progress["phase"] == "publish-intent" and stage["entry"]["type"] == "absent"
          and progress["discard"] is None):
        published = state.copy_v4(root, journal["transaction_id"], item["kind"], direction="forward", action="publish")
        progress.update(phase="published", published=published["endpoint"])
        _write_journal(root, journal)
        return True
    if progress["discard"] is None:
        if stage["entry"]["type"] == "absent":
            _fail("recorded FULL4 stage disappeared without discard intent")
        progress["discard"] = {"phase": "intent", "copy_phase": progress["phase"], "stage_after": None}
        _write_journal(root, journal)
    if progress["discard"]["phase"] == "intent":
        removed = state.copy_v4(root, journal["transaction_id"], item["kind"], direction="forward", action="discard")
        progress["discard"].update(phase="removed", stage_after=removed["endpoint"])
        _write_journal(root, journal)
    return False


def _capture_interrupted_stop_v4(root: Path, journal: dict[str, Any], *, old_snapshot: dict[str, Any],
                                 new_snapshot: dict[str, Any], old_env: dict[str, str],
                                 new_env: dict[str, str]) -> None:
    """Bind post-stop paths when recovery interrupted the original stop phase."""
    import component_state as state  # noqa: PLC0415

    changed = False
    for item in journal["migrations"]["items"]:
        if item["quiescent_old_endpoint"] is not None:
            continue
        if item["forward"] is not None:
            _fail("FULL4 copy exists without its quiescent endpoints")
        identifier, kind = journal["transaction_id"], item["kind"]
        old = state.endpoint(root, snapshot=old_snapshot, environment=old_env, state_kind=kind,
                             effective_path=item["old_endpoint"]["effective_path"], purpose="target",
                             transaction_id=identifier)
        new = state.endpoint(root, snapshot=new_snapshot, environment=new_env, state_kind=kind,
                             effective_path=item["new_endpoint"]["effective_path"], purpose="target",
                             transaction_id=identifier)
        legacy = (None if item["legacy_endpoint"] is None else
                  state.endpoint(root, snapshot=new_snapshot, environment=new_env, state_kind=kind,
                                 effective_path=item["legacy_endpoint"]["effective_path"], purpose="legacy",
                                 transaction_id=identifier))
        replaced = (kind == "channel-replies" and item["old_endpoint"]["entry"]["type"] == "symlink"
                    and old["entry"]["type"] == "regular")
        item.update(quiescent_old_endpoint=old, quiescent_new_endpoint=new,
                    quiescent_legacy_endpoint=legacy,
                    retained_reply_proof=(_capture_retained_reply_proof(
                        root, journal, item, snapshot=old_snapshot, environment=old_env) if replaced else None))
        _validate_quiescent_v4(item)
        changed = True
    if changed:
        _write_journal(root, journal)


def _reconcile_state_v4(root: Path, journal: dict[str, Any], *, compose_path: Path,
                        reader_started: bool) -> None:
    """Reconcile stopped FULL4 state, including progressed relocated writers."""
    import component_state as state  # noqa: PLC0415
    import component_state_endpoint as endpoint_module  # noqa: PLC0415
    import component_operations as transaction  # noqa: PLC0415

    migrations = journal["migrations"]
    if migrations["status"] in ("not-applicable", "pending"):
        if reader_started:
            _fail("Telegram reader started before state was recorded")
        return
    if migrations["items"]:
        old_component = journal["before"]["topology"]["telegram"]
        new_component = journal["target"]["manifest"]["components"]["telegram"]
        old_snapshot, new_snapshot = transaction._snapshot(root, old_component), transaction._snapshot(root, new_component)
        old_env = transaction._effective_environment(old_snapshot, transaction._image(old_snapshot["image_id"]),
                                                     compose_path, root)
        new_env = transaction._effective_environment(new_snapshot, transaction._image(new_snapshot["image_id"]),
                                                     compose_path, root)
        identifier = journal["transaction_id"]
        if not reader_started:
            _capture_interrupted_stop_v4(root, journal, old_snapshot=old_snapshot, new_snapshot=new_snapshot,
                                         old_env=old_env, new_env=new_env)
        for item in migrations["items"]:
            old, new = item["quiescent_old_endpoint"], item["quiescent_new_endpoint"]
            published = _reconcile_forward_v4(root, journal, item, snapshot=new_snapshot, environment=new_env)
            if not reader_started and not published and item["cleanup"] is None:
                current_old = state.endpoint(root, snapshot=old_snapshot, environment=old_env, state_kind=item["kind"],
                                             effective_path=old["effective_path"], purpose="target", transaction_id=identifier)
                endpoint_module.require_unchanged(old, current_old)
                if item["retained_reply_proof"] is not None and _capture_retained_reply_proof(
                        root, journal, item, snapshot=old_snapshot, environment=old_env) != item["retained_reply_proof"]:
                    _fail("retained reply referent changed after interrupted stop")
                continue
            if old is None or new is None:
                _fail("progressed Telegram state lacks a retained writer")
            relocating = old["writer"]["host_path"] != new["writer"]["host_path"]
            if relocating and not published:
                _fail("relocated Telegram reader started without its recorded publication")
            endpoint_module.verify_terminal_route(old_snapshot, old)
            if item["retained_reply_proof"] is not None and _capture_retained_reply_proof(
                    root, journal, item, snapshot=old_snapshot, environment=old_env) != item["retained_reply_proof"]:
                _fail("retained reply referent changed before rollback")
            if item["cleanup"] is not None:
                if item["cleanup"]["phase"] == "intent":
                    removed = state.copy_v4(root, identifier, item["kind"], direction="forward", action="cleanup")
                    if not _cleanup_removed(new, item["cleanup"]["post_stop_new_endpoint"], removed["endpoint"]):
                        _fail("FULL4 cleanup did not restore the absent entry")
                    item["cleanup"].update(phase="removed", removed_endpoint=removed["endpoint"])
                    _write_journal(root, journal)
                if item["retained_reply_proof"] is not None and _capture_retained_reply_proof(
                        root, journal, item, snapshot=old_snapshot, environment=old_env) != item["retained_reply_proof"]:
                    _fail("retained reply referent changed during cleanup recovery")
                continue
            current = state.endpoint(root, snapshot=new_snapshot, environment=new_env, state_kind=item["kind"],
                                     effective_path=new["effective_path"], purpose="target", transaction_id=identifier)
            if relocating and not _same_endpoint_route(item["forward"]["published"], current):
                _fail("progressed Telegram destination route changed")
            if item["progressed_endpoint"] is None:
                item["progressed_endpoint"] = current
                _write_journal(root, journal)
            else:
                endpoint_module.require_unchanged(item["progressed_endpoint"], current)
            old_current = state.endpoint(root, snapshot=old_snapshot, environment=old_env, state_kind=item["kind"],
                                         effective_path=old["effective_path"], purpose="target", transaction_id=identifier)
            if relocating:
                rollback = item["rollback"]
                if rollback is not None and rollback["phase"] == "publish-intent":
                    stage_path = str(Path(old["writer"]["container_path"]).parent /
                                     Path(rollback["binding"]["stage_path"]).name)
                    stage = state.endpoint(root, snapshot=old_snapshot, environment=old_env, state_kind=item["kind"],
                                           effective_path=stage_path, purpose="stage", transaction_id=identifier)
                    if stage["entry"]["type"] == "absent":
                        _all_readers_stopped(root, journal, compose_path=compose_path)
                        reconciled = state.copy_v4(root, identifier, item["kind"], direction="rollback",
                                                   action="publish", reconcile_only=True)
                        if not reconciled["reconciled"]:
                            _fail("rollback publication was not an existing rename")
                        rollback.update(phase="published", published=reconciled["endpoint"])
                        _write_journal(root, journal)
                        old_current = state.endpoint(root, snapshot=old_snapshot, environment=old_env,
                                                     state_kind=item["kind"], effective_path=old["effective_path"],
                                                     purpose="target", transaction_id=identifier)
                expected_old = (item["rollback"]["published"] if item["rollback"] is not None
                                and item["rollback"]["published"] is not None else old)
                endpoint_module.require_unchanged(expected_old, old_current)
            elif not _same_writer_view(old_current, current):
                _fail("progressed Telegram writer differs between retained and target recipes")
            if item["rollback_compatibility"] is None:
                item["rollback_compatibility"] = {"status": "pending", "raw_sha256": current["referent"]["sha256"],
                                                   "old_canonical_sha256": None, "new_canonical_sha256": None,
                                                   "old_writeable": True, "clock": int(time.time())}
                _write_journal(root, journal)
            evidence = item["rollback_compatibility"]
            if evidence["status"] != "complete":
                old_result = state.canonical_endpoint(root, snapshot=old_snapshot, source=current, writer=old,
                                                      state_kind=item["kind"], clock=evidence["clock"],
                                                      transaction_id=identifier)
                new_result = state.canonical_endpoint(root, snapshot=new_snapshot, source=current, writer=current,
                                                      state_kind=item["kind"], clock=evidence["clock"],
                                                      transaction_id=identifier)
                if (old_result["raw_sha256"] != evidence["raw_sha256"]
                        or new_result["raw_sha256"] != evidence["raw_sha256"]
                        or old_result["canonical_sha256"] != new_result["canonical_sha256"]):
                    _fail("progressed Telegram state is not compatible with its retained reader")
                after = state.endpoint(root, snapshot=new_snapshot, environment=new_env, state_kind=item["kind"],
                                       effective_path=new["effective_path"], purpose="target", transaction_id=identifier)
                endpoint_module.require_unchanged(current, after)
                endpoint_module.verify_terminal_route(old_snapshot, old)
                evidence.update(status="complete", old_canonical_sha256=old_result["canonical_sha256"],
                                new_canonical_sha256=new_result["canonical_sha256"])
                _write_journal(root, journal)
            if relocating:
                if migrations["status"] != "copyback":
                    migrations["status"] = "copyback"
                    _write_journal(root, journal)
                if item["rollback"] is not None or old["referent"]["sha256"] != current["referent"]["sha256"]:
                    _drive_copy_v4(root, journal, item, direction="rollback", compose_path=compose_path)
                    old_published = item["rollback"]["published"]
                else:
                    old_published = old
                item["cleanup"] = {"phase": "intent", "created_entry_claim_sha256": _endpoint_hash(item["forward"]["binding"]),
                                   "post_stop_new_endpoint": current, "old_published_endpoint": old_published,
                                   "removed_endpoint": None}
                _write_journal(root, journal)
                removed = state.copy_v4(root, identifier, item["kind"], direction="forward", action="cleanup")
                if not _cleanup_removed(new, current, removed["endpoint"]):
                    _fail("FULL4 cleanup did not restore the absent entry")
                item["cleanup"].update(phase="removed", removed_endpoint=removed["endpoint"])
                _write_journal(root, journal)
                if item["retained_reply_proof"] is not None and _capture_retained_reply_proof(
                        root, journal, item, snapshot=old_snapshot, environment=old_env) != item["retained_reply_proof"]:
                    _fail("retained reply referent changed during rollback")
    migrations["status"] = "restored"
    _write_journal(root, journal)


def _copyback_state(root: Path, journal: dict[str, Any], *, compose_path: Path) -> None:
    import component_state as state  # noqa: PLC0415
    import component_operations as transaction  # noqa: PLC0415

    if journal["migrations"]["status"] in ("not-applicable", "pending"):
        return
    old_component = journal["before"]["topology"]["telegram"]
    target_component = journal["target"]["manifest"]["components"]["telegram"]
    old_snapshot = transaction._snapshot(root, old_component)
    target_snapshot = transaction._snapshot(root, target_component)
    for item in journal["migrations"]["items"]:
        if item["old_target_path"] == item["new_target_path"]:
            continue
        _guard_readers(root, journal, compose_path=compose_path,
                       allowed_database_states={"old", "new", "restored", "absent"})
        _all_readers_stopped(root, journal, compose_path=compose_path)
        current = state.preimage(root, image_id=target_component["image"]["id"],
                                 image_revision=target_component["image"]["revision"], snapshot=target_snapshot,
                                 host_path=item["new_target_path"], transaction_id=journal["transaction_id"])
        copyback = item["copyback"]
        if not current["present"]:
            if copyback is not None and copyback["phase"] == "cleaned":
                continue
            if copyback is not None and copyback["phase"] == "published":
                destination = state.preimage(root, image_id=old_component["image"]["id"],
                                             image_revision=old_component["image"]["revision"], snapshot=old_snapshot,
                                             host_path=item["old_target_path"], transaction_id=journal["transaction_id"])
                stage = state.preimage(root, image_id=old_component["image"]["id"],
                                       image_revision=old_component["image"]["revision"], snapshot=old_snapshot,
                                       host_path=copyback["stage"], transaction_id=journal["transaction_id"])
                if destination != copyback["published"] or stage["present"]:
                    _fail("state cleanup cannot be reconciled")
                copyback["phase"] = "cleaned"
                _write_journal(root, journal)
                continue
            if item["created"] is None and copyback is None:
                if item["compatibility"] is None or item["old_preimage"] is None:
                    stage = state.preimage(root, image_id=target_component["image"]["id"],
                                           image_revision=target_component["image"]["revision"], snapshot=target_snapshot,
                                           host_path=item["forward_stage"], transaction_id=journal["transaction_id"])
                    if stage["present"]:
                        _fail("unclaimed forward state stage exists")
                else:
                    state.discard_forward_stage(root, journal["transaction_id"], item["kind"])
                continue
            _fail("relocated Telegram state is missing")
        if item["created"] is None:
            stage = item["forward_stage_preimage"]
            if (stage is None or not stage["present"] or current["sha256"] != stage["sha256"]
                    or not _same_renamed_file(stage["stat"], current["stat"])):
                _fail("unrecorded Telegram target cannot be attributed to its stage")
            item["created"] = {"sha256": current["sha256"], "stat": current["stat"]}
            _write_journal(root, journal)
        compatibility = item["rollback_compatibility"]
        if compatibility is None or compatibility["raw_sha256"] != current["sha256"]:
            _fail("latest relocated Telegram state lacks native compatibility evidence")
        destination = state.preimage(root, image_id=old_component["image"]["id"],
                                     image_revision=old_component["image"]["revision"], snapshot=old_snapshot,
                                     host_path=item["old_target_path"], transaction_id=journal["transaction_id"])
        if copyback is None:
            if destination != item["old_preimage"]:
                _fail("old Telegram state changed after its quiescent preimage")
            stage_path = str(Path(item["old_target_path"]).parent /
                             f".component-full-{journal['transaction_id']}-{item['kind']}.rollback")
            copyback = {"phase": "intent", "source": current, "destination": destination,
                        "published": None, "stage": stage_path, "stage_preimage": None}
            item["copyback"] = copyback
            journal["migrations"]["status"] = "copyback"
            _write_journal(root, journal)
        elif current != copyback["source"]:
            _fail("relocated Telegram state changed during copy-back")
        if copyback["phase"] == "intent":
            if destination == copyback["destination"] and destination["sha256"] == current["sha256"]:
                copyback.update(phase="published", published=destination)
                _write_journal(root, journal)
            else:
                if copyback["stage_preimage"] is None:
                    copyback["stage_preimage"] = state.copy_stage(root, journal["transaction_id"], item["kind"],
                                                                   direction="rollback")
                    _write_journal(root, journal)
                _all_readers_stopped(root, journal, compose_path=compose_path)
                published = state.copy_publish(root, journal["transaction_id"], item["kind"], direction="rollback",
                                               stage_before=copyback["stage_preimage"])
                copyback.update(phase="published", published=published)
                _write_journal(root, journal)
        if copyback["phase"] == "published":
            _all_readers_stopped(root, journal, compose_path=compose_path)
            state.copy_cleanup(root, journal["transaction_id"], item["kind"])
            copyback["phase"] = "cleaned"
            _write_journal(root, journal)
    if journal["migrations"]["status"] != "not-applicable":
        journal["migrations"]["status"] = "restored"
        _write_journal(root, journal)


def _drive_copy_v4(root: Path, journal: dict[str, Any], item: dict[str, Any], *,
                   direction: str, compose_path: Path) -> None:
    import component_state as state  # noqa: PLC0415
    import component_operations as transaction  # noqa: PLC0415

    if direction == "forward":
        source, destination, evidence = (item["quiescent_legacy_endpoint"], item["quiescent_new_endpoint"],
                                         item["compatibility"])
        component = journal["target"]["manifest"]["components"]["telegram"]
        canonical_key = "new_canonical_sha256"
    else:
        source, destination, evidence = (item["progressed_endpoint"], item["quiescent_old_endpoint"],
                                         item["rollback_compatibility"])
        component = journal["before"]["topology"]["telegram"]
        canonical_key = "old_canonical_sha256"
    if source is None or destination is None or evidence is None or evidence["status"] != "complete":
        _fail("FULL4 copy lacks complete native compatibility")
    snapshot = transaction._snapshot(root, component)
    environment = transaction._effective_environment(snapshot, transaction._image(snapshot["image_id"]), compose_path, root)
    if item[direction] is None:
        writer = destination["writer"]
        stage = str(Path(writer["host_path"]).parent /
                    f".component-full-{journal['transaction_id']}-{item['kind']}.{direction}")
        binding = {"schema_version": 2, "operation": "state-copy", "transaction_id": journal["transaction_id"],
                   "state_kind": item["kind"], "direction": direction,
                   "source_endpoint_sha256": _endpoint_hash(source),
                   "destination_before_sha256": _endpoint_hash(destination), "image_id": destination["image_id"],
                   "image_revision": destination["image_revision"], "user": destination["user"],
                   "recipe_sha256": destination["recipe_sha256"],
                   "mounts_sha256": hashlib.sha256(manifest._encode(state._mounts(snapshot))).hexdigest(),
                   "stage_path": stage, "stage_parent_identity": writer["parent_identity"],
                   "expected_raw_sha256": source["referent"]["sha256"]}
        item[direction] = {"binding": binding, "phase": "intent", "stage_before": None,
                           "reservation": None, "staged": None, "published": None, "discard": None}
        _write_journal(root, journal)
    progress = item[direction]
    stage_path = str(Path(destination["writer"]["container_path"]).parent / Path(progress["binding"]["stage_path"]).name)
    if progress["stage_before"] is None:
        observed = state.endpoint(root, snapshot=snapshot, environment=environment, state_kind=item["kind"],
                                  effective_path=stage_path, purpose="stage", transaction_id=journal["transaction_id"])
        if observed["entry"]["type"] != "absent":
            _fail("FULL4 copy stage existed before its claim")
        progress["stage_before"] = observed
        _write_journal(root, journal)
    if progress["phase"] == "intent":
        state.create_copy_claim(root, journal["transaction_id"], item["kind"], direction)
        reserved = state.copy_v4(root, journal["transaction_id"], item["kind"], direction=direction, action="reserve")
        progress.update(phase="reserved", reservation=reserved["endpoint"])
        _write_journal(root, journal)
    if progress["phase"] == "reserved":
        progress["phase"] = "writing"
        _write_journal(root, journal)
    if progress["phase"] == "writing":
        staged = state.copy_v4(root, journal["transaction_id"], item["kind"], direction=direction, action="write")
        progress.update(phase="staged", staged=staged["endpoint"])
        _write_journal(root, journal)
    if progress["phase"] == "staged":
        semantic = state.canonical_endpoint(root, snapshot=snapshot, source=progress["staged"],
                                            writer=destination, state_kind=item["kind"], clock=evidence["clock"],
                                            transaction_id=journal["transaction_id"])
        if semantic["raw_sha256"] != evidence["raw_sha256"] or semantic["canonical_sha256"] != evidence[canonical_key]:
            _fail("FULL4 staged state differs from native reader semantics")
        progress["phase"] = "publish-intent"
        _write_journal(root, journal)
    if progress["phase"] == "publish-intent":
        _all_readers_stopped(root, journal, compose_path=compose_path)
        published = state.copy_v4(root, journal["transaction_id"], item["kind"], direction=direction, action="publish")
        progress.update(phase="published", published=published["endpoint"])
        _write_journal(root, journal)
    if direction == "forward" and progress["phase"] == "published" and item["forward_old_readback"] is None:
        import component_state_endpoint as endpoint_module  # noqa: PLC0415

        old_component = journal["before"]["topology"]["telegram"]
        old_snapshot = transaction._snapshot(root, old_component)
        old_env = transaction._effective_environment(old_snapshot, transaction._image(old_snapshot["image_id"]),
                                                     compose_path, root)
        old = item["quiescent_old_endpoint"]
        _all_readers_stopped(root, journal, compose_path=compose_path)
        state._verify_copy_source(root, journal, progress["published"], purpose="target", state_kind=item["kind"])
        observed = state.canonical_endpoint(root, snapshot=old_snapshot, source=progress["published"], writer=old,
                                            state_kind=item["kind"], clock=evidence["clock"],
                                            transaction_id=journal["transaction_id"])
        if (observed["raw_sha256"] != evidence["raw_sha256"]
                or observed["canonical_sha256"] != evidence["old_canonical_sha256"]
                or not observed["writer_can_replace"]):
            _fail("FULL4 published state is not usable by the retained reader")
        old_current = state.endpoint(root, snapshot=old_snapshot, environment=old_env, state_kind=item["kind"],
                                     effective_path=old["effective_path"], purpose="target",
                                     transaction_id=journal["transaction_id"])
        endpoint_module.require_unchanged(old, old_current)
        state._verify_copy_source(root, journal, progress["published"], purpose="target", state_kind=item["kind"])
        item["forward_old_readback"] = {"source_endpoint_sha256": _endpoint_hash(progress["published"]),
                                        "raw_sha256": observed["raw_sha256"],
                                        "canonical_sha256": observed["canonical_sha256"],
                                        "old_writeable": True, "clock": evidence["clock"]}
        _write_journal(root, journal)


def _migrate_state(root: Path, journal: dict[str, Any], *, compose_path: Path) -> None:
    import component_state as state  # noqa: PLC0415

    if journal["migrations"]["status"] == "not-applicable":
        return
    if journal["schema_version"] in PRESERVED_STATE_SCHEMA_VERSIONS:
        _migrate_state_v5(root, journal, compose_path=compose_path)
        return
    if journal["schema_version"] == FULL4_SCHEMA_VERSION:
        import component_state_endpoint as endpoint_module  # noqa: PLC0415
        import component_operations as transaction  # noqa: PLC0415

        old_component = journal["before"]["topology"]["telegram"]
        new_component = journal["target"]["manifest"]["components"]["telegram"]
        old_snapshot, new_snapshot = transaction._snapshot(root, old_component), transaction._snapshot(root, new_component)
        old_env = transaction._effective_environment(old_snapshot, transaction._image(old_snapshot["image_id"]),
                                                     compose_path, root)
        new_env = transaction._effective_environment(new_snapshot, transaction._image(new_snapshot["image_id"]),
                                                     compose_path, root)
        for item in journal["migrations"]["items"]:
            if item["compatibility"] is None or item["compatibility"]["status"] != "complete":
                _fail("FULL4 native state comparison is incomplete")
            _all_readers_stopped(root, journal, compose_path=compose_path)
            if item["action"] != "copy-if-absent":
                for snapshot, environment, field in ((old_snapshot, old_env, "quiescent_old_endpoint"),
                                                      (new_snapshot, new_env, "quiescent_new_endpoint")):
                    expected = item[field]
                    current = state.endpoint(root, snapshot=snapshot, environment=environment, state_kind=item["kind"],
                                             effective_path=expected["effective_path"], purpose="target",
                                             transaction_id=journal["transaction_id"])
                    endpoint_module.require_unchanged(expected, current)
                continue
            _drive_copy_v4(root, journal, item, direction="forward", compose_path=compose_path)
        journal["migrations"]["status"] = "applied"
        _write_journal(root, journal)
        return
    for item in journal["migrations"]["items"]:
        if item["action"] != "copy-if-absent":
            continue
        _all_readers_stopped(root, journal, compose_path=compose_path)
        if classify_database(journal)[0] != "old":
            _fail("database changed before Telegram state migration")
        _verify_backup(root, journal)
        if item["forward_stage_preimage"] is None:
            item["forward_stage_preimage"] = state.copy_stage(root, journal["transaction_id"], item["kind"],
                                                               direction="forward")
            _write_journal(root, journal)
        _all_readers_stopped(root, journal, compose_path=compose_path)
        result = state.copy_publish(root, journal["transaction_id"], item["kind"], direction="forward",
                                    stage_before=item["forward_stage_preimage"])
        if item["created"] is not None and item["created"] != {"sha256": result["sha256"], "stat": result["stat"]}:
            _fail("migrated Telegram state changed")
        item["created"] = {"sha256": result["sha256"], "stat": result["stat"]}
        _write_journal(root, journal)
    journal["migrations"]["status"] = "applied"
    _write_journal(root, journal)


def _migrate_state_v5(root: Path, journal: dict[str, Any], *, compose_path: Path) -> None:
    """Verify the stopped leaves; the product performs any pending copy itself."""
    import component_state as state  # noqa: PLC0415
    import component_operations as transaction  # noqa: PLC0415

    before = journal["before"]["topology"]["telegram"]
    target = journal["target"]["manifest"]["components"]["telegram"]
    old_snapshot = transaction._snapshot(root, before)
    target_snapshot = transaction._snapshot(root, target)
    for item in journal["migrations"]["items"]:
        _all_readers_stopped(root, journal, compose_path=compose_path)
        if classify_database(journal)[0] != "old":
            _fail("database changed before Telegram state migration")
        _verify_backup(root, journal)
        if item["compatibility"]["old_canonical_sha256"] != item["compatibility"]["new_canonical_sha256"]:
            _fail("FULL5 native state comparison is incomplete")
        current = state.preimage(root, image_id=target["image"]["id"], image_revision=target["image"]["revision"],
                                 snapshot=target_snapshot, host_path=item["new_target_path"],
                                 transaction_id=journal["transaction_id"])
        if current != item["new_preimage"]:
            _fail("Telegram state changed while readers were stopped")
        if item["legacy_preimage"] is not None:
            legacy = state.preimage(root, image_id=before["image"]["id"],
                                    image_revision=before["image"]["revision"], snapshot=old_snapshot,
                                    host_path=item["new_legacy_path"], transaction_id=journal["transaction_id"])
            if legacy != item["legacy_preimage"]:
                _fail("Telegram legacy state changed while readers were stopped")
        if item["action"] == "copy-if-absent" and current["present"]:
            _fail("Telegram state copied before the product started")
    journal["migrations"]["status"] = "applied"
    _write_journal(root, journal)


def _prepare_backup(root: Path, journal: dict[str, Any]) -> None:
    import component_full_db as full_db  # noqa: PLC0415

    _check_journal_disk_space(root, journal)
    old, expected = journal["database"]["old"], journal["database"]["backup"]
    actual = full_db.prepare_backup(root, old["binding"], old["stat"], journal["transaction_id"])
    if any(actual[key] != expected[key] for key in ("path", "sha256", "permissions")):
        _fail("prepared database backup binding differs")
    if expected["stat"] is not None and expected["stat"] != actual["stat"]:
        _fail("prepared database backup observation changed")
    expected["stat"] = actual["stat"]
    _write_journal(root, journal)
    if journal["schema_version"] == FULL6_SCHEMA_VERSION and journal["knowledge"]["mode"] == "swap":
        if classify_knowledge(journal)[0] != "old":
            _fail("full knowledge database changed before backup")
        old_kb, kb_expected = journal["knowledge"]["old"], journal["knowledge"]["backup"]
        kb_actual = full_db.prepare_kb_backup(
            root, old_kb["binding"], old_kb["stat"], journal["transaction_id"],
        )
        if any(kb_actual[key] != kb_expected[key] for key in ("path", "sha256", "permissions")):
            _fail("prepared knowledge database backup binding differs")
        if kb_expected["stat"] is not None and kb_expected["stat"] != kb_actual["stat"]:
            _fail("prepared knowledge database backup observation changed")
        kb_expected["stat"] = kb_actual["stat"]
        _write_journal(root, journal)


def _prepare_stage(root: Path, journal: dict[str, Any], *, compose_path: Path) -> None:
    import component_full_db as full_db  # noqa: PLC0415

    _all_readers_stopped(root, journal, compose_path=compose_path)
    state, _ = classify_database(journal)
    if state != "old":
        _fail("old database changed before staging")
    _verify_backup(root, journal)
    if journal["schema_version"] == FULL6_SCHEMA_VERSION:
        kb_state, _ = classify_knowledge(journal)
        if kb_state not in _allowed_kb_states(journal, {"old"}):
            _fail("old knowledge database changed before staging")
        if journal["knowledge"]["mode"] == "swap":
            _verify_kb_backup(root, journal)
    _check_journal_disk_space(root, journal)
    expected = journal["database"]["stage"]
    actual = full_db.prepare_stage(root, journal["database"]["candidate"],
                                   Path(journal["database"]["old"]["binding"]["path"]),
                                   journal["transaction_id"])
    if any(actual[key] != expected[key] for key in ("path", "sha256", "permissions")):
        _fail("prepared database stage binding differs")
    if expected["stat"] is not None and expected["stat"] != actual["stat"]:
        _fail("prepared database stage observation changed")
    expected["stat"] = actual["stat"]
    _write_journal(root, journal)
    if journal["schema_version"] == FULL6_SCHEMA_VERSION and journal["knowledge"]["mode"] in ("swap", "install"):
        _all_readers_stopped(root, journal, compose_path=compose_path)
        if classify_database(journal)[0] != "old" or classify_knowledge(journal)[0] != "old":
            _fail("databases changed before knowledge staging")
        knowledge = journal["knowledge"]
        kb_expected = knowledge["stage"]
        kb_live = _knowledge_host_path(journal)
        assert kb_live is not None
        kb_actual = full_db.prepare_kb_stage(
            root,
            knowledge["candidate"],
            kb_live,
            journal["transaction_id"],
            mode=knowledge["mode"],
            expected_permissions=kb_expected["permissions"],
        )
        if any(kb_actual[key] != kb_expected[key] for key in ("path", "sha256", "permissions")):
            _fail("prepared knowledge database stage binding differs")
        if kb_expected["stat"] is not None and kb_expected["stat"] != kb_actual["stat"]:
            _fail("prepared knowledge database stage observation changed")
        kb_expected["stat"] = kb_actual["stat"]
        _write_journal(root, journal)


def _promote_knowledge_database(root: Path, journal: dict[str, Any], *, compose_path: Path) -> None:
    """Promote ``knowledge.db`` strictly before ``terms.db`` for swap/install."""
    import component_full_db as full_db  # noqa: PLC0415

    knowledge = journal["knowledge"]
    mode = knowledge["mode"]
    if mode not in ("swap", "install"):
        kb_state, _ = classify_knowledge(journal)
        if kb_state not in ("kept", "degraded"):
            _fail("companion knowledge database changed before promotion")
        return
    _all_readers_stopped(root, journal, compose_path=compose_path)
    _verify_backup(root, journal)
    if mode == "swap":
        _verify_kb_backup(root, journal)
    terms_state, _ = classify_database(journal)
    kb_state, kb_observed = classify_knowledge(journal)
    if _is_illegal_pair(journal, terms_state, kb_state):
        _fail("database promotion observed illegal (new terms, old knowledge) state")
    if kb_state == "new":
        kb_observed = _sync_observed_knowledge(journal, "new", kb_observed)
        _all_readers_stopped(root, journal, compose_path=compose_path)
        _verify_backup(root, journal)
        if mode == "swap":
            _verify_kb_backup(root, journal)
        if knowledge["promoted_stat"] is None:
            knowledge["promoted_stat"] = kb_observed
            _write_journal(root, journal)
        return
    if kb_state != "old" or terms_state != "old":
        _fail("knowledge database promotion requires the recorded old preimage")
    stage = knowledge["stage"]
    if stage["stat"] is None:
        _fail("knowledge database promotion stage is not recorded")
    stage_path = Path(stage["path"])
    stage_binding = {**knowledge["candidate"]["binding"], "path": str(stage_path)}
    if (manifest.verify_knowledge_database_binding(stage_binding) != stage["stat"]
            or full_db.permissions(stage_path) != stage["permissions"]):
        _fail("knowledge database promotion stage changed")
    live = _knowledge_host_path(journal)
    assert live is not None
    _all_readers_stopped(root, journal, compose_path=compose_path)
    if classify_database(journal)[0] != "old" or classify_knowledge(journal)[0] != "old":
        _fail("databases changed immediately before knowledge promotion")
    with manifest._directory(live.parent, (), create=False) as directory:
        if stage_path.parent != live.parent:
            _fail("knowledge database stage is not in the live directory")
        manifest._reject_sidecars(directory, live.name)
        manifest._reject_sidecars(directory, stage_path.name)
        os.replace(stage_path.name, live.name, src_dir_fd=directory, dst_dir_fd=directory)
        os.fsync(directory)
    after_state, actual = classify_knowledge(journal)
    if after_state != "new" or actual is None:
        _fail("promoted knowledge database readback differs")
    knowledge["promoted_stat"] = actual
    _write_journal(root, journal)


def _promote_database(root: Path, journal: dict[str, Any], *, compose_path: Path) -> None:
    import component_full_db as full_db  # noqa: PLC0415

    # Dual-DB switch order is strictly KB first, then terms.
    if journal["schema_version"] == FULL6_SCHEMA_VERSION:
        _promote_knowledge_database(root, journal, compose_path=compose_path)
    _all_readers_stopped(root, journal, compose_path=compose_path)
    _verify_backup(root, journal)
    if journal["schema_version"] == FULL6_SCHEMA_VERSION:
        kb_state, _ = classify_knowledge(journal)
        if kb_state not in _allowed_kb_states(journal, {"new"}):
            _fail("knowledge database is not promoted before terms promotion")
        if journal["knowledge"]["mode"] == "swap":
            _verify_kb_backup(root, journal)
    state, observed = classify_database(journal)
    if state == "new":
        observed = _sync_observed_database(journal, "new", observed)
        _all_readers_stopped(root, journal, compose_path=compose_path)
        _verify_backup(root, journal)
        if journal["database"]["promoted_stat"] is None:
            journal["database"]["promoted_stat"] = observed
            _write_journal(root, journal)
        return
    if state != "old":
        _fail("database promotion requires the recorded old preimage")
    stage = journal["database"]["stage"]
    if stage["stat"] is None:
        _fail("database promotion stage is not recorded")
    stage_path = Path(stage["path"])
    stage_binding = {**journal["database"]["candidate"]["binding"], "path": str(stage_path)}
    if (manifest.verify_database_binding(stage_binding) != stage["stat"]
            or full_db.permissions(stage_path) != stage["permissions"]):
        _fail("database promotion stage changed")
    live = Path(journal["database"]["old"]["binding"]["path"])
    _all_readers_stopped(root, journal, compose_path=compose_path)
    if classify_database(journal)[0] != "old":
        _fail("database changed immediately before promotion")
    with manifest._directory(live.parent, (), create=False) as directory:
        if stage_path.parent != live.parent:
            _fail("database stage is not in the live directory")
        manifest._reject_sidecars(directory, live.name)
        manifest._reject_sidecars(directory, stage_path.name)
        os.replace(stage_path.name, live.name, src_dir_fd=directory, dst_dir_fd=directory)
        os.fsync(directory)
    state, actual = classify_database(journal)
    if state != "new" or actual is None:
        _fail("promoted database readback differs")
    journal["database"]["promoted_stat"] = actual
    _write_journal(root, journal)


def _restore_terms_database(root: Path, journal: dict[str, Any], *, compose_path: Path) -> None:
    """Restore ``terms.db`` alone; callers run KB restore unconditionally afterwards."""
    import component_full_db as full_db  # noqa: PLC0415

    state, observed = classify_database(journal)
    if journal["database"]["backup"]["stat"] is not None:
        _verify_backup(root, journal)
    if state == "old":
        return
    if state == "restored":
        observed = _sync_observed_database(journal, "restored", observed)
        _all_readers_stopped(root, journal, compose_path=compose_path)
        if journal["database"]["backup"]["stat"] is not None:
            _verify_backup(root, journal)
        if journal["database"]["restored_stat"] is None:
            journal["database"]["restored_stat"] = observed
            _write_journal(root, journal)
        return
    if state not in ("new", "absent"):
        _fail("database restore has an unknown live preimage")
    backup_path = _verify_backup(root, journal)
    old, backup, restore = (journal["database"][key] for key in ("old", "backup", "restore"))
    backup_binding = {**old["binding"], "path": str(backup_path)}
    restore_path = Path(restore["path"])
    copied, copied_stat = full_db._copy_owned(root, journal["transaction_id"], "restore", backup_path,
                                               backup_binding, backup["stat"], backup["permissions"],
                                               restore_path, restore["permissions"], verify_candidate=False)
    if copied["sha256"] != restore["sha256"]:
        _fail("database restore stage differs")
    if restore["stat"] is not None and restore["stat"] != copied_stat:
        _fail("database restore stage observation changed")
    restore["stat"] = copied_stat
    _write_journal(root, journal)
    _all_readers_stopped(root, journal, compose_path=compose_path)
    if classify_database(journal)[0] != state:
        _fail("database changed immediately before restoration")
    _verify_backup(root, journal)
    live = Path(old["binding"]["path"])
    with manifest._directory(live.parent, (), create=False) as directory:
        if restore_path.parent != live.parent:
            _fail("database restore stage is not in the live directory")
        manifest._reject_sidecars(directory, live.name)
        manifest._reject_sidecars(directory, restore_path.name)
        os.replace(restore_path.name, live.name, src_dir_fd=directory, dst_dir_fd=directory)
        os.fsync(directory)
    restored, actual = classify_database(journal)
    if restored != "restored" or actual is None:
        _fail("restored database readback differs")
    journal["database"]["restored_stat"] = actual
    _write_journal(root, journal)


def _restore_knowledge_database(root: Path, journal: dict[str, Any], *, compose_path: Path) -> None:
    """Restore ``knowledge.db`` after ``terms.db`` is already back at old/restored."""
    import component_full_db as full_db  # noqa: PLC0415

    _all_readers_stopped(root, journal, compose_path=compose_path)
    if classify_database(journal)[0] not in ("old", "restored"):
        _fail("terms database must be restored before restoring knowledge database")
    knowledge = journal["knowledge"]
    mode = knowledge["mode"]
    kb_state, observed = classify_knowledge(journal)
    if mode == "keep":
        if kb_state != "kept":
            _fail("kept knowledge database was modified before rollback")
        return
    if mode == "degrade":
        if kb_state != "degraded":
            _fail("degraded knowledge database was modified before rollback")
        return
    if mode == "install":
        if kb_state == "old":
            return
        if kb_state != "new" or observed is None:
            _fail("installed knowledge database cannot be safely removed")
        live = _knowledge_host_path(journal)
        assert live is not None
        # Only unlink when the live file identity matches this transaction's recorded installation.
        matches_recorded = (
            knowledge["promoted_stat"] == observed
            or (knowledge["stage"]["stat"] is not None
                and _same_renamed_file(knowledge["stage"]["stat"], observed))
        )
        if not matches_recorded:
            _fail("installed knowledge database does not match this transaction's recorded identity")
        _all_readers_stopped(root, journal, compose_path=compose_path)
        with manifest._directory(live.parent, (), create=False) as directory:
            manifest._reject_sidecars(directory, live.name)
            info = os.stat(live.name, dir_fd=directory, follow_symlinks=False)
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                    or manifest._db_stat(info) != observed):
                _fail("installed knowledge database changed before removal")
            os.unlink(live.name, dir_fd=directory)
            os.fsync(directory)
        after_state, _ = classify_knowledge(journal)
        if after_state != "old":
            _fail("installed knowledge database remained after rollback removal")
        return
    # mode == "swap"
    if knowledge["backup"]["stat"] is not None:
        _verify_kb_backup(root, journal)
    if kb_state == "old":
        return
    if kb_state == "restored":
        observed = _sync_observed_knowledge(journal, "restored", observed)
        _all_readers_stopped(root, journal, compose_path=compose_path)
        if knowledge["backup"]["stat"] is not None:
            _verify_kb_backup(root, journal)
        if knowledge["restored_stat"] is None:
            knowledge["restored_stat"] = observed
            _write_journal(root, journal)
        return
    if kb_state not in ("new", "absent"):
        _fail("knowledge database restore has an unknown live preimage")
    backup_path = _verify_kb_backup(root, journal)
    old_kb, backup, restore = (knowledge[key] for key in ("old", "backup", "restore"))
    backup_binding = {**old_kb["binding"], "path": str(backup_path)}
    restore_path = Path(restore["path"])
    copied, copied_stat = full_db._copy_owned_kb(
        root, journal["transaction_id"], "kb-restore", backup_path,
        backup_binding, backup["stat"], backup["permissions"],
        restore_path, restore["permissions"], verify_terms_path=None,
    )
    if copied["sha256"] != restore["sha256"]:
        _fail("knowledge database restore stage differs")
    if restore["stat"] is not None and restore["stat"] != copied_stat:
        _fail("knowledge database restore stage observation changed")
    restore["stat"] = copied_stat
    _write_journal(root, journal)
    _all_readers_stopped(root, journal, compose_path=compose_path)
    if classify_knowledge(journal)[0] != kb_state:
        _fail("knowledge database changed immediately before restoration")
    _verify_kb_backup(root, journal)
    live = Path(old_kb["binding"]["path"])
    with manifest._directory(live.parent, (), create=False) as directory:
        if restore_path.parent != live.parent:
            _fail("knowledge database restore stage is not in the live directory")
        manifest._reject_sidecars(directory, live.name)
        manifest._reject_sidecars(directory, restore_path.name)
        os.replace(restore_path.name, live.name, src_dir_fd=directory, dst_dir_fd=directory)
        os.fsync(directory)
    restored_state, actual = classify_knowledge(journal)
    if restored_state != "restored" or actual is None:
        _fail("restored knowledge database readback differs")
    knowledge["restored_stat"] = actual
    _write_journal(root, journal)


def _restore_database(root: Path, journal: dict[str, Any], *, compose_path: Path) -> None:
    """Restore ``terms.db`` first, then ``knowledge.db`` (reverse of switch order)."""
    _all_readers_stopped(root, journal, compose_path=compose_path)
    terms_state, _ = classify_database(journal)
    if journal["schema_version"] == FULL6_SCHEMA_VERSION:
        kb_state, _ = classify_knowledge(journal)
        if _is_illegal_pair(journal, terms_state, kb_state):
            _step(root, journal, "unresolved", status="unresolved")
            _fail("database restore observed illegal (new terms, old knowledge) state")
    _restore_terms_database(root, journal, compose_path=compose_path)
    # Never place KB restore after an early return on old terms: old/new must still restore KB.
    if journal["schema_version"] == FULL6_SCHEMA_VERSION:
        _restore_knowledge_database(root, journal, compose_path=compose_path)


def _reader_view(root: Path, journal: dict[str, Any], observed: dict[str, Any], snapshot: dict[str, Any],
                 *, expected_binding: dict[str, Any], expected_stat: dict[str, int]) -> None:
    """Query actual running reader mounts, including same-container file binds."""
    if not observed["container"]["running"]:
        return
    path = observed["path_settings"]["WUWATERM_DB_PATH"]
    if snapshot["command"] and snapshot["command"][:1] == ["--db"]:
        path = snapshot["command"][1]
    if path is None:
        _fail("running reader database path is missing")
    code = (
        "import hashlib,json,os,pathlib,sqlite3,sys; p=sys.argv[1]; "
        "s=os.stat(p,follow_symlinks=False); h=hashlib.sha256(); "
        "f=open(p,'rb'); [h.update(x) for x in iter(lambda:f.read(1048576),b'')]; f.close(); "
        "c=sqlite3.connect(pathlib.Path(p).as_uri()+'?mode=ro&immutable=1',uri=True); "
        "n=c.execute('select count(*) from terms').fetchone()[0]; "
        "v=c.execute(\"select value from metadata where key='schema_version'\").fetchone(); c.close(); "
        "print(json.dumps({'sha256':h.hexdigest(),'device':s.st_dev,'inode':s.st_ino,'rows':n,'schema':v[0]}))"
    )
    try:
        result = subprocess.run(
            ["docker", "exec", observed["container"]["id"], "python", "-I", "-S", "-B", "-c", code, path],
            cwd=root, env=recovery._isolated_env(), pass_fds=(9,), stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, timeout=30, check=False,
        )
        if result.returncode or len(result.stdout) > 4096:
            _fail("running reader database could not be inspected")
        value = runtime._decode(result.stdout)
        if (type(value) is not dict or set(value) != {"sha256", "device", "inode", "rows", "schema"}
                or value["sha256"] != expected_binding["sha256"] or value["device"] != expected_stat["device"]
                or value["inode"] != expected_stat["inode"] or type(value["rows"]) is not int
                or value["rows"] < 0 or value["schema"] != "2"):
            _fail("running reader observes a different database")
    except FullError:
        raise
    except (OSError, subprocess.SubprocessError, runtime.JournalError, ValueError, TypeError, KeyError) as exc:
        raise FullError("running reader database could not be verified") from exc


def _reader_kb_view(
    root: Path,
    observed: dict[str, Any],
    *,
    kb_container_path: str,
    expected_binding: dict[str, Any],
    expected_stat: dict[str, int],
) -> None:
    """Verify the running API container observes the exact KB inode, hash, and revision."""
    if not observed["container"]["running"]:
        return
    code = (
        "import hashlib,json,os,pathlib,sqlite3,sys; p=sys.argv[1]; "
        "s=os.stat(p,follow_symlinks=False); h=hashlib.sha256(); "
        "f=open(p,'rb'); [h.update(x) for x in iter(lambda:f.read(1048576),b'')]; f.close(); "
        "c=sqlite3.connect(pathlib.Path(p).as_uri()+'?mode=ro&immutable=1',uri=True); "
        "m=dict(c.execute('select key, value from kb_metadata').fetchall()); c.close(); "
        "print(json.dumps({'sha256':h.hexdigest(),'device':s.st_dev,'inode':s.st_ino,"
        "'kb_schema_version':m.get('kb_schema_version'),'terms_db_revision':m.get('terms_db_revision'),"
        "'source_commit':m.get('source_commit')}))"
    )
    try:
        result = subprocess.run(
            ["docker", "exec", observed["container"]["id"], "python", "-I", "-S", "-B", "-c", code,
             kb_container_path],
            cwd=root, env=recovery._isolated_env(), pass_fds=(9,), stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, timeout=30, check=False,
        )
        if result.returncode or len(result.stdout) > 4096:
            _fail("running API knowledge database could not be inspected")
        value = runtime._decode(result.stdout)
        if (type(value) is not dict
                or set(value) != {"sha256", "device", "inode", "kb_schema_version",
                                  "terms_db_revision", "source_commit"}
                or value["sha256"] != expected_binding["sha256"]
                or value["device"] != expected_stat["device"]
                or value["inode"] != expected_stat["inode"]
                or value["kb_schema_version"] != expected_binding["kb_schema_version"]
                or value["terms_db_revision"] != expected_binding["terms_db_revision"]
                or value["source_commit"] != expected_binding["provenance"]["source_commit"]):
            _fail("running API observes a different knowledge database")
    except FullError:
        raise
    except (OSError, subprocess.SubprocessError, runtime.JournalError, ValueError, TypeError, KeyError) as exc:
        raise FullError("running API knowledge database could not be verified") from exc


def _reader_kb_absent(root: Path, observed: dict[str, Any], *, kb_container_path: str) -> None:
    """Verify the running API container sees no KB file after an install rollback."""
    if not observed["container"]["running"]:
        return
    code = "import json,os,sys; print(json.dumps({'exists':os.path.lexists(sys.argv[1])}))"
    try:
        result = subprocess.run(
            ["docker", "exec", observed["container"]["id"], "python", "-I", "-S", "-B", "-c", code,
             kb_container_path],
            cwd=root, env=recovery._isolated_env(), pass_fds=(9,), stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, timeout=30, check=False,
        )
        if result.returncode or len(result.stdout) > 1024:
            _fail("running API knowledge database absence could not be inspected")
        value = runtime._decode(result.stdout)
        if type(value) is not dict or value != {"exists": False}:
            _fail("running API still observes a removed knowledge database")
    except FullError:
        raise
    except (OSError, subprocess.SubprocessError, runtime.JournalError, ValueError, TypeError, KeyError) as exc:
        raise FullError("running API knowledge database absence could not be verified") from exc


def _stop_readers(root: Path, journal: dict[str, Any], *, compose_path: Path) -> None:
    import component_operations as transaction  # noqa: PLC0415

    for name in ("api", "telegram"):
        readers = _guard_readers(root, journal, compose_path=compose_path,
                                  allowed_database_states={"old", "new", "restored", "absent"})
        if name not in readers:
            continue
        for which in ("target", "old"):
            observed = readers[name][which]
            if observed is not None and observed["container"]["running"]:
                transaction._container_command("POST", observed["container"]["id"], "stop?t=10")
                readers = _guard_readers(root, journal, compose_path=compose_path,
                                          allowed_database_states={"old", "new", "restored", "absent"})
    _all_readers_stopped(root, journal, compose_path=compose_path)


def _activate_readers(root: Path, journal: dict[str, Any], *, compose_path: Path) -> None:
    import component_operations as transaction  # noqa: PLC0415

    _all_readers_stopped(root, journal, compose_path=compose_path)
    for name in ("api", "telegram"):
        readers = _guard_readers(root, journal, compose_path=compose_path, allowed_database_states={"new"})
        if name not in readers:
            continue
        before = journal["before"]["containers"][name]
        if name in journal["selection"]:
            target = readers[name]["target"]
            snapshot = readers[name]["target_snapshot"]
            if target is None:
                if name == "api":
                    target_id = transaction._create_target(journal, snapshot, root=root, compose_path=compose_path)
                else:
                    image = transaction._image(snapshot["image_id"])
                    environment = transaction._effective_environment(snapshot, image, compose_path, root)
                    target_id = transaction._create_from_snapshot(journal, snapshot, environment, name)
                target = _readers(root, journal, compose_path=compose_path)[name]["target"]
                if target is None or target["container"]["id"] != target_id:
                    _fail("created full target cannot be reconciled")
            journal["target"]["containers"][name]["id"] = target["container"]["id"]
            _write_journal(root, journal)
            if before["running"] and not target["container"]["running"]:
                transaction._container_command("POST", target["container"]["id"], "start")
            target = _readers(root, journal, compose_path=compose_path)[name]["target"]
            if target is None or target["container"]["running"] != before["running"]:
                _fail("full target running state differs")
            journal["target"]["containers"][name].update(target["container"])
            _write_journal(root, journal)
        else:
            old = readers[name]["old"]
            if before["running"] and not old["container"]["running"]:
                transaction._container_command("POST", old["container"]["id"], "start")
            old = _readers(root, journal, compose_path=compose_path)[name]["old"]
            if old["container"]["running"] != before["running"]:
                _fail("unselected full reader running state differs")
            journal["target"]["containers"][name].update(old["container"])
            _write_journal(root, journal)


def _verify_activated(root: Path, journal: dict[str, Any], *, compose_path: Path, restored: bool = False) -> None:
    import component_operations as transaction  # noqa: PLC0415

    state, db_stat = classify_database(journal)
    if state not in (("old", "restored") if restored else ("new",)) or db_stat is None:
        _fail("reader database is not at its expected transaction state")
    binding = (journal["database"]["old"]["binding"] if restored else journal["target"]["manifest"]["database"])
    kb_state: str | None = None
    kb_stat: dict[str, int] | None = None
    kb_binding: dict[str, Any] | None = None
    expect_kb_absent = False
    if journal["schema_version"] == FULL6_SCHEMA_VERSION:
        kb_state, kb_stat = classify_knowledge(journal)
        allowed_kb = _allowed_kb_states(journal, {"old", "restored"} if restored else {"new"})
        if kb_state not in allowed_kb:
            _fail("reader knowledge database is not at its expected transaction state")
        knowledge = journal["knowledge"]
        if restored:
            if knowledge["mode"] == "install":
                expect_kb_absent = True
            elif knowledge["old"] is not None:
                kb_binding = knowledge["old"]["binding"]
        else:
            kb_binding = journal["target"]["manifest"]["knowledge_database"]
    readers = _readers(root, journal, compose_path=compose_path)
    for name, entry in readers.items():
        before = journal["before"]["containers"][name]
        selected = name in journal["selection"] and not restored
        observed = entry["target"] if selected else entry["old"]
        snapshot = entry["target_snapshot"] if selected else entry["old_snapshot"]
        if observed is None or observed["container"]["running"] != before["running"]:
            _fail("full reader running state differs")
        _reader_view(root, journal, observed, snapshot, expected_binding=binding, expected_stat=db_stat)
        if name == "api" and journal["schema_version"] == FULL6_SCHEMA_VERSION:
            kb_cpath = entry.get("kb_container_path")
            if kb_cpath is None:
                _fail("running API knowledge database path is missing")
            if expect_kb_absent:
                _reader_kb_absent(root, observed, kb_container_path=kb_cpath)
            elif kb_binding is not None:
                if kb_stat is None:
                    _fail("reader knowledge database stat is missing")
                _reader_kb_view(
                    root, observed, kb_container_path=kb_cpath,
                    expected_binding=kb_binding, expected_stat=kb_stat,
                )
        if observed["container"]["running"]:
            prior = observed["container"]
            if name == "api":
                transaction._ready(prior["id"])
            elif selected:
                transaction._telegram_ready(prior["id"], snapshot)
            again = _readers(root, journal, compose_path=compose_path)[name]["target" if selected else "old"]
            if again is None or again["container"] != prior:
                _fail("full reader restarted during readiness")
    if classify_database(journal)[1] != db_stat:
        _fail("full database changed during reader verification")
    if journal["schema_version"] == FULL6_SCHEMA_VERSION:
        after_kb_state, after_kb_stat = classify_knowledge(journal)
        if after_kb_state != kb_state or after_kb_stat != kb_stat:
            _fail("full knowledge database changed during reader verification")


def update(root: Path, prepared: dict[str, Any], *, compose_path: Path) -> dict[str, Any]:
    """Execute a fully admitted FULL transaction from a prepared record."""
    import component_operations as transaction  # noqa: PLC0415
    import deployment_admission as admission  # noqa: PLC0415

    if not runtime_bridge.capsule_execution_ready(full=True):
        _fail("full transaction execution is not yet enabled")
    root = admission._physical_root(root)
    journal = validate_journal(copy.deepcopy(prepared))
    if journal["status"] != "active" or journal["phase"] != "prepared":
        _fail("full transaction is not prepared")
    admission.admit_component(root, operation="full-update", code_root=CODE_ROOT)
    terminal_verify = (terminal_ops.verify_terminal_for_full4
                       if journal["schema_version"] in UNTOUCHED_ROLLBACK_SCHEMA_VERSIONS
                       else terminal_ops.verify_terminal)
    terminal = terminal_verify(root, compose_path=compose_path)
    if terminal is None:
        _fail("full transaction has no terminal predecessor")
    write_initial_journal(root, journal, predecessor_raw=terminal[0], compose_path=compose_path)
    try:
        _step(root, journal, "state-plan")
        _guard_readers(root, journal, compose_path=compose_path, allowed_database_states={"old"})
        _plan_state(root, journal, compose_path=compose_path)
        _step(root, journal, "backup")
        _readers(root, journal, compose_path=compose_path)
        if classify_database(journal)[0] != "old":
            _fail("full database changed before backup")
        if journal["schema_version"] == FULL6_SCHEMA_VERSION:
            if classify_knowledge(journal)[0] not in _allowed_kb_states(journal, {"old"}):
                _fail("full knowledge database changed before backup")
        _prepare_backup(root, journal)
        _guard_readers(root, journal, compose_path=compose_path, allowed_database_states={"old"})
        _step(root, journal, "retain-rollback")
        for name in journal["selection"]:
            entry = _guard_readers(root, journal, compose_path=compose_path, allowed_database_states={"old"})[name]
            before = journal["before"]["containers"][name]
            if entry["old"]["container"]["name"] != before["name"]:
                _fail("full reader name changed before retention")
            transaction._rename(before["id"], transaction._retained_name(journal, name))
            _guard_readers(root, journal, compose_path=compose_path, allowed_database_states={"old"})
        _step(root, journal, "stop-readers")
        _stop_readers(root, journal, compose_path=compose_path)
        _step(root, journal, "state-snapshot")
        _snapshot_state(root, journal, compose_path=compose_path)
        _step(root, journal, "state-migrate")
        _migrate_state(root, journal, compose_path=compose_path)
        _all_readers_stopped(root, journal, compose_path=compose_path)
        _step(root, journal, "stage-db")
        _prepare_stage(root, journal, compose_path=compose_path)
        _step(root, journal, "promote-db")
        _promote_database(root, journal, compose_path=compose_path)
        _step(root, journal, "activate-readers")
        _activate_readers(root, journal, compose_path=compose_path)
        _step(root, journal, "actual-health-bindings")
        _verify_activated(root, journal, compose_path=compose_path)
        _step(root, journal, "immutable-manifest")
        _verify_activated(root, journal, compose_path=compose_path)
        manifest.write_manifest(root, journal["target"]["manifest"])
        if manifest.manifest_sha256(root, journal["transaction_id"]) != journal["manifest"]["sha256"]:
            _fail("full manifest publication differs")
        for phase, name in (("deploy-commit", ".deploy_commit"), ("deploy-current", ".deploy_current")):
            _step(root, journal, phase)
            _guard_readers(root, journal, compose_path=compose_path, allowed_database_states={"new"})
            allowed = [journal["pointers"][which][name] for which in ("old", "target")]
            transaction._replace_pointer(root, name, journal["pointers"]["target"][name], allowed)
        _verify_activated(root, journal, compose_path=compose_path)
        transaction._exact_pointers(root, journal, "target")
        _step(root, journal, "committed", status="committed")
        try:
            retire_committed(root, journal, compose_path=compose_path)
            retirement = "complete"
        except Exception:
            retirement = "pending"
        return {"status": "committed", "transaction_id": journal["transaction_id"], "retirement": retirement}
    except Exception as exc:
        raise FullError("full transaction interrupted; recover the recorded transaction") from exc


def _restore_readers(root: Path, journal: dict[str, Any], *, compose_path: Path) -> None:
    import component_operations as transaction  # noqa: PLC0415

    initial = _readers(root, journal, compose_path=compose_path)
    if any(entry["old"]["container"]["running"] for entry in initial.values()):
        if any(entry["target"] is not None for entry in initial.values()):
            _fail("rollback started an old reader before removing all targets")
        for name, entry in initial.items():
            if entry["old"]["container"]["name"] != journal["before"]["containers"][name]["name"]:
                _fail("rollback started an old reader before restoring all names")
        if classify_database(journal)[0] not in ("old", "restored"):
            _fail("rollback started an old reader before restoring the database")
        if journal["schema_version"] == FULL6_SCHEMA_VERSION:
            if classify_knowledge(journal)[0] not in _allowed_kb_states(journal, {"old", "restored"}):
                _fail("rollback started an old reader before restoring the knowledge database")
    else:
        _all_readers_stopped(root, journal, compose_path=compose_path)
    for name in journal["selection"]:
        entry = _guard_readers(root, journal, compose_path=compose_path, allowed_database_states={"old", "restored"})[name]
        target = entry["target"]
        if target is not None:
            target_id = target["container"]["id"]
            if journal["target"]["containers"][name]["id"] != target_id:
                _fail("full rollback target ID is not recorded")
            transaction._docker("DELETE", "/containers/" + target_id + "?v=0&force=0", accepted=(204,))
            if transaction._container_present(target_id):
                _fail("full rollback target remains after removal")
        entry = _guard_readers(root, journal, compose_path=compose_path, allowed_database_states={"old", "restored"})[name]
        before = journal["before"]["containers"][name]
        current_name = entry["old"]["container"]["name"]
        if current_name == transaction._retained_name(journal, name):
            transaction._rename(before["id"], before["name"])
        elif current_name != before["name"]:
            _fail("full rollback original reader name changed")
    for name in ("api", "telegram"):
        entries = _guard_readers(root, journal, compose_path=compose_path, allowed_database_states={"old", "restored"})
        if name not in entries:
            continue
        before = journal["before"]["containers"][name]
        old = entries[name]["old"]["container"]
        if before["running"] and not old["running"]:
            transaction._container_command("POST", old["id"], "start")
        after = _readers(root, journal, compose_path=compose_path)[name]["old"]["container"]
        if after["running"] != before["running"]:
            _fail("full rollback reader running state differs")
    _verify_activated(root, journal, compose_path=compose_path, restored=True)


def _verify_untouched_recovery(root: Path, journal: dict[str, Any], *, compose_path: Path) -> None:
    """Verify an early interruption without stopping or changing any reader."""
    import component_operations as transaction  # noqa: PLC0415

    if (journal["schema_version"] not in UNTOUCHED_ROLLBACK_SCHEMA_VERSIONS or classify_database(journal)[0] != "old"
            or journal["database"]["stage"]["stat"] is not None or journal["database"]["promoted_stat"] is not None
            or any(item.get("forward") is not None for item in journal["migrations"]["items"])):
        _fail("early recovery has a recorded service or data mutation")
    if journal["schema_version"] == FULL6_SCHEMA_VERSION:
        knowledge = journal["knowledge"]
        if ((knowledge["stage"] is not None and knowledge["stage"]["stat"] is not None)
                or knowledge["promoted_stat"] is not None):
            _fail("early recovery has a recorded knowledge database mutation")
        if classify_knowledge(journal)[0] not in _allowed_kb_states(journal, {"old"}):
            _fail("early recovery knowledge database is not unchanged")
        if knowledge["backup"] is not None and knowledge["backup"]["stat"] is not None:
            _verify_kb_backup(root, journal)
    readers = _guard_readers(root, journal, compose_path=compose_path, allowed_database_states={"old"})
    for name, entry in readers.items():
        before = journal["before"]["containers"][name]
        current = entry["old"]["container"]
        if entry["target"] is not None or any(current[key] != before[key] for key in (
                "id", "image_id", "running", "started_at", "restart_count", "project", "service", "name",
                "transaction_label")):
            _fail("early recovery reader is not unchanged")
    transaction._require_target_manifest_absent(root, journal)
    transaction._exact_pointers(root, journal, "old")


def _reconcile_pending_probe_before_admission(root: Path, transaction_id: str, source_tool_sha256: str,
                                               *, compose_path: Path) -> None:
    """Reconcile only a matching probe stage after verifying the saved A."""
    import deployment_admission as admission  # noqa: PLC0415

    admission.require_lock(root)
    pending = probe.pending_adopt_probe_staging(root)
    if pending is None:
        return
    path = root / ".deployments" / JOURNAL_NAME
    raw = runtime._read_regular(path)
    journal = validate_journal(runtime._decode(raw))
    source = journal["source"]
    if (journal["transaction_id"] != transaction_id or journal["status"] not in ("active", "unresolved")
            or source["source_tool_sha256"] != source_tool_sha256
            or journal["before"]["topology"]["telegram"] is None):
        _fail("probe staging does not belong to the active full transaction")
    admission._verify_recovery_extraction(root, source, CODE_ROOT)
    verify_predecessor(root, successor_kind="full", successor=journal)
    if recovery._verify_bound_compose(root, source) != compose_path:
        _fail("probe staging Compose identity differs")
    for name, pattern in ((".deploy_commit", runtime._HEX40), (".deploy_current", runtime._DEPLOYMENT_ID)):
        value = runtime._read_pointer(root, name, pattern)
        actual = {"present": value is not None, "bytes": None if value is None else value + "\n"}
        if actual not in (journal["pointers"]["old"][name], journal["pointers"]["target"][name]):
            _fail("probe staging pointer differs from the transaction")
    if runtime._read_regular(path) != raw:
        _fail("full journal changed before probe staging reconciliation")
    probe.reconcile_adopt_probe_staging(root, pending, source_tool_sha256=source_tool_sha256,
                                          transaction_id=transaction_id)
    if runtime._read_regular(path) != raw:
        _fail("full journal changed during probe staging reconciliation")


def recover(root: Path, transaction_id: str, source_tool_sha256: str, *,
            compose_path: Path) -> dict[str, Any]:
    """Reconcile one FULL transaction from its independently verified A."""
    import component_state as state  # noqa: PLC0415
    import component_operations as transaction  # noqa: PLC0415
    import deployment_admission as admission  # noqa: PLC0415

    try:
        root = admission._physical_root(root)
        _reconcile_pending_probe_before_admission(root, transaction_id, source_tool_sha256, compose_path=compose_path)
        journal = admission.admit_full_recovery(root, transaction_id=transaction_id,
                                                 source_tool_sha256=source_tool_sha256, code_root=CODE_ROOT)
        if recovery._verify_bound_compose(root, journal["source"]) != compose_path:
            _fail("full recovery Compose identity differs")
        db_state: str | None = None
        kb_state: str | None = None
        if journal["status"] in ("active", "unresolved"):
            db_state, _ = classify_database(journal)
            backup = journal["database"]["backup"]
            if backup["stat"] is not None:
                backup_path = _verify_backup(root, journal)
                prior_binding = {**journal["database"]["old"]["binding"], "path": str(backup_path)}
            elif db_state == "old":
                prior_binding = journal["database"]["old"]["binding"]
            else:
                _fail("full recovery requires its recorded backup")
            if journal["schema_version"] == FULL6_SCHEMA_VERSION:
                kb_state, _ = classify_knowledge(journal)
                kb_backup = journal["knowledge"]["backup"]
                if kb_backup is not None:
                    if kb_backup["stat"] is not None:
                        _verify_kb_backup(root, journal)
                    elif kb_state != "old":
                        _fail("full recovery requires its recorded knowledge backup")
            transaction._verify_old_topology(root, journal, compose_path=compose_path, allow_probe=False,
                                             database_binding_override=prior_binding)
            if "api" in journal["selection"]:
                transaction._verify_candidate(root, journal)
            if "telegram" in journal["selection"]:
                transaction._telegram_receipt(root, journal)
            _readers(root, journal, compose_path=compose_path)
        finish_handoff(root, successor_kind="full", successor=journal)
        if journal["status"] in ("committed", "rolled_back"):
            checked = verify_terminal(root, compose_path=compose_path, recovery_source_id=source_tool_sha256)
            if checked is None or checked[1] != journal:
                _fail("full terminal record changed")
            if journal["status"] == "committed":
                health = terminal_health(root, journal)
                retire_committed(root, journal, compose_path=compose_path)
                return {"status": "committed", "transaction_id": transaction_id,
                        "already_committed": True, "health": health}
            return {"status": "rolled_back", "transaction_id": transaction_id, "already_restored": True}
        if (journal["schema_version"] == FULL6_SCHEMA_VERSION
                and db_state is not None and kb_state is not None
                and _is_illegal_pair(journal, db_state, kb_state)):
            _step(root, journal, "unresolved", status="unresolved")
            _fail("full recovery observed illegal (new terms, old knowledge) database state")
        if journal["before"]["topology"]["telegram"] is not None:
            state.reconcile_transaction(root, transaction_id, source_tool_sha256, transaction_kind="full")
        if journal["schema_version"] in UNTOUCHED_ROLLBACK_SCHEMA_VERSIONS and journal["phase"] in (
                "prepared", "state-plan", "backup", "rollback-untouched"):
            _verify_untouched_recovery(root, journal, compose_path=compose_path)
            if journal["phase"] != "rollback-untouched":
                _step(root, journal, "rollback-untouched")
            _verify_untouched_recovery(root, journal, compose_path=compose_path)
            _verify_activated(root, journal, compose_path=compose_path, restored=True)
            _verify_untouched_recovery(root, journal, compose_path=compose_path)
            _step(root, journal, "rolled-back", status="rolled_back")
            return {"status": "rolled_back", "transaction_id": transaction_id, "already_restored": False}
        if journal["phase"] not in _ROLLBACK:
            _step(root, journal, "rollback-stop-readers")
        if journal["phase"] == "rollback-stop-readers":
            entries = _readers(root, journal, compose_path=compose_path)
            for name in journal["selection"]:
                target = entries[name]["target"]
                if target is not None and journal["target"]["containers"][name]["id"] is None:
                    journal["target"]["containers"][name]["id"] = target["container"]["id"]
                    _write_journal(root, journal)
            _stop_readers(root, journal, compose_path=compose_path)
            _step(root, journal, "rollback-copyback")
        if journal["phase"] == "rollback-copyback":
            _all_readers_stopped(root, journal, compose_path=compose_path)
            entries = _readers(root, journal, compose_path=compose_path)
            target = entries.get("telegram", {}).get("target")
            target_started = (target is not None and target["container"]["started_at"] != "0001-01-01T00:00:00Z")
            if journal["schema_version"] == FULL4_SCHEMA_VERSION:
                old_reader = entries.get("telegram", {}).get("old")
                before = journal["before"]["containers"]["telegram"]
                old_restarted = (old_reader is not None and before is not None
                                 and old_reader["container"]["started_at"] != before["started_at"])
                _reconcile_state_v4(root, journal, compose_path=compose_path,
                                    reader_started=target_started or old_restarted)
            elif journal["schema_version"] in PRESERVED_STATE_SCHEMA_VERSIONS:
                # Schemas 5 and 6 never copy back: keep the progressed bytes, prove
                # the old native readers accept them, and never recreate links.
                _verify_progressed_state(root, journal, compose_path=compose_path)
            elif journal["schema_version"] == PREVIOUS_SCHEMA_VERSION:
                relocating = any(item["old_target_path"] != item["new_target_path"]
                                 for item in journal["migrations"]["items"])
                if target_started or relocating:
                    _verify_progressed_state(root, journal, compose_path=compose_path)
                if relocating:
                    _copyback_state(root, journal, compose_path=compose_path)
            else:
                _fail("full journal: unsupported schema")
            _step(root, journal, "rollback-restore-db")
        if journal["phase"] == "rollback-restore-db":
            _restore_database(root, journal, compose_path=compose_path)
            _step(root, journal, "rollback-containers")
        if journal["phase"] == "rollback-containers":
            _restore_readers(root, journal, compose_path=compose_path)
            _step(root, journal, "rollback-pointers")
        if journal["phase"] == "rollback-pointers":
            for name in (".deploy_current", ".deploy_commit"):
                _readers(root, journal, compose_path=compose_path)
                values = [journal["pointers"][which][name] for which in ("old", "target")]
                transaction._replace_pointer(root, name, journal["pointers"]["old"][name], values)
            _verify_activated(root, journal, compose_path=compose_path, restored=True)
            transaction._exact_pointers(root, journal, "old")
            _step(root, journal, "rolled-back", status="rolled_back")
        return {"status": "rolled_back", "transaction_id": transaction_id, "already_restored": False}
    except FullError:
        raise
    except Exception as exc:
        raise FullError("full transaction recovery refused or remains unresolved") from exc
