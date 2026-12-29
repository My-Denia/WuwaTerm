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
its own dictionary identity. A second import with the same Chinese/English
dictionary identity but different localized rows, table contract or
result-affecting metadata coexists under a unique name instead of reusing the
earlier database's directory. Nothing here trusts a name read from disk: the
pointer is validated against the revisions directory before it is followed.
"""

from __future__ import annotations

import contextlib
import errno
import json
import os
import re
import shutil
import sqlite3
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .constants import (
    ARIKATSU_REQUIRED_SOURCE_FILES,
    HTTP_SOURCE_METADATA_FILENAME,
    LOCALIZED_TERMS_REVISION_KEY,
    TERMS_BUILDER_VERSION,
    TERMS_BUILDER_VERSION_KEY,
    get_source_profile,
)
from .db import (
    LEGACY_SCHEMA_VERSIONS,
    SCHEMA_VERSION,
    compute_localized_terms_revision,
)
from .lookup import TermService

ACTIVE_FILE_NAME = "active.json"
REVISIONS_DIR_NAME = "revisions"
SOURCE_DIR_NAME = "source"
TERMS_DB_NAME = "terms.db"
KNOWLEDGE_DB_NAME = "knowledge.db"
ACTIVE_FORMAT_VERSION = 1
REVISION_MAX_LENGTH = 128
# The cross-process writer lock. It lives beside active.json and is never
# deleted: unlinking it would let the next writer lock a different file than
# the one another writer still holds.
LOCK_FILE_NAME = ".local-data.lock"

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


# Every layout over the same directory shares one in-process lock, exactly as
# two processes share the file lock below. The key is the normalized real path,
# so a relative spelling, a symlink or (on Windows) different capitalization
# cannot create a second writer slot for one directory.
_PROCESS_LOCKS: dict[str, threading.Lock] = {}
_PROCESS_LOCKS_GUARD = threading.Lock()


def _process_lock(key_path: Path) -> threading.Lock:
    key = os.path.normcase(os.path.realpath(key_path))
    with _PROCESS_LOCKS_GUARD:
        lock = _PROCESS_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _PROCESS_LOCKS[key] = lock
        return lock


@contextlib.contextmanager
def _file_lock(data_dir: Path, *, lock_name: str = LOCK_FILE_NAME):
    """Hold the one cross-process writer lock for ``data_dir``, or raise busy.

    ``flock`` on POSIX and ``msvcrt.locking`` on Windows bind the lock to an
    open handle; the operating system drops it when the process exits, even
    after a crash, so a dead writer can never wedge the directory. The lock is
    taken on byte 0 before anything is written: a Windows byte-range lock is
    mandatory, so a second writer that wrote first would collide with the
    holder's lock instead of reporting busy. Only real lock contention is
    translated to :class:`LocalDataBusyError`; a read-only or full filesystem
    keeps its own error.
    """
    directory = Path(os.path.realpath(data_dir))
    directory.mkdir(parents=True, exist_ok=True)
    handle = os.fdopen(
        os.open(directory / lock_name, os.O_RDWR | os.O_CREAT, 0o600),
        "r+b",
        buffering=0,
    )
    locked = False
    try:
        handle.seek(0)
        try:
            if os.name == "nt":
                import msvcrt

                # Typeshed hides msvcrt's members behind ``sys.platform ==
                # "win32"``, so a Linux type check cannot see them; getattr
                # keeps the Windows-only calls untyped instead of a
                # platform-specific ignore unused on the other platform.
                getattr(msvcrt, "locking")(
                    handle.fileno(), getattr(msvcrt, "LK_NBLCK"), 1
                )
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if not _lock_contention(exc):
                raise
            raise LocalDataBusyError(
                "another instance is writing the local data directory"
            ) from exc
        locked = True
        yield
    finally:
        try:
            if locked:
                handle.seek(0)
                if os.name == "nt":
                    import msvcrt

                    getattr(msvcrt, "locking")(
                        handle.fileno(), getattr(msvcrt, "LK_UNLCK"), 1
                    )
                else:
                    import fcntl

                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            handle.close()


@contextlib.contextmanager
def writer_lock(directory: str | Path, *, lock_name: str = LOCK_FILE_NAME):
    """Hold one in-process and cross-process writer slot in ``directory``.

    This is the same slot :meth:`LocalDataLayout.write_session` takes, exposed
    for another local state directory (the installed Web workbench store) so
    two writers of one directory cannot run at once. The directory is created
    when missing, and both locks are resolved now, not when a caller built its
    path object. Raises :class:`LocalDataBusyError` when another writer holds
    it; the OS releases the file lock on process exit, including a crash.
    """
    path = Path(directory)
    lock = _process_lock(path / lock_name)
    if not lock.acquire(blocking=False):
        raise LocalDataBusyError("another local data write is in progress")
    try:
        with _file_lock(path, lock_name=lock_name):
            yield
    finally:
        lock.release()


def user_data_root() -> Path:
    """The per-user WuwaTerm data root, independent of the working directory.

    Windows keeps machine-local state under ``%LOCALAPPDATA%\\WuwaTerm``;
    POSIX follows XDG under ``${XDG_DATA_HOME:-~/.local/share}/wuwaterm``.
    Core's dictionary lives in ``core-data`` below it and installed Web
    workbench builds live beside that, so both survive a new bundle.
    """
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or str(
            Path.home() / "AppData" / "Local"
        )
        return Path(base) / "WuwaTerm"
    base = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(base) / "wuwaterm"


def _lock_contention(exc: OSError) -> bool:
    """Whether a failed lock means another writer, not a broken filesystem."""
    if os.name == "nt":
        return exc.errno in (
            errno.EACCES,
            errno.EAGAIN,
            errno.EDEADLK,
        ) or getattr(exc, "winerror", None) in (32, 33)
    return exc.errno in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK)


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
    def write_session(self):
        """Hold the one writer slot for this data directory.

        The slot is in-process and cross-process: a second thread, a second
        ``LocalDataLayout`` or a second Core instance over the same directory
        is refused with :class:`LocalDataBusyError` rather than waiting or
        writing over a revision it never saw. An update builds for minutes and
        an import copies for seconds, so the whole operation holds the slot
        from its first directory write to the cleanup after activation.

        Both lock keys are resolved here, not when the layout was built: a
        directory or a symlink may only appear afterwards, and then the
        in-process key and the file-lock path have to agree. The lock file is
        created inside the data directory, which is why a session creates that
        directory. The OS releases the lock on process exit (including a
        crash); the context manager releases it on normal exit and on any
        exception.
        """
        with writer_lock(self.data_dir):
            yield self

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
        payload: dict[str, Any] = {
            "format": ACTIVE_FORMAT_VERSION,
            "revision": revision,
            "terms": bool(terms),
            "knowledge": effective_knowledge,
            "source_game_version": source_game_version,
        }
        if pinned_commit:
            payload["pinned_commit"] = pinned_commit
        atomic_write_json(self.active_path, payload, cancel_event=cancel_event)
        return ActiveRevision(
            revision=revision,
            terms=bool(terms),
            knowledge=effective_knowledge,
            source_game_version=source_game_version,
            pinned_commit=pinned_commit,
        )

    # -- Cleanup -----------------------------------------------------------

    def cleanup(
        self,
        *,
        keep: str | None = None,
        previous: ActiveRevision | None = None,
        protected_revisions: Iterable[str] | None = None,
    ) -> list[str]:
        """Delete revisions nothing needs any more.

        ``protected_revisions=None`` is fail-safe: the caller did not state
        what must stay readable, so NOTHING is deleted. An explicit iterable
        (including ``[]``) opts into cleanup under the policy below.

        Keep the active revision and every name the caller protects. For
        rollback prefer the previous active revision, then the newest readable
        one. Restoring a backup can reorder directory timestamps.
        "Readable" means a real terms database that passes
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
        candidates.sort(
            key=lambda entry: (
                previous is not None and entry.name == previous.revision,
                _last_modified(entry),
            ),
            reverse=True,
        )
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


