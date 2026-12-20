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
from wuwaterm.domain_knowledge import TRUST_TIERS  # noqa: E402
from wuwaterm.knowledge_builder import (  # noqa: E402
    KnowledgeBuildError,
    derive_cjk_leading_stem_ngrams,
    read_terms_db_source_commit,
    read_terms_db_surfaces_bilingual,
    validate_source_commit,
)
from wuwaterm.knowledge_db import (  # noqa: E402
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
from wuwaterm.normalize import normalize_text, strip_markup  # noqa: E402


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

    for row in conn.execute("SELECT entity_id, entity_type, zh, en FROM kb_entities"):
        eid = str(row["entity_id"])
        if str(row["entity_type"]) == "exploration_tool":
            # Tools reuse only the canonical exact index: no short-ngram or
            # FTS rows, no stem triples, and their surfaces never block a stem.
            continue
        zh = str(row["zh"])
        en = str(row["en"])
        entity_triples.append((eid, str(row["entity_type"]), zh))
        for val in (zh, en):
            if norm := normalize_text(val):
                kb_existing.add(norm)
        register(eid, zh)
        register(eid, en)
    for row in conn.execute(
        "SELECT entity_id, alias_surface, alias_kind, trust_tier FROM kb_aliases"
    ):
        surf = str(row["alias_surface"])
        if norm := normalize_text(surf):
            kb_existing.add(norm)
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


def _skill_metrics(conn: sqlite3.Connection, path: str) -> list[str]:
    """Sample official names before retrieval. Inspect only initial wire messages."""
    import json

    from wuwaterm.application import build_translator
    from wuwaterm.llm_transport import LlmRuntimeConfig
    from wuwaterm.parallel_example import ParallelExample
    from wuwaterm.segmentation import SEGMENT_LIMIT
    from wuwaterm.sentence import SentenceTranslator

    # A term edge belongs to one context, not every passage for its skill.
    # Keep both kinds when either could legitimately win.
    samples: dict[tuple[str, ...], set[tuple[str, ...]]] = {}
    origins: dict[tuple[bool, str], set[tuple[str, str | None]]] = {}
    sentences: dict[tuple[bool, str], set[tuple[str, ...]]] = {}
    whole: set[tuple[bool, str]] = set()
    official: set[tuple[str, ...]] = set()
    for (
        skill_zh, skill_en, role_zh, role_en, term_zh, term_en, kind, key, zh, en,
        skill_id, owner_id, owner_tier,
    ) in conn.execute(
        """SELECT s.zh, s.en, r.zh, r.en, t.zh, t.en, c.context_kind,
                  c.text_key, p.zh, p.en, s.entity_id, r.entity_id, r.trust_tier
           FROM kb_contexts c
           JOIN kb_entities s ON s.entity_id=c.entity_id AND s.entity_type='skill'
           LEFT JOIN kb_relations o ON o.src_entity_id=s.entity_id AND o.relation_type='skill_of'
           LEFT JOIN kb_entities r ON r.entity_id=o.dst_entity_id AND r.entity_type='resonator'
           LEFT JOIN parallel_text p ON p.text_key=c.text_key
           LEFT JOIN kb_relations m ON m.src_entity_id=s.entity_id AND m.relation_type='mentions_term'
           LEFT JOIN kb_entities t ON t.entity_id=m.dst_entity_id AND t.entity_type='term'
                AND m.evidence_key=c.text_key || ':' || t.source_id
           WHERE c.context_kind IN ('skill_resume','skill_describe')
           ORDER BY s.entity_id, c.text_key, t.entity_id"""
    ):
        # Missing pairs still count in the denominator and cannot earn a hit.
        evidence = (skill_zh, skill_en, kind, key, strip_markup(zh or ""), strip_markup(en or ""))
        # Preserve distinct identities before grouping by bilingual names.
        for direction, visible in ((False, evidence[-2]), (True, evidence[-1])):
            if not visible:
                continue
            whole.add((direction, visible))
            origins.setdefault((direction, visible), set()).add((skill_id, owner_id))
            # Index every origin before eligibility checks. Even an unrenderable
            # paragraph or a missing owner can make a short sentence ambiguous.
            for part in re.split(r"(?<=[。！？!?])|(?<=\.)\s+|[\r\n]+", visible):
                line = part.strip()
                if line == visible or not line.endswith((".", "!", "?", "。", "！", "？")):
                    continue
                origins.setdefault((direction, line), set()).add((skill_id, owner_id))
                if owner_id:
                    sentences.setdefault((direction, line), set()).add((role_zh, role_en, *evidence))
        if not owner_id:
            continue
        if owner_tier == "official_authoritative":
            official.add((role_zh, role_en, *evidence))
        samples.setdefault(("skill", role_zh, role_en, skill_zh, skill_en), set()).add(evidence)
        if term_zh and term_en:
            samples.setdefault(("term", role_zh, role_en, term_zh, term_en), set()).add(evidence)

    # Exercise the ambiguous lookup (playable character plus other rows
    # sharing its name). A negative with no rendered role would prove nothing.
    alternatives = [
        (zh, en) for zh, en in conn.execute(
            """SELECT zh, en FROM kb_entities WHERE entity_type='resonator'
               AND length(zh)>1 AND length(en)>1
               GROUP BY zh, en HAVING count(*)>1 AND max(trust_tier='official_authoritative')
               ORDER BY min(source_id) FILTER (WHERE trust_tier='official_authoritative'), zh, en"""
        )
    ]

    def request(
        translator: SentenceTranslator, query: str, reverse: bool,
        *, required_role: tuple[str, str] | None = None,
    ) -> ParallelExample | None:
        _, plan = translator.plan_translation(query, to_chinese=reverse)
        if plan is None:
            raise VerificationError("skill probe bypassed planning")
        spec = translator.build_request_spec(plan)
        if required_role and required_role not in {
            (ref.zh, ref.en) for ref in spec.rendered_prompt_references.items
        }:
            raise VerificationError("skill probe bypassed planning")
        system = "\n".join(m["content"] for m in spec.messages if m["role"] == "system")
        _, marker, payload = system.partition(plan.prompt_templates.parallel_text)
        rows = json.JSONDecoder().raw_decode(payload)[0] if marker else []
        if len(rows) > 2 or any(
            len(json.dumps(row, ensure_ascii=False, separators=(",", ":"))) > 900 for row in rows
        ):
            raise VerificationError("unexpected skill evidence")
        effects = [item for item in plan.parallel_examples if item.skill]
        shown = [row for row in rows if row["match_kind"] in ("skill_resume", "skill_describe")]
        if not shown and not effects:
            return None
        if len(shown) != 1 or len(effects) != 1:
            raise VerificationError("unexpected skill evidence")
        item, row = effects[0], shown[0]
        digits = re.findall(r"\d+", query)
        if (
            item.text_key in system or not item.skill or not item.skill_of
            or (*item.skill_of, *item.skill, item.match_kind, item.text_key, item.zh, item.en) not in official
            or row["match_kind"] != item.match_kind or row["source_fragment"] != item.source_fragment
            or row["skill"] != {"zh": item.skill[0], "en": item.skill[1]}
            or row["skill_of"] != {"zh": item.skill_of[0], "en": item.skill_of[1]}
            or (row["zh"], row["en"]) != (item.zh, item.en)
            or any(re.findall(r"\d+", row[lang]) != digits for lang in ("zh", "en"))
        ):
            raise VerificationError("skill provenance mismatch")
        return item

    def question(zh: str, en: str, az: str, ae: str, reverse: bool) -> str:
        return f"How does {en} use {ae}?" if reverse else f"{zh}怎么使用「{az}」？"

    def check_named(query: str, reverse: bool, role: tuple[str, str], skill: tuple[str, str]) -> None:
        item = request(on, query, reverse, required_role=role)
        if (
            not item or item.skill_of != role or item.skill != skill
            or item.source_fragment != skill[int(reverse)]
        ):
            raise VerificationError("skill provenance mismatch")

    terms = Path(path).with_name("terms.db")
    config = LlmRuntimeConfig("https://example.invalid/v1", "unused", "smoke")
    on = build_translator(terms, knowledge_db_path=path, parallel_examples_enabled=True, llm_config=config)
    off = build_translator(
        terms, service=on.service, knowledge_runtime=on.knowledge_runtime,
        parallel_examples_enabled=False, llm_config=config,
    )
    metrics = []
    checked_roles: set[tuple[str, bool]] = set()
    try:
        # Fixed 3.8 regressions, independently of the roster sampling stride.
        # Official base name from OccupationConfig, not an elemental variant.
        rover = ("漂泊者", "Rover")
        yangyang = ("秧秧", "Yangyang")
        domain = ("流风载域", "Zephyr Domain")
        for reverse in (False, True):
            check_named(question(*yangyang, *domain, reverse), reverse, yangyang, domain)
            if request(on, question(*rover, *domain, reverse), reverse, required_role=rover):
                raise VerificationError("unexpected skill evidence")
        check_named("达妮娅怎么使用「织梦的飨宴」？", False, ("达妮娅", "Denia"),
                    ("织梦的飨宴", "Dreamweaver's Banquet"))
        check_named("How does Yangyang: Xuanling use Feather's Edge?", True,
                    ("秧秧·玄翎", "Yangyang: Xuanling"), ("羽拭苍锋", "Feather's Edge"))

        # More than 128 distinct ordinary English words must not exhaust
        # owner discovery before the final sentence of one translation segment.
        inventory = (
            "apples pears peaches oranges apricots plums bananas berries lemons limes "
            "grapes cherries melons pineapples raisins figs dates coconuts mangoes kiwis "
            "carrots onions peppers potatoes tomatoes beans peas mushrooms cucumbers leeks "
            "radishes turnips cabbages pumpkins beets olives herbs sprouts lentils shallots "
            "almonds walnuts peanuts cashews chestnuts pistachios hazelnuts pecans seeds oats "
            "rice wheat barley flour bread rolls biscuits crackers noodles pasta cakes pies "
            "cookies waffles pancakes muffins bagels buns sandwiches croissants pastries "
            "milk butter cheese cream yogurt eggs honey jam sugar salt vinegar mustard "
            "cinnamon ginger garlic basil mint parsley thyme rosemary paprika oregano "
            "cereal soup salad pudding toast juice tea coffee cocoa lemonade soda "
            "plates cups glasses forks spoons knives bowls mugs trays jars bottles "
            "towels napkins bags baskets boxes cartons lids containers pots pans "
            "shelves drawers tables chairs benches cupboards windows curtains rugs cushions"
        )
        long_query = f"Please unpack these groceries and household supplies: {inventory}. " + question(
            *yangyang, *domain, True
        )
        if len(set(inventory.split())) <= 128 or len(long_query) > SEGMENT_LIMIT:
            raise VerificationError("skill probe bypassed planning")
        check_named(long_query, True, yangyang, domain)

        for group in ("skill", "term"):
            # Spread a fixed budget across the ordered roster before any retrieval.
            roster = [names for names in samples if names[0] == group]
            count = min(64, len(roster))
            probes = [roster[i * len(roster) // count] for i in range(count)]
            for lang, reverse in (("zh", False), ("en", True)):
                hits = 0
                for names in probes:
                    _, role_zh, role_en, az, ae = names
                    query = question(role_zh, role_en, az, ae, reverse)
                    role_only = f"How do I play {role_en}?" if reverse else f"{role_zh}怎么玩？"
                    if request(off, query, reverse):
                        raise VerificationError("unexpected skill evidence")
                    if (role_only, reverse) not in checked_roles:
                        if request(on, role_only, reverse):
                            raise VerificationError("unexpected skill evidence")
                        checked_roles.add((role_only, reverse))
                    item = request(on, query, reverse)
                    if not item:
                        continue
                    if (
                        not item.skill or item.skill_of != (role_zh, role_en)
                        or item.source_fragment != (ae if reverse else az)
                        or (*item.skill, item.match_kind, item.text_key, item.zh, item.en) not in samples[names]
                    ):
                        raise VerificationError("skill provenance mismatch")
                    if group == "skill":
                        other = next((pair for pair in alternatives if (
                            pair[0] != role_zh and pair[1] != role_en
                            and ("skill", *pair, az, ae) not in samples
                        )), None)
                        if not other or request(
                            on, question(*other, az, ae, reverse), reverse, required_role=other,
                        ):
                            raise VerificationError("unexpected skill evidence")
                    hits += 1
                if not hits:
                    raise VerificationError("missing skill evidence")
                metrics.append(f"{group}_{lang}_n={len(probes)} {group}_{lang}_hits={hits}")

        # Exclude names so neither skill nor owner + term lookup can pass
        # the description probe. Each distinct visible effect counts once.
        for lang, reverse in (("zh", False), ("en", True)):
            anchors = {
                row[int(reverse)].casefold() for row in conn.execute(
                    "SELECT zh, en FROM kb_entities WHERE entity_type IN ('skill', 'resonator')"
                ) if row[int(reverse)]
            }

            def eligible(source: str) -> bool:
                folded = source.casefold()
                return 8 <= len(source) <= 240 and not any(
                    name in folded and (
                        not reverse or re.search(r"(?<![a-z0-9])" + re.escape(name) + r"(?![a-z0-9])", folded)
                    ) for name in anchors
                )

            descriptions: dict[str, set[tuple[str, ...]]] = {}
            for names, effects in samples.items():
                if names[0] == "skill":
                    for effect in sorted(effects):
                        source = effect[-1 if reverse else -2]
                        if eligible(source):
                            descriptions.setdefault(source, set()).add((*names[1:3], *effect))
            # A standalone sentence must not double as a whole effect. Keep
            # numeric conflicts in the denominator, but never require a hit.
            parts = {
                line: rows for (direction, line), rows in sentences.items()
                if direction == reverse and (direction, line) not in whole and eligible(line)
            }
            for group, expected in (("description", descriptions), ("sentence", parts)):
                sources = list(expected)
                count = min(64, len(sources))
                selected = [sources[i * len(sources) // count] for i in range(count)]
                shared = [text for text in sources if len(origins[reverse, text]) > 1]
                if shared and not any(text in selected for text in shared):
                    selected.append(shared[0])
                hits = 0
                for source in selected:
                    if request(off, source, reverse):
                        raise VerificationError("unexpected skill evidence")
                    item = request(on, source, reverse)
                    if not item:
                        continue
                    if (
                        len(origins[reverse, source]) != 1
                        or not item.skill or not item.skill_of or item.source_fragment != source
                        or (*item.skill_of, *item.skill, item.match_kind, item.text_key,
                            item.zh, item.en) not in expected[source]
                    ):
                        raise VerificationError("skill provenance mismatch")
                    hits += 1
                if not hits:
                    raise VerificationError("missing skill evidence")
                metrics.append(f"{group}_{lang}_n={len(selected)} {group}_{lang}_hits={hits}")
    finally:
        on.close_knowledge_reader()
        on.service.close()
    return metrics


def smoke_parallel(path: str) -> None:
    """Run in a fresh Linux API container after the paired database checks."""
    import resource
    from time import perf_counter_ns

    from wuwaterm.corpus_retrieval import retrieve_parallel_examples
    from wuwaterm.knowledge_probes import quote_fts5_phrase
    from wuwaterm.knowledge_runtime import _file_sha256_and_stat
    from wuwaterm.parallel_example import ParallelExample, render_parallel_example
    from wuwaterm.segmentation import SEGMENT_LIMIT

    short = (
        ("今晚组队刷材料吗", False),
        ("Can we farm materials tonight?", True),
        ("这套装备适合谁用", False),
        ("Which build should I use today?", True),
    )
    start = perf_counter_ns()
    if _file_sha256_and_stat(Path(path)) is None:
        raise VerificationError("KB changed during hashing")
    sha256_ms = (perf_counter_ns() - start) / 1e6
    start = perf_counter_ns()
    with closing(connect_knowledge_db_read_only(path)) as conn:
        retrieve_parallel_examples(conn, short[0][0], to_chinese=False, limit=2)
        open_first_ms = (perf_counter_ns() - start) / 1e6
        probes = []
        for text, direction in short:
            if conn.execute(
                "SELECT 1 FROM parallel_fts WHERE parallel_fts MATCH ? LIMIT 1",
                (quote_fts5_phrase(text),),
            ).fetchone():
                continue
            probes.append((text, direction))
            retrieve_parallel_examples(conn, text, to_chinese=direction, limit=2)
        if len({direction for _, direction in probes}) != 2:
            raise VerificationError("missing short probes without full phrase hits")

        timings = []
        for i in range(100):
            text, direction = probes[i % len(probes)]
            start = perf_counter_ns()
            retrieve_parallel_examples(conn, text, to_chinese=direction, limit=2)
            timings.append((perf_counter_ns() - start) / 1e6)
        timings.sort()
        peak_kib = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss

        # External-content FTS scans read parallel_text. Only the writable
        # builder can run FTS5 integrity-check with rank=1. Probe MATCH below.
        pairs, valid = conn.execute(
            """SELECT count(*), count(*) FILTER (
                   WHERE trim(text_key) <> '' AND trim(zh) <> '' AND trim(en) <> ''
               ) FROM parallel_text"""
        ).fetchone()
        if not pairs or pairs != valid:
            raise VerificationError("invalid parallel pairs")

        long_metrics = []
        for source, pattern in (("zh", "*[一-鿿]*"), ("en", "*[A-Za-z]*")):
            # Pick an unambiguous source independently of the retrieval result.
            candidates = conn.execute(
                f"SELECT id, text_key, zh, en FROM parallel_text AS p "
                f"WHERE length(p.{source}) BETWEEN 8 AND 96 AND p.{source} GLOB ? "
                f"AND NOT EXISTS (SELECT 1 FROM parallel_text AS other "
                f"WHERE other.{source} = p.{source} AND other.id <> p.id) ORDER BY p.id",
                (pattern,),
            )
            # Assemble one near-limit segment from complete, individually known
            # clauses. Select before retrieval, so a missed probe fails the smoke.
            lines: list[str] = []
            origins = {}
            length = -1  # separators occur only between lines
            for row in candidates:
                expected = ParallelExample(row["text_key"], row["zh"], row["en"], "exact")
                line = row[source]
                if line != line.strip() or re.search(r"[。！？!?;；\n]|\.\s", line[:-1]):
                    continue
                if not render_parallel_example(expected):
                    continue
                lines.append(line)
                origins[expected.text_key] = (expected.zh, expected.en)
                length += len(line) + 1
                if length >= SEGMENT_LIMIT - 96:
                    break
            else:
                raise VerificationError("no renderable parallel probe")
            if not conn.execute(
                "SELECT 1 FROM parallel_fts WHERE rowid = ? AND parallel_fts MATCH ?",
                (row["id"], f"{source} : " + quote_fts5_phrase(row[source])),
            ).fetchone():
                raise VerificationError("parallel FTS probe failed")
            hits = retrieve_parallel_examples(
                conn, row[source], to_chinese=source == "en", limit=2
            )
            if expected not in hits:
                raise VerificationError("parallel retrieval provenance mismatch")

            segment = "\n".join(lines)
            if conn.execute(
                "SELECT 1 FROM parallel_fts WHERE parallel_fts MATCH ? LIMIT 1",
                (quote_fts5_phrase(segment),),
            ).fetchone():
                raise VerificationError("long probe has a full phrase hit")
            start = perf_counter_ns()
            local_hits = retrieve_parallel_examples(
                conn, segment, to_chinese=source == "en", limit=2
            )
            elapsed_ms = (perf_counter_ns() - start) / 1e6
            if not any(
                hit.match_kind in ("near", "related") and hit.source_fragment
                and hit.source_fragment in (hit.en if source == "en" else hit.zh)
                and origins.get(hit.text_key) == (hit.zh, hit.en)
                for hit in local_hits
            ):
                raise VerificationError("long probe missing local evidence")
            long_metrics.append(f"long_{source}_chars={len(segment)} long_{source}_ms={elapsed_ms:.3f}")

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

        # Require a real change at the production cutoff. An unrelated row,
        # a duplicate translation or an empty relation cannot satisfy this.
        probes_changed = 0
        for line, target, previous in conn.execute(
            """SELECT t.zh, t.en, p.zh FROM dialogue_occurrence d
               JOIN parallel_text t ON t.id = d.text_id
               JOIN parallel_text p ON p.id = d.previous_id
               WHERE length(t.zh) >= 5 AND length(p.zh) >= 5
                 AND EXISTS (SELECT 1 FROM parallel_text alt
                             WHERE alt.zh = t.zh AND alt.id < t.id AND alt.en <> t.en)
               LIMIT 128"""
        ):
            baseline = retrieve_parallel_examples(conn, line, to_chinese=False)
            if not baseline or baseline[0].en == target:
                continue
            ranked = retrieve_parallel_examples(
                conn, line, to_chinese=False, before_source=f"…\n{previous}"
            )
            if ranked and ranked[0].zh == line and ranked[0].en == target:
                probes_changed += 1
                break
        if not probes_changed:
            raise VerificationError("dialogue ranking unchanged")

        skill_metrics = _skill_metrics(conn, path)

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
        f"pairs={pairs} kb_bytes={Path(path).stat().st_size} query_peak_rss_kib={peak_kib} "
        f"open_first_query_ms={open_first_ms:.3f} short_no_full_hit_n={len(timings)} "
        f"p50_ms={timings[49]:.3f} p95_ms={timings[94]:.3f} sha256_ms={sha256_ms:.3f}",
        *long_metrics,
        f"speakers={speakers} neighbors={neighbors} branches={branches} "
        f"reranked={probes_changed}",
        *skill_metrics,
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
