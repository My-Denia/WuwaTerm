"""Isolated host fixtures shared by the deployment test modules.

Every script-level deployment test needs the same three fakes: a bounded fake
`docker` daemon that keeps per-surface observable state in files, a bounded fake
`git`, and a checkout shaped like `deploy/` expects. They used to be copied into
each module, so the same daemon grew the same command handlers three times and
only some copies learned a new one.

What lives here is infrastructure, never an assertion: the modules keep every
behavioural expectation and reach their subjects through `_run_vps_update`,
`_run_runtime`, `_run_recover` and `hosts`.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from wuwaterm.constants import get_source_profile
from wuwaterm.data_source import SourceProvenance
from wuwaterm.db import create_database
from wuwaterm.models import TermRecord

from scripts.deployment_manifest import build_manifest, write_manifest

REPO = Path(__file__).resolve().parents[1]

# Where the Compose file looks for data/, state/, state-api/ and .env: next to
# its own deploy/ directory unless a release layout names its shared state.
STATE_ROOT = "${WUWATERM_STATE_ROOT:-..}"

NEW_COMMIT = "2" * 40
OLD_COMMIT = "1" * 40
ALT_COMMIT = "a" * 40
NEXT_COMMIT = "b" * 40
UNKNOWN_COMMIT = "c" * 40

# Real-shaped ids: the deployment tooling validates image identity strictly
# (sha256:<64 lowercase hex>), and the harness must observe the same shapes the
# real daemon reports.
OLD_IMAGE = "sha256:" + "1" * 64
NEW_IMAGE = "sha256:" + "2" * 64
UNKNOWN_IMAGE = "sha256:" + "3" * 64
ALT_IMAGE = "sha256:" + "a" * 64
NEXT_IMAGE = "sha256:" + "b" * 64

TXN = "20261017T000000Z-1234"
OLD_DEPLOYED = "2026-07-15T00:00:00Z"
OLD_REF = "wuwaterm-runtime:old"
FULL_JOURNAL = ".deployments/.full-transaction.json"
RUNTIME_JOURNAL = ".deployments/.runtime-transaction.json"
BOT_ROLLBACK_REF = f"wuwaterm-runtime:rollback-{TXN}"
API_ROLLBACK_REF = f"wuwaterm-runtime:rollback-api-{TXN}"

# Seconds without a new external command after which a deployment script is
# treated as hung. This is not a duration budget: a run that keeps working is
# never interrupted, however long the host takes to give it CPU.
DEPLOYMENT_STALL_SECONDS = 90.0

COPIED_SCRIPTS = (
    "deploy/vps-update.sh",
    "deploy/backup-retention.sh",
    "deploy/docker-compose.yml",
    "scripts/deployment_admission.py",
    "scripts/deployment_manifest.py",
    "scripts/full_update.py",
    "scripts/validate_state_file.py",
    "scripts/verify_db.py",
    "scripts/verify_knowledge_db.py",
)

_KILL_ENV = (
    "WUWATERM_FAIL_STEP",
    "FULL_KILL_BARRIER_FILE",
    "FULL_KILL_RELEASE_FILE",
    "FULL_KILL_PID_FILE",
    "FULL_CORRUPT_BACKUP",
)


def file_digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def terms_hash(root: Path) -> str:
    """The live terminology database's digest, the deployment's own identity."""
    return file_digest(root / "data" / "terms.db")


def docker_lines(root: Path) -> list[str]:
    """The recorded daemon calls, each still carrying its image-ref prefix."""
    path = root / "docker.log"
    if not path.exists():
        return []
    return path.read_text(encoding="utf-8").splitlines()


def docker_commands(root: Path) -> list[str]:
    """The daemon commands without the `image-ref|` prefix the fake records.

    A `python -c` argument spans several lines in the log, so only the lines
    that carry the recorded prefix are commands.
    """
    return [line.split("|", 1)[1] for line in docker_lines(root) if "|" in line]


def actions(root: Path) -> list[str]:
    """Every external command, in order, across both fakes."""
    path = root / "actions.log"
    if not path.exists():
        return []
    return path.read_text(encoding="utf-8").splitlines()


def actions_taken(root: Path) -> int:
    return len(actions(root))


def absent_bot(root: Path, *, present: bool = True) -> None:
    """Put the legacy bot's container on the host, running or stopped."""
    (root / "bot-present").write_text("1\n", encoding="ascii")
    (root / "bot-running").write_text(
        "true\n" if present else "false\n", encoding="ascii"
    )


def surface(
    root: Path,
    service: str,
    *,
    image: str,
    ref: str,
    running: bool,
    present: bool = True,
) -> None:
    """One container's observable state: image id, Config.Image and running flag."""
    (root / f"{service}-image").write_text(f"{image}\n", encoding="ascii")
    (root / f"{service}-ref").write_text(f"{ref}\n", encoding="ascii")
    (root / f"{service}-running").write_text(
        "true\n" if running else "false\n", encoding="ascii"
    )
    present_path = root / f"{service}-present"
    if present:
        present_path.write_text("1\n", encoding="ascii")
    else:
        present_path.unlink(missing_ok=True)


def tool_hash(root: Path) -> str:
    """The fingerprint the recovery module demands over its own tool code."""

    digest = hashlib.sha256()
    for relative in (
        "deploy/vps-update.sh",
        "deploy/docker-compose.yml",
        "scripts/deployment_manifest.py",
        "scripts/full_update.py",
        "scripts/deployment_admission.py",
    ):
        digest.update(relative.encode("ascii"))
        digest.update((root / relative).read_bytes())
    return digest.hexdigest()


def snapshot_file(path: Path) -> tuple[bool, bytes | None, tuple[int, int, int, int] | None]:
    """A file's existence, bytes, and inode identity."""
    if not path.exists():
        return False, None, None
    stat = path.stat()
    return (
        True,
        path.read_bytes(),
        (stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns),
    )


def snapshot_database(root: Path, relpath: str = "data/terms.db") -> dict[str, object]:
    """Snapshot a SQLite database and its WAL/SHM/journal sidecars."""
    base = root / relpath
    return {
        name: snapshot_file(base.with_name(base.name + suffix))
        for name, suffix in (("terms", ""), ("wal", "-wal"), ("shm", "-shm"), ("journal", "-journal"))
    }


