#!/usr/bin/env python3
"""Shared, read-only admission for current deployment entrypoints.

The lock is the deployment root's inherited FD 9, not a newly opened file.
Historical source capsules contain their own original tools and do not use this
module.
"""
from __future__ import annotations

import argparse
import fcntl
import importlib
import os
from pathlib import Path
import re
import stat
import sys
from types import ModuleType

CODE_ROOT = Path(__file__).resolve().parents[1]
LEGACY_RUNTIME = ".runtime-transaction.json"
LEGACY_FULL = ".full-transaction.json"
COMPONENT_RUNTIME = ".component-runtime-transaction.json"
COMPONENT_FULL = ".component-full-transaction.json"
BUILD_ATTEMPTS = "component-build-attempts"
WHEEL_BUILD_ATTEMPTS = "component-wheel-build-attempts"
BUILD_STAGING = "component-build-staging"
WHEEL_BUILD_STAGING = "component-wheel-build-staging"
ADOPT_PROBES = "component-adopt-probes"
ADOPT_PROBE_STAGING = "component-adopt-probe-staging"
ARTIFACTS = "artifacts"

# Explicit manifest of deployment tools loaded dynamically via ``_tool_module``
# and ``_tool_modules``. Verified against AST call sites, ``scripts/``, and
# higher-layer boundaries by ``scripts/check_architecture_boundaries.py``.
DECLARED_DYNAMIC_TOOL_DEPS = frozenset({
    "component_artifact",
})


class AdmissionError(RuntimeError):
    """The deployment state cannot safely admit this operation."""


def _tool_modules(*names: str, message: str, root: Path = CODE_ROOT) -> tuple[ModuleType, ...]:
    """Import deployment tools from exactly ``root/scripts`` and prove it.

    Every tool called from this module has to come from the verified
    checkout's own ``scripts`` directory. A module already bound in
    ``sys.modules`` keeps its original object whatever ``sys.path`` says
    afterwards, so the loaded file is compared with the expected one instead of
    being assumed. One contract for every call site is also what keeps the
    reverse edges of this read-only layer countable: each one is a named tool
    with a proved source, not an ad-hoc import with a local guard.
    """
    directory = root / "scripts"
    entry = str(directory)
    if entry not in sys.path:
        sys.path.insert(0, entry)
    imported: list[ModuleType] = []
    for name in names:
        if name not in DECLARED_DYNAMIC_TOOL_DEPS:
            raise AdmissionError(message)
        module = importlib.import_module(name)
        actual = getattr(module, "__file__", None)
        if type(actual) is not str or Path(actual).resolve() != directory / (name + ".py"):
            raise AdmissionError(message)
        imported.append(module)
    return tuple(imported)


def _tool_module(name: str, *, message: str, root: Path = CODE_ROOT) -> ModuleType:
    """Import one deployment tool; see ``_tool_modules`` for the contract."""
    return _tool_modules(name, message=message, root=root)[0]


def state_root(code_root: Path) -> Path:
    """The directory that holds a checkout's mutable deployment state.

    A release checkout `<base>/releases/rN` keeps data/, state/, state-api/,
    .env, .deployments/ and .deploy_commit in `<base>`, so that state outlives
    every release. Any other checkout is its own root.
    """
    if code_root.parent.name == "releases" and re.fullmatch(r"r[1-9][0-9]*", code_root.name):
        return code_root.parent.parent
    return code_root


def _check_artifact_attempts(root: Path) -> None:
    """Refuse mutator entry while a completed-artifact acquisition is unresolved.

    Registered and cancelled attempts are terminal. Lock order is FD9 then
    the short artifact-record lock; no Docker call is made under either.
    """
    store = _deployments(root, required=False) / ARTIFACTS
    if not _present(store / "attempts"):
        return
    try:
        artifact = _tool_module("component_artifact",
                                message="artifact admission imported a foreign source module")
        with artifact.artifact_lock(root) as locked:
            pending = sorted(attempt for attempt in os.listdir(locked / "attempts")
                             if artifact.read_attempt_state(locked, attempt)["state"] not in ("registered", "cancelled"))
    except AdmissionError:
        raise
    except Exception as exc:
        raise AdmissionError("completed-artifact attempt records are unknown") from exc
    if pending:
        raise AdmissionError("completed-artifact acquisition requires recover or cancel: " + ", ".join(pending))


def _physical_root(root: Path) -> Path:
    root = Path(root)
    try:
        if not root.is_absolute() or root.resolve(strict=True) != root or not root.is_dir():
            raise AdmissionError("deployment root is not a physical directory")
    except OSError as exc:
        raise AdmissionError("deployment root is unavailable") from exc
    return root


def _present(path: Path) -> bool:
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise AdmissionError("deployment metadata cannot be inspected") from exc
    return True


