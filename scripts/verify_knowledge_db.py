"""Verify a built companion ``knowledge.db`` artifact."""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from wuwaterm.constants import (  # noqa: E402
    ARIKATSU_MULTITEXT_SOURCE_FILE,
    get_source_profile,
    source_profile_choices,
)
from wuwaterm.domain_knowledge import COMBAT_CONTEXT_TYPES, TRUST_TIERS  # noqa: E402
from wuwaterm.knowledge_builder import (  # noqa: E402
    KnowledgeBuildError,
    derive_cjk_leading_stem_ngrams,
    read_terms_db_source_commit,
    read_terms_db_surfaces_bilingual,
    validate_source_commit,
)
from wuwaterm.knowledge_db import (  # noqa: E402
    EXPECTED_KB_ATOMIC_TABLES,
    EXPECTED_KB_STRUCTURED_TABLES,
    EXPECTED_KB_TABLE_SHAPES,
    KB_BUILDER_VERSION,
    KB_PARALLEL_CORPUS_ABSENT,
    KB_PARALLEL_CORPUS_INCLUDED,
    KB_PARALLEL_CORPUS_METADATA_KEY,
    KB_SCHEMA_VERSION,
    KnowledgeBaseError,
    KnowledgeBaseReader,
    compute_kb_feature_fingerprint,
    compute_terms_db_revision,
    connect_knowledge_db_read_only,
)
from wuwaterm.normalize import normalize_text  # noqa: E402


REQUIRED_METADATA_KEYS = (
    "kb_schema_version",
    "terms_db_revision",
    "source_commit",
    "source_game_version",
)

SOURCE_COMMIT_MISMATCH_EXIT_CODE = 3

_LOCK_ELIGIBLE_CHECK_RE = re.compile(
    r"CHECK\s*\(\s*lock_eligible\s*=\s*0\s*\)",
    re.IGNORECASE,
)


class VerificationError(RuntimeError):
    """Raised when ``knowledge.db`` fails any structural or semantic invariant."""


class SourceCommitMismatchError(VerificationError):
    """Raised when ``terms.db`` ``source_commit`` disagrees with the pinned commit."""


def _table_set_errors(conn: sqlite3.Connection) -> list[str]:
    tables = {
        str(row["name"])
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name"
        )
    }
    if EXPECTED_KB_ATOMIC_TABLES <= tables and not EXPECTED_KB_STRUCTURED_TABLES & tables:
        return ["structured tables are missing"]
    if tables not in EXPECTED_KB_TABLE_SHAPES:
        expected = " | ".join(
            str(sorted(shape))
            for shape in sorted(
                EXPECTED_KB_TABLE_SHAPES, key=lambda shape: (len(shape), sorted(shape))
            )
        )
        return [
            f"table set mismatch: expected one of {expected}, got {sorted(tables)}"
        ]
    marker = conn.execute(
        "SELECT value FROM kb_metadata WHERE key = ?",
        (KB_PARALLEL_CORPUS_METADATA_KEY,),
    ).fetchone()
    has_corpus = "parallel_text" in tables
    if marker is not None:
        value = str(marker["value"])
        if value not in (KB_PARALLEL_CORPUS_INCLUDED, KB_PARALLEL_CORPUS_ABSENT):
            return [f"unsupported {KB_PARALLEL_CORPUS_METADATA_KEY}: {value!r}"]
        if (value == KB_PARALLEL_CORPUS_INCLUDED) != has_corpus:
            return [
                f"{KB_PARALLEL_CORPUS_METADATA_KEY}={value!r} disagrees with "
                "the table set"
            ]
    return []


def _schema_constraint_errors(conn: sqlite3.Connection) -> list[str]:
    errors: list[str] = []
    alias_ddl_row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'kb_aliases'"
    ).fetchone()
    alias_ddl = str(alias_ddl_row["sql"]) if alias_ddl_row and alias_ddl_row["sql"] else ""
    if not _LOCK_ELIGIBLE_CHECK_RE.search(alias_ddl):
        errors.append("kb_aliases is missing CHECK(lock_eligible = 0) constraint")

    bad_lock_row = conn.execute(
        "SELECT COUNT(*) AS count FROM kb_aliases WHERE lock_eligible != 0"
    ).fetchone()
    bad_lock_count = int(bad_lock_row["count"]) if bad_lock_row is not None else 0
    if bad_lock_count != 0:
        errors.append(f"kb_aliases contains {bad_lock_count} row(s) with lock_eligible != 0")

    fts_ddl_row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'kb_fts_trigram'"
    ).fetchone()
    fts_ddl = str(fts_ddl_row["sql"]) if fts_ddl_row and fts_ddl_row["sql"] else ""
    if "fts5" not in fts_ddl.casefold() or "trigram" not in fts_ddl.casefold():
        errors.append("kb_fts_trigram is not an FTS5 trigram virtual table")

    return errors


