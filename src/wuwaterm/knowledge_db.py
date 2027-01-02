"""Companion read-only SQLite knowledge base schema and SQLite-native retriever.

``knowledge.db`` is strictly separated from ``terms.db``:
- Bound cryptographically to ``terms_db_revision`` (fail-closed on mismatch).
- Hard-constrained at the SQLite layer so ``kb_aliases.lock_eligible = 0``.
- Opened strictly read-only (``mode=ro`` + ``PRAGMA query_only = ON``) by
  ``KnowledgeBaseReader``; never persists user text, TM, or manuscripts.
- Retrieval executes directly against SQLite indexes, FTS5 ``bm25()``, and
  1-hop ``JOIN kb_relations`` without loading an in-memory CSR graph or
  eagerly scanning ``kb_fts_trigram`` on startup.
"""

from __future__ import annotations

import hashlib
import importlib.resources
import json
import math
import re
import sqlite3
import threading
import weakref
from collections.abc import Collection, Iterator, Mapping, Sequence
from contextlib import closing, contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Literal, TypeVar, cast, overload

from .cjk_span import SINGLE_CHAR_ORDINARY_WORD, classify_single_character_mention, fold_hant
from .dialogue_corpus import DIALOGUE_SCHEMA
from .domain_knowledge import (
    DEFAULT_MAX_CANDIDATES,
    DEFAULT_MAX_SCALARS,
    ENTITY_TYPE_POLICIES,
    TRUST_TIERS,
    DomainKnowledgeCandidate,
    EvidenceTier,
    KnowledgeDecisionReason,
    RetrievalChannel,
    TrustTier,
    build_normalized_index,
    entity_policy,
    extract_weapon_subtype_cues,
    find_normalized_spans,
    full_surface_name_spans,
    infer_weapon_subtype,
    is_homograph_risk_surface,
    is_short_typed_query,
    is_single_cjk_char,
    is_single_latin_word,
    outermost_spans,
    select_query_hits,
)
from .knowledge_probes import (
    FTS_HIGHLIGHT_CLOSE,
    FTS_HIGHLIGHT_OPEN,
    classify_latin_probe_column_match,
    classify_latin_probe_spans,
    compute_gloss_evidence_stats,
    compute_partial_surface_coverage,
    extract_alias_probes,
    extract_fts_probes,
    extract_short_ngram_probes,
    find_case_insensitive_spans,
    quote_fts5_phrase,
)
from .english_plural import plural_forms
from .models import TermEntry
from .normalize import has_cjk, normalize_text
from .term_matching import GlossarySense, strip_corner_brackets

KB_SCHEMA_VERSION = "1"
KB_BUILDER_VERSION = "6"
KB_CONTENT_VERSION = "12"

KB_SCRIPT_HANS = "Hans"
KB_SCRIPT_HANT = "Hant"
KB_SCRIPT_LATN = "Latn"
KB_CV_FIELD_FAMILY = "cv_name"
KB_HIGH_LINKED_COUNT = 30
KB_WEAK_PRIOR_THRESHOLD = 0.35
KB_SOFT_SHIELD_FACTOR = 0.45
KB_CORE_FIELD_FAMILIES = frozenset(
    {
        "resonator", "resonance_ability", "combat_skill", "outfit",
        "glossary_term", "country", "geography", "monster",
        "echo", "animal", "player_title", "handbook_noun",
    }
)
NegativeShield = Literal["hard", "soft", "none"]

KB_PARALLEL_CORPUS_METADATA_KEY = "parallel_corpus"
KB_PARALLEL_CORPUS_INCLUDED = "included"
KB_PARALLEL_CORPUS_ABSENT = "absent"
RRF_K = 60

DEFAULT_GRAPH_BOOST_PER_ANCHOR = 0.012
DEFAULT_MAX_GRAPH_BOOST = 0.036
DEFAULT_NEIGHBOR_SCORE_FACTOR = 0.78
DEFAULT_NEIGHBOR_MAX_PER_ANCHOR = 2
DEFAULT_NEIGHBOR_MAX_TOTAL = 4
_MAX_GLOSS_SCALARS = 180
_MAX_ANCHOR_LABELS_IN_GLOSS = 2
_DIRECT_ANCHOR_CHANNELS = frozenset({"lexical_alias", "short_ngram"})

# Whitelisted low-fanout 1-hop edges for controlled ``graph_neighbor`` expansion:
# (anchor_entity_type, relation_type, direction, neighbor_entity_type) -> priority.
_NEIGHBOR_GENERATION_RULES: dict[tuple[str, str, Literal["out", "in"], str], int] = {
    ("skill", "skill_of", "out", "resonator"): 0,
    ("resonant_chain", "chain_of", "out", "resonator"): 0,
    ("weapon_passive", "passive_of", "out", "weapon"): 0,
    ("weapon", "passive_of", "in", "weapon_passive"): 0,
    ("area", "child_of_area", "out", "area"): 0,
    ("area", "in_country", "out", "country"): 1,
    ("sonata_fetter", "same_sonata_group", "out", "sonata_fetter"): 0,
    ("sonata_fetter", "same_sonata_group", "in", "sonata_fetter"): 0,
}
_NEIGHBOR_OUT_RELS = ("skill_of", "chain_of", "passive_of", "child_of_area", "in_country", "same_sonata_group")
_NEIGHBOR_IN_RELS = ("passive_of", "same_sonata_group")
_NEIGHBOR_SEED_TYPES = frozenset(k[0] for k in _NEIGHBOR_GENERATION_RULES)

DEFAULT_MAX_CONTEXTS_PER_HIT = 2
DEFAULT_MAX_CONTEXT_ZH_SCALARS = 160
DEFAULT_MAX_CONTEXT_EN_SCALARS = 320
DEFAULT_MAX_RELATIONS_PER_HIT = 3

KnowledgeEvidenceKind = Literal["surface", "gloss"]
KnowledgeRelationDirection = Literal["outgoing", "incoming"]


_VALID_DOSSIER_PRONOUNS = frozenset({"she/her", "he/him", "they/them", "it/its"})


@dataclass(frozen=True, slots=True)
class CuratedTranslationNote:
    direction: Literal["en_to_zh", "zh_to_en"]
    source: str
    target: str
    category: str
    note: str
    ambiguous: bool
    requires_term_zh: str
    requires_term_en: str
    provenance: str


def read_packaged_curated_aliases_bytes() -> bytes | None:
    resource = importlib.resources.files(__package__ or "wuwaterm").joinpath("curated_aliases.json")
    return resource.read_bytes() if resource.is_file() else None


def read_community_expressions() -> bytes:
    return importlib.resources.files(__package__ or "wuwaterm").joinpath("community_expressions.json").read_bytes()


def read_curated_translation_notes() -> bytes:
    return importlib.resources.files(__package__ or "wuwaterm").joinpath("curated_translation_notes.json").read_bytes()


def load_curated_translation_notes() -> tuple[CuratedTranslationNote, ...]:
    payload = json.loads(read_curated_translation_notes())
    raw_entries = payload.get("entries") if isinstance(payload, dict) else None
    if not isinstance(raw_entries, list):
        raise KnowledgeBaseError("curated_translation_notes.json must contain an 'entries' list")
    notes: list[CuratedTranslationNote] = []
    for idx, item in enumerate(raw_entries):
        if not isinstance(item, dict):
            raise KnowledgeBaseError(f"curated_translation_notes.json entry[{idx}] must be an object")
        direction = str(item.get("direction", "")).strip()
        if direction not in ("en_to_zh", "zh_to_en"):
            raise KnowledgeBaseError(
                f"curated_translation_notes.json entry[{idx}] has unsupported direction: {direction!r}"
            )
        source = str(item.get("source", "")).strip()
        target = str(item.get("target", "")).strip()
        category = str(item.get("category", "")).strip() or "core_term"
        note = str(item.get("note", "")).strip()
        provenance = str(item.get("provenance", "")).strip()
        req = item.get("requires_term")
        req_zh = str(req.get("zh", "")).strip() if isinstance(req, dict) else ""
        req_en = str(req.get("en", "")).strip() if isinstance(req, dict) else ""
        if not (source and target and provenance and req_zh and req_en):
            raise KnowledgeBaseError(
                f"curated_translation_notes.json entry[{idx}] requires source, target, provenance, and requires_term"
            )
        notes.append(
            CuratedTranslationNote(
                direction=cast(Literal["en_to_zh", "zh_to_en"], direction),
                source=source,
                target=target,
                category=category,
                note=note,
                ambiguous=bool(item.get("ambiguous", False)),
                requires_term_zh=req_zh,
                requires_term_en=req_en,
                provenance=provenance,
            )
        )
    return tuple(notes)


def curated_translation_senses(
    entries: Sequence[TermEntry],
) -> tuple[tuple[bool, GlossarySense], ...]:
    """Emit packaged curated notes/senses whose required official pair exists in ``entries``."""
    if not entries:
        return ()
    present_pairs: set[tuple[str, str]] = set()
    for entry in entries:
        zh = strip_corner_brackets(entry.zh)
        en = strip_corner_brackets(entry.en)
        if zh and en:
            present_pairs.add((fold_hant(zh), en.casefold()))
    senses: list[tuple[bool, GlossarySense]] = []
    for item in load_curated_translation_notes():
        if (fold_hant(item.requires_term_zh), item.requires_term_en.casefold()) not in present_pairs:
            continue
        senses.append((
            item.direction == "en_to_zh",
            GlossarySense(
                item.source,
                item.target,
                item.category,
                canonical=item.source,
                ambiguous=item.ambiguous,
                note=item.note,
            ),
        ))
    return tuple(senses)