def snapshot_dual_db(root: Path, kb_relpath: str = "data/knowledge.db") -> dict[str, object]:
    kb_snap = snapshot_database(root, kb_relpath)
    return {
        **snapshot_database(root),
        "kb": kb_snap["terms"],
        "kb_wal": kb_snap["wal"],
        "kb_shm": kb_snap["shm"],
        "kb_journal": kb_snap["journal"],
    }


def wait_for_barrier(
    barrier: Path, process: subprocess.Popen[str], what: str, *, timeout: float = 15.0
) -> None:
    deadline = time.monotonic() + timeout
    while not barrier.exists():
        if process.poll() is not None:
            out, err = process.communicate()
            raise AssertionError(f"process exited before {what}: {out}\n{err}")
        if time.monotonic() >= deadline:
            raise AssertionError(f"timed out waiting for {what}")
        time.sleep(0.05)


def kill_process_group(process: subprocess.Popen[str]) -> None:
    os.killpg(process.pid, signal.SIGKILL)
    process.communicate(timeout=30)
    assert process.returncode == -signal.SIGKILL


def run_locked_script(
    lock_root: Path,
    cwd: Path,
    env: dict[str, str],
    script_path: Path,
    *args: str,
    timeout: int = 30,
) -> subprocess.CompletedProcess[str]:
    lock_file = lock_root / ".deployments" / ".deployment.lock"
    return subprocess.run(
        [
            "sh",
            "-c",
            'lock="$1"; py="$2"; script="$3"; shift 3; '
            'exec 9>>"$lock"; flock -n 9; exec "$py" -B "$script" "$@"',
            "locked-script",
            str(lock_file),
            sys.executable,
            str(script_path),
            *args,
        ],
        cwd=cwd,
        env=env,
        text=True,
        capture_output=True,
        timeout=timeout,
        check=False,
    )


def deployment_db(path: Path, suffix: str) -> None:
    """A vocabulary database carrying every category the verifier requires."""
    profile = get_source_profile("arikatsu")
    provenance = SourceProvenance(
        profile=profile.name,
        repo_url=profile.repo_url,
        commit=profile.pinned_commit,
        game_version=profile.expected_game_version or "",
        resource_version=profile.expected_resource_version or "",
        changelist=profile.expected_changelist or "",
    )
    records = [
        TermRecord(
            category=category,
            source_file=f"{category}.json",
            source_id=f"{index}-{suffix}",
            text_key=f"{category}_{index}_{suffix}",
            zh="景燃" if category == "resonator" else f"测试{index}{suffix}",
            en="Jingran" if category == "resonator" else f"Test {index} {suffix}",
        )
        for index, category in enumerate(
            (
                "core_term",
                "resonator",
                "weapon",
                "echo",
                "item",
                "skill",
                "sonata_effect",
                "location",
            ),
            start=1,
        )
    ]
    create_database(
        path,
        records,
        source_profile=profile,
        source_provenance=provenance,
    )


def readback_connection_closes(db_path: Path, monkeypatch) -> list[bool]:
    """Record whether reading a manifest's provenance closes its connection."""
    import scripts.deployment_manifest as deployment_manifest_module

    real_connect = sqlite3.connect
    closed: list[bool] = []

    class TrackingConnection(sqlite3.Connection):
        def close(self) -> None:
            closed.append(True)
            super().close()

    def tracking_connect(*args, **kwargs):
        return real_connect(*args, factory=TrackingConnection, **kwargs)

    monkeypatch.setattr(
        deployment_manifest_module.sqlite3, "connect", tracking_connect
    )
    deployment_manifest_module.read_db_provenance(db_path)
    return closed


# --- the fake hosts -------------------------------------------------------
#
# One daemon script answers for every host shape; which handlers are reachable
# is decided by the files under `$FAKE_DEPLOY_ROOT`, not by a per-module copy.

