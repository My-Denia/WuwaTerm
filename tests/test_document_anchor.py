"""Document anchor bounds with the confirmed-only bounded projection."""

from __future__ import annotations

import pytest

from wuwaterm.document_anchor import (
    MAX_DOCUMENT_ANCHOR_ESTABLISHED_RENDERINGS,
    MAX_DOCUMENT_ANCHOR_SCALARS,
    RENDERING_AUTHORITY_HUMAN,
    DocumentAnchor,
    EstablishedRendering,
    build_document_anchor,
    extract_document_anchor,
)
from wuwaterm.document_brief import bounded_established_renderings
from wuwaterm.evidence import DocLedgerEntry


def test_document_anchor_legacy_wire_authority_is_unchanged() -> None:
    anchor = DocumentAnchor(established_renderings=(("心", "Hsin"),))
    assert anchor.established_renderings == (
        EstablishedRendering("心", "Hsin", "auto"),
    )
    assert anchor.as_prompt_dict()["established_renderings"] == [
        {"source": "心", "target": "Hsin", "authority": "auto"}
    ]
    human = DocumentAnchor(
        established_renderings=(
            EstablishedRendering("锁暝", "Suoming", RENDERING_AUTHORITY_HUMAN),
        )
    )
    assert human.established_renderings[0].authority == "human"


def test_document_anchor_requires_the_bounded_projection_for_confirmed_rows() -> None:
    raw = tuple(
        EstablishedRendering(f"源{i}", f"Tgt{i}", RENDERING_AUTHORITY_HUMAN)
        for i in range(MAX_DOCUMENT_ANCHOR_ESTABLISHED_RENDERINGS + 1)
    )
    with pytest.raises(ValueError):
        DocumentAnchor(established_renderings=raw)

    confirmed = tuple(
        DocLedgerEntry(f"源{i}", f"Tgt{i}", "official")
        for i in range(MAX_DOCUMENT_ANCHOR_ESTABLISHED_RENDERINGS + 1)
    )
    bounded = bounded_established_renderings(confirmed)
    anchor = DocumentAnchor(established_renderings=bounded)
    assert len(anchor.established_renderings) == MAX_DOCUMENT_ANCHOR_ESTABLISHED_RENDERINGS
    assert anchor.scalar_count <= MAX_DOCUMENT_ANCHOR_SCALARS
    assert all(
        rendering.authority == RENDERING_AUTHORITY_HUMAN
        for rendering in anchor.established_renderings
    )


def test_extract_document_anchor_accepts_bounded_confirmed_renderings() -> None:
    segments = ["# 声骸指南\n\n开场提到心。", "心再次出现，心行动。", "第三段内容在这里。"]
    bounded = bounded_established_renderings(
        (
            DocLedgerEntry("心", "Hsin", "official"),
            DocLedgerEntry("心", "Wrong", "auto_unconfirmed"),
        )
    )
    anchor = extract_document_anchor(segments, 2, established_renderings=bounded)
    assert anchor.established_renderings == (
        EstablishedRendering("心", "Hsin", RENDERING_AUTHORITY_HUMAN),
    )
    assert anchor.topic == "声骸指南"

    built = build_document_anchor(
        topic="声骸指南",
        active_entities=("心",),
        established_renderings=bounded,
        section_path=("第三章",),
    )
    assert built.scalar_count <= MAX_DOCUMENT_ANCHOR_SCALARS
    assert built.established_renderings == bounded
