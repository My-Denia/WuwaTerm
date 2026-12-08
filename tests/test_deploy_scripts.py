from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
import tomllib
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


def test_docker_context_excludes_data_and_runtime_state():
    entries = {
        line.strip()
        for line in (ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    }

    for pattern in (
        "data",
        "state",
        "state-api",
        "goal-runs",
        ".deployments",
        ".deploy_commit",
        "*.db",
        "*.db-wal",
        "*.db-shm",
    ):
        assert pattern in entries, pattern


def test_deployment_markers_are_ignored_runtime_state():
    entries = {
        line.strip()
        for line in (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    }

    assert ".deployments/" in entries
    assert ".deploy_commit" in entries


def test_state_file_validator_accepts_current_state_formats(tmp_path):
    settings_path = tmp_path / "chat_settings.json"
    reply_index_path = tmp_path / "channel_replies.json"
    settings_path.write_text(
        '{"public":{"-2001":true},"allowed":[-2001]}',
        encoding="utf-8",
    )
    reply_index_path.write_text(
        '{"version":1,"entries":[{"chat_id":-2001,"message_id":4001,'
        '"expires_at":9999999999,"reply_message_ids":[5001]}]}',
        encoding="utf-8",
    )

    settings_result = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts" / "validate_state_file.py"),
            str(settings_path),
            "chat_settings.json",
        ],
        text=True,
        capture_output=True,
        timeout=10,
        check=False,
    )
    reply_result = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts" / "validate_state_file.py"),
            str(reply_index_path),
            "channel_replies.json",
        ],
        text=True,
        capture_output=True,
        timeout=10,
        check=False,
    )

    assert settings_result.returncode == 0, settings_result.stderr
    assert reply_result.returncode == 0, reply_result.stderr


@pytest.mark.parametrize(
    ("filename", "payload"),
    [
        ("chat_settings.json", '{"public":{"01":true},"allowed":[]}'),
        ("channel_replies.json", "{}"),
    ],
)
def test_state_file_validator_rejects_json_valid_schema_drift(
    tmp_path, filename, payload
):
    path = tmp_path / filename
    path.write_text(payload, encoding="utf-8")

    result = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts" / "validate_state_file.py"),
            str(path),
            filename,
        ],
        text=True,
        capture_output=True,
        timeout=10,
        check=False,
    )

    assert result.returncode == 1


