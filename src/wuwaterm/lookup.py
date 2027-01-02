"""Dictionary-first term lookup, unified immutable snapshots, and fuzzy matching."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import sqlite3
import threading
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Any, Literal

from .constants import (
    CATEGORY_ORDER,
    FREE_TEXT_LOCK_EXCLUSIONS_KEY,
    FREE_TEXT_LOCK_ZH_EXCLUSIONS_KEY,
    LOCALIZED_TERM_LANGS,
    LOWERCASE_ENGLISH_PAIRS_KEY,
)
from .exclusion_metadata import (
    parse_free_text_lock_exclusions,
    parse_free_text_zh_lock_exclusions,
    parse_lowercase_english_pairs,
)
from .fuzzy_index import FuzzyIndex, source_priority as _source_priority
from .models import (
    LocalizedMatchKind,
    LocalizedTermCandidate,
    LocalizedTermEntry,
    LookupCandidate,
    LookupResult,
    TermEntry,
)
from .name_boundary import NameBoundary
from .normalize import normalize_text
from .term_classification import (
    derived_reference_only_sources as derived_reference_only_sources,
    generic_speaker_system_label_sources,
    is_derived_name_entry as is_derived_name_entry,
    select_preferred_exact_entry,
)
from .term_matching import (
    TermSpanMatcher,
    exact_lockable_source_records,
    is_eligible_lockable,
    offline_spellings,
    uninflected_english_surfaces,
)

LOGGER = logging.getLogger(__name__)

LocalizedSourceLang = Literal["zh", "en", "ja", "ko"]
LOCALIZED_SOURCE_LANGS: tuple[LocalizedSourceLang, ...] = ("zh", "en", "ja", "ko")
LocalizedMatchMode = Literal["exact", "candidates"]
TERM_MATCH_LIMIT = 5

_LOCALIZED_ORDER_BY = "t.priority, length(t.zh), t.category, t.source_file, t.source_id, t.id"
_LOCALIZED_SELECT = (
    "SELECT t.zh, t.en, lja.surface, lko.surface, t.category "
)
_LOCALIZED_JOINS = (
    "LEFT JOIN term_localizations AS lja ON lja.term_id = t.id AND lja.lang = 'ja' "
    "LEFT JOIN term_localizations AS lko ON lko.term_id = t.id AND lko.lang = 'ko' "
)


class LocalizedTermsUnavailableError(RuntimeError):
    """Raised when the mounted dictionary has no readable JA/KO localization table."""


def preferred_exact_entry(
    service: TermService,
    query: str,
    *,
    source_lang: Literal["en", "zh"] | None = None,
    in_prose: bool = False,
) -> TermEntry | None:
    norm = normalize_text(query)
    if not norm:
        return None
    entries = service.exact_entries(norm, in_prose=in_prose)
    if source_lang:
        entries = tuple(
            row for row in entries
            if (
                (row.en_norm or normalize_text(row.en))
                if source_lang == "en"
                else (row.zh_norm or normalize_text(row.zh))
            ) == norm
        )
    return select_preferred_exact_entry(entries, query)


def free_text_exclusions(
    metadata: Mapping[str, str], *, logger: logging.Logger | None = None
) -> frozenset[str]:
    active_logger = LOGGER if logger is None else logger
    surfaces: set[str] = set()
    for key, parser in (
        (FREE_TEXT_LOCK_EXCLUSIONS_KEY, parse_free_text_lock_exclusions),
        (FREE_TEXT_LOCK_ZH_EXCLUSIONS_KEY, parse_free_text_zh_lock_exclusions),
    ):
        if (value := metadata.get(key)) is None:
            continue
        try:
            rows = parser(value)
        except (TypeError, ValueError):
            active_logger.warning("ignoring invalid %s metadata; every dictionary surface stays lockable", key)
            continue
        surfaces.update(surface for surface, _occ, _aligned in rows)
    return frozenset(surfaces)


def lowercase_english_pairs(
    metadata: Mapping[str, str], *, logger: logging.Logger | None = None
) -> frozenset[tuple[str, str]]:
    if (value := metadata.get(LOWERCASE_ENGLISH_PAIRS_KEY)) is None:
        return frozenset()
    try:
        return frozenset(row[:2] for row in parse_lowercase_english_pairs(value))
    except (TypeError, ValueError):
        (logger or LOGGER).warning("ignoring invalid %s metadata; references keep the dictionary spelling", LOWERCASE_ENGLISH_PAIRS_KEY)
        return frozenset()


class ReviewSnapshotCache:
    """Thread-safe lazy cache for immutable derived review structures on one snapshot."""

    __slots__ = (
        "lock", "derived_reference_only", "name_boundary", "review_index",
        "auto_exclusions_entry", "matcher_revision", "hant_exclusions",
    )

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.derived_reference_only: frozenset[str] | None = None
        self.name_boundary: NameBoundary | None = None
        self.review_index: object = None
        self.auto_exclusions_entry: tuple[tuple[str | None, ...], frozenset[str]] | None = None
        self.matcher_revision: tuple[str, str] | None = None
        self.hant_exclusions: tuple[frozenset[str], frozenset[str]] | None = None


@dataclass(frozen=True)
class ReviewSnapshot:
    """One transaction's complete dictionary basis for pair review."""

    metadata: dict[str, str]
    entries: tuple[TermEntry, ...]
    revision: str | None = None
    zh_hant_surfaces: tuple[tuple[int, str, str], ...] = ()
    zh_hant_revision: str | None = None
    derived_cache: ReviewSnapshotCache | None = field(default=None, repr=False, compare=False)

    @property
    def term_count(self) -> int:
        return len(self.entries)


