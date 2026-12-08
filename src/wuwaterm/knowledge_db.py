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
import json
import re
import sqlite3
from collections.abc import Collection, Sequence
from contextlib import closing
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Literal, overload

from .domain_knowledge import (
    DEFAULT_MAX_CANDIDATES,
    DEFAULT_MAX_SCALARS,
    DomainKnowledgeCandidate,
    EvidenceTier,
    KnowledgeDecisionReason,
    RetrievalChannel,
    TRUST_TIERS,
    TrustTier,
    evaluate_knowledge_admission,
    has_query_domain_context,
    is_homograph_risk_surface,
    is_short_typed_query,
    is_single_cjk_char,
)
from .entity_graph import EntityGraph, GraphBoostOutcome
from .normalize import has_cjk, normalize_text


KB_SCHEMA_VERSION = "1"
RRF_K = 60
_FTS_UNION_CHUNK = 64

EXPECTED_KB_LOGICAL_TABLES = frozenset(
    {
        "kb_metadata",
        "kb_entities",
        "kb_aliases",
        "kb_contexts",
        "kb_relations",
        "kb_fts_trigram",
        "kb_short_ngrams",
    }
)
EXPECTED_KB_FTS_SHADOW_TABLES = frozenset(
    {
        "kb_fts_trigram_data",
        "kb_fts_trigram_idx",
        "kb_fts_trigram_content",
        "kb_fts_trigram_docsize",
        "kb_fts_trigram_config",
    }
)
EXPECTED_KB_ALL_TABLES = EXPECTED_KB_LOGICAL_TABLES | EXPECTED_KB_FTS_SHADOW_TABLES

