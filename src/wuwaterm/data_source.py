"""Sparse Git and zero-Git HTTP source management for WutheringData."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urljoin, urlsplit

from .constants import (
    ARIKATSU_REQUIRED_SOURCE_FILES as ARIKATSU_REQUIRED_SOURCE_FILES,
    HTTP_SOURCE_METADATA_FILENAME as HTTP_SOURCE_METADATA_FILENAME,
    WUTHERINGDATA_REPO,
    SourceProfile,
    get_source_profile,
)

if TYPE_CHECKING:
    import httpx

HTTP_SOURCE_METADATA_FORMAT_VERSION = 1
DEFAULT_RAW_BASE_URL_PREFIX = (
    "https://raw.githubusercontent.com/Arikatsu/WutheringWaves_Data"
)
DEFAULT_HTTP_MAX_FILE_BYTES = 128 * 1024 * 1024
MAX_HTTP_REDIRECTS = 5
_REDIRECT_STATUS_CODES = frozenset({301, 302, 303, 307, 308})
_COMMIT_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_HASH_CHUNK_BYTES = 64 * 1024
_GITHUB_REPO_RE = re.compile(r"^https://github\.com/([^/]+)/([^/]+?)(?:\.git)?$")


# Fixed, non-sensitive classifications of a pinned-source failure. The
# managed local runtime renders these instead of the exception message, which
# may quote an upstream response, a URL, a local path or credentials.
SOURCE_FAILURE_TIMEOUT = "timeout"
SOURCE_FAILURE_CONNECTION = "connection"
SOURCE_FAILURE_TRANSFER = "transfer_interrupted"
SOURCE_FAILURE_HTTP = "http_status"
SOURCE_FAILURE_DATA_VALIDATION = "data_validation"

SOURCE_FAILURE_REASONS = frozenset(
    {
        SOURCE_FAILURE_TIMEOUT,
        SOURCE_FAILURE_CONNECTION,
        SOURCE_FAILURE_TRANSFER,
        SOURCE_FAILURE_HTTP,
        SOURCE_FAILURE_DATA_VALIDATION,
    }
)

_SOURCE_FAILURE_LABELS = {
    SOURCE_FAILURE_TIMEOUT: "download timed out",
    SOURCE_FAILURE_CONNECTION: "could not connect to the download server",
    SOURCE_FAILURE_TRANSFER: "download was interrupted",
    SOURCE_FAILURE_DATA_VALIDATION: "downloaded data failed validation",
}


def _validated_http_status(value: object) -> int | None:
    """An HTTP status code, or ``None`` for anything that is not one."""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    if not 100 <= value <= 599:
        return None
    return value


class DataSourceError(RuntimeError):
    """A data source operation failed.

    ``reason``, ``http_status`` and ``resource`` are a fixed, non-sensitive
    classification that a client-facing surface may render. They are
    validated here and never derived from the exception message:
    ``resource`` survives only when it is a member of the pinned manifest,
    and ``http_status`` only for a numeric code on an HTTP failure.
    """

    def __init__(
        self,
        message: str,
        *,
        reason: str | None = None,
        http_status: int | None = None,
        resource: str | None = None,
    ) -> None:
        super().__init__(message)
        self.reason = (
            reason
            if isinstance(reason, str) and reason in SOURCE_FAILURE_REASONS
            else None
        )
        self.http_status = (
            _validated_http_status(http_status)
            if self.reason == SOURCE_FAILURE_HTTP
            else None
        )
        self.resource = (
            resource
            if isinstance(resource, str)
            and resource in ARIKATSU_REQUIRED_SOURCE_FILES
            else None
        )


def source_failure_reason(exc: BaseException) -> str | None:
    """The validated ``SOURCE_FAILURE_REASONS`` member for ``exc``, or ``None``.

    This is the one validation both renderings share: the reason is read
    only from the classification validated on the exception itself, never
    from its English message, so an unclassified failure - or one whose
    fields were tampered with after construction - has no reason.
    """
    if not isinstance(exc, DataSourceError):
        return None
    reason = exc.reason
    if isinstance(reason, str) and reason in SOURCE_FAILURE_REASONS:
        return reason
    return None


def describe_source_failure(exc: BaseException) -> str | None:
    """Fixed, non-sensitive text for a classified source failure, if any.

    The exception message is deliberately never used: it may contain a URL, a
    server response, a local path or credentials. Unknown or unclassified
    failures return ``None`` so the caller keeps its generic text.
    """
    if not isinstance(exc, DataSourceError):
        return None
    reason = source_failure_reason(exc)
    if reason is None:
        return None
    if reason == SOURCE_FAILURE_HTTP:
        status = _validated_http_status(exc.http_status)
        label = (
            f"download failed with HTTP {status}"
            if status is not None
            else "download failed with an HTTP error"
        )
    else:
        label = _SOURCE_FAILURE_LABELS[reason]
    resource = exc.resource
    if isinstance(resource, str) and resource in ARIKATSU_REQUIRED_SOURCE_FILES:
        label = f"{label} ({resource})"
    return f"DataSourceError: {label}"


@dataclass(frozen=True)
class SourceProvenance:
    """Observed source identity written into a generated dictionary."""

    profile: str
    repo_url: str
    commit: str
    game_version: str
    resource_version: str
    changelist: str


_VERSION_PATTERNS = {
    "game_version": re.compile(r"^>\s*Game Version:\s*(\S+)\s*$"),
    "resource_version": re.compile(r"^>\s*Resource Version:\s*(\S+)\s*$"),
    "changelist": re.compile(r"^>\s*Changelist:\s*(\d+)\s*$"),
}
_TRAILING_HTML_BREAK = re.compile(r"\s*</?br\s*/?>\s*$", re.IGNORECASE)


def parse_source_version(path: str | Path) -> dict[str, str]:
    version_path = Path(path)
    try:
        lines = version_path.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        raise DataSourceError(f"cannot read source version file {version_path}: {exc}") from exc

    values: dict[str, str] = {}
    for raw_line in lines:
        # The upstream README currently terminates its version lines with the
        # non-standard but harmless ``</br>`` spelling. Strip only one trailing
        # HTML break; all field names and values remain exact-match checked.
        line = _TRAILING_HTML_BREAK.sub("", raw_line)
        for key, pattern in _VERSION_PATTERNS.items():
            match = pattern.fullmatch(line)
            if match:
                if key in values:
                    raise DataSourceError(
                        f"duplicate {key.replace('_', ' ')} in {version_path}"
                    )
                values[key] = match.group(1)
    missing = sorted(set(_VERSION_PATTERNS) - set(values))
    if missing:
        raise DataSourceError(
            f"missing version fields in {version_path}: {', '.join(missing)}"
        )
    return values


def _validate_commit_sha(commit: str) -> str:
    if not isinstance(commit, str) or not _COMMIT_SHA_RE.fullmatch(commit):
        raise DataSourceError(
            f"expected 40-character lowercase hex commit SHA, got {commit!r}"
        )
    return commit


def _validate_relative_source_path(rel_path: str) -> tuple[str, ...]:
    if not isinstance(rel_path, str) or not rel_path:
        raise DataSourceError(f"invalid source file path: {rel_path!r}")
    if "\x00" in rel_path or "\\" in rel_path or rel_path.startswith("/"):
        raise DataSourceError(f"unsafe source file path: {rel_path!r}")
    parts = rel_path.split("/")
    for part in parts:
        if not part or part in (".", "..") or ":" in part:
            raise DataSourceError(f"unsafe source file path: {rel_path!r}")
    return tuple(parts)


def _validate_base_url_prefix(base_url_prefix: str) -> str:
    if not isinstance(base_url_prefix, str):
        raise DataSourceError("base_url_prefix must be an HTTPS URL string")
    cleaned = base_url_prefix.strip().rstrip("/")
    parsed = urlsplit(cleaned)
    if parsed.scheme != "https" or not parsed.netloc:
        raise DataSourceError(
            f"base_url_prefix must be a valid HTTPS URL, got {base_url_prefix!r}"
        )
    if parsed.username is not None or parsed.password is not None:
        raise DataSourceError("base_url_prefix must not contain credentials")
    if parsed.query or parsed.fragment:
        raise DataSourceError(
            "base_url_prefix must not contain query parameters or fragments"
        )
    if any(seg in (".", "..") for seg in parsed.path.split("/") if seg):
        raise DataSourceError(
            f"base_url_prefix must not contain path traversal segments: {base_url_prefix!r}"
        )
    return cleaned


def validate_redirect_url(current_url: str, location: str) -> str:
    if not isinstance(location, str) or not location.strip():
        raise DataSourceError("redirect response has empty Location header")
    resolved = urljoin(current_url, location.strip())
    parsed = urlsplit(resolved)
    if parsed.scheme != "https" or not parsed.netloc:
        raise DataSourceError(
            f"refusing redirect to non-HTTPS URL: {resolved!r}"
        )
    if parsed.username is not None or parsed.password is not None:
        raise DataSourceError("refusing redirect to URL containing credentials")
    if any(seg in (".", "..") for seg in parsed.path.split("/") if seg):
        raise DataSourceError(
            f"refusing redirect with path traversal segments: {resolved!r}"
        )
    return resolved


def _validate_http_source_metadata_payload(
    metadata_path: Path,
) -> dict[str, Any]:
    """Parse and structurally validate ``.wuwaterm-source.json``."""
    try:
        raw_meta = json.loads(metadata_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise DataSourceError(
            f"cannot read HTTP source metadata {metadata_path}: {exc}"
        ) from exc
    if not isinstance(raw_meta, dict):
        raise DataSourceError(f"invalid HTTP source metadata in {metadata_path}")
    if (
        raw_meta.get("format_version") != HTTP_SOURCE_METADATA_FORMAT_VERSION
        or raw_meta.get("fetch_method") != "http"
    ):
        raise DataSourceError(f"unsupported HTTP source metadata in {metadata_path}")
    profile_name = raw_meta.get("profile")
    if not isinstance(profile_name, str) or not profile_name.strip():
        raise DataSourceError(f"HTTP source metadata missing profile in {metadata_path}")
    repo_url = raw_meta.get("repo_url")
    if not isinstance(repo_url, str) or not repo_url.strip():
        raise DataSourceError(f"HTTP source metadata missing repo_url in {metadata_path}")
    _validate_commit_sha(str(raw_meta.get("commit", "")))
    files_obj = raw_meta.get("files")
    if not isinstance(files_obj, dict) or not files_obj:
        raise DataSourceError(f"HTTP source metadata {metadata_path} has no files map")
    for rel_path, expected_sha in files_obj.items():
        _validate_relative_source_path(rel_path)
        if not isinstance(expected_sha, str) or not _SHA256_RE.fullmatch(expected_sha):
            raise DataSourceError(
                f"invalid sha256 digest for {rel_path!r} in {metadata_path}"
            )
    return raw_meta


def _ensure_replaceable_http_dest(dest_path: Path) -> None:
    """Allow replacing only absent, empty, or strictly HTTP-managed dirs."""
    if dest_path.is_symlink():
        raise DataSourceError(
            f"refusing to overwrite symlink destination: {dest_path}"
        )
    if not dest_path.exists():
        return
    if not dest_path.is_dir():
        raise DataSourceError(
            f"destination path exists and is not a directory: {dest_path}"
        )
    if (dest_path / ".git").exists():
        raise DataSourceError(
            f"refusing to overwrite Git checkout at {dest_path}"
        )
    if not any(dest_path.iterdir()):
        return

    metadata_path = dest_path / HTTP_SOURCE_METADATA_FILENAME
    if metadata_path.is_symlink() or not metadata_path.is_file():
        raise DataSourceError(
            f"refusing to overwrite unmanaged non-empty directory: {dest_path}"
        )
    raw_meta = _validate_http_source_metadata_payload(metadata_path)
    files_obj: dict[str, str] = raw_meta["files"]
    allowed_files = {HTTP_SOURCE_METADATA_FILENAME} | set(files_obj.keys())
    allowed_dirs: set[str] = set()
    for rel in files_obj:
        parts = rel.split("/")[:-1]
        for idx in range(1, len(parts) + 1):
            allowed_dirs.add("/".join(parts[:idx]))

    for dirpath_str, dirnames, filenames in os.walk(dest_path, followlinks=False):
        dirpath = Path(dirpath_str)
        for name in dirnames:
            entry = dirpath / name
            rel = entry.relative_to(dest_path).as_posix()
            if entry.is_symlink():
                raise DataSourceError(
                    f"refusing to overwrite directory containing symlink: {rel}"
                )
            if rel not in allowed_dirs:
                raise DataSourceError(
                    f"refusing to overwrite directory with unmanaged subdirectory: {rel}"
                )
        for name in filenames:
            entry = dirpath / name
            rel = entry.relative_to(dest_path).as_posix()
            if entry.is_symlink():
                raise DataSourceError(
                    f"refusing to overwrite directory containing symlink: {rel}"
                )
            if rel not in allowed_files:
                raise DataSourceError(
                    f"refusing to overwrite directory with unmanaged file: {rel}"
                )


def _default_raw_base_url_prefix(repo_url: str) -> str:
    match = _GITHUB_REPO_RE.fullmatch(repo_url.strip())
    if match:
        owner, repo = match.group(1), match.group(2)
        return f"https://raw.githubusercontent.com/{owner}/{repo}"
    return DEFAULT_RAW_BASE_URL_PREFIX


def _sha256_file(path: Path) -> str:
    """Hash a file in fixed-size blocks so large sources never load at once."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(_HASH_CHUNK_BYTES), b""):
            digest.update(block)
    return digest.hexdigest()


