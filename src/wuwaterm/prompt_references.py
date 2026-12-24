"""Opt-in per-request prompt reference collector and bounded wire projection.

Records the exact locked terms, dictionary references, and soft domain
knowledge references written into upstream translation model prompts for
``prompt-references-v1`` (ADR 0025 Part 2).

Invariants:
- Never created on the default path (``include_prompt_references=False``).
- Propagated per request via ``contextvars`` and unconditionally reset on exit.
- Never writes logs, never touches disk, and never writes into ``request_trace``.
- Never exposes random lock placeholders, raw prompt text, source snippets,
  retrieval scores, or any claim about whether the model used an item.
"""

from __future__ import annotations

import contextvars
import json
import threading
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Literal

from .domain_knowledge import RetrievalChannel, TrustTier


PromptReferenceKind = Literal[
    "locked_term",
    "dictionary_reference",
    "domain_knowledge",
    "user_glossary",
    "memory_reference",
]
PromptCallAttemptKind = Literal[
    "initial",
    "timeout_fallback",
    "paragraph_repair",
]
PromptCallOutcome = Literal[
    "response_received",
    "failed",
]

PROMPT_REFERENCES_MAX_RESPONSE_BYTES = 60 * 1024
PROMPT_REFERENCES_MAX_ATTACHMENT_BYTES = 32 * 1024
PROMPT_REFERENCES_MAX_CALLS = 64
PROMPT_REFERENCES_MAX_ITEMS = 128

_TRIM_KIND_ORDER: tuple[PromptReferenceKind, ...] = (
    "memory_reference",
    "user_glossary",
    "domain_knowledge",
    "dictionary_reference",
    "locked_term",
)


@dataclass(frozen=True)
class PromptReferenceRecord:
    """One rendered item written into an upstream translation system prompt."""

    kind: PromptReferenceKind
    source: str
    zh: str
    en: str
    category: str | None = None
    entity_id: str | None = None
    entity_type: str | None = None
    trust_tier: TrustTier | None = None
    retrieval_channel: RetrievalChannel | None = None
    gloss: str | None = None

    def dedupe_key(
        self,
    ) -> tuple[
        str,
        str,
        str,
        str,
        str | None,
        str | None,
        str | None,
        str | None,
        str | None,
        str | None,
    ]:
        return (
            self.kind,
            self.source,
            self.zh,
            self.en,
            self.category,
            self.entity_id,
            self.entity_type,
            self.trust_tier,
            self.retrieval_channel,
            self.gloss,
        )


@dataclass(frozen=True)
class RenderedPromptReferences:
    """Exact structured references rendered into one model call's prompt."""

    items: tuple[PromptReferenceRecord, ...] = ()
    knowledge_revision: str | None = None


@dataclass(frozen=True)
class PromptReferenceCall:
    """Immutable record for one upstream translation transport attempt."""

    index: int
    attempt_kind: PromptCallAttemptKind
    outcome: PromptCallOutcome
    knowledge_revision: str | None = None


@dataclass(frozen=True)
class PromptReferenceItem:
    """Deduplicated prompt reference item with the call indexes that rendered it."""

    kind: PromptReferenceKind
    source: str
    zh: str
    en: str
    category: str | None = None
    entity_id: str | None = None
    entity_type: str | None = None
    trust_tier: TrustTier | None = None
    retrieval_channel: RetrievalChannel | None = None
    gloss: str | None = None
    call_indexes: tuple[int, ...] = ()


@dataclass(frozen=True)
class PromptReferencesSnapshot:
    """Immutable snapshot of all prompt references recorded during one request."""

    calls: tuple[PromptReferenceCall, ...] = ()
    items: tuple[PromptReferenceItem, ...] = ()
    knowledge_revisions: tuple[str, ...] = ()
    truncated: bool = False


class _MutableCallEntry:
    __slots__ = ("index", "attempt_kind", "outcome", "knowledge_revision")

    def __init__(
        self,
        *,
        index: int,
        attempt_kind: PromptCallAttemptKind,
        outcome: PromptCallOutcome,
        knowledge_revision: str | None,
    ) -> None:
        self.index = index
        self.attempt_kind = attempt_kind
        self.outcome = outcome
        self.knowledge_revision = knowledge_revision


class _MutableItemEntry:
    __slots__ = ("record", "call_indexes")

    def __init__(self, record: PromptReferenceRecord) -> None:
        self.record = record
        self.call_indexes: list[int] = []