def _foreign_key_errors(conn: sqlite3.Connection) -> list[str]:
    violations = conn.execute("PRAGMA foreign_key_check").fetchall()
    if violations:
        return [f"foreign key check failed with {len(violations)} violation(s)"]
    return []


def _structured_table_errors(
    conn: sqlite3.Connection, metadata: dict[str, str]
) -> list[str]:
    """Validate the optional archive/mined tables when an artifact carries them.

    A v5 artifact has none of them and stays a legal (if stale) artifact; a
    partial set is a corrupt build. When present, the invariants the reader
    relies on (bounded priors, CV hard-shield rows at zero, boolean sense
    flags, JSON L3 relations) must hold.
    """
    tables = {
        str(row["name"])
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
    }
    if metadata.get("kb_feature_fingerprint") == compute_kb_feature_fingerprint() and not (
        EXPECTED_KB_ATOMIC_TABLES <= tables
    ):
        return ["current knowledge database is missing atomic fact tables"]
    present = EXPECTED_KB_STRUCTURED_TABLES & tables
    if not present:
        if metadata.get("kb_builder_version") == KB_BUILDER_VERSION:
            return [
                "kb_builder_version is current but the structured tables are missing"
            ]
        return []
    if present != EXPECTED_KB_STRUCTURED_TABLES:
        return [
            "incomplete structured table set: "
            f"{sorted(EXPECTED_KB_STRUCTURED_TABLES - present)} missing"
        ]
    errors: list[str] = []
    bad_prior = conn.execute(
        "SELECT COUNT(*) AS count FROM kb_surface_prior "
        "WHERE script NOT IN ('Hans', 'Hant', 'Latn') "
        "OR prior < 0.0 OR prior > 1.0 "
        "OR linked_count < 0 OR total_count < 0 OR linked_count > total_count "
        "OR (field_family = 'cv_name' AND prior != 0.0)"
    ).fetchone()
    if bad_prior is not None and int(bad_prior["count"]):
        errors.append(
            f"kb_surface_prior has {int(bad_prior['count'])} invalid row(s) "
            "(script, prior bounds, counts or a nonzero cv_name prior)"
        )
    bad_sense = conn.execute(
        "SELECT COUNT(*) AS count FROM kb_senses "
        "WHERE occurrence_count <= 0 "
        "OR is_multi_translation NOT IN (0, 1) "
        "OR is_multi_role NOT IN (0, 1)"
    ).fetchone()
    if bad_sense is not None and int(bad_sense["count"]):
        errors.append(f"kb_senses has {int(bad_sense['count'])} invalid row(s)")
    bad_phrase = conn.execute(
        "SELECT COUNT(*) AS count FROM kb_phrases "
        "WHERE support <= 0 OR dice < 0.0 OR dice > 1.0"
    ).fetchone()
    if bad_phrase is not None and int(bad_phrase["count"]):
        errors.append(f"kb_phrases has {int(bad_phrase['count'])} invalid row(s)")
    bad_dossier = 0
    first_bad = ""
    for row in conn.execute("SELECT card_id, relations_json FROM kb_dossiers"):
        try:
            relations = json.loads(str(row["relations_json"]))
        except json.JSONDecodeError:
            relations = None
        if not str(row["card_id"]) or not isinstance(relations, list):
            bad_dossier += 1
            if not first_bad:
                first_bad = str(row["card_id"])
    if bad_dossier:
        errors.append(
            f"kb_dossiers has {bad_dossier} row(s) with an empty card_id or "
            f"invalid relations JSON (first {first_bad!r})"
        )
    return errors


def _is_legacy_builder_metadata(metadata: dict[str, str]) -> bool:
    """Return True when ``kb_metadata`` predates builder version/fingerprint tracking."""
    return (
        "kb_builder_version" not in metadata
        and "kb_feature_fingerprint" not in metadata
    )


