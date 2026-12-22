"""Protocol-neutral translation application layer.

This module owns the shared dictionary-first pipeline used by Telegram command
handlers, the HTTP API, and the API process's private web layer:

    prepare -> resolve direction -> exact dictionary hit -> trusted fuzzy hit
    -> input length gate -> long-text splitting -> dictionary-guided LLM call

Linked-channel auto-translation is intentionally different: ``channel.py``
owns channel admission, freshness, edit and delivery orchestration and calls
the protocol-neutral term and sentence primitives directly. It does not return
a :class:`TranslationOutcome` from this pipeline.

Nothing here knows about Telegram, HTTP, chats, users or markup formats. For
callers that use this pipeline, the two adapter-specific steps are injected:

* ``markup_translator`` — an adapter-supplied async callable that translates a
  markup payload (Telegram HTML today) while preserving its structure. The
  Telegram command adapter injects one; the HTTP API deliberately injects none
  and is therefore plain-text only.
* ``splitter`` — accepted for adapter compatibility and no longer used. Text
  longer than one model request is cut with segmentation-v1 (ADR 0019): each
  segment's whitespace separators are copied verbatim and only its core is
  translated, with the previous segment as read-only context.

Pipeline callers receive a :class:`TranslationOutcome` and decide how to
render it.
User-facing wording that belongs to a protocol (bilingual Telegram notices,
HTTP error envelopes) stays in the adapter; this layer returns a stable
``kind`` plus a stable ``error_code`` from :data:`TRANSLATION_ERROR_CODES`.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import os
import re
import sys
import time
from collections import Counter, defaultdict, deque
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Deque, Hashable, Literal, ParamSpec, Protocol, TypeVar, cast

from .attribution_candidates import (
    detect_attribution_candidates as _detect_attribution_candidates,
)
from .fuzzy_index import is_valid_pinyin_sequence
from .lookup import (
    LOCALIZED_SOURCE_LANGS as LOCALIZED_SOURCE_LANGS,
    TERM_MATCH_LIMIT as TERM_MATCH_LIMIT,
    DictionaryIdentity as DictionaryIdentity,
    LocalizedMatchMode as LocalizedMatchMode,
    LocalizedSourceLang as LocalizedSourceLang,
    LocalizedTermsUnavailableError as LocalizedTermsUnavailableError,
    ReviewSnapshot,
    TermService,
    dictionary_revision as _dictionary_revision,
    select_preferred_exact_entry as select_preferred_exact_entry,
)
from .models import LocalizedMatchKind as LocalizedMatchKind, LookupCandidate
from .normalize import count_cjk as count_cjk
from .normalize import count_latin as count_latin
from .normalize import normalize_ascii, normalize_prose_text
from .normalize import normalize_text as normalize_text
from .protected_text import ProtectedStructure as ProtectedStructure
from .protected_text import ProtectedText as ProtectedText
from .protected_text import ProtectedTextIntegrityError as ProtectedTextIntegrityError
from .review import (
    MAX_SIDE_SCALARS,
    REASON_AMBIGUOUS_MENTION,
    ReviewFinding,
    ReviewReport,
    ReviewRequestError as ReviewRequestError,
    ReviewSpan,
    review_pair as _review_pair,
    text_revision,
)
from . import request_trace
from . import semantic_review_contract as _semantic_contract
from .text_spans import paragraph_spans
from .segmentation import Segment
from .segmentation import WHITESPACE as _SEGMENT_WHITESPACE
from .segmentation import segment_text as _segment_text
from .semantic_review import (
    SEMANTIC_MODEL_ENV,
    SEMANTIC_PURPOSE,
    ContextBefore,
    Precedent,
    SemanticReviewJob,
    TermReviewer,
    evaluate_targeted_triggers as _evaluate_targeted_triggers,
    resolve_semantic_review_request_options as _resolve_semantic_review_request_options,
    review_segment as _review_segment,
    term_effect as _term_effect,
)
from . import structural_checks as _structural_checks
from .document_anchor import (
    MAX_DOCUMENT_ANCHOR_BASE_SCALARS as MAX_DOCUMENT_ANCHOR_BASE_SCALARS,
    MAX_DOCUMENT_ANCHOR_ENTITIES as MAX_DOCUMENT_ANCHOR_ENTITIES,
    MAX_DOCUMENT_ANCHOR_ENTITY_PROFILE_SCALARS as MAX_DOCUMENT_ANCHOR_ENTITY_PROFILE_SCALARS,
    MAX_DOCUMENT_ANCHOR_ENTITY_PROFILES as MAX_DOCUMENT_ANCHOR_ENTITY_PROFILES,
    MAX_DOCUMENT_ANCHOR_ENTITY_SCALARS as MAX_DOCUMENT_ANCHOR_ENTITY_SCALARS,
    MAX_DOCUMENT_ANCHOR_ESTABLISHED_RENDERINGS as MAX_DOCUMENT_ANCHOR_ESTABLISHED_RENDERINGS,
    MAX_DOCUMENT_ANCHOR_HEADING_SCALARS as MAX_DOCUMENT_ANCHOR_HEADING_SCALARS,
    MAX_DOCUMENT_ANCHOR_PATH_LEVELS as MAX_DOCUMENT_ANCHOR_PATH_LEVELS,
    MAX_DOCUMENT_ANCHOR_PATH_SCALARS as MAX_DOCUMENT_ANCHOR_PATH_SCALARS,
    MAX_DOCUMENT_ANCHOR_PROFILE_ADDRESS_SCALARS as MAX_DOCUMENT_ANCHOR_PROFILE_ADDRESS_SCALARS,
    MAX_DOCUMENT_ANCHOR_RENDERING_SIDE_SCALARS as MAX_DOCUMENT_ANCHOR_RENDERING_SIDE_SCALARS,
    MAX_DOCUMENT_ANCHOR_SCALARS as MAX_DOCUMENT_ANCHOR_SCALARS,
    MAX_DOCUMENT_ANCHOR_TOPIC_SCALARS as MAX_DOCUMENT_ANCHOR_TOPIC_SCALARS,
    ENTITY_PROFILE_PRONOUNS as ENTITY_PROFILE_PRONOUNS,
    RENDERING_AUTHORITIES as RENDERING_AUTHORITIES,
    RENDERING_AUTHORITY_AUTO as RENDERING_AUTHORITY_AUTO,
    RENDERING_AUTHORITY_HUMAN as RENDERING_AUTHORITY_HUMAN,
    DocumentAnchor as DocumentAnchor,
    EntityProfile as EntityProfile,
    EstablishedRendering as EstablishedRendering,
    SectionPathTracker as SectionPathTracker,
    build_document_anchor as build_document_anchor,
    extract_document_anchor as extract_document_anchor,
    extract_established_renderings as extract_established_renderings,
)
from .document_brief import (
    BRIEF_MAX_TOKENS as BRIEF_MAX_TOKENS,
    BRIEF_WIRE_MAX_TOKENS as BRIEF_WIRE_MAX_TOKENS,
    BriefParseError as BriefParseError,
    DocLedger as DocLedger,
    bounded_established_renderings as bounded_established_renderings,
    build_brief_prompt as build_brief_prompt,
    clip_brief_document as clip_brief_document,
    collect_entity_candidates as collect_entity_candidates,
    needs_document_brief as needs_document_brief,
    parse_brief_json as parse_brief_json,
    to_doc_state as to_doc_state,
    validate_brief as validate_brief,
)
from .domain_knowledge import DomainKnowledgeCandidate as DomainKnowledgeCandidate
from .evidence import DocLedgerEntry as DocLedgerEntry
from .evidence import DocState as DocState
from .knowledge_inspect import (
    INSPECT_DEFAULT_EXAMPLES as INSPECT_DEFAULT_EXAMPLES,
    INSPECT_MAX_CONTEXT_EXCERPT_SCALARS as INSPECT_MAX_CONTEXT_EXCERPT_SCALARS,
    INSPECT_MAX_EXAMPLES as INSPECT_MAX_EXAMPLES,
    INSPECT_MAX_RESPONSE_BYTES as INSPECT_MAX_RESPONSE_BYTES,
    INSPECT_MAX_SURFACE_SCALARS as INSPECT_MAX_SURFACE_SCALARS,
    INSPECT_MIN_EXAMPLES as INSPECT_MIN_EXAMPLES,
    InspectDialogueInfo as InspectDialogueInfo,
    InspectDictionaryMeta as InspectDictionaryMeta,
    InspectDossier as InspectDossier,
    InspectDossierRelation as InspectDossierRelation,
    InspectExample as InspectExample,
    InspectOfficialMatch as InspectOfficialMatch,
    InspectPhrase as InspectPhrase,
    InspectRelation as InspectRelation,
    InspectSense as InspectSense,
    KnowledgeInspectResult as KnowledgeInspectResult,
    KnowledgeInspectStatus as KnowledgeInspectStatus,
    KnowledgeProvenance as KnowledgeProvenance,
    inspect_knowledge as inspect_knowledge,
)
from .knowledge_runtime import (
    DEFAULT_MAX_CONTEXT_EN_SCALARS as DEFAULT_MAX_CONTEXT_EN_SCALARS,
    DEFAULT_MAX_CONTEXT_ZH_SCALARS as DEFAULT_MAX_CONTEXT_ZH_SCALARS,
    DEFAULT_MAX_CONTEXTS_PER_HIT as DEFAULT_MAX_CONTEXTS_PER_HIT,
    DEFAULT_MAX_RELATIONS_PER_HIT as DEFAULT_MAX_RELATIONS_PER_HIT,
    DomainKnowledgeQueryResult as DomainKnowledgeQueryResult,
    KnowledgeBaseStatus as KnowledgeBaseStatus,
    KnowledgeReadScope,
    KnowledgeContextSnippet as KnowledgeContextSnippet,
    KnowledgeDecisionReason as KnowledgeDecisionReason,
    KnowledgeEvidenceKind as KnowledgeEvidenceKind,
    KnowledgeMatchReason as KnowledgeMatchReason,
    KnowledgeQueryHit as KnowledgeQueryHit,
    KnowledgeQueryMode as KnowledgeQueryMode,
    KnowledgeRelationDirection as KnowledgeRelationDirection,
    KnowledgeRelationEvidence as KnowledgeRelationEvidence,
    KnowledgeRuntime as KnowledgeRuntime,
    KnowledgeSourceProvenance as KnowledgeSourceProvenance,
    KnowledgeUnavailableError as KnowledgeUnavailableError,
    project_knowledge_query_result as project_knowledge_query_result,
)
from .prompt_references import (
    PROMPT_REFERENCES_MAX_ATTACHMENT_BYTES as PROMPT_REFERENCES_MAX_ATTACHMENT_BYTES,
    PROMPT_REFERENCES_MAX_CALLS as PROMPT_REFERENCES_MAX_CALLS,
    PROMPT_REFERENCES_MAX_ITEMS as PROMPT_REFERENCES_MAX_ITEMS,
    PROMPT_REFERENCES_MAX_RESPONSE_BYTES as PROMPT_REFERENCES_MAX_RESPONSE_BYTES,
    PromptCallAttemptKind as PromptCallAttemptKind,
    PromptCallOutcome as PromptCallOutcome,
    PromptReferenceCall as PromptReferenceCall,
    PromptReferenceCollector as PromptReferenceCollector,
    PromptReferenceItem as PromptReferenceItem,
    PromptReferenceKind as PromptReferenceKind,
    PromptReferenceRecord as PromptReferenceRecord,
    PromptReferencesSnapshot as PromptReferencesSnapshot,
    RenderedPromptReferences as RenderedPromptReferences,
    collect_prompt_references as collect_prompt_references,
    current_prompt_reference_collector as current_prompt_reference_collector,
    project_prompt_references as project_prompt_references,
)
from .provider_capabilities import DEFAULT_PROVIDER_PROFILE
from .sentence import (
    DEFAULT_LLM_MAX_CONCURRENCY,
    DEFAULT_LLM_TIMEOUT_SECONDS as DEFAULT_LLM_TIMEOUT_SECONDS,
    DEFAULT_PARALLEL_EXAMPLES,
    LLMFailureDiagnostic,  # Intentionally re-exported for adapters.
    LLMTranslationError,
    LlmRuntimeConfig as LlmRuntimeConfig,
    ProviderProfile,
    SentenceTranslator,
    TRANSLATION_UNAVAILABLE_NOTICE as TRANSLATION_UNAVAILABLE_NOTICE,
    ConfirmedOfficialTerms,
    llm_configured as _llm_configured,
    log_llm_failure,
    resolve_parallel_examples_default,
    resolve_provider_profile_from_env,
    safe_llm_failure_diagnostic,
)
from .translation_cache import (
    DEFAULT_MAX_ENTRIES as DEFAULT_TRANSLATION_CACHE_MAX_ENTRIES,
    DEFAULT_TTL_SECONDS as DEFAULT_TRANSLATION_CACHE_TTL_SECONDS,
    TranslationCache as TranslationCache,
    TranslationCacheEntry as TranslationCacheEntry,
    build_translation_cache_key as build_translation_cache_key,
)
from .translation_plan import (
    MAX_MEMORY_REFERENCE_SIDE_SCALARS as MAX_MEMORY_REFERENCE_SIDE_SCALARS,
    MAX_MEMORY_REFERENCES as MAX_MEMORY_REFERENCES,
    MEMORY_REFERENCE_MATCH_KINDS as MEMORY_REFERENCE_MATCH_KINDS,
    MemoryReference as MemoryReference,
    MemoryReferenceMatchKind as MemoryReferenceMatchKind,
    OperationExecutionBudget as OperationExecutionBudget,
    detect_document_register,
    detect_register,
)
from .termbase import (
    MAX_TERMBASE_ID_SCALARS as MAX_TERMBASE_ID_SCALARS,
    MAX_TERMBASE_NOTE_SCALARS as MAX_TERMBASE_NOTE_SCALARS,
    MAX_TERMBASE_SOURCE_SCALARS as MAX_TERMBASE_SOURCE_SCALARS,
    MAX_TERMBASE_TARGET_SCALARS as MAX_TERMBASE_TARGET_SCALARS,
    MAX_USER_GLOSSARY_REFERENCES as MAX_USER_GLOSSARY_REFERENCES,
    TERMBASE_DIRECTIONS as TERMBASE_DIRECTIONS,
    TERMBASE_KINDS as TERMBASE_KINDS,
    UserGlossaryReference as UserGlossaryReference,
)
from .translation_policy import LLM_FAILURE_NOTICES, LLM_INPUT_CHAR_LIMIT


LOGGER = logging.getLogger(__name__)

# Long-text translation execution window. ``segmentation-v1`` keeps its
# cross-end wire contract at ``SEGMENT_LIMIT = 1800``; this is the
# application's own per-call window for translating a long manuscript, where
# 4,500 scalars lands ordinary long documents in a single call (the Dev-16
# measurement: 16/16 single-shot, -52.9% calls, -53.1% repeated system tokens,
# zero hard cuts). An operator may override it inside the safe range.
DEFAULT_TRANSLATION_SEGMENT_LIMIT = 4500
MIN_TRANSLATION_SEGMENT_LIMIT = 400
MAX_TRANSLATION_SEGMENT_LIMIT = 12_000
TRANSLATION_SEGMENT_LIMIT_ENV = "WUWATERM_TRANSLATION_SEGMENT_LIMIT"
TRANSLATION_DOCUMENT_BRIEF_ENV = "WUWATERM_TRANSLATION_DOCUMENT_BRIEF"
_TRANSLATION_SWITCH_ON = frozenset({"1", "true", "yes", "on"})
_TRANSLATION_SWITCH_OFF = frozenset({"0", "false", "no", "off"})


# --------------------------------------------------------------------------
# Stable application outcome vocabulary
# --------------------------------------------------------------------------

TranslationKind = Literal[
    "noop", "exact", "fuzzy", "llm", "dictionary_fallback", "error"
]
TranslationDirection = Literal["en", "zh"]
ServiceCapability = Literal[
    "ambiguous-mention-v1",
    "dictionary-fallback-v1",
    "dictionary-identity-v1",
    "hybrid-rag-v1",
    "knowledge-inspect-v1",
    "knowledge-retrieval-v1",
    "localized-terms-candidates-v1",
    "localized-terms-v1",
    "long-doc-ledger-v1",
    "long-text-translation-v1",
    "official-term-collisions-v1",
    "prompt-references-v1",
    "protected-translation-v1",
    "semantic-review-v1",
    "structure-check-v1",
    "targeted-repair-v1",
    "targeted-review-v1",
    "translation-context-v1",
    "translation-stream-v1",
    "unified-snapshot-v1",
    "user-memory-context-v1",
]

KIND_NOOP: Literal["noop"] = "noop"
KIND_EXACT: Literal["exact"] = "exact"
KIND_FUZZY: Literal["fuzzy"] = "fuzzy"
KIND_LLM: Literal["llm"] = "llm"
KIND_DICTIONARY_FALLBACK: Literal["dictionary_fallback"] = "dictionary_fallback"
KIND_ERROR: Literal["error"] = "error"

TRANSLATION_KINDS = frozenset(
    {KIND_NOOP, KIND_EXACT, KIND_FUZZY, KIND_LLM, KIND_DICTIONARY_FALLBACK, KIND_ERROR}
)

# Error codes are part of the published contract: adapters map them to their
# own transport (HTTP status, Telegram notice) but must not invent new ones
# without extending this set.
ERROR_UNAUTHORIZED = "unauthorized"
ERROR_FORBIDDEN = "forbidden"
ERROR_RATE_LIMITED = "rate_limited"
ERROR_PAYLOAD_TOO_LARGE = "payload_too_large"
ERROR_INVALID_REQUEST = "invalid_request"
ERROR_INPUT_TOO_LONG = "input_too_long"
ERROR_LLM_UNAVAILABLE = "llm_unavailable"
ERROR_LLM_BUDGET_EXHAUSTED = "llm_budget_exhausted"
ERROR_KNOWLEDGE_UNAVAILABLE = "knowledge_unavailable"
ERROR_LOCALIZED_TERMS_UNAVAILABLE = "localized_terms_unavailable"
ERROR_INTERNAL = "internal"

TRANSLATION_ERROR_CODES = frozenset(
    {
        ERROR_UNAUTHORIZED, ERROR_FORBIDDEN, ERROR_RATE_LIMITED,
        ERROR_PAYLOAD_TOO_LARGE, ERROR_INVALID_REQUEST, ERROR_INPUT_TOO_LONG,
        ERROR_LLM_UNAVAILABLE, ERROR_LLM_BUDGET_EXHAUSTED,
        ERROR_KNOWLEDGE_UNAVAILABLE, ERROR_LOCALIZED_TERMS_UNAVAILABLE,
        ERROR_INTERNAL,
    }
)

DIRECTION_TO_CHINESE: Literal["zh"] = "zh"
DIRECTION_TO_ENGLISH: Literal["en"] = "en"

# Protocol-neutral pipeline messages. Adapters may replace them; the Telegram
# adapter keeps them verbatim because they are already its published wording.
EMPTY_INPUT_MESSAGE = "Nothing to translate after removing metadata."


def input_too_long_message(limit: int) -> str:
    return f"Input is too long for translation ({limit} character limit)."


# LLM failure reasons raised by :mod:`wuwaterm.sentence`. Only quota
# exhaustion is separable for the caller; everything else is "upstream did not
# answer usably" and must not leak transport detail into the contract.
_BUDGET_REASONS = frozenset({"budget"})


def error_code_for_llm_reason(reason: str | None) -> str:
    """Map an :class:`LLMTranslationError` reason to a contract error code."""
    if reason in _BUDGET_REASONS:
        return ERROR_LLM_BUDGET_EXHAUSTED
    return ERROR_LLM_UNAVAILABLE


def _safe_business_reason(value: object) -> str | None:
    """Return a builtin string without custom hash/equality/string calls."""
    try:
        if not isinstance(value, str):
            return None
        # Calling the builtin directly bypasses a subclass's __str__. Only a
        # plain string can reach set membership and its hash/equality methods.
        normalized = str.__str__(value)
        return normalized if type(normalized) is str else None
    except Exception:
        return None


# --------------------------------------------------------------------------
# Request / result models
# --------------------------------------------------------------------------


KnowledgeRetrievalMode = Literal["auto", "off", "lexical", "hybrid"]
KNOWLEDGE_RETRIEVAL_MODES: tuple[KnowledgeRetrievalMode, ...] = (
    "auto", "off", "lexical", "hybrid"
)


@dataclass(frozen=True)
class TranslationContext:
    """Explicit document context for one translation (translation-context-v1).

    ``before`` is the previous segment and its translation, read-only.
    ``precedents`` are human choices scoped to one earlier occurrence
    (ADR 0019). A present context, even an empty one, also switches on the
    context prompt rules; ``None`` keeps the original prompt byte for byte.

    Two further members are read-only prompt background and carry the same
    promise: an absent or empty value renders nothing, so a request that does
    not set them keeps its bytes.

    * ``document_anchor`` — the bounded active heading, document topic and
      recent entity mentions (ADR 0021 Companion Design 2). It never enters
      ``term_preparation`` or ``skill_references`` admission and never creates a
      lock.
    * ``user_glossary_references`` — matched ``wuwaterm-termbase-v1`` entries
      (ADR 0021 §3). They render as non-binding preference lines, never as
      ``__WUWA_TERM_...__`` placeholders, and an entry that collides with an
      official surface in the same segment is dropped.
    * ``memory_references`` — bounded read-only confirmed translation-memory
      style/phrasing examples (at most 3 items, <= 400 scalars/side). Never
      enters ``term_preparation`` admission or ``LockedSentence.locks``, never
      triggers model-skip, and official game terms strictly take precedence.
    * ``domain_knowledge_candidates`` — opt-in companion ``knowledge.db`` soft
      background candidates (default empty). They render strictly as read-only
      background references, never enter ``LockedSentence.locks``, and require
      ``lock_eligible is False``.
    * ``retrieval_mode`` — opt-in knob for domain knowledge retrieval
      (``auto`` | ``off`` | ``lexical`` | ``hybrid``). ``auto`` uses a mounted,
      revision-matched companion ``knowledge.db`` when available (no-op when
      unmounted); ``off`` disables KB retrieval for this request; ``lexical``
      and ``hybrid`` fail closed unless the server has the corresponding
      capability.
    * ``doc_state`` — optional validated document-level state from the opt-in
      ``DocumentBrief`` pre-analysis (genre, register, topic, confirmed
      renderings, unresolved entities). Read-only background, ``None`` unless
      the brief is enabled and accepted.
    """

    before: ContextBefore | None = None
    precedents: tuple[Precedent, ...] = ()
    document_anchor: DocumentAnchor | None = None
    user_glossary_references: tuple[UserGlossaryReference, ...] = ()
    domain_knowledge_candidates: tuple[DomainKnowledgeCandidate, ...] = ()
    retrieval_mode: KnowledgeRetrievalMode = "auto"
    memory_references: tuple[MemoryReference, ...] = ()
    # Optional explicit text register (announcement|guide|dialogue|general).
    # ``None`` derives the register deterministically from the source text at
    # prompt-build time; an explicit value overrides that derivation and is
    # part of the translation-cache context identity when present.
    register: str | None = None
    doc_state: DocState | None = None
    # Internal source coordinates only. Never serialized into the prompt.
    archive_document: tuple[str, int] | None = field(default=None, repr=False)


PROTECTED_MAX_STRUCTURES = 256
PROTECTED_MAX_VISIBLE_CONTEXT_SCALARS = 32


@dataclass(frozen=True)
class ProtectedTranslationJob:
    """Protocol-neutral protected-segment translation request."""

    visible_segments: tuple[str, ...]
    structures: tuple[ProtectedStructure, ...]
    forced_to_chinese: bool | None = None
    context: TranslationContext | None = None
    fallback_text: str | None = None
    fallback_to_plain: bool = False


@dataclass(frozen=True)
class ProtectedTranslationOutcome:
    """Result of :func:`translate_protected_request_async`."""

    kind: TranslationKind
    text: str
    translated_segments: tuple[str, ...] = ()
    to_chinese: bool = False
    dictionary_miss: bool = False
    protected_used: bool = False
    error_code: str | None = None
    llm_failure: LLMFailureDiagnostic | None = field(
        default=None, compare=False, repr=False
    )

    @property
    def direction(self) -> TranslationDirection:
        return DIRECTION_TO_CHINESE if self.to_chinese else DIRECTION_TO_ENGLISH

    @property
    def failed(self) -> bool:
        return self.kind == KIND_ERROR


@dataclass(frozen=True)
class TranslationJob:
    """One protocol-neutral translation request.

    ``markup`` carries an optional adapter-specific rich-text payload that only
    a matching ``markup_translator`` understands. Adapters without markup pass
    ``None`` and always get plain text back. ``context`` is opt-in and applies
    to the plain-text model path only.
    """

    text: str
    markup: str | None = None
    forced_to_chinese: bool | None = None
    context: TranslationContext | None = None


@dataclass(frozen=True)
class TranslationOutcome:
    """Result of the shared pipeline.

    ``dictionary_miss`` reports that the answer came from the LLM for a short
    query with no locked dictionary term; adapters decide whether and how to
    surface that (the Telegram adapter appends its bilingual flag).
    """

    kind: TranslationKind
    text: str
    to_chinese: bool = False
    dictionary_miss: bool = False
    markup_used: bool = False
    error_code: str | None = None
    llm_failure: LLMFailureDiagnostic | None = field(
        default=None, compare=False, repr=False
    )

    @property
    def direction(self) -> TranslationDirection:
        return DIRECTION_TO_CHINESE if self.to_chinese else DIRECTION_TO_ENGLISH

    @property
    def failed(self) -> bool:
        return self.kind == KIND_ERROR


@dataclass(frozen=True)
class MarkupTranslation:
    """What an adapter's markup translator reports back to the pipeline.

    Exactly one of the three shapes is meaningful:

    * ``text`` set — markup translated successfully.
    * ``fallback_to_plain`` — markup translation is not possible or produced
      structurally broken output; retry the plain path (formatting is lost but
      the request is still answered).
    * ``message`` + ``error_code`` — hard failure; the pipeline stops.
    """

    text: str | None = None
    message: str | None = None
    error_code: str | None = None
    fallback_to_plain: bool = False


_P = ParamSpec("_P")
_R = TypeVar("_R")


class Offload(Protocol):
    def __call__(
        self,
        func: Callable[_P, _R],
        /,
        *args: _P.args,
        **kwargs: _P.kwargs,
    ) -> Awaitable[_R]: ...


MarkupTranslator = Callable[..., Awaitable[MarkupTranslation]]
TextSplitter = Callable[[str, int], Sequence[str]]
# Called immediately before each LLM request, after the concurrency slot is
# held; awaitable results are awaited. Raise to refuse without an upstream call.
LlmCallGuard = Callable[[], None | Awaitable[None]]


# --------------------------------------------------------------------------
# Direction, dictionary and gating helpers
# --------------------------------------------------------------------------


def _resolve_to_chinese(prepared: str, forced_to_chinese: bool | None) -> bool:
    if forced_to_chinese is not None:
        return forced_to_chinese
    cjk = count_cjk(prepared)
    if cjk == 0:
        return True
    return count_latin(prepared) > cjk * 4


# A single-token-ish query: no sentence punctuation, at most 32 characters.
SHORT_QUERY_RE = re.compile(r"^[^\s。！？!?，,；;：:\n]{1,32}$")


def _is_short_query(text: str) -> bool:
    return SHORT_QUERY_RE.match(text) is not None


def _is_ascii_fuzzy_query(text: str) -> bool:
    return bool(text) and text.isascii() and SHORT_QUERY_RE.match(text) is not None


# Fuzzy pinyin answers a query directly only for trustworthy match shapes.
# Substring and acronym matches hijack plain English words, and prefix hits
# only qualify when the query is a 5+ letter valid pinyin sequence. "exact"
# appears when an exact hit had an empty requested-side official and lookup()
# fell through.
_FUZZY_TRUSTED_REASONS = frozenset({"exact", "pinyin"})
_FUZZY_LENGTH_GATED_REASONS = frozenset({"pinyin-prefix"})
_FUZZY_MIN_GATED_QUERY_LEN = 5


def fuzzy_dictionary_answer(
    service: TermService, prepared: str, *, to_chinese: bool
) -> str | None:
    if not _is_ascii_fuzzy_query(prepared):
        return None
    fuzzy = service.lookup(prepared, limit=5)
    best = fuzzy.best
    if best is None or best.score < 80.0:
        return None
    query_ascii = normalize_ascii(prepared)
    if best.reason not in _FUZZY_TRUSTED_REASONS and not (
        best.reason in _FUZZY_LENGTH_GATED_REASONS
        and len(query_ascii) >= _FUZZY_MIN_GATED_QUERY_LEN
        and is_valid_pinyin_sequence(query_ascii)
    ):
        return None
    return best.entry.zh if to_chinese else best.entry.en


def _has_locked_terms(
    translator: SentenceTranslator, text: str, *, to_chinese: bool = False
) -> bool:
    # Direction-aware by necessity: the en->zh path also locks plural
    # inflections of exact English surfaces, so the dictionary-miss signal
    # must ask the same question the translation path asked. Every other
    # direction keeps exact-surface matching.
    return bool(
        translator.lock_terms(text, allow_plural_inflection=to_chinese).locks
    )


def _should_append_dict_miss(
    prepared: str,
    translator: SentenceTranslator,
    translated: str,
    *,
    to_chinese: bool = False,
) -> bool:
    return (
        translated not in LLM_FAILURE_NOTICES
        and _is_short_query(prepared)
        and not _has_locked_terms(translator, prepared, to_chinese=to_chinese)
    )


def split_plain_text(text: str, limit: int = LLM_INPUT_CHAR_LIMIT) -> list[str]:
    """Split ``text`` into <= ``limit`` character chunks on line boundaries.

    The pre-segmentation-v1 splitter. The pipeline no longer uses it; it stays
    importable for adapters and as the evaluation baseline of the old path. Lines are kept whole when they fit; a
    single line longer than ``limit`` is hard-wrapped so no chunk can exceed
    the LLM input bound.

    The contract adapters may rely on: for non-empty input the result is never
    empty, so the caller always makes at least one translation attempt rather
    than silently answering with nothing.
    """
    limit = max(1, int(limit))
    chunks: list[str] = []
    current: list[str] = []
    current_len = 0

    def flush() -> None:
        nonlocal current, current_len
        if current:
            chunks.append("\n".join(current))
            current = []
            current_len = 0

    for line in text.split("\n"):
        while len(line) > limit:
            flush()
            chunks.append(line[:limit])
            line = line[limit:]
        extra = len(line) + (1 if current else 0)
        if current_len + extra > limit:
            flush()
            extra = len(line)
        current.append(line)
        current_len += extra
    flush()
    return [chunk for chunk in chunks if chunk] or ([text] if text else [])


# --------------------------------------------------------------------------
# Shared pipeline
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class TranslationPreparation:
    """Everything the dictionary stage resolved before a model call.

    One request runs the stage once in stream preflight and hands the same
    object to delivery. It is request-scoped state: never cache or reuse it
    for another request, since it embeds that request's prepared text.
    """

    prepared: str
    to_chinese: bool
    outcome: TranslationOutcome | None


def _dictionary_stage(
    service: TermService,
    translator: SentenceTranslator,
    request: TranslationJob,
    input_limit: int,
    model_configured: bool,
) -> TranslationPreparation:
    """Everything before the LLM: prepare, direction, dictionary, size gate."""
    normalized_input = normalize_prose_text(request.text)
    prepared = translator.prepare_text(request.text)
    if not prepared:
        return TranslationPreparation(
            "", False, TranslationOutcome(kind=KIND_NOOP, text=EMPTY_INPUT_MESSAGE)
        )
    # Direction is auto-detected from the normalized user text before speaker
    # prefixes are rewritten to English names, so Chinese speaker dialogue keeps
    # zh->en direction. Dictionary and LLM use the same direction.
    to_chinese = _resolve_to_chinese(normalized_input, request.forced_to_chinese)
    exact = translator.preferred_exact_entry(prepared, service=service)
    if exact is not None:
        official = exact.zh if to_chinese else exact.en
        if official:
            return TranslationPreparation(
                prepared,
                to_chinese,
                TranslationOutcome(
                    kind=KIND_EXACT, text=official, to_chinese=to_chinese
                ),
            )
    fuzzy_answer = fuzzy_dictionary_answer(service, prepared, to_chinese=to_chinese)
    if fuzzy_answer:
        return TranslationPreparation(
            prepared,
            to_chinese,
            TranslationOutcome(kind=KIND_FUZZY, text=fuzzy_answer, to_chinese=to_chinese),
        )
    if len(request.text if model_configured else prepared) > input_limit:
        return TranslationPreparation(
            prepared,
            to_chinese,
            TranslationOutcome(
                kind=KIND_ERROR,
                text=input_too_long_message(input_limit),
                to_chinese=to_chinese,
                error_code=ERROR_INPUT_TOO_LONG,
            ),
        )
    return TranslationPreparation(prepared, to_chinese, None)


def _llm_failure_outcome(
    exc: LLMTranslationError, to_chinese: bool
) -> TranslationOutcome:
    try:
        raw_reason = getattr(exc, "reason", None)
    except Exception:
        raw_reason = None
    business_reason = _safe_business_reason(raw_reason)
    diagnostic = safe_llm_failure_diagnostic(exc)
    # The pipeline swallows the exception by contract (callers get an outcome).
    # Keep the safe diagnostic on the outcome so an HTTP adapter can correlate
    # it with its server-minted request id without exposing exception text, and
    # log its fixed-vocabulary detail so a rejected 200-OK answer is
    # distinguishable from a provider failure after the fact.
    log_llm_failure(diagnostic)
    return TranslationOutcome(
        kind=KIND_ERROR,
        text=exc.user_message,
        to_chinese=to_chinese,
        # Diagnostics cannot override the original reason's business meaning.
        error_code=error_code_for_llm_reason(business_reason),
        llm_failure=diagnostic,
    )


CONTEXT_BEFORE_SCALARS = _semantic_contract.MAX_CONTEXT_SCALARS


def _tail(text: str, limit: int = CONTEXT_BEFORE_SCALARS) -> str:
    return text[-limit:] if len(text) > limit else text


def _strip_separators(text: str) -> str:
    start, end = 0, len(text)
    while start < end and text[start] in _SEGMENT_WHITESPACE:
        start += 1
    while end > start and text[end - 1] in _SEGMENT_WHITESPACE:
        end -= 1
    return text[start:end]


def _effective_retrieval_mode(
    explicit_mode: KnowledgeRetrievalMode,
    context: TranslationContext | None,
) -> KnowledgeRetrievalMode:
    if explicit_mode != "auto":
        return explicit_mode
    if context is not None:
        return context.retrieval_mode
    return "auto"


def _retrieval_mode_error(
    mode: KnowledgeRetrievalMode,
    translator: SentenceTranslator,
) -> str | None:
    if mode not in KNOWLEDGE_RETRIEVAL_MODES:
        return "retrieval_mode is not valid"
    if mode == "hybrid":
        return f"{CAPABILITY_HYBRID_RAG} capability is not enabled"
    if mode == "lexical":
        checker = getattr(translator, "knowledge_retrieval_available", None)
        available = bool(checker()) if callable(checker) else False
        if not available:
            return f"{CAPABILITY_KNOWLEDGE_RETRIEVAL} capability is not enabled"
    return None


async def _retrieval_mode_failure(
    translator: SentenceTranslator,
    effective_mode: KnowledgeRetrievalMode,
    offload: Offload | None,
) -> str | None:
    """The refusal for an unusable retrieval mode, or ``None`` when it is fine."""
    if effective_mode in KNOWLEDGE_RETRIEVAL_MODES and effective_mode not in (
        "lexical",
        "hybrid",
    ):
        return None
    return await _offloaded(
        offload, _retrieval_mode_error, effective_mode, translator
    )


async def _offloaded(
    offload: Offload | None, function: Callable[..., Any], /, *args: Any, **kwargs: Any
) -> Any:
    """Call ``function`` inline, or through ``offload`` when the caller has one."""
    if offload is None:
        return function(*args, **kwargs)
    return await offload(function, *args, **kwargs)


def _cache_replay(
    cache: TranslationCache | None,
    key: str | None,
    collector: PromptReferenceCollector | None,
) -> TranslationCacheEntry | None:
    """Return this request's cached entry, replaying its prompt references.

    A ``None`` key means the request may not use the cache at all, which is
    also why the hit/miss counter is only touched when it may.
    """
    if cache is None or key is None:
        return None
    cached = cache.get(key)
    if cached is None:
        request_trace.note_cache_hit(False)
        return None
    if collector is not None and cached.prompt_references is not None:
        collector.replay_snapshot(cached.prompt_references)
    request_trace.note_cache_hit(True)
    return cached


def _cache_store(
    cache: TranslationCache | None,
    key: str | None,
    collector: PromptReferenceCollector | None,
    text: str,
    *,
    translated_segments: tuple[str, ...] = (),
    to_chinese: bool,
    dictionary_miss: bool,
    protected_used: bool = False,
) -> None:
    """Cache one publishable LLM outcome, when this request has a cache key."""
    if cache is None or key is None:
        return
    cache.put(
        key,
        text=text,
        translated_segments=translated_segments,
        to_chinese=to_chinese,
        dictionary_miss=dictionary_miss,
        protected_used=protected_used,
        prompt_references=(collector.snapshot() if collector is not None else None),
    )


def _deadline_refusal(op_budget: OperationExecutionBudget) -> str | None:
    """``cancelled`` or ``timeout`` when no further work may start, else ``None``."""
    if op_budget.is_cancelled:
        return "cancelled"
    if op_budget.deadline_expired():
        return "timeout"
    return None


def _budget_refusal(
    op_budget: OperationExecutionBudget,
) -> LLMTranslationError | None:
    """The failure for work the budget already forbids: cancelled, expired, spent."""
    reason = _deadline_refusal(op_budget)
    if reason is not None:
        return LLMTranslationError(TRANSLATION_UNAVAILABLE_NOTICE, reason=reason)
    if op_budget.calls_used > 0 and not op_budget.try_consume_html_fallback():
        return LLMTranslationError(
            TRANSLATION_UNAVAILABLE_NOTICE, reason="operation_budget"
        )
    return None


def _plain_to_protected_outcome(
    outcome: TranslationOutcome,
) -> ProtectedTranslationOutcome:
    """Publish a plain-text outcome (error or fallback) as a protected one."""
    return ProtectedTranslationOutcome(
        kind=outcome.kind,
        text=outcome.text,
        translated_segments=(),
        to_chinese=outcome.to_chinese,
        dictionary_miss=outcome.dictionary_miss,
        protected_used=False,
        error_code=outcome.error_code,
        llm_failure=outcome.llm_failure,
    )


def _dictionary_fallback_outcome(outcome: TranslationOutcome) -> TranslationOutcome:
    """Relabel an unconfigured-model result as the dictionary fallback."""
    return TranslationOutcome(
        kind=KIND_DICTIONARY_FALLBACK,
        text=outcome.text,
        to_chinese=outcome.to_chinese,
        dictionary_miss=outcome.dictionary_miss,
        markup_used=outcome.markup_used,
    )


async def _lookup_translation_cache(
    translation_cache: TranslationCache | None,
    translator: SentenceTranslator,
    *,
    offload: Offload | None,
    enabled: bool,
    request_kind: str,
    to_chinese: bool,
    retrieval_mode: KnowledgeRetrievalMode,
    **key_kwargs: Any,
) -> tuple[str | None, PromptReferenceCollector | None, TranslationCacheEntry | None]:
    if not (enabled and translation_cache is not None and translation_cache.enabled):
        return None, None, None
    collector = current_prompt_reference_collector()
    cache_key: str = await _offloaded(
        offload,
        build_translation_cache_key,
        translator,
        request_kind=request_kind,
        to_chinese=to_chinese,
        retrieval_mode=retrieval_mode,
        include_prompt_references=collector is not None,
        **key_kwargs,
    )
    return cache_key, collector, _cache_replay(translation_cache, cache_key, collector)


def _effective_llm_config(
    translator: SentenceTranslator | None,
    llm_config: LlmRuntimeConfig | None,
) -> LlmRuntimeConfig | None:
    if llm_config is not None:
        return llm_config
    if translator is None:
        return None
    return getattr(translator, "llm_config", None)


def _is_llm_configured(llm_config: LlmRuntimeConfig | None = None) -> bool:
    if llm_config is not None:
        return llm_config.is_configured()
    return llm_configured()


def _finalize_plain_outcome(
    outcome: TranslationOutcome,
    *,
    allow_dictionary_fallback: bool,
    translation_cache: TranslationCache | None,
    cache_key: str | None,
    collector: PromptReferenceCollector | None,
    llm_config: LlmRuntimeConfig | None = None,
) -> TranslationOutcome:
    if (
        allow_dictionary_fallback
        and outcome.kind == KIND_LLM
        and not _is_llm_configured(llm_config)
    ):
        return _dictionary_fallback_outcome(outcome)
    if outcome.kind == KIND_LLM:
        _cache_store(
            translation_cache,
            cache_key,
            collector,
            outcome.text,
            to_chinese=outcome.to_chinese,
            dictionary_miss=outcome.dictionary_miss,
        )
    return outcome


def _store_protected_outcome(
    outcome: ProtectedTranslationOutcome,
    *,
    translation_cache: TranslationCache | None,
    cache_key: str | None,
    collector: PromptReferenceCollector | None,
) -> ProtectedTranslationOutcome:
    if outcome.kind == KIND_LLM:
        _cache_store(
            translation_cache,
            cache_key,
            collector,
            outcome.text,
            translated_segments=outcome.translated_segments,
            to_chinese=outcome.to_chinese,
            dictionary_miss=outcome.dictionary_miss,
            protected_used=outcome.protected_used,
        )
    return outcome


def _confirmed_official_terms(
    translator: object, text: str, translated: str, *, to_chinese: bool
) -> ConfirmedOfficialTerms:
    """Official terms the segment confirmed, tolerating older translators.

    ``confirmed_official_terms`` is the current interface; a translator that
    only implements the earlier ``confirmed_official_renderings`` still
    contributes its context-sensitive pairs.
    """
    confirmed = getattr(translator, "confirmed_official_terms", None)
    if callable(confirmed):
        try:
            return confirmed(text, translated, to_chinese=to_chinese)
        except Exception:
            return ConfirmedOfficialTerms()
    legacy = getattr(translator, "confirmed_official_renderings", None)
    if callable(legacy):
        try:
            return ConfirmedOfficialTerms(
                context_sensitive=tuple(
                    legacy(text, translated, to_chinese=to_chinese)
                )
            )
        except Exception:
            return ConfirmedOfficialTerms()
    return ConfirmedOfficialTerms()


def document_brief_enabled() -> bool:
    """Opt-in DocumentBrief pre-analysis; off until the Dev live gate passes."""
    raw = os.getenv(TRANSLATION_DOCUMENT_BRIEF_ENV, "").strip().casefold()
    if not raw:
        return False
    if raw in _TRANSLATION_SWITCH_ON:
        return True
    if raw in _TRANSLATION_SWITCH_OFF:
        return False
    LOGGER.warning(
        "unknown %s value; document brief stays off", TRANSLATION_DOCUMENT_BRIEF_ENV
    )
    return False


def resolve_translation_segment_limit(explicit: int | None = None) -> int:
    """Resolve the long-text execution window with a bounded env override.

    ``segmentation-v1`` itself stays at ``SEGMENT_LIMIT = 1800``; this is the
    application's per-call slicing limit for long manuscript translation.
    """
    if explicit is not None:
        if (
            isinstance(explicit, bool)
            or not isinstance(explicit, int)
            or not MIN_TRANSLATION_SEGMENT_LIMIT
            <= explicit
            <= MAX_TRANSLATION_SEGMENT_LIMIT
        ):
            raise ValueError(
                "segment_limit must be an integer between "
                f"{MIN_TRANSLATION_SEGMENT_LIMIT} and "
                f"{MAX_TRANSLATION_SEGMENT_LIMIT}"
            )
        return explicit
    raw = os.getenv(TRANSLATION_SEGMENT_LIMIT_ENV, "").strip()
    if not raw:
        return DEFAULT_TRANSLATION_SEGMENT_LIMIT
    try:
        value = int(raw, 10)
    except ValueError:
        LOGGER.warning(
            "invalid %s; using %s",
            TRANSLATION_SEGMENT_LIMIT_ENV,
            DEFAULT_TRANSLATION_SEGMENT_LIMIT,
        )
        return DEFAULT_TRANSLATION_SEGMENT_LIMIT
    if not MIN_TRANSLATION_SEGMENT_LIMIT <= value <= MAX_TRANSLATION_SEGMENT_LIMIT:
        LOGGER.warning(
            "%s=%s is outside [%s, %s]; using %s",
            TRANSLATION_SEGMENT_LIMIT_ENV,
            raw,
            MIN_TRANSLATION_SEGMENT_LIMIT,
            MAX_TRANSLATION_SEGMENT_LIMIT,
            DEFAULT_TRANSLATION_SEGMENT_LIMIT,
        )
        return DEFAULT_TRANSLATION_SEGMENT_LIMIT
    return value


def _callable_accepts_keyword(target: Callable[..., Any], name: str) -> bool:
    """Whether ``target`` accepts ``name``, directly or through ``**kwargs``."""
    try:
        parameters = inspect.signature(target).parameters
    except (TypeError, ValueError):
        return False
    if name in parameters:
        return True
    return any(
        parameter.kind is inspect.Parameter.VAR_KEYWORD
        for parameter in parameters.values()
    )


def _document_brief_extra_body(translator: object) -> dict[str, Any]:
    """Provider wire fields that turn hidden reasoning off for the brief call.

    Reuses the provider profile's own ``disabled`` resolution instead of
    spelling a second thinking protocol here. A profile that cannot disable
    thinking resolves to an empty body, and the request omits the field.
    """
    profile = getattr(translator, "provider_profile", None)
    if not isinstance(profile, ProviderProfile):
        profile = DEFAULT_PROVIDER_PROFILE
    return dict(profile.reasoning_extra_body("disabled"))


async def _maybe_document_brief(
    translator: SentenceTranslator,
    text: str,
    *,
    to_chinese: bool,
    multi_segment: bool,
    segment_count: int,
    context: TranslationContext | None,
    before_llm_call: LlmCallGuard | None,
    execution_budget: OperationExecutionBudget,
    llm_config: LlmRuntimeConfig | None,
) -> DocState | None:
    """One opt-in, bounded DocumentBrief request, validated before use.

    Returns ``None`` without a call for a short single-segment document, a
    translator without the shared chat completion interface, or a budget too
    tight to leave one call per segment. A failed or malformed brief is
    ignored: the optional background never blocks ordinary translation.
    """
    if not document_brief_enabled():
        return None
    if not needs_document_brief(text, multi_segment=multi_segment):
        return None
    complete = getattr(translator, "complete_chat_async", None)
    if not callable(complete):
        return None
    remaining = execution_budget.remaining_calls
    if remaining is not None and remaining <= segment_count:
        return None
    visible_text = clip_brief_document(text)
    glossary_rows: list[tuple[str, str, str]] = []
    if context is not None:
        direction = "zh" if to_chinese else "en"
        for reference in context.user_glossary_references:
            if reference.direction == direction:
                glossary_rows.append((reference.source, reference.target, "user"))
    locked = None
    lock_with_references = getattr(translator, "_lock_terms_with_references", None)
    if callable(lock_with_references):
        try:
            locked = lock_with_references(
                text,
                to_chinese=to_chinese,
                allow_plural_inflection=to_chinese,
                allow_nfkc_spelling=True,
            )
        except Exception:
            locked = None
    if locked is None:
        lock_terms = getattr(translator, "lock_terms", None)
        if callable(lock_terms):
            try:
                locked = lock_terms(text, allow_plural_inflection=to_chinese)
            except Exception:
                locked = None
    if locked is not None:
        for _placeholder, zh, en in getattr(locked, "locks", ()):
            if not isinstance(zh, str) or not isinstance(en, str):
                continue
            source, target = (en, zh) if to_chinese else (zh, en)
            if source and target:
                glossary_rows.append((source, target, "official"))
        for reference in getattr(locked, "references", ()):
            source = getattr(reference, "source", "")
            target = getattr(reference, "zh" if to_chinese else "en", "")
            if isinstance(source, str) and isinstance(target, str) and source and target:
                glossary_rows.append((source, target, "official"))
    try:
        candidates = collect_entity_candidates(
            visible_text, glossary=tuple(glossary_rows)
        )
        messages = build_brief_prompt(
            visible_text,
            candidates,
            target_language="Chinese" if to_chinese else "English",
        )
        cfg_kwargs: dict[str, Any] = (
            {"llm_config": llm_config} if llm_config is not None else {}
        )
        brief_kwargs: dict[str, Any] = {}
        disabled_thinking = _document_brief_extra_body(translator)
        if disabled_thinking and _callable_accepts_keyword(complete, "extra_body"):
            brief_kwargs["extra_body"] = disabled_thinking
        raw = await complete(
            messages,
            purpose="document_brief",
            max_tokens=BRIEF_WIRE_MAX_TOKENS,
            response_format={"type": "json_object"},
            before_llm_call=before_llm_call,
            execution_budget=execution_budget,
            **brief_kwargs,
            **cfg_kwargs,
        )
    except Exception:
        LOGGER.warning("document brief request failed; continuing without a brief")
        return None
    try:
        payload = parse_brief_json(raw)
    except BriefParseError:
        LOGGER.warning("document brief response was not a strict JSON object; ignoring it")
        return None
    validation = validate_brief(
        payload,
        candidates=candidates,
        source_text=visible_text,
        max_tokens=BRIEF_MAX_TOKENS,
    )
    return to_doc_state(validation.brief, candidates=candidates)


def _segment_register(
    core: str,
    *,
    explicit: str | None,
    document: str,
) -> str | None:
    """The register to pass for one segment, or None to let the plan derive it.

    An explicit caller register wins everywhere. Otherwise a segment with no
    strong local signal inherits the document's dominant register; a segment
    with its own signal keeps it, and None keeps the plan's own derivation (and
    the request cache key, which records an explicit register) byte-identical.
    """
    if explicit is not None:
        return explicit
    if document != "general" and detect_register(core) == "general":
        return document
    return None


async def _translate_long_plain_text(
    translator: SentenceTranslator,
    text: str,
    *,
    to_chinese: bool,
    context: TranslationContext | None = None,
    before_llm_call: LlmCallGuard | None = None,
    on_segment: Callable[[object, str], None | Awaitable[None]] | None = None,
    should_cancel: Callable[[], bool] | None = None,
    execution_budget: OperationExecutionBudget | None = None,
    retrieval_mode: KnowledgeRetrievalMode = "auto",
    llm_config: LlmRuntimeConfig | None = None,
    knowledge_scope: KnowledgeReadScope | None = None,
    segment_limit: int | None = None,
) -> TranslationOutcome:
    """Translate segment by segment, keeping every separator verbatim.

    Output is ``Σ (leading_i + translate(core_i) + trailing_i)`` over the
    segmentation-v1 segments of ``text``. The long-text execution window
    defaults to ``DEFAULT_TRANSLATION_SEGMENT_LIMIT`` (4,500 scalars, with the
    bounded ``WUWATERM_TRANSLATION_SEGMENT_LIMIT`` override) while the shared
    segmentation-v1 wire contract keeps its 1,800-scalar limit. Each segment
    is sent with the one before it (at most 400 scalars per side, the end
    nearest this segment) as read-only context. A multi-segment document also
    carries a bounded document anchor per segment (ADR 0021 Companion Design
    2) unless the caller supplied one; a single-segment request carries none.
    That anchor carries the document's heading breadcrumb, kept by one heading
    stack fed as segments finish, so a chapter name survives long after
    ``ANCHOR_SEGMENT_WINDOW`` has moved past it. Only confirmed renderings
    (``official``/``user``) cross segment boundaries: automatic harvests are
    suppressed and never become anchor authority. A segment with no strong
    register signal of its own inherits the document's dominant register, so
    adjacent segments do not flip between registers. A request's explicit
    context seeds the first segment and its precedents go with every one.
    When ``WUWATERM_TRANSLATION_DOCUMENT_BRIEF`` is on, one bounded brief
    pre-analysis runs first and its validated ``DocState`` is attached to
    every segment context.
    """
    segments = (
        plan_translation_stream_segments(text, segment_limit=segment_limit)
        if on_segment is not None
        else tuple(_segment_text(text, limit=resolve_translation_segment_limit(segment_limit)))
    )
    segment_cores = [text[s.core_start : s.core_end] for s in segments]
    non_empty_segments = sum(1 for core in segment_cores if core)
    # A caller's explicit anchor always wins. Otherwise a document of more than
    # one non-empty segment derives one per segment from the segments before
    # it, so a long guide keeps its heading, topic and names after the first
    # segment. A single-segment request stays byte-for-byte what it was: there
    # is no earlier segment to derive an anchor from and none is injected.
    explicit_document_anchor = (
        context.document_anchor if context is not None else None
    )
    derive_document_anchor = explicit_document_anchor is None and non_empty_segments > 1
    # The opt-in brief pays one extra model call, so the internal per-operation
    # budget reserves room beside every segment instead of eating a segment's
    # corrective allowance.
    use_document_brief = (
        document_brief_enabled()
        and callable(getattr(translator, "complete_chat_async", None))
        and needs_document_brief(text, multi_segment=non_empty_segments > 1)
    )
    op_budget = execution_budget or OperationExecutionBudget.for_segments(
        non_empty_segments + (1 if use_document_brief else 0)
    )
    pieces: list[str] = []
    before = context.before if context is not None else None
    precedents = context.precedents if context is not None else ()
    glossary = context.user_glossary_references if context is not None else ()
    memory_refs = context.memory_references if context is not None else ()
    domain_knowledge = (
        context.domain_knowledge_candidates if context is not None else ()
    )
    effective_mode = _effective_retrieval_mode(retrieval_mode, context)
    # Only confirmed renderings (official/user) cross a segment boundary.
    # Automatic harvests are suppressed by the ledger (ADR 0026 revision): a
    # wrong first-pass guess can no longer become authority for later segments.
    confirmed_ledger = DocLedger()
    # How many finished segments used each confirmed source. A source that
    # recurs across segments is the better use of a slot when the cap forces a
    # choice, so a one-off confirmation loses to an established name.
    rendering_support: dict[str, int] = {}
    # One heading stack for the whole document, fed as segments finish. It is
    # what keeps a chapter breadcrumb alive past ANCHOR_SEGMENT_WINDOW, and it
    # costs one pass over the text rather than a rescan per segment.
    section_tracker = SectionPathTracker()
    # A document's register is one decision, not one per segment: a neutral
    # transition paragraph must inherit it instead of flipping to ``general``.
    # Only a segment with no strong local signal inherits, and only when the
    # caller did not set a register, so every other request keeps its bytes
    # (and its cache key, which records an explicit register).
    explicit_register = context.register if context is not None else None
    document_register = (
        detect_document_register([core for core in segment_cores if core])
        if non_empty_segments > 1 and explicit_register is None
        else "general"
    )
    previous_core = ""
    with op_budget.activate(), (knowledge_scope or KnowledgeReadScope()).track():
        document_state = (
            await _maybe_document_brief(
                translator,
                text,
                to_chinese=to_chinese,
                multi_segment=non_empty_segments > 1,
                segment_count=non_empty_segments,
                context=context,
                before_llm_call=before_llm_call,
                execution_budget=op_budget,
                llm_config=llm_config,
            )
            if use_document_brief
            else None
        )
        if document_state is not None:
            for entry in document_state.authoritative_renderings():
                confirmed_ledger.record(
                    entry.source_surface, entry.target_rendering, entry.authority
                )
        for index, segment in enumerate(segments):
            if should_cancel is not None and should_cancel():
                raise asyncio.CancelledError()
            core = segment_cores[index]
            if not core:
                raw_ws = text[segment.start : segment.end]
                if on_segment is not None:
                    maybe_ws = on_segment(segment, raw_ws)
                    if inspect.isawaitable(maybe_ws):
                        await maybe_ws
                pieces.append(raw_ws)
                continue
            document_anchor: DocumentAnchor | None
            if derive_document_anchor and index > 0:
                # Priority when the rendering cap forces a choice: sources
                # the upcoming segment itself uses, then renderings recurring
                # in the just-finished segment, then names seen in two or more
                # finished segments, then one-off confirmations. The bounded
                # projection enforces both the 12-entry and 720-scalar caps.
                def _rendering_rank(
                    item: tuple[int, DocLedgerEntry],
                ) -> tuple[int, int, int]:
                    position, entry = item
                    support = rendering_support.get(
                        entry.source_surface.casefold(), 0
                    )
                    if entry.source_surface in core:
                        tier = 0
                    elif entry.source_surface in previous_core:
                        tier = 1
                    elif support >= 2:
                        tier = 2
                    else:
                        tier = 3
                    return (tier, -support, position)

                ordered_entries = [
                    entry
                    for _position, entry in sorted(
                        enumerate(confirmed_ledger.authoritative()),
                        key=_rendering_rank,
                    )
                ]
                document_anchor = extract_document_anchor(
                    segment_cores,
                    index,
                    established_renderings=bounded_established_renderings(
                        ordered_entries
                    ),
                    section_path=section_tracker.path,
                )
                if (
                    document_state is not None
                    and document_state.topic
                    and not document_anchor.topic
                ):
                    document_anchor = build_document_anchor(
                        topic=document_state.topic,
                        section_heading=document_anchor.section_heading,
                        active_entities=document_anchor.active_entities,
                        established_renderings=document_anchor.established_renderings,
                        section_path=document_anchor.section_path,
                        entity_profiles=document_anchor.entity_profiles,
                    )
            else:
                document_anchor = explicit_document_anchor
            refusal_reason = _deadline_refusal(op_budget)
            if refusal_reason is not None:
                return _llm_failure_outcome(
                    LLMTranslationError(
                        TRANSLATION_UNAVAILABLE_NOTICE, reason=refusal_reason
                    ),
                    to_chinese,
                )
            try:
                cfg_kwargs: dict[str, Any] = (
                    {"llm_config": llm_config} if llm_config is not None else {}
                )
                translated = await translator.translate_async(
                    core,
                    to_chinese=to_chinese,
                    propagate_errors=True,
                    before_llm_call=before_llm_call,
                    context=TranslationContext(
                        before=before,
                        precedents=precedents,
                        document_anchor=document_anchor,
                        user_glossary_references=glossary,
                        memory_references=memory_refs,
                        domain_knowledge_candidates=domain_knowledge,
                        retrieval_mode=effective_mode,
                        register=_segment_register(
                            core,
                            explicit=explicit_register,
                            document=document_register,
                        ),
                        doc_state=document_state,
                        archive_document=(text, segment.core_start),
                    ),
                    execution_budget=op_budget,
                    **cfg_kwargs,
                )
            except LLMTranslationError as exc:
                return _llm_failure_outcome(exc, to_chinese)
            translated = _strip_separators(translated)
            if derive_document_anchor and index < len(segments) - 1:
                official = _confirmed_official_terms(
                    translator, core, translated, to_chinese=to_chinese
                )
                # A routine official surface re-locks in every later segment it
                # appears in: an anchor entry naming it is redundant at best
                # and an earlier mistranslation at worst, so it never takes a
                # slot. Context-sensitive official pairs are the only automatic
                # harvest allowed to cross segments, and they are recorded as
                # official confirmations rather than auto guesses.
                confirmed_ledger.discard_sources(official.routine_surfaces)
                for source, target in official.context_sensitive:
                    confirmed_ledger.record(source, target, "official")
                # A source that keeps appearing is worth a slot; one that was
                # confirmed once and never returned is the first thing to drop.
                for entry in confirmed_ledger.authoritative():
                    if entry.source_surface in core:
                        key = entry.source_surface.casefold()
                        rendering_support[key] = rendering_support.get(key, 0) + 1
            if on_segment is not None:
                maybe_seg = on_segment(segment, translated)
                if inspect.isawaitable(maybe_seg):
                    await maybe_seg
            pieces.append(
                text[segment.start : segment.core_start]
                + translated
                + text[segment.core_end : segment.end]
            )
            previous_core = core
            before = ContextBefore(source=_tail(core), target=_tail(translated))
            section_tracker.feed(core)
    result = "".join(pieces)
    # The whole document is the unit a customer receives, so a tag pair that
    # spans two segments is judged here, on the reassembled text, after every
    # segment: a fragment could not judge it, and half a document is never
    # delivered. This runs after any per-segment repair, and a failure counts
    # as a failed operation, exactly like a segment failure.
    if _structural_checks.paired_tag_integrity(text, result) is False:
        return _llm_failure_outcome(
            LLMTranslationError(
                TRANSLATION_UNAVAILABLE_NOTICE, reason="invalid_response"
            ),
            to_chinese,
        )
    return TranslationOutcome(kind=KIND_LLM, text=result, to_chinese=to_chinese)


async def _translate_plain_async(
    translator: SentenceTranslator,
    prepared: str,
    *,
    to_chinese: bool,
    before_llm_call: LlmCallGuard | None = None,
    context: TranslationContext | None = None,
    source_text: str,
    execution_budget: OperationExecutionBudget | None = None,
    retrieval_mode: KnowledgeRetrievalMode = "auto",
    llm_config: LlmRuntimeConfig | None = None,
) -> TranslationOutcome:
    effective_mode = _effective_retrieval_mode(retrieval_mode, context)
    extra_kwargs: dict[str, Any] = {}
    if effective_mode != "auto":
        extra_kwargs["retrieval_mode"] = effective_mode
    if llm_config is not None:
        extra_kwargs["llm_config"] = llm_config
    if context is not None:
        extra_kwargs["context"] = context
    try:
        translated = await translator.translate_async(
            source_text,
            to_chinese=to_chinese,
            propagate_errors=True,
            before_llm_call=before_llm_call,
            execution_budget=execution_budget,
            **extra_kwargs,
        )
    except LLMTranslationError as exc:
        return _llm_failure_outcome(exc, to_chinese)
    return TranslationOutcome(
        kind=KIND_LLM,
        text=translated,
        to_chinese=to_chinese,
        dictionary_miss=_should_append_dict_miss(
            prepared, translator, translated, to_chinese=to_chinese
        ),
    )


TRANSLATION_STREAM_PROTOCOL_VERSION = 1


def resolve_translation_direction(
    text: str, *, forced_to_chinese: bool | None = None
) -> TranslationDirection:
    """Resolve the canonical target direction (`en` or `zh`) for ``text``."""
    return "zh" if _resolve_to_chinese(normalize_prose_text(text), forced_to_chinese) else "en"


@dataclass(frozen=True)
class TranslationStreamPreflight:
    """Pre-stream result deciding whether to reject with JSON or open SSE.

    ``dictionary_preparation`` is the dictionary stage this preflight already
    ran for the same request. Delivery may consume it once so the request does
    not repeat the lookup; it is single-request state and must never be cached
    or shared with another request.
    """

    to_chinese: bool
    is_long_plain: bool
    segments: tuple[object, ...]
    outcome: TranslationOutcome | None = None
    dictionary_preparation: TranslationPreparation | None = None


def plan_translation_stream_segments(
    text: str, *, segment_limit: int | None = None
) -> tuple[Segment, ...]:
    """Share exact offsets between SSE preflight and delivery."""
    limit = resolve_translation_segment_limit(segment_limit)
    regular = tuple(_segment_text(text, limit=limit))
    if len(text) <= limit or not regular or regular[0].end <= 1800:
        return regular
    # Keep the first complete paragraph group. Repack the tail with the
    # usual window, retaining native whitespace ownership and hard cuts.
    spans = paragraph_spans(text, single_newline_paragraphs=True)
    for (_, end), (cut, _) in zip(spans, spans[1:]):
        if cut > 1800:
            break
        if end - regular[0].core_start < 600:
            continue
        tail = _segment_text(text[cut:], limit=limit)
        if len(tail) > len(regular):
            return regular
        return (
            *_segment_text(text[:cut], limit=limit),
            *(Segment(s.start + cut, s.end + cut, s.core_start + cut,
                      s.core_end + cut, s.hard_cut) for s in tail),
        )
    return regular


async def preflight_translation_stream(
    service: TermService,
    translator: SentenceTranslator,
    request: TranslationJob,
    *,
    input_limit: int = LLM_INPUT_CHAR_LIMIT,
    offload: Offload | None = None,
    retrieval_mode: KnowledgeRetrievalMode = "auto",
    llm_config: LlmRuntimeConfig | None = None,
) -> TranslationStreamPreflight:
    """Run dictionary/size/mode checks before committing HTTP 200 SSE headers."""
    effective_llm_config = _effective_llm_config(translator, llm_config)
    effective_mode = _effective_retrieval_mode(retrieval_mode, request.context)
    mode_error = await _retrieval_mode_failure(translator, effective_mode, offload)
    if mode_error is not None:
        return TranslationStreamPreflight(
            to_chinese=bool(request.forced_to_chinese),
            is_long_plain=False,
            segments=(),
            outcome=TranslationOutcome(
                kind=KIND_ERROR,
                text=mode_error,
                to_chinese=bool(request.forced_to_chinese),
                error_code=ERROR_INVALID_REQUEST,
            ),
        )
    model_configured = _is_llm_configured(effective_llm_config)
    stage: TranslationPreparation = await _offloaded(
        offload,
        _dictionary_stage,
        service,
        translator,
        request,
        input_limit,
        model_configured,
    )
    if stage.outcome is not None:
        return TranslationStreamPreflight(
            to_chinese=stage.to_chinese,
            is_long_plain=False,
            segments=(),
            outcome=stage.outcome,
        )
    is_long_plain = (
        len(request.text if model_configured else stage.prepared) > LLM_INPUT_CHAR_LIMIT
    )
    segments = (
        plan_translation_stream_segments(request.text) if is_long_plain else ()
    )
    return TranslationStreamPreflight(
        to_chinese=stage.to_chinese,
        is_long_plain=is_long_plain,
        segments=segments,
        outcome=None,
        dictionary_preparation=stage,
    )


async def translate_request_async(
    service: TermService,
    translator: SentenceTranslator,
    request: TranslationJob,
    *,
    input_limit: int = LLM_INPUT_CHAR_LIMIT,
    markup_translator: MarkupTranslator | None = None,
    splitter: TextSplitter | None = None,
    before_llm_call: LlmCallGuard | None = None,
    on_segment: Callable[[object, str], None | Awaitable[None]] | None = None,
    should_cancel: Callable[[], bool] | None = None,
    offload: Offload | None = None,
    execution_budget: OperationExecutionBudget | None = None,
    allow_dictionary_fallback: bool = False,
    retrieval_mode: KnowledgeRetrievalMode = "auto",
    translation_cache: TranslationCache | None = None,
    llm_config: LlmRuntimeConfig | None = None,
    dictionary_preparation: TranslationPreparation | None = None,
) -> TranslationOutcome:
    """Run the shared dictionary-first pipeline for one job.

    ``dictionary_preparation`` is the dictionary stage from this same
    request's :func:`preflight_translation_stream` result. Passing it skips one
    redundant lookup; it is never cached across requests and must match this
    job's text, ``input_limit`` and LLM configuration.
    """
    effective_llm_config = _effective_llm_config(translator, llm_config)
    cfg_kwargs: dict[str, Any] = (
        {"llm_config": llm_config} if llm_config is not None else {}
    )
    effective_mode = _effective_retrieval_mode(retrieval_mode, request.context)
    mode_error = await _retrieval_mode_failure(translator, effective_mode, offload)
    if mode_error is not None:
        return TranslationOutcome(
            kind=KIND_ERROR,
            text=mode_error,
            to_chinese=bool(request.forced_to_chinese),
            error_code=ERROR_INVALID_REQUEST,
        )
    model_configured = _is_llm_configured(effective_llm_config)
    stage = dictionary_preparation
    if stage is None:
        stage = await _offloaded(
            offload, _dictionary_stage, service, translator, request, input_limit, model_configured
        )
    if stage.outcome is not None:
        return stage.outcome
    prepared, to_chinese = stage.prepared, stage.to_chinese

    is_long_plain = len(request.text if model_configured else prepared) > LLM_INPUT_CHAR_LIMIT
    scope = KnowledgeReadScope()
    cache_scope_kwargs: dict[str, Any] = {}
    if is_long_plain:
        # Long-text output depends on the resolved execution window and
        # whether the opt-in brief runs; both enter the cache key only for
        # this request kind so plain/protected keys stay unchanged.
        cache_scope_kwargs = {
            "long_text_segment_limit": resolve_translation_segment_limit(),
            "stream_first_window": on_segment is not None,
            "document_brief_enabled": document_brief_enabled(),
        }
    cache_key, collector, cached = await _lookup_translation_cache(
        translation_cache,
        translator,
        offload=offload,
        knowledge_scope=scope,
        enabled=markup_translator is None and model_configured,
        request_kind="long_plain" if is_long_plain else "plain",
        to_chinese=to_chinese,
        retrieval_mode=effective_mode,
        source_text=request.text,
        prepared_text=prepared,
        context=request.context,
        **cache_scope_kwargs,
        **cfg_kwargs,
    )
    if cached is not None:
        return TranslationOutcome(
            kind=KIND_LLM,
            text=cached.text,
            to_chinese=cached.to_chinese,
            dictionary_miss=cached.dictionary_miss,
            markup_used=False,
        )

    # Only trusted callers get an input_limit above LLM_INPUT_CHAR_LIMIT.
    # Long text is split internally with resolve_translation_segment_limit()
    # (default 4,500 scalars), so every LLM call keeps the public per-call bound.
    if is_long_plain:
        outcome = await _translate_long_plain_text(
            translator,
            request.text,
            to_chinese=to_chinese,
            context=request.context,
            before_llm_call=before_llm_call,
            on_segment=on_segment,
            should_cancel=should_cancel,
            execution_budget=execution_budget,
            retrieval_mode=effective_mode,
            knowledge_scope=scope,
            **cfg_kwargs,
        )
        return _finalize_plain_outcome(
            outcome,
            allow_dictionary_fallback=allow_dictionary_fallback,
            translation_cache=translation_cache,
            cache_key=cache_key if scope.cacheable else None,
            collector=collector,
            llm_config=effective_llm_config,
        )

    op_budget = execution_budget or OperationExecutionBudget.for_segments(1)
    with op_budget.activate(), scope.track():
        if request.markup and markup_translator is not None and request.context is None:
            markup_kwargs: dict[str, Any] = (
                {"before_llm_call": before_llm_call}
                if before_llm_call is not None
                else {}
            )
            markup = await markup_translator(
                request.markup, to_chinese=to_chinese, **markup_kwargs
            )
            if markup.text is not None:
                return TranslationOutcome(
                    kind=KIND_LLM,
                    text=markup.text,
                    to_chinese=to_chinese,
                    dictionary_miss=_should_append_dict_miss(
                        prepared, translator, markup.text, to_chinese=to_chinese
                    ),
                    markup_used=True,
                )
            if not markup.fallback_to_plain:
                code = markup.error_code
                if code not in TRANSLATION_ERROR_CODES:
                    if code is not None:
                        LOGGER.warning(
                            "markup translator returned an unknown error code; "
                            "reporting %s instead",
                            ERROR_LLM_UNAVAILABLE,
                        )
                    code = ERROR_LLM_UNAVAILABLE
                return TranslationOutcome(
                    kind=KIND_ERROR,
                    text=markup.message or "",
                    to_chinese=to_chinese,
                    error_code=code,
                )
            refusal = _budget_refusal(op_budget)
            if refusal is not None:
                return _llm_failure_outcome(refusal, to_chinese)
        outcome = await _translate_plain_async(
            translator,
            prepared,
            to_chinese=to_chinese,
            before_llm_call=before_llm_call,
            context=request.context,
            source_text=request.text,
            execution_budget=op_budget,
            retrieval_mode=effective_mode,
            **cfg_kwargs,
        )
        return _finalize_plain_outcome(
            outcome,
            allow_dictionary_fallback=allow_dictionary_fallback,
            translation_cache=translation_cache,
            cache_key=cache_key if scope.cacheable else None,
            collector=collector,
            llm_config=effective_llm_config,
        )


def _interleave_visible_context(
    visible_segments: Sequence[str],
    structures: Sequence[ProtectedStructure],
) -> tuple[str, ...]:
    parts: list[str] = []
    for segment, structure in zip(visible_segments, structures, strict=False):
        parts.append(segment)
        if structure.visible_context:
            parts.append(structure.visible_context)
    parts.append(visible_segments[-1])
    return tuple(parts)


_PROTECTED_FALLBACK_REASONS = frozenset(
    {"protected_text_integrity", "html_integrity", "invalid_response"}
)


async def translate_protected_request_async(
    service: TermService,
    translator: SentenceTranslator,
    request: ProtectedTranslationJob,
    *,
    before_llm_call: LlmCallGuard | None = None,
    offload: Offload | None = None,
    execution_budget: OperationExecutionBudget | None = None,
    retrieval_mode: KnowledgeRetrievalMode = "auto",
    translation_cache: TranslationCache | None = None,
    llm_config: LlmRuntimeConfig | None = None,
) -> ProtectedTranslationOutcome:
    """Translate visible segments with opaque structural boundaries preserved."""
    effective_llm_config = _effective_llm_config(translator, llm_config)
    cfg_kwargs: dict[str, Any] = (
        {"llm_config": llm_config} if llm_config is not None else {}
    )
    if len(request.visible_segments) != len(request.structures) + 1:
        raise ValueError("one more visible segment than structures is required")
    if len(request.structures) > PROTECTED_MAX_STRUCTURES:
        raise ValueError(f"at most {PROTECTED_MAX_STRUCTURES} structures are allowed")
    if any(
        len(item.visible_context) > PROTECTED_MAX_VISIBLE_CONTEXT_SCALARS
        for item in request.structures
    ):
        raise ValueError(
            f"visible_context must be at most {PROTECTED_MAX_VISIBLE_CONTEXT_SCALARS} scalars"
        )
    effective_mode = _effective_retrieval_mode(retrieval_mode, request.context)
    mode_error = await _retrieval_mode_failure(translator, effective_mode, offload)
    if mode_error is not None:
        return ProtectedTranslationOutcome(
            kind=KIND_ERROR,
            text=mode_error,
            to_chinese=bool(request.forced_to_chinese),
            error_code=ERROR_INVALID_REQUEST,
        )
    if sum(len(segment) for segment in request.visible_segments) > LLM_INPUT_CHAR_LIMIT:
        return ProtectedTranslationOutcome(
            kind=KIND_ERROR,
            text=input_too_long_message(LLM_INPUT_CHAR_LIMIT),
            error_code=ERROR_INPUT_TOO_LONG,
        )
    combined_visible = "".join(
        _interleave_visible_context(request.visible_segments, request.structures)
    )
    if not any(segment.strip() for segment in request.visible_segments):
        return ProtectedTranslationOutcome(
            kind=KIND_NOOP,
            text=combined_visible if request.structures else EMPTY_INPUT_MESSAGE,
            translated_segments=request.visible_segments,
            protected_used=True,
        )
    to_chinese = _resolve_to_chinese(
        normalize_prose_text(combined_visible), request.forced_to_chinese
    )
    if not _is_llm_configured(effective_llm_config):
        return ProtectedTranslationOutcome(
            kind=KIND_ERROR,
            text=TRANSLATION_UNAVAILABLE_NOTICE,
            to_chinese=to_chinese,
            error_code=ERROR_LLM_UNAVAILABLE,
        )
    scope = KnowledgeReadScope()
    cache_key, collector, cached = await _lookup_translation_cache(
        translation_cache,
        translator,
        offload=offload,
        enabled=True,
        knowledge_scope=scope,
        request_kind="protected",
        to_chinese=to_chinese,
        retrieval_mode=effective_mode,
        visible_segments=request.visible_segments,
        visible_contexts=tuple(item.visible_context for item in request.structures),
        forced_to_chinese=request.forced_to_chinese,
        fallback_to_plain=request.fallback_to_plain,
        fallback_text=request.fallback_text,
        context=request.context,
        **cfg_kwargs,
    )
    if cached is not None:
        return ProtectedTranslationOutcome(
            kind=KIND_LLM,
            text=cached.text,
            translated_segments=cached.translated_segments,
            to_chinese=cached.to_chinese,
            dictionary_miss=cached.dictionary_miss,
            protected_used=cached.protected_used,
        )
    protected = ProtectedText(request.visible_segments, request.structures)
    op_budget = execution_budget or OperationExecutionBudget.for_segments(1)
    mode_kwargs: dict[str, Any] = (
        {"retrieval_mode": effective_mode} if effective_mode != "auto" else {}
    )
    with op_budget.activate(), scope.track():
        try:
            translated_protected = await translator.translate_protected_async(
                protected,
                to_chinese=to_chinese,
                context=request.context,
                before_llm_call=before_llm_call,
                execution_budget=op_budget,
                **mode_kwargs,
                **cfg_kwargs,
            )
        except LLMTranslationError as exc:
            business_reason = _safe_business_reason(getattr(exc, "reason", None))
            if (
                request.fallback_to_plain
                and request.fallback_text is not None
                and business_reason in _PROTECTED_FALLBACK_REASONS
            ):
                refusal = _budget_refusal(op_budget)
                if refusal is not None:
                    return _plain_to_protected_outcome(
                        _llm_failure_outcome(refusal, to_chinese)
                    )
                plain = await translate_request_async(
                    service,
                    translator,
                    TranslationJob(
                        text=request.fallback_text,
                        forced_to_chinese=request.forced_to_chinese,
                        context=request.context,
                    ),
                    before_llm_call=before_llm_call,
                    offload=offload,
                    execution_budget=op_budget,
                    retrieval_mode=effective_mode,
                    **cfg_kwargs,
                )
                # Do not store the degraded plain-text fallback in the TTL cache:
                # structural boundaries were lost (protected_used=False) due to a
                # transient integrity failure and the shared collector holds the
                # failed protected attempt alongside the plain retry.
                return _plain_to_protected_outcome(plain)
            return _plain_to_protected_outcome(_llm_failure_outcome(exc, to_chinese))
    rendered = "".join(
        _interleave_visible_context(
            translated_protected.visible_segments, request.structures
        )
    )
    prepared_plain = translator.prepare_text(combined_visible)
    return _store_protected_outcome(
        ProtectedTranslationOutcome(
            kind=KIND_LLM,
            text=rendered,
            translated_segments=translated_protected.visible_segments,
            to_chinese=to_chinese,
            dictionary_miss=_should_append_dict_miss(
                prepared_plain, translator, rendered, to_chinese=to_chinese
            ),
            protected_used=True,
        ),
        translation_cache=translation_cache,
        cache_key=cache_key if scope.cacheable else None,
        collector=collector,
    )


# --------------------------------------------------------------------------
# Construction and read-only service entry points for adapters
# --------------------------------------------------------------------------


def build_term_service(db_path: str | Path) -> TermService:
    """Create the dictionary service for ``db_path``."""
    return TermService(db_path)


def build_translation_cache(
    *,
    max_entries: int = DEFAULT_TRANSLATION_CACHE_MAX_ENTRIES,
    ttl_seconds: float = DEFAULT_TRANSLATION_CACHE_TTL_SECONDS,
) -> TranslationCache:
    """Create a bounded in-memory translation cache for adapter processes."""
    return TranslationCache(
        max_entries=max_entries,
        ttl_seconds=ttl_seconds,
    )


def build_translator(
    db_path: str | Path,
    *,
    service: TermService | None = None,
    timeout: float | None = None,
    max_concurrency: int = DEFAULT_LLM_MAX_CONCURRENCY,
    max_transient_retries: int = 0,
    en_zh_protocol: bool = False,
    provider_profile: ProviderProfile | None = None,
    knowledge_db_path: str | Path | None = None,
    knowledge_runtime: KnowledgeRuntime | None = None,
    llm_config: LlmRuntimeConfig | None = None,
    parallel_examples_enabled: bool | None = None,
) -> SentenceTranslator:
    """Create a term-locking translator with adapter-owned LLM budgets.

    Each adapter builds its own translator, so the LLM concurrency limit is
    per process and per adapter — never a global budget.

    The G4 policy (all-soft en->zh guidance and the post-verify repair) is
    fixed on and takes no rollback switch. Parallel examples are independent.
    Explicit switches win. A bound LLM config bypasses environment defaults.
    """
    if provider_profile is not None:
        resolved_profile = provider_profile
    elif llm_config is not None:
        resolved_profile = DEFAULT_PROVIDER_PROFILE
    else:
        resolved_profile = resolve_provider_profile_from_env(logger=LOGGER)
    if parallel_examples_enabled is None:
        parallel_examples_enabled = (
            DEFAULT_PARALLEL_EXAMPLES
            if llm_config is not None
            else resolve_parallel_examples_default()
        )
    return SentenceTranslator(
        db_path,
        service=service,
        llm_timeout_seconds=timeout,
        llm_max_concurrency=max_concurrency,
        llm_max_transient_retries=max_transient_retries,
        en_zh_protocol=en_zh_protocol,
        parallel_examples_enabled=parallel_examples_enabled,
        provider_profile=resolved_profile,
        knowledge_db_path=knowledge_db_path,
        knowledge_runtime=knowledge_runtime,
        llm_config=llm_config,
    )


_fuzzy_dictionary_answer = fuzzy_dictionary_answer


def llm_configured(*, llm_config: LlmRuntimeConfig | None = None) -> bool:
    """Whether LLM credentials are present in explicit config or process env."""
    if llm_config is not None:
        return _llm_configured(llm_config=llm_config)
    return _llm_configured()


@dataclass(frozen=True)
class TermMatch:
    """One dictionary candidate in protocol-neutral form."""

    zh: str
    en: str
    category: str
    score: float
    reason: str


def _term_match(candidate: LookupCandidate) -> TermMatch:
    return TermMatch(
        zh=candidate.entry.zh,
        en=candidate.entry.en,
        category=candidate.entry.category,
        score=candidate.score,
        reason=candidate.reason,
    )


def lookup_exact_terms(
    service: TermService, query: str, *, limit: int = 5
) -> list[TermMatch]:
    """Exact dictionary candidates for ``query`` (official strings only)."""
    result = service.lookup_exact(query, limit=limit)
    return [_term_match(candidate) for candidate in result.candidates]


def lookup_terms(
    service: TermService, query: str, *, limit: int = 5
) -> list[TermMatch]:
    """Backend-ranked exact or fuzzy dictionary candidates for ``query``."""
    result = service.lookup(query, limit=limit)
    return [_term_match(candidate) for candidate in result.candidates]


# One request carries at most this many distinct source surfaces. The desktop
# asks for a batch while walking a manuscript, and the cap keeps one request
# from turning into an unbounded sequence of database reads.
OFFICIAL_COLLISION_MAX_SOURCES = 256

OfficialCollisionDirection = Literal["en", "zh"]


@dataclass(frozen=True)
class OfficialTermCollision:
    """One source surface whose exact official term is already known."""

    source: str
    zh: str
    en: str
    direction: OfficialCollisionDirection


def lookup_official_collisions(
    service: TermService,
    queries: Sequence[tuple[str, str]],
) -> list[OfficialTermCollision]:
    """Batch exact official-term lookups for local UI collision hints.

    ``queries`` carries ``(source, source_lang)`` with ``source_lang`` being the
    language the source surface is written in (``en`` or ``zh``). The source is
    normalized, an exact lookup is taken, only candidates whose *same side*
    equals the normalized source are kept, and the established-over-derived
    preference picks one. This is the Windows client's collision algorithm with
    its target-language direction mapped to the source language: its
    ``direction == "zh"`` (translate EN to ZH) is this function's ``"en"``.
    Deduplicated by ``(source, source_lang)`` and bounded by
    :data:`OFFICIAL_COLLISION_MAX_SOURCES`.
    """
    hits: list[OfficialTermCollision] = []
    seen: set[tuple[str, str]] = set()
    for raw_source, raw_direction in queries:
        source = str(raw_source or "").strip()
        direction = str(raw_direction or "")
        if not source or direction not in ("en", "zh"):
            continue
        key = (source, direction)
        if key in seen:
            continue
        if len(seen) >= OFFICIAL_COLLISION_MAX_SOURCES:
            break
        seen.add(key)
        query = normalize_text(source)
        if not query:
            continue
        result = service.lookup_exact(source, limit=sys.maxsize)
        if not result.exact or not result.candidates:
            continue
        directional = tuple(
            candidate
            for candidate in result.candidates
            if (
                normalize_text(candidate.entry.en)
                if direction == "en"
                else normalize_text(candidate.entry.zh)
            )
            == query
        )
        entry = select_preferred_exact_entry(directional)
        if entry is None:
            continue
        hits.append(
            OfficialTermCollision(
                source=source,
                zh=str(entry.zh or ""),
                en=str(entry.en or ""),
                direction=cast(OfficialCollisionDirection, direction),
            )
        )
    return hits


@dataclass(frozen=True)
class LocalizedTermMatch:
    """One exact dictionary row with every official language surface it has.

    A language the source does not localize is ``None``: the field says "not
    available", never an empty string and never a translation.
    """

    zh: str
    en: str
    ja: str | None
    ko: str | None
    category: str


@dataclass(frozen=True)
class LocalizedTermCandidateMatch(LocalizedTermMatch):
    """One candidate dictionary row plus the tier that produced it."""

    match_kind: LocalizedMatchKind


def lookup_localized_terms(
    service: TermService,
    query: str,
    *,
    source_lang: LocalizedSourceLang,
    limit: int = TERM_MATCH_LIMIT,
) -> list[LocalizedTermMatch]:
    """Exact cross-language matches for a query typed in ``source_lang``.

    Raises :class:`LocalizedTermsUnavailableError` when the mounted dictionary
    has no readable localization table, so an adapter can answer an explicit
    unavailable error instead of an empty result that would read as "no such
    term".
    """
    entries = service.lookup_localized(query, source_lang, limit)
    return [
        LocalizedTermMatch(
            zh=entry.zh,
            en=entry.en,
            ja=entry.ja,
            ko=entry.ko,
            category=entry.category,
        )
        for entry in entries
    ]


def lookup_localized_term_candidates(
    service: TermService,
    query: str,
    *,
    source_lang: LocalizedSourceLang,
    limit: int = TERM_MATCH_LIMIT,
) -> list[LocalizedTermCandidateMatch]:
    """Ordered exact/prefix/contains candidates for a query typed in ``source_lang``.

    Raises :class:`LocalizedTermsUnavailableError` for the same reason exact
    lookup does: a dictionary without readable localized data must answer an
    explicit unavailable error, not an empty candidate list.
    """
    candidates = service.lookup_localized_candidates(query, source_lang, limit)
    return [
        LocalizedTermCandidateMatch(
            zh=candidate.zh,
            en=candidate.en,
            ja=candidate.ja,
            ko=candidate.ko,
            category=candidate.category,
            match_kind=candidate.match_kind,
        )
        for candidate in candidates
    ]


@dataclass(frozen=True)
class ServiceMetadata:
    """Non-sensitive service facts safe to expose to any adapter surface.

    Deliberately excludes filesystem paths, credentials and chat identifiers.
    """

    schema_version: str | None
    source_profile: str | None
    source_commit: str | None
    source_game_version: str | None
    source_resource_version: str | None
    source_changelist: str | None
    term_count: int


def service_metadata(service: TermService) -> ServiceMetadata:
    metadata = service.metadata()
    return ServiceMetadata(
        schema_version=metadata.get("schema_version"),
        source_profile=metadata.get("source_profile"),
        source_commit=metadata.get("source_commit"),
        source_game_version=metadata.get("source_game_version"),
        source_resource_version=metadata.get("source_resource_version"),
        source_changelist=metadata.get("source_changelist"),
        term_count=service.term_count(),
    )


def dictionary_identity(service: TermService) -> DictionaryIdentity:
    """Authoritative cryptographic dictionary identity and provenance.

    Excludes filesystem paths, credentials and chat identifiers.
    """
    getter = getattr(service, "dictionary_identity", None)
    if callable(getter):
        return getter()
    snapshot = service.review_snapshot()
    return DictionaryIdentity(
        revision=_dictionary_revision(snapshot.entries),
        schema_version=snapshot.metadata.get("schema_version"),
        source_commit=snapshot.metadata.get("source_commit"),
        source_game_version=snapshot.metadata.get("source_game_version"),
        term_count=snapshot.term_count,
    )


def probe_database(service: TermService) -> bool:
    """Readiness probe: can the dictionary be read right now?

    Returns ``False`` instead of raising so adapters can answer a health check
    without leaking the underlying error text.
    """
    try:
        service.term_count()
    except Exception:  # noqa: BLE001 - probe must not raise into a health route
        LOGGER.warning("dictionary readiness probe failed")
        return False
    return True


# --------------------------------------------------------------------------
# Pair review (dictionary constraints; no LLM)
# --------------------------------------------------------------------------

REVIEW_MAX_FINDINGS = 32
# A dense review asks for the larger page explicitly. It is still bounded by
# REVIEW_MAX_JSON_BYTES, so a caller cannot turn the expanded page into an
# unbounded response.
REVIEW_DENSE_MAX_FINDINGS = 128
REVIEW_MAX_CANDIDATES = 8
REVIEW_MAX_SOURCES = 8
REVIEW_MAX_JSON_BYTES = 65536
REVIEW_MAX_SIDE_SCALARS = MAX_SIDE_SCALARS
# The only reasons review-v2 can attach to a not_evaluated finding, as wire
# literals. A client that opts into reason-v1 receives one of these; every
# evaluated verdict keeps the seven-key finding shape. ``ambiguous_mention``
# exists only on a review that also asked for ambiguous-mention-v1.
REVIEW_WIRE_REASONS = frozenset(
    {
        "not_a_term",
        "ordinary_word",
        "no_target_region",
        "found_outside_region",
        "ambiguous_repeat",
        REASON_AMBIGUOUS_MENTION,
    }
)
# review-v2 feature: report well-supported ambiguous one-character names as
# not_evaluated findings with reason ``ambiguous_mention``. It needs only the
# dictionary, so every server that knows it lists it as a capability.
REVIEW_FEATURE_AMBIGUOUS_MENTION: Literal["ambiguous-mention-v1"] = (
    "ambiguous-mention-v1"
)


def review_pair(
    service: TermService,
    source: str,
    target: str,
    direction: str,
    resolutions: Sequence[object] = (),
    *,
    review_version: str = "review-v1",
    alignments: object = None,
    resolution_context: object = None,
    require_matcher_revision: bool = True,
    ambiguous_mentions: bool = False,
) -> ReviewReport:
    """Unique application entry for pair review. Adapters must not import review."""
    return _review_pair(
        service,
        source,
        target,
        direction,
        resolutions,
        review_version=review_version,
        alignments=alignments,
        resolution_context=resolution_context,
        require_matcher_revision=require_matcher_revision,
        ambiguous_mentions=ambiguous_mentions,
    )


def _review_span_to_wire(span: ReviewSpan | None) -> dict[str, object] | None:
    if span is None:
        return None
    return {"start": span.start, "end": span.end, "text": span.text}


def _review_finding_to_wire(
    finding: ReviewFinding, *, include_reason: bool = False
) -> dict[str, object]:
    candidates_truncated = bool(finding.candidates_truncated)
    wire_candidates: list[dict[str, object]] = []
    if len(finding.candidates) > REVIEW_MAX_CANDIDATES:
        candidates_truncated = True
    for candidate in finding.candidates[:REVIEW_MAX_CANDIDATES]:
        sources = candidate.sources
        if len(sources) > REVIEW_MAX_SOURCES:
            candidates_truncated = True
            sources = sources[:REVIEW_MAX_SOURCES]
        wire_candidate: dict[str, object] = {
            "zh": candidate.zh,
            "en": candidate.en,
            "category": candidate.category,
            "sources": [
                {"source_file": source.source_file, "source_id": source.source_id}
                for source in sources
            ],
        }
        if candidate.candidate_id is not None:
            wire_candidate["candidate_id"] = candidate.candidate_id
        wire_candidates.append(wire_candidate)
    finding_body: dict[str, object] = {
        "id": finding.id,
        "verdict": finding.verdict,
        "rule_id": finding.rule_id,
        "source_span": _review_span_to_wire(finding.source_span),
        "target_span": _review_span_to_wire(finding.target_span),
        "candidates": wire_candidates,
        "candidates_truncated": candidates_truncated,
    }
    if (
        include_reason
        and finding.verdict == "not_evaluated"
        and finding.reason in REVIEW_WIRE_REASONS
    ):
        finding_body["reason"] = finding.reason
    return finding_body


def _review_json_bytes(body: dict[str, object]) -> bytes:
    return json.dumps(
        body, ensure_ascii=False, allow_nan=False, indent=None, separators=(",", ":")
    ).encode("utf-8")


def _trim_finding_payload(finding: dict[str, object]) -> bool:
    """Drop one candidate/source from the end. Does not shorten text fields."""
    candidates = finding["candidates"]
    if not isinstance(candidates, list) or not candidates:
        return False
    last = candidates[-1]
    sources = last.get("sources")
    if isinstance(sources, list) and sources:
        sources.pop()
        finding["candidates_truncated"] = True
        if not sources:
            candidates.pop()
        return True
    candidates.pop()
    finding["candidates_truncated"] = True
    return True


# --------------------------------------------------------------------------
# Structure checks (structure-check-v1; deterministic, no LLM, ADR 0022)
# --------------------------------------------------------------------------

CAPABILITY_STRUCTURE_CHECK: Literal["structure-check-v1"] = (
    _structural_checks.STRUCTURE_CHECK_VERSION
)
STRUCTURE_CHECK_VERSION = _structural_checks.STRUCTURE_CHECK_VERSION
STRUCTURE_CHECKS = _structural_checks.STRUCTURE_CHECKS
STRUCTURE_RULES = _structural_checks.STRUCTURE_RULES
STRUCTURE_CHECK_MAX_SEGMENTS = 64
STRUCTURE_CHECK_MAX_SIDE_SCALARS = MAX_SIDE_SCALARS
# Every side of every segment together. The body limit bounds a request too,
# but it is an operator setting; this keeps the work per request fixed.
STRUCTURE_CHECK_MAX_TOTAL_SCALARS = 20_000
# Per segment. A segment with more findings than this is broken as a whole,
# and the cap keeps a 64-segment response within a few hundred KiB.
STRUCTURE_CHECK_MAX_FINDINGS = 16

# ADR 0024 stages 2-5 are deterministic in the same way Layer 1 is, so their
# capability names sit beside it: neither endpoint needs a model, a knowledge
# base or storage, and both are listed whenever the process serves requests.
CAPABILITY_TARGETED_REVIEW: Literal["targeted-review-v1"] = "targeted-review-v1"
CAPABILITY_TARGETED_REPAIR: Literal["targeted-repair-v1"] = "targeted-repair-v1"

StructureFinding = _structural_checks.StructureFinding
StructureLayout = _structural_checks.StructureLayout
StructureSpan = _structural_checks.StructureSpan


@dataclass(frozen=True)
class StructureCheckSegment:
    segment_id: str | None
    source: str
    target: str


@dataclass(frozen=True)
class StructureCheckResult:
    index: int
    segment_id: str | None
    findings: tuple[StructureFinding, ...]
    omitted_findings: int
    layout: StructureLayout


def check_structure(
    segments: Sequence[StructureCheckSegment],
) -> tuple[StructureCheckResult, ...]:
    """Layer 1 structure checks for each paired segment, in request order.

    Stateless and deterministic: nothing is stored, nothing is sent anywhere.
    Adapters enforce the request limits above before calling this.
    """
    reports = _structural_checks.check_segments_batch(
        [(segment.source, segment.target) for segment in segments]
    )
    results: list[StructureCheckResult] = []
    for index, (segment, report) in enumerate(zip(segments, reports, strict=True)):
        kept = report.findings[:STRUCTURE_CHECK_MAX_FINDINGS]
        results.append(
            StructureCheckResult(
                index=index,
                segment_id=segment.segment_id,
                findings=kept,
                omitted_findings=len(report.findings) - len(kept),
                layout=report.layout,
            )
        )
    return tuple(results)


# --------------------------------------------------------------------------
# Optional capabilities and semantic review (contract only; ADR 0018)
# --------------------------------------------------------------------------

# Re-exported for the HTTP adapter, which may import only this module.
SEMANTIC_CATEGORIES = _semantic_contract.CATEGORIES
SEMANTIC_CONFIDENCES = _semantic_contract.CONFIDENCES
SEMANTIC_EXPLAIN_LANGUAGES = _semantic_contract.EXPLAIN_LANGUAGES
SEMANTIC_MAX_ALTERNATIVES = _semantic_contract.MAX_ALTERNATIVES
SEMANTIC_MAX_CONTEXT_SCALARS = _semantic_contract.MAX_CONTEXT_SCALARS
SEMANTIC_MAX_EXCERPT_SCALARS = _semantic_contract.MAX_EXCERPT_SCALARS
SEMANTIC_MAX_ISSUES = _semantic_contract.MAX_ISSUES
SEMANTIC_MAX_PRECEDENT_RENDERING_SCALARS = _semantic_contract.MAX_PRECEDENT_RENDERING_SCALARS
SEMANTIC_MAX_PRECEDENT_SNIPPET_SCALARS = _semantic_contract.MAX_PRECEDENT_SNIPPET_SCALARS
SEMANTIC_MAX_PRECEDENT_SURFACE_SCALARS = _semantic_contract.MAX_PRECEDENT_SURFACE_SCALARS
SEMANTIC_MAX_PRECEDENTS = _semantic_contract.MAX_PRECEDENTS
SEMANTIC_MAX_RATIONALE_SCALARS = _semantic_contract.MAX_RATIONALE_SCALARS
SEMANTIC_MAX_REPLACEMENT_SCALARS = _semantic_contract.MAX_REPLACEMENT_SCALARS
SEMANTIC_MAX_SIDE_SCALARS = _semantic_contract.MAX_SIDE_SCALARS
SEMANTIC_MAX_SUGGESTION_SPAN_SCALARS = _semantic_contract.MAX_SUGGESTION_SPAN_SCALARS
SEMANTIC_PRECEDENT_CHOICES = _semantic_contract.PRECEDENT_CHOICES
SEMANTIC_PRECEDENT_SCOPES = _semantic_contract.PRECEDENT_SCOPES
SEMANTIC_REVIEW_VERSION = _semantic_contract.REVIEW_VERSION
SEMANTIC_RESPONSE_BYTE_BUDGET = _semantic_contract.SEMANTIC_RESPONSE_BYTE_BUDGET
SEMANTIC_TERM_EFFECTS = _semantic_contract.TERM_EFFECTS


SEMANTIC_REVIEW_ENABLED_ENV = "WUWATERM_SEMANTIC_REVIEW_ENABLED"
_TRUTHY = frozenset({"1", "true", "yes", "on"})


def semantic_review_enabled() -> bool:
    """Semantic review is experimental and off unless the operator turns it on."""
    return os.getenv(SEMANTIC_REVIEW_ENABLED_ENV, "").strip().casefold() in _TRUTHY


CAPABILITY_DICTIONARY_IDENTITY: Literal["dictionary-identity-v1"] = "dictionary-identity-v1"
CAPABILITY_DICTIONARY_FALLBACK: Literal["dictionary-fallback-v1"] = "dictionary-fallback-v1"
CAPABILITY_LOCALIZED_TERMS: Literal["localized-terms-v1"] = "localized-terms-v1"
CAPABILITY_LOCALIZED_TERMS_CANDIDATES: Literal["localized-terms-candidates-v1"] = (
    "localized-terms-candidates-v1"
)
CAPABILITY_LONG_TEXT_TRANSLATION: Literal["long-text-translation-v1"] = "long-text-translation-v1"
CAPABILITY_PROTECTED_TRANSLATION: Literal["protected-translation-v1"] = "protected-translation-v1"
CAPABILITY_UNIFIED_SNAPSHOT: Literal["unified-snapshot-v1"] = "unified-snapshot-v1"
CAPABILITY_KNOWLEDGE_INSPECT: Literal["knowledge-inspect-v1"] = "knowledge-inspect-v1"
CAPABILITY_KNOWLEDGE_RETRIEVAL: Literal["knowledge-retrieval-v1"] = "knowledge-retrieval-v1"
CAPABILITY_HYBRID_RAG: Literal["hybrid-rag-v1"] = "hybrid-rag-v1"
CAPABILITY_PROMPT_REFERENCES: Literal["prompt-references-v1"] = "prompt-references-v1"
CAPABILITY_USER_MEMORY_CONTEXT: Literal["user-memory-context-v1"] = "user-memory-context-v1"
CAPABILITY_LONG_DOC_LEDGER: Literal["long-doc-ledger-v1"] = "long-doc-ledger-v1"
CAPABILITY_OFFICIAL_TERM_COLLISIONS: Literal["official-term-collisions-v1"] = (
    "official-term-collisions-v1"
)
CAPABILITY_TRANSLATION_STREAM: Literal["translation-stream-v1"] = (
    "translation-stream-v1"
)


def build_knowledge_runtime(
    knowledge_db_path: str | Path | None = None,
    *,
    logger: logging.Logger | None = None,
) -> KnowledgeRuntime:
    """Create a thread-safe, revision-checked companion ``knowledge.db`` runtime."""
    return KnowledgeRuntime(knowledge_db_path, logger=logger)


def query_domain_knowledge(
    service: TermService,
    source: KnowledgeRuntime | str | Path | None,
    query: str,
    *,
    top_k: int = 5,
    mode: KnowledgeQueryMode = "lexical",
    categories: Sequence[str] | None = None,
) -> DomainKnowledgeQueryResult:
    """Read-only domain knowledge retrieval entry point for adapters.

    Adapters must call this rather than importing ``knowledge_db`` or
    ``entity_graph`` directly. Every returned hit enforces ``lock_eligible=False``.
    """
    if isinstance(source, KnowledgeRuntime):
        runtime, owned = source, False
    else:
        runtime, owned = KnowledgeRuntime(source), True
    try:
        return runtime.query_domain_knowledge(
            service,
            query,
            top_k=top_k,
            mode=mode,
            categories=categories,
        )
    finally:
        if owned:
            runtime.close()


# Capabilities that answer from memory alone. Everything else this module can
# advertise reads the term service, or the knowledge runtime built on it, so a
# process whose dictionary is not ready yet may advertise only these.
DICTIONARY_FREE_CAPABILITIES: frozenset[ServiceCapability] = frozenset(
    {CAPABILITY_STRUCTURE_CHECK}
)


def service_capabilities(
    *,
    knowledge_retrieval_available: bool = False,
    localized_terms_available: bool = False,
    llm_config: LlmRuntimeConfig | None = None,
    dictionary_ready: bool = True,
) -> tuple[ServiceCapability, ...]:
    """Optional capabilities this process can serve right now, sorted by name.

    A capability is listed only when it actually works, so a client can turn a
    feature on from this list alone. ``ambiguous-mention-v1``,
    ``dictionary-fallback-v1``, ``dictionary-identity-v1``,
    ``prompt-references-v1``, ``structure-check-v1``, ``targeted-repair-v1``
    and ``targeted-review-v1`` need no model and do not depend on KB
    availability, so they are always listed.
    ``long-text-translation-v1``, ``protected-translation-v1`` and
    ``translation-context-v1`` need a configured model; ``semantic-review-v1``
    also needs ``WUWATERM_SEMANTIC_REVIEW_ENABLED`` (or an explicit
    ``llm_config`` with ``semantic_review_enabled=True``).
    ``knowledge-retrieval-v1`` is listed only when a revision-matched
    companion ``knowledge.db`` is ready right now (zero-argument calls stay
    100% backward compatible). ``localized-terms-v1`` is listed only when the
    mounted ``terms.db`` actually carries readable Japanese/Korean surfaces;
    it needs no model and is independent of the LLM configuration.
    ``long-doc-ledger-v1`` rides the same model
    requirement as ``user-memory-context-v1``: the wider document anchor
    (heading breadcrumb, graded renderings, character profiles) only reaches a
    prompt on a request that is going to a model anyway.

    ``dictionary_ready=False`` describes a process that is serving before its
    first dictionary exists (a managed first run). Only
    :data:`DICTIONARY_FREE_CAPABILITIES` answer from memory alone; every other
    capability reads the term service or the knowledge runtime built on it, so
    a configured model changes nothing until the dictionary is there. The
    default keeps every existing caller's meaning.
    """
    capabilities: list[ServiceCapability] = [
        REVIEW_FEATURE_AMBIGUOUS_MENTION,
        CAPABILITY_DICTIONARY_FALLBACK,
        CAPABILITY_DICTIONARY_IDENTITY,
        CAPABILITY_KNOWLEDGE_INSPECT,
        CAPABILITY_OFFICIAL_TERM_COLLISIONS,
        CAPABILITY_PROMPT_REFERENCES,
        CAPABILITY_STRUCTURE_CHECK,
        CAPABILITY_TARGETED_REPAIR,
        CAPABILITY_TARGETED_REVIEW,
        CAPABILITY_TRANSLATION_STREAM,
    ]
    if knowledge_retrieval_available:
        capabilities.append(CAPABILITY_KNOWLEDGE_RETRIEVAL)
    if localized_terms_available:
        capabilities.append(CAPABILITY_LOCALIZED_TERMS)
        capabilities.append(CAPABILITY_LOCALIZED_TERMS_CANDIDATES)
    if _is_llm_configured(llm_config):
        capabilities.extend(
            (
                CAPABILITY_LONG_TEXT_TRANSLATION,
                CAPABILITY_PROTECTED_TRANSLATION,
                _semantic_contract.CAPABILITY_TRANSLATION_CONTEXT,
                CAPABILITY_USER_MEMORY_CONTEXT,
                CAPABILITY_LONG_DOC_LEDGER,
            )
        )
        review_on = (
            llm_config.semantic_review_enabled
            if llm_config is not None
            else semantic_review_enabled()
        )
        if review_on:
            capabilities.append(_semantic_contract.CAPABILITY_SEMANTIC_REVIEW)
    if not dictionary_ready:
        capabilities = [
            capability
            for capability in capabilities
            if capability in DICTIONARY_FREE_CAPABILITIES
        ]
    return tuple(sorted(capabilities))


@dataclass(frozen=True)
class SemanticReviewOutcome:
    """Result of one semantic review request.

    On success ``data`` is the exact response body (already within the byte
    budget) and ``body`` its decoded form; on failure ``error_code`` is one of
    :data:`TRANSLATION_ERROR_CODES` and nothing else is set.
    """

    body: dict[str, object] | None = None
    data: bytes | None = None
    error_code: str | None = None
    model_calls: int = 0
    dropped_unanchored: int = 0
    llm_failure: LLMFailureDiagnostic | None = field(
        default=None, compare=False, repr=False
    )

    @property
    def status(self) -> str | None:
        return None if self.body is None else self.body["status"]  # type: ignore[return-value]

    @property
    def issue_count(self) -> int:
        return 0 if self.body is None else len(self.body["issues"])  # type: ignore[arg-type]


class _SnapshotOnce:
    """Hands review-v2 the same dictionary snapshot for every check of one request.

    One request runs review-v2 once for the submitted pair and once per
    suggestion; a single snapshot keeps them on one dictionary view and reads
    the terms once.
    """

    def __init__(self, service: TermService) -> None:
        self._service = service
        self._snapshot: ReviewSnapshot | None = None

    def review_snapshot(self) -> ReviewSnapshot:
        if self._snapshot is None:
            self._snapshot = self._service.review_snapshot()
        return self._snapshot


def _review_v2_from_snapshot(snapshot: _SnapshotOnce) -> TermReviewer:
    """review-v2 bound to one dictionary snapshot for a whole request.

    review-v2 refuses an empty side, so a blank one is read as a single space:
    the same reading ``semantic_review.review_segment`` makes, for the same
    reason — a space has no mentions and no forms, so the facts for a blank
    side are none on the source side and "not found" on the translation side.
    """

    def reviewer(source: str, target: str, direction: str) -> ReviewReport:
        # ``review_pair`` reads the terms through ``review_snapshot``, which is
        # exactly what ``_SnapshotOnce`` provides.
        service = cast(TermService, snapshot)
        return _review_pair(
            service,
            source or " ",
            target or " ",
            direction,
            review_version="review-v2",
        )

    return reviewer


# --------------------------------------------------------------------------
# Targeted review targets and repair preview (ADR 0024 stages 2-5)
# --------------------------------------------------------------------------
#
# Both endpoints are pure: no model, no storage, no network. They read one
# dictionary snapshot per request (``_SnapshotOnce``) and re-use the shipped
# readers instead of re-deriving any of them:
#
#   * ``structural_checks.check_segment_structure`` (Layer 1, ADR 0022)
#   * ``semantic_review.evaluate_targeted_triggers`` (Layer 2 candidates plus
#     negation-polarity and length risk; it calls
#     ``attribution_candidates.detect_attribution_candidates`` itself)
#   * review-v2 through ``_review_v2_from_snapshot`` (verified official terms
#     and the ambiguous mentions review reports as ``needs_review``)
#   * ``semantic_review.term_effect`` (does the edit move official terms?)

TARGETED_REVIEW_VERSION: Literal["targeted-review-v1"] = CAPABILITY_TARGETED_REVIEW
TARGETED_REPAIR_VERSION: Literal["targeted-repair-v1"] = CAPABILITY_TARGETED_REPAIR

# Same per-request budgets as Layer 1: the work per segment is comparable, so a
# request that cannot be batched for /v1/structure-checks cannot be batched here.
TARGETED_REVIEW_MAX_SEGMENTS = STRUCTURE_CHECK_MAX_SEGMENTS
TARGETED_REVIEW_MAX_SIDE_SCALARS = STRUCTURE_CHECK_MAX_SIDE_SCALARS
TARGETED_REVIEW_MAX_TOTAL_SCALARS = STRUCTURE_CHECK_MAX_TOTAL_SCALARS
TARGETED_REPAIR_MAX_SIDE_SCALARS = MAX_SIDE_SCALARS
TARGETED_REPAIR_MAX_SPAN_SCALARS = _semantic_contract.MAX_SUGGESTION_SPAN_SCALARS
TARGETED_REPAIR_MAX_REPLACEMENT_SCALARS = _semantic_contract.MAX_REPLACEMENT_SCALARS

# Why a segment needs a look, most urgent first. A target carries the reasons
# that fired in this order and ``priority`` is 1 + the position of the first
# one, so a client sorts on one integer without knowing the table. Layer 1 is
# one reason and not eight: the caller acts on the segment, and the rule ids
# belong to /v1/structure-checks, which this endpoint never replaces. The rest
# are the deterministic Layer 2 triggers review already computes, verbatim;
# ``term_ambiguity`` is review-v2's own ``needs_review``, which is the only
# verdict it can reach without a caller resolution, so a separate conflict
# reason would never fire here; its ``ambiguous_mention`` reason needs the
# ``ambiguous-mention-v1`` opt-in these endpoints do not request (ADR 0024).
TARGETED_REVIEW_REASONS = (
    "structure",
    "numeric_attribution",
    "negation_polarity",
    "term_ambiguity",
    "extreme_length_ratio",
)
REASON_STRUCTURE = "structure"

# An edit is safe to apply when it breaks no Layer 1 rule and no verified
# official match. ``introduces_official_form`` is the opposite of a regression:
# the repaired target now matches an official term it did not match before.
_SAFE_TERM_EFFECTS = frozenset({"none", "introduces_official_form"})


@dataclass(frozen=True)
class TargetedReviewSegment:
    """One paired segment submitted for target selection."""

    segment_id: str | None
    source: str
    target: str


@dataclass(frozen=True)
class ReviewTarget:
    """One segment that needs a look, with why and how urgently."""

    index: int
    segment_id: str | None
    priority: int
    reasons: tuple[str, ...]


@dataclass(frozen=True)
class RepairEdit:
    """A proposed replacement of ``target[start:end]``, as submitted."""

    start: int
    end: int
    text: str
    replacement: str


@dataclass(frozen=True)
class RepairPreview:
    """What applying one bounded edit would do to the same segment's review."""

    repaired_target: str
    target_revision_before: str
    target_revision_after: str
    term_effect: str
    resolved_rules: tuple[str, ...]
    introduced_rules: tuple[str, ...]
    attribution_cleared: bool
    safe_to_apply: bool


