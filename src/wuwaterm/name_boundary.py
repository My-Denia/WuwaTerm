"""Withdraw a dictionary name that only cuts a longer, unrecorded name.

Chinese writes no word boundary, so a two- or three-character name also matches
inside a longer name the dictionary does not have yet: 卡洛 (Carlow) inside
卡洛娅. The hit is withdrawn when the character that touches it is one the
official names carry *inside* a name far more often than right after or before a
complete one, and no word starts (or ends) at that character. Player text puts
playable characters beside any verb (切长离, 加守岸人), so such verbs decide
nothing there, and neither does anything beside a name such as 夏空, whose
characters hardly any other name is built from.

``name_boundary.json`` holds only those measured characters, two-character
pieces (plus the curated shorthand players write beside names) and a
traditional-to-simplified character map; no official sentence. It is measured on the pinned game data by ``scripts/build_name_boundary.py`` and
records that commit, which ``scripts/verify_db.py`` compares with the pin.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from functools import lru_cache

from .cjk_span import MAX_WORD_LEN, hant_fold_table, is_ordinary_cjk_word, resource_text
from .models import TermEntry
from .normalize import is_cjk_character

TABLE_RESOURCE = "name_boundary.json"
NAME_CATEGORIES = frozenset({"speaker", "resonator"})
# A surface that is also a term or a place keeps its hits: 拉古那 stands inside
# ordinary compounds far more often than inside someone's name.
TERM_CATEGORIES = frozenset({"core_term", "location"})
NAME_LENGTHS = (2, 3)


def is_cjk_text(text: str) -> bool:
    return bool(text) and all(is_cjk_character(char) for char in text)


def surface_categories(
    entries: Iterable[TermEntry],
    zh_hant_surfaces: Iterable[tuple[int, str, str]] = (),
) -> dict[str, frozenset[str]]:
    """Every simplified and traditional surface with the categories it appears in."""
    hant = {term_id: surface for term_id, surface, _normalized in zh_hant_surfaces}
    # Nearly every surface has one category, so the surfaces share that one set.
    alone: dict[str, frozenset[str]] = {}
    categories: dict[str, frozenset[str]] = {}
    for entry in entries:
        found = alone.setdefault(entry.category, frozenset((entry.category,)))
        for surface in (entry.zh, hant.get(entry.id)):
            if surface:
                known = categories.get(surface, found)
                categories[surface] = found if known is found else known | found
    return categories


def boundary_words(
    categories: Mapping[str, frozenset[str]], fold: Mapping[int, str]
) -> set[str]:
    """Dictionary surfaces that count as a word next to a name.

    A two-character surface known only as a speaker does not: 尼修 or 威尔 at the
    cut would otherwise vouch for the very fragment under question. Nobody asks
    for a word longer than ``MAX_WORD_LEN``.
    """
    folded = {
        surface.translate(fold)
        for surface in categories
        if 2 <= len(surface) <= MAX_WORD_LEN
    }
    return folded - {
        surface.translate(fold)
        for surface, found in categories.items()
        if len(surface) == 2 and found == {"speaker"}
    }


@dataclass(frozen=True)
class NameBoundaryTable:
    source_commit: str
    # Traditional character -> simplified, one for one, so offsets never move.
    fold: Mapping[int, str]
    right: frozenset[str]
    left: frozenset[str]
    # The few characters strong enough to cut a name that is also a word (教师).
    right_strong: frozenset[str]
    # Two-character pieces official text uses on their own next to a name (拉起).
    right_pieces: frozenset[str]
    left_pieces: frozenset[str]
    # Of ``right`` and ``left``, those official text rather uses as words (切, 加).
    word_chars: frozenset[str]
    name_chars: frozenset[str]


@lru_cache(maxsize=1)
def load_name_boundary_table() -> NameBoundaryTable:
    raw = json.loads(resource_text(TABLE_RESOURCE))
    return NameBoundaryTable(
        source_commit=str(raw["source_commit"]),
        fold=hant_fold_table(),
        right=frozenset(raw["right"]),
        left=frozenset(raw["left"]),
        right_strong=frozenset(raw["right_strong"]),
        right_pieces=frozenset(raw["right_pieces"]),
        left_pieces=frozenset(raw["left_pieces"]),
        word_chars=frozenset(raw["word_chars"]),
        name_chars=frozenset(raw["name_chars"]),
    )


class NameBoundary:
    """The one place that decides whether a selected name cuts a longer one."""

    __slots__ = ("_table", "_sides", "_words")

    def __init__(
        self,
        entries: Sequence[TermEntry],
        zh_hant_surfaces: Sequence[tuple[int, str, str]] = (),
        *,
        table: NameBoundaryTable | None = None,
    ) -> None:
        self._table = table = table or load_name_boundary_table()
        categories = surface_categories(entries, zh_hant_surfaces)
        # Only a word that starts or ends with a measured character is ever asked for.
        self._words = frozenset(
            word
            for word in boundary_words(categories, table.fold)
            if word[0] in table.right or word[-1] in table.left
        )
        name = (table.right, table.left)
        word = (table.right_strong, frozenset[str]())
        playable = (table.right - table.word_chars, table.left - table.word_chars)
        # The characters after and before each name that carry it on.
        self._sides: dict[str, tuple[frozenset[str], frozenset[str]]] = {}
        for surface, found in categories.items():
            if (
                len(surface) in NAME_LENGTHS
                and is_cjk_text(surface)
                and found & NAME_CATEGORIES
                and not found & TERM_CATEGORIES
            ):
                folded = surface.translate(table.fold)
                common = table.name_chars.issuperset(folded)
                if "resonator" not in found:
                    self._sides[surface] = (
                        name if common or not is_ordinary_cjk_word(folded) else word
                    )
                elif common:
                    self._sides[surface] = playable

    def cuts_longer_name(self, text: str, start: int, end: int) -> bool:
        """Whether the hit ``text[start:end]`` is a fragment of a longer name."""
        sides = self._sides.get(text[start:end])
        if sides is None:
            return False
        right, left = sides
        table = self._table
        # A few traditional characters are also simplified ones (伶俐, 著名), so a
        # word counts as written or folded.
        written = text[end : end + MAX_WORD_LEN]
        after = written.translate(table.fold)
        if (
            after
            and after[0] in right
            and after[:2] not in table.right_pieces
            and not any(
                self._is_word(side[:n])
                for side in {written, after}
                for n in range(2, len(side) + 1)
            )
        ):
            return True
        written = text[max(0, start - MAX_WORD_LEN) : start]
        before = written.translate(table.fold)
        return bool(
            before
            and before[-1] in left
            and before[-2:] not in table.left_pieces
            and not any(
                self._is_word(side[-n:])
                for side in {written, before}
                for n in range(2, len(side) + 1)
            )
        )

    def _is_word(self, text: str) -> bool:
        if text in self._words:
            return True
        if not is_ordinary_cjk_word(text):
            return False
        table = self._table
        return not (
            len(text) == 2
            and table.name_chars.issuperset(text)
            and table.right.issuperset(text)
            and table.word_chars.isdisjoint(text)
        )
