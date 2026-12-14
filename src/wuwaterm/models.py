"""Small data objects used across builder and lookup code."""

from __future__ import annotations

from dataclasses import dataclass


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


@dataclass(frozen=True)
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


@dataclass(frozen=True)
class LocalizedTermEntry:
    """One dictionary row with every official language surface it has."""

    zh: str
    en: str
    ja: str | None
    ko: str | None
    category: str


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