@dataclass(frozen=True)
class DictionaryIdentity:
    """Authoritative cryptographic dictionary identity and matching provenance."""

    revision: str
    schema_version: str | None
    source_commit: str | None
    source_game_version: str | None
    term_count: int


def canonical_json(value: object, *, sort_keys: bool = True, allow_nan: bool = False) -> bytes:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=sort_keys, allow_nan=allow_nan, separators=(",", ":")
    ).encode("utf-8")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def dictionary_revision(entries: Sequence[TermEntry]) -> str:
    rows = sorted(
        (e.category, e.source_file, e.source_id, e.text_key, e.zh, e.en, e.pinyin, e.pinyin_abbrev)
        for e in entries
    )
    return sha256_bytes(canonical_json(("wuwaterm-review-dictionary-v1", rows), sort_keys=False))


def zh_hant_attribution_revision(
    entries: Sequence[TermEntry], zh_hant_surfaces: Sequence[tuple[int, str, str]]
) -> str | None:
    if not zh_hant_surfaces:
        return None
    by_id = {e.id: e for e in entries}
    rows = sorted(
        (e.category, e.source_file, e.source_id, e.text_key, e.zh, e.en, surface)
        for term_id, surface, _norm in zh_hant_surfaces
        if surface and "\n" not in surface and (e := by_id.get(term_id)) is not None and e.zh and e.en
    )
    if not rows:
        return None
    return sha256_bytes(canonical_json(("wuwaterm-zh-hant-attribution-v1", rows), sort_keys=False))


class LockableSurfaces(tuple):
    """Surface pairs with the exclusions needed for normalized matching."""

    excluded_sources: frozenset[str]

    def __new__(
        cls,
        items: Sequence[tuple[str, tuple[str, str]]],
        *,
        excluded_sources: frozenset[str] = frozenset(),
    ) -> LockableSurfaces:
        self = tuple.__new__(cls, items)
        self.excluded_sources = excluded_sources
        return self


@dataclass(frozen=True)
class LockableSnapshot:
    """Immutable term-locking, reference, and Aho-Corasick bundle for one revision."""

    entries: tuple[TermEntry, ...]
    eligible_lockable: LockableSurfaces
    nfkc_spellings: frozenset[str]
    reference_only_sources: frozenset[str]
    matcher: TermSpanMatcher
    hant_official_sources: frozenset[str]


def _exact_entry_order(entry: TermEntry) -> tuple[object, ...]:
    return (
        CATEGORY_ORDER.get(entry.category, 999),
        len(entry.zh),
        entry.category,
        entry.source_file,
        entry.source_id,
        entry.id,
    )


def zh_hant_source_records(
    entries: Sequence[TermEntry], zh_hant_surfaces: Sequence[tuple[int, str, str]]
) -> dict[str, tuple[TermEntry, ...]]:
    if not zh_hant_surfaces:
        return {}
    by_id = {e.id: e for e in entries}
    grouped: dict[str, list[TermEntry]] = {}
    for term_id, surface, _norm in zh_hant_surfaces:
        if surface and "\n" not in surface and (e := by_id.get(term_id)) is not None and e.zh and e.en:
            grouped.setdefault(surface, []).append(e)
    return {
        surface: tuple(sorted(owners, key=_exact_entry_order)) if len(owners) > 1 else tuple(owners)
        for surface, owners in grouped.items()
    }