class PromptReferenceCallHandle:
    """Handle for updating the outcome of one registered transport call."""

    __slots__ = ("_lock", "_entry")

    def __init__(self, lock: threading.Lock, entry: _MutableCallEntry) -> None:
        self._lock = lock
        self._entry = entry

    def mark_response_received(self) -> None:
        with self._lock:
            self._entry.outcome = "response_received"

    def mark_failed(self) -> None:
        with self._lock:
            self._entry.outcome = "failed"


class PromptReferenceCollector:
    """Thread-safe, per-request collector bound through ``contextvars``."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._calls: list[_MutableCallEntry] = []
        self._items: list[_MutableItemEntry] = []
        self._item_index_by_key: dict[tuple[object, ...], int] = {}
        self._truncated = False

    def begin_call(
        self,
        *,
        attempt_kind: PromptCallAttemptKind,
        rendered: RenderedPromptReferences,
    ) -> PromptReferenceCallHandle:
        """Register one call just before entering ``post_chat_completion()``.

        The outcome starts as ``"failed"`` so any unexpected exception or
        cancellation leaves a truthful failure record; callers mark
        ``response_received`` only after the transport returns content.
        """
        with self._lock:
            call_index = len(self._calls)
            entry = _MutableCallEntry(
                index=call_index,
                attempt_kind=attempt_kind,
                outcome="failed",
                knowledge_revision=rendered.knowledge_revision,
            )
            self._calls.append(entry)
            for record in rendered.items:
                key = record.dedupe_key()
                existing_idx = self._item_index_by_key.get(key)
                if existing_idx is None:
                    existing_idx = len(self._items)
                    self._item_index_by_key[key] = existing_idx
                    self._items.append(_MutableItemEntry(record))
                item_entry = self._items[existing_idx]
                if not item_entry.call_indexes or item_entry.call_indexes[-1] != call_index:
                    item_entry.call_indexes.append(call_index)
            return PromptReferenceCallHandle(self._lock, entry)

    def snapshot(self) -> PromptReferencesSnapshot:
        """Return an immutable snapshot of all calls and items seen so far."""
        with self._lock:
            calls = tuple(
                PromptReferenceCall(
                    index=entry.index,
                    attempt_kind=entry.attempt_kind,
                    outcome=entry.outcome,
                    knowledge_revision=entry.knowledge_revision,
                )
                for entry in self._calls
            )
            items = tuple(
                PromptReferenceItem(
                    kind=item.record.kind,
                    source=item.record.source,
                    zh=item.record.zh,
                    en=item.record.en,
                    category=item.record.category,
                    entity_id=item.record.entity_id,
                    entity_type=item.record.entity_type,
                    trust_tier=item.record.trust_tier,
                    retrieval_channel=item.record.retrieval_channel,
                    gloss=item.record.gloss,
                    call_indexes=tuple(item.call_indexes),
                )
                for item in self._items
            )
            revisions = tuple(
                dict.fromkeys(
                    entry.knowledge_revision
                    for entry in self._calls
                    if entry.knowledge_revision is not None
                )
            )
            return PromptReferencesSnapshot(
                calls=calls,
                items=items,
                knowledge_revisions=revisions,
                truncated=self._truncated,
            )

    def replay_snapshot(self, snapshot: PromptReferencesSnapshot) -> None:
        """Replay a previously captured snapshot into this collector."""
        with self._lock:
            call_index_map: dict[int, int] = {}
            for call in snapshot.calls:
                new_index = len(self._calls)
                call_index_map[call.index] = new_index
                self._calls.append(
                    _MutableCallEntry(
                        index=new_index,
                        attempt_kind=call.attempt_kind,
                        outcome=call.outcome,
                        knowledge_revision=call.knowledge_revision,
                    )
                )
            for item in snapshot.items:
                record = PromptReferenceRecord(
                    kind=item.kind,
                    source=item.source,
                    zh=item.zh,
                    en=item.en,
                    category=item.category,
                    entity_id=item.entity_id,
                    entity_type=item.entity_type,
                    trust_tier=item.trust_tier,
                    retrieval_channel=item.retrieval_channel,
                    gloss=item.gloss,
                )
                key = record.dedupe_key()
                existing_idx = self._item_index_by_key.get(key)
                if existing_idx is None:
                    existing_idx = len(self._items)
                    self._item_index_by_key[key] = existing_idx
                    self._items.append(_MutableItemEntry(record))
                item_entry = self._items[existing_idx]
                for old_idx in item.call_indexes:
                    mapped_idx = call_index_map.get(old_idx)
                    if mapped_idx is None:
                        continue
                    if mapped_idx not in item_entry.call_indexes:
                        item_entry.call_indexes.append(mapped_idx)
            if snapshot.truncated:
                self._truncated = True


_CURRENT_COLLECTOR: contextvars.ContextVar[PromptReferenceCollector | None] = (
    contextvars.ContextVar("wuwaterm_prompt_reference_collector", default=None)
)


def current_collector() -> PromptReferenceCollector | None:
    """Return the active request's collector, or ``None`` when opt-in is off."""
    return _CURRENT_COLLECTOR.get()


