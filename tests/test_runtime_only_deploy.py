"""Focused transaction tests for the explicit runtime-only deployment path."""

from __future__ import annotations

import hashlib
import json
import os
import signal
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

from test_deploy_scripts import (  # noqa: E402
    NEW_COMMIT,
    OLD_COMMIT,
    _make_deploy_harness,
)
from scripts.deployment_manifest import (
    build_manifest,
    publish_commit_pointer,
    write_manifest,
)


OLD_RUNTIME_IMAGE_ID = "sha256:" + "1" * 64
NEW_RUNTIME_IMAGE_ID = "sha256:" + "2" * 64
ALT_COMMIT = "a" * 40
NEXT_COMMIT = "b" * 40
ALT_RUNTIME_IMAGE_ID = "sha256:" + "a" * 64
NEXT_RUNTIME_IMAGE_ID = "sha256:" + "b" * 64


def _snapshot_file(path: Path) -> tuple[bool, bytes | None, tuple[int, int, int, int] | None]:
    if not path.exists():
        return False, None, None
    stat = path.stat()
    return (
        True,
        path.read_bytes(),
        (stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns),
    )


def _snapshot_database(root: Path) -> dict[str, object]:
    return {
        "terms": _snapshot_file(root / "data" / "terms.db"),
        "wal": _snapshot_file(root / "data" / "terms.db-wal"),
        "shm": _snapshot_file(root / "data" / "terms.db-shm"),
        "journal": _snapshot_file(root / "data" / "terms.db-journal"),
    }


def _write_runtime_fake_docker(root: Path) -> None:
    fake_docker = root.parent / "bin" / "docker"
    fake_docker.write_text(
        "#!/bin/sh\n"
        "set -eu\n"
        ": \"${FAKE_DEPLOY_ROOT:?}\"\n"
        f"target_commit=\"${{RUNTIME_FAKE_HEAD_COMMIT:-{NEW_COMMIT}}}\"\n"
        "printf '%s|%s\\n' \"${WUWATERM_RUNTIME_IMAGE:-unset}\" \"$*\" "
        ">> \"$FAKE_DEPLOY_ROOT/docker.log\"\n"
        "printf 'docker %s\\n' \"$*\" >> \"$FAKE_DEPLOY_ROOT/actions.log\"\n"
        # A release without an explicit container_name runs under the Compose
        # project prefix; the service label is what identifies it, and the
        # lookup answers container ids one per line like `docker ps -aq`.
        "if [ \"${1:-}\" = ps ]; then\n"
        "  case \"$*\" in\n"
        "    *com.docker.compose.service=wuwaterm-telegram*)"
        " cat \"$FAKE_DEPLOY_ROOT/telegram-label-ids\" 2>/dev/null || true ;;\n"
        "  esac\n"
        "  exit 0\n"
        "fi\n"
        "service=\n"
        "case \"$*\" in\n"
        # An auto-named product container is its own object with its own state.
        "  *deploy-wuwaterm-telegram-1*) service=deploy-wuwaterm-telegram-1 ;;\n"
        # The standalone Telegram product is a separate container; its running
        # state decides whether the in-Core bot may run beside it.
        "  *wuwaterm-telegram*) service=telegram ;;\n"
        "  *wuwaterm-api*) service=api ;;\n"
        "  *wuwaterm-bot*|*' wuwaterm '*) service=bot ;;\n"
        "esac\n"
        "if [ \"${1:-}\" = inspect ]; then\n"
        # A container that does not exist answers with the daemon's own "No
        # such object", which is PROVEN absence rather than an empty answer.
        "  if [ ! -f \"$FAKE_DEPLOY_ROOT/$service-present\" ]; then\n"
        "    name=wuwaterm-bot\n"
        "    case \"$*\" in *wuwaterm-api*) name=wuwaterm-api ;; *wuwaterm-telegram*) name=wuwaterm-telegram ;; esac\n"
        "    printf 'Error response from daemon: No such object: %s\\n' \"$name\" >&2\n"
        "    exit 1\n"
        "  fi\n"
        "  case \"$*\" in\n"
        "    *State.Running*) cat \"$FAKE_DEPLOY_ROOT/$service-running\" ;;\n"
        "    *Config.Image*) cat \"$FAKE_DEPLOY_ROOT/$service-ref\" ;;\n"
        "    *'.Config.Env'*)\n"
        "      if [ -f \"$FAKE_DEPLOY_ROOT/$service-env.json\" ]; then\n"
        "        cat \"$FAKE_DEPLOY_ROOT/$service-env.json\"\n"
        "      else\n"
        "        kb_line=\"$(grep -E '^(export[[:space:]]+)?WUWATERM_API_KNOWLEDGE_DB_PATH=' \"$FAKE_DEPLOY_ROOT/.env\" 2>/dev/null | tail -n 1 || true)\"\n"
        "        kb_line=\"${kb_line#export }\"\n"
        "        kb_val=\"${kb_line#*=}\"\n"
        "        kb_val=\"${kb_val%%#*}\"\n"
        "        kb_val=\"$(printf '%s' \"$kb_val\" | sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//' -e 's/^\"//' -e 's/\"$//' -e \"s/^'//\" -e \"s/'$//\")\"\n"
        "        if [ -n \"$kb_val\" ]; then\n"
        "          printf '[\"WUWATERM_API_KNOWLEDGE_DB_PATH=%s\"]\\n' \"$kb_val\"\n"
        "        else\n"
        "          printf '[]\\n'\n"
        "        fi\n"
        "      fi ;;\n"
        "    *'.Mounts'*) printf '[{\"Type\":\"bind\",\"Source\":\"%s/data\",\"Destination\":\"/app/data\",\"Mode\":\"ro\",\"RW\":false}]\\n' \"$FAKE_DEPLOY_ROOT\" ;;\n"
        "    *) cat \"$FAKE_DEPLOY_ROOT/$service-image\" ;;\n"
        "  esac\n"
        "  exit 0\n"
        "fi\n"
        "if [ \"${1:-}\" = image ] && [ \"${2:-}\" = inspect ]; then\n"
        "  ref=\"$5\"\n"
        "  case \"$ref\" in *rollback*) if [ ! -f \"$FAKE_DEPLOY_ROOT/tag-$ref\" ]; then exit 46; fi ;; esac\n"
        f"  case \"$ref\" in *rollback*|*old*) image_id='{OLD_RUNTIME_IMAGE_ID}'; revision='{OLD_COMMIT}' ;; *{ALT_COMMIT}*) image_id='{ALT_RUNTIME_IMAGE_ID}'; revision='{ALT_COMMIT}' ;; *{NEXT_COMMIT}*) image_id='{NEXT_RUNTIME_IMAGE_ID}'; revision='{NEXT_COMMIT}' ;; *) image_id='{NEW_RUNTIME_IMAGE_ID}'; revision=\"$target_commit\" ;; esac\n"
        "  if [ -f \"$FAKE_DEPLOY_ROOT/tag-$ref\" ]; then\n"
        "    image_id=\"$(cat \"$FAKE_DEPLOY_ROOT/tag-$ref\")\"\n"
        f"    case \"$image_id\" in '{OLD_RUNTIME_IMAGE_ID}') revision='{OLD_COMMIT}' ;; '{ALT_RUNTIME_IMAGE_ID}') revision='{ALT_COMMIT}' ;; '{NEXT_RUNTIME_IMAGE_ID}') revision='{NEXT_COMMIT}' ;; *) revision='{NEW_COMMIT}' ;; esac\n"
        "  fi\n"
        "  if [ \"${RUNTIME_FAKE_TARGET_IMAGE_MISSING:-0}\" = 1 ] && [ -z \"$(cat \"$FAKE_DEPLOY_ROOT/target-image-created\" 2>/dev/null || true)\" ]; then\n"
        f"    case \"$ref\" in *{NEW_COMMIT}*) exit 46 ;; esac\n"
        "  fi\n"
        "  if [ \"${RUNTIME_FAKE_ROLLBACK_ALIAS_MISSING:-0}\" = 1 ] && [ -z \"$(cat \"$FAKE_DEPLOY_ROOT/rollback-tag-created\" 2>/dev/null || true)\" ]; then\n"
        "    case \"$ref\" in *rollback*) exit 46 ;; esac\n"
        "  fi\n"
        "  case \"$*\" in\n"
        "    *Config.Labels*) if [ \"${RUNTIME_FAKE_LABEL_FAIL:-0}\" = 1 ]; then case \"$ref\" in *\"$target_commit\") exit 54 ;; esac; fi; printf '%s\\n' \"$revision\" ;;\n"
        "    *) printf '%s\\n' \"$image_id\" ;;\n"
        "  esac\n"
        "  exit 0\n"
        "fi\n"
        "if [ \"${1:-}\" = image ] && [ \"${2:-}\" = tag ]; then\n"
        "  if [ \"${RUNTIME_FAKE_TAG_FAIL:-0}\" = 1 ]; then exit 53; fi\n"
        "  if [ \"${RUNTIME_FAKE_BLOCK_PHASE:-}\" = tag ]; then\n"
        "    if [ -n \"${RUNTIME_FAKE_CHILD_PID_FILE:-}\" ]; then printf '%s' \"$$\" > \"$RUNTIME_FAKE_CHILD_PID_FILE\"; fi\n"
        "    printf ready > \"${RUNTIME_FAKE_BLOCK_FILE:?}\"\n"
        "    while [ ! -e \"${RUNTIME_FAKE_RELEASE_FILE:?}\" ]; do sleep 0.05; done\n"
        "  fi\n"
        "  printf '%s\\n' \"$3\" > \"$FAKE_DEPLOY_ROOT/tag-$4\"\n"
        "  printf done > \"$FAKE_DEPLOY_ROOT/rollback-tag-created\"\n"
        "  exit 0\n"
        "fi\n"
        "if [ \"${1:-}\" = compose ]; then\n"
        "  case \"$*\" in\n"
        "    *' stop '*wuwaterm*)\n"
        "      if [ \"${RUNTIME_FAKE_BLOCK_PHASE:-}\" = stop ]; then\n"
        "        printf ready > \"${RUNTIME_FAKE_BLOCK_FILE:?}\"\n"
        "        while [ ! -e \"${RUNTIME_FAKE_RELEASE_FILE:?}\" ]; do sleep 0.05; done\n"
        "        if [ -n \"${RUNTIME_FAKE_DONE_FILE:-}\" ]; then printf done > \"$RUNTIME_FAKE_DONE_FILE\"; fi\n"
        "      fi\n"
        "      mode=\"${RUNTIME_FAKE_STOP:-all}\"\n"
        "      if [ \"${RUNTIME_FAKE_ROLLBACK_STOP:-0}\" = 1 ] && [ -e \"$FAKE_DEPLOY_ROOT/new-started\" ]; then exit 47; fi\n"
        "      case \"$mode\" in\n"
        "        bot) printf 'false\\n' > \"$FAKE_DEPLOY_ROOT/bot-running\"; exit 42 ;;\n"
        "        api) printf 'false\\n' > \"$FAKE_DEPLOY_ROOT/bot-running\"; printf 'false\\n' > \"$FAKE_DEPLOY_ROOT/api-running\"; exit 42 ;;\n"
        "      esac\n"
        "      if [ \"${RUNTIME_FAKE_STOP_ENABLE_KB:-0}\" = 1 ] && [ ! -f \"$FAKE_DEPLOY_ROOT/stop-kb-enabled\" ]; then\n"
        "        printf done > \"$FAKE_DEPLOY_ROOT/stop-kb-enabled\"\n"
        "        printf 'WUWATERM_API_KNOWLEDGE_DB_PATH=/app/data/knowledge.db\\n' >> \"$FAKE_DEPLOY_ROOT/.env\"\n"
        "      fi\n"
        "      printf 'false\\n' > \"$FAKE_DEPLOY_ROOT/bot-running\"\n"
        "      printf 'false\\n' > \"$FAKE_DEPLOY_ROOT/api-running\"\n"
        "      ;;\n"
        "    *' build '*wuwaterm*)\n"
        "      if [ \"${RUNTIME_FAKE_BUILD_CHANGE_DB:-0}\" = 1 ]; then printf external-build-change >> \"$FAKE_DEPLOY_ROOT/data/terms.db\"; fi\n"
        "      if [ \"${RUNTIME_FAKE_BUILD_CHANGE_KB:-0}\" = 1 ]; then printf external-kb-change >> \"$FAKE_DEPLOY_ROOT/${RUNTIME_FAKE_KB_RELPATH:-data/knowledge.db}\"; fi\n"
        "      if [ \"${RUNTIME_FAKE_BUILD_ENABLE_KB:-0}\" = 1 ]; then printf 'WUWATERM_API_KNOWLEDGE_DB_PATH=/app/data/knowledge.db\\n' >> \"$FAKE_DEPLOY_ROOT/.env\"; fi\n"
        "      if [ \"${RUNTIME_FAKE_BUILD_FAIL:-0}\" = 1 ]; then exit 51; fi\n"
        "      printf 'built\\n' > \"$FAKE_DEPLOY_ROOT/runtime-built\"\n"
        "      printf done > \"$FAKE_DEPLOY_ROOT/target-image-created\"\n"
        "      ;;\n"
        "    *' up -d '*wuwaterm*)\n"
        # A stopped bot object that vanishes while the replacement starts is
        # the state a rollback has to repair from its own record. The opposite
        # injection puts an object back where the record says there is none.
        "      case \"$*\" in *wuwaterm-api*)\n"
        "        if [ \"${RUNTIME_FAKE_BOT_VANISHES_ON_API_UP:-0}\" = 1 ] \\\n"
        "          && [ ! -f \"$FAKE_DEPLOY_ROOT/bot-vanished\" ]; then\n"
        "          printf gone > \"$FAKE_DEPLOY_ROOT/bot-vanished\"\n"
        "          rm -f \"$FAKE_DEPLOY_ROOT/bot-present\"\n"
        "        fi\n"
        "        if [ \"${RUNTIME_FAKE_BOT_APPEARS_ON_API_UP:-0}\" = 1 ] \\\n"
        "          && [ ! -f \"$FAKE_DEPLOY_ROOT/bot-appeared\" ]; then\n"
        "          printf present > \"$FAKE_DEPLOY_ROOT/bot-appeared\"\n"
        "          printf '1\\n' > \"$FAKE_DEPLOY_ROOT/bot-present\"\n"
        f"          printf '{NEW_RUNTIME_IMAGE_ID}\\n' > \"$FAKE_DEPLOY_ROOT/bot-image\"\n"
        "          printf '%s\\n' \"${WUWATERM_RUNTIME_IMAGE:-unset}\" > \"$FAKE_DEPLOY_ROOT/bot-ref\"\n"
        "          printf 'false\\n' > \"$FAKE_DEPLOY_ROOT/bot-running\"\n"
        "        fi ;;\n"
        "      esac\n"
        "      if [ \"${RUNTIME_FAKE_BLOCK_PHASE:-}\" = start ]; then\n"
        "        if [ -n \"${RUNTIME_FAKE_CHILD_PID_FILE:-}\" ]; then printf '%s' \"$$\" > \"$RUNTIME_FAKE_CHILD_PID_FILE\"; fi\n"
        "        printf ready > \"${RUNTIME_FAKE_BLOCK_FILE:?}\"\n"
        "        while [ ! -e \"${RUNTIME_FAKE_RELEASE_FILE:?}\" ]; do sleep 0.05; done\n"
        "        if [ -n \"${RUNTIME_FAKE_DONE_FILE:-}\" ]; then printf done > \"$RUNTIME_FAKE_DONE_FILE\"; fi\n"
        "      fi\n"
        "      image=\"${WUWATERM_RUNTIME_IMAGE:-unset}\"\n"
        "      case \"$image\" in *rollback*) ;; *) printf started > \"$FAKE_DEPLOY_ROOT/new-started\" ;; esac\n"
        "      case \"$image\" in\n"
        "        *rollback*)\n"
        "          image_id=\"$(cat \"$FAKE_DEPLOY_ROOT/tag-$image\")\"\n"
        "          ;;\n"
        "        *)\n"
        f"          case \"$image\" in *{ALT_COMMIT}*) image_id='{ALT_RUNTIME_IMAGE_ID}' ;; *{NEXT_COMMIT}*) image_id='{NEXT_RUNTIME_IMAGE_ID}' ;; *) image_id='{NEW_RUNTIME_IMAGE_ID}' ;; esac\n"
        "          ;;\n"
        "      esac\n"
        # Only the services named on the command line move: a surface this
        # deployment did not start keeps its own state.
        "      for service in \"$@\"; do\n"
        "        case \"$service\" in\n"
        "          wuwaterm)\n"
        "            printf '%s\\n' \"$image_id\" > \"$FAKE_DEPLOY_ROOT/bot-image\"\n"
        "            printf '%s\\n' \"$image\" > \"$FAKE_DEPLOY_ROOT/bot-ref\"\n"
        "            printf 'true\\n' > \"$FAKE_DEPLOY_ROOT/bot-running\"\n"
        "            printf '1\\n' > \"$FAKE_DEPLOY_ROOT/bot-present\"\n"
        "            case \"$image\" in *rollback*) if [ \"${RUNTIME_FAKE_ROLLBACK_START:-}\" = bot ]; then exit 46; fi ;; *) if [ \"${RUNTIME_FAKE_START:-}\" = bot ]; then exit 43; fi ;; esac\n"
        "            ;;\n"
        "          wuwaterm-api)\n"
        "            case \"$image\" in *rollback*) if [ \"${RUNTIME_FAKE_ROLLBACK_START:-}\" = api ]; then exit 46; fi ;; esac\n"
        "            printf '%s\\n' \"$image_id\" > \"$FAKE_DEPLOY_ROOT/api-image\"\n"
        "            printf '%s\\n' \"$image\" > \"$FAKE_DEPLOY_ROOT/api-ref\"\n"
        "            printf 'true\\n' > \"$FAKE_DEPLOY_ROOT/api-running\"\n"
        "            printf '1\\n' > \"$FAKE_DEPLOY_ROOT/api-present\"\n"
        "            kb_line=\"$(grep -E '^(export[[:space:]]+)?WUWATERM_API_KNOWLEDGE_DB_PATH=' \"$FAKE_DEPLOY_ROOT/.env\" 2>/dev/null | tail -n 1 || true)\"\n"
        "            kb_line=\"${kb_line#export }\"\n"
        "            kb_val=\"${kb_line#*=}\"\n"
        "            kb_val=\"${kb_val%%#*}\"\n"
        "            kb_val=\"$(printf '%s' \"$kb_val\" | sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//' -e 's/^\"//' -e 's/\"$//' -e \"s/^'//\" -e \"s/'$//\")\"\n"
        "            if [ -n \"$kb_val\" ]; then\n"
        "              printf '[\"WUWATERM_API_KNOWLEDGE_DB_PATH=%s\"]\\n' \"$kb_val\" > \"$FAKE_DEPLOY_ROOT/api-env.json\"\n"
        "            else\n"
        "              printf '[]\\n' > \"$FAKE_DEPLOY_ROOT/api-env.json\"\n"
        "            fi\n"
        "            case \"$image\" in *rollback*) ;; *) if [ \"${RUNTIME_FAKE_START:-}\" = api ]; then exit 43; fi ;; esac\n"
        "            ;;\n"
        "        esac\n"
        "      done\n"
        "      ;;\n"
        # `compose create` refreshes a stopped container's image reference
        # without starting it, unlike `up`.
        "    *' create '*wuwaterm*)\n"
        "      image=\"${WUWATERM_RUNTIME_IMAGE:-unset}\"\n"
        "      case \"$image\" in *rollback*)\n"
        "        if [ \"${RUNTIME_FAKE_ROLLBACK_CREATE_FAIL:-0}\" = 1 ]; then exit 46; fi ;;\n"
        "      esac\n"
        "      case \"$image\" in\n"
        "        *rollback*) image_id=\"$(cat \"$FAKE_DEPLOY_ROOT/tag-$image\")\" ;;\n"
        f"        *) image_id='{NEW_RUNTIME_IMAGE_ID}' ;;\n"
        "      esac\n"
        "      for service in \"$@\"; do\n"
        "        case \"$service\" in\n"
        "          wuwaterm)\n"
        "            printf '%s\\n' \"$image_id\" > \"$FAKE_DEPLOY_ROOT/bot-image\"\n"
        "            printf '%s\\n' \"$image\" > \"$FAKE_DEPLOY_ROOT/bot-ref\"\n"
        "            printf 'false\\n' > \"$FAKE_DEPLOY_ROOT/bot-running\"\n"
        "            printf '1\\n' > \"$FAKE_DEPLOY_ROOT/bot-present\"\n"
        "            ;;\n"
        "          wuwaterm-api)\n"
        "            printf '%s\\n' \"$image_id\" > \"$FAKE_DEPLOY_ROOT/api-image\"\n"
        "            printf '%s\\n' \"$image\" > \"$FAKE_DEPLOY_ROOT/api-ref\"\n"
        "            printf 'false\\n' > \"$FAKE_DEPLOY_ROOT/api-running\"\n"
        "            printf '1\\n' > \"$FAKE_DEPLOY_ROOT/api-present\"\n"
        "            ;;\n"
        "        esac\n"
        "      done\n"
        "      ;;\n"
        "    *' publish-pointer '*wuwaterm*)\n"
        "      if [ \"${RUNTIME_FAKE_POINTER_FAILURE:-0}\" = 1 ]; then exit 45; fi\n"
        "      ;;\n"
        "    *' exec -T '*wuwaterm-api*)\n"
        "      if [ \"${RUNTIME_FAKE_BLOCK_PHASE:-}\" = health ]; then\n"
        "        if [ -n \"${RUNTIME_FAKE_CHILD_PID_FILE:-}\" ]; then printf '%s' \"$$\" > \"$RUNTIME_FAKE_CHILD_PID_FILE\"; fi\n"
        "        printf ready > \"${RUNTIME_FAKE_BLOCK_FILE:?}\"\n"
        "        while [ ! -e \"${RUNTIME_FAKE_RELEASE_FILE:?}\" ]; do sleep 0.05; done\n"
        "        if [ -n \"${RUNTIME_FAKE_DONE_FILE:-}\" ]; then printf done > \"$RUNTIME_FAKE_DONE_FILE\"; fi\n"
        "      fi\n"
        "      if [ \"${RUNTIME_FAKE_HEALTH_CHANGE_KB:-0}\" = 1 ] && ! grep -q rollback \"$FAKE_DEPLOY_ROOT/api-ref\"; then\n"
        "        printf external-kb-health-change >> \"$FAKE_DEPLOY_ROOT/${RUNTIME_FAKE_KB_RELPATH:-data/knowledge.db}\"\n"
        "      fi\n"
        "      case \"$*\" in\n"
        "        *KnowledgeBaseReader*|*kb_metadata*)\n"
        "          printf '%s\\n' \"$(cat \"$FAKE_DEPLOY_ROOT/api-ref\")\" >> \"$FAKE_DEPLOY_ROOT/kb-probe.log\"\n"
        "          if [ \"${RUNTIME_FAKE_KB_PROBE_FAIL:-0}\" = 1 ] && ! grep -q rollback \"$FAKE_DEPLOY_ROOT/api-ref\"; then exit 48; fi\n"
        "          if [ \"${RUNTIME_FAKE_ROLLBACK_KB_PROBE_FAIL:-0}\" = 1 ] && grep -q rollback \"$FAKE_DEPLOY_ROOT/api-ref\"; then exit 48; fi\n"
        "          ;;\n"
        "      esac\n"
        "      if [ \"${RUNTIME_FAKE_READINESS_FAIL:-0}\" = 1 ]; then exit 44; fi\n"
        "      if [ \"${RUNTIME_FAKE_ROLLBACK_READINESS_FAIL:-0}\" = 1 ] && grep -q rollback \"$FAKE_DEPLOY_ROOT/api-ref\"; then exit 44; fi\n"
        "      ;;\n"
        "  esac\n"
        "  exit 0\n"
        "fi\n"
        "exit 2\n",
        encoding="utf-8",
    )
    fake_docker.chmod(0o755)
    for service in ("bot", "api"):
        (root / f"{service}-image").write_text(
            f"{OLD_RUNTIME_IMAGE_ID}\n", encoding="ascii"
        )
        (root / f"{service}-ref").write_text(
            "wuwaterm-runtime:old\n", encoding="ascii"
        )
        (root / f"{service}-running").write_text(
            "true\n" if service == "api" else "false\n", encoding="ascii"
        )
        (root / f"{service}-present").write_text("1\n", encoding="ascii")
    # The standalone Telegram product is absent by default: `--runtime-only`
    # refuses only when it is PROVEN running, and a test for the dual-poller
    # state registers the container itself.
    (root / "telegram-running").write_text("false\n", encoding="ascii")