def _metadata_errors(
    metadata: dict[str, str],
    *,
    expected_terms_db_revision: str | None,
    expected_source_commit: str | None = None,
    raw_source_commit: object | None = None,
    allow_legacy_builder: bool = False,
) -> list[str]:
    errors: list[str] = []
    for key in REQUIRED_METADATA_KEYS:
        if not metadata.get(key):
            errors.append(f"kb_metadata {key} is missing or empty")
    if metadata.get("kb_schema_version") != KB_SCHEMA_VERSION:
        errors.append(
            f"kb_schema_version mismatch: expected {KB_SCHEMA_VERSION!r}, "
            f"got {metadata.get('kb_schema_version')!r}"
        )
    if not (allow_legacy_builder and _is_legacy_builder_metadata(metadata)):
        actual_builder_version = metadata.get("kb_builder_version")
        if not actual_builder_version:
            errors.append("kb_metadata kb_builder_version is missing or empty")
        elif actual_builder_version != KB_BUILDER_VERSION:
            errors.append(
                f"kb_builder_version mismatch: expected {KB_BUILDER_VERSION!r}, "
                f"got {actual_builder_version!r}"
            )
        expected_fingerprint = compute_kb_feature_fingerprint()
        actual_fingerprint = metadata.get("kb_feature_fingerprint")
        if not actual_fingerprint:
            errors.append("kb_metadata kb_feature_fingerprint is missing or empty")
        elif actual_fingerprint != expected_fingerprint:
            errors.append(
                "kb_feature_fingerprint mismatch: "
                f"expected {expected_fingerprint[:12]}, "
                f"got {actual_fingerprint[:12]}"
            )
    if (
        expected_terms_db_revision is not None
        and metadata.get("terms_db_revision") != expected_terms_db_revision
    ):
        errors.append(
            "terms_db_revision mismatch: "
            f"expected {expected_terms_db_revision!r}, "
            f"got {metadata.get('terms_db_revision')!r}"
        )
    if expected_source_commit is not None:
        source_value: object = (
            raw_source_commit
            if raw_source_commit is not None
            else metadata.get("source_commit")
        )
        if source_value is not None and source_value != "":
            try:
                actual_source_commit = validate_source_commit(
                    source_value, label="kb_metadata"
                )
            except KnowledgeBuildError as exc:
                errors.append(str(exc))
            else:
                if actual_source_commit != expected_source_commit:
                    errors.append(
                        "source_commit mismatch: "
                        f"terms.db={expected_source_commit[:12]}, "
                        f"knowledge.db={actual_source_commit[:12]}"
                    )
    return errors


def _expected_index_entries(
    conn: sqlite3.Connection,
    *,
    terms_surfaces: frozenset[str] | None = None,
) -> tuple[
    set[tuple[str, str, str]],
    set[tuple[str, str, str]],
    set[tuple[str, str]],
]:
    """Derive base/stem ``kb_short_ngrams`` and expected ``kb_fts_trigram`` keys."""
    base_short: set[tuple[str, str, str]] = set()
    expected_fts: set[tuple[str, str]] = set()
    kb_existing: set[str] = set()
    entity_triples: list[tuple[str, str, str]] = []

    def register(entity_id: str, surface: str) -> None:
        norm = normalize_text(surface)
        if not norm:
            return
        if 1 <= len(norm) <= 2:
            base_short.add((norm, entity_id, surface))
        if len(norm) >= 3 or len(surface.strip()) >= 3:
            expected_fts.add((entity_id, surface))

    exact_only: set[str] = set()
    for row in conn.execute("SELECT entity_id, entity_type, zh, en FROM kb_entities"):
        eid = str(row["entity_id"])
        if str(row["entity_type"]) in ("exploration_tool", "mentioned_npc"):
            # Tools reuse only the canonical exact index: no short-ngram or
            # FTS rows, no stem triples, and their surfaces never block a stem.
            continue
        zh = str(row["zh"])
        en = str(row["en"])
        entity_triples.append((eid, str(row["entity_type"]), zh))
        for val in (zh, en):
            if norm := normalize_text(val):
                kb_existing.add(norm)
        if row["entity_type"] in COMBAT_CONTEXT_TYPES:
            exact_only.add(eid)
            continue
        register(eid, zh)
        register(eid, en)
    for row in conn.execute(
        "SELECT entity_id, alias_surface, alias_kind, trust_tier FROM kb_aliases"
    ):
        surf = str(row["alias_surface"])
        if norm := normalize_text(surf):
            kb_existing.add(norm)
        if row["entity_id"] in exact_only:
            continue
        if str(row["trust_tier"]) != "community_curated" and not str(
            row["alias_kind"]
        ).endswith("_ctx"):
            register(str(row["entity_id"]), surf)

    stem_short = {
        (ng, eid, surf)
        for ng, _len, eid, surf, _lang in derive_cjk_leading_stem_ngrams(
            entity_triples,
            existing_surfaces=kb_existing | (terms_surfaces or frozenset()),
        )
    }
    return base_short, stem_short, expected_fts