_DAEMON = r'''#!/bin/sh
set -eu
: "${FAKE_DEPLOY_ROOT:?}"
root="$FAKE_DEPLOY_ROOT"
target_commit="${RUNTIME_FAKE_HEAD_COMMIT:-__NEW_COMMIT__}"
printf '%s|%s\n' "${WUWATERM_RUNTIME_IMAGE:-unset}" "$*" >> "$root/docker.log"
printf 'docker %s\n' "$*" >> "$root/actions.log"

# The standalone Telegram product is found by its Compose service label, because
# a release without an explicit container_name runs under the project prefix
# (`deploy-wuwaterm-telegram-1`). The lookup answers container ids, one per line,
# exactly as `docker ps -aq` does.
if [ "${1:-}" = ps ]; then
  case "$*" in
    *com.docker.compose.service=wuwaterm-telegram*) cat "$root/telegram-label-ids" 2>/dev/null || true ;;
  esac
  exit 0
fi

service=
case "$*" in
  *deploy-wuwaterm-telegram-1*) service=telegram-auto ;;
  *wuwaterm-telegram*) service=telegram ;;
  *wuwaterm-api*) service=api ;;
  *' wuwaterm '*|*' wuwaterm'|*wuwaterm-bot*) service=bot ;;
esac

# The recorded image ref of one service, in the `image|` stream.
runtime_image_id() {
  echo "$(cat "$root/tag-$1")"
}

if [ "${1:-}" = inspect ]; then
  if [ "${FAKE_BOT_INSPECT_ERROR:-}" = permission ]; then
    case "$*" in *State.Running*wuwaterm-bot*)
      echo 'Error response from daemon: permission denied while trying to connect to the Docker daemon socket' >&2
      exit 1 ;; esac
  fi
  if [ "${FAKE_TELEGRAM_AUTO_INSPECT_ERROR:-0}" = 1 ]; then
    case "$*" in *deploy-wuwaterm-telegram-1*)
      echo 'Error response from daemon: permission denied while trying to connect' >&2
      exit 1 ;; esac
  fi
  # The api was started and then left the daemon: certification reads a proven
  # absence for a surface this deployment expected to be running.
  if [ "${FAKE_API_VANISHED_AFTER_START:-0}" = 1 ] && [ -f "$root/api-started" ]; then
    case "$*" in *State.Running*wuwaterm-api*)
      echo 'Error: no such object: wuwaterm-api' >&2
      exit 1 ;; esac
  fi
  # A stopped container still answers `docker inspect`, so the running-state
  # query is answered separately from the image query. A container that does not
  # exist answers the daemon's own "No such object": PROVEN absence, not an
  # empty answer. Docker 29 spells it in lower case.
  if [ "${FAKE_NO_BOT_CONTAINER:-0}" = 1 ] && [ "$service" = bot ]; then
    if [ "${FAKE_ABSENT_OBJECT_STYLE:-upper}" = lower ]; then
      echo 'Error: no such object: wuwaterm-bot' >&2
    else
      echo 'Error response from daemon: No such object: wuwaterm-bot' >&2
    fi
    exit 1
  fi
  if [ -z "$service" ] || [ ! -f "$root/$service-present" ]; then
    name=wuwaterm-bot
    case "$*" in *wuwaterm-api*) name=wuwaterm-api ;; *wuwaterm-telegram*) name=wuwaterm-telegram ;; esac
    printf 'Error response from daemon: No such object: %s\n' "$name" >&2
    exit 1
  fi
  case "$*" in
    *State.Running*) cat "$root/$service-running" ;;
    *Config.Image*) cat "$root/$service-ref" ;;
    *Config.Labels*) printf '%s\n' "$target_commit" ;;
    *'.Config.Env'*)
      if [ -f "$root/$service-env.json" ]; then
        cat "$root/$service-env.json"
      else
        line="$(grep -E '^(export[[:space:]]+)?WUWATERM_API_KNOWLEDGE_DB_PATH=' "$root/.env" 2>/dev/null | tail -n 1 || true)"
        line="${line#export }"
        value="${line#*=}"
        value="${value%%#*}"
        value="$(printf '%s' "$value" | sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//' -e 's/^"//' -e 's/"$//' -e "s/^'//" -e "s/'$//")"
        if [ -n "$value" ]; then
          printf '["WUWATERM_API_KNOWLEDGE_DB_PATH=%s"]\n' "$value"
        else
          printf '[]\n'
        fi
      fi ;;
    *'.Mounts'*) printf '[{"Type":"bind","Source":"%s/data","Destination":"/app/data","Mode":"ro","RW":false}]\n' "$root" ;;
    *) cat "$root/$service-image" ;;
  esac
  exit 0
fi

if [ "${1:-}" = image ] && [ "${2:-}" = inspect ]; then
  ref="$5"
  case "$ref" in
    *rollback*)
      if [ ! -f "$root/tag-$ref" ]; then
        echo "Error response from daemon: No such object: $ref" >&2
        exit 1
      fi ;;
  esac
  if [ "${RUNTIME_FAKE_TARGET_IMAGE_MISSING:-0}" = 1 ] && [ ! -f "$root/target-image-created" ]; then
    case "$ref" in *__NEW_COMMIT__*) exit 46 ;; esac
  fi
  if [ "${RUNTIME_FAKE_ROLLBACK_ALIAS_MISSING:-0}" = 1 ] && [ ! -f "$root/rollback-tag-created" ]; then
    case "$ref" in *rollback*) exit 46 ;; esac
  fi
  if [ -f "$root/tag-$ref" ]; then
    image_id="$(cat "$root/tag-$ref")"
  else
    case "$ref" in
      *rollback*|*old*|*__OLD_COMMIT__*) image_id='__OLD_IMAGE__' ;;
      *__ALT_COMMIT__*) image_id='__ALT_IMAGE__' ;;
      *__NEXT_COMMIT__*) image_id='__NEXT_IMAGE__' ;;
      *) image_id='__NEW_IMAGE__' ;;
    esac
  fi
  case "$*" in
    *Config.Labels*)
      if [ "${RUNTIME_FAKE_LABEL_FAIL:-0}" = 1 ]; then
        case "$ref" in *"$target_commit") exit 54 ;; esac
      fi
      revision="$target_commit"
      case "$image_id" in
        '__OLD_IMAGE__') revision='__OLD_COMMIT__' ;;
        '__ALT_IMAGE__') revision='__ALT_COMMIT__' ;;
        '__NEXT_IMAGE__') revision='__NEXT_COMMIT__' ;;
      esac
      printf '%s\n' "$revision" ;;
    *) printf '%s\n' "$image_id" ;;
  esac
  exit 0
fi

if [ "${1:-}" = image ] && [ "${2:-}" = tag ]; then
  if [ "${RUNTIME_FAKE_TAG_FAIL:-0}" = 1 ]; then exit 53; fi
  if [ "${RUNTIME_FAKE_BLOCK_PHASE:-}" = tag ]; then
    if [ -n "${RUNTIME_FAKE_CHILD_PID_FILE:-}" ]; then printf '%s' "$$" > "$RUNTIME_FAKE_CHILD_PID_FILE"; fi
    printf ready > "${RUNTIME_FAKE_BLOCK_FILE:?}"
    while [ ! -e "${RUNTIME_FAKE_RELEASE_FILE:?}" ]; do sleep 0.05; done
  fi
  printf '%s\n' "$3" > "$root/tag-$4"
  printf done > "$root/rollback-tag-created"
  exit 0
fi

if [ "${1:-}" = rm ]; then
  if [ -z "$service" ] || [ ! -f "$root/$service-present" ]; then exit 1; fi
  if [ "$(cat "$root/$service-running")" != false ]; then exit 1; fi
  rm "$root/$service-present"
  if [ "${FULL_FAIL_OBJECT_REPAIR_ONCE:-}" = rm ] && [ ! -f "$root/object-repair-failed-once" ]; then
    touch "$root/object-repair-failed-once"; exit 46
  fi
  exit 0
fi

# The image a Compose command is asked to run, and the id it resolves to.
image="${WUWATERM_RUNTIME_IMAGE:-unset}"
resolved_image_id() {
  case "$1" in
    *rollback*) echo "$(cat "$root/tag-$1")" ;;
    *__ALT_COMMIT__*) echo '__ALT_IMAGE__' ;;
    *__NEXT_COMMIT__*) echo '__NEXT_IMAGE__' ;;
    *) echo '__NEW_IMAGE__' ;;
  esac
}

if [ "${1:-}" = compose ]; then
  case "$*" in
    *' stop '*wuwaterm*)
      if [ "${RUNTIME_FAKE_BLOCK_PHASE:-}" = stop ]; then
        printf ready > "${RUNTIME_FAKE_BLOCK_FILE:?}"
        while [ ! -e "${RUNTIME_FAKE_RELEASE_FILE:?}" ]; do sleep 0.05; done
        if [ -n "${RUNTIME_FAKE_DONE_FILE:-}" ]; then printf done > "$RUNTIME_FAKE_DONE_FILE"; fi
      fi
      if [ "${RUNTIME_FAKE_ROLLBACK_STOP:-0}" = 1 ] && [ -e "$root/new-started" ]; then exit 47; fi
      case "${RUNTIME_FAKE_STOP:-all}" in
        bot) printf 'false\n' > "$root/bot-running"; exit 42 ;;
        api) printf 'false\n' > "$root/bot-running"; printf 'false\n' > "$root/api-running"; exit 42 ;;
      esac
      if [ "${RUNTIME_FAKE_STOP_ENABLE_KB:-0}" = 1 ] && [ ! -f "$root/stop-kb-enabled" ]; then
        printf done > "$root/stop-kb-enabled"
        printf 'WUWATERM_API_KNOWLEDGE_DB_PATH=/app/data/knowledge.db\n' >> "$root/.env"
      fi
      printf 'false\n' > "$root/bot-running"
      printf 'false\n' > "$root/api-running"
      if [ "${FAKE_ALL_STOPS_FAIL:-0}" = 1 ]; then exit 1; fi
      if [ "${FAKE_ROLLBACK_STOP_FAILURE:-0}" = 1 ]; then
        stops=$(cat "$root/stop-count" 2>/dev/null || echo 0)
        stops=$((stops + 1))
        printf '%s\n' "$stops" > "$root/stop-count"
        if [ "$stops" -ge 2 ]; then exit 1; fi
      fi
      ;;
    *' build '*wuwaterm*)
      if [ "${RUNTIME_FAKE_BUILD_CHANGE_DB:-0}" = 1 ]; then printf external-build-change >> "$root/data/terms.db"; fi
      if [ "${RUNTIME_FAKE_BUILD_CHANGE_KB:-0}" = 1 ]; then printf external-kb-change >> "$root/${RUNTIME_FAKE_KB_RELPATH:-data/knowledge.db}"; fi
      if [ "${RUNTIME_FAKE_BUILD_ENABLE_KB:-0}" = 1 ]; then printf 'WUWATERM_API_KNOWLEDGE_DB_PATH=/app/data/knowledge.db\n' >> "$root/.env"; fi
      if [ "${RUNTIME_FAKE_BUILD_FAIL:-0}" = 1 ]; then exit 51; fi
      printf 'built\n' > "$root/runtime-built"
      printf done > "$root/target-image-created"
      ;;
    *' up -d '*wuwaterm*)
      # A stopped bot object that vanishes while the replacement starts is the
      # state a rollback has to repair from its own record. The opposite
      # injection puts an object back where the record says there is none.
      case "$*" in *wuwaterm-api*)
        if [ "${RUNTIME_FAKE_BOT_VANISHES_ON_API_UP:-0}" = 1 ] && [ ! -f "$root/bot-vanished" ]; then
          printf gone > "$root/bot-vanished"
          rm -f "$root/bot-present"
        fi
        if [ "${RUNTIME_FAKE_BOT_APPEARS_ON_API_UP:-0}" = 1 ] && [ ! -f "$root/bot-appeared" ]; then
          printf present > "$root/bot-appeared"
          printf '1\n' > "$root/bot-present"
          printf '__NEW_IMAGE__\n' > "$root/bot-image"
          printf '%s\n' "$image" > "$root/bot-ref"
          printf 'false\n' > "$root/bot-running"
        fi ;;
      esac
      if [ "${RUNTIME_FAKE_BLOCK_PHASE:-}" = start ]; then
        if [ -n "${RUNTIME_FAKE_CHILD_PID_FILE:-}" ]; then printf '%s' "$$" > "$RUNTIME_FAKE_CHILD_PID_FILE"; fi
        printf ready > "${RUNTIME_FAKE_BLOCK_FILE:?}"
        while [ ! -e "${RUNTIME_FAKE_RELEASE_FILE:?}" ]; do sleep 0.05; done
        if [ -n "${RUNTIME_FAKE_DONE_FILE:-}" ]; then printf done > "$RUNTIME_FAKE_DONE_FILE"; fi
      fi
      if [ "${FAKE_API_VANISHED_AFTER_START:-0}" = 1 ]; then
        case "$*" in *wuwaterm-api*) printf '1\n' > "$root/api-started" ;; esac
      fi
      case "$image" in *rollback*) ;; *) printf started > "$root/new-started" ;; esac
      image_id="$(resolved_image_id "$image")"
      printf '%s\n' "$image_id" > "$root/running-image"
      # Only the services named on the command line move: a surface this
      # deployment did not start keeps its own state.
      for named in "$@"; do
        case "$named" in
          wuwaterm)
            printf '%s\n' "$image_id" > "$root/bot-image"
            printf '%s\n' "$image" > "$root/bot-ref"
            printf 'true\n' > "$root/bot-running"
            printf '1\n' > "$root/bot-present"
            case "$image" in
              *rollback*) if [ "${RUNTIME_FAKE_ROLLBACK_START:-}" = bot ]; then exit 46; fi ;;
              *) if [ "${RUNTIME_FAKE_START:-}" = bot ]; then exit 43; fi ;;
            esac ;;
          wuwaterm-api)
            case "$image" in *rollback*) if [ "${RUNTIME_FAKE_ROLLBACK_START:-}" = api ]; then exit 46; fi ;; esac
            printf '%s\n' "$image_id" > "$root/api-image"
            printf '%s\n' "$image" > "$root/api-ref"
            printf 'true\n' > "$root/api-running"
            printf '1\n' > "$root/api-present"
            line="$(grep -E '^(export[[:space:]]+)?WUWATERM_API_KNOWLEDGE_DB_PATH=' "$root/.env" 2>/dev/null | tail -n 1 || true)"
            line="${line#export }"
            value="${line#*=}"
            value="${value%%#*}"
            value="$(printf '%s' "$value" | sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//' -e 's/^"//' -e 's/"$//' -e "s/^'//" -e "s/'$//")"
            if [ -n "$value" ]; then
              printf '["WUWATERM_API_KNOWLEDGE_DB_PATH=%s"]\n' "$value" > "$root/api-env.json"
            else
              printf '[]\n' > "$root/api-env.json"
            fi
            case "$image" in *rollback*) ;; *) if [ "${RUNTIME_FAKE_START:-}" = api ]; then exit 43; fi ;; esac ;;
        esac
      done
      # Reentry fault and object-repair faults keep every recovery path honest.
      if [ "${FULL_RECOVERY_FAIL_UP_ONCE:-0}" = 1 ] && [ ! -f "$root/up-failed-once" ]; then
        printf '1\n' > "$root/up-failed-once"; exit 46
      fi
      ;;
    *' create '*wuwaterm*)
      case "$image" in
        *rollback*) if [ "${RUNTIME_FAKE_ROLLBACK_CREATE_FAIL:-0}" = 1 ]; then exit 46; fi ;;
      esac
      image_id="$(resolved_image_id "$image")"
      for named in "$@"; do
        case "$named" in
          wuwaterm)
            printf '%s\n' "$image_id" > "$root/bot-image"
            printf '%s\n' "$image" > "$root/bot-ref"
            printf 'false\n' > "$root/bot-running"
            printf '1\n' > "$root/bot-present" ;;
          wuwaterm-api)
            printf '%s\n' "$image_id" > "$root/api-image"
            printf '%s\n' "$image" > "$root/api-ref"
            printf 'false\n' > "$root/api-running"
            printf '1\n' > "$root/api-present" ;;
        esac
      done
      if [ "${FULL_FAIL_OBJECT_REPAIR_ONCE:-}" = create ] && [ ! -f "$root/object-repair-failed-once" ]; then
        touch "$root/object-repair-failed-once"; exit 46
      fi
      ;;
    *' publish-pointer '*wuwaterm*)
      if [ "${RUNTIME_FAKE_POINTER_FAILURE:-0}" = 1 ]; then exit 45; fi
      ;;
    *' exec -T '*wuwaterm-api*)
      if [ "${RUNTIME_FAKE_BLOCK_PHASE:-}" = health ]; then
        if [ -n "${RUNTIME_FAKE_CHILD_PID_FILE:-}" ]; then printf '%s' "$$" > "$RUNTIME_FAKE_CHILD_PID_FILE"; fi
        printf ready > "${RUNTIME_FAKE_BLOCK_FILE:?}"
        while [ ! -e "${RUNTIME_FAKE_RELEASE_FILE:?}" ]; do sleep 0.05; done
        if [ -n "${RUNTIME_FAKE_DONE_FILE:-}" ]; then printf done > "$RUNTIME_FAKE_DONE_FILE"; fi
      fi
      if [ "${RUNTIME_FAKE_HEALTH_CHANGE_KB:-0}" = 1 ] && ! grep -q rollback "$root/api-ref"; then
        printf external-kb-health-change >> "$root/${RUNTIME_FAKE_KB_RELPATH:-data/knowledge.db}"
      fi
      case "$*" in
        *KnowledgeBaseReader*|*kb_metadata*)
          printf '%s\n' "$(cat "$root/api-ref")" >> "$root/kb-probe.log"
          if [ "${RUNTIME_FAKE_KB_PROBE_FAIL:-0}" = 1 ] && ! grep -q rollback "$root/api-ref"; then exit 48; fi
          if [ "${RUNTIME_FAKE_ROLLBACK_KB_PROBE_FAIL:-0}" = 1 ] && grep -q rollback "$root/api-ref"; then exit 48; fi ;;
      esac
      if [ "${RUNTIME_FAKE_READINESS_FAIL:-0}" = 1 ]; then exit 44; fi
      if [ "${RUNTIME_FAKE_ROLLBACK_READINESS_FAIL:-0}" = 1 ] && grep -q rollback "$root/api-ref"; then exit 44; fi
      if [ "${FAKE_POST_PROMOTE_VERIFY_KB_FAIL:-0}" = 1 ]; then
        case "$*" in *'WUWATERM_DB_PATH=/app/data/terms.db'*) exit 1 ;; esac
      fi
      ;;
    *'build-db --atomic'*)
      candidate=''
      for arg in "$@"; do
        case "$arg" in WUWATERM_DB_PATH=*) candidate=${arg#WUWATERM_DB_PATH=} ;; esac
      done
      candidate="$root/data/${candidate#/app/data/}"
      cp "$root/data/candidate-seed.db" "$candidate"
      if [ "${FAKE_CORRUPT_CANDIDATE:-0}" = 1 ]; then
        python3 -c "import sqlite3,sys; c=sqlite3.connect(sys.argv[1]); c.execute(\"DELETE FROM terms WHERE category = 'item'\"); c.commit()" "$candidate"
      fi
      ;;
    *'build-kb --atomic'*)
      terms_cand=''
      kb_cand=''
      for arg in "$@"; do
        case "$arg" in
          WUWATERM_DB_PATH=*) terms_cand=${arg#WUWATERM_DB_PATH=} ;;
          WUWATERM_KNOWLEDGE_DB_PATH=*) kb_cand=${arg#WUWATERM_KNOWLEDGE_DB_PATH=} ;;
        esac
      done
      terms_cand="$root/data/${terms_cand#/app/data/}"
      kb_cand="$root/data/${kb_cand#/app/data/}"
      if [ -f "$root/data/candidate-kb-seed.db" ]; then
        cp "$root/data/candidate-kb-seed.db" "$kb_cand"
      else
        PYTHONPATH="$root/src" python3 -c "
import sys
from wuwaterm.data_source import SourceProvenance
from wuwaterm.knowledge_builder import EntitySpec, create_knowledge_database, read_terms_db_source_commit
from wuwaterm.knowledge_db import compute_terms_db_revision
create_knowledge_database(
    sys.argv[2],
    entities=[EntitySpec(entity_id='resonator:1603', entity_type='resonator',
                         source_file='BinData/role/roleinfo.json', source_id='1603',
                         zh='椿', en='Camellya')],
    aliases=[], contexts=[], relations=[],
    terms_db_revision=compute_terms_db_revision(sys.argv[1]),
    source_provenance=SourceProvenance(
        profile='arikatsu',
        repo_url='https://example.invalid/wutheringdata.git',
        commit=read_terms_db_source_commit(sys.argv[1]),
        game_version='3.7.0', resource_version='3.7.8', changelist='1'))
" "$terms_cand" "$kb_cand"
      fi
      ;;
    *'verify-kb'*)
      terms_cand=''
      kb_cand=''
      for arg in "$@"; do
        case "$arg" in
          WUWATERM_DB_PATH=*) terms_cand=${arg#WUWATERM_DB_PATH=} ;;
          WUWATERM_KNOWLEDGE_DB_PATH=*) kb_cand=${arg#WUWATERM_KNOWLEDGE_DB_PATH=} ;;
        esac
      done
      if [ "${FAKE_POST_PROMOTE_VERIFY_KB_FAIL:-0}" = 1 ] && [ "$terms_cand" = '/app/data/terms.db' ]; then
        echo 'injected post-promote verify-kb failure' >&2
        exit 1
      fi
      terms_cand="$root/data/${terms_cand#/app/data/}"
      kb_cand="$root/data/${kb_cand#/app/data/}"
      python3 "$root/scripts/verify_knowledge_db.py" "$kb_cand" --terms-db "$terms_cand"
      ;;
    *'verify-db'*)
      candidate=''
      for arg in "$@"; do
        case "$arg" in WUWATERM_DB_PATH=*) candidate=${arg#WUWATERM_DB_PATH=} ;; esac
      done
      candidate="$root/data/${candidate#/app/data/}"
      python3 "$root/scripts/verify_db.py" "$candidate"
      ;;
  esac
  exit 0
fi

exit 2
'''


