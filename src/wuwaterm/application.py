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
callers that use this pipeline, the one adapter-specific step is injected:

* ``markup_translator`` — an adapter-supplied async callable that translates a
  markup payload (Telegram HTML today) while preserving its structure. The
  Telegram command adapter injects one; the HTTP API deliberately injects none
  and is therefore plain-text only.

Text longer than one model request is cut with segmentation-v1 (ADR 0019): each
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
import threading
import sys
import time
from collections import Counter, defaultdict, deque
from collections.abc import AsyncGenerator, Awaitable, Callable, Sequence
from contextlib import AbstractAsyncContextManager, aclosing, nullcontext
from dataclasses import dataclass, field, replace
from functools import partial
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
from .protected_text import has_unexpected_structure_placeholder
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
from .segmentation import Segment as Segment
from .segmentation import WHITESPACE as _SEGMENT_WHITESPACE
from .semantic_review import (
    SEMANTIC_MODEL_ENV,
    SEMANTIC_PURPOSE,
    ContextBefore as ContextBefore,
    Precedent as Precedent,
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
    extract_document_anchor as extract_document_anchor,
    extract_established_renderings as extract_established_renderings,
)
from .doc_ledger import (
    DocLedger as DocLedger,
    DocLedgerEntry as DocLedgerEntry,
    bounded_established_renderings as bounded_established_renderings,
)
from .document_selection import (
    Choice as Choice,
    Example as Example,
    select_examples,
)
from .document_translation import (
    BatchCall,
    BatchDraft,
    BatchEnd,
    BatchGroupResult,
    DEFAULT_TRANSLATION_SEGMENT_LIMIT as DEFAULT_TRANSLATION_SEGMENT_LIMIT,
    MIN_TRANSLATION_SEGMENT_LIMIT as MIN_TRANSLATION_SEGMENT_LIMIT,
    MAX_TRANSLATION_SEGMENT_LIMIT as MAX_TRANSLATION_SEGMENT_LIMIT,
    TRANSLATION_SEGMENT_LIMIT_ENV as TRANSLATION_SEGMENT_LIMIT_ENV,
    WHOLE_DOC_BATCH_CHAR_LIMIT as WHOLE_DOC_BATCH_CHAR_LIMIT,
    plan_translation_stream_segments as plan_translation_stream_segments,
    resolve_translation_segment_limit as resolve_translation_segment_limit,
    KNOWLEDGE_RETRIEVAL_MODES as KNOWLEDGE_RETRIEVAL_MODES,
    KnowledgeRetrievalMode as KnowledgeRetrievalMode,
    TranslationContext as TranslationContext,
    PROTECTED_MAX_STRUCTURES as PROTECTED_MAX_STRUCTURES,
    PROTECTED_MAX_VISIBLE_CONTEXT_SCALARS as PROTECTED_MAX_VISIBLE_CONTEXT_SCALARS,
    DocumentStructure as DocumentStructure,
    DocumentPart as DocumentPart,
    DocumentPlan as DocumentPlan,
    DocumentRequest as DocumentRequest,
    Done as Done,
    Unit as Unit,
    Draft as Draft,
    CompletedSegment as CompletedSegment,
    Complete as Complete,
    plan_document as plan_document,
    document_parts,
    UnitCall,
    UnitResult,
    translate_document,
)
from .domain_knowledge import DomainKnowledgeCandidate as DomainKnowledgeCandidate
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
from .llm_transport import warm_model_tls as warm_model_tls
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
    LLMFailureDiagnostic,  # Intentionally re-exported for adapters.
    LLMTranslationError as LLMTranslationError,
    LlmRuntimeConfig as LlmRuntimeConfig,
    PreparedBatchRequest,
    ProviderProfile,
    SentenceTranslator,
    TRANSLATION_UNAVAILABLE_NOTICE as TRANSLATION_UNAVAILABLE_NOTICE,
    ConfirmedOfficialTerms,
    await_shielded,
    llm_configured as _llm_configured,
    log_llm_failure,
    resolve_provider_profile_from_env,
    run_offloaded as _offloaded,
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
    STRUCTURAL_RETRY_MIN_REMAINING_SECONDS as STRUCTURAL_RETRY_MIN_REMAINING_SECONDS,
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
    "document-translation-v1",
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