def _validate_json_source_file(path: Path, rel_path: str) -> None:
    """Fail closed on corrupt, truncated, non-UTF-8, or non-array JSON."""
    try:
        with path.open("r", encoding="utf-8") as handle:
            parsed = json.load(handle)
    except (OSError, ValueError) as exc:
        raise DataSourceError(
            f"invalid JSON in {rel_path}: {exc}",
            reason=SOURCE_FAILURE_DATA_VALIDATION,
            resource=rel_path,
        ) from exc
    if not isinstance(parsed, list):
        raise DataSourceError(
            f"expected JSON array in {rel_path}, got {type(parsed).__name__}",
            reason=SOURCE_FAILURE_DATA_VALIDATION,
            resource=rel_path,
        )


def _validate_profile_version(
    root: Path,
    profile: SourceProfile,
    *,
    enforce_expected: bool = True,
) -> tuple[str, str, str]:
    if profile.version_file is None:
        return "unavailable", "unavailable", "unavailable"
    version = parse_source_version(root / profile.version_file)
    if enforce_expected:
        expected = {
            "game_version": profile.expected_game_version,
            "resource_version": profile.expected_resource_version,
            "changelist": profile.expected_changelist,
        }
        for key, expected_value in expected.items():
            if expected_value is None:
                raise DataSourceError(f"profile {profile.name} has no expected {key}")
            if version[key] != expected_value:
                raise DataSourceError(
                    f"expected {key} {expected_value}, got {version[key]}"
                )
    return version["game_version"], version["resource_version"], version["changelist"]


