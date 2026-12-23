"""Confirmed-only rendering ledger for multi-segment documents.

:class:`DocLedger` and :func:`bounded_established_renderings` let only
``official`` and ``user`` renderings cross a segment boundary; ``auto`` and
``auto_unconfirmed`` guesses are dropped and can never occupy an anchor slot.
The projection enforces both the 12-entry and 720-scalar anchor limits, so
constructing a :class:`~wuwaterm.document_anchor.DocumentAnchor` from its
output cannot raise for oversized input.

Layer: ``DOMAIN_CORE`` (standard library + :mod:`wuwaterm.document_anchor`).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
import re
from typing import Literal, cast, get_args

from .document_anchor import (
    MAX_DOCUMENT_ANCHOR_ESTABLISHED_RENDERINGS,
    MAX_DOCUMENT_ANCHOR_RENDERING_SIDE_SCALARS,
    MAX_DOCUMENT_ANCHOR_SCALARS,
    RENDERING_AUTHORITY_HUMAN,
    EstablishedRendering,
)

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
