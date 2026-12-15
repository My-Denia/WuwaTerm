"""Installed static Web workbench components.

The Web workbench served by ``wuwaterm-core workbench`` is a static build.
One copy ships beside a frozen Core executable; a user can also install builds
published on the repository's ``web-v*`` release line and choose which one a
later start serves. This module owns that store, the release checks, and the
answer to "which build starts".

Layout under the user's data root (``%LOCALAPPDATA%\\WuwaTerm`` on Windows,
``${XDG_DATA_HOME:-~/.local/share}/wuwaterm`` elsewhere)::

    web-versions/<version>/          # one unpacked, verified build
    web-selection.json               # atomic pointer to one version
    .web-components.lock             # one writer at a time

The store sits beside ``core-data``, never inside it and never beside the
executable: a new Core bundle keeps the installed Web builds, and a new Web
build does not touch the dictionary.

Nothing here runs the Web build or talks to a running workbench. A start reads
the pointer once; an update takes effect on the next start, because the
current process serves the files it opened. A start never reaches the network.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import shutil
import tempfile
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlsplit

from .constants import API_VERSION, LOCAL_CONTROL_VERSION
from .local_data import (
    LocalDataBusyError,
    atomic_write_json,
    user_data_root,
    writer_lock,
)
from .workbench_archive import (
    ENTRY_NAME,
    WASM_NAME,
    WORKBENCH_FORMAT,
    WorkbenchArchiveError,
    inspect_workbench_archive,
    read_workbench_stamp,
)

# The release document written by web/scripts/web-release.mjs.
WEB_RELEASE_FORMAT = "wuwaterm-web-release-v1"
WEB_MANIFEST_NAME = "web-release-manifest.json"
WEB_SUMS_NAME = "SHA256SUMS"
WEB_ARCHIVE_TEMPLATE = "wuwaterm-web-workbench-v{version}.tar.gz"

# The Web release line lives in the Core repository; an update never reads
# another repository.
WEB_REPOSITORY = "My-Denia/WuwaTerm"
WEB_API_ROOT = "https://api.github.com"
# Every hop of a download must stay on GitHub or one of the hosts its release
# assets redirect to. Anything else is refused before a request is sent.
WEB_GITHUB_HOSTS = frozenset(
    {
        "api.github.com",
        "github.com",
        "objects.githubusercontent.com",
        "github-releases.githubusercontent.com",
        "release-assets.githubusercontent.com",
    }
)
REDIRECT_STATUS_CODES = frozenset({301, 302, 303, 307, 308})

# The local store's own document, separate from Core's active.json.
STATE_FORMAT = 1
VERSIONS_DIR_NAME = "web-versions"
SELECTION_FILE_NAME = "web-selection.json"
LOCK_FILE_NAME = ".web-components.lock"

VERSION_RE = re.compile(r"\A(0|[1-9]\d{0,5})\.(0|[1-9]\d{0,5})\.(0|[1-9]\d{0,5})\Z")
SHA256_RE = re.compile(r"\A[0-9a-f]{64}\Z")
WEB_TAG_RE = re.compile(
    r"\Aweb-v((?:0|[1-9]\d{0,5})\.(?:0|[1-9]\d{0,5})\.(?:0|[1-9]\d{0,5}))\Z"
)

# Bounds on one check/update. The per-request caps and the probe limit bound
# the total: a command reads at most MAX_RELEASE_PAGES listing pages, probes
# at most MAX_RELEASE_PROBES releases, and downloads at most one archive per
# probed release, each below MAX_ARCHIVE_BYTES.
RELEASES_PER_PAGE = 30
MAX_RELEASE_PAGES = 3
MAX_RELEASE_PROBES = 8
MAX_API_BYTES = 8 * 1024 * 1024
MAX_MANIFEST_BYTES = 1024 * 1024
MAX_SUMS_BYTES = 1024 * 1024
MAX_ARCHIVE_BYTES = 128 * 1024 * 1024


class WebComponentError(RuntimeError):
    """An installed Web workbench or a release document is not usable."""


class WebComponentBusyError(WebComponentError):
    """Another writer owns the Web component store right now."""


class WorkbenchIncompatible(WebComponentError):
    """A release speaks another protocol; the next candidate may fit."""


# --------------------------------------------------------------------------
# Versions, paths and selection
# --------------------------------------------------------------------------


def parse_version(value: object) -> tuple[int, int, int] | None:
    """One stable ``X.Y.Z`` version, or ``None``.

    A prerelease or a suffix is not a version this module selects: the Web
    release line may publish one, but an automatic update only picks a stable
    build.
    """
    if not isinstance(value, str):
        return None
    match = VERSION_RE.fullmatch(value)
    if match is None:
        return None
    return tuple(int(part) for part in match.groups())  # type: ignore[return-value]


def format_version(version: tuple[int, int, int]) -> str:
    return ".".join(str(part) for part in version)


def stable_web_version(tag: object) -> str | None:
    """The version of a stable ``web-vX.Y.Z`` tag, or ``None``."""
    if not isinstance(tag, str):
        return None
    match = WEB_TAG_RE.fullmatch(tag)
    return match.group(1) if match else None


def web_state_dir() -> Path:
    """The user's Web component root, beside core-data and independent of it."""
    return user_data_root()


