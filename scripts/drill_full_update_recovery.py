#!/usr/bin/env python3
"""A real-daemon SIGKILL drill for a full-data update and its recovery.

`scripts/full_update.py` and `deploy/vps-update.sh` own the guarantees about an
interrupted full update, and `tests/test_full_deploy_recovery.py` exercises them
against an isolated fake daemon: it can plant any journal and any `docker
inspect` answer. What it cannot prove is that recovery puts a REAL container
back on its feet - one that actually serves `GET /readyz` from the image the
record names - or that a real daemon, real atomic file operations and the real
release layout agree once a cutover is killed. This script is that drill; the
`full-update-recovery-drill` job of `.github/workflows/selfhost-smoke.yml` runs
it on a runner with a real Docker daemon.

1. Build one runtime image from the checked-out source, then derive the target
   images from it. The drill needs three distinct image IDs whose revision
   labels are three distinct commits. The commits are empty commits on the
   checked-out tree, so a rebuild per commit would produce the same filesystem
   and only spend runner minutes; the label is the one thing the record reads.
2. Create the release layout a production host has - `<base>/releases/r1`,
   `<base>/current`, `<base>/data`, `<base>/.env`, `<base>/.deployments` - and
   build the minimal but real `terms.db` files it serves, carrying the active
   source profile's provenance, because every manifest and recovery check reads
   it.
3. Run one complete first deployment through the steps the updater runs between
   `prepare` and `confirm`, so the "previous binding" each later scenario
   restores is one the real tools built, not one a fixture wrote.
4. Interrupt a real cutover with SIGKILL, recover with the documented
   `sh <release>/deploy/vps-update.sh --recover-full`, and assert the observed
   binding: the API container running the recorded previous image, `GET
   /readyz` answering 200, the previous database and pointer in place, no
   journal, no leftover candidate or staging file, and no container but
   `wuwaterm-api`.

The kill point is deterministic by construction: the cutover process kills
itself immediately after a step it has just completed - the durable database
promotion, or the published pointer plus its phase marker. No polling, no sleep,
no timer, no race. A SIGKILL from outside is indistinguishable from it: the
process dies without running the EXIT trap, which is the one failure the unit
tests cannot stage against a real daemon.

Two windows are covered, both in the same layout:

  published  the pointer names the target and the record is at `committed`;
             then the target surface goes away (the container is stopped and
             its restart policy disarmed, so the daemon cannot resurrect it).
             This is the record `recover` used to refuse while every deployment
             mode refused with it, so recovery must return to the recorded
             previous binding.
  promoted   the database was durably promoted and the process died before the
             phase marker: previous pointer, target database, stopped surface.
             Recovery must restore the recorded preimage.

The cutover this script drives is the block of `deploy/vps-update.sh` that runs
between `prepare` and `confirm`, one step per call, because the updater's own
data commands (refresh-data, build-db, verify-db) build a production dictionary
and are not this drill's subject. The recovery half is not re-implemented: it is
the release's own `deploy/vps-update.sh --recover-full`.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

CHECKOUT = Path(__file__).resolve().parents[1]
STATE_FILE = "drill.json"
RELEASE_NAME = "r1"
RELEASE_MARKER = ".release-commit"
JOURNAL_RELPATH = ".deployments/.full-transaction.json"
POINTER_NAME = ".deploy_commit"
LOCK_RELPATH = ".deployments/.deployment.lock"
API_SERVICE = "wuwaterm-api"
API_IMAGE_PREFIX = "wuwaterm-runtime:"
ROLLBACK_IMAGE_PREFIX = "wuwaterm-runtime:rollback-api-"
DEFAULT_API_PORT = "8788"
# A manifest is named after the commit it binds, a preimage after its
# transaction and the hash it restores.
MANIFEST_NAME_RE = re.compile(r"[0-9a-f]{40}\.json")
PREIMAGE_NAME_RE = re.compile(r"terms\.[0-9]{8}T[0-9]{6}Z-[0-9]+\.[0-9a-f]{64}\.db")
READY_TIMEOUT_SECONDS = 120.0
STOP_TIMEOUT_SECONDS = 30.0

# The readiness probe `deploy/vps-update.sh` runs inside the container, with the
# same deadline and the same refusal to fall back to `/healthz`: the deployment
# is only healthy when the process can read the database it just promoted.
READY_SNIPPET = (
    "import os, sys, time, urllib.error, urllib.request; "
    "port = os.environ.get('WUWATERM_API_PORT', '8788'); "
    "url = 'http://127.0.0.1:' + port + '/readyz'; "
    "deadline = time.monotonic() + 60.0; last = 'no attempt'\n"
    "while time.monotonic() < deadline:\n"
    "    try:\n"
    "        response = urllib.request.urlopen(url, timeout=5)\n"
    "    except (urllib.error.URLError, OSError) as exc:\n"
    "        last = type(exc).__name__\n"
    "        time.sleep(1.0)\n"
    "        continue\n"
    "    if response.status == 200:\n"
    "        sys.exit(0)\n"
    "    last = 'status ' + str(response.status)\n"
    "    time.sleep(1.0)\n"
    "sys.exit('api readiness never reported ok: ' + last)"
)

# A dictionary the serving container itself can build: the project's own schema,
# the active profile's provenance and a handful of rows. It deliberately does not
# go through `wuwaterm.db.create_database`, which imports the build-only pinyin
# extra the runtime image does not carry - the pinyin columns stay empty, which
# no check here reads.
DICTIONARY_SNIPPET = r"""
import sqlite3
import sys

