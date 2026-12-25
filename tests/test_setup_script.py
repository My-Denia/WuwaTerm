"""Behaviour of the one-command installer, with Docker and curl stubbed."""

from __future__ import annotations

import json
import os
import pty
import re
import pathlib
import select
import shutil
import stat
import subprocess
import time

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]

DOCKER_STUB = """#!/bin/sh
printf '%s\\n' "docker $*" >> "$STUB_DOCKER_LOG"
case "$*" in
  "compose version") exit 0 ;;
  *"device list"*) printf '%s\\n' "${STUB_DEVICES:-no devices}" ;;
  *"device issue"*)
    cat >/dev/null
    dev_name=fixture
    prev=
    for arg in "$@"; do
      if [ "$prev" = "--name" ]; then dev_name=$arg; break; fi
      prev=$arg
    done
    printf 'device_id: dev-%s\\n' "$dev_name"
    printf 'device_name: %s\\n' "$dev_name"
    printf 'scopes: translate,meta\\n'
    printf 'created_at: 2026-01-01T00:00:00Z\\n' ;;
  *"build-db"*)
    if [ "${STUB_TERMS_BUILD_FAIL:-0}" = 1 ]; then
      printf 'Error: simulated build-db failure\\n' >&2
      exit 1
    fi
    if [ "${STUB_TERMS_BUILD_SYMLINK:-0}" = 1 ]; then
      ln -sf /etc/passwd "$STUB_ROOT/data/terms.candidate.db"
    elif [ "${STUB_TERMS_BUILD_DIR:-0}" = 1 ]; then
      mkdir -p "$STUB_ROOT/data/terms.candidate.db"
    else
      printf '%s\\n' "${STUB_TERMS_BUILD_CONTENT:-built-terms}" > "$STUB_ROOT/data/terms.candidate.db"
    fi
    if [ "${STUB_TERMS_BUILD_WRITE_CANDIDATE_SIDECARS:-0}" = 1 ]; then
      printf 'cand-wal\\n' > "$STUB_ROOT/data/terms.candidate.db-wal"
      printf 'cand-shm\\n' > "$STUB_ROOT/data/terms.candidate.db-shm"
      printf 'cand-journal\\n' > "$STUB_ROOT/data/terms.candidate.db-journal"
    fi
    if [ -n "${STUB_TERMS_DROP_DEST_SIDECAR:-}" ]; then
      if [ "${STUB_TERMS_DROP_DEST_SIDECAR_DANGLING:-0}" = 1 ]; then
        ln -sf "$STUB_ROOT/data/nonexistent-sidecar-target" "$STUB_ROOT/$STUB_TERMS_DROP_DEST_SIDECAR"
      else
        printf 'leftover-sidecar\\n' > "$STUB_ROOT/$STUB_TERMS_DROP_DEST_SIDECAR"
      fi
    fi ;;
  *"scripts/verify_db.py"*)
    case "$*" in
      *"wuwaterm-api"*)
        api_terms_fail="${STUB_API_TERMS_VERIFY_FAIL:-${STUB_TERMS_EXISTING_VERIFY_FAIL:-0}}"
        if [ "$api_terms_fail" = 1 ]; then
          printf 'Error: simulated api verify_db failure\\n' >&2
          exit 1
        fi ;;
      *"wuwaterm-builder"*)
        if [ "${STUB_TERMS_EXISTING_VERIFY_FAIL:-0}" = 1 ]; then
          printf 'Error: simulated builder verify_db failure\\n' >&2
          exit 1
        fi ;;
    esac ;;
  *"verify-db"*)
    if [ "${STUB_TERMS_CANDIDATE_VERIFY_FAIL:-0}" = 1 ]; then
      printf 'Error: simulated candidate verify-db failure\\n' >&2
      exit 1
    fi ;;
  *"build-kb"*)
    if [ "${STUB_KB_BUILD_FAIL:-0}" = 1 ]; then
      printf 'Error: simulated build-kb failure\\n' >&2
      exit 1
    fi
    if [ "${STUB_KB_BUILD_SYMLINK:-0}" = 1 ]; then
      ln -sf /etc/passwd "$STUB_ROOT/data/knowledge.candidate.db"
    else
      printf '%s\\n' "${STUB_KB_BUILD_CONTENT:-built-kb}" > "$STUB_ROOT/data/knowledge.candidate.db"
    fi
    if [ "${STUB_KB_BUILD_WRITE_CANDIDATE_SIDECARS:-0}" = 1 ]; then
      printf 'cand-wal\\n' > "$STUB_ROOT/data/knowledge.candidate.db-wal"
      printf 'cand-shm\\n' > "$STUB_ROOT/data/knowledge.candidate.db-shm"
      printf 'cand-journal\\n' > "$STUB_ROOT/data/knowledge.candidate.db-journal"
    fi
    if [ -n "${STUB_KB_DROP_DEST_SIDECAR:-}" ]; then
      if [ "${STUB_KB_DROP_DEST_SIDECAR_DANGLING:-0}" = 1 ]; then
        ln -sf "$STUB_ROOT/data/nonexistent-sidecar-target" "$STUB_ROOT/$STUB_KB_DROP_DEST_SIDECAR"
      else
        printf 'leftover-sidecar\\n' > "$STUB_ROOT/$STUB_KB_DROP_DEST_SIDECAR"
      fi
    fi ;;
  *"verify-kb"*)
    case "$*" in
      *knowledge.candidate.db*)
        if [ "${STUB_KB_CANDIDATE_VERIFY_FAIL:-0}" = 1 ]; then
          printf 'Error: simulated candidate verify-kb failure\\n' >&2
          exit 1
        fi ;;
      *)
        if [ "${STUB_KB_EXISTING_VERIFY_FAIL:-0}" = 1 ]; then
          printf 'Error: simulated existing verify-kb failure\\n' >&2
          exit 1
        fi ;;
    esac ;;
  *" build wuwaterm-builder"*)
    if [ -n "${STUB_BUILDER_BUILD_EXIT:-}" ] && [ "$STUB_BUILDER_BUILD_EXIT" != 0 ]; then
      printf 'Error: simulated builder build exit %s\\n' "$STUB_BUILDER_BUILD_EXIT" >&2
      exit "$STUB_BUILDER_BUILD_EXIT"
    fi ;;
  *"--check-terms-source"*)
    check_rc="${STUB_CHECK_TERMS_SOURCE_EXIT:-0}"
    if [ "$check_rc" != 0 ]; then
      printf 'Error: simulated check-terms-source exit %s\\n' "$check_rc" >&2
      exit "$check_rc"
    fi ;;
  *"wuwaterm-api"*"--require-source-commit"*)
    api_kb_fail="${STUB_API_KB_VERIFY_FAIL:-${STUB_KB_EXISTING_VERIFY_FAIL:-0}}"
    if [ "$api_kb_fail" = 1 ]; then
      printf 'Error: simulated api verify_knowledge_db failure\\n' >&2
      exit 1
    fi ;;
  *"wuwaterm-builder"*"--require-source-commit"*)
    if [ "${STUB_KB_EXISTING_VERIFY_FAIL:-0}" = 1 ]; then
      printf 'Error: simulated builder verify_knowledge_db failure\\n' >&2
      exit 1
    fi ;;
  "load -i "*)
    if [ "${STUB_TELEGRAM_LOAD_FAIL:-0}" = 1 ]; then
      printf 'Error: simulated load failure\\n' >&2
      exit 1
    fi
    printf '%s\\n' "${STUB_TELEGRAM_LOAD_OUTPUT:-Loaded image: wuwaterm-telegram:v0.7.0}" ;;
  "image inspect "*)
    if [ "${STUB_TELEGRAM_IMAGE_PRESENT:-1}" = 1 ]; then
      printf 'sha256:0000000000000000000000000000000000000000000000000000000000000000\\n'
      exit 0
    fi
    exit 1 ;;
  "exec wuwaterm-telegram python -B -m wuwaterm_telegram.operations health")
    if [ "${STUB_TELEGRAM_HEALTH_FAIL:-0}" = 1 ]; then
      exit 1
    fi
    exit 0 ;;
  "inspect -f {{.State.Status}} wuwaterm-telegram") printf '%s\\n' "${STUB_PRODUCT_STATE:-}" ;;
  *'org.wuwaterm.managed-by'*'wuwaterm-telegram')
    printf '%s\\n' "${STUB_PRODUCT_MANAGED_BY:-}" ;;
  "inspect -f {{.State.Status}} deploy-wuwaterm-telegram-1") printf '%s\\n' "${STUB_AUTO_PRODUCT_STATE:-}" ;;
  "inspect -f {{.State.Status}} wuwaterm-telegram-wuwaterm-telegram-1") printf '%s\\n' "${STUB_PROJECT_PRODUCT_STATE:-}" ;;
  "ps -aq --filter label=com.docker.compose.service=wuwaterm-telegram")
    if [ "${STUB_DOCKER_PS_FAIL:-0}" = 1 ]; then
      printf 'Error: simulated docker ps failure\\n' >&2
      exit 1
    fi
    printf '%s\\n' "${STUB_PRODUCT_LABEL_IDS:-}" ;;
  "inspect -f {{.State.Status}} wuwaterm-api") printf '%s\\n' "running" ;;
  *"com.docker.compose.project"*) printf '%s\\n' "${STUB_COMPOSE_PROJECT-wuwaterm}" ;;
esac
exit 0
"""

CURL_STUB = """#!/bin/sh
printf '%s\\n' "curl $*" >> "$STUB_CURL_LOG"
if [ "${STUB_CURL_FAIL:-0}" = 1 ]; then exit 7; fi
if [ -n "${STUB_CURL_FAIL_MATCH:-}" ]; then
  case "$*" in *"$STUB_CURL_FAIL_MATCH"*) exit 22 ;; esac
fi
out=
url=
headers=
prev=
for arg in "$@"; do
  if [ "$prev" = "-o" ]; then out=$arg; prev=; continue; fi
  if [ "$prev" = "-D" ]; then headers=$arg; prev=; continue; fi
  case "$arg" in http://*|https://*) url=$arg ;; esac
  prev=$arg
done
case "$url" in
  *api.github.com/repos/My-Denia/WuwaTerm/releases*)
    page=${url##*page=}
    if [ "${STUB_CURL_API_RATE_LIMIT:-0}" = 1 ]; then
      [ -n "$headers" ] && printf 'x-ratelimit-remaining: 0\\n' > "$headers"
      exit 22
    fi
    if [ "${STUB_CURL_API_STATUS:-}" = 429 ]; then
      [ -n "$headers" ] && printf 'HTTP/2 429\\n' > "$headers"
      exit 22
    fi
    if [ -n "$out" ]; then
      if [ -n "${STUB_CURL_DIR:-}" ] && [ -f "$STUB_CURL_DIR/releases-$page.json" ]; then
        cp "$STUB_CURL_DIR/releases-$page.json" "$out"
      else
        printf '[]\\n' > "$out"
      fi
    fi
    if [ -n "${STUB_CURL_API_LINK_NEXT_PAGES:-}" ] && [ -n "$headers" ]; then
      if [ "$page" -lt "$STUB_CURL_API_LINK_NEXT_PAGES" ]; then link_rel=next; else link_rel=last; fi
      printf 'Link: <https://api.github.com/repos/My-Denia/WuwaTerm/releases?per_page=100&page=2>; rel="%s"\\n' "$link_rel" > "$headers"
    fi
    exit 0 ;;
  *"/releases/download/"*|*"/releases/latest/download/"*)
    name=${url##*/}
    if [ -n "$out" ] && [ -n "${STUB_CURL_DIR:-}" ] && [ -f "$STUB_CURL_DIR/$name" ]; then
      cp "$STUB_CURL_DIR/$name" "$out"
      exit 0
    fi
    exit 22 ;;
esac
exit 0
"""


@pytest.fixture()
def install_root(tmp_path: pathlib.Path) -> pathlib.Path:
    root = tmp_path / "checkout"
    (root / "deploy").mkdir(parents=True)
    (root / "bin").mkdir()
    for name in ("setup.sh", "env.example", "docker-compose.yml", "docker-compose.ghcr.yml"):
        shutil.copy2(ROOT / "deploy" / name, root / "deploy" / name)
    (root / "pyproject.toml").write_text(
        '[project]\nname = "wuwaterm"\nversion = "0.7.0"\n', encoding="utf-8"
    )
    (root / "bin" / "docker").write_text(DOCKER_STUB, encoding="utf-8")
    (root / "bin" / "curl").write_text(CURL_STUB, encoding="utf-8")
    for name in ("docker", "curl"):
        (root / "bin" / name).chmod(0o755)
    (root / "deploy" / "setup.sh").chmod(0o755)
    return root


def write_env(root: pathlib.Path, *, telegram_token: str | None = None) -> None:
    lines = [
        "WUWATERM_OPENAI_BASE_URL=https://model.invalid/v1",
        "WUWATERM_OPENAI_API_KEY=stub-key-value",
        "WUWATERM_OPENAI_MODEL=stub-model",
        "WUWATERM_API_PORT=8788",
    ]
    if telegram_token is not None:
        lines.append(f"TELEGRAM_BOT_TOKEN={telegram_token}")
    (root / ".env").write_text("\n".join(lines) + "\n", encoding="utf-8")


def run_setup(root: pathlib.Path, *args: str, env: dict[str, str] | None = None):
    base = {
        "PATH": f"{root / 'bin'}:{os.environ['PATH']}",
        "STUB_ROOT": str(root),
        "STUB_DOCKER_LOG": str(root / "docker.log"),
        "STUB_CURL_LOG": str(root / "curl.log"),
        "HOME": str(root),
    }
    base.update(env or {})
    return subprocess.run(
        [str(root / "deploy" / "setup.sh"), *args],
        cwd=root,
        env=base,
        # Hermetic stdin: a pipe/file, never the developer's terminal, so
        # the wizard's tty check stays off unless a test allocates a pty.
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=False,
    )


def docker_log(root: pathlib.Path) -> str:
    log = root / "docker.log"
    return log.read_text(encoding="utf-8") if log.exists() else ""


def mode_of(path: pathlib.Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)

# The published WuwaTerm-Web v0.1.0 assets, copied field for field. The
# archive name lives under archive; start, port and health are properties of
# the bundle, so a manifest that only records the archive still installs.
WEB_ROOT_MANIFEST = {
    "format": "wuwaterm-web-selfhost-v1",
    "tag": "v0.1.0",
    "tag_status": "proposed",
    "version": "0.1.0",
    "source_sha": "9f738e717c1b1c1b0fb099247bb4db6e8e811148",
    "source_base_sha": None,
    "source_tree": "72e0245bbdfd7b66172ab28c4765f244d91ec473",
    "source_export_excludes": [
        ".openai",
        ".env*",
        "**/.env*",
        ".dev.vars*",
        "**/.dev.vars*",
    ],
    "build_node": "v24.22.2",
    "platform": "linux-x64",
    "base_path": "",
    "ci": {
        "workflow": "Web CI",
        "run_id": "42531510475",
        "url": "https://github.com/My-Denia/WuwaTerm-Web/actions/runs/42531510475",
    },
    "archive": {
        "name": "wuwaterm-web-v0.1.0-linux-x64-root.tar.gz",
        "sha256": "4e5e9ba8b4c14b0501b9336b3f46ef90204f127e1a48c7a416d68f3dc4e9eeac",
    },
}

WEB_PREFIX_MANIFEST = {
    **WEB_ROOT_MANIFEST,
    "base_path": "/private",
    "archive": {
        "name": "wuwaterm-web-v0.1.0-linux-x64-prefix-71708eb255bc.tar.gz",
        "sha256": "2dc6d7222a57a037c1351067cc34b657126e2031a93c946246270f860bcd485d",
    },
}

START_MJS = """// The downloaded bundle keeps this launcher beside the generated server.
process.env.PORT ||= '3000';
await import('./server.js');
"""