def versions_dir(state_dir: str | Path) -> Path:
    return Path(state_dir) / VERSIONS_DIR_NAME


def selection_path(state_dir: str | Path) -> Path:
    return Path(state_dir) / SELECTION_FILE_NAME


def _state_dir(value: str | Path | None) -> Path:
    return Path(value) if value is not None else web_state_dir()


def read_selection_version(state_dir: str | Path) -> str | None:
    """The version the pointer names, or ``None`` for absent/invalid."""
    try:
        data = selection_path(state_dir).read_text(encoding="utf-8")
    except OSError:
        return None
    try:
        document = json.loads(data)
    except ValueError:
        return None
    if not isinstance(document, dict) or document.get("format") != STATE_FORMAT:
        return None
    version = document.get("version")
    return version if parse_version(version) is not None else None


def write_selection_version(state_dir: str | Path, version: str) -> None:
    parsed = parse_version(version)
    if parsed is None:
        raise WebComponentError(f"not a stable Web workbench version: {version!r}")
    atomic_write_json(
        selection_path(state_dir),
        {"format": STATE_FORMAT, "version": format_version(parsed)},
    )


def clear_selection(state_dir: str | Path) -> bool:
    """Forget the pointer; returns whether one existed."""
    path = selection_path(state_dir)
    existed = path.exists()
    with contextlib.suppress(FileNotFoundError):
        path.unlink()
    return existed


def installed_problem(
    root: str | Path, *, expected_version: str | None = None
) -> str | None:
    """Why ``root`` cannot be served, or ``None`` when it is a complete build.

    Cheap enough for a start: one metadata read and one existence check for
    the WASM kernel. The full archive checks belong to installation.
    """
    path = Path(root)
    if not path.is_dir() or path.is_symlink():
        return "the version directory is missing"
    entry = path / ENTRY_NAME
    if not entry.is_file() or entry.is_symlink():
        return f"{ENTRY_NAME} is missing"
    try:
        read_workbench_stamp(path, expected_version=expected_version)
    except WorkbenchArchiveError as exc:
        return str(exc)
    if not (path / WASM_NAME).is_file():
        return "the WASM kernel is missing"
    return None


def installed_versions(state_dir: str | Path | None = None) -> list[dict[str, Any]]:
    """Every version directory, with the reason it cannot be served."""
    root = versions_dir(_state_dir(state_dir))
    try:
        entries = sorted(entry for entry in root.iterdir() if entry.is_dir())
    except OSError:
        return []
    found: list[dict[str, Any]] = []
    for entry in entries:
        if entry.is_symlink():
            continue
        version = entry.name if parse_version(entry.name) is not None else None
        problem = (
            installed_problem(entry, expected_version=version)
            if version is not None
            else "the directory name is not a version"
        )
        found.append(
            {"version": version or entry.name, "path": str(entry), "problem": problem}
        )
    return found


def _builtin_version(builtin: str | Path) -> str | None:
    try:
        return read_workbench_stamp(Path(builtin)).version
    except WorkbenchArchiveError:
        return None


@dataclass(frozen=True)
class WorkbenchResolution:
    """Which static build a workbench start serves, and why."""

    path: Path
    version: str | None
    source: str
    note: str | None = None