from wuwaterm.constants import CATEGORY_ORDER, get_source_profile
from wuwaterm.db import SCHEMA_VERSION, connect, initialize
from wuwaterm.normalize import normalize_text

target, marker = sys.argv[1], sys.argv[2]
profile = get_source_profile("arikatsu")
metadata = {
    "schema_version": SCHEMA_VERSION,
    "source_profile": profile.name,
    "source_repo_url": profile.repo_url,
    "source_commit": profile.pinned_commit,
    "source_game_version": profile.expected_game_version,
    "source_resource_version": profile.expected_resource_version,
    "source_changelist": profile.expected_changelist,
    "wutheringdata_commit": profile.pinned_commit,
}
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
rows = []
for index, category in enumerate(categories, start=1):
    zh = "景燃" if category == "resonator" else "演练%s%d" % (marker, index)
    en = "Jingran" if category == "resonator" else "Drill %s %d" % (marker, index)
    rows.append(
        (
            category,
            "drill-%s.json" % marker,
            str(index),
            "%s_%s_%d" % (category, marker, index),
            zh,
            en,
            normalize_text(zh),
            normalize_text(en),
            "",
            "",
            CATEGORY_ORDER.get(category, 999),
        )
    )
connection = connect(target)
try:
    initialize(connection)
    connection.executemany(
        "INSERT INTO metadata(key, value) VALUES (?, ?)", sorted(metadata.items())
    )
    connection.executemany(
        "INSERT INTO terms(category, source_file, source_id, text_key, zh, en, "
        "zh_norm, en_norm, pinyin, pinyin_abbrev, priority) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        rows,
    )
    connection.commit()
    connection.execute("VACUUM")
finally:
    connection.close()
connection = sqlite3.connect(target)
try:
    rows_written, = connection.execute("SELECT COUNT(*) FROM terms").fetchone()
finally:
    connection.close()
if rows_written != len(rows):
    raise SystemExit("dictionary row count mismatch: %d" % rows_written)
"""

_ROWS: list[tuple[str, str, str]] = []
# File descriptors every child inherits: FD 9 is the deployment lock the tools
# verify, and the cutover holds it for its whole run.
_INHERIT: tuple[int, ...] = ()


class DrillError(RuntimeError):
    """The drill could not reach its next state; nothing is guessed."""


def _say(text: str) -> None:
    print(text, flush=True)


def _row(name: str, seconds: float, outcome: str) -> None:
    _ROWS.append((name, f"{seconds:.0f}", outcome))


def _report() -> None:
    """Every row is written by the step that ran, so the table cannot invent one."""
    if not _ROWS:
        return
    lines = ["| step | seconds | outcome |", "| --- | --- | --- |"]
    lines += [f"| {name} | {seconds} | {outcome} |" for name, seconds, outcome in _ROWS]
    table = "\n".join(lines)
    _say(table)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as handle:
            handle.write(table + "\n")


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise DrillError(message)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _run(
    argv: list[str],
    *,
    cwd: Path,
    env: dict[str, str] | None = None,
    stream: bool = False,
    stdin_text: str | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run one child. A non-zero status is a DrillError unless the caller asks."""
    _say("+ " + " ".join(argv))
    options: dict[str, Any] = {
        "cwd": str(cwd),
        "env": dict(os.environ) if env is None else env,
        "text": True,
        "check": False,
        "pass_fds": _INHERIT,
    }
    if stdin_text is not None:
        options["input"] = stdin_text
    if stream:
        result = subprocess.run(argv, **options)
        completed = subprocess.CompletedProcess(argv, result.returncode, "", "")
    else:
        completed = subprocess.run(argv, capture_output=True, **options)
    if completed.returncode != 0:
        detail = (completed.stderr or "").strip() or (completed.stdout or "").strip()
        raise DrillError(
            f"command exited {completed.returncode}: {' '.join(argv)}"
            + (f"\n{detail}" if detail else "")
        )
    return completed


