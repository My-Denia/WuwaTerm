from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from _deploy_harness import (
    NEW_COMMIT,
    NEW_IMAGE,
    OLD_COMMIT,
    OLD_IMAGE,
    REPO as ROOT,
    STATE_ROOT,
    actions as _actions,
    deployment_db as _deployment_db,
    docker_commands as _docker_commands,
    docker_lines as _docker_lines,
    make_checkout as _make_deploy_harness,
    readback_connection_closes,
    run_deployment as _run_vps_update,
    terms_hash,
)
from wuwaterm.constants import SOURCE_PROFILES, get_source_profile

import scripts.deployment_manifest as deployment_manifest_module
from scripts.deployment_manifest import (
    build_manifest,
    durable_remove,
    durable_replace,
    verify_manifest,
    write_manifest,
)

__all__ = [
    "NEW_COMMIT",
    "NEW_IMAGE",
    "OLD_COMMIT",
    "OLD_IMAGE",
    "_deployment_db",
    "_make_deploy_harness",
]


def test_durable_replace_and_remove_fsync_changed_directories(monkeypatch, tmp_path):
    source_dir = tmp_path / "candidates"
    destination_dir = tmp_path / "data"
    source_dir.mkdir()
    destination_dir.mkdir()
    source = source_dir / "candidate.db"
    destination = destination_dir / "terms.db"
    source.write_bytes(b"new")
    destination.write_bytes(b"old")
    synced_files: list[Path] = []
    synced: list[Path] = []
    monkeypatch.setattr(
        deployment_manifest_module, "_fsync_file", synced_files.append
    )
    monkeypatch.setattr(
        deployment_manifest_module, "_fsync_directory", synced.append
    )

    durable_replace(source, destination)

    assert destination.read_bytes() == b"new"
    assert not source.exists()
    assert synced_files == [source]
    assert synced == [destination_dir.resolve(), source_dir.resolve()]

    synced.clear()
    durable_remove(destination)
    assert not destination.exists()
    assert synced == [destination_dir.resolve()]