def select_review_targets(
    service: TermService,
    segments: Sequence[TargetedReviewSegment],
    direction: str,
) -> tuple[ReviewTarget, ...]:
    """Segments worth a second look, most urgent first (``targeted-review-v1``).

    Deterministic and stateless: the same segments and the same dictionary
    always give the same answer, and a segment with no risk at all is not
    returned. One dictionary snapshot serves the whole request, so this reads
    the terms once no matter how many segments it is given.
    """
    reviewer = _review_v2_from_snapshot(_SnapshotOnce(service))
    reports = _structural_checks.check_segments_batch(
        [(segment.source, segment.target) for segment in segments]
    )
    targets: list[ReviewTarget] = []
    for index, (segment, report) in enumerate(zip(segments, reports, strict=True)):
        base = reviewer(segment.source, segment.target, direction)
        plan = _evaluate_targeted_triggers(
            SemanticReviewJob(
                source=segment.source,
                target=segment.target,
                direction=direction,
                explain_language="zh",
            ),
            base,
        )
        fired = set(plan.triggers)
        if report.findings:
            fired.add(REASON_STRUCTURE)
        reasons = tuple(reason for reason in TARGETED_REVIEW_REASONS if reason in fired)
        if not reasons:
            continue
        targets.append(
            ReviewTarget(
                index=index,
                segment_id=segment.segment_id,
                priority=1 + TARGETED_REVIEW_REASONS.index(reasons[0]),
                reasons=reasons,
            )
        )
    targets.sort(key=lambda target: (target.priority, target.index))
    return tuple(targets)