def _inspect_http_source_dir(
    root: Path,
    profile: SourceProfile,
    *,
    expected_repo: str,
    source_commit: str | None,
    metadata_path: Path,
) -> SourceProvenance:
    raw_meta = _validate_http_source_metadata_payload(metadata_path)
    if raw_meta["profile"] != profile.name:
        raise DataSourceError(
            f"expected source profile {profile.name}, got {raw_meta.get('profile')!r}"
        )
    actual_repo = raw_meta["repo_url"]
    if actual_repo != expected_repo:
        raise DataSourceError(
            f"expected origin {expected_repo}, got {actual_repo}"
        )
    actual_commit = _validate_commit_sha(str(raw_meta["commit"]))
    if actual_commit != profile.pinned_commit:
        raise DataSourceError(
            f"expected {profile.pinned_commit}, got HTTP source {actual_commit}"
        )
    if source_commit is not None and actual_commit != source_commit:
        raise DataSourceError(
            f"expected source_commit {source_commit}, got HTTP source {actual_commit}"
        )

    files_obj: dict[str, str] = raw_meta["files"]

    if profile.layout == "arikatsu_textmaps":
        missing_manifest = [
            rel for rel in ARIKATSU_REQUIRED_SOURCE_FILES if rel not in files_obj
        ]
        if missing_manifest:
            raise DataSourceError(
                f"HTTP source metadata missing required files: {', '.join(missing_manifest[:5])}"
            )

    root_resolved = root.resolve(strict=False)
    for rel_path, expected_sha in files_obj.items():
        target = root / rel_path
        if target.is_symlink() or not target.is_file():
            raise DataSourceError(f"missing HTTP source file: {target}")
        if not target.resolve(strict=False).is_relative_to(root_resolved):
            raise DataSourceError(f"source file escapes root directory: {rel_path!r}")
        actual_sha = _sha256_file(target)
        if actual_sha != expected_sha:
            raise DataSourceError(
                f"HTTP source file digest mismatch for {rel_path}"
            )

    game_version, resource_version, changelist = _validate_profile_version(
        root, profile, enforce_expected=True
    )
    return SourceProvenance(
        profile=profile.name,
        repo_url=actual_repo,
        commit=actual_commit,
        game_version=game_version,
        resource_version=resource_version,
        changelist=changelist,
    )


