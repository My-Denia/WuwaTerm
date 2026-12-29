"""The one reader of a static Web workbench archive.

Both sides of the Web release line use this file: the Web release script runs
it with ``python3 -I`` before it records a workbench archive, and the
standalone Core imports it before it installs one. Keeping one implementation
means the producer and the consumer accept exactly the same bytes.

It is deliberately stdlib-only: as a script it has no parent package, so it
must never import project code or adjust ``sys.path``. The protocol versions
it validates are passed in by the caller (the Web release CLI as arguments,
Core from its own constants).

The archive is read forward once (``r|gz``), so it works on stdin as well as
on a path. Every member is checked before it is classified: names must stay
relative, unique after Windows case folding, and free of file/directory
prefix conflicts; only regular, non-sparse files are accepted, within fixed
count and size bounds. ``workbench.json`` is read at its own position,
bounded, and must state the expected protocol. Optionally the same pass
writes the files into a destination directory.
"""

from __future__ import annotations

import argparse
import io
import json
import re
import sys
import tarfile
import zlib
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import IO, Any, BinaryIO, NoReturn

WORKBENCH_FORMAT = "wuwaterm-workbench-v1"
METADATA_NAME = "workbench.json"
ENTRY_NAME = "index.html"
WASM_NAME = "wasm/wuwaterm_text_kernel_wasm.wasm"
REQUIRED_MEMBERS = (ENTRY_NAME, METADATA_NAME, WASM_NAME)

MAX_MEMBERS = 4096
MAX_UNPACKED_BYTES = 256 * 1024 * 1024
MAX_METADATA_BYTES = 64 * 1024
CHUNK_BYTES = 64 * 1024
WASM_MAGIC = b"\x00asm"

_DRIVE = re.compile(r"[A-Za-z]:")
_WINDOWS_RESERVED = frozenset('<>:"|?*')
_WINDOWS_DEVICES = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"{prefix}{number}" for prefix in ("COM", "LPT") for number in range(1, 10)}
)


class WorkbenchArchiveError(ValueError):
    """A workbench archive, or its stamp, is not acceptable."""


@dataclass(frozen=True)
class WorkbenchStamp:
    """The protocol statement in one workbench.json."""

    format: str
    version: str
    api_version: str
    local_control_version: str
    asset_sizes: tuple[tuple[str, int], ...] = ()

    def as_document(self) -> dict[str, str]:
        return {
            "format": self.format,
            "version": self.version,
            "api_version": self.api_version,
            "local_control_version": self.local_control_version,
        }


def _fail(message: str) -> NoReturn:
    raise WorkbenchArchiveError(message)


def _check_segment(segment: str) -> None:
    if any(ord(char) < 32 or 0x7F <= ord(char) <= 0x9F for char in segment):
        _fail(f"control character in member path: {segment!r}")
    if _WINDOWS_RESERVED & set(segment):
        _fail(f"reserved character in member path: {segment!r}")
    if segment != segment.rstrip(" ."):
        _fail(f"trailing dot or space in member path: {segment!r}")
    if segment.split(".", 1)[0].upper() in _WINDOWS_DEVICES:
        _fail(f"device name in member path: {segment!r}")


def parse_workbench_stamp(
    raw: object,
    *,
    api_version: str,
    local_control_version: str,
    expected_version: str | None = None,
) -> WorkbenchStamp:
    """Validate one workbench stamp document.

    The same function validates the archive's ``workbench.json`` and the
    ``workbench`` record of a release manifest, so the two can never drift.
    The expected API and local-control versions are the caller's protocol.
    """
    if not isinstance(raw, dict):
        _fail("workbench.json is not a JSON object")
    document_format = raw.get("format")
    if document_format != WORKBENCH_FORMAT:
        _fail(f"the workbench format is not {WORKBENCH_FORMAT}: {document_format!r}")
    version = raw.get("version")
    if not isinstance(version, str) or not version.strip():
        _fail(f"the workbench version is invalid: {version!r}")
    if expected_version is not None and version != expected_version:
        _fail(f"the workbench version is not {expected_version}: {version!r}")
    actual_api = raw.get("api_version")
    if actual_api != api_version:
        _fail(f"the workbench API version is not {api_version}: {actual_api!r}")
    actual_local = raw.get("local_control_version")
    if actual_local != local_control_version:
        _fail(
            "the workbench local control version is not "
            f"{local_control_version}: {actual_local!r}"
        )
    assets = raw.get("asset_sizes", {})
    if not isinstance(assets, dict) or ("asset_sizes" in raw and not assets):
        _fail("workbench.json has an invalid asset list")
    for name, size in assets.items():
        if (
            not isinstance(name, str)
            or not re.fullmatch(r"assets/[^/\\]+", name)
            or not isinstance(size, int)
            or isinstance(size, bool)
            or size <= 0
        ):
            _fail("workbench.json has an invalid asset entry")
        _check_segment(name.removeprefix("assets/"))
    return WorkbenchStamp(
        format=WORKBENCH_FORMAT,
        version=version,
        api_version=api_version,
        local_control_version=local_control_version,
        asset_sizes=tuple(assets.items()),
    )