def write_web_package(root: pathlib.Path, manifest_name: str, manifest: dict) -> pathlib.Path:
    """A package shaped like the published archive: bundle/start.mjs plus a manifest."""
    root.mkdir(parents=True, exist_ok=True)
    (root / manifest_name).write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    bundle = root / "bundle"
    bundle.mkdir(exist_ok=True)
    (bundle / "start.mjs").write_text(START_MJS, encoding="utf-8")
    (bundle / "server.js").write_text("// fixture server\n", encoding="utf-8")
    (bundle / "BUILD-INFO.json").write_text(
        json.dumps(
            {
                "format": manifest["format"],
                "tag": manifest["tag"],
                "version": manifest["version"],
                "source_sha": manifest["source_sha"],
                "source_tree": manifest["source_tree"],
                "build_node": manifest["build_node"],
                "platform": manifest["platform"],
                "base_path": manifest["base_path"],
                "ci": manifest["ci"],
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    return root


def web_archive(root: pathlib.Path, package: pathlib.Path, name: str) -> pathlib.Path:
    """Pack a fixture package the way the published archive is shaped."""
    archive = root / name
    subprocess.run(["tar", "-czf", str(archive), "-C", str(package), "bundle"], check=True)
    return archive


def write_web_release(release_dir: pathlib.Path, root: pathlib.Path, variant: str, tag: str, **overrides) -> dict:
    """Serve one Web release variant the way STUB_CURL_DIR expects."""
    import hashlib

    manifest = json.loads(json.dumps(WEB_ROOT_MANIFEST if variant == "root" else WEB_PREFIX_MANIFEST))
    manifest["tag"] = tag
    manifest["version"] = tag.lstrip("v")
    manifest.update(overrides)
    archive_name = f"wuwaterm-web-{tag}-linux-x64-{variant}.tar.gz"
    manifest["archive"]["name"] = archive_name
    package = write_web_package(root / f"release-{variant}-{tag}", f"manifest-{variant}.json", manifest)
    release_dir.mkdir(parents=True, exist_ok=True)
    archive = release_dir / archive_name
    subprocess.run(["tar", "-czf", str(archive), "-C", str(package), "bundle"], check=True)
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    manifest["archive"]["sha256"] = digest
    manifest_path = release_dir / f"manifest-{variant}.json"
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    (release_dir / f"SHA256SUMS-{variant}").write_text(
        f"{hashlib.sha256(manifest_path.read_bytes()).hexdigest()}  manifest-{variant}.json\n"
        f"{digest}  {archive_name}\n",
        encoding="utf-8",
    )
    return manifest


def release_entry(tag: str, *, draft: bool = False, prerelease: bool = False) -> dict:
    """One entry of the GitHub releases API response the installer reads."""
    return {"tag_name": tag, "draft": draft, "prerelease": prerelease}


def write_releases_api(release_dir: pathlib.Path, *pages: list[dict]) -> None:
    """Serve paginated releases API responses through STUB_CURL_DIR."""
    release_dir.mkdir(parents=True, exist_ok=True)
    for number, releases in enumerate(pages, start=1):
        (release_dir / f"releases-{number}.json").write_text(
            json.dumps(releases) + "\n", encoding="utf-8"
        )


def file_tree(root: pathlib.Path) -> dict[str, bytes]:
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in root.rglob("*")
        if path.is_file()
    }


def web_env_values(root: pathlib.Path) -> dict[str, str]:
    return dict(
        line.split("=", 1)
        for line in (root / "state-web" / "web.env").read_text(encoding="utf-8").splitlines()
        if "=" in line
    )


def test_help_lists_the_three_surfaces_and_changes_nothing(install_root):
    result = run_setup(install_root, "--help")

    assert result.returncode == 0
    assert "Core HTTP API only" in result.stdout
    assert "--with-telegram" in result.stdout
    assert "--with-web" in result.stdout
    assert "--non-interactive" in result.stdout
    assert not (install_root / "data").exists()
    assert docker_log(install_root) == ""


def test_unknown_option_is_a_usage_error(install_root):
    result = run_setup(install_root, "--enable-everything")

    assert result.returncode == 2
    assert "unknown option" in result.stderr
    assert "Usage:" in result.stderr


def test_default_install_builds_data_and_never_starts_the_bot(install_root):
    write_env(install_root)

    result = run_setup(install_root)

    assert result.returncode == 0, result.stderr
    assert (install_root / "data" / "terms.db").exists()
    assert mode_of(install_root / ".env") == 0o600
    assert mode_of(install_root / "state") == 0o700
    assert mode_of(install_root / "state-api") == 0o700
    token_file = install_root / "state-api" / "first-device.token"
    assert mode_of(token_file) == 0o600
    token = token_file.read_text(encoding="utf-8").strip()
    assert token.startswith("wtd1.dev-setup.")
    assert token.rsplit(".", 1)[1] not in result.stdout
    log = docker_log(install_root)
    assert "up -d --no-build wuwaterm-api" in log
    assert not re.search(r"up -d --no-build wuwaterm$", log, re.MULTILINE)
    assert "run --rm wuwaterm-builder refresh-data" in log
    assert "device issue --name setup --scopes translate,meta" in log
    # No knowledge line in .env: the companion database is on by default.
    assert (install_root / "data" / "knowledge.db").is_file()
    assert "wuwaterm-builder build-kb --atomic" in log
    assert "wuwaterm-builder verify-kb" in log
    assert "knowledge database ready (data/knowledge.db)" in result.stdout
    assert "self-check: dictionary lookup answered offline" in result.stdout
    assert "$(cat state-api/first-device.token)" in result.stdout
    assert "setup: done." in result.stdout


def test_reinstall_keeps_data_and_the_issued_device(install_root):
    write_env(install_root)
    assert run_setup(install_root).returncode == 0
    (install_root / "docker.log").unlink()

    second = run_setup(install_root)

    assert second.returncode == 0, second.stderr
    log = docker_log(install_root)
    assert "wuwaterm-builder" not in log
    assert "device issue" not in log


def test_missing_model_configuration_is_refused_before_docker_work(install_root):
    (install_root / ".env").write_text(
        "WUWATERM_OPENAI_BASE_URL=https://model.invalid/v1\n"
        "WUWATERM_OPENAI_API_KEY=\n"
        "WUWATERM_OPENAI_MODEL=stub-model\n",
        encoding="utf-8",
    )

    result = run_setup(install_root)

    assert result.returncode == 1
    assert "WUWATERM_OPENAI_API_KEY is empty" in result.stderr
    assert not (install_root / "data" / "terms.db").exists()
    assert docker_log(install_root).strip() == "docker compose version"


def test_non_interactive_flag_keeps_missing_model_fail_closed(install_root):
    # stdin is a real PTY here, so only the flag itself (not the tty check
    # and not DEVNULL stdin) can keep the wizard from prompting.
    (install_root / ".env").write_text(
        "WUWATERM_OPENAI_BASE_URL=\nWUWATERM_OPENAI_API_KEY=\nWUWATERM_OPENAI_MODEL=\n",
        encoding="utf-8",
    )

    returncode, text = _drive_wizard(install_root, [], "--non-interactive")

    assert returncode == 1
    assert "WUWATERM_OPENAI_BASE_URL is empty" in text
    assert "choice [1]:" not in text
    assert not (install_root / "data" / "terms.db").exists()
    assert docker_log(install_root).strip() == "docker compose version"


def _drive_wizard(root: pathlib.Path, steps: list[tuple[bytes, bytes]], *args: str) -> tuple[int, str]:
    """Run setup.sh with stdin/stdout on a pty and answer each wizard prompt."""
    master, slave = pty.openpty()
    env = {
        "PATH": f"{root / 'bin'}:{os.environ['PATH']}",
        "STUB_ROOT": str(root),
        "STUB_DOCKER_LOG": str(root / "docker.log"),
        "STUB_CURL_LOG": str(root / "curl.log"),
        "HOME": str(root),
    }
    proc = subprocess.Popen(
        [str(root / "deploy" / "setup.sh"), *args],
        cwd=root,
        env=env,
        stdin=slave,
        stdout=slave,
        stderr=slave,
        close_fds=True,
    )
    os.close(slave)
    output = b""
    step = 0
    try:
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                try:
                    while True:
                        chunk = os.read(master, 4096)
                        if not chunk:
                            break
                        output += chunk
                except OSError:
                    pass
                break
            ready, _, _ = select.select([master], [], [], 0.2)
            if master in ready:
                try:
                    chunk = os.read(master, 4096)
                except OSError:
                    chunk = b""
                if chunk:
                    output += chunk
            if step < len(steps) and steps[step][0] in output:
                os.write(master, steps[step][1])
                step += 1
        else:
            proc.kill()
            raise AssertionError(f"wizard drive timed out; output tail: {output[-2000:]!r}")
    finally:
        if proc.poll() is None:
            proc.kill()
        os.close(master)
    return proc.wait(timeout=5), output.decode(errors="replace")


def test_interactive_wizard_deepseek_preset_writes_key_hidden(install_root):
    (install_root / ".env").write_text(
        "WUWATERM_OPENAI_BASE_URL=\nWUWATERM_OPENAI_API_KEY=\nWUWATERM_OPENAI_MODEL=\n"
        "WUWATERM_API_PORT=8788\nWUWATERM_API_KNOWLEDGE_DB_PATH=off\n",
        encoding="utf-8",
    )
    secret = "wizard-test-secret-123"
    returncode, text = _drive_wizard(
        install_root,
        [(b"choice [1]:", b"1\n"), (b"(input hidden)", f"{secret}\n".encode())],
    )

    assert returncode == 0, text[-2000:]
    assert secret not in text
    values = env_values(install_root / ".env")
    assert values["WUWATERM_OPENAI_BASE_URL"] == "https://api.deepseek.com/v1"
    assert values["WUWATERM_OPENAI_API_KEY"] == secret
    assert values["WUWATERM_OPENAI_MODEL"] == "deepseek-chat"
    assert "WUWATERM_PROVIDER_PROFILE" not in values
    assert mode_of(install_root / ".env") == 0o600
    assert (install_root / "data" / "terms.db").exists()


def test_interactive_wizard_non_deepseek_sets_openai_profile_and_reasoning_timeouts(install_root):
    (install_root / ".env").write_text(
        "WUWATERM_OPENAI_BASE_URL=\nWUWATERM_OPENAI_API_KEY=\nWUWATERM_OPENAI_MODEL=\n"
        "WUWATERM_API_LLM_TIMEOUT_SECONDS=45\nWUWATERM_API_REQUEST_TIMEOUT_SECONDS=90\n"
        "WUWATERM_API_PORT=8788\nWUWATERM_API_KNOWLEDGE_DB_PATH=off\n",
        encoding="utf-8",
    )
    secret = "wizard-openai-secret-789"
    returncode, text = _drive_wizard(
        install_root,
        [
            (b"choice [1]:", b"2\n"),
            (b"OpenAI model [gpt-4o-mini]:", b"gpt-5\n"),
            (b"(input hidden)", f"{secret}\n".encode()),
        ],
    )

    assert returncode == 0, text[-2000:]
    assert secret not in text
    assert "WUWATERM_API_LLM_TIMEOUT_SECONDS" in text
    values = env_values(install_root / ".env")
    assert values["WUWATERM_OPENAI_BASE_URL"] == "https://api.openai.com/v1"
    assert values["WUWATERM_OPENAI_MODEL"] == "gpt-5"
    assert values["WUWATERM_PROVIDER_PROFILE"] == "openai"
    assert values["WUWATERM_API_LLM_TIMEOUT_SECONDS"] == "120"
    assert values["WUWATERM_API_REQUEST_TIMEOUT_SECONDS"] == "180"


def test_interactive_wizard_dictionary_only_choice_skips_model(install_root):
    (install_root / ".env").write_text(
        "WUWATERM_OPENAI_BASE_URL=\nWUWATERM_OPENAI_API_KEY=\nWUWATERM_OPENAI_MODEL=\n"
        "WUWATERM_API_PORT=8788\nWUWATERM_API_KNOWLEDGE_DB_PATH=off\n",
        encoding="utf-8",
    )
    returncode, text = _drive_wizard(install_root, [(b"choice [1]:", b"4\n")])

    assert returncode == 0, text[-2000:]
    assert "continuing without a model" in text
    assert "no model is configured" in text
    values = env_values(install_root / ".env")
    assert values["WUWATERM_OPENAI_API_KEY"] == ""
    assert (install_root / "data" / "terms.db").exists()


def test_wizard_fills_only_the_missing_key_and_keeps_endpoint_and_model(install_root):
    (install_root / ".env").write_text(
        "# model settings\n"
        "WUWATERM_OPENAI_BASE_URL=https://custom.invalid/v1\n"
        "WUWATERM_OPENAI_API_KEY=\n"
        "WUWATERM_OPENAI_MODEL=custom-model\n"
        "\n"
        "WUWATERM_API_PORT=8788\n"
        "WUWATERM_API_KNOWLEDGE_DB_PATH=off\n",
        encoding="utf-8",
    )
    secret = "wizard-key-only-456"
    returncode, text = _drive_wizard(install_root, [(b"(input hidden)", f"{secret}\n".encode())])

    assert returncode == 0, text[-2000:]
    # Only the key was missing, so the provider menu must not run at all.
    assert "choice [1]:" not in text
    values = env_values(install_root / ".env")
    assert values["WUWATERM_OPENAI_BASE_URL"] == "https://custom.invalid/v1"
    assert values["WUWATERM_OPENAI_MODEL"] == "custom-model"
    assert values["WUWATERM_OPENAI_API_KEY"] == secret


def test_wizard_single_quotes_dollar_values_and_reads_them_back(install_root):
    (install_root / ".env").write_text(
        "WUWATERM_OPENAI_BASE_URL=\nWUWATERM_OPENAI_API_KEY=\nWUWATERM_OPENAI_MODEL=\n"
        "WUWATERM_API_PORT=8788\nWUWATERM_API_KNOWLEDGE_DB_PATH=off\n",
        encoding="utf-8",
    )
    base = "https://model.invalid/$HOME/v1"
    model = "model-$TIER"
    secret = "sk-$HOME-${PATH}-secret"
    returncode, text = _drive_wizard(
        install_root,
        [
            (b"choice [1]:", b"3\n"),
            (b"Base URL (for example", f"{base}\n".encode()),
            (b"Model name: ", f"{model}\n".encode()),
            (b"(input hidden)", f"{secret}\n".encode()),
        ],
    )

    assert returncode == 0, text[-2000:]
    raw = (install_root / ".env").read_text(encoding="utf-8")
    # Compose interpolates unquoted and double-quoted values; single quotes are
    # its literal form, so the API receives these values unchanged.
    assert f"WUWATERM_OPENAI_BASE_URL='{base}'" in raw
    assert f"WUWATERM_OPENAI_MODEL='{model}'" in raw
    assert f"WUWATERM_OPENAI_API_KEY='{secret}'" in raw

    # Read back through the script's own parser: emptying the key re-enters the
    # wizard, which prints the endpoint and model it kept.
    (install_root / ".env").write_text(
        raw.replace(f"WUWATERM_OPENAI_API_KEY='{secret}'", "WUWATERM_OPENAI_API_KEY="),
        encoding="utf-8",
    )
    returncode, text = _drive_wizard(install_root, [(b"(input hidden)", b'"second-$KEY\n')])
    assert returncode == 0, text[-2000:]
    assert f"setup: base URL {base}" in text
    assert f"setup: model {model}" in text
    # A value that starts with a double quote is still wrapped in single quotes:
    # Compose then strips only those, so the double quote is not lost.
    expected_key_line = """WUWATERM_OPENAI_API_KEY='"second-$KEY'"""
    assert expected_key_line in (install_root / ".env").read_text(encoding="utf-8")


@pytest.mark.parametrize("bad_key", ["'leading-quote", "\"mixed-'quote"])
def test_wizard_refuses_a_key_it_cannot_store_in_env(install_root, bad_key):
    (install_root / ".env").write_text(
        "WUWATERM_OPENAI_BASE_URL=\nWUWATERM_OPENAI_API_KEY=\nWUWATERM_OPENAI_MODEL=\n"
        "WUWATERM_API_PORT=8788\nWUWATERM_API_KNOWLEDGE_DB_PATH=off\n",
        encoding="utf-8",
    )
    returncode, text = _drive_wizard(
        install_root,
        [(b"choice [1]:", b"1\n"), (b"(input hidden)", f"{bad_key}\n".encode())],
    )

    assert returncode == 1
    assert "cannot store a value" in text
    # Nothing was written: the write happens only after every value serializes.
    assert "WUWATERM_OPENAI_API_KEY=\n" in (install_root / ".env").read_text(encoding="utf-8")


def test_env_value_ignores_an_unquoted_trailing_comment(install_root):
    (install_root / ".env").write_text(
        "WUWATERM_OPENAI_BASE_URL=https://model.invalid/v1\n"
        "WUWATERM_OPENAI_API_KEY= # fill me in\n"
        "WUWATERM_OPENAI_MODEL=stub-model\n",
        encoding="utf-8",
    )
    result = run_setup(install_root)

    assert result.returncode == 1
    assert "WUWATERM_OPENAI_API_KEY is empty" in result.stderr
    assert not (install_root / "data" / "terms.db").exists()


def test_export_prefixed_env_line_is_updated_in_place(install_root):
    (install_root / ".env").write_text(
        "export WUWATERM_OPENAI_BASE_URL=https://model.invalid/v1\n"
        "export WUWATERM_OPENAI_MODEL=stub-model\n"
        "export WUWATERM_OPENAI_API_KEY=\n"
        "WUWATERM_API_PORT=8788\nWUWATERM_API_KNOWLEDGE_DB_PATH=off\n",
        encoding="utf-8",
    )
    secret = "wizard-export-secret"
    returncode, text = _drive_wizard(install_root, [(b"(input hidden)", f"{secret}\n".encode())])

    assert returncode == 0, text[-2000:]
    # The export lines already carry values, so the provider menu is skipped.
    assert "choice [1]:" not in text
    lines = (install_root / ".env").read_text(encoding="utf-8").splitlines()
    for key in ("WUWATERM_OPENAI_BASE_URL", "WUWATERM_OPENAI_MODEL", "WUWATERM_OPENAI_API_KEY"):
        matching = [line for line in lines if re.match(rf"\s*(export\s+)?{key}=", line)]
        assert len(matching) == 1, (key, matching)
    assert "export WUWATERM_OPENAI_BASE_URL=https://model.invalid/v1" in lines
    assert "export WUWATERM_OPENAI_MODEL=stub-model" in lines
    assert f"export WUWATERM_OPENAI_API_KEY={secret}" in lines


def env_values(path: pathlib.Path) -> dict[str, str]:
    return dict(
        line.split("=", 1)
        for line in path.read_text(encoding="utf-8").splitlines()
        if "=" in line and not line.lstrip().startswith("#")
    )


def write_telegram_package(
    root: pathlib.Path, *, include_sums: bool = True, bad_sum: bool = False
) -> pathlib.Path:
    """Create a local Telegram OCI archive package directory."""
    import hashlib

    root.mkdir(parents=True, exist_ok=True)
    archive = root / "image.oci.tar"
    archive.write_bytes(b"fake-oci-archive-content\n")
    if include_sums:
        digest = hashlib.sha256(archive.read_bytes()).hexdigest()
        if bad_sum:
            digest = "0" * 64
        (root / "SHA256SUMS").write_text(f"{digest}  image.oci.tar\n", encoding="utf-8")
    return root


def test_with_telegram_orchestrates_core_and_http_mode_container(install_root):
    write_env(install_root, telegram_token="123456:stub-tg-secret")
    with (install_root / ".env").open("a", encoding="utf-8") as handle:
        handle.write(
            "OWNER_USER_ID=42\nWUWATERM_API_WEB_EDGE_SECRET=do-not-copy\n"
            "WUWATERM_SITE_DEVICE_TOKEN=wtd1.dev-other.secret\n"
        )
    tg_pkg = write_telegram_package(install_root / "tg-pkg")
    result = run_setup(install_root, "--with-telegram", "--telegram-package", str(tg_pkg))
    assert result.returncode == 0, result.stderr
    assert "123456:stub-tg-secret" not in result.stdout and "123456:stub-tg-secret" not in result.stderr
    tg_root = install_root / "state-telegram"
    assert mode_of(tg_root) == 0o700 and mode_of(tg_root / "state") == 0o700
    token_file = tg_root / "device.token"
    assert mode_of(token_file) == 0o600
    tg_token = token_file.read_text(encoding="utf-8").strip()
    assert tg_token.startswith("wtd1.dev-telegram.")
    assert tg_token.rsplit(".", 1)[1] not in result.stdout and tg_token.rsplit(".", 1)[1] not in result.stderr
    tg_env = tg_root / "telegram.env"
    assert mode_of(tg_env) == 0o600
    values = env_values(tg_env)
    assert values["WUWATERM_CORE_MODE"] == "http" and values["WUWATERM_CORE_API_URL"] == "http://127.0.0.1:8788"
    assert values["WUWATERM_CORE_API_TOKEN"] == tg_token
    assert values["TELEGRAM_BOT_TOKEN"] == "123456:stub-tg-secret" and values["OWNER_USER_ID"] == "42"
    assert values["WUWATERM_STATE_DIR"] == "/app/state"
    for absent in ("WUWATERM_API_BASE_URL", "WUWATERM_API_DEVICE_TOKEN", "WUWATERM_OPENAI_API_KEY",
                   "WUWATERM_API_WEB_EDGE_SECRET", "WUWATERM_SITE_DEVICE_TOKEN"):
        assert absent not in values
    assert "do-not-copy" not in tg_env.read_text(encoding="utf-8")
    assert (tg_root / "image.version").read_text(encoding="utf-8").strip() == "local-package"
    log = docker_log(install_root)
    assert "up -d --no-build wuwaterm-api" in log and "device issue --name telegram --scopes translate,meta" in log
    assert f"load -i {tg_pkg / 'image.oci.tar'}" in log and "rm -f wuwaterm-telegram" not in log
    assert "run -d --name wuwaterm-telegram --restart unless-stopped --network host --label org.wuwaterm.managed-by=setup.sh" in log
    assert "--label com.docker.compose.service=wuwaterm-telegram" not in log
    assert f"--env-file {tg_env}" in log and f"-v {install_root / 'data'}:" not in log
    assert f"-v {tg_root / 'state'}:/app/state:rw" in log and "--tmpfs /run/wuwaterm-telegram:" in log
    assert "exec wuwaterm-telegram python -B -m wuwaterm_telegram.operations health" in log
    assert not re.search(r"(build|pull|up -d --no-build) wuwaterm$", log, re.MULTILINE), log

    for file_to_clear in ("docker.log", "curl.log"):
        (install_root / file_to_clear).unlink()
    again = run_setup(
        install_root, "--with-telegram", env={"STUB_PRODUCT_STATE": "running", "STUB_PRODUCT_MANAGED_BY": "setup.sh"}
    )
    assert again.returncode == 0 and "reusing the installed Telegram image" in again.stdout
    again_log = docker_log(install_root)
    assert "rm -f wuwaterm-telegram" in again_log and "device issue" not in again_log and "load -i" not in again_log
    assert "run -d --name wuwaterm-telegram" in again_log and f"-v {install_root / 'data'}:" not in again_log
    assert "SHA256SUMS" not in (install_root / "curl.log").read_text(encoding="utf-8")

    token_file.unlink()
    reissued = run_setup(
        install_root, "--with-telegram", env={"STUB_PRODUCT_STATE": "running", "STUB_PRODUCT_MANAGED_BY": "setup.sh"}
    )
    assert reissued.returncode == 0
    new_token = token_file.read_text(encoding="utf-8").strip()
    assert new_token != tg_token and env_values(tg_env)["WUWATERM_CORE_API_TOKEN"] == new_token and mode_of(tg_env) == 0o600


def test_with_telegram_and_with_all_fail_closed_on_older_v061(install_root):
    (install_root / "contracts").mkdir()
    shutil.copy2(ROOT / "contracts" / "products.json", install_root / "contracts" / "products.json")
    write_env(install_root, telegram_token="123456:stub-tg-secret")
    web_pkg = write_web_package(install_root / "web-package", "manifest-root.json", WEB_ROOT_MANIFEST)

    tg_only = run_setup(install_root, "--with-telegram", env={"WUWATERM_TELEGRAM_VERSION": "v0.6.1"})
    assert tg_only.returncode == 1
    assert "v0.6.1 does not include the HTTP Core backend" in tg_only.stderr
    assert "latest is v0.6.1" not in tg_only.stderr and ">= v0.7.0" in tg_only.stderr
    assert not (install_root / "data" / "terms.db").exists() and not (install_root / "curl.log").exists()
    assert "run -d --name wuwaterm-telegram" not in docker_log(install_root)

    with_all = run_setup(
        install_root, "--with-all", "--web-origin", "https://wuwaterm.example",
        "--web-package", str(web_pkg), env={"WUWATERM_TELEGRAM_VERSION": "v0.6.1"},
    )
    assert with_all.returncode == 1 and "v0.6.1 does not include the HTTP Core backend" in with_all.stderr
    assert not (install_root / "data" / "terms.db").exists()
    log = docker_log(install_root)
    assert "run -d --name wuwaterm-telegram" not in log and "run -d --name wuwaterm-web" not in log


def test_with_telegram_v070_release_orchestrates_and_invalidates_cache_on_version_change(install_root):
    import hashlib

    write_env(install_root, telegram_token="123456:stub-v070-secret")
    archive_sha = hashlib.sha256(b"fake-v070-oci-archive\n").hexdigest()
    (install_root / "bin" / "curl").write_text(
        "#!/bin/sh\nprintf '%s\\n' \"curl $*\" >> \"$STUB_CURL_LOG\"\n"
        'if [ "${STUB_CURL_FAIL:-0}" = 1 ]; then exit 7; fi\n'
        'out=\nprev=\nfor arg in "$@"; do\n  if [ "$prev" = "-o" ]; then out=$arg; prev=; continue; fi\n  prev=$arg\ndone\n'
        'case "$*" in\n'
        f"  *SHA256SUMS*) [ -n \"$out\" ] && printf '%s  image.oci.tar\\n' \"{archive_sha}\" >\"$out\" ;;\n"
        "  *image.oci.tar*) [ -n \"$out\" ] && printf 'fake-v070-oci-archive\\n' >\"$out\" ;;\nesac\nexit 0\n",
        encoding="utf-8",
    )
    (install_root / "bin" / "curl").chmod(0o755)
    result = run_setup(
        install_root, "--with-telegram",
        env={"WUWATERM_TELEGRAM_VERSION": "v0.7.0", "STUB_TELEGRAM_LOAD_OUTPUT": "Loaded image: wuwaterm-telegram:v0.7.0"},
    )
    assert result.returncode == 0, result.stderr
    curl_text = (install_root / "curl.log").read_text(encoding="utf-8")
    assert "/releases/download/v0.7.0/SHA256SUMS" in curl_text and "/releases/download/v0.7.0/image.oci.tar" in curl_text
    tg_root = install_root / "state-telegram"
    assert (tg_root / "image.version").read_text(encoding="utf-8").strip() == "v0.7.0"
    assert (tg_root / "image.ref").read_text(encoding="utf-8").strip() == "wuwaterm-telegram:v0.7.0"
    values = env_values(tg_root / "telegram.env")
    assert values["WUWATERM_CORE_MODE"] == "http" and values["WUWATERM_CORE_API_URL"] == "http://127.0.0.1:8788"
    assert values["WUWATERM_CORE_API_TOKEN"] == (tg_root / "device.token").read_text(encoding="utf-8").strip()
    log = docker_log(install_root)
    assert "--label org.wuwaterm.managed-by=setup.sh" in log and "--label com.docker.compose.service=wuwaterm-telegram" not in log
    assert f"-v {install_root / 'data'}:" not in log and f"-v {tg_root / 'state'}:/app/state:rw" in log
    assert "exec wuwaterm-telegram python -B -m wuwaterm_telegram.operations health" in log

    for name in ("curl.log", "docker.log"):
        (install_root / name).unlink()
    same = run_setup(
        install_root, "--with-telegram",
        env={"WUWATERM_TELEGRAM_VERSION": "v0.7.0", "STUB_PRODUCT_STATE": "running", "STUB_PRODUCT_MANAGED_BY": "setup.sh"},
    )
    assert same.returncode == 0 and "reusing the installed Telegram image wuwaterm-telegram:v0.7.0 (v0.7.0)" in same.stdout
    assert "SHA256SUMS" not in (install_root / "curl.log").read_text(encoding="utf-8")

    for name in ("curl.log", "docker.log"):
        (install_root / name).unlink()
    upgraded = run_setup(
        install_root, "--with-telegram",
        env={"WUWATERM_TELEGRAM_VERSION": "v0.8.0", "STUB_PRODUCT_STATE": "running",
             "STUB_PRODUCT_MANAGED_BY": "setup.sh", "STUB_TELEGRAM_LOAD_OUTPUT": "Loaded image: wuwaterm-telegram:v0.8.0"},
    )
    assert upgraded.returncode == 0
    assert "/releases/download/v0.8.0/SHA256SUMS" in (install_root / "curl.log").read_text(encoding="utf-8")
    assert (tg_root / "image.version").read_text(encoding="utf-8").strip() == "v0.8.0"
    assert (tg_root / "image.ref").read_text(encoding="utf-8").strip() == "wuwaterm-telegram:v0.8.0"


@pytest.mark.parametrize(("stub_env", "expected_error"), [
    ({"STUB_PRODUCT_STATE": "running"}, "not managed by deploy/setup.sh"),
    ({"STUB_PRODUCT_STATE": "exited"}, "not managed by deploy/setup.sh"),
    ({"STUB_PRODUCT_LABEL_IDS": "deploy-wuwaterm-telegram-1", "STUB_AUTO_PRODUCT_STATE": "running"}, "existing Compose-managed wuwaterm-telegram container"),
    ({"STUB_PRODUCT_LABEL_IDS": "deploy-wuwaterm-telegram-1", "STUB_AUTO_PRODUCT_STATE": "exited"}, "existing Compose-managed wuwaterm-telegram container"),
    ({"STUB_DOCKER_PS_FAIL": "1"}, "could not inspect existing Compose-managed wuwaterm-telegram containers via docker ps"),
])
def test_with_telegram_fails_closed_on_unmanaged_or_compose_container_without_rm(install_root, stub_env, expected_error):
    write_env(install_root, telegram_token="123456:stub-tg-secret")
    tg_pkg = write_telegram_package(install_root / "tg-pkg")
    result = run_setup(install_root, "--with-telegram", "--telegram-package", str(tg_pkg), env=stub_env)
    assert result.returncode == 1 and expected_error in result.stderr
    log = docker_log(install_root)
    assert "rm -f" not in log and "run -d --name wuwaterm-telegram" not in log
    assert not (install_root / "data" / "terms.db").exists()


def test_with_telegram_refuses_bad_checksum_before_data_build(install_root):
    write_env(install_root, telegram_token="123456:stub-tg-secret")
    bad_pkg = write_telegram_package(install_root / "bad-tg-pkg", bad_sum=True)
    result = run_setup(install_root, "--with-telegram", "--telegram-package", str(bad_pkg))
    assert result.returncode == 1 and "checksum does not match" in result.stderr
    assert not (install_root / "data" / "terms.db").exists() and "wuwaterm-builder" not in docker_log(install_root)


def test_with_telegram_refuses_unmoved_bot_state_before_data_build(install_root):
    write_env(install_root, telegram_token="123456:stub-tg-secret")
    tg_pkg = write_telegram_package(install_root / "tg-pkg")
    args = ("--with-telegram", "--telegram-package", str(tg_pkg))
    old = install_root / "data" / "chat_settings.json"
    old.parent.mkdir(exist_ok=True)
    old.write_text("{}", encoding="utf-8")

    refused = run_setup(install_root, *args)
    assert refused.returncode == 1
    assert "data/chat_settings.json" in refused.stderr and "state-telegram/state/" in refused.stderr
    assert not (install_root / "data" / "terms.db").exists() and "wuwaterm-builder" not in docker_log(install_root)

    state = install_root / "state-telegram" / "state"
    state.mkdir(parents=True, exist_ok=True)
    shutil.copy2(old, state / old.name)
    moved = run_setup(install_root, *args)
    assert moved.returncode == 0, moved.stderr
    assert "run -d --name wuwaterm-telegram" in docker_log(install_root)


def test_with_windows_issues_dedicated_token_and_prints_release_guidance(install_root):
    (install_root / "contracts").mkdir()
    shutil.copy2(ROOT / "contracts" / "products.json", install_root / "contracts" / "products.json")
    write_env(install_root)
    result = run_setup(install_root, "--with-windows")
    assert result.returncode == 0, result.stderr
    win_token_file = install_root / "state-api" / "windows-device.token"
    assert mode_of(win_token_file) == 0o600
    win_token = win_token_file.read_text(encoding="utf-8").strip()
    assert win_token.startswith("wtd1.dev-windows.") and win_token.rsplit(".", 1)[1] not in result.stdout
    assert "device issue --name windows --scopes translate,meta" in docker_log(install_root)
    snapshot = json.loads((ROOT / "contracts" / "products.json").read_text(encoding="utf-8"))
    win = next(p for p in snapshot["products"] if p["id"] == "windows")
    win_tag = win["release"]["tag"]
    win_zip = next(a for a in win["release"]["assets"] if a.endswith(".zip"))
    assert f"Windows desktop pairing ({win_tag})" in result.stdout
    assert win["release"]["url"] in result.stdout and win_zip in result.stdout
    assert win["release"]["asset_sha256"][win_zip] in result.stdout
    assert str(win_token_file) in result.stdout and "windows:      token ready" in result.stdout

    (install_root / "docker.log").unlink()
    again = run_setup(install_root, "--with-windows")
    assert again.returncode == 0 and win_token_file.read_text(encoding="utf-8").strip() == win_token
    assert "device issue" not in docker_log(install_root)


def test_with_all_combines_all_clients_with_isolated_tokens_and_state(install_root):
    (install_root / "contracts").mkdir()
    shutil.copy2(ROOT / "contracts" / "products.json", install_root / "contracts" / "products.json")
    write_env(install_root, telegram_token="123456:stub-all-tg-secret")
    web_pkg = write_web_package(install_root / "web-package", "manifest-root.json", WEB_ROOT_MANIFEST)
    tg_pkg = write_telegram_package(install_root / "tg-pkg")
    result = run_setup(
        install_root, "--with-all", "--web-origin", "https://wuwaterm.example",
        "--web-package", str(web_pkg), "--telegram-package", str(tg_pkg),
    )
    assert result.returncode == 0, result.stderr
    assert "123456:stub-all-tg-secret" not in result.stdout and "123456:stub-all-tg-secret" not in result.stderr
    first_tok = (install_root / "state-api" / "first-device.token").read_text(encoding="utf-8").strip()
    web_tok = (install_root / "state-web" / "device.token").read_text(encoding="utf-8").strip()
    tg_tok = (install_root / "state-telegram" / "device.token").read_text(encoding="utf-8").strip()
    win_tok = (install_root / "state-api" / "windows-device.token").read_text(encoding="utf-8").strip()
    assert len({first_tok, web_tok, tg_tok, win_tok}) == 4
    for tok_file in (
        install_root / "state-api" / "first-device.token", install_root / "state-web" / "device.token",
        install_root / "state-telegram" / "device.token", install_root / "state-api" / "windows-device.token",
        install_root / "state-web" / "web.env", install_root / "state-telegram" / "telegram.env",
    ):
        assert mode_of(tok_file) == 0o600
    for state_dir in (
        install_root / "state-api", install_root / "state-web", install_root / "state-web" / "data",
        install_root / "state-telegram", install_root / "state-telegram" / "state",
    ):
        assert mode_of(state_dir) == 0o700
    log = docker_log(install_root)
    for expected in (
        "up -d --no-build wuwaterm-api", "run -d --name wuwaterm-web", "run -d --name wuwaterm-telegram",
        "device issue --name setup --scopes translate,meta", "device issue --name web --scopes translate,meta",
        "device issue --name telegram --scopes translate,meta", "device issue --name windows --scopes translate,meta",
    ):
        assert expected in log

    (install_root / "docker.log").unlink()
    again = run_setup(
        install_root, "--with-all", "--web-origin", "https://wuwaterm.example", "--web-package", str(web_pkg)
    )
    assert again.returncode == 0
    again_log = docker_log(install_root)
    assert "wuwaterm-builder" not in again_log and "device issue" not in again_log
    assert (install_root / "state-api" / "windows-device.token").read_text(encoding="utf-8").strip() == win_tok
    assert (install_root / "state-telegram" / "device.token").read_text(encoding="utf-8").strip() == tg_tok


@pytest.mark.parametrize(("args", "check_v0160"), [
    (["--with-legacy-bot"], True),
    (["--with-telegram", "--with-legacy-bot"], False),
])
def test_with_legacy_bot_is_rejected_as_retired(install_root, args, check_v0160):
    write_env(install_root, telegram_token="123456:stub-token")
    refused = run_setup(install_root, *args)
    assert refused.returncode == 2 and "--with-legacy-bot has been removed" in refused.stderr
    if check_v0160:
        assert "--with-telegram" in refused.stderr and "v0.16.0" in refused.stderr
    assert docker_log(install_root) == ""


def test_telegram_dir_is_rejected_as_retired(install_root):
    write_env(install_root, telegram_token="123456:stub-token")
    for args in (("--telegram-dir", "/tmp/checkout"), ("--telegram-dir=/tmp/checkout",)):
        refused = run_setup(install_root, *args)
        assert refused.returncode == 2 and "--telegram-dir has been removed" in refused.stderr
    assert docker_log(install_root) == ""


def test_with_web_without_a_package_stops_before_building_data(install_root):
    write_env(install_root)

    result = run_setup(
        install_root, "--with-web", "--web-origin", "https://wuwaterm.example",
        env={"STUB_CURL_FAIL_MATCH": "manifest-root.json"},
    )
    assert result.returncode == 1 and "no published WuwaTerm-Web package" in result.stderr
    assert not (install_root / "data" / "terms.db").exists()
    log = docker_log(install_root)
    assert "wuwaterm-builder" not in log and "wuwaterm-api" not in log


def test_with_web_needs_the_external_origin(install_root):
    write_env(install_root)
    package = write_web_package(install_root / "web-package", "manifest-root.json", WEB_ROOT_MANIFEST)
    result = run_setup(install_root, "--with-web", "--web-package", str(package))
    assert result.returncode == 1 and "--web-origin" in result.stderr
    assert not (install_root / "data" / "terms.db").exists() and "run -d --name wuwaterm-web" not in docker_log(install_root)


def test_with_web_local_package_writes_private_credentials(install_root):
    write_env(install_root)
    package = write_web_package(install_root / "web-package", "manifest-root.json", WEB_ROOT_MANIFEST)
    result = run_setup(install_root, "--with-web", "--web-package", str(package), "--web-origin", "https://wuwaterm.example")
    assert result.returncode == 0, result.stderr
    assert mode_of(install_root / "state-web" / "web.env") == 0o600
    values = web_env_values(install_root)
    assert set(values) == {
        "WUWATERM_RUNTIME_MODE", "WUWATERM_WEB_ORIGIN", "WUWATERM_WEB_EDGE_SECRET",
        "WUWATERM_WEB_BASE_PATH", "WUWATERM_API_BASE_URL", "WUWATERM_SITE_DEVICE_TOKEN",
        "WUWATERM_TRANSLATION_ENABLED", "WUWATERM_LOCAL_DB_PATH",
    }
    assert values["WUWATERM_RUNTIME_MODE"] == "selfhost" and values["WUWATERM_WEB_ORIGIN"] == "https://wuwaterm.example"
    assert values["WUWATERM_WEB_BASE_PATH"] == "" and values["WUWATERM_TRANSLATION_ENABLED"] == "true"
    assert values["WUWATERM_API_BASE_URL"] == "http://127.0.0.1:8788"
    assert values["WUWATERM_LOCAL_DB_PATH"] == "/var/lib/wuwaterm-web/pool.sqlite3"
    assert values["WUWATERM_SITE_DEVICE_TOKEN"].startswith("wtd1.dev-web.")
    edge = values["WUWATERM_WEB_EDGE_SECRET"]
    assert re.fullmatch(r"[A-Za-z0-9_-]{32,128}", edge) and edge not in result.stdout and edge not in result.stderr
    assert "wtd1.dev-web." in (install_root / "state-web" / "device.token").read_text(encoding="utf-8")
    log = docker_log(install_root)
    for expected in (
        "device issue --name web --scopes translate,meta", "run -d --name wuwaterm-web",
        f"-v {package / 'bundle'}:/app:ro", f"-v {install_root / 'state-web' / 'data'}:/var/lib/wuwaterm-web:rw",
        "PORT=3000", "sh -c node start.mjs",
    ):
        assert expected in log
    assert not (package / "bundle" / "data").exists() and mode_of(install_root / "state-web" / "data") == 0o700
    curl_log = (install_root / "curl.log").read_text(encoding="utf-8")
    assert "-H @-" in curl_log and "-o /dev/null http://127.0.0.1:3000/" in curl_log
    assert "http://127.0.0.1:3000/api/pool" in curl_log and edge not in curl_log


def test_web_env_with_the_old_app_data_path_gets_its_mountpoint(install_root):
    write_env(install_root)
    package = write_web_package(install_root / "web-package", "manifest-root.json", WEB_ROOT_MANIFEST)
    state = install_root / "state-web"
    state.mkdir()
    (state / "web.env").write_text(
        "WUWATERM_RUNTIME_MODE=selfhost\nWUWATERM_WEB_ORIGIN=https://wuwaterm.example\n"
        f"WUWATERM_WEB_EDGE_SECRET={'b' * 64}\nWUWATERM_WEB_BASE_PATH=\n"
        "WUWATERM_API_BASE_URL=http://127.0.0.1:8788\nWUWATERM_SITE_DEVICE_TOKEN=wtd1.dev123.secret\n"
        "WUWATERM_TRANSLATION_ENABLED=true\nWUWATERM_LOCAL_DB_PATH=/app/data/pool.sqlite3\n",
        encoding="utf-8",
    )
    result = run_setup(install_root, "--with-web", "--web-package", str(package), "--web-origin", "https://wuwaterm.example")
    assert result.returncode == 0, result.stderr
    log = docker_log(install_root)
    assert f"-v {package / 'bundle'}:/app:ro" in log and f"-v {install_root / 'state-web' / 'data'}:/app/data:rw" in log
    assert (package / "bundle" / "data").is_dir() and "WUWATERM_LOCAL_DB_PATH=/app/data/pool.sqlite3" in (state / "web.env").read_text(encoding="utf-8")


def test_web_env_with_a_relative_database_path_is_refused(install_root):
    write_env(install_root)
    package = write_web_package(install_root / "web-package", "manifest-root.json", WEB_ROOT_MANIFEST)
    state = install_root / "state-web"
    state.mkdir()
    (state / "web.env").write_text(
        f"WUWATERM_WEB_ORIGIN=https://wuwaterm.example\nWUWATERM_WEB_EDGE_SECRET={'b' * 64}\n"
        "WUWATERM_WEB_BASE_PATH=\nWUWATERM_LOCAL_DB_PATH=pool.sqlite3\n",
        encoding="utf-8",
    )
    result = run_setup(install_root, "--with-web", "--web-package", str(package), "--web-origin", "https://wuwaterm.example")
    assert result.returncode == 1 and "WUWATERM_LOCAL_DB_PATH" in result.stderr and "must be an absolute path" in result.stderr
    assert "run -d --name wuwaterm-web" not in docker_log(install_root)


def test_web_package_archive_with_the_published_layout(install_root):
    write_env(install_root)
    package = write_web_package(install_root / "web-archive-src", "manifest-root.json", WEB_ROOT_MANIFEST)
    archive = install_root / "wuwaterm-web-v0.1.0-linux-x64-root.tar.gz"
    subprocess.run(["tar", "-czf", str(archive), "-C", str(package), "bundle"], check=True)
    result = run_setup(install_root, "--web-package", str(archive), "--web-origin", "https://wuwaterm.example")
    assert result.returncode == 0, result.stderr
    extracted = install_root / "state-web" / "package" / "bundle"
    assert (extracted / "start.mjs").exists() and f"-v {extracted}:/app:ro" in docker_log(install_root)

    (install_root / "curl.log").unlink()
    again = run_setup(install_root, "--with-web")
    assert again.returncode == 0 and "reusing the installed Web package" in again.stdout
    assert not (install_root / "state-web" / "manifest-root.json").exists()
    assert "releases/latest" not in (install_root / "curl.log").read_text(encoding="utf-8")


def test_broken_web_archive_keeps_the_installed_package(install_root):
    write_env(install_root)
    package = write_web_package(install_root / "web-package", "manifest-root.json", WEB_ROOT_MANIFEST)
    first = run_setup(
        install_root, "--with-web", "--web-package", str(web_archive(install_root, package, "web.tar.gz")),
        "--web-origin", "https://wuwaterm.example",
    )
    assert first.returncode == 0, first.stderr
    installed = install_root / "state-web" / "package"
    before = file_tree(installed)

    broken = install_root / "broken.tar.gz"
    broken.write_bytes(b"not a tar archive")
    second = run_setup(
        install_root, "--with-web", "--web-package", str(broken), "--web-origin", "https://wuwaterm.example"
    )

    assert second.returncode == 1 and "could not extract" in second.stderr
    assert file_tree(installed) == before
    assert list((install_root / "state-web").glob(".package-*")) == []


def test_web_archive_for_another_prefix_keeps_the_installed_package(install_root):
    write_env(install_root)
    package = write_web_package(install_root / "web-package", "manifest-root.json", WEB_ROOT_MANIFEST)
    first = run_setup(
        install_root, "--with-web", "--web-package", str(web_archive(install_root, package, "web.tar.gz")),
        "--web-origin", "https://wuwaterm.example",
    )
    assert first.returncode == 0, first.stderr
    installed = install_root / "state-web" / "package"
    before = file_tree(installed)

    prefix = write_web_package(install_root / "web-prefix-package", "manifest-prefix.json", WEB_PREFIX_MANIFEST)
    second = run_setup(
        install_root, "--with-web", "--web-package", str(web_archive(install_root, prefix, "prefix.tar.gz")),
        "--web-origin", "https://wuwaterm.example",
    )

    assert second.returncode == 1 and "built for base path /private" in second.stderr
    assert file_tree(installed) == before
    assert list((install_root / "state-web").glob(".package-*")) == []


def test_valid_web_archive_replaces_the_installed_package(install_root):
    write_env(install_root)
    package = write_web_package(install_root / "web-package", "manifest-root.json", WEB_ROOT_MANIFEST)
    first = run_setup(
        install_root, "--with-web", "--web-package", str(web_archive(install_root, package, "web.tar.gz")),
        "--web-origin", "https://wuwaterm.example",
    )
    assert first.returncode == 0, first.stderr
    installed = install_root / "state-web" / "package"

    (package / "bundle" / "server.js").write_text("// replacement server\n", encoding="utf-8")
    update = web_archive(install_root, package, "update.tar.gz")
    # The archive sits inside the package it replaces, so the old directory
    # may only be moved away after the extraction succeeded.
    shutil.copy2(update, installed / "update.tar.gz")
    second = run_setup(
        install_root, "--with-web", "--web-package", str(installed / "update.tar.gz"),
        "--web-origin", "https://wuwaterm.example",
    )

    assert second.returncode == 0, second.stderr
    assert (installed / "bundle" / "server.js").read_text(encoding="utf-8") == "// replacement server\n"
    assert not (installed / "update.tar.gz").exists()
    assert f"-v {installed / 'bundle'}:/app:ro" in docker_log(install_root)
    assert list((install_root / "state-web").glob(".package-*")) == []


def test_web_reinstall_updates_origin_and_prefix_and_keeps_credentials(install_root):
    write_env(install_root)
    root_package = write_web_package(install_root / "web-root-pkg", "manifest-root.json", WEB_ROOT_MANIFEST)
    root_archive = web_archive(install_root, root_package, "root.tar.gz")
    first = run_setup(
        install_root, "--with-web", "--web-package", str(root_archive),
        "--web-origin", "https://old.example",
    )
    assert first.returncode == 0, first.stderr
    state = install_root / "state-web"
    env_path = state / "web.env"
    before = env_path.read_text(encoding="utf-8")
    assert "WUWATERM_WEB_ORIGIN=https://old.example\n" in before
    assert "WUWATERM_WEB_BASE_PATH=\n" in before
    # Web auth credentials and operator settings added after the first install
    # must survive a later origin/prefix change byte for byte.
    before += (
        "# operator settings\n"
        "WUWATERM_WEB_AUTH_SECRET=existing-auth-secret-value\n"
        "WUWATERM_WEB_PASSWORD_HASH=$2b$12$existing-hash-value\n"
        "WUWATERM_OPERATOR_SETTING=keep-me\n"
    )
    env_path.write_text(before, encoding="utf-8")
    env_path.chmod(0o640)
    old_values = web_env_values(install_root)
    old_device = (state / "device.token").read_text(encoding="utf-8")

    # A root package cannot satisfy the /private prefix, and the refusal must
    # happen before web.env or the installed package changes.
    mismatch = run_setup(
        install_root, "--with-web", "--web-package", str(root_archive),
        "--web-prefix", "/private", "--web-origin", "https://new.example",
    )
    assert mismatch.returncode == 1 and "built for base path" in mismatch.stderr
    assert env_path.read_text(encoding="utf-8") == before
    assert mode_of(env_path) == 0o640

    prefix_package = write_web_package(install_root / "web-prefix-pkg", "manifest-prefix.json", WEB_PREFIX_MANIFEST)
    prefix_archive = web_archive(install_root, prefix_package, "prefix.tar.gz")
    second = run_setup(
        install_root, "--with-web", "--web-package", str(prefix_archive),
        "--web-prefix", "/private", "--web-origin", "https://new.example",
    )
    assert second.returncode == 0, second.stderr
    assert mode_of(env_path) == 0o640
    expected_prefix = before.replace(
        "WUWATERM_WEB_ORIGIN=https://old.example\n",
        "WUWATERM_WEB_ORIGIN=https://new.example\n",
    ).replace(
        "WUWATERM_WEB_BASE_PATH=\n",
        "WUWATERM_WEB_BASE_PATH=/private\n",
    )
    assert env_path.read_text(encoding="utf-8") == expected_prefix
    values = web_env_values(install_root)
    assert values["WUWATERM_WEB_EDGE_SECRET"] == old_values["WUWATERM_WEB_EDGE_SECRET"]
    assert values["WUWATERM_SITE_DEVICE_TOKEN"] == old_values["WUWATERM_SITE_DEVICE_TOKEN"]
    assert values["WUWATERM_WEB_AUTH_SECRET"] == "existing-auth-secret-value"
    assert values["WUWATERM_WEB_PASSWORD_HASH"] == "$2b$12$existing-hash-value"
    assert values["WUWATERM_OPERATOR_SETTING"] == "keep-me"
    assert (state / "device.token").read_text(encoding="utf-8") == old_device
    assert list(state.glob("web.env.*")) == []
    assert list(state.glob(".package-*")) == []
    curl_log = (install_root / "curl.log").read_text(encoding="utf-8")
    assert "http://127.0.0.1:3000/private/" in curl_log
    assert "http://127.0.0.1:3000/private/api/pool" in curl_log

    # Re-running without --web-prefix inherits /private from web.env and keeps
    # the installed prefix package, so an origin-only change stays prefixed.
    (install_root / "curl.log").unlink()
    origin_only = run_setup(
        install_root, "--with-web", "--web-origin", "https://origin.example",
    )
    assert origin_only.returncode == 0, origin_only.stderr
    origin_expected = expected_prefix.replace(
        "WUWATERM_WEB_ORIGIN=https://new.example\n",
        "WUWATERM_WEB_ORIGIN=https://origin.example\n",
    )
    assert env_path.read_text(encoding="utf-8") == origin_expected
    assert web_env_values(install_root)["WUWATERM_WEB_BASE_PATH"] == "/private"
    curl_log = (install_root / "curl.log").read_text(encoding="utf-8")
    assert "http://127.0.0.1:3000/private/" in curl_log
    assert "http://127.0.0.1:3000/private/api/pool" in curl_log

    # Switching back from /private to the root path requires an explicit
    # --web-prefix / (or "") with a matching root package.
    third = run_setup(
        install_root, "--with-web", "--web-package", str(root_archive),
        "--web-prefix", "/", "--web-origin", "https://final.example",
    )
    assert third.returncode == 0, third.stderr
    final_expected = origin_expected.replace(
        "WUWATERM_WEB_ORIGIN=https://origin.example\n",
        "WUWATERM_WEB_ORIGIN=https://final.example\n",
    ).replace(
        "WUWATERM_WEB_BASE_PATH=/private\n",
        "WUWATERM_WEB_BASE_PATH=\n",
    )
    assert env_path.read_text(encoding="utf-8") == final_expected
    assert mode_of(env_path) == 0o640
    final_values = web_env_values(install_root)
    assert final_values["WUWATERM_WEB_EDGE_SECRET"] == old_values["WUWATERM_WEB_EDGE_SECRET"]
    assert final_values["WUWATERM_WEB_AUTH_SECRET"] == "existing-auth-secret-value"
    assert list(state.glob(".package-*")) == []

    # The empty-string spelling also clears the prefix explicitly.
    fourth = run_setup(
        install_root, "--with-web", "--web-package", str(prefix_archive),
        "--web-prefix", "/private", "--web-origin", "https://final.example",
    )
    assert fourth.returncode == 0, fourth.stderr
    assert web_env_values(install_root)["WUWATERM_WEB_BASE_PATH"] == "/private"
    fifth = run_setup(
        install_root, "--with-web", "--web-package", str(root_archive),
        "--web-prefix", "", "--web-origin", "https://final.example",
    )
    assert fifth.returncode == 0, fifth.stderr
    assert env_path.read_text(encoding="utf-8") == final_expected
    assert mode_of(env_path) == 0o640
    assert list(state.glob(".package-*")) == []


@pytest.mark.parametrize(
    ("start_variant", "target_variant", "target_prefix"),
    [("root", "prefix", "/private"), ("prefix", "root", "/")],
)
def test_web_variant_switch_without_package_fetches_matching_release(
    install_root, start_variant, target_variant, target_prefix
):
    write_env(install_root)
    start_manifest = WEB_ROOT_MANIFEST if start_variant == "root" else WEB_PREFIX_MANIFEST
    start_package = write_web_package(install_root / "web-start", f"manifest-{start_variant}.json", start_manifest)
    start_args = [
        "--with-web", "--web-package", str(web_archive(install_root, start_package, "start.tar.gz")),
        "--web-origin", "https://wuwaterm.example",
    ]
    if start_variant == "prefix":
        start_args += ["--web-prefix", "/private"]
    first = run_setup(install_root, *start_args)
    assert first.returncode == 0, first.stderr

    release_tag = _recorded_tags()["web"]
    release_dir = install_root / "web-release"
    write_web_release(release_dir, install_root / "web-release-src", target_variant, release_tag)
    (install_root / "curl.log").unlink()

    second = run_setup(
        install_root, "--with-web", "--web-prefix", target_prefix,
        "--web-origin", "https://wuwaterm.example",
        env={"STUB_CURL_DIR": str(release_dir)},
    )
    assert second.returncode == 0, second.stderr
    expected_prefix = "" if target_variant == "root" else "/private"
    assert web_env_values(install_root)["WUWATERM_WEB_BASE_PATH"] == expected_prefix
    state = install_root / "state-web"
    installed = state / "package"
    build_info = json.loads((installed / "bundle" / "BUILD-INFO.json").read_text(encoding="utf-8"))
    assert build_info["base_path"] == expected_prefix and build_info["tag"] == release_tag
    curl_log = (install_root / "curl.log").read_text(encoding="utf-8")
    assert f"/releases/download/{release_tag}/manifest-{target_variant}.json" in curl_log
    assert f"/releases/download/{release_tag}/SHA256SUMS-{target_variant}" in curl_log
    assert f"manifest-{start_variant}.json" not in curl_log
    assert f"-v {installed / 'bundle'}:/app:ro" in docker_log(install_root)
    assert list(state.glob(".package-*")) == []


def test_web_failed_upgrade_keeps_previous_package_backup(install_root):
    write_env(install_root)
    start_package = write_web_package(install_root / "web-start", "manifest-root.json", WEB_ROOT_MANIFEST)
    first = run_setup(
        install_root, "--with-web",
        "--web-package", str(web_archive(install_root, start_package, "start.tar.gz")),
        "--web-origin", "https://wuwaterm.example",
    )
    assert first.returncode == 0, first.stderr
    state = install_root / "state-web"
    before = file_tree(state / "package")

    release_dir = install_root / "web-release"
    release_tag = _recorded_tags()["web"]
    write_web_release(release_dir, install_root / "web-release-src", "prefix", release_tag)
    sleep_stub = install_root / "bin" / "sleep"
    sleep_stub.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    sleep_stub.chmod(0o755)
    failed = run_setup(
        install_root, "--with-web", "--web-prefix", "/private",
        "--web-origin", "https://wuwaterm.example",
        env={"STUB_CURL_DIR": str(release_dir), "STUB_CURL_FAIL_MATCH": "127.0.0.1:3000"},
    )
    assert failed.returncode == 1 and "did not serve an authenticated page" in failed.stderr
    backups = sorted(state.glob(".package-prev.*"))
    assert len(backups) == 1
    assert file_tree(backups[0] / "package") == before
    assert f"{backups[0]}/package" in failed.stderr
    installed = json.loads((state / "package" / "bundle" / "BUILD-INFO.json").read_text(encoding="utf-8"))
    assert installed["base_path"] == "/private"


@pytest.mark.parametrize("failure", ["network", "checksum", "corrupt"])
def test_web_variant_switch_failure_keeps_installed_package(install_root, failure):
    import hashlib

    write_env(install_root)
    start_package = write_web_package(install_root / "web-start", "manifest-root.json", WEB_ROOT_MANIFEST)
    first = run_setup(
        install_root, "--with-web",
        "--web-package", str(web_archive(install_root, start_package, "start.tar.gz")),
        "--web-origin", "https://wuwaterm.example",
    )
    assert first.returncode == 0, first.stderr
    state = install_root / "state-web"
    before_package = file_tree(state / "package")
    before_env = (state / "web.env").read_text(encoding="utf-8")

    release_dir = install_root / "web-release"
    release_tag = _recorded_tags()["web"]
    manifest = write_web_release(release_dir, install_root / "web-release-src", "prefix", release_tag)
    env = {"STUB_CURL_DIR": str(release_dir)}
    if failure == "network":
        env["STUB_CURL_FAIL_MATCH"] = "manifest-prefix.json"
    elif failure == "checksum":
        sums = release_dir / "SHA256SUMS-prefix"
        lines = sums.read_text(encoding="utf-8").splitlines()
        _digest, name = lines[-1].split("  ", 1)
        lines[-1] = f"{'0' * 64}  {name}"
        sums.write_text("\n".join(lines) + "\n", encoding="utf-8")
    else:
        archive = release_dir / manifest["archive"]["name"]
        archive.write_bytes(b"not a tar archive")
        manifest["archive"]["sha256"] = hashlib.sha256(archive.read_bytes()).hexdigest()
        manifest_path = release_dir / "manifest-prefix.json"
        manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
        (release_dir / "SHA256SUMS-prefix").write_text(
            f"{hashlib.sha256(manifest_path.read_bytes()).hexdigest()}  manifest-prefix.json\n"
            f"{manifest['archive']['sha256']}  {archive.name}\n",
            encoding="utf-8",
        )
    failed = run_setup(
        install_root, "--with-web", "--web-prefix", "/private",
        "--web-origin", "https://wuwaterm.example", env=env,
    )
    assert failed.returncode == 1
    if failure == "network":
        assert "no published WuwaTerm-Web package was found" in failed.stderr
    elif failure == "checksum":
        assert "checksum does not match" in failed.stderr
    else:
        assert "could not extract" in failed.stderr
    assert file_tree(state / "package") == before_package
    assert (state / "web.env").read_text(encoding="utf-8") == before_env
    assert list(state.glob(".package-*")) == []


def test_explicit_web_version_upgrade_replaces_installed_and_same_tag_reuses(install_root):
    write_env(install_root)
    start_package = write_web_package(install_root / "web-start", "manifest-root.json", WEB_ROOT_MANIFEST)
    first = run_setup(
        install_root, "--with-web",
        "--web-package", str(web_archive(install_root, start_package, "start.tar.gz")),
        "--web-origin", "https://wuwaterm.example",
    )
    assert first.returncode == 0, first.stderr
    state = install_root / "state-web"
    installed = state / "package"
    def installed_tag():
        return json.loads((installed / "bundle" / "BUILD-INFO.json").read_text(encoding="utf-8"))["tag"]
    assert installed_tag() == "v0.1.0"

    release_dir = install_root / "web-release-v0.2.0"
    write_web_release(release_dir, install_root / "web-release-src", "root", "v0.2.0")
    (install_root / "curl.log").unlink()
    upgraded = run_setup(
        install_root, "--with-web", "--web-origin", "https://wuwaterm.example",
        env={"WUWATERM_WEB_VERSION": "v0.2.0", "STUB_CURL_DIR": str(release_dir)},
    )
    assert upgraded.returncode == 0, upgraded.stderr
    assert installed_tag() == "v0.2.0"
    curl_log = (install_root / "curl.log").read_text(encoding="utf-8")
    assert "/releases/download/v0.2.0/manifest-root.json" in curl_log
    assert list(state.glob(".package-*")) == []

    (install_root / "curl.log").unlink()
    reused = run_setup(
        install_root, "--with-web", "--web-origin", "https://wuwaterm.example",
        env={"WUWATERM_WEB_VERSION": "v0.2.0"},
    )
    assert reused.returncode == 0, reused.stderr
    assert "reusing the installed Web package" in reused.stdout
    assert "releases/" not in (install_root / "curl.log").read_text(encoding="utf-8")

    latest_dir = install_root / "web-release-latest"
    write_web_release(latest_dir, install_root / "web-release-latest-src", "root", "v0.18.0")
    write_releases_api(latest_dir, [release_entry("web-v0.18.0")])
    (install_root / "curl.log").unlink()
    latest = run_setup(
        install_root, "--with-web", "--web-origin", "https://wuwaterm.example",
        env={"WUWATERM_WEB_VERSION": "latest", "STUB_CURL_DIR": str(latest_dir)},
    )
    assert latest.returncode == 0, latest.stderr
    assert installed_tag() == "v0.18.0"
    latest_log = (install_root / "curl.log").read_text(encoding="utf-8")
    assert "api.github.com/repos/My-Denia/WuwaTerm/releases?per_page=100&page=1" in latest_log
    assert "https://github.com/My-Denia/WuwaTerm/releases/download/web-v0.18.0/manifest-root.json" in latest_log
    assert "/releases/latest/download" not in latest_log


def test_failed_web_manifest_checksum_keeps_installed_manifest_and_offline_reuse(install_root):
    write_env(install_root)
    state = install_root / "state-web"
    release_tag = _recorded_tags()["web"]
    first_release = install_root / "web-release-first"
    write_web_release(
        first_release, install_root / "web-release-first-src", "root", release_tag,
        start="node start.mjs --original", port="3100",
    )
    first = run_setup(
        install_root, "--with-web", "--web-origin", "https://wuwaterm.example",
        env={"STUB_CURL_DIR": str(first_release)},
    )
    assert first.returncode == 0, first.stderr
    assert "PORT=3100" in docker_log(install_root) and "sh -c node start.mjs --original" in docker_log(install_root)
    original_manifest = (state / "manifest-root.json").read_bytes()
    original_package = file_tree(state / "package")
    original_state_entries = sorted(path.name for path in state.iterdir())

    tampered_release = install_root / "web-release-tampered"
    tampered = write_web_release(
        tampered_release, install_root / "web-release-tampered-src", "root", "v0.2.0",
        start="node pwned.mjs", port="3999",
    )
    tampered["start"] = "node pwned.mjs --tampered"
    tampered["port"] = "3999"
    (tampered_release / "manifest-root.json").write_text(
        json.dumps(tampered, indent=2) + "\n", encoding="utf-8"
    )

    failed = run_setup(
        install_root, "--with-web", "--web-origin", "https://wuwaterm.example",
        env={"WUWATERM_WEB_VERSION": "v0.2.0", "STUB_CURL_DIR": str(tampered_release)},
    )
    assert failed.returncode == 1 and "manifest checksum does not match" in failed.stderr
    assert (state / "manifest-root.json").read_bytes() == original_manifest
    assert file_tree(state / "package") == original_package
    assert sorted(path.name for path in state.iterdir()) == original_state_entries

    for name in ("curl.log", "docker.log"):
        (install_root / name).unlink()
    reused = run_setup(install_root, "--with-web", "--web-origin", "https://wuwaterm.example")
    assert reused.returncode == 0, reused.stderr
    assert "reusing the installed Web package" in reused.stdout
    log = docker_log(install_root)
    assert "PORT=3100" in log and "sh -c node start.mjs --original" in log
    assert "pwned" not in log and "PORT=3999" not in log
    assert "releases/" not in (install_root / "curl.log").read_text(encoding="utf-8")


@pytest.mark.parametrize("damage", ["invalid-json", "missing-base-path", "dangling-symlink"])
def test_web_unreadable_build_info_refetches_release(install_root, damage):
    write_env(install_root)
    start_package = write_web_package(install_root / "web-start", "manifest-root.json", WEB_ROOT_MANIFEST)
    first = run_setup(
        install_root, "--with-web",
        "--web-package", str(web_archive(install_root, start_package, "start.tar.gz")),
        "--web-origin", "https://wuwaterm.example",
    )
    assert first.returncode == 0, first.stderr
    state = install_root / "state-web"
    build_info = state / "package" / "bundle" / "BUILD-INFO.json"
    if damage == "invalid-json":
        build_info.write_text("{broken", encoding="utf-8")
    elif damage == "missing-base-path":
        build_info.write_text("{}\n", encoding="utf-8")
    else:
        build_info.unlink()
        build_info.symlink_to(install_root / "missing-build-info.json")

    release_tag = _recorded_tags()["web"]
    release_dir = install_root / "web-release"
    write_web_release(release_dir, install_root / "web-release-src", "root", release_tag)
    (install_root / "curl.log").unlink()
    refetched = run_setup(
        install_root, "--with-web", "--web-origin", "https://wuwaterm.example",
        env={"STUB_CURL_DIR": str(release_dir)},
    )
    assert refetched.returncode == 0, refetched.stderr
    assert f"/releases/download/{release_tag}/manifest-root.json" in (install_root / "curl.log").read_text(encoding="utf-8")
    installed = json.loads(build_info.read_text(encoding="utf-8"))
    assert installed["base_path"] == "" and installed["tag"] == release_tag
    assert sorted(state.glob(".package-*")) == []


def test_web_missing_build_info_falls_back_to_web_env_prefix(install_root):
    write_env(install_root)
    start_package = write_web_package(install_root / "web-start", "manifest-root.json", WEB_ROOT_MANIFEST)
    first = run_setup(
        install_root, "--with-web",
        "--web-package", str(web_archive(install_root, start_package, "start.tar.gz")),
        "--web-origin", "https://wuwaterm.example",
    )
    assert first.returncode == 0, first.stderr
    state = install_root / "state-web"
    (state / "package" / "bundle" / "BUILD-INFO.json").unlink()
    before_root_package = file_tree(state / "package")

    (install_root / "curl.log").unlink()
    reused = run_setup(install_root, "--with-web", "--web-origin", "https://wuwaterm.example")
    assert reused.returncode == 0, reused.stderr
    assert "reusing the installed Web package" in reused.stdout
    assert "releases/" not in (install_root / "curl.log").read_text(encoding="utf-8")
    assert file_tree(state / "package") == before_root_package

    release_tag = _recorded_tags()["web"]
    release_dir = install_root / "web-release"
    write_web_release(release_dir, install_root / "web-release-src", "prefix", release_tag)
    (install_root / "curl.log").unlink()
    switched = run_setup(
        install_root, "--with-web", "--web-prefix", "/private",
        "--web-origin", "https://wuwaterm.example",
        env={"STUB_CURL_DIR": str(release_dir)},
    )
    assert switched.returncode == 0, switched.stderr
    assert f"/releases/download/{release_tag}/manifest-prefix.json" in (install_root / "curl.log").read_text(encoding="utf-8")
    assert web_env_values(install_root)["WUWATERM_WEB_BASE_PATH"] == "/private"
    installed = json.loads((state / "package" / "bundle" / "BUILD-INFO.json").read_text(encoding="utf-8"))
    assert installed["base_path"] == "/private"


def test_web_missing_build_info_falls_back_to_sole_manifest_variant(install_root):
    write_env(install_root)
    start_package = write_web_package(install_root / "web-start", "manifest-root.json", WEB_ROOT_MANIFEST)
    first = run_setup(
        install_root, "--with-web",
        "--web-package", str(web_archive(install_root, start_package, "start.tar.gz")),
        "--web-origin", "https://wuwaterm.example",
    )
    assert first.returncode == 0, first.stderr
    state = install_root / "state-web"
    (state / "package" / "bundle" / "BUILD-INFO.json").unlink()
    env_path = state / "web.env"
    env_path.write_text(
        env_path.read_text(encoding="utf-8").replace("WUWATERM_WEB_BASE_PATH=\n", ""),
        encoding="utf-8",
    )
    (state / "manifest-root.json").write_text(json.dumps(WEB_ROOT_MANIFEST, indent=2) + "\n", encoding="utf-8")

    (install_root / "curl.log").unlink()
    reused = run_setup(install_root, "--with-web", "--web-origin", "https://wuwaterm.example")
    assert reused.returncode == 0, reused.stderr
    assert "reusing the installed Web package" in reused.stdout
    assert "releases/" not in (install_root / "curl.log").read_text(encoding="utf-8")

    release_tag = _recorded_tags()["web"]
    release_dir = install_root / "web-release"
    write_web_release(release_dir, install_root / "web-release-src", "prefix", release_tag)
    (install_root / "curl.log").unlink()
    switched = run_setup(
        install_root, "--with-web", "--web-prefix", "/private",
        "--web-origin", "https://wuwaterm.example",
        env={"STUB_CURL_DIR": str(release_dir)},
    )
    assert switched.returncode == 0, switched.stderr
    assert f"/releases/download/{release_tag}/manifest-prefix.json" in (install_root / "curl.log").read_text(encoding="utf-8")
    assert web_env_values(install_root)["WUWATERM_WEB_BASE_PATH"] == "/private"


def test_installed_web_empty_tag_falls_back_to_version(install_root):
    write_env(install_root)
    start_package = write_web_package(install_root / "web-start", "manifest-root.json", WEB_ROOT_MANIFEST)
    first = run_setup(
        install_root, "--with-web",
        "--web-package", str(web_archive(install_root, start_package, "start.tar.gz")),
        "--web-origin", "https://wuwaterm.example",
    )
    assert first.returncode == 0, first.stderr
    build_info = install_root / "state-web" / "package" / "bundle" / "BUILD-INFO.json"
    data = json.loads(build_info.read_text(encoding="utf-8"))
    data["tag"] = ""
    data["version"] = "0.1.0"
    build_info.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")

    (install_root / "curl.log").unlink()
    reused = run_setup(
        install_root, "--with-web", "--web-origin", "https://wuwaterm.example",
        env={"WUWATERM_WEB_VERSION": "v0.1.0"},
    )
    assert reused.returncode == 0, reused.stderr
    assert "reusing the installed Web package" in reused.stdout
    assert "releases/" not in (install_root / "curl.log").read_text(encoding="utf-8")


def test_symlinked_web_env_is_refused_without_rewriting(install_root):
    write_env(install_root)
    package = write_web_package(install_root / "web-package", "manifest-root.json", WEB_ROOT_MANIFEST)
    state = install_root / "state-web"
    state.mkdir()
    real_env = install_root / "real-web.env"
    original = (
        "WUWATERM_RUNTIME_MODE=selfhost\n"
        "WUWATERM_WEB_ORIGIN=https://old.example\n"
        f"WUWATERM_WEB_EDGE_SECRET={'b' * 64}\n"
        "WUWATERM_WEB_BASE_PATH=\n"
    )
    real_env.write_text(original, encoding="utf-8")
    real_env.chmod(0o600)
    (state / "web.env").symlink_to(real_env)

    result = run_setup(
        install_root, "--with-web", "--web-package", str(package),
        "--web-origin", "https://new.example",
    )

    assert result.returncode == 1 and "must not be a symlink" in result.stderr
    assert "run -d --name wuwaterm-web" not in docker_log(install_root)
    assert (state / "web.env").is_symlink()
    assert real_env.read_text(encoding="utf-8") == original
    assert list(state.glob("web.env.*")) == []


def test_web_upgrade_never_deletes_an_existing_recovery_backup(install_root):
    write_env(install_root)
    package = write_web_package(install_root / "web-package", "manifest-root.json", WEB_ROOT_MANIFEST)
    first = run_setup(
        install_root, "--with-web", "--web-package", str(web_archive(install_root, package, "web.tar.gz")),
        "--web-origin", "https://wuwaterm.example",
    )
    assert first.returncode == 0, first.stderr
    state = install_root / "state-web"

    # Launch the upgrade from a wrapper that announces its PID and waits, so a
    # recovery copy left by an earlier failed run can be planted under the
    # exact .package-prev.<pid> name the old PID-based code would delete.
    pid_file = install_root / "upgrade.pid"
    go_file = install_root / "upgrade.go"
    wrapper = install_root / "hold-setup.sh"
    wrapper.write_text(
        "#!/bin/sh\n"
        'printf "%s\\n" "$$" > "$STUB_PID_FILE"\n'
        'while [ ! -e "$STUB_GO_FILE" ]; do sleep 0.05; done\n'
        'exec "$@"\n',
        encoding="utf-8",
    )
    wrapper.chmod(0o755)
    env = {
        "PATH": f"{install_root / 'bin'}:{os.environ['PATH']}",
        "STUB_ROOT": str(install_root),
        "STUB_DOCKER_LOG": str(install_root / "docker.log"),
        "STUB_CURL_LOG": str(install_root / "curl.log"),
        "HOME": str(install_root),
        "STUB_PID_FILE": str(pid_file),
        "STUB_GO_FILE": str(go_file),
    }
    (package / "bundle" / "server.js").write_text("// replacement server\n", encoding="utf-8")
    update = web_archive(install_root, package, "update.tar.gz")
    proc = subprocess.Popen(
        [
            str(wrapper), str(install_root / "deploy" / "setup.sh"),
            "--with-web", "--web-package", str(update), "--web-origin", "https://wuwaterm.example",
        ],
        cwd=install_root,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.monotonic() + 30
        while not pid_file.exists():
            if proc.poll() is not None:
                break
            assert time.monotonic() < deadline, "wrapper did not report its pid"
            time.sleep(0.05)
        assert proc.poll() is None, proc.communicate()[1]
        upgrade_pid = pid_file.read_text(encoding="utf-8").strip()
        leftover = state / f".package-prev.{upgrade_pid}"
        (leftover / "bundle").mkdir(parents=True)
        (leftover / "bundle" / "marker").write_text("last good package\n", encoding="utf-8")
        go_file.write_text("go\n", encoding="utf-8")
        stdout, stderr = proc.communicate(timeout=30)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)

    assert proc.returncode == 0, stderr
    assert (leftover / "bundle" / "marker").read_text(encoding="utf-8") == "last good package\n"
    remaining = sorted(path.name for path in state.glob(".package-*"))
    assert remaining == [leftover.name]
    installed = state / "package"
    assert (installed / "bundle" / "server.js").read_text(encoding="utf-8") == "// replacement server\n"


def test_web_package_built_for_another_prefix_is_refused(install_root):
    write_env(install_root)
    package = write_web_package(install_root / "web-prefix-package", "manifest-prefix.json", WEB_PREFIX_MANIFEST)
    result = run_setup(
        install_root, "--with-web", "--web-package", str(package), "--web-origin", "https://wuwaterm.example"
    )
    assert result.returncode == 1 and "built for base path /private" in result.stderr
    assert "run -d --name wuwaterm-web" not in docker_log(install_root)


def test_status_reports_without_creating_anything(install_root):
    write_env(install_root)
    result = run_setup(install_root, "--status")
    assert result.returncode == 0
    for token in ("WuwaTerm status", "api:", "telegram:     not installed (standalone product)", "web:"):
        assert token in result.stdout
    assert "legacy bot:" not in result.stdout
    assert not (install_root / "data").exists() and not (install_root / "state").exists()
    assert all(m not in docker_log(install_root) for m in ("up -d", " build", "run --rm", "rm -f", " pull"))


def test_status_finds_a_product_container_named_after_its_compose_project(install_root):
    write_env(install_root)
    result = run_setup(
        install_root, "--status",
        env={"STUB_PRODUCT_LABEL_IDS": "deploy-wuwaterm-telegram-1", "STUB_AUTO_PRODUCT_STATE": "running"},
    )
    assert result.returncode == 0
    assert "telegram:     running (standalone product)" in result.stdout
    assert "legacy bot:" not in result.stdout
    log = docker_log(install_root)
    assert "ps -aq --filter label=com.docker.compose.service=wuwaterm-telegram" in log
    assert all(m not in log for m in ("up -d", " build", "run --rm", "rm -f", " pull"))


def test_status_prefers_a_running_product_container_over_an_exited_one(install_root):
    write_env(install_root)
    labels = "deploy-wuwaterm-telegram-1\nwuwaterm-telegram-wuwaterm-telegram-1"
    for second_state, expected in (("running", "running"), ("created", "exited")):
        res = run_setup(install_root, "--status", env={
            "STUB_PRODUCT_LABEL_IDS": labels, "STUB_AUTO_PRODUCT_STATE": "exited", "STUB_PROJECT_PRODUCT_STATE": second_state,
        })
        assert res.returncode == 0 and f"telegram:     {expected} (standalone product)" in res.stdout


def test_check_fails_when_the_api_is_not_ready(install_root):
    write_env(install_root)
    result = run_setup(install_root, "--check", env={"STUB_CURL_FAIL": "1"})
    assert result.returncode == 1 and "not ready" in result.stdout


def test_existing_active_device_is_not_reissued(install_root):
    write_env(install_root)
    (install_root / "data").mkdir()
    (install_root / "data" / "terms.db").write_text("fixture", encoding="utf-8")
    result = run_setup(install_root, env={"STUB_DEVICES": "dev9  active  scopes=translate,meta  created=now  last_used=-  name=old"})
    assert result.returncode == 0 and "active device already exists" in result.stdout
    assert "device issue" not in docker_log(install_root) and not (install_root / "state-api" / "first-device.token").exists()


def test_status_probes_the_edge_gated_web_page(install_root):
    write_env(install_root)
    state = install_root / "state-web"
    state.mkdir()
    edge = "a" * 64
    (state / "web.env").write_text(
        f"WUWATERM_RUNTIME_MODE=selfhost\nWUWATERM_WEB_ORIGIN=https://wuwaterm.example\nWUWATERM_WEB_EDGE_SECRET={edge}\nWUWATERM_WEB_BASE_PATH=/private\n",
        encoding="utf-8",
    )
    (state / "web.port").write_text("3100\n", encoding="utf-8")
    result = run_setup(install_root, "--status")
    assert result.returncode == 0 and "web health:   ready (http://127.0.0.1:3100/private/)" in result.stdout
    curl_log = (install_root / "curl.log").read_text(encoding="utf-8")
    assert "-H @-" in curl_log and "http://127.0.0.1:3100/private/" in curl_log and edge not in curl_log and docker_log(install_root) != ""


def test_web_prefix_selects_the_prefix_package_and_base_path(install_root):
    write_env(install_root)
    (install_root / "data").mkdir()
    (install_root / "data" / "terms.db").write_text("fixture", encoding="utf-8")
    package = write_web_package(install_root / "web-prefix-package", "manifest-prefix.json", WEB_PREFIX_MANIFEST)
    result = run_setup(install_root, "--web-package", str(package), "--web-prefix", "/private", "--web-origin", "https://wuwaterm.example")
    assert result.returncode == 0, result.stderr
    values = web_env_values(install_root)
    assert values["WUWATERM_WEB_BASE_PATH"] == "/private" and values["WUWATERM_WEB_ORIGIN"] == "https://wuwaterm.example"
    curl_log = (install_root / "curl.log").read_text(encoding="utf-8")
    assert "http://127.0.0.1:3000/private/" in curl_log and "http://127.0.0.1:3000/private/api/pool" in curl_log


@pytest.mark.parametrize("origin", ["http://wuwaterm.example", "https://wuwaterm.example/private", "https://wuwaterm.example?x=1"])
def test_web_origin_must_be_an_origin(install_root, origin):
    write_env(install_root)
    package = write_web_package(install_root / "web-package", "manifest-root.json", WEB_ROOT_MANIFEST)
    result = run_setup(install_root, "--web-package", str(package), "--web-origin", origin)
    assert result.returncode == 1 and "--web-origin" in result.stderr
    assert not (install_root / "state-web" / "web.env").exists()


# ---------------------------------------------------------------- release defaults
#
# The installer names one Telegram release and downloads one Web release. Both
# were literals inside the script and both went stale while the products moved
def _constants() -> dict[str, str]:
    text = (ROOT / "deploy" / "setup.sh").read_text(encoding="utf-8")
    return dict(re.findall(r"^(DEFAULT_(?:TELEGRAM|WEB|WINDOWS)_VERSION)=([^\s]+)$", text, re.M))


def _recorded_tags() -> dict[str, str]:
    snapshot = json.loads((ROOT / "contracts" / "products.json").read_text(encoding="utf-8"))
    return {product["id"]: product["release"]["tag"] for product in snapshot["products"]}


def test_release_defaults_match_the_recorded_snapshot():
    constants, recorded = _constants(), _recorded_tags()
    for product in ("telegram", "web", "windows"):
        assert constants[f"DEFAULT_{product.upper()}_VERSION"] == recorded[product]


@pytest.mark.parametrize("with_snapshot", [True, False])
def test_telegram_release_tag_from_snapshot_or_constant(install_root, with_snapshot):
    if with_snapshot:
        (install_root / "contracts").mkdir()
        shutil.copy2(ROOT / "contracts" / "products.json", install_root / "contracts" / "products.json")
    write_env(install_root, telegram_token="1:stub-token")
    tag = _recorded_tags()["telegram"]
    # The curl stub returns empty release files, so the run stops at the
    # checksum lookup; the release tag it asked for is the point here.
    result = run_setup(install_root, "--with-telegram")
    assert result.returncode == 1
    assert f"/releases/download/{tag}/SHA256SUMS" in (install_root / "curl.log").read_text(encoding="utf-8")
    assert not (install_root / "data" / "terms.db").exists()

    (install_root / "curl.log").unlink()
    older = run_setup(install_root, "--with-telegram", env={"WUWATERM_TELEGRAM_VERSION": "v0.6.1"})
    assert older.returncode == 1 and "v0.6.1 does not include the HTTP Core backend" in older.stderr
    assert not (install_root / "curl.log").exists()


@pytest.mark.parametrize(("version", "expected"), [
    ("v0.1.0", "https://github.com/My-Denia/WuwaTerm-Web/releases/download/v0.1.0/manifest-root.json"),
    ("latest", "api.github.com/repos/My-Denia/WuwaTerm/releases?per_page=100&page=1"),
    (None, None),
])
def test_the_web_release_is_an_addressable_version_or_latest(install_root, version, expected):
    write_env(install_root)
    env = {"WUWATERM_WEB_VERSION": version} if version is not None else None
    result = run_setup(install_root, "--with-web", "--web-origin", "https://wuwaterm.example", env=env)
    assert result.returncode == 1
    expected_path = expected or (
        "https://github.com/My-Denia/WuwaTerm/releases/download/"
        f"{_constants()['DEFAULT_WEB_VERSION']}/manifest-root.json"
    )
    assert expected_path in (install_root / "curl.log").read_text(encoding="utf-8")
    assert not (install_root / "data" / "terms.db").exists()


@pytest.mark.parametrize("version", ["v0.18.0", "web-v0.18.0"])
def test_web_versions_from_0_18_come_from_this_repository(install_root, version):
    write_env(install_root)
    release_dir = install_root / "web-release"
    write_web_release(release_dir, install_root / "web-release-src", "root", "v0.18.0")
    result = run_setup(
        install_root, "--with-web", "--web-origin", "https://wuwaterm.example",
        env={"WUWATERM_WEB_VERSION": version, "STUB_CURL_DIR": str(release_dir)},
    )
    assert result.returncode == 0, result.stderr
    curl_log = (install_root / "curl.log").read_text(encoding="utf-8")
    assert "https://github.com/My-Denia/WuwaTerm/releases/download/web-v0.18.0/manifest-root.json" in curl_log
    assert "api.github.com" not in curl_log


def test_an_old_web_v_tag_is_refused(install_root):
    write_env(install_root)
    result = run_setup(
        install_root, "--with-web", "--web-origin", "https://wuwaterm.example",
        env={"WUWATERM_WEB_VERSION": "web-v0.17.0"},
    )
    assert result.returncode == 1
    assert "was released as v0.17.0" in result.stderr
    assert not (install_root / "curl.log").exists()


def test_latest_picks_the_highest_stable_web_v_release(install_root):
    write_env(install_root)
    release_dir = install_root / "web-release"
    write_web_release(release_dir, install_root / "web-release-src", "root", "v0.18.0")
    write_releases_api(
        release_dir,
        [
            release_entry("web-v0.18.2"),
            release_entry("web-v0.18.10"),
            release_entry("web-v0.18.0"),
            release_entry("web-v0.19.0-rc.1", prerelease=True),
            release_entry("web-v9.9.9", draft=True),
            release_entry("v0.17.0"),
        ],
    )
    result = run_setup(
        install_root, "--with-web", "--web-origin", "https://wuwaterm.example",
        env={"WUWATERM_WEB_VERSION": "latest", "STUB_CURL_DIR": str(release_dir)},
    )
    assert result.returncode == 0, result.stderr
    assert "https://github.com/My-Denia/WuwaTerm/releases/download/web-v0.18.10/manifest-root.json" \
        in (install_root / "curl.log").read_text(encoding="utf-8")


def test_latest_reads_a_bounded_second_api_page(install_root):
    write_env(install_root)
    release_dir = install_root / "web-release"
    write_web_release(release_dir, install_root / "web-release-src", "root", "v0.18.0")
    write_releases_api(
        release_dir,
        [release_entry(f"v0.16.{number}") for number in range(100)],
        [release_entry("web-v0.18.0")],
    )
    result = run_setup(
        install_root, "--with-web", "--web-origin", "https://wuwaterm.example",
        env={"WUWATERM_WEB_VERSION": "latest", "STUB_CURL_DIR": str(release_dir)},
    )
    assert result.returncode == 0, result.stderr
    curl_log = (install_root / "curl.log").read_text(encoding="utf-8")
    assert "page=1" in curl_log and "page=2" in curl_log
    assert "https://github.com/My-Denia/WuwaTerm/releases/download/web-v0.18.0/manifest-root.json" in curl_log


def test_latest_stops_at_the_fifth_api_page(install_root):
    write_env(install_root)
    release_dir = install_root / "web-release"
    write_releases_api(
        release_dir,
        *[[release_entry(f"v0.16.{number}") for number in range(100)] for _ in range(5)],
        [release_entry("web-v0.18.0")],
    )
    result = run_setup(
        install_root, "--with-web", "--web-origin", "https://wuwaterm.example",
        env={"WUWATERM_WEB_VERSION": "latest", "STUB_CURL_DIR": str(release_dir)},
    )
    assert result.returncode == 1
    assert "no stable web-vX.Y.Z release" in result.stderr
    curl_log = (install_root / "curl.log").read_text(encoding="utf-8")
    assert "page=5" in curl_log and "page=6" not in curl_log


def test_latest_follows_link_next_past_a_short_page(install_root):
    write_env(install_root)
    release_dir = install_root / "web-release"
    write_web_release(release_dir, install_root / "web-release-src", "root", "v0.18.0")
    write_releases_api(
        release_dir,
        [release_entry("web-v0.18.0")],
        [release_entry("web-v0.19.0")],
    )
    result = run_setup(
        install_root, "--with-web", "--web-origin", "https://wuwaterm.example",
        env={
            "WUWATERM_WEB_VERSION": "latest",
            "STUB_CURL_DIR": str(release_dir),
            "STUB_CURL_API_LINK_NEXT_PAGES": "2",
        },
    )
    assert result.returncode == 0, result.stderr
    curl_log = (install_root / "curl.log").read_text(encoding="utf-8")
    assert "page=2" in curl_log
    assert "https://github.com/My-Denia/WuwaTerm/releases/download/web-v0.19.0/manifest-root.json" in curl_log


def test_latest_stops_when_the_link_header_has_no_next(install_root):
    write_env(install_root)
    release_dir = install_root / "web-release"
    write_web_release(release_dir, install_root / "web-release-src", "root", "v0.18.0")
    write_releases_api(
        release_dir,
        [release_entry("web-v0.18.0")] + [release_entry(f"v0.16.{number}") for number in range(99)],
        [release_entry("web-v0.19.0")],
    )
    result = run_setup(
        install_root, "--with-web", "--web-origin", "https://wuwaterm.example",
        env={
            "WUWATERM_WEB_VERSION": "latest",
            "STUB_CURL_DIR": str(release_dir),
            "STUB_CURL_API_LINK_NEXT_PAGES": "1",
        },
    )
    assert result.returncode == 0, result.stderr
    curl_log = (install_root / "curl.log").read_text(encoding="utf-8")
    assert "page=1" in curl_log and "page=2" not in curl_log
    assert "https://github.com/My-Denia/WuwaTerm/releases/download/web-v0.18.0/manifest-root.json" in curl_log


def test_latest_http_429_suggests_an_explicit_version(install_root):
    write_env(install_root)
    result = run_setup(
        install_root, "--with-web", "--web-origin", "https://wuwaterm.example",
        env={"WUWATERM_WEB_VERSION": "latest", "STUB_CURL_API_STATUS": "429"},
    )
    assert result.returncode == 1
    assert "rate limit" in result.stderr
    assert "WUWATERM_WEB_VERSION=vX.Y.Z" in result.stderr and "--web-package" in result.stderr


def test_latest_rate_limit_suggests_an_explicit_version(install_root):
    write_env(install_root)
    result = run_setup(
        install_root, "--with-web", "--web-origin", "https://wuwaterm.example",
        env={"WUWATERM_WEB_VERSION": "latest", "STUB_CURL_API_RATE_LIMIT": "1"},
    )
    assert result.returncode == 1
    assert "rate limit" in result.stderr
    assert "WUWATERM_WEB_VERSION=vX.Y.Z" in result.stderr and "--web-package" in result.stderr
    assert not (install_root / "data" / "terms.db").exists()
    assert list((install_root / "state-web").glob(".package-download.*")) == []


def test_an_installed_web_package_is_reused_across_tag_spellings(install_root):
    write_env(install_root)
    manifest = {**WEB_ROOT_MANIFEST, "tag": "v0.18.0", "version": "0.18.0"}
    package = write_web_package(install_root / "web-start", "manifest-root.json", manifest)
    first = run_setup(
        install_root, "--with-web",
        "--web-package", str(web_archive(install_root, package, "start.tar.gz")),
        "--web-origin", "https://wuwaterm.example",
    )
    assert first.returncode == 0, first.stderr
    (install_root / "curl.log").unlink()
    reused = run_setup(
        install_root, "--with-web", "--web-origin", "https://wuwaterm.example",
        env={"WUWATERM_WEB_VERSION": "web-v0.18.0"},
    )
    assert reused.returncode == 0, reused.stderr
    assert "reusing the installed Web package" in reused.stdout
    assert "releases/" not in (install_root / "curl.log").read_text(encoding="utf-8")


def test_web_package_with_latest_makes_no_api_request(install_root):
    write_env(install_root)
    package = write_web_package(install_root / "web-package", "manifest-root.json", WEB_ROOT_MANIFEST)
    result = run_setup(
        install_root, "--web-package", str(package),
        "--web-origin", "https://wuwaterm.example",
        env={"WUWATERM_WEB_VERSION": "latest"},
    )
    assert result.returncode == 0, result.stderr
    assert "api.github.com" not in (install_root / "curl.log").read_text(encoding="utf-8")


def test_a_recorded_web_v_tag_defaults_to_this_repository(install_root):
    snapshot = json.loads((ROOT / "contracts" / "products.json").read_text(encoding="utf-8"))
    for product in snapshot["products"]:
        if product["id"] == "web":
            product["release"] = {"tag": "web-v0.18.0"}
    (install_root / "contracts").mkdir()
    (install_root / "contracts" / "products.json").write_text(json.dumps(snapshot), encoding="utf-8")
    write_env(install_root)
    release_dir = install_root / "web-release"
    write_web_release(release_dir, install_root / "web-release-src", "root", "v0.18.0")
    result = run_setup(
        install_root, "--with-web", "--web-origin", "https://wuwaterm.example",
        env={"STUB_CURL_DIR": str(release_dir)},
    )
    assert result.returncode == 0, result.stderr
    curl_log = (install_root / "curl.log").read_text(encoding="utf-8")
    assert "https://github.com/My-Denia/WuwaTerm/releases/download/web-v0.18.0/manifest-root.json" in curl_log
    assert "api.github.com" not in curl_log


@pytest.mark.parametrize("version", ["0.1.1", "v", "vX.Y", "main", "v0.18", "v0.018.0", "v0.18.0.1"])
def test_an_unusable_web_version_is_refused(install_root, version):
    write_env(install_root)
    result = run_setup(
        install_root, "--with-web", "--web-origin", "https://wuwaterm.example", env={"WUWATERM_WEB_VERSION": version}
    )
    assert result.returncode == 1
    assert f"WUWATERM_WEB_VERSION must be latest or a tag like {_constants()['DEFAULT_WEB_VERSION']}" in result.stderr
    assert not (install_root / "data" / "terms.db").exists()


# ------------------------------------------------------------ companion knowledge.db

def _seed_kb(
    root: pathlib.Path, *, kb_env: str = "WUWATERM_API_KNOWLEDGE_DB_PATH=/app/data/knowledge.db\n",
    terms_text: str | None = "existing-terms", kb_bytes: bytes | None = None, upstream: bool = False,
) -> pathlib.Path:
    write_env(root)
    if kb_env:
        with (root / ".env").open("a", encoding="utf-8") as handle:
            handle.write(kb_env)
    data = root / "data"
    data.mkdir(exist_ok=True)
    if terms_text is not None:
        (data / "terms.db").write_text(terms_text, encoding="utf-8")
    kb_path = data / "knowledge.db"
    if kb_bytes is not None:
        kb_path.write_bytes(kb_bytes)
    if upstream:
        (data / "wutheringdata").mkdir()
    return data


@pytest.mark.parametrize("kb_env_line", [
    "WUWATERM_API_KNOWLEDGE_DB_PATH=\n", "WUWATERM_API_KNOWLEDGE_DB_PATH= # explicitly disabled\n",
    "WUWATERM_API_KNOWLEDGE_DB_PATH=off\n", "WUWATERM_API_KNOWLEDGE_DB_PATH=OFF\n",
    "WUWATERM_API_KNOWLEDGE_DB_PATH=None\n", "WUWATERM_API_KNOWLEDGE_DB_PATH=disabled\n",
])
def test_disabled_knowledge_path_skips_kb_even_with_leftover_file(install_root, kb_env_line):
    data = _seed_kb(install_root, kb_env=kb_env_line, kb_bytes=b"leftover-kb")
    result = run_setup(install_root, env={"STUB_KB_EXISTING_VERIFY_FAIL": "1"})
    assert result.returncode == 0, result.stderr
    log = docker_log(install_root)
    assert all(tok not in log for tok in ("wuwaterm-builder", "refresh-data", "build-kb", "verify-kb", "verify_knowledge_db.py"))
    assert sum("pull wuwaterm-api" in line for line in log.splitlines()) == 1
    assert (data / "knowledge.db").read_text(encoding="utf-8") == "leftover-kb"
    assert "knowledge:    data/knowledge.db present (" in result.stdout and "disabled)" in result.stdout
    assert "knowledge database disabled in .env" in result.stdout


@pytest.mark.parametrize("kb_env_line", [
    "", "#WUWATERM_API_KNOWLEDGE_DB_PATH=/app/data/knowledge.db\n",
])
def test_unset_knowledge_path_defaults_to_data_knowledge_db(install_root, kb_env_line):
    data = _seed_kb(install_root, kb_env=kb_env_line, upstream=True)
    result = run_setup(install_root)
    assert result.returncode == 0, result.stderr
    log = docker_log(install_root)
    assert "wuwaterm-builder build-kb --atomic" in log
    assert "wuwaterm-builder verify-kb" in log
    assert (data / "knowledge.db").read_text(encoding="utf-8").strip() == "built-kb"
    assert "knowledge:    data/knowledge.db present (" in result.stdout and "configured)" in result.stdout


def test_unset_knowledge_path_reuses_verified_existing_file(install_root):
    data = _seed_kb(install_root, kb_env="", kb_bytes=b"verified-kb")
    result = run_setup(install_root)
    assert result.returncode == 0, result.stderr
    log = docker_log(install_root)
    assert "run --rm -T --no-deps --entrypoint python wuwaterm-api scripts/verify_knowledge_db.py /app/data/knowledge.db --terms-db /app/data/terms.db --require-source-commit" in log
    assert "build-kb" not in log and "wuwaterm-builder" not in log
    assert (data / "knowledge.db").read_text(encoding="utf-8") == "verified-kb"


def test_configured_knowledge_path_builds_and_verifies_on_first_install(install_root):
    write_env(install_root)
    with (install_root / ".env").open("a", encoding="utf-8") as handle:
        handle.write("WUWATERM_API_KNOWLEDGE_DB_PATH=/app/data/kb/custom.db # companion kb\n")
    result = run_setup(install_root)
    assert result.returncode == 0, result.stderr
    assert (install_root / "data" / "terms.db").is_file()
    target = install_root / "data" / "kb" / "custom.db"
    assert target.is_file() and not target.is_symlink() and target.read_text(encoding="utf-8").strip() == "built-kb"
    assert not (install_root / "data" / "knowledge.candidate.db").exists()
    log = docker_log(install_root)
    assert log.count("wuwaterm-builder refresh-data") == 1
    assert "-e WUWATERM_DB_PATH=/app/data/terms.db -e WUWATERM_KNOWLEDGE_DB_PATH=/app/data/knowledge.candidate.db wuwaterm-builder build-kb --atomic" in log
    assert "-e WUWATERM_DB_PATH=/app/data/terms.db -e WUWATERM_KNOWLEDGE_DB_PATH=/app/data/knowledge.candidate.db wuwaterm-builder verify-kb" in log
    assert "knowledge:    data/kb/custom.db present (" in result.stdout and ", configured)" in result.stdout


@pytest.mark.parametrize(("build_local", "builder_fallback"), [
    (False, False), (True, False), (False, True), (True, True),
])
def test_configured_knowledge_path_reuses_verified_existing_file(install_root, build_local, builder_fallback):
    data = _seed_kb(
        install_root,
        kb_env='export WUWATERM_API_KNOWLEDGE_DB_PATH="/app/data/knowledge.db"\n',
        kb_bytes=b"verified-kb",
    )
    kb_path = data / "knowledge.db"
    orig_ino = kb_path.stat().st_ino
    env = {"STUB_API_KB_VERIFY_FAIL": "1", "STUB_KB_EXISTING_VERIFY_FAIL": "0"} if builder_fallback else None
    result = run_setup(install_root, *(["--build-local"] if build_local else []), env=env)
    assert result.returncode == 0, result.stderr
    log = docker_log(install_root)
    lines = log.splitlines()
    verify_args = "scripts/verify_knowledge_db.py /app/data/knowledge.db --terms-db /app/data/terms.db --require-source-commit"
    assert f"run --rm -T --no-deps --entrypoint python wuwaterm-api {verify_args}" in log
    if builder_fallback:
        assert f"run --rm -T --no-deps --entrypoint python wuwaterm-builder {verify_args}" in log
        assert "--check-terms-source" not in log
    else:
        assert "wuwaterm-builder" not in log
    assert "refresh-data" not in log and "build-kb" not in log
    assert sum(" build wuwaterm-api" in line for line in lines) == (1 if build_local else 0)
    assert sum(" pull wuwaterm-api" in line for line in lines) == (0 if build_local else 1)
    assert sum("up -d --no-build wuwaterm-api" in line for line in lines) == 1
    assert kb_path.read_text(encoding="utf-8") == "verified-kb" and kb_path.stat().st_ino == orig_ino


@pytest.mark.parametrize("has_existing_kb", [False, True])
def test_configured_knowledge_source_mismatch_refuses_without_download_or_overwrite(install_root, has_existing_kb):
    data = _seed_kb(install_root, terms_text="older-terms", kb_bytes=b"previous-kb-bytes" if has_existing_kb else None)
    kb_path = data / "knowledge.db"
    orig_ino = kb_path.stat().st_ino if has_existing_kb else None
    for check_exit in ("3", "1"):
        if (install_root / "docker.log").exists():
            (install_root / "docker.log").unlink()
        res = run_setup(install_root, env={"STUB_KB_EXISTING_VERIFY_FAIL": "1", "STUB_CHECK_TERMS_SOURCE_EXIT": check_exit})
        assert res.returncode == 1
        log = docker_log(install_root)
        assert "run --rm -T --no-deps --entrypoint python wuwaterm-builder scripts/verify_knowledge_db.py --check-terms-source /app/data/terms.db" in log
        assert all(tok not in log for tok in ("refresh-data", "build-kb", "up -d"))
        if check_exit == "3":
            sl = res.stderr.lower()
            assert ("source" in sl or "commit" in sl) and ("together" in sl or "both" in sl) and "refresh-data" not in sl
        if has_existing_kb:
            assert kb_path.read_bytes() == b"previous-kb-bytes" and kb_path.stat().st_ino == orig_ino
        else:
            assert not kb_path.exists()


def test_builder_fallback_aborts_immediately_when_local_builder_build_fails(install_root):
    _seed_kb(install_root, kb_bytes=b"existing-kb")
    result = run_setup(install_root, "--build-local", env={"STUB_API_KB_VERIFY_FAIL": "1", "STUB_BUILDER_BUILD_EXIT": "42"})
    assert result.returncode != 0 and "could not build the local wuwaterm-builder image" in result.stderr
    log = docker_log(install_root)
    assert " build wuwaterm-builder" in log
    assert all(tok not in log for tok in ("wuwaterm-builder scripts/verify_knowledge_db.py", "wuwaterm-builder verify-kb", "--check-terms-source", "up -d"))


@pytest.mark.parametrize("has_upstream", [False, True])
def test_configured_knowledge_path_rebuilds_when_existing_fails_verify(install_root, has_upstream):
    data = _seed_kb(install_root, kb_env="WUWATERM_API_KNOWLEDGE_DB_PATH=data/knowledge.db\n", kb_bytes=b"stale-kb", upstream=has_upstream)
    result = run_setup(install_root, env={"STUB_KB_EXISTING_VERIFY_FAIL": "1", "STUB_KB_BUILD_CONTENT": "rebuilt-kb"})
    assert result.returncode == 0, result.stderr
    log = docker_log(install_root)
    verify_cmd = "scripts/verify_knowledge_db.py /app/data/knowledge.db --terms-db /app/data/terms.db --require-source-commit"
    assert f"run --rm -T --no-deps --entrypoint python wuwaterm-api {verify_cmd}" in log
    assert f"run --rm -T --no-deps --entrypoint python wuwaterm-builder {verify_cmd}" in log
    assert "run --rm -T --no-deps --entrypoint python wuwaterm-builder scripts/verify_knowledge_db.py --check-terms-source /app/data/terms.db" in log
    assert sum("pull wuwaterm-api" in line for line in log.splitlines()) == 1
    assert ("wuwaterm-builder refresh-data" in log) is (not has_upstream)
    assert "wuwaterm-builder build-kb --atomic" in log
    assert (data / "knowledge.db").read_text(encoding="utf-8").strip() == "rebuilt-kb"
    assert not (data / "knowledge.candidate.db").exists()


def test_configured_knowledge_candidate_failure_cleans_up_and_keeps_existing(install_root):
    data = _seed_kb(install_root, kb_bytes=b"previous-kb", upstream=True)
    for env_override, err in (({"STUB_KB_CANDIDATE_VERIFY_FAIL": "1"}, "failed verify-kb"), ({"STUB_KB_BUILD_SYMLINK": "1"}, "regular file")):
        res = run_setup(install_root, env={"STUB_KB_EXISTING_VERIFY_FAIL": "1", **env_override})
        assert res.returncode == 1 and err in res.stderr
        assert not (data / "knowledge.candidate.db").exists() and not (data / "knowledge.candidate.db").is_symlink()
        assert (data / "knowledge.db").read_text(encoding="utf-8") == "previous-kb"


@pytest.mark.parametrize("bad_value", [
    "/etc/passwd", "/tmp/knowledge.db", "knowledge.db", "/app/data/../etc/passwd", "data/../terms.db",
    "data/./knowledge.db", "data/terms.db", "/app/data/terms.db", "/app/data/knowledge.candidate.db",
    "/app/data/candidates/knowledge.db", "/app/data/deployment-backups/knowledge.db",
    "/app/data/wutheringdata/knowledge.db", "/app/data/knowledge.db-wal", "/app/data/knowledge.db-shm",
    "/app/data/knowledge.db-journal", '"/app/data/with space.db"',
])
def test_invalid_knowledge_path_fails_closed_before_docker_work(install_root, bad_value):
    _seed_kb(install_root, kb_env=f"WUWATERM_API_KNOWLEDGE_DB_PATH={bad_value}\n", terms_text=None)
    result = run_setup(install_root)
    assert result.returncode == 1 and "WUWATERM_API_KNOWLEDGE_DB_PATH" in result.stderr
    assert "wuwaterm-builder" not in docker_log(install_root) and "up -d" not in docker_log(install_root)


def test_symlink_knowledge_path_fails_closed_before_docker_work(install_root):
    data = _seed_kb(install_root, terms_text=None)
    real_file = install_root / "outside.db"
    real_file.write_text("outside", encoding="utf-8")
    (data / "knowledge.db").symlink_to(real_file)
    result = run_setup(install_root)
    assert result.returncode == 1 and "symlink" in result.stderr
    assert "wuwaterm-builder" not in docker_log(install_root) and "up -d" not in docker_log(install_root)


def test_symlinked_env_fails_closed_for_default_and_configured_kb(install_root):
    real_env = install_root / ".env.target"
    real_env.write_text(
        "WUWATERM_OPENAI_BASE_URL=https://model.invalid/v1\n"
        "WUWATERM_OPENAI_API_KEY=stub-key-value\nWUWATERM_OPENAI_MODEL=stub-model\nWUWATERM_API_PORT=8788\n",
        encoding="utf-8",
    )
    (install_root / ".env").symlink_to(real_env)
    (install_root / "data").mkdir()
    (install_root / "data" / "terms.db").write_text("existing-terms", encoding="utf-8")
    # Unset now means the knowledge database is enabled, so a symlinked
    # .env fails closed exactly like an explicitly configured path did.
    refused_default = run_setup(install_root)
    assert refused_default.returncode == 1 and ".env must not be a symlink" in refused_default.stderr
    assert "wuwaterm-builder" not in docker_log(install_root) and "up -d" not in docker_log(install_root)

    # An explicit opt-out keeps a symlinked .env on the single-database path.
    (install_root / "docker.log").unlink()
    with real_env.open("a", encoding="utf-8") as handle:
        handle.write("WUWATERM_API_KNOWLEDGE_DB_PATH=off\n")
    assert run_setup(install_root).returncode == 0 and "wuwaterm-builder" not in docker_log(install_root)

    (install_root / "docker.log").unlink()
    with real_env.open("a", encoding="utf-8") as handle:
        handle.write("WUWATERM_API_KNOWLEDGE_DB_PATH=/app/data/knowledge.db\n")
    refused = run_setup(install_root)
    assert refused.returncode == 1 and ".env must not be a symlink" in refused.stderr
    assert "wuwaterm-builder" not in docker_log(install_root) and "up -d" not in docker_log(install_root)


@pytest.mark.parametrize("db_name", ["knowledge.db", "terms.db"])
@pytest.mark.parametrize(("sidecar_suffix", "dangling_symlink"), [
    ("-wal", False), ("-shm", False), ("-journal", False), ("-wal", True),
])
@pytest.mark.parametrize("before_promote", [False, True])
def test_configured_knowledge_destination_sidecars_fail_closed(
    install_root, db_name, sidecar_suffix, dangling_symlink, before_promote
):
    data = _seed_kb(install_root, terms_text="previous-terms", kb_bytes=b"previous-kb", upstream=before_promote)
    target_path, sidecar_path = data / db_name, data / f"{db_name}{sidecar_suffix}"
    expected_before = "previous-terms" if db_name == "terms.db" else "previous-kb"
    cand_name = "terms.candidate.db" if db_name == "terms.db" else "knowledge.candidate.db"
    env = None
    if before_promote:
        if db_name == "terms.db":
            env = {
                "STUB_TERMS_EXISTING_VERIFY_FAIL": "1", "STUB_TERMS_BUILD_CONTENT": "rebuilt-terms",
                "STUB_TERMS_BUILD_WRITE_CANDIDATE_SIDECARS": "1",
                "STUB_TERMS_DROP_DEST_SIDECAR": f"data/terms.db{sidecar_suffix}",
                "STUB_TERMS_DROP_DEST_SIDECAR_DANGLING": "1" if dangling_symlink else "0",
            }
        else:
            env = {
                "STUB_KB_EXISTING_VERIFY_FAIL": "1", "STUB_KB_BUILD_CONTENT": "rebuilt-kb",
                "STUB_KB_BUILD_WRITE_CANDIDATE_SIDECARS": "1",
                "STUB_KB_DROP_DEST_SIDECAR": f"data/knowledge.db{sidecar_suffix}",
                "STUB_KB_DROP_DEST_SIDECAR_DANGLING": "1" if dangling_symlink else "0",
            }
    elif dangling_symlink:
        sidecar_path.symlink_to(data / "missing-sidecar-target")
    else:
        sidecar_path.write_text("leftover-sidecar", encoding="utf-8")

    result = run_setup(install_root, env=env)
    assert result.returncode == 1
    sl = result.stderr.lower()
    assert all(w in sl for w in ("sidecar", "checkpoint", "recover")) and f"data/{db_name}{sidecar_suffix}" in result.stderr
    assert target_path.read_text(encoding="utf-8") == expected_before
    assert sidecar_path.is_symlink() if dangling_symlink else sidecar_path.exists()
    log = docker_log(install_root)
    assert "up -d" not in log
    if before_promote:
        expected_build = "wuwaterm-builder build-db --atomic" if db_name == "terms.db" else "wuwaterm-builder build-kb --atomic"
        assert expected_build in log
        for suffix in ("", "-wal", "-shm", "-journal"):
            assert not (data / f"{cand_name}{suffix}").exists() and not (data / f"{cand_name}{suffix}").is_symlink()
    else:
        assert "wuwaterm-builder" not in log


def test_configured_knowledge_orphan_destination_sidecar_blocks_initial_build(install_root):
    data = _seed_kb(install_root)
    wal_path = data / "knowledge.db-wal"
    wal_path.write_text("orphan-wal", encoding="utf-8")
    result = run_setup(install_root)
    assert result.returncode == 1
    sl = result.stderr.lower()
    assert "data/knowledge.db-wal" in result.stderr and "orphaned" in sl and "sqlite" in sl and "checkpoint" not in sl
    assert wal_path.exists() and not (data / "knowledge.db").exists()
    assert "wuwaterm-builder" not in docker_log(install_root) and "up -d" not in docker_log(install_root)


# ------------------------------------------------------------ terms.db rebuild checks

def test_existing_terms_db_with_matching_builder_is_not_rebuilt(install_root):
    data = _seed_kb(install_root, terms_text="current-terms", kb_bytes=b"verified-kb")
    terms_path = data / "terms.db"
    orig_ino = terms_path.stat().st_ino

    result = run_setup(install_root)

    assert result.returncode == 0, result.stderr
    log = docker_log(install_root)
    assert (
        "run --rm -T --no-deps --entrypoint python wuwaterm-api "
        "scripts/verify_db.py /app/data/terms.db --profile arikatsu --require-current-builder"
    ) in log
    assert "wuwaterm-builder" not in log
    assert "refresh-data" not in log and "build-db" not in log
    assert terms_path.read_text(encoding="utf-8") == "current-terms"
    assert terms_path.stat().st_ino == orig_ino


def test_outdated_terms_db_rebuilds_atomically_via_candidate(install_root):
    data = _seed_kb(install_root, terms_text="old-builder-terms", kb_bytes=b"stale-kb")
    terms_path = data / "terms.db"
    kb_path = data / "knowledge.db"

    result = run_setup(
        install_root,
        env={
            "STUB_TERMS_EXISTING_VERIFY_FAIL": "1",
            "STUB_TERMS_BUILD_CONTENT": "rebuilt-terms-v3",
            "STUB_KB_EXISTING_VERIFY_FAIL": "1",
            "STUB_KB_BUILD_CONTENT": "rebuilt-kb-v2",
        },
    )

    assert result.returncode == 0, result.stderr
    log = docker_log(install_root)
    verify_cmd = "scripts/verify_db.py /app/data/terms.db --profile arikatsu --require-current-builder"
    assert f"run --rm -T --no-deps --entrypoint python wuwaterm-api {verify_cmd}" in log
    assert f"wuwaterm-builder {verify_cmd}" not in log
    assert log.count("wuwaterm-builder refresh-data") == 1
    assert "-e WUWATERM_DB_PATH=/app/data/terms.candidate.db wuwaterm-builder build-db --atomic" in log
    assert "-e WUWATERM_DB_PATH=/app/data/terms.candidate.db wuwaterm-builder verify-db --require-current-builder" in log
    assert terms_path.read_text(encoding="utf-8").strip() == "rebuilt-terms-v3"
    assert kb_path.read_text(encoding="utf-8").strip() == "rebuilt-kb-v2"
    assert not (data / "terms.candidate.db").exists()


@pytest.mark.parametrize(("failure_env", "preexisting_dir", "expected_msg"), [
    ({"STUB_TERMS_BUILD_FAIL": "1"}, False, "failed to build data/terms.db"),
    ({"STUB_TERMS_CANDIDATE_VERIFY_FAIL": "1"}, False, "failed verify-db"),
    ({"STUB_TERMS_BUILD_SYMLINK": "1"}, False, "regular file"),
    ({"STUB_TERMS_BUILD_DIR": "1"}, False, "regular file"),
    ({}, True, "could not clear leftover candidate at data/terms.candidate.db"),
])
def test_terms_db_rebuild_failure_keeps_existing_database_untouched(
    install_root, failure_env, preexisting_dir, expected_msg
):
    data = _seed_kb(install_root, terms_text="previous-terms", kb_bytes=b"previous-kb")
    terms_path = data / "terms.db"
    orig_ino = terms_path.stat().st_ino
    if preexisting_dir:
        (data / "terms.candidate.db").mkdir()

    result = run_setup(
        install_root,
        env={
            "STUB_TERMS_EXISTING_VERIFY_FAIL": "1",
            "STUB_TERMS_BUILD_WRITE_CANDIDATE_SIDECARS": "1",
            **failure_env,
        },
    )

    assert result.returncode == 1
    assert expected_msg in result.stderr
    assert "the previous data/terms.db was kept untouched" in result.stderr
    assert terms_path.read_text(encoding="utf-8") == "previous-terms"
    assert terms_path.stat().st_ino == orig_ino
    assert (data / "knowledge.db").read_text(encoding="utf-8") == "previous-kb"
    if preexisting_dir:
        assert "refresh-data" not in docker_log(install_root)
    elif failure_env.get("STUB_TERMS_BUILD_DIR") != "1":
        for suffix in ("", "-wal", "-shm", "-journal"):
            cand = data / f"terms.candidate.db{suffix}"
            assert not cand.exists() and not cand.is_symlink()
    assert "up -d" not in docker_log(install_root)
