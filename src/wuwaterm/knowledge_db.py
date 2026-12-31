"""Companion read-only SQLite knowledge base schema and Lexical RAG reader.

``knowledge.db`` is strictly separated from ``terms.db``:
- Bound cryptographically to ``terms_db_revision`` (fail-closed on mismatch).
- Hard-constrained at the SQLite layer so ``kb_aliases.lock_eligible = 0``.
- Opened strictly read-only (``mode=ro`` + ``PRAGMA query_only = ON``) by
  ``KnowledgeBaseReader``; never persists user text, TM, or manuscripts.
"""

from __future__ import annotations

import hashlib
import heapq
import importlib.resources
import json
import re
import sqlite3
import threading
import weakref
from bisect import bisect_left
from collections.abc import Collection, Iterator, Mapping, Sequence
from contextlib import closing, contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Literal, TypeVar, cast, overload

from .cjk_span import fold_hant
from .dialogue_corpus import DIALOGUE_SCHEMA
from .domain_knowledge import (
    DEFAULT_MAX_CANDIDATES,
    DEFAULT_MAX_SCALARS,
    ENTITY_TYPE_POLICIES,
    DomainKnowledgeCandidate,
    EvidenceTier,
    KnowledgeDecisionReason,
    RetrievalChannel,
    StructuredEntityFact,
    TRUST_TIERS,
    TrustTier,
    entity_policy,
    evaluate_knowledge_admission,
    exact_supplements,
    extract_weapon_subtype_cues,
    has_combat_context,
    has_query_domain_context,
    infer_weapon_subtype,
    is_homograph_risk_surface,
    is_short_typed_query,
    is_single_cjk_char,
    is_weak_prose_latin_partial,
)
from .entity_graph import EntityGraph, GraphBoostOutcome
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
    is_latin_word_char,
    quote_fts5_phrase,
)
from .normalize import CJK_RE, has_cjk, normalize_text


KB_SCHEMA_VERSION = "1"
# v3 adds official same-key exploration-tool soft evidence (see
# knowledge_builder); the fingerprint below hashes this version, so a v2
# artifact fails identity verification until knowledge.db is rebuilt.
# v4 adds the official parallel TextMap corpus (parallel_text/parallel_fts,
# see corpus_builder). The schema stays additive and KB_SCHEMA_VERSION stays
# "1", so a reader still opens a v3 artifact and serves it without the corpus.
# v5 adds optional ShowTalk occurrences alongside the v4 corpus. The corpus is
# now opt-in at build time (`include_parallel_corpus`); an artifact without it
# is the same builder contract, so the version does not change and a
# runtime-only update accepts either table shape.
# v6 adds the structured archive dossiers, mined surface priors, senses and
# phrases, and native zh-Hant aliases (kb_dossiers/kb_surface_prior/kb_senses/
# kb_phrases). Those tables stay optional for the reader exactly like the
# corpus, so a v5 artifact still opens and serves its existing evidence; the
# builder identity below is what tells an operator to rebuild.
KB_BUILDER_VERSION = "6"

# Bump when the builder produces different rows from the same official data.
# It only drifts ``kb_feature_fingerprint``: older artifacts stay readable, and
# the Windows client, which compares ``KB_BUILDER_VERSION``, can still update.
KB_CONTENT_VERSION = "12"

# Native scripts a mined surface can be written in. ``Hans``/``Hant`` are the
# simplified/traditional Chinese surfaces of one MultiText key and ``Latn`` is
# a non-CJK surface such as a CV's Latin name, which is mined even when that CV
# also has a Chinese spelling.
KB_SCRIPT_HANS = "Hans"
KB_SCRIPT_HANT = "Hant"
KB_SCRIPT_LATN = "Latn"
KB_CV_FIELD_FAMILY = "cv_name"
KB_HIGH_LINKED_COUNT = 30
KB_WEAK_PRIOR_THRESHOLD = 0.35
KB_SOFT_SHIELD_FACTOR = 0.45
# Official field families that name a world entity (character, echo, region,
# term, ability...). A surface carrying one of these is never treated as a
# negative shield, however low its contextual prior is: the Dev-16 probe saw
# ordinary-looking high-frequency official names whose bare ``prior`` alone
# would have suppressed them.
KB_CORE_FIELD_FAMILIES = frozenset(
    {
        "resonator",
        "resonance_ability",
        "combat_skill",
        "outfit",
        "glossary_term",
        "country",
        "geography",
        "monster",
        "echo",
        "animal",
        "player_title",
        "handbook_noun",
    }
)
NegativeShield = Literal["hard", "soft", "none"]

# ``kb_metadata`` marker naming whether the parallel corpus tables are part of
# the artifact. Older artifacts have no marker; their table set is the answer.
KB_PARALLEL_CORPUS_METADATA_KEY = "parallel_corpus"
KB_PARALLEL_CORPUS_INCLUDED = "included"
KB_PARALLEL_CORPUS_ABSENT = "absent"
RRF_K = 60


def read_packaged_curated_aliases_bytes() -> bytes | None:
    """Read packaged ``curated_aliases.json`` bytes, or return ``None`` if absent."""
    package = __package__ or "wuwaterm"
    resource = importlib.resources.files(package).joinpath("curated_aliases.json")
    if not resource.is_file():
        return None
    return resource.read_bytes()


def read_community_expressions() -> bytes:
    return importlib.resources.files(__package__ or "wuwaterm").joinpath("community_expressions.json").read_bytes()


