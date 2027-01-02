"""Read-only runtime lifecycle, revision checks, and query helpers for ``knowledge.db``.

Thread-safe, fail-closed wrapper around ``KnowledgeBaseReader`` shared by
``sentence``, ``application``, and ``wuwaterm_api`` without leaking local paths.
"""

from __future__ import annotations

import hashlib
import logging
import os
import sqlite3
import stat
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from itertools import chain
from pathlib import Path
from typing import Any, Literal

from .domain_knowledge import KnowledgeDecisionReason as KnowledgeDecisionReason
from .knowledge_db import (
    DEFAULT_MAX_CONTEXT_EN_SCALARS as DEFAULT_MAX_CONTEXT_EN_SCALARS,
    DEFAULT_MAX_CONTEXT_ZH_SCALARS as DEFAULT_MAX_CONTEXT_ZH_SCALARS,
    DEFAULT_MAX_CONTEXTS_PER_HIT as DEFAULT_MAX_CONTEXTS_PER_HIT,
    DEFAULT_MAX_RELATIONS_PER_HIT as DEFAULT_MAX_RELATIONS_PER_HIT,
    KnowledgeBaseError,
    KnowledgeBaseReader,
    KnowledgeBaseRevisionMismatchError,
    KnowledgeContextSnippet as KnowledgeContextSnippet,
    KnowledgeEvidenceKind as KnowledgeEvidenceKind,
    KnowledgeMatchReason as KnowledgeMatchReason,
    KnowledgeQueryHit as KnowledgeQueryHit,
    KnowledgeRelationDirection as KnowledgeRelationDirection,
    KnowledgeRelationEvidence as KnowledgeRelationEvidence,
    KnowledgeSourceProvenance as KnowledgeSourceProvenance,
    curated_translation_senses,
    kb_builder_identity_mismatches,
)
from .lookup import DictionarySnapshot, TermService, free_text_exclusions, lowercase_english_pairs
from .term_matching import UnifiedLexiconScanner

LOGGER = logging.getLogger(__name__)

KnowledgeStatusReason = Literal[
    "ok", "unconfigured", "missing", "revision_mismatch", "unreadable", "terms_unavailable"
]
KnowledgeQueryMode = Literal["lexical"]

_HASH_CHUNK_BYTES = 64 * 1024
_QUERY_MAX_TOP_K = 10
_OPEN_RETRY_LIMIT = 4
_FAILURE_COOLDOWN_SECONDS = 5.0
_FAILURE_COOLDOWN_MAX_SECONDS = 60.0


class KnowledgeUnavailableError(RuntimeError):
    """Raised when companion ``knowledge.db`` is unconfigured or unusable (path-free)."""


@dataclass(frozen=True)
class KnowledgeBaseStatus:
    available: bool
    knowledge_revision: str | None = None
    terms_db_revision: str | None = None
    reason: KnowledgeStatusReason = "unconfigured"
    builder_mismatches: tuple[tuple[str, str, str], ...] = ()


@dataclass
class KnowledgeReadScope:
    """Track knowledge reads of one request without holding a reader."""

    cache_revision: str | None = None
    cacheable: bool = True

    @contextmanager
    def track(self) -> Iterator[None]:
        token = _read_scope.set(self)
        try:
            yield
        finally:
            _read_scope.reset(token)


_read_scope: ContextVar[KnowledgeReadScope | None] = ContextVar("knowledge_read_scope", default=None)


@dataclass(frozen=True)
class DomainKnowledgeQueryResult:
    knowledge_revision: str
    mode_used: KnowledgeQueryMode
    source_provenance: KnowledgeSourceProvenance
    hits: tuple[KnowledgeQueryHit, ...] = ()
    abstained: bool = False
    decision_reason: KnowledgeDecisionReason = "matched"


def _cap_context_text(value: str, max_scalars: int) -> tuple[str, bool]:
    return (value[:max_scalars].rstrip(), True) if len(value) > max_scalars else (value, False)


