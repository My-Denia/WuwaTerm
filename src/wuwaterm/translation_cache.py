"""Bounded in-memory LRU+TTL cache for exact repeated LLM translations."""

from __future__ import annotations

import asyncio
import dataclasses
import sys
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from time import monotonic
from typing import Any, Literal
from weakref import WeakValueDictionary

from cachetools import TTLCache

from .cjk_span import MATCHER_REVISION
from .knowledge_runtime import KnowledgeReadScope
from .prompt_references import PromptReferencesSnapshot
from .sentence import SentenceTranslator
from .translation_plan import (
    DEFAULT_PROMPT_TEMPLATES,
    POSTPROCESS_POLICY_VERSION,
    canonical_json,
    sha256_bytes,
)

# v2 keeps the original model source and derives references from visible spans.
CACHE_SCHEMA_VERSION = "v2"
# Frozen string fields only. Reuse the same identity across requests and cache hits.
_PROMPT_TEMPLATES_DIGEST = sha256_bytes(
    canonical_json(dataclasses.asdict(DEFAULT_PROMPT_TEMPLATES))
)
DEFAULT_MAX_ENTRIES = 256
DEFAULT_TTL_SECONDS = 1800.0
DEFAULT_MAX_BYTES = 4 * 1024 * 1024
DEFAULT_MAX_ENTRY_BYTES = 256 * 1024

_ENTRY_FIXED_OVERHEAD_BYTES = 256
_CALL_OVERHEAD_BYTES = 160
_ITEM_OVERHEAD_BYTES = 224

CacheRequestKind = Literal["plain", "protected", "batch"]


@dataclass(frozen=True)
class TranslationCacheEntry:
    """Immutable cached LLM translation outcome."""

    text: str
    translated_segments: tuple[str, ...]
    to_chinese: bool
    dictionary_miss: bool
    protected_used: bool
    prompt_references: PromptReferencesSnapshot | None
    size_bytes: int
    group_references: tuple[PromptReferencesSnapshot, ...] = ()
    group_has_dictionary_refs: tuple[bool, ...] = ()


def _prompt_references_bytes(snapshot: PromptReferencesSnapshot | None) -> int:
    if snapshot is None:
        return 0
    # Shallow string sizes include Python's actual Unicode storage without
    # encoding a second copy. Charge shared strings conservatively per use.
    total = 128 + sys.getsizeof(snapshot.calls) + sys.getsizeof(snapshot.items)
    total += sys.getsizeof(snapshot.knowledge_revisions)
    total += sum(map(sys.getsizeof, snapshot.knowledge_revisions))
    for call in snapshot.calls:
        total += _CALL_OVERHEAD_BYTES + sys.getsizeof(call.attempt_kind) + sys.getsizeof(call.outcome)
        if call.knowledge_revision is not None:
            total += sys.getsizeof(call.knowledge_revision)
    for item in snapshot.items:
        total += _ITEM_OVERHEAD_BYTES + sys.getsizeof(item.call_indexes)
        for value in (
            item.kind, item.source, item.zh, item.en, item.category, item.entity_id,
            item.entity_type, item.trust_tier, item.retrieval_channel, item.gloss,
        ):
            if value is not None:
                total += sys.getsizeof(value)
    return total


def estimate_entry_bytes(
    *,
    text: str,
    translated_segments: tuple[str, ...],
    prompt_references: PromptReferencesSnapshot | None,
    group_references: tuple[PromptReferencesSnapshot, ...] = (),
    group_has_dictionary_refs: tuple[bool, ...] = (),
) -> int:
    """Estimate memory footprint of a single cached entry in bytes."""
    total = _ENTRY_FIXED_OVERHEAD_BYTES + sys.getsizeof(text)
    total += sys.getsizeof(translated_segments) + sum(
        sys.getsizeof(segment) for segment in translated_segments
    )
    total += _prompt_references_bytes(prompt_references)
    if group_references:
        total += sys.getsizeof(group_references) + sum(
            _prompt_references_bytes(refs) for refs in group_references
        )
    if group_has_dictionary_refs:
        total += sys.getsizeof(group_has_dictionary_refs)
    return total