def resolve_workbench_dir(
    explicit: str | Path | None,
    builtin: str | Path,
    *,
    state_dir: str | Path | None = None,
) -> WorkbenchResolution:
    """Choose the static build for a start, without touching the network.

    An explicit ``--web-dir`` always wins and keeps the caller's original
    entry check. Otherwise a selected installed version is used only when it
    is complete, speaks this Core's protocol, and is not older than the
    built-in build; anything else falls back to the built-in directory with a
    note. The current process is never changed after this decision.
    """
    builtin_path = Path(builtin)
    if explicit is not None:
        path = Path(explicit)
        try:
            version = read_workbench_stamp(path).version
        except WorkbenchArchiveError:
            version = None
        return WorkbenchResolution(path=path, version=version, source="--web-dir")

    builtin_version = _builtin_version(builtin_path)
    state = _state_dir(state_dir)
    selected = read_selection_version(state)
    if selected is None:
        return WorkbenchResolution(
            path=builtin_path, version=builtin_version, source="built-in"
        )

    selected_path = versions_dir(state) / selected
    problem = installed_problem(selected_path, expected_version=selected)
    if problem is not None:
        return WorkbenchResolution(
            path=builtin_path,
            version=builtin_version,
            source="built-in",
            note=(
                f"the selected Web workbench {selected} is unusable ({problem}); "
                "using the built-in one"
            ),
        )
    selected_key = parse_version(selected)
    builtin_key = parse_version(builtin_version) if builtin_version else None
    if selected_key is not None and builtin_key is not None and selected_key < builtin_key:
        return WorkbenchResolution(
            path=builtin_path,
            version=builtin_version,
            source="built-in",
            note=(
                f"the selected Web workbench {selected} is older than the "
                f"built-in {builtin_version}; not downgrading"
            ),
        )
    return WorkbenchResolution(
        path=selected_path, version=selected, source="installed"
    )


# --------------------------------------------------------------------------
# Release documents
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class WorkbenchRelease:
    """The workbench record of one Web release manifest."""

    archive: str
    size: int
    sha256: str
    format: str
    version: str
    api_version: str
    local_control_version: str


@dataclass(frozen=True)
class WebReleaseManifest:
    version: str
    release_tag: str
    workbench: WorkbenchRelease


def parse_release_manifest(
    data: bytes, *, expected_version: str | None = None
) -> WebReleaseManifest:
    """Validate ``web-release-manifest.json`` and return its workbench record."""
    if len(data) > MAX_MANIFEST_BYTES:
        raise WebComponentError("the Web release manifest is too large")
    try:
        document = json.loads(data)
    except ValueError as exc:
        raise WebComponentError("the Web release manifest is not valid JSON") from exc
    if not isinstance(document, dict):
        raise WebComponentError("the Web release manifest is not a JSON object")
    if document.get("format") != WEB_RELEASE_FORMAT:
        raise WebComponentError("the Web release manifest has an unknown format")
    version = document.get("version")
    if parse_version(version) is None:
        raise WebComponentError(
            f"the Web release manifest has an invalid version: {version!r}"
        )
    assert isinstance(version, str)
    if expected_version is not None and version != expected_version:
        raise WebComponentError(
            f"the Web release manifest names version {version}, "
            f"expected {expected_version}"
        )
    tag = document.get("release_tag")
    if tag != f"web-v{version}":
        raise WebComponentError(
            f"the Web release manifest names tag {tag!r}, expected web-v{version}"
        )
    workbench = document.get("workbench")
    if not isinstance(workbench, dict):
        raise WebComponentError("the Web release manifest has no workbench record")
    archive = workbench.get("archive")
    expected_archive = WEB_ARCHIVE_TEMPLATE.format(version=version)
    if archive != expected_archive:
        raise WebComponentError(
            f"the workbench archive is {archive!r}, expected {expected_archive!r}"
        )
    size = workbench.get("size")
    if (
        isinstance(size, bool)
        or not isinstance(size, int)
        or size <= 0
        or size > MAX_ARCHIVE_BYTES
    ):
        raise WebComponentError(
            f"the workbench archive size is not a positive bounded integer: {size!r}"
        )
    sha256 = workbench.get("sha256")
    if not isinstance(sha256, str) or SHA256_RE.fullmatch(sha256) is None:
        raise WebComponentError("the workbench archive digest is not a SHA-256")
    fields: dict[str, str] = {}
    for field in ("format", "version", "api_version", "local_control_version"):
        value = workbench.get(field)
        if not isinstance(value, str) or not value:
            raise WebComponentError(f"the workbench {field} is missing")
        fields[field] = value
    if fields["version"] != version:
        raise WebComponentError(
            f"the workbench version is {fields['version']}, expected {version}"
        )
    assert isinstance(archive, str)
    return WebReleaseManifest(
        version=version,
        release_tag=f"web-v{version}",
        workbench=WorkbenchRelease(
            archive=archive,
            size=size,
            sha256=sha256,
            format=fields["format"],
            version=fields["version"],
            api_version=fields["api_version"],
            local_control_version=fields["local_control_version"],
        ),
    )


