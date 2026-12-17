"""Official parallel TextMap corpus for the companion ``knowledge.db``.

Every key that the official Chinese and English ``MultiText`` files both carry
with a non-blank text becomes one ``parallel_text`` row. The texts are stored as
the official files have them: no tag stripping, dirty-text filtering,
whitespace normalisation or deduplication. Different keys with identical text
and one Chinese line with several English translations are therefore all kept;
a reader collapses duplicates at query time. ``parallel_fts`` is an
external-content trigram index over the same rows (rowid = ``parallel_text.id``).
"""

from __future__ import annotations

import hashlib
import sqlite3
from collections.abc import Callable, Sequence
from typing import NamedTuple

from .cancellation import observe_cancellation
from .knowledge_db import KB_BUILDER_VERSION

_REVISION_DOMAIN = b"wuwaterm-parallel-corpus"
# Rows per write and per cancellation checkpoint.
_WRITE_BATCH = 1024


class ParallelText(NamedTuple):
    text_key: str
    zh: str
    en: str


class OfficialTexts(NamedTuple):
    """One language's official records of the main ``MultiText`` table.

    ``redirected`` are the keys whose inline text is only a placeholder (a
    nonzero ``RedirectDbIndex``). ``resolved`` holds the real text of those the
    redirect table confirmed; a redirected key missing there has no official
    text available and stays out of the corpus.
    """

    texts: dict[str, str]
    redirected: frozenset[str]
    resolved: dict[str, str]

    def text(self, key: str) -> str | None:
        if key in self.redirected:
            return self.resolved.get(key)
        return self.texts.get(key)


def extract_parallel_texts(zh: OfficialTexts, en: OfficialTexts) -> list[ParallelText]:
    """Pair the keys both sides carry with a non-blank text, ordered by key.

    The order fixes the row ids, so a rebuild of unchanged data is
    byte-for-byte reproducible.
    """
    rows: list[ParallelText] = []
    for key in zh.texts:
        zh_text = zh.text(key)
        en_text = en.text(key)
        if (
            zh_text is not None
            and en_text is not None
            and zh_text.strip()
            and en_text.strip()
        ):
            rows.append(ParallelText(key, zh_text, en_text))
    rows.sort(key=lambda row: row.text_key)
    return rows


def compute_parallel_revision(
    rows: Sequence[ParallelText], sources: Sequence[str] = ()
) -> str:
    """Return the SHA-256 identity of the corpus rows, source files and builder version.

    Fields are length-prefixed, so no two different corpora hash alike by
    shifting text across a key/zh/en boundary.
    """
    digest = hashlib.sha256()

    def feed(value: str | bytes) -> None:
        encoded = value.encode("utf-8") if isinstance(value, str) else value
        digest.update(len(encoded).to_bytes(8, "big"))
        digest.update(encoded)

    feed(_REVISION_DOMAIN)
    feed(KB_BUILDER_VERSION)
    feed(str(len(sources)))
    for source in sources:
        feed(source)
    for row in rows:
        for field in row:
            feed(field)
    return digest.hexdigest()


def write_parallel_corpus(
    conn: sqlite3.Connection,
    rows: Sequence[ParallelText],
    *,
    check_cancelled: Callable[[], None] | None = None,
) -> int:
    """Insert ``rows`` and index them; return the row count.

    Expects the schema from ``initialize_knowledge_db`` and runs inside the
    caller's transaction. The index is filled in id ranges, so cancellation is
    observed between batches. The closing FTS5 ``integrity-check`` with
    ``rank = 1`` compares the index with ``parallel_text`` itself and raises
    ``sqlite3.DatabaseError`` on any difference.
    """
    total = len(rows)
    for start in range(0, total, _WRITE_BATCH):
        observe_cancellation(check_cancelled)
        conn.executemany(
            "INSERT INTO parallel_text(id, text_key, zh, en) VALUES (?, ?, ?, ?)",
            (
                (start + offset, row.text_key, row.zh, row.en)
                for offset, row in enumerate(rows[start : start + _WRITE_BATCH], 1)
            ),
        )
    for first_id in range(1, total + 1, _WRITE_BATCH):
        observe_cancellation(check_cancelled)
        conn.execute(
            "INSERT INTO parallel_fts(rowid, zh, en) "
            "SELECT id, zh, en FROM parallel_text WHERE id BETWEEN ? AND ?",
            (first_id, first_id + _WRITE_BATCH - 1),
        )
    observe_cancellation(check_cancelled)
    conn.execute(
        "INSERT INTO parallel_fts(parallel_fts, rank) VALUES ('integrity-check', 1)"
    )
    return total