def _deployments(root: Path, *, required: bool) -> Path:
    directory = root / ".deployments"
    try:
        info = directory.lstat()
    except FileNotFoundError:
        if required:
            raise AdmissionError("deployment metadata directory is missing") from None
    except OSError as exc:
        raise AdmissionError("deployment metadata directory cannot be inspected") from exc
    else:
        if not stat.S_ISDIR(info.st_mode):
            raise AdmissionError("deployment metadata directory is not a directory")
    return directory


def require_lock(root: Path) -> None:
    """Verify the root-bound regular lock inode and acquire its inherited OFD."""
    root = _physical_root(root)
    path = _deployments(root, required=True) / ".deployment.lock"
    try:
        actual = os.fstat(9)
        expected = path.stat(follow_symlinks=False)
        if (not stat.S_ISREG(actual.st_mode) or not stat.S_ISREG(expected.st_mode)
                or (actual.st_dev, actual.st_ino) != (expected.st_dev, expected.st_ino)
                or os.readlink("/proc/self/fd/9") != str(path)):
            raise AdmissionError("deployment lock FD9 does not match the root")
        fcntl.flock(9, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        raise AdmissionError("deployment lock FD9 is unavailable") from exc


def _no_new_markers(root: Path) -> None:
    root = _physical_root(root)
    directory = _deployments(root, required=False)
    if any(_present(path) for path in (
        root / ".deploy_current", directory / COMPONENT_RUNTIME, directory / COMPONENT_FULL,
    )):
        raise AdmissionError(
            "retired component deployment metadata is present; "
            "clean up or recover legacy state before running deployment"
        )


def _require_empty_regular_dir(path: Path, *, label: str, non_empty_message: str) -> None:
    if not _present(path):
        return
    try:
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
        fd = os.open(path, flags)
        try:
            before = os.fstat(fd)
            named = path.stat(follow_symlinks=False)
            if (not stat.S_ISDIR(before.st_mode) or not stat.S_ISDIR(named.st_mode)
                    or (before.st_dev, before.st_ino) != (named.st_dev, named.st_ino)):
                raise AdmissionError(f"{label} directory identity differs")
            if os.listdir(fd):
                raise AdmissionError(non_empty_message)
            after = path.stat(follow_symlinks=False)
            if (after.st_dev, after.st_ino) != (before.st_dev, before.st_ino):
                raise AdmissionError(f"{label} directory changed during admission")
        finally:
            os.close(fd)
    except AdmissionError:
        raise
    except OSError as exc:
        raise AdmissionError(f"{label} directory cannot be inspected") from exc


def _attempts_clear(root: Path) -> None:
    """Fail closed if leftover retired component staging/attempt directories are non-empty or unsafe."""
    deployments = _deployments(root, required=False)
    _require_empty_regular_dir(
        deployments / ADOPT_PROBE_STAGING,
        label="probe staging",
        non_empty_message="probe staging metadata is unknown",
    )
    for name in (BUILD_STAGING, WHEEL_BUILD_STAGING):
        _require_empty_regular_dir(
            deployments / name,
            label="builder staging",
            non_empty_message="unreconciled builder staging record requires recovery",
        )
    for name in (BUILD_ATTEMPTS, WHEEL_BUILD_ATTEMPTS, ADOPT_PROBES):
        _require_empty_regular_dir(
            deployments / name,
            label="build attempt",
            non_empty_message="retired component build or adoption probe metadata requires cleanup",
        )


def legacy_metadata_absent(root: Path) -> None:
    """Inspect deployment root for retired component markers or unresolved artifact attempts."""
    _no_new_markers(root)
    _attempts_clear(root)
    _check_artifact_attempts(root)


def admit_legacy(root: Path) -> None:
    """Admit a legacy parent or its helper under their same held lock."""
    require_lock(root)
    legacy_metadata_absent(root)


def require_root_paths(root: Path, *paths: Path) -> None:
    """Reject CLI write paths outside the physical root or through symlinks."""
    root = _physical_root(root)
    for path in paths:
        target = Path(path)
        if not target.is_absolute():
            target = Path.cwd() / target
        if target == root or not target.is_relative_to(root):
            raise AdmissionError("write path is outside the deployment root")
        current = root
        for part in target.relative_to(root).parts:
            current /= part
            try:
                info = current.lstat()
            except FileNotFoundError:
                continue
            except OSError as exc:
                raise AdmissionError("write path cannot be inspected") from exc
            if stat.S_ISLNK(info.st_mode):
                raise AdmissionError("write path contains a symlink")
        resolved = target.resolve(strict=False)
        if resolved == root or not resolved.is_relative_to(root):
            raise AdmissionError("write path is outside the deployment root")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("legacy", "legacy-precheck"))
    args = parser.parse_args()
    try:
        if args.operation == "legacy":
            admit_legacy(state_root(CODE_ROOT))
        else:
            legacy_metadata_absent(state_root(CODE_ROOT))
    except AdmissionError as exc:
        print(f"deployment admission refused: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