def check_workbench_protocol(manifest: WebReleaseManifest) -> None:
    """Refuse a release this Core cannot serve, before its archive is read.

    The release manifest already carries the workbench stamp, so this is the
    cheap probe: an incompatible release is skipped and the next one tried,
    without downloading a whole archive.
    """
    workbench = manifest.workbench
    if workbench.format != WORKBENCH_FORMAT:
        raise WorkbenchIncompatible(
            f"the Web workbench {manifest.version} has format "
            f"{workbench.format!r}, not {WORKBENCH_FORMAT!r}"
        )
    if workbench.api_version != API_VERSION:
        raise WorkbenchIncompatible(
            f"the Web workbench {manifest.version} speaks API "
            f"{workbench.api_version!r}, not {API_VERSION!r}"
        )
    if workbench.local_control_version != LOCAL_CONTROL_VERSION:
        raise WorkbenchIncompatible(
            f"the Web workbench {manifest.version} speaks local control "
            f"{workbench.local_control_version!r}, not {LOCAL_CONTROL_VERSION!r}"
        )


def parse_sums(data: bytes) -> dict[str, str]:
    """Parse ``SHA256SUMS`` (one ``<digest>  <name>`` pair per line)."""
    if len(data) > MAX_SUMS_BYTES:
        raise WebComponentError("SHA256SUMS is too large")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise WebComponentError("SHA256SUMS is not UTF-8") from exc
    entries: dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        parts = line.split()
        if len(parts) != 2:
            raise WebComponentError(f"malformed SHA256SUMS line: {line!r}")
        digest, name = parts
        if SHA256_RE.fullmatch(digest) is None:
            raise WebComponentError(f"malformed SHA256SUMS digest: {line!r}")
        if name in entries:
            raise WebComponentError(f"duplicate SHA256SUMS entry: {name!r}")
        entries[name] = digest
    return entries


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# --------------------------------------------------------------------------
# Installation
# --------------------------------------------------------------------------


def install_workbench(
    archive_path: str | Path,
    *,
    version: str,
    state_dir: str | Path | None = None,
) -> Path:
    """Unpack one verified archive into its version directory, never in place.

    The archive is validated and unpacked in one forward pass into a sibling
    staging directory, checked again, and only then renamed onto
    ``web-versions/<version>``. An existing version directory is reused when
    it is complete and refused - not deleted or overwritten - when it is not;
    old versions are never removed.
    """
    parsed = parse_version(version)
    if parsed is None:
        raise WebComponentError(f"not a stable Web workbench version: {version!r}")
    normalized = format_version(parsed)
    state = _state_dir(state_dir)
    root = versions_dir(state)
    root.mkdir(parents=True, exist_ok=True)
    target = root / normalized
    if target.exists() or target.is_symlink():
        problem = installed_problem(target, expected_version=normalized)
        if problem is None:
            return target
        raise WebComponentError(
            f"the installed Web workbench {normalized} is unusable ({problem}); "
            f"remove {target} to reinstall it"
        )

    staging = Path(tempfile.mkdtemp(prefix=f".{normalized}.", dir=root))
    try:
        try:
            stamp = inspect_workbench_archive(
                archive_path,
                extract_to=staging,
                expected_version=normalized,
            )
        except WorkbenchArchiveError as exc:
            raise WebComponentError(str(exc)) from exc
        if stamp.version != normalized:
            raise WebComponentError(
                f"the Web archive names version {stamp.version}, "
                f"expected {normalized}"
            )
        problem = installed_problem(staging, expected_version=normalized)
        if problem is not None:
            raise WebComponentError(
                f"the unpacked Web workbench is incomplete: {problem}"
            )
        try:
            os.replace(staging, target)
        except OSError as exc:
            raise WebComponentError(
                f"could not publish the Web workbench {normalized}: {exc}"
            ) from exc
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    return target


# --------------------------------------------------------------------------
# GitHub: bounded discovery and download
# --------------------------------------------------------------------------


def _validate_github_url(url: object) -> str:
    """One HTTPS URL on GitHub or a host its assets redirect to."""
    if not isinstance(url, str) or not url or url != url.strip():
        raise WebComponentError("the GitHub URL is empty or padded")
    if any(character.isspace() or ord(character) < 0x20 for character in url):
        raise WebComponentError("the GitHub URL contains whitespace or controls")
    parsed = urlsplit(url)
    if parsed.scheme != "https":
        raise WebComponentError(f"refusing a non-HTTPS GitHub URL: {url!r}")
    if parsed.username is not None or parsed.password is not None:
        raise WebComponentError("refusing a GitHub URL with credentials")
    try:
        port = parsed.port
    except ValueError as exc:
        raise WebComponentError(f"the GitHub URL has an invalid port: {url!r}") from exc
    if port not in (None, 443):
        raise WebComponentError(f"the GitHub URL has a non-HTTPS port: {url!r}")
    host = (parsed.hostname or "").lower()
    if host not in WEB_GITHUB_HOSTS:
        raise WebComponentError(
            f"refusing a download from {host or 'an unnamed host'!r}; "
            "only GitHub and its release asset hosts are allowed"
        )
    if any(segment == ".." for segment in parsed.path.split("/")):
        raise WebComponentError(f"the GitHub URL has a traversal segment: {url!r}")
    return url