def _git(*args: str, cwd: Path | None = None) -> str:
    completed = _run(["git", *args], cwd=cwd or CHECKOUT)
    return completed.stdout.strip()


def _docker(*args: str, cwd: Path | None = None) -> str:
    return _run(["docker", *args], cwd=cwd or CHECKOUT).stdout.strip()


def _compose(
    state: Path,
    release: Path,
    *args: str,
    env: dict[str, str] | None = None,
    stream: bool = False,
) -> None:
    """The updater's own Compose invocation: the release's file, the shared state."""
    effective = dict(os.environ) if env is None else dict(env)
    effective["WUWATERM_STATE_ROOT"] = str(state)
    _run(
        [
            "docker",
            "compose",
            "-f",
            str(release / "deploy" / "docker-compose.yml"),
            *args,
        ],
        cwd=state,
        env=effective,
        stream=stream,
    )


def _state_env(state: Path) -> dict[str, str]:
    env = dict(os.environ)
    env["WUWATERM_STATE_ROOT"] = str(state)
    return env


def _hold_lock(state: Path) -> None:
    """Hold the deployment lock the tools verify, exactly as the updater does."""
    global _INHERIT
    path = state / LOCK_RELPATH
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        os.dup2(handle, 9)
    finally:
        if handle != 9:
            os.close(handle)
    os.set_inheritable(9, True)
    fcntl.flock(9, fcntl.LOCK_EX | fcntl.LOCK_NB)
    _INHERIT = (9,)


def _lock_is_free(state: Path) -> bool:
    path = state / LOCK_RELPATH
    if not path.is_file():
        return True
    handle = os.open(path, os.O_RDWR)
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    finally:
        os.close(handle)
    return True


def _container_field(template: str, name: str = API_SERVICE) -> str | None:
    """One `docker inspect` field, or None when the daemon proves absence."""
    completed = subprocess.run(
        ["docker", "inspect", "--format", template, name],
        cwd=str(CHECKOUT),
        capture_output=True,
        text=True,
        check=False,
    )
    if completed.returncode != 0:
        if "no such object" in (completed.stderr or "").lower():
            return None
        raise DrillError(f"cannot read {name} state: {completed.stderr.strip()}")
    value = completed.stdout.strip()
    return value or None


def observe_binding(state: Path) -> dict[str, Any]:
    """The serving binding as the host has it, read the way the updater reads it."""
    pointer_path = state / POINTER_NAME
    pointer = None
    if pointer_path.exists():
        pointer = pointer_path.read_text(encoding="ascii").strip()
    running = _container_field("{{.State.Running}}")
    return {
        "pointer": pointer,
        "running": running == "true",
        "image_id": _container_field("{{.Image}}"),
        "ref": _container_field("{{.Config.Image}}"),
    }


def _api_port(state: Path) -> str:
    env_path = state / ".env"
    if not env_path.is_file():
        return DEFAULT_API_PORT
    for line in env_path.read_text(encoding="utf-8").splitlines():
        key, _, value = line.partition("=")
        if key.strip() == "WUWATERM_API_PORT" and value.strip():
            return value.strip()
    return DEFAULT_API_PORT