# The index of the segment being written and its finished sentences so far.
# Called from inside the model read, so it must neither wait nor raise.
DraftListener = Callable[[int, str], None]


class Offload(Protocol):
    def __call__(
        self,
        func: Callable[_P, _R],
        /,
        *args: _P.args,
        **kwargs: _P.kwargs,
    ) -> Awaitable[_R]: ...


MarkupTranslator = Callable[..., Awaitable[MarkupTranslation]]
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
    if effective_mode in KNOWLEDGE_RETRIEVAL_MODES and effective_mode != "lexical":
        return None
    return await _offloaded(
        offload, _retrieval_mode_error, effective_mode, translator
    )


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
    deferred_stores: list[Callable[[], None]] | None = None,
) -> TranslationOutcome:
    if (
        allow_dictionary_fallback
        and outcome.kind == KIND_LLM
        and not _is_llm_configured(llm_config)
    ):
        return _dictionary_fallback_outcome(outcome)
    if outcome.kind == KIND_LLM and cache_key is not None:
        store = partial(
            _cache_store, translation_cache,
            cache_key,
            collector,
            outcome.text,
            to_chinese=outcome.to_chinese,
            dictionary_miss=outcome.dictionary_miss,
        )
        if deferred_stores is None:
            store()
        else:
            deferred_stores.append(store)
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


@dataclass(frozen=True)
class DocumentRuntime:
    """Dictionary, translator (including KB), model and cache from one lease."""

    service: TermService
    translator: SentenceTranslator
    llm_config: LlmRuntimeConfig | None = None
    cache: TranslationCache | None = None


async def _legacy_unit(
    call: UnitCall, *, translator: SentenceTranslator, to_chinese: bool,
    before_llm_call: LlmCallGuard | None, llm_config: LlmRuntimeConfig | None,
    translation_cache: TranslationCache | None, offload: Offload | None,
    deferred_stores: list[Callable[[], None]] | None = None,
) -> UnitResult:
    """The legacy request already passed its whole-input dictionary stage."""
    if not call.core:
        return UnitResult(TranslationOutcome(KIND_NOOP, "", to_chinese))
    refusal = _deadline_refusal(call.budget)
    if refusal is not None:
        return UnitResult(_llm_failure_outcome(
            LLMTranslationError(TRANSLATION_UNAVAILABLE_NOTICE, reason=refusal), to_chinese
        ))
    listener = call.on_draft
    # Only this unit's references belong in its cache entry. Merge them
    # once into the request collector on a hit as well as on a miss.
    parent = current_prompt_reference_collector()
    with collect_prompt_references() if parent is not None else nullcontext() as collector:
        job = TranslationJob(call.core, forced_to_chinese=to_chinese, context=call.context)
        outcome = await _translate_prepared(
            translator, job, call.core, to_chinese, call.context.retrieval_mode,
            before_llm_call=before_llm_call, execution_budget=call.budget,
            llm_config=llm_config, translation_cache=translation_cache, offload=offload,
            allow_dictionary_fallback=False, deferred_stores=deferred_stores,
            on_draft=(lambda _, text: listener(text)) if listener else None,
        )
    if parent is not None and collector is not None:
        parent.replay_snapshot(collector.snapshot())
    official = ConfirmedOfficialTerms()
    if call.collect_official and not outcome.failed:
        official = _confirmed_official_terms(
            translator, call.core, outcome.text.strip("".join(_SEGMENT_WHITESPACE)), to_chinese=to_chinese
        )
    return UnitResult(outcome, official)


