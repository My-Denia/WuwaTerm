#!/usr/bin/env python3
"""Route a pull request's changed paths to the CI jobs they need.

``workflow_dispatch`` and any push that reaches outside the Web workspace keep
the full job set: they are what the release receipt binds, and
``scripts/verify_ci_source.py`` requires every selected job there. Pull
requests and Web-only pushes are routed, and the routing is deliberately
fail-wide:

* a path this table does not recognise selects every job;
* the public API surface (``src/wuwaterm_api``, ``docs/api/openapi.json``) and
  the shared protocol modules select all three consumer contracts, not only
  the pin that changed;
* a consumer pin selects its own contract plus the product-metadata gate, so a
  pin that drifts from ``contracts/products.json`` or
  ``contracts/ci-source-epochs.json`` is caught on the pull request;
* a path in the Web workspace (``web/``) selects no Core job because the Web
  workflow (``.github/workflows/web.yml``) runs Web build, checks, self-host,
  browser and contract suites itself, except Web documentation (Markdown
  outside ``web/contracts/``, ``web/LICENSE``, ``web/licenses/``), which keeps
  Core's cheap docs gate because the Web workflow skips docs-only changes; a
  push to the default branch keeps the full set unless every changed path is
  one of those Web paths, because a Core change is what the release receipt
  binds;
* an empty path list selects every job.

The table lives here, in one place, and ``tests/test_ci_change_routing.py``
pins each class. Adding a class is a deliberate act: the fallback is the full
set, never a guess.

Usage::

    git diff --no-renames --name-only BASE HEAD | python scripts/ci_change_routing.py
    python scripts/ci_change_routing.py --full
"""

from __future__ import annotations

import argparse
import json
import sys

# Every flag the workflow reads back as a route output.
JOB_FLAGS = (
    "native",
    "test",
    "lock",
    "web",
    "windows",
    "telegram",
    "package",
    "deploy",
    "docs",
    "metadata",
)

# Documentation that needs no code check. docs/api/openapi.json is the API
# contract and docs/products.md is product metadata, so both are excluded.
DOCS_FILES = frozenset(("README.md", "README.zh-CN.md", "CHANGELOG.md", "CONTRIBUTING.md", "AGENTS.md"))
DOCS_EXCEPTIONS = frozenset(("docs/api/openapi.json", "docs/products.md"))
METADATA_FILES = frozenset(("contracts/products.json", "docs/products.md"))
CONTRACT_PINS = {
    "contracts/web-ref.txt": "web",
    "contracts/windows-ref.txt": "windows",
    "contracts/telegram-ref.txt": "telegram",
}
WEB_PREFIX = "web/"
# Web CI files that live at the repository root after the merge. The Web
# workflow classifies them itself (web-classify-ci-changes.mjs), so a change to
# one of them selects no Core job on a pull request or a Web-only push.
WEB_ROOT_FILES = frozenset((
    ".github/actions/setup-node-env/action.yml",
    ".github/scripts/install-playwright-chromium.sh",
    ".github/scripts/web-browser-shards.mjs",
    ".github/scripts/web-classify-ci-changes.mjs",
    ".github/workflows/web.yml",
    ".github/workflows/web-dependency-audit.yml",
    ".github/workflows/web-release.yml",
))
# Web files that are documentation: the Web workflow runs no job for them and
# Core keeps only its cheap docs gate instead of the Web contract.
WEB_DOCS_FILES = frozenset(("web/LICENSE",))
WEB_DOCS_PREFIXES = ("web/licenses/",)
# Web contract data (pins, fixtures, specification) is not documentation.
WEB_CONTRACT_PREFIX = "web/contracts/"
CONTRACT_TESTS = {
    "tests/test_meta_site_contract.py": "web",
    "tests/test_windows_contract.py": "windows",
    "tests/test_telegram_contract.py": "telegram",
}
PACKAGING_FILES = frozenset(("uv.lock",))
PACKAGE_ONLY_FILES = frozenset(("MANIFEST.in",))
DEPLOY_SCRIPTS = frozenset((
    "scripts/full_update.py",
    "scripts/promote_release_images.sh",
    "scripts/runtime_update.py",
))
# src/wuwaterm modules that no consumer contract exercises: the build entry
# points and the CLI. Everything else in that package is treated as a shared
# protocol surface, because wuwaterm_api and the contracts import it directly
# or transitively, and some modules read data files (cjk_words.txt,
# curated_aliases.json, name_boundary.json) at runtime.
INTERNAL_CORE_MODULES = frozenset((
    "builder.py",
    "cli.py",
    "knowledge_builder.py",
))
CORE = frozenset(("test", "lock"))
ALL_CONTRACTS = frozenset(("web", "windows", "telegram"))
# Job flags whose job downloads the single native wheel; selecting any of them
# selects the wheel producer too.
NATIVE_CONSUMERS = frozenset(("test", "lock", "web", "windows", "telegram", "package", "deploy"))


def _full() -> dict[str, object]:
    return {
        "mode": "full",
        **{flag: flag not in ("docs", "metadata") for flag in JOB_FLAGS},
    }