def compute_kb_feature_fingerprint() -> str:
    """Compute canonical SHA-256 fingerprint of the active KB builder contract."""
    raw_bytes = read_packaged_curated_aliases_bytes()
    aliases_digest = hashlib.sha256(raw_bytes if raw_bytes is not None else b"").hexdigest()
    payload = json.dumps(
        {
            "builder_version": KB_BUILDER_VERSION,
            "content_version": KB_CONTENT_VERSION,
            "curated_aliases_sha256": aliases_digest,
            "community_expressions_sha256": hashlib.sha256(read_community_expressions()).hexdigest(),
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
    """Return ``(field, actual, expected)`` for each drifted KB builder-identity field.

    ``kb_builder_version`` and ``kb_feature_fingerprint`` together are the
    identity a reader binds an artifact to. The fingerprint hashes the builder
    version, the content version, the schema version and the packaged
    curated-alias digest, so an equal builder version alone does not prove the
    artifact was built by this contract: a changed content version, alias
    digest or schema drifts the fingerprint while ``kb_builder_version`` still
    matches. Reporting every mismatched field, and only those, keeps a
    diagnostic from claiming drift while printing equal values.
    """
    mismatches: list[tuple[str, str, str]] = []
    actual_builder_version = metadata.get("kb_builder_version")
    if actual_builder_version != KB_BUILDER_VERSION:
        mismatches.append(
            (
                "kb_builder_version",
                actual_builder_version or "missing",
                KB_BUILDER_VERSION,
            )
        )
    expected_fingerprint = compute_kb_feature_fingerprint()
    actual_fingerprint = metadata.get("kb_feature_fingerprint")
    if actual_fingerprint != expected_fingerprint:
        mismatches.append(
            (
                "kb_feature_fingerprint",
                actual_fingerprint or "missing",
                expected_fingerprint,
            )
        )
    return tuple(mismatches)


EXPECTED_KB_LOGICAL_TABLES = frozenset(
    {
        "kb_metadata", "kb_entities", "kb_aliases", "kb_contexts",
        "kb_relations", "kb_fts_trigram", "kb_short_ngrams",
    }
)
EXPECTED_KB_FTS_SHADOW_TABLES = frozenset(
    {
        "kb_fts_trigram_data", "kb_fts_trigram_idx", "kb_fts_trigram_content",
        "kb_fts_trigram_docsize", "kb_fts_trigram_config",
    }
)
# The parallel corpus is optional for a reader (a pre-v4 artifact has none), so
# these sets stay out of EXPECTED_KB_LOGICAL_TABLES. An external-content FTS5
# table has no ``_content`` shadow table.
EXPECTED_KB_PARALLEL_TABLES = frozenset({"parallel_text", "parallel_fts"})
EXPECTED_KB_PARALLEL_FTS_SHADOW_TABLES = frozenset(
    {
        "parallel_fts_data", "parallel_fts_idx", "parallel_fts_docsize",
        "parallel_fts_config",
    }
)
# The structured archive/mined tables are optional in the same way: a v5
# artifact does not carry them and the reader keeps serving it.
EXPECTED_KB_STRUCTURED_TABLES = frozenset(
    {"kb_dossiers", "kb_surface_prior", "kb_senses", "kb_phrases"}
)
EXPECTED_KB_CORE_TABLES = EXPECTED_KB_LOGICAL_TABLES | EXPECTED_KB_FTS_SHADOW_TABLES
EXPECTED_KB_CORPUS_TABLES = (
    {"dialogue_occurrence"}
    | EXPECTED_KB_PARALLEL_TABLES
    | EXPECTED_KB_PARALLEL_FTS_SHADOW_TABLES
)
# The full v5 shape (core plus the opt-in corpus) and the current full shape.
EXPECTED_KB_LEGACY_TABLES = EXPECTED_KB_CORE_TABLES | EXPECTED_KB_CORPUS_TABLES
EXPECTED_KB_ATOMIC_TABLES = frozenset({"kb_atomic_facts", "kb_atomic_anchors"})
EXPECTED_KB_ALL_TABLES = EXPECTED_KB_LEGACY_TABLES | EXPECTED_KB_STRUCTURED_TABLES | EXPECTED_KB_ATOMIC_TABLES
# Every legal artifact shape: the corpus is opt-in and an older artifact may
# predate the structured tables.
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
    """Return a schema error, recognizing v4 only for deployment drift diagnostics."""
    version = metadata.get("kb_builder_version", "")
    structured = EXPECTED_KB_STRUCTURED_TABLES & tables
    if not structured and (version == KB_BUILDER_VERSION or EXPECTED_KB_ATOMIC_TABLES <= tables):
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
    "CASE trust_tier "
    "WHEN 'official_authoritative' THEN 0 "
    "WHEN 'official_derived' THEN 1 "
    "ELSE 2 END"
)
_T = TypeVar("_T")


def _iter_chunks(items: Sequence[_T], size: int) -> Sequence[Sequence[_T]]:
    return [items[i : i + size] for i in range(0, len(items), size)]


def _empty_graph_outcome(
    candidates: tuple[DomainKnowledgeCandidate, ...] = (),
) -> GraphBoostOutcome:
    return GraphBoostOutcome(
        candidates=candidates,
        anchor_entity_ids=frozenset(),
        boosted_entity_ids=frozenset(),
        triggered_count=0,
    )

KB_CORE_SCHEMA = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS kb_metadata (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS kb_entities (
  entity_id TEXT PRIMARY KEY,
  entity_type TEXT NOT NULL,
  source_file TEXT NOT NULL,
  source_id TEXT NOT NULL,
  zh TEXT NOT NULL,
  en TEXT NOT NULL,
  zh_norm TEXT NOT NULL,
  en_norm TEXT NOT NULL,
  trust_tier TEXT NOT NULL CHECK(
    trust_tier IN ('official_authoritative', 'official_derived', 'community_curated')
  ),
  context_gloss TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_kb_entities_type ON kb_entities(entity_type);
CREATE INDEX IF NOT EXISTS idx_kb_entities_zh_norm ON kb_entities(zh_norm);
CREATE INDEX IF NOT EXISTS idx_kb_entities_en_norm ON kb_entities(en_norm);

CREATE TABLE IF NOT EXISTS kb_aliases (
  id INTEGER PRIMARY KEY,
  entity_id TEXT NOT NULL REFERENCES kb_entities(entity_id) ON DELETE CASCADE,
  alias_surface TEXT NOT NULL,
  alias_norm TEXT NOT NULL,
  lang TEXT NOT NULL CHECK(lang IN ('zh', 'en', 'other')),
  alias_kind TEXT NOT NULL,
  trust_tier TEXT NOT NULL CHECK(
    trust_tier IN ('official_authoritative', 'official_derived', 'community_curated')
  ),
  lock_eligible INTEGER NOT NULL DEFAULT 0 CHECK(lock_eligible = 0),
  UNIQUE(entity_id, alias_surface, lang, alias_kind)
);

CREATE INDEX IF NOT EXISTS idx_kb_aliases_norm ON kb_aliases(alias_norm);
CREATE INDEX IF NOT EXISTS idx_kb_aliases_entity ON kb_aliases(entity_id);

CREATE TABLE IF NOT EXISTS kb_contexts (
  id INTEGER PRIMARY KEY,
  entity_id TEXT NOT NULL REFERENCES kb_entities(entity_id) ON DELETE CASCADE,
  context_kind TEXT NOT NULL,
  source_file TEXT NOT NULL,
  text_key TEXT NOT NULL,
  zh_text TEXT NOT NULL,
  en_text TEXT NOT NULL,
  UNIQUE(entity_id, context_kind, text_key)
);

CREATE INDEX IF NOT EXISTS idx_kb_contexts_entity ON kb_contexts(entity_id);

CREATE TABLE IF NOT EXISTS kb_relations (
  id INTEGER PRIMARY KEY,
  src_entity_id TEXT NOT NULL REFERENCES kb_entities(entity_id) ON DELETE CASCADE,
  relation_type TEXT NOT NULL,
  dst_entity_id TEXT NOT NULL REFERENCES kb_entities(entity_id) ON DELETE CASCADE,
  source_file TEXT NOT NULL,
  evidence_key TEXT NOT NULL DEFAULT '',
  UNIQUE(src_entity_id, relation_type, dst_entity_id, evidence_key)
);

CREATE INDEX IF NOT EXISTS idx_kb_relations_src ON kb_relations(src_entity_id);
CREATE INDEX IF NOT EXISTS idx_kb_relations_dst ON kb_relations(dst_entity_id);

CREATE VIRTUAL TABLE IF NOT EXISTS kb_fts_trigram USING fts5(
  entity_id UNINDEXED,
  surface,
  zh,
  en,
  context_gloss,
  tokenize='trigram case_sensitive 0'
);

CREATE TABLE IF NOT EXISTS kb_short_ngrams (
  ngram TEXT NOT NULL,
  ngram_len INTEGER NOT NULL CHECK(ngram_len IN (1, 2)),
  entity_id TEXT NOT NULL REFERENCES kb_entities(entity_id) ON DELETE CASCADE,
  surface TEXT NOT NULL,
  lang TEXT NOT NULL CHECK(lang IN ('zh', 'en', 'other')),
  PRIMARY KEY (ngram, entity_id, surface)
);

CREATE INDEX IF NOT EXISTS idx_kb_short_ngrams_lookup
  ON kb_short_ngrams(ngram, ngram_len);
"""

# Only created when a build explicitly asks for the parallel corpus. The
# dialogue table references ``parallel_text``, so the two travel together.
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
  zh,
  en,
  content='parallel_text',
  content_rowid='id',
  tokenize='trigram case_sensitive 0'
);
"""

# The structured archive/mined tables. Every artifact built by the current
# builder carries them; a v5 artifact does not, and the reader treats them as
# optional so it keeps serving the older evidence.
KB_STRUCTURED_SCHEMA = """
CREATE TABLE IF NOT EXISTS kb_atomic_facts (
  fact_id TEXT PRIMARY KEY,
  category TEXT NOT NULL CHECK(category IN ('favor_address', 'combat_branch', 'combat_mechanic')),
  fact_text TEXT NOT NULL CHECK(length(fact_text) BETWEEN 1 AND 75),
  anchor_keys TEXT NOT NULL,
  context_keywords TEXT NOT NULL,
  priority INTEGER NOT NULL,
  source_key TEXT NOT NULL,
  subject_zh TEXT NOT NULL,
  subject_en TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS kb_atomic_anchors (
  anchor_key TEXT NOT NULL,
  fact_id TEXT NOT NULL REFERENCES kb_atomic_facts(fact_id),
  PRIMARY KEY(anchor_key, fact_id)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS kb_dossiers (
  card_id TEXT PRIMARY KEY,
  entity_id TEXT NOT NULL,
  entity_type TEXT NOT NULL,
  field_role TEXT NOT NULL,
  name_zh TEXT NOT NULL DEFAULT '',
  name_hant TEXT NOT NULL DEFAULT '',
  name_en TEXT NOT NULL DEFAULT '',
  pronoun TEXT NOT NULL DEFAULT '',
  relations_json TEXT NOT NULL DEFAULT '[]',
  summary TEXT NOT NULL DEFAULT '',
  card_json TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_kb_dossiers_entity ON kb_dossiers(entity_id);
CREATE INDEX IF NOT EXISTS idx_kb_dossiers_type_role ON kb_dossiers(entity_type, field_role);
CREATE INDEX IF NOT EXISTS idx_kb_plot_zh ON kb_dossiers(name_zh, card_id) WHERE entity_type = 'plot_quest';
CREATE INDEX IF NOT EXISTS idx_kb_plot_hant ON kb_dossiers(name_hant, card_id) WHERE entity_type = 'plot_quest';
CREATE INDEX IF NOT EXISTS idx_kb_plot_en ON kb_dossiers(name_en COLLATE NOCASE, card_id) WHERE entity_type = 'plot_quest';

CREATE TABLE IF NOT EXISTS kb_surface_prior (
  surface TEXT NOT NULL COLLATE NOCASE,
  script TEXT NOT NULL CHECK(script IN ('Hans', 'Hant', 'Latn')),
  entity_id TEXT NOT NULL,
  field_family TEXT NOT NULL,
  linked_count INTEGER NOT NULL CHECK(linked_count >= 0),
  total_count INTEGER NOT NULL CHECK(total_count >= 0),
  prior REAL NOT NULL CHECK(prior >= 0.0 AND prior <= 1.0),
  PRIMARY KEY (surface, script, entity_id, field_family)
);

CREATE TABLE IF NOT EXISTS kb_senses (
  surface_zh TEXT NOT NULL,
  en_norm TEXT NOT NULL,
  field_role TEXT NOT NULL,
  key_family TEXT NOT NULL,
  occurrence_count INTEGER NOT NULL CHECK(occurrence_count > 0),
  is_multi_translation INTEGER NOT NULL CHECK(is_multi_translation IN (0, 1)),
  is_multi_role INTEGER NOT NULL CHECK(is_multi_role IN (0, 1)),
  example_key TEXT NOT NULL DEFAULT '',
  PRIMARY KEY (surface_zh, en_norm, field_role, key_family)
);

CREATE TABLE IF NOT EXISTS kb_phrases (
  phrase_zh TEXT NOT NULL,
  phrase_en TEXT NOT NULL,
  support INTEGER NOT NULL CHECK(support > 0),
  dice REAL NOT NULL,
  pmi REAL NOT NULL,
  PRIMARY KEY (phrase_zh, phrase_en)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS idx_kb_phrases_en ON kb_phrases(phrase_en COLLATE NOCASE);
"""


def parse_dossier_relations(
    raw_json: object, *, limit: int | None = None
) -> tuple[KnowledgeDossierRelation, ...]:
    """Decode ``kb_dossiers.relations_json`` into typed L3 relation edges."""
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


# Prefilter patterns for Tier-0 FTS5 queries against ``kb_fts_trigram`` names.
# SQLite's FTS5 ``trigram case_sensitive 0`` folds only ASCII letters plus
# U+017F (ſ -> s) and U+212A (K -> k) to ASCII alphanumerics.
_ASCII_ALNUM_RUN_RE = re.compile(r"[A-Za-z0-9\u017f\u212a]+")
_CJK_TRIGRAM_RUN_RE = re.compile(f"{CJK_RE.pattern}{{3,}}")


class KnowledgeBaseError(RuntimeError):
    """Base error raised when opening or reading ``knowledge.db`` fails."""


class KnowledgeBaseRevisionMismatchError(KnowledgeBaseError):
    """Raised fail-closed when ``kb_metadata.terms_db_revision`` mismatches."""


@dataclass(frozen=True)
class SurfacePrior:
    """One mined contextual grounding row for a surface in one script."""

    surface: str
    script: str
    entity_id: str
    field_family: str
    linked_count: int
    total_count: int
    prior: float


@dataclass(frozen=True)
class KnowledgePhrase:
    """One verified compound CJK/English phrase pair."""

    phrase_zh: str
    phrase_en: str
    support: int
    dice: float
    pmi: float


@dataclass(frozen=True)
class KnowledgeDossierRelation:
    """One typed L3 edge stored on a dossier card."""

    relation_type: str
    target: str
    label_zh: str = ""
    label_en: str = ""


@dataclass(frozen=True)
class KnowledgeDossier:
    """Compact three-layer official archive card (L1 names, L2 semantics, L3 edges)."""

    card_id: str
    entity_id: str
    entity_type: str
    field_role: str
    zh: str
    zh_hant: str
    en: str
    pronoun: str
    summary: str
    relations: tuple[KnowledgeDossierRelation, ...] = ()
    semantics: tuple[tuple[str, str, str], ...] = ()


def normalize_kb_script(script: str | None) -> str | None:
    """Return the stored script value for ``script`` or ``None`` for "any".

    Accepts the stored short values and the language names used elsewhere
    (``zh-Hans``/``zh-Hant``/``en``), case-insensitively. A shared simplified
    spelling is stored as ``Hans``; traditional-only surfaces are ``Hant``.
    """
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
    """Classify a surface's mined rows into ``hard``, ``soft`` or ``none``.

    A CV name is a hard negative shield, but only when nothing stronger is
    known about the same surface: a core official field family or a surface
    that is contextually linked often enough (``KB_HIGH_LINKED_COUNT``) always
    wins, so ``殘象``/``研究院``/``守岸人`` style official names are never
    suppressed by a bare low prior. Ordinary non-core words with a low prior
    and few contextual links are only soft-shielded (down-weighted).
    """
    if not rows:
        return "none"
    if any(
        row.field_family in KB_CORE_FIELD_FAMILIES
        or row.linked_count >= KB_HIGH_LINKED_COUNT
        for row in rows
    ):
        return "none"
    if any(
        row.field_family == KB_CV_FIELD_FAMILY and row.prior <= 0.0
        for row in rows
    ):
        return "hard"
    if any(
        row.field_family not in KB_CORE_FIELD_FAMILIES
        and row.prior < KB_WEAK_PRIOR_THRESHOLD
        and row.linked_count < KB_HIGH_LINKED_COUNT
        for row in rows
    ):
        return "soft"
    return "none"


DEFAULT_MAX_CONTEXTS_PER_HIT = 2
DEFAULT_MAX_CONTEXT_ZH_SCALARS = 160
DEFAULT_MAX_CONTEXT_EN_SCALARS = 320
DEFAULT_MAX_RELATIONS_PER_HIT = 3

KnowledgeEvidenceKind = Literal["surface", "gloss"]
KnowledgeRelationDirection = Literal["outgoing", "incoming"]


@dataclass(frozen=True)
class KnowledgeSourceProvenance:
    """Source version provenance read atomically from ``kb_metadata``."""

    source_profile: str | None
    source_commit: str | None
    source_game_version: str | None
    source_resource_version: str | None
    source_changelist: str | None
    terms_db_revision: str


@dataclass(frozen=True)
class KnowledgeMatchReason:
    """Explainability metadata for one ``/v1/knowledge/query`` hit."""

    primary_channel: RetrievalChannel
    channels: tuple[RetrievalChannel, ...]
    evidence_kind: KnowledgeEvidenceKind
    matched_spans: tuple[tuple[int, int], ...]
    graph_boosted: bool
    anchor_entity_ids: tuple[str, ...]


@dataclass(frozen=True)
class KnowledgeContextSnippet:
    """Bounded bilingual context excerpt attached to a query hit."""

    context_kind: str
    source_file: str
    text_key: str
    zh_text: str
    en_text: str
    truncated: bool


@dataclass(frozen=True)
class KnowledgeRelationEvidence:
    """One directed 1-hop relation attached to a query hit."""

    relation_type: str
    direction: KnowledgeRelationDirection
    related_entity_id: str
    related_zh: str
    related_en: str
    source_file: str
    evidence_key: str


@dataclass(frozen=True)
class KnowledgeQueryHit:
    """Query-endpoint-specific hit carrying provenance, match reason, and evidence.

    Separate from ``DomainKnowledgeCandidate`` so translation prompts stay
    untouched while ``/v1/knowledge/query`` exposes rich read-only evidence.
    """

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
    """Query-endpoint hits paired with the unified admission decision."""

    hits: tuple[KnowledgeQueryHit, ...] = ()
    abstained: bool = True
    decision_reason: KnowledgeDecisionReason = "no_candidates"


@dataclass(frozen=True)
class _RetrievalDetails:
    """Internal retrieval bundle shared by ``query_with_diagnostics`` and ``query_with_evidence``."""

    selected: tuple[DomainKnowledgeCandidate, ...]
    graph_outcome: GraphBoostOutcome
    entities: dict[str, sqlite3.Row]
    best_tier_by_entity: dict[str, int]
    channel_contributions: dict[tuple[str, str], dict[RetrievalChannel, float]]
    pre_boost_scores: dict[tuple[str, str], float]
    abstained: bool = True
    decision_reason: KnowledgeDecisionReason = "no_candidates"


def _truncate_scalars(text: str, limit: int) -> tuple[str, bool]:
    """Truncate ``text`` to at most ``limit`` Unicode scalars."""
    if len(text) <= limit:
        return text, False
    return text[:limit].rstrip(), True


def _normalize_shifted_spans(
    spans: tuple[tuple[int, int], ...],
    *,
    offset: int,
    max_len: int,
) -> tuple[tuple[int, int], ...]:
    """Shift spans by ``offset`` into the raw query and merge strictly overlapping intervals."""
    shifted = sorted(
        {
            (start + offset, end + offset)
            for start, end in spans
            if 0 <= start + offset < end + offset <= max_len
        }
    )
    if len(shifted) <= 1:
        return tuple(shifted)
    merged: list[tuple[int, int]] = [shifted[0]]
    for start, end in shifted[1:]:
        prev_start, prev_end = merged[-1]
        if start < prev_end:
            merged[-1] = (prev_start, max(prev_end, end))
        else:
            merged.append((start, end))
    return tuple(merged)


def _ordered_channels(
    primary: RetrievalChannel,
    contributions: dict[RetrievalChannel, float],
) -> tuple[RetrievalChannel, ...]:
    """Return all contributing channels with ``primary`` first in deterministic order."""
    others = sorted(
        (ch for ch in contributions if ch != primary),
        key=lambda ch: (-contributions[ch], ch),
    )
    return (primary, *others)


@dataclass(frozen=True)
class _RawChannelHit:
    """One unmerged retrieval hit carrying its exact evidence tier and spans."""

    entity_id: str
    surface: str
    channel: RetrievalChannel
    rank: int
    evidence_tier: int
    spans: tuple[tuple[int, int], ...]
    trust_tier: TrustTier | None = None
    raw_bm25: float | None = None
    matched_probes: tuple[str, ...] = ()
    alias_kind: str | None = None


@dataclass
class _PendingPrefixHit:
    """A prefix-only Latin Tier 0 hit awaiting query-shape or multi-probe proof."""

    rank_score: float
    spans: set[tuple[int, int]]
    probes: set[str]


_CHANNEL_WEIGHTS: dict[RetrievalChannel, float] = {
    "lexical_alias": 1.35,
    "short_ngram": 1.15,
    "fts5_trigram": 1.0,
    "graph_neighbor": 0.85,
}
_SQL_IN_CHUNK = 200
_SUPPLEMENT_TYPES = tuple(k for k, v in ENTITY_TYPE_POLICIES.items() if v.late_supplement)

_EVIDENCE_UNION_CHUNK = 50
_EN_TOKEN_RE = re.compile(r"[A-Za-z0-9]+(?:['’-][A-Za-z0-9]+)*")

# Deterministic lightweight context-disambiguation cues & moderate score nudges.
# All adjustments are additive ranking signals and never hard-filter candidates.
_ENTITY_TRUST_BONUS: dict[str, float] = {
    "official_authoritative": 0.0040,
    "official_derived": 0.0010,
    "community_curated": 0.0,
}
_MATCH_TRUST_BONUS: dict[str, float] = {
    "official_authoritative": 0.0020,
    "official_derived": 0.0005,
    "community_curated": 0.0,
}

_WEAPON_GENERAL_CUE_CJK = ("武器", "专武")
_WEAPON_GENERAL_CUE_LATIN_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:weapon|weapons|signature)(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_RESONATOR_CUE_CJK = (
    "角色", "主C", "副C", "主c", "副c", "奶妈", "共鸣者", "配队", "合轴", "零加一", "满链", "共鸣链",
)
_RESONATOR_CUE_LATIN_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:resonator|resonators|dps|sub-dps|healer|support|carry)(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_ECHO_BOSS_CUE_CJK = ("声骸", "首位", "四费", "4费", "4C", "4c", "三费", "3费", "梦魇")
_ECHO_BOSS_CUE_LATIN_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:boss|bosses|echo|echoes|4-cost|overlord|calamity)(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_AREA_COUNTRY_CUE_CJK = ("地图", "区域", "城", "山", "岛", "港", "地区", "探索", "遗址", "金库")
_AREA_COUNTRY_CUE_LATIN_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:area|region|city|country|nation|map|mountain|island|"
    r"port|vault|ruins|archipelago)(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_SONATA_GENERAL_CUE_CJK = ("套装", "声骸套")
_SONATA_GENERAL_CUE_LATIN_RE = re.compile(r"(?<![A-Za-z0-9])(?:sonata|set)(?![A-Za-z0-9])", re.IGNORECASE)
_SONATA_2PC_CUE_CJK = ("二件套", "两件套", "2件套")
_SONATA_2PC_CUE_LATIN_RE = re.compile(r"(?<![A-Za-z0-9])(?:2pc|2-pc|2-piece|2\s+piece)(?![A-Za-z0-9])", re.IGNORECASE)
_SONATA_5PC_CUE_CJK = ("五件套", "5件套")
_SONATA_5PC_CUE_LATIN_RE = re.compile(r"(?<![A-Za-z0-9])(?:5pc|5-pc|5-piece|5\s+piece)(?![A-Za-z0-9])", re.IGNORECASE)

_ELEMENT_CUES: tuple[tuple[str, str, str, re.Pattern[str]], ...] = (
    ("element:1", "冷凝", "glacio", re.compile(r"(?<![A-Za-z0-9])glacio(?![A-Za-z0-9])", re.IGNORECASE)),
    ("element:2", "热熔", "fusion", re.compile(r"(?<![A-Za-z0-9])fusion(?![A-Za-z0-9])", re.IGNORECASE)),
    ("element:3", "导电", "electro", re.compile(r"(?<![A-Za-z0-9])electro(?![A-Za-z0-9])", re.IGNORECASE)),
    ("element:4", "气动", "aero", re.compile(r"(?<![A-Za-z0-9])aero(?![A-Za-z0-9])", re.IGNORECASE)),
    ("element:5", "衍射", "spectro", re.compile(r"(?<![A-Za-z0-9])spectro(?![A-Za-z0-9])", re.IGNORECASE)),
    ("element:6", "湮灭", "havoc", re.compile(r"(?<![A-Za-z0-9])havoc(?![A-Za-z0-9])", re.IGNORECASE)),
)


@dataclass(frozen=True)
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


def _has_cue(text: str, cjk_terms: tuple[str, ...], latin_re: re.Pattern[str]) -> bool:
    return any(tok in text for tok in cjk_terms) or latin_re.search(text) is not None


def _extract_disambiguation_cues(text: str) -> _QueryDisambiguationCues:
    has_2pc = _has_cue(text, _SONATA_2PC_CUE_CJK, _SONATA_2PC_CUE_LATIN_RE)
    has_5pc = _has_cue(text, _SONATA_5PC_CUE_CJK, _SONATA_5PC_CUE_LATIN_RE)
    weapon_subtypes = extract_weapon_subtype_cues(text)
    matched = [
        (elem_id, (zh_cue, en_cue))
        for elem_id, zh_cue, en_cue, en_re in _ELEMENT_CUES
        if zh_cue in text or en_re.search(text) is not None
    ]
    return _QueryDisambiguationCues(
        weapon=bool(weapon_subtypes) or _has_cue(text, _WEAPON_GENERAL_CUE_CJK, _WEAPON_GENERAL_CUE_LATIN_RE),
        weapon_subtypes=weapon_subtypes,
        resonator=_has_cue(text, _RESONATOR_CUE_CJK, _RESONATOR_CUE_LATIN_RE),
        echo_boss=_has_cue(text, _ECHO_BOSS_CUE_CJK, _ECHO_BOSS_CUE_LATIN_RE),
        area_country=_has_cue(text, _AREA_COUNTRY_CUE_CJK, _AREA_COUNTRY_CUE_LATIN_RE),
        sonata_general=has_2pc or has_5pc or _has_cue(text, _SONATA_GENERAL_CUE_CJK, _SONATA_GENERAL_CUE_LATIN_RE),
        sonata_2pc=has_2pc,
        sonata_5pc=has_5pc,
        elements=frozenset(eid for eid, _ in matched),
        element_labels=tuple(lbl for _, lbl in matched),
    )


def initialize_knowledge_db(
    conn: sqlite3.Connection, *, include_parallel_corpus: bool = True
) -> None:
    """Create the companion knowledge base schema on ``conn``.

    ``include_parallel_corpus`` is opt-in at the build layer
    (``create_knowledge_database`` defaults it off), while the default here
    stays on so a caller that wants the full schema keeps getting it. A
    database without the corpus tables is a legal artifact the reader serves.
    """
    conn.executescript(
        KB_CORE_SCHEMA
        + KB_STRUCTURED_SCHEMA
        + (KB_PARALLEL_SCHEMA + DIALOGUE_SCHEMA if include_parallel_corpus else "")
    )


def connect_knowledge_db_read_only(db_path: str | Path) -> sqlite3.Connection:
    """Open an existing ``knowledge.db`` strictly read-only."""
    path = Path(db_path)
    if not path.is_file():
        raise KnowledgeBaseError(
            f"knowledge database does not exist or is not a file: {path}"
        )
    try:
        conn = sqlite3.connect(
            f"{path.resolve().as_uri()}?mode=ro",
            uri=True,
            check_same_thread=False,
        )
    except sqlite3.Error as exc:
        raise KnowledgeBaseError(
            f"cannot open knowledge database read-only: {exc}"
        ) from exc
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only = ON;")
    return conn


def _close_read_handles(handles: Sequence[_ThreadReadHandle]) -> None:
    """Close read-only handles, ignoring one already closed elsewhere."""
    for handle in handles:
        _close_quietly(handle.connection)


def _close_quietly(connection: sqlite3.Connection) -> None:
    try:
        connection.close()
    except sqlite3.Error:
        pass


def compute_terms_db_revision(
    terms_db_path: str | Path, *, immutable: bool = False
) -> str:
    """Compute the canonical SHA-256 revision of a ``terms.db`` file.

    Matches ``wuwaterm.lookup.dictionary_revision`` bit-for-bit without
    coupling the companion knowledge DB module to ``lookup.py``.
    """
    path = Path(terms_db_path)
    if not path.is_file():
        raise KnowledgeBaseError(f"terms database does not exist: {path}")
    if immutable and path.is_symlink():
        raise KnowledgeBaseError(f"terms database must not be a symlink: {path}")
    if immutable and any(
        path.with_name(path.name + suffix).exists()
        or path.with_name(path.name + suffix).is_symlink()
        for suffix in ("-wal", "-shm", "-journal")
    ):
        raise KnowledgeBaseError(f"terms database sidecar exists: {path}")
    uri = f"{path.resolve().as_uri()}?mode=ro"
    if immutable:
        uri += "&immutable=1"
    try:
        conn = sqlite3.connect(
            uri,
            uri=True,
            check_same_thread=False,
        )
    except sqlite3.Error as exc:
        raise KnowledgeBaseError(f"cannot open terms database: {exc}") from exc
    with closing(conn):
        conn.row_factory = sqlite3.Row
        rows = sorted(
            (
                str(row["category"]),
                str(row["source_file"]),
                str(row["source_id"]),
                str(row["text_key"]),
                str(row["zh"]),
                str(row["en"]),
                str(row["pinyin"]),
                str(row["pinyin_abbrev"]),
            )
            for row in conn.execute(
                "SELECT category, source_file, source_id, text_key, zh, en, "
                "pinyin, pinyin_abbrev FROM terms"
            )
        )
    payload = json.dumps(
        ("wuwaterm-review-dictionary-v1", rows),
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _as_trust_tier(value: str) -> TrustTier:
    if value in TRUST_TIERS:
        return cast(TrustTier, value)
    raise KnowledgeBaseError(f"invalid trust_tier in knowledge.db: {value!r}")


@dataclass(slots=True)
class _KeyAccum:
    """Mutable per-(entity_id, surface) fusion accumulator inside ``_retrieve_candidates``."""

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
    """One thread's read-only SQLite handle, released with the thread."""

    __slots__ = ("connection", "__weakref__")

    def __init__(self, connection: sqlite3.Connection) -> None:
        self.connection = connection


class KnowledgeBaseReader:
    """Read-only Lexical RAG retriever bound to a specific ``terms.db`` revision.

    One read-only handle per calling thread. A single shared handle serialised
    every concurrent query behind SQLite's own connection mutex, so on a
    one-vCPU host ``/v1/knowledge/query`` queued behind ``/v1/translations``.
    Handles open lazily, are owned by their thread's local storage, and are
    tracked only weakly, so a finished thread releases its descriptor even when
    the runtime keeps this reader alive for hours. ``close()`` never tears a
    handle out from under a query running in another thread: it closes them
    immediately when nothing is in flight and lets the last in-flight session
    finish the teardown otherwise. Metadata and the relation graph load once and
    stay shared read-only state.
    """

    def __init__(
        self,
        db_path: str | Path,
        *,
        expected_terms_db_revision: str,
    ) -> None:
        if not expected_terms_db_revision or not expected_terms_db_revision.strip():
            raise KnowledgeBaseError("expected_terms_db_revision must be non-empty")
        self._db_path = Path(db_path)
        self._expected_terms_db_revision = expected_terms_db_revision.strip()
        self._state_lock = threading.Lock()
        self._handles: dict[int, weakref.ReferenceType[_ThreadReadHandle]] = {}
        self._thread_handle = threading.local()
        self._active_sessions = 0
        self._closed = False
        self._entity_graph: EntityGraph | None = None
        self._sonata_piece_by_entity: dict[str, int] | None = None
        self._entity_elements: dict[str, frozenset[str]] | None = None
        self._has_structured_tables = False
        self._name_starts: tuple[str, ...] | None = None
        self._name_trigrams: frozenset[str] | None = None
        self._phrase_index: (
            tuple[
                tuple[KnowledgePhrase, ...],
                tuple[str, ...],
                dict[str, tuple[int, ...]],
                dict[str, tuple[int, ...]],
                dict[str, int],
            ]
            | None
        ) = None
        try:
            with self.session():
                self._metadata = self._load_and_validate_metadata()
                self._name_starts, self._name_trigrams = self._load_name_prefilter()
        except Exception:
            self.close()
            raise

    def _session_depth(self) -> int:
        """Return how many sessions the calling thread currently holds."""
        depth: int = getattr(self._thread_handle, "depth", 0)
        return depth

    def _live_handles_locked(self) -> list[_ThreadReadHandle]:
        """Return the handles still owned by a live thread, dropping dead entries."""
        live: list[_ThreadReadHandle] = []
        for key in list(self._handles):
            handle = self._handles[key]()
            if handle is None:
                del self._handles[key]
            else:
                live.append(handle)
        return live

    def _open_thread_handle_locked(self) -> _ThreadReadHandle:
        self._live_handles_locked()
        handle = _ThreadReadHandle(connect_knowledge_db_read_only(self._db_path))
        self._handles[id(handle)] = weakref.ref(handle)
        # The handle lives in this thread's local storage, so a finished thread
        # drops it and this finalizer closes the descriptor then. The map entry
        # is pruned by the next lookup or teardown instead of from GC, which
        # would mutate the map underneath a concurrent teardown.
        weakref.finalize(handle, _close_quietly, handle.connection)
        return handle

    @property
    def _conn(self) -> sqlite3.Connection:
        """Return this thread's read-only handle, opening it on first use.

        A session already in progress keeps its right to a handle even when a
        reload has closed this reader in the meantime: its teardown is deferred
        until the session ends.
        """
        handle: _ThreadReadHandle | None = getattr(self._thread_handle, "handle", None)
        if handle is not None:
            return handle.connection
        with self._state_lock:
            if self._closed and not self._session_depth():
                raise KnowledgeBaseError("knowledge base reader is closed")
            handle = self._open_thread_handle_locked()
            self._thread_handle.handle = handle
        return handle.connection

    @property
    def _live_handle_count(self) -> int:
        """Return how many read handles a live thread still owns, pruning dead ones."""
        with self._state_lock:
            return len(self._live_handles_locked())

    def _fts_session_cache(
        self,
    ) -> dict[tuple[str, int, frozenset[str] | None], tuple[tuple[float, str, int], ...]] | None:
        return getattr(self._thread_handle, "fts_cache", None)

    @contextmanager
    def session(self) -> Iterator[None]:
        """Hold the read handles open for one read-only operation.

        A ``close()`` racing this operation defers teardown to the release of
        the last session, so a reload cannot close a handle that another
        thread is mid-query on. Outermost entry also binds a request-scoped
        FTS probe cache that is dropped immediately when the session ends.
        """
        with self._state_lock:
            if self._closed:
                raise KnowledgeBaseError("knowledge base reader is closed")
            depth = self._session_depth()
            if depth == 0:
                self._thread_handle.fts_cache = {}
            self._thread_handle.depth = depth + 1
            self._active_sessions += 1
        try:
            yield
        finally:
            self._release_session()

    def _teardown_locked(self) -> list[_ThreadReadHandle]:
        """Drop the cached read state; returns the handles the caller must close."""
        self._entity_graph = None
        self._sonata_piece_by_entity = None
        self._entity_elements = None
        self._phrase_index = None
        self._name_starts = None
        self._name_trigrams = None
        handles = self._live_handles_locked()
        self._handles.clear()
        self._thread_handle = threading.local()
        return handles

    def _release_session(self) -> None:
        with self._state_lock:
            depth = self._session_depth()
            if depth:
                self._thread_handle.depth = depth - 1
                if depth == 1:
                    self._thread_handle.fts_cache = None
            self._active_sessions -= 1
            if self._active_sessions or not self._closed:
                return
            handles = self._teardown_locked()
        _close_read_handles(handles)

    def _load_and_validate_metadata(self) -> dict[str, str]:
        try:
            rows = self._conn.execute(
                "SELECT key, value FROM kb_metadata ORDER BY key"
            ).fetchall()
        except sqlite3.Error as exc:
            raise KnowledgeBaseError(
                f"failed reading kb_metadata from {self._db_path}: {exc}"
            ) from exc
        metadata = {str(row["key"]): str(row["value"]) for row in rows}
        schema_version = metadata.get("kb_schema_version")
        if schema_version != KB_SCHEMA_VERSION:
            raise KnowledgeBaseError(
                f"unsupported kb_schema_version: expected {KB_SCHEMA_VERSION!r}, "
                f"got {schema_version!r}"
            )
        actual_revision = metadata.get("terms_db_revision")
        if actual_revision != self._expected_terms_db_revision:
            raise KnowledgeBaseRevisionMismatchError(
                "terms_db_revision mismatch (fail-closed): "
                f"expected {self._expected_terms_db_revision!r}, "
                f"got {actual_revision!r}"
            )
        try:
            existing_tables = {
                str(row["name"])
                for row in self._conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                ).fetchall()
            }
        except sqlite3.Error as exc:
            raise KnowledgeBaseError(
                f"failed inspecting sqlite_master from {self._db_path}: {exc}"
            ) from exc
        missing_tables = EXPECTED_KB_LOGICAL_TABLES - existing_tables
        if missing_tables:
            raise KnowledgeBaseError(
                "knowledge database is missing required tables: "
                f"{sorted(missing_tables)!r}"
            )
        has_parallel_tables = EXPECTED_KB_PARALLEL_TABLES <= existing_tables
        if "dialogue_occurrence" in existing_tables and not has_parallel_tables:
            raise KnowledgeBaseError(
                "knowledge database has dialogue_occurrence without its parallel_text owner"
            )
        corpus_marker = metadata.get(KB_PARALLEL_CORPUS_METADATA_KEY)
        if corpus_marker is not None:
            if corpus_marker not in (
                KB_PARALLEL_CORPUS_INCLUDED,
                KB_PARALLEL_CORPUS_ABSENT,
            ):
                raise KnowledgeBaseError(
                    f"unsupported {KB_PARALLEL_CORPUS_METADATA_KEY}: {corpus_marker!r}"
                )
            if (corpus_marker == KB_PARALLEL_CORPUS_INCLUDED) != has_parallel_tables:
                raise KnowledgeBaseError(
                    f"{KB_PARALLEL_CORPUS_METADATA_KEY}={corpus_marker!r} disagrees "
                    "with the knowledge database table set"
                )
        self.has_atomic_facts = EXPECTED_KB_ATOMIC_TABLES <= existing_tables
        present_structured = EXPECTED_KB_STRUCTURED_TABLES & existing_tables
        if present_structured and present_structured != EXPECTED_KB_STRUCTURED_TABLES:
            raise KnowledgeBaseError(
                "knowledge database has an incomplete structured table set: "
                f"{sorted(EXPECTED_KB_STRUCTURED_TABLES - present_structured)!r} missing"
            )
        self._has_structured_tables = bool(present_structured)
        return metadata

    @property
    def has_structured_tables(self) -> bool:
        """Whether this artifact carries the optional archive/mined tables."""
        return self._has_structured_tables

    @property
    def metadata(self) -> dict[str, str]:
        return dict(self._metadata)

    def source_provenance(self) -> KnowledgeSourceProvenance:
        """Return source provenance fields recorded in ``kb_metadata``."""
        return KnowledgeSourceProvenance(
            source_profile=self._metadata.get("source_profile"),
            source_commit=self._metadata.get("source_commit"),
            source_game_version=self._metadata.get("source_game_version"),
            source_resource_version=self._metadata.get("source_resource_version"),
            source_changelist=self._metadata.get("source_changelist"),
            terms_db_revision=self._metadata["terms_db_revision"],
        )

    @property
    def entity_graph(self) -> EntityGraph:
        """Lazily load and cache the compact read-only 1-hop relation graph."""
        graph = self._entity_graph
        if graph is None:
            graph = EntityGraph.from_connection(self._conn)
            self._entity_graph = graph
        return graph

    def close(self) -> None:
        with self._state_lock:
            self._closed = True
            if self._active_sessions:
                # An in-flight query still reads the graph and the handle, so the
                # teardown belongs to whichever session finishes last.
                return
            handles = self._teardown_locked()
        _close_read_handles(handles)

    def _get_sonata_piece_map(self) -> dict[str, int]:
        """Lazily load 2pc/5pc role per ``sonata_fetter`` from ``same_sonata_group``."""
        mapping = self._sonata_piece_by_entity
        if mapping is None:
            loaded: dict[str, int] = {}
            rows = self._conn.execute(
                "SELECT src_entity_id, dst_entity_id FROM kb_relations "
                "WHERE relation_type = 'same_sonata_group'"
            ).fetchall()
            for row in rows:
                loaded[str(row["src_entity_id"])] = 2
                loaded[str(row["dst_entity_id"])] = 5
            mapping = loaded
            self._sonata_piece_by_entity = mapping
        return mapping

    def _get_entity_element_map(self) -> dict[str, frozenset[str]]:
        """Lazily load ``has_element`` targets per entity for elemental disambiguation."""
        elements = self._entity_elements
        if elements is None:
            grouped: dict[str, set[str]] = {}
            rows = self._conn.execute(
                "SELECT src_entity_id, dst_entity_id FROM kb_relations "
                "WHERE relation_type = 'has_element'"
            ).fetchall()
            for row in rows:
                grouped.setdefault(str(row["src_entity_id"]), set()).add(
                    str(row["dst_entity_id"])
                )
            elements = {eid: frozenset(elems) for eid, elems in grouped.items()}
            self._entity_elements = elements
        return elements

    def _disambiguation_bonus(
        self,
        *,
        entity_id: str,
        entity_type: str,
        zh: str,
        en: str,
        entity_trust_tier: str,
        match_trust_tier: str,
        context_gloss: str,
        cues: _QueryDisambiguationCues,
    ) -> float:
        """Compute moderate deterministic disambiguation bonus for one candidate."""
        bonus = _ENTITY_TRUST_BONUS.get(entity_trust_tier, 0.0) + _MATCH_TRUST_BONUS.get(
            match_trust_tier, 0.0
        )
        policy = entity_policy(entity_type, entity_trust_tier)
        if cues.weapon:
            if policy.match_weapon_subtype:
                if cues.weapon_subtypes:
                    weapon_subtype = infer_weapon_subtype(entity_id, zh, en)
                    if weapon_subtype in cues.weapon_subtypes:
                        bonus += 0.0105
                    elif weapon_subtype is None:
                        bonus += 0.0045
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
            piece_kind = self._get_sonata_piece_map().get(entity_id)
            if piece_kind == 2 and cues.sonata_2pc and not cues.sonata_5pc:
                bonus += 0.0060
            elif piece_kind == 5 and cues.sonata_5pc and not cues.sonata_2pc:
                bonus += 0.0060
            elif piece_kind == 5 and not cues.sonata_2pc:
                # Default to signature 5pc set effect unless 2pc was explicitly requested.
                bonus += 0.0020
        if cues.elements:
            if policy.has_element_relation:
                entity_elems = self._get_entity_element_map().get(entity_id)
                if entity_elems and (entity_elems & cues.elements):
                    bonus += 0.0045
            elif policy.match_sonata_pieces and context_gloss:
                gloss_cf = context_gloss.casefold()
                if any(
                    zh_cue in context_gloss or en_cue in gloss_cf
                    for zh_cue, en_cue in cues.element_labels
                ):
                    bonus += 0.0035
        return bonus

    def __enter__(self) -> KnowledgeBaseReader:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def entity_count(self) -> int:
        row = self._conn.execute("SELECT COUNT(*) AS count FROM kb_entities").fetchone()
        return int(row["count"]) if row is not None else 0

    def query_atomic_facts(
        self, paragraphs: Sequence[tuple[str, Sequence[str]]],
    ) -> tuple[StructuredEntityFact, ...]:
        """Rank within confirmed paragraphs, counting bilingual aliases only once."""
        if not self.has_atomic_facts:
            return ()
        ranked: dict[str, tuple[int, int, str, StructuredEntityFact]] = {}
        for text, surfaces in paragraphs:
            hits = {s.casefold(): s for s in surfaces}
            for chunk in _iter_chunks(sorted(hits), _SQL_IN_CHUNK):
                marks = ",".join("?" for _ in chunk)
                rows = self._conn.execute(
                    "SELECT * FROM kb_atomic_facts WHERE fact_id IN "
                    f"(SELECT fact_id FROM kb_atomic_anchors WHERE anchor_key IN ({marks}))",
                    chunk,
                )
                for row in rows:
                    groups = json.loads(row["anchor_keys"])
                    matched = [next((hits[k] for k in names if k in hits), None) for names in groups]
                    # A speaker alone cannot authorize an absent subject's title.
                    if not matched[0]:
                        continue
                    keywords = sum(
                        bool(re.search(rf"(?<![a-z0-9]){re.escape(k)}(?![a-z0-9])", text, re.I))
                        if k.isascii() else k in text
                        for k in json.loads(row["context_keywords"])
                    )
                    overlap = sum(bool(s) for s in matched) + keywords
                    if overlap < 2:
                        continue
                    fid = row["fact_id"]
                    fact = StructuredEntityFact(
                        entity_id=f"atomic:{fid}", surface=matched[0], hint=row["fact_text"],
                        zh=row["subject_zh"], en=row["subject_en"],
                        entity_type=row["category"], anchored=True,
                    )
                    rank = (-row["priority"], -overlap, fid, fact)
                    if fid not in ranked or rank[:3] < ranked[fid][:3]:
                        ranked[fid] = rank
        selected: list[StructuredEntityFact] = []
        remaining = 160
        for _, _, _, fact in sorted(ranked.values(), key=lambda item: item[:3]):
            if len(fact.hint) <= remaining and fact.hint not in {f.hint for f in selected}:
                selected.append(fact)
                remaining -= len(fact.hint) + 1
                if len(selected) == 2:
                    break
        return tuple(selected)

    def query_surface_prior(
        self, surface: str, *, script: str | None = None
    ) -> tuple[SurfacePrior, ...]:
        """Return the mined contextual prior rows for ``surface``.

        ``script`` accepts the stored values (``Hans``/``Hant``/``Latn``) or
        the language names used elsewhere (``zh-Hans``/``zh-Hant``/``en``);
        ``None`` returns every script. A v5 artifact without the structured
        tables returns ``()``.
        """
        if not self._has_structured_tables or not surface or not surface.strip():
            return ()
        cleaned = surface.strip()
        return tuple(
            self._load_surface_priors({cleaned}, script=script).get(cleaned.casefold(), ())
        )

    def _load_surface_priors(
        self, surfaces: Collection[str], *, script: str | None = None
    ) -> dict[str, tuple[SurfacePrior, ...]]:
        """Batch-load prior rows per surface in one bounded query per chunk."""
        if not surfaces:
            return {}
        resolved_script = normalize_kb_script(script)
        grouped: dict[str, list[SurfacePrior]] = {}
        ordered = sorted({s for s in surfaces if s})
        for chunk in _iter_chunks(ordered, _SQL_IN_CHUNK):
            placeholders = ",".join("?" for _ in chunk)
            script_clause = " AND script = ?" if resolved_script is not None else ""
            params: list[object] = [*chunk]
            if resolved_script is not None:
                params.append(resolved_script)
            rows = self._conn.execute(
                "SELECT surface, script, entity_id, field_family, linked_count, "
                "total_count, prior FROM kb_surface_prior "
                f"WHERE surface IN ({placeholders}){script_clause} "
                "ORDER BY surface, total_count DESC, prior DESC, field_family, entity_id",
                params,
            ).fetchall()
            for row in rows:
                grouped.setdefault(str(row["surface"]).casefold(), []).append(
                    SurfacePrior(
                        surface=str(row["surface"]),
                        script=str(row["script"]),
                        entity_id=str(row["entity_id"]),
                        field_family=str(row["field_family"]),
                        linked_count=int(row["linked_count"]),
                        total_count=int(row["total_count"]),
                        prior=float(row["prior"]),
                    )
                )
        return {surface: tuple(items) for surface, items in grouped.items()}

    def is_negative_shield(
        self, surface: str, *, script: str | None = None
    ) -> NegativeShield:
        """Classify ``surface`` as a ``hard``, ``soft`` or absent negative shield.

        See :func:`decide_surface_shield` for the exact rule: a CV name is
        hard-shielded, an ordinary non-core surface with a low prior and few
        links is soft-shielded, and core official entities or well-linked
        surfaces are never shielded.
        """
        return decide_surface_shield(self.query_surface_prior(surface, script=script))

    def _load_phrase_index(
        self,
    ) -> tuple[
        tuple[KnowledgePhrase, ...],
        tuple[str, ...],
        dict[str, tuple[int, ...]],
        dict[str, tuple[int, ...]],
        dict[str, int],
    ]:
        cached = self._phrase_index
        if cached is not None:
            return cached
        best_by_key: dict[tuple[str, str], KnowledgePhrase] = {}
        for row in self._conn.execute(
            "SELECT phrase_zh, phrase_en, support, dice, pmi FROM kb_phrases "
            "ORDER BY phrase_zh, phrase_en"
        ):
            phrase = KnowledgePhrase(
                phrase_zh=str(row["phrase_zh"]),
                phrase_en=str(row["phrase_en"]),
                support=int(row["support"]),
                dice=float(row["dice"]),
                pmi=float(row["pmi"]),
            )
            en_tokens = tuple(_tok.casefold() for _tok in _EN_TOKEN_RE.findall(phrase.phrase_en))
            en_key = " ".join(en_tokens) or phrase.phrase_en.casefold()
            dedup_key = (phrase.phrase_zh, en_key)
            prev = best_by_key.get(dedup_key)
            if prev is None or (
                -phrase.dice,
                -phrase.support,
                -phrase.pmi,
                phrase.phrase_en == phrase.phrase_en.casefold(),
                phrase.phrase_en,
            ) < (
                -prev.dice,
                -prev.support,
                -prev.pmi,
                prev.phrase_en == prev.phrase_en.casefold(),
                prev.phrase_en,
            ):
                best_by_key[dedup_key] = phrase
        rows = tuple(best_by_key.values())
        folded_zh_rows = tuple(fold_hant(phrase.phrase_zh) for phrase in rows)
        zh_buckets: dict[str, list[int]] = {}
        en_index: dict[str, list[int]] = {}
        en_widths: dict[str, int] = {}
        for idx, phrase in enumerate(rows):
            folded_zh = folded_zh_rows[idx]
            if len(folded_zh) >= 2:
                zh_buckets.setdefault(folded_zh[:2], []).append(idx)
            en_tokens = tuple(_tok.casefold() for _tok in _EN_TOKEN_RE.findall(phrase.phrase_en))
            en_norm = " ".join(en_tokens)
            if en_norm:
                en_index.setdefault(en_norm, []).append(idx)
                first = en_tokens[0]
                en_widths[first] = max(en_widths.get(first, 0), len(en_tokens))
        index = (
            rows,
            folded_zh_rows,
            {key: tuple(value) for key, value in zh_buckets.items()},
            {key: tuple(value) for key, value in en_index.items()},
            en_widths,
        )
        self._phrase_index = index
        return index

    def query_phrases(
        self, text: str, *, folded_text: str | None = None
    ) -> tuple[KnowledgePhrase, ...]:
        """Return verified official compound phrases that occur in ``text``.

        Folds Traditional Chinese characters 1-to-1 to Simplified via the
        shared ``name_boundary`` table so Traditional input finds simplified
        ``kb_phrases`` rows without shifting offsets, then orders hits longest
        first so a maximal compound wins over its fragments.
        """
        if not self._has_structured_tables or not text:
            return ()
        rows, folded_zh_rows, zh_buckets, en_index, en_widths = self._load_phrase_index()
        if not rows:
            return ()
        matched: set[int] = set()
        folded = fold_hant(text) if folded_text is None else folded_text
        for start in range(len(folded) - 1):
            for idx in zh_buckets.get(folded[start : start + 2], ()):
                if folded.startswith(folded_zh_rows[idx], start):
                    matched.add(idx)
        tokens = [_tok.casefold() for _tok in _EN_TOKEN_RE.findall(text)]
        if tokens:
            for start, token in enumerate(tokens):
                for width in range(1, min(en_widths.get(token, 0), len(tokens) - start) + 1):
                    matched.update(
                        en_index.get(" ".join(tokens[start : start + width]), ())
                    )
            for token in tokens:
                if "-" in token:
                    for part in token.split("-"):
                        if part:
                            matched.update(en_index.get(part, ()))
        hits = [rows[idx] for idx in matched]
        hits.sort(
            key=lambda row: (-len(row.phrase_zh), -row.support, row.phrase_zh, row.phrase_en)
        )
        return tuple(hits)

    def _load_dossier_rows(self, keys: Collection[str]) -> list[sqlite3.Row]:
        rows: list[sqlite3.Row] = []
        ordered = sorted({key for key in keys if key})
        for chunk in _iter_chunks(ordered, _SQL_IN_CHUNK):
            placeholders = ",".join("?" for _ in chunk)
            rows.extend(
                self._conn.execute(
                    "SELECT card_id, entity_id, entity_type, field_role, name_zh, "
                    "name_hant, name_en, pronoun, relations_json, summary, card_json "
                    f"FROM kb_dossiers WHERE card_id IN ({placeholders}) "
                    f"OR entity_id IN ({placeholders}) ORDER BY card_id",
                    [*chunk, *chunk],
                ).fetchall()
            )
        return rows

    @staticmethod
    def _dossier_from_row(row: sqlite3.Row) -> KnowledgeDossier:
        relations = parse_dossier_relations(row["relations_json"])
        semantics: list[tuple[str, str, str]] = []
        try:
            card = json.loads(str(row["card_json"]))
        except json.JSONDecodeError:
            card = {}
        if isinstance(card, dict) and isinstance(card.get("semantics"), list):
            for sem in card["semantics"]:
                if isinstance(sem, dict):
                    semantics.append(
                        (
                            str(sem.get("field_role", "")),
                            str(sem.get("zh-Hans", "")),
                            str(sem.get("en", "")),
                        )
                    )
        return KnowledgeDossier(
            card_id=str(row["card_id"]),
            entity_id=str(row["entity_id"]),
            entity_type=str(row["entity_type"]),
            field_role=str(row["field_role"]),
            zh=str(row["name_zh"]),
            zh_hant=str(row["name_hant"]),
            en=str(row["name_en"]),
            pronoun=str(row["pronoun"]),
            summary=str(row["summary"]),
            relations=relations,
            semantics=tuple(semantics),
        )

    def query_dossiers_for_entities(
        self,
        entity_ids: Collection[str],
        *,
        max_hops: int = 2,
        max_dossiers: int = 64,
    ) -> tuple[KnowledgeDossier, ...]:
        """Return archive dossiers for ``entity_ids`` and their bounded relation hops.

        The first hop matches a dossier by ``entity_id`` or ``card_id``; each
        further hop follows the card's L3 relation targets, so an anchored
        entity expands to its ability/skill/term neighbours. ``max_hops=2``
        (the default) is the supported two-hop expansion, and
        ``max_dossiers`` bounds the whole result.
        """
        if not self._has_structured_tables or max_hops < 0 or max_dossiers <= 0:
            return ()
        frontier = sorted({eid for eid in entity_ids if eid})
        if not frontier:
            return ()
        seen_cards: set[str] = set()
        ordered: list[KnowledgeDossier] = []
        for hop in range(max_hops + 1):
            rows = self._load_dossier_rows(frontier)
            next_frontier: set[str] = set()
            for row in rows:
                card_id = str(row["card_id"])
                if card_id in seen_cards:
                    continue
                seen_cards.add(card_id)
                dossier = self._dossier_from_row(row)
                ordered.append(dossier)
                if hop < max_hops:
                    next_frontier.update(
                        rel.target for rel in dossier.relations if rel.target
                    )
                if len(ordered) >= max_dossiers:
                    return tuple(ordered)
            frontier = sorted(next_frontier - seen_cards)
            if not frontier:
                break
        return tuple(ordered)

    def resolve_entity_ids_for_surfaces(
        self,
        surfaces: Collection[str],
        *,
        limit: int = 16,
        max_entities_per_surface: int = 4,
    ) -> tuple[tuple[str, str], ...]:
        """Map surfaces to entity ids through indexed name and alias columns.

        Returns ``(surface, entity_id)`` pairs for at most ``limit`` distinct
        surfaces, in input order and then entity-id order. Combat labels
        are excluded before the per-surface cap, including alias matches.
        This is the bounded bridge from a
        locked or referenced official surface to the dossier keyed by entity
        id. A surface may map to several entities; the caller decides whether
        that ambiguity is usable evidence.
        """
        if limit <= 0 or max_entities_per_surface <= 0:
            return ()
        ordered = tuple(
            dict.fromkeys(
                surface for surface in surfaces if surface and surface.strip()
            )
        )[:limit]
        norm_to_surfaces: dict[str, list[str]] = {}
        for surface in ordered:
            norm = normalize_text(surface)
            if norm:
                norm_to_surfaces.setdefault(norm, []).append(surface)
        if not norm_to_surfaces:
            return ()
        found: dict[str, list[str]] = {surface: [] for surface in ordered}
        for chunk in _iter_chunks(tuple(norm_to_surfaces), _SQL_IN_CHUNK):
            chunk_set = set(chunk)
            placeholders = ",".join("?" for _ in chunk)
            entity_rows = self._conn.execute(
                f"SELECT entity_id, entity_type, trust_tier, zh_norm, en_norm FROM kb_entities "
                f"WHERE zh_norm IN ({placeholders}) OR en_norm IN ({placeholders}) "
                f"ORDER BY entity_id",
                [*chunk, *chunk],
            ).fetchall()
            alias_rows = self._conn.execute(
                "SELECT entity_id, entity_type, e.trust_tier, alias_norm "
                "FROM kb_aliases JOIN kb_entities AS e USING (entity_id) "
                f"WHERE alias_norm IN ({placeholders}) "
                f"ORDER BY entity_id, alias_surface",
                chunk,
            ).fetchall()
            matched: list[tuple[str, str]] = []
            for row in entity_rows:
                if not entity_policy(row["entity_type"], row["trust_tier"]).profile_eligible:
                    continue
                entity_id = str(row["entity_id"])
                for norm in (str(row["zh_norm"]), str(row["en_norm"])):
                    if norm in chunk_set:
                        matched.append((norm, entity_id))
            for row in alias_rows:
                if not entity_policy(row["entity_type"], row["trust_tier"]).profile_eligible:
                    continue
                norm = str(row["alias_norm"])
                if norm in chunk_set:
                    matched.append((norm, str(row["entity_id"])))
            for norm, entity_id in matched:
                for surface in norm_to_surfaces.get(norm, ()):
                    bucket = found[surface]
                    if entity_id not in bucket and len(bucket) < max_entities_per_surface:
                        bucket.append(entity_id)
        return tuple(
            (surface, entity_id)
            for surface in ordered
            for entity_id in found[surface]
        )

    def _query_exact_aliases(
        self, text: str,
    ) -> tuple[list[tuple[str, str, TrustTier, tuple[tuple[int, int], ...], str | None]], dict[str, sqlite3.Row]]:
        supplements: dict[str, sqlite3.Row] = {}
        probe_spans = extract_alias_probes(text)
        probes = list(probe_spans)
        hits: list[tuple[str, str, TrustTier, tuple[tuple[int, int], ...], str | None]] = []
        seen: set[tuple[str, str]] = set()
        for i, chunk in enumerate(_iter_chunks(probes, _SQL_IN_CHUNK)):
            placeholders = ",".join("?" for _ in chunk)
            alias_rows = self._conn.execute(
                f"SELECT entity_id, alias_surface, alias_norm, alias_kind, trust_tier "
                f"FROM kb_aliases WHERE alias_norm IN ({placeholders}) AND lock_eligible = 0 "
                f"ORDER BY {_TRUST_TIER_ORDER_SQL}, LENGTH(alias_surface) DESC, entity_id, alias_surface",
                chunk,
            ).fetchall()
            for row in alias_rows:
                key = (str(row["entity_id"]), str(row["alias_surface"]))
                if key not in seen:
                    seen.add(key)
                    hits.append((
                        key[0], key[1], _as_trust_tier(str(row["trust_tier"])),
                        tuple(sorted(probe_spans.get(str(row["alias_norm"]), ()))),
                        str(row["alias_kind"]),
                    ))

            # Bounded probes miss punctuation, long names and late mentions.
            # Once per query include those exact names via the entity_type index.
            extra = ""
            params = [*chunk, *chunk]
            if i == 0:
                kinds = ",".join("?" for _ in _SUPPLEMENT_TYPES)
                extra = f"OR (entity_type IN ({kinds}) AND (instr(?, zh_norm) OR instr(?, en_norm))) "
                normalized = normalize_text(text)
                params.extend((*_SUPPLEMENT_TYPES, normalized, normalized))
            entity_rows = self._conn.execute(
                f"SELECT entity_id, entity_type, zh, en, zh_norm, en_norm, trust_tier "
                f"FROM kb_entities WHERE zh_norm IN ({placeholders}) OR en_norm IN ({placeholders}) "
                f"{extra}ORDER BY {_TRUST_TIER_ORDER_SQL}, entity_id",
                params,
            ).fetchall()
            chunk_set = set(chunk)
            for row in entity_rows:
                if entity_policy(row["entity_type"]).late_supplement:
                    supplements[row["entity_id"]] = row
                    continue
                zh_norm = str(row["zh_norm"])
                surface, matched_norm = (
                    (str(row["zh"]), zh_norm)
                    if zh_norm in chunk_set
                    else (str(row["en"]), str(row["en_norm"]))
                )
                key = (str(row["entity_id"]), surface)
                if key not in seen:
                    seen.add(key)
                    hits.append((
                        key[0], surface, _as_trust_tier(str(row["trust_tier"])),
                        tuple(sorted(probe_spans.get(matched_norm, ()))), None,
                    ))
        return hits, supplements

    def _query_short_ngrams(
        self, text: str
    ) -> list[tuple[str, str, tuple[tuple[int, int], ...]]]:
        bigrams, unigrams = extract_short_ngram_probes(text)
        hits: list[tuple[str, str, tuple[tuple[int, int], ...]]] = []
        seen: set[tuple[str, str]] = set()
        for ngram_len, bucket in ((2, bigrams), (1, unigrams)):
            for chunk in _iter_chunks(list(bucket), _SQL_IN_CHUNK):
                placeholders = ",".join("?" for _ in chunk)
                rows = self._conn.execute(
                    f"SELECT ngram, entity_id, surface FROM kb_short_ngrams "
                    f"WHERE ngram_len = ? AND ngram IN ({placeholders}) ORDER BY entity_id, surface",
                    [ngram_len, *chunk],
                ).fetchall()
                for row in rows:
                    key = (str(row["entity_id"]), str(row["surface"]))
                    if key not in seen:
                        seen.add(key)
                        hits.append((key[0], key[1], tuple(sorted(bucket.get(str(row["ngram"]), ())))))
        return hits

    def _execute_fts_tier_batch(
        self,
        probe_queries: Sequence[tuple[int, str]],
        *,
        per_probe_limit: int,
        categories: frozenset[str] | None = None,
    ) -> dict[int, tuple[tuple[float, str, int], ...]]:
        """Run bounded FTS5 ``(bm25, entity_id, rowid)`` queries per probe.

        Each probe keeps only the best-ranked row per entity and at most
        ``per_probe_limit`` entities, with ``categories`` filtered in SQL before
        truncation. Uses one simple prepared statement so empty probes
        avoid window-function setup and ``UNION ALL`` recompilation, and reuses
        a request-scoped cache across probes and batch units.
        """
        if not probe_queries or per_probe_limit <= 0:
            return {}
        threshold = sorted(categories) if categories else []
        if threshold:
            placeholders = ", ".join("?" for _ in threshold)
            sql = (
                "SELECT kb_fts_trigram.rowid, kb_fts_trigram.entity_id, "
                "bm25(kb_fts_trigram) "
                "FROM kb_fts_trigram JOIN kb_entities "
                "ON kb_entities.entity_id = kb_fts_trigram.entity_id "
                "WHERE kb_fts_trigram MATCH ? "
                f"AND kb_entities.entity_type IN ({placeholders})"
            )
        else:
            sql = (
                "SELECT rowid, entity_id, bm25(kb_fts_trigram) "
                "FROM kb_fts_trigram WHERE kb_fts_trigram MATCH ?"
            )
        fts_cache = self._fts_session_cache()
        cache = fts_cache if fts_cache is not None else {}
        by_probe: dict[int, tuple[tuple[float, str, int], ...]] = {}
        with closing(self._conn.cursor()) as cursor:
            cursor.row_factory = None
            for probe_idx, fts_query in probe_queries:
                ckey = (fts_query, per_probe_limit, categories)
                cached = cache.get(ckey)
                if cached is not None:
                    if cached:
                        by_probe[probe_idx] = cached
                    continue
                best_by_entity: dict[str, tuple[float, int]] = {}
                try:
                    for rowid, entity_id, rank_score in cursor.execute(sql, [fts_query, *threshold]):
                        score = float(rank_score)
                        rid = int(rowid)
                        prev = best_by_entity.get(entity_id)
                        if prev is None or score < prev[0] or (score == prev[0] and rid < prev[1]):
                            best_by_entity[entity_id] = (score, rid)
                except sqlite3.OperationalError as exc:
                    # Even a quoted probe can be truncated at an embedded NUL.
                    # Other failures must reach the runtime's cache guard.
                    message = str(exc)
                    if message != "unterminated string" and not message.startswith("fts5: syntax error"):
                        raise
                    cache[ckey] = ()
                    continue
                if not best_by_entity:
                    cache[ckey] = ()
                    continue
                items = ((sc, eid, rid) for eid, (sc, rid) in best_by_entity.items())
                top = tuple(
                    heapq.nsmallest(per_probe_limit, items, key=lambda item: (item[0], item[1]))
                    if len(best_by_entity) > per_probe_limit
                    else sorted(items, key=lambda item: (item[0], item[1]))
                )
                cache[ckey] = top
                by_probe[probe_idx] = top
        return by_probe

    def _load_fts_content_rows(
        self, rowids: Collection[int], *, include_gloss: bool
    ) -> dict[int, tuple[str, str, str, str]]:
        if not rowids:
            return {}
        columns = "rowid, surface, zh, en, context_gloss" if include_gloss else "rowid, surface, zh, en"
        loaded: dict[int, tuple[str, str, str, str]] = {}
        for chunk in _iter_chunks(sorted(set(rowids)), _SQL_IN_CHUNK):
            placeholders = ",".join("?" for _ in chunk)
            rows = self._conn.execute(
                f"SELECT {columns} FROM kb_fts_trigram WHERE rowid IN ({placeholders})", chunk
            ).fetchall()
            for row in rows:
                loaded[int(row[0])] = (
                    str(row[1]), str(row[2]), str(row[3]),
                    str(row[4]) if include_gloss else "",
                )
        return loaded

    def _highlight_column_fallback(self, rowid: int, col_idx: int, fts_query: str) -> str:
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
            return classify_latin_probe_column_match(
                col_text, self._highlight_column_fallback(rowid, col_idx, fts_query), probe_raw
            )
        return classify_latin_probe_spans(col_text, spans, probe_raw)

    @staticmethod
    def _filter_fts_tier_matches(
        tier_matches: Mapping[int, Sequence[tuple[float, str, int]]],
        allowed_eids: set[str],
    ) -> tuple[list[tuple[int, list[tuple[float, str, int]]]], set[int]]:
        filtered: list[tuple[int, list[tuple[float, str, int]]]] = []
        rowids: set[int] = set()
        for probe_idx, rows in tier_matches.items():
            matched = [item for item in rows if item[1] in allowed_eids]
            if matched:
                filtered.append((probe_idx, matched))
                rowids.update(rid for _sc, _eid, rid in matched)
        return filtered, rowids

    def _load_name_prefilter(self) -> tuple[tuple[str, ...], frozenset[str]]:
        """Build sorted Latin word-start suffixes and CJK name trigrams in one pass."""
        seen: set[str] = set()
        starts: set[str] = set()
        trigrams: set[str] = set()
        with closing(self._conn.cursor()) as cursor:
            cursor.row_factory = None
            for row in cursor.execute("SELECT surface, zh, en FROM kb_fts_trigram"):
                for value in row:
                    if not value:
                        continue
                    name = str(value)
                    if name in seen:
                        continue
                    seen.add(name)
                    for match in _ASCII_ALNUM_RUN_RE.finditer(name):
                        pos = match.start()
                        if pos == 0 or not is_latin_word_char(name[pos - 1]):
                            starts.add(name[pos:].casefold())
                    for run in _CJK_TRIGRAM_RUN_RE.findall(name):
                        for i in range(len(run) - 2):
                            trigrams.add(run[i : i + 3])
        return tuple(sorted(starts)), frozenset(trigrams)

    def _names_can_match(self, probe: str) -> bool:
        """False only when Tier-0 FTS5 on ``{surface, zh, en}`` cannot yield a kept hit.

        Latin probes are later dropped by ``classify_latin_probe_spans`` unless
        they start at a word boundary, so an ASCII probe starting with an
        alphanumeric needs no FTS5 query when no word-start suffix begins with
        it. Pure CJK probes need every 3-gram present in ``kb_fts_trigram``.
        All other probes fall through to SQLite.
        """
        starts = self._name_starts
        trigrams = self._name_trigrams
        if starts is None or trigrams is None:
            return True
        if _CJK_TRIGRAM_RUN_RE.fullmatch(probe):
            return all(probe[i : i + 3] in trigrams for i in range(len(probe) - 2))
        if not probe or not (probe.isascii() and probe[0].isalnum()):
            return True
        folded = probe.casefold()
        idx = bisect_left(starts, folded)
        return idx < len(starts) and starts[idx].startswith(folded)

    def _query_fts_batched(
        self,
        text: str,
        extracted: list[tuple[str, tuple[tuple[int, int], ...]]],
        *,
        per_probe_limit: int,
        existing_tier0_entities: set[str],
        categories: frozenset[str] | None = None,
        include_gloss: bool = True,
    ) -> tuple[
        set[str],
        list[tuple[str, str, int, tuple[tuple[int, int], ...], float, tuple[str, ...]]],
    ]:
        """Batched, bounded per-probe FTS5 discovery and per-entity evidence."""
        if not extracted:
            return set(), []

        tier0_queries = [
            (idx, f"{{surface zh en}} : {quote_fts5_phrase(p.lower() if p.isascii() else p)}")
            for idx, (p, _) in enumerate(extracted)
            if self._names_can_match(p)
        ]
        tier0_matches = self._execute_fts_tier_batch(
            tier0_queries, per_probe_limit=per_probe_limit, categories=categories
        )
        tier0_by_probe = dict(tier0_queries)
        tier1_queries = (
            [
                (idx, f"context_gloss : {quote_fts5_phrase(p.lower() if p.isascii() else p)}")
                for idx, (p, _) in enumerate(extracted)
            ]
            if include_gloss
            else []
        )
        tier1_matches = (
            self._execute_fts_tier_batch(
                tier1_queries, per_probe_limit=per_probe_limit, categories=categories
            )
            if include_gloss
            else {}
        )

        # Phase 1 (bounded in SQL): each probe already contributed at most
        # per_probe_limit rows, filtered by entity type before truncation.
        discovered: set[str] = set()
        for tier_matches in (tier0_matches, tier1_matches):
            for rows in tier_matches.values():
                discovered.update(eid for _sc, eid, _rid in rows)

        candidate_entity_ids = existing_tier0_entities | discovered
        if not candidate_entity_ids:
            return discovered, []

        cjk_query = has_cjk(text)
        scored: dict[tuple[str, str, int], float] = {}
        hit_spans: dict[tuple[str, str, int], set[tuple[int, int]]] = {}
        hit_probes: dict[tuple[str, str, int], set[str]] = {}
        pending_prefix: dict[tuple[str, str, int], _PendingPrefixHit] = {}
        prefix_only_ok = is_short_typed_query(text)

        def record_hit(
            key: tuple[str, str, int],
            rank_score: float,
            spans: Collection[tuple[int, int]],
            probes: Collection[str],
        ) -> None:
            prev = scored.get(key)
            if prev is None or rank_score < prev:
                scored[key] = rank_score
            hit_spans.setdefault(key, set()).update(spans)
            hit_probes.setdefault(key, set()).update(probes)

        # Phase 2 Tier 0: filter already-scanned matches to candidate_entity_ids.
        tier0_filtered, tier0_rowids = self._filter_fts_tier_matches(tier0_matches, candidate_entity_ids)
        tier0_content = self._load_fts_content_rows(tier0_rowids, include_gloss=False)

        for probe_idx, matched in tier0_filtered:
            probe_raw, probe_spans = extracted[probe_idx]
            is_latin_probe = not has_cjk(probe_raw)
            fts_direct_query = tier0_by_probe[probe_idx]
            for rank_score, entity_id, rowid in matched:
                if (content := tier0_content.get(rowid)) is None:
                    continue
                surface, zh, en, _gloss = content
                matched_surface: str | None = None
                match_kind: Literal["full", "prefix"] = "full"
                if is_latin_probe:
                    for col_idx, col_text in ((1, surface), (2, zh), (3, en)):
                        col_kind = self._classify_fts_latin_column(
                            rowid, col_idx, col_text, fts_direct_query, probe_raw
                        )
                        if col_kind != "none":
                            matched_surface, match_kind = col_text, col_kind
                            break
                    if matched_surface is None:
                        continue
                else:
                    for col_idx, col_text in ((1, surface), (2, zh), (3, en)):
                        spans = find_case_insensitive_spans(col_text, probe_raw)
                        hit_col = (
                            len(self._highlight_column_fallback(rowid, col_idx, fts_direct_query)) > len(col_text)
                            if spans is None
                            else bool(spans)
                        )
                        if hit_col:
                            matched_surface = col_text
                            break
                    if matched_surface is None:
                        matched_surface = surface

                key = (entity_id, matched_surface, 0)
                if match_kind == "prefix" and not prefix_only_ok:
                    pending = pending_prefix.setdefault(key, _PendingPrefixHit(rank_score, set(), set()))
                    if rank_score < pending.rank_score:
                        pending.rank_score = rank_score
                    pending.spans.update(probe_spans)
                    pending.probes.add(probe_raw)
                else:
                    record_hit(key, rank_score, probe_spans, (probe_raw,))

        # Resolve deferred prefix-only hits when confirmed by another probe.
        for pending_key, pending in pending_prefix.items():
            if len(pending.probes | hit_probes.get(pending_key, set())) > 1:
                record_hit(pending_key, pending.rank_score, pending.spans, pending.probes)

        tier0_entities = existing_tier0_entities | {eid for eid, _, _ in scored}
        gloss_only_candidates = candidate_entity_ids - tier0_entities

        # Phase 2 Tier 1: context_gloss matches ONLY for entities with zero Tier 0 evidence.
        if gloss_only_candidates and tier1_matches:
            tier1_filtered, tier1_rowids = self._filter_fts_tier_matches(tier1_matches, gloss_only_candidates)
            tier1_content = self._load_fts_content_rows(tier1_rowids, include_gloss=True)
            for probe_idx, matched in tier1_filtered:
                probe_raw, probe_spans = extracted[probe_idx]
                is_latin_probe = not has_cjk(probe_raw)
                fts_gloss_query = tier1_queries[probe_idx][1]
                for rank_score, entity_id, rowid in matched:
                    if (content := tier1_content.get(rowid)) is None:
                        continue
                    surface, zh, en, context_gloss = content
                    if is_latin_probe and (
                        self._classify_fts_latin_column(rowid, 4, context_gloss, fts_gloss_query, probe_raw)
                        == "none"
                    ):
                        continue
                    matched_surface = (
                        zh if is_single_cjk_char(zh) else (zh if (cjk_query and zh) else (en or surface))
                    )
                    record_hit((entity_id, matched_surface, 1), rank_score, probe_spans, (probe_raw,))

        ordered = sorted(scored.items(), key=lambda item: (item[0][2], item[1], item[0][0], item[0][1]))
        hits = [
            (
                eid, surface, tier_rank,
                tuple(sorted(hit_spans.get((eid, surface, tier_rank), ()))),
                best_bm25,
                tuple(sorted(hit_probes.get((eid, surface, tier_rank), ()))),
            )
            for (eid, surface, tier_rank), best_bm25 in ordered
        ]
        return discovered, hits

    def _load_entities(self, entity_ids: Collection[str]) -> dict[str, sqlite3.Row]:
        if not entity_ids:
            return {}
        entities: dict[str, sqlite3.Row] = {}
        for chunk in _iter_chunks(sorted(set(entity_ids)), _SQL_IN_CHUNK):
            placeholders = ",".join("?" for _ in chunk)
            rows = self._conn.execute(
                "SELECT entity_id, entity_type, source_file, source_id, zh, en, trust_tier, context_gloss "
                f"FROM kb_entities WHERE entity_id IN ({placeholders})",
                chunk,
            ).fetchall()
            for row in rows:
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
        """Batch-load bounded bilingual context snippets per entity in deterministic order.

        Uses one index-bounded ``UNION ALL`` query per chunk so each entity
        seeks ``(entity_id, context_kind, text_key)`` and stops after
        ``per_entity_limit`` rows without scanning large per-entity partitions.
        """
        if not entity_ids or per_entity_limit <= 0:
            return {}
        ordered = sorted(set(entity_ids))
        grouped: dict[str, list[KnowledgeContextSnippet]] = {}
        branch_sql = (
            "SELECT entity_id, context_kind, source_file, text_key, zh_text, en_text "
            "FROM ("
            "SELECT entity_id, context_kind, source_file, text_key, zh_text, en_text "
            "FROM kb_contexts "
            "WHERE entity_id = ? "
            "ORDER BY context_kind ASC, text_key ASC "
            "LIMIT ?"
            ")"
        )
        for start in range(0, len(ordered), _EVIDENCE_UNION_CHUNK):
            chunk = ordered[start : start + _EVIDENCE_UNION_CHUNK]
            sql = " UNION ALL ".join(branch_sql for _ in chunk)
            params: list[object] = []
            for eid in chunk:
                params.append(eid)
                params.append(per_entity_limit)
            rows = self._conn.execute(sql, params).fetchall()
            for row in rows:
                eid = str(row["entity_id"])
                zh_text, zh_trunc = _truncate_scalars(str(row["zh_text"]), max_zh_scalars)
                en_text, en_trunc = _truncate_scalars(str(row["en_text"]), max_en_scalars)
                grouped.setdefault(eid, []).append(
                    KnowledgeContextSnippet(
                        context_kind=str(row["context_kind"]),
                        source_file=str(row["source_file"]),
                        text_key=str(row["text_key"]),
                        zh_text=zh_text,
                        en_text=en_text,
                        truncated=zh_trunc or en_trunc,
                    )
                )
        return {eid: tuple(items) for eid, items in grouped.items()}

    def load_relations_batch(
        self,
        entity_ids: Collection[str],
        *,
        per_entity_limit: int = DEFAULT_MAX_RELATIONS_PER_HIT,
    ) -> dict[str, tuple[KnowledgeRelationEvidence, ...]]:
        """Batch-load bounded 1-hop incoming/outgoing relations per entity in fixed order.

        Uses one index-bounded ``UNION ALL`` query per chunk so outgoing edges
        seek the unique ``(src_entity_id, relation_type, dst_entity_id, evidence_key)``
        index and incoming edges seek ``idx_kb_relations_dst(dst_entity_id, id)``,
        stopping after ``per_entity_limit`` rows per direction with no full
        partition scan.
        """
        if not entity_ids or per_entity_limit <= 0:
            return {}
        ordered = sorted(set(entity_ids))
        grouped: dict[str, list[KnowledgeRelationEvidence]] = {}
        out_branch = (
            "SELECT src_entity_id AS anchor_entity_id, relation_type, "
            "'outgoing' AS direction, 0 AS direction_rank, "
            "dst_entity_id AS related_entity_id, source_file, evidence_key, "
            "id AS tie_id "
            "FROM ("
            "SELECT src_entity_id, relation_type, dst_entity_id, "
            "source_file, evidence_key, id "
            "FROM kb_relations "
            "WHERE src_entity_id = ? "
            "ORDER BY relation_type ASC, dst_entity_id ASC, evidence_key ASC "
            "LIMIT ?"
            ")"
        )
        in_branch = (
            "SELECT dst_entity_id AS anchor_entity_id, relation_type, "
            "'incoming' AS direction, 1 AS direction_rank, "
            "src_entity_id AS related_entity_id, source_file, evidence_key, "
            "id AS tie_id "
            "FROM ("
            "SELECT src_entity_id, relation_type, dst_entity_id, "
            "source_file, evidence_key, id "
            "FROM kb_relations "
            "WHERE dst_entity_id = ? "
            "ORDER BY id ASC "
            "LIMIT ?"
            ")"
        )
        for start in range(0, len(ordered), _EVIDENCE_UNION_CHUNK):
            chunk = ordered[start : start + _EVIDENCE_UNION_CHUNK]
            branches: list[str] = []
            params: list[object] = []
            for eid in chunk:
                branches.append(out_branch)
                params.extend((eid, per_entity_limit))
                branches.append(in_branch)
                params.extend((eid, per_entity_limit))
            sql = (
                "WITH bounded_relations AS ("
                + " UNION ALL ".join(branches)
                + ") "
                "SELECT "
                "r.anchor_entity_id, r.relation_type, r.direction, "
                "r.related_entity_id, e.zh AS related_zh, e.en AS related_en, "
                "r.source_file, r.evidence_key "
                "FROM bounded_relations AS r "
                "JOIN kb_entities AS e ON e.entity_id = r.related_entity_id "
                "ORDER BY r.anchor_entity_id ASC, r.direction_rank ASC, "
                "CASE WHEN r.direction_rank = 0 THEN r.relation_type ELSE '' END ASC, "
                "CASE WHEN r.direction_rank = 0 THEN r.related_entity_id ELSE '' END ASC, "
                "CASE WHEN r.direction_rank = 0 THEN r.evidence_key ELSE '' END ASC, "
                "r.tie_id ASC"
            )
            rows = self._conn.execute(sql, params).fetchall()
            for row in rows:
                eid = str(row["anchor_entity_id"])
                bucket = grouped.setdefault(eid, [])
                if len(bucket) >= per_entity_limit:
                    continue
                direction: KnowledgeRelationDirection = (
                    "outgoing" if str(row["direction"]) == "outgoing" else "incoming"
                )
                bucket.append(
                    KnowledgeRelationEvidence(
                        relation_type=str(row["relation_type"]),
                        direction=direction,
                        related_entity_id=str(row["related_entity_id"]),
                        related_zh=str(row["related_zh"]),
                        related_en=str(row["related_en"]),
                        source_file=str(row["source_file"]),
                        evidence_key=str(row["evidence_key"]),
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
        prose_translation: bool = False,
        prompt_injection: bool = False,
        source_to_chinese: bool | None = None,
    ) -> _RetrievalDetails:
        empty_details = _RetrievalDetails(
            selected=(), graph_outcome=_empty_graph_outcome(),
            entities={}, best_tier_by_entity={}, channel_contributions={}, pre_boost_scores={},
        )
        category_filter = frozenset(categories) if categories is not None else None
        if not text or not text.strip() or (category_filter is not None and not category_filter):
            return empty_details

        # Phase 1 + 2: one pass of bounded per-probe SQLite FTS5 discovery plus
        # the evidence of every entity those probes kept.
        alias_hits, supplements = self._query_exact_aliases(text)
        short_hits = self._query_short_ngrams(text)
        fts_probes = extract_fts_probes(text)
        fts_probe_spans_map = dict(fts_probes)
        per_probe_limit = max(max(max_candidates, 8) * 4, 32)
        existing_tier0_entities = {eid for eid, *_ in alias_hits} | {eid for eid, *_ in short_hits}
        _, fts_hits = self._query_fts_batched(
            text, fts_probes, per_probe_limit=per_probe_limit,
            existing_tier0_entities=existing_tier0_entities, categories=category_filter,
            include_gloss=not prose_translation,
        )

        raw_hits: list[_RawChannelHit] = [
            *(
                _RawChannelHit(eid, surf, "lexical_alias", rank, 0, spans, tier, None, (surf,), akind)
                for rank, (eid, surf, tier, spans, akind) in enumerate(alias_hits, start=1)
            ),
            *(
                _RawChannelHit(eid, surf, "short_ngram", rank, 0, spans, None, None, (surf,))
                for rank, (eid, surf, spans) in enumerate(short_hits, start=1)
            ),
            *(
                _RawChannelHit(eid, surf, "fts5_trigram", rank, tier, spans, None, bm25, probes)
                for rank, (eid, surf, tier, spans, bm25, probes) in enumerate(fts_hits, start=1)
            ),
        ]

        # Stage 2: Entity-level evidence-tier truncation BEFORE any span/score merge.
        best_tier_by_entity: dict[str, int] = {}
        for hit in raw_hits:
            prev_tier = best_tier_by_entity.get(hit.entity_id)
            if prev_tier is None or hit.evidence_tier < prev_tier:
                best_tier_by_entity[hit.entity_id] = hit.evidence_tier

        # Stage 3: Merge RRF scores, spans, and structured evidence within same-tier hits.
        accums: dict[tuple[str, str], _KeyAccum] = {}
        channel_contributions: dict[tuple[str, str], dict[RetrievalChannel, float]] = {}
        for hit in raw_hits:
            if hit.evidence_tier != best_tier_by_entity[hit.entity_id]:
                continue
            key = (hit.entity_id, hit.surface)
            acc = accums.get(key)
            if acc is None:
                acc = _KeyAccum()
                accums[key] = acc
            contribution = _CHANNEL_WEIGHTS[hit.channel] / (RRF_K + hit.rank)
            acc.score += contribution
            if contribution > acc.best_contrib:
                acc.best_contrib = contribution
                acc.primary_channel = hit.channel
            ch_map = channel_contributions.setdefault(key, {})
            ch_map[hit.channel] = ch_map.get(hit.channel, 0.0) + contribution
            if hit.trust_tier is not None and acc.trust_tier is None:
                acc.trust_tier = hit.trust_tier
            if hit.spans:
                if acc.spans is None:
                    acc.spans = set(hit.spans)
                else:
                    acc.spans.update(hit.spans)
            if hit.raw_bm25 is not None and (acc.best_bm25 is None or hit.raw_bm25 < acc.best_bm25):
                acc.best_bm25 = hit.raw_bm25
            if hit.matched_probes:
                if acc.probes is None:
                    acc.probes = set(hit.matched_probes)
                else:
                    acc.probes.update(hit.matched_probes)
                if hit.channel == "fts5_trigram":
                    if acc.fts_probes is None:
                        acc.fts_probes = set(hit.matched_probes)
                    else:
                        acc.fts_probes.update(hit.matched_probes)
            if hit.channel == "lexical_alias":
                if hit.alias_kind is None or hit.alias_kind == "canonical":
                    acc.has_exact_entity = True
                else:
                    acc.has_exact_alias = True
                if hit.alias_kind is not None:
                    if acc.alias_kinds is None:
                        acc.alias_kinds = {hit.alias_kind}
                    else:
                        acc.alias_kinds.add(hit.alias_kind)
            elif hit.channel == "short_ngram":
                acc.has_short_ngram = True

        # Stage 3b: safe negative-shield adjustment from the mined surface priors.
        # A CV name is dropped (hard), an ordinary non-core word with a low prior
        # and few links is down-weighted (soft), and core official entities or
        # well-linked surfaces are never shielded. A v5 artifact has no priors.
        if self._has_structured_tables and accums:
            prior_rows = self._load_surface_priors({surface for _eid, surface in accums})
            if prior_rows:
                shielded_accums: dict[tuple[str, str], _KeyAccum] = {}
                for key, acc in accums.items():
                    shield = decide_surface_shield(
                        prior_rows.get(key[1].casefold(), ())
                    )
                    if shield == "hard":
                        continue
                    if shield == "soft":
                        acc.score *= KB_SOFT_SHIELD_FACTOR
                    shielded_accums[key] = acc
                accums = shielded_accums

        # Stage 4: Build structured candidates with context disambiguation, 1-hop graph boost, and admission gate.
        entities = self._load_entities({eid for eid, _ in accums})
        cues = _extract_disambiguation_cues(text)
        candidates: list[DomainKnowledgeCandidate] = []
        pre_boost_scores: dict[tuple[str, str], float] = {}
        for key, acc in accums.items():
            entity_id, surface = key
            if (row := entities.get(entity_id)) is None:
                continue
            if prose_translation and not entity_policy(row["entity_type"], row["trust_tier"]).profile_eligible:
                continue
            entity_tier_raw = str(row["trust_tier"])
            tier_raw = acc.trust_tier if acc.trust_tier is not None else entity_tier_raw
            if tier_raw not in TRUST_TIERS:
                continue
            zh_text, en_text = str(row["zh"]), str(row["en"])
            entity_type, context_gloss = str(row["entity_type"]), str(row["context_gloss"])
            key_probes = acc.probes or set()
            fts_or_all = acc.fts_probes or key_probes

            if best_tier_by_entity.get(entity_id, 0) >= 1:
                ev_tier: EvidenceTier = "gloss"
                matched_char_len, matched_probe_count = compute_gloss_evidence_stats(
                    text, fts_probe_spans_map, fts_or_all
                )
                surface_coverage = 0.0
            elif acc.has_exact_entity or acc.has_exact_alias or acc.has_short_ngram:
                surf_norm = normalize_text(surface)
                if acc.has_exact_entity:
                    ev_tier = "exact_surface"
                elif acc.has_exact_alias:
                    ev_tier = "exact_alias"
                else:
                    ev_tier = (
                        "exact_surface"
                        if surf_norm in {normalize_text(zh_text), normalize_text(en_text)}
                        else "exact_alias"
                    )
                matched_char_len = len(surf_norm)
                surface_coverage = 1.0
                matched_probe_count = max(1, len({p.strip().casefold() for p in key_probes if p.strip()}))
            else:
                ev_tier = "partial_surface"
                matched_char_len, surface_coverage = compute_partial_surface_coverage(surface, fts_or_all)
                matched_probe_count = len({p.strip().casefold() for p in fts_or_all if p.strip()})

            # Prompt assembly only consumes exact evidence. Discard partials
            # before the reader spends its candidate and scalar budgets.
            gated = entity_policy(entity_type).context_gate == "combat"
            if (prompt_injection or gated) and ev_tier not in ("exact_surface", "exact_alias"):
                continue
            requires_ctx = gated or is_homograph_risk_surface(surface) or any(
                ak.endswith("_ctx") for ak in (acc.alias_kinds or ())
            )
            disambiguated_score = acc.score + self._disambiguation_bonus(
                entity_id=entity_id, entity_type=entity_type,
                zh=zh_text, en=en_text,
                entity_trust_tier=entity_tier_raw, match_trust_tier=tier_raw,
                context_gloss=context_gloss, cues=cues,
            )
            pre_boost_scores[key] = disambiguated_score
            candidates.append(
                DomainKnowledgeCandidate(
                    entity_id=entity_id, source_surface=surface, zh=zh_text, en=en_text,
                    entity_type=entity_type, trust_tier=_as_trust_tier(tier_raw),
                    retrieval_channel=acc.primary_channel, score=disambiguated_score,
                    context_gloss=context_gloss, lock_eligible=False,
                    matched_source_spans=tuple(sorted(acc.spans)) if acc.spans else (),
                    evidence_tier=ev_tier, raw_bm25=acc.best_bm25,
                    surface_coverage=surface_coverage, matched_char_len=matched_char_len,
                    matched_probe_count=matched_probe_count, graph_anchor_count=0,
                    requires_domain_context=requires_ctx,
                )
            )

        if any(c.policy.context_gate == "combat" for c in candidates):
            if not has_combat_context(text, candidates, (*locked_surfaces, *reference_surfaces)):
                candidates = [
                    c for c in candidates if c.policy.context_gate != "combat"
                ]
        ranked_candidates: tuple[DomainKnowledgeCandidate, ...] = tuple(candidates)
        graph_outcome = _empty_graph_outcome(ranked_candidates)
        if use_graph and candidates:
            query_has_ctx = has_query_domain_context(
                text, candidates, locked_surfaces=locked_surfaces, reference_surfaces=reference_surfaces
            )
            valid_external_anchors = tuple(
                s for s in anchor_surfaces if s and not is_homograph_risk_surface(s)
            )
            if query_has_ctx or valid_external_anchors:
                combined_anchor_surfaces = (
                    *(s for s in (*locked_surfaces, *reference_surfaces) if s and not is_homograph_risk_surface(s)),
                    *valid_external_anchors,
                )
                graph_outcome = self.entity_graph.boost_candidates(
                    text, candidates, anchor_surfaces=combined_anchor_surfaces
                )
                enriched = [
                    replace(
                        cand,
                        graph_anchor_count=len({
                            node.entity_id
                            for node, _ in self.entity_graph.connecting_anchors(
                                cand.entity_id, graph_outcome.anchor_entity_ids
                            )
                        }),
                    )
                    if cand.entity_id in graph_outcome.boosted_entity_ids
                    else cand
                    for cand in graph_outcome.candidates
                ]
                neighbor_cands = self.entity_graph.generate_neighbor_candidates(
                    text, enriched, has_domain_context=query_has_ctx,
                    locked_surfaces=locked_surfaces, reference_surfaces=reference_surfaces,
                    weapon_subtypes=cues.weapon_subtypes,
                )
                if neighbor_cands:
                    if (missing_nb_ids := [nc.entity_id for nc in neighbor_cands if nc.entity_id not in entities]):
                        entities.update(self._load_entities(missing_nb_ids))
                    neighbor_ids = {nc.entity_id for nc in neighbor_cands}
                    filtered_enriched = [
                        cand
                        for cand in enriched
                        if not (
                            cand.entity_id in neighbor_ids
                            and (
                                cand.evidence_tier == "gloss"
                                or is_weak_prose_latin_partial(text, cand)
                            )
                        )
                    ]
                    for nc in neighbor_cands:
                        nb_key = (nc.entity_id, nc.source_surface)
                        channel_contributions.setdefault(nb_key, {})["graph_neighbor"] = nc.score
                        pre_boost_scores.setdefault(nb_key, 0.0)
                    ranked_candidates = (*filtered_enriched, *neighbor_cands)
                    graph_outcome = GraphBoostOutcome(
                        candidates=ranked_candidates,
                        anchor_entity_ids=graph_outcome.anchor_entity_ids,
                        boosted_entity_ids=graph_outcome.boosted_entity_ids | neighbor_ids,
                        triggered_count=graph_outcome.triggered_count + len(neighbor_cands),
                    )
                else:
                    ranked_candidates = tuple(enriched)

        # Supplements never affect reciprocal ranks or graph anchors.
        if supplements:
            late = exact_supplements(
                text,
                ((r["entity_id"], r["entity_type"], r["zh"], r["en"], _as_trust_tier(r["trust_tier"]))
                 for r in supplements.values()),
                (*locked_surfaces, *reference_surfaces), source_to_chinese,
            )
            entities.update(self._load_entities({c.entity_id for c in late}))
            ranked_candidates = (*ranked_candidates, *late)
        admission = evaluate_knowledge_admission(
            text, ranked_candidates,
            locked_surfaces=locked_surfaces, reference_surfaces=reference_surfaces,
            categories=category_filter, max_candidates=max_candidates,
            max_scalars=max_scalars, prose_translation=prose_translation,
        )
        return _RetrievalDetails(
            selected=admission.candidates, graph_outcome=graph_outcome,
            entities=entities, best_tier_by_entity=best_tier_by_entity,
            channel_contributions=channel_contributions, pre_boost_scores=pre_boost_scores,
            abstained=admission.abstained, decision_reason=admission.decision_reason,
        )

    def query_with_diagnostics(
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
        prose_translation: bool = False,
        prompt_injection: bool = False,
        source_to_chinese: bool | None = None,
    ) -> tuple[tuple[DomainKnowledgeCandidate, ...], GraphBoostOutcome]:
        """Run hybrid Lexical RAG retrieval with optional 1-hop graph boost and diagnostics.

        Every returned item is an immutable ``DomainKnowledgeCandidate`` with
        ``lock_eligible=False`` and has passed the ``evaluate_knowledge_admission``
        isolation, evidence-tier, and budget gate.
        """
        details = self._retrieve_candidates(
            text,
            locked_surfaces=locked_surfaces,
            reference_surfaces=reference_surfaces,
            anchor_surfaces=anchor_surfaces,
            categories=categories,
            use_graph=use_graph,
            max_candidates=max_candidates,
            max_scalars=max_scalars,
            prose_translation=prose_translation,
            prompt_injection=prompt_injection,
            source_to_chinese=source_to_chinese,
        )
        return details.selected, details.graph_outcome

    @overload
    def query_with_evidence(
        self,
        raw_query: str,
        *,
        categories: Collection[str] | None = None,
        use_graph: bool = True,
        max_candidates: int = DEFAULT_MAX_CANDIDATES,
        max_scalars: int = DEFAULT_MAX_SCALARS,
        max_contexts_per_hit: int = DEFAULT_MAX_CONTEXTS_PER_HIT,
        max_context_zh_scalars: int = DEFAULT_MAX_CONTEXT_ZH_SCALARS,
        max_context_en_scalars: int = DEFAULT_MAX_CONTEXT_EN_SCALARS,
        max_relations_per_hit: int = DEFAULT_MAX_RELATIONS_PER_HIT,
        include_decision: Literal[False] = False,
    ) -> tuple[KnowledgeQueryHit, ...]: ...

    @overload
    def query_with_evidence(
        self,
        raw_query: str,
        *,
        categories: Collection[str] | None = None,
        use_graph: bool = True,
        max_candidates: int = DEFAULT_MAX_CANDIDATES,
        max_scalars: int = DEFAULT_MAX_SCALARS,
        max_contexts_per_hit: int = DEFAULT_MAX_CONTEXTS_PER_HIT,
        max_context_zh_scalars: int = DEFAULT_MAX_CONTEXT_ZH_SCALARS,
        max_context_en_scalars: int = DEFAULT_MAX_CONTEXT_EN_SCALARS,
        max_relations_per_hit: int = DEFAULT_MAX_RELATIONS_PER_HIT,
        include_decision: Literal[True],
    ) -> KnowledgeEvidenceOutcome: ...

    def query_with_evidence(
        self,
        raw_query: str,
        *,
        categories: Collection[str] | None = None,
        use_graph: bool = True,
        max_candidates: int = DEFAULT_MAX_CANDIDATES,
        max_scalars: int = DEFAULT_MAX_SCALARS,
        max_contexts_per_hit: int = DEFAULT_MAX_CONTEXTS_PER_HIT,
        max_context_zh_scalars: int = DEFAULT_MAX_CONTEXT_ZH_SCALARS,
        max_context_en_scalars: int = DEFAULT_MAX_CONTEXT_EN_SCALARS,
        max_relations_per_hit: int = DEFAULT_MAX_RELATIONS_PER_HIT,
        include_decision: bool = False,
    ) -> tuple[KnowledgeQueryHit, ...] | KnowledgeEvidenceOutcome:
        """Run read-only query retrieval and attach batched context/relation evidence.

        Ranking and scores match :meth:`query` on ``raw_query.strip()`` bit-for-bit,
        while ``match_reason.matched_spans`` are shifted back to Unicode scalar
        offsets in ``raw_query``. Contexts and relations are loaded in two
        per-entity-bounded batched SQL queries against the same reader connection.
        """
        cleaned = (raw_query or "").strip()
        if not cleaned:
            if include_decision:
                return KnowledgeEvidenceOutcome(
                    hits=(), abstained=True, decision_reason="no_candidates"
                )
            return ()
        leading_offset = len(raw_query) - len(raw_query.lstrip())
        category_filter: frozenset[str] | None = (
            frozenset(categories) if categories is not None else None
        )
        details = self._retrieve_candidates(
            cleaned,
            categories=category_filter,
            use_graph=use_graph,
            max_candidates=max_candidates,
            max_scalars=max_scalars,
        )

        filtered: list[DomainKnowledgeCandidate] = []
        for candidate in details.selected:
            if candidate.lock_eligible is not False:
                continue
            if category_filter is not None and candidate.entity_type not in category_filter:
                continue
            filtered.append(candidate)
            if len(filtered) >= max_candidates:
                break

        if not filtered:
            if include_decision:
                return KnowledgeEvidenceOutcome(
                    hits=(),
                    abstained=True,
                    decision_reason=details.decision_reason,
                )
            return ()

        hit_entity_ids = [item.entity_id for item in filtered]
        contexts_by_entity = self.load_contexts_batch(
            hit_entity_ids,
            per_entity_limit=max_contexts_per_hit,
            max_zh_scalars=max_context_zh_scalars,
            max_en_scalars=max_context_en_scalars,
        )
        relations_by_entity = self.load_relations_batch(
            hit_entity_ids,
            per_entity_limit=max_relations_per_hit,
        )

        hits: list[KnowledgeQueryHit] = []
        for candidate in filtered:
            key = (candidate.entity_id, candidate.source_surface)
            entity_row = details.entities.get(candidate.entity_id)
            source_file = str(entity_row["source_file"]) if entity_row is not None else ""
            source_id = str(entity_row["source_id"]) if entity_row is not None else ""

            contrib_map = details.channel_contributions.get(key, {})
            channels = _ordered_channels(candidate.retrieval_channel, contrib_map)
            evidence_tier = details.best_tier_by_entity.get(candidate.entity_id, 0)
            evidence_kind: KnowledgeEvidenceKind = (
                "surface"
                if candidate.retrieval_channel == "graph_neighbor"
                else ("gloss" if evidence_tier >= 1 else "surface")
            )
            matched_spans = _normalize_shifted_spans(
                candidate.matched_source_spans,
                offset=leading_offset,
                max_len=len(raw_query),
            )

            pre_score = details.pre_boost_scores.get(key, candidate.score)
            if use_graph and (
                candidate.retrieval_channel == "graph_neighbor"
                or (
                    candidate.entity_id in details.graph_outcome.boosted_entity_ids
                    and candidate.score > pre_score
                )
            ):
                links = self.entity_graph.connecting_anchors(
                    candidate.entity_id,
                    details.graph_outcome.anchor_entity_ids,
                )
                direct_anchors = tuple(sorted({node.entity_id for node, _edge in links}))
                graph_boosted = bool(direct_anchors) or (
                    candidate.retrieval_channel == "graph_neighbor"
                )
            else:
                direct_anchors = ()
                graph_boosted = False

            hits.append(
                KnowledgeQueryHit(
                    entity_id=candidate.entity_id,
                    source_surface=candidate.source_surface,
                    zh=candidate.zh,
                    en=candidate.en,
                    entity_type=candidate.entity_type,
                    trust_tier=candidate.trust_tier,
                    retrieval_channel=candidate.retrieval_channel,
                    score=candidate.score,
                    context_gloss=candidate.context_gloss,
                    source_file=source_file,
                    source_id=source_id,
                    match_reason=KnowledgeMatchReason(
                        primary_channel=candidate.retrieval_channel,
                        channels=channels,
                        evidence_kind=evidence_kind,
                        matched_spans=matched_spans,
                        graph_boosted=graph_boosted,
                        anchor_entity_ids=direct_anchors,
                    ),
                    contexts=contexts_by_entity.get(candidate.entity_id, ()),
                    relations=relations_by_entity.get(candidate.entity_id, ()),
                    lock_eligible=False,
                )
            )
        hit_tuple = tuple(hits)
        if include_decision:
            return KnowledgeEvidenceOutcome(
                hits=hit_tuple,
                abstained=False,
                decision_reason="matched",
            )
        return hit_tuple

    def query(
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
        prose_translation: bool = False,
        prompt_injection: bool = False,
        source_to_chinese: bool | None = None,
    ) -> tuple[DomainKnowledgeCandidate, ...]:
        """Run hybrid Lexical RAG retrieval (exact alias + short-ngram + FTS5 trigram) with RRF fusion.

        Every returned item is an immutable ``DomainKnowledgeCandidate`` with
        ``lock_eligible=False`` and has passed the ``evaluate_knowledge_admission``
        isolation and budget gate.
        """
        selected, _graph_outcome = self.query_with_diagnostics(
            text,
            locked_surfaces=locked_surfaces,
            reference_surfaces=reference_surfaces,
            anchor_surfaces=anchor_surfaces,
            categories=categories,
            use_graph=use_graph,
            max_candidates=max_candidates,
            max_scalars=max_scalars,
            prose_translation=prose_translation,
            prompt_injection=prompt_injection,
            source_to_chinese=source_to_chinese,
        )
        return selected
