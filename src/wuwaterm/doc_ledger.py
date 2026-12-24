"""Document renderings for the interactive and legacy long-text presets.

:class:`DocumentLedger` retains tentative model output with explicit authority.
Legacy :class:`DocLedger` and :func:`bounded_established_renderings` let only
``official`` and ``user`` renderings cross a segment boundary; ``auto`` and
``auto_unconfirmed`` guesses are dropped and can never occupy an anchor slot.
The projection enforces both the 12-entry and 720-scalar anchor limits, so
constructing a :class:`~wuwaterm.document_anchor.DocumentAnchor` from its
output cannot raise for oversized input.

Layer: ``DOMAIN_CORE``.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
import re
from typing import Literal, cast, get_args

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

DocAuthority = Literal["official", "user", "auto_unconfirmed"]
_VALID_DOC_AUTHORITIES: frozenset[str] = frozenset(get_args(DocAuthority))

AUTHORITY_OFFICIAL = "official"
AUTHORITY_USER = "user"
AUTHORITY_AUTO = "auto"
AUTHORITY_AUTO_UNCONFIRMED = "auto_unconfirmed"
CONFIRMED_AUTHORITIES: tuple[str, ...] = (AUTHORITY_OFFICIAL, AUTHORITY_USER)
_UNCONFIRMED_AUTHORITIES: frozenset[str] = frozenset(
    {AUTHORITY_AUTO, AUTHORITY_AUTO_UNCONFIRMED}
)
_AUTHORITY_RANK: dict[str, int] = {
    AUTHORITY_AUTO: 0,
    AUTHORITY_AUTO_UNCONFIRMED: 0,
    AUTHORITY_USER: 1,
    AUTHORITY_OFFICIAL: 2,
}
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
_WHITESPACE_RUN_RE = re.compile(r"\s+")


@dataclass(frozen=True, slots=True)
class DocLedgerEntry:
    """One document-level rendering record with explicit authority grading."""

    source_surface: str
    target_rendering: str
    authority: DocAuthority

    def __post_init__(self) -> None:
        if self.authority not in _VALID_DOC_AUTHORITIES:
            raise ValueError(f"Unsupported authority {self.authority!r}")


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit]


def _clean_surface(text: str) -> str:
    if not isinstance(text, str):
        return ""
    cleaned = "".join(char for char in text if char != "\x00" and not ("\ud800" <= char <= "\udfff"))
    cleaned = _CONTROL_RE.sub("", cleaned)
    return _WHITESPACE_RUN_RE.sub(" ", cleaned).strip()


class DocLedger:
    """Rendering ledger carrying only confirmed renderings.

    ``official`` and ``user`` renderings are authoritative and cross segments;
    an automatic harvest is never stored, so a wrong first-pass guess cannot
    travel through the rest of the document.
    """

    def __init__(self) -> None:
        self._authoritative: dict[str, DocLedgerEntry] = {}
        self._support: dict[str, int] = {}

    def feed(
        self, core: str, routine: Iterable[str], confirmed: Iterable[tuple[str, str]]
    ) -> None:
        self.discard_sources(routine)
        for source, target in confirmed:
            self.record(source, target, "official")
        for key, entry in self._authoritative.items():
            if entry.source_surface in core:
                self._support[key] = self._support.get(key, 0) + 1

    def project(self, core: str, previous: str) -> tuple[EstablishedRendering, ...]:
        def rank(entry: DocLedgerEntry) -> tuple[int, int]:
            name = entry.source_surface
            count = self._support.get(name.casefold(), 0)
            if name in core:
                return 0, -count
            if name in previous:
                return 1, -count
            return (2 if count >= 2 else 3), -count

        ordered = sorted(self.authoritative(), key=rank)
        return bounded_established_renderings(ordered)

    def record(self, source: str, target: str, authority: str) -> None:
        if authority in _UNCONFIRMED_AUTHORITIES:
            return
        if authority not in CONFIRMED_AUTHORITIES:
            raise ValueError(
                f"unsupported rendering authority {authority!r}; expected one of "
                f"{CONFIRMED_AUTHORITIES + (AUTHORITY_AUTO_UNCONFIRMED,)}"
            )
        clean_source = _clean_surface(source)
        clean_target = _clean_surface(target)
        if not clean_source or not clean_target:
            return
        key = clean_source.casefold()
        existing = self._authoritative.get(key)
        if existing is not None and _AUTHORITY_RANK[existing.authority] >= _AUTHORITY_RANK[authority]:
            return
        self._authoritative[key] = DocLedgerEntry(
            clean_source, clean_target, cast(DocAuthority, authority)
        )

    def discard_sources(self, surfaces: Iterable[str]) -> None:
        """Drop entries a later segment re-locks as routine official terms."""
        keys = {
            _clean_surface(surface).casefold()
            for surface in surfaces
            if isinstance(surface, str) and _clean_surface(surface)
        }
        if not keys:
            return
        self._authoritative = {
            key: entry
            for key, entry in self._authoritative.items()
            if key not in keys
        }

    def authoritative(self) -> tuple[DocLedgerEntry, ...]:
        return tuple(self._authoritative.values())


def _coerce_rendering_parts(item: object) -> tuple[str, str, str] | None:
    if isinstance(item, DocLedgerEntry):
        return (item.source_surface, item.target_rendering, item.authority)
    if isinstance(item, EstablishedRendering):
        if item.authority != RENDERING_AUTHORITY_HUMAN:
            return None
        return (item.source, item.target, AUTHORITY_USER)
    if isinstance(item, Mapping):
        source = item.get("source_surface", item.get("source"))
        target = item.get("target_rendering", item.get("target"))
        authority = item.get("authority")
    elif isinstance(item, (tuple, list)) and len(item) == 3:
        source, target, authority = item
    else:
        return None
    if not isinstance(source, str) or not isinstance(target, str) or not isinstance(authority, str):
        return None
    return (source, target, authority)


def bounded_established_renderings(
    entries: Iterable[object] | None,
    *,
    used_scalars: int = 0,
    max_entries: int = MAX_DOCUMENT_ANCHOR_ESTABLISHED_RENDERINGS,
    max_scalars: int = MAX_DOCUMENT_ANCHOR_SCALARS,
) -> tuple[EstablishedRendering, ...]:
    """Project confirmed ledger rows into anchor-safe ``EstablishedRendering`` rows.

    Only ``official``/``user`` rows (or already-confirmed ``human`` anchor
    renderings) survive; ``auto``/``auto_unconfirmed`` rows are dropped rather
    than given anchor space. Both the 12-entry and 720-scalar anchor caps are
    enforced together with each side's own scalar bound, so feeding the result
    to :class:`~wuwaterm.document_anchor.DocumentAnchor` cannot raise
    ``ValueError`` for oversized input.
    """
    if entries is None:
        return ()
    entry_limit = max(0, min(int(max_entries), MAX_DOCUMENT_ANCHOR_ESTABLISHED_RENDERINGS))
    scalar_limit = max(0, min(int(max_scalars), MAX_DOCUMENT_ANCHOR_SCALARS))
    used = max(0, int(used_scalars))
    if entry_limit == 0 or used >= scalar_limit:
        return ()
    side_limit = MAX_DOCUMENT_ANCHOR_RENDERING_SIDE_SCALARS
    bounded: list[EstablishedRendering] = []
    seen_sources: set[str] = set()
    for item in entries:
        if len(bounded) >= entry_limit:
            break
        parts = _coerce_rendering_parts(item)
        if parts is None:
            continue
        source, target, authority = parts
        if authority not in CONFIRMED_AUTHORITIES and authority != RENDERING_AUTHORITY_HUMAN:
            continue
        clean_source = _clip(_clean_surface(source), side_limit).strip()
        clean_target = _clip(_clean_surface(target), side_limit).strip()
        if not clean_source or not clean_target:
            continue
        key = clean_source.casefold()
        if key in seen_sources:
            continue
        pair_scalars = len(clean_source) + len(clean_target)
        if used + pair_scalars > scalar_limit:
            continue
        seen_sources.add(key)
        bounded.append(
            EstablishedRendering(clean_source, clean_target, RENDERING_AUTHORITY_HUMAN)
        )
        used += pair_scalars
    return tuple(bounded)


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