_PYTHON_WRAPPER = r'''#!/bin/sh
set -eu
: "${FAKE_DEPLOY_ROOT:?}"
root="$FAKE_DEPLOY_ROOT"
echo "python3 $*" >> "$root/actions.log"
real_python=__REAL_PYTHON__
case "$*" in
  *'deployment_manifest.py durable-replace --source data/terms.db.backup.'*)
    "$real_python" "$@"
    if [ "${FAKE_DB_BACKUP_DURABILITY_FAILURE:-0}" = 1 ]; then
      echo 'injected database backup durability failure' >&2
      exit 98
    fi
    exit 0
    ;;
  *'deployment_manifest.py durable-replace --source data/candidates/'*)
    if [ "${FAKE_DB_PROMOTION_PRE_REPLACE_FAILURE:-0}" = 1 ]; then exit 94; fi
    "$real_python" "$@"
    rc=$?
    if [ -n "${FULL_KILL_BARRIER_FILE:-}" ]; then
      printf '%s' "$$" > "${FULL_KILL_PID_FILE:?}"
      printf ready > "$FULL_KILL_BARRIER_FILE"
      while [ ! -e "${FULL_KILL_RELEASE_FILE:?}" ]; do sleep 0.05; done
    fi
    if [ "${FAKE_DB_PROMOTION_DURABILITY_FAILURE:-0}" = 1 ]; then exit 95; fi
    exit "$rc"
    ;;
  *'deployment_manifest.py durable-replace --source data/terms.db.rollback.'*)
    if [ "${FAKE_DB_ROLLBACK_CONTENT_FAILURE:-0}" = 1 ]; then
      echo 'injected rollback content failure' >&2
      exit 91
    fi
    "$real_python" "$@"
    if [ "${FAKE_DB_ROLLBACK_DURABILITY_FAILURE:-0}" = 1 ]; then
      echo 'injected rollback durability failure' >&2
      exit 93
    fi
    exit 0
    ;;
  *'full_update.py restore-db'*)
    if [ "${FAKE_DB_ROLLBACK_CONTENT_FAILURE:-0}" = 1 ]; then
      echo 'injected rollback content failure' >&2
      exit 91
    fi
    "$real_python" "$@"
    if [ "${FAKE_DB_ROLLBACK_DURABILITY_FAILURE:-0}" = 1 ]; then
      echo 'injected rollback durability failure' >&2
      exit 93
    fi
    exit 0
    ;;
  *"deployment_manifest.py publish-pointer --path .deploy_commit --source-commit __OLD_COMMIT__"*)
    "$real_python" "$@"
    if [ "${FAKE_POINTER_ROLLBACK_DURABILITY_FAILURE:-0}" = 1 ]; then
      echo 'injected pointer rollback durability failure' >&2
      exit 92
    fi
    exit 0
    ;;
  *"deployment_manifest.py publish-pointer --path .deploy_commit --source-commit __NEW_COMMIT__"*)
    "$real_python" "$@"
    if [ "${FAKE_POINTER_DURABILITY_FAILURE:-0}" = 1 ]; then exit 96; fi
    exit 0
    ;;
  *'full_update.py phase started'*)
    if [ "${FULL_CORRUPT_BACKUP:-0}" = 1 ] && [ ! -f "$root/backup-corrupted-once" ]; then
      printf '1\n' > "$root/backup-corrupted-once"
      for f in "$root"/data/deployment-backups/terms.*.db; do
        [ -e "$f" ] || continue
        printf 'corrupted after preparation\n' > "$f"
      done
    fi
    exec "$real_python" "$@"
    ;;
  *'full_update.py confirm'*)
    if [ -n "${FULL_TAIL_BEFORE_BARRIER_FILE:-}" ]; then
      printf ready > "$FULL_TAIL_BEFORE_BARRIER_FILE"
      while [ ! -e "${FULL_TAIL_RELEASE_FILE:?}" ]; do sleep 0.05; done
    fi
    "$real_python" "$@"
    rc=$?
    if [ -n "${FULL_TAIL_AFTER_BARRIER_FILE:-}" ]; then
      printf ready > "$FULL_TAIL_AFTER_BARRIER_FILE"
      while [ ! -e "${FULL_TAIL_RELEASE_FILE:?}" ]; do sleep 0.05; done
    fi
    exit "$rc"
    ;;
  *'runtime_update.py --runtime-only'*)
    "$real_python" "$@"
    rc=$?
    if [ -n "${RUNTIME_TAIL_BARRIER_FILE:-}" ]; then
      printf ready > "$RUNTIME_TAIL_BARRIER_FILE"
      while [ ! -e "${RUNTIME_TAIL_RELEASE_FILE:-/nonexistent}" ]; do sleep 0.05; done
    fi
    exit "$rc"
    ;;
esac
exec "$real_python" "$@"'''


