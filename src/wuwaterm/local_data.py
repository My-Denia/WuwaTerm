"""Core-side local data revisions for the standalone managed runtime.

This module owns *where a local deployment keeps its dictionary and which
revision is active*, and the two long-running operations that produce one: a
pinned-source refresh followed by an atomic database build, and the import of
an externally built ``terms.db``. It never owns an HTTP surface or a process
lifecycle; :mod:`wuwaterm_api.local` drives it from the managed runtime and
:mod:`wuwaterm.core_cli` exposes it on the command line.

Layout (the same one the Windows client already publishes)::

    <data-dir>/active.json              # which revision is active
    <data-dir>/revisions/<revision>/
        source/                        # pinned WutheringData TextMaps
        terms.db
        knowledge.db

``active.json`` is format 1 and is the only mutable pointer. It is replaced per
FILE (``mkstemp`` + ``fsync`` + ``os.replace``), never by renaming a directory:
on Windows a directory rename fails while any process holds a handle inside it,
and the dictionary is open whenever the service is translating.

A revision name is a plain directory name. ``<pinned>-r<timestamp>-<rand>`` is
used when a rebuild must coexist with an earlier database built from the same
upstream commit with a different schema, while an imported database is named by
its own dictionary identity. Nothing here trusts a name read from disk: the
pointer is validated against the revisions directory before it is followed.
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .constants import get_source_profile
from .db import LEGACY_SCHEMA_VERSIONS, SCHEMA_VERSION
from .lookup import TermService

ACTIVE_FILE_NAME = "active.json"
REVISIONS_DIR_NAME = "revisions"
SOURCE_DIR_NAME = "source"
TERMS_DB_NAME = "terms.db"
KNOWLEDGE_DB_NAME = "knowledge.db"
ACTIVE_FORMAT_VERSION = 1
REVISION_MAX_LENGTH = 128

# What this build writes, and what it can still read. A client may hold a
# revision built by an older Core, so "readable" is a range and not equality.
TERMS_SCHEMA_VERSION = SCHEMA_VERSION
MIN_READABLE_TERMS_SCHEMA = min(
    (SCHEMA_VERSION, *LEGACY_SCHEMA_VERSIONS), key=int
)

# On Windows replacing active.json can raise PermissionError while a reader or
# a scanner holds it open for an instant. Five attempts with a short doubling
# backoff stay well under a quarter second and never turn a persistent failure
# into a silent one.
_ACTIVE_REPLACE_ATTEMPTS = 5
_ACTIVE_REPLACE_BACKOFF_SECONDS = 0.01


class LocalDataError(RuntimeError):
    """A local revision could not be read, validated or published."""


class LocalDataBusyError(LocalDataError):
    """Another writer owns the data directory right now."""


class UpdateCancelled(LocalDataError):
    """The caller cancelled a running update at a checkpoint."""


@dataclass(frozen=True)
class ActiveRevision:
    """The validated contents of ``active.json``."""

    revision: str
    terms: bool
    knowledge: bool
    source_game_version: str | None = None
    pinned_commit: str | None = None


@dataclass(frozen=True)
class MaterializedRevision:
    """A revision that has just been published as active."""

    revision: str
    terms_db: Path
    knowledge_db: Path | None
    source_game_version: str | None
    pinned_commit: str | None


def safe_revision_name(value: object) -> bool:
    """Whether ``value`` is one plain directory name, never a path or drive.

    ``active.json`` is ordinary data on disk, so ``..``, an absolute path or a
    ``C:`` prefix would otherwise escape the revisions directory.
    """
    if not isinstance(value, str) or not value or len(value) > REVISION_MAX_LENGTH:
        return False
    if value in (".", "..") or value != value.strip():
        return False
    return all(ch.isascii() and (ch.isalnum() or ch in "._-") for ch in value)


def unique_revision(pinned: str) -> str:
    """A fresh revision name that may coexist with an earlier build."""
    stem = pinned if safe_revision_name(pinned) else "local"
    return f"{stem}-r{time.strftime('%Y%m%dT%H%M%S')}-{uuid.uuid4().hex[:8]}"


def _last_modified(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


class LocalDataLayout:
    """Paths, the active pointer, and revision cleanup for one data directory."""

    def __init__(self, data_dir: str | Path) -> None:
        self.data_dir = Path(data_dir)
        self._write_lock = threading.Lock()

    # -- Paths -------------------------------------------------------------

    @property
    def active_path(self) -> Path:
        return self.data_dir / ACTIVE_FILE_NAME

    @property
    def revisions_dir(self) -> Path:
        return self.data_dir / REVISIONS_DIR_NAME

    @property
    def unready_terms_path(self) -> Path:
        """A path no read path can create, used while no revision is active.

        ``TermService`` opens the database read-only and only after a stat, so
        pointing it here is what lets the service start on a first-run machine
        without creating an empty dictionary that would later look real.
        """
        return self.data_dir / ".unready" / TERMS_DB_NAME

    def revision_dir(self, revision: str) -> Path:
        if not safe_revision_name(revision):
            raise LocalDataError("revision name is not a plain directory name")
        return self.revisions_dir / revision

    def terms_db_path(self, revision: str) -> Path:
        return self.revision_dir(revision) / TERMS_DB_NAME

    def knowledge_db_path(self, revision: str) -> Path:
        return self.revision_dir(revision) / KNOWLEDGE_DB_NAME

    def source_dir(self, revision: str) -> Path:
        return self.revision_dir(revision) / SOURCE_DIR_NAME

    # -- Serializing writers ----------------------------------------------

    @contextlib.contextmanager
    def write_session(self, *, blocking: bool = True):
        """Hold the one writer slot for this data directory.

        An update builds for minutes and an import copies for seconds; only
        the publish step has to be serialized, but an import that arrives
        while a revision is being published must answer 409 rather than
        overwrite the pointer it never saw.
        """
        acquired = self._write_lock.acquire(blocking)
        if not acquired:
            raise LocalDataBusyError("another local data write is in progress")
        try:
            yield self
        finally:
            self._write_lock.release()

    # -- The active pointer ------------------------------------------------

    def read_active(self) -> ActiveRevision | None:
        """The published revision, or ``None``. Never raises, never creates."""
        try:
            raw = json.loads(self.active_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(raw, dict) or raw.get("format") != ACTIVE_FORMAT_VERSION:
            return None
        revision = raw.get("revision")
        if not safe_revision_name(revision):
            return None
        assert isinstance(revision, str)
        try:
            root = self.revisions_dir.resolve()
            terms = self.terms_db_path(revision)
            knowledge = self.knowledge_db_path(revision)
            if (
                not terms.resolve().is_relative_to(root)
                or not knowledge.resolve().is_relative_to(root)
            ):
                return None
        except (OSError, LocalDataError):
            return None
        if raw.get("terms") is not True or not terms.is_file():
            return None
        has_knowledge = raw.get("knowledge") is True and knowledge.is_file()
        game_version = raw.get("source_game_version")
        pinned_commit = raw.get("pinned_commit")
        return ActiveRevision(
            revision=revision,
            terms=True,
            knowledge=has_knowledge,
            source_game_version=(
                game_version if isinstance(game_version, str) and game_version else None
            ),
            pinned_commit=(
                pinned_commit if isinstance(pinned_commit, str) and pinned_commit else None
            ),
        )

    def write_active(
        self,
        revision: str,
        *,
        terms: bool,
        knowledge: bool,
        source_game_version: str | None = None,
        pinned_commit: str | None = None,
        cancel_event: threading.Event | None = None,
    ) -> ActiveRevision:
        """Atomically publish ``revision`` as the active pointer."""
        if not safe_revision_name(revision):
            raise LocalDataError("revision name is not a plain directory name")
        if terms and not self.terms_db_path(revision).is_file():
            raise LocalDataError("the revision has no terms database to publish")
        effective_knowledge = bool(terms and knowledge)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        payload: dict[str, Any] = {
            "format": ACTIVE_FORMAT_VERSION,
            "revision": revision,
            "terms": bool(terms),
            "knowledge": effective_knowledge,
            "source_game_version": source_game_version,
        }
        if pinned_commit:
            payload["pinned_commit"] = pinned_commit
        descriptor, temporary = tempfile.mkstemp(
            prefix=f".{ACTIVE_FILE_NAME}.", dir=self.data_dir
        )
        try:
            try:
                handle = os.fdopen(descriptor, "w", encoding="utf-8")
            except BaseException:
                os.close(descriptor)
                raise
            with handle:
                json.dump(payload, handle, indent=2, sort_keys=True)
                handle.flush()
                os.fsync(handle.fileno())
            self._replace_active(temporary, cancel_event)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(temporary)
            raise
        return ActiveRevision(
            revision=revision,
            terms=bool(terms),
            knowledge=effective_knowledge,
            source_game_version=source_game_version,
            pinned_commit=pinned_commit,
        )

    def _replace_active(
        self, temporary: str, cancel_event: threading.Event | None
    ) -> None:
        delay = _ACTIVE_REPLACE_BACKOFF_SECONDS
        for attempt in range(_ACTIVE_REPLACE_ATTEMPTS):
            if cancel_event is not None and cancel_event.is_set():
                raise UpdateCancelled("update cancelled before publishing")
            try:
                os.replace(temporary, self.active_path)
                return
            except PermissionError:
                if attempt == _ACTIVE_REPLACE_ATTEMPTS - 1:
                    raise
            time.sleep(delay)
            delay *= 2

    # -- Cleanup -----------------------------------------------------------

    def cleanup(
        self,
        *,
        keep: str | None = None,
        protected_revisions: Iterable[str] | None = None,
    ) -> list[str]:
        """Delete revisions nothing needs any more.

        ``protected_revisions=None`` is fail-safe: the caller did not state
        what must stay readable, so NOTHING is deleted. An explicit iterable
        (including ``[]``) opts into cleanup under the policy below.

        Never deleted: the active revision, the newest still-readable
        previous revision, and every name the caller protects (a desktop
        client protects the revisions its previous and built-in Cores need to
        stay readable). "Readable" means a real terms database that passes
        :func:`validate_terms_database`; a symlink, an empty SQLite file or a
        database with an unknown schema is not a rollback target. A revision
        another process still holds open raises ``PermissionError`` on
        Windows; it is skipped and left for the next cleanup, so a switch is
        never interrupted by a cleanup failure.
        """
        if protected_revisions is None:
            return []
        protected: set[str] = {
            name for name in protected_revisions if safe_revision_name(name)
        }
        active = self.read_active()
        if active is not None:
            protected.add(active.revision)
        if keep is not None:
            protected.add(keep)
        try:
            entries = [
                entry
                for entry in self.revisions_dir.iterdir()
                if entry.is_dir() and not entry.is_symlink()
            ]
        except OSError:
            return []
        candidates = [entry for entry in entries if entry.name not in protected]
        candidates.sort(key=_last_modified, reverse=True)
        for entry in candidates:
            try:
                validate_terms_database(entry / TERMS_DB_NAME)
            except LocalDataError:
                continue
            protected.add(entry.name)
            break
        deleted: list[str] = []
        for entry in entries:
            if entry.name in protected:
                continue
            try:
                shutil.rmtree(entry)
            except PermissionError:
                continue
            except OSError:
                continue
            deleted.append(entry.name)
        return deleted


def read_terms_metadata(terms_db: str | Path) -> dict[str, str]:
    """Metadata rows of one terms database, read through the Core reader."""
    service = TermService(terms_db)
    try:
        return dict(service.metadata())
    finally:
        service.close()


def dictionary_revision(terms_db: str | Path) -> str:
    """The cryptographic identity of one terms database."""
    service = TermService(terms_db)
    try:
        return service.dictionary_identity().revision
    finally:
        service.close()


def validate_terms_database(terms_db: str | Path) -> dict[str, str]:
    """Refuse a file that is not a readable dictionary this build understands."""
    path = Path(terms_db)
    if not path.is_file():
        raise LocalDataError("the dictionary path is not a regular file")
    try:
        metadata = read_terms_metadata(path)
        service = TermService(path)
        try:
            count = service.term_count()
        finally:
            service.close()
    except Exception as exc:  # noqa: BLE001 - any read failure is "not a dictionary"
        raise LocalDataError("the file is not a readable terms database") from exc
    schema = metadata.get("schema_version")
    readable = {TERMS_SCHEMA_VERSION, *LEGACY_SCHEMA_VERSIONS}
    if schema not in readable:
        raise LocalDataError("the dictionary schema is not readable by this build")
    if count <= 0:
        raise LocalDataError("the dictionary contains no terms")
    return metadata


# --------------------------------------------------------------------------
# Long-running operations
#
# The heavy imports are inside the functions: a normal `wuwaterm-api serve`
# imports this module through the managed runtime, and must not pay for the
# source downloader and the database builders unless an update is asked for.
# --------------------------------------------------------------------------


def provider_profile_for_preset(preset: str | None):
    """The built-in provider capability profile a desktop preset names.

    A managed Core receives the preset as data, so the registry stays in the
    provider-capability module rather than being restated here. An unknown or
    absent preset resolves to ``None``, which lets the caller keep the default
    profile instead of failing a startup over a label a newer client sent.
    """
    if not preset:
        return None
    from .provider_capabilities import BUILTIN_PROVIDER_PROFILES

    return BUILTIN_PROVIDER_PROFILES.get(preset.strip())


def pinned_source_commit(profile_name: str | None = None) -> str:
    return get_source_profile(profile_name).pinned_commit


def update_revision(
    layout: LocalDataLayout,
    *,
    profile_name: str | None = None,
    base_url_prefix: str | None = None,
    protected_revisions: Iterable[str] | None = None,
    cancel_event: threading.Event | None = None,
    on_progress: Callable[[str, Mapping[str, Any]], None] | None = None,
) -> MaterializedRevision:
    """Download the pinned source, build both databases, and publish them.

    The pointer moves only after both databases are complete, so an
    interrupted or cancelled update never leaves ``active.json`` naming a
    half-built revision. The caller owns cancellation and progress display.
    """
    from .builder import build_database_atomic
    from .data_source import fetch_pinned_source_http
    from .knowledge_builder import build_knowledge_database_atomic

    profile = get_source_profile(profile_name)

    def check_cancelled() -> None:
        if cancel_event is not None and cancel_event.is_set():
            raise UpdateCancelled("update cancelled")

    def report(stage: str, fields: Mapping[str, Any] | None = None) -> None:
        check_cancelled()
        if on_progress is not None:
            on_progress(stage, dict(fields or {}))

    revision = unique_revision(profile.pinned_commit)
    revision_dir = layout.revision_dir(revision)
    source_dir = layout.source_dir(revision)
    terms_db = layout.terms_db_path(revision)
    knowledge_db = layout.knowledge_db_path(revision)
    revision_dir.mkdir(parents=True, exist_ok=True)

    def download_progress(completed: int, total: int, downloaded: int) -> None:
        report(
            "downloading",
            {
                "completed_files": completed,
                "total_files": total,
                "downloaded_bytes": downloaded,
            },
        )

    check_cancelled()
    fetch_pinned_source_http(
        source_dir,
        profile_name=profile.name,
        base_url_prefix=base_url_prefix,
        on_progress=download_progress,
    )
    check_cancelled()
    report("building_terms")
    build_database_atomic(source_dir, terms_db, profile_name=profile.name)
    check_cancelled()
    report("building_knowledge")
    build_knowledge_database_atomic(
        source_dir,
        knowledge_db,
        terms_db_path=terms_db,
        profile_name=profile.name,
    )
    check_cancelled()

    metadata = read_terms_metadata(terms_db)
    game_version = metadata.get("source_game_version") or None
    with layout.write_session():
        layout.write_active(
            revision,
            terms=True,
            knowledge=knowledge_db.is_file(),
            source_game_version=game_version,
            pinned_commit=profile.pinned_commit,
            cancel_event=cancel_event,
        )
        layout.cleanup(keep=revision, protected_revisions=protected_revisions)
    return MaterializedRevision(
        revision=revision,
        terms_db=terms_db,
        knowledge_db=knowledge_db if knowledge_db.is_file() else None,
        source_game_version=game_version,
        pinned_commit=profile.pinned_commit,
    )


def import_terms_database(
    layout: LocalDataLayout,
    source: str | Path,
    *,
    protected_revisions: Iterable[str] | None = None,
) -> MaterializedRevision:
    """Validate an external ``terms.db`` and make it the active revision.

    The source file is opened read-only and never modified. The copy lands in a
    same-directory temporary file that is fsynced and then renamed, so the
    revision directory never holds a partially written database. An existing
    readable revision with the same identity is reused instead of copied
    again; a different database with the same identity (another schema, say)
    gets the unique ``-r<timestamp>-<rand>`` name so both can coexist.
    """
    path = Path(source)
    if not path.is_absolute():
        raise LocalDataError("the import path must be absolute")
    if not path.is_file():
        raise LocalDataError("the import path is not a regular file")
    metadata = validate_terms_database(path)
    identity = dictionary_revision(path)
    if not safe_revision_name(identity):
        raise LocalDataError("the imported dictionary identity is not usable")

    with layout.write_session():
        existing = layout.terms_db_path(identity)
        if existing.is_file():
            try:
                if dictionary_revision(existing) == identity:
                    revision = identity
                else:
                    revision = unique_revision(identity)
            except Exception:  # noqa: BLE001 - an unreadable leftover is replaced by a new name
                revision = unique_revision(identity)
        else:
            revision = identity
        target_dir = layout.revision_dir(revision)
        target_dir.mkdir(parents=True, exist_ok=True)
        target = layout.terms_db_path(revision)
        if not target.is_file() or dictionary_revision(target) != identity:
            descriptor, temporary = tempfile.mkstemp(
                prefix=f".{TERMS_DB_NAME}.", dir=target_dir
            )
            try:
                # The imported database stays read-only. The temporary copy is
                # written and flushed through the one writable handle mkstemp
                # returned: on Windows a handle opened "rb" cannot be
                # fsynced (FlushFileBuffers answers EBADF), and reopening the
                # path would add a second writer between copy and rename. A
                # failed write or flush propagates; it is never a successful
                # import.
                try:
                    target_handle = os.fdopen(descriptor, "wb")
                except BaseException:
                    os.close(descriptor)
                    raise
                with target_handle:
                    with open(path, "rb") as source_handle:
                        shutil.copyfileobj(source_handle, target_handle)
                    target_handle.flush()
                    os.fsync(target_handle.fileno())
                os.replace(temporary, target)
            except BaseException:
                with contextlib.suppress(OSError):
                    os.unlink(temporary)
                raise
        layout.write_active(
            revision,
            terms=True,
            knowledge=False,
            source_game_version=metadata.get("source_game_version") or None,
            pinned_commit=metadata.get("source_commit") or None,
        )
        layout.cleanup(keep=revision, protected_revisions=protected_revisions)
    return MaterializedRevision(
        revision=revision,
        terms_db=layout.terms_db_path(revision),
        knowledge_db=None,
        source_game_version=metadata.get("source_game_version") or None,
        pinned_commit=metadata.get("source_commit") or None,
    )