def build_lockable_snapshot(
    metadata: Mapping[str, str],
    entries: Sequence[TermEntry],
    *,
    logger: logging.Logger | None = None,
    reference_only: frozenset[str] | None = None,
    zh_hant_surfaces: Sequence[tuple[int, str, str]] = (),
    name_boundary: NameBoundary | None = None,
) -> LockableSnapshot:
    entries = tuple(entries)
    sources = exact_lockable_source_records(entries)
    hant_owners = zh_hant_source_records(entries, zh_hant_surfaces)
    base_excluded = free_text_exclusions(metadata, logger=logger) | generic_speaker_system_label_sources(entries)
    excluded = base_excluded | {
        s for s, owners in hant_owners.items()
        if s not in sources and all(o.zh in base_excluded for o in owners)
    }
    aliases = {s: owners for s, owners in hant_owners.items() if s not in sources and s not in excluded}
    for surface, owners in aliases.items():
        for entry in owners:
            if entry.zh not in excluded:
                sources[surface] = (entry.zh, entry.en, entry.category)
                break
    hant_official_sources = frozenset(aliases.keys() & sources.keys())
    variants, nfkc_spellings = offline_spellings(sources, excluded)
    sources.update(variants)
    for surface in excluded:
        sources.pop(surface, None)

    pairs: dict[tuple[str, str], tuple[str, str]] = {}
    rows = [
        (src, pairs.setdefault((off[0], off[1]), (off[0], off[1])))
        for src, off in sources.items()
        if is_eligible_lockable(src, off)
    ]
    eligible_lockable = LockableSurfaces(rows, excluded_sources=excluded)
    base_ref_only = (
        reference_only if reference_only is not None else derived_reference_only_sources(entries)
    )
    resolved_ref_only = base_ref_only | {
        s for s, owners in aliases.items()
        if any(o.zh in base_ref_only for o in owners)
        or len({(o.zh, o.en) for o in owners}) > 1
    }
    uninflected = uninflected_english_surfaces(entries)
    del hant_owners, aliases, sources, variants, pairs, rows
    matcher = TermSpanMatcher.build(
        eligible_lockable,
        nfkc_spellings=nfkc_spellings,
        include_plural=True,
        uninflected=uninflected,
        official_equivalent_sources=hant_official_sources,
        name_boundary=name_boundary or NameBoundary(entries, zh_hant_surfaces),
    )
    return LockableSnapshot(
        entries=entries,
        eligible_lockable=eligible_lockable,
        nfkc_spellings=nfkc_spellings,
        reference_only_sources=resolved_ref_only,
        matcher=matcher,
        hant_official_sources=hant_official_sources,
    )


def _build_exact_index(entries: tuple[TermEntry, ...]) -> Mapping[str, tuple[TermEntry, ...]]:
    grouped: dict[str, list[TermEntry]] = {}
    for entry in sorted(entries, key=_exact_entry_order):
        zh_norm = entry.zh_norm or normalize_text(entry.zh)
        grouped.setdefault(zh_norm, []).append(entry)
        en_norm = entry.en_norm or normalize_text(entry.en)
        if en_norm != zh_norm:
            grouped.setdefault(en_norm, []).append(entry)
    return MappingProxyType({s: tuple(rows) for s, rows in grouped.items()})


def _build_zh_hant_exact_index(
    entries: tuple[TermEntry, ...], zh_hant_surfaces: tuple[tuple[int, str, str], ...]
) -> Mapping[str, tuple[TermEntry, ...]]:
    if not zh_hant_surfaces:
        return MappingProxyType({})
    by_id = {e.id: e for e in entries}
    grouped: dict[str, list[TermEntry]] = {}
    for term_id, _surface, normalized in zh_hant_surfaces:
        if normalized and (entry := by_id.get(term_id)) is not None:
            grouped.setdefault(normalized, []).append(entry)
    return MappingProxyType({s: tuple(sorted(rows, key=_exact_entry_order)) for s, rows in grouped.items()})