def preview_targeted_repair(
    service: TermService,
    source: str,
    target: str,
    direction: str,
    edit: RepairEdit,
) -> RepairPreview:
    """Apply one bounded edit in memory and recheck only what it can move.

    Nothing is stored and nothing is returned to a client as applied: the
    caller decides. The edit must describe the submitted target exactly, so a
    stale span from an earlier read is refused instead of silently rewriting
    the wrong characters.
    """
    # Coordinates first: a negative or reversed span is a stale edit, not an
    # oversized one, and slicing with it would describe the wrong characters.
    if not 0 <= edit.start <= edit.end <= len(target):
        raise ReviewRequestError(ERROR_INVALID_REQUEST, "target_span is outside the target")
    if target[edit.start : edit.end] != edit.text:
        raise ReviewRequestError(
            ERROR_INVALID_REQUEST, "target_span does not match the target"
        )
    if edit.end - edit.start > TARGETED_REPAIR_MAX_SPAN_SCALARS:
        raise ReviewRequestError(
            ERROR_INPUT_TOO_LONG,
            f"target_span exceeds {TARGETED_REPAIR_MAX_SPAN_SCALARS} Unicode scalars",
        )
    if len(edit.replacement) > TARGETED_REPAIR_MAX_REPLACEMENT_SCALARS:
        raise ReviewRequestError(
            ERROR_INPUT_TOO_LONG,
            f"replacement exceeds {TARGETED_REPAIR_MAX_REPLACEMENT_SCALARS}"
            " Unicode scalars",
        )
    repaired = target[: edit.start] + edit.replacement + target[edit.end :]
    if len(repaired) > TARGETED_REPAIR_MAX_SIDE_SCALARS:
        raise ReviewRequestError(
            ERROR_INPUT_TOO_LONG,
            "the repaired target exceeds"
            f" {TARGETED_REPAIR_MAX_SIDE_SCALARS} Unicode scalars",
        )

    reviewer = _review_v2_from_snapshot(_SnapshotOnce(service))
    base = reviewer(source, target, direction)
    effect = _term_effect(
        base,
        reviewer,
        source,
        target,
        direction,
        _semantic_contract.Span(start=edit.start, end=edit.end),
        edit.replacement,
    )
    before = _structural_checks.check_segment_structure(source, target)
    after = _structural_checks.check_segment_structure(source, repaired)
    # Counts, not sets: a rule that already fires can fire one more time, and
    # "the target was missing one number and the edit removed the other" is a
    # new defect even though the rule id was already present.
    before_counts = Counter(finding.rule_id for finding in before.findings)
    after_counts = Counter(finding.rule_id for finding in after.findings)
    resolved = tuple(
        rule
        for rule in STRUCTURE_RULES
        if before_counts[rule] > 0 and after_counts[rule] == 0
    )
    introduced = tuple(
        rule for rule in STRUCTURE_RULES if after_counts[rule] > before_counts[rule]
    )
    attribution_cleared = (
        _detect_attribution_candidates(source, target) is not None
        and _detect_attribution_candidates(source, repaired) is None
    )
    return RepairPreview(
        repaired_target=repaired,
        target_revision_before=text_revision(target),
        target_revision_after=text_revision(repaired),
        term_effect=effect,
        resolved_rules=resolved,
        introduced_rules=introduced,
        attribution_cleared=attribution_cleared,
        safe_to_apply=not introduced and effect in _SAFE_TERM_EFFECTS,
    )