class TranslationCache:
    """Thread-safe bounded LRU+TTL cache for LLM translation results."""

    def __init__(
        self,
        *,
        max_entries: int = DEFAULT_MAX_ENTRIES,
        ttl_seconds: float = DEFAULT_TTL_SECONDS,
        max_bytes: int = DEFAULT_MAX_BYTES,
        max_entry_bytes: int = DEFAULT_MAX_ENTRY_BYTES,
        clock: Callable[[], float] | None = None,
    ) -> None:
        if max_entries < 0:
            raise ValueError("max_entries must be >= 0")
        if not (ttl_seconds > 0):
            raise ValueError("ttl_seconds must be > 0")
        if max_bytes < 0:
            raise ValueError("max_bytes must be >= 0")
        if max_entry_bytes < 0:
            raise ValueError("max_entry_bytes must be >= 0")
        self._max_entries = int(max_entries)
        self._ttl_seconds = float(ttl_seconds)
        self._max_bytes = int(max_bytes)
        self._max_entry_bytes = int(max_entry_bytes)
        self._clock = clock
        self._lock = threading.Lock()
        self._fills: WeakValueDictionary[tuple[asyncio.AbstractEventLoop, str], asyncio.Lock] = WeakValueDictionary()
        self._entries: TTLCache[str, TranslationCacheEntry] = TTLCache(
            maxsize=self._max_bytes,
            ttl=self._ttl_seconds,
            timer=self._now,
            getsizeof=lambda entry: entry.size_bytes,
        )
        self._hits = 0
        self._misses = 0
        self._evictions = 0

    @property
    def enabled(self) -> bool:
        return self._max_entries > 0 and self._max_bytes > 0

    def fill_lock(self, key: str) -> asyncio.Lock:
        """Only live callers retain a lock. Never wait across event loops."""
        identity = (asyncio.get_running_loop(), key)
        with self._lock:
            lock = self._fills.get(identity)
            if lock is None:
                lock = asyncio.Lock()
                self._fills[identity] = lock
            return lock

    def _now(self) -> float:
        return monotonic() if self._clock is None else self._clock()

    def get(self, key: str) -> TranslationCacheEntry | None:
        with self._lock:
            if not self.enabled:
                self._misses += 1
                return None
            with self._entries.timer as now:
                self._evictions += len(self._entries.expire(now))
                entry = self._entries.get(key)
                if entry is None:
                    self._misses += 1
                    return None
                self._hits += 1
                return entry

    def put(
        self,
        key: str,
        *,
        text: str,
        translated_segments: tuple[str, ...] = (),
        to_chinese: bool,
        dictionary_miss: bool = False,
        protected_used: bool = False,
        prompt_references: PromptReferencesSnapshot | None = None,
        group_references: tuple[PromptReferencesSnapshot, ...] = (),
        group_has_dictionary_refs: tuple[bool, ...] = (),
    ) -> bool:
        if not self.enabled:
            return False
        size_bytes = estimate_entry_bytes(
            text=text,
            translated_segments=translated_segments,
            prompt_references=prompt_references,
            group_references=group_references,
            group_has_dictionary_refs=group_has_dictionary_refs,
        )
        if size_bytes > self._max_entry_bytes or size_bytes > self._max_bytes:
            return False
        with self._lock:
            with self._entries.timer as now:
                self._evictions += len(self._entries.expire(now))
                replacing = key in self._entries
                if not replacing:
                    while self._entries and len(self._entries) >= self._max_entries:
                        self._entries.popitem()
                        self._evictions += 1
                before_len = len(self._entries)
                self._entries[key] = TranslationCacheEntry(
                    text=text,
                    translated_segments=translated_segments,
                    to_chinese=to_chinese,
                    dictionary_miss=dictionary_miss,
                    protected_used=protected_used,
                    prompt_references=prompt_references,
                    group_references=group_references,
                    group_has_dictionary_refs=group_has_dictionary_refs,
                    size_bytes=size_bytes,
                )
                expected_len = before_len if replacing else before_len + 1
                self._evictions += max(0, expected_len - len(self._entries))
                return True

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()

    def stats(self) -> dict[str, int]:
        with self._lock:
            with self._entries.timer as now:
                self._evictions += len(self._entries.expire(now))
                return {
                    "hits": self._hits,
                    "misses": self._misses,
                    "evictions": self._evictions,
                    "entries": len(self._entries),
                    "bytes": int(self._entries.currsize),
                }


def _serialize_context_value(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, (list, tuple)):
        return [_serialize_context_value(item) for item in value]
    if isinstance(value, Mapping):
        return {
            str(k): _serialize_context_value(v)
            for k, v in sorted(value.items(), key=lambda pair: str(pair[0]))
        }
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {
            field.name: _serialize_context_value(getattr(value, field.name))
            for field in dataclasses.fields(value)
        }
    return str(value)


