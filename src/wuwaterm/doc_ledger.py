"""Renderings already used in this document, for the next segment's prompt.

:class:`DocumentLedger` keeps model output tentative (``auto``) and apart from
human confirmations.

Layer: ``DOMAIN_CORE``.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, replace
from typing import Literal

from .document_anchor import (
    MAX_DOCUMENT_ANCHOR_ESTABLISHED_RENDERINGS,
    MAX_DOCUMENT_ANCHOR_RENDERING_SIDE_SCALARS,
    MAX_DOCUMENT_ANCHOR_SCALARS,
    RENDERING_AUTHORITY_AUTO,
    RENDERING_AUTHORITY_HUMAN,
    EstablishedRendering,
    extract_established_renderings,
)
from .text_spans import WHITESPACE, find_surface, simple_fold

_POOL_LIMIT = 256
_REF_PRIORITY = {"locked_term": 0, "user_glossary": 1, "dictionary_reference": 2, "domain_knowledge": 3}
Reference = tuple[str, str, str]  # kind, source, target


@dataclass(frozen=True)
class Done:
    start: int
    end: int
    target: str = ""
    origin: Literal["machine", "human"] = "machine"
    baseline: str | None = None
    refs: tuple[Reference, ...] = ()


_Refs = tuple[Reference, ...]
_TRIM = "".join(WHITESPACE) + "\x1c\x1d\x1e\x1f\x85\ufeff"


def _harvest(source: str, target: str, refs: _Refs) -> tuple[tuple[str, str], ...]:
    # Rust checks substrings. Filter whole surfaces first so an old "Star"
    # reference cannot hide an edit to "Starlight".
    side = MAX_DOCUMENT_ANCHOR_RENDERING_SIDE_SCALARS
    official: dict[tuple[str, str], None] = {}
    for kind, src, tgt in sorted(refs, key=lambda ref: _REF_PRIORITY.get(ref[0], 4)):
        if kind not in _REF_PRIORITY:
            break
        src, tgt = src.strip(_TRIM), tgt.strip(_TRIM)
        if not (0 < len(src) <= side and 0 < len(tgt) <= side):
            continue
        if find_surface(source, src) >= 0 and find_surface(target, tgt) >= 0:
            official[src, tgt] = None
            if len(official) == 2000:
                break
    return extract_established_renderings(source, target, official_pairs=tuple(official))


@dataclass(slots=True)
class _Entry:
    pair: EstablishedRendering
    order: int
    last_seen: int
    folded: str
    support: int = 1

    @property
    def automatic(self) -> bool:
        return self.pair.authority == RENDERING_AUTHORITY_AUTO

    @property
    def size(self) -> int:
        return len(self.pair.source) + len(self.pair.target)


class DocumentLedger:
    """Incremental rendering pool in source order, scoped to one request."""

    def __init__(self, *, replay_choices: bool = False) -> None:
        self._pool: dict[str, _Entry] = {}
        self._sequence = 0
        self._next_order = 0
        self._explicit: dict[str, EstablishedRendering] = {}
        self._history: list[tuple[str, tuple[EstablishedRendering, ...]]] | None = (
            [] if replay_choices else None
        )

    def projection_copy(self) -> DocumentLedger:
        """A bounded scratch pool for projecting a block that can still grow."""
        result = DocumentLedger()
        result._pool = {key: replace(row) for key, row in self._pool.items()}
        result._explicit = self._explicit
        result._sequence = self._sequence
        result._next_order = self._next_order
        return result

    def set_explicit(self, choices: Iterable[tuple[str, str]]) -> None:
        """Rebuild from harvested pairs when the effective choices change.

        Choices reserve slots before any segment. Adding one to a full pool
        would evict an early name that Web keeps, and wrongly admit a late one.
        """
        if self._history is None:
            raise ValueError("choice replay was not enabled for this ledger")
        side = MAX_DOCUMENT_ANCHOR_RENDERING_SIDE_SCALARS
        eligible: dict[str, EstablishedRendering] = {}
        for source, target in choices:
            source = source.strip(_TRIM)[:side].strip(_TRIM)
            target = target.strip(_TRIM)[:side].strip(_TRIM)
            key = source.lower()
            if source and target and key not in eligible:
                eligible[key] = EstablishedRendering(source, target, RENDERING_AUTHORITY_HUMAN)
                if len(eligible) == _POOL_LIMIT:
                    break
        if tuple(eligible.values()) == tuple(self._explicit.values()):
            return
        self._explicit = eligible
        self._pool.clear()
        self._sequence = self._next_order = 0
        for pair in reversed(eligible.values()):
            self._record(pair)
        for folded, pairs in self._history:
            self._apply(folded, pairs)

    def _record(self, pair: EstablishedRendering) -> None:
        key = pair.source.lower()
        existing = self._pool.get(key)
        if existing:
            if existing.last_seen != self._sequence:
                existing.support += 1
                existing.last_seen = self._sequence
            if pair.authority == RENDERING_AUTHORITY_HUMAN and key not in self._explicit:
                existing.pair = pair
                existing.folded = simple_fold(pair.source)
            return

        if len(self._pool) == _POOL_LIMIT:
            if pair.authority == RENDERING_AUTHORITY_AUTO:
                return
            victim = min(
                (row for row in self._pool.values() if row.automatic),
                key=lambda row: (row.support, row.last_seen, row.order),
                default=None,
            )
            if victim is None:
                return
            del self._pool[victim.pair.source.lower()]
        self._pool[key] = _Entry(pair, self._next_order, self._sequence, simple_fold(pair.source))
        self._next_order += 1

    def feed(
        self, source: str, target: str, *, entries: Iterable[tuple[str, Done]],
    ) -> None:
        """Harvest across the block, but attribute each edit to its own entry."""
        if not source.strip() or not target.strip():
            return
        refs: list[Reference] = []
        edits = []
        for original, item in entries:
            refs.extend(item.refs)
            if item.origin != "human":
                continue
            before: dict[str, set[str]] = {}
            if item.baseline:
                for src, tgt in _harvest(original, item.baseline, item.refs):
                    before.setdefault(src.strip(_TRIM).lower(), set()).add(tgt.strip(_TRIM))
            edits.append((original, item, before))

        def changed(src: str, tgt: str, item: Done, before: dict[str, set[str]]) -> bool:
            # A newline edit may restore alignment without changing a name.
            targets = before.get(src.lower())
            if targets:
                return tgt not in targets
            return not item.baseline or find_surface(item.baseline, tgt) < 0

        harvested = []
        for src, tgt in _harvest(source, target, tuple(refs)):
            src, tgt = src.strip(_TRIM), tgt.strip(_TRIM)
            if not src or not tgt:
                continue
            confirmed = any(
                find_surface(original, src) >= 0 and find_surface(item.target, tgt) >= 0
                and changed(src, tgt, item, before)
                for original, item, before in edits
            )
            authority = RENDERING_AUTHORITY_HUMAN if confirmed else RENDERING_AUTHORITY_AUTO
            harvested.append(EstablishedRendering(src, tgt, authority))

        # Block extraction keeps the first rendering per source. Replay edits
        # in source order so a later correction can replace that first pair.
        for original, item, before in edits:
            for src, tgt in _harvest(original, item.target, item.refs):
                src, tgt = src.strip(_TRIM), tgt.strip(_TRIM)
                if src and tgt and changed(src, tgt, item, before):
                    harvested.append(EstablishedRendering(src, tgt, RENDERING_AUTHORITY_HUMAN))
        segment = simple_fold(source), tuple(harvested)
        if self._history is not None:
            self._history.append(segment)
        self._apply(*segment)

    def _apply(self, folded: str, pairs: tuple[EstablishedRendering, ...]) -> None:
        self._sequence += 1
        for row in self._pool.values():
            if find_surface(folded, row.folded) >= 0:
                row.support += 1
                row.last_seen = self._sequence
        for pair in pairs:
            self._record(pair)

    def project(
        self, core: str, previous: str, *, used_scalars: int = 0,
    ) -> tuple[EstablishedRendering, ...]:
        """Select by relevance when necessary, then group by authority."""
        remaining = MAX_DOCUMENT_ANCHOR_SCALARS - max(0, used_scalars)
        if remaining <= 0:
            return ()
        cap = MAX_DOCUMENT_ANCHOR_ESTABLISHED_RENDERINGS
        rows = list(self._pool.values())
        if len(rows) > cap or sum(row.size for row in rows) > remaining:
            current, prior = simple_fold(core), simple_fold(previous)

            def rank(row: _Entry) -> tuple[int, ...]:
                if current and find_surface(current, row.folded) >= 0:
                    return (0, row.automatic, -row.support, row.order)
                if current and find_surface(prior, row.folded) >= 0:
                    return (1, row.automatic, -row.support, -row.order)
                if row.support >= 2:
                    return (2, row.automatic, 0, -row.support, -row.last_seen, row.order)
                if current:
                    return (2, row.automatic, 1, -row.last_seen, -row.order)
                return (2, row.automatic, 1, row.order)

            rows.sort(key=rank)
        else:
            rows.sort(key=lambda row: row.order)
        selected: list[EstablishedRendering] = []
        for row in rows:
            if row.size <= remaining:
                selected.append(row.pair)
                remaining -= row.size
                if len(selected) == cap:
                    break
        selected.sort(key=lambda pair: pair.authority == RENDERING_AUTHORITY_AUTO)
        return tuple(selected)