def _index_queryability_errors(
    conn: sqlite3.Connection,
    *,
    terms_surfaces: frozenset[str] | None = None,
    require_leading_stems: bool = True,
) -> list[str]:
    errors: list[str] = []
    bad_tier_rows = conn.execute(
        "SELECT DISTINCT trust_tier FROM kb_entities"
    ).fetchall()
    for row in bad_tier_rows:
        if str(row["trust_tier"]) not in TRUST_TIERS:
            errors.append(f"invalid trust_tier in kb_entities: {row['trust_tier']!r}")

    bad_ngram_rows: list[tuple[str, int]] = []
    actual_short: set[tuple[str, str, str]] = set()
    for row in conn.execute(
        "SELECT ngram, ngram_len, entity_id, surface FROM kb_short_ngrams"
    ):
        ngram = str(row["ngram"])
        ngram_len = int(row["ngram_len"])
        if ngram_len not in (1, 2) or ngram_len != len(ngram):
            bad_ngram_rows.append((ngram, ngram_len))
        actual_short.add((ngram, str(row["entity_id"]), str(row["surface"])))
    if bad_ngram_rows:
        sample_ngram, sample_len = bad_ngram_rows[0]
        errors.append(
            f"kb_short_ngrams has {len(bad_ngram_rows)} row(s) with invalid "
            f"ngram_len (first {sample_ngram!r} has ngram_len={sample_len}, "
            f"expected {len(sample_ngram)})"
        )

    base_short, stem_short, expected_fts = _expected_index_entries(
        conn, terms_surfaces=terms_surfaces
    )
    if terms_surfaces is not None and require_leading_stems:
        required_short = base_short | stem_short
    else:
        required_short = base_short
    allowed_short = base_short | stem_short
    actual_fts: set[tuple[str, str]] = set()
    fts_probe_candidates: list[tuple[str, str]] = []
    for row in conn.execute(
        "SELECT entity_id, surface, zh, en, context_gloss FROM kb_fts_trigram"
    ):
        eid = str(row["entity_id"])
        surface = str(row["surface"])
        actual_fts.add((eid, surface))
        # SQLite FTS5 trigram indexes raw codepoint trigrams without NFKC
        # expansion, so only stored fields with >= 3 raw codepoints are
        # directly queryable as trigram probes (e.g. single-codepoint "Ⅲ"
        # expands to "iii" under NFKC but produces no raw FTS5 trigram).
        for field_value in (surface, str(row["zh"]), str(row["en"]), str(row["context_gloss"])):
            cleaned_field = field_value.strip()
            if len(cleaned_field) >= 3:
                fts_probe_candidates.append((eid, cleaned_field))
                break

    missing_short = required_short - actual_short
    extra_short = actual_short - allowed_short
    if missing_short:
        errors.append(
            f"kb_short_ngrams missing {len(missing_short)} expected entry(ies) "
            "derived from kb_entities/kb_aliases"
        )
    if extra_short:
        errors.append(
            f"kb_short_ngrams has {len(extra_short)} stale/unexpected entry(ies)"
        )

    missing_fts = expected_fts - actual_fts
    extra_fts = actual_fts - expected_fts
    if missing_fts:
        errors.append(
            f"kb_fts_trigram missing {len(missing_fts)} expected entry(ies) "
            "derived from kb_entities/kb_aliases"
        )
    if extra_fts:
        errors.append(
            f"kb_fts_trigram has {len(extra_fts)} stale/unexpected entry(ies)"
        )

    if expected_fts and not missing_fts:
        if fts_probe_candidates:
            probe_eid, probe_text = min(fts_probe_candidates)
            probe = probe_text[:3].replace('"', '""')
            try:
                hits = {
                    str(row["entity_id"])
                    for row in conn.execute(
                        "SELECT entity_id FROM kb_fts_trigram "
                        "WHERE kb_fts_trigram MATCH ?",
                        (f'"{probe}"',),
                    )
                }
            except sqlite3.Error as exc:
                errors.append(f"kb_fts_trigram query failed: {exc}")
            else:
                if probe_eid not in hits:
                    errors.append(
                        f"kb_fts_trigram did not recall {probe_eid!r} for indexed probe {probe!r}"
                    )
        else:
            try:
                conn.execute(
                    "SELECT entity_id FROM kb_fts_trigram "
                    "WHERE kb_fts_trigram MATCH '\"abc\"' LIMIT 1"
                ).fetchall()
            except sqlite3.Error as exc:
                errors.append(f"kb_fts_trigram query failed: {exc}")

    if required_short and not missing_short and not bad_ngram_rows:
        probe_ngram, probe_eid, _probe_surface = min(required_short)
        try:
            hits = {
                str(row["entity_id"])
                for row in conn.execute(
                    "SELECT entity_id FROM kb_short_ngrams "
                    "WHERE ngram = ? AND ngram_len = ?",
                    (probe_ngram, len(probe_ngram)),
                )
            }
        except sqlite3.Error as exc:
            errors.append(f"kb_short_ngrams query failed: {exc}")
        else:
            if probe_eid not in hits:
                errors.append(
                    f"kb_short_ngrams did not recall {probe_eid!r} for ngram {probe_ngram!r}"
                )

    return errors


