#!/usr/bin/env python3
"""Record, pack and verify one standalone Core bundle for a release.

The input is the PyInstaller ``--onedir`` output of
``packaging/wuwaterm-core.spec``: the ``wuwaterm-core`` executable (or
``wuwaterm-core.exe`` on Windows) beside its ``_internal`` payload. This
script writes ``core-manifest.json`` at the bundle root - the version, the
source commit, the platform, the entrypoint and the API/data contracts the
binary reports - then packs the directory into the release archive
(``.zip`` on Windows, ``.tar.gz`` elsewhere) with a fixed member order and
fixed timestamps, so the same bundle always hashes to the same archive. A
``.sha256`` sidecar is written beside the archive.

With ``--web-dir`` the same archive also carries the WuwaTerm-Web static
build under ``web/``, so the frozen program's local workbench works without
a second package or a ``--web-dir`` argument. The Web files are read from
their own tree and never copied into the frozen directory.

``--verify`` re-reads an archive and refuses one whose members, manifest or
checksum sidecar do not match what was written. An archive that carries Web
files must have ``web/index.html``, the WASM kernel and a
``web/workbench.json`` stamp whose protocol matches ``core-manifest.json``.
``--require-web`` makes that workbench mandatory, which is what a release
archive is: the CLI tests may still pack and verify a Core without Web.

Usage:
    python scripts/build_core_bundle.py --bundle-dir dist/wuwaterm-core \
        --output-dir dist-core --platform linux-x64 --version 0.29.0 \
        --source-commit <40-hex> [--web-dir web/dist-local] [--require-web]
    python scripts/build_core_bundle.py --verify dist-core/wuwaterm-core-0.29.0-linux-x64.tar.gz
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import io
import json
import os
import re
import stat
import sys
import tarfile
import zipfile
from collections.abc import Callable, Collection
from pathlib import Path, PurePosixPath
from typing import Any

FORMAT = "wuwaterm-core-bundle-v1"
MANIFEST_NAME = "core-manifest.json"
ARCHIVE_ROOT = "wuwaterm-core"
# The Web build's position inside the archive root. Core never copies it in:
# the archive is packed from two trees.
WEB_ROOT = "web"
WEB_ENTRYPOINT = "index.html"
# The local workbench's build stamp and the kernel it loads. The stamp's
# protocol fields are checked against the Core manifest, so a page and a Core
# that speak different versions cannot ship together.
WORKBENCH_FORMAT = "wuwaterm-workbench-v1"
WORKBENCH_STAMP = "workbench.json"
WORKBENCH_WASM = "wasm/wuwaterm_text_kernel_wasm.wasm"
PLATFORMS: dict[str, dict[str, str]] = {
    "windows-x64": {"suffix": ".zip", "entrypoint": "wuwaterm-core.exe"},
    "linux-x64": {"suffix": ".tar.gz", "entrypoint": "wuwaterm-core"},
}
VERSION_RE = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+\Z")
SHA40 = re.compile(r"[0-9a-f]{40}\Z")


def api_protocol() -> dict[str, str]:
    """The HTTP/local-control contract this Core speaks.

    One version exists today, so a client range is that single version; a
    second protocol would widen ``min_client_protocol`` here and in the
    release-manifest checker, not silently in the bundle.
    """
    from wuwaterm.core_cli import API_VERSION, LOCAL_CONTROL_VERSION

    return {
        "version": API_VERSION,
        "min_client_protocol": API_VERSION,
        "max_client_protocol": API_VERSION,
        "local_control_version": LOCAL_CONTROL_VERSION,
    }


def data_contract() -> dict[str, Any]:
    """The dictionary/knowledge-base contract, imported from the code itself."""
    from wuwaterm.constants import get_source_profile
    from wuwaterm.knowledge_db import KB_BUILDER_VERSION
    from wuwaterm.local_data import MIN_READABLE_TERMS_SCHEMA, TERMS_SCHEMA_VERSION

    profile = get_source_profile()
    return {
        # The runtime reports these as strings in its local-control document;
        # the release contract records them as numbers.
        "terms_schema_version": int(TERMS_SCHEMA_VERSION),
        "min_readable_terms_schema": int(MIN_READABLE_TERMS_SCHEMA),
        "kb_builder_version": KB_BUILDER_VERSION,
        "data_profile": profile.name,
        "game_version": profile.expected_game_version,
        "data_commit": profile.pinned_commit,
    }


def core_manifest(version: str, source_commit: str, platform: str) -> dict[str, Any]:
    return {
        "format": FORMAT,
        "version": version,
        "source_commit": source_commit,
        "platform": platform,
        "entrypoint": PLATFORMS[platform]["entrypoint"],
        "api_protocol": api_protocol(),
        "data_contract": data_contract(),
    }


def archive_name(version: str, platform: str) -> str:
    return f"wuwaterm-core-{version}-{platform}{PLATFORMS[platform]['suffix']}"


def _bundle_members(bundle: Path) -> list[tuple[str, Path]]:
    files = [path for path in bundle.rglob("*") if path.is_file()]
    if not files:
        raise SystemExit(f"build_core_bundle: {bundle} contains no files")
    return sorted(
        (path.relative_to(bundle).as_posix(), path) for path in files
    )


def _web_files(web_dir: Path) -> list[Path]:
    """Every regular file of the Web build, refusing a symlink anywhere.

    ``rglob`` follows a symlinked directory, so a link inside the Web tree
    could pack a file from outside it. The walk is explicit and never follows
    one; the tree has to be exactly what the build wrote.
    """
    if web_dir.is_symlink():
        raise SystemExit(f"build_core_bundle: {web_dir} is a symlink")
    if not web_dir.is_dir():
        raise SystemExit(f"build_core_bundle: {web_dir} is not a directory")
    files: list[Path] = []
    pending = [web_dir]
    try:
        while pending:
            directory = pending.pop()
            with os.scandir(directory) as entries:
                for entry in entries:
                    path = Path(entry.path)
                    if entry.is_symlink():
                        raise SystemExit(
                            "build_core_bundle: the Web input contains a symlink: "
                            f"{path.relative_to(web_dir).as_posix()}"
                        )
                    if entry.is_dir(follow_symlinks=False):
                        pending.append(path)
                    elif entry.is_file(follow_symlinks=False):
                        files.append(path)
                    else:
                        raise SystemExit(
                            "build_core_bundle: unsupported Web input: "
                            f"{path.relative_to(web_dir).as_posix()}"
                        )
    except OSError as exc:
        raise SystemExit(
            f"build_core_bundle: cannot read the Web input: {exc}"
        ) from None
    return files


def workbench_stamp(raw: bytes) -> dict[str, Any]:
    """Parse one workbench.json; raises BundleError unless it is an object."""
    try:
        document = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise BundleError(f"{WORKBENCH_STAMP} is not valid JSON") from None
    if not isinstance(document, dict):
        raise BundleError(f"{WORKBENCH_STAMP} is not a JSON object")
    return document


def workbench_stamp_problems(stamp: dict[str, Any], protocol: Any) -> list[str]:
    """How one Web build stamp disagrees with itself or the Core protocol.

    The stamp's ``version`` is the Web product's own and is deliberately not
    compared with the Core version; only the protocol fields must agree. A
    field missing on both sides is not agreement: each side must carry a
    non-empty string before the exact comparison means anything.
    """
    problems: list[str] = []
    if stamp.get("format") != WORKBENCH_FORMAT:
        problems.append(f"{WORKBENCH_STAMP} format is not {WORKBENCH_FORMAT}")
    version = stamp.get("version")
    if not isinstance(version, str) or not version.strip():
        problems.append(f"{WORKBENCH_STAMP} has no version")
    if not isinstance(protocol, dict):
        problems.append(f"{WORKBENCH_STAMP} cannot be checked without a Core protocol")
        return problems
    for field, core_field in (
        ("api_version", "version"),
        ("local_control_version", "local_control_version"),
    ):
        web_value = stamp.get(field)
        core_value = protocol.get(core_field)
        if not (
            isinstance(web_value, str)
            and web_value.strip()
            and isinstance(core_value, str)
            and core_value.strip()
        ):
            problems.append(
                f"{WORKBENCH_STAMP} {field} is missing "
                f"({web_value!r} vs Core {core_value!r})"
            )
        elif web_value != core_value:
            problems.append(
                f"{WORKBENCH_STAMP} {field} {web_value!r} != Core {core_value!r}"
            )
    return problems


def workbench_problems(
    names: Collection[str], read: Callable[[str], bytes], protocol: Any
) -> list[str]:
    """The problems of one Web workbench, from a directory or an archive.

    ``names`` are the member paths relative to ``web/`` and ``read`` returns
    one member's bytes; the two callers differ only in that adapter. The
    required members, the stamp's JSON shape and its protocol are checked in
    one place, so a packed archive and an unpacked tree cannot diverge.
    """
    problems = [
        f"the workbench has no {required}"
        for required in (WEB_ENTRYPOINT, WORKBENCH_STAMP, WORKBENCH_WASM)
        if required not in names
    ]
    if WORKBENCH_STAMP in names:
        try:
            stamp = workbench_stamp(read(WORKBENCH_STAMP))
        except BundleError as exc:
            problems.append(str(exc))
        except OSError as exc:
            problems.append(
                f"{WORKBENCH_STAMP} is unreadable: {exc.strerror or exc}"
            )
        else:
            problems.extend(workbench_stamp_problems(stamp, protocol))
    return problems


def web_workbench_problems(web_dir: Path, protocol: Any) -> list[str]:
    """The workbench checks for one unpacked directory (the smoke adapter)."""
    files = _web_files(web_dir)
    names = {path.relative_to(web_dir).as_posix() for path in files}
    return workbench_problems(
        names, lambda name: (web_dir / name).read_bytes(), protocol
    )


def _web_members(
    web_dir: Path, protocol: dict[str, Any]
) -> list[tuple[str, Path]]:
    """The Web build's files, placed under ``web/`` inside the archive root."""
    problems = web_workbench_problems(web_dir, protocol)
    if problems:
        raise SystemExit(
            f"build_core_bundle: {web_dir} is not a usable Web workbench: "
            + "; ".join(problems)
        )
    return sorted(
        (f"{WEB_ROOT}/{path.relative_to(web_dir).as_posix()}", path)
        for path in _web_files(web_dir)
    )