def project_knowledge_query_result(
    result: DomainKnowledgeQueryResult, *, request_id: str
) -> dict[str, Any]:
    """Project one knowledge query result onto plain dicts and scalars."""
    prov = result.source_provenance
    hits: list[dict[str, Any]] = []
    for item in result.hits:
        contexts: list[dict[str, Any]] = []
        for ctx in item.contexts[:DEFAULT_MAX_CONTEXTS_PER_HIT]:
            zh_text, zh_t = _cap_context_text(ctx.zh_text, DEFAULT_MAX_CONTEXT_ZH_SCALARS)
            en_text, en_t = _cap_context_text(ctx.en_text, DEFAULT_MAX_CONTEXT_EN_SCALARS)
            contexts.append(
                {
                    "context_kind": ctx.context_kind,
                    "source_file": ctx.source_file,
                    "text_key": ctx.text_key,
                    "zh_text": zh_text,
                    "en_text": en_text,
                    "truncated": ctx.truncated or zh_t or en_t,
                }
            )
        reason = item.match_reason
        hits.append(
            {
                "entity_id": item.entity_id,
                "source_surface": item.source_surface,
                "zh": item.zh,
                "en": item.en,
                "entity_type": item.entity_type,
                "trust_tier": item.trust_tier,
                "retrieval_channel": item.retrieval_channel,
                "score": item.score,
                "context_gloss": item.context_gloss,
                "source_file": item.source_file,
                "source_id": item.source_id,
                "match_reason": {
                    "primary_channel": reason.primary_channel,
                    "channels": list(reason.channels),
                    "evidence_kind": reason.evidence_kind,
                    "matched_spans": [{"start": s, "end": e} for s, e in reason.matched_spans],
                    "graph_boosted": reason.graph_boosted,
                    "anchor_entity_ids": list(reason.anchor_entity_ids),
                },
                "contexts": contexts,
                "relations": [
                    {
                        "relation_type": rel.relation_type,
                        "direction": rel.direction,
                        "related_entity_id": rel.related_entity_id,
                        "related_zh": rel.related_zh,
                        "related_en": rel.related_en,
                        "source_file": rel.source_file,
                        "evidence_key": rel.evidence_key,
                    }
                    for rel in item.relations[:DEFAULT_MAX_RELATIONS_PER_HIT]
                ],
                "lock_eligible": False,
            }
        )
    return {
        "request_id": request_id,
        "knowledge_revision": result.knowledge_revision,
        "mode_used": result.mode_used,
        "source_provenance": {
            "source_profile": prov.source_profile,
            "source_commit": prov.source_commit,
            "source_game_version": prov.source_game_version,
            "source_resource_version": prov.source_resource_version,
            "source_changelist": prov.source_changelist,
            "terms_db_revision": prov.terms_db_revision,
        },
        "hits": hits,
        "abstained": result.abstained,
        "decision_reason": result.decision_reason,
    }


StatKey = tuple[int, int, int, int, int]


def _stat_key_from_result(st: os.stat_result) -> StatKey:
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def _object_identity(key: StatKey) -> tuple[int, int, int, int]:
    return key[:4]


def _failure_cooldown_seconds(streak: int) -> float:
    return min(_FAILURE_COOLDOWN_SECONDS * float(2 ** max(streak - 1, 0)), _FAILURE_COOLDOWN_MAX_SECONDS)