_GIT = r'''#!/bin/sh
set -eu
case "$*" in
  'status --porcelain --untracked-files=all')
    if [ "${FAKE_GIT_DIRTY:-0}" = 1 ]; then printf dirty; fi
    exit 0 ;;
  'fetch --quiet origin main:refs/remotes/origin/main')
    if [ "${FAKE_GIT_REMOTE_UNREACHABLE:-0}" = 1 ]; then exit 88; fi
    exit 0 ;;
  'rev-parse HEAD')
    printf '%s\n' "${RUNTIME_FAKE_HEAD_COMMIT:-__NEW_COMMIT__}"
    exit 0 ;;
  'rev-parse refs/remotes/origin/main')
    if [ "${FAKE_GIT_HEAD_MISMATCH:-0}" = 1 ]; then
      printf '%s\n' '__OLD_COMMIT__'
    else
      printf '%s\n' "${RUNTIME_FAKE_REMOTE_COMMIT:-__NEW_COMMIT__}"
    fi
    exit 0 ;;
esac
exit 2'''


def _expand(body: str) -> str:
    return (
        body.replace("__NEW_COMMIT__", NEW_COMMIT)
        .replace("__OLD_COMMIT__", OLD_COMMIT)
        .replace("__ALT_COMMIT__", ALT_COMMIT)
        .replace("__NEXT_COMMIT__", NEXT_COMMIT)
        .replace("__OLD_IMAGE__", OLD_IMAGE)
        .replace("__NEW_IMAGE__", NEW_IMAGE)
        .replace("__ALT_IMAGE__", ALT_IMAGE)
        .replace("__NEXT_IMAGE__", NEXT_IMAGE)
    )