def read_workbench_stamp(
    root: str | Path,
    *,
    api_version: str,
    local_control_version: str,
    expected_version: str | None = None,
) -> WorkbenchStamp:
    """Read and validate ``<root>/workbench.json`` from an unpacked build."""
    path = Path(root) / METADATA_NAME
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise WorkbenchArchiveError(f"cannot read {METADATA_NAME}: {exc}") from exc
    if len(data) > MAX_METADATA_BYTES:
        _fail(f"{METADATA_NAME} is larger than {MAX_METADATA_BYTES} bytes")
    try:
        raw = json.loads(data)
    except ValueError as exc:
        raise WorkbenchArchiveError(f"{METADATA_NAME} is not valid JSON") from exc
    return parse_workbench_stamp(
        raw,
        api_version=api_version,
        local_control_version=local_control_version,
        expected_version=expected_version,
    )


def _write_member(source: IO[bytes], target: Path, size: int, *, wasm: bool) -> None:
    """Copy one member to ``target`` without ever overwriting a file."""
    target.parent.mkdir(parents=True, exist_ok=True)
    written = 0
    with open(target, "xb") as sink:
        if wasm:
            head = source.read(len(WASM_MAGIC))
            if head != WASM_MAGIC:
                _fail(f"the wasm member is not a WebAssembly module: {target.name!r}")
            sink.write(head)
            written += len(head)
        while True:
            chunk = source.read(CHUNK_BYTES)
            if not chunk:
                break
            written += len(chunk)
            if written > size:
                _fail(f"member is larger than declared: {target.name!r}")
            sink.write(chunk)
    if written != size:
        _fail(f"member is truncated: {target.name!r}")