current_prompt_reference_collector = current_collector


@contextmanager
def collect_prompt_references(
    collector: PromptReferenceCollector | None = None,
) -> Iterator[PromptReferenceCollector]:
    """Bind a per-request collector (fresh by default) and guarantee reset on exit."""
    active = PromptReferenceCollector() if collector is None else collector
    token = _CURRENT_COLLECTOR.set(active)
    try:
        yield active
    finally:
        _CURRENT_COLLECTOR.reset(token)


def _json_wire_bytes(obj: Any) -> int:
    return len(
        json.dumps(
            obj,
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
        ).encode("utf-8")
    )


def _call_to_wire(call: PromptReferenceCall) -> dict[str, Any]:
    return {
        "index": call.index,
        "attempt_kind": call.attempt_kind,
        "outcome": call.outcome,
        "knowledge_revision": call.knowledge_revision,
    }


def _item_to_wire(item: PromptReferenceItem) -> dict[str, Any]:
    return {
        "kind": item.kind,
        "source": item.source,
        "zh": item.zh,
        "en": item.en,
        "category": item.category,
        "entity_id": item.entity_id,
        "entity_type": item.entity_type,
        "trust_tier": item.trust_tier,
        "retrieval_channel": item.retrieval_channel,
        "gloss": item.gloss,
        "call_indexes": list(item.call_indexes),
    }


def _recompute_revisions(calls: list[dict[str, Any]]) -> list[str]:
    return list(
        dict.fromkeys(
            rev
            for call in calls
            if isinstance((rev := call["knowledge_revision"]), str) and rev
        )
    )


def _drop_one_item_by_priority(items: list[dict[str, Any]]) -> bool:
    for kind in _TRIM_KIND_ORDER:
        for idx in range(len(items) - 1, -1, -1):
            if items[idx]["kind"] == kind:
                items.pop(idx)
                return True
    if items:
        items.pop()
        return True
    return False