def write_daemon(root: Path) -> None:
    """Install the fake daemon beside the harness checkout.

    `root` is the deployment root; the fake lives in its parent's `bin/`, which
    is the directory the harness puts first on PATH.
    """
    fake_docker = root.parent / "bin" / "docker"
    fake_docker.parent.mkdir(parents=True, exist_ok=True)
    fake_docker.write_text(_expand(_DAEMON), encoding="utf-8")
    fake_docker.chmod(0o755)


def write_python_wrapper(root: Path) -> None:
    """A python wrapper that can stop the script inside any transaction window."""
    fake_python = root.parent / "bin" / "python3"
    fake_python.parent.mkdir(parents=True, exist_ok=True)
    fake_python.write_text(
        _expand(_PYTHON_WRAPPER).replace("__REAL_PYTHON__", repr(sys.executable)),
        encoding="utf-8",
    )
    fake_python.chmod(0o755)


def write_git(root: Path) -> None:
    fake_git = root.parent / "bin" / "git"
    fake_git.parent.mkdir(parents=True, exist_ok=True)
    fake_git.write_text(_expand(_GIT), encoding="utf-8")
    fake_git.chmod(0o755)


def make_checkout(tmp_path: Path) -> tuple[Path, dict[str, str], str, str]:
    """A host-shaped checkout: `deploy/`, `scripts/`, seeded databases, fakes.

    Returns the deployment root, the environment the scripts run in, and the old
    and new candidate digests, so a test states the binding it expects in the
    terms its own assertions use.
    """
    root = tmp_path / "deploy-root"
    (root / "deploy").mkdir(parents=True)
    (root / "scripts").mkdir()
    (root / "data").mkdir()
    (root / "state").mkdir()
    (root / ".deployments").mkdir()
    (root.parent / "bin").mkdir(exist_ok=True)
    shutil.copytree(REPO / "src", root / "src")
    for relative in COPIED_SCRIPTS:
        shutil.copy2(REPO / relative, root / relative)
    runtime_helper = REPO / "scripts" / "runtime_update.py"
    if runtime_helper.is_file():
        shutil.copy2(runtime_helper, root / "scripts" / runtime_helper.name)
    env_file = root / ".env"
    env_file.write_text("TELEGRAM_BOT_TOKEN=not-loaded-by-builder\n", encoding="utf-8")
    env_file.chmod(0o600)

    old_db = root / "data" / "terms.db"
    seed_db = root / "data" / "candidate-seed.db"
    deployment_db(old_db, "old")
    deployment_db(seed_db, "new")
    (root / ".deploy_commit").write_text(f"{OLD_COMMIT}\n", encoding="ascii")
    (root / ".deploy_commit").chmod(0o444)
    old_manifest = build_manifest(
        source_commit=OLD_COMMIT,
        image_ref=OLD_REF,
        image_id=OLD_IMAGE,
        image_digest=OLD_IMAGE,
        image_revision=OLD_COMMIT,
        db_path=old_db,
        db_display_path="data/terms.db",
        backup_path="legacy",
        deployment_utc=OLD_DEPLOYED,
    )
    write_manifest(root / ".deployments" / f"{OLD_COMMIT}.json", old_manifest)

    write_git(root)
    write_daemon(root)
    write_python_wrapper(root)
    (root / "running-image").write_text(f"{OLD_IMAGE}\n", encoding="ascii")
    for service in ("bot", "api"):
        surface(root, service, image=OLD_IMAGE, ref=OLD_REF, running=service == "api")
    # The standalone Telegram product is absent by default: the updater refuses
    # only when it is PROVEN running, and a test for the dual-poller state
    # registers the container itself.
    (root / "telegram-running").write_text("false\n", encoding="ascii")
    (root / "telegram-ref").write_text("wuwaterm-telegram:old\n", encoding="ascii")

    env = os.environ.copy()
    env["PATH"] = f"{root.parent / 'bin'}{os.pathsep}{env['PATH']}"
    env["WUWATERM_DEPLOY_ROOT"] = str(root)
    env["FAKE_DEPLOY_ROOT"] = str(root)
    return root, env, file_digest(old_db), file_digest(seed_db)