def atomic_write_json(
    path: str | Path,
    payload: Mapping[str, Any],
    *,
    cancel_event: threading.Event | None = None,
) -> None:
    """Write one JSON document so a reader sees the old file or the new one.

    A same-directory temporary file is written, flushed and fsynced, then
    replaced onto ``path``. On Windows a reader holding the target open for an
    instant can make the replace fail with ``PermissionError``; the short
    bounded retry below is the one the active pointer has always used. Any
    failure leaves the previous file in place and removes the temporary file.
    """
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(
        prefix=f".{target.name}.", dir=target.parent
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
        _replace_file(Path(temporary), target, cancel_event)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temporary)
        raise


def _replace_file(
    temporary: Path, target: Path, cancel_event: threading.Event | None
) -> None:
    delay = _ACTIVE_REPLACE_BACKOFF_SECONDS
    for attempt in range(_ACTIVE_REPLACE_ATTEMPTS):
        if cancel_event is not None and cancel_event.is_set():
            raise UpdateCancelled("update cancelled before publishing")
        try:
            os.replace(temporary, target)
            return
        except PermissionError:
            if attempt == _ACTIVE_REPLACE_ATTEMPTS - 1:
                raise
        time.sleep(delay)
        delay *= 2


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
        service = TermService(path)
        try:
            metadata = dict(service.metadata())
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


