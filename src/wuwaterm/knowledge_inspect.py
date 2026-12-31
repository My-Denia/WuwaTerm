"""Zero-LLM, strictly indexed context inspection over ``terms.db`` and ``knowledge.db``.

This module sits in ``DOMAIN_CORE`` (storage-coupled, forbidden to
``PURE_MATCHING``). Every read against ``terms.db`` and the optional companion
``knowledge.db`` uses existing indexes with tight ``LIMIT`` clauses and retains
no in-memory caches or persistent SQLite handles, keeping memory overhead flat
on small deployments.

Unified four-state provenance:
- Core emits one of three states: ``official_confirmed``,
  ``retrieval_candidate``, or ``unrecorded_model`` (and ``None`` when there is
  no exact official match and the companion knowledge base is unavailable, so
  an unavailable knowledge base is never disguised as ``unrecorded_model``).
- Clients may overlay the fourth state, ``user_confirmed``, from local user
  confirmations or termbase entries.
"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Sequence
from contextlib import closing
from dataclasses import dataclass
from typing import Literal

from .constants import INSPECT_MAX_SUMMARY_SCALARS
from .dialogue_corpus import dialogue_contexts
from .knowledge_db import (
    EXPECTED_KB_PARALLEL_TABLES,
    EXPECTED_KB_STRUCTURED_TABLES,
    KnowledgeBaseError,
    connect_knowledge_db_read_only,
    parse_dossier_relations,
)
from .knowledge_probes import quote_fts5_phrase
from .knowledge_runtime import KnowledgeRuntime
from .lookup import (
    DictionaryIdentity,
    LocalizedSourceLang,
    LocalizedTermsUnavailableError,
    TermService,
    dictionary_revision,
    preferred_exact_entry,
)
from .normalize import has_cjk, normalize_text, strip_markup

INSPECT_MAX_SURFACE_SCALARS = 200
INSPECT_MAX_CONTEXT_EXCERPT_SCALARS = 400
INSPECT_MIN_EXAMPLES = 1
INSPECT_MAX_EXAMPLES = 5
INSPECT_DEFAULT_EXAMPLES = 3
INSPECT_MAX_ENTITY_IDS = 4
INSPECT_MAX_DOSSIERS = 3
INSPECT_MAX_DOSSIER_RELATIONS = 6
INSPECT_MAX_SENSES = 5
INSPECT_MAX_PHRASES = 5
INSPECT_MAX_RELATIONS = 8
INSPECT_MAX_EXAMPLE_ZH_SCALARS = 200
INSPECT_MAX_EXAMPLE_EN_SCALARS = 360
INSPECT_MAX_DIALOGUE_ZH_SCALARS = 140
INSPECT_MAX_DIALOGUE_EN_SCALARS = 220
INSPECT_MAX_RESPONSE_BYTES = 16 * 1024

_ENTITY_LOOKUP_LIMIT = 8
_CONTEXT_KEY_LIMIT = 16
_PHRASE_RANGE_LIMIT = 16
_EXACT_EXAMPLE_LIMIT = 6
_FTS_EXAMPLE_LIMIT = 24
_MAX_EXAMPLE_TEXT_SCALARS = 600
_EXCERPT_TOKEN_RE = re.compile(r"[a-z0-9]+|[\u3400-\u9fff]+")

# Core produces three provenance states; clients may overlay "user_confirmed".
KnowledgeProvenance = Literal[
    "official_confirmed",
    "retrieval_candidate",
    "unrecorded_model",
]
KnowledgeInspectStatus = Literal["available", "corpus_free", "unavailable"]
InspectDirection = Literal["en", "zh"]


@dataclass(frozen=True)
class InspectDictionaryMeta:
    """Dictionary identity and provenance metadata attached to an official hit."""

    revision: str
    schema_version: str | None
    source_commit: str | None
    source_game_version: str | None


@dataclass(frozen=True)
class InspectOfficialMatch:
    """Exact official dictionary entry across localized surfaces."""

    zh: str
    en: str
    ja: str | None
    ko: str | None
    category: str
    dictionary: InspectDictionaryMeta


@dataclass(frozen=True)
class InspectDossierRelation:
    """One typed relation stored on an archive dossier card."""

    relation_type: str
    target: str
    label_zh: str
    label_en: str


@dataclass(frozen=True)
class InspectDossier:
    """One bounded entity dossier card from ``kb_dossiers``."""

    card_id: str
    entity_id: str
    entity_type: str
    field_role: str
    zh: str
    zh_hant: str
    en: str
    pronoun: str
    summary: str
    relations: tuple[InspectDossierRelation, ...] = ()


@dataclass(frozen=True)
class InspectSense:
    """One disambiguation sense from ``kb_senses``."""

    surface: str
    en_norm: str
    field_role: str
    key_family: str
    occurrence_count: int
    is_multi_translation: bool
    is_multi_role: bool


@dataclass(frozen=True)
class InspectPhrase:
    """One verified compound phrase pair from ``kb_phrases``."""

    phrase_zh: str
    phrase_en: str
    support: int
    dice: float
    pmi: float


@dataclass(frozen=True)
class InspectRelation:
    """One 1-hop typed relation from ``kb_relations``."""

    relation_type: str
    direction: Literal["outgoing", "incoming"]
    related_entity_id: str
    related_zh: str
    related_en: str
    source_file: str


@dataclass(frozen=True)
class InspectDialogueInfo:
    """Optional speaker and neighboring dialogue context for one example."""

    state_key: str
    speaker_zh: str | None = None
    speaker_en: str | None = None
    previous_zh: str | None = None
    previous_en: str | None = None
    following_zh: str | None = None
    following_en: str | None = None


@dataclass(frozen=True)
class InspectExample:
    """One official bilingual example from ``parallel_text`` (+ optional dialogue)."""

    text_key: str
    zh: str
    en: str
    match_kind: Literal["exact", "linked", "fts"]
    dialogue: InspectDialogueInfo | None = None


@dataclass(frozen=True)
class KnowledgeInspectResult:
    """Full zero-LLM inspection outcome before wire-level byte bounding."""

    surface: str
    provenance: KnowledgeProvenance | None
    provenance_reason: str
    knowledge_status: KnowledgeInspectStatus
    knowledge_revision: str | None
    official: InspectOfficialMatch | None
    dossiers: tuple[InspectDossier, ...] = ()
    senses: tuple[InspectSense, ...] = ()
    phrases: tuple[InspectPhrase, ...] = ()
    relations: tuple[InspectRelation, ...] = ()
    examples: tuple[InspectExample, ...] = ()
    examples_available: bool = False


def _has_isolated_surrogate_or_nul(value: str) -> bool:
    return "\x00" in value or any("\ud800" <= ch <= "\udfff" for ch in value)


def _cap_text(value: str, limit: int) -> str:
    cleaned = value.strip()
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[:limit].rstrip()


def _clean_example_text(raw: str, limit: int) -> str:
    return _cap_text(strip_markup(raw), limit)


def _dictionary_identity(service: TermService) -> DictionaryIdentity:
    getter = getattr(service, "dictionary_identity", None)
    if callable(getter):
        return getter()
    snapshot = service.review_snapshot()
    return DictionaryIdentity(
        revision=dictionary_revision(snapshot.entries),
        schema_version=snapshot.metadata.get("schema_version"),
        source_commit=snapshot.metadata.get("source_commit"),
        source_game_version=snapshot.metadata.get("source_game_version"),
        term_count=snapshot.term_count,
    )


def _lookup_official_match(
    service: TermService,
    surface: str,
    *,
    direction: InspectDirection | None,
    identity: DictionaryIdentity,
) -> InspectOfficialMatch | None:
    dict_meta = InspectDictionaryMeta(
        revision=identity.revision,
        schema_version=identity.schema_version,
        source_commit=identity.source_commit,
        source_game_version=identity.source_game_version,
    )
    source_lang: InspectDirection | None = (
        "zh" if direction == "en" else "en" if direction == "zh" else None
    )
    entry = preferred_exact_entry(service, surface, source_lang=source_lang)
    if source_lang is not None:
        lang_order: tuple[LocalizedSourceLang, ...] = (source_lang,)
    elif has_cjk(surface):
        lang_order = ("zh", "en", "ja", "ko")
    else:
        lang_order = ("en", "zh", "ja", "ko")

    localized_probe = getattr(service, "localized_terms_available", None)
    if callable(localized_probe) and localized_probe():
        for language in lang_order:
            try:
                rows = service.lookup_localized(surface, language)
            except (LocalizedTermsUnavailableError, sqlite3.Error, ValueError):
                break
            for hit in rows:
                # The first localized row may be a short UI tag or a synthesized
                # item base. Never attach its translations to another meaning.
                if entry and (hit.zh, hit.en, hit.category) != (entry.zh, entry.en, entry.category):
                    continue
                return InspectOfficialMatch(
                    zh=hit.zh,
                    en=hit.en,
                    ja=hit.ja,
                    ko=hit.ko,
                    category=hit.category,
                    dictionary=dict_meta,
                )
            if rows:
                break

    if entry is None:
        return None
    return InspectOfficialMatch(
        zh=str(entry.zh),
        en=str(entry.en),
        ja=None,
        ko=None,
        category=str(entry.category),
        dictionary=dict_meta,
    )


def _lookup_entity_ids(
    conn: sqlite3.Connection,
    surfaces: Sequence[str],
    official: InspectOfficialMatch | None = None,
) -> tuple[str, ...]:
    norms = tuple(
        dict.fromkeys(n for s in surfaces if (n := normalize_text(s)))
    )
    if not norms:
        return ()
    placeholders = ",".join("?" for _ in norms)
    # A localized selection can identify a pair even when neither name is unique.
    pair = (normalize_text(official.zh), normalize_text(official.en)) if official else (None, None)
    entity_ids: list[str] = []
    seen: set[str] = set()
    rows = conn.execute(
        f"SELECT entity_id FROM kb_entities "
        f"WHERE zh_norm IN ({placeholders}) OR en_norm IN ({placeholders}) "
        "OR (zh_norm = ? AND en_norm = ?) "
        f"ORDER BY entity_id LIMIT ?",
        [*norms, *norms, *pair, _ENTITY_LOOKUP_LIMIT],
    ).fetchall()
    for row in rows:
        eid = str(row["entity_id"])
        if eid not in seen:
            seen.add(eid)
            entity_ids.append(eid)
            if len(entity_ids) >= INSPECT_MAX_ENTITY_IDS:
                return tuple(entity_ids)
    alias_rows = conn.execute(
        f"SELECT entity_id FROM kb_aliases "
        f"WHERE alias_norm IN ({placeholders}) "
        f"ORDER BY entity_id LIMIT ?",
        [*norms, _ENTITY_LOOKUP_LIMIT],
    ).fetchall()
    for row in alias_rows:
        eid = str(row["entity_id"])
        if eid not in seen:
            seen.add(eid)
            entity_ids.append(eid)
            if len(entity_ids) >= INSPECT_MAX_ENTITY_IDS:
                break
    return tuple(entity_ids)


def _lookup_dossiers(
    conn: sqlite3.Connection,
    entity_ids: Sequence[str],
    surface: str,
    schema_names: set[str],
) -> tuple[InspectDossier, ...]:
    # Plot titles bypass translation entities. Older artifacts lack these
    # partial indexes and still resolve titles through their entity rows.
    ids = set(entity_ids)
    for lang in ("zh", "hant", "en"):
        if f"idx_kb_plot_{lang}" not in schema_names:
            continue
        collation = " COLLATE NOCASE" if lang == "en" else ""
        ids.update(
            str(row[0]) for row in conn.execute(
                f"SELECT entity_id FROM kb_dossiers INDEXED BY idx_kb_plot_{lang} "
                f"WHERE entity_type = 'plot_quest' AND name_{lang}{collation} = ? "
                "ORDER BY card_id LIMIT ?",
                (surface, INSPECT_MAX_DOSSIERS),
            )
        )
    if not ids:
        return ()
    placeholders = ",".join("?" for _ in ids)
    rows = conn.execute(
        "SELECT card_id, entity_id, entity_type, field_role, name_zh, "
        "name_hant, name_en, pronoun, relations_json, summary "
        f"FROM kb_dossiers WHERE entity_id IN ({placeholders}) "
        "ORDER BY card_id LIMIT ?",
        [*ids, INSPECT_MAX_DOSSIERS],
    ).fetchall()
    dossiers: list[InspectDossier] = []
    for row in rows:
        rels = tuple(
            InspectDossierRelation(
                relation_type=rel.relation_type,
                target=rel.target,
                label_zh=rel.label_zh,
                label_en=rel.label_en,
            )
            for rel in parse_dossier_relations(
                row["relations_json"], limit=INSPECT_MAX_DOSSIER_RELATIONS
            )
        )
        dossiers.append(
            InspectDossier(
                card_id=str(row["card_id"]),
                entity_id=str(row["entity_id"]),
                entity_type=str(row["entity_type"]),
                field_role=str(row["field_role"]),
                zh=str(row["name_zh"]),
                zh_hant=str(row["name_hant"]),
                en=str(row["name_en"]),
                pronoun=str(row["pronoun"]),
                summary=_cap_text(str(row["summary"]), INSPECT_MAX_SUMMARY_SCALARS),
                relations=rels,
            )
        )
    return tuple(dossiers)


def _lookup_senses(
    conn: sqlite3.Connection,
    zh_keys: Sequence[str],
) -> tuple[InspectSense, ...]:
    keys = tuple(dict.fromkeys(k for k in zh_keys if k))
    if not keys:
        return ()
    placeholders = ",".join("?" for _ in keys)
    rows = conn.execute(
        "SELECT surface_zh, en_norm, field_role, key_family, occurrence_count, "
        "is_multi_translation, is_multi_role "
        f"FROM kb_senses WHERE surface_zh IN ({placeholders}) "
        # Show each rendering once before spending the remaining slots on
        # further roles or tables. Each count still describes its own row.
        "ORDER BY ROW_NUMBER() OVER (PARTITION BY surface_zh, en_norm "
        "ORDER BY occurrence_count DESC, field_role, key_family), "
        "occurrence_count DESC, en_norm, field_role, key_family, surface_zh LIMIT ?",
        [*keys, INSPECT_MAX_SENSES],
    ).fetchall()
    return tuple(
        InspectSense(
            surface=str(row["surface_zh"]),
            en_norm=str(row["en_norm"]),
            field_role=str(row["field_role"]),
            key_family=str(row["key_family"]),
            occurrence_count=int(row["occurrence_count"]),
            is_multi_translation=bool(row["is_multi_translation"]),
            is_multi_role=bool(row["is_multi_role"]),
        )
        for row in rows
    )


def _prefix_upper_bound(prefix: str) -> str | None:
    if not prefix:
        return None
    last = ord(prefix[-1])
    if last >= 0x10FFFF:
        return None
    return prefix[:-1] + chr(last + 1)


def _lookup_phrases(
    conn: sqlite3.Connection,
    zh_keys: Sequence[str],
    en_key: str = "",
) -> tuple[InspectPhrase, ...]:
    """Use the Chinese primary key and, when available, the English NOCASE index."""
    keys = [(key, "phrase_zh") for key in dict.fromkeys(zh_keys) if key and has_cjk(key)]
    if en_key:
        # SQLite NOCASE folds ASCII only. Fold before incrementing the last
        # character so a prefix ending in Z has the correct exclusive bound.
        folded = re.sub("[A-Z]", lambda m: m[0].lower(), en_key)
        keys.append((folded, "phrase_en COLLATE NOCASE"))
    seen: set[tuple[str, str]] = set()
    collected: list[InspectPhrase] = []

    def _append_rows(rows: Sequence[sqlite3.Row]) -> None:
        for row in rows:
            pair = (str(row["phrase_zh"]), str(row["phrase_en"]))
            if pair in seen:
                continue
            seen.add(pair)
            collected.append(
                InspectPhrase(
                    phrase_zh=pair[0],
                    phrase_en=pair[1],
                    support=int(row["support"]),
                    dice=float(row["dice"]),
                    pmi=float(row["pmi"]),
                )
            )

    for key, column in keys:
        _append_rows(
            conn.execute(
                "SELECT phrase_zh, phrase_en, support, dice, pmi "
                f"FROM kb_phrases WHERE {column} = ? LIMIT ?",
                (key, _PHRASE_RANGE_LIMIT),
            ).fetchall()
        )
        if len(collected) >= INSPECT_MAX_PHRASES:
            continue
        upper = _prefix_upper_bound(key)
        if upper is not None:
            # The successor of @ in NOCASE order is [, since A-Z fold to a-z.
            if column != "phrase_zh" and upper.endswith("A"):
                upper = upper[:-1] + "["
            _append_rows(
                conn.execute(
                    "SELECT phrase_zh, phrase_en, support, dice, pmi "
                    f"FROM kb_phrases WHERE {column} >= ? AND {column} < ? LIMIT ?",
                    (key, upper, _PHRASE_RANGE_LIMIT),
                ).fetchall()
            )
    collected.sort(key=lambda item: (-item.support, -item.dice, item.phrase_zh, item.phrase_en))
    return tuple(collected[:INSPECT_MAX_PHRASES])


def _lookup_relations(
    conn: sqlite3.Connection,
    entity_ids: Sequence[str],
) -> tuple[InspectRelation, ...]:
    if not entity_ids:
        return ()
    out_branch = (
        "SELECT relation_type, 'outgoing' AS direction, 0 AS direction_rank, "
        "dst_entity_id AS related_entity_id, source_file, evidence_key, id AS tie_id "
        "FROM (SELECT relation_type, dst_entity_id, source_file, evidence_key, id "
        "FROM kb_relations WHERE src_entity_id = ? "
        "ORDER BY relation_type ASC, dst_entity_id ASC, evidence_key ASC LIMIT ?)"
    )
    in_branch = (
        "SELECT relation_type, 'incoming' AS direction, 1 AS direction_rank, "
        "src_entity_id AS related_entity_id, source_file, evidence_key, id AS tie_id "
        "FROM (SELECT relation_type, src_entity_id, source_file, evidence_key, id "
        "FROM kb_relations WHERE dst_entity_id = ? ORDER BY id ASC LIMIT ?)"
    )
    branches: list[str] = []
    params: list[object] = []
    for eid in entity_ids:
        branches.append(out_branch)
        params.extend((eid, INSPECT_MAX_RELATIONS))
        branches.append(in_branch)
        params.extend((eid, INSPECT_MAX_RELATIONS))
    sql = (
        "WITH bounded AS ("
        + " UNION ALL ".join(branches)
        + ") "
        "SELECT r.relation_type, r.direction, r.related_entity_id, "
        "e.zh AS related_zh, e.en AS related_en, r.source_file "
        "FROM bounded AS r "
        "JOIN kb_entities AS e ON e.entity_id = r.related_entity_id "
        "ORDER BY r.direction_rank ASC, r.relation_type ASC, "
        "r.related_entity_id ASC, r.tie_id ASC"
    )
    rows = conn.execute(sql, params).fetchall()
    results: list[InspectRelation] = []
    seen: set[tuple[str, str, str]] = set()
    for row in rows:
        rel_type = str(row["relation_type"])
        direction: Literal["outgoing", "incoming"] = (
            "outgoing" if str(row["direction"]) == "outgoing" else "incoming"
        )
        related_id = str(row["related_entity_id"])
        key = (rel_type, direction, related_id)
        if key in seen:
            continue
        seen.add(key)
        results.append(
            InspectRelation(
                relation_type=rel_type,
                direction=direction,
                related_entity_id=related_id,
                related_zh=str(row["related_zh"]),
                related_en=str(row["related_en"]),
                source_file=str(row["source_file"]),
            )
        )
        if len(results) >= INSPECT_MAX_RELATIONS:
            break
    return tuple(results)


def _excerpt_units(text: str) -> set[str]:
    units: set[str] = set()
    for token in _EXCERPT_TOKEN_RE.findall(text.casefold()):
        if token.isascii():
            units.add(token)
        else:
            for idx in range(max(1, len(token) - 1)):
                units.add(token[idx : idx + 2])
    return units


def _lookup_examples(
    conn: sqlite3.Connection,
    *,
    surfaces: Sequence[str],
    entity_ids: Sequence[str],
    has_fts: bool,
    has_dialogue: bool,
    context_excerpt: str | None,
    limit: int,
) -> tuple[InspectExample, ...]:
    if limit <= 0:
        return ()
    candidates: list[tuple[int, int, str, str, str, Literal["exact", "linked", "fts"]]] = []
    seen_keys: set[str] = set()
    deduped_surfaces = tuple(dict.fromkeys(s for s in surfaces if s))

    # 1. Exact indexed match on parallel_text.zh / parallel_text.en.
    for term in deduped_surfaces[:4]:
        col = "zh" if has_cjk(term) else "en"
        rows = conn.execute(
            f"SELECT id, text_key, zh, en FROM parallel_text "
            f"WHERE {col} = ? ORDER BY id LIMIT ?",
            (term, _EXACT_EXAMPLE_LIMIT),
        ).fetchall()
        for row in rows:
            text_key = str(row["text_key"])
            if text_key in seen_keys:
                continue
            seen_keys.add(text_key)
            candidates.append(
                (0, int(row["id"]), text_key, str(row["zh"]), str(row["en"]), "exact")
            )

    # 2. Linked contexts from kb_contexts (works for 1- and 2-char CJK terms too).
    if entity_ids:
        placeholders = ",".join("?" for _ in entity_ids)
        ctx_keys = [
            str(row["text_key"])
            for row in conn.execute(
                f"SELECT DISTINCT text_key FROM kb_contexts "
                f"WHERE entity_id IN ({placeholders}) "
                f"ORDER BY text_key LIMIT ?",
                [*entity_ids, _CONTEXT_KEY_LIMIT],
            ).fetchall()
            if str(row["text_key"]) not in seen_keys
        ]
        if ctx_keys:
            key_marks = ",".join("?" for _ in ctx_keys)
            rows = conn.execute(
                f"SELECT id, text_key, zh, en FROM parallel_text "
                f"WHERE text_key IN ({key_marks}) ORDER BY id LIMIT ?",
                [*ctx_keys, _CONTEXT_KEY_LIMIT],
            ).fetchall()
            for row in rows:
                text_key = str(row["text_key"])
                if text_key in seen_keys:
                    continue
                seen_keys.add(text_key)
                candidates.append(
                    (1, int(row["id"]), text_key, str(row["zh"]), str(row["en"]), "linked")
                )

    # 3. Trigram FTS5 search for terms with >= 3 Unicode scalars.
    if has_fts:
        for term in deduped_surfaces[:2]:
            if len(term) < 3:
                continue
            try:
                rows = conn.execute(
                    "SELECT id, text_key, zh, en FROM parallel_text "
                    "WHERE id IN ("
                    "SELECT rowid FROM parallel_fts WHERE parallel_fts MATCH ? LIMIT ?"
                    ") ORDER BY id",
                    (quote_fts5_phrase(term), _FTS_EXAMPLE_LIMIT),
                ).fetchall()
            except sqlite3.Error:
                continue
            for row in rows:
                text_key = str(row["text_key"])
                if text_key in seen_keys:
                    continue
                seen_keys.add(text_key)
                candidates.append(
                    (2, int(row["id"]), text_key, str(row["zh"]), str(row["en"]), "fts")
                )

    if not candidates:
        return ()

    excerpt_units = _excerpt_units(context_excerpt) if context_excerpt else set()
    cleaned: list[
        tuple[int, int, int, int, str, str, str, Literal["exact", "linked", "fts"]]
    ] = []
    seen_pairs: set[tuple[str, str]] = set()
    for tier, row_id, text_key, raw_zh, raw_en, kind in candidates:
        if len(raw_zh) > _MAX_EXAMPLE_TEXT_SCALARS or len(raw_en) > _MAX_EXAMPLE_TEXT_SCALARS:
            continue
        zh = _clean_example_text(raw_zh, INSPECT_MAX_EXAMPLE_ZH_SCALARS)
        en = _clean_example_text(raw_en, INSPECT_MAX_EXAMPLE_EN_SCALARS)
        if not zh or not en or (zh, en) in seen_pairs:
            continue
        seen_pairs.add((zh, en))
        overlap = (
            len(excerpt_units & (_excerpt_units(zh) | _excerpt_units(en)))
            if excerpt_units
            else 0
        )
        cleaned.append((tier, -overlap, len(zh) + len(en), row_id, text_key, zh, en, kind))

    cleaned.sort(key=lambda item: (item[0], item[1], item[2], item[3]))
    selected = cleaned[:limit]
    if not selected:
        return ()

    dialogue_by_key: dict[str, InspectDialogueInfo] = {}
    if has_dialogue:
        try:
            for key, ctx in dialogue_contexts(
                conn,
                [item[4] for item in selected],
                limit=max(limit * 4, 8),
            ):
                if key in dialogue_by_key:
                    continue
                dialogue_by_key[key] = InspectDialogueInfo(
                    state_key=_cap_text(ctx.state_key, 80),
                    speaker_zh=(
                        _clean_example_text(ctx.speaker.zh, 60)
                        if ctx.speaker is not None
                        else None
                    ),
                    speaker_en=(
                        _clean_example_text(ctx.speaker.en, 80)
                        if ctx.speaker is not None
                        else None
                    ),
                    previous_zh=(
                        _clean_example_text(ctx.previous.zh, INSPECT_MAX_DIALOGUE_ZH_SCALARS)
                        if ctx.previous is not None
                        else None
                    ),
                    previous_en=(
                        _clean_example_text(ctx.previous.en, INSPECT_MAX_DIALOGUE_EN_SCALARS)
                        if ctx.previous is not None
                        else None
                    ),
                    following_zh=(
                        _clean_example_text(ctx.following.zh, INSPECT_MAX_DIALOGUE_ZH_SCALARS)
                        if ctx.following is not None
                        else None
                    ),
                    following_en=(
                        _clean_example_text(ctx.following.en, INSPECT_MAX_DIALOGUE_EN_SCALARS)
                        if ctx.following is not None
                        else None
                    ),
                )
        except sqlite3.Error:
            dialogue_by_key = {}

    return tuple(
        InspectExample(
            text_key=text_key,
            zh=zh,
            en=en,
            match_kind=kind,
            dialogue=dialogue_by_key.get(text_key),
        )
        for _tier, _neg_ov, _length, _row_id, text_key, zh, en, kind in selected
    )


def _derive_provenance(
    *,
    official: InspectOfficialMatch | None,
    has_kb_evidence: bool,
    knowledge_status: KnowledgeInspectStatus,
    matched_entity_only: bool = False,
) -> tuple[KnowledgeProvenance | None, str]:
    if official is not None:
        return (
            "official_confirmed",
            "Exact match in official terms dictionary.",
        )
    if has_kb_evidence:
        return (
            "retrieval_candidate",
            (
                "Matched entity or alias in companion knowledge base without an exact official term entry."
                if matched_entity_only
                else "Matched in companion knowledge base without an exact official term entry."
            ),
        )
    if knowledge_status == "unavailable":
        return (
            None,
            "No exact official term match; companion knowledge base is unavailable.",
        )
    return (
        "unrecorded_model",
        "No exact official term or companion knowledge base entry found.",
    )


def inspect_knowledge(
    service: TermService,
    knowledge_runtime: KnowledgeRuntime | None,
    surface: str,
    *,
    direction: InspectDirection | None = None,
    context_excerpt: str | None = None,
    include_examples: bool = True,
    limit: int = INSPECT_DEFAULT_EXAMPLES,
) -> KnowledgeInspectResult:
    """Inspect official term, dossier, sense, phrase, relation, and example evidence.

    Zero LLM calls, zero full-table scans, zero persistent caches. When
    ``knowledge.db`` is missing, mismatched, unreadable, or corpus-free, this
    returns a structured result with ``knowledge_status`` set to
    ``"unavailable"`` or ``"corpus_free"`` and ``examples_available=False``
    instead of raising.
    """
    cleaned_surface = (surface or "").strip()
    if not cleaned_surface or len(cleaned_surface) > INSPECT_MAX_SURFACE_SCALARS:
        raise ValueError(
            f"surface must be between 1 and {INSPECT_MAX_SURFACE_SCALARS} characters"
        )
    if _has_isolated_surrogate_or_nul(cleaned_surface):
        raise ValueError("surface contains an isolated surrogate or NUL")
    if direction not in (None, "en", "zh"):
        raise ValueError("direction must be 'en', 'zh', or null")
    cleaned_excerpt: str | None = None
    if context_excerpt is not None:
        if len(context_excerpt) > INSPECT_MAX_CONTEXT_EXCERPT_SCALARS:
            raise ValueError(
                f"context_excerpt must be at most {INSPECT_MAX_CONTEXT_EXCERPT_SCALARS} characters"
            )
        if _has_isolated_surrogate_or_nul(context_excerpt):
            raise ValueError("context_excerpt contains an isolated surrogate or NUL")
        cleaned_excerpt = context_excerpt.strip() or None
    if (
        not isinstance(limit, int)
        or isinstance(limit, bool)
        or not INSPECT_MIN_EXAMPLES <= limit <= INSPECT_MAX_EXAMPLES
    ):
        raise ValueError(
            f"limit must be between {INSPECT_MIN_EXAMPLES} and {INSPECT_MAX_EXAMPLES}"
        )

    identity = _dictionary_identity(service)
    official = _lookup_official_match(
        service, cleaned_surface, direction=direction, identity=identity
    )

    knowledge_status: KnowledgeInspectStatus = "unavailable"
    knowledge_revision: str | None = None
    entity_ids: tuple[str, ...] = ()
    dossiers: tuple[InspectDossier, ...] = ()
    senses: tuple[InspectSense, ...] = ()
    phrases: tuple[InspectPhrase, ...] = ()
    relations: tuple[InspectRelation, ...] = ()
    examples: tuple[InspectExample, ...] = ()
    examples_available = False

    lookup_surfaces: list[str] = [cleaned_surface]
    zh_keys: list[str] = []
    if has_cjk(cleaned_surface):
        zh_keys.append(cleaned_surface)
    if official is not None:
        # The selected spelling may have multiple senses. Do not fan out
        # through a translation that doubles as another entity's name.
        # The same name with or without its title marks is still one sense.
        marks = "「」『』【】《》"
        for name in (official.zh, official.en):
            if name and name not in lookup_surfaces and all(
                entry.en == official.en and entry.zh.strip(marks) == official.zh.strip(marks)
                for entry in service.exact_entries(normalize_text(name))
            ):
                lookup_surfaces.append(name)
        if official.zh and official.zh not in zh_keys:
            zh_keys.append(official.zh)

    if knowledge_runtime is not None and knowledge_runtime.path is not None:
        kb_status = knowledge_runtime.status(service)
        if kb_status.available:
            try:
                with closing(connect_knowledge_db_read_only(knowledge_runtime.path)) as conn:
                    meta_row = conn.execute(
                        "SELECT value FROM kb_metadata WHERE key = 'terms_db_revision'"
                    ).fetchone()
                    if (
                        meta_row is not None
                        and str(meta_row["value"]) == identity.revision
                    ):
                        knowledge_revision = kb_status.knowledge_revision
                        schema_names = {
                            str(row["name"])
                            for row in conn.execute(
                                "SELECT name FROM sqlite_master WHERE type = 'table' OR "
                                "(type = 'index' AND name IN ('idx_kb_phrases_en', "
                                "'idx_kb_plot_zh', 'idx_kb_plot_hant', 'idx_kb_plot_en'))"
                            ).fetchall()
                        }
                        has_structured = EXPECTED_KB_STRUCTURED_TABLES <= schema_names
                        has_parallel = EXPECTED_KB_PARALLEL_TABLES <= schema_names
                        has_dialogue = "dialogue_occurrence" in schema_names and has_parallel
                        corpus_has_rows = False
                        if has_parallel:
                            corpus_has_rows = (
                                conn.execute(
                                    "SELECT 1 FROM parallel_text LIMIT 1"
                                ).fetchone()
                                is not None
                            )
                        knowledge_status = (
                            "available" if corpus_has_rows else "corpus_free"
                        )
                        examples_available = corpus_has_rows

                        entity_ids = _lookup_entity_ids(conn, lookup_surfaces, official)
                        if not entity_ids and official is None:
                            # A selection from typeset prose can still find a card.
                            # Never promote the alternate spelling to an official match.
                            spelling = re.sub(
                                r"(?<=\w)['’](?=\w)",
                                "'" if "’" in cleaned_surface else "’",
                                cleaned_surface,
                            )
                            if spelling != cleaned_surface:
                                entity_ids = _lookup_entity_ids(conn, [spelling])
                        if has_structured:
                            dossiers = _lookup_dossiers(conn, entity_ids, cleaned_surface, schema_names)
                            senses = _lookup_senses(conn, zh_keys)
                            phrases = _lookup_phrases(
                                conn, zh_keys,
                                cleaned_surface if "idx_kb_phrases_en" in schema_names
                                and not has_cjk(cleaned_surface) else "",
                            )
                        relations = _lookup_relations(conn, entity_ids)
                        if include_examples and corpus_has_rows:
                            examples = _lookup_examples(
                                conn,
                                surfaces=lookup_surfaces,
                                entity_ids=entity_ids,
                                has_fts=has_parallel,
                                has_dialogue=has_dialogue,
                                context_excerpt=cleaned_excerpt,
                                limit=limit,
                            )
            except (KnowledgeBaseError, sqlite3.Error, OSError):
                knowledge_status = "unavailable"
                knowledge_revision = None
                entity_ids = ()
                dossiers = ()
                senses = ()
                phrases = ()
                relations = ()
                examples = ()
                examples_available = False

    has_detail_evidence = bool(dossiers or senses or phrases or relations or examples)
    has_kb_evidence = bool(entity_ids) or has_detail_evidence
    provenance, provenance_reason = _derive_provenance(
        official=official,
        has_kb_evidence=has_kb_evidence,
        knowledge_status=knowledge_status,
        matched_entity_only=bool(entity_ids) and not has_detail_evidence,
    )
    return KnowledgeInspectResult(
        surface=cleaned_surface,
        provenance=provenance,
        provenance_reason=provenance_reason,
        knowledge_status=knowledge_status,
        knowledge_revision=knowledge_revision,
        official=official,
        dossiers=dossiers,
        senses=senses,
        phrases=phrases,
        relations=relations,
        examples=examples,
        examples_available=examples_available,
    )