def make_runtime_checkout(tmp_path: Path) -> tuple[Path, dict[str, str], str, str]:
    """The same checkout with the runtime-only layout: its own manifest identity."""
    root, env, old_hash, new_hash = make_checkout(tmp_path)
    env["PYTHONPATH"] = ""
    old_manifest_path = root / ".deployments" / f"{OLD_COMMIT}.json"
    old_manifest_path.chmod(0o600)
    old_manifest = json.loads(old_manifest_path.read_text(encoding="utf-8"))
    old_manifest["image"]["id"] = OLD_IMAGE
    old_manifest["image"]["digest"] = OLD_IMAGE
    old_manifest_path.write_text(
        json.dumps(old_manifest, ensure_ascii=True, sort_keys=True, indent=2) + "\n",
        encoding="utf-8",
    )
    old_manifest_path.chmod(0o444)
    (root / "state-api").mkdir()
    return root, env, old_hash, new_hash


# --- running the scripts --------------------------------------------------


def run_script(
    root: Path,
    env: dict[str, str],
    *args: str,
    timeout: int = 60,
    drop: tuple[str, ...] = _KILL_ENV,
    **extra: str,
) -> subprocess.CompletedProcess[str]:
    """Run `deploy/vps-update.sh` with the given mode arguments."""
    run_env = dict(env)
    for name in drop:
        run_env.pop(name, None)
    run_env.update(extra)
    return subprocess.run(
        ["sh", str(root / "deploy" / "vps-update.sh"), *args],
        cwd=root,
        env=run_env,
        text=True,
        capture_output=True,
        timeout=timeout,
        check=False,
    )


