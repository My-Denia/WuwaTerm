"""Confirmed-only cross-segment ledger and its bounded anchor projection."""

from __future__ import annotations

import pytest

from wuwaterm.doc_ledger import DocLedger, DocLedgerEntry, bounded_established_renderings
from wuwaterm.document_anchor import (
    MAX_DOCUMENT_ANCHOR_ESTABLISHED_RENDERINGS,
    MAX_DOCUMENT_ANCHOR_RENDERING_SIDE_SCALARS,
    MAX_DOCUMENT_ANCHOR_SCALARS,
    RENDERING_AUTHORITY_HUMAN,
    DocumentAnchor,
    EstablishedRendering,
    build_document_anchor,
)


def test_bounded_established_renderings_enforces_both_anchor_caps() -> None:
    entries = tuple(
        DocLedgerEntry(f"源{i}", f"Tgt{i}", "official") for i in range(13)
    )
    bounded = bounded_established_renderings(entries)
    assert len(bounded) == MAX_DOCUMENT_ANCHOR_ESTABLISHED_RENDERINGS == 12
    assert all(
        rendering.authority == RENDERING_AUTHORITY_HUMAN for rendering in bounded
    )
    anchor = DocumentAnchor(established_renderings=bounded)
    assert anchor.scalar_count <= MAX_DOCUMENT_ANCHOR_SCALARS
    with pytest.raises(ValueError):
        DocumentAnchor(
            established_renderings=tuple(
                EstablishedRendering(entry.source_surface, entry.target_rendering, "human")
                for entry in entries
            )
        )

    long_entries = tuple(
        DocLedgerEntry("源" * 60, "T" * 60, "user") for _ in range(8)
    )
    scalar_bounded = bounded_established_renderings(long_entries)
    assert 0 < len(scalar_bounded) <= 6
    assert sum(
        len(rendering.source) + len(rendering.target) for rendering in scalar_bounded
    ) <= MAX_DOCUMENT_ANCHOR_SCALARS
    assert all(
        len(rendering.source) <= MAX_DOCUMENT_ANCHOR_RENDERING_SIDE_SCALARS
        and len(rendering.target) <= MAX_DOCUMENT_ANCHOR_RENDERING_SIDE_SCALARS
        for rendering in scalar_bounded
    )
    # Occupied base budget leaves less room, and the anchor construct succeeds.
    topic = "专题"
    remaining_bounded = bounded_established_renderings(
        long_entries, used_scalars=len(topic)
    )
    with_base = DocumentAnchor(topic=topic, established_renderings=remaining_bounded)
    assert with_base.scalar_count <= MAX_DOCUMENT_ANCHOR_SCALARS
    assert bounded_established_renderings(long_entries, used_scalars=720) == ()

    mixed = bounded_established_renderings(
        (
            DocLedgerEntry("心", "Hsin", "auto_unconfirmed"),
            DocLedgerEntry("今汐", "Jinhsi", "official"),
            EstablishedRendering("长离", "Changli"),
        )
    )
    assert mixed == (EstablishedRendering("今汐", "Jinhsi", "human"),)
    assert bounded_established_renderings(None) == ()


def test_doc_ledger_keeps_confirmed_renderings_only() -> None:
    ledger = DocLedger()
    ledger.record("心", "Hsin", "auto_unconfirmed")
    ledger.record("心", "Wrong", "auto")
    assert ledger.authoritative() == ()

    ledger.record("心", "Hsin", "official")
    ledger.record("心", "Other", "user")
    ledger.record("今汐", "Jinhsi", "user")
    ledger.record("散华", "Shanhua", "auto_unconfirmed")
    assert ledger.authoritative() == (
        DocLedgerEntry("心", "Hsin", "official"),
        DocLedgerEntry("今汐", "Jinhsi", "user"),
    )

    ledger.discard_sources(("心",))
    assert ledger.authoritative() == (DocLedgerEntry("今汐", "Jinhsi", "user"),)


def test_build_document_anchor_accepts_bounded_projection_under_budget() -> None:
    entries = tuple(
        DocLedgerEntry(f"名{i}", f"Name{i}", "official") for i in range(20)
    )
    bounded = bounded_established_renderings(entries, used_scalars=120)
    anchor = build_document_anchor(
        topic="标" * 120,
        active_entities=("今汐", "心"),
        established_renderings=bounded,
    )
    assert anchor.scalar_count <= MAX_DOCUMENT_ANCHOR_SCALARS
    assert len(anchor.established_renderings) <= MAX_DOCUMENT_ANCHOR_ESTABLISHED_RENDERINGS