def _readyz(state: Path) -> tuple[int, str]:
    """Answer the published binding from the host: host networking is the point."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    url = f"http://127.0.0.1:{_api_port(state)}/readyz"
    deadline = time.monotonic() + READY_TIMEOUT_SECONDS
    last = "no attempt"
    while time.monotonic() < deadline:
        try:
            with opener.open(url, timeout=5) as response:
                body = response.read().decode("utf-8", "replace")
                if response.status == 200:
                    return 200, body
                last = f"status {response.status}"
        except (urllib.error.URLError, OSError) as exc:
            last = type(exc).__name__
        time.sleep(1.0)
    raise DrillError(f"{url} never answered 200 ({last})")


def _await_stopped(name: str = API_SERVICE) -> None:
    deadline = time.monotonic() + STOP_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        if _container_field("{{.State.Running}}", name) != "true":
            return
        time.sleep(0.2)
    raise DrillError(f"{name} never stopped")


def _kill_at(window: str) -> None:
    """The interruption itself: a real SIGKILL with nothing in flight.

    Every step before this one returned, so there is no docker call to finish
    and no state this drill could still be writing. The process dies without
    running the EXIT trap, the lock is released by the kernel, and what remains
    on disk is what the killed updater leaves on a real host.
    """
    _say(f"drill: SIGKILL to pid {os.getpid()} in the {window} window")
    sys.stdout.flush()
    sys.stderr.flush()
    os.kill(os.getpid(), signal.SIGKILL)


def _empty_commit(checkout: Path, parent: str, message: str) -> str:
    """A real commit object on the checked-out tree; never pushed, never checked out."""
    tree = _git("rev-parse", f"{parent}^{{tree}}", cwd=checkout)
    env = dict(os.environ)
    for role in ("AUTHOR", "COMMITTER"):
        env[f"GIT_{role}_NAME"] = "wuwaterm drill"
        env[f"GIT_{role}_EMAIL"] = "drill@example.invalid"
    completed = _run(
        ["git", "commit-tree", tree, "-p", parent, "-m", message],
        cwd=checkout,
        env=env,
    )
    commit = completed.stdout.strip()
    _require(len(commit) == 40, f"the drill commit is not a full SHA: {commit!r}")
    return commit


def build_layout(root: Path) -> dict[str, Any]:
    """Everything a host has before the first deployment, and no deployment yet."""
    if root.exists() and any(root.iterdir()):
        raise DrillError(f"{root} must be absent or empty")
    dirty = _git("status", "--porcelain", "--untracked-files=all")
    _require(
        not dirty,
        "the drill clones its release from a clean checkout and this one has"
        f" modifications:\n{dirty}",
    )
    head = _git("rev-parse", "HEAD")
    commits = [
        head,
        _empty_commit(CHECKOUT, head, "drill: target binding one"),
        _empty_commit(CHECKOUT, head, "drill: target binding two"),
    ]
    state = root / "state"
    work = root / "work"
    for directory in (
        state / "data" / "candidates",
        state / "data" / "deployment-backups",
        state / ".deployments",
    ):
        directory.mkdir(parents=True, exist_ok=True)
    (state / "state-api").mkdir(mode=0o700, exist_ok=True)
    env_path = state / ".env"
    shutil.copyfile(CHECKOUT / "deploy" / "env.example", env_path)
    env_path.chmod(0o600)
    release = _clone_release(state, commits[0])
    (state / "current").symlink_to(f"releases/{RELEASE_NAME}")
    payload: dict[str, Any] = {
        "root": str(root),
        "state": str(state),
        "work": str(work),
        "release": str(release),
        "commits": commits,
        "images": {},
        "dictionaries": {},
    }
    _write_json(work / STATE_FILE, payload)
    _say(f"layout: {state} with release {release} at {commits[0]}")
    return payload


def _clone_release(state: Path, commit: str) -> Path:
    """The release the journal is written by: an independent clone at the commit."""
    releases = state / "releases"
    releases.mkdir(parents=True, exist_ok=True)
    release = releases / RELEASE_NAME
    _require(not release.exists(), f"{release} already exists")
    _git("clone", "--quiet", "--no-checkout", "--no-hardlinks", str(CHECKOUT), str(release), cwd=state)
    origin = ""
    try:
        origin = _git("remote", "get-url", "origin")
    except DrillError:
        origin = ""
    if origin:
        _git("remote", "set-url", "origin", origin, cwd=release)
    _git("checkout", "--quiet", "--detach", commit, cwd=release)
    _require(_git("rev-parse", "HEAD", cwd=release) == commit, "release checkout did not land on the commit")
    (release / RELEASE_MARKER).write_text(commit + "\n", encoding="ascii")
    exclude = release / ".git" / "info" / "exclude"
    exclude.parent.mkdir(parents=True, exist_ok=True)
    with exclude.open("a", encoding="utf-8") as handle:
        handle.write(f"/{RELEASE_MARKER}\n")
    dirty = _git("status", "--porcelain", "--untracked-files=all", cwd=release)
    _require(not dirty, f"the release checkout is not clean:\n{dirty}")
    return release


def build_images(commits: list[str]) -> dict[str, dict[str, str]]:
    """One real build, plus one label-only image per target commit."""
    primary = commits[0]
    primary_ref = f"{API_IMAGE_PREFIX}{primary}"
    _run(
        [
            "docker", "build",
            "--file", str(CHECKOUT / "deploy" / "Dockerfile"),
            "--target", "runtime",
            "--build-arg", f"SOURCE_COMMIT={primary}",
            "--tag", primary_ref,
            str(CHECKOUT),
        ],
        cwd=CHECKOUT,
        stream=True,
    )
    for commit in commits[1:]:
        _run(
            ["docker", "build", "--tag", f"{API_IMAGE_PREFIX}{commit}", "-"],
            cwd=CHECKOUT,
            stream=True,
            stdin_text=f"FROM {primary_ref}\nLABEL org.opencontainers.image.revision={commit}\n",
        )
    label = '{{index .Config.Labels "org.opencontainers.image.revision"}}'
    images: dict[str, dict[str, str]] = {}
    for commit in commits:
        reference = f"{API_IMAGE_PREFIX}{commit}"
        image_id = _docker("image", "inspect", "--format", "{{.Id}}", reference)
        # The updater reads the digest the same way: a locally built image has no
        # RepoDigests, so the immutable id stands in for one.
        digest = _docker(
            "image",
            "inspect",
            "--format",
            "{{if .RepoDigests}}{{index .RepoDigests 0}}{{else}}{{.Id}}{{end}}",
            reference,
        )
        revision = _docker("image", "inspect", "--format", label, reference)
        _require(revision == commit, f"{reference} carries revision {revision!r}, not {commit}")
        images[commit] = {"id": image_id, "digest": digest}
    _require(
        len({value["id"] for value in images.values()}) == len(images),
        "the drill needs distinct image ids per commit",
    )
    return images


def build_dictionaries(layout: dict[str, Any]) -> dict[str, Path]:
    """One dictionary per deployment the drill runs, built by the serving image itself."""
    work = Path(layout["work"]) / "dictionaries"
    work.mkdir(parents=True, exist_ok=True)
    image = f"{API_IMAGE_PREFIX}{layout['commits'][0]}"
    produced: dict[str, Path] = {}
    for marker in ("old", "second", "third"):
        target = work / f"terms-{marker}.db"
        _run(
            [
                "docker", "run", "--rm",
                "--entrypoint", "python",
                "--volume", f"{work}:/out",
                image, "-c", DICTIONARY_SNIPPET, f"/out/{target.name}", marker,
            ],
            cwd=CHECKOUT,
        )
        _require(target.is_file(), f"the dictionary image produced no {target}")
        produced[marker] = target
    _require(
        len({_sha256(path) for path in produced.values()}) == len(produced),
        "the dictionaries must differ from each other, or the record cannot tell them apart",
    )
    return produced


def _load_layout(root: Path) -> dict[str, Any]:
    path = root / "work" / STATE_FILE
    _require(path.is_file(), f"{path} is missing; run the setup step first")
    return json.loads(path.read_text(encoding="utf-8"))


def _save_layout(layout: dict[str, Any]) -> None:
    _write_json(Path(layout["work"]) / STATE_FILE, layout)


def _plan_path(layout: dict[str, Any], transaction_id: str) -> Path:
    return Path(layout["work"]) / f"plan-{transaction_id}.json"


def _transaction_id() -> str:
    # The production shape: `<UTC stamp>-<pid>`; the journal's own regex.
    return time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()) + "-" + str(os.getpid())


def _copy_database(source: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, destination)
    destination.chmod(0o644)


def _unexpected_state(state: Path) -> list[str]:
    """Entries a completed recovery must not leave behind, directory by directory.

    A killed writer leaves a journal, a candidate database or a staging temp
    behind, and none of those survive a recovery that closed its record. The
    allow-list is explicit so a new deployment file shows up here as a failure
    of the drill instead of appearing silently in production.
    """
    rules: tuple[tuple[Path, Any], ...] = (
        (
            state,
            lambda name: name
            in {".env", ".deployments", ".deploy_commit", "current", "data", "releases", "state-api"},
        ),
        (state / "data", lambda name: name in {"candidates", "deployment-backups", "terms.db"}),
        (state / "data" / "candidates", lambda name: False),
        (
            state / ".deployments",
            lambda name: name == ".deployment.lock" or MANIFEST_NAME_RE.fullmatch(name) is not None,
        ),
        (
            state / "data" / "deployment-backups",
            lambda name: PREIMAGE_NAME_RE.fullmatch(name) is not None,
        ),
    )
    return [
        str(entry.relative_to(state))
        for directory, allowed in rules
        for entry in sorted(directory.iterdir())
        if not allowed(entry.name)
    ]


def _start_cutover(layout: dict[str, Any], plan: dict[str, Any]) -> subprocess.CompletedProcess[str]:
    path = _plan_path(layout, plan["transaction_id"])
    _write_json(path, plan)
    _say("+ " + " ".join(["cutover", str(path)]))
    return subprocess.run(
        [sys.executable, str(CHECKOUT / "scripts" / "drill_full_update_recovery.py"), "cutover", "--plan", str(path)],
        cwd=str(Path(layout["state"])),
        text=True,
        check=False,
    )


def cmd_setup(args: argparse.Namespace) -> None:
    root = Path(args.root).expanduser().resolve()
    started = time.monotonic()
    _docker("info", "--format", "{{.ServerVersion}}")
    layout = build_layout(root)
    _row("release layout, .env and the release clone", time.monotonic() - started, "ok")

    started = time.monotonic()
    layout["images"] = build_images(layout["commits"])
    _save_layout(layout)
    _row("build the runtime and target images", time.monotonic() - started, "ok")

    started = time.monotonic()
    layout["dictionaries"] = {
        marker: str(path) for marker, path in build_dictionaries(layout).items()
    }
    _save_layout(layout)
    _row("build the minimal dictionaries", time.monotonic() - started, "ok")

    # The first deployment, complete, through the real tools. It gives every
    # later scenario a previous binding that was actually published.
    started = time.monotonic()
    state = Path(layout["state"])
    first = _transaction_id()
    candidate_rel = f"data/candidates/terms.{first}.db"
    _copy_database(Path(layout["dictionaries"]["old"]), state / candidate_rel)
    plan = {
        "state": layout["state"],
        "release": layout["release"],
        "transaction_id": first,
        "target_commit": layout["commits"][0],
        "candidate": candidate_rel,
        "backup": "none",
        "old_db_sha256": None,
        "image": layout["images"][layout["commits"][0]],
        "kill_at": None,
    }
    completed = _start_cutover(layout, plan)
    _require(
        completed.returncode == 0,
        f"the first deployment through the real tools exited {completed.returncode}",
    )
    _assert_serving(state, layout["commits"][0], layout["images"][layout["commits"][0]]["id"])
    _row("first deployment through the real tools", time.monotonic() - started, "ok")
    _say(f"initial binding: {layout['commits'][0]} serving")
    _report()


def _assert_serving(state: Path, commit: str, image_id: str) -> None:
    observed = observe_binding(state)
    _require(observed["pointer"] == commit, f"the pointer is {observed['pointer']!r}, not {commit}")
    _require(observed["running"], "the api container is not running")
    _require(observed["image_id"] == image_id, f"the api container serves {observed['image_id']}, not {image_id}")
    _require(not (state / JOURNAL_RELPATH).exists(), "a full-transaction journal is still open")
    status, body = _readyz(state)
    _require(status == 200, f"/readyz answered {status}")
    _require('"ready"' in body, f"/readyz body does not report ready: {body}")


def _prepare_argv(
    plan: dict[str, Any],
    observed: dict[str, Any],
    *,
    rollback_ref: str,
    target_ref: str,
) -> list[str]:
    """`prepare`'s arguments, taken from the binding this host really has."""
    flags = (
        ("--transaction-id", plan["transaction_id"]),
        ("--source-commit", plan["target_commit"]),
        ("--old-pointer-present", "1" if observed["pointer"] else "0"),
        ("--old-pointer", observed["pointer"] or ""),
        ("--db-backup", plan["backup"]),
        ("--old-db-sha", plan["old_db_sha256"] or "none"),
        ("--candidate-path", plan["candidate"]),
        ("--old-api-image-id", observed["image_id"] or "none"),
        ("--old-api-ref", observed["ref"] or "none"),
        ("--old-api-running", "true" if observed["running"] else "false"),
        ("--rollback-api-image-ref", rollback_ref),
        ("--target-image-ref", target_ref),
        ("--target-image-id", plan["image"]["id"]),
        ("--target-image-digest", plan["image"]["digest"]),
        ("--target-image-revision", plan["target_commit"]),
    )
    return [value for flag in flags for value in flag]