def _exploration_tool_errors(
    conn: sqlite3.Connection,
    *,
    terms_bilingual_surfaces: frozenset[str] | None = None,
) -> list[str]:
    """Check exploration-tool provenance and conflicts with existing evidence.

    Tools are a late supplement over surfaces already occupied by original
    entities, aliases, derived stems, and (when supplied) the terms.db
    Chinese surfaces. The id must be the canonical numeric tool id and be
    reconstructable from it, the source must be the bilingual MultiText file
    the same-key pair came from, the build profile must be the real Arikatsu
    source, tool pairs must not repeat or mismatch bidirectionally, and no
    tool surface may occupy a surface existing evidence already owns.
    """
    errors: list[str] = []
    rows = conn.execute(
        "SELECT entity_id, source_file, source_id, zh, en FROM kb_entities "
        "WHERE entity_type = 'exploration_tool' ORDER BY entity_id"
    ).fetchall()
    if not rows:
        return errors
    profile_row = conn.execute(
        "SELECT value FROM kb_metadata WHERE key = 'source_profile'"
    ).fetchone()
    if profile_row is None or str(profile_row["value"]) != "arikatsu":
        errors.append("exploration_tool rows require source_profile 'arikatsu'")

    occupied: set[str] = set(terms_bilingual_surfaces or frozenset())
    for row in conn.execute(
        "SELECT zh, en FROM kb_entities WHERE entity_type != 'exploration_tool'"
    ):
        for value in (row["zh"], row["en"]):
            if norm := normalize_text(str(value)):
                occupied.add(norm)
    for row in conn.execute("SELECT alias_norm FROM kb_aliases"):
        if norm := normalize_text(str(row["alias_norm"])):
            occupied.add(norm)
    for row in conn.execute("SELECT ngram FROM kb_short_ngrams"):
        if norm := normalize_text(str(row["ngram"])):
            occupied.add(norm)

    pairs: dict[tuple[str, str], str] = {}
    zh_to_en: dict[str, set[str]] = {}
    en_to_zh: dict[str, set[str]] = {}
    for row in rows:
        entity_id = str(row["entity_id"])
        source_id = str(row["source_id"])
        if (
            entity_id != f"exploration_tool:{source_id}"
            or not source_id.isdigit()
            or str(int(source_id)) != source_id
        ):
            errors.append(
                f"exploration_tool {entity_id!r} source_id is not its canonical numeric id"
            )
        if str(row["source_file"]) != ARIKATSU_MULTITEXT_SOURCE_FILE:
            errors.append(
                f"exploration_tool {entity_id!r} source_file is not "
                f"{ARIKATSU_MULTITEXT_SOURCE_FILE!r}"
            )
        pair = (normalize_text(str(row["zh"])), normalize_text(str(row["en"])))
        if pair in pairs:
            errors.append(
                f"exploration_tool pair {pair!r} repeats on {pairs[pair]!r} "
                f"and {entity_id!r}"
            )
        else:
            pairs[pair] = entity_id
        zh_to_en.setdefault(pair[0], set()).add(pair[1])
        en_to_zh.setdefault(pair[1], set()).add(pair[0])
        if pair[0] in occupied or pair[1] in occupied:
            errors.append(
                f"exploration_tool {entity_id!r} occupies a surface existing evidence owns"
            )
    for (zh_norm, en_norm), entity_id in sorted(pairs.items()):
        if len(zh_to_en[zh_norm]) > 1 or len(en_to_zh[en_norm]) > 1:
            errors.append(
                f"exploration_tool {entity_id!r} pair mismatches another tool pair"
            )
    return errors


