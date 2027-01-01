"""Real Docker acceptance tests for runtime-only dual-DB binding and recovery.

Runs against the already-built ``wuwaterm-runtime:ci`` image (or the tag named
by ``WUWATERM_RUNTIME_CI_IMAGE``) using a temporary directory, temporary bare
Git remote, and synthetic ``terms.db`` + companion ``knowledge.db``.

Skipped by default on developer hosts; enabled in CI ``deploy-boundary`` via
``WUWATERM_RUNTIME_DUAL_DB_DOCKER_TEST=1``.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import NoReturn

try:
    import pytest
except ImportError:  # pragma: no cover - standalone system python3 CI path
    pytest = None  # type: ignore[assignment]

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from scripts.deployment_manifest import (  # noqa: E402
    build_manifest,
    publish_commit_pointer,
    verify_manifest,
    write_manifest,
)
from wuwaterm.constants import CATEGORY_ORDER, get_source_profile  # noqa: E402
from wuwaterm.data_source import SourceProvenance  # noqa: E402
from wuwaterm.db import SCHEMA, SCHEMA_VERSION  # noqa: E402
from wuwaterm.knowledge_builder import build_knowledge_database  # noqa: E402
from wuwaterm.knowledge_db import compute_terms_db_revision  # noqa: E402
from wuwaterm.normalize import normalize_text  # noqa: E402


CONTAINER_NAME = "wuwaterm-api"
TEST_RUN_LABEL = "org.wuwaterm.test.runtime-dual-db-run"

if pytest is not None:
    pytestmark = pytest.mark.skipif(
        os.environ.get("WUWATERM_RUNTIME_DUAL_DB_DOCKER_TEST") != "1",
        reason="real Docker runtime-only dual-DB test requires WUWATERM_RUNTIME_DUAL_DB_DOCKER_TEST=1",
    )


def _fail(message: str) -> NoReturn:
    if pytest is not None:
        pytest.fail(message)
    raise AssertionError(message)


def _source_provenance() -> SourceProvenance:
    profile = get_source_profile("arikatsu")
    return SourceProvenance(
        profile=profile.name,
        repo_url=profile.repo_url,
        commit=profile.pinned_commit,
        game_version=profile.expected_game_version or "",
        resource_version=profile.expected_resource_version or "",
        changelist=profile.expected_changelist or "",
    )


def _create_synthetic_terms_db(path: Path, suffix: str) -> SourceProvenance:
    """Create a schema- and provenance-valid ``terms.db`` using only stdlib SQLite."""
    provenance = _source_provenance()
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        path.unlink()
    conn = sqlite3.connect(path)
    try:
        conn.executescript(SCHEMA)
        metadata = {
            "schema_version": SCHEMA_VERSION,
            "source_profile": provenance.profile,
            "source_repo_url": provenance.repo_url,
            "source_commit": provenance.commit,
            "source_game_version": provenance.game_version,
            "source_resource_version": provenance.resource_version,
            "source_changelist": provenance.changelist,
            "wutheringdata_commit": provenance.commit,
        }
        conn.executemany(
            "INSERT INTO metadata(key, value) VALUES (?, ?)",
            sorted(metadata.items()),
        )
        categories = (
            "core_term",
            "resonator",
            "weapon",
            "echo",
            "item",
            "skill",
            "sonata_effect",
            "location",
        )
        for index, category in enumerate(categories, start=1):
            zh = "椿" if category == "resonator" else f"测试{index}{suffix}"
            en = "Camellya" if category == "resonator" else f"Test {index} {suffix}"
            pinyin = "chun" if category == "resonator" else f"ceshi{index}{suffix}"
            abbrev = "c" if category == "resonator" else f"cs{index}"
            conn.execute(
                """
                INSERT INTO terms(
                    category, source_file, source_id, text_key,
                    zh, en, zh_norm, en_norm, pinyin, pinyin_abbrev, priority
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    category,
                    f"{category}.json",
                    f"{index}-{suffix}",
                    f"{category}_{index}_{suffix}",
                    zh,
                    en,
                    normalize_text(zh),
                    normalize_text(en),
                    pinyin,
                    abbrev,
                    CATEGORY_ORDER[category],
                ),
            )
        conn.commit()
        conn.execute("VACUUM")
    finally:
        conn.close()
    return provenance