def cmd_cutover(args: argparse.Namespace) -> None:
    """One full-update cutover, driven step for step, that may be killed mid-way."""
    plan = json.loads(Path(args.plan).read_text(encoding="utf-8"))
    state = Path(plan["state"])
    release = Path(plan["release"])
    transaction_id = plan["transaction_id"]
    target = plan["target_commit"]
    target_ref = f"{API_IMAGE_PREFIX}{target}"
    rollback_ref = f"{ROLLBACK_IMAGE_PREFIX}{transaction_id}"
    tool = str(release / "scripts" / "full_update.py")
    manifest_tool = str(release / "scripts" / "deployment_manifest.py")
    env = _state_env(state)
    env["WUWATERM_RUNTIME_IMAGE"] = target_ref
    env["SOURCE_COMMIT"] = target

    _hold_lock(state)
    observed = observe_binding(state)
    _say(f"cutover {transaction_id}: previous binding {json.dumps(observed, sort_keys=True)}")
    if observed["image_id"]:
        _docker("image", "tag", observed["image_id"], rollback_ref)

    def full_update(*args: str) -> None:
        _run([sys.executable, tool, *args], cwd=state, env=env)

    def manifest(*args: str) -> None:
        _run([sys.executable, manifest_tool, *args], cwd=state, env=env)

    # From here on this is the block of `deploy/vps-update.sh` between `prepare`
    # and `confirm`, one call per step, in the same order.
    full_update(
        "prepare", *_prepare_argv(plan, observed, rollback_ref=rollback_ref, target_ref=target_ref)
    )
    _compose(state, release, "stop", API_SERVICE, env=env)
    manifest("durable-replace", "--source", plan["candidate"], "--destination", "data/terms.db")
    if plan["kill_at"] == "promoted":
        _kill_at("promoted")
    full_update("phase", "promoted")

    _compose(state, release, "up", "-d", "--no-build", "--force-recreate", API_SERVICE, env=env)
    full_update("phase", "started")
    _compose(state, release, "exec", "-T", API_SERVICE, "python", "-c", READY_SNIPPET, env=env)

    new_manifest = f".deployments/{target}.json"
    manifest(
        "create", "--path", new_manifest,
        "--source-commit", target,
        "--image-ref", target_ref,
        "--image-id", plan["image"]["id"],
        "--image-digest", plan["image"]["digest"],
        "--image-revision", target,
        "--db", "data/terms.db",
        "--backup-path", plan["backup"],
        "--deployment-utc", time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    )
    manifest(
        "verify", "--path", new_manifest,
        "--source-commit", target,
        "--image-id", plan["image"]["id"],
        "--image-digest", plan["image"]["digest"],
        "--db", "data/terms.db",
    )
    full_update("phase", "published")
    manifest("publish-pointer", "--path", POINTER_NAME, "--source-commit", target)
    manifest("verify-pointer", "--path", POINTER_NAME, "--source-commit", target)
    full_update("phase", "committed")
    if plan["kill_at"] == "published":
        _kill_at("published")
    full_update("confirm")
    _say(f"cutover {transaction_id}: confirmed on {target}")