KB_SCHEMA = """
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


class KnowledgeBaseError(RuntimeError):
    """Base error raised when opening or reading ``knowledge.db`` fails."""


class KnowledgeBaseRevisionMismatchError(KnowledgeBaseError):
    """Raised fail-closed when ``kb_metadata.terms_db_revision`` mismatches."""


@dataclass(frozen=True)
class KnowledgeRelation:
    """One 1-hop typed edge from ``kb_relations``."""

    src_entity_id: str
    relation_type: str
    dst_entity_id: str
    source_file: str
    evidence_key: str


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


_CJK_RUN_RE = re.compile(r"[\u3400-\u9fff]+")
_LATIN_TOKEN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9'_-]*")
_WHITESPACE_ONLY_RE = re.compile(r"[ \t\r\n]+")
_FTS_HIGHLIGHT_OPEN = "\x02"
_FTS_HIGHLIGHT_CLOSE = "\x03"

# Lightweight deterministic English function/stopword list (~130 words) used to
# suppress noise FTS5 probes (e.g. "for" -> "Forest", "can" -> "Cantarella",
# "on the" -> "Dreamin' on the Edge") while keeping content terms intact.
_EN_FTS_STOPWORDS: frozenset[str] = frozenset(
    {
        "a",
        "about",
        "above",
        "actually",
        "after",
        "again",
        "all",
        "almost",
        "already",
        "also",
        "although",
        "always",
        "am",
        "an",
        "and",
        "any",
        "are",
        "around",
        "as",
        "ask",
        "at",
        "be",
        "because",
        "been",
        "before",
        "being",
        "below",
        "between",
        "both",
        "but",
        "by",
        "can",
        "cannot",
        "come",
        "could",
        "did",
        "do",
        "does",
        "doing",
        "done",
        "during",
        "each",
        "either",
        "enough",
        "even",
        "ever",
        "every",
        "few",
        "for",
        "from",
        "get",
        "give",
        "go",
        "got",
        "had",
        "has",
        "have",
        "having",
        "he",
        "her",
        "here",
        "him",
        "his",
        "how",
        "however",
        "i",
        "if",
        "in",
        "instead",
        "into",
        "is",
        "it",
        "its",
        "just",
        "keep",
        "know",
        "let",
        "like",
        "made",
        "make",
        "making",
        "many",
        "may",
        "me",
        "might",
        "more",
        "most",
        "much",
        "must",
        "my",
        "need",
        "neither",
        "never",
        "no",
        "not",
        "now",
        "of",
        "off",
        "often",
        "on",
        "one",
        "only",
        "or",
        "other",
        "others",
        "our",
        "out",
        "over",
        "own",
        "put",
        "rather",
        "really",
        "same",
        "say",
        "see",
        "she",
        "should",
        "since",
        "so",
        "some",
        "still",
        "such",
        "take",
        "than",
        "that",
        "the",
        "their",
        "them",
        "then",
        "there",
        "these",
        "they",
        "think",
        "this",
        "those",
        "though",
        "through",
        "to",
        "too",
        "try",
        "under",
        "unless",
        "until",
        "up",
        "upon",
        "us",
        "use",
        "used",
        "using",
        "usually",
        "very",
        "want",
        "was",
        "way",
        "ways",
        "we",
        "were",
        "what",
        "when",
        "where",
        "whether",
        "which",
        "while",
        "who",
        "whose",
        "why",
        "will",
        "with",
        "within",
        "without",
        "working",
        "works",
        "would",
        "yet",
        "you",
        "your",
    }
)

# Pure Chinese function characters and common pure-function 3-grams filtered
# from FTS5 probes so everyday grammatical glue (e.g. "的时候", "是不是")
# never fires spurious gloss matches.
_ZH_FUNCTION_CHARS: frozenset[str] = frozenset(
    "的了着过在是从把被让给对向和与跟或及而但就也都很太更最不没无非别再又还才刚"
    "已经正将要会能可该应须得想之其此这那哪什怎吗呢吧啊呀哦嗯啦嘛个些种件条次位"
    "点下上中里外前后左右来去到出进回起完掉开是有为比像如若虽因所则即既"
)
_ZH_STOP_TRIGRAMS: frozenset[str] = frozenset(
    {
        "的时候",
        "是不是",
        "会不会",
        "有没有",
        "能不能",
        "怎么样",
        "为什么",
        "怎么办",
        "的话就",
        "还可以",
        "比较好",
        "差不多",
        "基本上",
        "一般来说",
        "其实就是",
        "也就是说",
        "多少钱",
        "多少抽",
    }
)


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


def _is_whitespace_gap(text: str, left_end: int, right_start: int) -> bool:
    """True only when ``text[left_end:right_start]`` is non-empty pure whitespace."""
    return (
        left_end < right_start
        and _WHITESPACE_ONLY_RE.fullmatch(text[left_end:right_start]) is not None
    )
_CHANNEL_WEIGHTS: dict[RetrievalChannel, float] = {
    "lexical_alias": 1.35,
    "short_ngram": 1.15,
    "fts5_trigram": 1.0,
    "dense_semantic": 0.95,
    "graph_neighbor": 0.85,
}
_MAX_SHORT_UNIGRAM_PROBES = 4096
_MAX_SHORT_BIGRAM_PROBES = 4096
_MAX_ALIAS_PROBES = 4096
_MAX_FTS_PHRASES = 240
_SQL_IN_CHUNK = 200
_EVIDENCE_UNION_CHUNK = 50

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

_WEAPON_CUE_CJK: tuple[str, ...] = (
    "武器",
    "专武",
    "长刃",
    "迅刀",
    "佩枪",
    "音感仪",
    "臂铠",
    "法器",
    "拳套",
)
_WEAPON_CUE_LATIN_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:weapon|weapons|signature|rectifier|rectifiers|"
    r"broadblade|broadblades|sword|swords|pistol|pistols|gauntlet|gauntlets)(?![A-Za-z0-9])",
    re.IGNORECASE,
)

_RESONATOR_CUE_CJK: tuple[str, ...] = (
    "角色",
    "主C",
    "副C",
    "主c",
    "副c",
    "奶妈",
    "共鸣者",
    "配队",
    "合轴",
    "零加一",
    "满链",
    "共鸣链",
)
_RESONATOR_CUE_LATIN_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:resonator|resonators|dps|sub-dps|healer|support|carry)(?![A-Za-z0-9])",
    re.IGNORECASE,
)

_ECHO_BOSS_CUE_CJK: tuple[str, ...] = (
    "声骸",
    "首位",
    "四费",
    "4费",
    "4C",
    "4c",
    "三费",
    "3费",
    "梦魇",
)
_ECHO_BOSS_CUE_LATIN_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:boss|bosses|echo|echoes|4-cost|overlord|calamity)(?![A-Za-z0-9])",
    re.IGNORECASE,
)

_AREA_COUNTRY_CUE_CJK: tuple[str, ...] = (
    "地图",
    "区域",
    "城",
    "山",
    "岛",
    "港",
    "地区",
    "探索",
    "遗址",
    "金库",
)
_AREA_COUNTRY_CUE_LATIN_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:area|region|city|country|nation|map|mountain|island|"
    r"port|vault|ruins|archipelago)(?![A-Za-z0-9])",
    re.IGNORECASE,
)

_SONATA_GENERAL_CUE_CJK: tuple[str, ...] = ("套装", "声骸套")
_SONATA_GENERAL_CUE_LATIN_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:sonata|set)(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_SONATA_2PC_CUE_CJK: tuple[str, ...] = ("二件套", "两件套", "2件套")
_SONATA_2PC_CUE_LATIN_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:2pc|2-pc|2-piece|2\s+piece)(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_SONATA_5PC_CUE_CJK: tuple[str, ...] = ("五件套", "5件套")
_SONATA_5PC_CUE_LATIN_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:5pc|5-pc|5-piece|5\s+piece)(?![A-Za-z0-9])",
    re.IGNORECASE,
)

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
    resonator: bool
    echo_boss: bool
    area_country: bool
    sonata_general: bool
    sonata_2pc: bool
    sonata_5pc: bool
    elements: frozenset[str]
    element_labels: tuple[tuple[str, str], ...]


def _extract_disambiguation_cues(text: str) -> _QueryDisambiguationCues:
    has_weapon = any(tok in text for tok in _WEAPON_CUE_CJK) or (
        _WEAPON_CUE_LATIN_RE.search(text) is not None
    )
    has_resonator = any(tok in text for tok in _RESONATOR_CUE_CJK) or (
        _RESONATOR_CUE_LATIN_RE.search(text) is not None
    )
    has_echo_boss = any(tok in text for tok in _ECHO_BOSS_CUE_CJK) or (
        _ECHO_BOSS_CUE_LATIN_RE.search(text) is not None
    )
    has_area_country = any(tok in text for tok in _AREA_COUNTRY_CUE_CJK) or (
        _AREA_COUNTRY_CUE_LATIN_RE.search(text) is not None
    )
    has_2pc = any(tok in text for tok in _SONATA_2PC_CUE_CJK) or (
        _SONATA_2PC_CUE_LATIN_RE.search(text) is not None
    )
    has_5pc = any(tok in text for tok in _SONATA_5PC_CUE_CJK) or (
        _SONATA_5PC_CUE_LATIN_RE.search(text) is not None
    )
    has_sonata = (
        has_2pc
        or has_5pc
        or any(tok in text for tok in _SONATA_GENERAL_CUE_CJK)
        or (_SONATA_GENERAL_CUE_LATIN_RE.search(text) is not None)
    )
    matched_elements: set[str] = set()
    matched_labels: list[tuple[str, str]] = []
    for elem_id, zh_cue, en_cue, en_re in _ELEMENT_CUES:
        if zh_cue in text or en_re.search(text) is not None:
            matched_elements.add(elem_id)
            matched_labels.append((zh_cue, en_cue))
    return _QueryDisambiguationCues(
        weapon=has_weapon,
        resonator=has_resonator,
        echo_boss=has_echo_boss,
        area_country=has_area_country,
        sonata_general=has_sonata,
        sonata_2pc=has_2pc,
        sonata_5pc=has_5pc,
        elements=frozenset(matched_elements),
        element_labels=tuple(matched_labels),
    )


def initialize_knowledge_db(conn: sqlite3.Connection) -> None:
    """Create the companion knowledge base schema on ``conn``."""
    conn.executescript(KB_SCHEMA)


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


def _trimmed_span(text: str) -> tuple[str, tuple[int, int]] | None:
    stripped = text.strip()
    if not stripped:
        return None
    start = len(text) - len(text.lstrip())
    return stripped, (start, start + len(stripped))


def _extract_short_ngram_probes(
    text: str,
) -> tuple[dict[str, set[tuple[int, int]]], dict[str, set[tuple[int, int]]]]:
    """Extract deduplicated ``{ngram: exact_source_spans}`` for bigrams and unigrams.

    Keeping 2-char and 1-char probes in separate high-ceiling buckets prevents
    long inputs from exhausting unigram or tail-position recall, and retaining
    extraction spans avoids false interior-substring matches on unrelated words.
    """
    bigrams: dict[str, set[tuple[int, int]]] = {}
    unigrams: dict[str, set[tuple[int, int]]] = {}

    def add_bi(value: str, span: tuple[int, int]) -> None:
        if len(value) != 2:
            return
        if value in bigrams:
            bigrams[value].add(span)
        elif len(bigrams) < _MAX_SHORT_BIGRAM_PROBES:
            bigrams[value] = {span}

    def add_uni(value: str, span: tuple[int, int]) -> None:
        if len(value) != 1:
            return
        if value in unigrams:
            unigrams[value].add(span)
        elif len(unigrams) < _MAX_SHORT_UNIGRAM_PROBES:
            unigrams[value] = {span}

    trimmed = _trimmed_span(text)
    if trimmed is not None:
        stripped, full_span = trimmed
        norm_full = normalize_text(stripped)
        if len(norm_full) == 2:
            add_bi(norm_full, full_span)
        elif len(norm_full) == 1:
            add_uni(norm_full, full_span)

    for match in _CJK_RUN_RE.finditer(text):
        run = match.group(0)
        base = match.start()
        for idx in range(len(run) - 1):
            piece = normalize_text(run[idx : idx + 2])
            add_bi(piece, (base + idx, base + idx + 2))
        for idx, ch in enumerate(run):
            add_uni(normalize_text(ch), (base + idx, base + idx + 1))

    for match in _LATIN_TOKEN_RE.finditer(text):
        tok_norm = normalize_text(match.group(0))
        span = (match.start(), match.end())
        if len(tok_norm) == 2:
            add_bi(tok_norm, span)
        elif len(tok_norm) == 1:
            add_uni(tok_norm, span)

    return bigrams, unigrams


def _iter_latin_token_spans(text: str) -> list[tuple[str, int, int]]:
    """Return ``(token, start, end)`` spans with outer single quotes trimmed.

    Preserves internal apostrophes (e.g. ``Tiger's``) while stripping wrapping
    quotes from phrases like ``'Electric Amplification'`` so exact alias and
    FTS probes match the bare entity name with exact source offsets.
    """
    tokens: list[tuple[str, int, int]] = []
    for match in _LATIN_TOKEN_RE.finditer(text):
        start, end = match.start(), match.end()
        while start < end and text[start] == "'":
            start += 1
        while end > start and text[end - 1] == "'":
            end -= 1
        if start < end:
            tokens.append((text[start:end], start, end))
    return tokens


def _is_stop_fts_probe(probe: str) -> bool:
    """Return True when ``probe`` is pure English stopwords or Chinese glue."""
    if has_cjk(probe):
        if len(probe) == 3:
            if probe in _ZH_STOP_TRIGRAMS:
                return True
            if all(ch in _ZH_FUNCTION_CHARS for ch in probe):
                return True
        return False
    parts = [part.strip("'\"`.,!?;:()") for part in probe.split()]
    cleaned_parts = [part for part in parts if part]
    if not cleaned_parts:
        return True
    if all(part.casefold() in _EN_FTS_STOPWORDS for part in cleaned_parts):
        return True
    return False


def _highlighted_spans(highlighted: str) -> list[tuple[int, int]]:
    """Extract ``(start, end)`` offsets in the unhighlighted text from FTS5 markers."""
    if _FTS_HIGHLIGHT_OPEN not in highlighted:
        return []
    spans: list[tuple[int, int]] = []
    plain_pos = 0
    open_pos: int | None = None
    for ch in highlighted:
        if ch == _FTS_HIGHLIGHT_OPEN:
            open_pos = plain_pos
        elif ch == _FTS_HIGHLIGHT_CLOSE:
            if open_pos is not None and plain_pos > open_pos:
                spans.append((open_pos, plain_pos))
            open_pos = None
        else:
            plain_pos += 1
    return spans


def _find_case_insensitive_spans(
    column_text: str,
    probe: str,
) -> list[tuple[int, int]] | None:
    """Return merged case-insensitive substring spans, or ``None`` if casefolding shifts indices."""
    if not column_text or not probe:
        return []
    col_folded = column_text.casefold()
    probe_folded = probe.casefold()
    if len(col_folded) != len(column_text) or len(probe_folded) != len(probe):
        return None
    spans: list[tuple[int, int]] = []
    plen = len(probe_folded)
    pos = col_folded.find(probe_folded)
    while pos != -1:
        spans.append((pos, pos + plen))
        pos = col_folded.find(probe_folded, pos + 1)
    return _merge_intervals(spans) if len(spans) > 1 else spans


def _classify_latin_probe_spans(
    column_text: str,
    spans: Sequence[tuple[int, int]],
    probe: str,
) -> Literal["full", "prefix", "none"]:
    if not spans:
        return "none"
    col_len = len(column_text)
    probe_starts_upper = bool(probe) and probe[0].isupper()
    prefix_seen = False
    for start, end in spans:
        if not (0 <= start < end <= col_len):
            continue
        left_ok = start == 0 or not (
            column_text[start - 1].isalnum() and not has_cjk(column_text[start - 1])
        )
        right_ok = end == col_len or not (
            column_text[end].isalnum() and not has_cjk(column_text[end])
        )
        if left_ok and right_ok:
            return "full"
        if left_ok and probe_starts_upper and len(probe) >= 3:
            prefix_seen = True
    return "prefix" if prefix_seen else "none"


# A capitalized word-start prefix hit really does mean the abbreviation of the
# official word in a short typed query (``Rejuv``, ``Firm``, ``Rejuv set``).
# Full announcement prose or a dialogue line is never that, so a prefix-only hit
# there needs a second probe on the same candidate to count as evidence.
def _classify_latin_probe_column_match(
    column_text: str,
    highlighted: str,
    probe: str,
) -> Literal["full", "prefix", "none"]:
    """Classify a Latin FTS5 hit on one column as a word or a word-start prefix.

    ``"full"`` means both edges are word boundaries (``Heart`` in ``Qin Heart``).
    ``"prefix"`` means the match is only anchored at its left edge, which is the
    shape a capitalized abbreviation produces (``Rejuv`` -> ``Rejuvenating``,
    ``Firm`` -> ``Firmament``) and also the shape a full word produces inside a
    longer compound (``Heart`` -> ``Heartpour``). ``"none"`` rejects mid-word
    and suffix substrings (``server`` -> ``Observer``, ``limited`` ->
    ``Unlimited``, ``iOS`` -> ``Helios``, ``UID`` -> ``Guide``) and lowercase
    prefix noise (``for`` -> ``Forest``, ``can`` -> ``Cantarella``, ``share`` ->
    ``Shared``).
    """
    return _classify_latin_probe_spans(
        column_text, _highlighted_spans(highlighted), probe
    )


def _merge_intervals(intervals: list[tuple[int, int]]) -> list[tuple[int, int]]:
    if len(intervals) <= 1:
        return list(intervals)
    ordered = sorted(intervals)
    merged: list[tuple[int, int]] = [ordered[0]]
    for start, end in ordered[1:]:
        prev_start, prev_end = merged[-1]
        if start <= prev_end:
            merged[-1] = (prev_start, max(prev_end, end))
        else:
            merged.append((start, end))
    return merged


def _compute_partial_surface_coverage(
    surface: str,
    matched_probes: Collection[str],
) -> tuple[int, float]:
    """Compute unique matched character count and coverage ratio on ``surface``."""
    stripped = surface.strip()
    if not stripped:
        return 0, 0.0
    surface_cf = stripped.casefold()
    surf_len = len(surface_cf)
    intervals: list[tuple[int, int]] = []
    for probe in {p.strip() for p in matched_probes if p.strip()}:
        probe_cf = probe.casefold()
        if not probe_cf:
            continue
        is_cjk_probe = has_cjk(probe)
        probe_starts_upper = probe[0].isupper()
        search_from = 0
        while True:
            pos = surface_cf.find(probe_cf, search_from)
            if pos < 0:
                break
            end = pos + len(probe_cf)
            if is_cjk_probe:
                intervals.append((pos, end))
                break
            left_ok = pos == 0 or not (
                surface_cf[pos - 1].isalnum() and not has_cjk(surface_cf[pos - 1])
            )
            right_ok = end == surf_len or not (
                surface_cf[end].isalnum() and not has_cjk(surface_cf[end])
            )
            if (left_ok and right_ok) or (left_ok and probe_starts_upper and len(probe) >= 3):
                intervals.append((pos, end))
                break
            search_from = pos + 1
    if not intervals:
        return 0, 0.0
    merged = _merge_intervals(intervals)
    covered = sum(end - start for start, end in merged)
    return covered, min(1.0, covered / max(1, surf_len))


def _compute_gloss_evidence_stats(
    text: str,
    probe_spans_map: dict[str, tuple[tuple[int, int], ...]],
    matched_probes: Collection[str],
) -> tuple[int, int]:
    """Compute ``(matched_char_len, distinct_feature_count)`` for a gloss hit.

    Deduplicates repeated occurrences of the same probe and counts distinct
    non-stopword content features so pairing a stopword with one content word
    (e.g. ``"the highest"`` + ``"highest"``) counts as 1 feature, not 2, and
    overlapping CJK 3-grams (e.g. ``不会继`` + ``会继承``) measure merged span
    length (4 chars).
    """
    seen_cf: set[str] = set()
    rep_spans: list[tuple[int, int]] = []
    content_features: set[str] = set()
    for probe in sorted(matched_probes):
        cleaned = probe.strip()
        probe_cf = cleaned.casefold()
        if not probe_cf or probe_cf in seen_cf:
            continue
        seen_cf.add(probe_cf)
        if has_cjk(cleaned):
            content_features.add(probe_cf)
            spans = probe_spans_map.get(probe)
            if spans:
                rep_spans.append(spans[0])
        else:
            tokens = [
                part.strip("'\"`.,!?;:()").casefold()
                for part in cleaned.split()
            ]
            non_stop = [tok for tok in tokens if tok and tok not in _EN_FTS_STOPWORDS]
            if not non_stop:
                continue
            content_features.update(non_stop)
            spans = probe_spans_map.get(probe)
            if spans:
                # Only count spans from single-token content probes or multi-word
                # probes whose tokens are all content words so "the highest" does
                # not add "the"'s 3 chars to "highest".
                if len(tokens) == len(non_stop):
                    rep_spans.append(spans[0])
                else:
                    # Attribute only the content-token sub-spans inside the bigram.
                    base_start, base_end = spans[0]
                    seg = text[base_start:base_end]
                    for tok, t_s, t_e in _iter_latin_token_spans(seg):
                        if tok.casefold() not in _EN_FTS_STOPWORDS:
                            rep_spans.append((base_start + t_s, base_start + t_e))
    if not rep_spans:
        return 0, len(content_features)
    merged = _merge_intervals(rep_spans)
    total = 0
    text_len = len(text)
    for start, end in merged:
        if 0 <= start < end <= text_len:
            total += len(_WHITESPACE_ONLY_RE.sub("", text[start:end]))
    return total, len(content_features)


def _extract_alias_probes(text: str) -> dict[str, set[tuple[int, int]]]:
    """Extract deduplicated ``{alias_norm: exact_source_spans}`` from ``text``."""
    probes: dict[str, set[tuple[int, int]]] = {}

    def add(value: str, span: tuple[int, int]) -> None:
        if not value:
            return
        if value in probes:
            probes[value].add(span)
        elif len(probes) < _MAX_ALIAS_PROBES:
            probes[value] = {span}

    trimmed = _trimmed_span(text)
    if trimmed is not None:
        stripped, full_span = trimmed
        add(normalize_text(stripped), full_span)

    for match in _CJK_RUN_RE.finditer(text):
        run = match.group(0)
        base = match.start()
        add(normalize_text(run), (base, match.end()))
        max_n = min(len(run), 8)
        for length in range(max_n, 1, -1):
            for idx in range(len(run) - length + 1):
                add(
                    normalize_text(run[idx : idx + length]),
                    (base + idx, base + idx + length),
                )

    latin_tokens = _iter_latin_token_spans(text)
    for token, start, end in latin_tokens:
        add(normalize_text(token), (start, end))
    for window in (2, 3, 4):
        for idx in range(len(latin_tokens) - window + 1):
            seg = latin_tokens[idx : idx + window]
            if all(
                _is_whitespace_gap(text, seg[pos][2], seg[pos + 1][1])
                for pos in range(window - 1)
            ):
                s0, e1 = seg[0][1], seg[-1][2]
                add(normalize_text(text[s0:e1]), (s0, e1))

    return probes


def _quote_fts5_phrase(term: str) -> str:
    escaped = term.replace('"', '""')
    return f'"{escaped}"'


def _extract_fts_probes(
    text: str,
) -> list[tuple[str, tuple[tuple[int, int], ...]]]:
    """Extract FTS5 trigram probes paired with their exact original ``(start, end)`` spans.

    Every probe satisfies ``text[start:end] == probe``, multi-word Latin probes
    only span tokens separated by pure whitespace, and deterministic English
    function stopwords / Chinese pure-function 3-grams are excluded.
    """
    probes: dict[str, set[tuple[int, int]]] = {}

    def add(value: str, span: tuple[int, int]) -> None:
        cleaned = value.strip()
        if len(cleaned) < 3:
            return
        if _is_stop_fts_probe(cleaned):
            return
        if cleaned in probes:
            probes[cleaned].add(span)
        elif len(probes) < _MAX_FTS_PHRASES:
            probes[cleaned] = {span}

    trimmed = _trimmed_span(text)
    if trimmed is not None:
        stripped, full_span = trimmed
        if 3 <= len(stripped) <= 24:
            add(stripped, full_span)

    for match in _CJK_RUN_RE.finditer(text):
        run = match.group(0)
        base = match.start()
        if len(run) >= 3:
            if len(run) <= 16:
                add(run, (base, match.end()))
            for idx in range(0, len(run) - 2):
                add(run[idx : idx + 3], (base + idx, base + idx + 3))

    latin_tokens = _iter_latin_token_spans(text)
    for idx in range(len(latin_tokens) - 1):
        _t1, s1, e1 = latin_tokens[idx]
        _t2, s2, e2 = latin_tokens[idx + 1]
        if not _is_whitespace_gap(text, e1, s2):
            continue
        bigram = text[s1:e2]
        if len(bigram) >= 3:
            add(bigram, (s1, e2))
    for token, start, end in latin_tokens:
        if len(token) >= 3:
            add(token, (start, end))

    return [(probe, tuple(sorted(spans))) for probe, spans in probes.items()]


def _as_trust_tier(value: str) -> TrustTier:
    if value == "official_authoritative":
        return "official_authoritative"
    if value == "official_derived":
        return "official_derived"
    if value == "community_curated":
        return "community_curated"
    raise KnowledgeBaseError(f"invalid trust_tier in knowledge.db: {value!r}")


class KnowledgeBaseReader:
    """Read-only Lexical RAG retriever bound to a specific ``terms.db`` revision."""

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
        self._conn = connect_knowledge_db_read_only(self._db_path)
        self._entity_graph: EntityGraph | None = None
        self._sonata_piece_by_entity: dict[str, int] | None = None
        self._entity_elements: dict[str, frozenset[str]] | None = None
        self._fts_rowid_to_entity_id: dict[int, str] | None = None
        self._entity_type_by_id: dict[str, str] | None = None
        try:
            self._metadata = self._load_and_validate_metadata()
            self._entity_count = self.entity_count()
        except Exception:
            self._conn.close()
            raise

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
        return metadata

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
        if self._entity_graph is None:
            self._entity_graph = EntityGraph.from_connection(self._conn)
        return self._entity_graph

    def close(self) -> None:
        self._entity_graph = None
        self._sonata_piece_by_entity = None
        self._entity_elements = None
        self._fts_rowid_to_entity_id = None
        self._entity_type_by_id = None
        self._conn.close()

    def _get_fts_rowid_to_entity_id(self) -> dict[int, str]:
        if self._fts_rowid_to_entity_id is None:
            rows = self._conn.execute(
                "SELECT rowid, entity_id FROM kb_fts_trigram"
            ).fetchall()
            self._fts_rowid_to_entity_id = {
                int(row[0]): str(row[1]) for row in rows
            }
        return self._fts_rowid_to_entity_id

    def _get_entity_type_map(self) -> dict[str, str]:
        if self._entity_type_by_id is None:
            rows = self._conn.execute(
                "SELECT entity_id, entity_type FROM kb_entities"
            ).fetchall()
            self._entity_type_by_id = {
                str(row[0]): str(row[1]) for row in rows
            }
        return self._entity_type_by_id

    def _get_sonata_piece_map(self) -> dict[str, int]:
        """Lazily load 2pc/5pc role per ``sonata_fetter`` from ``same_sonata_group``."""
        if self._sonata_piece_by_entity is None:
            mapping: dict[str, int] = {}
            rows = self._conn.execute(
                "SELECT src_entity_id, dst_entity_id FROM kb_relations "
                "WHERE relation_type = 'same_sonata_group'"
            ).fetchall()
            for row in rows:
                mapping[str(row["src_entity_id"])] = 2
                mapping[str(row["dst_entity_id"])] = 5
            self._sonata_piece_by_entity = mapping
        return self._sonata_piece_by_entity

    def _get_entity_element_map(self) -> dict[str, frozenset[str]]:
        """Lazily load ``has_element`` targets per entity for elemental disambiguation."""
        if self._entity_elements is None:
            grouped: dict[str, set[str]] = {}
            rows = self._conn.execute(
                "SELECT src_entity_id, dst_entity_id FROM kb_relations "
                "WHERE relation_type = 'has_element'"
            ).fetchall()
            for row in rows:
                grouped.setdefault(str(row["src_entity_id"]), set()).add(
                    str(row["dst_entity_id"])
                )
            self._entity_elements = {
                eid: frozenset(elems) for eid, elems in grouped.items()
            }
        return self._entity_elements

    def _disambiguation_bonus(
        self,
        *,
        entity_id: str,
        entity_type: str,
        entity_trust_tier: str,
        match_trust_tier: str,
        context_gloss: str,
        cues: _QueryDisambiguationCues,
    ) -> float:
        """Compute moderate deterministic disambiguation bonus for one candidate."""
        bonus = _ENTITY_TRUST_BONUS.get(entity_trust_tier, 0.0) + _MATCH_TRUST_BONUS.get(
            match_trust_tier, 0.0
        )
        if cues.weapon:
            if entity_type == "weapon":
                bonus += 0.0045
            elif entity_type == "weapon_passive":
                bonus += 0.0025
        if cues.resonator and entity_type == "resonator":
            bonus += 0.0045
        if cues.echo_boss:
            if entity_type == "monster":
                bonus += 0.0045
            elif entity_type == "echo_skill":
                bonus += 0.0035
        if cues.area_country and entity_type in ("area", "country"):
            bonus += 0.0040
        if entity_type == "sonata_fetter":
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
            if entity_type in ("resonator", "monster"):
                entity_elems = self._get_entity_element_map().get(entity_id)
                if entity_elems and (entity_elems & cues.elements):
                    bonus += 0.0045
            elif entity_type == "sonata_fetter" and context_gloss:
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

    def neighbors(self, entity_id: str) -> tuple[KnowledgeRelation, ...]:
        """Return 1-hop graph relations incident to ``entity_id``."""
        rows = self._conn.execute(
            """
            SELECT src_entity_id, relation_type, dst_entity_id, source_file, evidence_key
            FROM kb_relations
            WHERE src_entity_id = ? OR dst_entity_id = ?
            ORDER BY src_entity_id, relation_type, dst_entity_id, evidence_key
            """,
            (entity_id, entity_id),
        ).fetchall()
        return tuple(
            KnowledgeRelation(
                src_entity_id=str(row["src_entity_id"]),
                relation_type=str(row["relation_type"]),
                dst_entity_id=str(row["dst_entity_id"]),
                source_file=str(row["source_file"]),
                evidence_key=str(row["evidence_key"]),
            )
            for row in rows
        )

    def _query_exact_aliases(
        self, text: str
    ) -> list[tuple[str, str, TrustTier, tuple[tuple[int, int], ...], str | None]]:
        probe_spans = _extract_alias_probes(text)
        probes = list(probe_spans)
        if not probes:
            return []
        hits: list[
            tuple[str, str, TrustTier, tuple[tuple[int, int], ...], str | None]
        ] = []
        seen: set[tuple[str, str]] = set()
        for start in range(0, len(probes), _SQL_IN_CHUNK):
            chunk = probes[start : start + _SQL_IN_CHUNK]
            placeholders = ",".join("?" for _ in chunk)
            alias_rows = self._conn.execute(
                f"""
                SELECT entity_id, alias_surface, alias_norm, alias_kind, trust_tier
                FROM kb_aliases
                WHERE alias_norm IN ({placeholders})
                  AND lock_eligible = 0
                ORDER BY
                  CASE trust_tier
                    WHEN 'official_authoritative' THEN 0
                    WHEN 'official_derived' THEN 1
                    ELSE 2
                  END,
                  LENGTH(alias_surface) DESC,
                  entity_id,
                  alias_surface
                """,
                chunk,
            ).fetchall()
            for row in alias_rows:
                surface = str(row["alias_surface"])
                key = (str(row["entity_id"]), surface)
                if key not in seen:
                    seen.add(key)
                    hits.append(
                        (
                            key[0],
                            surface,
                            _as_trust_tier(str(row["trust_tier"])),
                            tuple(sorted(probe_spans.get(str(row["alias_norm"]), ()))),
                            str(row["alias_kind"]),
                        )
                    )

            entity_rows = self._conn.execute(
                f"""
                SELECT entity_id, zh, en, zh_norm, en_norm, trust_tier
                FROM kb_entities
                WHERE zh_norm IN ({placeholders}) OR en_norm IN ({placeholders})
                ORDER BY
                  CASE trust_tier
                    WHEN 'official_authoritative' THEN 0
                    WHEN 'official_derived' THEN 1
                    ELSE 2
                  END,
                  entity_id
                """,
                [*chunk, *chunk],
            ).fetchall()
            chunk_set = set(chunk)
            for row in entity_rows:
                zh_norm = str(row["zh_norm"])
                if zh_norm in chunk_set:
                    surface = str(row["zh"])
                    matched_norm = zh_norm
                else:
                    surface = str(row["en"])
                    matched_norm = str(row["en_norm"])
                key = (str(row["entity_id"]), surface)
                if key not in seen:
                    seen.add(key)
                    hits.append(
                        (
                            key[0],
                            surface,
                            _as_trust_tier(str(row["trust_tier"])),
                            tuple(sorted(probe_spans.get(matched_norm, ()))),
                            None,
                        )
                    )
        return hits

    def _query_short_ngrams(
        self, text: str
    ) -> list[tuple[str, str, tuple[tuple[int, int], ...]]]:
        bigrams, unigrams = _extract_short_ngram_probes(text)
        hits: list[tuple[str, str, tuple[tuple[int, int], ...]]] = []
        seen: set[tuple[str, str]] = set()
        for ngram_len, bucket in ((2, bigrams), (1, unigrams)):
            keys = list(bucket)
            for start in range(0, len(keys), _SQL_IN_CHUNK):
                chunk = keys[start : start + _SQL_IN_CHUNK]
                placeholders = ",".join("?" for _ in chunk)
                rows = self._conn.execute(
                    f"""
                    SELECT ngram, entity_id, surface
                    FROM kb_short_ngrams
                    WHERE ngram_len = ? AND ngram IN ({placeholders})
                    ORDER BY entity_id, surface
                    """,
                    [ngram_len, *chunk],
                ).fetchall()
                for row in rows:
                    surface = str(row["surface"])
                    key = (str(row["entity_id"]), surface)
                    if key not in seen:
                        seen.add(key)
                        hits.append(
                            (
                                key[0],
                                surface,
                                tuple(sorted(bucket.get(str(row["ngram"]), ()))),
                            )
                        )
        return hits

    def _execute_fts_tier_batch(
        self,
        probe_queries: Sequence[tuple[int, str]],
        rowid_to_eid: dict[int, str],
    ) -> dict[int, list[tuple[float, str, int]]]:
        """Run batched single-pass FTS5 ``(rowid, bm25)`` queries without reading content blobs."""
        by_probe: dict[int, list[tuple[float, str, int]]] = {}
        if not probe_queries:
            return by_probe
        for start in range(0, len(probe_queries), _FTS_UNION_CHUNK):
            chunk = probe_queries[start : start + _FTS_UNION_CHUNK]
            branches = [
                f"SELECT {probe_idx} AS probe_idx, rowid, bm25(kb_fts_trigram) AS rank_score "
                "FROM kb_fts_trigram WHERE kb_fts_trigram MATCH ?"
                for probe_idx, _fts_query in chunk
            ]
            params = [fts_query for _probe_idx, fts_query in chunk]
            try:
                rows = self._conn.execute(
                    " UNION ALL ".join(branches), params
                ).fetchall()
            except sqlite3.OperationalError:
                rows = []
                for probe_idx, fts_query in chunk:
                    try:
                        sub_rows = self._conn.execute(
                            "SELECT ? AS probe_idx, rowid, bm25(kb_fts_trigram) AS rank_score "
                            "FROM kb_fts_trigram WHERE kb_fts_trigram MATCH ?",
                            (probe_idx, fts_query),
                        ).fetchall()
                    except sqlite3.OperationalError:
                        continue
                    rows.extend(sub_rows)
            for row in rows:
                probe_idx = int(row[0])
                rowid = int(row[1])
                entity_id = rowid_to_eid.get(rowid)
                if entity_id is None:
                    continue
                by_probe.setdefault(probe_idx, []).append(
                    (float(row[2]), entity_id, rowid)
                )
        return by_probe

    def _load_fts_content_rows(
        self,
        rowids: Collection[int],
        *,
        include_gloss: bool,
    ) -> dict[int, tuple[str, str, str, str]]:
        if not rowids:
            return {}
        ordered = sorted(set(rowids))
        columns = (
            "rowid, surface, zh, en, context_gloss"
            if include_gloss
            else "rowid, surface, zh, en"
        )
        loaded: dict[int, tuple[str, str, str, str]] = {}
        for start in range(0, len(ordered), _SQL_IN_CHUNK):
            chunk = ordered[start : start + _SQL_IN_CHUNK]
            placeholders = ",".join("?" for _ in chunk)
            rows = self._conn.execute(
                f"SELECT {columns} FROM kb_fts_trigram WHERE rowid IN ({placeholders})",
                chunk,
            ).fetchall()
            if include_gloss:
                for row in rows:
                    loaded[int(row[0])] = (
                        str(row[1]),
                        str(row[2]),
                        str(row[3]),
                        str(row[4]),
                    )
            else:
                for row in rows:
                    loaded[int(row[0])] = (
                        str(row[1]),
                        str(row[2]),
                        str(row[3]),
                        "",
                    )
        return loaded

    def _highlight_column_fallback(
        self,
        rowid: int,
        col_idx: int,
        fts_query: str,
    ) -> str:
        row = self._conn.execute(
            f"SELECT highlight(kb_fts_trigram, {col_idx}, ?, ?) "
            "FROM kb_fts_trigram WHERE kb_fts_trigram MATCH ? AND rowid = ?",
            (_FTS_HIGHLIGHT_OPEN, _FTS_HIGHLIGHT_CLOSE, fts_query, rowid),
        ).fetchone()
        return str(row[0]) if row is not None else ""

    def _query_fts_batched(
        self,
        text: str,
        extracted: list[tuple[str, tuple[tuple[int, int], ...]]],
        *,
        per_probe_limit: int,
        existing_tier0_entities: set[str],
        categories: frozenset[str] | None = None,
    ) -> tuple[
        set[str],
        list[tuple[str, str, int, tuple[tuple[int, int], ...], float, tuple[str, ...]]],
    ]:
        """Single-pass batched FTS5 discovery + complete per-entity evidence.

        Executes batched ``UNION ALL`` FTS5 queries selecting only ``(rowid, bm25)``
        so each trigram posting list is scanned once (instead of Phase 1 + Phase 2
        re-scanning), then fetches text columns only for matched candidate rowids
        in chunked ``WHERE rowid IN (...)`` queries. Preserves bit-exact BM25
        scores, top-K discovery, Latin boundary classification, and tie-breaking.
        """
        if not extracted:
            return set(), []

        rowid_to_eid = self._get_fts_rowid_to_entity_id()
        tier0_queries: list[tuple[int, str]] = []
        tier1_queries: list[tuple[int, str]] = []
        for idx, (probe_raw, _probe_spans) in enumerate(extracted):
            phrase = _quote_fts5_phrase(probe_raw)
            tier0_queries.append((idx, f"{{surface zh en}} : {phrase}"))
            tier1_queries.append((idx, f"context_gloss : {phrase}"))

        tier0_matches = self._execute_fts_tier_batch(tier0_queries, rowid_to_eid)
        tier1_matches = self._execute_fts_tier_batch(tier1_queries, rowid_to_eid)

        # Phase 1 (bounded): select top per_probe_limit by (bm25, entity_id) per probe & tier.
        discovered: set[str] = set()
        eid_to_type = self._get_entity_type_map() if categories else None
        for tier_matches in (tier0_matches, tier1_matches):
            for rows in tier_matches.values():
                if eid_to_type is not None and categories is not None:
                    eligible = [
                        item for item in rows if eid_to_type.get(item[1]) in categories
                    ]
                else:
                    eligible = rows
                if len(eligible) <= per_probe_limit:
                    for _sc, eid, _rid in eligible:
                        discovered.add(eid)
                else:
                    for _sc, eid, _rid in heapq.nsmallest(
                        per_probe_limit,
                        eligible,
                        key=lambda item: (item[0], item[1]),
                    ):
                        discovered.add(eid)

        candidate_entity_ids = existing_tier0_entities | discovered
        if not candidate_entity_ids:
            return discovered, []

        cjk_query = has_cjk(text)
        scored: dict[tuple[str, str, int], float] = {}
        hit_spans: dict[tuple[str, str, int], set[tuple[int, int]]] = {}
        hit_probes: dict[tuple[str, str, int], set[str]] = {}
        pending_prefix: dict[tuple[str, str, int], _PendingPrefixHit] = {}
        prefix_only_ok = is_short_typed_query(text)

        # Phase 2 Tier 0: filter already-scanned matches to candidate_entity_ids.
        tier0_filtered: list[tuple[int, list[tuple[float, str, int]]]] = []
        tier0_rowids: set[int] = set()
        for probe_idx, rows in tier0_matches.items():
            matched = [item for item in rows if item[1] in candidate_entity_ids]
            if matched:
                tier0_filtered.append((probe_idx, matched))
                for _sc, _eid, rid in matched:
                    tier0_rowids.add(rid)

        tier0_content = self._load_fts_content_rows(tier0_rowids, include_gloss=False)

        for probe_idx, matched in tier0_filtered:
            probe_raw, probe_spans = extracted[probe_idx]
            is_latin_probe = not has_cjk(probe_raw)
            fts_direct_query = tier0_queries[probe_idx][1]
            for rank_score, entity_id, rowid in matched:
                content = tier0_content.get(rowid)
                if content is None:
                    continue
                surface, zh, en, _gloss = content

                matched_surface: str | None = None
                match_kind: Literal["full", "prefix"] = "full"
                if is_latin_probe:
                    for col_idx, col_text in ((1, surface), (2, zh), (3, en)):
                        spans = _find_case_insensitive_spans(col_text, probe_raw)
                        if spans is None:
                            h_col = self._highlight_column_fallback(
                                rowid, col_idx, fts_direct_query
                            )
                            col_kind = _classify_latin_probe_column_match(
                                col_text, h_col, probe_raw
                            )
                        else:
                            col_kind = _classify_latin_probe_spans(
                                col_text, spans, probe_raw
                            )
                        if col_kind == "none":
                            continue
                        matched_surface = col_text
                        match_kind = col_kind
                        break
                    if matched_surface is None:
                        continue
                else:
                    for col_idx, col_text in ((1, surface), (2, zh), (3, en)):
                        spans = _find_case_insensitive_spans(col_text, probe_raw)
                        if spans is None:
                            h_col = self._highlight_column_fallback(
                                rowid, col_idx, fts_direct_query
                            )
                            hit_col = len(h_col) > len(col_text)
                        else:
                            hit_col = bool(spans)
                        if hit_col:
                            matched_surface = col_text
                            break
                    if matched_surface is None:
                        matched_surface = surface

                key = (entity_id, matched_surface, 0)
                if match_kind == "prefix" and not prefix_only_ok:
                    pending = pending_prefix.setdefault(
                        key, _PendingPrefixHit(rank_score, set(), set())
                    )
                    if rank_score < pending.rank_score:
                        pending.rank_score = rank_score
                    pending.spans.update(probe_spans)
                    pending.probes.add(probe_raw)
                    continue
                prev = scored.get(key)
                if prev is None or rank_score < prev:
                    scored[key] = rank_score
                hit_spans.setdefault(key, set()).update(probe_spans)
                hit_probes.setdefault(key, set()).add(probe_raw)

        # Resolve deferred prefix-only hits: keep them only when at least one
        # other probe of this query hits the same candidate surface.
        for pending_key, pending in pending_prefix.items():
            confirming_probes = pending.probes | hit_probes.get(pending_key, set())
            if len(confirming_probes) <= 1:
                continue
            prev_rank = scored.get(pending_key)
            if prev_rank is None or pending.rank_score < prev_rank:
                scored[pending_key] = pending.rank_score
            hit_spans.setdefault(pending_key, set()).update(pending.spans)
            hit_probes.setdefault(pending_key, set()).update(pending.probes)

        tier0_entities = existing_tier0_entities | {
            entity_id for entity_id, _surface, _tier in scored
        }
        gloss_only_candidates = candidate_entity_ids - tier0_entities

        # Phase 2 Tier 1: complete context_gloss matches ONLY for entities with zero Tier 0 evidence.
        if gloss_only_candidates and tier1_matches:
            tier1_filtered: list[tuple[int, list[tuple[float, str, int]]]] = []
            tier1_rowids: set[int] = set()
            for probe_idx, rows in tier1_matches.items():
                matched = [item for item in rows if item[1] in gloss_only_candidates]
                if matched:
                    tier1_filtered.append((probe_idx, matched))
                    for _sc, _eid, rid in matched:
                        tier1_rowids.add(rid)

            tier1_content = self._load_fts_content_rows(
                tier1_rowids, include_gloss=True
            )
            for probe_idx, matched in tier1_filtered:
                probe_raw, probe_spans = extracted[probe_idx]
                is_latin_probe = not has_cjk(probe_raw)
                fts_gloss_query = tier1_queries[probe_idx][1]
                for rank_score, entity_id, rowid in matched:
                    content = tier1_content.get(rowid)
                    if content is None:
                        continue
                    surface, zh, en, context_gloss = content
                    if is_latin_probe:
                        spans = _find_case_insensitive_spans(context_gloss, probe_raw)
                        if spans is None:
                            h_gloss = self._highlight_column_fallback(
                                rowid, 4, fts_gloss_query
                            )
                            col_kind = _classify_latin_probe_column_match(
                                context_gloss, h_gloss, probe_raw
                            )
                        else:
                            col_kind = _classify_latin_probe_spans(
                                context_gloss, spans, probe_raw
                            )
                        if col_kind == "none":
                            continue
                    if is_single_cjk_char(zh):
                        matched_surface = zh
                    else:
                        matched_surface = zh if (cjk_query and zh) else (en or surface)

                    key = (entity_id, matched_surface, 1)
                    prev = scored.get(key)
                    if prev is None or rank_score < prev:
                        scored[key] = rank_score
                    hit_spans.setdefault(key, set()).update(probe_spans)
                    hit_probes.setdefault(key, set()).add(probe_raw)

        ordered = sorted(
            scored.items(),
            key=lambda item: (item[0][2], item[1], item[0][0], item[0][1]),
        )
        hits = [
            (
                entity_id,
                surface,
                tier_rank,
                tuple(sorted(hit_spans.get((entity_id, surface, tier_rank), ()))),
                best_bm25,
                tuple(sorted(hit_probes.get((entity_id, surface, tier_rank), ()))),
            )
            for (entity_id, surface, tier_rank), best_bm25 in ordered
        ]
        return discovered, hits

    def _load_entities(self, entity_ids: Collection[str]) -> dict[str, sqlite3.Row]:
        if not entity_ids:
            return {}
        ordered = sorted(set(entity_ids))
        entities: dict[str, sqlite3.Row] = {}
        for start in range(0, len(ordered), _SQL_IN_CHUNK):
            chunk = ordered[start : start + _SQL_IN_CHUNK]
            placeholders = ",".join("?" for _ in chunk)
            rows = self._conn.execute(
                f"""
                SELECT entity_id, entity_type, source_file, source_id, zh, en, trust_tier, context_gloss
                FROM kb_entities
                WHERE entity_id IN ({placeholders})
                """,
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
    ) -> _RetrievalDetails:
        empty_graph_outcome = GraphBoostOutcome(
            candidates=(),
            anchor_entity_ids=frozenset(),
            boosted_entity_ids=frozenset(),
            triggered_count=0,
        )
        empty_details = _RetrievalDetails(
            selected=(),
            graph_outcome=empty_graph_outcome,
            entities={},
            best_tier_by_entity={},
            channel_contributions={},
            pre_boost_scores={},
        )
        if not text or not text.strip():
            return empty_details
        category_filter: frozenset[str] | None = (
            frozenset(categories) if categories is not None else None
        )
        if category_filter is not None and not category_filter:
            return empty_details

        # Phase 1 + 2: Bounded discovery + complete unbounded SQLite FTS5 evidence in one pass.
        alias_hits = self._query_exact_aliases(text)
        short_hits = self._query_short_ngrams(text)
        fts_probes = _extract_fts_probes(text)
        fts_probe_spans_map = dict(fts_probes)
        per_probe_limit = max(max(max_candidates, 8) * 4, 32)
        existing_tier0_entities = {entity_id for entity_id, *_ in alias_hits} | {
            entity_id for entity_id, *_ in short_hits
        }
        fts_discovered_ids, fts_hits = self._query_fts_batched(
            text,
            fts_probes,
            per_probe_limit=per_probe_limit,
            existing_tier0_entities=existing_tier0_entities,
            categories=category_filter,
        )
        candidate_entity_ids = existing_tier0_entities | fts_discovered_ids
        if not candidate_entity_ids:
            return empty_details

        raw_hits: list[_RawChannelHit] = []
        for rank, (entity_id, surface, trust_tier, spans, alias_kind) in enumerate(
            alias_hits, start=1
        ):
            raw_hits.append(
                _RawChannelHit(
                    entity_id=entity_id,
                    surface=surface,
                    channel="lexical_alias",
                    rank=rank,
                    evidence_tier=0,
                    spans=spans,
                    trust_tier=trust_tier,
                    matched_probes=(surface,),
                    alias_kind=alias_kind,
                )
            )
        for rank, (entity_id, surface, spans) in enumerate(short_hits, start=1):
            raw_hits.append(
                _RawChannelHit(
                    entity_id=entity_id,
                    surface=surface,
                    channel="short_ngram",
                    rank=rank,
                    evidence_tier=0,
                    spans=spans,
                    matched_probes=(surface,),
                )
            )
        for rank, (
            entity_id,
            surface,
            evidence_tier,
            spans,
            raw_bm25,
            matched_probes,
        ) in enumerate(fts_hits, start=1):
            raw_hits.append(
                _RawChannelHit(
                    entity_id=entity_id,
                    surface=surface,
                    channel="fts5_trigram",
                    rank=rank,
                    evidence_tier=evidence_tier,
                    spans=spans,
                    raw_bm25=raw_bm25,
                    matched_probes=matched_probes,
                )
            )

        if not raw_hits:
            return empty_details

        # Stage 2: Entity-level evidence-tier truncation BEFORE any span/score merge.
        best_tier_by_entity: dict[str, int] = {}
        for hit in raw_hits:
            prev_tier = best_tier_by_entity.get(hit.entity_id)
            if prev_tier is None or hit.evidence_tier < prev_tier:
                best_tier_by_entity[hit.entity_id] = hit.evidence_tier

        retained_hits = [
            hit
            for hit in raw_hits
            if hit.evidence_tier == best_tier_by_entity[hit.entity_id]
        ]

        # Stage 3: Merge RRF scores, spans, and structured evidence within same-tier hits.
        fused_scores: dict[tuple[str, str], float] = {}
        best_channel: dict[tuple[str, str], tuple[float, RetrievalChannel]] = {}
        channel_contributions: dict[tuple[str, str], dict[RetrievalChannel, float]] = {}
        tier_overrides: dict[tuple[str, str], TrustTier] = {}
        matched_spans_by_key: dict[tuple[str, str], set[tuple[int, int]]] = {}
        best_bm25_by_key: dict[tuple[str, str], float] = {}
        matched_probes_by_key: dict[tuple[str, str], set[str]] = {}
        fts_probes_by_key: dict[tuple[str, str], set[str]] = {}
        alias_kinds_by_key: dict[tuple[str, str], set[str]] = {}
        has_exact_entity_by_key: dict[tuple[str, str], bool] = {}
        has_exact_alias_by_key: dict[tuple[str, str], bool] = {}
        has_short_ngram_by_key: dict[tuple[str, str], bool] = {}

        for hit in retained_hits:
            key = (hit.entity_id, hit.surface)
            contribution = _CHANNEL_WEIGHTS[hit.channel] / (RRF_K + hit.rank)
            fused_scores[key] = fused_scores.get(key, 0.0) + contribution
            prev_ch = best_channel.get(key)
            if prev_ch is None or contribution > prev_ch[0]:
                best_channel[key] = (contribution, hit.channel)
            per_key_channels = channel_contributions.setdefault(key, {})
            per_key_channels[hit.channel] = (
                per_key_channels.get(hit.channel, 0.0) + contribution
            )
            if hit.trust_tier is not None and key not in tier_overrides:
                tier_overrides[key] = hit.trust_tier
            if hit.spans:
                matched_spans_by_key.setdefault(key, set()).update(hit.spans)
            if hit.raw_bm25 is not None:
                prev_bm25 = best_bm25_by_key.get(key)
                if prev_bm25 is None or hit.raw_bm25 < prev_bm25:
                    best_bm25_by_key[key] = hit.raw_bm25
            if hit.matched_probes:
                matched_probes_by_key.setdefault(key, set()).update(hit.matched_probes)
                if hit.channel == "fts5_trigram":
                    fts_probes_by_key.setdefault(key, set()).update(hit.matched_probes)
            if hit.channel == "lexical_alias":
                if hit.alias_kind is None or hit.alias_kind == "canonical":
                    has_exact_entity_by_key[key] = True
                else:
                    has_exact_alias_by_key[key] = True
                if hit.alias_kind is not None:
                    alias_kinds_by_key.setdefault(key, set()).add(hit.alias_kind)
            elif hit.channel == "short_ngram":
                has_short_ngram_by_key[key] = True

        # Stage 4: Build structured candidates with deterministic context disambiguation,
        # apply degree-damped 1-hop graph boost and controlled 1-hop neighbor recall,
        # then pass through the unified admission gate.
        entities = self._load_entities({entity_id for entity_id, _ in fused_scores})
        cues = _extract_disambiguation_cues(text)
        candidates: list[DomainKnowledgeCandidate] = []
        pre_boost_scores: dict[tuple[str, str], float] = {}
        for (entity_id, surface), score in fused_scores.items():
            row = entities.get(entity_id)
            if row is None:
                continue
            entity_tier_raw = str(row["trust_tier"])
            tier_raw = tier_overrides.get((entity_id, surface), entity_tier_raw)
            if tier_raw not in TRUST_TIERS:
                continue
            key = (entity_id, surface)
            zh_text = str(row["zh"])
            en_text = str(row["en"])
            entity_type = str(row["entity_type"])
            context_gloss = str(row["context_gloss"])
            primary_channel = best_channel[key][1]
            entity_tier_rank = best_tier_by_entity.get(entity_id, 0)
            key_probes = matched_probes_by_key.get(key, set())
            key_fts_probes = fts_probes_by_key.get(key, set())
            key_alias_kinds = alias_kinds_by_key.get(key, set())

            if entity_tier_rank >= 1:
                ev_tier: EvidenceTier = "gloss"
                matched_char_len, matched_probe_count = _compute_gloss_evidence_stats(
                    text, fts_probe_spans_map, key_fts_probes or key_probes
                )
                surface_coverage = 0.0
            elif has_exact_entity_by_key.get(key):
                ev_tier = "exact_surface"
                matched_char_len = len(normalize_text(surface))
                surface_coverage = 1.0
                matched_probe_count = max(
                    1, len({p.strip().casefold() for p in key_probes if p.strip()})
                )
            elif has_exact_alias_by_key.get(key):
                ev_tier = "exact_alias"
                matched_char_len = len(normalize_text(surface))
                surface_coverage = 1.0
                matched_probe_count = max(
                    1, len({p.strip().casefold() for p in key_probes if p.strip()})
                )
            elif has_short_ngram_by_key.get(key):
                surf_norm = normalize_text(surface)
                is_canonical = surf_norm in {
                    normalize_text(zh_text),
                    normalize_text(en_text),
                }
                ev_tier = "exact_surface" if is_canonical else "exact_alias"
                matched_char_len = len(surf_norm)
                surface_coverage = 1.0
                matched_probe_count = max(
                    1, len({p.strip().casefold() for p in key_probes if p.strip()})
                )
            else:
                ev_tier = "partial_surface"
                matched_char_len, surface_coverage = _compute_partial_surface_coverage(
                    surface, key_fts_probes or key_probes
                )
                matched_probe_count = len(
                    {p.strip().casefold() for p in (key_fts_probes or key_probes) if p.strip()}
                )

            requires_ctx = is_homograph_risk_surface(surface) or any(
                ak.endswith("_ctx") for ak in key_alias_kinds
            )

            disambiguated_score = score + self._disambiguation_bonus(
                entity_id=entity_id,
                entity_type=entity_type,
                entity_trust_tier=entity_tier_raw,
                match_trust_tier=tier_raw,
                context_gloss=context_gloss,
                cues=cues,
            )
            pre_boost_scores[key] = disambiguated_score
            candidates.append(
                DomainKnowledgeCandidate(
                    entity_id=entity_id,
                    source_surface=surface,
                    zh=zh_text,
                    en=en_text,
                    entity_type=entity_type,
                    trust_tier=_as_trust_tier(tier_raw),
                    retrieval_channel=primary_channel,
                    score=disambiguated_score,
                    context_gloss=context_gloss,
                    lock_eligible=False,
                    matched_source_spans=tuple(
                        sorted(matched_spans_by_key.get(key, ()))
                    ),
                    evidence_tier=ev_tier,
                    raw_bm25=best_bm25_by_key.get(key),
                    surface_coverage=surface_coverage,
                    matched_char_len=matched_char_len,
                    matched_probe_count=matched_probe_count,
                    graph_anchor_count=0,
                    requires_domain_context=requires_ctx,
                )
            )

        if use_graph and candidates:
            query_has_ctx = has_query_domain_context(
                text,
                candidates,
                locked_surfaces=locked_surfaces,
                reference_surfaces=reference_surfaces,
            )
            valid_external_anchors = tuple(
                s for s in anchor_surfaces if s and not is_homograph_risk_surface(s)
            )
            if query_has_ctx or valid_external_anchors:
                combined_anchor_surfaces = (
                    *(
                        s
                        for s in (*locked_surfaces, *reference_surfaces)
                        if s and not is_homograph_risk_surface(s)
                    ),
                    *valid_external_anchors,
                )
                graph_outcome = self.entity_graph.boost_candidates(
                    text,
                    candidates,
                    anchor_surfaces=combined_anchor_surfaces,
                )
                enriched: list[DomainKnowledgeCandidate] = []
                for cand in graph_outcome.candidates:
                    if cand.entity_id in graph_outcome.boosted_entity_ids:
                        links = self.entity_graph.connecting_anchors(
                            cand.entity_id,
                            graph_outcome.anchor_entity_ids,
                        )
                        anchor_cnt = len({node.entity_id for node, _edge in links})
                        enriched.append(replace(cand, graph_anchor_count=anchor_cnt))
                    else:
                        enriched.append(cand)
                neighbor_cands = self.entity_graph.generate_neighbor_candidates(
                    text,
                    enriched,
                    has_domain_context=query_has_ctx,
                    locked_surfaces=locked_surfaces,
                    reference_surfaces=reference_surfaces,
                )
                if neighbor_cands:
                    missing_nb_ids = [
                        nc.entity_id
                        for nc in neighbor_cands
                        if nc.entity_id not in entities
                    ]
                    if missing_nb_ids:
                        entities.update(self._load_entities(missing_nb_ids))
                    for nc in neighbor_cands:
                        nb_key = (nc.entity_id, nc.source_surface)
                        channel_contributions.setdefault(nb_key, {})["graph_neighbor"] = (
                            nc.score
                        )
                        pre_boost_scores.setdefault(nb_key, 0.0)
                    ranked_candidates = (*enriched, *neighbor_cands)
                    graph_outcome = GraphBoostOutcome(
                        candidates=ranked_candidates,
                        anchor_entity_ids=graph_outcome.anchor_entity_ids,
                        boosted_entity_ids=graph_outcome.boosted_entity_ids
                        | {nc.entity_id for nc in neighbor_cands},
                        triggered_count=graph_outcome.triggered_count
                        + len(neighbor_cands),
                    )
                else:
                    ranked_candidates = tuple(enriched)
            else:
                ranked_candidates = tuple(candidates)
                graph_outcome = GraphBoostOutcome(
                    candidates=ranked_candidates,
                    anchor_entity_ids=frozenset(),
                    boosted_entity_ids=frozenset(),
                    triggered_count=0,
                )
        else:
            ranked_candidates = tuple(candidates)
            graph_outcome = GraphBoostOutcome(
                candidates=ranked_candidates,
                anchor_entity_ids=frozenset(),
                boosted_entity_ids=frozenset(),
                triggered_count=0,
            )

        admission = evaluate_knowledge_admission(
            text,
            ranked_candidates,
            locked_surfaces=locked_surfaces,
            reference_surfaces=reference_surfaces,
            categories=category_filter,
            max_candidates=max_candidates,
            max_scalars=max_scalars,
            corpus_size=self._entity_count,
        )
        return _RetrievalDetails(
            selected=admission.candidates,
            graph_outcome=graph_outcome,
            entities=entities,
            best_tier_by_entity=best_tier_by_entity,
            channel_contributions=channel_contributions,
            pre_boost_scores=pre_boost_scores,
            abstained=admission.abstained,
            decision_reason=admission.decision_reason,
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
                "gloss" if evidence_tier >= 1 else "surface"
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
    ) -> tuple[DomainKnowledgeCandidate, ...]:
        """Run hybrid Lexical RAG retrieval (exact alias + short-ngram + FTS5 trigram) with RRF fusion.

        Every returned item is an immutable ``DomainKnowledgeCandidate`` with
        ``lock_eligible=False`` and has passed the ``select_domain_knowledge_candidates``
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
        )
        return selected