def _inspect_unpacked_source_dir(
    root: Path,
    profile: SourceProfile,
    *,
    expected_repo: str,
    source_commit: str,
) -> SourceProvenance:
    if source_commit != profile.pinned_commit:
        raise DataSourceError(
            f"expected {profile.pinned_commit}, got source_commit {source_commit}"
        )
    if profile.layout == "arikatsu_textmaps":
        missing = [
            rel
            for rel in ARIKATSU_REQUIRED_SOURCE_FILES
            if (root / rel).is_symlink() or not (root / rel).is_file()
        ]
        if missing:
            raise DataSourceError(
                f"source directory {root} missing required files: {', '.join(missing[:5])}"
            )
    game_version, resource_version, changelist = _validate_profile_version(
        root, profile, enforce_expected=True
    )
    return SourceProvenance(
        profile=profile.name,
        repo_url=expected_repo,
        commit=source_commit,
        game_version=game_version,
        resource_version=resource_version,
        changelist=changelist,
    )


def inspect_data_source(
    data_dir: str | Path,
    profile_name: str | None = None,
    *,
    expected_repo_url: str | None = None,
    source_commit: str | None = None,
) -> SourceProvenance:
    """Measure and validate the active checkout or HTTP source before a build."""

    profile = get_source_profile(profile_name)
    root = Path(data_dir)
    expected_repo = (
        profile.repo_url if expected_repo_url is None else expected_repo_url
    )
    validated_commit = (
        _validate_commit_sha(source_commit) if source_commit is not None else None
    )

    if not (root / ".git").exists():
        metadata_path = root / HTTP_SOURCE_METADATA_FILENAME
        if metadata_path.is_file():
            return _inspect_http_source_dir(
                root,
                profile,
                expected_repo=expected_repo,
                source_commit=validated_commit,
                metadata_path=metadata_path,
            )
        if validated_commit is not None:
            return _inspect_unpacked_source_dir(
                root,
                profile,
                expected_repo=expected_repo,
                source_commit=validated_commit,
            )
        raise DataSourceError(f"{root} is not a Git checkout")

    actual_repo = _run(["git", "remote", "get-url", "origin"], cwd=root)
    if actual_repo != expected_repo:
        raise DataSourceError(
            f"expected origin {expected_repo}, got {actual_repo}"
        )
    actual_commit = _run(["git", "rev-parse", "HEAD"], cwd=root)
    if actual_commit != profile.pinned_commit:
        raise DataSourceError(
            f"expected {profile.pinned_commit}, got checkout {actual_commit}"
        )
    if validated_commit is not None and actual_commit != validated_commit:
        raise DataSourceError(
            f"expected source_commit {validated_commit}, got checkout {actual_commit}"
        )
    dirty = _run(["git", "status", "--porcelain", "--untracked-files=all"], cwd=root)
    if dirty:
        raise DataSourceError("source checkout has modifications or untracked files")
    game_version, resource_version, changelist = _validate_profile_version(
        root, profile, enforce_expected=True
    )
    return SourceProvenance(
        profile=profile.name,
        repo_url=actual_repo,
        commit=actual_commit,
        game_version=game_version,
        resource_version=resource_version,
        changelist=changelist,
    )