def cmd_scenario(args: argparse.Namespace) -> None:
    root = Path(args.root).expanduser().resolve()
    layout = _load_layout(root)
    state = Path(layout["state"])
    commit_index = 1 if args.kill_at == "published" else 2
    source = "second" if args.kill_at == "published" else "third"
    target = layout["commits"][commit_index]
    started = time.monotonic()
    _assert_serving(state, layout["commits"][0], layout["images"][layout["commits"][0]]["id"])
    live = state / "data" / "terms.db"
    old_sha = _sha256(live)
    transaction_id = _transaction_id()
    candidate_rel = f"data/candidates/terms.{transaction_id}.db"
    _copy_database(Path(layout["dictionaries"][source]), state / candidate_rel)
    new_sha = _sha256(state / candidate_rel)
    backup_rel = f"data/deployment-backups/terms.{transaction_id}.{old_sha}.db"
    _copy_database(live, state / backup_rel)
    _require(_sha256(state / backup_rel) == old_sha, "the recorded preimage copy does not match the live database")
    plan = {
        "state": layout["state"],
        "release": layout["release"],
        "transaction_id": transaction_id,
        "target_commit": target,
        "candidate": candidate_rel,
        "backup": backup_rel,
        "old_db_sha256": old_sha,
        "image": layout["images"][target],
        "kill_at": args.kill_at,
    }
    _row("stage the preimage and the candidate", time.monotonic() - started, "ok")

    started = time.monotonic()
    completed = _start_cutover(layout, plan)
    _require(
        completed.returncode == -signal.SIGKILL,
        f"the cutover was expected to die by SIGKILL, it exited {completed.returncode}",
    )
    journal = json.loads((state / JOURNAL_RELPATH).read_text(encoding="utf-8"))
    expected_phase = "committed" if args.kill_at == "published" else "armed"
    _require(journal["phase"] == expected_phase, f"the record stands at {journal['phase']!r}, not {expected_phase}")
    _require(journal["transaction_id"] == transaction_id, "the record is not this run's")
    observed = observe_binding(state)
    # The two windows differ in exactly one recorded fact: the published one
    # moved the pointer before it died, the promotion one never got there.
    expected_pointer = target if args.kill_at == "published" else layout["commits"][0]
    _require(
        observed["pointer"] == expected_pointer,
        f"the pointer is {observed['pointer']!r}, not {expected_pointer}",
    )
    _require(_sha256(live) == new_sha, "the promoted database is not the candidate's")
    _row(f"cutover killed by SIGKILL ({args.kill_at} window)", time.monotonic() - started, "ok")

    started = time.monotonic()
    if args.kill_at == "published":
        # The published target never came up and stays down: the daemon's restart
        # policy is disarmed first so the interruption is the state recovery must
        # act on rather than one the daemon repairs on its own.
        _docker("update", "--restart=no", API_SERVICE)
        _docker("kill", API_SERVICE)
        _await_stopped()
        observed = observe_binding(state)
        _require(not observed["running"], "the target surface is still running")
        _require(observed["image_id"] == layout["images"][target]["id"], "the stopped surface is not the target image")
    else:
        _require(not observed["running"], "the promotion window leaves the surface stopped")
    _require(_lock_is_free(state), "the killed updater left the deployment lock held")
    _row("confirm the interrupted state on the host", time.monotonic() - started, "ok")

    # The documented operator command, from the release that wrote the record.
    started = time.monotonic()
    recovery = _run(
        ["sh", str(Path(layout["release"]) / "deploy" / "vps-update.sh"), "--recover-full"],
        cwd=state,
        env=dict(os.environ),
    )
    _say(recovery.stdout.strip())
    _say(recovery.stderr.strip())
    expected_outcome = (
        "restoring the recorded previous binding"
        if args.kill_at == "published"
        else "rolled back to the previous binding"
    )
    _require(
        expected_outcome in recovery.stderr,
        f"recovery did not report {expected_outcome!r}",
    )
    _require(
        "release: recovery restored" in recovery.stdout,
        "the release settlement did not settle the link on the restored binding",
    )
    _row("recover with --recover-full", time.monotonic() - started, "ok")

    started = time.monotonic()
    previous = layout["commits"][0]
    previous_image = layout["images"][previous]["id"]
    _assert_serving(state, previous, previous_image)
    _require(_sha256(live) == old_sha, "the live database is not the recorded preimage")
    rollback_ref = f"{ROLLBACK_IMAGE_PREFIX}{transaction_id}"
    _require(
        observe_binding(state)["ref"] == rollback_ref,
        "the api container was not restarted from the recorded rollback reference",
    )
    leftovers = _unexpected_state(state)
    _require(not leftovers, f"recovery left state behind: {leftovers}")
    # No name filter here: the daemon renders container names its own way, and
    # this assertion is about what recovery left behind, not about filter
    # semantics. Every container that belongs to this drill is named after the
    # service it runs.
    names = _docker("ps", "--all", "--format", "{{.Names}}").split()
    ours = [name for name in names if name.startswith("wuwaterm-")]
    _require(ours == [API_SERVICE], f"containers left behind: {ours}")
    _require((state / backup_rel).is_file(), "the recorded preimage was consumed")
    _row("assert the recovered binding", time.monotonic() - started, "ok")
    _say(f"recovered: {previous} serving from {rollback_ref} after the {args.kill_at} window")
    _report()