def _classify(path: str) -> tuple[str, frozenset[str]]:
    """Return ``(kind, jobs)`` for one path.

    ``kind`` is ``docs``, ``metadata``, ``jobs`` or ``full``; only ``jobs``
    carries job flags.
    """
    if path in DOCS_EXCEPTIONS:
        if path == "docs/api/openapi.json":
            return "jobs", CORE | ALL_CONTRACTS
        return "metadata", frozenset()
    if path in DOCS_FILES or path.startswith("docs/"):
        return "docs", frozenset()
    if path in METADATA_FILES:
        return "metadata", frozenset()
    if path in WEB_ROOT_FILES:
        # The Web workflow owns these files; it runs every Web job for them.
        # Selecting no Core job keeps a Web CI edit out of the Core suite.
        return "jobs", frozenset()
    if path.startswith(WEB_PREFIX):
        # The merged Web workspace. Its own workflow (`web.yml`) runs build,
        # checks, self-host, browser and contract validation (against pinned
        # Core and Windows). Only Web documentation still needs Core's cheap
        # docs/hygiene gate; all other Web-only changes select no Core job,
        # avoiding a redundant native wheel build and double Web contract run.
        # Any change outside web/ (Core, contracts/, pins) still triggers Core
        # CI's `web-contract` for both pinned and same-commit Web.
        if path.startswith(WEB_CONTRACT_PREFIX):
            return "jobs", frozenset()
        if (
            path.endswith(".md")
            or path in WEB_DOCS_FILES
            or path.startswith(WEB_DOCS_PREFIXES)
        ):
            return "docs", frozenset()
        return "jobs", frozenset()
    if path in CONTRACT_PINS:
        return "jobs", frozenset((CONTRACT_PINS[path], "metadata"))
    if path in CONTRACT_TESTS:
        return "jobs", CORE | {CONTRACT_TESTS[path]}
    if path == "tests/test_runtime_dual_db_docker.py":
        return "jobs", CORE | {"deploy"}
    if path == "contracts/ci-source-epochs.json":
        # The receipt policy: its source contract and release manifest
        # binding reach beyond one consumer, so it keeps the full set.
        return "full", frozenset()
    if path.startswith("contracts/"):
        # Another protocol pin (segmentation, semantic review): every
        # consumer may read it, so every consumer contract runs.
        return "jobs", CORE | ALL_CONTRACTS
    if path.startswith("src/wuwaterm_api/"):
        return "jobs", CORE | ALL_CONTRACTS
    if path in ("tests/conftest.py", "tests/test_api.py", "tests/_product_test_helpers.py"):
        # Fixtures and the HTTP app surface the contracts import and drive.
        return "jobs", CORE | ALL_CONTRACTS
    if path.startswith("src/wuwaterm/"):
        module = path[len("src/wuwaterm/"):]
        if module in INTERNAL_CORE_MODULES:
            return "jobs", CORE
        return "jobs", CORE | ALL_CONTRACTS
    if path.startswith(("src/", "crates/", "tests/")):
        return "jobs", CORE
    if path in PACKAGING_FILES:
        return "jobs", CORE | {"package", "deploy"}
    if path == "pyproject.toml":
        # Every contract installs the project from this metadata.
        return "jobs", CORE | ALL_CONTRACTS | {"package", "deploy"}
    if path in PACKAGE_ONLY_FILES:
        return "jobs", frozenset(("package",))
    if path.startswith("deploy/"):
        return "jobs", frozenset(("lock", "deploy"))
    if path.startswith(".github/"):
        # A workflow change can alter any job, the receipt included.
        return "full", frozenset()
    if path in DEPLOY_SCRIPTS or (path.startswith("scripts/deployment_") and path.endswith(".py")):
        return "jobs", frozenset(("lock", "package", "deploy"))
    return "full", frozenset()


def route(paths: list[str]) -> dict[str, object]:
    """Resolve changed paths to the job flags a pull request must run."""
    if not paths:
        return _full()
    selected: set[str] = set()
    docs = False
    metadata = False
    for path in paths:
        kind, jobs = _classify(path)
        if kind == "full":
            return _full()
        if kind == "docs":
            docs = True
        elif kind == "metadata":
            metadata = True
        else:
            selected |= jobs
    if not selected:
        flags: dict[str, object] = {flag: False for flag in JOB_FLAGS}
        flags["docs"] = docs
        flags["metadata"] = metadata
        if docs and metadata:
            mode = "docs-and-metadata"
        elif docs:
            mode = "docs"
        elif metadata:
            mode = "metadata"
        else:
            mode = "none"
        return {"mode": mode, **flags}
    if selected & NATIVE_CONSUMERS:
        selected.add("native")
    # A metadata or documentation file next to code still needs its own gate
    # when the selected jobs do not carry it: the locked job runs the release
    # manifest, and only the matrix job runs the link check.
    if metadata and "lock" not in selected:
        selected.add("metadata")
    if docs and "test" not in selected:
        selected.add("docs")
    return {"mode": "changes", **{flag: flag in selected for flag in JOB_FLAGS}}


def _web_path(path: str) -> bool:
    """Whether ``path`` belongs to the Web workspace or its root CI files."""
    return path.startswith(WEB_PREFIX) or path in WEB_ROOT_FILES


def route_push(paths: list[str]) -> dict[str, object]:
    """Resolve a push to the default branch to its job flags.

    Only a push whose every changed path belongs to the Web workspace or its
    root CI files is routed like a pull request. Anything else is a Core
    change, and the full set is what the release receipt binds; an empty or
    unreadable diff keeps it too.
    """
    if not paths or any(not _web_path(path) for path in paths):
        return _full()
    return route(paths)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--full",
        action="store_true",
        help="select every job (workflow_dispatch, or an unreadable diff)",
    )
    parser.add_argument(
        "--push",
        action="store_true",
        help="route a push to the default branch (full unless it is Web-only)",
    )
    args = parser.parse_args(argv)
    if args.full:
        result = _full()
    else:
        paths = [line.strip() for line in sys.stdin if line.strip()]
        result = route_push(paths) if args.push else route(paths)
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