def _serialize_context(context: Any) -> Any:
    if context is None:
        return None
    payload: dict[str, Any] = {
        "present": True,
        "before": _serialize_context_value(getattr(context, "before", None)),
        "precedents": _serialize_context_value(
            tuple(getattr(context, "precedents", ()) or ())
        ),
        "document_anchor": _serialize_context_value(
            getattr(context, "document_anchor", None)
        ),
        "user_glossary_references": _serialize_context_value(
            tuple(getattr(context, "user_glossary_references", ()) or ())
        ),
        "memory_references": _serialize_context_value(
            tuple(getattr(context, "memory_references", ()) or ())
        ),
        "domain_knowledge_candidates": _serialize_context_value(
            tuple(getattr(context, "domain_knowledge_candidates", ()) or ())
        ),
        "retrieval_mode": getattr(context, "retrieval_mode", "auto"),
    }
    return payload


def build_translation_cache_key(
    translator: SentenceTranslator,
    *,
    request_kind: CacheRequestKind,
    to_chinese: bool,
    retrieval_mode: str,
    include_prompt_references: bool,
    source_text: str = "",
    prepared_text: str = "",
    visible_segments: Sequence[str] = (),
    visible_contexts: Sequence[str] = (),
    forced_to_chinese: bool | None = None,
    fallback_to_plain: bool = False,
    fallback_text: str | None = None,
    context: Any = None,
    llm_config: Any = None,
    knowledge_scope: KnowledgeReadScope | None = None,
    group_memory_references: Any = None,
    retranslation: str | None = None,
    pinned_prefix_digest: str | None = None,
) -> str:
    """Build a 64-character SHA-256 cache key covering all output-affecting dimensions.

    Never includes ``api_key`` or stores plaintext source text as the key.
    """
    if retrieval_mode == "off":
        knowledge_identity: Any = "off"
    else:
        kb_status = translator.knowledge_base_status()
        if knowledge_scope is not None:
            knowledge_scope.cache_revision = kb_status.knowledge_revision
        knowledge_identity = [
            bool(kb_status.available),
            kb_status.knowledge_revision,
            kb_status.reason,
            "unified-lexicon-v1",
        ]

    cfg_kwargs: dict[str, Any] = (
        {"llm_config": llm_config} if llm_config is not None else {}
    )
    policy_identity = translator.request_policy(
        to_chinese=to_chinese, **cfg_kwargs
    ).to_identity_dict(to_chinese=to_chinese)
    provider_identity = translator.provider_profile.to_identity_dict()

    if request_kind == "protected":
        input_payload: Any = {
            "visible_segments": list(visible_segments),
            "visible_contexts": list(visible_contexts),
            "forced_to_chinese": forced_to_chinese,
            "fallback_to_plain": bool(fallback_to_plain),
            "fallback_text": fallback_text,
        }
    elif request_kind == "batch":
        # ``source_text`` spans ``visible_segments`` plus the separators between
        # them; encode exact segment spans when aligned so the batch text is
        # serialized and hashed once instead of twice.
        pos = 0
        aligned_spans: list[tuple[int, int]] = []
        aligned = True
        for segment in visible_segments:
            found = source_text.find(segment, pos)
            if found < 0:
                aligned = False
                break
            aligned_spans.append((found, found + len(segment)))
            pos = found + len(segment)
        input_payload = {
            "text": source_text,
            "group_spans" if aligned else "groups": (
                aligned_spans if aligned else list(visible_segments)
            ),
            "memory": _serialize_context_value(group_memory_references),
        }
    else:
        input_payload = (
            {"text": source_text}
            if prepared_text == source_text
            else {"text": source_text, "prepared": prepared_text}
        )

    key_payload: dict[str, Any] = {
        "cache_schema_version": CACHE_SCHEMA_VERSION,
        "terms_db_identity": translator.dictionary_identity_digest(),
        "knowledge_db_identity": knowledge_identity,
        "matcher_revision": MATCHER_REVISION,
        "postprocess_version": POSTPROCESS_POLICY_VERSION,
        "llm_endpoint_digest": translator.llm_endpoint_digest(**cfg_kwargs),
        "policy_identity": policy_identity,
        "provider_profile_identity": provider_identity,
        "prompt_templates_digest": _PROMPT_TEMPLATES_DIGEST,
        "request_kind": request_kind,
        "direction": bool(to_chinese),
        "retrieval_mode": retrieval_mode,
        "include_prompt_references": bool(include_prompt_references),
        "input": input_payload,
        "context": _serialize_context(context),
    }
    # A requested replacement gets its own fill lock and result. A retry of
    # that action still has to match the complete prompt and service identity.
    if retranslation:
        key_payload["retranslation"] = retranslation
    if pinned_prefix_digest is not None:
        key_payload["pinned_prefix_digest"] = pinned_prefix_digest
    return sha256_bytes(canonical_json(key_payload))