def _build_synthetic_wutheringdata(root: Path) -> Path:
    """Create minimal WutheringData inputs for ``build_knowledge_database`` (stdlib-only)."""
    role_dir = root / "BinData" / "role"
    zh_dir = root / "TextMap" / "zh-Hans"
    en_dir = root / "TextMap" / "en"
    role_dir.mkdir(parents=True, exist_ok=True)
    zh_dir.mkdir(parents=True, exist_ok=True)
    en_dir.mkdir(parents=True, exist_ok=True)

    (role_dir / "roleinfo.json").write_text(
        json.dumps(
            [
                {
                    "Id": 1603,
                    "Name": "RoleInfo_1603_Name",
                    "NickName": "RoleInfo_1603_NickName",
                    "Introduction": "",
                    "Tag": [],
                    "ElementId": 0,
                    "PartyId": 0,
                    "InitWeaponItemId": 0,
                }
            ]
        ),
        encoding="utf-8",
    )
    (zh_dir / "MultiText.json").write_text(
        json.dumps(
            {
                "RoleInfo_1603_Name": "椿",
                "RoleInfo_1603_NickName": "黑海岸执花",
            }
        ),
        encoding="utf-8",
    )
    (en_dir / "MultiText.json").write_text(
        json.dumps(
            {
                "RoleInfo_1603_Name": "Camellya",
                "RoleInfo_1603_NickName": "Bloom Bearer",
            }
        ),
        encoding="utf-8",
    )
    return root


def _free_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _clean_git_env(base: dict[str, str] | None = None) -> dict[str, str]:
    env = {
        k: v
        for k, v in (base or os.environ).items()
        if not k.startswith(("GIT_", "PYTHON"))
    }
    env.update(
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_TERMINAL_PROMPT="0",
        GIT_AUTHOR_NAME="CI Fixture",
        GIT_AUTHOR_EMAIL="ci-fixture@example.invalid",
        GIT_COMMITTER_NAME="CI Fixture",
        GIT_COMMITTER_EMAIL="ci-fixture@example.invalid",
    )
    return env


def _run(
    cmd: list[str],
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    timeout: float = 120.0,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        cwd=cwd,
        env=env,
        text=True,
        capture_output=True,
        timeout=timeout,
        check=False,
    )


def _checked(
    cmd: list[str],
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    timeout: float = 120.0,
) -> str:
    res = _run(cmd, cwd=cwd, env=env, timeout=timeout)
    assert res.returncode == 0, f"cmd failed: {cmd}\nstdout:\n{res.stdout}\nstderr:\n{res.stderr}"
    return res.stdout.strip()


def _wait_readyz(port: int, *, timeout: float = 45.0) -> None:
    deadline = time.monotonic() + timeout
    url = f"http://127.0.0.1:{port}/readyz"
    last_error: object = None
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=3.0) as resp:
                if resp.status == 200:
                    return
                last_error = f"HTTP {resp.status}"
        except (OSError, urllib.error.URLError) as exc:
            last_error = exc
        time.sleep(0.25)
    _fail(f"wuwaterm-api did not become ready at {url}: {last_error}")


def _file_identity(path: Path) -> tuple[str, int, int, int, int]:
    st = path.stat()
    return (
        hashlib.sha256(path.read_bytes()).hexdigest(),
        st.st_ino,
        st.st_size,
        st.st_mtime_ns,
        st.st_ctime_ns,
    )


def _inspect_container(name: str) -> dict[str, object]:
    raw = _checked(["docker", "inspect", name])
    payload = json.loads(raw)
    assert isinstance(payload, list) and len(payload) == 1
    return payload[0]


def _refuse_if_host_container_present() -> None:
    """Abort without touching Docker if a pre-existing ``wuwaterm-api`` container exists.

    ``deploy/docker-compose.yml`` pins ``container_name: wuwaterm-api``; this
    test must never overwrite or delete an existing host container.
    """
    probe = _run(["docker", "inspect", "--format", "{{.Id}}", CONTAINER_NAME])
    if probe.returncode == 0:
        _fail(
            f"refusing to run real Docker acceptance test: container {CONTAINER_NAME!r} "
            "already exists on this host (would conflict with deploy/docker-compose.yml "
            "container_name); stop/remove it manually or run on an isolated Docker host"
        )
    if "no such" not in probe.stderr.lower():
        _fail(f"cannot verify absence of host {CONTAINER_NAME!r}: {probe.stderr}")