def compute_kb_feature_fingerprint() -> str:
    raw_bytes = read_packaged_curated_aliases_bytes()
    payload = json.dumps(
        {
            "builder_version": KB_BUILDER_VERSION,
            "content_version": KB_CONTENT_VERSION,
            "curated_aliases_sha256": hashlib.sha256(raw_bytes or b"").hexdigest(),
            "community_expressions_sha256": hashlib.sha256(read_community_expressions()).hexdigest(),
            "curated_translation_notes_sha256": hashlib.sha256(read_curated_translation_notes()).hexdigest(),
            "schema_version": KB_SCHEMA_VERSION,
        },
        ensure_ascii=False,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def kb_builder_identity_mismatches(
    metadata: Mapping[str, str],
) -> tuple[tuple[str, str, str], ...]:
    mismatches: list[tuple[str, str, str]] = []
    if (actual_bv := metadata.get("kb_builder_version")) != KB_BUILDER_VERSION:
        mismatches.append(("kb_builder_version", actual_bv or "missing", KB_BUILDER_VERSION))
    expected_fp = compute_kb_feature_fingerprint()
    if (actual_fp := metadata.get("kb_feature_fingerprint")) != expected_fp:
        mismatches.append(("kb_feature_fingerprint", actual_fp or "missing", expected_fp))
    return tuple(mismatches)


EXPECTED_KB_LOGICAL_TABLES = frozenset(
    {"kb_metadata", "kb_entities", "kb_aliases", "kb_contexts", "kb_relations", "kb_fts_trigram", "kb_short_ngrams"}
)
EXPECTED_KB_FTS_SHADOW_TABLES = frozenset(
    {
        "kb_fts_trigram_data", "kb_fts_trigram_idx", "kb_fts_trigram_content",
        "kb_fts_trigram_docsize", "kb_fts_trigram_config",
    }
)
EXPECTED_KB_PARALLEL_TABLES = frozenset({"parallel_text", "parallel_fts"})
EXPECTED_KB_PARALLEL_FTS_SHADOW_TABLES = frozenset(
    {"parallel_fts_data", "parallel_fts_idx", "parallel_fts_docsize", "parallel_fts_config"}
)
EXPECTED_KB_STRUCTURED_TABLES = frozenset({"kb_dossiers", "kb_surface_prior", "kb_senses", "kb_phrases"})
EXPECTED_KB_CORE_TABLES = EXPECTED_KB_LOGICAL_TABLES | EXPECTED_KB_FTS_SHADOW_TABLES
EXPECTED_KB_CORPUS_TABLES = {"dialogue_occurrence"} | EXPECTED_KB_PARALLEL_TABLES | EXPECTED_KB_PARALLEL_FTS_SHADOW_TABLES
EXPECTED_KB_LEGACY_TABLES = EXPECTED_KB_CORE_TABLES | EXPECTED_KB_CORPUS_TABLES
EXPECTED_KB_ATOMIC_TABLES = frozenset({"kb_atomic_facts", "kb_atomic_anchors"})
EXPECTED_KB_ALL_TABLES = EXPECTED_KB_LEGACY_TABLES | EXPECTED_KB_STRUCTURED_TABLES | EXPECTED_KB_ATOMIC_TABLES
EXPECTED_KB_TABLE_SHAPES = frozenset(
    {
        EXPECTED_KB_ALL_TABLES,
        EXPECTED_KB_ALL_TABLES - EXPECTED_KB_CORPUS_TABLES,
        EXPECTED_KB_LEGACY_TABLES | EXPECTED_KB_STRUCTURED_TABLES,
        EXPECTED_KB_CORE_TABLES | EXPECTED_KB_STRUCTURED_TABLES,
        EXPECTED_KB_LEGACY_TABLES,
        EXPECTED_KB_CORE_TABLES,
    }
)


def validate_kb_table_set(
    tables: set[str] | frozenset[str], metadata: Mapping[str, str], *, allow_v4: bool = False,
) -> str | None:
    version = metadata.get("kb_builder_version", "")
    if not (EXPECTED_KB_STRUCTURED_TABLES & tables) and (
        version == KB_BUILDER_VERSION or EXPECTED_KB_ATOMIC_TABLES <= tables
    ):
        return "structured tables are missing"
    if tables not in EXPECTED_KB_TABLE_SHAPES:
        legacy = allow_v4 and version not in ("", KB_BUILDER_VERSION)
        if not (
            legacy and "dialogue_occurrence" not in tables
            and tables | {"dialogue_occurrence"} in EXPECTED_KB_TABLE_SHAPES
        ):
            return f"table set mismatch: got {sorted(tables)}"
    marker = metadata.get(KB_PARALLEL_CORPUS_METADATA_KEY)
    if marker is not None:
        if marker not in (KB_PARALLEL_CORPUS_INCLUDED, KB_PARALLEL_CORPUS_ABSENT):
            return f"unsupported parallel_corpus: {marker!r}"
        if (marker == KB_PARALLEL_CORPUS_INCLUDED) != ("parallel_text" in tables):
            return f"parallel_corpus={marker!r} disagrees with the table set"
    if (fingerprint := metadata.get("kb_feature_fingerprint")) and (
        not EXPECTED_KB_ATOMIC_TABLES <= tables and fingerprint == compute_kb_feature_fingerprint()
    ):
        return "current knowledge database is missing atomic fact tables"
    return None


_TRUST_TIER_ORDER_SQL = (
    "CASE trust_tier WHEN 'official_authoritative' THEN 0 WHEN 'official_derived' THEN 1 ELSE 2 END"
)
_T = TypeVar("_T")


def _iter_chunks(items: Sequence[_T], size: int) -> Sequence[Sequence[_T]]:
    return [items[i : i + size] for i in range(0, len(items), size)]


KB_CORE_SCHEMA = """
PRAGMA foreign_keys = ON;
CREATE TABLE IF NOT EXISTS kb_metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS kb_entities (
  entity_id TEXT PRIMARY KEY, entity_type TEXT NOT NULL, source_file TEXT NOT NULL, source_id TEXT NOT NULL,
  zh TEXT NOT NULL, en TEXT NOT NULL, zh_norm TEXT NOT NULL, en_norm TEXT NOT NULL,
  trust_tier TEXT NOT NULL CHECK(trust_tier IN ('official_authoritative', 'official_derived', 'community_curated')),
  context_gloss TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_kb_entities_type ON kb_entities(entity_type);
CREATE INDEX IF NOT EXISTS idx_kb_entities_zh_norm ON kb_entities(zh_norm);
CREATE INDEX IF NOT EXISTS idx_kb_entities_en_norm ON kb_entities(en_norm);
CREATE TABLE IF NOT EXISTS kb_aliases (
  id INTEGER PRIMARY KEY,
  entity_id TEXT NOT NULL REFERENCES kb_entities(entity_id) ON DELETE CASCADE,
  alias_surface TEXT NOT NULL, alias_norm TEXT NOT NULL,
  lang TEXT NOT NULL CHECK(lang IN ('zh', 'en', 'other')), alias_kind TEXT NOT NULL,
  trust_tier TEXT NOT NULL CHECK(trust_tier IN ('official_authoritative', 'official_derived', 'community_curated')),
  lock_eligible INTEGER NOT NULL DEFAULT 0 CHECK(lock_eligible = 0),
  UNIQUE(entity_id, alias_surface, lang, alias_kind)
);
CREATE INDEX IF NOT EXISTS idx_kb_aliases_norm ON kb_aliases(alias_norm);
CREATE INDEX IF NOT EXISTS idx_kb_aliases_entity ON kb_aliases(entity_id);
CREATE TABLE IF NOT EXISTS kb_contexts (
  id INTEGER PRIMARY KEY,
  entity_id TEXT NOT NULL REFERENCES kb_entities(entity_id) ON DELETE CASCADE,
  context_kind TEXT NOT NULL, source_file TEXT NOT NULL, text_key TEXT NOT NULL,
  zh_text TEXT NOT NULL, en_text TEXT NOT NULL,
  UNIQUE(entity_id, context_kind, text_key)
);
CREATE INDEX IF NOT EXISTS idx_kb_contexts_entity ON kb_contexts(entity_id);
CREATE TABLE IF NOT EXISTS kb_relations (
  id INTEGER PRIMARY KEY,
  src_entity_id TEXT NOT NULL REFERENCES kb_entities(entity_id) ON DELETE CASCADE,
  relation_type TEXT NOT NULL,
  dst_entity_id TEXT NOT NULL REFERENCES kb_entities(entity_id) ON DELETE CASCADE,
  source_file TEXT NOT NULL, evidence_key TEXT NOT NULL DEFAULT '',
  UNIQUE(src_entity_id, relation_type, dst_entity_id, evidence_key)
);
CREATE INDEX IF NOT EXISTS idx_kb_relations_src ON kb_relations(src_entity_id);
CREATE INDEX IF NOT EXISTS idx_kb_relations_dst ON kb_relations(dst_entity_id);
CREATE VIRTUAL TABLE IF NOT EXISTS kb_fts_trigram USING fts5(
  entity_id UNINDEXED, surface, zh, en, context_gloss, tokenize='trigram case_sensitive 0'
);
CREATE TABLE IF NOT EXISTS kb_short_ngrams (
  ngram TEXT NOT NULL, ngram_len INTEGER NOT NULL CHECK(ngram_len IN (1, 2)),
  entity_id TEXT NOT NULL REFERENCES kb_entities(entity_id) ON DELETE CASCADE,
  surface TEXT NOT NULL, lang TEXT NOT NULL CHECK(lang IN ('zh', 'en', 'other')),
  PRIMARY KEY (ngram, entity_id, surface)
);
CREATE INDEX IF NOT EXISTS idx_kb_short_ngrams_lookup ON kb_short_ngrams(ngram, ngram_len);
"""

KB_PARALLEL_SCHEMA = """
CREATE TABLE IF NOT EXISTS parallel_text (
  id INTEGER PRIMARY KEY,
  text_key TEXT NOT NULL UNIQUE CHECK(trim(text_key) <> ''),
  zh TEXT NOT NULL CHECK(trim(zh) <> ''),
  en TEXT NOT NULL CHECK(trim(en) <> '')
);
CREATE INDEX IF NOT EXISTS idx_parallel_text_zh ON parallel_text(zh);
CREATE INDEX IF NOT EXISTS idx_parallel_text_en ON parallel_text(en);
CREATE VIRTUAL TABLE IF NOT EXISTS parallel_fts USING fts5(
  zh, en, content='parallel_text', content_rowid='id', tokenize='trigram case_sensitive 0'
);
"""

KB_STRUCTURED_SCHEMA = """
CREATE TABLE IF NOT EXISTS kb_atomic_facts (
  fact_id TEXT PRIMARY KEY,
  category TEXT NOT NULL CHECK(category IN ('favor_address', 'combat_branch', 'combat_mechanic')),
  fact_text TEXT NOT NULL CHECK(length(fact_text) BETWEEN 1 AND 75),
  anchor_keys TEXT NOT NULL, context_keywords TEXT NOT NULL,
  priority INTEGER NOT NULL, source_key TEXT NOT NULL, subject_zh TEXT NOT NULL, subject_en TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS kb_atomic_anchors (
  anchor_key TEXT NOT NULL,
  fact_id TEXT NOT NULL REFERENCES kb_atomic_facts(fact_id),
  PRIMARY KEY(anchor_key, fact_id)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS kb_dossiers (
  card_id TEXT PRIMARY KEY, entity_id TEXT NOT NULL, entity_type TEXT NOT NULL, field_role TEXT NOT NULL,
  name_zh TEXT NOT NULL DEFAULT '', name_hant TEXT NOT NULL DEFAULT '', name_en TEXT NOT NULL DEFAULT '',
  pronoun TEXT NOT NULL DEFAULT '', relations_json TEXT NOT NULL DEFAULT '[]',
  summary TEXT NOT NULL DEFAULT '', card_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_kb_dossiers_entity ON kb_dossiers(entity_id);
CREATE INDEX IF NOT EXISTS idx_kb_dossiers_type_role ON kb_dossiers(entity_type, field_role);
CREATE INDEX IF NOT EXISTS idx_kb_plot_zh ON kb_dossiers(name_zh, card_id) WHERE entity_type = 'plot_quest';
CREATE INDEX IF NOT EXISTS idx_kb_plot_hant ON kb_dossiers(name_hant, card_id) WHERE entity_type = 'plot_quest';
CREATE INDEX IF NOT EXISTS idx_kb_plot_en ON kb_dossiers(name_en COLLATE NOCASE, card_id) WHERE entity_type = 'plot_quest';
CREATE TABLE IF NOT EXISTS kb_surface_prior (
  surface TEXT NOT NULL COLLATE NOCASE,
  script TEXT NOT NULL CHECK(script IN ('Hans', 'Hant', 'Latn')),
  entity_id TEXT NOT NULL, field_family TEXT NOT NULL,
  linked_count INTEGER NOT NULL CHECK(linked_count >= 0),
  total_count INTEGER NOT NULL CHECK(total_count >= 0),
  prior REAL NOT NULL CHECK(prior >= 0.0 AND prior <= 1.0),
  PRIMARY KEY (surface, script, entity_id, field_family)
);
CREATE TABLE IF NOT EXISTS kb_senses (
  surface_zh TEXT NOT NULL, en_norm TEXT NOT NULL, field_role TEXT NOT NULL, key_family TEXT NOT NULL,
  occurrence_count INTEGER NOT NULL CHECK(occurrence_count > 0),
  is_multi_translation INTEGER NOT NULL CHECK(is_multi_translation IN (0, 1)),
  is_multi_role INTEGER NOT NULL CHECK(is_multi_role IN (0, 1)),
  example_key TEXT NOT NULL DEFAULT '',
  PRIMARY KEY (surface_zh, en_norm, field_role, key_family)
);
CREATE TABLE IF NOT EXISTS kb_phrases (
  phrase_zh TEXT NOT NULL, phrase_en TEXT NOT NULL,
  support INTEGER NOT NULL CHECK(support > 0), dice REAL NOT NULL, pmi REAL NOT NULL,
  PRIMARY KEY (phrase_zh, phrase_en)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS idx_kb_phrases_en ON kb_phrases(phrase_en COLLATE NOCASE);
"""


class KnowledgeBaseError(RuntimeError):
    """Base error raised when opening or reading ``knowledge.db`` fails."""


class KnowledgeBaseRevisionMismatchError(KnowledgeBaseError):
    """Raised fail-closed when ``kb_metadata.terms_db_revision`` mismatches."""


@dataclass(frozen=True)
class SurfacePrior:
    surface: str
    script: str
    entity_id: str
    field_family: str
    linked_count: int
    total_count: int
    prior: float


@dataclass(frozen=True)
class KnowledgeDossierRelation:
    relation_type: str
    target: str
    label_zh: str = ""
    label_en: str = ""


@dataclass(frozen=True, slots=True)
class GraphBoostOutcome:
    """Result and diagnostics of one 1-hop disambiguation pass."""

    candidates: tuple[DomainKnowledgeCandidate, ...]
    anchor_entity_ids: frozenset[str]
    boosted_entity_ids: frozenset[str]
    triggered_count: int


def parse_dossier_relations(
    raw_json: object, *, limit: int | None = None
) -> tuple[KnowledgeDossierRelation, ...]:
    try:
        raw_relations = json.loads(str(raw_json))
    except (TypeError, ValueError):
        return ()
    if not isinstance(raw_relations, list):
        return ()
    relations: list[KnowledgeDossierRelation] = []
    for rel in raw_relations:
        if not isinstance(rel, dict) or not rel.get("target"):
            continue
        relations.append(
            KnowledgeDossierRelation(
                relation_type=str(rel.get("type", "")),
                target=str(rel["target"]),
                label_zh=str(rel.get("label_zh", "")),
                label_en=str(rel.get("label_en", "")),
            )
        )
        if limit is not None and len(relations) >= limit:
            break
    return tuple(relations)


def normalize_kb_script(script: str | None) -> str | None:
    if script is None:
        return None
    folded = script.strip().casefold().replace("_", "-")
    if not folded:
        return None
    if folded in ("hans", "zh-hans", "simplified", "zh"):
        return KB_SCRIPT_HANS
    if folded in ("hant", "zh-hant", "traditional"):
        return KB_SCRIPT_HANT
    if folded in ("latn", "latin", "en", "english"):
        return KB_SCRIPT_LATN
    raise ValueError(f"unsupported knowledge script: {script!r}")


def decide_surface_shield(rows: Sequence[SurfacePrior]) -> NegativeShield:
    if not rows:
        return "none"
    if any(r.field_family in KB_CORE_FIELD_FAMILIES or r.linked_count >= KB_HIGH_LINKED_COUNT for r in rows):
        return "none"
    if any(r.field_family == KB_CV_FIELD_FAMILY and r.prior <= 0.0 for r in rows):
        return "hard"
    if any(
        r.field_family not in KB_CORE_FIELD_FAMILIES
        and r.prior < KB_WEAK_PRIOR_THRESHOLD
        and r.linked_count < KB_HIGH_LINKED_COUNT
        for r in rows
    ):
        return "soft"
    return "none"


@dataclass(frozen=True)
class KnowledgeSourceProvenance:
    source_profile: str | None
    source_commit: str | None
    source_game_version: str | None
    source_resource_version: str | None
    source_changelist: str | None
    terms_db_revision: str


@dataclass(frozen=True)
class KnowledgeMatchReason:
    primary_channel: RetrievalChannel
    channels: tuple[RetrievalChannel, ...]
    evidence_kind: KnowledgeEvidenceKind
    matched_spans: tuple[tuple[int, int], ...]
    graph_boosted: bool
    anchor_entity_ids: tuple[str, ...]


@dataclass(frozen=True)
class KnowledgeContextSnippet:
    context_kind: str
    source_file: str
    text_key: str
    zh_text: str
    en_text: str
    truncated: bool


@dataclass(frozen=True)
class KnowledgeRelationEvidence:
    relation_type: str
    direction: KnowledgeRelationDirection
    related_entity_id: str
    related_zh: str
    related_en: str
    source_file: str
    evidence_key: str


@dataclass(frozen=True)
class KnowledgeQueryHit:
    entity_id: str
    source_surface: str
    zh: str
    en: str
    entity_type: str
    trust_tier: TrustTier
    retrieval_channel: RetrievalChannel
    score: float
    context_gloss: str
    source_file: str
    source_id: str
    match_reason: KnowledgeMatchReason
    contexts: tuple[KnowledgeContextSnippet, ...] = ()
    relations: tuple[KnowledgeRelationEvidence, ...] = ()
    lock_eligible: Literal[False] = False

    def __post_init__(self) -> None:
        if self.lock_eligible is not False:
            raise ValueError("KnowledgeQueryHit.lock_eligible must always be False")


@dataclass(frozen=True)
class KnowledgeEvidenceOutcome:
    hits: tuple[KnowledgeQueryHit, ...] = ()
    abstained: bool = True
    decision_reason: KnowledgeDecisionReason = "no_candidates"


@dataclass(frozen=True)
class _RetrievalDetails:
    selected: tuple[DomainKnowledgeCandidate, ...]
    graph_outcome: GraphBoostOutcome
    entities: dict[str, sqlite3.Row]
    best_tier_by_entity: dict[str, int]
    channel_contributions: dict[tuple[str, str], dict[RetrievalChannel, float]]
    pre_boost_scores: dict[tuple[str, str], float]
    connected_anchors: dict[str, tuple[str, ...]]
    abstained: bool = True
    decision_reason: KnowledgeDecisionReason = "no_candidates"


def _empty_graph_outcome(candidates: tuple[DomainKnowledgeCandidate, ...] = ()) -> GraphBoostOutcome:
    return GraphBoostOutcome(candidates=candidates, anchor_entity_ids=frozenset(), boosted_entity_ids=frozenset(), triggered_count=0)


def _truncate_scalars(text: str, limit: int) -> tuple[str, bool]:
    return (text, False) if len(text) <= limit else (text[:limit].rstrip(), True)


def _normalize_shifted_spans(
    spans: tuple[tuple[int, int], ...], *, offset: int, max_len: int
) -> tuple[tuple[int, int], ...]:
    shifted = sorted(
        {(s + offset, e + offset) for s, e in spans if 0 <= s + offset < e + offset <= max_len}
    )
    if len(shifted) <= 1:
        return tuple(shifted)
    merged: list[tuple[int, int]] = [shifted[0]]
    for start, end in shifted[1:]:
        if start < merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return tuple(merged)


def _ordered_channels(
    primary: RetrievalChannel, contributions: dict[RetrievalChannel, float]
) -> tuple[RetrievalChannel, ...]:
    others = sorted((ch for ch in contributions if ch != primary), key=lambda ch: (-contributions[ch], ch))
    return (primary, *others)


def _normalized_anchor_surface(surface: str) -> str | None:
    stripped = surface.strip()
    if not stripped or is_single_cjk_char(stripped) or (is_single_latin_word(stripped) and stripped.islower()):
        return None
    norm = normalize_text(stripped)
    return norm if len(norm) >= 2 else None


def _is_high_confidence_candidate_anchor(text: str, candidate: DomainKnowledgeCandidate) -> bool:
    if (
        candidate.retrieval_channel not in _DIRECT_ANCHOR_CHANNELS
        or candidate.trust_tier != "official_authoritative"
        or _normalized_anchor_surface(candidate.source_surface) is None
    ):
        return False
    if is_single_latin_word(candidate.source_surface):
        spans = candidate.matched_source_spans or find_normalized_spans(
            build_normalized_index(text), candidate.source_surface
        )
        return any(not text[a:b].islower() for a, b in spans if b <= len(text))
    return True


def _has_non_ordinary_single_cjk_occurrence(text: str, char: str) -> bool:
    if not text or not is_single_cjk_char(char):
        return False
    return any(
        end - start == 1 and classify_single_character_mention(text, start, end) != SINGLE_CHAR_ORDINARY_WORD
        for start, end in find_normalized_spans(build_normalized_index(text), char)
    )


def _append_relation_gloss(existing_gloss: str, anchor_labels: Sequence[str]) -> str:
    if not anchor_labels:
        return existing_gloss
    note = f"[1-hop: {', '.join(anchor_labels[:_MAX_ANCHOR_LABELS_IN_GLOSS])}]"
    if note in existing_gloss:
        return existing_gloss
    combined = f"{existing_gloss} {note}".strip() if existing_gloss else note
    if len(combined) <= _MAX_GLOSS_SCALARS:
        return combined
    if len(note) >= _MAX_GLOSS_SCALARS:
        return note[:_MAX_GLOSS_SCALARS].rstrip()
    budget = _MAX_GLOSS_SCALARS - len(note) - 1
    return note if budget <= 0 else f"{existing_gloss[:budget].rstrip()} {note}"


def _neighbor_source_surface(zh: str, en: str, entity_id: str, anchor_surface: str) -> str:
    if zh and not is_single_cjk_char(zh) and not is_single_latin_word(zh):
        return zh
    if en and not is_single_cjk_char(zh) and not is_single_latin_word(en):
        return en
    if anchor_surface and not is_single_cjk_char(anchor_surface):
        return anchor_surface
    return zh or en or entity_id


_CHANNEL_WEIGHTS: dict[RetrievalChannel, float] = {
    "lexical_alias": 1.35, "short_ngram": 1.15, "fts5_trigram": 1.0, "graph_neighbor": 0.85,
}
_SQL_IN_CHUNK = 200
_SUPPLEMENT_TYPES = tuple(k for k, v in ENTITY_TYPE_POLICIES.items() if v.late_supplement)
_EVIDENCE_UNION_CHUNK = 50

_ENTITY_TRUST_BONUS = {"official_authoritative": 0.0040, "official_derived": 0.0010, "community_curated": 0.0}
_MATCH_TRUST_BONUS = {"official_authoritative": 0.0020, "official_derived": 0.0005, "community_curated": 0.0}

_WEAPON_CUE = (("武器", "专武"), re.compile(r"(?<![A-Za-z0-9])(?:weapons?|signature)(?![A-Za-z0-9])", re.I))
_RESONATOR_CUE = (
    ("角色", "主C", "副C", "主c", "副c", "奶妈", "共鸣者", "配队", "合轴", "零加一", "满链", "共鸣链"),
    re.compile(r"(?<![A-Za-z0-9])(?:resonators?|dps|sub-dps|healer|support|carry)(?![A-Za-z0-9])", re.I),
)
_ECHO_CUE = (
    ("声骸", "首位", "四费", "4费", "4C", "4c", "三费", "3费", "梦魇"),
    re.compile(r"(?<![A-Za-z0-9])(?:boss(?:es)?|echo(?:es)?|4-cost|overlord|calamity)(?![A-Za-z0-9])", re.I),
)
_AREA_CUE = (
    ("地图", "区域", "城", "山", "岛", "港", "地区", "探索", "遗址", "金库"),
    re.compile(r"(?<![A-Za-z0-9])(?:area|region|city|country|nation|map|mountain|island|port|vault|ruins|archipelago)(?![A-Za-z0-9])", re.I),
)
_SONATA_CUE = (("套装", "声骸套"), re.compile(r"(?<![A-Za-z0-9])(?:sonata|set)(?![A-Za-z0-9])", re.I))
_SONATA_2PC_CUE = (("二件套", "两件套", "2件套"), re.compile(r"(?<![A-Za-z0-9])(?:2pc|2-pc|2-piece|2\s+piece)(?![A-Za-z0-9])", re.I))
_SONATA_5PC_CUE = (("五件套", "5件套"), re.compile(r"(?<![A-Za-z0-9])(?:5pc|5-pc|5-piece|5\s+piece)(?![A-Za-z0-9])", re.I))
_ELEMENT_CUES = tuple(
    (eid, zh, en, re.compile(rf"(?<![A-Za-z0-9]){en}(?![A-Za-z0-9])", re.I))
    for eid, zh, en in (
        ("element:1", "冷凝", "glacio"), ("element:2", "热熔", "fusion"),
        ("element:3", "导电", "electro"), ("element:4", "气动", "aero"),
        ("element:5", "衍射", "spectro"), ("element:6", "湮灭", "havoc"),
    )
)


@dataclass(frozen=True, slots=True)
class _QueryDisambiguationCues:
    weapon: bool
    weapon_subtypes: frozenset[str]
    resonator: bool
    echo_boss: bool
    area_country: bool
    sonata_general: bool
    sonata_2pc: bool
    sonata_5pc: bool
    elements: frozenset[str]
    element_labels: tuple[tuple[str, str], ...]


def _has_cue(text: str, spec: tuple[tuple[str, ...], re.Pattern[str]]) -> bool:
    return any(tok in text for tok in spec[0]) or spec[1].search(text) is not None


def _extract_disambiguation_cues(text: str) -> _QueryDisambiguationCues:
    has_2pc = _has_cue(text, _SONATA_2PC_CUE)
    has_5pc = _has_cue(text, _SONATA_5PC_CUE)
    weapon_subtypes = extract_weapon_subtype_cues(text)
    matched = [(eid, (zh, en)) for eid, zh, en, rx in _ELEMENT_CUES if zh in text or rx.search(text) is not None]
    return _QueryDisambiguationCues(
        weapon=bool(weapon_subtypes) or _has_cue(text, _WEAPON_CUE),
        weapon_subtypes=weapon_subtypes,
        resonator=_has_cue(text, _RESONATOR_CUE),
        echo_boss=_has_cue(text, _ECHO_CUE),
        area_country=_has_cue(text, _AREA_CUE),
        sonata_general=has_2pc or has_5pc or _has_cue(text, _SONATA_CUE),
        sonata_2pc=has_2pc,
        sonata_5pc=has_5pc,
        elements=frozenset(eid for eid, _ in matched),
        element_labels=tuple(lbl for _, lbl in matched),
    )


def initialize_knowledge_db(conn: sqlite3.Connection, *, include_parallel_corpus: bool = True) -> None:
    conn.executescript(
        KB_CORE_SCHEMA
        + KB_STRUCTURED_SCHEMA
        + (KB_PARALLEL_SCHEMA + DIALOGUE_SCHEMA if include_parallel_corpus else "")
    )


def connect_knowledge_db_read_only(db_path: str | Path) -> sqlite3.Connection:
    path = Path(db_path)
    if not path.is_file():
        raise KnowledgeBaseError(f"knowledge database does not exist or is not a file: {path}")
    try:
        conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, check_same_thread=False)
    except sqlite3.Error as exc:
        raise KnowledgeBaseError(f"cannot open knowledge database read-only: {exc}") from exc
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only = ON;")
    return conn