async def semantic_review_async(
    service: TermService,
    translator: SentenceTranslator,
    job: SemanticReviewJob,
    *,
    request_id: str,
    before_llm_call: LlmCallGuard | None = None,
    offload: Offload | None = None,
    execution_budget: OperationExecutionBudget | None = None,
    llm_config: LlmRuntimeConfig | None = None,
) -> SemanticReviewOutcome:
    """Protocol-neutral semantic review of one paired segment (ADR 0018).

    At most one model call, sharing the translator's concurrency slots, HTTP
    client and ``before_llm_call`` budget guard. No model configured is
    ``llm_unavailable`` without a call.
    """
    effective_llm_config = _effective_llm_config(translator, llm_config)
    review_on = (
        effective_llm_config.semantic_review_enabled
        if effective_llm_config is not None
        else semantic_review_enabled()
    )
    if not review_on or not _is_llm_configured(effective_llm_config):
        return SemanticReviewOutcome(error_code=ERROR_LLM_UNAVAILABLE)
    if max(len(job.source), len(job.target)) > _semantic_contract.MAX_SIDE_SCALARS:
        return SemanticReviewOutcome(error_code=ERROR_INPUT_TOO_LONG)
    op_budget = execution_budget or OperationExecutionBudget(
        max_total_calls=1,
        max_corrective_calls=0,
        max_corrective_calls_per_segment=0,
    )
    refusal_reason = _deadline_refusal(op_budget)
    if refusal_reason is not None:
        return SemanticReviewOutcome(
            error_code=ERROR_LLM_UNAVAILABLE,
            model_calls=0,
            llm_failure=LLMFailureDiagnostic(refusal_reason),
        )
    snapshot = _SnapshotOnce(service)
    term_reviewer = _review_v2_from_snapshot(snapshot)

    max_tokens, extra_body, timeout_seconds, response_format = (
        _resolve_semantic_review_request_options(effective_llm_config, logger=LOGGER)
    )
    cfg_kwargs: dict[str, Any] = (
        {"llm_config": effective_llm_config}
        if effective_llm_config is not None
        else {}
    )

    async def complete(messages: list[dict[str, str]]) -> str:
        return await translator.complete_chat_async(
            messages,
            purpose=SEMANTIC_PURPOSE,
            max_tokens=max_tokens,
            response_format=response_format,
            model_env=SEMANTIC_MODEL_ENV,
            before_llm_call=before_llm_call,
            extra_body=extra_body,
            timeout_seconds=timeout_seconds,
            execution_budget=op_budget,
            **cfg_kwargs,
        )

    calls_before = op_budget.calls_used
    try:
        with op_budget.activate():
            result = await _review_segment(
                job,
                request_id=request_id,
                complete=complete,
                term_reviewer=term_reviewer,
                offload=offload,
                **cfg_kwargs,
            )
    except LLMTranslationError as exc:
        failure = _llm_failure_outcome(exc, job.direction == DIRECTION_TO_CHINESE)
        return SemanticReviewOutcome(
            error_code=failure.error_code,
            model_calls=op_budget.calls_used - calls_before,
            llm_failure=failure.llm_failure,
        )
    return SemanticReviewOutcome(
        body=result.response.body,
        data=result.response.data,
        model_calls=result.model_calls,
        dropped_unanchored=result.dropped_unanchored,
    )