def _setup_dual_db_fixture(tmp_path: Path) -> dict[str, object]:
    _refuse_if_host_container_present()
    base_image = os.environ.get("WUWATERM_RUNTIME_CI_IMAGE", "wuwaterm-runtime:ci")
    _checked(["docker", "image", "inspect", "--format", "{{.Id}}", base_image])
    run_id = uuid.uuid4().hex
    compose_project = f"wuwaterm-dual-db-{run_id[:12]}"

    git_env = _clean_git_env()
    remote = tmp_path / "origin.git"
    _checked(["git", "init", "--bare", "-b", "main", str(remote)], env=git_env)

    deploy_root = tmp_path / "deploy"
    deploy_root.mkdir()
    _checked(["git", "init", "-b", "main", str(deploy_root)], env=git_env)
    _checked(["git", "-C", str(deploy_root), "remote", "add", "origin", str(remote)], env=git_env)

    (deploy_root / "deploy").mkdir()
    for rel in (
        "deploy/vps-update.sh",
        "deploy/docker-compose.yml",
        "deploy/backup-retention.sh",
    ):
        shutil.copy2(ROOT / rel, deploy_root / rel)

    # Derive directly from the already-built deploy-boundary runtime image so
    # real `docker compose build wuwaterm-api` runs offline in < 1s with exact
    # SOURCE_COMMIT revision labels, `target: runtime`, and our unique run label.
    (deploy_root / "deploy" / "Dockerfile").write_text(
        f"FROM {base_image} AS runtime\n"
        "ARG SOURCE_COMMIT=unknown\n"
        "LABEL org.opencontainers.image.revision=$SOURCE_COMMIT\n"
        f"LABEL {TEST_RUN_LABEL}={run_id}\n",
        encoding="utf-8",
    )

    shutil.copytree(
        ROOT / "scripts",
        deploy_root / "scripts",
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    shutil.copytree(
        ROOT / "src",
        deploy_root / "src",
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    (deploy_root / ".gitignore").write_text(
        ".env\n.deployments/\n.deploy_commit\ndata/\nstate/\nstate-api/\n",
        encoding="utf-8",
    )
    (deploy_root / "release-marker.txt").write_text("release-1\n", encoding="utf-8")

    _checked(["git", "-C", str(deploy_root), "add", "--all"], env=git_env)
    _checked(["git", "-C", str(deploy_root), "commit", "-m", "old release"], env=git_env)
    old_commit = _checked(["git", "-C", str(deploy_root), "rev-parse", "HEAD"], env=git_env)
    _checked(["git", "-C", str(deploy_root), "push", "-u", "origin", "main"], env=git_env)

    # Create runtime state and synthetic dual DBs (terms.db + matching knowledge.db).
    (deploy_root / "data").mkdir()
    (deploy_root / "state").mkdir(mode=0o700)
    (deploy_root / "state-api").mkdir(mode=0o700)
    (deploy_root / ".deployments").mkdir()

    terms_db = deploy_root / "data" / "terms.db"
    provenance = _create_synthetic_terms_db(terms_db, "docker-dual")
    synth_data = _build_synthetic_wutheringdata(tmp_path / "synth-wutheringdata")
    kb_db = deploy_root / "data" / "knowledge.db"
    build_knowledge_database(
        synth_data,
        kb_db,
        terms_db_path=terms_db,
        source_provenance=provenance,
    )
    terms_rev = compute_terms_db_revision(terms_db, immutable=True)
    kb_sha = hashlib.sha256(kb_db.read_bytes()).hexdigest()

    port = _free_loopback_port()
    env_file = deploy_root / ".env"
    env_file.write_text(
        f"WUWATERM_API_PORT={port}\n"
        "WUWATERM_API_KNOWLEDGE_DB_PATH=/app/data/knowledge.db\n",
        encoding="utf-8",
    )
    env_file.chmod(0o600)

    old_ref = f"wuwaterm-runtime:{old_commit}"
    compose_env = {
        **git_env,
        "COMPOSE_PROJECT_NAME": compose_project,
        "WUWATERM_STATE_ROOT": str(deploy_root),
        "WUWATERM_API_PORT": str(port),
        "SOURCE_COMMIT": old_commit,
        "WUWATERM_RUNTIME_IMAGE": old_ref,
    }
    try:
        _checked(
            ["docker", "compose", "-f", "deploy/docker-compose.yml", "build", "wuwaterm-api"],
            cwd=deploy_root,
            env=compose_env,
        )
        old_image_id = _checked(["docker", "image", "inspect", "--format", "{{.Id}}", old_ref])
        _checked(
            [
                "docker",
                "compose",
                "-f",
                "deploy/docker-compose.yml",
                "up",
                "-d",
                "--no-build",
                "--force-recreate",
                "wuwaterm-api",
            ],
            cwd=deploy_root,
            env=compose_env,
        )
        _wait_readyz(port)
        # Exercise the actual Compose command and container environment on
        # the assigned port without waiting for the daemon's next interval.
        probe = json.loads(_checked([
            "docker", "inspect", "--format", "{{json .Config.Healthcheck.Test}}", "wuwaterm-api",
        ]))
        assert probe[0] == "CMD"
        _checked(["docker", "exec", "wuwaterm-api", *probe[1:]])
    except BaseException:
        _cleanup_docker_artifacts(run_id, old_commit, "")
        raise

    old_manifest = build_manifest(
        source_commit=old_commit,
        image_ref=old_ref,
        image_id=old_image_id,
        image_digest=old_image_id,
        image_revision=old_commit,
        db_path=terms_db,
        db_display_path="data/terms.db",
        backup_path="docker-fixture",
        deployment_utc="2026-12-01T00:00:00Z",
        immutable=True,
        kb_path=kb_db,
        kb_display_path="data/knowledge.db",
        kb_backup_path="docker-fixture-kb",
    )
    write_manifest(deploy_root / ".deployments" / f"{old_commit}.json", old_manifest)
    publish_commit_pointer(deploy_root / ".deploy_commit", old_commit)

    # Advance to NEW_COMMIT and push to origin/main.
    (deploy_root / "release-marker.txt").write_text("release-2\n", encoding="utf-8")
    _checked(["git", "-C", str(deploy_root), "add", "release-marker.txt"], env=git_env)
    _checked(["git", "-C", str(deploy_root), "commit", "-m", "new release"], env=git_env)
    new_commit = _checked(["git", "-C", str(deploy_root), "rev-parse", "HEAD"], env=git_env)
    _checked(["git", "-C", str(deploy_root), "push", "origin", "main"], env=git_env)

    run_env = {
        **git_env,
        "COMPOSE_PROJECT_NAME": compose_project,
        "WUWATERM_DEPLOY_ROOT": str(deploy_root),
        "WUWATERM_STATE_ROOT": str(deploy_root),
        "WUWATERM_API_PORT": str(port),
        "WUWATERM_DEPLOY_PYTHON": sys.executable,
    }
    return {
        "run_id": run_id,
        "deploy_root": deploy_root,
        "run_env": run_env,
        "port": port,
        "old_commit": old_commit,
        "new_commit": new_commit,
        "old_image_id": old_image_id,
        "terms_db": terms_db,
        "kb_db": kb_db,
        "terms_rev": terms_rev,
        "kb_sha": kb_sha,
    }


def _cleanup_docker_artifacts(run_id: str, old_commit: str, new_commit: str) -> None:
    """Remove only containers and image tags proven to carry this run's unique label."""
    listing = _run(
        ["docker", "ps", "-aq", "--no-trunc", "--filter", f"label={TEST_RUN_LABEL}={run_id}"]
    )
    for container_id in listing.stdout.split():
        inspected = _run(
            [
                "docker",
                "inspect",
                "--format",
                '{{.Id}}|{{index .Config.Labels "' + TEST_RUN_LABEL + '"}}|{{.State.Running}}',
                container_id,
            ]
        )
        if inspected.returncode != 0:
            continue
        parts = inspected.stdout.strip().split("|")
        if len(parts) != 3 or parts[0] != container_id or parts[1] != run_id:
            continue
        if parts[2] == "true":
            _run(["docker", "stop", container_id])
        _run(["docker", "rm", container_id])

    tags_res = _run(["docker", "images", "--format", "{{.Repository}}:{{.Tag}}", "wuwaterm-runtime"])
    for tag in tags_res.stdout.splitlines():
        tag = tag.strip()
        if not tag or tag == "wuwaterm-runtime:ci":
            continue
        matches_commit = (
            (old_commit and tag == f"wuwaterm-runtime:{old_commit}")
            or (new_commit and tag == f"wuwaterm-runtime:{new_commit}")
            or (new_commit and tag.startswith(f"wuwaterm-runtime:rollback-runtime-{new_commit[:12]}-"))
        )
        if not matches_commit:
            continue
        label_check = _run(
            [
                "docker",
                "image",
                "inspect",
                "--format",
                '{{index .Config.Labels "' + TEST_RUN_LABEL + '"}}',
                tag,
            ]
        )
        if label_check.returncode == 0 and label_check.stdout.strip() == run_id:
            _run(["docker", "rmi", tag])


def _assert_post_restart_readback(
    *,
    deploy_root: Path,
    port: int,
    expected_commit: str,
    expected_image_id: str,
    terms_before: tuple[str, int, int, int, int],
    kb_before: tuple[str, int, int, int, int],
    expected_kb_sha: str,
    expected_terms_rev: str,
) -> None:
    # Restart the container to prove state and config hold across restart.
    _checked(["docker", "restart", CONTAINER_NAME])
    _wait_readyz(port)

    assert (deploy_root / ".deploy_commit").read_text(encoding="ascii") == f"{expected_commit}\n"
    terms_db = deploy_root / "data" / "terms.db"
    kb_db = deploy_root / "data" / "knowledge.db"
    assert _file_identity(terms_db) == terms_before
    assert _file_identity(kb_db) == kb_before
    for path in (terms_db, kb_db):
        for suffix in ("-wal", "-shm", "-journal"):
            assert not path.with_name(path.name + suffix).exists()

    manifest_path = deploy_root / ".deployments" / f"{expected_commit}.json"
    manifest = verify_manifest(
        manifest_path,
        source_commit=expected_commit,
        image_id=expected_image_id,
        image_digest=None,
        db_path=terms_db,
        immutable=True,
        kb_path=kb_db,
    )
    assert manifest["knowledge_database"]["path"] == "data/knowledge.db"
    assert manifest["knowledge_database"]["sha256"] == expected_kb_sha
    assert manifest["knowledge_database"]["terms_db_revision"] == expected_terms_rev

    info = _inspect_container(CONTAINER_NAME)
    assert info["State"]["Running"] is True
    assert info["Image"] == expected_image_id
    mounts = info["Mounts"]
    data_mounts = [m for m in mounts if m.get("Destination") == "/app/data"]
    assert len(data_mounts) == 1
    assert data_mounts[0]["RW"] is False
    assert data_mounts[0]["Source"] == str((deploy_root / "data").resolve())
    env_list = info["Config"]["Env"]
    assert "WUWATERM_API_KNOWLEDGE_DB_PATH=/app/data/knowledge.db" in env_list


def test_docker_runtime_only_dual_db_upgrade_preserves_kb_binding_across_restart(tmp_path: Path):
    ctx = _setup_dual_db_fixture(tmp_path)
    deploy_root: Path = ctx["deploy_root"]  # type: ignore[assignment]
    run_env: dict[str, str] = ctx["run_env"]  # type: ignore[assignment]
    old_commit: str = ctx["old_commit"]  # type: ignore[assignment]
    new_commit: str = ctx["new_commit"]  # type: ignore[assignment]
    terms_before = _file_identity(ctx["terms_db"])  # type: ignore[arg-type]
    kb_before = _file_identity(ctx["kb_db"])  # type: ignore[arg-type]

    try:
        res = _run(
            ["sh", str(deploy_root / "deploy" / "vps-update.sh"), "--runtime-only"],
            cwd=deploy_root,
            env=run_env,
            timeout=180.0,
        )
        assert res.returncode == 0, f"stdout:\n{res.stdout}\nstderr:\n{res.stderr}"

        new_image_id = _checked(
            ["docker", "image", "inspect", "--format", "{{.Id}}", f"wuwaterm-runtime:{new_commit}"]
        )
        journal = json.loads(
            (deploy_root / ".deployments" / ".runtime-transaction.json").read_text(encoding="ascii")
        )
        assert journal["schema_version"] == 1
        assert journal["status"] == "committed"
        assert journal["knowledge_db"]["path"] == "data/knowledge.db"
        assert journal["knowledge_db"]["sha256"] == ctx["kb_sha"]
        assert journal["knowledge_db"]["terms_db_revision"] == ctx["terms_rev"]
        assert journal["knowledge_db"]["active"] is True

        _assert_post_restart_readback(
            deploy_root=deploy_root,
            port=ctx["port"],  # type: ignore[arg-type]
            expected_commit=new_commit,
            expected_image_id=new_image_id,
            terms_before=terms_before,
            kb_before=kb_before,
            expected_kb_sha=ctx["kb_sha"],  # type: ignore[arg-type]
            expected_terms_rev=ctx["terms_rev"],  # type: ignore[arg-type]
        )
    finally:
        _cleanup_docker_artifacts(ctx["run_id"], old_commit, new_commit)  # type: ignore[arg-type]


def test_docker_runtime_only_dual_db_health_interruption_recovers_across_restart(tmp_path: Path):
    ctx = _setup_dual_db_fixture(tmp_path)
    deploy_root: Path = ctx["deploy_root"]  # type: ignore[assignment]
    run_env: dict[str, str] = dict(ctx["run_env"])  # type: ignore[arg-type]
    old_commit: str = ctx["old_commit"]  # type: ignore[assignment]
    new_commit: str = ctx["new_commit"]  # type: ignore[assignment]
    old_image_id: str = ctx["old_image_id"]  # type: ignore[assignment]
    terms_before = _file_identity(ctx["terms_db"])  # type: ignore[arg-type]
    kb_before = _file_identity(ctx["kb_db"])  # type: ignore[arg-type]

    real_docker = shutil.which("docker")
    assert real_docker is not None
    shim_dir = tmp_path / "docker-shim"
    shim_dir.mkdir()
    barrier_ready = tmp_path / "health-barrier-ready"
    barrier_release = tmp_path / "health-barrier-release"
    shim = shim_dir / "docker"
    shim.write_text(
        "#!/bin/sh\n"
        "set -eu\n"
        'if [ "${1:-}" = compose ]; then\n'
        '  case "$*" in\n'
        '    *" exec -T "*wuwaterm-api*)\n'
        f'      if grep -q \'"phase": "health"\' "{deploy_root}/.deployments/.runtime-transaction.json" 2>/dev/null; then\n'
        f'        printf ready > "{barrier_ready}"\n'
        f'        while [ ! -e "{barrier_release}" ]; do sleep 0.05; done\n'
        "        exit 137\n"
        "      fi\n"
        "      ;;\n"
        "  esac\n"
        "fi\n"
        f'exec "{real_docker}" "$@"\n',
        encoding="utf-8",
    )
    shim.chmod(0o755)

    interrupted_env = {**run_env, "PATH": f"{shim_dir}:{run_env['PATH']}"}
    proc = None
    try:
        proc = subprocess.Popen(
            ["sh", str(deploy_root / "deploy" / "vps-update.sh"), "--runtime-only"],
            cwd=deploy_root,
            env=interrupted_env,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
        deadline = time.monotonic() + 90.0
        while not barrier_ready.exists():
            if proc.poll() is not None:
                out, err = proc.communicate()
                _fail(f"runtime-only exited before health barrier:\n{out}\n{err}")
            if time.monotonic() >= deadline:
                _fail("timed out waiting for real Docker health barrier")
            time.sleep(0.05)

        os.killpg(proc.pid, signal.SIGKILL)
        proc.wait(timeout=15.0)
        proc = None
        # Release the orphaned shim child so it drops inherited FD 9 lock.
        barrier_release.write_text("release\n", encoding="ascii")

        journal_path = deploy_root / ".deployments" / ".runtime-transaction.json"
        journal = json.loads(journal_path.read_text(encoding="ascii"))
        assert journal["phase"] == "health"
        assert journal["status"] in ("active", "unresolved")
        assert journal["knowledge_db"]["active"] is True

        # Recover using raw real Docker (no shim in PATH), waiting briefly for
        # the released shim child to finish exiting and release FD 9.
        rec_deadline = time.monotonic() + 30.0
        while True:
            rec = _run(
                ["sh", str(deploy_root / "deploy" / "vps-update.sh"), "--recover-runtime"],
                cwd=deploy_root,
                env=run_env,
                timeout=180.0,
            )
            if rec.returncode != 75:
                break
            if time.monotonic() >= rec_deadline:
                _fail("orphaned shim child did not release deployment lock")
            time.sleep(0.1)
        assert rec.returncode == 0, f"stdout:\n{rec.stdout}\nstderr:\n{rec.stderr}"

        recovered_journal = json.loads(journal_path.read_text(encoding="ascii"))
        assert recovered_journal["status"] == "rolled_back"
        assert recovered_journal["phase"] == "recovered"

        _assert_post_restart_readback(
            deploy_root=deploy_root,
            port=ctx["port"],  # type: ignore[arg-type]
            expected_commit=old_commit,
            expected_image_id=old_image_id,
            terms_before=terms_before,
            kb_before=kb_before,
            expected_kb_sha=ctx["kb_sha"],  # type: ignore[arg-type]
            expected_terms_rev=ctx["terms_rev"],  # type: ignore[arg-type]
        )
    finally:
        barrier_release.write_text("release\n", encoding="ascii")
        if proc is not None and proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.wait(timeout=10.0)
        _cleanup_docker_artifacts(ctx["run_id"], old_commit, new_commit)  # type: ignore[arg-type]


_STANDALONE_TESTS = (
    test_docker_runtime_only_dual_db_upgrade_preserves_kb_binding_across_restart,
    test_docker_runtime_only_dual_db_health_interruption_recovers_across_restart,
)


def run_standalone(*, report_path: str | None = None) -> dict[str, object]:
    """Run all real-Docker dual-DB acceptance cases using only stdlib + repo code."""
    if os.environ.get("WUWATERM_RUNTIME_DUAL_DB_DOCKER_TEST") != "1":
        raise SystemExit(
            "WUWATERM_RUNTIME_DUAL_DB_DOCKER_TEST=1 is required to run real Docker acceptance tests"
        )
    results: list[dict[str, object]] = []
    failures = 0
    for test_fn in _STANDALONE_TESTS:
        started = time.monotonic()
        with tempfile.TemporaryDirectory(prefix="wuwaterm-dual-db-") as tmp_dir:
            try:
                test_fn(Path(tmp_dir))
                results.append(
                    {
                        "name": test_fn.__name__,
                        "status": "passed",
                        "duration_s": round(time.monotonic() - started, 3),
                    }
                )
            except BaseException as exc:
                failures += 1
                results.append(
                    {
                        "name": test_fn.__name__,
                        "status": "failed",
                        "duration_s": round(time.monotonic() - started, 3),
                        "error": f"{type(exc).__name__}: {exc}",
                    }
                )
    report: dict[str, object] = {
        "tests": len(_STANDALONE_TESTS),
        "passed": len(_STANDALONE_TESTS) - failures,
        "skipped": 0,
        "failures": failures,
        "results": results,
    }
    if report_path:
        Path(report_path).write_text(
            json.dumps(report, ensure_ascii=True, sort_keys=True, indent=2) + "\n",
            encoding="utf-8",
        )
    return report


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    report_path = args[0] if args else None
    report = run_standalone(report_path=report_path)
    print(json.dumps(report, ensure_ascii=True, sort_keys=True))
    if (
        report["tests"] != len(_STANDALONE_TESTS)
        or report["passed"] != len(_STANDALONE_TESTS)
        or report["skipped"] != 0
        or report["failures"] != 0
    ):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