def inspect_workbench_archive(
    source: str | Path | BinaryIO,
    *,
    api_version: str,
    local_control_version: str,
    expected_version: str | None = None,
    extract_to: str | Path | None = None,
) -> WorkbenchStamp:
    """Validate one workbench tar.gz in a single forward pass.

    Returns the build's stamp. With ``extract_to``, the same pass also writes
    every member under that directory (refusing to overwrite anything); the
    caller is responsible for discarding a partial directory when this raises.
    """
    destination_root: Path | None = None
    if extract_to is not None:
        destination = Path(extract_to)
        destination.mkdir(parents=True, exist_ok=True)
        destination_root = destination.resolve()
    close = False
    if isinstance(source, (str, Path)):
        handle: Any = open(source, "rb")
        close = True
    else:
        handle = source
    stamp: WorkbenchStamp | None = None
    try:
        with tarfile.open(fileobj=handle, mode="r|gz") as archive:
            seen: dict[str, int] = {}
            folded: set[str] = set()
            prefixes: set[str] = set()
            count = 0
            unpacked = 0
            for member in archive:
                name = member.name
                if "\\" in name:
                    _fail(f"foreign member path: {name!r}")
                if name.endswith("/"):
                    _fail(f"trailing slash in member path: {name!r}")
                posix = PurePosixPath(name)
                if not posix.parts:
                    _fail(f"empty member path: {name!r}")
                if posix.is_absolute():
                    _fail(f"absolute member path: {name}")
                if any(part == ".." for part in posix.parts):
                    _fail(f"path traversal in member: {name}")
                normalized = "/".join(posix.parts)
                if _DRIVE.match(normalized):
                    _fail(f"drive-qualified member path: {normalized}")
                for segment in posix.parts:
                    _check_segment(segment)
                key = normalized.casefold()
                if normalized in seen:
                    _fail(f"duplicate member path: {normalized}")
                if key in folded:
                    _fail(f"case-folding duplicate member path: {normalized}")
                if key in prefixes:
                    _fail(
                        "member path is a directory prefix of another member: "
                        f"{normalized}"
                    )
                parts = normalized.split("/")
                for end in range(1, len(parts)):
                    if "/".join(parts[:end]).casefold() in folded:
                        _fail(
                            "member path has a regular file as a directory prefix: "
                            f"{normalized}"
                        )
                seen[normalized] = member.size
                folded.add(key)
                for end in range(1, len(parts)):
                    prefixes.add("/".join(parts[:end]).casefold())
                if member.size < 0:
                    _fail(f"negative member size: {name}")
                if member.issparse():
                    _fail(f"sparse member: {name}")
                if not member.isfile():
                    _fail(f"not a regular file: {name}")
                count += 1
                if count > MAX_MEMBERS:
                    _fail(
                        f"the workbench archive has more than {MAX_MEMBERS} members"
                    )
                unpacked += member.size
                if unpacked > MAX_UNPACKED_BYTES:
                    _fail(
                        "the workbench archive unpacks to more than "
                        f"{MAX_UNPACKED_BYTES} bytes"
                    )
                extracted = archive.extractfile(member)
                if extracted is None:
                    _fail(f"member is not readable: {name}")
                wasm = normalized.endswith(".wasm")
                target = None
                if destination_root is not None:
                    target = destination_root.joinpath(*parts)
                    if not target.resolve(strict=False).is_relative_to(
                        destination_root
                    ):
                        _fail(f"member escapes the destination: {name!r}")
                if normalized == METADATA_NAME:
                    if member.size > MAX_METADATA_BYTES:
                        _fail(
                            f"{METADATA_NAME} is larger than {MAX_METADATA_BYTES} bytes"
                        )
                    raw = extracted.read(MAX_METADATA_BYTES + 1)
                    if len(raw) != member.size:
                        _fail(f"{METADATA_NAME} is truncated")
                    try:
                        stamp = parse_workbench_stamp(
                            json.loads(raw.decode("utf-8")),
                            api_version=api_version,
                            local_control_version=local_control_version,
                            expected_version=expected_version,
                        )
                    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                        raise WorkbenchArchiveError(
                            f"{METADATA_NAME} is not valid JSON"
                        ) from exc
                    if target is not None:
                        _write_member(io.BytesIO(raw), target, len(raw), wasm=False)
                elif target is not None:
                    _write_member(extracted, target, member.size, wasm=wasm)
                elif wasm:
                    if extracted.read(len(WASM_MAGIC)) != WASM_MAGIC:
                        _fail(
                            f"the wasm member is not a WebAssembly module: {name!r}"
                        )
                extracted.close()
    except WorkbenchArchiveError:
        raise
    except (tarfile.TarError, OSError, EOFError, zlib.error) as error:
        raise WorkbenchArchiveError(
            f"unreadable workbench archive: {error}"
        ) from error
    finally:
        if close:
            handle.close()
    for required in REQUIRED_MEMBERS:
        if required not in seen:
            _fail(f"the workbench archive has no {required}")
    if stamp is None:
        _fail(f"the workbench archive has no {METADATA_NAME}")
    for name, size in stamp.asset_sizes:
        if seen.get(name) != size:
            _fail(f"missing or incomplete workbench asset: {name!r}")
    if stamp.asset_sizes:
        listed = dict(stamp.asset_sizes)
        for name in seen:
            if name.startswith("assets/") and name not in listed:
                _fail(f"unlisted workbench asset: {name!r}")
    return stamp


def main(argv: list[str] | None = None) -> int:
    """Command line for the Web release script: stdin archive, JSON stamp."""
    parser = argparse.ArgumentParser(
        prog="workbench_archive.py",
        description="Validate a Web workbench tar.gz from stdin.",
    )
    parser.add_argument(
        "--api-version", required=True, help="the Core API version to require"
    )
    parser.add_argument(
        "--local-control-version",
        required=True,
        help="the Core local-control version to require",
    )
    parser.add_argument(
        "--expected-version",
        default=None,
        help="the release version workbench.json must name",
    )
    args = parser.parse_args(argv)
    try:
        stamp = inspect_workbench_archive(
            sys.stdin.buffer,
            api_version=args.api_version,
            local_control_version=args.local_control_version,
            expected_version=args.expected_version,
        )
    except WorkbenchArchiveError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(json.dumps(stamp.as_document(), sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