def test_runtime_entrypoint_forwards_api_arguments():
    env = os.environ.copy()
    env["PATH"] = f"{Path(sys.executable).parent}{os.pathsep}{env.get('PATH', '')}"
    env["PYTHONPATH"] = f"{ROOT / 'src'}{os.pathsep}{env.get('PYTHONPATH', '')}"

    result = subprocess.run(
        ["sh", str(ROOT / "deploy" / "entrypoint.sh"), "api", "--help"],
        cwd=ROOT,
        env=env,
        text=True,
        capture_output=True,
        timeout=10,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert "usage:" in result.stdout.lower()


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


@pytest.mark.parametrize(
    "command", ["refresh-data", "build-db", "verify-db", "shell", "python"]
)
def test_runtime_entrypoint_rejects_data_builder_commands(command: str):
    result = subprocess.run(
        ["sh", str(ROOT / "deploy" / "entrypoint.sh"), command],
        cwd=ROOT,
        text=True,
        capture_output=True,
        timeout=10,
        check=False,
    )

    assert result.returncode == 64
    assert "use the builder image for data commands" in result.stderr


def test_runtime_entrypoint_rejects_retired_bot_command():
    result = subprocess.run(
        ["sh", str(ROOT / "deploy" / "entrypoint.sh"), "bot"],
        cwd=ROOT,
        text=True,
        capture_output=True,
        timeout=10,
        check=False,
    )

    assert result.returncode == 64
    assert "WuwaTerm-Telegram" in result.stderr
    assert "v0.16.0" in result.stderr


def test_env_examples_are_byte_identical():
    assert (ROOT / ".env.example").read_bytes() == (
        ROOT / "deploy" / "env.example"
    ).read_bytes()


def test_env_example_covers_core_api_and_llm_controls():
    text = (ROOT / ".env.example").read_text(encoding="utf-8")
    for name in (
        "WUWATERM_DB_PATH=data/terms.db",
        "WUWATERM_DATA_DIR=data/wutheringdata",
        "WUWATERM_SOURCE_PROFILE=arikatsu",
        "WUWATERM_OPENAI_BASE_URL=",
        "WUWATERM_OPENAI_API_KEY=",
        "WUWATERM_OPENAI_MODEL=",
        "WUWATERM_TRANSLATION_THINKING_ZH_EN=disabled",
        "WUWATERM_TRANSLATION_THINKING_EN_ZH=omit",
        "WUWATERM_API_PORT=8788",
        "WUWATERM_API_STATE_DIR=state-api",
        "WUWATERM_API_LLM_MAX_CONCURRENCY=2",
        "WUWATERM_API_LLM_CALLS_PER_MINUTE=30",
        "WUWATERM_API_LLM_TIMEOUT_SECONDS=45",
        "WUWATERM_API_RATE_LIMIT_PER_MINUTE=30",
        "WUWATERM_API_MAX_BODY_BYTES=65536",
        "WUWATERM_API_REQUEST_TIMEOUT_SECONDS=90",
    ):
        assert name in text, name
    assert "per process" in text
    for retired in (
        "TELEGRAM_BOT_TOKEN=",
        "WUWATERM_CHANNEL_AUTOTRANSLATE=",
        "WUWATERM_SETTINGS_PATH=",
        "WUWATERM_API_WEB_ENABLED=",
        "WUWATERM_API_WEB_EDGE_SECRET=",
    ):
        assert retired not in text


def test_pypinyin_is_build_only_dependency():
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))

    dependencies = pyproject["project"]["dependencies"]
    optional = pyproject["project"]["optional-dependencies"]

    assert not any(item.startswith("pypinyin") for item in dependencies)
    assert "telegram" not in optional
    assert any(item.startswith("pypinyin") for item in optional["build"])
    assert any(item.startswith("pypinyin") for item in optional["dev"])


def test_dockerfile_declares_separate_locked_runtime_and_builder_targets():
    text = (ROOT / "deploy" / "Dockerfile").read_text(encoding="utf-8")

    assert "FROM python-base AS runtime" in text
    assert "FROM python-base AS builder" in text
    assert "uv sync --locked --no-dev --no-editable --extra api --no-cache" in text
    assert "uv sync --locked --no-dev --no-editable --extra build --no-cache" in text
    runtime_section = text.split("FROM python-base AS runtime", 1)[1].split(
        "FROM python-base AS builder", 1
    )[0]
    builder_section = text.split("FROM python-base AS builder", 1)[1]
    assert "--extra build" not in runtime_section
    assert "--extra api" in runtime_section
    assert "--extra telegram" not in runtime_section
    assert 'CMD ["api"]' in runtime_section
    assert "--extra api" not in builder_section
    assert "--extra telegram" not in builder_section
    assert "apt-get install -y --no-install-recommends git ca-certificates" in builder_section
    assert "deploy/entrypoint.sh" in runtime_section
    assert "deploy/builder-entrypoint.sh" in builder_section
    assert "org.opencontainers.image.revision=$SOURCE_COMMIT" in runtime_section