def run_deployment(
    root: Path, env: dict[str, str], **extra: str
) -> subprocess.CompletedProcess[str]:
    """Run the deployment script and wait for it to finish or to stop moving.

    A wall-clock limit on the whole script measures the host rather than the
    deployment: the same run takes about four seconds on an idle machine and
    twenty under parallel load, so at thirty seconds the limit gives up on a
    correct deployment and reports a timeout that says nothing about the code
    under test. What the assertions need is proof that the script still reaches
    its end, so the bound is on progress: every external command the deployment
    runs is recorded in the fixture's actions.log, and a run that adds none for
    DEPLOYMENT_STALL_SECONDS has stopped making progress and is killed here
    instead of being read as slow.
    """
    command = ["sh", str(root / "deploy" / "vps-update.sh")]
    run_env = dict(env)
    run_env.update(extra)
    with (
        tempfile.TemporaryFile("w+t", encoding="utf-8") as output,
        tempfile.TemporaryFile("w+t", encoding="utf-8") as error,
    ):
        # Its own session, so a hung run is signalled as one process group and
        # cannot leave anything behind.
        process = subprocess.Popen(
            command,
            cwd=root,
            env=run_env,
            text=True,
            stdout=output,
            stderr=error,
            start_new_session=True,
        )
        progressed, taken = time.monotonic(), actions_taken(root)
        try:
            while process.poll() is None:
                time.sleep(0.2)
                current = actions_taken(root)
                if current != taken:
                    progressed, taken = time.monotonic(), current
                elif time.monotonic() - progressed > DEPLOYMENT_STALL_SECONDS:
                    raise AssertionError(
                        "deploy/vps-update.sh made no progress for "
                        f"{DEPLOYMENT_STALL_SECONDS:g}s: it is hung, not slow"
                    )
        finally:
            if process.poll() is None:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                process.wait()
            output.seek(0)
            error.seek(0)
            captured = output.read(), error.read()
    return subprocess.CompletedProcess(command, process.returncode, *captured)


# --- release layout hosts -------------------------------------------------


GIT = ("git", "-c", "user.name=t", "-c", "user.email=t@example.com")


class ReleaseHost:
    """A temporary host in the old layout: one in-place git checkout.

    The fake daemon keeps its state in files that belong to the host rather than
    the checkout, and git is REAL here, so a release layout can be migrated and
    deployed for real.
    """

    def __init__(self, tmp_path: Path, *, runtime: bool = False):
        make = make_runtime_checkout if runtime else make_checkout
        root, self.env, self.old_hash, self.new_hash = make(tmp_path)
        self.base = tmp_path / "opt-wuwaterm"
        self.base.mkdir()
        self.fake_bin = Path(self.env["PATH"].split(os.pathsep)[0])
        (self.fake_bin / "git").unlink()  # the stub; this host has real git
        tracked = {"deploy", "scripts", "src"}
        shared = {"data", "state", "state-api", ".deployments", ".env", ".deploy_commit"}
        for entry in list(root.iterdir()):
            if entry.name not in tracked | shared:
                shutil.move(str(entry), self.base / entry.name)
        (self.base / "scripts").mkdir()
        shutil.copy2(
            root / "scripts" / "verify_db.py", self.base / "scripts" / "verify_db.py"
        )
        self.current = self.base / "current"
        root.rename(self.current)
        (self.current / ".deployments" / ".deployment.lock").touch(mode=0o600)
        # A secret backup that is git-ignored, and the standalone Telegram
        # product's data directory: a hand-made link through current.
        (self.current / ".env.bak-test").write_text("backup\n")
        (self.base / "telegram" / "state").mkdir(parents=True)
        (self.base / "telegram" / "data").symlink_to(self.current / "data")
        shutil.copy2(REPO / ".gitignore", self.current / ".gitignore")
        for name in ("release-layout.sh", "migrate-layout.sh"):
            shutil.copy2(REPO / "deploy" / name, self.current / "deploy" / name)
        self.origin = tmp_path / "origin.git"
        self.work = tmp_path / "work"
        self.git(self.current, "init", "-q", "-b", "main")
        self.git(self.current, "add", "-A")
        self.git(self.current, "commit", "-q", "-m", "c1")
        subprocess.run(
            ["git", "clone", "-q", "--bare", self.current, self.origin], check=True
        )
        subprocess.run(["git", "clone", "-q", self.origin, self.work], check=True)
        self.git(self.current, "remote", "add", "origin", str(self.origin))
        self.git(self.current, "fetch", "-q", "origin")
        self.head = self.rev(self.current)
        self.env["WUWATERM_DEPLOY_ROOT"] = str(self.current)
        self.env["FAKE_DEPLOY_ROOT"] = str(self.base)
        self.target = NEW_COMMIT

    @staticmethod
    def git(cwd: Path, *args: str) -> str:
        done = subprocess.run(
            [*GIT, *args], cwd=cwd, text=True, capture_output=True, check=True
        )
        return done.stdout.strip()

    def rev(self, cwd: Path) -> str:
        return self.git(cwd, "rev-parse", "HEAD")

    def push(self, name: str) -> str:
        """A new commit on origin/main; the fake daemon is told it is what gets built."""
        (self.work / f"{name}.txt").write_text(name)
        self.git(self.work, "add", "-A")
        self.git(self.work, "commit", "-q", "-m", name)
        self.git(self.work, "push", "-q", "origin", "main")
        sha = self.rev(self.work)
        self.retarget(sha)
        return sha

    def retarget(self, sha: str) -> None:
        """Tell the fake daemon which commit the next deployment builds."""
        for stub in self.fake_bin.iterdir():
            stub.write_text(stub.read_text().replace(self.target, sha))
        self.target = sha

    def run(
        self, script: Path, *args: str, **env: str
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["sh", str(script), *args],
            cwd=self.base,
            text=True,
            capture_output=True,
            env={**self.env, **env},
            timeout=120,
            check=False,
        )

    def migrate(self, *args: str) -> subprocess.CompletedProcess[str]:
        return self.run(REPO / "deploy" / "migrate-layout.sh", *args, str(self.base))

    def deploy(self, *args: str, **env: str) -> subprocess.CompletedProcess[str]:
        return self.run(self.base / "current" / "deploy" / "vps-update.sh", *args, **env)

    def tree(self) -> dict[str, str]:
        """Every path below the base with its type, link target and mtime."""
        seen = {}
        for path in sorted(self.base.rglob("*")):
            if path.parent == self.base and path.suffix == ".log":
                continue  # the fake daemon's own call logs
            info = path.lstat()
            link = os.readlink(path) if path.is_symlink() else ""
            seen[str(path.relative_to(self.base))] = f"{info.st_mode:o} {info.st_mtime_ns} {link}"
        return seen
