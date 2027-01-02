"""Small data objects used across builder and lookup code."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal


@dataclass(frozen=True)
class TermRecord:
    category: str
    source_file: str
    source_id: str
    text_key: str
    zh: str
    en: str
    # Official Japanese/Korean surfaces for this record's text key, as
    # ``(lang, surface)`` in LOCALIZED_TERM_LANGS order. Empty when the source
    # has no localization for the key (or the caller is not a full build), and
    # never filled by guessing or translating.
    localizations: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True, slots=True)
class TermEntry:
    id: int
    category: str
    source_file: str
    source_id: str
    text_key: str
    zh: str
    en: str
    pinyin: str
    pinyin_abbrev: str
    zh_norm: str = field(default="", repr=False, compare=False, kw_only=True)
    en_norm: str = field(default="", repr=False, compare=False, kw_only=True)


@dataclass(frozen=True)
class LocalizedTermEntry:
    """One dictionary row with every official language surface it has."""

    zh: str
    en: str
    ja: str | None
    ko: str | None
    category: str


# Tiers an on-demand localized lookup can answer from, strongest first. A
# candidate answer mixes them, so every candidate says which one produced it.
LocalizedMatchKind = Literal["exact", "prefix", "contains"]


@dataclass(frozen=True)
class LocalizedTermCandidate:
    """One dictionary row plus the match tier that produced it."""

    zh: str
    en: str
    ja: str | None
    ko: str | None
    category: str
    match_kind: LocalizedMatchKind


@dataclass(frozen=True)
class LookupCandidate:
    entry: TermEntry
    score: float
    reason: str


@dataclass(frozen=True)
class LookupResult:
    query: str
    exact: bool
    candidates: tuple[LookupCandidate, ...]

    @property
    def best(self) -> LookupCandidate | None:
        return self.candidates[0] if self.candidates else None

    def official_text(self) -> str | None:
        if not self.best:
            return None
        return self.best.entry.en