def _readonly_connection(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)


def terms_database_is_current_build(
    terms_db: str | Path, *, metadata: Mapping[str, str] | None = None
) -> bool:
    """Whether a terms database was written by this terms build contract.

    A database written by this build records ``terms_builder_version``. Older
    schema-3 databases have no such flag: those created after native zh-Hant
    support used the current DDL whose ``term_localizations`` CHECK admits
    ``zh-Hant`` and stay current, while pre-zh-Hant schema-3 databases (CHECK
    only ja/ko) are readable but need one rebuild. This follows the table
    contract, not which localized rows happen to be present, so a legitimate
    localized subset is not rebuilt forever. Callers pass already-read
    metadata to avoid opening the database twice; without it this performs
    only one small metadata/DDL lookup, never a table scan.
    """
    path = Path(terms_db)
    if metadata is not None:
        if metadata.get("schema_version") != TERMS_SCHEMA_VERSION:
            return False
        flag = metadata.get(TERMS_BUILDER_VERSION_KEY)
        if flag is not None:
            return flag == TERMS_BUILDER_VERSION
    try:
        with contextlib.closing(_readonly_connection(path)) as conn:
            if metadata is None:
                rows = {
                    str(row[0]): str(row[1])
                    for row in conn.execute(
                        "SELECT key, value FROM metadata "
                        "WHERE key IN ('schema_version', ?)",
                        (TERMS_BUILDER_VERSION_KEY,),
                    )
                }
                if rows.get("schema_version") != TERMS_SCHEMA_VERSION:
                    return False
                flag = rows.get(TERMS_BUILDER_VERSION_KEY)
                if flag is not None:
                    return flag == TERMS_BUILDER_VERSION
            row = conn.execute(
                "SELECT sql FROM sqlite_master "
                "WHERE type = 'table' AND name = 'term_localizations'"
            ).fetchone()
            return row is not None and "zh-Hant" in str(row[0] or "")
    except (OSError, sqlite3.Error):
        return False


def _localized_terms_content_revision(path: Path) -> str:
    """Digest the actual localization rows instead of trusting metadata.

    A database without the schema-3 side table has no localized content; a
    distinct marker keeps that from colliding with the digest of an empty
    table. Read-only, so an imported or stored database is never opened for
    writing.
    """
    try:
        with contextlib.closing(_readonly_connection(path)) as conn:
            return compute_localized_terms_revision(conn)
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc).lower():
            return "absent"
        raise


def _terms_import_signature(
    terms_db: str | Path,
    *,
    identity: str | None = None,
    metadata: Mapping[str, str] | None = None,
) -> tuple[str, str, bool, tuple[tuple[str, str], ...]]:
    """Everything an import must match before an existing revision is reused.

    The dictionary revision covers the Chinese/English terms, the computed
    localization digest covers the actual side-table rows rather than only the
    recorded metadata value, the build-contract result distinguishes old and
    current schema-3 tables even when both lack a builder flag, and every
    metadata key that can change a result - schema, source provenance,
    builder-written lock exclusions - is kept. The derived
    ``localized_terms_revision`` key is excluded because the rows it summarizes
    are hashed directly above.
    """
    path = Path(terms_db)
    if metadata is not None and identity is not None:
        resolved_metadata = metadata
        resolved_identity = identity
    else:
        service = TermService(path)
        try:
            resolved_metadata = (
                metadata if metadata is not None else dict(service.metadata())
            )
            resolved_identity = (
                identity
                if identity is not None
                else service.dictionary_identity().revision
            )
        finally:
            service.close()
    localized = _localized_terms_content_revision(path)
    current_build = terms_database_is_current_build(
        path, metadata=resolved_metadata
    )
    result_metadata = tuple(
        sorted(
            (key, value)
            for key, value in resolved_metadata.items()
            if key != LOCALIZED_TERMS_REVISION_KEY
        )
    )
    return resolved_identity, localized, current_build, result_metadata