def _file_sha256_and_stat(path: Path) -> tuple[str, StatKey] | None:
    """Compute SHA-256 and stat identity from one opened descriptor, or ``None`` if mutated."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        st_before = os.fstat(handle.fileno())
        if not stat.S_ISREG(st_before.st_mode):
            raise FileNotFoundError("not a regular file")
        before_key = _stat_key_from_result(st_before)
        while chunk := handle.read(_HASH_CHUNK_BYTES):
            digest.update(chunk)
        if _stat_key_from_result(os.fstat(handle.fileno())) != before_key:
            return None
    return digest.hexdigest(), before_key


def _close_reader_quietly(reader: KnowledgeBaseReader | None) -> None:
    if reader is not None:
        try:
            reader.close()
        except Exception:
            pass


class KnowledgeRuntime:
    """Thread-safe, revision-checked read-only runtime wrapper for ``knowledge.db``."""

    def __init__(
        self,
        knowledge_db_path: str | Path | None = None,
        *,
        logger: logging.Logger | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._path: Path | None = Path(knowledge_db_path) if knowledge_db_path is not None else None
        self._logger = LOGGER if logger is None else logger
        self._clock: Callable[[], float] = time.monotonic if clock is None else clock
        self._lock = threading.RLock()
        self._reader: KnowledgeBaseReader | None = None
        self._reader_revision: str | None = None
        self._reader_stat: StatKey | None = None
        self._knowledge_revision: str | None = None
        self._reader_builder_mismatches: tuple[tuple[str, str, str], ...] = ()
        self._stale_warned_key: tuple[object, ...] | None = None
        self._failed_key: tuple[str, StatKey] | None = None
        self._failed_until: float = 0.0
        self._failed_streak: int = 0
        self._warned_key: tuple[object, ...] | None = None
        self._thread_session = threading.local()
        self._lexicon_lock = threading.Lock()
        self._lexicons: dict[bool, tuple[DictionarySnapshot, KnowledgeBaseReader | None, UnifiedLexiconScanner]] = {}

    @property
    def path(self) -> Path | None:
        return self._path

    def close(self) -> None:
        with self._lock:
            self._close_locked()
        with self._lexicon_lock:
            self._lexicons.clear()

    def _close_locked(self) -> None:
        reader = self._reader
        self._reader = self._reader_revision = self._reader_stat = self._knowledge_revision = None
        self._reader_builder_mismatches = ()
        _close_reader_quietly(reader)

    def __del__(self) -> None:
        reader = getattr(self, "_reader", None)
        if reader is not None:
            self._reader = None
            _close_reader_quietly(reader)

    def _warn_once_locked(self, key: tuple[object, ...], message: str) -> None:
        if self._warned_key != key:
            self._warned_key = key
            self._logger.warning(message)

    def _clear_failed_locked(self) -> None:
        self._failed_key = None
        self._failed_until = 0.0
        self._failed_streak = 0

    def _mark_query_failed_locked(self, failed_reader: KnowledgeBaseReader) -> bool:
        if self._reader is not failed_reader:
            return False
        revision, stat_key = self._reader_revision, self._reader_stat
        self._close_locked()
        if revision is None or stat_key is None:
            return False
        key = (revision, stat_key)
        self._failed_streak = self._failed_streak + 1 if self._failed_key == key else 1
        self._failed_key = key
        self._failed_until = self._clock() + _failure_cooldown_seconds(self._failed_streak)
        return self._failed_streak == 1

    def _note_query_ok_locked(self, ok_reader: KnowledgeBaseReader) -> None:
        if self._reader is ok_reader and self._failed_streak:
            self._clear_failed_locked()
            self._logger.info("companion knowledge database became readable again; knowledge retrieval re-enabled")

    def _resolve_reader_locked(
        self, service: TermService
    ) -> tuple[KnowledgeBaseReader | None, KnowledgeBaseStatus]:
        kb_path = self._path
        if kb_path is None:
            return None, KnowledgeBaseStatus(available=False, reason="unconfigured")
        try:
            expected_revision = service.snapshot().dictionary_identity.revision
        except Exception:
            self._close_locked()
            return None, KnowledgeBaseStatus(available=False, reason="terms_unavailable")
        try:
            st = os.stat(kb_path)
            if not stat.S_ISREG(st.st_mode):
                raise FileNotFoundError("not a regular file")
            stat_key = _stat_key_from_result(st)
        except OSError:
            self._close_locked()
            self._clear_failed_locked()
            self._warn_once_locked(
                ("missing", expected_revision),
                "companion knowledge database is missing; degrading to dictionary-only mode",
            )
            return None, KnowledgeBaseStatus(available=False, terms_db_revision=expected_revision, reason="missing")

        if self._failed_key == (expected_revision, stat_key) and self._clock() < self._failed_until:
            return None, KnowledgeBaseStatus(available=False, terms_db_revision=expected_revision, reason="unreadable")
        if (
            self._reader is not None
            and self._reader_revision == expected_revision
            and self._reader_stat == stat_key
            and self._knowledge_revision is not None
        ):
            return self._reader, KnowledgeBaseStatus(
                available=True,
                knowledge_revision=self._knowledge_revision,
                terms_db_revision=expected_revision,
                reason="ok",
                builder_mismatches=self._reader_builder_mismatches,
            )

        self._close_locked()
        for attempt in range(_OPEN_RETRY_LIMIT):
            if attempt > 0:
                try:
                    expected_revision = service.snapshot().dictionary_identity.revision
                except Exception:
                    self._close_locked()
                    return None, KnowledgeBaseStatus(available=False, reason="terms_unavailable")
            reader: KnowledgeBaseReader | None = None
            before_key = stat_key
            try:
                st_before = os.stat(kb_path)
                if not stat.S_ISREG(st_before.st_mode):
                    raise FileNotFoundError("not a regular file")
                before_key = _stat_key_from_result(st_before)
                reader = KnowledgeBaseReader(kb_path, expected_terms_db_revision=expected_revision)
                hash_result = _file_sha256_and_stat(kb_path)
                if hash_result is None or _object_identity(hash_result[1]) != _object_identity(before_key):
                    _close_reader_quietly(reader)
                    continue
                kb_revision = hash_result[0]
                st_after = os.stat(kb_path)
                if not stat.S_ISREG(st_after.st_mode):
                    _close_reader_quietly(reader)
                    raise FileNotFoundError("not a regular file")
                if _stat_key_from_result(st_after) != before_key:
                    _close_reader_quietly(reader)
                    continue
            except FileNotFoundError:
                _close_reader_quietly(reader)
                self._clear_failed_locked()
                self._warn_once_locked(
                    ("missing", expected_revision),
                    "companion knowledge database is missing; degrading to dictionary-only mode",
                )
                return None, KnowledgeBaseStatus(available=False, terms_db_revision=expected_revision, reason="missing")
            except KnowledgeBaseRevisionMismatchError:
                try:
                    st_now = os.stat(kb_path)
                    if stat.S_ISREG(st_now.st_mode) and _stat_key_from_result(st_now) != before_key:
                        continue
                except OSError:
                    pass
                self._clear_failed_locked()
                self._warn_once_locked(
                    ("revision_mismatch", expected_revision, before_key),
                    "companion knowledge database terms_db_revision mismatch; degrading to dictionary-only mode",
                )
                return None, KnowledgeBaseStatus(
                    available=False, terms_db_revision=expected_revision, reason="revision_mismatch"
                )
            except (KnowledgeBaseError, sqlite3.Error, OSError):
                _close_reader_quietly(reader)
                self._clear_failed_locked()
                self._warn_once_locked(
                    ("unreadable", expected_revision, stat_key),
                    "companion knowledge database could not be opened read-only; degrading to dictionary-only mode",
                )
                return None, KnowledgeBaseStatus(available=False, terms_db_revision=expected_revision, reason="unreadable")

            builder_mismatches = kb_builder_identity_mismatches(reader.metadata)
            self._reader = reader
            self._reader_revision = expected_revision
            self._reader_stat = before_key
            self._knowledge_revision = kb_revision
            self._reader_builder_mismatches = builder_mismatches
            if builder_mismatches:
                stale_key = (kb_revision, builder_mismatches)
                if self._stale_warned_key != stale_key:
                    self._stale_warned_key = stale_key
                    self._logger.warning(
                        "companion knowledge database builder metadata is stale or drifted "
                        "(%s); continuing with existing artifact until rebuilt",
                        "; ".join(f"{f}={a!r}, expected {e!r}" for f, a, e in builder_mismatches),
                    )
            else:
                self._stale_warned_key = None
            self._failed_until = 0.0
            self._warned_key = None
            return reader, KnowledgeBaseStatus(
                available=True,
                knowledge_revision=kb_revision,
                terms_db_revision=expected_revision,
                reason="ok",
                builder_mismatches=builder_mismatches,
            )

        self._clear_failed_locked()
        self._warn_once_locked(
            ("unreadable_concurrent_swap", expected_revision),
            "companion knowledge database changed repeatedly while opening; degrading to dictionary-only mode",
        )
        return None, KnowledgeBaseStatus(available=False, terms_db_revision=expected_revision, reason="unreadable")

    def status(self, service: TermService) -> KnowledgeBaseStatus:
        with self._lock:
            return self._resolve_reader_locked(service)[1]

    @contextmanager
    def read_session(self, service: TermService) -> Iterator[None]:
        if self._path is None or getattr(self._thread_session, "active", None) is not None:
            yield
            return
        with ExitStack() as stack:
            try:
                pair = stack.enter_context(self._query_session(service))
            except KnowledgeUnavailableError:
                pair = None
            if pair is not None:
                self._thread_session.active = (service, pair)
                stack.callback(setattr, self._thread_session, "active", None)
            yield

    @contextmanager
    def _query_session(self, service: TermService) -> Iterator[tuple[KnowledgeBaseReader, str]]:
        pinned = getattr(self._thread_session, "active", None)
        if pinned is not None and pinned[0] is service:
            yield pinned[1]
            return
        with self._lock:
            reader, kb_status = self._resolve_reader_locked(service)
            if reader is None or not kb_status.available or kb_status.knowledge_revision is None:
                raise KnowledgeUnavailableError("domain knowledge base is unavailable")
            revision = kb_status.knowledge_revision
            session = reader.session()
            session.__enter__()
        try:
            yield reader, revision
        finally:
            session.__exit__(None, None, None)

    def _lexicon(self, snapshot: DictionarySnapshot, reader: KnowledgeBaseReader | None) -> UnifiedLexiconScanner:
        with self._lexicon_lock:
            cached = self._lexicons.get(reader is not None)
            if cached and cached[0] is snapshot and cached[1] is reader:
                return cached[2]
            scanner = UnifiedLexiconScanner(
                snapshot.entries,
                snapshot.zh_hant_surfaces,
                free_text_exclusions(snapshot.metadata),
                chain(
                    reader.translation_lexicon() if reader else (),
                    curated_translation_senses(snapshot.entries),
                ),
                lowercase_pairs=lowercase_english_pairs(snapshot.metadata),
                name_boundary=snapshot.name_boundary,
            )
            self._lexicons[reader is not None] = snapshot, reader, scanner
            return scanner

    def translation_scanner(
        self, service: TermService, *, use_knowledge: bool
    ) -> tuple[UnifiedLexiconScanner, str | None]:
        if not use_knowledge or self._path is None:
            return self._lexicon(service.snapshot(), None), None
        scope = _read_scope.get()
        try:
            with self._query_session(service) as (reader, revision):
                snapshot = service.snapshot()
                if reader.metadata["terms_db_revision"] != snapshot.dictionary_identity.revision:
                    raise KnowledgeUnavailableError("dictionary changed during lexicon selection")
                if scope is not None and scope.cache_revision != revision:
                    scope.cacheable = False
                try:
                    scanner = self._lexicon(snapshot, reader)
                except (KnowledgeBaseError, sqlite3.Error):
                    with self._lock:
                        if self._mark_query_failed_locked(reader):
                            self._logger.warning("knowledge lexicon unavailable; using dictionary only")
                    if scope is not None:
                        scope.cacheable = False
                else:
                    with self._lock:
                        self._note_query_ok_locked(reader)
                    return scanner, revision
        except KnowledgeUnavailableError:
            if scope is not None and scope.cache_revision is not None:
                scope.cacheable = False
        return self._lexicon(service.snapshot(), None), None

    def query_domain_knowledge(
        self,
        service: TermService,
        query: str,
        *,
        top_k: int = 5,
        mode: KnowledgeQueryMode = "lexical",
        categories: Sequence[str] | None = None,
    ) -> DomainKnowledgeQueryResult:
        cleaned = (query or "").strip()
        if not cleaned or len(cleaned) > 500:
            raise ValueError("query must be between 1 and 500 characters")
        if not isinstance(top_k, int) or isinstance(top_k, bool) or not 1 <= top_k <= _QUERY_MAX_TOP_K:
            raise ValueError(f"top_k must be between 1 and {_QUERY_MAX_TOP_K}")
        if mode != "lexical":
            raise ValueError("mode must be 'lexical'")

        category_filter: frozenset[str] | None = None
        if categories is not None:
            normalized = [item.strip() for item in categories if item.strip()]
            if len(normalized) != len(categories):
                raise ValueError("categories must not contain blank entries")
            if normalized:
                category_filter = frozenset(normalized)

        with self._query_session(service) as (reader, knowledge_revision):
            try:
                provenance = reader.source_provenance()
                outcome = reader.query_with_evidence(
                    query,
                    categories=category_filter,
                    use_graph=True,
                    max_candidates=top_k,
                    max_scalars=max(top_k * 240, 1200),
                    include_decision=True,
                )
            except (KnowledgeBaseError, sqlite3.Error):
                with self._lock:
                    degraded = self._mark_query_failed_locked(reader)
                if degraded:
                    self._logger.warning(
                        "companion knowledge database query failed; degrading to "
                        "dictionary-only mode until a retry succeeds"
                    )
                raise KnowledgeUnavailableError("domain knowledge base is unavailable") from None
        with self._lock:
            self._note_query_ok_locked(reader)

        return DomainKnowledgeQueryResult(
            knowledge_revision=knowledge_revision,
            mode_used="lexical",
            source_provenance=provenance,
            hits=outcome.hits,
            abstained=outcome.abstained,
            decision_reason=outcome.decision_reason,
        )