def project_prompt_references(
    snapshot: PromptReferencesSnapshot,
    *,
    base_response: Mapping[str, Any] | None = None,
    max_response_bytes: int | None = None,
    max_attachment_bytes: int | None = None,
    max_calls: int = PROMPT_REFERENCES_MAX_CALLS,
    max_items: int = PROMPT_REFERENCES_MAX_ITEMS,
) -> dict[str, Any]:
    """Project ``snapshot`` into the wire dict under strict UTF-8 JSON bounds.

    Trimming proceeds deterministically against the real serialized compact
    UTF-8 JSON byte size (accounting for multi-byte Unicode such as 4-byte
    emoji and JSON escape expansion) and sets ``truncated=True`` whenever any
    entry is trimmed, without ever altering ``base_response`` text:
    1. Enforce hard count ceilings: cap ``calls`` at ``max_calls`` (keeping
       earliest calls, pruning orphaned ``call_indexes`` and dropping items
       with no remaining call index), then cap ``items`` at ``max_items``
       (dropping lowest-priority items first).
    2. If ``base_response`` with an empty truncated ``prompt_references``
       already exceeds ``max_response_bytes``, return empty ``calls``,
       ``items``, and ``knowledge_revisions`` with ``truncated=True``.
    3. Shorten ``gloss`` on ``domain_knowledge`` items from last to first.
    4. Drop ``items`` one by one in fixed priority order (last to first within
       each kind): ``domain_knowledge``, then ``dictionary_reference``, then
       ``locked_term``.
    5. Drop ``calls`` from last to first (recomputing ``knowledge_revisions``).
    6. Closed-loop verify the final serialized UTF-8 JSON satisfies both
       ``max_attachment_bytes`` and ``max_response_bytes`` (falling back to
       empty truncated arrays if still over budget).
    """
    calls: list[dict[str, Any]] = [_call_to_wire(c) for c in snapshot.calls]
    items: list[dict[str, Any]] = [_item_to_wire(i) for i in snapshot.items]
    truncated = bool(snapshot.truncated)

    if max_calls >= 0 and len(calls) > max_calls:
        calls = calls[:max_calls]
        retained_indexes = {c["index"] for c in calls}
        filtered_items: list[dict[str, Any]] = []
        for item in items:
            kept = [idx for idx in item["call_indexes"] if idx in retained_indexes]
            if kept:
                item["call_indexes"] = kept
                filtered_items.append(item)
        items = filtered_items
        truncated = True

    if max_items >= 0 and len(items) > max_items:
        while len(items) > max_items:
            _drop_one_item_by_priority(items)
        truncated = True

    body: dict[str, Any] = {
        "calls": calls,
        "items": items,
        "knowledge_revisions": _recompute_revisions(calls),
        "truncated": truncated,
    }

    empty_truncated: dict[str, Any] = {
        "calls": [],
        "items": [],
        "knowledge_revisions": [],
        "truncated": True,
    }
    empty_truncated_bytes = _json_wire_bytes(empty_truncated)

    base_without_pr: dict[str, Any] | None = None
    effective_pr_limit: int | None = max_attachment_bytes
    if base_response is not None and max_response_bytes is not None:
        base_without_pr = {
            key: value
            for key, value in base_response.items()
            if key != "prompt_references"
        }
        full_with_empty_bytes = _json_wire_bytes(
            {**base_without_pr, "prompt_references": empty_truncated}
        )
        envelope_bytes = full_with_empty_bytes - empty_truncated_bytes
        response_pr_limit = max_response_bytes - envelope_bytes
        if response_pr_limit < empty_truncated_bytes:
            return empty_truncated
        if effective_pr_limit is None or response_pr_limit < effective_pr_limit:
            effective_pr_limit = response_pr_limit

    def _fits_real_wire_budget(candidate_body: dict[str, Any]) -> bool:
        pr_bytes = _json_wire_bytes(candidate_body)
        if max_attachment_bytes is not None and pr_bytes > max_attachment_bytes:
            return False
        if base_without_pr is not None and max_response_bytes is not None:
            full_bytes = _json_wire_bytes(
                {**base_without_pr, "prompt_references": candidate_body}
            )
            if full_bytes > max_response_bytes:
                return False
        return True

    if effective_pr_limit is None or _fits_real_wire_budget(body):
        return body

    body["truncated"] = True
    if _fits_real_wire_budget(body):
        return body

    # Stage 1: Shorten gloss on domain_knowledge items from last to first.
    for idx in range(len(items) - 1, -1, -1):
        if _fits_real_wire_budget(body):
            return body
        if items[idx]["kind"] != "domain_knowledge":
            continue
        original_gloss = items[idx]["gloss"]
        if not isinstance(original_gloss, str) or not original_gloss:
            continue
        items[idx]["gloss"] = None
        if _json_wire_bytes(body) > effective_pr_limit:
            continue
        lo, hi = 0, len(original_gloss)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            trimmed = original_gloss[:mid].rstrip()
            items[idx]["gloss"] = trimmed if trimmed else None
            if _json_wire_bytes(body) <= effective_pr_limit:
                lo = mid
            else:
                hi = mid - 1
        final_gloss = original_gloss[:lo].rstrip()
        items[idx]["gloss"] = final_gloss if final_gloss else None
        if _fits_real_wire_budget(body):
            return body
        items[idx]["gloss"] = None
        if _fits_real_wire_budget(body):
            return body

    # Stage 2: Drop items in deterministic priority order (last to first per kind).
    while items and not _fits_real_wire_budget(body):
        _drop_one_item_by_priority(items)
    if _fits_real_wire_budget(body):
        return body

    # Stage 3: Drop calls from last to first and keep knowledge_revisions consistent.
    while calls and not _fits_real_wire_budget(body):
        calls.pop()
        body["knowledge_revisions"] = _recompute_revisions(calls)
    if _fits_real_wire_budget(body):
        return body

    return empty_truncated
