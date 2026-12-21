"""SQLite persistence for official term records."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Iterable
from pathlib import Path

from .constants import (
    CATEGORY_ORDER,
    LOCALIZED_TERM_LANGS,
    LOCALIZED_TERMS_REVISION_KEY,
    LOCALIZED_TERMS_REVISION_VERSION,
    TERMS_BUILDER_VERSION,
    TERMS_BUILDER_VERSION_KEY,
    SourceProfile,
)
from .data_source import SourceProvenance
from .models import TermEntry, TermRecord
from .normalize import normalize_text


# Version 3 adds the ``term_localizations`` side table (Japanese/Korean and
# optional native Traditional Chinese official surfaces). Every earlier table
# keeps its exact shape, so a reader that only needs Chinese/English works
# against both versions; the localized lookup is the one capability that needs
# version 3.
SCHEMA_VERSION = "3"
LEGACY_SCHEMA_VERSIONS: tuple[str, ...] = ("2",)

_LOCALIZED_LANG_CHECK_SQL = ", ".join(f"'{lang}'" for lang in LOCALIZED_TERM_LANGS)

SCHEMA = f"""
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS metadata (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS terms (
  id INTEGER PRIMARY KEY,
  category TEXT NOT NULL,
  source_file TEXT NOT NULL,
  source_id TEXT NOT NULL,
  text_key TEXT NOT NULL,
  zh TEXT NOT NULL,
  en TEXT NOT NULL,
  zh_norm TEXT NOT NULL,
  en_norm TEXT NOT NULL,
  pinyin TEXT NOT NULL,
  pinyin_abbrev TEXT NOT NULL,
  priority INTEGER NOT NULL,
  UNIQUE(category, source_file, source_id, text_key, zh, en)
);

CREATE INDEX IF NOT EXISTS idx_terms_zh_norm ON terms(zh_norm);
CREATE INDEX IF NOT EXISTS idx_terms_en_norm ON terms(en_norm);
CREATE INDEX IF NOT EXISTS idx_terms_pinyin ON terms(pinyin);
CREATE INDEX IF NOT EXISTS idx_terms_category ON terms(category);

-- Official localized surfaces, kept out of ``terms`` so the existing
-- Chinese/English row shape, its indexes and every reader of it stay
-- unchanged. One row per term and language; WITHOUT ROWID because the
-- composite primary key is the whole row identity.
CREATE TABLE IF NOT EXISTS term_localizations (
  term_id INTEGER NOT NULL REFERENCES terms(id) ON DELETE CASCADE,
  lang TEXT NOT NULL CHECK (lang IN ({_LOCALIZED_LANG_CHECK_SQL})),
  surface TEXT NOT NULL,
  normalized TEXT NOT NULL,
  PRIMARY KEY (term_id, lang)
) WITHOUT ROWID;

-- Exact lookup by one language's normalized surface.
CREATE INDEX IF NOT EXISTS idx_localizations_lookup
  ON term_localizations(lang, normalized);
"""


def connect(db_path: str | Path) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    return conn


def initialize(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)


def create_database(
    db_path: str | Path,
    records: Iterable[TermRecord],
    source_profile: SourceProfile | None = None,
    source_provenance: SourceProvenance | None = None,
) -> None:
    if source_provenance is None:
        raise ValueError("measured source_provenance is required")
    if source_profile is not None and source_provenance.profile != source_profile.name:
        raise ValueError("source profile and measured provenance disagree")
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        path.unlink()
    conn = connect(path)
    try:
        initialize(conn)
        metadata = {
            "schema_version": SCHEMA_VERSION,
            "source_profile": source_provenance.profile,
            "source_repo_url": source_provenance.repo_url,
            "source_commit": source_provenance.commit,
            "source_game_version": source_provenance.game_version,
            "source_resource_version": source_provenance.resource_version,
            "source_changelist": source_provenance.changelist,
            # Compatibility key used by /about and /status.
            "wutheringdata_commit": source_provenance.commit,
            TERMS_BUILDER_VERSION_KEY: TERMS_BUILDER_VERSION,
        }
        conn.executemany(
            "INSERT INTO metadata(key, value) VALUES (?, ?)",
            sorted(metadata.items()),
        )
        insert_records(conn, records)
        conn.execute(
            "INSERT INTO metadata(key, value) VALUES (?, ?)",
            (
                LOCALIZED_TERMS_REVISION_KEY,
                compute_localized_terms_revision(conn),
            ),
        )
        conn.commit()
        conn.execute("VACUUM")
    finally:
        conn.close()


def compute_localized_terms_revision(conn: sqlite3.Connection) -> str:
    """Deterministic SHA-256 identity of the localized term content.

    Each row is keyed by the term's stable dictionary identity (its unique
    columns) rather than by ``terms.id``, so renumbering rows never moves the
    revision while any change to a surface, its normalized form or the term it
    belongs to does. Sorted and JSON-encoded with fixed separators, so equal
    content gives equal bytes on every platform.
    """
    rows = conn.execute(
        """
        SELECT t.category, t.source_file, t.source_id, t.text_key, t.zh, t.en,
               l.lang, l.surface, l.normalized
        FROM term_localizations AS l
        JOIN terms AS t ON t.id = l.term_id
        ORDER BY t.category, t.source_file, t.source_id, t.text_key, t.zh, t.en,
                 l.lang, l.surface, l.normalized
        """
    ).fetchall()
    payload = json.dumps(
        (LOCALIZED_TERMS_REVISION_VERSION, [list(row) for row in rows]),
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def insert_records(conn: sqlite3.Connection, records: Iterable[TermRecord]) -> int:
    from .build_pinyin import pinyin_abbrev_for, pinyin_for

    rows = []
    localized: list[tuple[tuple[str, str, str, str, str, str], tuple[tuple[str, str], ...]]] = []
    seen: set[tuple[str, str, str, str, str, str]] = set()
    for record in sorted(
        records,
        key=lambda r: (
            CATEGORY_ORDER.get(r.category, 999),
            r.category,
            r.text_key,
            r.source_file,
            str(r.source_id),
            r.zh,
            r.en,
        ),
    ):
        key = (
            record.category,
            record.source_file,
            str(record.source_id),
            record.text_key,
            record.zh,
            record.en,
        )
        if key in seen:
            continue
        seen.add(key)
        rows.append(
            (
                record.category,
                record.source_file,
                str(record.source_id),
                record.text_key,
                record.zh,
                record.en,
                normalize_text(record.zh),
                normalize_text(record.en),
                pinyin_for(record.zh),
                pinyin_abbrev_for(record.zh),
                CATEGORY_ORDER.get(record.category, 999),
            )
        )
        if record.localizations:
            localized.append((key, record.localizations))
    conn.executemany(
        """
        INSERT INTO terms(
          category, source_file, source_id, text_key, zh, en, zh_norm, en_norm,
          pinyin, pinyin_abbrev, priority
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        rows,
    )
    if localized:
        # One read of the inserted rows maps each record back to the id SQLite
        # assigned, so the localized rows reference the final (deduplicated)
        # term rows instead of a re-derived position.
        term_ids = {
            (
                str(row[0]),
                str(row[1]),
                str(row[2]),
                str(row[3]),
                str(row[4]),
                str(row[5]),
            ): int(row[6])
            for row in conn.execute(
                "SELECT category, source_file, source_id, text_key, zh, en, id FROM terms"
            )
        }
        conn.executemany(
            "INSERT INTO term_localizations(term_id, lang, surface, normalized) "
            "VALUES (?, ?, ?, ?)",
            [
                (term_ids[key], lang, surface, normalize_text(surface))
                for key, localizations in localized
                for lang, surface in localizations
            ],
        )
    return len(rows)


def row_to_entry(row: sqlite3.Row) -> TermEntry:
    return TermEntry(
        id=int(row["id"]),
        category=row["category"],
        source_file=row["source_file"],
        source_id=row["source_id"],
        text_key=row["text_key"],
        zh=row["zh"],
        en=row["en"],
        pinyin=row["pinyin"],
        pinyin_abbrev=row["pinyin_abbrev"],
    )


def category_counts(conn: sqlite3.Connection) -> dict[str, int]:
    rows = conn.execute(
        "SELECT category, COUNT(*) AS count FROM terms GROUP BY category ORDER BY category"
    ).fetchall()
    return {row["category"]: int(row["count"]) for row in rows}
