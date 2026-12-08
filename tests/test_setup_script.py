"""Behaviour of the one-command installer, with Docker and curl stubbed."""

from __future__ import annotations

import json
import os
import re
import pathlib
import shutil
import stat
import subprocess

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
  *"build-db"*) : > "$STUB_ROOT/data/terms.candidate.db" ;;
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
    if [ -n "${STUB_API_KB_VERIFY_EXIT:-}" ]; then
      if [ "$STUB_API_KB_VERIFY_EXIT" != 0 ]; then
        printf 'Error: simulated api verify_knowledge_db exit %s\\n' "$STUB_API_KB_VERIFY_EXIT" >&2
        exit "$STUB_API_KB_VERIFY_EXIT"
      fi
    else
      api_kb_fail="${STUB_API_KB_VERIFY_FAIL:-${STUB_KB_EXISTING_VERIFY_FAIL:-0}}"
      if [ "$api_kb_fail" = 1 ]; then
        printf 'Error: simulated api verify_knowledge_db failure\\n' >&2
        exit 1
      fi
    fi ;;
  *"wuwaterm-builder"*"--require-source-commit"*)
    if [ -n "${STUB_BUILDER_KB_VERIFY_EXIT:-}" ]; then
      if [ "$STUB_BUILDER_KB_VERIFY_EXIT" != 0 ]; then
        printf 'Error: simulated builder verify_knowledge_db exit %s\\n' "$STUB_BUILDER_KB_VERIFY_EXIT" >&2
        exit "$STUB_BUILDER_KB_VERIFY_EXIT"
      fi
    else
      if [ "${STUB_KB_EXISTING_VERIFY_FAIL:-0}" = 1 ]; then
        printf 'Error: simulated builder verify_knowledge_db failure\\n' >&2
        exit 1
      fi
    fi ;;
  *"scripts/verify_knowledge_db.py"*)
    if [ "${STUB_LEGACY_API_KB_VERIFY_FAIL:-0}" = 1 ]; then
      printf 'Error: simulated legacy api verify_knowledge_db failure\\n' >&2
      exit 1
    fi ;;
  *"--entrypoint python "*" -c "*)
    if [ "${STUB_EXEC_INLINE_PY:-0}" = 1 ]; then
      py_code=
      py_arg1=
      py_arg2=
      state=0
      for arg in "$@"; do
        if [ "$state" = 0 ]; then
          if [ "$arg" = "-c" ]; then state=1; fi
        elif [ "$state" = 1 ]; then
          py_code=$arg
          state=2
        elif [ "$state" = 2 ]; then
          case "$arg" in /app/data/*) arg="$STUB_ROOT/data/${arg#/app/data/}" ;; esac
          py_arg1=$arg
          state=3
        elif [ "$state" = 3 ]; then
          case "$arg" in /app/data/*) arg="$STUB_ROOT/data/${arg#/app/data/}" ;; esac
          py_arg2=$arg
          state=4
        fi
      done
      if [ -n "$py_arg2" ]; then
        PYTHONPATH="$STUB_REPO_SRC" "$STUB_PYTHON" -c "$py_code" "$py_arg1" "$py_arg2"
      else
        PYTHONPATH="$STUB_REPO_SRC" "$STUB_PYTHON" -c "$py_code" "$py_arg1"
      fi
      exit $?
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
  "inspect -f {{.State.Status}} wuwaterm-bot") printf '%s\\n' "${STUB_BOT_STATE:-}" ;;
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
  "inspect -f {{.State.Status}} wuwaterm-web")
    if [ "${STUB_WEB_ABSENT:-0}" = 1 ]; then
      if [ "${STUB_WEB_ABSENT_STYLE:-upper}" = lower ]; then
        printf 'Error: no such object: wuwaterm-web\\n' >&2
      else
        printf 'Error: No such object: wuwaterm-web\\n' >&2
      fi
      exit 1
    fi
    if [ "${STUB_WEB_INSPECT_FAILURE:-0}" = 1 ]; then
      printf 'Error response from daemon: permission denied while trying to connect to the Docker daemon socket\\n' >&2
      exit 1
    fi
    printf '%s\\n' "${STUB_WEB_STATE:-running}" ;;
  "rm -f wuwaterm-web")
    if [ "${STUB_WEB_RM_FAIL:-0}" = 1 ]; then
      printf 'Error: simulated stop failure\\n' >&2
      exit 1
    fi
    exit 0 ;;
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


def product_checkout(root: pathlib.Path) -> pathlib.Path:
    """The shape deploy/setup.sh needs to recognise a WuwaTerm-Telegram checkout."""
    product = root / "product"
    (product / "deploy").mkdir(parents=True)
    (product / "deploy" / "docker-compose.yml").write_text("services: {}\n", encoding="utf-8")
    (product / "core-lock.json").write_text('{"version": "0.8.0"}\n', encoding="utf-8")
    return product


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
    assert f"--env-file {tg_env}" in log and f"-v {install_root / 'data'}:/app/data:ro" in log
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
    assert "latest is v0.6.1" not in tg_only.stderr and ">= v0.7.0" in tg_only.stderr and "--telegram-dir" in tg_only.stderr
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
    assert f"-v {install_root / 'data'}:/app/data:ro" in log and f"-v {tg_root / 'state'}:/app/state:rw" in log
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


def test_with_telegram_refuses_when_legacy_bot_is_running(install_root):
    write_env(install_root, telegram_token="123456:stub-tg-secret")
    tg_pkg = write_telegram_package(install_root / "tg-pkg")
    result = run_setup(
        install_root, "--with-telegram", "--telegram-package", str(tg_pkg), env={"STUB_BOT_STATE": "running"}
    )
    assert result.returncode == 1 and "deprecated inline bot (wuwaterm-bot) is running" in result.stderr
    assert "run -d --name wuwaterm-telegram" not in docker_log(install_root)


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


def test_telegram_steps_pin_the_compose_project_name(install_root):
    write_env(install_root, telegram_token="123456:stub-token")
    result = run_setup(install_root, "--telegram-dir", str(product_checkout(install_root)))
    assert result.returncode == 0, result.stderr
    assert "`<project>-<service>-1`" in result.stdout and "so the container is `wuwaterm-telegram`" not in result.stdout
    assert "WUWATERM_POLL_HEALTH=1 docker compose -p wuwaterm-telegram -f deploy/docker-compose.yml up --build -d" in result.stdout
    assert "docker compose -p wuwaterm-telegram -f deploy/docker-compose.yml exec -T wuwaterm-telegram" in result.stdout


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


def test_telegram_dir_gets_the_database_and_only_the_bots_settings(install_root):
    write_env(install_root, telegram_token="123456:stub-token")
    with (install_root / ".env").open("a", encoding="utf-8") as handle:
        handle.write(
            "OWNER_USER_ID=42\nWUWATERM_API_STATE_DIR=state-api\n"
            "WUWATERM_API_WEB_EDGE_SECRET=do-not-copy\nWUWATERM_SITE_DEVICE_TOKEN=wtd1.dev123.secret\n"
        )
    product = product_checkout(install_root)
    result = run_setup(install_root, "--telegram-dir", str(product))
    assert result.returncode == 0, result.stderr
    product_env = product / ".env"
    assert mode_of(product_env) == 0o600
    values = env_values(product_env)
    assert values["TELEGRAM_BOT_TOKEN"] == "123456:stub-token" and values["OWNER_USER_ID"] == "42"
    assert values["WUWATERM_OPENAI_MODEL"] == "stub-model"
    assert not [key for key in values if key.startswith(("WUWATERM_API_", "WUWATERM_SITE_"))]
    assert "do-not-copy" not in product_env.read_text(encoding="utf-8")
    assert (product / "data" / "terms.db").read_bytes() == (install_root / "data" / "terms.db").read_bytes()
    assert mode_of(product / "state") == 0o700
    assert f"copied the database to {product}/data/terms.db" in result.stdout
    assert f"wrote {product}/.env (mode 0600)" in result.stdout
    assert not re.search(r"(build|pull|up -d --no-build) wuwaterm$", docker_log(install_root), re.MULTILINE)

    (product / "data" / "terms.db").write_text("older fixture", encoding="utf-8")
    again = run_setup(install_root, "--telegram-dir", str(product))
    assert again.returncode == 0 and "already present; keeping it" in again.stdout
    assert (product / "data" / "terms.db").read_text(encoding="utf-8") == "older fixture"


def test_telegram_dir_must_be_a_product_checkout(install_root):
    write_env(install_root, telegram_token="123456:stub-token")
    empty = install_root / "not-a-product"
    empty.mkdir()
    refused = run_setup(install_root, "--telegram-dir", str(empty))
    assert refused.returncode == 1 and "not a WuwaTerm-Telegram checkout" in refused.stderr
    itself = run_setup(install_root, "--telegram-dir", str(install_root))
    assert itself.returncode == 1 and "never share a directory" in itself.stderr
    assert not (install_root / "data" / "terms.db").exists()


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


_SHARED_POOL_DDL = (
    "CREATE TABLE shared_pool (id INTEGER PRIMARY KEY NOT NULL CHECK(id=1),"
    " second_key INTEGER NOT NULL CHECK(second_key>=0), minute_key INTEGER NOT NULL CHECK(minute_key>=0),"
    " day_key INTEGER NOT NULL CHECK(day_key>=0), upstream_used INTEGER NOT NULL CHECK(upstream_used>=0),"
    " translation_minute_used INTEGER NOT NULL CHECK(translation_minute_used>=0),"
    " terms_used INTEGER NOT NULL CHECK(terms_used>=0), translation_used INTEGER NOT NULL CHECK(translation_used>=0),"
    " character_used INTEGER NOT NULL CHECK(character_used>=0), meta_used INTEGER NOT NULL CHECK(meta_used>=0),"
    " review_used INTEGER NOT NULL CHECK(review_used>=0))"
)


def _create_legacy_pool_db(path: pathlib.Path, *, second_key: int = 123) -> None:
    import sqlite3

    with sqlite3.connect(path) as conn:
        conn.execute(_SHARED_POOL_DDL)
        conn.execute("PRAGMA application_id=0x5755544d")
        conn.execute("PRAGMA user_version=1")
        conn.execute("INSERT INTO shared_pool VALUES (1, ?, 2, 3, 4, 5, 6, 7, 8, 9, 10)", (second_key,))
        conn.commit()


def _create_uncheckpointed_wal_pool_db(
    staging_dir: pathlib.Path, target_path: pathlib.Path, *, base_key: int, wal_key: int
) -> None:
    import sqlite3

    staging_dir.mkdir(parents=True, exist_ok=True)
    staged_db = staging_dir / "tm.sqlite3"
    conn = sqlite3.connect(staged_db)
    try:
        conn.execute(_SHARED_POOL_DDL)
        conn.execute("PRAGMA application_id=0x5755544d")
        conn.execute("PRAGMA user_version=1")
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA wal_autocheckpoint=0")
        conn.execute("INSERT INTO shared_pool VALUES (1, ?, 2, 3, 4, 5, 6, 7, 8, 9, 10)", (base_key,))
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.execute("UPDATE shared_pool SET second_key = ? WHERE id = 1", (wal_key,))
        conn.commit()
        for suffix in ("", "-wal", "-shm"):
            src = pathlib.Path(f"{staged_db}{suffix}")
            if src.exists():
                dst = pathlib.Path(f"{target_path}{suffix}")
                shutil.copy2(src, dst)
                dst.chmod(0o600)
    finally:
        conn.close()
    assert (pathlib.Path(f"{target_path}-wal")).is_file() and (pathlib.Path(f"{target_path}-wal")).stat().st_size > 0
    with sqlite3.connect(f"file:{target_path}?immutable=1", uri=True) as ro_main:
        assert ro_main.execute("SELECT second_key FROM shared_pool WHERE id = 1").fetchone() == (base_key,)


def _seed_web_migration(
    root: pathlib.Path, *, db_target: str = "tm.sqlite3", extra_env: str = ""
) -> tuple[pathlib.Path, pathlib.Path, pathlib.Path, str]:
    write_env(root)
    package = write_web_package(root / "web-package", "manifest-root.json", WEB_ROOT_MANIFEST)
    state = root / "state-web"
    data = state / "data"
    data.mkdir(parents=True)
    env_text = (
        "WUWATERM_RUNTIME_MODE=selfhost\n"
        "WUWATERM_WEB_ORIGIN=https://wuwaterm.example\n"
        f"WUWATERM_WEB_EDGE_SECRET={'b' * 64}\n"
        "WUWATERM_WEB_BASE_PATH=\n"
        f"{extra_env}"
        f"WUWATERM_LOCAL_DB_PATH=/var/lib/wuwaterm-web/{db_target}\n"
    )
    (state / "web.env").write_text(env_text, encoding="utf-8")
    return package, state, data, env_text


def _run_web(root: pathlib.Path, package: pathlib.Path, *, env: dict[str, str] | None = None):
    return run_setup(
        root, "--with-web", "--web-package", str(package), "--web-origin", "https://wuwaterm.example", env=env
    )


def _seed_real_tm_db(path: pathlib.Path) -> None:
    import sqlite3

    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE tm_schema (key TEXT PRIMARY KEY NOT NULL, value TEXT NOT NULL)")
        conn.execute("INSERT INTO tm_schema VALUES ('format', 'wuwaterm-tm-v1')")
        conn.execute("PRAGMA application_id=0x5755544e")
        conn.execute("PRAGMA user_version=1")
        conn.commit()


def test_web_env_with_tm_sqlite3_pool_path_is_relocated_with_wal_backup(install_root, tmp_path):
    import sqlite3

    package, state, data, _ = _seed_web_migration(
        install_root,
        extra_env=(
            "WUWATERM_API_BASE_URL=http://127.0.0.1:8788\n"
            "WUWATERM_SITE_DEVICE_TOKEN=wtd1.dev123.secret\n"
            "WUWATERM_TRANSLATION_ENABLED=true\n"
        ),
    )
    _create_uncheckpointed_wal_pool_db(tmp_path / "wal_stage", data / "tm.sqlite3", base_key=111, wal_key=987)
    with (state / "web.env").open("a", encoding="utf-8") as handle:
        handle.write("  WUWATERM_LOCAL_DB_PATH = /var/lib/wuwaterm-web/tm.sqlite3\n")

    result = _run_web(install_root, package)

    assert result.returncode == 0, result.stderr
    assert web_env_values(install_root)["WUWATERM_LOCAL_DB_PATH"] == "/var/lib/wuwaterm-web/pool.sqlite3"
    assert [
        line for line in (state / "web.env").read_text(encoding="utf-8").splitlines() if "WUWATERM_LOCAL_DB_PATH" in line
    ] == ["WUWATERM_LOCAL_DB_PATH=/var/lib/wuwaterm-web/pool.sqlite3"]
    assert mode_of(state / "web.env") == 0o600
    assert (data / "pool.sqlite3").is_file() and mode_of(data / "pool.sqlite3") == 0o600
    for suffix in ("", "-wal", "-shm"):
        assert not (data / f"tm.sqlite3{suffix}").exists()
    with sqlite3.connect(data / "pool.sqlite3") as conn:
        assert conn.execute("SELECT second_key FROM shared_pool WHERE id = 1").fetchone() == (987,)
    assert "rm -f wuwaterm-web" in docker_log(install_root)
    assert "relocated WUWATERM_LOCAL_DB_PATH" in result.stdout


@pytest.mark.parametrize(("env_flag", "expected_err"), [
    ("STUB_WEB_RM_FAIL", "could not stop existing wuwaterm-web"),
    ("STUB_WEB_INSPECT_FAILURE", "could not inspect wuwaterm-web state"),
])
def test_web_migration_aborts_on_container_stop_or_inspect_failure(install_root, env_flag, expected_err):
    package, state, data, original_env = _seed_web_migration(install_root)
    _create_legacy_pool_db(data / "tm.sqlite3", second_key=555)
    result = _run_web(install_root, package, env={env_flag: "1"})
    assert result.returncode == 1
    assert expected_err in result.stderr
    assert (data / "tm.sqlite3").exists()
    assert not (data / "pool.sqlite3").exists()
    assert (state / "web.env").read_text(encoding="utf-8") == original_env


@pytest.mark.parametrize("style", ["upper", "lower"])
def test_web_migration_treats_an_absent_container_as_stopped_in_any_case(install_root, style):
    package, _, data, _ = _seed_web_migration(install_root)
    _create_legacy_pool_db(data / "tm.sqlite3", second_key=777)
    result = _run_web(install_root, package, env={"STUB_WEB_ABSENT": "1", "STUB_WEB_ABSENT_STYLE": style})
    assert result.returncode == 0, result.stderr
    assert web_env_values(install_root)["WUWATERM_LOCAL_DB_PATH"] == "/var/lib/wuwaterm-web/pool.sqlite3"
    assert (data / "pool.sqlite3").is_file() and not (data / "tm.sqlite3").exists()
    assert "could not inspect wuwaterm-web state" not in result.stderr


@pytest.mark.parametrize("crash_state", ["both_pool_files_env_tm", "only_new_pool_env_tm", "both_pool_files_env_pool"])
def test_web_migration_recovers_idempotently_across_crash_points(install_root, crash_state):
    import sqlite3

    package, _, data, _ = _seed_web_migration(
        install_root,
        db_target="pool.sqlite3" if crash_state == "both_pool_files_env_pool" else "tm.sqlite3",
        extra_env=(
            "WUWATERM_API_BASE_URL=http://127.0.0.1:8788\n"
            "WUWATERM_SITE_DEVICE_TOKEN=wtd1.dev123.secret\n"
            "WUWATERM_TRANSLATION_ENABLED=true\n"
        ),
    )
    _create_legacy_pool_db(data / "pool.sqlite3", second_key=777)
    if crash_state in {"both_pool_files_env_tm", "both_pool_files_env_pool"}:
        _create_legacy_pool_db(data / "tm.sqlite3", second_key=777)

    result = _run_web(install_root, package)
    assert result.returncode == 0, result.stderr
    assert web_env_values(install_root)["WUWATERM_LOCAL_DB_PATH"] == "/var/lib/wuwaterm-web/pool.sqlite3"
    assert not (data / "tm.sqlite3").exists()
    with sqlite3.connect(data / "pool.sqlite3") as conn:
        assert conn.execute("SELECT second_key FROM shared_pool WHERE id = 1").fetchone() == (777,)


@pytest.mark.parametrize("env_target", ["tm.sqlite3", "pool.sqlite3"])
def test_web_migration_fails_closed_when_both_pool_dbs_have_different_contents(install_root, env_target):
    import sqlite3

    package, state, data, original_env = _seed_web_migration(install_root, db_target=env_target)
    _create_legacy_pool_db(data / "tm.sqlite3", second_key=987)
    _create_legacy_pool_db(data / "pool.sqlite3", second_key=111)
    result = _run_web(install_root, package)
    assert result.returncode == 1
    assert "different contents" in result.stderr
    assert (state / "web.env").read_text(encoding="utf-8") == original_env
    with sqlite3.connect(data / "tm.sqlite3") as conn:
        assert conn.execute("SELECT second_key FROM shared_pool WHERE id = 1").fetchone() == (987,)
    with sqlite3.connect(data / "pool.sqlite3") as conn:
        assert conn.execute("SELECT second_key FROM shared_pool WHERE id = 1").fetchone() == (111,)
    log = docker_log(install_root)
    assert "rm -f wuwaterm-web" not in log and "run -d --name wuwaterm-web" not in log


def test_web_migration_rechecks_after_stop_to_block_toctou_write(install_root):
    import sqlite3

    package, state, data, original_env = _seed_web_migration(install_root)
    tm_db, pool_db = data / "tm.sqlite3", data / "pool.sqlite3"
    _create_legacy_pool_db(tm_db, second_key=111)
    _create_legacy_pool_db(pool_db, second_key=111)
    (install_root / "bin" / "docker").write_text(
        DOCKER_STUB.replace(
            '  "rm -f wuwaterm-web")\n',
            '  "rm -f wuwaterm-web")\n'
            '    python3 -c "import sqlite3, sys; c = sqlite3.connect(sys.argv[1]); '
            "c.execute('UPDATE shared_pool SET second_key = 987 WHERE id = 1'); "
            'c.commit(); c.close()" "$STUB_ROOT/state-web/data/tm.sqlite3"\n',
        ),
        encoding="utf-8",
    )
    result = _run_web(install_root, package)
    assert result.returncode == 1
    assert "differs from" in result.stderr and tm_db.exists()
    with sqlite3.connect(tm_db) as conn:
        assert conn.execute("SELECT second_key FROM shared_pool WHERE id = 1").fetchone() == (987,)
    with sqlite3.connect(pool_db) as conn:
        assert conn.execute("SELECT second_key FROM shared_pool WHERE id = 1").fetchone() == (111,)
    assert (state / "web.env").read_text(encoding="utf-8") == original_env
    assert "run -d --name wuwaterm-web" not in docker_log(install_root)


def test_web_migration_fails_closed_on_custom_pool_path_with_legacy_tm_sqlite3(install_root):
    import sqlite3

    package, state, data, original_env = _seed_web_migration(install_root, db_target="quota.sqlite3")
    _create_legacy_pool_db(data / "quota.sqlite3", second_key=111)
    _create_legacy_pool_db(data / "tm.sqlite3", second_key=987)
    result = _run_web(install_root, package)
    assert result.returncode == 1
    assert "refusing to delete legacy admission pool" in result.stderr
    assert (state / "web.env").read_text(encoding="utf-8") == original_env
    with sqlite3.connect(data / "tm.sqlite3") as conn:
        assert conn.execute("SELECT second_key FROM shared_pool WHERE id = 1").fetchone() == (987,)
    with sqlite3.connect(data / "quota.sqlite3") as conn:
        assert conn.execute("SELECT second_key FROM shared_pool WHERE id = 1").fetchone() == (111,)
    log = docker_log(install_root)
    assert "rm -f wuwaterm-web" not in log and "run -d --name wuwaterm-web" not in log


@pytest.mark.parametrize("pool_name", ["quota.sqlite3", "pool.sqlite3"])
def test_web_rerun_keeps_real_tm_sqlite3_untouched(install_root, pool_name):
    import sqlite3

    package, _, data, _ = _seed_web_migration(
        install_root,
        db_target=pool_name,
        extra_env=(
            "WUWATERM_API_BASE_URL=http://127.0.0.1:8788\n"
            "WUWATERM_SITE_DEVICE_TOKEN=wtd1.dev123.secret\n"
            "WUWATERM_TRANSLATION_ENABLED=true\n"
        ),
    )
    _create_legacy_pool_db(data / pool_name, second_key=222)
    _seed_real_tm_db(data / "tm.sqlite3")
    result = _run_web(install_root, package)
    assert result.returncode == 0, result.stderr
    assert (data / "tm.sqlite3").is_file()
    with sqlite3.connect(data / "tm.sqlite3") as tm_conn:
        assert tm_conn.execute("SELECT value FROM tm_schema WHERE key='format'").fetchone() == ("wuwaterm-tm-v1",)


@pytest.mark.parametrize("kind", ["tm_db", "unknown_sqlite", "non_sqlite"])
def test_web_env_with_tm_sqlite3_pool_path_fails_closed_on_unrecognized_file(install_root, kind):
    import sqlite3

    package, state, data, original_env = _seed_web_migration(install_root)
    target = data / "tm.sqlite3"
    if kind == "tm_db":
        _seed_real_tm_db(target)
    elif kind == "unknown_sqlite":
        with sqlite3.connect(target) as conn:
            conn.execute("CREATE TABLE other_app (id INTEGER PRIMARY KEY)")
    else:
        target.write_text("not a sqlite file\n", encoding="utf-8")

    result = _run_web(install_root, package)
    assert result.returncode == 1
    assert "refusing to migrate" in result.stderr
    assert (state / "web.env").read_text(encoding="utf-8") == original_env
    assert target.exists() and not (data / "pool.sqlite3").exists()
    log = docker_log(install_root)
    assert "rm -f wuwaterm-web" not in log and "run -d --name wuwaterm-web" not in log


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


def test_web_package_built_for_another_prefix_is_refused(install_root):
    write_env(install_root)
    package = write_web_package(install_root / "web-prefix-package", "manifest-prefix.json", WEB_PREFIX_MANIFEST)
    result = _run_web(install_root, package)
    assert result.returncode == 1 and "built for base path /private" in result.stderr
    assert "run -d --name wuwaterm-web" not in docker_log(install_root)


def test_status_reports_without_creating_anything(install_root):
    write_env(install_root)
    result = run_setup(install_root, "--status")
    assert result.returncode == 0
    for token in ("WuwaTerm status", "api:", "telegram:     not installed (standalone product)", "legacy bot:   not installed", "web:"):
        assert token in result.stdout
    assert not (install_root / "data").exists() and not (install_root / "state").exists()
    assert all(m not in docker_log(install_root) for m in ("up -d", " build", "run --rm", "rm -f", " pull"))


def test_status_tells_the_two_telegram_installations_apart(install_root):
    write_env(install_root)
    result = run_setup(install_root, "--status", env={"STUB_PRODUCT_STATE": "running", "STUB_BOT_STATE": "exited"})
    assert result.returncode == 0
    assert "telegram:     running (standalone product)" in result.stdout
    assert "legacy bot:   exited (deprecated inline bot)" in result.stdout


def test_status_finds_a_product_container_named_after_its_compose_project(install_root):
    write_env(install_root)
    result = run_setup(
        install_root, "--status",
        env={"STUB_PRODUCT_LABEL_IDS": "deploy-wuwaterm-telegram-1", "STUB_AUTO_PRODUCT_STATE": "running"},
    )
    assert result.returncode == 0
    assert "telegram:     running (standalone product)" in result.stdout and "legacy bot:   not installed" in result.stdout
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


def test_release_defaults_match_the_recorded_snapshot_and_the_guide():
    constants, recorded = _constants(), _recorded_tags()
    top = (ROOT / "docs" / "products.md").read_text(encoding="utf-8").split("## 版本与兼容")[0]
    assert constants["DEFAULT_TELEGRAM_VERSION"] == recorded["telegram"]
    assert re.search(r"当前\s*`([0-9]+\.[0-9]+\.[0-9]+)`\s*已正式发布", top).group(1) == recorded["telegram"].lstrip("v")
    assert constants["DEFAULT_WEB_VERSION"] == recorded["web"]
    assert re.search(r"Web\s*(v[0-9]+\.[0-9]+\.[0-9]+)\s*发布页", top).group(1) == recorded["web"]
    assert constants["DEFAULT_WINDOWS_VERSION"] == recorded["windows"]


@pytest.mark.parametrize("with_snapshot", [True, False])
def test_telegram_release_tag_from_snapshot_or_constant(install_root, with_snapshot):
    if with_snapshot:
        (install_root / "contracts").mkdir()
        shutil.copy2(ROOT / "contracts" / "products.json", install_root / "contracts" / "products.json")
    write_env(install_root, telegram_token="1:stub-token")
    tag = _recorded_tags()["telegram"]
    result = run_setup(install_root, "--telegram-dir", str(product_checkout(install_root)))
    assert result.returncode == 0, result.stderr
    assert f"release {tag}" in result.stdout
    assert f"wuwaterm_telegram-{tag.lstrip('v')}-py3-none-any.whl" in result.stdout
    if with_snapshot:
        (install_root / "curl.log").unlink()
        older = run_setup(install_root, "--with-telegram", env={"WUWATERM_TELEGRAM_VERSION": "v0.6.1"})
        assert older.returncode == 1 and "v0.6.1 does not include the HTTP Core backend" in older.stderr
        assert not (install_root / "curl.log").exists()
        assert run_setup(install_root, "--with-telegram").returncode == 1
        assert f"/releases/download/{tag}/SHA256SUMS" in (install_root / "curl.log").read_text(encoding="utf-8")


@pytest.mark.parametrize(("version", "expected"), [
    ("v0.1.0", "/releases/download/v0.1.0/manifest-root.json"),
    ("latest", "/releases/latest/download/manifest-root.json"),
    (None, None),
])
def test_the_web_release_is_an_addressable_version_or_latest(install_root, version, expected):
    write_env(install_root)
    env = {"WUWATERM_WEB_VERSION": version} if version is not None else None
    result = run_setup(install_root, "--with-web", "--web-origin", "https://wuwaterm.example", env=env)
    assert result.returncode == 1
    expected_path = expected or f"/releases/download/{_recorded_tags()['web']}/manifest-root.json"
    assert expected_path in (install_root / "curl.log").read_text(encoding="utf-8")
    assert not (install_root / "data" / "terms.db").exists()


@pytest.mark.parametrize("version", ["0.1.1", "v", "vX.Y", "main"])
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
    "", "#WUWATERM_API_KNOWLEDGE_DB_PATH=/app/data/knowledge.db\n",
    "WUWATERM_API_KNOWLEDGE_DB_PATH=\n", "WUWATERM_API_KNOWLEDGE_DB_PATH= # explicitly disabled\n",
])
def test_unconfigured_or_empty_knowledge_path_skips_kb_even_with_leftover_file(install_root, kb_env_line):
    data = _seed_kb(install_root, kb_env=kb_env_line, kb_bytes=b"leftover-kb")
    result = run_setup(install_root, env={"STUB_KB_EXISTING_VERIFY_FAIL": "1"})
    assert result.returncode == 0, result.stderr
    log = docker_log(install_root)
    assert all(tok not in log for tok in ("wuwaterm-builder", "refresh-data", "build-kb", "verify-kb", "verify_knowledge_db.py"))
    assert sum("pull wuwaterm-api" in line for line in log.splitlines()) == 1
    assert (data / "knowledge.db").read_text(encoding="utf-8") == "leftover-kb"
    assert "knowledge:    data/knowledge.db present (" in result.stdout and "not configured)" in result.stdout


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


def _write_sqlite_meta_db(path: pathlib.Path, table: str, source_commit: object) -> None:
    import sqlite3

    if path.exists():
        path.unlink()
    with sqlite3.connect(path) as conn:
        conn.execute(f"CREATE TABLE {table} (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        conn.execute(f"INSERT INTO {table}(key, value) VALUES (?, ?)", ("source_commit", source_commit))
        conn.commit()


def test_legacy_v0170_images_enforce_source_parity_without_allowing_cross_source(install_root):
    import sys
    from wuwaterm.constants import get_source_profile

    pinned = get_source_profile("arikatsu").pinned_commit
    old_c, other_c = "aaaa111122223333444455556666777788889999", "bbbb111122223333444455556666777788889999"
    assert pinned not in {old_c, other_c}
    data = _seed_kb(install_root, terms_text=None)
    terms_path, kb_path = data / "terms.db", data / "knowledge.db"
    base_env = {
        "STUB_API_KB_VERIFY_EXIT": "2", "STUB_CHECK_TERMS_SOURCE_EXIT": "2",
        "STUB_EXEC_INLINE_PY": "1", "STUB_PYTHON": sys.executable, "STUB_REPO_SRC": str(ROOT / "src"),
    }

    _write_sqlite_meta_db(terms_path, "metadata", pinned)
    _write_sqlite_meta_db(kb_path, "kb_metadata", pinned)
    orig_bytes, orig_ino = kb_path.read_bytes(), kb_path.stat().st_ino
    assert run_setup(install_root, env=base_env).returncode == 0
    assert "--require-source-commit" in docker_log(install_root) and "wuwaterm-builder" not in docker_log(install_root)
    assert kb_path.read_bytes() == orig_bytes and kb_path.stat().st_ino == orig_ino

    (install_root / "docker.log").unlink()
    _write_sqlite_meta_db(terms_path, "metadata", old_c)
    _write_sqlite_meta_db(kb_path, "kb_metadata", other_c)
    cross_bytes, cross_ino = kb_path.read_bytes(), kb_path.stat().st_ino
    res_block = run_setup(install_root, env={**base_env, "STUB_LEGACY_API_KB_VERIFY_FAIL": "0"})
    assert res_block.returncode == 1
    assert all(x in res_block.stderr for x in (old_c[:12], other_c[:12], pinned[:12]))
    assert "together" in res_block.stderr.lower() and "refresh-data" not in res_block.stderr.lower()
    assert all(tok not in docker_log(install_root) for tok in ("wuwaterm-builder verify-kb", "refresh-data", "build-kb", "up -d"))
    assert kb_path.read_bytes() == cross_bytes and kb_path.stat().st_ino == cross_ino

    (install_root / "docker.log").unlink()
    _write_sqlite_meta_db(terms_path, "metadata", pinned)
    _write_sqlite_meta_db(kb_path, "kb_metadata", old_c)
    (data / "wutheringdata").mkdir()
    assert run_setup(install_root, env={**base_env, "STUB_LEGACY_API_KB_VERIFY_FAIL": "0", "STUB_KB_BUILD_CONTENT": "legacy-rebuilt-kb"}).returncode == 0
    assert "wuwaterm-builder build-kb --atomic" in docker_log(install_root)
    assert kb_path.read_text(encoding="utf-8").strip() == "legacy-rebuilt-kb"

    kb_path.unlink()
    (data / "wutheringdata").rmdir()
    for term_commit, expected_err in ((old_c, old_c[:12]), ("unknown", "exit 1")):
        (install_root / "docker.log").unlink()
        _write_sqlite_meta_db(terms_path, "metadata", term_commit)
        r = run_setup(install_root, env=base_env)
        assert r.returncode == 1 and expected_err in r.stderr
        assert "refresh-data" not in docker_log(install_root) and "build-kb" not in docker_log(install_root)
    (install_root / "docker.log").unlink()
    _write_sqlite_meta_db(terms_path, "metadata", pinned)
    assert run_setup(install_root, env={**base_env, "STUB_KB_BUILD_CONTENT": "legacy-initial-kb"}).returncode == 0
    assert "wuwaterm-builder refresh-data" in docker_log(install_root) and kb_path.read_text(encoding="utf-8").strip() == "legacy-initial-kb"

    (install_root / "docker.log").unlink()
    _write_sqlite_meta_db(terms_path, "metadata", old_c)
    _write_sqlite_meta_db(kb_path, "kb_metadata", other_c)
    fb_bytes, fb_ino = kb_path.read_bytes(), kb_path.stat().st_ino
    r5 = run_setup(install_root, env={**base_env, "STUB_API_KB_VERIFY_EXIT": "1", "STUB_BUILDER_KB_VERIFY_EXIT": "2", "STUB_KB_EXISTING_VERIFY_FAIL": "0"})
    assert r5.returncode == 1 and all(x in r5.stderr for x in (old_c[:12], other_c[:12], pinned[:12]))
    assert "wuwaterm-builder verify-kb" in docker_log(install_root)
    assert all(tok not in docker_log(install_root) for tok in ("refresh-data", "build-kb", "up -d"))
    assert kb_path.read_bytes() == fb_bytes and kb_path.stat().st_ino == fb_ino


def test_legacy_inline_checks_read_uncheckpointed_wal_from_terms_db(install_root):
    import sqlite3
    import sys
    from wuwaterm.constants import get_source_profile

    pinned = get_source_profile("arikatsu").pinned_commit
    old_c = "aaaa111122223333444455556666777788889999"
    data = _seed_kb(install_root, terms_text=None)
    terms_path, kb_path = data / "terms.db", data / "knowledge.db"
    with sqlite3.connect(terms_path) as init_conn:
        init_conn.execute("PRAGMA journal_mode=WAL;")
        init_conn.execute("CREATE TABLE metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        init_conn.execute("INSERT INTO metadata(key, value) VALUES ('source_commit', ?)", (old_c,))
        init_conn.commit()
        init_conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")

    wal_writer = sqlite3.connect(terms_path)
    try:
        wal_writer.execute("PRAGMA wal_autocheckpoint = 0;")
        wal_writer.execute("UPDATE metadata SET value = ? WHERE key = 'source_commit'", (pinned,))
        wal_writer.commit()
        assert (data / "terms.db-wal").is_file() and (data / "terms.db-wal").stat().st_size > 0
        with sqlite3.connect(f"{terms_path.resolve().as_uri()}?mode=ro&immutable=1", uri=True) as imm:
            assert imm.execute("SELECT value FROM metadata WHERE key = 'source_commit'").fetchone()[0] == old_c
        inline_env = {
            "STUB_API_KB_VERIFY_EXIT": "2", "STUB_CHECK_TERMS_SOURCE_EXIT": "2",
            "STUB_EXEC_INLINE_PY": "1", "STUB_PYTHON": sys.executable, "STUB_REPO_SRC": str(ROOT / "src"),
        }
        _write_sqlite_meta_db(kb_path, "kb_metadata", pinned)
        assert run_setup(install_root, env=inline_env).returncode == 0
        assert "wuwaterm-builder" not in docker_log(install_root)
        kb_path.unlink()
        (install_root / "docker.log").unlink()
        assert run_setup(install_root, env={**inline_env, "STUB_KB_BUILD_CONTENT": "wal-rebuilt-kb"}).returncode == 0
        assert "wuwaterm-builder build-kb --atomic" in docker_log(install_root)
        assert kb_path.read_text(encoding="utf-8").strip() == "wal-rebuilt-kb"
    finally:
        wal_writer.close()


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


def test_symlinked_env_preserves_single_db_baseline_and_rejects_configured_kb(install_root):
    real_env = install_root / ".env.target"
    real_env.write_text(
        "WUWATERM_OPENAI_BASE_URL=https://model.invalid/v1\n"
        "WUWATERM_OPENAI_API_KEY=stub-key-value\nWUWATERM_OPENAI_MODEL=stub-model\nWUWATERM_API_PORT=8788\n",
        encoding="utf-8",
    )
    (install_root / ".env").symlink_to(real_env)
    (install_root / "data").mkdir()
    (install_root / "data" / "terms.db").write_text("existing-terms", encoding="utf-8")
    assert run_setup(install_root).returncode == 0 and "wuwaterm-builder" not in docker_log(install_root)

    (install_root / "docker.log").unlink()
    with real_env.open("a", encoding="utf-8") as handle:
        handle.write("WUWATERM_API_KNOWLEDGE_DB_PATH=/app/data/knowledge.db\n")
    refused = run_setup(install_root)
    assert refused.returncode == 1 and ".env must not be a symlink" in refused.stderr
    assert "wuwaterm-builder" not in docker_log(install_root) and "up -d" not in docker_log(install_root)


@pytest.mark.parametrize(("sidecar_suffix", "dangling_symlink"), [
    ("-wal", False), ("-shm", False), ("-journal", False), ("-wal", True),
])
@pytest.mark.parametrize("before_promote", [False, True])
def test_configured_knowledge_destination_sidecars_fail_closed(
    install_root, sidecar_suffix, dangling_symlink, before_promote
):
    data = _seed_kb(install_root, kb_bytes=b"previous-kb", upstream=before_promote)
    kb_path, sidecar_path = data / "knowledge.db", data / f"knowledge.db{sidecar_suffix}"
    env = None
    if before_promote:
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
    assert all(w in sl for w in ("sidecar", "checkpoint", "recover")) and f"data/knowledge.db{sidecar_suffix}" in result.stderr
    assert kb_path.read_text(encoding="utf-8") == "previous-kb"
    assert sidecar_path.is_symlink() if dangling_symlink else sidecar_path.exists()
    log = docker_log(install_root)
    assert "up -d" not in log
    if before_promote:
        assert "wuwaterm-builder build-kb --atomic" in log
        for suffix in ("", "-wal", "-shm", "-journal"):
            assert not (data / f"knowledge.candidate.db{suffix}").exists() and not (data / f"knowledge.candidate.db{suffix}").is_symlink()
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