def _pack_members(
    bundle: Path, web_dir: Path | None, protocol: dict[str, Any]
) -> list[tuple[str, Path]]:
    """The frozen program, plus the Web build under ``web/`` when given.

    Packing from two trees keeps the freeze clean: copying the Web files into
    ``bundle`` first would also change what a later archive of that directory
    contains.
    """
    members = _bundle_members(bundle)
    if web_dir is None:
        return members
    clash = [
        name
        for name, _ in members
        if name == WEB_ROOT or name.startswith(f"{WEB_ROOT}/")
    ]
    if clash:
        raise SystemExit(
            f"build_core_bundle: {bundle} already carries {WEB_ROOT}/ "
            f"({clash[0]}); refusing to merge two Web trees"
        )
    merged = members + _web_members(web_dir, protocol)
    names = [name for name, _ in merged]
    if len(names) != len(set(names)):
        raise SystemExit(
            f"build_core_bundle: duplicate members in {bundle} + {web_dir}"
        )
    return sorted(merged)


def _zip_archive(members: list[tuple[str, Path]], archive: Path) -> None:
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as handle:
        for name, path in members:
            info = zipfile.ZipInfo(
                f"{ARCHIVE_ROOT}/{name}", date_time=(1980, 1, 1, 0, 0, 0)
            )
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = (path.stat().st_mode & 0o777) << 16
            handle.writestr(info, path.read_bytes())


