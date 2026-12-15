#!/usr/bin/env python3
"""Resolve a CI source against the control revision's consumer contract policy.

The caller admits the source for its event first. This resolver reads the
source's Git objects, never the working tree, and binds its consumer pins and
package metadata to the policy in ``contracts/ci-source-epochs.json``.

The recorded Web consumer also decides where its checkout lives: the legacy
standalone repository is the checkout root, while the merged Web workspace is
``web/`` inside this repository. The revision always names the released pin,
never the source under test.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Any

SHA = re.compile(r"[0-9a-f]{40}\Z")
# The recorded consumer binding chooses the checkout. The Web product moved
# into this repository at 0.18.0: the legacy repository is the root itself,
# while this repository carries the workspace under web/.
WEB_CONSUMER_ROOTS = {
    "My-Denia/WuwaTerm-Web": "",
    "My-Denia/WuwaTerm": "web",
}
COMMON_JOBS = (
    "Resolve source",
    *(f"pytest (py{version})" for version in ("3.11", "3.12", "3.13", "3.14")),
    "uv locked runtime behavior (py3.11)",
    "API to Web contract",
    "wheel/sdist build, audit, install / build and smoke",
    "docker runtime/builder boundary",
    "validated source",
)
# Files every admissible source must carry. The consumer contract jobs read the
# pins and run the contract tests named here, so a source missing one cannot
# produce a complete receipt.
COMMON_FILES = (
    "pyproject.toml",
    "uv.lock",
    "contracts/web-ref.txt",
    "contracts/windows-ref.txt",
    "contracts/telegram-ref.txt",
    "scripts/validate.py",
    "scripts/check_package_artifacts.py",
    "scripts/check_package_public_interface.py",
    "tests/test_meta_site_contract.py",
    "tests/test_windows_contract.py",
    "tests/test_telegram_contract.py",
    "deploy/Dockerfile",
    "deploy/docker-compose.yml",
)
# The Web workspace lives in this repository since the merge. A SOURCE that
# carries it must carry the files the same-commit Web contract job reads; a
# historical SOURCE without web/ keeps the original contract, and the formal
# Web pin above is unchanged.
WEB_SAME_COMMIT_FILES = (
    "web/package.json",
    "web/package-lock.json",
    "web/contracts/backend-ref.txt",
    "web/contracts/windows-ref.txt",
    "web/tests/contracts/backend-source.mjs",
    "web/tests/helpers/project-live-meta.mjs",
)


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def _sha(value: Any, name: str) -> str:
    _require(isinstance(value, str) and bool(SHA.fullmatch(value)), f"missing or invalid {name}")
    return value


def load_config(raw: bytes) -> dict[str, Any]:
    """Validate config bytes obtained from the running CONTROL Git object."""
    try:
        config = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("invalid source contract config") from exc
    _require(isinstance(config, dict) and type(config.get("schema")) is int
             and config["schema"] == 2, "invalid source contract config schema")
    consumers = config.get("consumers")
    jobs = config.get("jobs")
    _require(isinstance(consumers, dict) and isinstance(jobs, dict),
             "missing consumers or jobs")
    for key in ("web_revision", "windows_revision"):
        _sha(consumers.get(key), key)
    _require(consumers.get("web_repository") in WEB_CONSUMER_ROOTS,
             "invalid Web repository")
    _require(consumers.get("windows_repository") == "My-Denia/WuwaTerm-Windows",
             "invalid Windows repository")
    _require(jobs.get("common") == list(COMMON_JOBS), "missing or incorrect common jobs")
    _require(jobs.get("windows") == "API to Windows contract", "invalid Windows contract job")
    _require(jobs.get("telegram") == "API to Telegram contract", "invalid Telegram contract job")
    return config


def _git(*arguments: str) -> str:
    try:
        result = subprocess.run(["git", *arguments], check=True, capture_output=True, text=True)
    except subprocess.CalledProcessError as exc:
        raise ValueError(f"Git object unavailable or invalid: {' '.join(arguments)}") from exc
    return result.stdout


def _blob(source: str, path: str) -> str:
    return _git("show", f"{source}:{path}")


def _has_blob(source: str, path: str) -> bool:
    result = subprocess.run(
        ["git", "cat-file", "-e", f"{source}:{path}"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return result.returncode == 0


def _has_telegram(requirements: Any) -> bool:
    _require(isinstance(requirements, list) and all(isinstance(item, str) for item in requirements),
             "invalid project dependency metadata")
    return any(re.match(r"^python-telegram-bot(?:\s|\[|[<>=!~;]|$)", item, re.I)
               for item in requirements)


def resolve(source: str, config: dict[str, Any]) -> dict[str, Any]:
    """Bind SOURCE's own contract files and metadata to the control policy.

    The caller has already admitted SOURCE for its CI event (main ancestry on a
    dispatch, the event commit on a push or pull request), so this function only
    checks what the source tree itself must carry: the current consumer pins and
    the retired-Telegram package shape.
    """
    _sha(source, "source")
    _require(_git("cat-file", "-t", source).strip() == "commit", "source is not a commit")
    for path in COMMON_FILES:
        _blob(source, path)
    if _has_blob(source, "web/package.json"):
        for path in WEB_SAME_COMMIT_FILES:
            _require(_has_blob(source, path), f"source Web workspace is missing {path}")

    try:
        project = tomllib.loads(_blob(source, "pyproject.toml"))["project"]
        extras = project["optional-dependencies"]
        _require(isinstance(extras, dict), "invalid optional dependency metadata")
        for extra in ("dev", "api", "build"):
            _require(isinstance(extras.get(extra), list) and bool(extras[extra]),
                     f"missing {extra} extra")
        _require(not _has_telegram(project["dependencies"]),
                 "source must not bundle the Telegram SDK")
        _require("telegram" not in extras, "source must not declare the Telegram extra")
    except (KeyError, TypeError, tomllib.TOMLDecodeError) as exc:
        raise ValueError("invalid source dependency metadata") from exc
    for path in ("src/wuwaterm/bot.py", "src/wuwaterm_api/web/app.py"):
        _require(not _has_blob(source, path), f"retired source must not ship {path}")

    consumers = config["consumers"]
    _require(_blob(source, "contracts/web-ref.txt").strip() == consumers["web_revision"],
             "wrong source Web pin")
    _require(_blob(source, "contracts/windows-ref.txt").strip() == consumers["windows_revision"],
             "wrong source Windows pin")
    _require(bool(SHA.fullmatch(_blob(source, "contracts/telegram-ref.txt").strip())),
             "invalid source Telegram pin")

    jobs = config["jobs"]
    return {
        "web_repository": consumers["web_repository"],
        "web_revision": consumers["web_revision"],
        "web_root": WEB_CONSUMER_ROOTS[consumers["web_repository"]],
        "windows_repository": consumers["windows_repository"],
        "windows_revision": consumers["windows_revision"],
        "required_jobs": [*jobs["common"], jobs["windows"], jobs["telegram"]],
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    command = sub.add_parser("resolve")
    command.add_argument("source")
    command.add_argument("--config", type=Path, default=Path("contracts/ci-source-epochs.json"))
    args = parser.parse_args()
    try:
        config = load_config(args.config.read_bytes())
        print(json.dumps(resolve(args.source, config), sort_keys=True))
    except (OSError, ValueError) as exc:
        print(f"CI source contract resolution failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
