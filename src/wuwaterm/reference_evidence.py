"""Directional evidence for automatic translation prompts only."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
import json
import re

from .constants import FREE_TEXT_LOCK_MIN_OCCURRENCES, FREE_TEXT_LOCK_MAX_ALIGNED_RATIO

CASE_KEY = "lowercase_reference_pairs"
PAIR_KEY = "excluded_reference_pairs"

_CJK = re.compile(r"[\u3400-\u9fff]")
_ARTICLE = re.compile(r"^(?:the|a|an) ")


def source_key(surface: str) -> str:
    return surface if _CJK.search(surface) else _ARTICLE.sub("", surface.lower())


@dataclass(slots=True)
class Evidence:
    source: str
    target: str
    term: bool
    occurrences: int = 0
    written: int = 0
    capitals: int = 0
    lowercase: int = 0


class ReferencePolicy:
    def __init__(self, rows: Iterable[Evidence]) -> None:
        grouped: dict[str, dict[str, Evidence]] = defaultdict(dict)
        self.lowercase: set[tuple[str, str]] = set()
        for row in rows:
            observations = row.capitals + row.lowercase
            if (
                row.target[:1].isupper()
                and not row.target.startswith("The ")
                and observations >= FREE_TEXT_LOCK_MIN_OCCURRENCES
                and row.capitals * 5 < observations
            ):
                self.lowercase.add((row.source, row.target))
            targets = grouped[row.source]
            key = row.target.lower()
            if key not in targets or targets[key].written < row.written:
                targets[key] = row

        self.excluded: dict[str, tuple[int, int]] = {}
        numerator, denominator = FREE_TEXT_LOCK_MAX_ALIGNED_RATIO
        self.blocked: set[tuple[str, str]] = set()
        for source, targets in grouped.items():
            best = max(row.written for row in targets.values())
            combined = sum(row.written for row in targets.values() if row.term)
            for target, row in targets.items():
                if row.occurrences < FREE_TEXT_LOCK_MIN_OCCURRENCES:
                    continue
                written = combined if row.term else row.written
                low = written * denominator < row.occurrences * numerator
                if low and row.term:
                    self.excluded[source] = row.occurrences, written
                if low or (best >= 5 and row.written * 10 < best):
                    self.blocked.add((source, target))


def reference_pairs(value: str | None) -> frozenset[tuple[str, str]]:
    if not value:
        return frozenset()
    try:
        pairs = json.loads(value)
        if isinstance(pairs, list) and all(
            isinstance(pair, list)
            and len(pair) == 2
            and all(isinstance(v, str) for v in pair)
            for pair in pairs
        ):
            return frozenset((s, t) for s, t in pairs)
        return frozenset()
    except (ValueError, TypeError):
        return frozenset()


def admitted(blocked: frozenset[tuple[str, str]], surface: str, target: str) -> bool:
    return not blocked or (source_key(surface), target.lower()) not in blocked