def _matches_import_signature(
    terms_db: Path,
    signature: tuple[str, str, bool, tuple[tuple[str, str], ...]],
) -> bool:
    try:
        return _terms_import_signature(terms_db) == signature
    except Exception:  # noqa: BLE001 - an unreadable leftover is not a match
        return False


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


def source_manifest_is_current(
    layout: LocalDataLayout,
    revision: str,
    *,
    profile_name: str | None = None,
) -> bool:
    """Whether a revision's recorded HTTP manifest covers all required files.

    Reads only ``source/.wuwaterm-source.json`` (no file hashing). Returns
    ``True`` when no HTTP download record exists (external imports, offline
    builds, or user-deleted cached sources) so those installs never loop or
    block translation; returns ``False`` only when a valid HTTP manifest for
    this profile and pinned commit lacks one or more required files.
    """
    profile = get_source_profile(profile_name)
    if profile.layout != "arikatsu_textmaps":
        return True
    metadata_path = layout.source_dir(revision) / HTTP_SOURCE_METADATA_FILENAME
    if metadata_path.is_symlink() or not metadata_path.is_file():
        return True
    try:
        raw = json.loads(metadata_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return True
    if (
        not isinstance(raw, dict)
        or raw.get("fetch_method") != "http"
        or raw.get("profile") != profile.name
        or raw.get("commit") != profile.pinned_commit
    ):
        return True
    files = raw.get("files")
    if not isinstance(files, dict):
        return True
    return all(rel in files for rel in ARIKATSU_REQUIRED_SOURCE_FILES)


def _active_pinned_source_revision(
    layout: LocalDataLayout, pinned_commit: str, profile_name: str | None
) -> tuple[ActiveRevision, dict[str, str]] | None:
    """The active revision when its readable dictionary names the pinned source.

    Source reuse and dictionary reuse are separate decisions. An older schema or
    an old-builder dictionary is still readable, and its validated source tree
    can seed a rebuild without downloading it again; whether its dictionary may
    be copied as-is is decided by the caller with
    :func:`terms_database_is_current_build`. The pointer's ``pinned_commit`` is
    not trusted alone: the dictionary's own metadata has to name the same
    source commit (and profile, when it records one), or the knowledge build
    would fail on the mismatch instead of rebuilding.
    """
    active = layout.read_active()
    if active is None or not active.terms or active.pinned_commit != pinned_commit:
        return None
    try:
        metadata = validate_terms_database(layout.terms_db_path(active.revision))
    except LocalDataError:
        return None
    if metadata.get("source_commit") != pinned_commit:
        return None
    if profile_name is not None and metadata.get("source_profile") not in (
        None,
        profile_name,
    ):
        return None
    return active, metadata


def _publish(
    layout: LocalDataLayout,
    pointer: ActiveRevision,
    *,
    activate: Callable[[ActiveRevision], Iterable[str]] | None,
    protected_revisions: Iterable[str] | None,
    cancel_event: threading.Event | None = None,
) -> None:
    """Make ``pointer`` active and remove what nothing needs any more.

    Without ``activate`` the pointer is written directly. The managed runtime
    passes an ``activate`` that loads the candidate generation first and
    swaps it only after the pointer moved; if it raises, the caller keeps the
    previous revision and cleanup does not run. It returns the revisions that
    running requests still read, and cleanup leaves those too.
    ``protected_revisions=None`` means the caller did not state what must stay
    readable, so nothing is deleted.
    """
    previous = layout.read_active() if protected_revisions is not None else None
    in_use: Iterable[str] = ()
    if activate is None:
        layout.write_active(
            pointer.revision,
            terms=pointer.terms,
            knowledge=pointer.knowledge,
            source_game_version=pointer.source_game_version,
            pinned_commit=pointer.pinned_commit,
            cancel_event=cancel_event,
        )
    else:
        in_use = activate(pointer)
    if protected_revisions is not None:
        protected_revisions = (*protected_revisions, *in_use)
    layout.cleanup(
        keep=pointer.revision, previous=previous, protected_revisions=protected_revisions
    )


def describe_source_failure(exc: BaseException) -> str | None:
    """Fixed, non-sensitive text for a classified source failure, if any.

    The HTTP adapter's :mod:`wuwaterm` imports are allowlisted (see
    ``scripts/check_architecture_boundaries.py``) and do not include
    :mod:`wuwaterm.data_source`, so the managed runtime reaches the
    downloader's classification through here. The import stays lazy like the
    one in :func:`update_revision`.
    """
    from .data_source import describe_source_failure as describe

    return describe(exc)


def local_update_diagnostic(exc: BaseException) -> str:
    """Keep the operation and a known manifest path, never the local path or URL."""
    message = str(exc).replace("\\", "/")
    resource = next(
        (path for path in ARIKATSU_REQUIRED_SOURCE_FILES if path in message), None
    )
    # Drop the entire path-bearing argument, including any quoted filename,
    # drive or URL scheme, and anything following it (e.g. a server response).
    prefix = re.split(r"(?<!\S)\S*/|[\r\n]", message, maxsplit=1)[0].rstrip()
    if message.startswith("HTTP error fetching "):
        prefix = "HTTP error fetching"
    if resource and resource not in prefix:
        prefix = f"{prefix} {resource}".strip()
    cause = f" ({type(exc.__cause__).__name__})" if exc.__cause__ is not None else ""
    return f"{type(exc).__name__}{cause}: {prefix[:300]}"


def source_failure_reason(exc: BaseException) -> str | None:
    """The validated ``SOURCE_FAILURE_REASONS`` member for ``exc``, or ``None``.

    A lazy forward to the one validation in ``data_source`` - the same
    allowlist reason :func:`describe_source_failure` sits behind. A
    ``LocalDataError`` or any other non-``DataSourceError`` simply has no
    reason to expose.
    """
    from .data_source import source_failure_reason as reason_for

    return reason_for(exc)


def update_revision(
    layout: LocalDataLayout,
    *,
    profile_name: str | None = None,
    base_url_prefix: str | None = None,
    protected_revisions: Iterable[str] | None = None,
    cancel_event: threading.Event | None = None,
    on_progress: Callable[[str, Mapping[str, Any]], None] | None = None,
    activate: Callable[[ActiveRevision], Iterable[str]] | None = None,
    force: bool = False,
) -> MaterializedRevision:
    """Download the pinned source, build both databases, and publish them.

    One writer session covers the whole operation, from the first directory
    it creates to the cleanup after the new revision is active, so a second
    Core instance on the same data directory reports busy instead of building
    a revision nobody will publish.

    The pointer moves only after both databases are complete, so an
    interrupted or cancelled update never leaves ``active.json`` naming a
    half-built revision. ``activate`` is the managed runtime's hook to load
    the candidate generation and swap it once the pointer moved; when it
    raises, the old revision stays active and nothing is cleaned up. The
    caller owns cancellation and progress display.

    ``force`` is the client's explicit rebuild request: a complete active
    revision is no longer copied, while a terms-only one is still reused so
    its missing knowledge base can be built without downloading again.
    """
    from .builder import build_database_atomic
    from .data_source import fetch_pinned_source_http, inspect_data_source
    from .knowledge_builder import build_knowledge_database

    profile = get_source_profile(profile_name)

    def check_cancelled() -> None:
        if cancel_event is not None and cancel_event.is_set():
            raise UpdateCancelled("update cancelled")

    def report(stage: str, fields: Mapping[str, Any] | None = None) -> None:
        check_cancelled()
        if on_progress is not None:
            on_progress(stage, dict(fields or {}))

    def download_progress(completed: int, total: int, downloaded: int) -> None:
        if completed == total and downloaded == 0:
            check_cancelled()
            return
        report(
            "downloading",
            {
                "completed_files": completed,
                "total_files": total,
                "downloaded_bytes": downloaded,
            },
        )

    with layout.write_session():
        revision = unique_revision(profile.pinned_commit)
        revision_dir = layout.revision_dir(revision)
        source_dir = layout.source_dir(revision)
        terms_db = layout.terms_db_path(revision)
        knowledge_db = layout.knowledge_db_path(revision)
        revision_dir.mkdir(parents=True, exist_ok=True)
        published = False
        try:
            pinned_result = _active_pinned_source_revision(
                layout, profile.pinned_commit, profile.name
            )
            pinned_active: ActiveRevision | None = None
            reusable: ActiveRevision | None = None
            if pinned_result is not None:
                pinned_active, pinned_metadata = pinned_result
                if terms_database_is_current_build(
                    layout.terms_db_path(pinned_active.revision),
                    metadata=pinned_metadata,
                ):
                    reusable = pinned_active
            # A forced rebuild of an already complete revision must not copy
            # the old dictionary; a terms-only revision keeps the fast path
            # because only its knowledge base is missing. A dictionary from an
            # old builder or schema is readable but not reusable: it is rebuilt
            # from the validated source tree instead. The source tree itself is
            # reused whenever the active revision names the same pinned source.
            reuse_terms = reusable is not None and (
                not force or not reusable.knowledge
            )
            check_cancelled()
            source: Path | None = None
            seed_source: Path | None = None
            if pinned_active is not None and (not force or not pinned_active.knowledge):
                candidate = layout.source_dir(pinned_active.revision)
                if not force and not candidate.exists():
                    # Earlier builds borrowed the previous revision's source
                    # without keeping a cache of their own. Only consider an
                    # HTTP seed here, never open a retained checkout.
                    seed_source = max(
                        (
                            path
                            for path in layout.revisions_dir.glob(
                                f"{profile.pinned_commit}-r*/{SOURCE_DIR_NAME}"
                            )
                            if not path.parent.is_symlink()
                            and not path.is_symlink()
                            and (path / HTTP_SOURCE_METADATA_FILENAME).is_file()
                        ),
                        key=_last_modified,
                        default=None,
                    )
                elif not force and (candidate / HTTP_SOURCE_METADATA_FILENAME).is_file():
                    # The HTTP fetcher verifies the pin and every digest, links
                    # verified files into this revision and fetches only gaps.
                    seed_source = candidate
                else:
                    try:
                        inspect_data_source(candidate, profile.name)
                    except Exception:  # noqa: BLE001 - fall back to a fresh download
                        pass
                    else:
                        source = candidate
            if source is None:
                fetch_pinned_source_http(
                    source_dir,
                    profile_name=profile.name,
                    base_url_prefix=base_url_prefix,
                    seed_dir=seed_source,
                    on_progress=download_progress,
                )
                source = source_dir
            check_cancelled()
            reused_terms = False
            if reuse_terms and reusable is not None:
                try:
                    shutil.copyfile(
                        layout.terms_db_path(reusable.revision), terms_db
                    )
                    validate_terms_database(terms_db)
                except (OSError, LocalDataError):
                    with contextlib.suppress(OSError):
                        terms_db.unlink()
                else:
                    reused_terms = True
            if not reused_terms:
                report("building_terms")
                build_database_atomic(
                    source,
                    terms_db,
                    profile_name=profile.name,
                    check_cancelled=check_cancelled,
                )
            check_cancelled()
            report("building_knowledge")
            build_knowledge_database(
                source,
                knowledge_db,
                terms_db_path=terms_db,
                profile_name=profile.name,
                check_cancelled=check_cancelled,
            )
            check_cancelled()

            metadata = read_terms_metadata(terms_db)
            pointer = ActiveRevision(
                revision=revision,
                terms=True,
                knowledge=knowledge_db.is_file(),
                source_game_version=metadata.get("source_game_version") or None,
                pinned_commit=profile.pinned_commit,
            )
            _publish(
                layout,
                pointer,
                activate=activate,
                protected_revisions=protected_revisions,
                cancel_event=cancel_event,
            )
            published = True
            return MaterializedRevision(
                revision=pointer.revision,
                terms_db=terms_db,
                knowledge_db=knowledge_db if knowledge_db.is_file() else None,
                source_game_version=pointer.source_game_version,
                pinned_commit=pointer.pinned_commit,
            )
        finally:
            # A failed or cancelled build never becomes active; its directory
            # is this run's own work, so remove it instead of leaving a
            # revision that looks importable but is not. The active check is
            # deliberate: if activation succeeded and a later step raised, the
            # pointer must never name a directory this cleanup removed.
            if not published:
                active = layout.read_active()
                if active is None or active.revision != revision:
                    shutil.rmtree(revision_dir, ignore_errors=True)


def import_terms_database(
    layout: LocalDataLayout,
    source: str | Path,
    *,
    protected_revisions: Iterable[str] | None = None,
    activate: Callable[[ActiveRevision], Iterable[str]] | None = None,
) -> MaterializedRevision:
    """Validate an external ``terms.db`` and make it the active revision.

    The source file is opened read-only and never modified. The copy lands in a
    same-directory temporary file that is fsynced and then renamed, so the
    revision directory never holds a partially written database. An existing
    readable revision whose Chinese/English terms, actual localized rows,
    build-contract state and result-affecting metadata all match is reused
    instead of copied again; a database with the same dictionary identity but
    different localizations, table contract or metadata (another schema or game
    version, say) gets the unique ``-r<timestamp>-<rand>`` name so both can
    coexist and the active pointer switches to the imported one. An existing
    revision database is never overwritten when the signature does not match;
    the copy always targets a fresh unoccupied revision path.

    Like an update, the import holds the one writer session and publishes
    through ``activate`` (see :func:`_publish`), so a failed activation leaves
    the previous revision active.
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
    try:
        source_signature = _terms_import_signature(
            path, identity=identity, metadata=metadata
        )
    except Exception as exc:  # noqa: BLE001 - any read failure is not a dictionary
        raise LocalDataError("the file is not a readable terms database") from exc

    with layout.write_session():
        existing = layout.terms_db_path(identity)
        revision = identity
        reuse_existing = False
        if existing.is_file() and _matches_import_signature(
            existing, source_signature
        ):
            reuse_existing = True
        elif existing.exists() or existing.is_symlink():
            # The usual identity directory holds a different database (or an
            # unreadable leftover). Never overwrite it: reuse a matching
            # active import revision or allocate a fresh name and copy there.
            active = layout.read_active()
            if (
                active is not None
                and active.revision != identity
                and not active.knowledge
                and _matches_import_signature(
                    layout.terms_db_path(active.revision), source_signature
                )
            ):
                revision = active.revision
                reuse_existing = True
            else:
                revision = unique_revision(identity)
                while (
                    layout.revision_dir(revision).exists()
                    or layout.revision_dir(revision).is_symlink()
                ):
                    revision = unique_revision(identity)
        target_dir = layout.revision_dir(revision)
        created_dir = not target_dir.exists()
        target_dir.mkdir(parents=True, exist_ok=True)
        target = layout.terms_db_path(revision)
        published = False
        try:
            if not reuse_existing:
                if target.exists() or target.is_symlink():
                    raise LocalDataError("the imported revision already exists")
                descriptor, temporary = tempfile.mkstemp(
                    prefix=f".{TERMS_DB_NAME}.", dir=target_dir
                )
                # The imported database stays read-only. The temporary copy is
                # written and flushed through the one writable handle mkstemp
                # returned: on Windows a handle opened "rb" cannot be
                # fsynced (FlushFileBuffers answers EBADF), and reopening the
                # path would add a second writer between copy and rename. A
                # failed write or flush propagates; it is never a successful
                # import.
                try:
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
            pointer = ActiveRevision(
                revision=revision,
                terms=True,
                knowledge=False,
                source_game_version=metadata.get("source_game_version") or None,
                pinned_commit=metadata.get("source_commit") or None,
            )
            _publish(
                layout,
                pointer,
                activate=activate,
                protected_revisions=protected_revisions,
            )
            published = True
        finally:
            # A failed publish removes only the directory this call created;
            # an existing revision is history and stays. The active check is
            # the same guard an update uses: a pointer that already names the
            # revision must never point at a directory removed here.
            if created_dir and not published:
                active = layout.read_active()
                if active is None or active.revision != revision:
                    shutil.rmtree(target_dir, ignore_errors=True)
    return MaterializedRevision(
        revision=pointer.revision,
        terms_db=layout.terms_db_path(pointer.revision),
        knowledge_db=None,
        source_game_version=pointer.source_game_version,
        pinned_commit=pointer.pinned_commit,
    )