def _tar_archive(members: list[tuple[str, Path]], archive: Path) -> None:
    with open(archive, "wb") as raw:
        # mtime=0 and fixed member metadata make two runs over the same tree
        # byte-identical, which is what lets a release record one digest.
        with gzip.GzipFile(fileobj=raw, mode="wb", mtime=0) as compressed:
            with tarfile.open(
                fileobj=compressed, mode="w", format=tarfile.PAX_FORMAT
            ) as handle:
                for name, path in members:
                    data = path.read_bytes()
                    info = tarfile.TarInfo(f"{ARCHIVE_ROOT}/{name}")
                    info.size = len(data)
                    info.mode = path.stat().st_mode & 0o777
                    info.mtime = 0
                    info.uid = info.gid = 0
                    info.uname = info.gname = ""
                    handle.addfile(info, io.BytesIO(data))


class BundleError(ValueError):
    """A Core bundle archive is structurally invalid."""


DRIVE_RE = re.compile(r"[A-Za-z]:")
PERMISSIONS = 0o777
MODE_MASK = 0o170777


def _archive_members(archive: Path) -> tuple[list[tuple[str, int]], list[str]]:
    """Return regular file members and the path problems of every member.

    Every member is path-checked before it is classified, directory entries
    included: an archive whose directory entry is ``../escape/`` is refused
    even though directories themselves are skipped when the bundle is used.
    """
    members: list[tuple[str, int]] = []
    problems: list[str] = []
    if archive.name.endswith(".zip"):
        with zipfile.ZipFile(archive) as handle:
            for entry in handle.infolist():
                problems.extend(_member_path_problems(entry.filename))
                if entry.is_dir():
                    continue
                mode = (entry.external_attr >> 16) & MODE_MASK
                # A zip can carry a symlink; extracting it could redirect a
                # later write outside the extraction root.
                if stat.S_ISLNK(mode):
                    raise BundleError(f"unsupported member type: {entry.filename}")
                members.append((entry.filename, mode & PERMISSIONS))
        return members, problems
    with tarfile.open(archive, mode="r:gz") as handle:
        for info in handle.getmembers():
            problems.extend(_member_path_problems(info.name))
            if info.isdir():
                continue
            if not info.isfile():
                raise BundleError(f"unsupported member type: {info.name}")
            members.append((info.name, info.mode & PERMISSIONS))
    return members, problems