def document_events(
    request: DocumentRequest,
    acquire: Callable[[], AbstractAsyncContextManager[DocumentRuntime]],
    *,
    before_llm_call: LlmCallGuard | None = None,
    offload: Offload | None = None,
    execution_budget: OperationExecutionBudget | None = None,
    plan: DocumentPlan | None = None,
) -> AsyncGenerator[Unit | Draft | CompletedSegment | Complete]:
    """Acquire one runtime per pending unit, after announcing its offsets."""
    async def translate(call: UnitCall) -> UnitResult:
        parts = document_parts(request, call.unit.segment) if request.structures else None
        if not call.core:
            return UnitResult(TranslationOutcome(KIND_NOOP, "", request.to_chinese), parts=parts)
        listener = call.on_draft
        async with acquire() as runtime:
            with collect_prompt_references() if request.include_prompt_references else nullcontext() as collector:
                if parts and len(parts) > 1:
                    protected = await translate_protected_request_async(
                        runtime.service, runtime.translator,
                        ProtectedTranslationJob(
                            visible_segments=tuple(p.text for p in parts),
                            structures=tuple(
                                ProtectedStructure("", request.structures[p.index].hint)
                                for p in parts[:-1]
                            ),
                            forced_to_chinese=request.to_chinese,
                            context=call.context,
                            fallback_text=call.core if request.fallback_to_plain else None,
                            fallback_to_plain=request.fallback_to_plain,
                        ),
                        execution_budget=call.budget, llm_config=runtime.llm_config,
                        retrieval_mode=request.retrieval_mode, before_llm_call=before_llm_call,
                        translation_cache=runtime.cache, offload=offload,
                    )
                    # Hints are model context. Only the visible strings enter the
                    # manuscript and the replayed translation history.
                    translated = protected.translated_segments
                    text = "".join(translated) if protected.protected_used else protected.text
                    outcome = TranslationOutcome(
                        protected.kind, text, request.to_chinese, protected.dictionary_miss,
                        error_code=protected.error_code, llm_failure=protected.llm_failure,
                    )
                    return UnitResult(
                        outcome,
                        prompt_references=project_prompt_references(collector.snapshot()) if collector else None,
                        parts=tuple(
                            replace(p, text=t) for p, t in zip(parts, translated, strict=True)
                        ) if protected.protected_used else None,
                    )
                error = await _retrieval_mode_failure(runtime.translator, request.retrieval_mode, offload)
                if error is not None:
                    return UnitResult(TranslationOutcome(
                        KIND_ERROR, error, request.to_chinese, error_code=ERROR_INVALID_REQUEST,
                    ))
                job = TranslationJob(call.core, forced_to_chinese=request.to_chinese, context=call.context)
                config = _effective_llm_config(runtime.translator, runtime.llm_config)
                configured = _is_llm_configured(config)
                stage = await _offloaded(
                    offload, _dictionary_stage, runtime.service, runtime.translator, job,
                    LLM_INPUT_CHAR_LIMIT, configured,
                )
                # Exact/fuzzy answers are ordinary dictionary hits. Substituting
                # terms in unmatched prose requires explicit fallback consent.
                if stage.outcome is None and not configured and not request.fallback_to_dictionary:
                    return UnitResult(TranslationOutcome(
                        KIND_ERROR, TRANSLATION_UNAVAILABLE_NOTICE, request.to_chinese,
                        error_code=ERROR_LLM_UNAVAILABLE,
                    ))
                outcome = stage.outcome or await _translate_prepared(
                    runtime.translator, job, stage.prepared, request.to_chinese, request.retrieval_mode,
                    execution_budget=call.budget, llm_config=runtime.llm_config,
                    before_llm_call=before_llm_call, translation_cache=runtime.cache,
                    offload=offload, allow_dictionary_fallback=request.fallback_to_dictionary,
                    on_draft=(lambda _, text: listener(text)) if listener else None,
                )
                references = project_prompt_references(collector.snapshot()) if collector else None
                # A document can have structure elsewhere but none inside this unit.
                if parts:
                    parts = (replace(parts[0], text=outcome.text.strip("".join(_SEGMENT_WHITESPACE))),)
                return UnitResult(outcome, prompt_references=references, parts=parts)

    async def translate_batch(
        call: BatchCall,
    ) -> AsyncGenerator[BatchDraft | BatchGroupResult | BatchEnd, None]:
        changed = asyncio.Event()
        ready_groups: deque[tuple[int, str]] = deque()
        latest_draft: tuple[int, str] | None = None
        max_pushed_group = -1
        prepared_ref: PreparedBatchRequest | None = None
        end_event: BatchEnd | None = None
        prepare_cancelled = threading.Event()
        group_mems = (
            tuple(select_examples(u.segment, request.examples) for u in call.units)
            if request.examples
            else None
        )
        group_parts_all = tuple(document_parts(request, u.segment) for u in call.units) if request.structures else None
        group_protected = tuple(
            (tuple(p.text for p in parts), tuple(ProtectedStructure("", request.structures[p.index].hint) for p in parts[:-1]))
            if len(parts) > 1 else None
            for parts in group_parts_all
        ) if group_parts_all is not None else None
        group_core_offsets = tuple(u.segment.core_start - call.units[0].segment.core_start for u in call.units)

        def _push_group(g_idx: int, raw_slice: str) -> None:
            nonlocal latest_draft, max_pushed_group
            if g_idx > max_pushed_group:
                max_pushed_group = g_idx
            if latest_draft is not None and latest_draft[0] <= g_idx:
                latest_draft = None
            ready_groups.append((g_idx, raw_slice))
            changed.set()

        def _push_draft(g_idx: int, text: str) -> None:
            nonlocal latest_draft
            if g_idx <= max_pushed_group:
                return
            latest_draft = (g_idx, text)
            changed.set()

        async def _produce() -> None:
            nonlocal prepared_ref, end_event
            async with acquire() as runtime:
                if not callable(getattr(runtime.translator, "run_batch_stream", None)):
                    end_event = BatchEnd(0, "fallback_single")
                    return
                error = await _retrieval_mode_failure(runtime.translator, request.retrieval_mode, offload)
                if error is not None:
                    end_event = BatchEnd(
                        0, "upstream_error",
                        TranslationOutcome(KIND_ERROR, error, request.to_chinese, error_code=ERROR_INVALID_REQUEST),
                    )
                    return
                if not _is_llm_configured(_effective_llm_config(runtime.translator, runtime.llm_config)):
                    end_event = BatchEnd(0, "fallback_single")
                    return
                try:
                    prepared_ref = await _offloaded(
                        offload,
                        runtime.translator.prepare_batch_request,
                        call.cores,
                        call.source_text,
                        to_chinese=request.to_chinese,
                        context=call.context,
                        retrieval_mode=request.retrieval_mode,
                        llm_config=runtime.llm_config,
                        cancel_event=prepare_cancelled,
                        execution_budget=call.budget,
                        group_memory_references=group_mems,
                        group_protected=group_protected,
                        group_core_offsets=group_core_offsets,
                    )
                except LLMTranslationError as exc:
                    end_event = BatchEnd(
                        0, "upstream_error", _llm_failure_outcome(exc, request.to_chinese)
                    )
                    return
                committed, reason, err = await runtime.translator.run_batch_stream(
                    prepared_ref,
                    on_group=_push_group,
                    on_draft=_push_draft if call.include_drafts else None,
                    before_llm_call=before_llm_call,
                    execution_budget=call.budget,
                    llm_config=runtime.llm_config,
                )
                err_outcome = _llm_failure_outcome(err, request.to_chinese) if err is not None else None
                end_event = BatchEnd(committed, reason, err_outcome)

        producer = asyncio.create_task(_produce())
        producer.add_done_callback(lambda _: changed.set())

        async def _stop_producer() -> None:
            prepare_cancelled.set()
            if not producer.done():
                producer.cancel()
            await await_shielded(producer)

        try:
            while ready_groups or latest_draft is not None or not producer.done():
                if ready_groups:
                    g_idx, raw_slice = ready_groups.popleft()
                    if latest_draft is not None and latest_draft[0] <= g_idx:
                        latest_draft = None
                    assert prepared_ref is not None
                    g_parts = group_parts_all[g_idx] if group_parts_all is not None else None
                    g_ctx = replace(call.context, memory_references=group_mems[g_idx]) if group_mems is not None else call.context
                    failed_result: UnitResult | None = None
                    retry_exc: LLMTranslationError | None = None
                    async with acquire() as runtime:
                        with collect_prompt_references() if request.include_prompt_references else nullcontext() as group_collector:
                            if group_collector is not None:
                                initial_handle = group_collector.begin_call(
                                    attempt_kind="initial",
                                    rendered=prepared_ref.group_prompt_references[g_idx],
                                )
                                initial_handle.mark_response_received()
                            try:
                                finalized, restored_pt = await runtime.translator.finalize_batch_group_result(
                                    prepared_ref, g_idx, raw_slice,
                                    to_chinese=request.to_chinese, context=g_ctx,
                                    execution_budget=call.budget, before_llm_call=before_llm_call,
                                    llm_config=runtime.llm_config,
                                )
                            except LLMTranslationError as exc:
                                reason = _safe_business_reason(getattr(exc, "reason", None))
                                is_prot = bool(g_parts and len(g_parts) > 1)
                                batch_has_prot = any(u.protected is not None for u in prepared_ref.units)
                                if batch_has_prot and (
                                    (is_prot and reason in _PROTECTED_FALLBACK_REASONS)
                                    or (not is_prot and reason == "protected_text_integrity")
                                ):
                                    retry_exc = exc
                                else:
                                    references = project_prompt_references(group_collector.snapshot()) if group_collector is not None else None
                                    failed_result = UnitResult(_llm_failure_outcome(exc, request.to_chinese), prompt_references=references)
                            else:
                                outcome = TranslationOutcome(
                                    kind=KIND_LLM, text=finalized, to_chinese=request.to_chinese,
                                    dictionary_miss=_should_append_dict_miss(
                                        call.cores[g_idx], runtime.translator, finalized, to_chinese=request.to_chinese
                                    ),
                                )
                                references = project_prompt_references(group_collector.snapshot()) if group_collector is not None else None
                                if restored_pt is not None and g_parts and len(g_parts) > 1:
                                    g_parts = tuple(replace(p, text=t) for p, t in zip(g_parts, restored_pt.visible_segments, strict=True))
                                elif g_parts:
                                    g_parts = (replace(g_parts[0], text=outcome.text.strip("".join(_SEGMENT_WHITESPACE))),)
                    if retry_exc is not None:
                        log_llm_failure(safe_llm_failure_diagnostic(retry_exc))
                        retry_res = await translate(UnitCall(call.units[g_idx], call.cores[g_idx], g_ctx, call.budget, None, False))
                        if (
                            not (g_parts and len(g_parts) > 1)
                            and not retry_res.outcome.failed
                            and has_unexpected_structure_placeholder(call.cores[g_idx], retry_res.outcome.text)
                        ):
                            retry_res = UnitResult(
                                _llm_failure_outcome(
                                    LLMTranslationError(TRANSLATION_UNAVAILABLE_NOTICE, reason="protected_text_integrity"),
                                    request.to_chinese,
                                ),
                                prompt_references=retry_res.prompt_references,
                            )
                        if retry_res.outcome.failed:
                            await _stop_producer()
                            yield BatchGroupResult(g_idx, retry_res)
                            return
                        yield BatchGroupResult(g_idx, retry_res)
                        continue
                    if failed_result is not None:
                        await _stop_producer()
                        yield BatchGroupResult(g_idx, failed_result)
                        return
                    yield BatchGroupResult(g_idx, UnitResult(outcome, prompt_references=references, parts=g_parts))
                elif latest_draft is not None:
                    d_g_idx, d_text = latest_draft
                    latest_draft = None
                    yield BatchDraft(d_g_idx, d_text)
                elif not producer.done():
                    await changed.wait()
                    changed.clear()
            await producer
            if end_event is not None:
                yield end_event
        finally:
            await _stop_producer()

    return translate_document(
        request,
        translate,
        translate_batch=translate_batch,
        execution_budget=execution_budget,
        plan=plan,
        offload=offload,
    )