def _validate_asset_url(url: object, *, tag: str, name: str) -> str:
    """Bind one release asset to the fixed repository, tag and file name."""
    checked = _validate_github_url(url)
    parsed = urlsplit(checked)
    expected = f"/{WEB_REPOSITORY}/releases/download/{tag}/{name}"
    if (
        (parsed.hostname or "").lower() != "github.com"
        or parsed.path != expected
        or parsed.query
        or parsed.fragment
    ):
        raise WebComponentError(
            f"the release asset {name!r} does not come from the fixed "
            f"https://github.com/{WEB_REPOSITORY} release"
        )
    return checked


def _raise_for_github(response: Any) -> None:
    """Turn a GitHub answer into an explicit error, never a generic one."""
    if response.status_code == 200:
        return
    remaining = response.headers.get("x-ratelimit-remaining")
    reset = response.headers.get("x-ratelimit-reset", "")
    rate_limited = response.status_code == 429 or (
        response.status_code == 403
        and (remaining == "0" or "retry-after" in response.headers)
    )
    status = response.status_code
    response.close()
    if rate_limited:
        retry = ""
        if reset.isdigit():
            moment = datetime.fromtimestamp(int(reset), tz=timezone.utc)
            retry = f"; retry after {moment.strftime('%Y-%m-%d %H:%M:%S UTC')}"
        raise WebComponentError(f"GitHub rate limit reached{retry}")
    raise WebComponentError(f"GitHub answered HTTP {status}")


def _open_github(client: Any, url: str, *, headers: Mapping[str, str] | None = None) -> Any:
    """GET one GitHub URL, following only allowlisted HTTPS redirects."""
    from .data_source import MAX_HTTP_REDIRECTS, validate_redirect_url

    current = _validate_github_url(url)
    for hop in range(MAX_HTTP_REDIRECTS + 1):
        try:
            response = client.send(
                client.build_request("GET", current, headers=headers), stream=True
            )
        except Exception as exc:  # noqa: BLE001 - httpx errors vary by transport
            raise WebComponentError(f"could not reach GitHub: {exc}") from exc
        if response.status_code in REDIRECT_STATUS_CODES:
            location = response.headers.get("location")
            response.close()
            if not location:
                raise WebComponentError("a GitHub redirect has no Location header")
            if hop == MAX_HTTP_REDIRECTS:
                raise WebComponentError("too many GitHub redirects")
            current = _validate_github_url(
                validate_redirect_url(current, location.strip())
            )
            continue
        _raise_for_github(response)
        return response
    raise WebComponentError("too many GitHub redirects")


def _download_bytes(
    client: Any,
    url: str,
    *,
    limit: int,
    headers: Mapping[str, str] | None = None,
) -> bytes:
    response = _open_github(client, url, headers=headers)
    try:
        declared = response.headers.get("content-length", "")
        if declared.isdigit() and int(declared) > limit:
            raise WebComponentError(f"the GitHub response is larger than {limit} bytes")
        chunks = bytearray()
        try:
            for chunk in response.iter_bytes():
                if len(chunks) + len(chunk) > limit:
                    raise WebComponentError(
                        f"the GitHub response is larger than {limit} bytes"
                    )
                chunks.extend(chunk)
        except WebComponentError:
            raise
        except Exception as exc:  # noqa: BLE001 - transport errors vary
            raise WebComponentError(f"the GitHub download failed: {exc}") from exc
        return bytes(chunks)
    finally:
        response.close()


def _download_to_file(client: Any, url: str, target: Path, *, limit: int) -> tuple[str, int]:
    response = _open_github(client, url)
    digest = hashlib.sha256()
    size = 0
    try:
        declared = response.headers.get("content-length", "")
        if declared.isdigit() and int(declared) > limit:
            raise WebComponentError(f"the GitHub asset is larger than {limit} bytes")
        with open(target, "wb") as sink:
            try:
                for chunk in response.iter_bytes():
                    size += len(chunk)
                    if size > limit:
                        raise WebComponentError(
                            f"the GitHub asset is larger than {limit} bytes"
                        )
                    digest.update(chunk)
                    sink.write(chunk)
            except WebComponentError:
                raise
            except Exception as exc:  # noqa: BLE001 - transport errors vary
                raise WebComponentError(
                    f"the GitHub download failed: {exc}"
                ) from exc
            sink.flush()
            os.fsync(sink.fileno())
    finally:
        response.close()
    return digest.hexdigest(), size