def _close_quietly(connection: sqlite3.Connection) -> None:
    try:
        connection.close()
    except sqlite3.Error:
        pass


def compute_terms_db_revision(terms_db_path: str | Path, *, immutable: bool = False) -> str:
    """Compute canonical SHA-256 revision of ``terms.db`` matching ``lookup.dictionary_revision``."""
    path = Path(terms_db_path)
    if not path.is_file():
        raise KnowledgeBaseError(f"terms database does not exist: {path}")
    if immutable and (
        path.is_symlink()
        or any(
            path.with_name(path.name + s).exists() or path.with_name(path.name + s).is_symlink()
            for s in ("-wal", "-shm", "-journal")
        )
    ):
        raise KnowledgeBaseError(f"terms database is not an immutable standalone file: {path}")
    uri = f"{path.resolve().as_uri()}?mode=ro" + ("&immutable=1" if immutable else "")
    try:
        conn = sqlite3.connect(uri, uri=True, check_same_thread=False)
    except sqlite3.Error as exc:
        raise KnowledgeBaseError(f"cannot open terms database: {exc}") from exc
    with closing(conn):
        rows = sorted(
            tuple(str(v) for v in row)
            for row in conn.execute(
                "SELECT category, source_file, source_id, text_key, zh, en, pinyin, pinyin_abbrev FROM terms"
            )
        )
    payload = json.dumps(
        ("wuwaterm-review-dictionary-v1", rows),
        ensure_ascii=False, allow_nan=False, separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _as_trust_tier(value: str) -> TrustTier:
    if value in TRUST_TIERS:
        return cast(TrustTier, value)
    raise KnowledgeBaseError(f"invalid trust_tier in knowledge.db: {value!r}")


@dataclass(slots=True)
class _KeyAccum:
    score: float = 0.0
    best_contrib: float = -1.0
    primary_channel: RetrievalChannel = "fts5_trigram"
    trust_tier: TrustTier | None = None
    spans: set[tuple[int, int]] | None = None
    best_bm25: float | None = None
    probes: set[str] | None = None
    fts_probes: set[str] | None = None
    alias_kinds: set[str] | None = None
    has_exact_entity: bool = False
    has_exact_alias: bool = False
    has_short_ngram: bool = False


class _ThreadReadHandle:
    __slots__ = ("connection", "__weakref__")

    def __init__(self, connection: sqlite3.Connection) -> None:
        self.connection = connection


class KnowledgeBaseReader:
    """Read-only SQLite-native retriever bound to a specific ``terms.db`` revision."""

    def __init__(self, db_path: str | Path, *, expected_terms_db_revision: str) -> None:
        if not expected_terms_db_revision or not expected_terms_db_revision.strip():
            raise KnowledgeBaseError("expected_terms_db_revision must be non-empty")
        self._db_path = Path(db_path)
        self._expected_terms_db_revision = expected_terms_db_revision.strip()
        self._state_lock = threading.Lock()
        self._handles: dict[int, weakref.ReferenceType[_ThreadReadHandle]] = {}
        self._thread_handle = threading.local()
        self._active_sessions = 0
        self._closed = False
        self._sonata_piece_by_entity: dict[str, int] | None = None
        self._entity_elements: dict[str, frozenset[str]] | None = None
        self._has_structured_tables = False
        try:
            with self.session():
                self._metadata = self._load_and_validate_metadata()
        except Exception:
            self.close()
            raise

    def _session_depth(self) -> int:
        depth: int = getattr(self._thread_handle, "depth", 0)
        return depth

    def _live_handles_locked(self) -> list[_ThreadReadHandle]:
        live: list[_ThreadReadHandle] = []
        for key in list(self._handles):
            handle = self._handles[key]()
            if handle is None:
                del self._handles[key]
            else:
                live.append(handle)
        return live

    @property
    def _conn(self) -> sqlite3.Connection:
        handle: _ThreadReadHandle | None = getattr(self._thread_handle, "handle", None)
        if handle is not None:
            return handle.connection
        with self._state_lock:
            if self._closed and not self._session_depth():
                raise KnowledgeBaseError("knowledge base reader is closed")
            self._live_handles_locked()
            handle = _ThreadReadHandle(connect_knowledge_db_read_only(self._db_path))
            self._handles[id(handle)] = weakref.ref(handle)
            weakref.finalize(handle, _close_quietly, handle.connection)
            self._thread_handle.handle = handle
        return handle.connection

    @property
    def _live_handle_count(self) -> int:
        with self._state_lock:
            return len(self._live_handles_locked())

    @contextmanager
    def session(self) -> Iterator[None]:
        with self._state_lock:
            if self._closed:
                raise KnowledgeBaseError("knowledge base reader is closed")
            self._thread_handle.depth = self._session_depth() + 1
            self._active_sessions += 1
        try:
            yield
        finally:
            with self._state_lock:
                depth = self._session_depth()
                if depth:
                    self._thread_handle.depth = depth - 1
                self._active_sessions -= 1
                handles: list[_ThreadReadHandle] = (
                    self._teardown_locked() if (not self._active_sessions and self._closed) else []
                )
            for h in handles:
                _close_quietly(h.connection)

    def _teardown_locked(self) -> list[_ThreadReadHandle]:
        self._sonata_piece_by_entity = None
        self._entity_elements = None
        handles = self._live_handles_locked()
        self._handles.clear()
        self._thread_handle = threading.local()
        return handles

    def close(self) -> None:
        with self._state_lock:
            self._closed = True
            if self._active_sessions:
                return
            handles = self._teardown_locked()
        for h in handles:
            _close_quietly(h.connection)

    def __enter__(self) -> KnowledgeBaseReader:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def _load_and_validate_metadata(self) -> dict[str, str]:
        try:
            rows = self._conn.execute("SELECT key, value FROM kb_metadata ORDER BY key").fetchall()
        except sqlite3.Error as exc:
            raise KnowledgeBaseError(f"failed reading kb_metadata from {self._db_path}: {exc}") from exc
        metadata = {str(row["key"]): str(row["value"]) for row in rows}
        if (schema_version := metadata.get("kb_schema_version")) != KB_SCHEMA_VERSION:
            raise KnowledgeBaseError(
                f"unsupported kb_schema_version: expected {KB_SCHEMA_VERSION!r}, got {schema_version!r}"
            )
        if (actual_rev := metadata.get("terms_db_revision")) != self._expected_terms_db_revision:
            raise KnowledgeBaseRevisionMismatchError(
                f"terms_db_revision mismatch (fail-closed): expected {self._expected_terms_db_revision!r}, got {actual_rev!r}"
            )
        try:
            existing_tables = {
                str(r["name"])
                for r in self._conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
            }
        except sqlite3.Error as exc:
            raise KnowledgeBaseError(f"failed inspecting sqlite_master from {self._db_path}: {exc}") from exc
        if missing := EXPECTED_KB_LOGICAL_TABLES - existing_tables:
            raise KnowledgeBaseError(f"knowledge database is missing required tables: {sorted(missing)!r}")
        has_parallel = EXPECTED_KB_PARALLEL_TABLES <= existing_tables
        if "dialogue_occurrence" in existing_tables and not has_parallel:
            raise KnowledgeBaseError("knowledge database has dialogue_occurrence without its parallel_text owner")
        if (marker := metadata.get(KB_PARALLEL_CORPUS_METADATA_KEY)) is not None:
            if marker not in (KB_PARALLEL_CORPUS_INCLUDED, KB_PARALLEL_CORPUS_ABSENT):
                raise KnowledgeBaseError(f"unsupported {KB_PARALLEL_CORPUS_METADATA_KEY}: {marker!r}")
            if (marker == KB_PARALLEL_CORPUS_INCLUDED) != has_parallel:
                raise KnowledgeBaseError(
                    f"{KB_PARALLEL_CORPUS_METADATA_KEY}={marker!r} disagrees with the knowledge database table set"
                )
        present_structured = EXPECTED_KB_STRUCTURED_TABLES & existing_tables
        if present_structured and present_structured != EXPECTED_KB_STRUCTURED_TABLES:
            raise KnowledgeBaseError(
                f"knowledge database has an incomplete structured table set: "
                f"{sorted(EXPECTED_KB_STRUCTURED_TABLES - present_structured)!r} missing"
            )
        self._has_structured_tables = bool(present_structured)
        self._has_atomic_tables = "kb_atomic_facts" in existing_tables
        return metadata

    @property
    def has_structured_tables(self) -> bool:
        return self._has_structured_tables

    @property
    def metadata(self) -> dict[str, str]:
        return dict(self._metadata)

    def source_provenance(self) -> KnowledgeSourceProvenance:
        return KnowledgeSourceProvenance(
            source_profile=self._metadata.get("source_profile"),
            source_commit=self._metadata.get("source_commit"),
            source_game_version=self._metadata.get("source_game_version"),
            source_resource_version=self._metadata.get("source_resource_version"),
            source_changelist=self._metadata.get("source_changelist"),
            terms_db_revision=self._metadata["terms_db_revision"],
        )

    def entity_count(self) -> int:
        row = self._conn.execute("SELECT COUNT(*) FROM kb_entities").fetchone()
        return int(row[0]) if row is not None else 0

    def translation_lexicon(self) -> Iterator[tuple[bool, GlossarySense]]:
        """Yield ``(english_source, sense)`` under the caller's pinned read session."""
        linked: set[str] = set()
        dossier_pronouns_by_pair: dict[tuple[str, str], set[str]] = {}
        dossier_entries: list[tuple[str, str, str]] = []
        if self._has_structured_tables:
            linked.update(
                row[0]
                for row in self._conn.execute(
                    "SELECT DISTINCT entity_id FROM kb_surface_prior "
                    "WHERE field_family='loading_tip' AND linked_count > 0"
                )
            )
            for eid, name_zh, name_en, pronoun in self._conn.execute(
                "SELECT entity_id, name_zh, name_en, pronoun FROM kb_dossiers "
                "WHERE entity_type = 'resonator' AND pronoun != ''"
            ):
                p = str(pronoun).strip().lower()
                if p not in _VALID_DOSSIER_PRONOUNS:
                    continue
                zh = str(name_zh).strip()
                en = str(name_en).strip()
                if not zh or not en:
                    continue
                pair_key = (fold_hant(zh), en.casefold())
                dossier_pronouns_by_pair.setdefault(pair_key, set()).add(p)
                dossier_entries.append((str(eid), zh, en))
        unique_dossier_pronoun: dict[tuple[str, str], str] = {
            pair: next(iter(ps))
            for pair, ps in dossier_pronouns_by_pair.items()
            if len(ps) == 1
        }
        emitted_pronoun_pairs: set[tuple[str, str]] = set()
        entities: dict[str, tuple[str, str, str]] = {}
        for eid, kind, zh, en, en_norm, tier in self._conn.execute(
            "SELECT entity_id, entity_type, zh, en, en_norm, trust_tier FROM kb_entities "
            "WHERE entity_type NOT IN ('echo_skill', 'cv', 'plot_quest', 'combat_actor')"
        ):
            if not entity_policy(kind, tier).profile_eligible or (kind == "lore_tip" and eid not in linked):
                continue
            entities[eid] = kind, zh, en
            zh_note = ""
            if kind == "resonator":
                pair_key = (fold_hant(zh), en.casefold())
                if pronoun := unique_dossier_pronoun.get(pair_key):
                    zh_note = f"官方代词 {pronoun}"
                    emitted_pronoun_pairs.add(pair_key)
            yield False, GlossarySense(zh, en, kind, entity_id=eid, trust_tier=tier, note=zh_note)
            if en_norm:
                yield True, GlossarySense(en, zh, kind, entity_id=eid, trust_tier=tier)
        for eid, zh, en in dossier_entries:
            pair_key = (fold_hant(zh), en.casefold())
            if pair_key in emitted_pronoun_pairs:
                continue
            if pronoun := unique_dossier_pronoun.get(pair_key):
                emitted_pronoun_pairs.add(pair_key)
                yield False, GlossarySense(
                    zh, en, "resonator", entity_id=eid, trust_tier="official_authoritative",
                    note=f"官方代词 {pronoun}",
                )
        if any(kind in ("community_expression", "property") for kind, _, _ in entities.values()):
            for key, zh, en, *options in json.loads(read_community_expressions()):
                eid = f"community:{key}"
                if eid in entities:
                    continue
                direction = options[0] if options else "both"
                if direction not in ("both", "zh_to_en"):
                    continue
                yield False, GlossarySense(zh, en, "community_expression", entity_id=eid, trust_tier="community_curated")
                if direction == "both":
                    yield True, GlossarySense(en, zh, "community_expression", entity_id=eid, trust_tier="community_curated")
        for eid, surface, lang, alias, tier in self._conn.execute(
            "SELECT entity_id, alias_surface, lang, alias_kind, trust_tier "
            "FROM kb_aliases WHERE lang IN ('zh', 'en')"
        ):
            if eid not in entities or (alias.endswith("_ctx") and not alias.startswith("community_")):
                continue
            kind, zh, en = entities[eid]
            english = lang == "en"
            yield english, GlossarySense(
                surface, zh if english else en, kind,
                "玩家常用词" if alias.startswith("community_") else "", eid, tier,
                ambiguous=alias.endswith("_ctx"),
            )
        if self._has_atomic_tables:
            # Sink clean official bilingual titles/NPCs (favor_address) and term:*-verified
            # combat_mechanic pairs into the normal lexicon without injecting <context_notes>.
            term_zh_to_en: dict[str, list[str]] = {}
            term_en_to_zh: dict[str, list[tuple[str, str]]] = {}
            for kind, zh, en in entities.values():
                if kind == "term":
                    szh, sen = strip_corner_brackets(zh), strip_corner_brackets(en)
                    if szh and sen:
                        if sen not in term_zh_to_en.setdefault(szh, []):
                            term_zh_to_en[szh].append(sen)
                        for form in (sen, *plural_forms(sen)):
                            b = term_en_to_zh.setdefault(form.casefold(), [])
                            if (szh, sen) not in b:
                                b.append((szh, sen))
            for cat, ftext, szh, sen in self._conn.execute(
                "SELECT category, fact_text, subject_zh, subject_en FROM kb_atomic_facts "
                "WHERE category IN ('favor_address', 'combat_mechanic')"
            ):
                if cat == "favor_address":
                    zh_notes: list[str] = []
                    en_notes: list[str] = []
                    if pm := re.search(r"代词为「([^」]+)」\(([^()]+)\)", ftext):
                        zh_notes.append(f"官方中文代词用「{pm.group(1).strip()}」")
                        en_notes.append(f"official English pronoun: {pm.group(2).strip()}")
                    tzh = ten = ""
                    if m := re.search(r"称.+?为「([^」]+)」\(([^()]+)\)", ftext):
                        raw_zh, raw_en = m.group(1).strip(), m.group(2).strip()
                        if szh and sen and szh not in raw_zh:
                            tzh, ten = f"{szh}{raw_zh}", f"{raw_en} {sen}"
                            en_notes.append(f"official title: {raw_zh}={raw_en}")
                            zh_notes.append(f"官方称谓: {raw_en}={raw_zh}")
                        else:
                            tzh, ten = raw_zh, raw_en
                            en_notes.append(f"official address: {raw_zh}={raw_en}")
                            zh_notes.append(f"官方称谓: {raw_en}={raw_zh}")
                    elif (m := re.search(r"职称:([^():]+)\(([^()]+)\)", ftext)) and szh and sen:
                        title_zh, title_en = m.group(1).strip(), m.group(2).strip()
                        tzh, ten = f"{szh}{title_zh}", f"{title_en} {sen}"
                        en_notes.append(f"official title: {title_zh}={title_en}")
                        zh_notes.append(f"官方职称: {title_en}={title_zh}")
                    if szh and sen:
                        eid = f"fact_npc:{szh}:{sen}"
                        yield False, GlossarySense(
                            szh, sen, "mentioned_npc", "角色/说话人", eid, "official_derived",
                            note="; ".join(en_notes),
                        )
                        yield True, GlossarySense(
                            sen, szh, "mentioned_npc", "角色/说话人", eid, "official_derived",
                            note="; ".join(zh_notes),
                        )
                    if tzh and ten:
                        eid = f"fact_title:{tzh}:{ten}"
                        dossier_p = unique_dossier_pronoun.get((fold_hant(szh), sen.casefold())) if szh and sen else None
                        title_en_note = f"官方代词 {dossier_p}" if dossier_p else ""
                        yield False, GlossarySense(
                            tzh, ten, "character_title", "角色/说话人", eid, "official_derived",
                            note=title_en_note,
                        )
                        yield True, GlossarySense(ten, tzh, "character_title", "角色/说话人", eid, "official_derived")
                elif "战斗机制：" in ftext:
                    # Emit either term:*-verified singular pairs or unconflicted kb_atomic_facts mechanics.
                    for part in ftext.partition("战斗机制：")[2].split(" / "):
                        if not (m := re.fullmatch(r"(.+?)\(([^()]+)\)", part.strip())):
                            continue
                        pzh, pen = m.group(1).strip(), m.group(2).strip()
                        pen_cf = pen.casefold()
                        zh_t, en_o = term_zh_to_en.get(pzh, ()), term_en_to_zh.get(pen_cf, ())
                        zh_bad = bool(zh_t) and pen_cf not in {f.casefold() for t in zh_t for f in (t, *plural_forms(t))}
                        en_bad = bool(en_o) and pzh not in {z for z, _ in en_o}
                        pairs: list[tuple[str, str]] = []
                        if not zh_bad and not en_bad:
                            # Normalize plural mechanic spellings (e.g. 符文/Runes) back to the official singular term:*.
                            canonical_en = next(
                                (t for t in zh_t if pen_cf in {f.casefold() for f in (t, *plural_forms(t))}),
                                pen,
                            )
                            pairs.append((pzh, canonical_en))
                        else:
                            if zh_bad and len(zh_t) == 1:
                                pairs.append((pzh, zh_t[0]))
                            if zh_bad and en_bad and len(en_o) == 1 and en_o[0] not in pairs:
                                pairs.append(en_o[0])
                        for cz, ce in pairs:
                            eid = f"fact_mech:{cz}:{ce}"
                            yield False, GlossarySense(cz, ce, "core_term", entity_id=eid, trust_tier="official_derived")
                            yield True, GlossarySense(ce, cz, "core_term", entity_id=eid, trust_tier="official_derived")
        if not self._has_structured_tables:
            return
        for zh, en in self._conn.execute("SELECT surface_zh, en_norm FROM kb_senses WHERE key_family='Camera'"):
            yield True, GlossarySense(en, zh, "camera", entity_id=f"camera:{zh}:{en}", trust_tier="official_derived")
        for zh, en in self._conn.execute("SELECT phrase_zh, phrase_en FROM kb_phrases WHERE support >= 25 AND dice >= 0.75"):
            eid = f"official_phrase:{zh}:{en}"
            yield False, GlossarySense(zh, en, "official_phrase", entity_id=eid, trust_tier="official_derived")
            if en and en[0].isupper():
                yield True, GlossarySense(en, zh, "official_phrase", entity_id=eid, trust_tier="official_derived")

    def _get_sonata_piece_map(self) -> dict[str, int]:
        if self._sonata_piece_by_entity is None:
            loaded: dict[str, int] = {}
            for row in self._conn.execute(
                "SELECT src_entity_id, dst_entity_id FROM kb_relations WHERE relation_type = 'same_sonata_group'"
            ):
                loaded[str(row[0])] = 2
                loaded[str(row[1])] = 5
            self._sonata_piece_by_entity = loaded
        return self._sonata_piece_by_entity

    def _get_entity_element_map(self) -> dict[str, frozenset[str]]:
        if self._entity_elements is None:
            grouped: dict[str, set[str]] = {}
            for row in self._conn.execute(
                "SELECT src_entity_id, dst_entity_id FROM kb_relations WHERE relation_type = 'has_element'"
            ):
                grouped.setdefault(str(row[0]), set()).add(str(row[1]))
            self._entity_elements = {eid: frozenset(elems) for eid, elems in grouped.items()}
        return self._entity_elements

    def _disambiguation_bonus(
        self, *, entity_id: str, entity_type: str, zh: str, en: str,
        entity_trust_tier: str, match_trust_tier: str, context_gloss: str,
        cues: _QueryDisambiguationCues,
    ) -> float:
        bonus = _ENTITY_TRUST_BONUS.get(entity_trust_tier, 0.0) + _MATCH_TRUST_BONUS.get(match_trust_tier, 0.0)
        policy = entity_policy(entity_type, entity_trust_tier)
        if cues.weapon:
            if policy.match_weapon_subtype:
                if cues.weapon_subtypes:
                    sub = infer_weapon_subtype(entity_id, zh, en)
                    bonus += 0.0105 if sub in cues.weapon_subtypes else (0.0045 if sub is None else 0.0)
                else:
                    bonus += 0.0045
            else:
                bonus += policy.weapon_bonus
        if cues.resonator:
            bonus += policy.resonator_bonus
        if cues.echo_boss:
            bonus += policy.echo_boss_bonus
        if cues.area_country:
            bonus += policy.place_bonus
        if policy.match_sonata_pieces:
            if cues.sonata_general:
                bonus += 0.0030
            piece = self._get_sonata_piece_map().get(entity_id)
            if (piece == 2 and cues.sonata_2pc and not cues.sonata_5pc) or (
                piece == 5 and cues.sonata_5pc and not cues.sonata_2pc
            ):
                bonus += 0.0060
            elif piece == 5 and not cues.sonata_2pc:
                bonus += 0.0020
        if cues.elements:
            if policy.has_element_relation:
                if (elems := self._get_entity_element_map().get(entity_id)) and (elems & cues.elements):
                    bonus += 0.0045
            elif policy.match_sonata_pieces and context_gloss:
                gloss_cf = context_gloss.casefold()
                if any(zh_c in context_gloss or en_c in gloss_cf for zh_c, en_c in cues.element_labels):
                    bonus += 0.0035
        return bonus

    def query_surface_prior(self, surface: str, *, script: str | None = None) -> tuple[SurfacePrior, ...]:
        if not self._has_structured_tables or not surface or not surface.strip():
            return ()
        cleaned = surface.strip()
        return tuple(self._load_surface_priors({cleaned}, script=script).get(cleaned.casefold(), ()))

    def _load_surface_priors(
        self, surfaces: Collection[str], *, script: str | None = None
    ) -> dict[str, tuple[SurfacePrior, ...]]:
        if not surfaces:
            return {}
        resolved_script = normalize_kb_script(script)
        grouped: dict[str, list[SurfacePrior]] = {}
        for chunk in _iter_chunks(sorted({s for s in surfaces if s}), _SQL_IN_CHUNK):
            ph = ",".join("?" for _ in chunk)
            clause = " AND script = ?" if resolved_script is not None else ""
            params: list[object] = [*chunk, resolved_script] if resolved_script is not None else list(chunk)
            for row in self._conn.execute(
                f"SELECT surface, script, entity_id, field_family, linked_count, total_count, prior "
                f"FROM kb_surface_prior WHERE surface IN ({ph}){clause} "
                "ORDER BY surface, total_count DESC, prior DESC, field_family, entity_id",
                params,
            ):
                grouped.setdefault(str(row[0]).casefold(), []).append(
                    SurfacePrior(str(row[0]), str(row[1]), str(row[2]), str(row[3]), int(row[4]), int(row[5]), float(row[6]))
                )
        return {s: tuple(items) for s, items in grouped.items()}

    def is_negative_shield(self, surface: str, *, script: str | None = None) -> NegativeShield:
        return decide_surface_shield(self.query_surface_prior(surface, script=script))

    def _query_exact_aliases(
        self, text: str
    ) -> tuple[list[tuple[str, str, TrustTier, tuple[tuple[int, int], ...], str | None]], dict[str, sqlite3.Row]]:
        supplements: dict[str, sqlite3.Row] = {}
        probe_spans = extract_alias_probes(text)
        probes = list(probe_spans)
        hits: list[tuple[str, str, TrustTier, tuple[tuple[int, int], ...], str | None]] = []
        seen: set[tuple[str, str]] = set()
        for i, chunk in enumerate(_iter_chunks(probes, _SQL_IN_CHUNK)):
            ph = ",".join("?" for _ in chunk)
            for row in self._conn.execute(
                f"SELECT entity_id, alias_surface, alias_norm, alias_kind, trust_tier "
                f"FROM kb_aliases WHERE alias_norm IN ({ph}) AND lock_eligible = 0 "
                f"ORDER BY {_TRUST_TIER_ORDER_SQL}, LENGTH(alias_surface) DESC, entity_id, alias_surface",
                chunk,
            ):
                key = (str(row[0]), str(row[1]))
                if key not in seen:
                    seen.add(key)
                    hits.append((key[0], key[1], _as_trust_tier(str(row[4])), tuple(sorted(probe_spans.get(str(row[2]), ()))), str(row[3])))

            extra, params = "", [*chunk, *chunk]
            if i == 0 and _SUPPLEMENT_TYPES:
                kinds = ",".join("?" for _ in _SUPPLEMENT_TYPES)
                extra = f"OR (entity_type IN ({kinds}) AND (instr(?, zh_norm) OR instr(?, en_norm))) "
                norm = normalize_text(text)
                params.extend((*_SUPPLEMENT_TYPES, norm, norm))
            chunk_set = set(chunk)
            for row in self._conn.execute(
                f"SELECT entity_id, entity_type, zh, en, zh_norm, en_norm, trust_tier "
                f"FROM kb_entities WHERE zh_norm IN ({ph}) OR en_norm IN ({ph}) "
                f"{extra}ORDER BY {_TRUST_TIER_ORDER_SQL}, entity_id",
                params,
            ):
                if entity_policy(row["entity_type"]).late_supplement:
                    supplements[row["entity_id"]] = row
                    continue
                zh_norm = str(row["zh_norm"])
                surface, matched_norm = (
                    (str(row["zh"]), zh_norm) if zh_norm in chunk_set else (str(row["en"]), str(row["en_norm"]))
                )
                key = (str(row["entity_id"]), surface)
                if key not in seen:
                    seen.add(key)
                    hits.append((key[0], surface, _as_trust_tier(str(row["trust_tier"])), tuple(sorted(probe_spans.get(matched_norm, ()))), None))
        return hits, supplements

    def _query_short_ngrams(self, text: str) -> list[tuple[str, str, tuple[tuple[int, int], ...]]]:
        bigrams, unigrams = extract_short_ngram_probes(text)
        hits: list[tuple[str, str, tuple[tuple[int, int], ...]]] = []
        seen: set[tuple[str, str]] = set()
        for ngram_len, bucket in ((2, bigrams), (1, unigrams)):
            for chunk in _iter_chunks(list(bucket), _SQL_IN_CHUNK):
                ph = ",".join("?" for _ in chunk)
                for row in self._conn.execute(
                    f"SELECT ngram, entity_id, surface FROM kb_short_ngrams "
                    f"WHERE ngram_len = ? AND ngram IN ({ph}) ORDER BY entity_id, surface",
                    [ngram_len, *chunk],
                ):
                    key = (str(row[1]), str(row[2]))
                    if key not in seen:
                        seen.add(key)
                        hits.append((key[0], key[1], tuple(sorted(bucket.get(str(row[0]), ())))))
        return hits

    def _execute_fts_tier_batch(
        self,
        probe_queries: Sequence[tuple[int, str]],
        *,
        per_probe_limit: int,
        categories: frozenset[str] | None = None,
        include_gloss: bool = False,
    ) -> dict[int, tuple[tuple[float, str, int, str, str, str, str], ...]]:
        """Run bounded SQLite FTS5 ``bm25()`` queries, stopping at ``per_probe_limit`` distinct entities."""
        if not probe_queries or per_probe_limit <= 0:
            return {}
        cols = (
            "kb_fts_trigram.rowid, kb_fts_trigram.entity_id, kb_fts_trigram.surface, "
            "kb_fts_trigram.zh, kb_fts_trigram.en, "
            + ("kb_fts_trigram.context_gloss" if include_gloss else "''")
            + ", bm25(kb_fts_trigram) AS r"
        )
        cats = sorted(categories) if categories else []
        if cats:
            ph = ", ".join("?" for _ in cats)
            sql = (
                f"SELECT {cols} FROM kb_fts_trigram "
                "JOIN kb_entities ON kb_entities.entity_id = kb_fts_trigram.entity_id "
                f"WHERE kb_fts_trigram MATCH ? AND kb_entities.entity_type IN ({ph}) "
                "ORDER BY r ASC, kb_fts_trigram.entity_id ASC, kb_fts_trigram.rowid ASC"
            )
        else:
            sql = (
                f"SELECT {cols} FROM kb_fts_trigram WHERE kb_fts_trigram MATCH ? "
                "ORDER BY r ASC, entity_id ASC, rowid ASC"
            )
        cache: dict[str, tuple[tuple[float, str, int, str, str, str, str], ...]] = {}
        by_probe: dict[int, tuple[tuple[float, str, int, str, str, str, str], ...]] = {}
        with closing(self._conn.cursor()) as cursor:
            cursor.row_factory = None
            for probe_idx, fts_query in probe_queries:
                if (cached := cache.get(fts_query)) is not None:
                    if cached:
                        by_probe[probe_idx] = cached
                    continue
                kept: list[tuple[float, str, int, str, str, str, str]] = []
                seen_eids: set[str] = set()
                try:
                    for rowid, eid, surface, zh, en, gloss, rank_score in cursor.execute(sql, [fts_query, *cats]):
                        if eid in seen_eids:
                            continue
                        seen_eids.add(eid)
                        kept.append((float(rank_score), eid, int(rowid), str(surface), str(zh), str(en), str(gloss)))
                        if len(kept) >= per_probe_limit:
                            break
                except sqlite3.OperationalError as exc:
                    msg = str(exc)
                    if msg != "unterminated string" and not msg.startswith("fts5: syntax error"):
                        raise
                    cache[fts_query] = ()
                    continue
                top = tuple(kept)
                cache[fts_query] = top
                if top:
                    by_probe[probe_idx] = top
        return by_probe

    def _highlight_column(self, rowid: int, col_idx: int, fts_query: str) -> str:
        row = self._conn.execute(
            f"SELECT highlight(kb_fts_trigram, {col_idx}, ?, ?) "
            "FROM kb_fts_trigram WHERE kb_fts_trigram MATCH ? AND rowid = ?",
            (FTS_HIGHLIGHT_OPEN, FTS_HIGHLIGHT_CLOSE, fts_query, rowid),
        ).fetchone()
        return str(row[0]) if row is not None else ""

    def _classify_fts_latin_column(
        self, rowid: int, col_idx: int, col_text: str, fts_query: str, probe_raw: str
    ) -> Literal["full", "prefix", "none"]:
        spans = find_case_insensitive_spans(col_text, probe_raw)
        if spans is None:
            return classify_latin_probe_column_match(col_text, self._highlight_column(rowid, col_idx, fts_query), probe_raw)
        return classify_latin_probe_spans(col_text, spans, probe_raw)

    def _query_fts_batched(
        self,
        text: str,
        extracted: list[tuple[str, tuple[tuple[int, int], ...]]],
        *,
        per_probe_limit: int,
        existing_tier0_entities: set[str],
        categories: frozenset[str] | None = None,
    ) -> list[tuple[str, str, int, tuple[tuple[int, int], ...], float, tuple[str, ...]]]:
        """Run native SQLite FTS5 ``bm25()`` Tier-0 (names) and Tier-1 (gloss) retrieval."""
        if not extracted:
            return []
        tier0_queries = [(i, f"{{surface zh en}} : {quote_fts5_phrase(p.lower() if p.isascii() else p)}") for i, (p, _) in enumerate(extracted)]
        tier1_queries = [(i, f"context_gloss : {quote_fts5_phrase(p.lower() if p.isascii() else p)}") for i, (p, _) in enumerate(extracted)]
        tier0_matches = self._execute_fts_tier_batch(tier0_queries, per_probe_limit=per_probe_limit, categories=categories, include_gloss=False)
        tier1_matches = self._execute_fts_tier_batch(tier1_queries, per_probe_limit=per_probe_limit, categories=categories, include_gloss=True)

        cjk_query = has_cjk(text)
        prefix_only_ok = is_short_typed_query(text)
        scored: dict[tuple[str, str, int], float] = {}
        hit_spans: dict[tuple[str, str, int], set[tuple[int, int]]] = {}
        hit_probes: dict[tuple[str, str, int], set[str]] = {}
        pending_prefix: dict[tuple[str, str, int], tuple[float, set[tuple[int, int]], set[str]]] = {}

        def record(key: tuple[str, str, int], rank: float, spans: Collection[tuple[int, int]], probes: Collection[str]) -> None:
            if key not in scored or rank < scored[key]:
                scored[key] = rank
            hit_spans.setdefault(key, set()).update(spans)
            hit_probes.setdefault(key, set()).update(probes)

        for probe_idx, matched in tier0_matches.items():
            probe_raw, probe_spans = extracted[probe_idx]
            is_latin = not has_cjk(probe_raw)
            fts_q = tier0_queries[probe_idx][1]
            for rank_score, entity_id, rowid, surface, zh, en, _gloss in matched:
                matched_surface: str | None = None
                match_kind: Literal["full", "prefix"] = "full"
                if is_latin:
                    for col_idx, col_text in ((1, surface), (2, zh), (3, en)):
                        kind = self._classify_fts_latin_column(rowid, col_idx, col_text, fts_q, probe_raw)
                        if kind != "none":
                            matched_surface, match_kind = col_text, kind
                            break
                    if matched_surface is None:
                        continue
                else:
                    for col_idx, col_text in ((1, surface), (2, zh), (3, en)):
                        spans = find_case_insensitive_spans(col_text, probe_raw)
                        if (len(self._highlight_column(rowid, col_idx, fts_q)) > len(col_text)) if spans is None else bool(spans):
                            matched_surface = col_text
                            break
                    matched_surface = matched_surface or surface

                key = (entity_id, matched_surface, 0)
                if match_kind == "prefix" and not prefix_only_ok:
                    prev = pending_prefix.get(key)
                    if prev is None:
                        pending_prefix[key] = (rank_score, set(probe_spans), {probe_raw})
                    else:
                        prev_rank, p_spans, p_probes = prev
                        p_spans.update(probe_spans)
                        p_probes.add(probe_raw)
                        if rank_score < prev_rank:
                            pending_prefix[key] = (rank_score, p_spans, p_probes)
                else:
                    record(key, rank_score, probe_spans, (probe_raw,))

        for key, (rank_score, p_spans, p_probes) in pending_prefix.items():
            if len(p_probes | hit_probes.get(key, set())) > 1:
                record(key, rank_score, p_spans, p_probes)

        tier0_entities = existing_tier0_entities | {eid for eid, _, _ in scored}
        for probe_idx, matched in tier1_matches.items():
            probe_raw, probe_spans = extracted[probe_idx]
            is_latin = not has_cjk(probe_raw)
            fts_q = tier1_queries[probe_idx][1]
            for rank_score, entity_id, rowid, surface, zh, en, context_gloss in matched:
                if entity_id in tier0_entities:
                    continue
                if is_latin and self._classify_fts_latin_column(rowid, 4, context_gloss, fts_q, probe_raw) == "none":
                    continue
                matched_surface = zh if is_single_cjk_char(zh) else (zh if (cjk_query and zh) else (en or surface))
                record((entity_id, matched_surface, 1), rank_score, probe_spans, (probe_raw,))

        return [
            (
                eid, surface, tier_rank,
                tuple(sorted(hit_spans.get((eid, surface, tier_rank), ()))),
                best_bm25,
                tuple(sorted(hit_probes.get((eid, surface, tier_rank), ()))),
            )
            for (eid, surface, tier_rank), best_bm25 in sorted(
                scored.items(), key=lambda item: (item[0][2], item[1], item[0][0], item[0][1])
            )
        ]

    # --- Native SQLite 1-hop kb_relations disambiguation & neighbor expansion ---

    def _resolve_graph_anchors(
        self, derived_ids: set[str], anchor_surfaces: Collection[str]
    ) -> frozenset[str]:
        """Resolve high-confidence anchor entity IDs participating in ``kb_relations``."""
        candidate_ids = set(derived_ids)
        norms = sorted({n for s in anchor_surfaces if (n := _normalized_anchor_surface(s)) is not None})
        for chunk in _iter_chunks(norms, _SQL_IN_CHUNK):
            ph = ",".join("?" for _ in chunk)
            for row in self._conn.execute(
                f"SELECT entity_id FROM kb_entities WHERE zh_norm IN ({ph}) OR en_norm IN ({ph}) "
                f"UNION SELECT entity_id FROM kb_aliases "
                f"WHERE lock_eligible = 0 AND trust_tier != 'community_curated' "
                f"AND alias_kind NOT LIKE '%\\_ctx' ESCAPE '\\' AND alias_norm IN ({ph})",
                [*chunk, *chunk, *chunk],
            ):
                candidate_ids.add(str(row[0]))
        if not candidate_ids:
            return frozenset()
        active: set[str] = set()
        for chunk in _iter_chunks(sorted(candidate_ids), _SQL_IN_CHUNK):
            ph = ",".join("?" for _ in chunk)
            for row in self._conn.execute(
                f"SELECT src_entity_id FROM kb_relations WHERE src_entity_id IN ({ph}) AND src_entity_id != dst_entity_id "
                f"UNION SELECT dst_entity_id FROM kb_relations WHERE dst_entity_id IN ({ph}) AND src_entity_id != dst_entity_id",
                [*chunk, *chunk],
            ):
                active.add(str(row[0]))
        return frozenset(active)

    def _query_relation_degrees(self, entity_ids: Collection[str]) -> dict[str, int]:
        """Compute distinct-edge undirected incidence degrees for ``entity_ids`` directly in SQLite."""
        ordered = sorted(set(entity_ids))
        if not ordered:
            return {}
        degrees: dict[str, int] = {}
        for chunk in _iter_chunks(ordered, _SQL_IN_CHUNK):
            ph = ",".join("?" for _ in chunk)
            for row in self._conn.execute(
                f"WITH edges AS ("
                f"  SELECT DISTINCT src_entity_id, relation_type, dst_entity_id FROM kb_relations "
                f"  WHERE src_entity_id != dst_entity_id AND (src_entity_id IN ({ph}) OR dst_entity_id IN ({ph}))"
                f") "
                f"SELECT eid, COUNT(*) FROM ("
                f"  SELECT src_entity_id AS eid FROM edges WHERE src_entity_id IN ({ph}) "
                f"  UNION ALL "
                f"  SELECT dst_entity_id AS eid FROM edges WHERE dst_entity_id IN ({ph})"
                f") GROUP BY eid",
                [*chunk, *chunk, *chunk, *chunk],
            ):
                degrees[str(row[0])] = int(row[1])
        return degrees

    def _boost_candidates_sql(
        self,
        text: str,
        candidates: Sequence[DomainKnowledgeCandidate],
        *,
        anchor_surfaces: Collection[str] = (),
        boost_per_anchor: float = DEFAULT_GRAPH_BOOST_PER_ANCHOR,
        max_boost: float = DEFAULT_MAX_GRAPH_BOOST,
    ) -> tuple[GraphBoostOutcome, dict[str, tuple[str, ...]]]:
        """Degree-damped 1-hop ``JOIN kb_relations`` boost directly against SQLite."""
        cand_tuple = tuple(candidates)
        if not text or not cand_tuple:
            return _empty_graph_outcome(cand_tuple), {}
        cand_ids = sorted({c.entity_id for c in cand_tuple})
        if not anchor_surfaces and len(cand_ids) <= 1:
            return _empty_graph_outcome(cand_tuple), {}
        derived_ids = {c.entity_id for c in cand_tuple if _is_high_confidence_candidate_anchor(text, c)}
        if not derived_ids and not anchor_surfaces:
            return _empty_graph_outcome(cand_tuple), {}
        resolved_anchors = (
            self._resolve_graph_anchors(derived_ids, anchor_surfaces)
            if anchor_surfaces
            else frozenset(derived_ids)
        )
        if not resolved_anchors:
            return _empty_graph_outcome(cand_tuple), {}

        anchor_list = sorted(resolved_anchors)
        links_by_cand: dict[str, list[tuple[str, str]]] = {}
        for c_chunk in _iter_chunks(cand_ids, _SQL_IN_CHUNK):
            ph_c = ",".join("?" for _ in c_chunk)
            for a_chunk in _iter_chunks(anchor_list, _SQL_IN_CHUNK):
                ph_a = ",".join("?" for _ in a_chunk)
                for row in self._conn.execute(
                    f"SELECT r.src_entity_id, r.dst_entity_id, e.zh, e.en FROM kb_relations r "
                    f"JOIN kb_entities e ON e.entity_id = r.dst_entity_id "
                    f"WHERE r.src_entity_id IN ({ph_c}) AND r.dst_entity_id IN ({ph_a}) AND r.src_entity_id != r.dst_entity_id "
                    f"UNION "
                    f"SELECT r.dst_entity_id, r.src_entity_id, e.zh, e.en FROM kb_relations r "
                    f"JOIN kb_entities e ON e.entity_id = r.src_entity_id "
                    f"WHERE r.dst_entity_id IN ({ph_c}) AND r.src_entity_id IN ({ph_a}) AND r.src_entity_id != r.dst_entity_id "
                    f"ORDER BY 1, 2",
                    [*c_chunk, *a_chunk, *c_chunk, *a_chunk],
                ):
                    links_by_cand.setdefault(str(row[0]), []).append((str(row[1]), str(row[2]) or str(row[3])))

        if not links_by_cand:
            return GraphBoostOutcome(cand_tuple, resolved_anchors, frozenset(), 0), {}

        involved_ids = set(links_by_cand) | {aid for items in links_by_cand.values() for aid, _ in items}
        degrees = self._query_relation_degrees(involved_ids)
        boosted: list[DomainKnowledgeCandidate] = []
        boosted_ids: set[str] = set()
        connected_anchors: dict[str, tuple[str, ...]] = {}
        triggered = 0

        for cand in cand_tuple:
            if cand.lock_eligible is not False:
                continue
            if is_single_cjk_char(cand.source_surface) and not _has_non_ordinary_single_cjk_occurrence(text, cand.source_surface):
                boosted.append(cand)
                continue
            if is_single_latin_word(cand.source_surface) and cand.matched_source_spans and all(
                text[a:b].islower() for a, b in cand.matched_source_spans
            ):
                boosted.append(cand)
                continue
            links = links_by_cand.get(cand.entity_id)
            if not links:
                boosted.append(cand)
                continue
            cand_deg = degrees.get(cand.entity_id, 0)
            boost = min(
                sum(boost_per_anchor / math.log2(2 + max(0, max(degrees.get(aid, 0), cand_deg) - 4)) for aid, _ in links),
                max_boost,
            )
            labels = [lbl for _, lbl in links if lbl]
            anchor_ids = tuple(sorted({aid for aid, _ in links}))
            connected_anchors[cand.entity_id] = anchor_ids
            boosted.append(
                replace(
                    cand,
                    score=float(cand.score) + boost,
                    context_gloss=_append_relation_gloss(cand.context_gloss, labels),
                    graph_anchor_count=len(anchor_ids),
                    lock_eligible=False,
                )
            )
            boosted_ids.add(cand.entity_id)
            triggered += 1

        return GraphBoostOutcome(tuple(boosted), resolved_anchors, frozenset(boosted_ids), triggered), connected_anchors

    def _generate_neighbors_sql(
        self,
        text: str,
        candidates: Sequence[DomainKnowledgeCandidate],
        *,
        has_domain_context: bool,
        weapon_subtypes: Collection[str],
        max_per_anchor: int = DEFAULT_NEIGHBOR_MAX_PER_ANCHOR,
        max_total: int = DEFAULT_NEIGHBOR_MAX_TOTAL,
        score_factor: float = DEFAULT_NEIGHBOR_SCORE_FACTOR,
    ) -> tuple[tuple[DomainKnowledgeCandidate, ...], dict[str, tuple[str, ...]]]:
        """Generate bounded 1-hop ``graph_neighbor`` candidates via indexed ``JOIN kb_relations``."""
        if not text or not candidates:
            return (), {}
        active_subtypes = frozenset(weapon_subtypes)
        existing_direct = {
            c.entity_id for c in candidates if c.evidence_tier in ("exact_surface", "exact_alias", "graph_neighbor")
        }
        ordered = sorted(candidates, key=lambda c: (-float(c.score), c.entity_id, c.source_surface))
        seeding: list[DomainKnowledgeCandidate] = []
        seen_seed: set[str] = set()
        for c in ordered:
            if (
                c.entity_id not in seen_seed
                and c.entity_type in _NEIGHBOR_SEED_TYPES
                and c.lock_eligible is False
                and c.evidence_tier in ("exact_surface", "exact_alias")
                and c.trust_tier == "official_authoritative"
                and _is_high_confidence_candidate_anchor(text, c)
                and (has_domain_context or not c.requires_domain_context)
            ):
                seen_seed.add(c.entity_id)
                seeding.append(c)
        if not seeding:
            return (), {}

        direct_scores = [
            float(c.score) for c in candidates
            if c.evidence_tier in ("exact_surface", "exact_alias") and (has_domain_context or not c.requires_domain_context)
        ]
        ceiling = min(direct_scores) * 0.92 if direct_scores else None

        # Fetch whitelisted 1-hop neighbors in bounded chunks (2 * 200 + 8 <= 999 SQL vars).
        seed_ids = [a.entity_id for a in seeding]
        out_ph = ",".join("?" for _ in _NEIGHBOR_OUT_RELS)
        in_ph = ",".join("?" for _ in _NEIGHBOR_IN_RELS)
        edges_by_anchor: dict[str, list[tuple[Literal["out", "in"], str, str, str, str, str, TrustTier, bool]]] = {}
        for chunk in _iter_chunks(seed_ids, _SQL_IN_CHUNK):
            ph = ",".join("?" for _ in chunk)
            for row in self._conn.execute(
                f"SELECT DISTINCT r.src_entity_id, 'out', r.relation_type, e.entity_id, e.entity_type, e.zh, e.en, e.trust_tier "
                f"FROM kb_relations r JOIN kb_entities e ON e.entity_id = r.dst_entity_id "
                f"WHERE r.src_entity_id IN ({ph}) AND r.relation_type IN ({out_ph}) AND r.src_entity_id != r.dst_entity_id "
                f"UNION ALL "
                f"SELECT DISTINCT r.dst_entity_id, 'in', r.relation_type, e.entity_id, e.entity_type, e.zh, e.en, e.trust_tier "
                f"FROM kb_relations r JOIN kb_entities e ON e.entity_id = r.src_entity_id "
                f"WHERE r.dst_entity_id IN ({ph}) AND r.relation_type IN ({in_ph}) AND r.src_entity_id != r.dst_entity_id",
                [*chunk, *_NEIGHBOR_OUT_RELS, *chunk, *_NEIGHBOR_IN_RELS],
            ):
                direction: Literal["out", "in"] = "out" if row[1] == "out" else "in"
                edges_by_anchor.setdefault(str(row[0]), []).append(
                    (direction, str(row[2]), str(row[3]), str(row[4]), str(row[5]), str(row[6]), _as_trust_tier(str(row[7])), True)
                )

        # Unique-parent 1-step fallback for areas lacking a direct ``in_country`` edge.
        fallback_parents: dict[str, str] = {}
        for anchor in seeding:
            if anchor.entity_type != "area":
                continue
            rows = edges_by_anchor.get(anchor.entity_id, ())
            has_country = any(d == "out" and rel == "in_country" and nt == "country" for d, rel, _, nt, *_ in rows)
            parents = list(dict.fromkeys(nid for d, rel, nid, nt, *_ in rows if d == "out" and rel == "child_of_area" and nt == "area"))
            if not has_country and len(parents) == 1:
                fallback_parents[anchor.entity_id] = parents[0]
        if fallback_parents:
            p_ids = sorted(set(fallback_parents.values()))
            parent_countries: dict[str, list[tuple[str, str, str, str, TrustTier]]] = {}
            for p_chunk in _iter_chunks(p_ids, _SQL_IN_CHUNK):
                p_ph = ",".join("?" for _ in p_chunk)
                for row in self._conn.execute(
                    f"SELECT DISTINCT r.src_entity_id, e.entity_id, e.entity_type, e.zh, e.en, e.trust_tier "
                    f"FROM kb_relations r JOIN kb_entities e ON e.entity_id = r.dst_entity_id "
                    f"WHERE r.src_entity_id IN ({p_ph}) AND r.relation_type = 'in_country' AND e.entity_type = 'country'",
                    p_chunk,
                ):
                    parent_countries.setdefault(str(row[0]), []).append(
                        (str(row[1]), str(row[2]), str(row[3]), str(row[4]), _as_trust_tier(str(row[5])))
                    )
            for aid, pid in fallback_parents.items():
                for cid, ctype, czh, cen, ctier in parent_countries.get(pid, ()):
                    edges_by_anchor.setdefault(aid, []).append(("out", "in_country", cid, ctype, czh, cen, ctier, False))

        # (score, nb_info, all_anchor_ids, direct_anchor_ids, anchor_labels, primary_surface)
        aggregated: dict[str, tuple[float, tuple[str, str, str, str, TrustTier], list[str], list[str], list[str], str]] = {}
        for anchor in seeding:
            best_by_nb: dict[str, tuple[int, tuple[str, str, str, str, TrustTier], bool]] = {}
            for direction, rel_type, nb_id, nb_type, nb_zh, nb_en, nb_tier, is_direct in edges_by_anchor.get(anchor.entity_id, ()):
                prio = _NEIGHBOR_GENERATION_RULES.get((anchor.entity_type, rel_type, direction, nb_type))
                if prio is None or nb_id == anchor.entity_id or nb_id in existing_direct:
                    continue
                if active_subtypes and anchor.entity_type == "weapon_passive" and nb_type == "weapon":
                    sub = infer_weapon_subtype(nb_id, nb_zh, nb_en)
                    if sub is not None and sub not in active_subtypes:
                        continue
                prev = best_by_nb.get(nb_id)
                if prev is None:
                    best_by_nb[nb_id] = (prio, (nb_id, nb_type, nb_zh, nb_en, nb_tier), is_direct)
                else:
                    best_by_nb[nb_id] = (
                        min(prio, prev[0]),
                        (nb_id, nb_type, nb_zh, nb_en, nb_tier) if prio < prev[0] else prev[1],
                        prev[2] or is_direct,
                    )

            selected_nb = sorted(best_by_nb.values(), key=lambda item: (item[0], item[1][0]))[:max_per_anchor]
            a_label = anchor.zh or anchor.en or anchor.source_surface
            score = float(anchor.score) * score_factor
            if ceiling is not None:
                score = min(score, ceiling)
            for _prio, nb_info, is_direct in selected_nb:
                nb_id = nb_info[0]
                if nb_id not in aggregated:
                    aggregated[nb_id] = (
                        score, nb_info, [anchor.entity_id],
                        [anchor.entity_id] if is_direct else [],
                        [a_label] if a_label else [], anchor.source_surface,
                    )
                else:
                    prev_score, prev_info, a_ids, d_ids, a_labels, p_surf = aggregated[nb_id]
                    if anchor.entity_id not in a_ids:
                        a_ids.append(anchor.entity_id)
                    if is_direct and anchor.entity_id not in d_ids:
                        d_ids.append(anchor.entity_id)
                    if a_label and a_label not in a_labels:
                        a_labels.append(a_label)
                    if score > prev_score:
                        aggregated[nb_id] = (score, prev_info, a_ids, d_ids, a_labels, anchor.source_surface)

        if not aggregated:
            return (), {}

        generated: list[DomainKnowledgeCandidate] = []
        nb_direct_anchors: dict[str, tuple[str, ...]] = {}
        for best_score, (nb_id, nb_type, nb_zh, nb_en, nb_tier), a_ids, d_ids, a_labels, a_surf in sorted(
            aggregated.values(), key=lambda item: (-item[0], item[1][0])
        )[:max_total]:
            if d_ids:
                nb_direct_anchors[nb_id] = tuple(sorted(d_ids))
            generated.append(
                DomainKnowledgeCandidate(
                    entity_id=nb_id,
                    source_surface=_neighbor_source_surface(nb_zh, nb_en, nb_id, a_surf),
                    zh=nb_zh, en=nb_en, entity_type=nb_type, trust_tier=nb_tier,
                    retrieval_channel="graph_neighbor", score=best_score,
                    context_gloss=_append_relation_gloss("", a_labels),
                    lock_eligible=False, matched_source_spans=(),
                    evidence_tier="graph_neighbor", surface_coverage=0.0,
                    matched_char_len=0, matched_probe_count=0,
                    graph_anchor_count=max(1, len(a_ids)), requires_domain_context=False,
                )
            )
        return tuple(generated), nb_direct_anchors

    def _query_direct_anchor_links(
        self, target_ids: Collection[str], anchor_ids: Collection[str]
    ) -> dict[str, set[str]]:
        """Return direct 1-hop ``kb_relations`` anchor IDs for each entity in ``target_ids``."""
        targets = sorted(set(target_ids))
        anchors = sorted(set(anchor_ids))
        if not targets or not anchors:
            return {}
        linked: dict[str, set[str]] = {}
        for t_chunk in _iter_chunks(targets, _SQL_IN_CHUNK):
            ph_t = ",".join("?" for _ in t_chunk)
            for a_chunk in _iter_chunks(anchors, _SQL_IN_CHUNK):
                ph_a = ",".join("?" for _ in a_chunk)
                for row in self._conn.execute(
                    f"SELECT src_entity_id, dst_entity_id FROM kb_relations "
                    f"WHERE src_entity_id IN ({ph_t}) AND dst_entity_id IN ({ph_a}) AND src_entity_id != dst_entity_id "
                    f"UNION "
                    f"SELECT dst_entity_id, src_entity_id FROM kb_relations "
                    f"WHERE dst_entity_id IN ({ph_t}) AND src_entity_id IN ({ph_a}) AND src_entity_id != dst_entity_id",
                    [*t_chunk, *a_chunk, *t_chunk, *a_chunk],
                ):
                    linked.setdefault(str(row[0]), set()).add(str(row[1]))
        return linked

    def _load_entities(self, entity_ids: Collection[str]) -> dict[str, sqlite3.Row]:
        if not entity_ids:
            return {}
        entities: dict[str, sqlite3.Row] = {}
        for chunk in _iter_chunks(sorted(set(entity_ids)), _SQL_IN_CHUNK):
            ph = ",".join("?" for _ in chunk)
            for row in self._conn.execute(
                f"SELECT entity_id, entity_type, source_file, source_id, zh, en, trust_tier, context_gloss "
                f"FROM kb_entities WHERE entity_id IN ({ph})",
                chunk,
            ):
                entities[str(row["entity_id"])] = row
        return entities

    def load_contexts_batch(
        self,
        entity_ids: Collection[str],
        *,
        per_entity_limit: int = DEFAULT_MAX_CONTEXTS_PER_HIT,
        max_zh_scalars: int = DEFAULT_MAX_CONTEXT_ZH_SCALARS,
        max_en_scalars: int = DEFAULT_MAX_CONTEXT_EN_SCALARS,
    ) -> dict[str, tuple[KnowledgeContextSnippet, ...]]:
        """Batch-load bounded bilingual context snippets per entity with O(1) index seeks."""
        if not entity_ids or per_entity_limit <= 0:
            return {}
        ordered = sorted(set(entity_ids))
        grouped: dict[str, list[KnowledgeContextSnippet]] = {}
        branch = (
            "SELECT entity_id, context_kind, source_file, text_key, zh_text, en_text FROM ("
            "SELECT entity_id, context_kind, source_file, text_key, zh_text, en_text "
            "FROM kb_contexts WHERE entity_id = ? ORDER BY context_kind ASC, text_key ASC LIMIT ?)"
        )
        for chunk in _iter_chunks(ordered, _EVIDENCE_UNION_CHUNK):
            params: list[object] = [v for eid in chunk for v in (eid, per_entity_limit)]
            for row in self._conn.execute(" UNION ALL ".join(branch for _ in chunk), params):
                zh_text, zh_t = _truncate_scalars(str(row["zh_text"]), max_zh_scalars)
                en_text, en_t = _truncate_scalars(str(row["en_text"]), max_en_scalars)
                grouped.setdefault(str(row["entity_id"]), []).append(
                    KnowledgeContextSnippet(
                        str(row["context_kind"]), str(row["source_file"]), str(row["text_key"]),
                        zh_text, en_text, zh_t or en_t,
                    )
                )
        return {eid: tuple(items) for eid, items in grouped.items()}

    def load_relations_batch(
        self, entity_ids: Collection[str], *, per_entity_limit: int = DEFAULT_MAX_RELATIONS_PER_HIT
    ) -> dict[str, tuple[KnowledgeRelationEvidence, ...]]:
        """Batch-load bounded 1-hop incoming/outgoing relations per entity with O(1) index seeks."""
        if not entity_ids or per_entity_limit <= 0:
            return {}
        ordered = sorted(set(entity_ids))
        grouped: dict[str, list[KnowledgeRelationEvidence]] = {}
        out_branch = (
            "SELECT src_entity_id AS anchor_entity_id, relation_type, 'outgoing' AS direction, 0 AS direction_rank, "
            "dst_entity_id AS related_entity_id, source_file, evidence_key, id AS tie_id FROM ("
            "SELECT src_entity_id, relation_type, dst_entity_id, source_file, evidence_key, id FROM kb_relations "
            "WHERE src_entity_id = ? ORDER BY relation_type ASC, dst_entity_id ASC, evidence_key ASC LIMIT ?)"
        )
        in_branch = (
            "SELECT dst_entity_id AS anchor_entity_id, relation_type, 'incoming' AS direction, 1 AS direction_rank, "
            "src_entity_id AS related_entity_id, source_file, evidence_key, id AS tie_id FROM ("
            "SELECT src_entity_id, relation_type, dst_entity_id, source_file, evidence_key, id FROM kb_relations "
            "WHERE dst_entity_id = ? ORDER BY id ASC LIMIT ?)"
        )
        for chunk in _iter_chunks(ordered, _EVIDENCE_UNION_CHUNK):
            branches: list[str] = []
            params: list[object] = []
            for eid in chunk:
                branches.extend((out_branch, in_branch))
                params.extend((eid, per_entity_limit, eid, per_entity_limit))
            sql = (
                "WITH bounded AS (" + " UNION ALL ".join(branches) + ") "
                "SELECT r.anchor_entity_id, r.relation_type, r.direction, r.related_entity_id, "
                "e.zh AS related_zh, e.en AS related_en, r.source_file, r.evidence_key "
                "FROM bounded r JOIN kb_entities e ON e.entity_id = r.related_entity_id "
                "ORDER BY r.anchor_entity_id ASC, r.direction_rank ASC, "
                "CASE WHEN r.direction_rank = 0 THEN r.relation_type ELSE '' END ASC, "
                "CASE WHEN r.direction_rank = 0 THEN r.related_entity_id ELSE '' END ASC, "
                "CASE WHEN r.direction_rank = 0 THEN r.evidence_key ELSE '' END ASC, r.tie_id ASC"
            )
            for row in self._conn.execute(sql, params):
                bucket = grouped.setdefault(str(row["anchor_entity_id"]), [])
                if len(bucket) >= per_entity_limit:
                    continue
                direction: KnowledgeRelationDirection = "outgoing" if str(row["direction"]) == "outgoing" else "incoming"
                bucket.append(
                    KnowledgeRelationEvidence(
                        str(row["relation_type"]), direction, str(row["related_entity_id"]),
                        str(row["related_zh"]), str(row["related_en"]), str(row["source_file"]), str(row["evidence_key"]),
                    )
                )
        return {eid: tuple(items) for eid, items in grouped.items()}

    def _retrieve_candidates(
        self,
        text: str,
        *,
        locked_surfaces: Collection[str] = (),
        reference_surfaces: Collection[str] = (),
        anchor_surfaces: Collection[str] = (),
        categories: Collection[str] | None = None,
        use_graph: bool = True,
        max_candidates: int = DEFAULT_MAX_CANDIDATES,
        max_scalars: int = DEFAULT_MAX_SCALARS,
        source_to_chinese: bool | None = None,
    ) -> _RetrievalDetails:
        empty = _RetrievalDetails((), _empty_graph_outcome(), {}, {}, {}, {}, {})
        cat_filter = frozenset(categories) if categories is not None else None
        if not text or not text.strip() or (cat_filter is not None and not cat_filter):
            return empty

        alias_hits, supplements = self._query_exact_aliases(text)
        short_hits = self._query_short_ngrams(text)
        tier0_existing = {eid for eid, *_ in alias_hits} | {eid for eid, *_ in short_hits}

        fts_probes = extract_fts_probes(text)
        fts_probe_spans = dict(fts_probes)
        fts_hits = self._query_fts_batched(
            text, fts_probes, per_probe_limit=max(max_candidates, 8) * 4,
            existing_tier0_entities=tier0_existing, categories=cat_filter,
        )

        # Entity-level evidence-tier truncation + channel fusion in one pass.
        best_tier: dict[str, int] = {eid: 0 for eid in tier0_existing}
        for eid, _surf, tier, *_ in fts_hits:
            if eid not in best_tier or tier < best_tier[eid]:
                best_tier[eid] = tier

        accums: dict[tuple[str, str], _KeyAccum] = {}
        channel_contribs: dict[tuple[str, str], dict[RetrievalChannel, float]] = {}

        def add_hit(
            eid: str, surface: str, channel: RetrievalChannel, rank: int, tier: int,
            spans: tuple[tuple[int, int], ...], trust: TrustTier | None = None,
            bm25: float | None = None, probes: tuple[str, ...] = (), alias_kind: str | None = None,
        ) -> None:
            if tier != best_tier[eid]:
                return
            key = (eid, surface)
            acc = accums.setdefault(key, _KeyAccum())
            contrib = _CHANNEL_WEIGHTS[channel] / (RRF_K + rank)
            acc.score += contrib
            if contrib > acc.best_contrib:
                acc.best_contrib, acc.primary_channel = contrib, channel
            ch_map = channel_contribs.setdefault(key, {})
            ch_map[channel] = ch_map.get(channel, 0.0) + contrib
            if trust is not None and acc.trust_tier is None:
                acc.trust_tier = trust
            if spans:
                acc.spans = set(spans) if acc.spans is None else (acc.spans | set(spans))
            if bm25 is not None and (acc.best_bm25 is None or bm25 < acc.best_bm25):
                acc.best_bm25 = bm25
            if probes:
                acc.probes = set(probes) if acc.probes is None else (acc.probes | set(probes))
                if channel == "fts5_trigram":
                    acc.fts_probes = set(probes) if acc.fts_probes is None else (acc.fts_probes | set(probes))
            if channel == "lexical_alias":
                if alias_kind is None or alias_kind == "canonical":
                    acc.has_exact_entity = True
                else:
                    acc.has_exact_alias = True
                if alias_kind is not None:
                    acc.alias_kinds = {alias_kind} if acc.alias_kinds is None else (acc.alias_kinds | {alias_kind})
            elif channel == "short_ngram":
                acc.has_short_ngram = True

        for rank, (eid, surf, trust, spans, akind) in enumerate(alias_hits, 1):
            add_hit(eid, surf, "lexical_alias", rank, 0, spans, trust, None, (surf,), akind)
        for rank, (eid, surf, spans) in enumerate(short_hits, 1):
            add_hit(eid, surf, "short_ngram", rank, 0, spans, None, None, (surf,))
        for rank, (eid, surf, tier, spans, bm25, probes) in enumerate(fts_hits, 1):
            add_hit(eid, surf, "fts5_trigram", rank, tier, spans, None, bm25, probes)

        if self._has_structured_tables and accums:
            if prior_rows := self._load_surface_priors({s for _, s in accums}):
                kept_accums: dict[tuple[str, str], _KeyAccum] = {}
                for key, acc in accums.items():
                    shield = decide_surface_shield(prior_rows.get(key[1].casefold(), ()))
                    if shield == "hard":
                        continue
                    if shield == "soft":
                        acc.score *= KB_SOFT_SHIELD_FACTOR
                    kept_accums[key] = acc
                accums = kept_accums

        entities = self._load_entities({eid for eid, _ in accums})
        cues = _extract_disambiguation_cues(text)
        candidates: list[DomainKnowledgeCandidate] = []
        pre_boost: dict[tuple[str, str], float] = {}
        for key, acc in accums.items():
            eid, surface = key
            if (row := entities.get(eid)) is None:
                continue
            entity_tier = str(row["trust_tier"])
            tier_raw = acc.trust_tier or entity_tier
            if tier_raw not in TRUST_TIERS:
                continue
            zh, en, etype, gloss = str(row["zh"]), str(row["en"]), str(row["entity_type"]), str(row["context_gloss"])
            key_probes = acc.probes or set()
            fts_or_all = acc.fts_probes or key_probes
            if best_tier.get(eid, 0) >= 1:
                ev_tier: EvidenceTier = "gloss"
                m_len, m_cnt = compute_gloss_evidence_stats(text, fts_probe_spans, fts_or_all)
                cov = 0.0
            elif acc.has_exact_entity or acc.has_exact_alias or acc.has_short_ngram:
                sn = normalize_text(surface)
                ev_tier = (
                    "exact_surface"
                    if acc.has_exact_entity or (not acc.has_exact_alias and sn in {normalize_text(zh), normalize_text(en)})
                    else "exact_alias"
                )
                m_len, cov = len(sn), 1.0
                m_cnt = max(1, len({p.strip().casefold() for p in key_probes if p.strip()}))
            else:
                ev_tier = "partial_surface"
                m_len, cov = compute_partial_surface_coverage(surface, fts_or_all)
                m_cnt = len({p.strip().casefold() for p in fts_or_all if p.strip()})

            gated = entity_policy(etype).context_gate == "combat"
            if gated and ev_tier not in ("exact_surface", "exact_alias"):
                continue
            requires_ctx = gated or is_homograph_risk_surface(surface) or any(
                k.endswith("_ctx") and not (k == "community_slang_ctx" and text == surface)
                for k in (acc.alias_kinds or ())
            )
            score = acc.score + self._disambiguation_bonus(
                entity_id=eid, entity_type=etype, zh=zh, en=en,
                entity_trust_tier=entity_tier, match_trust_tier=tier_raw, context_gloss=gloss, cues=cues,
            )
            pre_boost[key] = score
            candidates.append(
                DomainKnowledgeCandidate(
                    entity_id=eid, source_surface=surface, zh=zh, en=en, entity_type=etype,
                    trust_tier=_as_trust_tier(tier_raw), retrieval_channel=acc.primary_channel,
                    score=score, context_gloss=gloss, lock_eligible=False,
                    matched_source_spans=tuple(sorted(acc.spans)) if acc.spans else (),
                    evidence_tier=ev_tier, raw_bm25=acc.best_bm25,
                    surface_coverage=cov, matched_char_len=m_len, matched_probe_count=m_cnt,
                    graph_anchor_count=0, requires_domain_context=requires_ctx,
                )
            )

        external = (*locked_surfaces, *reference_surfaces, *anchor_surfaces)
        corroborated = bool(
            cues.resonator or cues.weapon_subtypes or cues.sonata_general
            or "鸣潮" in fold_hant(text) or "wuthering waves" in text.casefold()
            or any(not is_homograph_risk_surface(s) for s in external if s)
            or any(c.evidence_tier in ("exact_surface", "exact_alias") and not c.requires_domain_context for c in candidates)
        )
        ranked: tuple[DomainKnowledgeCandidate, ...] = tuple(candidates)
        graph_outcome = _empty_graph_outcome(ranked)
        connected_anchors: dict[str, tuple[str, ...]] = {}
        if use_graph and candidates and corroborated:
            ext_anchors = tuple(s for s in external if s and not is_homograph_risk_surface(s))
            graph_outcome, connected_anchors = self._boost_candidates_sql(text, candidates, anchor_surfaces=ext_anchors)
            enriched = list(graph_outcome.candidates)
            neighbors, nb_anchors = self._generate_neighbors_sql(
                text, enriched, has_domain_context=corroborated, weapon_subtypes=cues.weapon_subtypes
            )
            if neighbors:
                if missing_ids := [nc.entity_id for nc in neighbors if nc.entity_id not in entities]:
                    entities.update(self._load_entities(missing_ids))
                nb_ids = {nc.entity_id for nc in neighbors}
                filtered_enriched = [
                    c for c in enriched
                    if not (
                        c.entity_id in nb_ids
                        and (c.evidence_tier == "gloss" or (c.evidence_tier == "partial_surface" and c.matched_probe_count < 2))
                    )
                ]
                for nc in neighbors:
                    nb_key = (nc.entity_id, nc.source_surface)
                    channel_contribs.setdefault(nb_key, {})["graph_neighbor"] = nc.score
                    pre_boost.setdefault(nb_key, 0.0)
                extra_links = (
                    self._query_direct_anchor_links(nb_ids, graph_outcome.anchor_entity_ids)
                    if graph_outcome.anchor_entity_ids
                    else {}
                )
                for nb_id in nb_ids:
                    merged_anchors = (
                        set(connected_anchors.get(nb_id, ()))
                        | set(nb_anchors.get(nb_id, ()))
                        | extra_links.get(nb_id, set())
                    )
                    if merged_anchors:
                        connected_anchors[nb_id] = tuple(sorted(merged_anchors))
                ranked = (*filtered_enriched, *neighbors)
                graph_outcome = GraphBoostOutcome(
                    ranked, graph_outcome.anchor_entity_ids,
                    graph_outcome.boosted_entity_ids | nb_ids,
                    graph_outcome.triggered_count + len(neighbors),
                )
            else:
                ranked = tuple(enriched)

        if supplements:
            index = build_normalized_index(text)
            tools: list[DomainKnowledgeCandidate] = []
            for row in supplements.values():
                for is_zh, surface in ((True, row["zh"]), (False, row["en"])):
                    if is_zh == source_to_chinese:
                        continue
                    spans = full_surface_name_spans(text, index, surface)
                    if is_zh and is_homograph_risk_surface(surface):
                        spans = tuple(
                            (a, b) for a, b in spans
                            if not is_single_cjk_char(text[max(0, a - 1) : a]) and not is_single_cjk_char(text[b : b + 1])
                        )
                    if spans:
                        tools.append(
                            DomainKnowledgeCandidate(
                                row["entity_id"], surface, row["zh"], row["en"], row["entity_type"],
                                _as_trust_tier(row["trust_tier"]), "lexical_alias", 0.0,
                                matched_source_spans=spans, matched_char_len=len(normalize_text(surface)),
                                matched_probe_count=1, requires_domain_context=True,
                            )
                        )
            outer = outermost_spans(span for c in tools for span in c.matched_source_spans)
            late = [
                replace(c, matched_source_spans=spans)
                for c in tools
                if (spans := tuple(s for s in c.matched_source_spans if s in outer))
                and not (is_single_latin_word(c.source_surface) and all(text[a:b].islower() for a, b in spans))
            ]
            entities.update(self._load_entities({c.entity_id for c in late}))
            ranked = (*ranked, *late)

        admission = select_query_hits(
            text, ranked, locked_surfaces=locked_surfaces, reference_surfaces=reference_surfaces,
            categories=cat_filter, max_candidates=max_candidates, max_scalars=max_scalars, corroborated=corroborated,
        )
        return _RetrievalDetails(
            admission.candidates, graph_outcome, entities, best_tier,
            channel_contribs, pre_boost, connected_anchors,
            admission.abstained, admission.decision_reason,
        )

    def query_with_diagnostics(
        self, text: str, *, locked_surfaces: Collection[str] = (), reference_surfaces: Collection[str] = (),
        anchor_surfaces: Collection[str] = (), categories: Collection[str] | None = None,
        use_graph: bool = True, max_candidates: int = DEFAULT_MAX_CANDIDATES,
        max_scalars: int = DEFAULT_MAX_SCALARS, source_to_chinese: bool | None = None,
    ) -> tuple[tuple[DomainKnowledgeCandidate, ...], GraphBoostOutcome]:
        details = self._retrieve_candidates(
            text, locked_surfaces=locked_surfaces, reference_surfaces=reference_surfaces,
            anchor_surfaces=anchor_surfaces, categories=categories, use_graph=use_graph,
            max_candidates=max_candidates, max_scalars=max_scalars, source_to_chinese=source_to_chinese,
        )
        return details.selected, details.graph_outcome

    @overload
    def query_with_evidence(
        self, raw_query: str, *, categories: Collection[str] | None = None, use_graph: bool = True,
        max_candidates: int = DEFAULT_MAX_CANDIDATES, max_scalars: int = DEFAULT_MAX_SCALARS,
        max_contexts_per_hit: int = DEFAULT_MAX_CONTEXTS_PER_HIT, max_context_zh_scalars: int = DEFAULT_MAX_CONTEXT_ZH_SCALARS,
        max_context_en_scalars: int = DEFAULT_MAX_CONTEXT_EN_SCALARS, max_relations_per_hit: int = DEFAULT_MAX_RELATIONS_PER_HIT,
        include_decision: Literal[False] = False,
    ) -> tuple[KnowledgeQueryHit, ...]: ...

    @overload
    def query_with_evidence(
        self, raw_query: str, *, categories: Collection[str] | None = None, use_graph: bool = True,
        max_candidates: int = DEFAULT_MAX_CANDIDATES, max_scalars: int = DEFAULT_MAX_SCALARS,
        max_contexts_per_hit: int = DEFAULT_MAX_CONTEXTS_PER_HIT, max_context_zh_scalars: int = DEFAULT_MAX_CONTEXT_ZH_SCALARS,
        max_context_en_scalars: int = DEFAULT_MAX_CONTEXT_EN_SCALARS, max_relations_per_hit: int = DEFAULT_MAX_RELATIONS_PER_HIT,
        include_decision: Literal[True],
    ) -> KnowledgeEvidenceOutcome: ...

    def query_with_evidence(
        self, raw_query: str, *, categories: Collection[str] | None = None, use_graph: bool = True,
        max_candidates: int = DEFAULT_MAX_CANDIDATES, max_scalars: int = DEFAULT_MAX_SCALARS,
        max_contexts_per_hit: int = DEFAULT_MAX_CONTEXTS_PER_HIT, max_context_zh_scalars: int = DEFAULT_MAX_CONTEXT_ZH_SCALARS,
        max_context_en_scalars: int = DEFAULT_MAX_CONTEXT_EN_SCALARS, max_relations_per_hit: int = DEFAULT_MAX_RELATIONS_PER_HIT,
        include_decision: bool = False,
    ) -> tuple[KnowledgeQueryHit, ...] | KnowledgeEvidenceOutcome:
        cleaned = (raw_query or "").strip()
        if not cleaned:
            return KnowledgeEvidenceOutcome((), True, "no_candidates") if include_decision else ()
        leading_offset = len(raw_query) - len(raw_query.lstrip())
        cat_filter = frozenset(categories) if categories is not None else None
        details = self._retrieve_candidates(
            cleaned, categories=cat_filter, use_graph=use_graph, max_candidates=max_candidates, max_scalars=max_scalars
        )
        filtered = [
            c for c in details.selected
            if c.lock_eligible is False and (cat_filter is None or c.entity_type in cat_filter)
        ][:max_candidates]
        if not filtered:
            return KnowledgeEvidenceOutcome((), True, details.decision_reason) if include_decision else ()

        hit_ids = [item.entity_id for item in filtered]
        contexts_by_entity = self.load_contexts_batch(
            hit_ids, per_entity_limit=max_contexts_per_hit,
            max_zh_scalars=max_context_zh_scalars, max_en_scalars=max_context_en_scalars,
        )
        relations_by_entity = self.load_relations_batch(hit_ids, per_entity_limit=max_relations_per_hit)

        hits: list[KnowledgeQueryHit] = []
        for c in filtered:
            key = (c.entity_id, c.source_surface)
            row = details.entities.get(c.entity_id)
            channels = _ordered_channels(c.retrieval_channel, details.channel_contributions.get(key, {}))
            evidence_kind: KnowledgeEvidenceKind = (
                "surface"
                if c.retrieval_channel == "graph_neighbor"
                else ("gloss" if details.best_tier_by_entity.get(c.entity_id, 0) >= 1 else "surface")
            )
            matched_spans = _normalize_shifted_spans(c.matched_source_spans, offset=leading_offset, max_len=len(raw_query))
            is_boosted = use_graph and (
                c.retrieval_channel == "graph_neighbor"
                or (c.entity_id in details.graph_outcome.boosted_entity_ids and c.score > details.pre_boost_scores.get(key, c.score))
            )
            direct_anchors = details.connected_anchors.get(c.entity_id, ()) if is_boosted else ()
            graph_boosted = bool(direct_anchors) or (is_boosted and c.retrieval_channel == "graph_neighbor")

            hits.append(
                KnowledgeQueryHit(
                    entity_id=c.entity_id, source_surface=c.source_surface, zh=c.zh, en=c.en,
                    entity_type=c.entity_type, trust_tier=c.trust_tier, retrieval_channel=c.retrieval_channel,
                    score=c.score, context_gloss=c.context_gloss,
                    source_file=str(row["source_file"]) if row is not None else "",
                    source_id=str(row["source_id"]) if row is not None else "",
                    match_reason=KnowledgeMatchReason(
                        primary_channel=c.retrieval_channel, channels=channels, evidence_kind=evidence_kind,
                        matched_spans=matched_spans, graph_boosted=graph_boosted, anchor_entity_ids=direct_anchors,
                    ),
                    contexts=contexts_by_entity.get(c.entity_id, ()),
                    relations=relations_by_entity.get(c.entity_id, ()),
                    lock_eligible=False,
                )
            )
        hit_tuple = tuple(hits)
        return KnowledgeEvidenceOutcome(hit_tuple, False, "matched") if include_decision else hit_tuple

    def query(
        self, text: str, *, locked_surfaces: Collection[str] = (), reference_surfaces: Collection[str] = (),
        anchor_surfaces: Collection[str] = (), categories: Collection[str] | None = None,
        use_graph: bool = True, max_candidates: int = DEFAULT_MAX_CANDIDATES,
        max_scalars: int = DEFAULT_MAX_SCALARS, source_to_chinese: bool | None = None,
    ) -> tuple[DomainKnowledgeCandidate, ...]:
        selected, _ = self.query_with_diagnostics(
            text, locked_surfaces=locked_surfaces, reference_surfaces=reference_surfaces,
            anchor_surfaces=anchor_surfaces, categories=categories, use_graph=use_graph,
            max_candidates=max_candidates, max_scalars=max_scalars, source_to_chinese=source_to_chinese,
        )
        return selected