def test_compose_uses_readonly_data_for_runtime_and_writable_data_for_builder():
    text = (ROOT / "deploy" / "docker-compose.yml").read_text(encoding="utf-8")

    assert "\n  wuwaterm:\n" not in text
    assert "container_name: wuwaterm-bot" not in text
    assert "target: runtime" in text
    assert "target: builder" in text
    assert "wuwaterm-runtime:local" in text
    assert "wuwaterm-builder:local" in text
    assert f"{STATE_ROOT}/data:/app/data:ro" in text
    assert f"{STATE_ROOT}/state-api:/app/state-api" in text
    assert "WUWATERM_SOURCE_PROFILE: ${WUWATERM_SOURCE_PROFILE:-arikatsu}" in text
    assert f"{STATE_ROOT}/data:/app/data\n" in text
    builder_section = text.split("  wuwaterm-builder:", 1)[1]
    assert "env_file:" not in builder_section
    assert "${WUWATERM_RUNTIME_IMAGE:-wuwaterm-runtime:local}" in text
    # The builder reference is an expression whose default is the local tag,
    # and the bare default is a SUBSTRING of that expression: asserting the
    # substring alone would keep passing if the expression were dropped again.
    assert "${WUWATERM_BUILDER_IMAGE:-wuwaterm-builder:local}" in builder_section
    # Still profiled, so a bare `build` or `up` cannot start the data-build
    # toolchain by accident.
    assert 'profiles: ["builder"]' in builder_section
    assert "SOURCE_COMMIT: ${SOURCE_COMMIT:-unknown}" in text


def test_compose_builder_image_defaults_to_the_local_tag():
    """The builder reference is overridable; its DEFAULT must not move.

    deploy/vps-update.sh never sets WUWATERM_BUILDER_IMAGE and rebuilds the
    local tag from the verified checkout before every data command, so a
    default that resolved to anything else would silently change the code that
    refreshes, builds and verifies the production database.
    """
    text = (ROOT / "deploy" / "docker-compose.yml").read_text(encoding="utf-8")
    builder_section = text.split("  wuwaterm-builder:", 1)[1]

    image_lines = [
        line.strip()
        for line in builder_section.splitlines()
        if line.strip().startswith("image:")
    ]
    assert image_lines == ["image: ${WUWATERM_BUILDER_IMAGE:-wuwaterm-builder:local}"]

    expression = image_lines[0].split("image:", 1)[1].strip()
    assert expression.startswith("${") and expression.endswith("}")
    variable, separator, default = expression[2:-1].partition(":-")
    assert variable == "WUWATERM_BUILDER_IMAGE"
    assert separator == ":-"
    assert default == "wuwaterm-builder:local"

    # ...and nothing in the repository sets the variable, so the default is
    # what the production updater and a fresh self-hosted install both get.
    for relative in ("deploy/env.example", ".env.example", "deploy/vps-update.sh"):
        assert "WUWATERM_BUILDER_IMAGE" not in (ROOT / relative).read_text(
            encoding="utf-8"
        )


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
        "state",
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


def test_vps_update_stops_replacement_when_old_database_cannot_be_restored(
    deploy_harness,
):
    root, env, old_hash, new_hash = deploy_harness
    env["WUWATERM_FAIL_STEP"] = "pointer"
    env["FAKE_DB_ROLLBACK_CONTENT_FAILURE"] = "1"

    result = _run_vps_update(root, env)

    assert result.returncode == 97
    assert "injected rollback content failure" in result.stderr
    assert "old database content was not restored" in result.stderr
    assert "refusing to restart old runtime without its database" in result.stderr
    assert terms_hash(root) == new_hash
    assert new_hash != old_hash
    assert (root / ".deploy_commit").read_text(encoding="ascii") == f"{OLD_COMMIT}\n"
    lines = _docker_lines(root)
    stop_indices = [i for i, line in enumerate(lines) if "stop wuwaterm" in line]
    new_runtime_up_index = next(
        i for i, line in enumerate(lines)
        if "rollback-" not in line and "up -d --no-build --force-recreate wuwaterm" in line
    )
    assert len(stop_indices) == 2
    assert stop_indices[0] < new_runtime_up_index < stop_indices[1]
    assert not any(
        "rollback-" in line and "up -d --no-build --force-recreate wuwaterm" in line
        for line in lines
    )


def test_vps_update_removes_new_pointer_when_no_previous_pointer_existed(
    deploy_harness,
):
    root, env, old_hash, _new_hash = deploy_harness
    (root / ".deploy_commit").unlink()
    (root / ".deployments" / f"{OLD_COMMIT}.json").unlink()
    env["FAKE_POINTER_DURABILITY_FAILURE"] = "1"

    result = _run_vps_update(root, env)

    assert result.returncode == 96, result.stderr
    assert terms_hash(root) == old_hash
    assert not (root / ".deploy_commit").exists()
    assert (root / "running-image").read_text(encoding="ascii").strip() == OLD_IMAGE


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