def project_review_report(
    report: ReviewReport,
    request_id: str,
    *,
    max_findings: int = REVIEW_MAX_FINDINGS,
    include_reason: bool = False,
) -> dict[str, object]:
    """Project a review report to the published HTTP exact-key document.

    ``max_findings`` and ``include_reason`` carry the client's opt-in review
    features: the default page and the seven-key finding stay exactly as
    published, so a client that sends no feature header cannot observe the
    larger page or the extra reason key.

    An ``ambiguous_mention`` finding (only present under ambiguous-mention-v1)
    sorts after every other finding, so both the finding cap and the byte
    ceiling drop it before they drop any judged term.
    """
    ordered = sorted(
        report.findings,
        key=lambda item: (
            item.reason == REASON_AMBIGUOUS_MENTION,
            item.source_span.start,
            -item.source_span.end,
            item.id,
        ),
    )
    truncated = bool(report.truncated)
    if len(ordered) > max_findings:
        ordered = ordered[:max_findings]
        truncated = True
    dictionary: dict[str, object] = {
        "schema_version": report.dictionary.schema_version,
        "source_commit": report.dictionary.source_commit,
        "term_count": report.dictionary.term_count,
    }
    if report.dictionary.revision is not None:
        dictionary["revision"] = report.dictionary.revision
    body: dict[str, object] = {
        "request_id": request_id,
        "source_revision": report.source_revision,
        "target_revision": report.target_revision,
        "rule_version": report.rule_version,
        **(
            {"matcher_revision": report.matcher_revision}
            if report.matcher_revision is not None
            else {}
        ),
        "dictionary": dictionary,
        "coverage": {
            "evaluated": report.coverage.evaluated,
            "not_evaluated": report.coverage.not_evaluated,
            "rules": list(report.coverage.rules),
        },
        "findings": [
            _review_finding_to_wire(item, include_reason=include_reason)
            for item in ordered
        ],
        "truncated": truncated,
    }
    while len(_review_json_bytes(body)) > REVIEW_MAX_JSON_BYTES:
        findings = body["findings"]
        if not isinstance(findings, list) or not findings:
            break
        if len(findings) > 1:
            findings.pop()
            body["truncated"] = True
            continue
        if _trim_finding_payload(findings[0]):
            continue
        findings.pop()
        body["truncated"] = True
    return body



