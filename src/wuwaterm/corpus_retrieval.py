"""Read whole aligned examples from the optional parallel TextMap corpus."""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from itertools import zip_longest

from .knowledge_probes import extract_fts_probes, quote_fts5_phrase

_MAX_POSTINGS = 24


@dataclass(frozen=True)
class ParallelExample:
    text_key: str
    zh: str
    en: str
    match_kind: str
    source_fragment: str = ""


def _valid_pair(item: ParallelExample) -> bool:
    return not (
        item.match_kind not in ("exact", "near", "related")
        or not re.fullmatch(r"[\w.:-]{1,160}", item.text_key)
        or any(
            len(side) > 600 or not side.strip() or re.search(r"[\x00\ud800-\udfff]", side)
            for side in (item.zh, item.en)
        )
        or len(item.source_fragment) > 48
        or re.search(r"[\x00\ud800-\udfff]", item.source_fragment)
    )


def _is_label(item: ParallelExample) -> bool:
    return len(item.en.split()) < 4 and not re.search(r"[。！？.!?]", item.zh + item.en)


def render_parallel_example(item: ParallelExample) -> str | None:
    """Validate one complete prompt row. Labels stay in the term channels."""
    if not _valid_pair(item) or _is_label(item):
        return None
    row = dict(text_key=item.text_key, match_kind=item.match_kind, zh=item.zh, en=item.en)
    if item.source_fragment:
        row["source_fragment"] = item.source_fragment
    encoded = json.dumps(row, ensure_ascii=False, separators=(",", ":"))
    return encoded if len(encoded) <= 900 else None


def _units(text: str) -> set[str]:
    """Compare English words and overlapping Chinese bigrams, ignoring punctuation."""
    units = set(re.findall(r"[a-z0-9]+", text.casefold()))
    for run in re.findall(r"[\u3400-\u9fff]+", text):
        units.update(run[i:i + 2] for i in range(max(1, len(run) - 1)))
    return units


def _probes(text: str) -> list[str]:
    # Sample across the full input, including both ends. Round-robin keeps
    # one dense clause from consuming the SQL budget before later clauses.
    width = 192
    count = min(6, (len(text) + width - 1) // width)
    groups = []
    for i in range(count):
        start = i * (len(text) - width) // max(1, count - 1)
        window = text[start:start + width]
        # Avoid accepting half of a Latin word cut by a window boundary.
        local = [
            (spans[0][0], p) for p, spans in extract_fts_probes(window)
            if len(p) <= 48 and any(c.isalpha() for c in p)
            and not (start and spans[0][0] == 0 and text[start - 1].isascii()
                     and text[start - 1].isalnum())
            and not (start + width < len(text) and spans[0][1] == width
                     and text[start + width].isascii() and text[start + width].isalnum())
        ]
        probes = [p for _, p in sorted(local, key=lambda pair: pair[0])]
        budget = 12 // count
        if len(probes) > budget:
            indexes = [j * (len(probes) - 1) // (budget - 1) for j in range(budget)]
            probes = [probes[j] for j in indexes] + probes
        groups.append(probes)
    selected: dict[str, str] = {}
    for batch in zip_longest(*groups):
        for phrase in batch:
            if phrase:
                selected.setdefault(phrase.casefold(), phrase)
                if len(selected) == 12:
                    return list(selected.values())
    return list(selected.values())


def retrieve_parallel_examples(
    conn: sqlite3.Connection,
    text: str,
    *,
    to_chinese: bool,
    entity_ids: Sequence[str] = (),
    limit: int = 2,
) -> tuple[ParallelExample, ...]:
    """Only exact matches reuse a full source. Other pairs are context for the caller."""
    text = text.strip()
    if not text or limit <= 0 or "\x00" in text:
        return ()
    tables = {row[0] for row in conn.execute(
        "SELECT name FROM sqlite_schema WHERE name IN ('parallel_text','parallel_fts','kb_contexts')"
    )}
    if "parallel_text" not in tables:
        return ()

    source = "en" if to_chinese else "zh"
    rows = conn.execute(
        f"SELECT text_key, zh, en FROM parallel_text WHERE {source} = ? ORDER BY id LIMIT ?",
        (text, _MAX_POSTINGS),
    )
    exact: list[ParallelExample] = []
    labels: list[ParallelExample] = []
    seen: set[tuple[str, str]] = set()
    for key, zh, en in rows:
        if not zh or not en or (zh, en) in seen:
            continue
        seen.add((zh, en))
        item = ParallelExample(key, zh, en, "exact")
        if render_parallel_example(item):
            exact.append(item)
        elif _valid_pair(item) and _is_label(item):
            labels.append(item)
    if exact:
        return tuple(exact[:limit])

    if "parallel_fts" not in tables:
        return tuple(labels[:limit])

    # Never rank an arbitrary prefix of a saturated phrase's postings.
    hits: dict[int, list[str]] = {}
    for phrase in _probes(text):
        postings = conn.execute(
            "SELECT rowid FROM parallel_fts WHERE parallel_fts MATCH ? LIMIT ?",
            (quote_fts5_phrase(phrase), _MAX_POSTINGS + 1),
        ).fetchall()
        if len(postings) <= _MAX_POSTINGS:
            for row in postings:
                hits.setdefault(row[0], []).append(phrase)
    if not hits:
        return tuple(labels[:limit])

    # Entity linkage reinforces local evidence, never admits a row by itself.
    linked: set[str] = set()
    if "kb_contexts" in tables:
        for entity_id in dict.fromkeys(entity_ids[:8]):
            linked.update(row[0] for row in conn.execute(
                "SELECT text_key FROM kb_contexts WHERE entity_id = ? "
                "ORDER BY context_kind, text_key LIMIT 8", (entity_id,),
            ))

    terms = _units(text) if len(text) <= 600 else set()
    candidates = []
    placeholders = ",".join("?" for _ in hits)
    for row_id, key, zh, en in conn.execute(
        f"SELECT id, text_key, zh, en FROM parallel_text WHERE id IN ({placeholders})",
        tuple(hits),
    ):
        if not zh or not en or (zh, en) in seen or max(len(zh), len(en)) > 600:
            continue
        # Trigram MATCH also hits inside English words. Keep only phrases
        # supported verbatim on one side, never infer a translated substring.
        fragments = [
            p for p in hits[row_id]
            if any(re.search(r"(?<![a-z0-9])" + re.escape(p) + r"(?![a-z0-9])", side, re.I)
                   for side in (zh, en))
        ]
        if not fragments:
            continue
        src = _units(en if to_chinese else zh)
        similarity = 2 * len(terms & src) / max(1, len(terms) + len(src))
        kind = "near" if similarity >= 0.7 else "related"
        item = ParallelExample(key, zh, en, kind, max(fragments, key=len))
        if not render_parallel_example(item):
            continue
        coverage = _units(" ".join(fragments))
        size = len(zh) + len(en)
        weight = (1 + similarity + (key in linked)) / (1 + size / 80)
        candidates.append((weight, -row_id, coverage, src, item))

    result: list[ParallelExample] = []
    covered: set[str] = set()
    while candidates and len(result) < limit:
        _, _, support, chosen, item = max(
            candidates, key=lambda c: (len(c[2] - covered) * c[0], c[1])
        )
        if not support - covered:
            break
        result.append(item)
        covered.update(support)
        candidates = [
            c for c in candidates
            if c[2] - covered and len(chosen & c[3]) < 0.8 * len(chosen | c[3])
        ]
    return tuple((result + labels)[:limit])
