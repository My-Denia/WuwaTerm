"""How much a surface proves, and what shows that a document is about the game."""

from __future__ import annotations

import pytest

from wuwaterm.entity_scope import (
    SurfaceScope,
    classify_surface,
    document_wuwa_anchors,
)


@pytest.mark.parametrize(
    ("surface", "expected"),
    [
        # Non-ordinary Chinese names stand on their own, including 2 scalars.
        ("莫宁", SurfaceScope.DISTINCTIVE),
        ("今汐", SurfaceScope.DISTINCTIVE),
        ("吟霖", SurfaceScope.DISTINCTIVE),
        ("长离", SurfaceScope.DISTINCTIVE),
        ("忌炎", SurfaceScope.DISTINCTIVE),
        ("折枝", SurfaceScope.DISTINCTIVE),
        ("赞妮", SurfaceScope.DISTINCTIVE),
        ("露西", SurfaceScope.DISTINCTIVE),
        ("清宵", SurfaceScope.DISTINCTIVE),
        ("爱弥斯", SurfaceScope.DISTINCTIVE),
        ("洛瑟菈", SurfaceScope.DISTINCTIVE),
        # Everyday Chinese words and common person names collide.
        ("世界观", SurfaceScope.COLLIDING),
        ("安娜", SurfaceScope.COLLIDING),
        ("Lucy", SurfaceScope.COLLIDING),
        ("Rebecca", SurfaceScope.COLLIDING),
        ("A", SurfaceScope.COLLIDING),
        ("Mornye", SurfaceScope.DISTINCTIVE),
        ("Xeno-Domain Hacking", SurfaceScope.DISTINCTIVE),
        ("Wuthering Waves", SurfaceScope.DISTINCTIVE),
        ("", SurfaceScope.COLLIDING),
    ],
)
def test_surface_scope_uses_generic_rules(
    surface: str, expected: SurfaceScope
) -> None:
    assert classify_surface(surface) is expected


def test_a_colliding_name_cannot_prove_its_own_document() -> None:
    source = "Lucy is a character."
    assert document_wuwa_anchors(source, official_surfaces=("Lucy",)) == ()


def test_a_distinctive_official_surface_is_evidence() -> None:
    assert document_wuwa_anchors(
        "Lucy uses Xeno-Domain Hacking.",
        official_surfaces=("Xeno-Domain Hacking", "Lucy"),
    ) == ("Xeno-Domain Hacking",)


def test_confirmed_term_counts_as_document_evidence() -> None:
    anchors = document_wuwa_anchors(
        "莫宁的衣装。", official_surfaces=("莫宁",), confirmed_terms=("莫宁",)
    )
    assert anchors == ("莫宁",)


def test_cross_game_combat_words_are_not_wuwa_markers() -> None:
    source = "Lucy is a great Sub-DPS with Energy Regen."
    assert document_wuwa_anchors(source, official_surfaces=("Lucy",)) == ()


@pytest.mark.parametrize("phrase", ["Resonance Skill", "Resonance Liberation", "Resonance Chain 6"])
def test_exclusive_phrases_are_wuwa_markers(phrase: str) -> None:
    assert document_wuwa_anchors(f"Lucy uses {phrase}.") == ("wuwa-domain-marker",)


def test_official_surface_anchor_uses_word_boundaries() -> None:
    assert document_wuwa_anchors("Mornyex is here.", official_surfaces=("Mornye",)) == ()
    assert document_wuwa_anchors("Mornye is here.", official_surfaces=("Mornye",)) == (
        "Mornye",
    )