def check_terms_source_commit(
    terms_db_path: str | Path,
    *,
    profile_name: str | None = None,
) -> tuple[str, str]:
    """Check that ``terms.db`` ``source_commit`` matches the active profile's pin."""
    try:
        profile = get_source_profile(profile_name)
    except ValueError as exc:
        raise VerificationError(str(exc)) from exc
    try:
        terms_commit = read_terms_db_source_commit(terms_db_path)
        pinned_commit = validate_source_commit(
            profile.pinned_commit, label=f"source profile {profile.name}"
        )
    except KnowledgeBuildError as exc:
        raise VerificationError(str(exc)) from exc
    if terms_commit != pinned_commit:
        raise SourceCommitMismatchError(
            "terms.db source_commit mismatch: "
            f"terms.db={terms_commit[:12]}, "
            f"pinned={pinned_commit[:12]} (profile={profile.name})"
        )
    return profile.name, terms_commit


def verify_knowledge_database(
    path: str | Path,
    *,
    terms_db_path: str | Path | None = None,
    expected_terms_db_revision: str | None = None,
    expected_source_commit: str | None = None,
    allow_legacy_builder: bool = False,
) -> tuple[dict[str, int], dict[str, str]]:
    """Verify structure, constraints, FKs, revision/source binding and lexical indexes."""
    resolved_expected = expected_terms_db_revision
    resolved_source_commit: str | None = None
    terms_surfaces: frozenset[str] | None = None
    terms_bilingual_surfaces: frozenset[str] | None = None
    if expected_source_commit is not None:
        try:
            resolved_source_commit = validate_source_commit(
                expected_source_commit, label="expected_source_commit"
            )
        except KnowledgeBuildError as exc:
            raise VerificationError(str(exc)) from exc
    if terms_db_path is not None:
        try:
            computed = compute_terms_db_revision(terms_db_path)
        except KnowledgeBaseError as exc:
            raise VerificationError(str(exc)) from exc
        if resolved_expected is not None and resolved_expected != computed:
            raise VerificationError(
                "expected_terms_db_revision disagrees with computed terms.db revision"
            )
        resolved_expected = computed
        try:
            terms_source_commit = read_terms_db_source_commit(terms_db_path)
            terms_surfaces, terms_bilingual_surfaces = (
                read_terms_db_surfaces_bilingual(terms_db_path)
            )
        except KnowledgeBuildError as exc:
            raise VerificationError(str(exc)) from exc
        if (
            resolved_source_commit is not None
            and resolved_source_commit != terms_source_commit
        ):
            raise VerificationError(
                "expected_source_commit disagrees with terms.db source_commit: "
                f"expected={resolved_source_commit[:12]}, "
                f"terms.db={terms_source_commit[:12]}"
            )
        resolved_source_commit = terms_source_commit

    try:
        conn = connect_knowledge_db_read_only(path)
    except KnowledgeBaseError as exc:
        raise VerificationError(str(exc)) from exc

    errors: list[str] = []
    with closing(conn):
        try:
            integrity = [str(row[0]) for row in conn.execute("PRAGMA integrity_check")]
        except sqlite3.Error as exc:
            raise VerificationError(f"integrity check failed to run: {exc}") from exc
        if integrity != ["ok"]:
            errors.append(f"integrity check failed: {integrity!r}")

        errors.extend(_table_set_errors(conn))
        if errors:
            raise VerificationError("; ".join(errors))

        errors.extend(_schema_constraint_errors(conn))
        errors.extend(_foreign_key_errors(conn))

        raw_metadata: dict[str, object] = {
            str(row["key"]): row["value"]
            for row in conn.execute("SELECT key, value FROM kb_metadata ORDER BY key")
        }
        metadata = {
            key: value if isinstance(value, str) else str(value)
            for key, value in raw_metadata.items()
        }
        errors.extend(
            _metadata_errors(
                metadata,
                expected_terms_db_revision=resolved_expected,
                expected_source_commit=resolved_source_commit,
                raw_source_commit=raw_metadata.get("source_commit"),
                allow_legacy_builder=allow_legacy_builder,
            )
        )
        errors.extend(_structured_table_errors(conn, metadata))

        counts = {
            str(row["entity_type"]): int(row["count"])
            for row in conn.execute(
                "SELECT entity_type, COUNT(*) AS count FROM kb_entities "
                "GROUP BY entity_type ORDER BY entity_type"
            )
        }
        if not counts:
            errors.append("kb_entities is empty")

        is_legacy_builder = allow_legacy_builder and _is_legacy_builder_metadata(
            metadata
        )
        errors.extend(
            _index_queryability_errors(
                conn,
                terms_surfaces=terms_surfaces,
                require_leading_stems=not is_legacy_builder,
            )
        )
        if not is_legacy_builder:
            errors.extend(
                _exploration_tool_errors(conn, terms_bilingual_surfaces=terms_bilingual_surfaces)
            )

    if errors:
        raise VerificationError("; ".join(errors))

    try:
        with KnowledgeBaseReader(
            path, expected_terms_db_revision=metadata["terms_db_revision"]
        ):
            pass
    except KnowledgeBaseError as exc:
        raise VerificationError(f"reader validation failed: {exc}") from exc

    return counts, metadata