def test_vps_update_does_not_start_an_api_that_was_not_running(deploy_harness):
    root, env, _oh, _nh = deploy_harness
    (root / ".deploy_commit").unlink()
    (root / "api-running").write_text("false\n", encoding="ascii")
    env["WUWATERM_FAIL_STEP"] = "smoke"
    assert _run_vps_update(root, env).returncode == 97
    lines = _docker_lines(root)
    assert not _rollback_ups(root)
    assert [line for line in lines if "create --no-build --force-recreate --pull never wuwaterm-api" in line and "rollback-api-" in line]


def test_vps_update_stops_api_surface_before_restoring_the_database(deploy_harness):
    root, env, _oh, _nh = deploy_harness
    env["WUWATERM_FAIL_STEP"] = "smoke"
    assert _run_vps_update(root, env).returncode == 97
    actions = _actions(root)
    restore_at = next(i for i, line in enumerate(actions) if "full_update.py restore-db" in line)
    stops = [i for i, line in enumerate(actions[:restore_at]) if "stop wuwaterm-api" in line]
    assert len(stops) == 2 and not [line for line in actions[stops[-1] : restore_at] if "up -d" in line]


def test_vps_update_refuses_to_deploy_over_a_store_at_the_old_path(deploy_harness):
    root, env, old_hash, _nh = deploy_harness
    for folder in (root / "state" / "api", root / "state-api"):
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "devices.db").write_bytes(b"SQLite format 3\x00")
    result = _run_vps_update(root, env)
    assert result.returncode == 1 and "state/api/devices.db" in result.stderr and "state-api/devices.db" in result.stderr
    assert terms_hash(root) == old_hash and not (root / "docker.log").exists()


def test_vps_update_restores_an_api_only_host(deploy_harness):
    root, env, _oh, _nh = deploy_harness
    env.update({"FAKE_NO_BOT_CONTAINER": "1", "WUWATERM_FAIL_STEP": "smoke"})
    assert _run_vps_update(root, env).returncode == 97
    ups = _rollback_ups(root)
    assert ups and all(line.endswith("wuwaterm-api") and "rollback-api-" in line for line in ups)


@pytest.mark.parametrize("style", ["upper", "lower"])
def test_vps_update_reads_an_absent_legacy_bot_in_any_case(deploy_harness, style):
    root, env, _oh, _nh = deploy_harness
    env.update({"FAKE_NO_BOT_CONTAINER": "1", "FAKE_ABSENT_OBJECT_STYLE": style})
    result = _run_vps_update(root, env)
    assert result.returncode == 0 and "running state could not be confirmed" not in result.stderr
    assert (root / ".deploy_commit").read_text(encoding="ascii") == f"{NEW_COMMIT}\n"


def test_vps_update_refuses_when_the_legacy_bot_inspect_stays_unreadable(deploy_harness):
    root, env, old_hash, _nh = deploy_harness
    env["FAKE_BOT_INSPECT_ERROR"] = "permission"
    result = _run_vps_update(root, env)
    assert result.returncode == 1 and "wuwaterm-bot running state could not be confirmed" in result.stderr
    assert terms_hash(root) == old_hash and (root / ".deploy_commit").read_text(encoding="ascii") == f"{OLD_COMMIT}\n"
    assert not [c for c in _docker_commands(root) if " build " in c or " stop " in c or " up -d " in c or " create " in c or c.startswith("rm ")]


def test_vps_update_reads_a_lowercase_absence_when_certifying(deploy_harness):
    root, env, _oh, _nh = deploy_harness
    env["FAKE_API_VANISHED_AFTER_START"] = "1"
    result = _run_vps_update(root, env)
    assert result.returncode == 1 and "refusing to certify: wuwaterm-api is absent" in result.stderr and "state could not be read" not in result.stderr


