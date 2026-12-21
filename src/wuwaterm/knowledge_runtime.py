"""Read-only runtime lifecycle, revision checks, and query helpers for ``knowledge.db``.

This module sits in ``DOMAIN_CORE`` (storage-coupled, forbidden to ``PURE_MATCHING``)
so ``sentence``, ``application``, and indirectly ``wuwaterm_api`` share one
thread-safe, fail-closed implementation for companion knowledge-base validation
and read-only queries without leaking local filesystem paths into logs or errors.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import sqlite3
import stat
import threading
import time
from collections.abc import Callable, Collection, Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Literal

from .parallel_example import ParallelExample
from .domain_knowledge import (
    DEFAULT_MAX_CANDIDATES,
    DEFAULT_MAX_SCALARS,
    DomainKnowledgeCandidate,
    KnowledgeDecisionReason as KnowledgeDecisionReason,
    StructuredEntityFact,
    is_homograph_risk_surface,
)
from .knowledge_db import (
    DEFAULT_MAX_CONTEXT_EN_SCALARS as DEFAULT_MAX_CONTEXT_EN_SCALARS,
    DEFAULT_MAX_CONTEXT_ZH_SCALARS as DEFAULT_MAX_CONTEXT_ZH_SCALARS,
    DEFAULT_MAX_CONTEXTS_PER_HIT as DEFAULT_MAX_CONTEXTS_PER_HIT,
    DEFAULT_MAX_RELATIONS_PER_HIT as DEFAULT_MAX_RELATIONS_PER_HIT,
    KnowledgeBaseError,
    KnowledgeBaseReader,
    KnowledgeBaseRevisionMismatchError,
    KnowledgeContextSnippet as KnowledgeContextSnippet,
    KnowledgeEvidenceKind as KnowledgeEvidenceKind,
    KnowledgeMatchReason as KnowledgeMatchReason,
    KnowledgeQueryHit as KnowledgeQueryHit,
    KnowledgeRelationDirection as KnowledgeRelationDirection,
    KnowledgeRelationEvidence as KnowledgeRelationEvidence,
    KnowledgeSense as KnowledgeSense,
    KnowledgePhrase as KnowledgePhrase,
    KnowledgeDossier as KnowledgeDossier,
    KnowledgeSourceProvenance as KnowledgeSourceProvenance,
    NegativeShield as NegativeShield,
    SurfacePrior as SurfacePrior,
    kb_builder_identity_mismatches,
)
from .lookup import TermService


LOGGER = logging.getLogger(__name__)

KnowledgeStatusReason = Literal[
    "ok",
    "unconfigured",
    "missing",
    "revision_mismatch",
    "unreadable",
    "terms_unavailable",
]
KnowledgeQueryMode = Literal["lexical", "hybrid"]

_HASH_CHUNK_BYTES = 64 * 1024
_QUERY_MAX_TOP_K = 10
_OPEN_RETRY_LIMIT = 4
# A failed query is evidence that this exact artifact could not be read at that
# moment, not proof that it never can be. SQLite reports a lock held by another
# process, a full disk and a corrupt page through the same exception family, so
# latching the artifact permanently turned one busy moment into a process that
# stayed in dictionary-only mode until it restarted. It is retried after a
# cooldown instead: the first retry comes soon, consecutive failures double the
# interval up to the cap, and a genuinely broken file is then re-validated at
# the cap. Throttling is the point, so the artifact is never re-opened (and,
# while its stat stays the same, never re-hashed) more often than the cooldown
# allows — a retry loop without it would walk the whole file per request.
_FAILURE_COOLDOWN_SECONDS = 5.0
_FAILURE_COOLDOWN_MAX_SECONDS = 60.0


class KnowledgeUnavailableError(RuntimeError):
    """Raised when the companion ``knowledge.db`` is unconfigured or unusable.

    Messages never contain local filesystem paths or raw SQLite error text.
    """


@dataclass(frozen=True)
class KnowledgeBaseStatus:
    """Validated runtime availability of the companion ``knowledge.db``."""

    available: bool
    knowledge_revision: str | None = None
    terms_db_revision: str | None = None
    reason: KnowledgeStatusReason = "unconfigured"
    # Builder-identity drift found when the cached reader was opened, from the
    # one comparison in ``kb_builder_identity_mismatches``. Non-empty only
    # while available: a drifted artifact stays readable (see the stale
    # warning in ``_resolve_reader_locked``), so a caller that must rebuild
    # on an explicit update reads the drift here instead of re-opening the
    # artifact or reaching into the reader.
    builder_mismatches: tuple[tuple[str, str, str], ...] = ()


@dataclass
class KnowledgeReadScope:
    """Bind passages to one revision without holding a reader across model calls."""

    cache_revision: str | None = None
    passage_revision: str | None = None
    cacheable: bool = True

    @contextmanager
    def track(self) -> Iterator[None]:
        token = _read_scope.set(self)
        try:
            yield
        finally:
            _read_scope.reset(token)


_read_scope: ContextVar[KnowledgeReadScope | None] = ContextVar(
    "knowledge_read_scope", default=None
)


@dataclass(frozen=True)
class DomainKnowledgeCandidatesResult:
    """Soft prompt candidates paired with the exact KB revision read under lock."""

    candidates: tuple[DomainKnowledgeCandidate, ...] = ()
    knowledge_revision: str | None = None
    parallel_examples: tuple[ParallelExample, ...] = ()
    # Bounded v6 archive/sense hints read in the same snapshot as the
    # candidates. They never enter ``candidates`` and default to empty, so a
    # v5 artifact or an old caller is unchanged.
    structured_facts: tuple[StructuredEntityFact, ...] = ()


@dataclass(frozen=True)
class DomainKnowledgeQueryResult:
    """Read-only response for ``POST /v1/knowledge/query`` and application callers."""

    knowledge_revision: str
    mode_used: KnowledgeQueryMode
    source_provenance: KnowledgeSourceProvenance
    hits: tuple[KnowledgeQueryHit, ...] = ()
    abstained: bool = False
    decision_reason: KnowledgeDecisionReason = "matched"


def _cap_context_text(value: str, max_scalars: int) -> tuple[str, bool]:
    """Scalar-cap one context text the way the wire projection always has.

    Overlong text is cut at ``max_scalars`` Unicode scalars and right-stripped;
    the flag reports whether the cut happened so the caller can OR it into the
    snippet's own ``truncated`` flag. Shorter text passes through unchanged.
    """
    if len(value) > max_scalars:
        return value[:max_scalars].rstrip(), True
    return value, False


def project_knowledge_query_result(
    result: DomainKnowledgeQueryResult, *, request_id: str
) -> dict[str, Any]:
    """Project one knowledge query result onto plain dicts and scalars.

    The single projection shared by every consumer of a
    ``DomainKnowledgeQueryResult``: source provenance, per-hit match reason
    (channels, matched spans, graph anchors copied verbatim), contexts capped
    to ``DEFAULT_MAX_CONTEXTS_PER_HIT`` with zh/en scalar caps and the
    ``truncated`` flag OR-ed with each cap's own cut, and relations capped to
    ``DEFAULT_MAX_RELATIONS_PER_HIT``. No HTTP, pydantic or byte-budget logic
    lives here — callers that serialize onto a wire (the API's 48 KiB staged
    trim) layer their own ceiling on top of this shape. Hit order, scores and
    every legacy field pass through untouched, and hits are never dropped.
    """
    prov = result.source_provenance
    hits: list[dict[str, Any]] = []
    for item in result.hits:
        contexts: list[dict[str, Any]] = []
        for ctx in item.contexts[:DEFAULT_MAX_CONTEXTS_PER_HIT]:
            zh_text, zh_trunc = _cap_context_text(
                ctx.zh_text, DEFAULT_MAX_CONTEXT_ZH_SCALARS
            )
            en_text, en_trunc = _cap_context_text(
                ctx.en_text, DEFAULT_MAX_CONTEXT_EN_SCALARS
            )
            contexts.append(
                {
                    "context_kind": ctx.context_kind,
                    "source_file": ctx.source_file,
                    "text_key": ctx.text_key,
                    "zh_text": zh_text,
                    "en_text": en_text,
                    "truncated": ctx.truncated or zh_trunc or en_trunc,
                }
            )
        relations: list[dict[str, Any]] = [
            {
                "relation_type": rel.relation_type,
                "direction": rel.direction,
                "related_entity_id": rel.related_entity_id,
                "related_zh": rel.related_zh,
                "related_en": rel.related_en,
                "source_file": rel.source_file,
                "evidence_key": rel.evidence_key,
            }
            for rel in item.relations[:DEFAULT_MAX_RELATIONS_PER_HIT]
        ]
        reason = item.match_reason
        hits.append(
            {
                "entity_id": item.entity_id,
                "source_surface": item.source_surface,
                "zh": item.zh,
                "en": item.en,
                "entity_type": item.entity_type,
                "trust_tier": item.trust_tier,
                "retrieval_channel": item.retrieval_channel,
                "score": item.score,
                "context_gloss": item.context_gloss,
                "source_file": item.source_file,
                "source_id": item.source_id,
                "match_reason": {
                    "primary_channel": reason.primary_channel,
                    "channels": list(reason.channels),
                    "evidence_kind": reason.evidence_kind,
                    "matched_spans": [
                        {"start": start, "end": end}
                        for start, end in reason.matched_spans
                    ],
                    "graph_boosted": reason.graph_boosted,
                    "anchor_entity_ids": list(reason.anchor_entity_ids),
                },
                "contexts": contexts,
                "relations": relations,
                "lock_eligible": False,
            }
        )
    return {
        "request_id": request_id,
        "knowledge_revision": result.knowledge_revision,
        "mode_used": result.mode_used,
        "source_provenance": {
            "source_profile": prov.source_profile,
            "source_commit": prov.source_commit,
            "source_game_version": prov.source_game_version,
            "source_resource_version": prov.source_resource_version,
            "source_changelist": prov.source_changelist,
            "terms_db_revision": prov.terms_db_revision,
        },
        "hits": hits,
        "abstained": result.abstained,
        "decision_reason": result.decision_reason,
    }


StatKey = tuple[int, int, int, int, int]


def _stat_key_from_result(st: os.stat_result) -> StatKey:
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def _object_identity(key: StatKey) -> tuple[int, int, int, int]:
    """The fields a path stat and an opened handle both report identically.

    ``st_ctime_ns`` is deliberately absent. On Windows it is a creation/change
    time that a path stat and an fstat of the same file can report differently
    - a stable difference, not a concurrent replacement - so including it made
    every open look like the file changed underneath the reader. The identity
    of the object is volume, file index, size and last write time; each source
    is still compared with its own full key (path before/after, handle
    before/after), which keeps both the change and the replacement checks.
    """
    dev, ino, size, mtime_ns, _ctime_ns = key
    return (dev, ino, size, mtime_ns)


def _failure_cooldown_seconds(streak: int) -> float:
    """Cooldown after ``streak`` consecutive failures: doubling, then capped."""
    return min(
        _FAILURE_COOLDOWN_SECONDS * float(2 ** max(streak - 1, 0)),
        _FAILURE_COOLDOWN_MAX_SECONDS,
    )


def _file_sha256_and_stat(
    path: Path,
) -> tuple[str, StatKey] | None:
    """Compute SHA-256 and stat identity from one opened file descriptor.

    Returns ``None`` if the underlying file stat changed while hashing so the
    caller can retry without producing a torn revision/reader pair.
    """
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        st_before = os.fstat(handle.fileno())
        if not stat.S_ISREG(st_before.st_mode):
            raise FileNotFoundError("not a regular file")
        before_key = _stat_key_from_result(st_before)
        while True:
            chunk = handle.read(_HASH_CHUNK_BYTES)
            if not chunk:
                break
            digest.update(chunk)
        st_after = os.fstat(handle.fileno())
        if _stat_key_from_result(st_after) != before_key:
            return None
    return digest.hexdigest(), before_key


# Bounded structured-knowledge enrichment. The v6 archive/mined tables are an
# optional layer on top of the lexical candidates; these caps keep one
# translation segment's enrichment to a fixed number of indexed reads.
_MAX_STRUCTURED_ENRICH_CANDIDATES = 6
# Only the candidate's own card is consumed. Its L3 relation targets arrive as
# short labels on that card, so expanding further would read rows no hint uses.
_MAX_DOSSIER_HOPS = 0
_MAX_DOSSIERS_PER_ENTITY = 8
_MAX_DOSSIER_FACTS = 3
_MAX_HINT_CHARS = 64
_MAX_SENSE_SURFACES = 6
_MAX_ANCHOR_SURFACES = 8
_MAX_PHRASE_CANDIDATES = 4
_EN_PHRASE_TOKEN_RE = re.compile(r"[A-Za-z0-9]+(?:['\u2019-][A-Za-z0-9]+)*")
_CJK_START = "\u3400"
_CJK_END = "\u9fff"

# ``(label for zh targets, label for en targets)`` per dossier field role.
# Only roles whose name is a short, self-contained fact are listed: story and
# lore roles stay out so a dossier can never inject plot text, and CV cards stay
# out because they are negative shields, not prompt evidence.
_DOSSIER_ROLE_LABELS: dict[str, tuple[str, str] | None] = {
    "resonator": None,
    "resonance_ability": ("共鸣能力", "ability"),
    "combat_skill": ("技能", "skill"),
    "outfit": ("衣装", "outfit"),
    "country": ("地区", "region"),
    "faction": ("阵营", "faction"),
    "glossary_term": ("术语", "term"),
    "geography": ("地点", "place"),
    "echo": ("声骸", "echo"),
    "monster": ("残象", "monster"),
    "player_title": ("称号", "title"),
}
_DOSSIER_ROLE_PRIORITY: dict[str, int] = {
    "resonance_ability": 1,
    "outfit": 2,
    "country": 4,
    "faction": 5,
    "combat_skill": 6,
    "glossary_term": 8,
    "geography": 8,
    "echo": 8,
    "monster": 8,
}
_DOSSIER_RELATION_LABELS: dict[str, tuple[str, str]] = {
    "pronoun_from_sex": ("性别", "pronoun"),
    "has_resonance_ability": ("共鸣能力", "ability"),
    "has_outfit": ("衣装", "outfit"),
    "belongs_to_country": ("国家", "country"),
    "belongs_to_faction": ("阵营", "faction"),
    "has_combat_skill": ("技能", "skill"),
    "references_term": ("相关", "ref"),
}
_DOSSIER_FACT_PRIORITY: dict[str, int] = {
    "pronoun_from_sex": 0,
    "has_resonance_ability": 1,
    "has_outfit": 2,
    "belongs_to_country": 3,
    "belongs_to_faction": 4,
    "has_combat_skill": 5,
    "references_term": 6,
}


def _is_cjk_char(char: str) -> bool:
    return _CJK_START <= char <= _CJK_END


def _kb_script_for_surface(surface: str) -> str | None:
    """Stored script filter for a surface, or ``None`` for a two-way check.

    Latin surfaces are only ever stored as ``Latn``. CJK has no cheap
    Hans/Hant classifier here, and a shared spelling is stored under both
    scripts, so every CJK script row is considered: the shield rules already
    protect core official entities and well-linked surfaces.
    """
    if not surface:
        return None
    if any(_is_cjk_char(char) for char in surface):
        return None
    if any(char.isascii() and char.isalpha() for char in surface):
        return "en"
    return None


def _dossier_facts(
    dossiers: Sequence[KnowledgeDossier],
    *,
    to_chinese: bool,
    surface: str,
    anchored: bool,
    skip_names: frozenset[str] = frozenset(),
) -> tuple[StructuredEntityFact, ...]:
    """One fact per high-leverage dossier slot, already in the target language.

    Only names and short relation labels are read -- never ``summary`` or story
    semantics -- so a dossier can add a role, an ability, an outfit or a
    pronoun without pasting plot text into the prompt. For an anchored entity
    the root card's own names are excluded: the locked/reference line already
    states them, and ``风刃 — skill: Gale Edge`` would only spend budget on an
    echo instead of a new fact.
    """
    root_zh = next((dossier.zh for dossier in dossiers if dossier.zh), "")
    root_en = next((dossier.en for dossier in dossiers if dossier.en), "")
    root_type = dossiers[0].entity_type if dossiers else "term"
    blocked_names = set(skip_names)
    if anchored:
        blocked_names.add(surface)
        blocked_names.update(name for name in (root_zh, root_en) if name)
    ranked: list[tuple[int, str, str]] = []
    for dossier in dossiers:
        role_label = _DOSSIER_ROLE_LABELS.get(dossier.field_role)
        if role_label is not None:
            name = dossier.zh if to_chinese else dossier.en
            if name and name not in blocked_names:
                ranked.append(
                    (
                        _DOSSIER_ROLE_PRIORITY.get(dossier.field_role, 9),
                        f"{role_label[0] if to_chinese else role_label[1]}: {name}",
                        dossier.field_role,
                    )
                )
        for relation in dossier.relations:
            labels = _DOSSIER_RELATION_LABELS.get(relation.relation_type)
            if labels is None:
                continue
            if relation.relation_type == "pronoun_from_sex":
                value = (
                    relation.label_zh
                    if to_chinese
                    else relation.target.split(":", 1)[-1]
                )
            else:
                value = relation.label_zh if to_chinese else relation.label_en
            if not value or value in blocked_names:
                continue
            ranked.append(
                (
                    _DOSSIER_FACT_PRIORITY.get(relation.relation_type, 7),
                    f"{labels[0] if to_chinese else labels[1]}: {value}",
                    dossier.field_role,
                )
            )
    ranked.sort(key=lambda item: (item[0], item[1]))
    entity_id = next(
        (dossier.entity_id for dossier in dossiers if dossier.entity_id),
        f"surface:{surface}",
    )
    facts: list[StructuredEntityFact] = []
    seen: set[str] = set()
    for priority, hint, field_role in ranked:
        if hint in seen:
            continue
        seen.add(hint)
        facts.append(
            StructuredEntityFact(
                entity_id=entity_id,
                surface=surface,
                hint=hint,
                zh=root_zh,
                en=root_en,
                entity_type=root_type,
                field_role=field_role,
                anchored=anchored,
                priority=priority,
            )
        )
        if len(facts) >= _MAX_DOSSIER_FACTS:
            break
    return tuple(facts)


def _sense_hint(senses: Sequence[KnowledgeSense], *, to_chinese: bool) -> str:
    """One disambiguation line for a genuinely contested surface.

    ``kb_senses`` stores the competing English renderings of a Chinese
    surface, so it only helps when the source is Chinese (``zh->en``). In the
    other direction the model is choosing the Chinese side and the English
    alternatives would be noise.
    """
    if to_chinese or not senses:
        return ""
    en_values = tuple(dict.fromkeys(sense.en_norm for sense in senses if sense.en_norm))
    roles = tuple(dict.fromkeys(sense.field_role for sense in senses if sense.field_role))
    if len(en_values) < 2 and len(roles) < 2:
        return ""
    hint = "senses: " + " / ".join(en_values[:3])
    if len(roles) > 1:
        hint += f" [{'/'.join(roles[:3])}]"
    return hint[:_MAX_HINT_CHARS].rstrip()


def _literal_spans(text: str, surface: str) -> tuple[tuple[int, int], ...]:
    if not text or not surface:
        return ()
    spans: list[tuple[int, int]] = []
    start = text.find(surface)
    while start >= 0:
        spans.append((start, start + len(surface)))
        start = text.find(surface, start + len(surface))
    return tuple(spans)


def _latin_phrase_spans(text: str, phrase: str) -> tuple[tuple[int, int], ...]:
    words = _EN_PHRASE_TOKEN_RE.findall(phrase)
    if not text or not words:
        return ()
    pattern = re.compile(
        r"(?<![A-Za-z0-9])"
        + r"[^A-Za-z0-9]+".join(re.escape(word) for word in words)
        + r"(?![A-Za-z0-9])",
        re.IGNORECASE,
    )
    return tuple(match.span() for match in pattern.finditer(text))


def _phrase_source_spans(text: str, surface: str) -> tuple[tuple[int, int], ...]:
    if any(_is_cjk_char(char) for char in surface):
        return _literal_spans(text, surface)
    return _latin_phrase_spans(text, surface)


def _is_single_lowercase_latin_word(surface: str) -> bool:
    stripped = surface.strip()
    return bool(
        stripped and stripped.isascii() and stripped.isalpha() and stripped.islower()
    )


def _official_phrase_candidates(
    reader: KnowledgeBaseReader,
    text: str,
    existing: Sequence[DomainKnowledgeCandidate],
    *,
    to_chinese: bool | None,
) -> tuple[DomainKnowledgeCandidate, ...]:
    """Source-side official compound phrases as late soft candidates.

    Only the side that occurs in the source is offered, and only in its
    translation direction: an English source gets the English phrase mapped to
    Chinese and a Chinese source the reverse. Every phrase requires independent
    domain context at admission, and a hard-shielded surface or an ordinary
    lowercase English word never becomes a phrase candidate at all.
    """
    if to_chinese is None:
        return ()
    phrases = reader.query_phrases(text)
    if not phrases:
        return ()
    seen = {(candidate.zh, candidate.en.casefold()) for candidate in existing}
    kept_spans: list[tuple[int, int]] = []
    added: list[DomainKnowledgeCandidate] = []
    # Longest source occurrence first, then the best-supported pair. The
    # longest span claims the text, so its fragments cannot also render, and
    # among rows sharing one span the highest Dice pair wins over a truncated
    # co-occurrence artifact.
    ordered = sorted(
        phrases,
        key=lambda row: (
            -len(row.phrase_en if to_chinese else row.phrase_zh),
            -row.dice,
            -row.support,
            -row.pmi,
            row.phrase_zh,
            row.phrase_en,
        ),
    )
    for phrase in ordered:
        source, target = (
            (phrase.phrase_en, phrase.phrase_zh)
            if to_chinese
            else (phrase.phrase_zh, phrase.phrase_en)
        )
        if not source or not target or source == target:
            continue
        if (phrase.phrase_zh, phrase.phrase_en.casefold()) in seen:
            continue
        spans = _phrase_source_spans(text, source)
        if not spans:
            continue
        # ``query_phrases`` returns the longest compound first but also its
        # fragments. A phrase whose every occurrence is already covered by a
        # kept longer phrase adds no new evidence, only prompt noise.
        if all(
            any(kept_start <= start and end <= kept_end for kept_start, kept_end in kept_spans)
            for start, end in spans
        ):
            continue
        # The line keeps the source's own casing (``Wind Guard Inspector``),
        # while the candidate's zh/en stay the official pair.
        source_as_written = text[spans[0][0] : spans[0][1]]
        # An ordinary lowercase English word is not a title. The written form
        # (not the table's stored lowercase) decides, so a capitalized mention
        # of the same word still qualifies.
        if to_chinese and _is_single_lowercase_latin_word(source_as_written):
            continue
        # A lowercase English target beside a single-character or ordinary
        # Chinese source is the accidental-title shape; require real compound
        # evidence on the Chinese side (domain context is still required by
        # admission).
        if (
            not to_chinese
            and _is_single_lowercase_latin_word(target)
            and is_homograph_risk_surface(phrase.phrase_zh)
        ):
            continue
        # CV names and other hard shields never become prompt evidence, even
        # when a phrase row happens to contain them.
        if reader.is_negative_shield(
            source_as_written,
            script=_kb_script_for_surface(source_as_written),
        ) == "hard":
            continue
        kept_spans.extend(spans)
        seen.add((phrase.phrase_zh, phrase.phrase_en.casefold()))
        added.append(
            DomainKnowledgeCandidate(
                entity_id=f"official_phrase:{phrase.phrase_zh}:{phrase.phrase_en}",
                source_surface=source_as_written,
                zh=phrase.phrase_zh,
                en=phrase.phrase_en,
                entity_type="official_phrase",
                trust_tier="official_authoritative",
                retrieval_channel="lexical_alias",
                # The phrase table is a late supplement: a negative score keeps
                # it after every entity candidate in the shared admission order.
                score=-1.0,
                matched_source_spans=spans,
                evidence_tier="exact_surface",
                surface_coverage=1.0,
                matched_char_len=len(source),
                matched_probe_count=1,
                requires_domain_context=True,
            )
        )
        if len(added) >= _MAX_PHRASE_CANDIDATES:
            break
    return tuple(added)


def _anchor_entity_pairs(
    reader: KnowledgeBaseReader, surfaces: Sequence[str]
) -> tuple[tuple[str, str], ...]:
    """Unambiguous ``(surface, entity_id)`` pairs for locked/referenced text.

    Only a surface that resolves to exactly one entity is returned: with two
    possible entities there is no defensible dossier to attach, and guessing
    one would put another entity's facts into the prompt. The lookup is the
    bounded indexed reader helper, never a scan.
    """
    if not surfaces:
        return ()
    grouped: dict[str, list[str]] = {}
    for surface, entity_id in reader.resolve_entity_ids_for_surfaces(
        surfaces, limit=_MAX_ANCHOR_SURFACES
    ):
        grouped.setdefault(surface, []).append(entity_id)
    return tuple(
        (surface, entity_ids[0])
        for surface, entity_ids in grouped.items()
        if len(entity_ids) == 1
    )


def _enrich_with_structured_evidence(
    reader: KnowledgeBaseReader,
    candidates: Sequence[DomainKnowledgeCandidate],
    text: str,
    *,
    to_chinese: bool | None,
    locked_surfaces: Collection[str] = (),
    reference_surfaces: Collection[str] = (),
) -> tuple[tuple[DomainKnowledgeCandidate, ...], tuple[StructuredEntityFact, ...]]:
    """Attach KB v6 facts and official phrases to one result.

    Runs inside the caller's single read session, so every row belongs to the
    same ``knowledge_revision`` as the lexical candidates. Facts are collected
    for real entity-level exact hits and for locked/referenced official
    surfaces resolved through the bounded indexed helper; all reads are capped
    by the module limits. Nothing here changes admission, locks or obligations.
    """
    facts: list[StructuredEntityFact] = []
    # Only real entity-level exact hits may spend the structured quota. A
    # partial or graph hit is not an official name, and a synthesized phrase
    # id is not an entity at all.
    exact = tuple(
        candidate
        for candidate in candidates
        if candidate.evidence_tier in ("exact_surface", "exact_alias")
        and not candidate.budget_supplement
        and not candidate.entity_id.startswith("official_phrase:")
    )
    if to_chinese is not None:
        sense_surfaces: list[str] = []
        for candidate in exact[:_MAX_STRUCTURED_ENRICH_CANDIDATES]:
            dossiers = reader.query_dossiers_for_entities(
                (candidate.entity_id,),
                max_hops=_MAX_DOSSIER_HOPS,
                max_dossiers=_MAX_DOSSIERS_PER_ENTITY,
            )
            facts.extend(
                _dossier_facts(
                    dossiers,
                    to_chinese=to_chinese,
                    surface=candidate.source_surface,
                    anchored=False,
                    skip_names=frozenset(
                        (candidate.zh, candidate.en, candidate.source_surface)
                    ),
                )
            )
            if to_chinese:
                continue
            for surface in (candidate.source_surface, candidate.zh):
                if (
                    not surface
                    or surface in sense_surfaces
                    or len(sense_surfaces) >= _MAX_SENSE_SURFACES
                ):
                    continue
                sense_surfaces.append(surface)
                hint = _sense_hint(
                    reader.query_senses(surface), to_chinese=to_chinese
                )
                if not hint:
                    continue
                facts.append(
                    StructuredEntityFact(
                        entity_id=candidate.entity_id,
                        surface=candidate.source_surface,
                        hint=hint,
                        zh=candidate.zh,
                        en=candidate.en,
                        entity_type=candidate.entity_type,
                        priority=5,
                    )
                )
        for surface, entity_id in _anchor_entity_pairs(
            reader, (*locked_surfaces, *reference_surfaces)
        ):
            dossiers = reader.query_dossiers_for_entities(
                (entity_id,),
                max_hops=_MAX_DOSSIER_HOPS,
                max_dossiers=_MAX_DOSSIERS_PER_ENTITY,
            )
            facts.extend(
                _dossier_facts(
                    dossiers,
                    to_chinese=to_chinese,
                    surface=surface,
                    anchored=True,
                )
            )
    return (
        (
            *candidates,
            *_official_phrase_candidates(
                reader, text, candidates, to_chinese=to_chinese
            ),
        ),
        tuple(facts),
    )


def _cap_domain_knowledge_candidates(
    candidates: Sequence[DomainKnowledgeCandidate],
    *,
    max_candidates: int,
    max_scalars: int,
) -> tuple[DomainKnowledgeCandidate, ...]:
    """Enforce the caller's count/scalar caps after the structured supplement.

    Uses the same per-candidate cost as prompt admission (surface plus both
    language fields plus the retained gloss), trimming a gloss that does not
    fit and skipping a candidate whose base fields cannot fit at all.
    """
    if max_candidates <= 0 or max_scalars <= 0:
        return ()
    kept: list[DomainKnowledgeCandidate] = []
    used = 0
    for candidate in candidates:
        if len(kept) >= max_candidates or used >= max_scalars:
            break
        base = len(candidate.source_surface) + len(candidate.zh) + len(candidate.en)
        if base > max_scalars - used:
            continue
        allowed = max_scalars - used - base
        if len(candidate.context_gloss) > allowed:
            candidate = replace(
                candidate, context_gloss=candidate.context_gloss[:allowed].rstrip()
            )
        kept.append(candidate)
        used += base + len(candidate.context_gloss)
    return tuple(kept)


class KnowledgeRuntime:
    """Thread-safe, revision-checked read-only runtime wrapper for ``knowledge.db``.

    Automatically re-validates whenever either ``terms.db`` changes its
    cryptographic revision or the companion ``knowledge.db`` file stat changes.
    Any missing file, corrupt SQLite database, or ``terms_db_revision`` mismatch
    logs one sanitized warning (never echoing paths) and degrades safely. A
    failed query holds the artifact back for a bounded cooldown and then retries
    it, so a momentary lock or I/O error cannot leave the process in
    dictionary-only mode until it is restarted.

    The lock guards the cached reader pointer, its revision, and the cooldown
    state only. Queries run outside it against the reader's own per-thread read
    handle, so concurrent ``/v1/knowledge/query`` and ``/v1/translations`` calls
    no longer queue behind each other on a single vCPU.
    """

    def __init__(
        self,
        knowledge_db_path: str | Path | None = None,
        *,
        logger: logging.Logger | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._path: Path | None = (
            Path(knowledge_db_path) if knowledge_db_path is not None else None
        )
        self._logger = LOGGER if logger is None else logger
        # Monotonic by default; tests pass their own so the cooldown can be
        # crossed without sleeping.
        self._clock: Callable[[], float] = time.monotonic if clock is None else clock
        self._lock = threading.RLock()
        self._reader: KnowledgeBaseReader | None = None
        self._reader_revision: str | None = None
        self._reader_stat: StatKey | None = None
        self._knowledge_revision: str | None = None
        self._reader_builder_mismatches: tuple[tuple[str, str, str], ...] = ()
        self._stale_warned_key: tuple[object, ...] | None = None
        # The artifact this runtime last failed to QUERY, and the monotonic
        # instant before which resolving it again would only repeat the same
        # failure. Kept across a successful re-open so a fifth consecutive
        # failure still backs the cooldown off instead of restarting it.
        self._failed_key: tuple[str, StatKey] | None = None
        self._failed_until: float = 0.0
        self._failed_streak: int = 0
        self._warned_key: tuple[object, ...] | None = None
        self._parallel_absent_warned: bool = False

    @property
    def path(self) -> Path | None:
        return self._path

    def close(self) -> None:
        """Close any cached read-only ``KnowledgeBaseReader``."""
        with self._lock:
            self._close_locked()

    def _close_locked(self) -> None:
        reader = self._reader
        self._reader = None
        self._reader_revision = None
        self._reader_stat = None
        self._knowledge_revision = None
        self._reader_builder_mismatches = ()
        if reader is not None:
            try:
                reader.close()
            except Exception:
                pass

    def __del__(self) -> None:
        reader = getattr(self, "_reader", None)
        if reader is not None:
            self._reader = None
            try:
                reader.close()
            except Exception:
                pass

    def _warn_once_locked(self, key: tuple[object, ...], message: str) -> None:
        if self._warned_key != key:
            self._warned_key = key
            self._logger.warning(message)

    def _warn_parallel_absent_locked(self) -> None:
        """Warn once that examples were requested from a corpus-free artifact."""
        if self._parallel_absent_warned:
            return
        self._parallel_absent_warned = True
        self._logger.warning(
            "WUWATERM_TRANSLATION_PARALLEL_EXAMPLES is on but the companion "
            "knowledge database has no parallel corpus; continuing without "
            "bilingual examples (rebuild knowledge.db with --with-corpus to "
            "enable them)"
        )

    def _clear_failed_locked(self) -> None:
        self._failed_key = None
        self._failed_until = 0.0
        self._failed_streak = 0

    def _mark_query_failed_locked(self, failed_reader: KnowledgeBaseReader) -> bool:
        """Record a failed query and hold the artifact back for its cooldown.

        Returns whether this failure entered the degraded state; the caller
        logs that transition once instead of once per retried request. A
        failure reported against a reader that a concurrent reload has already
        replaced says nothing about the artifact now in place, so it neither
        closes nor throttles it.
        """
        if self._reader is not failed_reader:
            return False
        revision = self._reader_revision
        stat_key = self._reader_stat
        self._close_locked()
        if revision is None or stat_key is None:
            return False
        key = (revision, stat_key)
        self._failed_streak = self._failed_streak + 1 if self._failed_key == key else 1
        self._failed_key = key
        self._failed_until = self._clock() + _failure_cooldown_seconds(
            self._failed_streak
        )
        return self._failed_streak == 1

    def _note_query_ok_locked(self, ok_reader: KnowledgeBaseReader) -> None:
        """A query succeeded on ``ok_reader``: stop holding its artifact back.

        A success reported by a reader the runtime has already replaced says
        nothing about the artifact now in place, so it must not clear that
        artifact's failure cooldown.
        """
        if self._reader is not ok_reader:
            return
        if not self._failed_streak:
            return
        self._clear_failed_locked()
        self._logger.info(
            "companion knowledge database became readable again; "
            "knowledge retrieval re-enabled"
        )

    def _resolve_reader_locked(
        self, service: TermService
    ) -> tuple[KnowledgeBaseReader | None, KnowledgeBaseStatus]:
        kb_path = self._path
        if kb_path is None:
            return None, KnowledgeBaseStatus(available=False, reason="unconfigured")
        try:
            expected_revision = service.snapshot().dictionary_identity.revision
        except Exception:
            self._close_locked()
            return None, KnowledgeBaseStatus(available=False, reason="terms_unavailable")
        try:
            st = os.stat(kb_path)
            if not stat.S_ISREG(st.st_mode):
                raise FileNotFoundError("not a regular file")
            stat_key = _stat_key_from_result(st)
        except OSError:
            self._close_locked()
            self._clear_failed_locked()
            self._warn_once_locked(
                ("missing", expected_revision),
                "companion knowledge database is missing; degrading to dictionary-only mode",
            )
            return None, KnowledgeBaseStatus(
                available=False,
                terms_db_revision=expected_revision,
                reason="missing",
            )
        if self._failed_key == (expected_revision, stat_key) and (
            self._clock() < self._failed_until
        ):
            return None, KnowledgeBaseStatus(
                available=False,
                terms_db_revision=expected_revision,
                reason="unreadable",
            )
        if (
            self._reader is not None
            and self._reader_revision == expected_revision
            and self._reader_stat == stat_key
            and self._knowledge_revision is not None
        ):
            return self._reader, KnowledgeBaseStatus(
                available=True,
                knowledge_revision=self._knowledge_revision,
                terms_db_revision=expected_revision,
                reason="ok",
                builder_mismatches=self._reader_builder_mismatches,
            )
        self._close_locked()
        for attempt in range(_OPEN_RETRY_LIMIT):
            if attempt > 0:
                try:
                    expected_revision = service.snapshot().dictionary_identity.revision
                except Exception:
                    self._close_locked()
                    return None, KnowledgeBaseStatus(
                        available=False, reason="terms_unavailable"
                    )
            reader: KnowledgeBaseReader | None = None
            before_key = stat_key
            try:
                st_before = os.stat(kb_path)
                if not stat.S_ISREG(st_before.st_mode):
                    raise FileNotFoundError("not a regular file")
                before_key = _stat_key_from_result(st_before)

                reader = KnowledgeBaseReader(
                    kb_path, expected_terms_db_revision=expected_revision
                )

                hash_result = _file_sha256_and_stat(kb_path)
                if hash_result is None:
                    reader.close()
                    reader = None
                    continue
                kb_revision, hash_stat_key = hash_result
                if _object_identity(hash_stat_key) != _object_identity(before_key):
                    reader.close()
                    reader = None
                    continue

                st_after = os.stat(kb_path)
                if not stat.S_ISREG(st_after.st_mode):
                    reader.close()
                    reader = None
                    raise FileNotFoundError("not a regular file")
                after_key = _stat_key_from_result(st_after)
                if after_key != before_key:
                    reader.close()
                    reader = None
                    continue
            except FileNotFoundError:
                if reader is not None:
                    try:
                        reader.close()
                    except Exception:
                        pass
                self._clear_failed_locked()
                self._warn_once_locked(
                    ("missing", expected_revision),
                    "companion knowledge database is missing; degrading to dictionary-only mode",
                )
                return None, KnowledgeBaseStatus(
                    available=False,
                    terms_db_revision=expected_revision,
                    reason="missing",
                )
            except KnowledgeBaseRevisionMismatchError:
                # Re-check whether the file changed concurrently before classifying
                # a steady-state revision mismatch; never hash on mismatch.
                try:
                    st_now = os.stat(kb_path)
                    if (
                        stat.S_ISREG(st_now.st_mode)
                        and _stat_key_from_result(st_now) != before_key
                    ):
                        continue
                except OSError:
                    pass
                self._clear_failed_locked()
                self._warn_once_locked(
                    ("revision_mismatch", expected_revision, before_key),
                    "companion knowledge database terms_db_revision mismatch; "
                    "degrading to dictionary-only mode",
                )
                return None, KnowledgeBaseStatus(
                    available=False,
                    terms_db_revision=expected_revision,
                    reason="revision_mismatch",
                )
            except (KnowledgeBaseError, sqlite3.Error, OSError):
                if reader is not None:
                    try:
                        reader.close()
                    except Exception:
                        pass
                self._clear_failed_locked()
                self._warn_once_locked(
                    ("unreadable", expected_revision, stat_key),
                    "companion knowledge database could not be opened read-only; "
                    "degrading to dictionary-only mode",
                )
                return None, KnowledgeBaseStatus(
                    available=False,
                    terms_db_revision=expected_revision,
                    reason="unreadable",
                )
            reader_meta = reader.metadata
            builder_mismatches = kb_builder_identity_mismatches(reader_meta)
            self._reader = reader
            self._reader_revision = expected_revision
            self._reader_stat = before_key
            self._knowledge_revision = kb_revision
            self._reader_builder_mismatches = builder_mismatches
            if builder_mismatches:
                stale_key = (kb_revision, builder_mismatches)
                if self._stale_warned_key != stale_key:
                    self._stale_warned_key = stale_key
                    self._logger.warning(
                        "companion knowledge database builder metadata is stale or drifted "
                        "(%s); continuing with existing artifact until rebuilt",
                        "; ".join(
                            f"{field}={actual!r}, expected {expected!r}"
                            for field, actual, expected in builder_mismatches
                        ),
                    )
            else:
                self._stale_warned_key = None
            # The artifact opens again, so a retry is allowed from now on. The
            # failure key and its streak stay put: if this same artifact fails
            # its queries again, the cooldown must continue backing off rather
            # than restart at the first interval.
            self._failed_until = 0.0
            self._warned_key = None
            return reader, KnowledgeBaseStatus(
                available=True,
                knowledge_revision=kb_revision,
                terms_db_revision=expected_revision,
                reason="ok",
                builder_mismatches=builder_mismatches,
            )

        self._clear_failed_locked()
        self._warn_once_locked(
            ("unreadable_concurrent_swap", expected_revision),
            "companion knowledge database changed repeatedly while opening; "
            "degrading to dictionary-only mode",
        )
        return None, KnowledgeBaseStatus(
            available=False,
            terms_db_revision=expected_revision,
            reason="unreadable",
        )

    def status(self, service: TermService) -> KnowledgeBaseStatus:
        """Return live revision-verified availability status of ``knowledge.db``."""
        with self._lock:
            _reader, kb_status = self._resolve_reader_locked(service)
            return kb_status

    @contextmanager
    def _query_session(
        self, service: TermService
    ) -> Iterator[tuple[KnowledgeBaseReader, str]]:
        """Resolve the reader and hold its read handles for one query.

        Yields the reader and the exact ``knowledge_revision`` it was validated
        against. The session is entered while the runtime lock still owns the
        reader pointer, so a reload landing right after defers its close to this
        query's end instead of closing a handle underneath it. The lock covers
        that handover only, never the query itself.
        """
        with self._lock:
            reader, kb_status = self._resolve_reader_locked(service)
            if (
                reader is None
                or not kb_status.available
                or kb_status.knowledge_revision is None
            ):
                raise KnowledgeUnavailableError(
                    "domain knowledge base is unavailable"
                )
            revision = kb_status.knowledge_revision
            session = reader.session()
            session.__enter__()
        try:
            yield reader, revision
        finally:
            session.__exit__(None, None, None)

    def query_candidates_with_revision(
        self,
        service: TermService,
        text: str,
        *,
        locked_surfaces: Collection[str] = (),
        reference_surfaces: Collection[str] = (),
        anchor_surfaces: Collection[str] = (),
        use_graph: bool = True,
        max_candidates: int = DEFAULT_MAX_CANDIDATES,
        max_scalars: int = DEFAULT_MAX_SCALARS,
        source_to_chinese: bool | None = None,
        include_parallel_examples: bool = False,
        official_pairs: tuple[tuple[str, str], ...] = (),
        before_source: str = "",
    ) -> DomainKnowledgeCandidatesResult:
        """Retrieve soft prompt candidates and the exact ``knowledge_revision`` read.

        A failed base query returns no evidence. A failed parallel lookup
        preserves the existing term candidates and their revision.
        """
        if self._path is None or not text or not text.strip():
            return DomainKnowledgeCandidatesResult()
        scope = _read_scope.get()
        try:
            with self._query_session(service) as (reader, revision):
                if scope is not None:
                    if scope.cache_revision != revision:
                        scope.cacheable = False
                    if scope.passage_revision is None:
                        scope.passage_revision = revision
                try:
                    raw = reader.query(
                        text,
                        locked_surfaces=locked_surfaces,
                        reference_surfaces=reference_surfaces,
                        anchor_surfaces=anchor_surfaces,
                        use_graph=use_graph,
                        max_candidates=max_candidates,
                        max_scalars=max_scalars,
                        prose_translation=True,
                        source_to_chinese=source_to_chinese,
                    )
                except (KnowledgeBaseError, sqlite3.Error):
                    if scope is not None:
                        scope.cacheable = False
                    with self._lock:
                        degraded = self._mark_query_failed_locked(reader)
                    if degraded:
                        self._logger.warning(
                            "companion knowledge database query failed; degrading to "
                            "dictionary-only mode until a retry succeeds"
                        )
                    return DomainKnowledgeCandidatesResult()
                # The reader's own admission gate is the only admission
                # decision on this path: ``assemble_request_evidence`` applies
                # the prompt-specific exact-tier narrowing once, against this
                # same candidate set. Re-running the full gate here made a
                # second, drifting copy of that decision.
                candidates = raw
                structured_facts: tuple[StructuredEntityFact, ...] = ()
                # ``KnowledgeBaseReader`` always exposes the capability; a
                # duck-typed alternate reader simply has no structured layer.
                if getattr(reader, "has_structured_tables", False):
                    # The reader's own Stage 3b already applies the hard/soft
                    # negative-shield decision to each matched surface, so a
                    # second shield pass here would only re-read the same rows.
                    try:
                        candidates, structured_facts = (
                            _enrich_with_structured_evidence(
                                reader,
                                candidates,
                                text,
                                to_chinese=source_to_chinese,
                                locked_surfaces=locked_surfaces,
                                reference_surfaces=reference_surfaces,
                            )
                        )
                    except (KnowledgeBaseError, sqlite3.Error):
                        # Structured evidence is optional enrichment: a failed
                        # v6 read must not discard the (shielded) lexical
                        # candidates.
                        if scope is not None:
                            scope.cacheable = False
                examples: tuple[ParallelExample, ...] = ()
                if include_parallel_examples and source_to_chinese is not None and (
                    scope is None or scope.passage_revision == revision
                ):
                    if not reader.has_parallel_corpus:
                        with self._lock:
                            self._warn_parallel_absent_locked()
                    else:
                        # Only exact evidence can seed related passages, and the
                        # minimal id set is read from this candidate stream --
                        # never a second admission decision. A corpus failure
                        # must leave the existing KB path intact.
                        try:
                            # Spare prompt lines cannot seed passages or skill effects.
                            seeds = tuple(c for c in raw if not c.budget_supplement)
                            examples = reader.parallel_examples(
                                text,
                                before_source=before_source,
                                to_chinese=source_to_chinese,
                                entity_ids=tuple(
                                    dict.fromkeys(
                                        item.entity_id
                                        for item in seeds
                                        if item.evidence_tier
                                        in ("exact_surface", "exact_alias")
                                    )
                                ),
                                limit=2,
                            )
                            pairs = official_pairs + tuple(
                                (item.zh, item.en) for item in seeds
                                if item.evidence_tier == "exact_surface"
                            )
                            effect = reader.skill_effect(
                                text, pairs, service, examples, to_chinese=source_to_chinese,
                            )
                            if effect:
                                for index, row in enumerate(examples):
                                    # A duplicate pair may have kept a different
                                    # TextMap key during ordinary deduplication.
                                    if row.text_key == effect.text_key or (
                                        (row.zh, row.en) == (effect.zh, effect.en)
                                    ):
                                        examples = (*examples[:index], effect, *examples[index + 1:])
                                        break
                                else:
                                    if len(examples) < 2:
                                        examples += (effect,)
                        except (KnowledgeBaseError, sqlite3.Error):
                            if scope is not None:
                                scope.cacheable = False
                            with self._lock:
                                self._warn_once_locked(
                                    ("parallel", revision), "parallel text retrieval unavailable"
                                )
        except KnowledgeUnavailableError:
            if scope is not None and scope.cache_revision is not None:
                scope.cacheable = False
            return DomainKnowledgeCandidatesResult()
        with self._lock:
            self._note_query_ok_locked(reader)
        # The caller's caps still hold after the structured supplement: the
        # phrase rows and background facts are additional, never a way around
        # ``max_candidates``/``max_scalars``.
        capped = _cap_domain_knowledge_candidates(
            candidates, max_candidates=max_candidates, max_scalars=max_scalars
        )
        kept_ids = {candidate.entity_id for candidate in capped}
        structured_facts = tuple(
            fact
            for fact in structured_facts
            if fact.anchored or fact.entity_id in kept_ids
        )
        if not capped and not examples and not structured_facts:
            return DomainKnowledgeCandidatesResult()
        return DomainKnowledgeCandidatesResult(
            candidates=capped,
            parallel_examples=examples,
            knowledge_revision=revision,
            structured_facts=structured_facts,
        )

    def query_candidates(
        self,
        service: TermService,
        text: str,
        *,
        locked_surfaces: Collection[str] = (),
        reference_surfaces: Collection[str] = (),
        anchor_surfaces: Collection[str] = (),
        use_graph: bool = True,
        max_candidates: int = DEFAULT_MAX_CANDIDATES,
        max_scalars: int = DEFAULT_MAX_SCALARS,
        source_to_chinese: bool | None = None,
    ) -> tuple[DomainKnowledgeCandidate, ...]:
        """Retrieve soft read-only candidates for translation prompts.

        Degrades safely to ``()`` on any unavailability or SQLite error without
        blocking translation or leaking filesystem paths.
        """
        return self.query_candidates_with_revision(
            service,
            text,
            locked_surfaces=locked_surfaces,
            reference_surfaces=reference_surfaces,
            anchor_surfaces=anchor_surfaces,
            use_graph=use_graph,
            max_candidates=max_candidates,
            max_scalars=max_scalars,
            source_to_chinese=source_to_chinese,
        ).candidates

    def query_domain_knowledge(
        self,
        service: TermService,
        query: str,
        *,
        top_k: int = 5,
        mode: KnowledgeQueryMode = "lexical",
        categories: Sequence[str] | None = None,
    ) -> DomainKnowledgeQueryResult:
        """Run a read-only domain knowledge query with strict fail-closed semantics.

        Raises ``ValueError`` for invalid parameters or unsupported ``hybrid`` mode,
        and ``KnowledgeUnavailableError`` when ``knowledge.db`` is unconfigured,
        missing, unreadable, or mismatched against ``terms.db``.
        """
        cleaned = (query or "").strip()
        if not cleaned or len(cleaned) > 500:
            raise ValueError("query must be between 1 and 500 characters")
        if not isinstance(top_k, int) or isinstance(top_k, bool) or not 1 <= top_k <= _QUERY_MAX_TOP_K:
            raise ValueError(f"top_k must be between 1 and {_QUERY_MAX_TOP_K}")
        if mode not in ("lexical", "hybrid"):
            raise ValueError("mode must be 'lexical' or 'hybrid'")
        if mode == "hybrid":
            raise ValueError("hybrid-rag-v1 capability is not enabled")

        category_filter: frozenset[str] | None = None
        if categories is not None:
            normalized_categories = [item.strip() for item in categories if item.strip()]
            if len(normalized_categories) != len(categories):
                raise ValueError("categories must not contain blank entries")
            if normalized_categories:
                category_filter = frozenset(normalized_categories)

        with self._query_session(service) as (reader, knowledge_revision):
            try:
                provenance = reader.source_provenance()
                outcome = reader.query_with_evidence(
                    query,
                    categories=category_filter,
                    use_graph=True,
                    max_candidates=top_k,
                    max_scalars=max(top_k * 240, 1200),
                    include_decision=True,
                )
            except (KnowledgeBaseError, sqlite3.Error):
                with self._lock:
                    degraded = self._mark_query_failed_locked(reader)
                if degraded:
                    self._logger.warning(
                        "companion knowledge database query failed; degrading to "
                        "dictionary-only mode until a retry succeeds"
                    )
                raise KnowledgeUnavailableError(
                    "domain knowledge base is unavailable"
                ) from None
        with self._lock:
            self._note_query_ok_locked(reader)

        return DomainKnowledgeQueryResult(
            knowledge_revision=knowledge_revision,
            mode_used="lexical",
            source_provenance=provenance,
            hits=outcome.hits,
            abstained=outcome.abstained,
            decision_reason=outcome.decision_reason,
        )

    def _read_structured(
        self,
        service: TermService,
        read: Callable[[KnowledgeBaseReader], Any],
    ) -> Any:
        """Run one structured read, degrading to ``()`` like the prompt path.

        These helpers feed prompt building and evidence enrichment, so an
        unavailable or failed artifact must never break translation. A real
        query failure still marks the artifact degraded and starts its
        cooldown, exactly like :meth:`query_candidates_with_revision`.
        """
        if self._path is None:
            return ()
        try:
            with self._query_session(service) as (reader, _revision):
                try:
                    result = read(reader)
                except (KnowledgeBaseError, sqlite3.Error):
                    with self._lock:
                        degraded = self._mark_query_failed_locked(reader)
                    if degraded:
                        self._logger.warning(
                            "companion knowledge database query failed; degrading to "
                            "dictionary-only mode until a retry succeeds"
                        )
                    return ()
        except KnowledgeUnavailableError:
            return ()
        with self._lock:
            self._note_query_ok_locked(reader)
        return result

    def query_surface_prior(
        self, service: TermService, surface: str, *, script: str | None = None
    ) -> tuple[SurfacePrior, ...]:
        """Read mined contextual priors for ``surface`` (empty when unavailable)."""
        return self._read_structured(
            service, lambda reader: reader.query_surface_prior(surface, script=script)
        )

    def is_negative_shield(
        self, service: TermService, surface: str, *, script: str | None = None
    ) -> NegativeShield:
        """Classify ``surface`` as a hard/soft negative shield (``none`` when unavailable)."""
        shield = self._read_structured(
            service, lambda reader: reader.is_negative_shield(surface, script=script)
        )
        return shield if shield in ("hard", "soft", "none") else "none"

    def query_senses(
        self, service: TermService, surface: str
    ) -> tuple[KnowledgeSense, ...]:
        """Read every competing sense of ``surface`` (empty when unavailable)."""
        return self._read_structured(
            service, lambda reader: reader.query_senses(surface)
        )

    def query_phrases(
        self, service: TermService, text: str
    ) -> tuple[KnowledgePhrase, ...]:
        """Read verified official compound phrases occurring in ``text``."""
        return self._read_structured(
            service, lambda reader: reader.query_phrases(text)
        )

    def query_dossiers(
        self,
        service: TermService,
        entity_ids: Sequence[str],
        *,
        max_hops: int = 2,
        max_dossiers: int = 64,
    ) -> tuple[KnowledgeDossier, ...]:
        """Read archive dossiers for anchored entities and bounded relation hops."""
        return self._read_structured(
            service,
            lambda reader: reader.query_dossiers_for_entities(
                entity_ids, max_hops=max_hops, max_dossiers=max_dossiers
            ),
        )