def _member_path_problems(name: str) -> list[str]:
    """Reject empty, absolute, drive-qualified, traversing or foreign paths."""
    normalized = name.replace("\\", "/")
    posix = PurePosixPath(normalized)
    # "" and "." collapse to no parts at all, so parts[0] is only read after.
    if not posix.parts or not normalized.strip("/"):
        return [f"empty member path: {name!r}"]
    if posix.is_absolute():
        return [f"absolute member path: {name}"]
    if DRIVE_RE.match(normalized):
        return [f"drive-qualified member path: {name}"]
    if any(part == ".." for part in posix.parts):
        return [f"path traversal in member: {name}"]
    if posix.parts[0] != ARCHIVE_ROOT:
        return [f"member outside {ARCHIVE_ROOT}/: {name}"]
    return []


def _read_member(archive: Path, name: str) -> bytes:
    if archive.name.endswith(".zip"):
        with zipfile.ZipFile(archive) as handle:
            return handle.read(name)
    with tarfile.open(archive, mode="r:gz") as handle:
        extracted = handle.extractfile(name)
        if extracted is None:
            raise BundleError(f"{name} is not a regular file")
        return extracted.read()


def verify_archive(archive: Path, *, require_web: bool = False) -> list[str]:
    """Return the problems found in ``archive``; an empty list means valid.

    With ``require_web`` an archive without the Web workbench is a problem;
    without it a CLI-only Core archive still verifies.
    """
    problems: list[str] = []
    if not archive.is_file():
        return [f"archive is missing: {archive}"]
    sidecar = archive.with_name(archive.name + ".sha256")
    actual_digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    if sidecar.is_file():
        recorded = sidecar.read_text(encoding="utf-8").split()
        if len(recorded) != 2 or recorded[1].lstrip("*") != archive.name:
            problems.append("sha256 sidecar does not name this archive")
        elif recorded[0] != actual_digest:
            problems.append("sha256 sidecar does not match the archive")
    else:
        problems.append("sha256 sidecar is missing")

    try:
        members, path_problems = _archive_members(archive)
    except BundleError as exc:
        return problems + [str(exc)]
    except (OSError, tarfile.TarError, zipfile.BadZipFile) as exc:
        return problems + [f"unreadable archive: {type(exc).__name__}"]

    problems.extend(path_problems)
    names = [name for name, _ in members]
    if len(names) != len(set(names)):
        problems.append("archive has duplicate member names")

    web_prefix = f"{ARCHIVE_ROOT}/{WEB_ROOT}/"
    web_names = {
        name[len(web_prefix) :] for name in names if name.startswith(web_prefix)
    }
    if not web_names and require_web:
        problems.append(f"archive carries no {WEB_ROOT}/ Web workbench")

    manifest_name = f"{ARCHIVE_ROOT}/{MANIFEST_NAME}"
    if manifest_name not in names:
        return problems + [f"archive has no {MANIFEST_NAME}"]
    try:
        raw = _read_member(archive, manifest_name)
        document = json.loads(raw.decode("utf-8"))
    except BundleError as exc:
        return problems + [str(exc)]
    except (UnicodeDecodeError, json.JSONDecodeError):
        return problems + [f"{MANIFEST_NAME} is not valid JSON"]
    if not isinstance(document, dict):
        return problems + [f"{MANIFEST_NAME} is not a JSON object"]
    if document.get("format") != FORMAT:
        problems.append(f"manifest format is not {FORMAT}")
    platform = document.get("platform")
    if platform not in PLATFORMS:
        problems.append(f"manifest platform is not supported: {platform!r}")
    else:
        expected = PLATFORMS[platform]["entrypoint"]
        if document.get("entrypoint") != expected:
            problems.append(
                f"manifest entrypoint {document.get('entrypoint')!r} != {expected!r}"
            )
        if f"{ARCHIVE_ROOT}/{expected}" not in names:
            problems.append(f"archive has no entrypoint {expected}")
        else:
            mode = dict(members)[f"{ARCHIVE_ROOT}/{expected}"]
            if platform == "linux-x64" and not mode & 0o111:
                problems.append("the linux entrypoint is not executable")
    for key in ("version", "source_commit"):
        if not isinstance(document.get(key), str) or not document[key]:
            problems.append(f"manifest has no {key}")
    for key in ("api_protocol", "data_contract"):
        if not isinstance(document.get(key), dict) or not document[key]:
            problems.append(f"manifest has no {key}")
    if web_names:
        problems.extend(
            workbench_problems(
                web_names,
                lambda name: _read_member(archive, f"{web_prefix}{name}"),
                document.get("api_protocol"),
            )
        )
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--bundle-dir",
        type=Path,
        default=Path("dist/wuwaterm-core"),
        help="PyInstaller onedir output",
    )
    parser.add_argument(
        "--output-dir", type=Path, default=Path("dist-core"), help="where the archive is written"
    )
    parser.add_argument("--platform", choices=sorted(PLATFORMS), default=None)
    parser.add_argument("--version", default=None)
    parser.add_argument("--source-commit", default=None)
    parser.add_argument(
        "--web-dir",
        type=Path,
        default=None,
        help=(
            "WuwaTerm-Web static build; when given, include it under web/ "
            "in the Core archive"
        ),
    )
    parser.add_argument(
        "--require-web",
        action="store_true",
        help=(
            "refuse an archive that carries no Web workbench; the release "
            "archives always do"
        ),
    )
    parser.add_argument(
        "--verify",
        type=Path,
        default=None,
        metavar="ARCHIVE",
        help="verify an archive instead of building one",
    )
    args = parser.parse_args(argv)

    if args.verify is not None:
        problems = verify_archive(args.verify, require_web=args.require_web)
        if problems:
            for problem in problems:
                print(f"core bundle verify: {problem}", file=sys.stderr)
            return 1
        print(f"core bundle ok: {args.verify}")
        return 0

    missing = [
        flag
        for flag, value in (
            ("--platform", args.platform),
            ("--version", args.version),
            ("--source-commit", args.source_commit),
        )
        if value is None
    ]
    if missing:
        parser.error(f"missing required arguments: {', '.join(missing)}")
    assert args.platform is not None and args.version is not None
    assert args.source_commit is not None
    # A packed release always has a Web tree; refusing here keeps the
    # failure before the bundle manifest or any archive is written.
    if args.require_web and args.web_dir is None:
        parser.error("--require-web needs --web-dir")
    if not VERSION_RE.fullmatch(args.version):
        parser.error(f"--version {args.version!r} is not X.Y.Z")
    if not SHA40.fullmatch(args.source_commit):
        parser.error("--source-commit is not a full 40-character sha")

    bundle = args.bundle_dir
    entrypoint = bundle / PLATFORMS[args.platform]["entrypoint"]
    if not entrypoint.is_file():
        parser.error(f"bundle has no entrypoint: {entrypoint}")

    document = core_manifest(args.version, args.source_commit, args.platform)
    (bundle / MANIFEST_NAME).write_text(
        json.dumps(document, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )

    output = args.output_dir
    output.mkdir(parents=True, exist_ok=True)
    archive = output / archive_name(args.version, args.platform)
    members = _pack_members(bundle, args.web_dir, document["api_protocol"])
    if archive.name.endswith(".zip"):
        _zip_archive(members, archive)
    else:
        _tar_archive(members, archive)
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    archive.with_name(archive.name + ".sha256").write_text(
        f"{digest}  {archive.name}\n", encoding="utf-8"
    )
    (output / MANIFEST_NAME).write_text(
        json.dumps(document, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )

    problems = verify_archive(archive, require_web=args.require_web)
    if problems:
        for problem in problems:
            print(f"core bundle verify: {problem}", file=sys.stderr)
        return 1
    print(f"{archive} sha256={digest}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