@pytest.mark.parametrize(
    "args",
    [
        ["refresh-data", "--help"],
        ["build-db", "--atomic", "--help"],
        ["verify-db", "--help"],
        ["build-kb", "--atomic", "--help"],
        ["verify-kb", "--help"],
    ],
)
def test_builder_entrypoint_forwards_extra_arguments_to_subcommands(args):
    env = os.environ.copy()
    env["PATH"] = f"{Path(sys.executable).parent}{os.pathsep}{env.get('PATH', '')}"
    env["PYTHONPATH"] = f"{ROOT / 'src'}{os.pathsep}{env.get('PYTHONPATH', '')}"

    result = subprocess.run(
        ["sh", str(ROOT / "deploy" / "builder-entrypoint.sh"), *args],
        cwd=ROOT,
        env=env,
        text=True,
        capture_output=True,
        timeout=10,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert "usage:" in result.stdout.lower()


def test_builder_entrypoint_preserves_fallback_command():
    result = subprocess.run(
        ["sh", str(ROOT / "deploy" / "builder-entrypoint.sh"), "printf", "ok"],
        cwd=ROOT,
        text=True,
        capture_output=True,
        timeout=10,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout == "ok"


def test_env_examples_are_byte_identical():
    assert (ROOT / ".env.example").read_bytes() == (
        ROOT / "deploy" / "env.example"
    ).read_bytes()


def test_ghcr_overlay_declares_image_references_only():
    """The overlay may only redirect images.

    It is passed after the base file, so anything else it declared would
    silently override a reviewed decision in that file - the loopback bind, the
    read-only data mount, the blanked secrets - from a file that reads like a
    list of image names.
    """
    path = ROOT / "deploy" / "docker-compose.ghcr.yml"
    body_lines = [
        line
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    assert body_lines[0] == "services:"

    services: list[str] = []
    images: list[str] = []
    for line in body_lines[1:]:
        if line.startswith("    image: "):
            images.append(line.removeprefix("    image: "))
        elif line.startswith("  ") and not line.startswith("   ") and line.endswith(":"):
            services.append(line.strip().rstrip(":"))
        else:
            raise AssertionError(f"unexpected key in the overlay: {line!r}")

    assert services == ["wuwaterm-api", "wuwaterm-builder"]
    assert len(images) == 2
    # Comments are excluded on purpose: the header explains that the overlay
    # does not remove the base file's build sections, and that sentence must
    # not be what this assertion reads.
    body = "\n".join(body_lines)
    for forbidden in (
        "build:",
        "command:",
        "volumes:",
        "environment:",
        "env_file:",
        "profiles:",
        "network_mode:",
    ):
        assert forbidden not in body

    assert any(image.startswith("ghcr.io/my-denia/wuwaterm:") for image in images)
    assert any(
        image.startswith("ghcr.io/my-denia/wuwaterm-builder:") for image in images
    )
    # One knob, and it is required: an unset tag stops Compose instead of
    # resolving to something arbitrary.
    assert all("${WUWATERM_IMAGE_TAG:?" in image for image in images)


def test_historical_manifest_readback_survives_a_later_data_pin(
    monkeypatch, tmp_path
):
    db_path = tmp_path / "terms.db"
    _deployment_db(db_path, "historical")
    manifest_path = tmp_path / "historical.json"
    payload = build_manifest(
        source_commit=OLD_COMMIT,
        image_ref="wuwaterm-runtime:historical",
        image_id=OLD_IMAGE,
        image_digest=OLD_IMAGE,
        image_revision=OLD_COMMIT,
        db_path=db_path,
        db_display_path="data/terms.db",
        backup_path="historical-backup",
        deployment_utc="2026-07-15T00:00:00Z",
    )
    write_manifest(manifest_path, payload)

    current = SOURCE_PROFILES["arikatsu"]
    monkeypatch.setitem(
        SOURCE_PROFILES,
        "arikatsu",
        replace(
            current,
            pinned_commit="f" * 40,
            expected_game_version="9.9.0",
            expected_resource_version="9.9.1",
            expected_changelist="9999999",
        ),
    )

    verified = verify_manifest(
        manifest_path,
        source_commit=OLD_COMMIT,
        image_id=OLD_IMAGE,
        image_digest=OLD_IMAGE,
        db_path=db_path,
    )

    assert verified["database"]["provenance"]["source_commit"] == (
        current.pinned_commit
    )


def test_read_db_provenance_closes_database_connection(monkeypatch, tmp_path):
    db_path = tmp_path / "terms.db"
    _deployment_db(db_path, "close-check")
    assert readback_connection_closes(db_path, monkeypatch) == [True]


@pytest.fixture()
def deploy_harness(tmp_path):
    return _make_deploy_harness(tmp_path)


def _assert_old_binding(root: Path, old_hash: str) -> None:
    assert terms_hash(root) == old_hash
    assert (root / ".deploy_commit").read_text(encoding="ascii") == f"{OLD_COMMIT}\n"
    assert (root / "running-image").read_text(encoding="ascii").strip() == OLD_IMAGE


@pytest.mark.parametrize(
    "failure_step",
    (
        "builder_image",
        "refresh",
        "build",
        "verify",
        "image",
        "backup",
        "start",
        "smoke",
        "manifest",
        "pointer",
    ),
)
def test_vps_update_failure_injection_preserves_previous_binding(
    deploy_harness, failure_step
):
    root, env, old_hash, _new_hash = deploy_harness
    env["WUWATERM_FAIL_STEP"] = failure_step

    result = _run_vps_update(root, env)

    assert result.returncode == 97, result.stderr
    _assert_old_binding(root, old_hash)
    assert list((root / "data" / "deployment-backups").glob("*.deploy_commit"))


def test_vps_update_refuses_promotion_when_backup_durability_is_uncertain(
    deploy_harness,
):
    root, env, old_hash, _new_hash = deploy_harness
    env["FAKE_DB_BACKUP_DURABILITY_FAILURE"] = "1"

    result = _run_vps_update(root, env)

    assert result.returncode == 98
    assert "injected database backup durability failure" in result.stderr
    _assert_old_binding(root, old_hash)
    lines = _docker_lines(root)
    assert not any("stop wuwaterm" in line for line in lines)
    assert not any(
        "up -d --no-build --force-recreate wuwaterm" in line for line in lines
    )


@pytest.mark.parametrize(
    ("failure_env", "returncode"),
    (
        ("FAKE_DB_PROMOTION_PRE_REPLACE_FAILURE", 94),
        ("FAKE_DB_PROMOTION_DURABILITY_FAILURE", 95),
        ("FAKE_POINTER_DURABILITY_FAILURE", 96),
    ),
)
def test_vps_update_rolls_back_after_replace_before_durability_confirmation(
    deploy_harness, failure_env, returncode
):
    root, env, old_hash, _new_hash = deploy_harness
    env[failure_env] = "1"

    result = _run_vps_update(root, env)

    assert result.returncode == returncode, result.stderr
    _assert_old_binding(root, old_hash)


def test_vps_update_surfaces_rollback_durability_failure(deploy_harness):
    root, env, old_hash, _new_hash = deploy_harness
    env["WUWATERM_FAIL_STEP"] = "pointer"
    env["FAKE_DB_ROLLBACK_DURABILITY_FAILURE"] = "1"

    result = _run_vps_update(root, env)

    assert result.returncode == 97
    assert "injected rollback durability failure" in result.stderr
    assert "verified database restoration failed" in result.stderr
    assert "rollback completed with errors; manual recovery is required" in result.stderr
    assert terms_hash(root) == old_hash
    assert (root / ".deploy_commit").read_text(encoding="ascii") == f"{OLD_COMMIT}\n"
    # Matching bytes are not permission to restart: keep the stopped replacement
    # object and the recovery record.
    assert (root / "running-image").read_text(encoding="ascii").strip() == NEW_IMAGE
    assert (root / ".deployments" / ".full-transaction.json").exists()
    assert not any(
        "rollback-" in line
        and "up -d --no-build --force-recreate wuwaterm" in line
        for line in _docker_lines(root)
    )


def test_vps_update_reports_pointer_rollback_durability_failure(deploy_harness):
    root, env, old_hash, _new_hash = deploy_harness
    env["FAKE_POINTER_DURABILITY_FAILURE"] = "1"
    env["FAKE_POINTER_ROLLBACK_DURABILITY_FAILURE"] = "1"

    result = _run_vps_update(root, env)

    assert result.returncode == 96
    assert "injected pointer rollback durability failure" in result.stderr
    assert "restored pointer durability could not be confirmed" in result.stderr
    _assert_old_binding(root, old_hash)


def test_vps_update_success_publishes_verified_immutable_binding(deploy_harness):
    root, env, _old_hash, new_hash = deploy_harness

    result = _run_vps_update(root, env)

    assert result.returncode == 0, result.stderr
    assert terms_hash(root) == new_hash
    assert (root / ".deploy_commit").read_text(encoding="ascii") == f"{NEW_COMMIT}\n"
    assert (root / "running-image").read_text(encoding="ascii").strip() == NEW_IMAGE
    manifest_path = root / ".deployments" / f"{NEW_COMMIT}.json"
    payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert payload["source_commit"] == NEW_COMMIT
    assert payload["image"]["id"] == NEW_IMAGE
    assert payload["database"]["sha256"] == new_hash
    assert payload["database"]["provenance"]["source_commit"] == (
        get_source_profile("arikatsu").pinned_commit
    )
    assert manifest_path.stat().st_mode & 0o222 == 0


def test_vps_update_does_not_promote_candidate_rejected_by_real_verifier(
    deploy_harness,
):
    root, env, old_hash, _new_hash = deploy_harness
    env["FAKE_CORRUPT_CANDIDATE"] = "1"

    result = _run_vps_update(root, env)

    assert result.returncode != 0
    assert "missing or empty categories: item" in result.stderr
    _assert_old_binding(root, old_hash)


def test_compose_api_service_is_loopback_only_with_separate_state():
    """The api container adds no public surface and no writable game data."""
    text = (ROOT / "deploy" / "docker-compose.yml").read_text(encoding="utf-8")

    assert "  wuwaterm-api:" in text
    api_section = text.split("  wuwaterm-api:", 1)[1].split("  wuwaterm-builder:", 1)[0]
    assert "container_name: wuwaterm-api" in api_section
    assert 'command: ["api"]' in api_section
    assert "target: runtime" in api_section
    assert "network_mode: host" in api_section
    assert "restart: unless-stopped" in api_section
    # Same terminology database, read-only; its own writable state directory.
    assert f"{STATE_ROOT}/data:/app/data:ro" in api_section
    # A SIBLING of the bot's state tree, never a child of it: the bot mounts
    # the whole of ../state read-write.
    assert f"{STATE_ROOT}/state-api:/app/state-api" in api_section
    assert f"{STATE_ROOT}/state/" not in api_section
    assert "WUWATERM_API_STATE_DIR: /app/state-api" in api_section
    # The bind is fixed in this file, not interpolated: with host networking an
    # environment knob would make a public exposure a one-line edit.
    assert "WUWATERM_API_BIND: 127.0.0.1" in api_section
    assert "${WUWATERM_API_BIND" not in text
    assert "ports:" not in text
    # The bot's credentials are not this process' business.
    for blanked in (
        "TELEGRAM_BOT_TOKEN",
        "TELEGRAM_TEST_CHAT_ID",
        "OWNER_USER_ID",
        # Keys the bot's log redaction, and only the bot's.
        "WUWATERM_REDACTION_SECRET",
        # Would otherwise win over the state dir and point the credential
        # store at a path the serving container never sees.
        "WUWATERM_API_DEVICE_DB_PATH",
    ):
        assert f'{blanked}: ""' in api_section, blanked
    # It must not be able to write the chat state the bot owns.
    assert "/app/state\n" not in api_section


def _rollback_ups(root: Path) -> list[str]:
    return [line for line in _docker_lines(root) if "up -d --no-build --force-recreate" in line and "rollback-" in line]


def test_vps_update_refuses_to_deploy_over_a_store_at_the_old_path(deploy_harness):
    root, env, old_hash, _nh = deploy_harness
    for folder in (root / "state" / "api", root / "state-api"):
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "devices.db").write_bytes(b"SQLite format 3\x00")
    result = _run_vps_update(root, env)
    assert result.returncode == 1 and "state/api/devices.db" in result.stderr and "state-api/devices.db" in result.stderr
    assert terms_hash(root) == old_hash and not (root / "docker.log").exists()


def test_vps_update_reads_a_lowercase_absence_when_certifying(deploy_harness):
    root, env, _oh, _nh = deploy_harness
    env["FAKE_API_VANISHED_AFTER_START"] = "1"
    result = _run_vps_update(root, env)
    assert result.returncode == 1 and "refusing to certify: wuwaterm-api is absent" in result.stderr and "state could not be read" not in result.stderr


def test_vps_update_reports_a_failed_stop_before_the_database_moves(deploy_harness):
    root, env, old_hash, _nh = deploy_harness
    env["FAKE_ALL_STOPS_FAIL"] = "1"
    result = _run_vps_update(root, env)
    assert result.returncode != 0 and "could not be stopped" in result.stderr and "manual recovery is required" in result.stderr
    assert terms_hash(root) == old_hash


def test_vps_update_leaves_the_binding_alone_when_it_cannot_stop_the_surfaces(deploy_harness):
    root, env, _oh, new_hash = deploy_harness
    env.update({"WUWATERM_FAIL_STEP": "smoke", "FAKE_ROLLBACK_STOP_FAILURE": "1"})
    result = _run_vps_update(root, env)
    assert result.returncode == 97 and "could not be stopped" in result.stderr and "manual recovery is required" in result.stderr
    assert terms_hash(root) == new_hash and (root / ".deploy_commit").read_text(encoding="ascii") == f"{OLD_COMMIT}\n"
    assert not [line for line in _actions(root) if "durable-replace --source data/terms.db.rollback." in line]
    assert not [line for line in _docker_lines(root) if "up -d" in line and "rollback-" in line]


def _interpreter_bin(tmp_path: Path, scripts: dict[str, str]) -> Path:
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    for name, body in scripts.items():
        path = fake_bin / name
        path.write_text("#!/bin/sh\n" + body, encoding="utf-8")
        path.chmod(0o755)
    return fake_bin


def _run_vps_update_with_path(tmp_path: Path, fake_bin: Path) -> subprocess.CompletedProcess:
    root = tmp_path / "deploy-root"
    root.mkdir()
    return subprocess.run(
        ["/bin/sh", str(ROOT / "deploy" / "vps-update.sh"), "--runtime-only"],
        cwd=root,
        env={"PATH": str(fake_bin), "WUWATERM_DEPLOY_ROOT": str(root)},
        capture_output=True,
        text=True,
        check=False,
    )


def test_vps_update_uses_python311_when_system_python3_is_older(tmp_path: Path) -> None:
    # Production incident: Debian 11's python3 is 3.9, and admission died with
    # a TypeError until someone put a newer interpreter first on PATH by hand.
    log = tmp_path / "calls.log"
    fake_bin = _interpreter_bin(tmp_path, {
        "python3": f'echo "python3 $*" >> {shlex.quote(str(log))}\nexit 1\n',
        "python3.11": (
            f'echo "python3.11 $*" >> {shlex.quote(str(log))}\n'
            'case "$*" in *legacy-precheck*) exit 3 ;; esac\nexit 0\n'
        ),
    })

    result = _run_vps_update_with_path(tmp_path, fake_bin)

    assert result.returncode == 3
    calls = log.read_text(encoding="utf-8").splitlines()
    assert calls[-1] == "python3.11 -B scripts/deployment_admission.py legacy-precheck"
    assert not any(call.startswith("python3 -B") for call in calls)


def test_vps_update_refuses_clearly_without_python311(tmp_path: Path) -> None:
    log = tmp_path / "calls.log"
    fake_bin = _interpreter_bin(tmp_path, {
        "python3": f'echo "python3 $*" >> {shlex.quote(str(log))}\nexit 1\n',
    })

    result = _run_vps_update_with_path(tmp_path, fake_bin)

    assert result.returncode == 1
    assert "no Python 3.11 or newer found" in result.stderr
    assert "WUWATERM_DEPLOY_PYTHON" in result.stderr
    # Only the version probe ran; admission never started.
    assert log.read_text(encoding="utf-8").splitlines() == [
        "python3 -c import sys; raise SystemExit(sys.version_info < (3, 11))"
    ]


def test_vps_update_first_install_starts_only_api(deploy_harness):
    """With no recorded pointer, first deployment starts wuwaterm-api only."""
    root, env, _old_hash, _new_hash = deploy_harness
    (root / ".deploy_commit").unlink()

    result = _run_vps_update(root, env)

    assert result.returncode == 0, result.stdout + result.stderr
    commands = _docker_commands(root)
    assert not [command for command in commands if command.endswith(" wuwaterm")], commands
    assert [
        command for command in commands
        if " up -d " in command and command.endswith(" wuwaterm-api")
    ], commands
    assert (root / ".deploy_commit").read_text(encoding="ascii") == f"{NEW_COMMIT}\n"


def test_vps_update_refuses_a_recorded_host_with_no_serving_surface(deploy_harness):
    """A pointer proves a deployment served here. If wuwaterm-api is stopped, refuse."""
    root, env, old_hash, _new_hash = deploy_harness
    (root / "api-running").write_text("false\n", encoding="ascii")

    result = _run_vps_update(root, env)

    assert result.returncode == 1
    assert "wuwaterm-api is not running" in result.stderr
    assert terms_hash(root) == old_hash
    assert (root / ".deploy_commit").read_text(encoding="ascii") == f"{OLD_COMMIT}\n"
    commands = _docker_commands(root)
    assert not [command for command in commands if " up -d " in command or " stop " in command]


def test_compose_does_not_override_knowledge_db_path_from_env_file(tmp_path: Path):
    """wuwaterm-api must inherit WUWATERM_API_KNOWLEDGE_DB_PATH from env_file, not blank it."""
    compose_path = ROOT / "deploy" / "docker-compose.yml"
    text = compose_path.read_text(encoding="utf-8")
    api_section = text.split("  wuwaterm-api:", 1)[1].split("  wuwaterm-builder:", 1)[0]
    env_section = api_section.split("    environment:\n", 1)[1].split("    volumes:\n", 1)[0]

    assert f"- {STATE_ROOT}/.env" in api_section
    assert "WUWATERM_API_KNOWLEDGE_DB_PATH:" not in env_section
    assert "WUWATERM_TRANSLATION_PARALLEL_EXAMPLES:" not in env_section

    docker_bin = shutil.which("docker")
    if docker_bin is None:
        return
    probe = subprocess.run(
        [docker_bin, "compose", "version"],
        capture_output=True,
        text=True,
        check=False,
    )
    if probe.returncode != 0:
        return

    base_env = {k: v for k, v in os.environ.items() if k != "WUWATERM_API_KNOWLEDGE_DB_PATH"}
    base_env["WUWATERM_STATE_ROOT"] = str(tmp_path)

    (tmp_path / ".env").write_text(
        "WUWATERM_API_KNOWLEDGE_DB_PATH=/app/data/knowledge.db\n"
        "WUWATERM_TRANSLATION_PARALLEL_EXAMPLES=on\n",
        encoding="utf-8",
    )
    with_kb = subprocess.run(
        [docker_bin, "compose", "-f", str(compose_path), "config", "--format", "json"],
        env=base_env,
        capture_output=True,
        text=True,
        check=True,
    )
    resolved_env = json.loads(with_kb.stdout)["services"]["wuwaterm-api"]["environment"]
    assert resolved_env.get("WUWATERM_API_KNOWLEDGE_DB_PATH") == "/app/data/knowledge.db"
    assert resolved_env["WUWATERM_TRANSLATION_PARALLEL_EXAMPLES"] == "on"

    (tmp_path / ".env").write_text(
        "#WUWATERM_API_KNOWLEDGE_DB_PATH=/app/data/knowledge.db\n",
        encoding="utf-8",
    )
    without_kb = subprocess.run(
        [docker_bin, "compose", "-f", str(compose_path), "config", "--format", "json"],
        env=base_env,
        capture_output=True,
        text=True,
        check=True,
    )
    resolved_empty = json.loads(without_kb.stdout)["services"]["wuwaterm-api"]["environment"]
    assert not resolved_empty.get("WUWATERM_API_KNOWLEDGE_DB_PATH")


@pytest.mark.parametrize("fail_step,expected_rc", [(None, 0), ("smoke", 97)])
def test_vps_update_preserves_knowledge_db_path_in_env(
    deploy_harness, fail_step: str | None, expected_rc: int
):
    """Normal upgrades and rollbacks must leave WUWATERM_API_KNOWLEDGE_DB_PATH in .env intact."""
    root, env, old_hash, new_hash = deploy_harness
    env_file = root / ".env"
    original = env_file.read_text(encoding="utf-8")
    updated = original + "WUWATERM_API_KNOWLEDGE_DB_PATH=/app/data/knowledge.db\n"
    env_file.write_text(updated, encoding="utf-8")
    env_file.chmod(0o600)
    if fail_step is not None:
        env["WUWATERM_FAIL_STEP"] = fail_step

    result = _run_vps_update(root, env)

    assert result.returncode == expected_rc, result.stdout + result.stderr
    assert env_file.read_text(encoding="utf-8") == updated
    live_kb = root / "data" / "knowledge.db"
    if fail_step is None:
        assert terms_hash(root) == new_hash
        assert live_kb.is_file()
        manifest = json.loads(
            (root / ".deployments" / f"{NEW_COMMIT}.json").read_text(encoding="utf-8")
        )
        assert manifest["knowledge_database"]["path"] == "data/knowledge.db"
    else:
        assert terms_hash(root) == old_hash
        assert not live_kb.exists()


