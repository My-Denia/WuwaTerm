#!/usr/bin/env python3
"""Build (and verify) the self-contained self-host installer package.

The archive is what a self-hoster unpacks instead of a full git checkout: the
installer, both Compose files, the environment template, the version file the
installer reads, the product pins and the license. Nothing private goes in:
no ``.env``, no ``data/``, no ``state*/``.

Every file is recorded in ``selfhost-manifest.json`` at the package root with
its SHA-256, its POSIX mode and the external commands it needs. ``--verify``
re-reads an archive and checks exactly that, so a corrupted or hand-edited
tarball is refused before it is published.

Usage:
    python scripts/package_selfhost.py [--output-dir dist]
    python scripts/package_selfhost.py --verify dist/wuwaterm-selfhost-0.29.0.tar.gz
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import io
import json
import sys
import tarfile
import tomllib
from pathlib import Path, PurePosixPath
from typing import Any

ROOT = Path(__file__).resolve().parents[1]

PACKAGE_STEM = "wuwaterm-selfhost"
MANIFEST_NAME = "selfhost-manifest.json"
MANIFEST_FORMAT = 1

# The exact runtime inputs `deploy/setup.sh` reads from the checkout
# (`setup.sh`: the Compose files and the env template, the declared version in
# `pyproject.toml`, the release pins in `contracts/products.json`). Anything
# the installer does not open is deliberately left out.
REQUIRED_FILES: tuple[str, ...] = (
    "deploy/setup.sh",
    "deploy/docker-compose.yml",
    "deploy/docker-compose.ghcr.yml",
    "deploy/env.example",
    "pyproject.toml",
    "contracts/products.json",
    "LICENSE",
)

# What a host must provide for each file to be usable. `docker compose` is one
# command pair, spelled as the user would type it.
REQUIRES: dict[str, list[str]] = {
    "deploy/setup.sh": [
        "docker",
        "docker compose",
        "curl",
        "python3",
        "tar",
        "sha256sum",
    ],
    "deploy/docker-compose.yml": ["docker", "docker compose"],
    "deploy/docker-compose.ghcr.yml": ["docker", "docker compose", "curl"],
    "deploy/env.example": [],
    "pyproject.toml": [],
    "contracts/products.json": [],
    "LICENSE": [],
}


def declared_version(root: Path = ROOT) -> str:
    with open(root / "pyproject.toml", "rb") as handle:
        document = tomllib.load(handle)
    version = document.get("project", {}).get("version")
    if not isinstance(version, str) or not version.strip():
        raise SystemExit("package_selfhost: pyproject.toml has no project version")
    return version.strip()


def _tar_info(name: str, size: int, mode: int, mtime: int) -> tarfile.TarInfo:
    info = tarfile.TarInfo(name)
    info.size = size
    info.mode = mode
    info.mtime = mtime
    info.uid = 0
    info.gid = 0
    info.uname = ""
    info.gname = ""
    return info


def _manifest(version: str, files: dict[str, dict[str, Any]]) -> dict[str, Any]:
    commands: set[str] = set()
    for entry in files.values():
        commands.update(entry["requires"])
    return {
        "format": MANIFEST_FORMAT,
        "product": PACKAGE_STEM,
        "version": version,
        "generated_by": "scripts/package_selfhost.py",
        "files": files,
        "requires": {
            "commands": sorted(commands),
            "python": ">=3.11",
        },
    }


def build_archive(
    output_dir: str | Path,
    *,
    version: str | None = None,
    root: Path = ROOT,
) -> Path:
    """Write ``wuwaterm-selfhost-<version>.tar.gz`` and return its path."""
    resolved = version or declared_version(root)
    prefix = f"{PACKAGE_STEM}-{resolved}"
    output = Path(output_dir)
    output.mkdir(parents=True, exist_ok=True)
    archive = output / f"{prefix}.tar.gz"

    files: dict[str, dict[str, Any]] = {}
    payloads: list[tuple[str, bytes, int]] = []
    for relative in REQUIRED_FILES:
        source = root / relative
        if not source.is_file():
            raise SystemExit(f"package_selfhost: required file is missing: {relative}")
        data = source.read_bytes()
        mode = source.stat().st_mode & 0o777
        payloads.append((relative, data, mode))
        files[relative] = {
            "sha256": hashlib.sha256(data).hexdigest(),
            "size": len(data),
            "mode": f"{mode:04o}",
            "requires": REQUIRES.get(relative, []),
        }
    manifest = _manifest(resolved, files)
    manifest_bytes = (
        json.dumps(manifest, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    ).encode("utf-8")

    with open(archive, "wb") as raw:
        # mtime=0 and fixed tar metadata make two runs over the same tree
        # byte-identical, which is what lets a release record one digest.
        with gzip.GzipFile(fileobj=raw, mode="wb", mtime=0) as compressed:
            with tarfile.open(fileobj=compressed, mode="w") as tar:
                for relative, data, mode in payloads:
                    tar.addfile(
                        _tar_info(f"{prefix}/{relative}", len(data), mode, 0),
                        io.BytesIO(data),
                    )
                tar.addfile(
                    _tar_info(
                        f"{prefix}/{MANIFEST_NAME}",
                        len(manifest_bytes),
                        0o644,
                        0,
                    ),
                    io.BytesIO(manifest_bytes),
                )
    return archive


def verify_archive(archive: str | Path) -> list[str]:
    """Return the problems found in ``archive``; an empty list means valid."""
    path = Path(archive)
    problems: list[str] = []
    try:
        with tarfile.open(path, mode="r:gz") as tar:
            all_members = tar.getmembers()
            for member in all_members:
                name = member.name
                posix = PurePosixPath(name.replace("\\", "/"))
                if (
                    posix.is_absolute()
                    or any(part == ".." for part in posix.parts)
                    or (len(name) > 1 and name[1] == ":")
                ):
                    problems.append(f"unsafe member path: {name}")
                # A tarball is also an extraction instruction: a symlink,
                # hardlink or fifo is not one of the plain files this package
                # promises, and could redirect a later write outside the
                # extraction root.
                if not (member.isfile() or member.isdir()):
                    problems.append(f"unsupported member type: {name}")
            file_members = [member for member in all_members if member.isfile()]
            names = [member.name for member in file_members]
            if len(names) != len(set(names)):
                problems.append("archive has duplicate member names")
            members = {member.name: member for member in file_members}
            names = sorted(members)
            manifest_members = [
                name for name in names if name.rsplit("/", 1)[-1] == MANIFEST_NAME
            ]
            if len(manifest_members) != 1:
                return problems + ["archive has no single selfhost manifest"]
            manifest_member = members[manifest_members[0]]
            prefix = manifest_members[0].rsplit("/", 1)[0]
            raw_manifest = tar.extractfile(manifest_member)
            assert raw_manifest is not None
            manifest = json.loads(raw_manifest.read().decode("utf-8"))
            if manifest.get("format") != MANIFEST_FORMAT:
                problems.append("manifest format is not supported")
            files = manifest.get("files")
            if not isinstance(files, dict):
                return problems + ["manifest has no files mapping"]
            expected = {f"{prefix}/{relative}" for relative in REQUIRED_FILES}
            expected.add(manifest_members[0])
            unexpected = sorted(set(names) - expected)
            missing = sorted(expected - set(names))
            if unexpected:
                problems.append(f"unexpected archive entries: {unexpected}")
            if missing:
                problems.append(f"missing archive entries: {missing}")
            for relative in REQUIRED_FILES:
                member = members.get(f"{prefix}/{relative}")
                record = files.get(relative)
                if member is None or not isinstance(record, dict):
                    continue
                extracted = tar.extractfile(member)
                assert extracted is not None
                data = extracted.read()
                if hashlib.sha256(data).hexdigest() != record.get("sha256"):
                    problems.append(f"sha256 mismatch: {relative}")
                if f"{member.mode & 0o777:04o}" != record.get("mode"):
                    problems.append(f"mode mismatch: {relative}")
                if not isinstance(record.get("requires"), list):
                    problems.append(f"missing requires declaration: {relative}")
            for name in names:
                parts = name.split("/")
                if any(part == ".env" or part == "data" or part.startswith("state") for part in parts):
                    problems.append(f"private path in archive: {name}")
    except (OSError, tarfile.TarError, ValueError) as exc:
        problems.append(f"unreadable archive: {type(exc).__name__}")
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output-dir", default="dist", help="where the archive is written"
    )
    parser.add_argument("--version", default=None, help="override the declared version")
    parser.add_argument(
        "--verify",
        nargs="?",
        const="",
        default=None,
        metavar="ARCHIVE",
        help="verify an archive instead of building (default: the one in --output-dir)",
    )
    args = parser.parse_args(argv)
    if args.verify is not None:
        if args.verify:
            archive = Path(args.verify)
        else:
            version = args.version or declared_version()
            archive = Path(args.output_dir) / f"{PACKAGE_STEM}-{version}.tar.gz"
        problems = verify_archive(archive)
        if problems:
            for problem in problems:
                print(f"selfhost verify: {problem}", file=sys.stderr)
            return 1
        print(f"selfhost package ok: {archive}")
        return 0
    archive = build_archive(args.output_dir, version=args.version)
    print(archive)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