class DictionarySnapshot:
    """Unified immutable snapshot for a single committed dictionary revision."""

    __slots__ = (
        "_storage_stamp", "_metadata", "_entries", "_zh_hant_surfaces",
        "_zh_hant_revision", "_zh_hant_revision_ready", "_localized_terms_available",
        "_derived_lock", "_dictionary_identity", "_dictionary_identity_digest",
        "_exact_index", "_zh_hant_exact_index", "_fuzzy_index",
        "_lockable_snapshot", "_review_cache",
    )

    def __init__(
        self,
        *,
        storage_stamp: tuple[object, ...],
        metadata: Mapping[str, str],
        entries: tuple[TermEntry, ...],
        zh_hant_surfaces: tuple[tuple[int, str, str], ...] = (),
        localized_terms_available: bool = False,
    ) -> None:
        self._storage_stamp = storage_stamp
        self._metadata: Mapping[str, str] = MappingProxyType(dict(metadata))
        self._entries = entries
        self._zh_hant_surfaces = zh_hant_surfaces
        self._zh_hant_revision: str | None = None
        self._zh_hant_revision_ready = False
        self._localized_terms_available = localized_terms_available
        self._derived_lock = threading.Lock()
        self._dictionary_identity: DictionaryIdentity | None = None
        self._dictionary_identity_digest: str | None = None
        self._exact_index: Mapping[str, tuple[TermEntry, ...]] | None = None
        self._zh_hant_exact_index: Mapping[str, tuple[TermEntry, ...]] | None = None
        self._fuzzy_index: FuzzyIndex | None = None
        self._lockable_snapshot: LockableSnapshot | None = None
        self._review_cache = ReviewSnapshotCache()

    @property
    def storage_stamp(self) -> tuple[object, ...]:
        return self._storage_stamp

    @property
    def metadata(self) -> Mapping[str, str]:
        return self._metadata

    @property
    def entries(self) -> tuple[TermEntry, ...]:
        return self._entries

    @property
    def term_count(self) -> int:
        return len(self._entries)

    @property
    def zh_hant_surfaces(self) -> tuple[tuple[int, str, str], ...]:
        return self._zh_hant_surfaces

    @property
    def zh_hant_revision(self) -> str | None:
        if not self._zh_hant_revision_ready:
            with self._derived_lock:
                if not self._zh_hant_revision_ready:
                    self._zh_hant_revision = zh_hant_attribution_revision(self._entries, self._zh_hant_surfaces)
                    self._zh_hant_revision_ready = True
        return self._zh_hant_revision

    @property
    def localized_terms_available(self) -> bool:
        return self._localized_terms_available

    @property
    def dictionary_identity(self) -> DictionaryIdentity:
        if self._dictionary_identity is None:
            with self._derived_lock:
                if self._dictionary_identity is None:
                    self._dictionary_identity = DictionaryIdentity(
                        revision=dictionary_revision(self._entries),
                        schema_version=self._metadata.get("schema_version"),
                        source_commit=self._metadata.get("source_commit"),
                        source_game_version=self._metadata.get("source_game_version"),
                        term_count=len(self._entries),
                    )
        return self._dictionary_identity

    @property
    def dictionary_identity_digest(self) -> str:
        if self._dictionary_identity_digest is None:
            identity, hant_rev = self.dictionary_identity, self.zh_hant_revision
            with self._derived_lock:
                if self._dictionary_identity_digest is None:
                    payload: dict[str, object] = {
                        "revision": identity.revision,
                        "metadata": tuple(sorted(self._metadata.items())),
                    }
                    if hant_rev is not None:
                        payload["zh_hant_revision"] = hant_rev
                    self._dictionary_identity_digest = sha256_bytes(canonical_json(payload))
        return self._dictionary_identity_digest

    @property
    def derived_reference_only_sources(self) -> frozenset[str]:
        if (cached := self._review_cache.derived_reference_only) is None:
            with self._review_cache.lock:
                if (cached := self._review_cache.derived_reference_only) is None:
                    cached = derived_reference_only_sources(self._entries)
                    self._review_cache.derived_reference_only = cached
        return cached

    @property
    def name_boundary(self) -> NameBoundary:
        if (cached := self._review_cache.name_boundary) is None:
            with self._review_cache.lock:
                if (cached := self._review_cache.name_boundary) is None:
                    cached = NameBoundary(self._entries, self._zh_hant_surfaces)
                    self._review_cache.name_boundary = cached
        return cached

    @property
    def review_snapshot(self) -> ReviewSnapshot:
        return ReviewSnapshot(
            metadata=dict(self._metadata),
            entries=self._entries,
            revision=self.dictionary_identity.revision,
            zh_hant_surfaces=self._zh_hant_surfaces,
            zh_hant_revision=self.zh_hant_revision,
            derived_cache=self._review_cache,
        )

    @property
    def exact_index(self) -> Mapping[str, tuple[TermEntry, ...]]:
        if self._exact_index is None:
            with self._derived_lock:
                if self._exact_index is None:
                    self._exact_index = _build_exact_index(self._entries)
        return self._exact_index

    @property
    def zh_hant_exact_index(self) -> Mapping[str, tuple[TermEntry, ...]]:
        if self._zh_hant_exact_index is None:
            with self._derived_lock:
                if self._zh_hant_exact_index is None:
                    self._zh_hant_exact_index = _build_zh_hant_exact_index(self._entries, self._zh_hant_surfaces)
        return self._zh_hant_exact_index

    @property
    def fuzzy_index(self) -> FuzzyIndex:
        if self._fuzzy_index is None:
            with self._derived_lock:
                if self._fuzzy_index is None:
                    self._fuzzy_index = FuzzyIndex.build(self._entries)
        return self._fuzzy_index

    def lockable_snapshot(self, *, logger: logging.Logger | None = None) -> LockableSnapshot:
        if self._lockable_snapshot is None:
            with self._derived_lock:
                if self._lockable_snapshot is None:
                    self._lockable_snapshot = build_lockable_snapshot(
                        self._metadata,
                        self._entries,
                        logger=logger,
                        reference_only=self.derived_reference_only_sources,
                        zh_hant_surfaces=self._zh_hant_surfaces,
                        name_boundary=self.name_boundary,
                    )
        return self._lockable_snapshot

    def warm(self, *, logger: logging.Logger | None = None) -> DictionarySnapshot:
        _ = self.dictionary_identity
        _ = self.review_snapshot
        _ = self.exact_index
        _ = self.zh_hant_exact_index
        _ = self.fuzzy_index
        _ = self.lockable_snapshot(logger=logger)
        return self