def _api_json(client: Any, url: str) -> object:
    # Only the API answers JSON; release assets must not receive this Accept.
    data = _download_bytes(
        client,
        _validate_github_url(url),
        limit=MAX_API_BYTES,
        headers={"Accept": "application/vnd.github+json"},
    )
    try:
        return json.loads(data)
    except ValueError as exc:
        raise WebComponentError("GitHub returned invalid JSON") from exc


def _release_records(client: Any) -> dict[str, dict[str, Any]]:
    """Stable Web releases on the fixed repository, newest pages first.

    Pages are bounded; a release list is newest first by publication time,
    not by version, so every fetched page is collected and versions are
    ordered numerically afterwards.
    """
    found: dict[str, dict[str, Any]] = {}
    for page in range(1, MAX_RELEASE_PAGES + 1):
        url = (
            f"{WEB_API_ROOT}/repos/{WEB_REPOSITORY}/releases"
            f"?per_page={RELEASES_PER_PAGE}&page={page}"
        )
        data = _api_json(client, url)
        if not isinstance(data, list):
            raise WebComponentError("GitHub returned an unexpected release list")
        if not data:
            break
        for release in data:
            if not isinstance(release, dict):
                continue
            version = stable_web_version(release.get("tag_name"))
            if version is None:
                continue
            if release.get("draft") is True or release.get("prerelease") is True:
                continue
            found.setdefault(version, release)
        if len(data) < RELEASES_PER_PAGE:
            break
    return found


