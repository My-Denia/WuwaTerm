"""Withdraw a dictionary name that only cuts a longer, unrecorded name.

Chinese writes no word boundary, so a two- or three-character name also matches
inside a longer name the dictionary does not have yet: 卡洛 (Carlow) inside
卡洛娅. The hit is withdrawn when the character that touches it is one the
official names carry *inside* a name far more often than right after or before a
complete one, and no word starts (or ends) at that character. A name such as 夏空
is whole wherever it stands: hardly any other name is built from 空.

``name_boundary.json`` holds only those measured characters, two-character
pieces and a traditional-to-simplified character map; no official sentence. It
is measured on the pinned game data by ``scripts/build_name_boundary.py`` and
records that commit, which ``scripts/verify_db.py`` compares with the pin.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from functools import lru_cache

from .cjk_span import MAX_WORD_LEN, is_ordinary_cjk_word
from .models import TermEntry

TABLE_RESOURCE = "name_boundary.json"
NAME_CATEGORIES = frozenset({"speaker", "resonator"})
# A surface that is also a term or a place keeps its hits: 拉古那 stands inside
# ordinary compounds far more often than inside someone's name.
TERM_CATEGORIES = frozenset({"core_term", "location"})
NAME_LENGTHS = (2, 3)


def is_cjk_text(text: str) -> bool:
    return bool(text) and all("\u3400" <= char <= "\u9fff" for char in text)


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
    # Of these, the ones official text rather uses as words of their own (切, 加).
    word_chars: frozenset[str]
    # Characters at least two official names are built from, and the common ones.
    any_name_chars: frozenset[str]
    name_chars: frozenset[str]


@lru_cache(maxsize=1)
def load_name_boundary_table() -> NameBoundaryTable:
    import importlib.resources

    raw = json.loads(
        importlib.resources.files(__package__ or "wuwaterm")
        .joinpath(TABLE_RESOURCE)
        .read_text(encoding="utf-8")
    )
    return NameBoundaryTable(
        source_commit=str(raw["source_commit"]),
        fold=str.maketrans(raw["fold"]),
        right=frozenset(raw["right"]),
        left=frozenset(raw["left"]),
        right_strong=frozenset(raw["right_strong"]),
        right_pieces=frozenset(raw["right_pieces"]),
        left_pieces=frozenset(raw["left_pieces"]),
        word_chars=frozenset(raw["word_chars"]),
        any_name_chars=frozenset(raw["any_name_chars"]),
        name_chars=frozenset(raw["name_chars"]),
    )


class NameBoundary:
    """The one place that decides whether a selected name cuts a longer one."""

    __slots__ = ("_table", "_ordinary_by_surface", "_words")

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
        self._ordinary_by_surface: dict[str, bool] = {}
        for surface, found in categories.items():
            if (
                len(surface) in NAME_LENGTHS
                and is_cjk_text(surface)
                and found & NAME_CATEGORIES
                and not found & TERM_CATEGORIES
            ):
                folded = surface.translate(table.fold)
                ordinary = is_ordinary_cjk_word(
                    folded
                ) and not table.name_chars.issuperset(folded)
                if ordinary or table.any_name_chars.issuperset(folded):
                    self._ordinary_by_surface[surface] = ordinary

    def cuts_longer_name(self, text: str, start: int, end: int) -> bool:
        """Whether the hit ``text[start:end]`` is a fragment of a longer name."""
        ordinary = self._ordinary_by_surface.get(text[start:end])
        if ordinary is None:
            return False
        table = self._table
        if self._continues(text, end, 1, table.right_strong if ordinary else table.right):
            return True
        return not ordinary and self._continues(text, start - 1, -1, table.left)

    def _continues(self, text: str, at: int, step: int, inside: frozenset[str]) -> bool:
        """Whether the characters from ``at`` outwards carry on the name beside them."""
        table = self._table
        pieces = table.right_pieces if step > 0 else table.left_pieces
        while True:
            # A few traditional characters are also simplified ones (伶俐, 著名), so a
            # word counts as written or folded.
            written = (
                text[at : at + MAX_WORD_LEN]
                if step > 0
                else text[max(0, at + 1 - MAX_WORD_LEN) : at + 1]
            )
            folded = written.translate(table.fold)
            if (
                not folded
                or (char := folded[0 if step > 0 else -1]) not in inside
                or (folded[:2] if step > 0 else folded[-2:]) in pieces
                or any(
                    self._is_word(side[:n] if step > 0 else side[-n:])
                    for side in {written, folded}
                    for n in range(2, len(side) + 1)
                )
            ):
                return False
            if char not in table.word_chars:
                return True
            # 切 is a verb beside 卡洛, 内 a syllable in 卡洛内娅: the next one tells.
            at += step

    def _is_word(self, text: str) -> bool:
        return text in self._words or is_ordinary_cjk_word(text)