def test_vps_update_does_not_touch_stopped_legacy_bot_on_rollback(deploy_harness):
    root, env, _oh, _nh = deploy_harness
    (root / "bot-running").write_text("false\n", encoding="ascii")
    env["WUWATERM_FAIL_STEP"] = "smoke"
    result = _run_vps_update(root, env)
    assert result.returncode == 97 and "docker rm wuwaterm-bot" in result.stderr
    ups = _rollback_ups(root)
    assert ups and all(line.endswith("wuwaterm-api") for line in ups)
    assert not any(cmd.endswith(" wuwaterm") for cmd in _docker_commands(root))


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


def test_vps_update_upgrades_api_and_leaves_stopped_legacy_bot_untouched(deploy_harness):
    root, env, _oh, _nh = deploy_harness
    result = _run_vps_update(root, env)
    assert result.returncode == 0 and "docker rm wuwaterm-bot" in result.stderr
    commands = _docker_commands(root)
    assert any("build wuwaterm-api" in c for c in commands) and not any(c.endswith(" wuwaterm") for c in commands)
    assert [line for line in commands if "stop wuwaterm-api" in line]
    assert [c.rsplit(" ", 1)[-1] for c in commands if "up -d" in c] == ["wuwaterm-api"]
    assert any("exec -T wuwaterm-api" in c for c in commands)
    assert "deployment api surface: running" in result.stdout
    assert "deployment legacy bot: stopped" in result.stdout
    assert (root / "bot-image").read_text(encoding="ascii").strip() == OLD_IMAGE
    assert (root / "bot-running").read_text(encoding="ascii").strip() == "false"


def test_api_state_directory_is_not_inside_the_bot_state_tree():
    """API credential store mounts state-api/, never legacy state/."""
    compose = (ROOT / "deploy" / "docker-compose.yml").read_text(encoding="utf-8")
    env_example = (ROOT / ".env.example").read_text(encoding="utf-8")
    ignored = (ROOT / ".gitignore").read_text(encoding="utf-8")

    assert "\n  wuwaterm:\n" not in compose
    api_section = compose.split("  wuwaterm-api:", 1)[1].split("  wuwaterm-builder:", 1)[0]
    assert f"{STATE_ROOT}/state-api:/app/state-api" in api_section
    assert ":/app/state" + chr(10) not in api_section
    assert "WUWATERM_API_STATE_DIR=state-api" in env_example
    assert "state-api/" in ignored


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


@pytest.mark.parametrize("with_standalone", [False, True])
def test_vps_update_refuses_running_legacy_bot_in_preflight(deploy_harness, with_standalone):
    """Any running legacy wuwaterm-bot fails closed with migration guidance."""
    root, env, old_hash, _new_hash = deploy_harness
    (root / "bot-running").write_text("true\n", encoding="ascii")
    if with_standalone:
        (root / "telegram-running").write_text("true\n", encoding="ascii")
        (root / "telegram-present").write_text("1\n", encoding="ascii")

    result = _run_vps_update(root, env)

    assert result.returncode == 1
    assert "legacy wuwaterm-bot container is running" in result.stderr
    assert "WuwaTerm-Telegram" in result.stderr
    assert terms_hash(root) == old_hash
    assert (root / ".deploy_commit").read_text(encoding="ascii") == f"{OLD_COMMIT}\n"
    commands = _docker_commands(root)
    assert not [
        command
        for command in commands
        if " build " in command
        or " stop " in command
        or " up -d " in command
        or " create " in command
        or command.startswith("rm ")
    ], commands
    assert not (root / ".deployments" / ".full-transaction.json").exists()


def test_vps_update_first_install_starts_only_api(deploy_harness):
    """With no recorded pointer, first deployment starts wuwaterm-api only."""
    root, env, _old_hash, _new_hash = deploy_harness
    (root / ".deploy_commit").unlink()
    env["FAKE_NO_BOT_CONTAINER"] = "1"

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
    (root / "bot-running").write_text("false\n", encoding="ascii")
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
        "WUWATERM_API_KNOWLEDGE_DB_PATH=/app/data/knowledge.db\n",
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