def _stat_tuple(path: Path) -> tuple[int, int, int, int, int]:
    st = os.stat(path)
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def _has_wal_sidecar(resolved: Path, direct: Path) -> bool:
    for base in (resolved, direct) if direct != resolved else (resolved,):
        if Path(f"{base}-wal").exists() or Path(f"{base}-shm").exists():
            return True
    return False


def _connect_readonly(path: Path) -> sqlite3.Connection:
    """Open a strictly read-only ``?mode=ro`` SQLite connection."""
    conn = sqlite3.connect(
        f"{path.resolve(strict=False).as_uri()}?mode=ro",
        uri=True,
        isolation_level=None,
        check_same_thread=False,
    )
    conn.row_factory = sqlite3.Row
    return conn


def _close_quietly(conn: sqlite3.Connection | None) -> None:
    if conn is not None:
        try:
            conn.close()
        except sqlite3.Error:
            pass


def _prefix_upper_bound(normalized: str) -> str | None:
    """Smallest UTF-8 string strictly above every string starting with ``normalized``."""
    prefix = list(normalized)
    while prefix and prefix[-1] == "\U0010ffff":
        prefix.pop()
    if not prefix:
        return None
    next_cp = ord(prefix[-1]) + 1
    if 0xD800 <= next_cp <= 0xDFFF:
        next_cp = 0xE000
    prefix[-1] = chr(next_cp)
    return "".join(prefix)


def _localized_sources(source_lang: LocalizedSourceLang) -> list[tuple[str, str, tuple[object, ...]]]:
    """Return ``(from_where_prefix, norm_col, params)`` scan specs for ``source_lang``."""
    if source_lang in LOCALIZED_TERM_LANGS:
        return [(
            "FROM term_localizations AS l JOIN terms AS t ON t.id = l.term_id "
            + _LOCALIZED_JOINS
            + "WHERE l.lang = ? AND ",
            "l.normalized",
            (source_lang,),
        )]
    col = "t.zh_norm" if source_lang == "zh" else "t.en_norm"
    scans: list[tuple[str, str, tuple[object, ...]]] = [("FROM terms AS t " + _LOCALIZED_JOINS + "WHERE ", col, ())]
    if source_lang == "zh":
        scans.append((
            "FROM term_localizations AS l JOIN terms AS t ON t.id = l.term_id "
            + _LOCALIZED_JOINS
            + "WHERE l.lang = 'zh-Hant' AND ",
            "l.normalized",
            (),
        ))
    return scans


def _iter_localized_queries(
    source_lang: LocalizedSourceLang, normalized: str, *, include_candidates: bool
) -> Iterator[tuple[LocalizedMatchKind, str, tuple[object, ...]]]:
    scans = _localized_sources(source_lang)
    for base, col, params in scans:
        yield ("exact", f"{_LOCALIZED_SELECT}{base}{col} = ? ORDER BY {_LOCALIZED_ORDER_BY}", (*params, normalized))
    if not include_candidates:
        return
    upper = _prefix_upper_bound(normalized)
    for base, col, params in scans:
        order = f"length({col}), {_LOCALIZED_ORDER_BY}"
        if upper is None:
            yield ("prefix", f"{_LOCALIZED_SELECT}{base}{col} > ? ORDER BY {order}", (*params, normalized))
        else:
            yield ("prefix", f"{_LOCALIZED_SELECT}{base}{col} > ? AND {col} < ? ORDER BY {order}", (*params, normalized, upper))
    if len(normalized) >= 2:
        for base, col, params in scans:
            order = f"length({col}), {_LOCALIZED_ORDER_BY}"
            yield ("contains", f"{_LOCALIZED_SELECT}{base}instr({col}, ?) > 1 ORDER BY {order}", (*params, normalized))