def _release_assets(release: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    assets = release.get("assets")
    if not isinstance(assets, list):
        raise WebComponentError("the Web release has no asset list")
    by_name: dict[str, dict[str, Any]] = {}
    for asset in assets:
        if not isinstance(asset, dict):
            continue
        name = asset.get("name")
        if not isinstance(name, str) or not name:
            continue
        if asset.get("state") not in (None, "uploaded"):
            # An asset still uploading has a name but no usable bytes.
            continue
        if name in by_name:
            raise WebComponentError(f"the Web release publishes {name!r} twice")
        by_name[name] = asset
    return by_name


@dataclass(frozen=True)
class ProbedRelease:
    """One release whose manifest and checksum file agree with each other."""

    manifest: WebReleaseManifest
    tag: str
    archive_url: str


def _probe_release(
    client: Any, release: Mapping[str, Any], *, version: str
) -> ProbedRelease:
    """Read one release's manifest and SHA256SUMS; no archive is downloaded."""
    tag = f"web-v{version}"
    assets = _release_assets(release)
    archive_name = WEB_ARCHIVE_TEMPLATE.format(version=version)
    required = (WEB_MANIFEST_NAME, WEB_SUMS_NAME, archive_name)
    missing = [name for name in required if name not in assets]
    if missing:
        raise WebComponentError(
            f"the Web release {tag} is missing {', '.join(missing)}"
        )

    urls = {
        name: _validate_asset_url(
            assets[name].get("browser_download_url"), tag=tag, name=name
        )
        for name in required
    }
    manifest_bytes = _download_bytes(
        client, urls[WEB_MANIFEST_NAME], limit=MAX_MANIFEST_BYTES
    )
    sums_bytes = _download_bytes(client, urls[WEB_SUMS_NAME], limit=MAX_SUMS_BYTES)
    manifest = parse_release_manifest(manifest_bytes, expected_version=version)
    # Protocol first: an incompatible release is skipped before its archive.
    check_workbench_protocol(manifest)
    sums = parse_sums(sums_bytes)
    for name, payload in (
        (WEB_MANIFEST_NAME, manifest_bytes),
        (WEB_SUMS_NAME, sums_bytes),
    ):
        declared = assets[name].get("size")
        if (
            isinstance(declared, int)
            and not isinstance(declared, bool)
            and declared != len(payload)
        ):
            raise WebComponentError(
                f"the published {name} size differs from its bytes"
            )
    if sums.get(WEB_MANIFEST_NAME) != sha256_bytes(manifest_bytes):
        raise WebComponentError(
            "the Web release manifest's own digest differs from SHA256SUMS"
        )
    if sums.get(manifest.workbench.archive) != manifest.workbench.sha256:
        raise WebComponentError(
            "the workbench archive digest differs between "
            "web-release-manifest.json and SHA256SUMS"
        )
    asset_size = assets[archive_name].get("size")
    if isinstance(asset_size, int) and not isinstance(asset_size, bool):
        if asset_size != manifest.workbench.size:
            raise WebComponentError(
                "the published workbench archive size differs from "
                "web-release-manifest.json"
            )
    return ProbedRelease(manifest=manifest, tag=tag, archive_url=urls[archive_name])


def _latest_candidates(
    records: Mapping[str, Mapping[str, Any]], floor: str
) -> list[str]:
    """Versions above ``floor``, newest first (numeric, no downgrade)."""
    floor_key = parse_version(floor)
    assert floor_key is not None
    above = []
    for version in records:
        key = parse_version(version)
        if key is not None and key > floor_key:
            above.append(version)
    return sorted(
        above, key=lambda version: parse_version(version) or (0, 0, 0), reverse=True
    )


def _probe_candidates(
    client: Any, floor: str
) -> Iterator[tuple[str, ProbedRelease | None]]:
    """Newest first: each candidate version and its probe, or ``None``.

    ``None`` means the release speaks another protocol and can be skipped.
    Every other failure propagates; a network or release defect is not a
    reason to keep trying older versions.
    """
    records = _release_records(client)
    for version in _latest_candidates(records, floor)[:MAX_RELEASE_PROBES]:
        try:
            probed = _probe_release(client, records[version], version=version)
        except WorkbenchIncompatible:
            yield version, None
            continue
        yield version, probed


def _floor_version(builtin: str | Path, state: Path) -> str:
    """The lowest version an automatic update may pick.

    The built-in build and a usable selected build are both floors: an update
    never replaces a newer running build with an older release.
    """
    versions = [_builtin_version(builtin)]
    selected = read_selection_version(state)
    if selected is not None:
        problem = installed_problem(
            versions_dir(state) / selected, expected_version=selected
        )
        if problem is None:
            versions.append(selected)
    known = [version for version in versions if version is not None]
    if not known:
        return "0.0.0"
    return max(known, key=lambda version: parse_version(version) or (0, 0, 0))


def _github_client() -> Any:
    import httpx

    # No Accept here: only the API requests carry the JSON media type.
    return httpx.Client(
        timeout=30.0, headers={"User-Agent": "wuwaterm-core-web-updater"}
    )


def _fetch_archive(
    client: Any, probed: ProbedRelease, *, state: Path
) -> Path:
    """Download one archive and prove its size and digest before unpacking."""
    state.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(
        prefix=".web-download-", suffix=".tar.gz", dir=state
    )
    os.close(descriptor)
    path = Path(temporary)
    try:
        digest, size = _download_to_file(
            client,
            probed.archive_url,
            path,
            limit=probed.manifest.workbench.size,
        )
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    if size != probed.manifest.workbench.size:
        path.unlink(missing_ok=True)
        raise WebComponentError(
            f"the downloaded archive is {size} bytes, "
            f"expected {probed.manifest.workbench.size}"
        )
    if digest != probed.manifest.workbench.sha256:
        path.unlink(missing_ok=True)
        raise WebComponentError(
            "the downloaded archive digest differs from the release manifest"
        )
    return path


# --------------------------------------------------------------------------
# Commands behind ``wuwaterm-core web ...``
# --------------------------------------------------------------------------


def status_document(
    *, web_dir: str | Path, state_dir: str | Path | None = None
) -> dict[str, Any]:
    """The local store, without the network."""
    state = _state_dir(state_dir)
    builtin = Path(web_dir)
    resolution = resolve_workbench_dir(None, builtin, state_dir=state)
    return {
        "state_dir": str(state),
        "builtin": {"path": str(builtin), "version": _builtin_version(builtin)},
        "selected": read_selection_version(state),
        "installed": installed_versions(state),
        "active": {
            "path": str(resolution.path),
            "version": resolution.version,
            "source": resolution.source,
        },
        "note": resolution.note,
    }


def check_update(
    *, web_dir: str | Path, state_dir: str | Path | None = None
) -> dict[str, Any]:
    """Find the newest compatible published Web release; installs nothing."""
    state = _state_dir(state_dir)
    floor = _floor_version(Path(web_dir), state)
    incompatible: list[str] = []
    with _github_client() as client:
        for version, probed in _probe_candidates(client, floor):
            if probed is None:
                incompatible.append(version)
                continue
            return {
                "current": floor,
                "available": version,
                "archive": probed.manifest.workbench.archive,
                "sha256": probed.manifest.workbench.sha256,
            }
    return {"current": floor, "available": None, "incompatible": incompatible}


def update_workbench(
    *, web_dir: str | Path, state_dir: str | Path | None = None
) -> dict[str, Any]:
    """Download, verify and select the newest compatible Web release.

    Only a protocol mismatch skips a release. A network, rate-limit or local
    failure ends the command with its own error instead of being retried
    against older releases.
    """
    state = _state_dir(state_dir)
    with _write_lock(state):
        floor = _floor_version(Path(web_dir), state)
        incompatible: list[str] = []
        with _github_client() as client:
            for version, probed in _probe_candidates(client, floor):
                if probed is None:
                    incompatible.append(version)
                    continue
                installed = versions_dir(state) / version
                if installed_problem(installed, expected_version=version) is None:
                    write_selection_version(state, version)
                    return {
                        "current": floor,
                        "version": version,
                        "action": "selected",
                        "path": str(installed),
                    }
                archive = _fetch_archive(client, probed, state=state)
                try:
                    target = install_workbench(
                        archive, version=version, state_dir=state
                    )
                finally:
                    archive.unlink(missing_ok=True)
                write_selection_version(state, version)
                return {
                    "current": floor,
                    "version": version,
                    "action": "installed",
                    "path": str(target),
                }
    return {
        "current": floor,
        "version": None,
        "action": "incompatible" if incompatible else "up-to-date",
    }


def select_version(
    version: str,
    *,
    web_dir: str | Path,
    state_dir: str | Path | None = None,
) -> Path:
    """Point later starts at one installed, usable, not-older version."""
    parsed = parse_version(version)
    if parsed is None:
        raise WebComponentError(f"not a stable Web workbench version: {version!r}")
    normalized = format_version(parsed)
    state = _state_dir(state_dir)
    with _write_lock(state):
        root = versions_dir(state) / normalized
        problem = installed_problem(root, expected_version=normalized)
        if problem is not None:
            raise WebComponentError(
                f"the Web workbench {normalized} is not installed or is "
                f"unusable ({problem})"
            )
        builtin_version = _builtin_version(Path(web_dir))
        builtin_key = parse_version(builtin_version) if builtin_version else None
        if builtin_key is not None and parsed < builtin_key:
            raise WebComponentError(
                f"the built-in Web workbench {builtin_version} is newer than "
                f"{normalized}; selecting it would not start "
                "(pass --web-dir to serve it explicitly)"
            )
        write_selection_version(state, normalized)
    return root


def restore_builtin(*, state_dir: str | Path | None = None) -> bool:
    """Forget the selection so starts use the built-in build; keeps versions."""
    state = _state_dir(state_dir)
    with _write_lock(state):
        return clear_selection(state)


@contextlib.contextmanager
def _write_lock(state: Path) -> Iterator[None]:
    try:
        with writer_lock(state, lock_name=LOCK_FILE_NAME):
            yield
    except LocalDataBusyError as exc:
        raise WebComponentBusyError(
            "another Web component update is running"
        ) from exc


# --------------------------------------------------------------------------
# Text output for the CLI
# --------------------------------------------------------------------------


def _source_line(resolution: Mapping[str, Any] | WorkbenchResolution) -> str:
    if isinstance(resolution, WorkbenchResolution):
        version, source = resolution.version, resolution.source
    else:
        raw_version = resolution.get("version")
        version = raw_version if isinstance(raw_version, str) else None
        raw_source = resolution.get("source")
        source = raw_source if isinstance(raw_source, str) else "unknown"
    return f"{version or 'unknown'} ({source})"


def render_status(document: Mapping[str, Any]) -> str:
    lines = [f"State:     {document['state_dir']}"]
    builtin = document.get("builtin") or {}
    lines.append(
        f"Built-in:  {builtin.get('version') or 'unknown'} ({builtin.get('path')})"
    )
    lines.append(f"Selected:  {document.get('selected') or 'none'}")
    installed = document.get("installed") or []
    if installed:
        rendered = ", ".join(
            f"{entry['version']}{' (unusable)' if entry.get('problem') else ''}"
            for entry in installed
        )
        lines.append(f"Installed: {rendered}")
    else:
        lines.append("Installed: none")
    active = document.get("active") or {}
    lines.append(f"Active:    {_source_line(active)}")
    if document.get("note"):
        lines.append(f"Note:      {document['note']}")
    return "\n".join(lines)


def render_check(document: Mapping[str, Any]) -> str:
    if document.get("available"):
        return (
            f"Web update available: {document['available']} "
            f"(current {document['current']})."
        )
    if document.get("incompatible"):
        return (
            "No published Web workbench release is compatible with this Core "
            f"(current {document['current']})."
        )
    return f"The Web workbench is up to date ({document['current']})."


def render_update(document: Mapping[str, Any]) -> str:
    action = document.get("action")
    version = document.get("version")
    if action == "installed":
        return (
            f"Installed and selected Web workbench {version}; "
            "it starts on the next run."
        )
    if action == "selected":
        return (
            f"Web workbench {version} was already installed; "
            "selected it for the next run."
        )
    if action == "incompatible":
        return (
            "No published Web workbench release is compatible with this Core "
            f"(current {document.get('current')})."
        )
    return f"The Web workbench is up to date ({document.get('current')})."