def _run(args: list[str], cwd: Path | None = None) -> str:
    proc = subprocess.run(
        args,
        cwd=cwd,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    if proc.returncode != 0:
        raise DataSourceError(
            f"command failed ({proc.returncode}): {' '.join(args)}\n{proc.stderr.strip()}"
        )
    return proc.stdout.strip()


def refresh_data(
    dest: str | Path,
    repo_url: str | None = None,
    profile_name: str | None = None,
) -> Path:
    """Refresh the pinned checkout, optionally through an explicit mirror.

    The override is validated for this refresh only. Subsequent database builds
    remain strictly bound to the profile origin; this function does not weaken
    the default provenance anchor.
    """

    profile = get_source_profile(profile_name)
    effective_repo_url = repo_url or profile.repo_url or WUTHERINGDATA_REPO
    dest_path = Path(dest)
    if not dest_path.exists():
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        _run(
            [
                "git",
                "clone",
                "--filter=blob:none",
                "--sparse",
                effective_repo_url,
                str(dest_path),
            ]
        )
    elif not (dest_path / ".git").exists():
        raise DataSourceError(f"{dest_path} exists but is not a Git checkout")
    else:
        _run(
            ["git", "remote", "set-url", "origin", effective_repo_url],
            cwd=dest_path,
        )

    sparse_paths = [
        f"/{path}" if path == profile.version_file else f"/{path}/"
        for path in profile.sparse_paths
    ]
    _run(["git", "sparse-checkout", "set", "--no-cone", *sparse_paths], cwd=dest_path)
    _run(["git", "fetch", "--depth", "1", "origin", profile.pinned_commit], cwd=dest_path)
    _run(["git", "checkout", "--detach", profile.pinned_commit], cwd=dest_path)
    _run(["git", "sparse-checkout", "set", "--no-cone", *sparse_paths], cwd=dest_path)
    inspect_data_source(
        dest_path,
        profile.name,
        expected_repo_url=effective_repo_url,
    )
    return dest_path


def _collect_reusable_seed_files(
    seed_dir: Path,
    profile: SourceProfile,
    target_commit: str,
    manifest: Sequence[str],
) -> dict[str, tuple[Path, str]]:
    """Return verified ``rel_path -> (path, sha256)`` entries from a prior HTTP cache.

    Used when the manifest grows on the same pinned commit so an upgrade
    fetches only the missing files instead of re-downloading the whole tree.
    Any mismatch in metadata, commit, profile, repo URL, or file digest drops
    that file (or the whole seed) so it is fetched fresh over HTTPS.
    """
    if seed_dir.is_symlink() or not seed_dir.is_dir():
        return {}
    metadata_path = seed_dir / HTTP_SOURCE_METADATA_FILENAME
    if metadata_path.is_symlink() or not metadata_path.is_file():
        return {}
    try:
        raw_meta = _validate_http_source_metadata_payload(metadata_path)
    except DataSourceError:
        return {}
    if (
        raw_meta["profile"] != profile.name
        or raw_meta["repo_url"] != profile.repo_url
        or raw_meta["commit"] != target_commit
    ):
        return {}
    files_obj: dict[str, str] = raw_meta["files"]
    root_resolved = seed_dir.resolve(strict=False)
    reusable: dict[str, tuple[Path, str]] = {}
    for rel_path in manifest:
        expected_sha = files_obj.get(rel_path)
        if not expected_sha:
            continue
        candidate = seed_dir / rel_path
        if candidate.is_symlink() or not candidate.is_file():
            continue
        if not candidate.resolve(strict=False).is_relative_to(root_resolved):
            continue
        try:
            actual_sha = _sha256_file(candidate)
        except OSError:
            continue
        if actual_sha != expected_sha:
            continue
        reusable[rel_path] = (candidate, expected_sha)
    return reusable


def _stage_seeded_file(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.link(src, dst)
    except OSError:
        shutil.copyfile(src, dst)


def fetch_pinned_source_http(
    dest_dir: str | Path,
    *,
    commit: str | None = None,
    profile_name: str | None = None,
    base_url_prefix: str | None = None,
    seed_dir: str | Path | None = None,
    max_concurrency: int = 4,
    timeout_seconds: float = 60.0,
    max_file_bytes: int = DEFAULT_HTTP_MAX_FILE_BYTES,
    transport: httpx.BaseTransport | None = None,
    client: httpx.Client | None = None,
    on_progress: Callable[[int, int, int], None] | None = None,
) -> SourceProvenance:
    """Fetch pinned WutheringData manifest files over HTTPS without ``git``.

    Streams each required file with a per-file byte ceiling and hop-by-hop HTTPS
    redirect validation into a sibling staging directory, validates the staged
    tree via :func:`inspect_data_source`, and promotes into ``dest_dir`` only
    after full verification passes (fail-closed; never deletes unmanaged dirs).

    When ``seed_dir`` names an earlier HTTP-managed cache for the same profile,
    repository URL and pinned commit, verified files already present there are
    staged directly and only missing or unverified manifest files are fetched.

    When ``on_progress`` is provided, it is called serially under a lock with
    ``(completed_files, total_files, downloaded_bytes)`` starting at
    ``(seeded_files, total_files, 0)``, after each non-empty downloaded chunk,
    and after each fetched file finishes writing and validation.
    """
    import httpx

    if on_progress is not None and not callable(on_progress):
        raise DataSourceError("on_progress must be callable")

    profile = get_source_profile(profile_name)
    if profile.layout != "arikatsu_textmaps":
        raise DataSourceError(
            f"HTTP pinned source fetch is not supported for profile {profile.name!r}"
        )
    target_commit = _validate_commit_sha(
        profile.pinned_commit if commit is None else commit.strip()
    )
    if target_commit != profile.pinned_commit:
        raise DataSourceError(
            f"expected pinned commit {profile.pinned_commit}, got {target_commit}"
        )
    if isinstance(max_concurrency, bool) or int(max_concurrency) < 1:
        raise DataSourceError("max_concurrency must be a positive integer")
    effective_concurrency = min(16, int(max_concurrency))
    if isinstance(timeout_seconds, bool) or float(timeout_seconds) <= 0:
        raise DataSourceError("timeout_seconds must be positive")
    effective_timeout = float(timeout_seconds)
    if isinstance(max_file_bytes, bool) or int(max_file_bytes) < 1:
        raise DataSourceError("max_file_bytes must be a positive integer")
    effective_max_file_bytes = int(max_file_bytes)

    prefix = _validate_base_url_prefix(
        _default_raw_base_url_prefix(profile.repo_url)
        if base_url_prefix is None
        else base_url_prefix
    )

    manifest = ARIKATSU_REQUIRED_SOURCE_FILES
    seen_paths: set[str] = set()
    for rel_path in manifest:
        _validate_relative_source_path(rel_path)
        if rel_path in seen_paths:
            raise DataSourceError(f"duplicate path in HTTP source manifest: {rel_path!r}")
        seen_paths.add(rel_path)
    if profile.version_file is not None and profile.version_file not in seen_paths:
        raise DataSourceError(
            f"HTTP source manifest must include version file {profile.version_file!r}"
        )

    dest_path = Path(dest_dir)
    _ensure_replaceable_http_dest(dest_path)
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    staging_dir = Path(
        tempfile.mkdtemp(
            prefix=f".{dest_path.name}.", suffix=".staging", dir=dest_path.parent
        )
    )
    stop_event = threading.Event()
    total_files = len(manifest)
    progress_lock = threading.Lock()
    completed_files = 0
    downloaded_bytes = 0
    # Highest byte count reported for each file. A retried file restarts its
    # count from zero, so only growth beyond this mark is added to the total.
    file_bytes: dict[str, int] = {}

    def _report_progress(
        *,
        rel_path: str | None = None,
        received: int = 0,
        file_done: bool = False,
    ) -> None:
        nonlocal completed_files, downloaded_bytes
        if on_progress is None or stop_event.is_set():
            return
        with progress_lock:
            if stop_event.is_set():
                return
            if rel_path is not None:
                previous = file_bytes.get(rel_path, 0)
                if received > previous:
                    downloaded_bytes += received - previous
                    file_bytes[rel_path] = received
            if file_done:
                completed_files += 1
            on_progress(completed_files, total_files, downloaded_bytes)

    def _stream_to_staging(
        response: httpx.Response, rel_path: str
    ) -> tuple[str, str]:
        """Write one response to disk while hashing it and enforcing the ceiling."""
        target_file = staging_dir / rel_path
        target_file.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            prefix=f".{target_file.name}.", suffix=".tmp", dir=target_file.parent
        )
        tmp_path = Path(tmp_name)
        digest = hashlib.sha256()
        received = 0
        try:
            with os.fdopen(fd, "wb") as handle:
                for chunk in response.iter_bytes():
                    if stop_event.is_set():
                        raise DataSourceError("fetch aborted due to earlier failure")
                    chunk_len = len(chunk)
                    received += chunk_len
                    if received > effective_max_file_bytes:
                        raise DataSourceError(
                            f"{rel_path} exceeds max file size "
                            f"({effective_max_file_bytes} bytes)",
                            reason=SOURCE_FAILURE_DATA_VALIDATION,
                            resource=rel_path,
                        )
                    handle.write(chunk)
                    digest.update(chunk)
                    if chunk_len:
                        _report_progress(rel_path=rel_path, received=received)
                handle.flush()
            if rel_path.endswith(".json"):
                _validate_json_source_file(tmp_path, rel_path)
            os.replace(tmp_path, target_file)
        except BaseException:
            tmp_path.unlink(missing_ok=True)
            raise
        return rel_path, digest.hexdigest()

    def _fetch_once(
        active_client: httpx.Client,
        rel_path: str,
        *,
        headers: dict[str, str] | None,
    ) -> str:
        """One full attempt at one file, always from its fixed URL.

        Returns the digest only after the response context exits normally, so
        a failure while closing is still a failed attempt.
        """
        current_url = f"{prefix}/{target_commit}/{rel_path}"
        for hop in range(MAX_HTTP_REDIRECTS + 1):
            if stop_event.is_set():
                raise DataSourceError("fetch aborted due to earlier failure")
            try:
                with active_client.stream(
                    "GET",
                    current_url,
                    headers=headers,
                    follow_redirects=False,
                ) as response:
                    if response.status_code in _REDIRECT_STATUS_CODES:
                        if hop >= MAX_HTTP_REDIRECTS:
                            raise DataSourceError(
                                f"too many redirects fetching {rel_path}"
                            )
                        location = response.headers.get("location")
                        if not location:
                            raise DataSourceError(
                                f"redirect missing Location header for {rel_path}"
                            )
                        current_url = validate_redirect_url(
                            str(response.url), location
                        )
                        continue
                    if response.url.scheme != "https":
                        raise DataSourceError(
                            f"refusing non-HTTPS response URL for {rel_path}"
                        )
                    if response.status_code != 200:
                        raise DataSourceError(
                            f"HTTP {response.status_code} fetching {rel_path}",
                            reason=SOURCE_FAILURE_HTTP,
                            http_status=response.status_code,
                            resource=rel_path,
                        )
                    content_length_raw = response.headers.get("content-length")
                    if content_length_raw is not None:
                        declared = content_length_raw.strip()
                        if declared.isascii() and declared.isdigit() and int(declared) > effective_max_file_bytes:
                            raise DataSourceError(
                                f"{rel_path} exceeds max file size "
                                f"({declared} > {effective_max_file_bytes} bytes)",
                                reason=SOURCE_FAILURE_DATA_VALIDATION,
                                resource=rel_path,
                            )
                    _, digest = _stream_to_staging(response, rel_path)
                    return digest
            except httpx.TimeoutException as exc:
                raise DataSourceError(
                    f"HTTP error fetching {rel_path}: {exc}",
                    reason=SOURCE_FAILURE_TIMEOUT,
                    resource=rel_path,
                ) from exc
            except (httpx.ConnectError, httpx.ProxyError) as exc:
                raise DataSourceError(
                    f"HTTP error fetching {rel_path}: {exc}",
                    reason=SOURCE_FAILURE_CONNECTION,
                    resource=rel_path,
                ) from exc
            except (
                httpx.ReadError,
                httpx.WriteError,
                httpx.CloseError,
                httpx.RemoteProtocolError,
                httpx.DecodingError,
            ) as exc:
                raise DataSourceError(
                    f"HTTP error fetching {rel_path}: {exc}",
                    reason=SOURCE_FAILURE_TRANSFER,
                    resource=rel_path,
                ) from exc
            except httpx.HTTPError as exc:
                raise DataSourceError(f"HTTP error fetching {rel_path}: {exc}") from exc
        raise DataSourceError(f"failed to fetch {rel_path}")

    def _fetch_one(active_client: httpx.Client, rel_path: str) -> tuple[str, str]:
        attempt = 0
        while True:
            try:
                digest = _fetch_once(
                    active_client,
                    rel_path,
                    # The first attempt keeps the client's compression
                    # defaults; the retry asks for the bytes uncompressed.
                    headers=(
                        None
                        if attempt == 0
                        else {"Accept-Encoding": "identity"}
                    ),
                )
            except DataSourceError as exc:
                if attempt > 0 or exc.reason not in (
                    SOURCE_FAILURE_TIMEOUT,
                    SOURCE_FAILURE_TRANSFER,
                ):
                    raise
                attempt += 1
                # A no-increment report delivers cancellation to the managed
                # callback before another attempt starts.
                _report_progress()
                if stop_event.is_set():
                    raise DataSourceError(
                        "fetch aborted due to earlier failure"
                    ) from exc
                continue
            _report_progress(file_done=True)
            return rel_path, digest

    try:
        file_hashes: dict[str, str] = {}
        reusable_seed = (
            _collect_reusable_seed_files(
                Path(seed_dir), profile, target_commit, manifest
            )
            if seed_dir is not None
            else {}
        )
        for rel_path, (seed_file, digest) in reusable_seed.items():
            _stage_seeded_file(seed_file, staging_dir / rel_path)
            file_hashes[rel_path] = digest
        completed_files = len(reusable_seed)
        to_fetch = [
            rel_path for rel_path in manifest if rel_path not in reusable_seed
        ]
        _report_progress()
        if to_fetch:
            own_client = client is None
            active_client = (
                httpx.Client(
                    trust_env=True,
                    follow_redirects=False,
                    timeout=httpx.Timeout(effective_timeout),
                    limits=httpx.Limits(
                        max_connections=max(4, effective_concurrency),
                        max_keepalive_connections=effective_concurrency,
                    ),
                    transport=transport,
                )
                if own_client
                else client
            )
            assert active_client is not None
            try:
                workers = min(effective_concurrency, len(to_fetch))
                with ThreadPoolExecutor(max_workers=workers) as executor:
                    futures = {
                        executor.submit(_fetch_one, active_client, rel_path): rel_path
                        for rel_path in to_fetch
                    }
                    first_error: Exception | None = None
                    for future in as_completed(futures):
                        try:
                            rel_path, digest = future.result()
                            file_hashes[rel_path] = digest
                        except Exception as exc:
                            if first_error is None:
                                first_error = exc
                                stop_event.set()
                                for pending in futures:
                                    pending.cancel()
                    if first_error is not None:
                        if isinstance(first_error, DataSourceError):
                            raise first_error
                        raise DataSourceError(str(first_error)) from first_error
            finally:
                if own_client:
                    active_client.close()

        metadata_payload: dict[str, Any] = {
            "format_version": HTTP_SOURCE_METADATA_FORMAT_VERSION,
            "fetch_method": "http",
            "profile": profile.name,
            "repo_url": profile.repo_url,
            "commit": target_commit,
            "files": {key: file_hashes[key] for key in sorted(file_hashes)},
        }
        metadata_bytes = (
            json.dumps(metadata_payload, ensure_ascii=False, indent=2, sort_keys=True)
            + "\n"
        ).encode("utf-8")
        # The staging tree is private and only promoted after the provenance gate
        # below, so the metadata needs no second atomic write.
        (staging_dir / HTTP_SOURCE_METADATA_FILENAME).write_bytes(metadata_bytes)

        # Validate the complete staged tree with the exact same provenance gate
        # that database builders enforce before publishing to dest_dir.
        try:
            provenance = inspect_data_source(
                staging_dir,
                profile.name,
                source_commit=target_commit,
            )
        except DataSourceError as exc:
            # The staged tree downloaded completely but did not validate. The
            # detailed message (which may name a path) stays on the exception
            # for logs; the managed runtime renders only the classification.
            if exc.reason is not None:
                raise
            raise DataSourceError(
                str(exc), reason=SOURCE_FAILURE_DATA_VALIDATION
            ) from exc

        _ensure_replaceable_http_dest(dest_path)
        if not dest_path.exists():
            os.replace(staging_dir, dest_path)
        else:
            backup_dir = dest_path.parent / (
                f".{dest_path.name}.{os.getpid()}.{id(staging_dir)}.backup"
            )
            dest_path.rename(backup_dir)
            try:
                staging_dir.rename(dest_path)
            except BaseException:
                if backup_dir.exists() and not dest_path.exists():
                    backup_dir.rename(dest_path)
                raise
            shutil.rmtree(backup_dir, ignore_errors=True)

        return provenance
    finally:
        if staging_dir.exists():
            shutil.rmtree(staging_dir, ignore_errors=True)