def _query_localized(
    conn: sqlite3.Connection,
    source_lang: LocalizedSourceLang,
    normalized: str,
    limit: int,
    *,
    include_candidates: bool,
) -> list[LocalizedTermCandidate]:
    """Run unified single-roundtrip ``LEFT JOIN`` localized lookup across ordered tiers."""
    matches: list[LocalizedTermCandidate] = []
    seen: set[tuple[str, str, str | None, str | None, str]] = set()
    for match_kind, sql, params in _iter_localized_queries(source_lang, normalized, include_candidates=include_candidates):
        if len(matches) >= limit:
            break
        cursor = conn.execute(sql, params)
        for row in cursor:
            zh, en, ja, ko, category = (
                str(row[0]), str(row[1]),
                str(row[2]) if row[2] is not None else None,
                str(row[3]) if row[3] is not None else None,
                str(row[4]),
            )
            identity = (zh, en, ja, ko, category)
            if identity in seen:
                continue
            seen.add(identity)
            matches.append(LocalizedTermCandidate(zh=zh, en=en, ja=ja, ko=ko, category=category, match_kind=match_kind))
            if len(matches) >= limit:
                break
        cursor.close()
    return matches


class TermService:
    def __init__(self, db_path: str | Path):
        self.db_path = Path(db_path)
        self._lock = threading.RLock()
        self._snapshot_stamp: tuple[object, ...] | None = None
        self._snapshot_cache: DictionarySnapshot | None = None
        self._version_conn: sqlite3.Connection | None = None
        self._version_inode: tuple[int, int] | None = None
        self._version_main_stat: tuple[int, int, int, int, int] | None = None
        self._version_data_version: int | None = None

    def _close_version_conn(self) -> None:
        conn = self._version_conn
        self._version_conn = self._version_inode = self._version_main_stat = self._version_data_version = None
        _close_quietly(conn)

    def close(self) -> None:
        with self._lock:
            self._snapshot_stamp = None
            self._snapshot_cache = None
            self._close_version_conn()

    def __del__(self) -> None:
        conn = getattr(self, "_version_conn", None)
        if conn is not None:
            self._version_conn = None
            _close_quietly(conn)

    def _read_snapshot_on_conn(
        self, conn: sqlite3.Connection, stamp: tuple[object, ...]
    ) -> tuple[DictionarySnapshot, str, int]:
        """Read journal_mode, metadata, terms, zh-Hant surfaces, and data_version in one transaction."""
        conn.execute("BEGIN DEFERRED")
        try:
            mode_row = conn.execute("PRAGMA journal_mode").fetchone()
            journal_mode = str(mode_row[0]).lower() if mode_row is not None else "delete"
            metadata = {
                str(r[0]): str(r[1])
                for r in conn.execute("SELECT key, value FROM metadata ORDER BY key").fetchall()
            }
            entries = tuple(
                TermEntry(
                    id=int(r[0]),
                    category=r[1],
                    source_file=r[2],
                    source_id=r[3],
                    text_key=r[4],
                    zh=r[5],
                    en=r[6],
                    pinyin=r[7],
                    pinyin_abbrev=r[8],
                    zh_norm=r[9] or "",
                    en_norm=r[10] or "",
                )
                for r in conn.execute(
                    "SELECT id, category, source_file, source_id, text_key, zh, en, "
                    "pinyin, pinyin_abbrev, zh_norm, en_norm "
                    "FROM terms ORDER BY priority, zh_norm, en_norm, category, source_file, source_id"
                ).fetchall()
            )
            localized_available = False
            zh_hant_surfaces: tuple[tuple[int, str, str], ...] = ()
            try:
                if conn.execute("SELECT 1 FROM term_localizations LIMIT 1").fetchone() is not None:
                    localized_available = True
                    zh_hant_surfaces = tuple(
                        (int(r[0]), str(r[1]), str(r[2]))
                        for r in conn.execute(
                            "SELECT term_id, surface, normalized FROM term_localizations WHERE lang = 'zh-Hant'"
                        ).fetchall()
                    )
            except sqlite3.OperationalError as exc:
                if "no such table" not in str(exc).lower():
                    raise
            dv_row = conn.execute("PRAGMA data_version").fetchone()
            data_version = int(dv_row[0]) if dv_row is not None else 0
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        return (
            DictionarySnapshot(
                storage_stamp=stamp,
                metadata=metadata,
                entries=entries,
                zh_hant_surfaces=zh_hant_surfaces,
                localized_terms_available=localized_available,
            ),
            journal_mode,
            data_version,
        )

    def snapshot(self) -> DictionarySnapshot:
        """Return the current immutable :class:`DictionarySnapshot` strictly read-only.

        In DELETE mode (no ``-wal``/``-shm``), keeps an idle ``?mode=ro`` handle
        to validate cache hits via ``PRAGMA data_version`` + stat without holding
        locks. When ``-wal`` or ``-shm`` exists (or non-DELETE journal mode),
        reads through a short-lived ``?mode=ro`` connection without caching.
        """
        with self._lock:
            path = self.db_path.resolve(strict=False)
            try:
                main_stat = _stat_tuple(path)
            except OSError:
                self._close_version_conn()
                self._snapshot_cache = self._snapshot_stamp = None
                raise

            if _has_wal_sidecar(path, self.db_path):
                self._close_version_conn()
                self._snapshot_cache = self._snapshot_stamp = None
                conn = _connect_readonly(path)
                try:
                    snap, _mode, _dv = self._read_snapshot_on_conn(conn, (str(path), main_stat))
                    return snap
                finally:
                    _close_quietly(conn)

            inode = (main_stat[0], main_stat[1])
            if self._version_conn is not None:
                if self._version_inode != inode:
                    self._close_version_conn()
                else:
                    try:
                        dv_row = self._version_conn.execute("PRAGMA data_version").fetchone()
                    except sqlite3.Error:
                        self._close_version_conn()
                    else:
                        if (
                            dv_row is not None
                            and int(dv_row[0]) == self._version_data_version
                            and main_stat == self._version_main_stat
                            and self._snapshot_cache is not None
                        ):
                            return self._snapshot_cache

            reused = self._version_conn is not None and self._version_inode == inode
            conn = self._version_conn if reused and self._version_conn is not None else _connect_readonly(path)
            keep_conn = False
            try:
                stamp: tuple[object, ...] = (str(path), main_stat)
                try:
                    snap, journal_mode, dv = self._read_snapshot_on_conn(conn, stamp)
                except sqlite3.Error:
                    if not reused:
                        raise
                    self._close_version_conn()
                    reused = False
                    conn = _connect_readonly(path)
                    snap, journal_mode, dv = self._read_snapshot_on_conn(conn, stamp)

                main_stat_after = _stat_tuple(path)
                if (
                    journal_mode == "delete"
                    and not _has_wal_sidecar(path, self.db_path)
                    and main_stat_after == main_stat
                ):
                    dv_after_row = conn.execute("PRAGMA data_version").fetchone()
                    if dv_after_row is not None and int(dv_after_row[0]) == dv:
                        if not reused and self._version_conn is not conn:
                            self._close_version_conn()
                        self._version_conn = conn
                        self._version_inode = inode
                        self._version_main_stat = main_stat_after
                        self._version_data_version = dv
                        self._snapshot_stamp = (str(path), main_stat_after, "delete", dv)
                        self._snapshot_cache = snap
                        keep_conn = True
                        return snap

                self._snapshot_cache = self._snapshot_stamp = None
                return snap
            except BaseException:
                self._snapshot_cache = self._snapshot_stamp = None
                if not reused:
                    self._close_version_conn()
                raise
            finally:
                if not keep_conn:
                    if reused and self._version_conn is conn:
                        self._close_version_conn()
                    else:
                        _close_quietly(conn)

    def lookup(self, query: str, limit: int = 5) -> LookupResult:
        query = query.strip()
        if not query:
            return LookupResult(query=query, exact=False, candidates=())
        if exact := self._exact(query):
            return LookupResult(query=query, exact=True, candidates=tuple(exact[:limit]))
        return LookupResult(query=query, exact=False, candidates=tuple(self._fuzzy(query, limit)))

    def lookup_exact(self, query: str, limit: int = 5) -> LookupResult:
        query = query.strip()
        if not query:
            return LookupResult(query=query, exact=False, candidates=())
        exact = self._exact(query)
        return LookupResult(query=query, exact=bool(exact), candidates=tuple(exact[:limit]))

    def lookup_trusted_pinyin(self, query: str) -> LookupCandidate | None:
        query = query.strip()
        if not query:
            return None
        snapshot = self.snapshot()
        exact = self._exact_from_snapshot(snapshot, query)
        return exact[0] if exact else snapshot.fuzzy_index.lookup_trusted_pinyin(query)

    def term_text(self, query: str) -> str | None:
        result = self.lookup(query, limit=5)
        if not result.candidates:
            return None
        if result.exact:
            return result.candidates[0].entry.en
        return "\n".join(
            f"{c.entry.zh} -> {c.entry.en} [{c.entry.category}, {c.score:.0f}]" for c in result.candidates
        )

    def entries(self) -> list[TermEntry]:
        return list(self.snapshot().entries)

    def localized_terms_available(self) -> bool:
        return self.snapshot().localized_terms_available

    def _localized_request(
        self, query: str, source_lang: LocalizedSourceLang, limit: int
    ) -> tuple[int, str] | None:
        if source_lang not in LOCALIZED_SOURCE_LANGS:
            raise ValueError("source_lang must be one of " + ", ".join(LOCALIZED_SOURCE_LANGS))
        bounded = max(1, min(int(limit), TERM_MATCH_LIMIT))
        query = query.strip()
        if not query:
            return None
        if not self.localized_terms_available():
            raise LocalizedTermsUnavailableError("the mounted terms database carries no localized term data")
        return bounded, normalize_text(query)

    def _read_localized(self, reader: Callable[[sqlite3.Connection], Any]) -> Any:
        try:
            conn = _connect_readonly(self.db_path.resolve(strict=False))
        except sqlite3.Error as exc:
            raise LocalizedTermsUnavailableError(str(exc)) from exc
        try:
            conn.execute("BEGIN DEFERRED")
            try:
                result = reader(conn)
                conn.execute("COMMIT")
                return result
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
        except sqlite3.OperationalError as exc:
            if "no such table" in str(exc).lower():
                raise LocalizedTermsUnavailableError("the mounted terms database has no term_localizations table") from exc
            raise LocalizedTermsUnavailableError(str(exc)) from exc
        except sqlite3.Error as exc:
            raise LocalizedTermsUnavailableError(str(exc)) from exc
        finally:
            _close_quietly(conn)

    def lookup_localized(
        self, query: str, source_lang: LocalizedSourceLang, limit: int = TERM_MATCH_LIMIT
    ) -> list[LocalizedTermEntry]:
        prepared = self._localized_request(query, source_lang, limit)
        if prepared is None:
            return []
        bounded, normalized = prepared
        candidates: list[LocalizedTermCandidate] = self._read_localized(
            lambda conn: _query_localized(conn, source_lang, normalized, bounded, include_candidates=False)
        )
        return [
            LocalizedTermEntry(zh=c.zh, en=c.en, ja=c.ja, ko=c.ko, category=c.category)
            for c in candidates
        ]

    def lookup_localized_candidates(
        self, query: str, source_lang: LocalizedSourceLang, limit: int = TERM_MATCH_LIMIT
    ) -> list[LocalizedTermCandidate]:
        prepared = self._localized_request(query, source_lang, limit)
        if prepared is None:
            return []
        bounded, normalized = prepared
        result: list[LocalizedTermCandidate] = self._read_localized(
            lambda conn: _query_localized(conn, source_lang, normalized, bounded, include_candidates=True)
        )
        return result

    def metadata(self) -> dict[str, str]:
        return dict(self.snapshot().metadata)

    def term_count(self) -> int:
        return self.snapshot().term_count

    def review_snapshot(self) -> ReviewSnapshot:
        return self.snapshot().review_snapshot

    def dictionary_identity(self) -> DictionaryIdentity:
        return self.snapshot().dictionary_identity

    def _exact_entries_from_snapshot(
        self, snapshot: DictionarySnapshot, normalized: str, *, in_prose: bool = False
    ) -> tuple[TermEntry, ...]:
        rows = snapshot.exact_index.get(normalized) or snapshot.zh_hant_exact_index.get(normalized, ())
        if in_prose:
            rows = tuple(row for row in rows if not is_derived_name_entry(row))
        if len(rows) < 2:
            return rows
        unique: dict[tuple[str, str, str], TermEntry] = {}
        for row in rows:
            unique.setdefault((row.zh, row.en, row.category), row)
        return tuple(unique.values())

    def exact_entries(self, normalized: str, *, in_prose: bool = False) -> tuple[TermEntry, ...]:
        return self._exact_entries_from_snapshot(self.snapshot(), normalized, in_prose=in_prose)

    def _exact_from_snapshot(self, snapshot: DictionarySnapshot, query: str) -> list[LookupCandidate]:
        candidates = [
            LookupCandidate(entry=row, score=100.0, reason="exact")
            for row in self._exact_entries_from_snapshot(snapshot, normalize_text(query))
        ]
        if len(candidates) > 1:
            candidates.sort(
                key=lambda c: (
                    CATEGORY_ORDER.get(c.entry.category, 999),
                    self._source_priority(c.entry),
                    len(c.entry.zh),
                    c.entry.en,
                    c.entry.source_id,
                )
            )
        return candidates

    def _exact(self, query: str) -> list[LookupCandidate]:
        return self._exact_from_snapshot(self.snapshot(), query)

    def _fuzzy(self, query: str, limit: int) -> list[LookupCandidate]:
        return self.snapshot().fuzzy_index.search(query, limit=limit)

    @staticmethod
    def _source_priority(entry: TermEntry) -> int:
        return _source_priority(entry)