@pytest.fixture()
def runtime_harness(tmp_path):
    return _make_runtime_harness(tmp_path)


def _make_runtime_harness(tmp_path):
    root, env, old_hash, new_hash = _make_deploy_harness(tmp_path)
    _write_runtime_fake_docker(root)
    env["FAKE_DEPLOY_ROOT"] = str(root)
    env["PYTHONPATH"] = ""
    fake_git = root.parent / "bin" / "git"
    fake_git.write_text(
        "#!/bin/sh\n"
        "set -eu\n"
        "case \"$*\" in\n"
        "  'fetch --quiet origin main:refs/remotes/origin/main')\n"
        "    if [ \"${FAKE_GIT_REMOTE_UNREACHABLE:-0}\" = 1 ]; then exit 88; fi\n"
        "    exit 0 ;;\n"
        "  'status --porcelain --untracked-files=all')\n"
        "    if [ \"${FAKE_GIT_DIRTY:-0}\" = 1 ]; then printf dirty; fi\n"
        "    exit 0 ;;\n"
        f"  'rev-parse HEAD') printf '%s\\n' \"${{RUNTIME_FAKE_HEAD_COMMIT:-{NEW_COMMIT}}}\"; exit 0 ;;\n"
        f"  'rev-parse refs/remotes/origin/main')\n"
        f"    if [ \"${{FAKE_GIT_HEAD_MISMATCH:-0}}\" = 1 ]; then printf '%s\\n' '{OLD_COMMIT}'; else printf '%s\\n' \"${{RUNTIME_FAKE_REMOTE_COMMIT:-{NEW_COMMIT}}}\"; fi\n"
        "    exit 0 ;;\n"
        "esac\n"
        "exit 2\n",
        encoding="utf-8",
    )
    fake_git.chmod(0o755)
    old_manifest_path = root / ".deployments" / f"{OLD_COMMIT}.json"
    old_manifest_path.chmod(0o600)
    old_manifest = json.loads(old_manifest_path.read_text(encoding="utf-8"))
    old_manifest["image"]["id"] = OLD_RUNTIME_IMAGE_ID
    old_manifest["image"]["digest"] = OLD_RUNTIME_IMAGE_ID
    old_manifest_path.write_text(
        json.dumps(old_manifest, ensure_ascii=True, sort_keys=True, indent=2) + "\n",
        encoding="utf-8",
    )
    old_manifest_path.chmod(0o444)
    (root / "state-api").mkdir()
    return root, env, old_hash, new_hash


def _run_runtime(root: Path, env: dict[str, str], *, recover: bool = False):
    mode = "--recover-runtime" if recover else "--runtime-only"
    return subprocess.run(
        ["sh", str(root / "deploy" / "vps-update.sh"), mode],
        cwd=root,
        env=env,
        text=True,
        capture_output=True,
        timeout=60,
        check=False,
    )


def _run_full(root: Path, env: dict[str, str]):
    return subprocess.run(
        ["sh", str(root / "deploy" / "vps-update.sh")],
        cwd=root,
        env=env,
        text=True,
        capture_output=True,
        timeout=60,
        check=False,
    )


@pytest.mark.parametrize("different_root", [False, True])
def test_runtime_lock_is_bound_to_current_deployment_root(tmp_path, different_root):
    root = tmp_path / "current"
    other = tmp_path / "other"
    for directory in (root, other):
        (directory / ".deployments").mkdir(parents=True)
        (directory / ".deployments/.deployment.lock").touch()
    lock_target = (other if different_root else root) / ".deployments" / ".deployment.lock"
    code = ("import pathlib,sys; from scripts import runtime_update as runtime; "
            "runtime.ROOT=pathlib.Path(sys.argv[1]); runtime._require_held_lock()")
    result = subprocess.run(
        ["sh", "-c", 'exec 9>>"$1"; flock -n 9; exec "$2" -B -c "$3" "$4"',
         "lock-fixture", str(lock_target), sys.executable, code, str(root)],
        capture_output=True, text=True, check=False,
    )
    assert (result.returncode == 0) is (not different_root)
    if different_root:
        assert "deployment_lock_missing" in result.stderr