# --------------------------------------------------------------------------
# Per-principal request budget
# --------------------------------------------------------------------------


LLM_BUDGET_EXHAUSTED_REASON = "budget"


def _consume_window_slot(
    events: Deque[float], limit: int, window_seconds: float, now: float
) -> bool:
    cutoff = now - window_seconds
    while events and events[0] <= cutoff:
        events.popleft()
    if len(events) >= limit:
        return False
    events.append(now)
    return True


class LlmCallBudget:
    """Rolling per-minute cap on LLM calls made by ONE process.

    Used as the ``before_llm_call`` guard: it is invoked synchronously right
    before each outbound LLM request, after the concurrency slot is held, so a
    refusal costs no upstream call. Like every other budget in this codebase it
    is process-local — two processes do not share it, and the documented total
    is the sum of the per-process caps.
    """

    def __init__(
        self,
        calls_per_minute: int,
        *,
        window_seconds: float = 60.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if calls_per_minute < 1:
            raise ValueError("calls_per_minute must be at least 1")
        self.calls_per_minute = calls_per_minute
        self.window_seconds = window_seconds
        self._clock = clock
        self._calls: Deque[float] = deque()

    def __call__(self) -> None:
        if not _consume_window_slot(
            self._calls, self.calls_per_minute, self.window_seconds, self._clock()
        ):
            raise LLMTranslationError(
                "llm call budget exhausted for this process",
                reason=LLM_BUDGET_EXHAUSTED_REASON,
            )

    def in_window(self) -> int:
        """Calls counted in the current window (diagnostics only)."""
        cutoff = self._clock() - self.window_seconds
        return sum(1 for moment in self._calls if moment > cutoff)


class SlidingWindowRateLimiter:
    """In-process sliding-window limiter keyed by any hashable principal.

    Keys are chat ids for the Telegram adapter and device ids for the HTTP
    API. The window is process-local: two processes do not share a budget.
    """

    def __init__(self, limit: int = 10, window_seconds: float = 60.0):
        self.limit = limit
        self.window_seconds = window_seconds
        self._events: dict[Hashable, Deque[float]] = defaultdict(deque)

    def allow(self, key: Hashable, now: float | None = None) -> bool:
        return _consume_window_slot(
            self._events[key],
            self.limit,
            self.window_seconds,
            time.monotonic() if now is None else now,
        )

    def retry_after(self, key: Hashable, now: float | None = None) -> float:
        """Seconds until this principal's window admits again; 0.0 if it would.

        Read-only: it neither spends nor forgets a slot, so answering the
        refusal cannot change how often the refusal happens. The slot that has
        to leave the window is the OLDEST one still counted, because the deque
        never holds more than `limit` entries.
        """
        moment = time.monotonic() if now is None else now
        events = self._events.get(key)
        if not events:
            return 0.0
        cutoff = moment - self.window_seconds
        live = [event for event in events if event > cutoff]
        if len(live) < self.limit:
            return 0.0
        return max(0.0, live[len(live) - self.limit] + self.window_seconds - moment)