def cmd_cleanup(args: argparse.Namespace) -> None:
    root = Path(args.root).expanduser().resolve()
    state = root / "state"
    release = state / "releases" / RELEASE_NAME
    if (release / "deploy" / "docker-compose.yml").is_file():
        try:
            _compose(state, release, "down", "--remove-orphans", stream=True)
        except DrillError as exc:
            _say(f"warning: compose down failed, removing the container directly ({exc})")
    for name in (API_SERVICE,):
        subprocess.run(
            ["docker", "rm", "--force", name],
            cwd=str(CHECKOUT),
            capture_output=True,
            check=False,
        )
    shutil.rmtree(root, ignore_errors=True)
    _say(f"cleanup: removed {root}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    commands = parser.add_subparsers(dest="command", required=True)
    setup = commands.add_parser("setup", help="build the layout, images and the first binding")
    setup.add_argument("--root", required=True, type=Path)
    cutover = commands.add_parser("cutover", help="one full-update cutover; internal, run through scenario")
    cutover.add_argument("--plan", required=True, type=Path)
    scenario = commands.add_parser(
        "scenario", help="interrupt a cutover with SIGKILL, then recover it with --recover-full"
    )
    scenario.add_argument("--root", required=True, type=Path)
    scenario.add_argument("--kill-at", required=True, choices=("published", "promoted"))
    cleanup = commands.add_parser("cleanup", help="remove the containers and the drill root")
    cleanup.add_argument("--root", required=True, type=Path)
    args = parser.parse_args(argv)
    handlers = {
        "setup": cmd_setup,
        "cutover": cmd_cutover,
        "scenario": cmd_scenario,
        "cleanup": cmd_cleanup,
    }
    try:
        handlers[args.command](args)
    except DrillError as exc:
        print(f"drill failed: {exc}", file=sys.stderr, flush=True)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