@pytest.mark.parametrize("lock_mode", ["available", "inherited", "contended"])
def test_runtime_helper_acquires_real_lock_before_admission(tmp_path, lock_mode):
    import fcntl

    root = tmp_path / "root"
    lock = root / ".deployments" / ".deployment.lock"
    lock.parent.mkdir(parents=True)
    code = r'''
import os, pathlib, sys
import scripts.runtime_update as runtime
root=pathlib.Path(sys.argv[1]); inherited=int(sys.argv[2])
runtime.ROOT=root
fd=inherited if inherited>=0 else os.open(root/'.deployments/.deployment.lock',os.O_RDWR)
if fd!=9: os.dup2(fd,9)
runtime._new_deployment=lambda: (print('admitted') or 0)
raise SystemExit(runtime.main(['--runtime-only']))
'''
    with lock.open("a+") as held:
        if lock_mode != "available":
            fcntl.flock(held.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        inherited = held.fileno() if lock_mode == "inherited" else -1
        result = subprocess.run(
            [sys.executable, "-c", code, str(root), str(inherited)],
            pass_fds=(held.fileno(),) if inherited >= 0 else (),
            capture_output=True, text=True, timeout=10, check=False,
        )
    if lock_mode == "contended":
        assert result.returncode != 0
        assert "admitted" not in result.stdout
        assert "deployment admission" in result.stderr
        assert "lock" in result.stderr
    else:
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == "admitted"


@pytest.mark.parametrize("lock_kind", ["current", "foreign", "replaced"])
def test_runtime_entry_validates_and_preserves_inherited_lock(runtime_harness, lock_kind):
    root, env, _old_hash, _new_hash = runtime_harness
    before = _snapshot_database(root)
    code = r'''
import fcntl, os, pathlib, subprocess, sys
root=pathlib.Path(sys.argv[1]); kind=sys.argv[2]
lock=root/'.deployments/.deployment.lock'
if kind=='foreign':
    lock=root.parent/'foreign/.deployments/.deployment.lock'
    lock.parent.mkdir(parents=True)
fd=os.open(lock,os.O_RDWR|os.O_CREAT|os.O_APPEND,0o600)
if fd!=9:
    os.dup2(fd,9);os.close(fd)
fcntl.flock(9,fcntl.LOCK_EX|fcntl.LOCK_NB)
if kind=='replaced':
    lock.unlink();lock.touch()
try:
    result=subprocess.run(['sh',str(root/'deploy/vps-update.sh'),'--runtime-only'],
                          pass_fds=(9,),capture_output=True,text=True,timeout=30)
    print(result.stdout,end='');print(result.stderr,end='',file=sys.stderr)
    raise SystemExit(result.returncode)
finally: os.close(9)
'''
    result = subprocess.run(
        [sys.executable, "-c", code, str(root), lock_kind],
        env=env, capture_output=True, text=True, timeout=40, check=False,
    )
    assert _snapshot_database(root) == before
    if lock_kind == "current":
        assert result.returncode == 0, result.stderr
        assert (root / ".deploy_commit").read_text().strip() == NEW_COMMIT
    else:
        assert result.returncode != 0
        assert not (root / "docker.log").exists()
        assert (root / ".deploy_commit").read_text().strip() == OLD_COMMIT


def test_source_handoff_competitor_cannot_rewrite_checkout(runtime_harness):
    import fcntl

    root, env, _old_hash, _new_hash = runtime_harness
    marker = root / "checkout-marker"
    marker.write_text("old")
    lock = root / ".deployments/.deployment.lock"
    with lock.open("a") as held:
        fcntl.flock(held.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        result = subprocess.run(
            ["sh", "-c", 'exec 9>>.deployments/.deployment.lock; flock -n 9 || exit 75; '
             'printf changed > checkout-marker; exec sh deploy/vps-update.sh --runtime-only'],
            cwd=root, env=env, capture_output=True, text=True, timeout=30, check=False,
        )
        assert result.returncode == 75
        assert marker.read_text() == "old"
        assert not (root / "docker.log").exists()


def test_runtime_execute_runs_a_real_lightweight_child(tmp_path):
    import scripts.runtime_update as runtime_update

    lock_fd = os.open(tmp_path / "lock", os.O_RDWR | os.O_CREAT, 0o600)
    saved_fd = None
    try:
        try:
            saved_fd = os.dup(9)
        except OSError:
            saved_fd = None
        if lock_fd != 9:
            os.dup2(lock_fd, 9)
        returncode, stdout, stderr = runtime_update._execute(
            [sys.executable, "-c", "print('runtime execute ok')"], timeout=5
        )
    finally:
        if lock_fd != 9:
            if saved_fd is None:
                os.close(9)
            else:
                os.dup2(saved_fd, 9)
        if saved_fd is not None:
            os.close(saved_fd)
        os.close(lock_fd)
    assert returncode == 0
    assert stdout.strip() == "runtime execute ok"
    assert stderr == ""


@pytest.mark.parametrize("journal_state", ["active", "unresolved"])
def test_full_mode_refuses_unresolved_runtime_journal_before_docker(
    runtime_harness, journal_state
):
    root, env, old_hash, _new_hash = runtime_harness
    journal = root / ".deployments" / ".runtime-transaction.json"
    journal.write_text(
        json.dumps({"status": journal_state}) + "\n", encoding="ascii"
    )
    before = _snapshot_database(root)

    result = _run_full(root, env)

    assert result.returncode != 0
    assert "refusing full deployment" in result.stderr
    assert _snapshot_database(root) == before
    assert hashlib.sha256((root / "data" / "terms.db").read_bytes()).hexdigest() == old_hash
    assert not (root / "docker.log").exists()


@pytest.mark.parametrize("journal_shape", ["malformed", "symlink"])
def test_full_mode_refuses_untrusted_runtime_journal_before_docker(
    runtime_harness, journal_shape
):
    root, env, _old_hash, _new_hash = runtime_harness
    journal = root / ".deployments" / ".runtime-transaction.json"
    if journal_shape == "malformed":
        journal.write_text("[]\n", encoding="ascii")
    else:
        target = root / "foreign-journal.json"
        target.write_text("{}\n", encoding="ascii")
        journal.symlink_to(target)
    before = _snapshot_database(root)

    result = _run_full(root, env)

    assert result.returncode != 0
    assert "refusing full deployment" in result.stderr
    assert _snapshot_database(root) == before
    assert not (root / "docker.log").exists()


def test_deployment_lock_symlink_cannot_truncate_database(runtime_harness):
    root, env, _old_hash, _new_hash = runtime_harness
    database = root / "data" / "terms.db"
    before = _snapshot_database(root)
    (root / ".deployments" / ".deployment.lock").symlink_to(database)

    result = _run_runtime(root, env)

    assert result.returncode != 0
    assert _snapshot_database(root) == before
    assert not (root / "docker.log").exists()


def test_deployment_metadata_directory_symlink_is_rejected_before_lock_open(
    runtime_harness,
):
    root, env, _old_hash, _new_hash = runtime_harness
    real_metadata = root / "real-deployments"
    (root / ".deployments").rename(real_metadata)
    external_metadata = root / "external-deployments"
    external_metadata.mkdir()
    (root / ".deployments").symlink_to(external_metadata, target_is_directory=True)
    before = _snapshot_database(root)

    result = _run_runtime(root, env)

    assert result.returncode != 0
    assert _snapshot_database(root) == before
    assert not (root / "docker.log").exists()
    assert not (external_metadata / ".deployment.lock").exists()


def test_runtime_only_success_has_no_data_commands_or_db_writes(runtime_harness):
    root, env, old_hash, _new_hash = runtime_harness
    before = _snapshot_database(root)

    result = _run_runtime(root, env)

    assert result.returncode == 0, result.stdout + result.stderr
    assert hashlib.sha256((root / "data" / "terms.db").read_bytes()).hexdigest() == old_hash
    assert _snapshot_database(root) == before
    actions = (root / "actions.log").read_text(encoding="utf-8")
    for forbidden in ("refresh-data", "build-db", "verify-db", "durable-replace", "terms.db.backup"):
        assert forbidden not in actions
    assert (root / ".deploy_commit").read_text(encoding="ascii") == f"{NEW_COMMIT}\n"
    manifest = json.loads(
        (root / ".deployments" / f"{NEW_COMMIT}.json").read_text(encoding="utf-8")
    )
    assert manifest["backup_path"] == "none"
    assert (root / "bot-running").read_text(encoding="ascii").strip() == "false"
    assert (root / "api-running").read_text(encoding="ascii").strip() == "true"


def test_runtime_only_builds_cached_runtime_target_when_missing(runtime_harness):
    root, env, _old_hash, _new_hash = runtime_harness
    env["RUNTIME_FAKE_TARGET_IMAGE_MISSING"] = "1"
    before = _snapshot_database(root)

    result = _run_runtime(root, env)

    assert result.returncode == 0, result.stdout + result.stderr
    assert _snapshot_database(root) == before
    actions = (root / "actions.log").read_text(encoding="utf-8")
    assert " build wuwaterm-api" in actions
    assert "wuwaterm-builder" not in actions
    assert (root / "target-image-created").exists()


def test_review_unmanifested_target_tag_is_rebuilt(runtime_harness):
    root, env, _old_hash, _new_hash = runtime_harness
    before = _snapshot_database(root)
    # The fake daemon reports an existing tag with the expected revision label,
    # but there is deliberately no immutable manifest binding it to a build.
    result = _run_runtime(root, env)
    assert result.returncode == 0, result.stderr
    assert " build wuwaterm-api" in (root / "actions.log").read_text()
    assert _snapshot_database(root) == before


@pytest.mark.parametrize("failure", ["TAG", "BUILD", "LABEL"])
def test_review_pre_activation_failure_preserves_old_services_and_retries(runtime_harness, failure):
    root, env, _old_hash, _new_hash = runtime_harness
    env["RUNTIME_FAKE_TARGET_IMAGE_MISSING"] = "1"
    env[f"RUNTIME_FAKE_{failure}_FAIL"] = "1"
    before = _snapshot_database(root)
    serving = {p: _snapshot_file(root / p) for p in (
        "bot-image", "bot-ref", "bot-running", "api-image", "api-ref", "api-running")}
    failed = _run_runtime(root, env)
    assert failed.returncode != 0
    actions = (root / "actions.log").read_text()
    assert " stop wuwaterm-api" not in actions
    assert " up -d " not in actions
    assert {p: _snapshot_file(root / p) for p in serving} == serving
    assert _snapshot_database(root) == before
    journal = json.loads((root / ".deployments/.runtime-transaction.json").read_text())
    assert journal["status"] == "rolled_back"
    env.pop(f"RUNTIME_FAKE_{failure}_FAIL")
    retried = _run_runtime(root, env)
    assert retried.returncode == 0, retried.stderr
    assert _snapshot_database(root) == before


def test_review_pre_activation_database_drift_still_quiesces(runtime_harness):
    root, env, _old_hash, _new_hash = runtime_harness
    env.update(RUNTIME_FAKE_TARGET_IMAGE_MISSING="1", RUNTIME_FAKE_BUILD_FAIL="1",
               RUNTIME_FAKE_BUILD_CHANGE_DB="1")
    before = (root / "data/terms.db").read_bytes()
    result = _run_runtime(root, env)
    assert result.returncode != 0
    assert (root / "data/terms.db").read_bytes() == before + b"external-build-change"
    assert (root / "bot-running").read_text().strip() == "false"
    assert (root / "api-running").read_text().strip() == "false"
    journal = json.loads((root / ".deployments/.runtime-transaction.json").read_text())
    assert journal["status"] == "unresolved"


def test_review_closed_rollback_cannot_stop_later_full_deployment(runtime_harness):
    root, env, _old_hash, _new_hash = runtime_harness
    env["RUNTIME_FAKE_START"] = "api"
    assert _run_runtime(root, env).returncode != 0
    env.pop("RUNTIME_FAKE_START")
    journal_path = root / ".deployments/.runtime-transaction.json"
    assert json.loads(journal_path.read_text())["status"] == "rolled_back"
    # Simulate a subsequent authorized full deployment at the same source SHA.
    with sqlite3.connect(root / "data/terms.db") as connection:
        connection.execute("UPDATE terms SET priority = priority + 1")
    manifest = build_manifest(
        source_commit=NEW_COMMIT, image_ref=f"wuwaterm-runtime:{NEW_COMMIT}",
        image_id=NEW_RUNTIME_IMAGE_ID, image_digest=NEW_RUNTIME_IMAGE_ID,
        image_revision=NEW_COMMIT, db_path=root / "data/terms.db",
        db_display_path="data/terms.db", backup_path="full-deployment-fixture",
        deployment_utc="2026-01-01T00:00:00Z",
    )
    write_manifest(root / ".deployments" / f"{NEW_COMMIT}.json", manifest)
    publish_commit_pointer(root / ".deploy_commit", NEW_COMMIT)
    (root / "api-image").write_text(NEW_RUNTIME_IMAGE_ID + "\n")
    (root / "api-ref").write_text(f"wuwaterm-runtime:{NEW_COMMIT}\n")
    (root / "api-running").write_text("true\n")
    db_before = _snapshot_database(root)
    journal_before = journal_path.read_bytes()
    log_before = (root / "docker.log").read_bytes()
    result = _run_runtime(root, env, recover=True)
    assert result.returncode != 0
    assert "no_recovery_needed" in result.stderr
    assert (root / "docker.log").read_bytes() == log_before
    assert journal_path.read_bytes() == journal_before
    assert _snapshot_database(root) == db_before
    assert (root / "bot-running").read_text().strip() == "false"
    assert (root / "api-running").read_text().strip() == "true"


@pytest.mark.parametrize("entry", ["snapshot", "shell"])
def test_review_database_parent_symlink_is_rejected_before_open(runtime_harness, monkeypatch, entry):
    import scripts.runtime_update as runtime_update

    root, env, _old_hash, _new_hash = runtime_harness
    outside = root.parent / "outside-data"
    (root / "data").rename(outside)
    (root / "data").symlink_to(outside, target_is_directory=True)
    before = _snapshot_file(outside / "terms.db")
    if entry == "snapshot":
        monkeypatch.setattr(runtime_update, "ROOT", root)
        with pytest.raises(runtime_update.RuntimeUpdateError):
            runtime_update._database_snapshot()
    else:
        result = _run_runtime(root, env)
        assert result.returncode != 0
        assert not (root / "docker.log").exists()
    assert _snapshot_file(outside / "terms.db") == before


def test_runtime_only_rejects_extra_arguments_before_mutation(runtime_harness):
    root, env, old_hash, _new_hash = runtime_harness
    before = _snapshot_database(root)

    result = subprocess.run(
        ["sh", str(root / "deploy" / "vps-update.sh"), "--runtime-only", "extra"],
        cwd=root,
        env=env,
        text=True,
        capture_output=True,
        timeout=30,
        check=False,
    )

    assert result.returncode != 0
    assert "unknown" in result.stderr or "argument" in result.stderr
    assert _snapshot_database(root) == before
    assert not (root / "docker.log").exists()
    assert (root / ".deploy_commit").read_text(encoding="ascii") == f"{OLD_COMMIT}\n"
    assert hashlib.sha256((root / "data" / "terms.db").read_bytes()).hexdigest() == old_hash


def test_runtime_only_rejects_database_sidecar_before_docker(runtime_harness):
    root, env, old_hash, _new_hash = runtime_harness
    sidecar = root / "data" / "terms.db-wal"
    sidecar.write_bytes(b"sqlite sidecar fixture")

    result = _run_runtime(root, env)

    assert result.returncode != 0
    assert "database_sidecar" in result.stderr
    assert sidecar.read_bytes() == b"sqlite sidecar fixture"
    assert hashlib.sha256((root / "data" / "terms.db").read_bytes()).hexdigest() == old_hash
    assert not (root / "docker.log").exists()


def test_runtime_only_rejects_dangling_journal_before_docker(runtime_harness):
    root, env, _old_hash, _new_hash = runtime_harness
    before = _snapshot_database(root)
    journal = root / ".deployments" / ".runtime-transaction.json"
    journal.symlink_to(root / "uncreated-journal.json")

    result = _run_runtime(root, env)

    assert result.returncode != 0
    assert "invalid_journal" in result.stderr
    assert journal.is_symlink()
    assert _snapshot_database(root) == before
    assert not (root / "docker.log").exists()


@pytest.mark.parametrize("failure_env", ["FAKE_GIT_DIRTY", "FAKE_GIT_HEAD_MISMATCH"])
def test_runtime_only_rejects_untrusted_source_before_docker(runtime_harness, failure_env):
    root, env, old_hash, _new_hash = runtime_harness
    env[failure_env] = "1"
    before = _snapshot_database(root)

    result = _run_runtime(root, env)

    assert result.returncode != 0
    assert _snapshot_database(root) == before
    assert hashlib.sha256((root / "data" / "terms.db").read_bytes()).hexdigest() == old_hash
    assert not (root / "docker.log").exists()
    assert (root / ".deploy_commit").read_text(encoding="ascii") == f"{OLD_COMMIT}\n"


def test_recovery_rejects_malformed_journal_without_docker(runtime_harness):
    root, env, _old_hash, _new_hash = runtime_harness
    journal = root / ".deployments" / ".runtime-transaction.json"
    journal.write_text('{"mode":"runtime-only"}\n', encoding="ascii")

    result = _run_runtime(root, env, recover=True)

    assert result.returncode != 0
    assert "invalid_journal" in result.stderr
    assert "Traceback" not in result.stderr
    assert not (root / "docker.log").exists()


def test_runtime_only_same_commit_retry_is_idempotent(runtime_harness):
    root, env, _old_hash, _new_hash = runtime_harness

    first = _run_runtime(root, env)
    assert first.returncode == 0, first.stderr
    before_actions = (root / "actions.log").read_text(encoding="utf-8")
    before_db = _snapshot_database(root)

    second = _run_runtime(root, env)

    assert second.returncode == 0, second.stdout + second.stderr
    assert _snapshot_database(root) == before_db
    after_actions = (root / "actions.log").read_text(encoding="utf-8")
    assert after_actions.count(" stop ") == before_actions.count(" stop ")
    assert after_actions.count(" build ") == before_actions.count(" build ")
    assert (root / ".deploy_commit").read_text(encoding="ascii") == f"{NEW_COMMIT}\n"


@pytest.mark.parametrize("stop_mode", ["bot", "api"])
def test_runtime_only_partial_stop_rolls_back_without_touching_db(runtime_harness, stop_mode):
    root, env, _old_hash, _new_hash = runtime_harness
    env["RUNTIME_FAKE_STOP"] = stop_mode
    before = _snapshot_database(root)

    result = _run_runtime(root, env)

    assert result.returncode != 0
    assert _snapshot_database(root) == before
    assert (root / ".deploy_commit").read_text(encoding="ascii") == f"{OLD_COMMIT}\n"
    assert (
        (root / "bot-image").read_text(encoding="ascii").strip()
        == OLD_RUNTIME_IMAGE_ID
    )
    assert (
        (root / "api-image").read_text(encoding="ascii").strip()
        == OLD_RUNTIME_IMAGE_ID
    )
    assert "durable-replace" not in (root / "actions.log").read_text(encoding="utf-8")


def test_runtime_only_partial_start_rolls_back_both_services(runtime_harness):
    root, env, _old_hash, _new_hash = runtime_harness
    env["RUNTIME_FAKE_START"] = "api"
    before = _snapshot_database(root)

    result = _run_runtime(root, env)

    assert result.returncode != 0
    assert _snapshot_database(root) == before
    assert (root / ".deploy_commit").read_text(encoding="ascii") == f"{OLD_COMMIT}\n"
    assert (
        (root / "bot-image").read_text(encoding="ascii").strip()
        == OLD_RUNTIME_IMAGE_ID
    )
    assert (root / "api-image").read_text(encoding="ascii").strip() == OLD_RUNTIME_IMAGE_ID
    assert (root / "bot-running").read_text(encoding="ascii").strip() == "false"
    assert (root / "api-running").read_text(encoding="ascii").strip() == "true"


def test_runtime_only_readiness_failure_rolls_back_without_db_change(runtime_harness):
    root, env, _old_hash, _new_hash = runtime_harness
    env["RUNTIME_FAKE_READINESS_FAIL"] = "1"
    before = _snapshot_database(root)

    result = _run_runtime(root, env)

    assert result.returncode != 0
    assert _snapshot_database(root) == before
    assert (root / ".deploy_commit").read_text(encoding="ascii") == f"{OLD_COMMIT}\n"
    assert (root / "bot-image").read_text(encoding="ascii").strip() == OLD_RUNTIME_IMAGE_ID
    assert (root / "api-image").read_text(encoding="ascii").strip() == OLD_RUNTIME_IMAGE_ID


def test_runtime_only_rollback_partial_start_quiesces_both_and_stays_unresolved(
    runtime_harness,
):
    root, env, _old_hash, _new_hash = runtime_harness
    env["RUNTIME_FAKE_READINESS_FAIL"] = "1"
    env["RUNTIME_FAKE_ROLLBACK_START"] = "api"
    before = _snapshot_database(root)

    result = _run_runtime(root, env)

    assert result.returncode != 0
    assert _snapshot_database(root) == before
    journal = json.loads(
        (root / ".deployments" / ".runtime-transaction.json").read_text(
            encoding="ascii"
        )
    )
    assert journal["status"] == "unresolved"
    assert (root / "bot-running").read_text(encoding="ascii").strip() == "false"
    assert (root / "api-running").read_text(encoding="ascii").strip() == "false"
    actions = (root / "actions.log").read_text(encoding="utf-8").splitlines()
    assert sum(" stop wuwaterm-api" in line for line in actions) >= 2


def test_runtime_only_rollback_stop_failure_attempts_final_quiesce(runtime_harness):
    root, env, _old_hash, _new_hash = runtime_harness
    env["RUNTIME_FAKE_READINESS_FAIL"] = "1"
    env["RUNTIME_FAKE_ROLLBACK_STOP"] = "1"
    before = _snapshot_database(root)

    result = _run_runtime(root, env)

    assert result.returncode != 0
    assert _snapshot_database(root) == before
    journal = json.loads(
        (root / ".deployments" / ".runtime-transaction.json").read_text(
            encoding="ascii"
        )
    )
    assert journal["status"] == "unresolved"
    actions = (root / "actions.log").read_text(encoding="utf-8").splitlines()
    assert sum(" stop wuwaterm-api" in line for line in actions) >= 3


def test_runtime_only_old_rollback_health_failure_stays_unresolved(runtime_harness):
    root, env, _old_hash, _new_hash = runtime_harness
    env["FAKE_POINTER_DURABILITY_FAILURE"] = "1"
    env["RUNTIME_FAKE_ROLLBACK_READINESS_FAIL"] = "1"
    before = _snapshot_database(root)

    result = _run_runtime(root, env)

    assert result.returncode != 0
    assert _snapshot_database(root) == before
    journal = json.loads(
        (root / ".deployments" / ".runtime-transaction.json").read_text(
            encoding="ascii"
        )
    )
    assert journal["status"] == "unresolved"
    assert (root / "bot-running").read_text(encoding="ascii").strip() == "false"
    assert (root / "api-running").read_text(encoding="ascii").strip() == "false"


def test_runtime_only_pointer_failure_restores_old_binding(runtime_harness):
    root, env, _old_hash, _new_hash = runtime_harness
    env["FAKE_POINTER_DURABILITY_FAILURE"] = "1"
    before = _snapshot_database(root)

    result = _run_runtime(root, env)

    assert result.returncode != 0
    assert _snapshot_database(root) == before
    assert (root / ".deploy_commit").read_text(encoding="ascii") == f"{OLD_COMMIT}\n"
    # The immutable target manifest is retained for explicit recovery even
    # though pointer publication failed.
    assert (root / ".deployments" / f"{NEW_COMMIT}.json").exists()


def test_runtime_only_sigterm_leaves_recoverable_journal(runtime_harness):
    root, env, _old_hash, _new_hash = runtime_harness
    env["RUNTIME_FAKE_BLOCK_PHASE"] = "start"
    env["RUNTIME_FAKE_BLOCK_FILE"] = str(root / "start-ready")
    env["RUNTIME_FAKE_RELEASE_FILE"] = str(root / "start-release")
    before = _snapshot_database(root)
    process = subprocess.Popen(
        ["sh", str(root / "deploy" / "vps-update.sh"), "--runtime-only"],
        cwd=root,
        env=env,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    try:
        deadline = time.monotonic() + 10
        while not (root / "start-ready").exists():
            if process.poll() is not None:
                break
            if time.monotonic() >= deadline:
                pytest.fail("runtime-only helper did not reach start barrier")
            time.sleep(0.05)
        os.killpg(process.pid, signal.SIGTERM)
        (root / "start-release").write_text("release\n", encoding="ascii")
        returncode = process.wait(timeout=20)
        stdout, stderr = process.communicate()
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait(timeout=10)

    assert returncode != 0, stdout + stderr
    assert _snapshot_database(root) == before
    assert (root / ".deploy_commit").read_text(encoding="ascii") == f"{OLD_COMMIT}\n"
    assert (root / ".deployments" / ".runtime-transaction.json").exists()


def test_runtime_only_recovery_does_not_require_fresh_main(runtime_harness):
    root, env, _old_hash, _new_hash = runtime_harness
    env["RUNTIME_FAKE_START"] = "api"
    env["RUNTIME_FAKE_ROLLBACK_READINESS_FAIL"] = "1"
    failed = _run_runtime(root, env)
    assert failed.returncode != 0
    assert json.loads((root / ".deployments/.runtime-transaction.json").read_text())["status"] == "unresolved"
    env["FAKE_GIT_REMOTE_UNREACHABLE"] = "1"
    env["RUNTIME_FAKE_START"] = ""
    env.pop("RUNTIME_FAKE_ROLLBACK_READINESS_FAIL")

    recovered = _run_runtime(root, env, recover=True)

    assert recovered.returncode == 0, recovered.stdout + recovered.stderr
    assert (root / ".deploy_commit").read_text(encoding="ascii") == f"{OLD_COMMIT}\n"
    assert (
        (root / "bot-image").read_text(encoding="ascii").strip()
        == OLD_RUNTIME_IMAGE_ID
    )
    assert (
        (root / "api-image").read_text(encoding="ascii").strip()
        == OLD_RUNTIME_IMAGE_ID
    )
    assert _snapshot_database(root)["terms"][1] is not None


def test_runtime_only_recovery_failure_attempts_final_quiesce(runtime_harness):
    root, env, _old_hash, _new_hash = runtime_harness
    env["RUNTIME_FAKE_READINESS_FAIL"] = "1"
    env["RUNTIME_FAKE_ROLLBACK_STOP"] = "1"
    before = _snapshot_database(root)
    failed = _run_runtime(root, env)
    assert failed.returncode != 0
    actions_before = (root / "actions.log").read_text(encoding="utf-8").splitlines()

    recovery = _run_runtime(root, env, recover=True)

    assert recovery.returncode != 0
    assert _snapshot_database(root) == before
    journal = json.loads(
        (root / ".deployments" / ".runtime-transaction.json").read_text(
            encoding="ascii"
        )
    )
    assert journal["status"] == "unresolved"
    actions_after = (root / "actions.log").read_text(encoding="utf-8").splitlines()
    assert sum(" stop wuwaterm-api" in line for line in actions_after) >= (
        sum(" stop wuwaterm-api" in line for line in actions_before) + 2
    )


def test_runtime_only_recovery_then_same_commit_retry_reuses_immutable_manifest(
    runtime_harness,
):
    root, env, _old_hash, _new_hash = runtime_harness
    env["FAKE_POINTER_DURABILITY_FAILURE"] = "1"
    env["RUNTIME_FAKE_ROLLBACK_READINESS_FAIL"] = "1"
    failed = _run_runtime(root, env)
    assert failed.returncode != 0
    assert json.loads((root / ".deployments/.runtime-transaction.json").read_text())["status"] == "unresolved"
    target_manifest = root / ".deployments" / f"{NEW_COMMIT}.json"
    before_manifest = target_manifest.read_bytes()

    env.pop("RUNTIME_FAKE_ROLLBACK_READINESS_FAIL")
    recovered = _run_runtime(root, env, recover=True)
    assert recovered.returncode == 0, recovered.stdout + recovered.stderr

    env.pop("FAKE_POINTER_DURABILITY_FAILURE")
    before_actions = (root / "actions.log").read_text(encoding="utf-8")
    retried = _run_runtime(root, env)

    assert retried.returncode == 0, retried.stdout + retried.stderr
    assert target_manifest.read_bytes() == before_manifest
    assert (root / ".deploy_commit").read_text(encoding="ascii") == f"{NEW_COMMIT}\n"
    after_actions = (root / "actions.log").read_text(encoding="utf-8")
    assert after_actions.count(" build ") == before_actions.count(" build ")


def test_runtime_only_ignores_stale_rolled_back_journal_after_new_binding(
    runtime_harness,
):
    root, env, _old_hash, _new_hash = runtime_harness
    env["FAKE_POINTER_DURABILITY_FAILURE"] = "1"
    env["RUNTIME_FAKE_ROLLBACK_READINESS_FAIL"] = "1"
    failed = _run_runtime(root, env)
    assert failed.returncode != 0
    assert json.loads((root / ".deployments/.runtime-transaction.json").read_text())["status"] == "unresolved"
    env.pop("RUNTIME_FAKE_ROLLBACK_READINESS_FAIL")
    recovered = _run_runtime(root, env, recover=True)
    assert recovered.returncode == 0, recovered.stdout + recovered.stderr

    alt_manifest = build_manifest(
        source_commit=ALT_COMMIT,
        image_ref=f"wuwaterm-runtime:{ALT_COMMIT}",
        image_id=ALT_RUNTIME_IMAGE_ID,
        image_digest=ALT_RUNTIME_IMAGE_ID,
        image_revision=ALT_COMMIT,
        db_path=root / "data" / "terms.db",
        db_display_path="data/terms.db",
        backup_path="none",
        deployment_utc="2026-01-01T00:00:00Z",
    )
    write_manifest(
        root / ".deployments" / f"{ALT_COMMIT}.json", alt_manifest
    )
    publish_commit_pointer(root / ".deploy_commit", ALT_COMMIT)
    (root / "api-image").write_text(
        f"{ALT_RUNTIME_IMAGE_ID}\n", encoding="ascii"
    )
    (root / "api-ref").write_text(
        f"wuwaterm-runtime:{ALT_COMMIT}\n", encoding="ascii"
    )
    (root / "api-running").write_text("true\n", encoding="ascii")
    env.pop("FAKE_POINTER_DURABILITY_FAILURE")
    env["RUNTIME_FAKE_HEAD_COMMIT"] = NEXT_COMMIT
    env["RUNTIME_FAKE_REMOTE_COMMIT"] = NEXT_COMMIT

    result = _run_runtime(root, env)

    assert result.returncode == 0, result.stdout + result.stderr
    assert (root / ".deploy_commit").read_text(encoding="ascii") == f"{NEXT_COMMIT}\n"


def test_runtime_only_lock_blocks_a_second_transaction(runtime_harness):
    root, env, _old_hash, _new_hash = runtime_harness
    env["RUNTIME_FAKE_BLOCK_PHASE"] = "start"
    env["RUNTIME_FAKE_BLOCK_FILE"] = str(root / "start-ready")
    env["RUNTIME_FAKE_RELEASE_FILE"] = str(root / "start-release")
    env["RUNTIME_FAKE_DONE_FILE"] = str(root / "start-done")
    first = subprocess.Popen(
        ["sh", str(root / "deploy" / "vps-update.sh"), "--runtime-only"],
        cwd=root,
        env=env,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    try:
        deadline = time.monotonic() + 10
        while not (root / "start-ready").exists():
            if first.poll() is not None:
                pytest.fail("first runtime-only process exited before lock barrier")
            if time.monotonic() >= deadline:
                pytest.fail("first runtime-only process did not reach start barrier")
            time.sleep(0.05)
        before = (root / "actions.log").read_text(encoding="utf-8")
        second = _run_runtime(root, env)
        assert second.returncode != 0
        assert "already in progress" in second.stderr
        # The interpreter version probe and the read-only precheck are all
        # the refused second process may run.
        assert (root / "actions.log").read_text(encoding="utf-8") == (
            before
            + "python3 -c import sys; raise SystemExit(sys.version_info < (3, 11))\n"
            + "python3 -B scripts/deployment_admission.py legacy-precheck\n"
        )
        (root / "start-release").write_text("release\n", encoding="ascii")
        first_returncode = first.wait(timeout=30)
        stdout, stderr = first.communicate()
    finally:
        if first.poll() is None:
            os.killpg(first.pid, signal.SIGKILL)
            first.wait(timeout=10)
    assert first_returncode == 0, stdout + stderr
    assert (root / "start-done").exists()


def test_runtime_only_sigkill_child_keeps_lock_until_explicit_release(runtime_harness):
    root, env, _old_hash, _new_hash = runtime_harness
    env["RUNTIME_FAKE_BLOCK_PHASE"] = "start"
    env["RUNTIME_FAKE_BLOCK_FILE"] = str(root / "sigkill-ready")
    env["RUNTIME_FAKE_RELEASE_FILE"] = str(root / "sigkill-release")
    env["RUNTIME_FAKE_DONE_FILE"] = str(root / "sigkill-done")
    env["RUNTIME_FAKE_CHILD_PID_FILE"] = str(root / "sigkill-child-pid")
    process = subprocess.Popen(
        ["sh", str(root / "deploy" / "vps-update.sh"), "--runtime-only"],
        cwd=root,
        env=env,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    try:
        deadline = time.monotonic() + 10
        while not (root / "sigkill-ready").exists():
            if process.poll() is not None:
                pytest.fail("runtime-only process exited before SIGKILL barrier")
            if time.monotonic() >= deadline:
                pytest.fail("runtime-only process did not reach SIGKILL barrier")
            time.sleep(0.05)
        os.kill(process.pid, signal.SIGKILL)
        process.wait(timeout=10)
        blocked = _run_runtime(root, env, recover=True)
        assert blocked.returncode != 0
        assert "already in progress" in blocked.stderr
        (root / "sigkill-release").write_text("release\n", encoding="ascii")
        deadline = time.monotonic() + 15
        while not (root / "sigkill-done").exists():
            if time.monotonic() >= deadline:
                pytest.fail("orphaned Docker child did not release")
            time.sleep(0.05)
        while True:
            recovered = _run_runtime(root, env, recover=True)
            if recovered.returncode != 75:
                break
            if time.monotonic() >= deadline:
                pytest.fail("orphaned Docker child did not release the lock")
            time.sleep(0.05)
    finally:
        (root / "sigkill-release").write_text("release\n", encoding="ascii")
        if process.poll() is None:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.wait(timeout=10)
        child_pid_path = root / "sigkill-child-pid"
        if child_pid_path.exists():
            try:
                child_pid = int(child_pid_path.read_text(encoding="ascii"))
                os.kill(child_pid, signal.SIGKILL)
            except (ProcessLookupError, ValueError, OSError):
                pass
    assert recovered.returncode == 0, recovered.stdout + recovered.stderr
    assert (root / ".deploy_commit").read_text(encoding="ascii") == f"{OLD_COMMIT}\n"


def test_runtime_only_recovery_rebuilds_alias_after_sigkill_during_tag(runtime_harness):
    root, env, _old_hash, _new_hash = runtime_harness
    env["RUNTIME_FAKE_ROLLBACK_ALIAS_MISSING"] = "1"
    env["RUNTIME_FAKE_BLOCK_PHASE"] = "tag"
    env["RUNTIME_FAKE_BLOCK_FILE"] = str(root / "tag-ready")
    env["RUNTIME_FAKE_RELEASE_FILE"] = str(root / "tag-release")
    env["RUNTIME_FAKE_CHILD_PID_FILE"] = str(root / "tag-child-pid")
    process = subprocess.Popen(
        ["sh", str(root / "deploy" / "vps-update.sh"), "--runtime-only"],
        cwd=root,
        env=env,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    try:
        deadline = time.monotonic() + 10
        while not (root / "tag-ready").exists():
            if process.poll() is not None:
                pytest.fail("runtime-only process exited before tag barrier")
            if time.monotonic() >= deadline:
                pytest.fail("runtime-only process did not reach tag barrier")
            time.sleep(0.05)
        child_pid = int((root / "tag-child-pid").read_text(encoding="ascii"))
        os.killpg(child_pid, signal.SIGKILL)
        os.killpg(process.pid, signal.SIGKILL)
        process.wait(timeout=10)
        journal = json.loads(
            (root / ".deployments" / ".runtime-transaction.json").read_text(
                encoding="ascii"
            )
        )
        assert journal["phase"] == "rollback_tag"
        assert not (root / "rollback-tag-created").exists()
        env["RUNTIME_FAKE_BLOCK_PHASE"] = ""
        recovered = _run_runtime(root, env, recover=True)
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait(timeout=10)
    assert recovered.returncode == 0, recovered.stdout + recovered.stderr
    assert (root / "rollback-tag-created").exists()
    assert (root / ".deploy_commit").read_text(encoding="ascii") == f"{OLD_COMMIT}\n"


def test_runtime_only_recovery_quiesces_after_external_db_change(runtime_harness):
    root, env, _old_hash, _new_hash = runtime_harness
    env["RUNTIME_FAKE_BLOCK_PHASE"] = "start"
    env["RUNTIME_FAKE_BLOCK_FILE"] = str(root / "db-ready")
    env["RUNTIME_FAKE_RELEASE_FILE"] = str(root / "db-release")
    env["RUNTIME_FAKE_DONE_FILE"] = str(root / "db-done")
    env["RUNTIME_FAKE_CHILD_PID_FILE"] = str(root / "db-child-pid")
    changed_snapshot = None
    process = subprocess.Popen(
        ["sh", str(root / "deploy" / "vps-update.sh"), "--runtime-only"],
        cwd=root,
        env=env,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    try:
        deadline = time.monotonic() + 10
        while not (root / "db-ready").exists():
            if process.poll() is not None:
                pytest.fail("runtime-only process exited before DB-change barrier")
            if time.monotonic() >= deadline:
                pytest.fail("runtime-only process did not reach DB-change barrier")
            time.sleep(0.05)
        os.killpg(process.pid, signal.SIGKILL)
        process.wait(timeout=10)
        with sqlite3.connect(root / "data" / "terms.db") as connection:
            connection.execute(
                "UPDATE metadata SET value = ? WHERE key = ?",
                ("externally-changed", "source_commit"),
            )
            connection.commit()
        changed_snapshot = _snapshot_database(root)
        blocked = _run_runtime(root, env, recover=True)
        assert blocked.returncode == 75
        (root / "db-release").write_text("release\n", encoding="ascii")
        env["RUNTIME_FAKE_BLOCK_PHASE"] = ""
        deadline = time.monotonic() + 20
        while True:
            recovery = _run_runtime(root, env, recover=True)
            if recovery.returncode != 75:
                break
            if time.monotonic() >= deadline:
                pytest.fail("orphaned Docker child did not release the lock")
            time.sleep(0.1)
    finally:
        (root / "db-release").write_text("release\n", encoding="ascii")
        if process.poll() is None:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.wait(timeout=10)
        child_pid_path = root / "db-child-pid"
        if child_pid_path.exists():
            child_pid = int(child_pid_path.read_text(encoding="ascii"))
            child_deadline = time.monotonic() + 15
            while time.monotonic() < child_deadline:
                try:
                    os.kill(child_pid, 0)
                except ProcessLookupError:
                    break
                time.sleep(0.05)
            else:
                try:
                    os.killpg(child_pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
    assert recovery.returncode != 0
    assert changed_snapshot is not None
    assert _snapshot_database(root) == changed_snapshot
    journal = json.loads(
        (root / ".deployments" / ".runtime-transaction.json").read_text(
            encoding="ascii"
        )
    )
    assert journal["status"] == "unresolved"
    assert (root / "bot-running").read_text(encoding="ascii").strip() == "false"
    assert (root / "api-running").read_text(encoding="ascii").strip() == "false"


# --- a host that serves the API and no in-Core bot --------------------------
#
# The maintained shape of a deployment: the standalone Telegram product serves
# Telegram, so the in-Core bot is stopped or absent, and the API is the surface
# that has to move. A runtime-only update used to require BOTH containers
# running, which made that shape undeployable.


def _bot_only_stopped(root: Path) -> None:
    (root / "bot-running").write_text("false\n", encoding="ascii")


def test_runtime_only_updates_api_and_leaves_stopped_legacy_bot_untouched(runtime_harness):
    """A stopped legacy wuwaterm-bot is left untouched with a cleanup hint."""
    root, env, old_hash, _new_hash = runtime_harness
    _bot_only_stopped(root)
    # Even if the stopped legacy bot carries a different/older image and Compose
    # no longer has a wuwaterm service, upgrading wuwaterm-api must succeed.
    (root / "bot-image").write_text(f"{ALT_RUNTIME_IMAGE_ID}\n", encoding="ascii")
    (root / "bot-ref").write_text("wuwaterm-runtime:r15-legacy\n", encoding="ascii")
    fake_docker = root.parent / "bin" / "docker"
    script = fake_docker.read_text(encoding="utf-8")
    guard = (
        'if [ "${1:-}" = compose ]; then\n'
        '  case "$*" in *" wuwaterm"|*" wuwaterm "*) echo "no such service: wuwaterm" >&2; exit 1 ;; esac\n'
    )
    fake_docker.write_text(script.replace('if [ "${1:-}" = compose ]; then\n', guard, 1), encoding="utf-8")

    result = _run_runtime(root, env)

    assert result.returncode == 0, result.stderr
    assert "docker rm wuwaterm-bot" in result.stdout
    assert (root / "api-image").read_text(encoding="ascii").strip() == NEW_RUNTIME_IMAGE_ID
    assert (root / "api-running").read_text(encoding="ascii").strip() == "true"
    # Legacy bot object was never rebuilt, stopped, created, or started.
    assert (root / "bot-running").read_text(encoding="ascii").strip() == "false"
    assert (root / "bot-image").read_text(encoding="ascii").strip() == ALT_RUNTIME_IMAGE_ID
    commands = [line.split("|", 1)[1] for line in
                (root / "docker.log").read_text(encoding="utf-8").splitlines() if "|" in line]
    assert any(" build wuwaterm-api" in c for c in commands), commands
    assert not [c for c in commands if c.endswith(" wuwaterm")], commands
    assert hashlib.sha256((root / "data" / "terms.db").read_bytes()).hexdigest() == old_hash
    assert (root / ".deploy_commit").read_text(encoding="ascii") == f"{NEW_COMMIT}\n"
    journal = root / ".deployments" / ".runtime-transaction.json"
    parsed = json.loads(journal.read_text(encoding="utf-8"))
    assert parsed["status"] == "committed"
    assert parsed["old_bot_present"] is True
    assert parsed["old_bot_running"] is False


def test_runtime_only_leaves_an_absent_bot_absent(runtime_harness):
    """A removed container is never re-created by wuwaterm-api upgrades."""
    root, env, _old_hash, _new_hash = runtime_harness
    (root / "bot-present").unlink()

    result = _run_runtime(root, env)

    assert result.returncode == 0, result.stderr
    assert not (root / "bot-present").exists()
    commands = [line.split("|", 1)[1] for line in
                (root / "docker.log").read_text(encoding="utf-8").splitlines() if "|" in line]
    assert not [c for c in commands if c.endswith(" wuwaterm")], commands
    assert (root / "api-running").read_text(encoding="ascii").strip() == "true"
    journal = json.loads(
        (root / ".deployments" / ".runtime-transaction.json").read_text(encoding="utf-8")
    )
    assert journal["old_bot_present"] is False
    assert journal["old_bot_running"] is False


@pytest.mark.parametrize("with_standalone", [False, True])
def test_runtime_only_refuses_running_legacy_bot_in_preflight(
    runtime_harness, with_standalone
):
    """Any running legacy wuwaterm-bot fails closed with migration guidance."""
    root, env, old_hash, _new_hash = runtime_harness
    (root / "bot-running").write_text("true\n", encoding="ascii")
    if with_standalone:
        (root / "telegram-running").write_text("true\n", encoding="ascii")
        (root / "telegram-present").write_text("1\n", encoding="ascii")

    result = _run_runtime(root, env)

    assert result.returncode == 1
    assert "legacy_bot_running" in result.stderr
    assert "WuwaTerm-Telegram" in result.stderr
    assert hashlib.sha256((root / "data" / "terms.db").read_bytes()).hexdigest() == old_hash
    assert (root / ".deploy_commit").read_text(encoding="ascii") == f"{OLD_COMMIT}\n"
    commands = [line.split("|", 1)[1] for line in
                (root / "docker.log").read_text(encoding="utf-8").splitlines() if "|" in line]
    assert not [c for c in commands if " build " in c or " stop " in c or " up -d " in c or c.startswith("rm ")]
    journal = root / ".deployments" / ".runtime-transaction.json"
    assert not journal.exists()


def test_runtime_only_refuses_when_the_api_is_not_running(runtime_harness):
    """The API is the surface this mode exists for; a host without it refuses."""
    root, env, old_hash, _new_hash = runtime_harness
    (root / "api-running").write_text("false\n", encoding="ascii")

    result = _run_runtime(root, env)

    assert result.returncode == 1
    assert "service_not_running" in result.stderr
    assert hashlib.sha256((root / "data" / "terms.db").read_bytes()).hexdigest() == old_hash


def test_closed_legacy_journal_without_old_bot_present_allows_new_deploy(runtime_harness):
    """Historical closed journals (LEGACY_JOURNAL_KEYS) remain read-only compatible."""
    root, env, _old_hash, _new_hash = runtime_harness
    db = root / "data" / "terms.db"
    info = db.stat()
    txn = f"{OLD_COMMIT[:12]}-77"
    journal_path = root / ".deployments" / ".runtime-transaction.json"
    legacy = {
        "schema_version": 1,
        "mode": "runtime-only",
        "status": "committed",
        "phase": "committed",
        "transaction_id": txn,
        "source_commit": OLD_COMMIT,
        "target_image_ref": f"wuwaterm-runtime:{OLD_COMMIT}",
        "target_image_id": OLD_RUNTIME_IMAGE_ID,
        "target_image_digest": OLD_RUNTIME_IMAGE_ID,
        "target_image_revision": OLD_COMMIT,
        "old_pointer": OLD_COMMIT,
        "old_manifest_path": f".deployments/{OLD_COMMIT}.json",
        "old_image_ref": "wuwaterm-runtime:old",
        "old_image_id": OLD_RUNTIME_IMAGE_ID,
        "old_bot_running": True,
        "old_api_running": True,
        "rollback_image_ref": f"wuwaterm-runtime:rollback-runtime-{txn}",
        "db_sha256": hashlib.sha256(db.read_bytes()).hexdigest(),
        "db_stat": {
            "ino": info.st_ino,
            "size": info.st_size,
            "mtime_ns": info.st_mtime_ns,
            "ctime_ns": info.st_ctime_ns,
        },
        "tool_hash": "0" * 64,
    }
    journal_path.write_text(json.dumps(legacy) + "\n", encoding="ascii")

    result = _run_runtime(root, env)
    assert result.returncode == 0, result.stderr
    assert (root / ".deploy_commit").read_text(encoding="ascii") == f"{NEW_COMMIT}\n"


def test_legacy_open_journal_refuses_current_recovery_as_tool_mismatch(
    runtime_harness,
):
    """An open pre-`old_bot_present` journal demands historical-source recovery."""
    root, env, _old_hash, _new_hash = runtime_harness
    db = root / "data" / "terms.db"
    info = db.stat()
    txn = f"{NEW_COMMIT[:12]}-77"
    journal_path = root / ".deployments" / ".runtime-transaction.json"
    legacy = {
        "schema_version": 1,
        "mode": "runtime-only",
        "status": "unresolved",
        "phase": "unresolved",
        "transaction_id": txn,
        "source_commit": NEW_COMMIT,
        "target_image_ref": f"wuwaterm-runtime:{NEW_COMMIT}",
        "target_image_id": NEW_RUNTIME_IMAGE_ID,
        "target_image_digest": NEW_RUNTIME_IMAGE_ID,
        "target_image_revision": NEW_COMMIT,
        "old_pointer": OLD_COMMIT,
        "old_manifest_path": f".deployments/{OLD_COMMIT}.json",
        "old_image_ref": "wuwaterm-runtime:old",
        "old_image_id": OLD_RUNTIME_IMAGE_ID,
        "old_bot_running": True,
        "old_api_running": True,
        "rollback_image_ref": f"wuwaterm-runtime:rollback-runtime-{txn}",
        "db_sha256": hashlib.sha256(db.read_bytes()).hexdigest(),
        "db_stat": {
            "ino": info.st_ino,
            "size": info.st_size,
            "mtime_ns": info.st_mtime_ns,
            "ctime_ns": info.st_ctime_ns,
        },
        "tool_hash": "0" * 64,
    }
    journal_path.write_text(json.dumps(legacy) + "\n", encoding="ascii")

    deploy_attempt = _run_runtime(root, env)
    assert deploy_attempt.returncode == 1
    assert "recovery_required" in deploy_attempt.stderr

    recovery_attempt = _run_runtime(root, env, recover=True)
    assert recovery_attempt.returncode == 1
    assert "recovery_tool_mismatch" in recovery_attempt.stderr
    assert not (root / "docker.log").exists()


# --- companion knowledge.db binding & protection (C1 / MY-534) --------------


def _seed_runtime_kb(
    root: Path,
    tmp_path: Path,
    *,
    kb_relpath: str = "data/knowledge.db",
    env_line: str | None = "WUWATERM_API_KNOWLEDGE_DB_PATH=/app/data/knowledge.db",
    bind_old_manifest: bool = True,
    old_manifest_kb_relpath: str | None = None,
    terms_db_for_kb: Path | None = None,
) -> tuple[Path, str, str]:
    """Create a synthetic companion knowledge.db and optionally bind it into .env and old manifest."""
    from test_knowledge_base import _build_synthetic_wutheringdata, _provenance
    from wuwaterm.knowledge_builder import build_knowledge_database
    from wuwaterm.knowledge_db import compute_terms_db_revision

    synth_data = tmp_path / "synth-wutheringdata-runtime"
    if not synth_data.exists():
        _build_synthetic_wutheringdata(synth_data)
    terms_db = root / "data" / "terms.db"
    target_kb = root / kb_relpath
    target_kb.parent.mkdir(parents=True, exist_ok=True)
    build_knowledge_database(
        synth_data,
        target_kb,
        terms_db_path=terms_db_for_kb or terms_db,
        source_provenance=_provenance(),
    )
    kb_sha = hashlib.sha256(target_kb.read_bytes()).hexdigest()
    terms_rev = compute_terms_db_revision(terms_db, immutable=True)

    if env_line is not None:
        env_file = root / ".env"
        env_text = env_file.read_text(encoding="utf-8")
        env_file.write_text(env_text + env_line + "\n", encoding="utf-8")
        env_file.chmod(0o600)

    if bind_old_manifest:
        old_kb_rel = old_manifest_kb_relpath or kb_relpath
        old_kb_file = root / old_kb_rel
        if not old_kb_file.exists():
            old_kb_file.parent.mkdir(parents=True, exist_ok=True)
            build_knowledge_database(
                synth_data,
                old_kb_file,
                terms_db_path=terms_db,
                source_provenance=_provenance(),
            )
        old_manifest_path = root / ".deployments" / f"{OLD_COMMIT}.json"
        old_manifest_path.chmod(0o600)
        old_manifest = build_manifest(
            source_commit=OLD_COMMIT,
            image_ref="wuwaterm-runtime:old",
            image_id=OLD_RUNTIME_IMAGE_ID,
            image_digest=OLD_RUNTIME_IMAGE_ID,
            image_revision=OLD_COMMIT,
            db_path=terms_db,
            db_display_path="data/terms.db",
            backup_path="legacy",
            deployment_utc="2026-07-15T00:00:00Z",
            immutable=True,
            kb_path=old_kb_file,
            kb_display_path=old_kb_rel,
            kb_backup_path="legacy-kb",
        )
        old_manifest_path.write_text(
            json.dumps(old_manifest, ensure_ascii=True, sort_keys=True, indent=2) + "\n",
            encoding="utf-8",
        )
        old_manifest_path.chmod(0o444)

    return target_kb, kb_sha, terms_rev


def _snapshot_dual_db(root: Path, kb_relpath: str = "data/knowledge.db") -> dict[str, object]:
    kb_path = root / kb_relpath
    return {
        **_snapshot_database(root),
        "kb": _snapshot_file(kb_path),
        "kb_wal": _snapshot_file(kb_path.with_name(kb_path.name + "-wal")),
        "kb_shm": _snapshot_file(kb_path.with_name(kb_path.name + "-shm")),
        "kb_journal": _snapshot_file(kb_path.with_name(kb_path.name + "-journal")),
    }


def test_deployment_manifest_exports_data_identity_and_env_parser(tmp_path: Path):
    from scripts.deployment_manifest import (
        DataIdentity,
        KnowledgeIdentity,
        _parse_env_var,
        read_data_identity,
    )
    from test_deploy_scripts import _deployment_db
    from test_knowledge_base import _build_synthetic_wutheringdata, _provenance
    from wuwaterm.knowledge_builder import build_knowledge_database

    root = tmp_path / "host"
    (root / "data").mkdir(parents=True)
    terms_db = root / "data" / "terms.db"
    _deployment_db(terms_db, "id")
    synth = _build_synthetic_wutheringdata(tmp_path / "synth")
    kb_db = root / "data" / "knowledge.db"
    build_knowledge_database(synth, kb_db, terms_db_path=terms_db, source_provenance=_provenance())
    env_file = root / ".env"
    env_file.write_text('export WUWATERM_API_KNOWLEDGE_DB_PATH="/app/data/knowledge.db" # cmt\n')
    assert _parse_env_var(env_file, "WUWATERM_API_KNOWLEDGE_DB_PATH") == "/app/data/knowledge.db"

    identity = read_data_identity(root, kb_relpath="data/knowledge.db")
    assert isinstance(identity, DataIdentity)
    assert isinstance(identity.knowledge, KnowledgeIdentity)
    assert identity.knowledge.relpath == "data/knowledge.db"
    assert identity.knowledge.sha256 == hashlib.sha256(kb_db.read_bytes()).hexdigest()
    assert identity.knowledge.terms_db_revision == identity.terms_revision
    assert set(identity.knowledge.stat) == {"ino", "size", "mtime_ns", "ctime_ns"}


@pytest.mark.parametrize(
    "case",
    [
        "configured_no_old_kb",
        "configured_same_path",
        "configured_different_path",
        "unset_with_old_kb",
        "unset_without_old_kb_stray_file",
        "disabled_with_old_kb",
        "disabled_without_old_kb",
    ],
)
def test_runtime_only_kb_configuration_matrix(runtime_harness, tmp_path: Path, case: str):
    """Verify all five rows of the .env x old-manifest KB matrix plus single-DB invariance."""
    from scripts import runtime_update

    root, env, _old_hash, _new_hash = runtime_harness
    kb_relpath = "data/knowledge.db"
    if case == "configured_no_old_kb":
        kb_path, kb_sha, terms_rev = _seed_runtime_kb(
            root, tmp_path,
            env_line="WUWATERM_API_KNOWLEDGE_DB_PATH=/app/data/knowledge.db",
            bind_old_manifest=False,
        )
        expect_bound, expect_active = True, True
    elif case == "configured_same_path":
        kb_path, kb_sha, terms_rev = _seed_runtime_kb(
            root, tmp_path,
            env_line="WUWATERM_API_KNOWLEDGE_DB_PATH=/app/data/knowledge.db",
            bind_old_manifest=True,
        )
        expect_bound, expect_active = True, True
    elif case == "configured_different_path":
        kb_relpath = "data/kb/alt.db"
        kb_path, kb_sha, terms_rev = _seed_runtime_kb(
            root, tmp_path,
            kb_relpath=kb_relpath,
            env_line="WUWATERM_API_KNOWLEDGE_DB_PATH=/app/data/kb/alt.db",
            bind_old_manifest=True,
            old_manifest_kb_relpath="data/knowledge.db",
        )
        expect_bound, expect_active = True, True
    elif case == "unset_with_old_kb":
        # Auto-managed host without .env knob must upgrade cleanly without container KB probe.
        kb_path, kb_sha, terms_rev = _seed_runtime_kb(
            root, tmp_path,
            env_line=None,
            bind_old_manifest=True,
        )
        expect_bound, expect_active = True, False
    elif case == "unset_without_old_kb_stray_file":
        kb_path, kb_sha, terms_rev = _seed_runtime_kb(
            root, tmp_path,
            env_line=None,
            bind_old_manifest=False,
        )
        expect_bound, expect_active = False, False
    elif case == "disabled_with_old_kb":
        kb_path, kb_sha, terms_rev = _seed_runtime_kb(
            root, tmp_path,
            env_line="WUWATERM_API_KNOWLEDGE_DB_PATH=",
            bind_old_manifest=True,
        )
        expect_bound, expect_active = False, False
    else:  # disabled_without_old_kb
        kb_path, kb_sha, terms_rev = _seed_runtime_kb(
            root, tmp_path,
            env_line="WUWATERM_API_KNOWLEDGE_DB_PATH=",
            bind_old_manifest=False,
        )
        expect_bound, expect_active = False, False

    before = _snapshot_dual_db(root, kb_relpath)
    result = _run_runtime(root, env)
    assert result.returncode == 0, result.stdout + result.stderr
    assert _snapshot_dual_db(root, kb_relpath) == before
    assert (root / ".deploy_commit").read_text(encoding="ascii") == f"{NEW_COMMIT}\n"

    manifest = json.loads((root / ".deployments" / f"{NEW_COMMIT}.json").read_text(encoding="utf-8"))
    journal = json.loads((root / ".deployments" / ".runtime-transaction.json").read_text(encoding="ascii"))
    assert journal["schema_version"] == 1
    assert journal["status"] == "committed"

    if expect_bound:
        assert "knowledge_database" in manifest
        assert manifest["knowledge_database"] == {
            "path": kb_relpath,
            "sha256": kb_sha,
            "terms_db_revision": terms_rev,
            "backup_path": "none",
        }
        assert "knowledge_db" in journal
        assert set(journal["knowledge_db"]) == {"path", "sha256", "stat", "terms_db_revision", "active"}
        assert journal["knowledge_db"]["path"] == kb_relpath
        assert journal["knowledge_db"]["sha256"] == kb_sha
        assert journal["knowledge_db"]["terms_db_revision"] == terms_rev
        assert journal["knowledge_db"]["active"] is expect_active
    else:
        assert "knowledge_database" not in manifest
        assert set(manifest) == {
            "schema_version", "source_commit", "image", "database", "deployment_utc", "backup_path"
        }
        assert "knowledge_db" not in journal
        assert set(journal) == runtime_update.JOURNAL_KEYS

    kb_probe_log = root / "kb-probe.log"
    if expect_active:
        assert kb_probe_log.exists() and kb_probe_log.read_text(encoding="utf-8").strip()
    else:
        assert not kb_probe_log.exists()

    if case == "configured_different_path":
        assert "data/knowledge.db" in (result.stdout + result.stderr)
        assert "data/kb/alt.db" in (result.stdout + result.stderr)


@pytest.mark.parametrize(
    "defect",
    [
        "missing",
        "sidecar_wal",
        "sidecar_shm",
        "sidecar_journal",
        "symlink_file",
        "symlink_dir",
        "revision_mismatch",
        "schema_version_mismatch",
        "schema_missing_table",
    ],
)
def test_runtime_only_rejects_defective_kb_before_stop(runtime_harness, tmp_path: Path, defect: str):
    root, env, _old_hash, _new_hash = runtime_harness
    kb_rel = "data/kb/knowledge.db" if defect == "symlink_dir" else "data/knowledge.db"
    env_val = "/app/" + kb_rel
    terms_for_kb = root / "data" / "candidate-seed.db" if defect == "revision_mismatch" else None
    kb_path, _kb_sha, _terms_rev = _seed_runtime_kb(
        root, tmp_path,
        kb_relpath=kb_rel,
        env_line=f"WUWATERM_API_KNOWLEDGE_DB_PATH={env_val}",
        bind_old_manifest=False,
        terms_db_for_kb=terms_for_kb,
    )

    if defect == "missing":
        kb_path.unlink()
    elif defect == "sidecar_wal":
        kb_path.with_name(kb_path.name + "-wal").write_bytes(b"wal")
    elif defect == "sidecar_shm":
        kb_path.with_name(kb_path.name + "-shm").write_bytes(b"shm")
    elif defect == "sidecar_journal":
        kb_path.with_name(kb_path.name + "-journal").write_bytes(b"journal")
    elif defect == "symlink_file":
        outside = tmp_path / "outside-kb.db"
        kb_path.rename(outside)
        kb_path.symlink_to(outside)
    elif defect == "symlink_dir":
        outside_dir = tmp_path / "outside-kb-dir"
        kb_path.parent.rename(outside_dir)
        kb_path.parent.symlink_to(outside_dir, target_is_directory=True)
    elif defect == "schema_version_mismatch":
        with sqlite3.connect(kb_path) as conn:
            conn.execute("UPDATE kb_metadata SET value = '99' WHERE key = 'kb_schema_version'")
            conn.commit()
    elif defect == "schema_missing_table":
        with sqlite3.connect(kb_path) as conn:
            conn.execute("DROP TABLE kb_relations")
            conn.commit()

    before_terms = _snapshot_database(root)
    result = _run_runtime(root, env)

    assert result.returncode != 0
    assert _snapshot_database(root) == before_terms
    assert (root / ".deploy_commit").read_text(encoding="ascii") == f"{OLD_COMMIT}\n"
    assert not (root / ".deployments" / ".runtime-transaction.json").exists()
    docker_log = (root / "docker.log").read_text(encoding="utf-8") if (root / "docker.log").exists() else ""
    assert " stop " not in docker_log
    assert " up -d " not in docker_log


def test_runtime_only_same_commit_historical_manifest_without_kb_is_accepted_and_not_rewritten(
    runtime_harness, tmp_path: Path
):
    root, env, _old_hash, _new_hash = runtime_harness
    # Historical same-commit deployment without knowledge_database section.
    _seed_runtime_kb(
        root, tmp_path,
        env_line="WUWATERM_API_KNOWLEDGE_DB_PATH=/app/data/knowledge.db",
        bind_old_manifest=False,
    )
    env["RUNTIME_FAKE_HEAD_COMMIT"] = OLD_COMMIT
    env["RUNTIME_FAKE_REMOTE_COMMIT"] = OLD_COMMIT
    old_manifest_path = root / ".deployments" / f"{OLD_COMMIT}.json"
    manifest_bytes_before = old_manifest_path.read_bytes()
    before = _snapshot_dual_db(root)

    result = _run_runtime(root, env)

    assert result.returncode == 0, result.stdout + result.stderr
    assert old_manifest_path.read_bytes() == manifest_bytes_before
    assert "knowledge_database" not in json.loads(old_manifest_path.read_text(encoding="utf-8"))
    assert "knowledge" in (result.stdout + result.stderr).lower()
    assert _snapshot_dual_db(root) == before


@pytest.mark.parametrize("drift_kind", ["bytes_changed", "deleted", "disabled_in_env", "different_path_in_env"])
def test_runtime_only_same_commit_kb_drift_refuses_without_touching_service(
    runtime_harness, tmp_path: Path, drift_kind: str
):
    root, env, _old_hash, _new_hash = runtime_harness
    kb_path, _kb_sha, _terms_rev = _seed_runtime_kb(
        root, tmp_path,
        env_line="WUWATERM_API_KNOWLEDGE_DB_PATH=/app/data/knowledge.db",
        bind_old_manifest=True,
    )
    env["RUNTIME_FAKE_HEAD_COMMIT"] = OLD_COMMIT
    env["RUNTIME_FAKE_REMOTE_COMMIT"] = OLD_COMMIT

    if drift_kind == "bytes_changed":
        with sqlite3.connect(kb_path) as conn:
            conn.execute(
                "INSERT OR REPLACE INTO kb_metadata(key, value) VALUES ('rebuilt_marker', '2026-12-01T00:00:00Z')"
            )
            conn.commit()
    elif drift_kind == "deleted":
        kb_path.unlink()
    elif drift_kind == "disabled_in_env":
        env_file = root / ".env"
        env_file.write_text("TELEGRAM_BOT_TOKEN=x\nWUWATERM_API_KNOWLEDGE_DB_PATH=\n", encoding="utf-8")
        env_file.chmod(0o600)
    else:  # different_path_in_env
        alt_kb = root / "data" / "other.db"
        alt_kb.write_bytes(kb_path.read_bytes())
        env_file = root / ".env"
        env_file.write_text("TELEGRAM_BOT_TOKEN=x\nWUWATERM_API_KNOWLEDGE_DB_PATH=/app/data/other.db\n", encoding="utf-8")
        env_file.chmod(0o600)

    result = _run_runtime(root, env)

    assert result.returncode != 0
    assert "knowledge_database_drift" in result.stderr
    assert (root / "api-running").read_text(encoding="ascii").strip() == "true"
    assert (root / "api-image").read_text(encoding="ascii").strip() == OLD_RUNTIME_IMAGE_ID
    docker_log = (root / "docker.log").read_text(encoding="utf-8") if (root / "docker.log").exists() else ""
    assert " stop " not in docker_log
    assert " up -d " not in docker_log


@pytest.mark.parametrize("stage", ["build", "health"])
def test_runtime_only_detects_mid_transaction_kb_mutation_and_quiesces(
    runtime_harness, tmp_path: Path, stage: str
):
    root, env, _old_hash, _new_hash = runtime_harness
    _seed_runtime_kb(
        root, tmp_path,
        env_line="WUWATERM_API_KNOWLEDGE_DB_PATH=/app/data/knowledge.db",
        bind_old_manifest=True,
    )
    if stage == "build":
        env.update(RUNTIME_FAKE_TARGET_IMAGE_MISSING="1", RUNTIME_FAKE_BUILD_FAIL="1", RUNTIME_FAKE_BUILD_CHANGE_KB="1")
    else:
        env["RUNTIME_FAKE_HEALTH_CHANGE_KB"] = "1"

    result = _run_runtime(root, env)

    assert result.returncode != 0
    assert (root / "api-running").read_text(encoding="ascii").strip() == "false"
    journal = json.loads((root / ".deployments" / ".runtime-transaction.json").read_text(encoding="ascii"))
    assert journal["status"] == "unresolved"


@pytest.mark.parametrize("old_has_kb", [True, False])
def test_runtime_only_rollback_runs_container_kb_probe_only_when_old_manifest_bound_kb(
    runtime_harness, tmp_path: Path, old_has_kb: bool
):
    root, env, _old_hash, _new_hash = runtime_harness
    _seed_runtime_kb(
        root, tmp_path,
        env_line="WUWATERM_API_KNOWLEDGE_DB_PATH=/app/data/knowledge.db",
        bind_old_manifest=old_has_kb,
    )
    env["RUNTIME_FAKE_KB_PROBE_FAIL"] = "1"
    before = _snapshot_dual_db(root)

    result = _run_runtime(root, env)

    assert result.returncode != 0
    assert _snapshot_dual_db(root) == before
    assert (root / ".deploy_commit").read_text(encoding="ascii") == f"{OLD_COMMIT}\n"
    assert (root / "api-image").read_text(encoding="ascii").strip() == OLD_RUNTIME_IMAGE_ID
    assert (root / "api-running").read_text(encoding="ascii").strip() == "true"
    journal = json.loads((root / ".deployments" / ".runtime-transaction.json").read_text(encoding="ascii"))
    assert journal["status"] == "rolled_back"
    probe_refs = (root / "kb-probe.log").read_text(encoding="utf-8").splitlines()
    # Forward health probe always ran on the new image.
    assert any(NEW_COMMIT in ref for ref in probe_refs), probe_refs
    rollback_probes = [ref for ref in probe_refs if "rollback" in ref]
    assert bool(rollback_probes) is old_has_kb, probe_refs


@pytest.mark.parametrize("phase", ["stopping", "starting", "health", "manifest", "pointer"])
def test_runtime_only_dual_db_forced_interruption_and_recovery_all_phases(
    runtime_harness, tmp_path: Path, phase: str
):
    root, env, _old_hash, _new_hash = runtime_harness
    _seed_runtime_kb(
        root, tmp_path,
        env_line="WUWATERM_API_KNOWLEDGE_DB_PATH=/app/data/knowledge.db",
        bind_old_manifest=True,
    )
    before = _snapshot_dual_db(root)
    fake_python = root.parent / "bin" / "python3"
    original_python_text = fake_python.read_text(encoding="utf-8")

    if phase in ("stopping", "starting", "health"):
        block_map = {"stopping": "stop", "starting": "start", "health": "health"}
        env["RUNTIME_FAKE_BLOCK_PHASE"] = block_map[phase]
        env["RUNTIME_FAKE_BLOCK_FILE"] = str(root / f"{phase}-ready")
        env["RUNTIME_FAKE_RELEASE_FILE"] = str(root / f"{phase}-release")
        env["RUNTIME_FAKE_CHILD_PID_FILE"] = str(root / f"{phase}-child-pid")
    elif phase == "manifest":
        # Kill the helper inside write_manifest right after phase='manifest' is recorded.
        killer_script = tmp_path / "kill_at_manifest.py"
        killer_script.write_text(
            "import os, signal, sys\n"
            "sys.path[:0] = [os.getcwd(), os.path.join(os.getcwd(), 'src')]\n"
            "from scripts import runtime_update as r\n"
            "def _kill(*_a, **_kw):\n"
            "    os.kill(os.getpid(), signal.SIGKILL)\n"
            "r.write_manifest = _kill\n"
            "raise SystemExit(r.main(['--runtime-only']))\n",
            encoding="utf-8",
        )
        fake_python.write_text(
            original_python_text.replace(
                'exec "$real_python" "$@"',
                'case "$*" in *runtime_update.py*--runtime-only*) exec "$real_python" '
                f'"{killer_script}" ;; esac\nexec "$real_python" "$@"',
            ),
            encoding="utf-8",
        )
        fake_python.chmod(0o755)
    else:  # pointer
        fake_python.write_text(
            original_python_text.replace(
                f"  *'deployment_manifest.py publish-pointer --path .deploy_commit --source-commit {NEW_COMMIT}'*)\n",
                f"  *'deployment_manifest.py publish-pointer --path .deploy_commit --source-commit {NEW_COMMIT}'*)\n"
                "    printf ready > \"$FAKE_DEPLOY_ROOT/pointer-ready\"\n"
                "    while [ ! -e \"$FAKE_DEPLOY_ROOT/pointer-release\" ]; do sleep 0.05; done\n",
            ),
            encoding="utf-8",
        )
        fake_python.chmod(0o755)

    proc = subprocess.Popen(
        ["sh", str(root / "deploy" / "vps-update.sh"), "--runtime-only"],
        cwd=root,
        env=env,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    try:
        if phase == "manifest":
            rc = proc.wait(timeout=20)
            assert rc != 0
        else:
            ready_file = root / f"{phase}-ready"
            deadline = time.monotonic() + 15
            while not ready_file.exists():
                if proc.poll() is not None:
                    out, err = proc.communicate()
                    pytest.fail(f"process exited before {phase} barrier: {out}\n{err}")
                if time.monotonic() >= deadline:
                    pytest.fail(f"timed out waiting for {phase} barrier")
                time.sleep(0.05)
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait(timeout=10)
            # Release the orphaned child so it exits and drops inherited FD 9 lock.
            (root / f"{phase}-release").write_text("release\n", encoding="ascii")
            child_pid_file = root / f"{phase}-child-pid"
            if child_pid_file.exists():
                child_pid = int(child_pid_file.read_text(encoding="ascii"))
                child_deadline = time.monotonic() + 10
                while time.monotonic() < child_deadline:
                    try:
                        os.kill(child_pid, 0)
                    except ProcessLookupError:
                        break
                    time.sleep(0.05)
    finally:
        (root / f"{phase}-release").write_text("release\n", encoding="ascii")
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait(timeout=10)
        fake_python.write_text(original_python_text, encoding="utf-8")
        fake_python.chmod(0o755)

    journal_path = root / ".deployments" / ".runtime-transaction.json"
    journal = json.loads(journal_path.read_text(encoding="ascii"))
    assert journal["phase"] == phase
    assert journal["status"] in ("active", "unresolved")
    assert journal["schema_version"] == 1
    assert journal["knowledge_db"]["path"] == "data/knowledge.db"
    assert journal["knowledge_db"]["active"] is True

    env.pop("RUNTIME_FAKE_BLOCK_PHASE", None)
    deadline = time.monotonic() + 15
    while True:
        recovered = _run_runtime(root, env, recover=True)
        if recovered.returncode != 75:
            break
        if time.monotonic() >= deadline:
            pytest.fail(f"orphaned child did not release lock after {phase} crash")
        time.sleep(0.05)
    assert recovered.returncode == 0, recovered.stdout + recovered.stderr
    assert _snapshot_dual_db(root) == before
    assert (root / ".deploy_commit").read_text(encoding="ascii") == f"{OLD_COMMIT}\n"
    assert (root / "api-image").read_text(encoding="ascii").strip() == OLD_RUNTIME_IMAGE_ID
    assert (root / "api-running").read_text(encoding="ascii").strip() == "true"
    recovered_journal = json.loads(journal_path.read_text(encoding="ascii"))
    assert recovered_journal["status"] == "rolled_back"
    assert recovered_journal["phase"] == "recovered"


def test_runtime_only_recovery_refuses_when_kb_mutated_after_crash(runtime_harness, tmp_path: Path):
    root, env, _old_hash, _new_hash = runtime_harness
    kb_path, _kb_sha, _terms_rev = _seed_runtime_kb(
        root, tmp_path,
        env_line="WUWATERM_API_KNOWLEDGE_DB_PATH=/app/data/knowledge.db",
        bind_old_manifest=True,
    )
    env["RUNTIME_FAKE_BLOCK_PHASE"] = "health"
    env["RUNTIME_FAKE_BLOCK_FILE"] = str(root / "crash-ready")
    env["RUNTIME_FAKE_RELEASE_FILE"] = str(root / "crash-release")
    env["RUNTIME_FAKE_CHILD_PID_FILE"] = str(root / "crash-child-pid")
    proc = subprocess.Popen(
        ["sh", str(root / "deploy" / "vps-update.sh"), "--runtime-only"],
        cwd=root, env=env, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        start_new_session=True,
    )
    try:
        deadline = time.monotonic() + 15
        while not (root / "crash-ready").exists():
            if proc.poll() is not None or time.monotonic() >= deadline:
                pytest.fail("did not reach health barrier")
            time.sleep(0.05)
        os.killpg(proc.pid, signal.SIGKILL)
        proc.wait(timeout=10)
        (root / "crash-release").write_text("release\n", encoding="ascii")
    finally:
        (root / "crash-release").write_text("release\n", encoding="ascii")
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait(timeout=10)

    # Mutate KB externally before recovery.
    kb_path.write_bytes(kb_path.read_bytes() + b"external-corruption")
    corrupted_bytes = kb_path.read_bytes()
    env.pop("RUNTIME_FAKE_BLOCK_PHASE")

    deadline = time.monotonic() + 15
    while True:
        recovery = _run_runtime(root, env, recover=True)
        if recovery.returncode != 75:
            break
        if time.monotonic() >= deadline:
            pytest.fail("orphaned child did not release lock before recovery")
        time.sleep(0.05)
    assert recovery.returncode != 0
    assert kb_path.read_bytes() == corrupted_bytes
    assert (root / "api-running").read_text(encoding="ascii").strip() == "false"
    journal = json.loads((root / ".deployments" / ".runtime-transaction.json").read_text(encoding="ascii"))
    assert journal["status"] == "unresolved"


def test_runtime_only_target_manifest_retry_requires_exact_kb_binding(runtime_harness, tmp_path: Path):
    """Retrying after a rolled-back pointer failure reuses an exact KB match and refuses KB drift."""
    root, env, _old_hash, _new_hash = runtime_harness
    kb_path, kb_sha, _terms_rev = _seed_runtime_kb(
        root, tmp_path,
        env_line="WUWATERM_API_KNOWLEDGE_DB_PATH=/app/data/knowledge.db",
        bind_old_manifest=True,
    )
    env["FAKE_POINTER_DURABILITY_FAILURE"] = "1"
    failed = _run_runtime(root, env)
    assert failed.returncode != 0
    target_manifest = root / ".deployments" / f"{NEW_COMMIT}.json"
    assert target_manifest.exists()
    assert json.loads(target_manifest.read_text(encoding="utf-8"))["knowledge_database"]["sha256"] == kb_sha
    env.pop("FAKE_POINTER_DURABILITY_FAILURE")

    # Switching .env to disable KB must refuse reusing the KB-bound target manifest (require_no_kb=True).
    env_file = root / ".env"
    saved_env = env_file.read_text(encoding="utf-8")
    env_file.write_text("TELEGRAM_BOT_TOKEN=x\nWUWATERM_API_KNOWLEDGE_DB_PATH=\n", encoding="utf-8")
    env_file.chmod(0o600)
    mismatch = _run_runtime(root, env)
    assert mismatch.returncode != 0
    assert "manifest_binding_mismatch" in mismatch.stderr

    # Restoring matching .env lets the retry reuse the immutable target manifest without rebuild.
    env_file.write_text(saved_env, encoding="utf-8")
    env_file.chmod(0o600)
    before_actions = (root / "actions.log").read_text(encoding="utf-8")
    retried = _run_runtime(root, env)
    assert retried.returncode == 0, retried.stdout + retried.stderr
    assert (root / ".deploy_commit").read_text(encoding="ascii") == f"{NEW_COMMIT}\n"
    assert (root / "actions.log").read_text(encoding="utf-8").count(" build ") == before_actions.count(" build ")


def test_runtime_only_container_kb_probe_script_validates_hash_schema_and_revision(tmp_path: Path):
    """Execute the actual container KB probe helper against real SQLite files."""
    from scripts.runtime_update import _CONTAINER_KB_PROBE_SCRIPT
    from test_deploy_scripts import _deployment_db
    from test_knowledge_base import _build_synthetic_wutheringdata, _provenance
    from wuwaterm.knowledge_builder import build_knowledge_database
    from wuwaterm.knowledge_db import compute_terms_db_revision

    terms_db = tmp_path / "terms.db"
    _deployment_db(terms_db, "probe")
    synth = _build_synthetic_wutheringdata(tmp_path / "synth")
    kb_db = tmp_path / "knowledge.db"
    build_knowledge_database(synth, kb_db, terms_db_path=terms_db, source_provenance=_provenance())
    kb_sha = hashlib.sha256(kb_db.read_bytes()).hexdigest()
    terms_rev = compute_terms_db_revision(terms_db, immutable=True)

    probe_env = {**os.environ, "WUWATERM_API_KNOWLEDGE_DB_PATH": str(kb_db)}
    ok = subprocess.run(
        [sys.executable, "-c", _CONTAINER_KB_PROBE_SCRIPT, str(kb_db), kb_sha, terms_rev],
        env=probe_env, capture_output=True, text=True, check=False,
    )
    assert ok.returncode == 0, ok.stderr

    # Wrong hash fails.
    bad_hash = subprocess.run(
        [sys.executable, "-c", _CONTAINER_KB_PROBE_SCRIPT, str(kb_db), "0" * 64, terms_rev],
        env=probe_env, capture_output=True, text=True, check=False,
    )
    assert bad_hash.returncode != 0

    # Wrong revision fails.
    bad_rev = subprocess.run(
        [sys.executable, "-c", _CONTAINER_KB_PROBE_SCRIPT, str(kb_db), kb_sha, "f" * 64],
        env=probe_env, capture_output=True, text=True, check=False,
    )
    assert bad_rev.returncode != 0

    # Wrong env path fails.
    bad_env = subprocess.run(
        [sys.executable, "-c", _CONTAINER_KB_PROBE_SCRIPT, str(kb_db), kb_sha, terms_rev],
        env={**os.environ, "WUWATERM_API_KNOWLEDGE_DB_PATH": str(tmp_path / "other.db")},
        capture_output=True, text=True, check=False,
    )
    assert bad_env.returncode != 0


def test_runtime_only_host_kb_identity_does_not_require_host_fts5_integrity_check(
    runtime_harness, tmp_path: Path, monkeypatch
):
    """Auto-managed hosts must not fail when host SQLite lacks FTS5 trigram for PRAGMA integrity_check."""
    import scripts.deployment_manifest as dm

    root, env, _old_hash, _new_hash = runtime_harness
    kb_path, kb_sha, terms_rev = _seed_runtime_kb(
        root, tmp_path,
        env_line=None,
        bind_old_manifest=True,
    )

    real_connect = sqlite3.connect

    class NoFts5IntegrityConnection(sqlite3.Connection):
        def execute(self, sql, *args, **kwargs):
            if isinstance(sql, str) and "integrity_check" in sql.lower():
                has_fts5 = super().execute(
                    "SELECT 1 FROM sqlite_master WHERE sql LIKE '%USING fts5%' LIMIT 1"
                ).fetchone()
                if has_fts5 is not None:
                    raise sqlite3.OperationalError("no such tokenizer: trigram")
            return super().execute(sql, *args, **kwargs)

    def connect_without_fts5_integrity(*args, **kwargs):
        kwargs.setdefault("factory", NoFts5IntegrityConnection)
        return real_connect(*args, **kwargs)

    monkeypatch.setattr(dm.sqlite3, "connect", connect_without_fts5_integrity)

    identity = dm.read_knowledge_identity(root, "data/knowledge.db", expected_terms_revision=terms_rev)
    assert identity.sha256 == kb_sha
    assert identity.terms_db_revision == terms_rev

    # Also verify end-to-end runtime-only upgrade via a subprocess with the same SQLite restriction.
    fake_python = root.parent / "bin" / "python3"
    original_python_text = fake_python.read_text(encoding="utf-8")
    runner = tmp_path / "run_without_fts5.py"
    runner.write_text(
        "import os, sqlite3, sys\n"
        "sys.path[:0] = [os.getcwd(), os.path.join(os.getcwd(), 'src')]\n"
        "import scripts.deployment_manifest as dm\n"
        "real_connect = sqlite3.connect\n"
        "class NoFts5Conn(sqlite3.Connection):\n"
        "    def execute(self, sql, *a, **kw):\n"
        "        if isinstance(sql, str) and 'integrity_check' in sql.lower():\n"
        "            has_fts5 = super().execute(\n"
        "                \"SELECT 1 FROM sqlite_master WHERE sql LIKE '%USING fts5%' LIMIT 1\"\n"
        "            ).fetchone()\n"
        "            if has_fts5 is not None:\n"
        "                raise sqlite3.OperationalError('no such tokenizer: trigram')\n"
        "        return super().execute(sql, *a, **kw)\n"
        "dm.sqlite3.connect = lambda *a, **kw: real_connect(*a, factory=NoFts5Conn, **kw)\n"
        "from scripts import runtime_update as r\n"
        "raise SystemExit(r.main(['--runtime-only']))\n",
        encoding="utf-8",
    )
    fake_python.write_text(
        original_python_text.replace(
            'exec "$real_python" "$@"',
            'case "$*" in *runtime_update.py*--runtime-only*) exec "$real_python" '
            f'"{runner}" ;; esac\nexec "$real_python" "$@"',
        ),
        encoding="utf-8",
    )
    fake_python.chmod(0o755)
    try:
        result = _run_runtime(root, env)
    finally:
        fake_python.write_text(original_python_text, encoding="utf-8")
        fake_python.chmod(0o755)

    assert result.returncode == 0, result.stdout + result.stderr
    assert (root / ".deploy_commit").read_text(encoding="ascii") == f"{NEW_COMMIT}\n"
    new_manifest = json.loads((root / ".deployments" / f"{NEW_COMMIT}.json").read_text(encoding="utf-8"))
    assert new_manifest["knowledge_database"]["sha256"] == kb_sha
    assert not (root / "kb-probe.log").exists()


@pytest.mark.parametrize("stage", ["build", "stop"])
def test_runtime_only_rejects_env_enabling_kb_mid_transaction(runtime_harness, tmp_path: Path, stage: str):
    """Enabling KB in .env mid-transaction must never publish an unbound manifest
    or certify rollback/recovery while the restored container still loads an unbound KB."""
    root, env, _old_hash, _new_hash = runtime_harness
    # Start as single-DB (.env unset, old manifest unbound, stray valid knowledge.db on disk).
    _seed_runtime_kb(
        root, tmp_path,
        env_line=None,
        bind_old_manifest=False,
    )
    original_env = (root / ".env").read_text(encoding="utf-8")
    before = _snapshot_dual_db(root)
    if stage == "build":
        env["RUNTIME_FAKE_BUILD_ENABLE_KB"] = "1"
    else:
        env["RUNTIME_FAKE_STOP_ENABLE_KB"] = "1"

    result = _run_runtime(root, env)

    assert result.returncode != 0
    assert "knowledge_database_env_mismatch" in result.stderr
    assert _snapshot_dual_db(root) == before
    assert not (root / ".deployments" / f"{NEW_COMMIT}.json").exists()
    assert (root / ".deploy_commit").read_text(encoding="ascii") == f"{OLD_COMMIT}\n"
    journal_path = root / ".deployments" / ".runtime-transaction.json"
    journal = json.loads(journal_path.read_text(encoding="ascii"))

    if stage == "build":
        # Caught pre-activation: service was never stopped or recreated, so the untouched
        # old container stays running with its original env and rollback completes cleanly.
        assert (root / "api-image").read_text(encoding="ascii").strip() == OLD_RUNTIME_IMAGE_ID
        assert (root / "api-running").read_text(encoding="ascii").strip() == "true"
        assert journal["status"] == "rolled_back"
        actions = (root / "actions.log").read_text(encoding="utf-8")
        assert " stop wuwaterm-api" not in actions
        assert " up -d " not in actions
        return

    # stage == "stop": immediate rollback recreated wuwaterm-api with the drifted .env,
    # so it must refuse certifying rolled_back, quiesce the service, and stay unresolved.
    assert journal["status"] == "unresolved"
    assert (root / "api-running").read_text(encoding="ascii").strip() == "false"

    # Running --recover-runtime while .env still enables KB must also refuse old-verified.
    env.pop("RUNTIME_FAKE_STOP_ENABLE_KB", None)
    still_drifted = subprocess.run(
        [
            "sh",
            "-c",
            'exec 9>>"$1"; flock -n 9; exec "$2" -B scripts/runtime_update.py --recover-runtime --settle-result',
            "recover-drifted",
            str(root / ".deployments" / ".deployment.lock"),
            sys.executable,
        ],
        cwd=root,
        env=env,
        text=True,
        capture_output=True,
        timeout=30,
        check=False,
    )
    assert still_drifted.returncode != 0
    assert "knowledge_database_env_mismatch" in still_drifted.stderr
    assert "old-verified" not in still_drifted.stdout
    assert "settle-result v1 kind=failed" in still_drifted.stdout
    assert (root / "api-running").read_text(encoding="ascii").strip() == "false"
    assert json.loads(journal_path.read_text(encoding="ascii"))["status"] == "unresolved"

    # Restoring .env allows --recover-runtime to certify old-verified cleanly.
    (root / ".env").write_text(original_env, encoding="utf-8")
    (root / ".env").chmod(0o600)
    recovered = subprocess.run(
        [
            "sh",
            "-c",
            'exec 9>>"$1"; flock -n 9; exec "$2" -B scripts/runtime_update.py --recover-runtime --settle-result',
            "recover-restored",
            str(root / ".deployments" / ".deployment.lock"),
            sys.executable,
        ],
        cwd=root,
        env=env,
        text=True,
        capture_output=True,
        timeout=30,
        check=False,
    )
    assert recovered.returncode == 0, recovered.stdout + recovered.stderr
    assert f"settle-result v1 kind=old-verified pointer=present:{OLD_COMMIT}" in recovered.stdout
    assert _snapshot_dual_db(root) == before
    assert (root / ".deploy_commit").read_text(encoding="ascii") == f"{OLD_COMMIT}\n"
    assert (root / "api-image").read_text(encoding="ascii").strip() == OLD_RUNTIME_IMAGE_ID
    assert (root / "api-running").read_text(encoding="ascii").strip() == "true"
    recovered_journal = json.loads(journal_path.read_text(encoding="ascii"))
    assert recovered_journal["status"] == "rolled_back"
    assert recovered_journal["phase"] == "recovered"


def test_runtime_only_hot_backups_devices_db_and_prunes_to_five(
    runtime_harness,
):
    from contextlib import closing

    root, env, _old_hash, _new_hash = runtime_harness
    devices_db = root / "state-api" / "devices.db"
    backup_dir = root / "state-api" / "backups"
    backup_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    sha = "a" * 64
    old_ids = [f"2026010{day}T120000Z-{day}" for day in range(1, 7)]
    for snap_id in old_ids:
        (backup_dir / f"devices.{snap_id}.{sha}.db").write_text(snap_id, encoding="ascii")

    writer = sqlite3.connect(devices_db, timeout=5.0)
    try:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("CREATE TABLE devices (id TEXT PRIMARY KEY, status TEXT NOT NULL)")
        writer.execute("INSERT INTO devices (id, status) VALUES (?, ?)", ("dev-rt-1", "active"))
        writer.commit()
        writer.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        writer.execute("INSERT INTO devices (id, status) VALUES (?, ?)", ("dev-rt-2", "revoked"))
        writer.commit()

        result = _run_runtime(root, env)
    finally:
        writer.close()

    assert result.returncode == 0, result.stdout + result.stderr
    assert not list((root / "data" / "deployment-backups").glob("devices.*.db"))
    kept = sorted(backup_dir.iterdir())
    assert len(kept) == 5
    assert (backup_dir.stat().st_mode & 0o777) == 0o700
    old_names = {f"devices.{snap_id}.{sha}.db" for snap_id in old_ids}
    new_files = [p for p in kept if p.name not in old_names]
    assert len(new_files) == 1
    assert (new_files[0].stat().st_mode & 0o777) == 0o600
    assert {p.name for p in kept} == {
        f"devices.{snap_id}.{sha}.db" for snap_id in old_ids[2:]
    } | {new_files[0].name}
    with closing(
        sqlite3.connect(f"{new_files[0].resolve().as_uri()}?mode=ro&immutable=1", uri=True)
    ) as conn:
        assert conn.execute("PRAGMA quick_check").fetchall() == [("ok",)]
        assert conn.execute("SELECT id, status FROM devices ORDER BY id").fetchall() == [
            ("dev-rt-1", "active"),
            ("dev-rt-2", "revoked"),
        ]


def test_runtime_only_rollback_preserves_live_devices_db(runtime_harness):
    from contextlib import closing

    root, env, _old_hash, _new_hash = runtime_harness
    devices_db = root / "state-api" / "devices.db"
    backup_dir = root / "state-api" / "backups"
    backup_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    sha = "a" * 64
    (backup_dir / f"devices.20260101T120000Z-1.{sha}.db").write_text("old", encoding="ascii")

    writer = sqlite3.connect(devices_db, timeout=5.0)
    try:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("CREATE TABLE devices (id TEXT PRIMARY KEY, status TEXT NOT NULL)")
        writer.execute("INSERT INTO devices (id, status) VALUES (?, ?)", ("dev-rt-1", "active"))
        writer.commit()
        writer.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        writer.execute("INSERT INTO devices (id, status) VALUES (?, ?)", ("dev-rt-2", "revoked"))
        writer.commit()
    finally:
        writer.close()

    before_stat = devices_db.stat()
    env["RUNTIME_FAKE_START"] = "api"
    failed = _run_runtime(root, env)
    assert failed.returncode != 0
    assert (
        json.loads((root / ".deployments" / ".runtime-transaction.json").read_text(encoding="ascii"))[
            "status"
        ]
        == "rolled_back"
    )
    after_stat = devices_db.stat()
    assert (after_stat.st_ino, after_stat.st_mtime_ns) == (
        before_stat.st_ino,
        before_stat.st_mtime_ns,
    )
    with closing(sqlite3.connect(f"{devices_db.resolve().as_uri()}?mode=ro", uri=True)) as conn:
        assert conn.execute("SELECT id, status FROM devices ORDER BY id").fetchall() == [
            ("dev-rt-1", "active"),
            ("dev-rt-2", "revoked"),
        ]
    # Pre-switch backup was taken (1 old + 1 new = 2) and not pruned on failed deploy.
    assert len(list(backup_dir.glob("devices.*.db"))) == 2