def smoke_parallel(path: str) -> None:
    """Check the corpus reads in a fresh Linux API container."""
    from time import perf_counter_ns

    from wuwaterm.knowledge_inspect import _lookup_examples
    from wuwaterm.knowledge_probes import quote_fts5_phrase
    from wuwaterm.knowledge_runtime import _file_sha256_and_stat

    start = perf_counter_ns()
    if _file_sha256_and_stat(Path(path)) is None:
        raise VerificationError("KB changed during hashing")
    sha256_ms = (perf_counter_ns() - start) / 1e6
    with closing(connect_knowledge_db_read_only(path)) as conn:
        # External-content FTS scans read parallel_text. Only the writable
        # builder can run FTS5 integrity-check with rank=1. Probe MATCH below.
        pairs, valid = conn.execute(
            """SELECT count(*), count(*) FILTER (
                   WHERE trim(text_key) <> '' AND trim(zh) <> '' AND trim(en) <> ''
               ) FROM parallel_text"""
        ).fetchone()
        if not pairs or pairs != valid:
            raise VerificationError("invalid parallel pairs")

        for source, pattern in (("zh", "*[一-鿿]*"), ("en", "*[A-Za-z]*")):
            row = conn.execute(
                f"SELECT id, {source} FROM parallel_text "
                f"WHERE length({source}) BETWEEN 8 AND 96 AND {source} GLOB ? "
                "ORDER BY id LIMIT 1",
                (pattern,),
            ).fetchone()
            if row is None or not conn.execute(
                "SELECT 1 FROM parallel_fts WHERE rowid = ? AND parallel_fts MATCH ?",
                (row["id"], f"{source} : " + quote_fts5_phrase(row[source])),
            ).fetchone():
                raise VerificationError("parallel FTS probe failed")

        speakers, neighbors, branches, unsafe = conn.execute(
            """SELECT count(speaker_id), count(previous_id),
                      count(*) FILTER (WHERE option_pos IS NOT NULL
                          AND prompt_id IS NOT NULL AND jump_id IS NOT NULL),
                      count(*) FILTER (WHERE option_pos IS NOT NULL AND (
                          previous_id IS NOT NULL OR following_id IS NOT NULL
                          OR who_id IS NOT NULL OR speaker_id IS NOT NULL))
               FROM dialogue_occurrence"""
        ).fetchone()
        if not (speakers and neighbors and branches) or unsafe:
            raise VerificationError("invalid dialogue links")

        # Knowledge inspection is what reads the corpus at run time: one line
        # with a unique source must come back with its dialogue context.
        line = conn.execute(
            """SELECT t.text_key, t.zh FROM dialogue_occurrence d
               JOIN parallel_text t ON t.id = d.text_id
               WHERE d.previous_id IS NOT NULL AND length(t.zh) BETWEEN 8 AND 96
                 AND t.zh GLOB '*[一-鿿]*'
                 AND NOT EXISTS (SELECT 1 FROM parallel_text other
                                 WHERE other.zh = t.zh AND other.id <> t.id)
               ORDER BY t.id LIMIT 1"""
        ).fetchone()
        if line is None:
            raise VerificationError("no dialogue line to look up")
        found = _lookup_examples(
            conn, surfaces=[line["zh"]], entity_ids=(), has_fts=True,
            has_dialogue=True, context_excerpt=None, limit=1,
        )
        if not found or found[0].text_key != line["text_key"] or found[0].dialogue is None:
            raise VerificationError("example lookup mismatch")

        # dbstat aggregate mode reports allocated bytes per B-tree, including overflow.
        objects = (
            "dialogue_occurrence", "dialogue_by_text",
            "parallel_text", "idx_parallel_text_zh", "idx_parallel_text_en",
            "parallel_fts_data", "parallel_fts_idx", "parallel_fts_docsize", "parallel_fts_config",
        )
        sizes: dict[str, int] = {}
        if conn.execute("SELECT 1 FROM pragma_module_list WHERE name='dbstat'").fetchone():
            sizes = dict(conn.execute(
                "SELECT name, pgsize FROM dbstat WHERE aggregate = 1 "
                f"AND name IN ({','.join('?' for _ in objects)})", objects,
            ))
    print(
        f"pairs={pairs} kb_bytes={Path(path).stat().st_size} sha256_ms={sha256_ms:.3f}",
        f"speakers={speakers} neighbors={neighbors} branches={branches}",
        *(f"{name}_bytes={sizes.get(name, 'NA')}" for name in objects),
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "db",
        nargs="?",
        default=None,
        help="path to companion knowledge.db",
    )
    parser.add_argument(
        "--terms-db",
        default=None,
        help="path to companion terms.db whose revision and source_commit must match kb_metadata",
    )
    parser.add_argument(
        "--expected-terms-db-revision",
        default=None,
        help="expected SHA-256 terms_db_revision value",
    )
    parser.add_argument(
        "--require-source-commit",
        action="store_true",
        default=False,
        help="explicitly require source_commit parity verification alongside --terms-db",
    )
    parser.add_argument(
        "--allow-legacy-builder",
        action="store_true",
        default=False,
        help="allow offline verification of legacy pre-v2 knowledge.db artifacts lacking builder version/fingerprint metadata",
    )
    parser.add_argument(
        "--check-terms-source",
        metavar="TERMS_DB",
        default=None,
        help="verify that TERMS_DB source_commit equals this checkout's pinned source commit (mutually exclusive with db)",
    )
    parser.add_argument(
        "--profile",
        choices=source_profile_choices(),
        default=None,
        help="source profile for --check-terms-source (defaults to WUWATERM_SOURCE_PROFILE or arikatsu)",
    )
    args = parser.parse_args(argv)

    if args.check_terms_source is not None:
        if args.db is not None:
            parser.error(
                "--check-terms-source cannot be combined with a knowledge.db path"
            )
        if (
            args.terms_db is not None
            or args.expected_terms_db_revision is not None
            or args.require_source_commit
            or args.allow_legacy_builder
        ):
            parser.error(
                "--check-terms-source cannot be combined with --terms-db, --expected-terms-db-revision, --require-source-commit, or --allow-legacy-builder"
            )
        try:
            profile_name, terms_commit = check_terms_source_commit(
                args.check_terms_source,
                profile_name=args.profile,
            )
        except SourceCommitMismatchError as exc:
            print(f"terms source check failed: {exc}", file=sys.stderr)
            return SOURCE_COMMIT_MISMATCH_EXIT_CODE
        except (VerificationError, sqlite3.Error) as exc:
            print(f"terms source check failed: {exc}", file=sys.stderr)
            return 1
        print(f"source_profile\t{profile_name}")
        print(f"source_commit\t{terms_commit}")
        return 0

    if args.db is None:
        parser.error("either a knowledge.db path or --check-terms-source is required")
    if args.profile is not None:
        parser.error("--profile can only be used with --check-terms-source")
    if args.require_source_commit and args.terms_db is None:
        parser.error("--require-source-commit requires --terms-db")

    try:
        counts, metadata = verify_knowledge_database(
            args.db,
            terms_db_path=args.terms_db,
            expected_terms_db_revision=args.expected_terms_db_revision,
            allow_legacy_builder=args.allow_legacy_builder,
        )
    except (VerificationError, sqlite3.Error) as exc:
        print(f"knowledge database verification failed: {exc}", file=sys.stderr)
        return 1

    for entity_type in sorted(counts):
        print(f"{entity_type}\t{counts[entity_type]}")
    for key in REQUIRED_METADATA_KEYS:
        print(f"{key}\t{metadata[key]}")
    for key in ("kb_builder_version", "kb_feature_fingerprint"):
        if key in metadata:
            print(f"{key}\t{metadata[key]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