async def _collect_legacy_translation(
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
    segment_limit: int | None = None,
    on_draft: DraftListener | None = None,
    translation_cache: TranslationCache | None = None,
    offload: Offload | None = None,
) -> TranslationOutcome:
    """Adapt fixed-generation JSON and SSE to the same document events."""
    request = DocumentRequest(
        text, to_chinese, preset="legacy_long", context=context,
        segment_limit=segment_limit, stream_first_window=on_segment is not None,
        retrieval_mode=_effective_retrieval_mode(retrieval_mode, context),
        include_drafts=on_draft is not None,
    )

    # A tag pair can span units. Do not cache an invalid preview that
    # would keep breaking the reassembled document on every retry.
    deferred_stores: list[Callable[[], None]] | None = [] if "<" in text else None
    translate = partial(
        _legacy_unit, translation_cache=translation_cache, offload=offload,
        deferred_stores=deferred_stores, translator=translator, to_chinese=to_chinese,
        before_llm_call=before_llm_call, llm_config=llm_config,
    )

    pieces: list[str] = []
    async with aclosing(translate_document(
        request, translate,
        execution_budget=execution_budget, should_cancel=should_cancel,
    )) as events:
        async for event in events:
            if isinstance(event, Complete) and event.error is not None:
                return event.error
            if isinstance(event, Draft) and on_draft is not None:
                on_draft(event.unit.index, event.text)
            if isinstance(event, CompletedSegment):
                s = event.unit.segment
                translated = event.done.target
                raw = text[s.start:s.core_start] + translated + text[s.core_end:s.end]
                pieces.append(raw)
                if on_segment is not None:
                    response = on_segment(s, translated if s.core_start < s.core_end else raw)
                    if inspect.isawaitable(response):
                        await response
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
    if deferred_stores:
        for store in deferred_stores:
            store()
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
    on_draft: DraftListener | None = None,
    offload: Offload | None = None,
) -> TranslationOutcome:
    effective_mode = _effective_retrieval_mode(retrieval_mode, context)
    extra_kwargs: dict[str, Any] = {}
    if on_draft is not None:
        extra_kwargs["on_draft"] = partial(on_draft, 0)
    if offload is not None:
        extra_kwargs["offload"] = offload
    legacy = context is not None and context.archive_document is not None
    if effective_mode != "auto" and not legacy:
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
        dictionary_miss=not legacy and _should_append_dict_miss(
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
    on_draft: DraftListener | None = None,
) -> TranslationOutcome:
    """Run the shared dictionary-first pipeline for one job.

    ``on_draft`` receives the unchecked, growing text of the segment the model
    is writing. It changes neither the outcome nor the cache key.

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
    # Only trusted callers get an input_limit above LLM_INPUT_CHAR_LIMIT.
    # Long text is split internally with resolve_translation_segment_limit()
    # (default 4,500 scalars), so every LLM call keeps the public per-call bound.
    if is_long_plain:
        outcome = await _collect_legacy_translation(
            translator,
            request.text,
            to_chinese=to_chinese,
            context=request.context,
            before_llm_call=before_llm_call,
            on_segment=on_segment,
            should_cancel=should_cancel,
            translation_cache=translation_cache, offload=offload,
            execution_budget=execution_budget,
            retrieval_mode=effective_mode,
            on_draft=on_draft,
            **cfg_kwargs,
        )
        return _finalize_plain_outcome(
            outcome,
            allow_dictionary_fallback=allow_dictionary_fallback,
            translation_cache=None,
            cache_key=None,
            collector=None,
            llm_config=effective_llm_config,
        )

    return await _translate_prepared(
        translator, request, prepared, to_chinese, effective_mode,
        execution_budget=execution_budget, llm_config=llm_config,
        before_llm_call=before_llm_call, translation_cache=translation_cache,
        offload=offload, allow_dictionary_fallback=allow_dictionary_fallback,
        markup_translator=markup_translator, on_draft=on_draft,
    )


async def _translate_prepared(
    translator: SentenceTranslator,
    request: TranslationJob,
    prepared: str,
    to_chinese: bool,
    effective_mode: KnowledgeRetrievalMode,
    *,
    execution_budget: OperationExecutionBudget | None,
    llm_config: LlmRuntimeConfig | None,
    before_llm_call: LlmCallGuard | None,
    translation_cache: TranslationCache | None,
    offload: Offload | None,
    allow_dictionary_fallback: bool,
    on_draft: DraftListener | None,
    markup_translator: MarkupTranslator | None = None,
    deferred_stores: list[Callable[[], None]] | None = None,
) -> TranslationOutcome:
    effective_llm_config = _effective_llm_config(translator, llm_config)
    model_configured = _is_llm_configured(effective_llm_config)
    cfg_kwargs: dict[str, Any] = {"llm_config": llm_config} if llm_config is not None else {}
    scope = KnowledgeReadScope()
    cache_key, collector, cached = await _lookup_translation_cache(
        translation_cache,
        translator,
        offload=offload,
        knowledge_scope=scope,
        enabled=markup_translator is None and model_configured,
        request_kind="plain",
        to_chinese=to_chinese,
        retrieval_mode=effective_mode,
        source_text=request.text,
        prepared_text=prepared,
        context=request.context,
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
            on_draft=on_draft,
            offload=offload,
            **cfg_kwargs,
        )
        return _finalize_plain_outcome(
            outcome,
            allow_dictionary_fallback=allow_dictionary_fallback,
            translation_cache=translation_cache,
            cache_key=cache_key if scope.cacheable else None,
            collector=collector,
            deferred_stores=deferred_stores,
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
                # Only the plain retry's result reaches the caller, so record
                # why the protected attempt was rejected before it runs.
                log_llm_failure(safe_llm_failure_diagnostic(exc))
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
) -> SentenceTranslator:
    """Create a term-locking translator with adapter-owned LLM budgets.

    Each adapter builds its own translator, so the LLM concurrency limit is
    per process and per adapter — never a global budget.

    The G4 policy (all-soft en->zh guidance and the post-verify repair) is
    fixed on and takes no rollback switch. A bound LLM config bypasses
    environment defaults.
    """
    if provider_profile is not None:
        resolved_profile = provider_profile
    elif llm_config is not None:
        resolved_profile = DEFAULT_PROVIDER_PROFILE
    else:
        resolved_profile = resolve_provider_profile_from_env(logger=LOGGER)
    return SentenceTranslator(
        db_path,
        service=service,
        llm_timeout_seconds=timeout,
        llm_max_concurrency=max_concurrency,
        llm_max_transient_retries=max_transient_retries,
        en_zh_protocol=en_zh_protocol,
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
        "document-translation-v1",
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

    def retry_after(self) -> float:
        """Time until the oldest call frees a slot, without spending one."""
        if len(self._calls) < self.calls_per_minute:
            return 0.0
        return max(0.0, self._calls[0] + self.window_seconds - self._clock())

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
