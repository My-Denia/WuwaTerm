"""FastAPI application for the wuwaterm HTTP adapter.

Design constraints that show up all over this module:

* Plain text only. The Telegram HTML path is an adapter extension injected by
  the bot; this adapter injects no markup translator, so rich-text markup can
  never leak into the HTTP contract.
* Every failure renders the same envelope with an enumerated code
  (see :mod:`wuwaterm_api.errors`), so a client can branch on ``code`` and
  never on prose.
* Budgets are per process. This adapter has its own translator instance,
  its own LLM concurrency slot count and its own per-minute call budget; they
  are never described as global.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import json
import logging
import re
import sqlite3
import threading
import time
import uuid
from contextlib import asynccontextmanager
from contextvars import ContextVar
from importlib.metadata import PackageNotFoundError, version as package_version
from typing import Annotated, Any, Literal
from urllib.parse import unquote

import anyio
import anyio.lowlevel
from fastapi import Depends, FastAPI, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, Field, model_validator
from starlette.datastructures import MutableHeaders
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.requests import ClientDisconnect
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from wuwaterm.application import (
    CAPABILITY_HYBRID_RAG,
    CAPABILITY_KNOWLEDGE_RETRIEVAL,
    ERROR_FORBIDDEN,
    ERROR_INPUT_TOO_LONG,
    ERROR_KNOWLEDGE_UNAVAILABLE,
    ERROR_LLM_UNAVAILABLE,
    ERROR_INTERNAL,
    ERROR_INVALID_REQUEST,
    ERROR_PAYLOAD_TOO_LARGE,
    ERROR_RATE_LIMITED,
    ERROR_UNAUTHORIZED,
    KIND_ERROR,
    KIND_LLM,
    KNOWLEDGE_RETRIEVAL_MODES,
    PROMPT_REFERENCES_MAX_ATTACHMENT_BYTES,
    PROMPT_REFERENCES_MAX_RESPONSE_BYTES,
    PROTECTED_MAX_STRUCTURES,
    PROTECTED_MAX_VISIBLE_CONTEXT_SCALARS,
    REVIEW_DENSE_MAX_FINDINGS,
    REVIEW_FEATURE_AMBIGUOUS_MENTION,
    REVIEW_MAX_FINDINGS,
    REVIEW_MAX_SIDE_SCALARS,
    SEMANTIC_CATEGORIES,
    SEMANTIC_CONFIDENCES,
    SEMANTIC_EXPLAIN_LANGUAGES,
    SEMANTIC_MAX_ALTERNATIVES,
    SEMANTIC_MAX_CONTEXT_SCALARS,
    SEMANTIC_MAX_EXCERPT_SCALARS,
    SEMANTIC_MAX_ISSUES,
    SEMANTIC_MAX_PRECEDENT_RENDERING_SCALARS,
    SEMANTIC_MAX_PRECEDENT_SNIPPET_SCALARS,
    SEMANTIC_MAX_PRECEDENT_SURFACE_SCALARS,
    SEMANTIC_MAX_PRECEDENTS,
    SEMANTIC_MAX_RATIONALE_SCALARS,
    SEMANTIC_MAX_REPLACEMENT_SCALARS,
    SEMANTIC_MAX_SIDE_SCALARS,
    SEMANTIC_PRECEDENT_CHOICES,
    SEMANTIC_PRECEDENT_SCOPES,
    SEMANTIC_REVIEW_VERSION,
    SEMANTIC_TERM_EFFECTS,
    STRUCTURE_CHECK_MAX_FINDINGS,
    STRUCTURE_CHECK_MAX_SEGMENTS,
    STRUCTURE_CHECK_MAX_SIDE_SCALARS,
    STRUCTURE_CHECK_MAX_TOTAL_SCALARS,
    STRUCTURE_CHECKS,
    STRUCTURE_RULES,
    DEFAULT_MAX_CONTEXT_EN_SCALARS,
    DEFAULT_MAX_CONTEXT_ZH_SCALARS,
    DEFAULT_MAX_CONTEXTS_PER_HIT,
    DEFAULT_MAX_RELATIONS_PER_HIT,
    ContextBefore,
    DomainKnowledgeQueryResult,
    KnowledgeDecisionReason,
    KnowledgeRuntime,
    KnowledgeUnavailableError,
    LLMFailureDiagnostic,
    LlmCallBudget,
    Precedent,
    ProtectedStructure,
    ProtectedTranslationJob,
    SemanticReviewJob,
    TranslationContext,
    LlmCallGuard,
    ReviewRequestError,
    SlidingWindowRateLimiter,
    StructureCheckSegment,
    StructureSpan,
    TranslationJob,
    build_knowledge_runtime,
    build_term_service,
    build_translation_cache,
    build_translator,
    check_structure,
    collect_prompt_references,
    dictionary_identity,
    llm_configured,
    lookup_terms,
    probe_database,
    project_prompt_references,
    project_review_report,
    query_domain_knowledge,
    review_pair,
    semantic_review_async,
    service_capabilities,
    service_metadata,
    translate_protected_request_async,
    translate_request_async,
)
from wuwaterm.logging_utils import redact_id
from wuwaterm.request_trace import (
    STAGE_DONE,
    STAGE_POSTPROCESS,
    STAGE_PREPARE_TERMS,
    UNKNOWN_VALUE,
    RuntimeMetrics,
    completion_fields,
    current as current_trace,
    deadline_expired,
    direction_from_target,
    log_strategy_summary,
    mark_timed_out,
    reset as reset_trace,
    set_deadline,
    set_direction,
    set_stage,
    start as start_trace,
    timing_fields,
)
from wuwaterm.translation_policy import LLM_INPUT_CHAR_LIMIT

from . import API_VERSION, TERM_QUERY_MAX_LENGTH
from .auth import SCOPE_META, SCOPE_TRANSLATE, TOKEN_SCHEME, Device, DeviceStore
from .errors import MESSAGE_BY_CODE, ApiError, error_body
from .settings import DEFAULT_LONG_TEXT_INPUT_LIMIT

# Framework-raised routing failures mapped onto the published vocabulary.
_ROUTING_ERROR_CODES = {
    400: ERROR_INVALID_REQUEST,
    401: ERROR_UNAUTHORIZED,
    403: ERROR_FORBIDDEN,
    404: ERROR_INVALID_REQUEST,
    405: ERROR_INVALID_REQUEST,
    413: ERROR_PAYLOAD_TOO_LARGE,
    429: ERROR_RATE_LIMITED,
}

LOGGER = logging.getLogger("wuwaterm_api")

REQUEST_ID_HEADER = "X-Request-Id"
AUTH_STATUS_PATH = f"/{API_VERSION}/auth/status"
AUTH_STATUS_RESPONSE_HEADERS = {
    "Cache-Control": {"description": "Always no-store", "schema": {"type": "string"}},
    "X-Request-Id": {"description": "Server-generated request ID", "schema": {"type": "string"}},
}

# Additive review-v2 features. A client asks for them explicitly, so a caller
# that sends no header keeps the published response exactly: a 32-finding page
# whose findings carry the seven published keys.
REVIEW_FEATURES_HEADER = "X-WuwaTerm-Review-Features"
REVIEW_FEATURE_DENSE = "dense-128"
REVIEW_FEATURE_REASON = "reason-v1"
REVIEW_FEATURES = frozenset(
    {REVIEW_FEATURE_DENSE, REVIEW_FEATURE_REASON, REVIEW_FEATURE_AMBIGUOUS_MENTION}
)


PROTOCOL_VERSION_HEADER = "X-WuwaTerm-Protocol-Version"
PROTOCOL_VERSION = "1"
META_FEATURES_HEADER = "X-WuwaTerm-Meta-Features"
META_FEATURE_CAPABILITIES = "capabilities-v1"
META_FEATURES = frozenset({META_FEATURE_CAPABILITIES})


def _parse_feature_header(
    request: Request,
    header_name: str,
    allowed: frozenset[str],
    *,
    label: str,
) -> frozenset[str]:
    values = request.headers.getlist(header_name)
    if not values:
        return frozenset()
    tokens: list[str] = []
    for value in values:
        for part in value.split(","):
            token = part.strip()
            if not token:
                raise ApiError(
                    ERROR_INVALID_REQUEST, f"{label} feature list has an empty entry"
                )
            tokens.append(token)
    if len(set(tokens)) != len(tokens):
        raise ApiError(ERROR_INVALID_REQUEST, f"{label} feature is repeated")
    unknown = set(tokens) - allowed
    if unknown:
        raise ApiError(ERROR_INVALID_REQUEST, f"{label} feature is not supported")
    return frozenset(tokens)


def _meta_features(request: Request) -> frozenset[str]:
    """Parse the caller's meta feature header, failing closed."""
    return _parse_feature_header(
        request, META_FEATURES_HEADER, META_FEATURES, label="meta"
    )


def _review_features(request: Request, review_version: str) -> frozenset[str]:
    """Parse the caller's review feature header, failing closed.

    Every header line is read, and each line may hold a comma separated list.
    The grammar is deliberately exact, and it matches what the shipped web BFF
    sends, so the two never disagree about what a request asked for:
    a missing header means no features, and a header that is present must name
    at least one known token, must not repeat one, and must not contain an
    empty part. An empty part (a trailing comma or a blank line of its own), a
    duplicated token or an unknown one is `invalid_request`, because a caller
    must never be left believing it switched something on. Any header at all on
    `review-v1` is refused, since that protocol has none of these features.
    `ambiguous-mention-v1` without `reason-v1` is refused too: its findings are
    told apart from other `not_evaluated` findings only by their reason.
    """
    if not request.headers.getlist(REVIEW_FEATURES_HEADER):
        return frozenset()
    if review_version != "review-v2":
        raise ApiError(ERROR_INVALID_REQUEST, "review features require review-v2")
    tokens = _parse_feature_header(
        request, REVIEW_FEATURES_HEADER, REVIEW_FEATURES, label="review"
    )
    if REVIEW_FEATURE_AMBIGUOUS_MENTION in tokens and REVIEW_FEATURE_REASON not in tokens:
        raise ApiError(
            ERROR_INVALID_REQUEST, "ambiguous-mention-v1 requires reason-v1"
        )
    return tokens


def _status_response_headers(request: Request) -> dict[str, str]:
    """Keep authentication status responses out of caches, including errors."""
    if request.url.path == AUTH_STATUS_PATH:
        return {"Cache-Control": "no-store"}
    return {}


# --------------------------------------------------------------------------
# Log field rendering
#
# A log line is an output channel with the same rules as a response body. One
# value in a request record is chosen by the caller — the target of a request
# that matched no route — and it is read by an operator in a terminal and by
# whatever collects the stream, so it is rendered rather than interpolated.
#
# Two distinct hazards, and `repr` alone covers only the first:
#
# 1. control sequences. A percent-encoded ESC arrives decoded, and
#    `\x1b]0;…\x07` retitles the window `docker logs` is being read in. `repr`
#    escapes every character that is not printable, which is all of C0 and C1,
#    the bidi overrides, the line/paragraph separators, and every space
#    character except U+0020.
# 2. FORGED FIELDS. The record is whitespace-delimited `key=value`, and `repr`
#    leaves U+0020 alone: a target of `/x status=200 device=id:spoofed` would
#    put a caller's own `status=` and `device=` into the line ahead of the real
#    ones. Quotes do not help — nothing splitting on whitespace respects them.
#    So BOTH halves of what makes a field are escaped: the one whitespace
#    character `repr` keeps, which stops a whitespace tokenizer seeing two
#    fields, and `=`, which stops anything scanning for `status=` anywhere in a
#    line finding a caller's copy first. A rendered value can then contain no
#    field at all. The escapes are unambiguous: `repr` has already doubled any
#    backslash in the input, so a single-backslash `\x20` or `\x3d` can only be
#    one these lines introduced.
# --------------------------------------------------------------------------

# Characters that cannot carry an escape sequence and cannot forge a field
# boundary. `=` is excluded for the reason above: `/status=200` needs no space
# to fool a scanner. Anything outside this set is escaped rather than
# enumerated as dangerous.
_PLAIN_LOG_FIELD = re.compile(r"[A-Za-z0-9._:/@+-]+")
# Source characters of a raw target that are considered at all. This is not
# only a display width: it is also the input bound on the credential check's
# fixed-point decoding, which is quadratic in the length it is given (see
# _route_label). Raising it to see more of a scanner's URL raises that work
# roughly with the square, on the event loop, for an unauthenticated caller.
RAW_TARGET_LOG_LIMIT = 80
# The method is recorded from a CLOSED set rather than as it arrived. A method
# is a caller-chosen token, and this service publishes exactly GET and POST —
# every other verb is already refused with a 405, so the exact spelling of one
# has no operational value, while a free-text field that a caller fills is a
# place for anything at all to end up. Recording membership instead of content
# leaves `route`'s fallback as the only caller-influenced value in the record.
KNOWN_METHODS = frozenset(
    {"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "TRACE", "CONNECT"}
)
OTHER_METHOD = "other"
# And a cap on what is actually WRITTEN. Clipping the source alone does not
# bound the line: one character can render as ten (`\U000e0001`), so eighty
# source characters can become eight hundred and push the fields that matter
# off the end of a terminal. Both bounds are needed — the first keeps the value
# meaningful, the second keeps the record readable.
RENDERED_LOG_LIMIT = 160
# Marks a rendering that hit that cap. Not a space and not `=`, so it cannot
# become a field boundary of its own.
TRUNCATION_MARK = "~"
# What a record names when no device was authenticated. Not `redact_id(None)`:
# that renders as a digest and would read like a principal.
NO_PRINCIPAL = "-"
# Recorded when the caller went away before there was a response. This service
# never SENDS it — nothing was sent — but a record has to say something, and
# saying 500 would send an operator looking for a server fault that did not
# happen. 499 is the long-standing convention for exactly this, so it reads
# correctly to anyone who has met it and is obviously not one of ours.
CLIENT_GONE_STATUS = 499

# A request target is caller-supplied and can therefore carry a CREDENTIAL: a
# client or a proxy that puts a token in the URL instead of the Authorization
# header produces a target that is otherwise perfectly ordinary to look at, and
# escaping is reversible, so recording it escaped would still write the secret
# down. Every token of this service begins with the scheme, so a target that
# contains it is not recorded at all. The query string is never recorded on any
# path, so nothing there needs the same treatment.
#
# Recorded as a bare label with NO digest of the target. A digest would group
# repeats, which is mildly useful, but `redact_id` falls back to an unkeyed
# SHA-256 prefix when no redaction secret is configured — and the API container
# blanks that variable on purpose, because it keys the BOT's redaction. That
# would turn a leaked line into a cheap offline check against guessed secrets,
# sidestepping the deliberately expensive derivation the credential store uses.
# The actionable fact is that a credential reached a URL at all; nothing about
# WHICH one belongs in a log.
_CREDENTIAL_MARKER = f"{TOKEN_SCHEME}."
CREDENTIAL_SHAPED_TARGET = "credential-shaped"
# Percent-decoding is the one transform between the wire and the decoded path,
# and the server applies exactly one round of it — so `%2577td1.` arrives as
# `%77td1.` and a literal search for the marker misses it. The check therefore
# decodes to a FIXED POINT, with no round cap: a cap is just a deeper spelling
# to encode past, which is the failure this whole check exists to stop
# repeating. Termination is structural rather than budgeted — a decode that
# changes anything replaces at least one three-character escape with one
# character, so the string strictly shortens until it stops changing.


def service_version() -> str:
    try:
        return package_version("wuwaterm")
    except PackageNotFoundError:  # pragma: no cover - only in odd installs
        return "unknown"


# --------------------------------------------------------------------------
# Wire models (field names ARE the wire names; no renaming layer anywhere)
# --------------------------------------------------------------------------


class ProtectedStructureRequestBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    visible_context: str = Field(
        default="",
        max_length=PROTECTED_MAX_VISIBLE_CONTEXT_SCALARS,
        description=(
            "Optional plain-text visible contribution of the opaque structure "
            "(for example a decoded entity), never raw markup."
        ),
    )


class ProtectedTextRequestBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    visible_segments: list[str] = Field(
        min_length=1,
        max_length=PROTECTED_MAX_STRUCTURES + 1,
        description=(
            "Alternating plain-text visible segments around opaque structures; "
            "must contain len(structures) + 1 entries."
        ),
    )
    structures: list[ProtectedStructureRequestBody] = Field(
        default_factory=list,
        max_length=PROTECTED_MAX_STRUCTURES,
        description="Opaque structural boundaries between visible segments.",
    )
    fallback_to_plain: bool = Field(
        default=False,
        description=(
            "When true and text is supplied, allow one plain-text retry inside "
            "the same operation budget if the model breaks structural placeholders."
        ),
    )

    @model_validator(mode="after")
    def validate_protected_shape(self) -> "ProtectedTextRequestBody":
        if len(self.visible_segments) != len(self.structures) + 1:
            raise ValueError("one more visible segment than structures is required")
        if any(_has_isolated_surrogate(seg) for seg in self.visible_segments) or any(
            _has_isolated_surrogate(item.visible_context) for item in self.structures
        ):
            raise ValueError("protected payload contains an isolated surrogate")
        return self


class ProtectedStructureCompatBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    original: str = Field(
        default="",
        description="Ignored opaque client token; never logged or forwarded to models.",
    )
    visible_context: str = Field(
        default="",
        max_length=PROTECTED_MAX_VISIBLE_CONTEXT_SCALARS,
    )


class ProtectedTextCompatRequestBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    visible_segments: list[str] = Field(
        min_length=1,
        max_length=PROTECTED_MAX_STRUCTURES + 1,
    )
    structures: list[ProtectedStructureCompatBody] = Field(
        default_factory=list,
        max_length=PROTECTED_MAX_STRUCTURES,
    )
    fallback_to_plain: bool = Field(default=False)

    @model_validator(mode="after")
    def validate_protected_shape(self) -> "ProtectedTextCompatRequestBody":
        if len(self.visible_segments) != len(self.structures) + 1:
            raise ValueError("one more visible segment than structures is required")
        if any(_has_isolated_surrogate(seg) for seg in self.visible_segments) or any(
            _has_isolated_surrogate(item.visible_context) for item in self.structures
        ):
            raise ValueError("protected payload contains an isolated surrogate")
        return self


class TranslationRequestBody(BaseModel):
    text: str | None = Field(
        default=None,
        description=(
            "Source text to translate. Plain text only. Required unless "
            "`protected` is provided. Clients should send at most 2,000 "
            "characters unless `allow_long_text` is true. The server applies its "
            "authoritative limit after text preparation, so a normalized superset "
            "may be accepted; callers must not depend on that permissiveness."
        ),
    )
    to: Literal["en", "zh"] | None = Field(
        default=None,
        description=(
            "Force the target language. Omit or send null to auto-detect from "
            "the source text."
        ),
    )
    context: "TranslationContextBody | None" = Field(
        default=None,
        description=(
            "translation-context-v1, opt-in. Send it only when GET "
            "/v1/capabilities lists translation-context-v1: older servers "
            "ignore it silently. A present context, even {}, applies the "
            "context rules to this request; the response shape is unchanged."
        ),
    )
    protected: ProtectedTextRequestBody | None = Field(
        default=None,
        description=(
            "protected-translation-v1, opt-in. When set, the response adds "
            "`translated_segments` and `protected_used`."
        ),
    )
    protected_text: ProtectedTextCompatRequestBody | None = Field(
        default=None,
        description=(
            "Compatibility alias for protected-translation-v1 returning "
            "`visible_segments` and `protected_used`."
        ),
    )
    allow_long_text: bool = Field(
        default=False,
        description=(
            "long-text-translation-v1, opt-in. Raises the plain-text input "
            "limit to the server's configured long-text ceiling."
        ),
    )
    fallback: Literal["error", "dictionary"] | None = Field(
        default=None,
        description=(
            "dictionary-fallback-v1, opt-in. Defaults to `error`; set to "
            "`dictionary` to receive term-locked substitution (`kind: "
            "dictionary_fallback`) when no LLM is configured."
        ),
    )
    dictionary_fallback: bool | None = Field(
        default=None,
        description="Boolean compatibility alias for `fallback='dictionary'`.",
    )
    include_prompt_references: bool = Field(
        default=False,
        description=(
            "prompt-references-v1, opt-in. When true, the response adds "
            "`prompt_references` recording the locked terms, dictionary "
            "references, and domain knowledge references actually written into "
            "upstream model prompts. Kept at top level (never inside `context`) "
            "so older servers ignore it safely."
        ),
    )

    @model_validator(mode="after")
    def validate_request_combinations(self) -> "TranslationRequestBody":
        if self.text is not None and _has_isolated_surrogate(self.text):
            raise ValueError("text contains an isolated surrogate")
        if self.protected is not None and self.protected_text is not None:
            raise ValueError("protected and protected_text are mutually exclusive")
        protected_payload = (
            self.protected if self.protected is not None else self.protected_text
        )
        if protected_payload is None and self.text is None:
            raise ValueError("text is required for plain-text translation")
        if protected_payload is not None and self.allow_long_text:
            raise ValueError("allow_long_text cannot be combined with protected translation")
        if self.fallback is not None and self.dictionary_fallback is not None:
            if (self.fallback == "dictionary") != self.dictionary_fallback:
                raise ValueError("fallback and dictionary_fallback conflict")
        use_dictionary_fallback = (
            self.fallback == "dictionary" or self.dictionary_fallback is True
        )
        if protected_payload is not None and use_dictionary_fallback:
            raise ValueError("dictionary fallback is not supported for protected translation")
        if (
            protected_payload is not None
            and protected_payload.fallback_to_plain
            and (self.text is None or not self.text.strip())
        ):
            raise ValueError("fallback_to_plain requires non-blank text")
        return self


class PromptReferenceCallBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    index: int = Field(
        ge=0,
        description="Zero-based index of this upstream model transport call within the request.",
    )
    attempt_kind: Literal["initial", "timeout_fallback", "paragraph_repair"]
    outcome: Literal["response_received", "failed"] = Field(
        description=(
            "`response_received` reports only that the transport returned content; "
            "it does not mean post-validation passed or that the text was adopted."
        )
    )
    knowledge_revision: str | None = Field(
        default=None,
        pattern=r"^[0-9a-f]{64}$",
        description=(
            "SHA-256 revision of the companion knowledge database used for "
            "domain knowledge items rendered into this call's prompt, or null "
            "when no companion KB candidates were written into the prompt."
        ),
    )


class PromptReferenceItemBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["locked_term", "dictionary_reference", "domain_knowledge"]
    source: str
    zh: str
    en: str
    category: str | None = None
    entity_id: str | None = None
    entity_type: str | None = None
    trust_tier: (
        Literal[
            "official_authoritative",
            "official_derived",
            "community_curated",
        ]
        | None
    ) = None
    retrieval_channel: (
        Literal[
            "lexical_alias",
            "short_ngram",
            "fts5_trigram",
            "dense_semantic",
            "graph_neighbor",
        ]
        | None
    ) = None
    gloss: str | None = None
    call_indexes: list[int] = Field(
        description="Sorted unique call indexes whose prompt included this item."
    )


class PromptReferencesBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    calls: list[PromptReferenceCallBody]
    items: list[PromptReferenceItemBody]
    knowledge_revisions: list[str] = Field(
        description="Distinct companion knowledge database revisions used across recorded calls."
    )
    truncated: bool = Field(
        description=(
            "True when calls, items, or glosses were trimmed (or omitted because "
            "the translation text itself exceeded the response budget) to stay "
            "within size bounds."
        )
    )


class TranslationResponseBody(BaseModel):
    kind: Literal["noop", "exact", "fuzzy", "llm", "dictionary_fallback"] = Field(
        description=(
            "Which stage answered: noop (nothing translatable), exact "
            "(official dictionary hit), fuzzy (trusted pinyin hit), llm, or "
            "dictionary_fallback (opt-in only when dictionary fallback is "
            "requested and no model is configured)."
        )
    )
    text: str = Field(description="Translated text.")
    direction: Literal["en", "zh"] = Field(description="Target language used.")
    dictionary_miss: bool = Field(
        description=(
            "True when a short query was answered by the model with no "
            "official term locked, so the answer is not authoritative."
        )
    )
    request_id: str
    translated_segments: list[str] | None = Field(
        default=None,
        description="Present only when the request opted into `protected`.",
    )
    visible_segments: list[str] | None = Field(
        default=None,
        description="Present only when the request opted into `protected_text`.",
    )
    protected_used: bool | None = Field(
        default=None,
        description="Present only when the request opted into protected translation.",
    )
    prompt_references: PromptReferencesBody | None = Field(
        default=None,
        description=(
            "Present only when the request opted into `include_prompt_references: true` "
            "(prompt-references-v1). Lists the locked terms, dictionary references, "
            "and domain knowledge references actually written into upstream model "
            "prompts; never claims whether the model used them."
        ),
    )


class TermMatchBody(BaseModel):
    zh: str
    en: str
    category: str
    score: float
    reason: str


class TermsResponseBody(BaseModel):
    query: str
    matches: list[TermMatchBody]
    request_id: str


class MetaResponseBody(BaseModel):
    service_version: str
    api_version: str
    schema_version: str | None
    source_profile: str | None
    source_commit: str | None
    source_game_version: str | None
    source_resource_version: str | None
    source_changelist: str | None
    term_count: int
    llm_configured: bool
    request_id: str


class DictionaryIdentityResponseBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    revision: str = Field(
        pattern=r"^[0-9a-f]{64}$",
        description=(
            "Deterministic 64-character lowercase hex SHA-256 digest of the "
            "served dictionary entries, matching POST /v1/reviews "
            "review-v2 dictionary.revision for the same dictionary state "
            "(review-v1 omits revision)."
        ),
    )
    schema_version: str | None
    source_commit: str | None
    source_game_version: str | None
    term_count: int = Field(ge=0)
    request_id: str


class HealthResponseBody(BaseModel):
    status: Literal["ok", "ready"]


class OfficialPairResolutionBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mention_id: str
    choice: Literal["official_pair"]
    zh: str
    en: str


class NotATermResolutionBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mention_id: str
    choice: Literal["not_a_term"]


class V2OfficialPairResolutionBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mention_id: str
    choice: Literal["official_pair"]
    candidate_id: str = Field(pattern=r"^[0-9a-f]{64}$")


class ReviewAlignmentSpanInputBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    start: int = Field(strict=True, ge=0)
    end: int = Field(strict=True, ge=0)
    text: str


class ReviewAlignmentBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source: ReviewAlignmentSpanInputBody
    target: ReviewAlignmentSpanInputBody | None


class ReviewResolutionContextBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source_revision: str = Field(pattern=r"^[0-9a-f]{64}$")
    rule_version: Literal["review-v2"]
    dictionary_revision: str = Field(pattern=r"^[0-9a-f]{64}$")
    # Required for nonempty resolutions only after the client opts into
    # matcher basis. Legacy v2 clients retain their three-key contract.
    matcher_revision: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")


class ReviewRequestBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    review_version: Literal["review-v1", "review-v2"] = "review-v1"
    source: str = Field(
        min_length=1,
        description="Submitted source text. At most 2,000 Unicode scalars.",
    )
    target: str = Field(
        min_length=1,
        description="Submitted translation. At most 2,000 Unicode scalars.",
    )
    direction: Literal["en", "zh"] = Field(
        description="Target language of the submitted translation (same meaning as translations.to)."
    )
    # One resolution per submitted finding is enough for any pair inside the
    # 2,000-scalar side limit; the ceiling bounds the body, not the protocol.
    resolutions: (
        list[
            OfficialPairResolutionBody
            | V2OfficialPairResolutionBody
            | NotATermResolutionBody
        ]
        | None
    ) = Field(default=None, max_length=128)
    alignments: list[ReviewAlignmentBody] | None = Field(default=None, max_length=64)
    resolution_context: ReviewResolutionContextBody | None = None

    @model_validator(mode="after")
    def validate_versioned_shape(self) -> "ReviewRequestBody":
        resolutions = self.resolutions or []
        if self.review_version == "review-v1":
            if {"alignments", "resolution_context"} & self.model_fields_set:
                raise ValueError("review-v1 does not accept v2 request fields")
            if any(
                isinstance(item, V2OfficialPairResolutionBody) for item in resolutions
            ):
                raise ValueError("review-v1 official_pair requires zh and en")
            return self

        for field in ("alignments", "resolution_context", "resolutions"):
            if field in self.model_fields_set and getattr(self, field) is None:
                raise ValueError(f"review-v2 {field} must not be null")
        if any(isinstance(item, OfficialPairResolutionBody) for item in resolutions):
            raise ValueError("review-v2 official_pair requires candidate_id")
        if resolutions and self.resolution_context is None:
            raise ValueError("review-v2 resolutions require resolution_context")

        previous_source_end = -1
        previous_target_end = -1
        for alignment in self.alignments or []:
            source_span = alignment.source
            if (
                source_span.start >= source_span.end
                or source_span.end > len(self.source)
                or self.source[source_span.start : source_span.end] != source_span.text
                or source_span.start < previous_source_end
            ):
                raise ValueError("invalid source alignment span")
            previous_source_end = source_span.end
            target_span = alignment.target
            if target_span is None:
                continue
            if (
                target_span.start >= target_span.end
                or target_span.end > len(self.target)
                or self.target[target_span.start : target_span.end] != target_span.text
                or target_span.start < previous_target_end
            ):
                raise ValueError("invalid target alignment span")
            previous_target_end = target_span.end
        return self


class ReviewSpanBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    start: int = Field(
        description="Half-open start offset in Unicode scalars of the submitted side."
    )
    end: int = Field(
        description="Half-open end offset in Unicode scalars of the submitted side."
    )
    text: str = Field(
        description="Exact substring covering [start, end) on the submitted side."
    )


class ReviewSourceBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source_file: str
    source_id: str


class ReviewCandidateBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    zh: str
    en: str
    category: str
    sources: list[ReviewSourceBody]
    candidate_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")


class ReviewFindingBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str
    verdict: Literal[
        "verified_constraint", "confirmed_conflict", "needs_review", "not_evaluated"
    ]
    rule_id: str
    source_span: ReviewSpanBody | None
    target_span: ReviewSpanBody | None
    candidates: list[ReviewCandidateBody]
    candidates_truncated: bool


class ReviewDictionaryBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    schema_version: str | None
    source_commit: str | None
    term_count: int
    revision: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")


class ReviewCoverageBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    evaluated: int
    not_evaluated: int
    rules: list[str]


class ReviewResponseBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_id: str
    source_revision: str
    target_revision: str
    rule_version: str
    matcher_revision: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    dictionary: ReviewDictionaryBody
    coverage: ReviewCoverageBody
    findings: list[ReviewFindingBody]
    truncated: bool


# --------------------------------------------------------------------------
# Optional capabilities and semantic review (semantic-review-v1, ADR 0018)
# --------------------------------------------------------------------------

CapabilityName = Literal[
    "ambiguous-mention-v1",
    "dictionary-fallback-v1",
    "dictionary-identity-v1",
    "hybrid-rag-v1",
    "knowledge-retrieval-v1",
    "long-text-translation-v1",
    "prompt-references-v1",
    "protected-translation-v1",
    "semantic-review-v1",
    "structure-check-v1",
    "translation-context-v1",
    "unified-snapshot-v1",
]
SemanticCategory = Literal[SEMANTIC_CATEGORIES]  # type: ignore[valid-type]
SemanticConfidence = Literal[SEMANTIC_CONFIDENCES]  # type: ignore[valid-type]
SemanticTermEffect = Literal[SEMANTIC_TERM_EFFECTS]  # type: ignore[valid-type]
_HEX64_PATTERN = r"^[0-9a-f]{64}$"
_ISSUE_HEX_PATTERN = r"^[0-9a-f]{32}$"


def _has_isolated_surrogate(text: str) -> bool:
    return any("\ud800" <= char <= "\udfff" for char in text)


class CapabilitiesResponseBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    api_version: str
    capabilities: list[CapabilityName] = Field(
        description=(
            "Optional capabilities this server can serve right now. A client "
            "turns a feature on only when it is listed. A server that predates "
            "this endpoint answers 404; treat that as an empty list."
        )
    )
    request_id: str


class SemanticContextSideBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source: str = Field(max_length=SEMANTIC_MAX_CONTEXT_SCALARS)
    target: str = Field(max_length=SEMANTIC_MAX_CONTEXT_SCALARS)


class SemanticContextBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    before: SemanticContextSideBody = Field(
        description="The previous segment, read-only: it is never reviewed."
    )


class SemanticPrecedentAnchorBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    segment_index: int = Field(strict=True, ge=0)
    source_start: int = Field(
        strict=True,
        ge=0,
        description="Half-open start in Unicode scalars of that segment's source.",
    )
    source_end: int = Field(strict=True, ge=0)

    @model_validator(mode="after")
    def validate_range(self) -> "SemanticPrecedentAnchorBody":
        if self.source_start >= self.source_end:
            raise ValueError("precedent anchor must be a non-empty range")
        return self


class SemanticPrecedentBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    surface: str = Field(min_length=1, max_length=SEMANTIC_MAX_PRECEDENT_SURFACE_SCALARS)
    choice: Literal[SEMANTIC_PRECEDENT_CHOICES]  # type: ignore[valid-type]
    rendering: str | None = Field(
        max_length=SEMANTIC_MAX_PRECEDENT_RENDERING_SCALARS,
        description="Null exactly when choice is not_a_term.",
    )
    snippet: str = Field(max_length=SEMANTIC_MAX_PRECEDENT_SNIPPET_SCALARS)
    anchor: SemanticPrecedentAnchorBody
    scope: Literal[SEMANTIC_PRECEDENT_SCOPES] = Field(  # type: ignore[valid-type]
        description="A precedent states what one occurrence meant, nothing wider."
    )

    @model_validator(mode="after")
    def validate_rendering(self) -> "SemanticPrecedentBody":
        if (self.choice == "not_a_term") != (self.rendering is None):
            raise ValueError("rendering is null exactly for not_a_term")
        if self.rendering == "":
            raise ValueError("rendering must not be empty")
        return self


class TranslationContextBody(BaseModel):
    """Read-only context and occurrence-scoped human precedents (ADR 0019)."""

    model_config = ConfigDict(extra="forbid")
    before: SemanticContextSideBody | None = Field(
        default=None,
        description=(
            "The previous segment and its translation, read-only. Omit it for "
            "the first segment of a document."
        ),
    )
    precedents: list[SemanticPrecedentBody] = Field(
        default_factory=list,
        max_length=SEMANTIC_MAX_PRECEDENTS,
        description="Human choices made elsewhere in the same manuscript.",
    )
    retrieval_mode: Literal[KNOWLEDGE_RETRIEVAL_MODES] | None = Field(  # type: ignore[valid-type]
        default=None,
        description=(
            "Optional domain knowledge retrieval mode (`auto`, `off`, `lexical`, or "
            "`hybrid`). Omitted or null defaults to `auto`, using a mounted and "
            "revision-matched companion knowledge database when available. Explicit "
            "`lexical` or `hybrid` values require the corresponding server capability."
        ),
    )

    @model_validator(mode="after")
    def reject_isolated_surrogates(self) -> "TranslationContextBody":
        texts: list[str] = []
        if self.before is not None:
            texts += [self.before.source, self.before.target]
        for item in self.precedents:
            texts += [item.surface, item.snippet, item.rendering or ""]
        if any(_has_isolated_surrogate(text) for text in texts):
            raise ValueError("text contains an isolated surrogate")
        return self


def _precedents(items: list[SemanticPrecedentBody]) -> tuple[Precedent, ...]:
    return tuple(
        Precedent(
            surface=item.surface,
            choice=item.choice,
            rendering=item.rendering,
            snippet=item.snippet,
            segment_index=item.anchor.segment_index,
            source_start=item.anchor.source_start,
            source_end=item.anchor.source_end,
        )
        for item in items
    )


def _translation_context(body: TranslationContextBody | None) -> TranslationContext | None:
    if body is None:
        return None
    before = (
        None
        if body.before is None
        else ContextBefore(source=body.before.source, target=body.before.target)
    )
    return TranslationContext(
        before=before,
        precedents=_precedents(body.precedents),
        retrieval_mode=body.retrieval_mode or "auto",
    )


# --------------------------------------------------------------------------
# Domain knowledge query (knowledge-retrieval-v1, read-only)
# --------------------------------------------------------------------------

KnowledgeTrustTier = Literal[
    "official_authoritative",
    "official_derived",
    "community_curated",
]
KnowledgeRetrievalChannel = Literal[
    "lexical_alias",
    "short_ngram",
    "fts5_trigram",
    "dense_semantic",
    "graph_neighbor",
]


class KnowledgeQueryRequestBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    query: str = Field(
        min_length=1,
        max_length=500,
        description="Plain-text query for read-only domain knowledge retrieval (1..500 characters).",
    )
    top_k: int = Field(
        default=5,
        ge=1,
        le=10,
        description="Maximum number of soft background candidates to return (1..10).",
    )
    mode: Literal["lexical", "hybrid"] = Field(
        default="lexical",
        description="Retrieval mode (`lexical`, or `hybrid` when `hybrid-rag-v1` is advertised).",
    )
    categories: list[str] | None = Field(
        default=None,
        max_length=32,
        description="Optional list of entity_type categories to restrict hits to.",
    )

    @model_validator(mode="after")
    def validate_query_payload(self) -> "KnowledgeQueryRequestBody":
        if not self.query.strip():
            raise ValueError("query must not be blank")
        if _has_isolated_surrogate(self.query):
            raise ValueError("query contains an isolated surrogate")
        if self.categories is not None:
            for item in self.categories:
                if not item.strip() or _has_isolated_surrogate(item):
                    raise ValueError("categories contains an invalid entry")
        return self


KNOWLEDGE_QUERY_MAX_RESPONSE_BYTES = 48 * 1024
_KNOWLEDGE_MAX_SPANS_PER_HIT = 16
_KNOWLEDGE_MAX_ANCHORS_PER_HIT = 8


class KnowledgeSourceProvenanceBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source_profile: str | None
    source_commit: str | None
    source_game_version: str | None
    source_resource_version: str | None
    source_changelist: str | None
    terms_db_revision: str = Field(pattern=_HEX64_PATTERN)


class KnowledgeMatchedSpanBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    start: int = Field(
        ge=0,
        description="Half-open start offset in Unicode scalars into the submitted query string.",
    )
    end: int = Field(
        ge=1,
        description="Half-open end offset in Unicode scalars into the submitted query string.",
    )


class KnowledgeMatchReasonBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    primary_channel: KnowledgeRetrievalChannel
    channels: list[KnowledgeRetrievalChannel]
    evidence_kind: Literal["surface", "gloss"]
    matched_spans: list[KnowledgeMatchedSpanBody]
    graph_boosted: bool
    anchor_entity_ids: list[str]


class KnowledgeContextBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    context_kind: str
    source_file: str
    text_key: str
    zh_text: str
    en_text: str
    truncated: bool


class KnowledgeRelationBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    relation_type: str
    direction: Literal["outgoing", "incoming"]
    related_entity_id: str
    related_zh: str
    related_en: str
    source_file: str
    evidence_key: str


class KnowledgeHitBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    entity_id: str
    source_surface: str
    zh: str
    en: str
    entity_type: str
    trust_tier: KnowledgeTrustTier
    retrieval_channel: KnowledgeRetrievalChannel
    score: float = Field(
        description=(
            "Deterministic ranking score used for ordering hits only; "
            "it does not represent a probability or confidence value."
        )
    )
    context_gloss: str
    source_file: str
    source_id: str
    match_reason: KnowledgeMatchReasonBody
    contexts: list[KnowledgeContextBody]
    relations: list[KnowledgeRelationBody]
    lock_eligible: Literal[False] = False


class KnowledgeQueryResponseBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_id: str
    knowledge_revision: str = Field(pattern=_HEX64_PATTERN)
    mode_used: Literal["lexical", "hybrid"]
    source_provenance: KnowledgeSourceProvenanceBody
    hits: list[KnowledgeHitBody]
    abstained: bool = Field(
        default=False,
        description=(
            "True when the unified retrieval admission gate abstained and "
            "returned zero hits (no candidates, below evidence threshold, or "
            "homograph common words suppressed)."
        ),
    )
    decision_reason: KnowledgeDecisionReason = Field(
        default="matched",
        description=(
            "Deterministic admission outcome explaining why hits were returned "
            "or abstained: matched, no_candidates, below_evidence_threshold, "
            "or homograph_suppressed."
        ),
    )


def _json_str_wire_bytes(value: str) -> int:
    return len(json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8")) - 2


def _cap_json_text(
    value: str,
    *,
    max_scalars: int,
    max_json_bytes: int | None = None,
) -> tuple[str, bool]:
    truncated = False
    trimmed = value
    if len(trimmed) > max_scalars:
        trimmed = trimmed[:max_scalars].rstrip()
        truncated = True
    if max_json_bytes is not None and _json_str_wire_bytes(trimmed) > max_json_bytes:
        lo, hi = 0, len(trimmed)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if _json_str_wire_bytes(trimmed[:mid]) <= max_json_bytes:
                lo = mid
            else:
                hi = mid - 1
        trimmed = trimmed[:lo].rstrip()
        truncated = True
    return trimmed, truncated


def _cap_opt_json_text(
    value: str | None,
    *,
    max_scalars: int,
    max_json_bytes: int,
) -> str | None:
    if value is None:
        return None
    trimmed, _ = _cap_json_text(
        value, max_scalars=max_scalars, max_json_bytes=max_json_bytes
    )
    return trimmed


def _knowledge_response_wire_bytes(body: KnowledgeQueryResponseBody) -> int:
    return len(
        json.dumps(
            body.model_dump(mode="json"),
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
        ).encode("utf-8")
    )


def _build_bounded_knowledge_query_response(
    request_id: str,
    result: DomainKnowledgeQueryResult,
    *,
    max_response_bytes: int = KNOWLEDGE_QUERY_MAX_RESPONSE_BYTES,
) -> KnowledgeQueryResponseBody:
    """Build a ``KnowledgeQueryResponseBody`` strictly bounded to 48 KiB UTF-8.

    When the full serialized response fits within ``max_response_bytes`` (48 KiB
    by default), all legacy hit fields are preserved verbatim and only the
    spec-mandated per-context scalar caps (160 zh / 320 en) are applied. When
    the serialized JSON exceeds the ceiling, evidence is trimmed progressively
    from the lowest-ranked hit upward: relations first, then contexts, then
    ``context_gloss``, and only as a last resort oversized dynamic fields are
    capped so the wire size never exceeds the budget. Hits are never deleted.
    """
    prov = result.source_provenance
    provenance_body = KnowledgeSourceProvenanceBody(
        source_profile=prov.source_profile,
        source_commit=prov.source_commit,
        source_game_version=prov.source_game_version,
        source_resource_version=prov.source_resource_version,
        source_changelist=prov.source_changelist,
        terms_db_revision=prov.terms_db_revision,
    )

    hit_bodies: list[KnowledgeHitBody] = []
    for item in result.hits:
        ctx_bodies: list[KnowledgeContextBody] = []
        for ctx in item.contexts[:DEFAULT_MAX_CONTEXTS_PER_HIT]:
            zh_text, zh_trunc = _cap_json_text(
                ctx.zh_text, max_scalars=DEFAULT_MAX_CONTEXT_ZH_SCALARS
            )
            en_text, en_trunc = _cap_json_text(
                ctx.en_text, max_scalars=DEFAULT_MAX_CONTEXT_EN_SCALARS
            )
            ctx_bodies.append(
                KnowledgeContextBody(
                    context_kind=ctx.context_kind,
                    source_file=ctx.source_file,
                    text_key=ctx.text_key,
                    zh_text=zh_text,
                    en_text=en_text,
                    truncated=ctx.truncated or zh_trunc or en_trunc,
                )
            )

        rel_bodies: list[KnowledgeRelationBody] = [
            KnowledgeRelationBody(
                relation_type=rel.relation_type,
                direction=rel.direction,
                related_entity_id=rel.related_entity_id,
                related_zh=rel.related_zh,
                related_en=rel.related_en,
                source_file=rel.source_file,
                evidence_key=rel.evidence_key,
            )
            for rel in item.relations[:DEFAULT_MAX_RELATIONS_PER_HIT]
        ]

        reason = item.match_reason
        hit_bodies.append(
            KnowledgeHitBody(
                entity_id=item.entity_id,
                source_surface=item.source_surface,
                zh=item.zh,
                en=item.en,
                entity_type=item.entity_type,
                trust_tier=item.trust_tier,
                retrieval_channel=item.retrieval_channel,
                score=item.score,
                context_gloss=item.context_gloss,
                source_file=item.source_file,
                source_id=item.source_id,
                match_reason=KnowledgeMatchReasonBody(
                    primary_channel=reason.primary_channel,
                    channels=list(reason.channels),
                    evidence_kind=reason.evidence_kind,
                    matched_spans=[
                        KnowledgeMatchedSpanBody(start=s, end=e)
                        for s, e in reason.matched_spans
                    ],
                    graph_boosted=reason.graph_boosted,
                    anchor_entity_ids=list(reason.anchor_entity_ids),
                ),
                contexts=ctx_bodies,
                relations=rel_bodies,
                lock_eligible=False,
            )
        )

    response = KnowledgeQueryResponseBody(
        request_id=request_id,
        knowledge_revision=result.knowledge_revision,
        mode_used=result.mode_used,
        source_provenance=provenance_body,
        hits=hit_bodies,
        abstained=result.abstained,
        decision_reason=result.decision_reason,
    )

    if _knowledge_response_wire_bytes(response) <= max_response_bytes:
        return response

    # Stage 1: Drop relations from the lowest-ranked hit upward.
    for idx in range(len(response.hits) - 1, -1, -1):
        while (
            response.hits[idx].relations
            and _knowledge_response_wire_bytes(response) > max_response_bytes
        ):
            response.hits[idx].relations.pop()
        if _knowledge_response_wire_bytes(response) <= max_response_bytes:
            return response

    # Stage 2: Drop contexts from the lowest-ranked hit upward.
    for idx in range(len(response.hits) - 1, -1, -1):
        while (
            response.hits[idx].contexts
            and _knowledge_response_wire_bytes(response) > max_response_bytes
        ):
            response.hits[idx].contexts.pop()
        if _knowledge_response_wire_bytes(response) <= max_response_bytes:
            return response

    # Stage 3: Shorten context_gloss from the lowest-ranked hit upward.
    for idx in range(len(response.hits) - 1, -1, -1):
        if _knowledge_response_wire_bytes(response) <= max_response_bytes:
            return response
        original_gloss = response.hits[idx].context_gloss
        if not original_gloss:
            continue
        response.hits[idx].context_gloss = ""
        if _knowledge_response_wire_bytes(response) > max_response_bytes:
            continue
        lo, hi = 0, len(original_gloss)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            response.hits[idx].context_gloss = original_gloss[:mid].rstrip()
            if _knowledge_response_wire_bytes(response) <= max_response_bytes:
                lo = mid
            else:
                hi = mid - 1
        response.hits[idx].context_gloss = original_gloss[:lo].rstrip()
        return response

    # Stage 4a (extreme fallback): Cap newly added dynamic fields first.
    response.source_provenance.source_profile = _cap_opt_json_text(
        response.source_provenance.source_profile, max_scalars=96, max_json_bytes=192
    )
    response.source_provenance.source_commit = _cap_opt_json_text(
        response.source_provenance.source_commit, max_scalars=96, max_json_bytes=192
    )
    response.source_provenance.source_game_version = _cap_opt_json_text(
        response.source_provenance.source_game_version, max_scalars=96, max_json_bytes=192
    )
    response.source_provenance.source_resource_version = _cap_opt_json_text(
        response.source_provenance.source_resource_version,
        max_scalars=96,
        max_json_bytes=192,
    )
    response.source_provenance.source_changelist = _cap_opt_json_text(
        response.source_provenance.source_changelist, max_scalars=96, max_json_bytes=192
    )
    for hit in response.hits:
        hit.source_file = _cap_json_text(
            hit.source_file, max_scalars=160, max_json_bytes=256
        )[0]
        hit.source_id = _cap_json_text(
            hit.source_id, max_scalars=96, max_json_bytes=128
        )[0]
        hit.match_reason.matched_spans = hit.match_reason.matched_spans[
            :_KNOWLEDGE_MAX_SPANS_PER_HIT
        ]
        hit.match_reason.anchor_entity_ids = [
            _cap_json_text(aid, max_scalars=96, max_json_bytes=128)[0]
            for aid in hit.match_reason.anchor_entity_ids[:_KNOWLEDGE_MAX_ANCHORS_PER_HIT]
        ]

    if _knowledge_response_wire_bytes(response) <= max_response_bytes:
        return response

    # Stage 4b (last-resort fallback for adversarial oversized legacy fields).
    for hit in response.hits:
        hit.entity_id = _cap_json_text(
            hit.entity_id, max_scalars=96, max_json_bytes=128
        )[0]
        hit.source_surface = _cap_json_text(
            hit.source_surface, max_scalars=120, max_json_bytes=360
        )[0]
        hit.zh = _cap_json_text(hit.zh, max_scalars=120, max_json_bytes=360)[0]
        hit.en = _cap_json_text(hit.en, max_scalars=200, max_json_bytes=360)[0]
        hit.entity_type = _cap_json_text(
            hit.entity_type, max_scalars=48, max_json_bytes=96
        )[0]

    return response


class SemanticReviewRequestBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source: str = Field(
        description="One paired source segment. At most 2,000 Unicode scalars.",
        json_schema_extra={"maxLength": SEMANTIC_MAX_SIDE_SCALARS},
    )
    target: str = Field(
        description="The translation of that segment. At most 2,000 Unicode scalars.",
        json_schema_extra={"maxLength": SEMANTIC_MAX_SIDE_SCALARS},
    )
    direction: Literal["en", "zh"] = Field(
        description="Target language of the submitted translation."
    )
    review_version: Literal["semantic-review-v1"]
    explain_language: Literal[SEMANTIC_EXPLAIN_LANGUAGES]  # type: ignore[valid-type]
    context: SemanticContextBody | None = None
    precedents: list[SemanticPrecedentBody] = Field(
        default_factory=list,
        max_length=SEMANTIC_MAX_PRECEDENTS,
        description="Human choices made elsewhere in the same manuscript.",
    )

    @model_validator(mode="after")
    def reject_isolated_surrogates(self) -> "SemanticReviewRequestBody":
        texts = [self.source, self.target]
        if self.context is not None:
            texts += [self.context.before.source, self.context.before.target]
        for item in self.precedents:
            texts += [item.surface, item.snippet, item.rendering or ""]
        if any(_has_isolated_surrogate(text) for text in texts):
            raise ValueError("text contains an isolated surrogate")
        return self


class SemanticSpanBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    start: int = Field(
        description="Half-open start in Unicode scalars of this segment's side."
    )
    end: int = Field(description="Half-open end in Unicode scalars.")
    text: str = Field(
        description=(
            "The complete text of [start, end). Never shortened; it equals the "
            "submitted side sliced at [start, end)."
        )
    )


class SemanticSuggestionBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    target_span: SemanticSpanBody = Field(
        description="At most 200 scalars. Replaced as a whole by replacement."
    )
    replacement: str = Field(max_length=SEMANTIC_MAX_REPLACEMENT_SCALARS)
    term_effect: SemanticTermEffect


class SemanticAlternativeBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    replacement: str = Field(max_length=SEMANTIC_MAX_REPLACEMENT_SCALARS)
    term_effect: SemanticTermEffect


class SemanticIssueBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(pattern=_ISSUE_HEX_PATTERN)
    fingerprint: str = Field(pattern=_ISSUE_HEX_PATTERN)
    category: SemanticCategory
    origin: Literal["model"]
    confidence: SemanticConfidence
    source_span: SemanticSpanBody | None
    target_span: SemanticSpanBody | None
    source_excerpt: str | None = Field(
        max_length=SEMANTIC_MAX_EXCERPT_SCALARS,
        description="Display only. Locate, highlight and replace with the span.",
    )
    target_excerpt: str | None = Field(max_length=SEMANTIC_MAX_EXCERPT_SCALARS)
    rationale: str = Field(max_length=SEMANTIC_MAX_RATIONALE_SCALARS)
    suggestion: SemanticSuggestionBody | None
    suggestion_withheld: Literal["span_too_long", "replacement_too_long"] | None
    alternatives: list[SemanticAlternativeBody] = Field(
        max_length=SEMANTIC_MAX_ALTERNATIVES
    )


class SemanticTermBasisBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    dictionary_revision: str = Field(pattern=_HEX64_PATTERN)
    matcher_revision: str = Field(pattern=_HEX64_PATTERN)


class SemanticReviewResponseBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_id: str
    review_version: Literal["semantic-review-v1"]
    source_revision: str = Field(pattern=_HEX64_PATTERN)
    target_revision: str = Field(pattern=_HEX64_PATTERN)
    term_basis: SemanticTermBasisBody
    status: Literal["complete", "not_reviewed"]
    status_reason: Literal["invalid_model_output"] | None
    dropped_unanchored: int = Field(ge=0)
    checked: list[SemanticCategory]
    issues: list[SemanticIssueBody] = Field(max_length=SEMANTIC_MAX_ISSUES)
    truncated: bool
    truncated_reason: Literal["issue_limit", "byte_limit"] | None
    omitted_issues: int = Field(ge=0)


# --------------------------------------------------------------------------
# Structure checks (structure-check-v1, ADR 0022)
# --------------------------------------------------------------------------

StructureCheckName = Literal[STRUCTURE_CHECKS]  # type: ignore[valid-type]
StructureRuleId = Literal[STRUCTURE_RULES]  # type: ignore[valid-type]


class StructureCheckSegmentBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    segment_id: str | None = Field(
        default=None,
        pattern=r"^[A-Za-z0-9._:-]{1,128}$",
        description="Optional client label, echoed back. Unique within a request.",
    )
    source: str = Field(
        description="Source text of one paired segment. At most 2,000 Unicode scalars.",
        json_schema_extra={"maxLength": STRUCTURE_CHECK_MAX_SIDE_SCALARS},
    )
    target: str = Field(
        description=(
            "The translation of that segment. At most 2,000 Unicode scalars. A"
            " blank target for a non-blank source is reported as empty_target."
        ),
        json_schema_extra={"maxLength": STRUCTURE_CHECK_MAX_SIDE_SCALARS},
    )


class StructureCheckRequestBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    check_version: Literal["structure-check-v1"]
    segments: list[StructureCheckSegmentBody] = Field(
        min_length=1,
        max_length=STRUCTURE_CHECK_MAX_SEGMENTS,
        description=(
            "1 to 64 paired segments, at most 20,000 Unicode scalars across all"
            " sources and targets together."
        ),
    )

    @model_validator(mode="after")
    def validate_segments(self) -> "StructureCheckRequestBody":
        labels = [item.segment_id for item in self.segments if item.segment_id is not None]
        if len(set(labels)) != len(labels):
            raise ValueError("segment_id is repeated")
        if any(
            _has_isolated_surrogate(item.source) or _has_isolated_surrogate(item.target)
            for item in self.segments
        ):
            raise ValueError("text contains an isolated surrogate")
        return self


class StructureSpanBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    start: int = Field(
        description=(
            "Half-open start in Unicode scalars of the side as submitted, before"
            " any normalization."
        )
    )
    end: int = Field(description="Half-open end in Unicode scalars.")
    text: str = Field(description="The submitted side sliced at [start, end).")


class StructureFindingBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    rule_id: StructureRuleId
    source_span: StructureSpanBody | None = Field(
        description="Set for number_missing and placeholder_missing."
    )
    target_span: StructureSpanBody | None = Field(
        description="Set for number_unexpected, placeholder_unexpected and tag_unbalanced."
    )


class StructureLayoutBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source_paragraphs: int = Field(ge=0)
    target_paragraphs: int = Field(ge=0)
    source_lines: int = Field(ge=0, description="Non-blank lines.")
    target_lines: int = Field(ge=0)


class StructureSegmentResultBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    index: int = Field(ge=0, description="Position of the segment in the request.")
    segment_id: str | None
    findings: list[StructureFindingBody] = Field(max_length=STRUCTURE_CHECK_MAX_FINDINGS)
    omitted_findings: int = Field(
        ge=0, description="Findings past the per-segment limit of 16, not returned."
    )
    layout: StructureLayoutBody


class StructureCheckResponseBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_id: str
    check_version: Literal["structure-check-v1"]
    checks: list[StructureCheckName]
    segments: list[StructureSegmentResultBody]


def _structure_span(span: StructureSpan | None) -> StructureSpanBody | None:
    if span is None:
        return None
    return StructureSpanBody(start=span.start, end=span.end, text=span.text)


TranslationRequestBody.model_rebuild()


# The wire vocabulary, spelled out so a generated client can model every
# branch exhaustively and so the contract gate notices a code being added or
# removed. It must stay equal to the application layer's set.
ErrorCode = Literal[
    "unauthorized",
    "forbidden",
    "rate_limited",
    "payload_too_large",
    "invalid_request",
    "input_too_long",
    "llm_unavailable",
    "llm_budget_exhausted",
    "internal",
]


class ErrorDetailBody(BaseModel):
    code: ErrorCode = Field(description="Enumerated, stable failure classification.")
    message: str = Field(description="Short operator-facing text.")


class ErrorResponseBody(BaseModel):
    error: ErrorDetailBody
    request_id: str


KnowledgeErrorCode = Literal[
    "unauthorized",
    "forbidden",
    "rate_limited",
    "payload_too_large",
    "invalid_request",
    "input_too_long",
    "llm_unavailable",
    "llm_budget_exhausted",
    "knowledge_unavailable",
    "internal",
]


class KnowledgeErrorDetailBody(BaseModel):
    code: KnowledgeErrorCode = Field(
        description="Enumerated failure classification for /v1/knowledge/query."
    )
    message: str = Field(description="Short operator-facing text.")


class KnowledgeErrorResponseBody(BaseModel):
    error: KnowledgeErrorDetailBody
    request_id: str


ERROR_RESPONSES: dict[int | str, dict[str, Any]] = {
    400: {"model": ErrorResponseBody, "description": "Invalid request"},
    401: {"model": ErrorResponseBody, "description": "Missing or invalid credential"},
    403: {"model": ErrorResponseBody, "description": "Scope not granted"},
    413: {"model": ErrorResponseBody, "description": "Body too large"},
    422: {"model": ErrorResponseBody, "description": "Input rejected"},
    429: {"model": ErrorResponseBody, "description": "Rate limited"},
    500: {"model": ErrorResponseBody, "description": "Internal error"},
    503: {
        "model": ErrorResponseBody,
        "description": (
            "A dependency this request needs is temporarily unavailable: the"
            " translation model, the credential store, or the post-admission"
            " device re-check. Classified as `llm_unavailable` or `internal`;"
            " the 503 status is what distinguishes it from a genuine 500."
            " Retryable."
        ),
    },
    504: {
        "model": ErrorResponseBody,
        "description": (
            "Request exceeded the server time budget. Classified as `internal`:"
            " the enumerated code set is closed, so the HTTP status is what"
            " distinguishes a timeout from a genuine 500."
        ),
    },
}

KNOWLEDGE_ERROR_RESPONSES: dict[int | str, dict[str, Any]] = {
    **ERROR_RESPONSES,
    503: {
        "model": KnowledgeErrorResponseBody,
        "description": (
            "The companion knowledge base is unavailable (`knowledge_unavailable`) "
            "or a credential-store dependency is temporarily unavailable (`internal`). "
            "Retryable."
        ),
    },
}

# The bearer scheme is declared so a generated client can configure the
# credential. auto_error is off because this API answers with its own envelope
# instead of the framework's default body.
BEARER_SCHEME = HTTPBearer(auto_error=False, description="Device token.")


# --------------------------------------------------------------------------
# Middleware
# --------------------------------------------------------------------------


def _new_request_id() -> str:
    return uuid.uuid4().hex


def _log_field(value: object, limit: int) -> str:
    """Render a caller-influenced value as one inert, unsplittable token."""
    text = str(value)
    clipped = text[:limit]
    if clipped == text and _PLAIN_LOG_FIELD.fullmatch(text):
        return text
    # The two replacements are not cosmetic: see the forged-fields hazard above.
    rendered = repr(clipped).replace(" ", "\\x20").replace("=", "\\x3d")
    # Marked when EITHER bound bit. Escaping alone does not say "shortened" —
    # a value can be escaped for having a control character in it and still be
    # complete — so without this a clipped target reads as the whole of what
    # arrived, which is the one thing the bound exists to prevent.
    if clipped != text or len(rendered) > RENDERED_LOG_LIMIT:
        rendered = rendered[:RENDERED_LOG_LIMIT] + TRUNCATION_MARK
    return rendered


def _could_carry_a_credential(path: str) -> bool:
    """Whether the part of a target that could be LOGGED could be a token.

    Decoded to a fixed point first. The server percent-decodes once, so a
    caller (or a proxy tidying a URL) that encodes the scheme twice hands us
    `%77td1.` — which a literal search does not see, while one more decode
    recovers a working credential from the recorded line. Matching the family
    rather than one spelling of it is the whole point.

    Called with the prefix that could be WRITTEN, never the whole target: see
    _route_label for why that is both sufficient and necessary.
    """
    seen = path
    while True:
        if _CREDENTIAL_MARKER in seen.lower():
            return True
        decoded = unquote(seen)
        if decoded == seen:
            return False
        seen = decoded


def _route_label(request: Request) -> str:
    """Three cases, in this order.

    1. the request matched a route → its TEMPLATE. Repository text: it cannot
       carry anything, and it gives one record shape per endpoint instead of
       one per spelling a caller invents. An unsupported METHOD on a known
       route is one of these — ``APIRoute.matches`` records a partial match
       before the method is refused, so a 405 is named by its template.
    2. it matched nothing and could be a credential → a fixed label, below.
    3. anything else → the decoded target, which is the one identifying thing
       left, rendered so that it cannot carry an escape sequence, forge a
       field, or run past the line. A target that needs none of that is
       recorded as it stands; the guarantee is about the FORM reaching the
       record, not about hiding what a caller wrote in its own request.

    The framework's automatic trailing-slash redirect is case 3, not case 1: it
    is produced without a route ever being matched. So is ``/openapi.json``,
    which is registered as a plain route with no ``matches`` override — its
    fallback rendering is byte-identical to its template, so the record reads
    the same either way.
    """
    template = getattr(request.scope.get("route"), "path", None)
    if isinstance(template, str) and template:
        return template
    path = str(request.scope.get("path", ""))
    # The credential check reads only the prefix that can reach the record, and
    # that is exactly right in both directions. SUFFICIENT: what a reader can
    # recover from the rendered value is this prefix and nothing else, so a
    # credential outside it is already unrecoverable from the log. NECESSARY:
    # decoding the whole target is quadratic — one nested layer is removed per
    # pass while every pass rescans the rest — and this runs on the event loop
    # for an unauthenticated request, so a padded target would be a way to stall
    # the process rather than merely to be logged oddly.
    if _could_carry_a_credential(path[:RAW_TARGET_LOG_LIMIT]):
        return CREDENTIAL_SHAPED_TARGET
    return _log_field(path, RAW_TARGET_LOG_LIMIT)


def _method_label(request: Request) -> str:
    """The request method when it is one, else that it was not one of them."""
    method = str(request.method)
    return method if method in KNOWN_METHODS else OTHER_METHOD


def _log_principal(request: Request) -> str:
    """The redacted device principal, or ``-`` when none was authenticated.

    Always the redaction helper's output. A raw device id is a stable
    identifier for a person's machine and belongs in the credential store, not
    in an operations log.

    This is a rule about what the SERVICE writes down of what it knows. It is
    not, and cannot be, a rule about byte sequences: a caller may put anything
    in its own request target, including sixteen hexadecimal characters, and a
    record of that discloses nothing the caller did not already have. Trying to
    recognise identifier-shaped substrings in caller data would trade real
    diagnostic value for an enumeration that never closes.
    """
    device = getattr(request.state, "device", None)
    if device is None:
        return NO_PRINCIPAL
    return redact_id(device.device_id)


def _log_request_completed(
    request: Request, request_id: str, status_code: int, elapsed_seconds: float
) -> None:
    """The one record per request an operator correlates a client report with.

    Fields, in order: the server-minted correlation id, the method, the route,
    the status, how long it took, and which device asked. That is deliberately
    everything and nothing more — no request text, no credential, no header a
    caller controls.

    ``duration_ms`` is measured to the point the response is ready, not to the
    last byte the client receives: the middleware that times it hands the
    response on to be sent. Every response this service produces is a small
    complete JSON document, so the difference is transmission time, and what
    the number is useful for — which stage of the pipeline the request spent
    its time in — is on this side of it either way.

    A request that reached the model gains one trailing group of fields —
    ``slot_wait_ms``, ``llm_post_ms``, ``llm_calls``, ``direction`` — which
    splits that duration into the three waits that have different owners: this
    process' concurrency slot, the provider's response, and everything else.
    The group is all-or-nothing and is absent from every record for a request
    that never got that far, so the shape of an ordinary record is unchanged.
    Every value in it is a number this process measured or a token from a fixed
    vocabulary (see :mod:`wuwaterm.request_trace`), so it adds no exposure: a
    caller cannot put anything into it.
    """
    LOGGER.info(
        "request complete request_id=%s method=%s route=%s status=%s "
        "duration_ms=%.1f device=%s%s",
        request_id,
        _method_label(request),
        _route_label(request),
        status_code,
        elapsed_seconds * 1000.0,
        _log_principal(request),
        completion_fields(current_trace()),
    )


class _ResponseExchange:
    """Relay messages downstream while recording what was actually sent.

    A layer that wants to answer on the caller's behalf needs to know whether
    the exchange below it has already started speaking. Sending a SECOND
    ``http.response.start`` corrupts the exchange for an ASGI server, so a layer
    that discovers after the fact that it must answer for a request it no longer
    owns can only do that while nothing was sent yet — and it has to KNOW which
    case it is in rather than assume.

    ``started`` is set BEFORE the outer ``send`` is awaited, not after it
    returns, and that ordering is the whole point of this class. An ASGI ``send``
    is the point where the status line is committed to the socket; the await
    around it can suspend afterwards (a drain, a TLS write, backpressure), and a
    deadline firing in that window must not conclude that nothing was sent. Read
    the other way round, this class reported ``[200, 504]`` to the server for a
    response that had in fact already started — measured, not theorised.
    """

    def __init__(self, send: Send) -> None:
        self._send = send
        self.started = False
        self.completed = False
        self.status_code: int | None = None

    async def send(self, message: Message) -> None:
        if message["type"] == "http.response.start":
            # Committed to the wire by the call below, whatever that call then
            # does: from here on a second status line must never be written.
            self.started = True
            self.status_code = int(message["status"])
        elif message["type"] == "http.response.body" and not message.get(
            "more_body", False
        ):
            self.completed = True
        await self._send(message)

    async def close_body(self) -> None:
        """Finish a response whose body was abandoned at its deadline.

        A no-op when the body already completed, so this is safe to call on
        every timeout. ``suppress(Exception)`` at the call site is deliberate:
        a server that has already dropped the connection raises here, and that
        is not a second fault worth reporting — the timeout already was one.
        """
        if self.completed:
            return
        await self._send({"type": "http.response.body", "body": b"", "more_body": False})


class RequestIdMiddleware:
    """Mint the correlation id, and record how the request ended.

    A caller-supplied ``X-Request-Id`` used to be accepted when it matched a
    charset that ALSO matches the token shape ``wtd1.<id>.<secret>``, and it was
    then echoed into the auth-reject log line and into the HTTP error envelope.
    A request could therefore route its own credential straight into the logs
    and into a response body. The correlation id is now always generated
    server-side and the inbound header is ignored entirely, so nothing a caller
    sends can be logged or echoed. The generated id is still returned in the
    response header for correlation.

    The completion record lives HERE rather than in a middleware of its own for
    two reasons. This is the outermost layer, so a request refused by the body
    cap or the time budget — before anything is routed — is recorded exactly
    like one that reached a handler; and the id being recorded is the same
    object this layer minted, so a client's report and the server's record
    cannot drift apart through a second lookup.

    The record is emitted from ``finally`` because the application's own
    ``Exception`` handler runs OUTSIDE every user middleware: an unhandled
    failure passes straight through this layer, and the request most worth
    having a record of would otherwise be the one that produces none.

    This layer also BEGINS the request trace, which is the one place that can:
    it is the outermost layer, so everything below it — including a request
    refused before it was routed — is inside the trace it starts. Below it,
    stage marks mutate that object (see :mod:`wuwaterm.request_trace` for why a
    mutation rather than a rebinding), and the ``finally`` resets the variable
    so nothing survives into a context this request owned.

    Plain ASGI rather than ``BaseHTTPMiddleware``. The latter runs the rest of
    the stack in a child task and hands the response back through a stream, so
    a deadline above it can end the exchange while that task keeps running —
    which is exactly the leak this stack was rebuilt to close. A plain wrapper
    also means the header is written where the status line is, instead of a
    second ``http.response.start`` being synthesised.
    """

    def __init__(self, app: ASGIApp, metrics: RuntimeMetrics | None = None) -> None:
        self.app = app
        self.metrics = metrics

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        request = Request(scope, receive)
        request_id = _new_request_id()
        request.state.request_id = request_id
        cache_headers = _status_response_headers(request)
        trace = start_trace()
        started = time.perf_counter()
        # What the caller gets when the exception escapes to the handler
        # outside this middleware; overwritten as soon as a response exists.
        status_code = 500

        async def sending(message: Message) -> None:
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = int(message["status"])
                headers = MutableHeaders(raw=list(message.get("headers") or []))
                headers[REQUEST_ID_HEADER] = request_id
                for name, value in cache_headers.items():
                    headers[name] = value
                message = {**message, "headers": headers.raw}
            await send(message)

        try:
            await self.app(scope, receive, sending)
            set_stage(STAGE_DONE)
        except (ClientDisconnect, asyncio.CancelledError):
            # The caller went away, or the work was cancelled out from under
            # this task at shutdown. Either way nothing was sent, so the seeded
            # 500 would be a lie that costs an operator a hunt for a fault that
            # never happened. Measured rather than assumed: a socket hang-up
            # during the body read surfaces here as ClientDisconnect, not as
            # cancellation. Re-raised untouched — this changes what the record
            # says, not what the request does.
            status_code = CLIENT_GONE_STATUS
            raise
        finally:
            elapsed_seconds = time.perf_counter() - started
            try:
                _log_request_completed(
                    request, request_id, status_code, elapsed_seconds
                )
                log_strategy_summary(request_id, trace)
                if self.metrics is not None:
                    self.metrics.record_request(
                        status_code=status_code,
                        elapsed_ms=elapsed_seconds * 1000.0,
                        trace=trace,
                        timed_out=(status_code == 504 or trace.timed_out),
                    )
            except Exception:
                # An exception raised from a `finally` REPLACES the one
                # propagating through it, so a fault while describing a request
                # would become the fault reported for it — the traceback the
                # operator needs, swapped for the one about writing it down.
                # The record is additive by construction: it can be missing, it
                # can never be the thing that goes wrong.
                #
                # Reported WITH the id and the cause: without the id this line
                # says only that some request went unrecorded, and the cause is
                # what makes it actionable. Neither can leak — every value in
                # the record is sanitised by _log_field/_log_principal BEFORE
                # LOGGER.info is reached, so nothing a caller supplied is in
                # flight by the time an exception can carry it.
                #
                # And suppressed, because the fallback goes through the SAME
                # handler chain that just failed. `logging.Handler.handle` does
                # not wrap `filter` or `emit`; it is the stdlib handler
                # implementations that catch their own errors. A handler this
                # service did not install — configure_logging deliberately does
                # not force one — can therefore raise from both calls, and the
                # second one would escape the finally and become the request's
                # outcome. Suppressing Exception and not BaseException keeps
                # cancellation propagating.
                with contextlib.suppress(Exception):
                    LOGGER.warning(
                        "request record could not be written request_id=%s",
                        request_id,
                        exc_info=True,
                    )
            finally:
                # The trace belongs to THIS request. Dropping the reference
                # here keeps every mark below a no-op for anything that runs
                # afterwards in the same context, which is what makes the
                # bot/CLI/embedding paths pay nothing for this module.
                reset_trace()


def _error_response(exc: ApiError, request: Request) -> JSONResponse:
    """Render the stable envelope for an answer a layer writes itself.

    A layer that synthesises a response cannot raise: the application's
    exception handlers sit INSIDE the routing app, which either never ran or has
    already unwound. It therefore builds the same document the handlers build
    and sends it itself.
    """
    return JSONResponse(
        status_code=exc.status_code,
        content=error_body(exc.code, exc.message, _request_id(request)),
    )


async def _send_error(send: Send, exc: ApiError, request: Request) -> None:
    """Send the stable envelope as the whole response, from a layer.

    ``_error_response`` builds it; this delivers it. Kept separate because the
    response object is also what a test asserts on, and because sending two
    things at one call site invites sending two on a path that must send one.
    """
    await _error_response(exc, request)(request.scope, request.receive, send)


class BodyLimitMiddleware:
    """Bound both the size and the arrival time of a request body.

    Size alone is not enough: a caller can stay under the cap and still hold a
    request open by trickling bytes. The read therefore carries its own
    deadline, because the body arrives before the handler deadline can apply to
    it. That deadline is this layer's own: it bounds the READ, and it is lifted
    as soon as the body is complete, so a handler that takes its time is not
    charged to it.

    Plain ASGI so that it can answer for the read without ending the exchange
    it has not started: a rejection here is written straight to the caller's
    ``send`` and the app below is never called at all, which is both cheaper
    and the only correct thing to do once the body has been refused.
    """

    def __init__(self, app: ASGIApp, max_body_bytes: int, read_timeout_seconds: float):
        self.app = app
        self.max_body_bytes = max_body_bytes
        self.read_timeout_seconds = read_timeout_seconds

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        request = Request(scope, receive)
        declared = request.headers.get("content-length")
        if declared is not None:
            try:
                declared_length = int(declared)
            except ValueError:
                await _send_error(
                    send,
                    ApiError(ERROR_INVALID_REQUEST, "content-length is not a number"),
                    request,
                )
                return
            if declared_length < 0:
                await _send_error(
                    send,
                    ApiError(ERROR_INVALID_REQUEST, "content-length is negative"),
                    request,
                )
                return
            if declared_length > self.max_body_bytes:
                await _send_error(send, ApiError(ERROR_PAYLOAD_TOO_LARGE), request)
                return
        # A caller can omit content-length or use chunked encoding, so the
        # header is a hint, not the enforcement point. Read incrementally and
        # abort at the cap, so an unauthenticated caller can never make this
        # process hold more than max_body_bytes of request payload.
        received = bytearray()
        try:
            with anyio.fail_after(self.read_timeout_seconds):
                async for chunk in request.stream():
                    received.extend(chunk)
                    if len(received) > self.max_body_bytes:
                        await _send_error(
                            send, ApiError(ERROR_PAYLOAD_TOO_LARGE), request
                        )
                        return
        except TimeoutError:
            LOGGER.warning(
                "request body read timed out route=%s request_id=%s",
                _route_label(request),
                _request_id(request),
            )
            await _send_error(
                send,
                ApiError(
                    ERROR_INTERNAL,
                    "request body did not arrive within the server time budget",
                    status_code=504,
                ),
                request,
            )
            return

        # Hand the bytes we consumed back to the app below, so the route still
        # sees its own body.
        await self.app(scope, _replay(receive, bytes(received)), send)


def _replay(receive: Receive, body: bytes) -> Receive:
    """A ``receive`` that serves a body this layer already read, once.

    The bytes have arrived and been bounded; letting the app below go back to
    the wire would read the same stream a second time and would also defeat the
    point of the deadline above it — the trickle this layer refused was refused
    on THIS read. After the body there is nothing left to serve, so further
    reads go to the real channel and a disconnect is still observed normally.
    """
    served = False

    async def replay() -> Message:
        nonlocal served
        if not served:
            served = True
            return {"type": "http.request", "body": body, "more_body": False}
        return await receive()

    return replay


_ACTIVE_REQUEST_TIMEOUT_SCOPE: ContextVar[anyio.CancelScope | None] = ContextVar(
    "_ACTIVE_REQUEST_TIMEOUT_SCOPE", default=None
)


async def _abort_if_request_deadline_expired(outcome: object) -> None:
    """Route an already-expired request deadline back to ``TimeoutMiddleware``.

    ``OperationExecutionBudget`` and ``llm_transport`` check
    ``request_trace.deadline_expired()`` synchronously before starting a
    paid model call. If that check refuses a call in the brief window after
    the deadline elapsed but before ``anyio``'s timer callback runs,
    returning HTTP 503 ``llm_unavailable`` would misclassify a server-side
    504 timeout. Cancelling the active request's ``CancelScope`` and hitting
    a checkpoint hands control back to ``TimeoutMiddleware`` cleanly without
    being intercepted by FastAPI's ``Exception`` handlers.
    """
    if not deadline_expired():
        return
    try:
        diagnostic = getattr(outcome, "llm_failure", None)
    except Exception:
        return
    if type(diagnostic) is not LLMFailureDiagnostic or diagnostic.reason != "timeout":
        return
    cancel_scope = _ACTIVE_REQUEST_TIMEOUT_SCOPE.get()
    if cancel_scope is None:
        return
    cancel_scope.cancel()
    await anyio.lowlevel.checkpoint()


class TimeoutMiddleware:
    """Bound the wall-clock cost of a single request, and cancel what it owns.

    This layer is the reason the stack is plain ASGI. ``BaseHTTPMiddleware``
    runs the rest of the stack in a CHILD task and streams the response back, so
    an outer deadline ended the exchange while the child kept running: the 504
    was returned in milliseconds, and the handler went on waiting for a model
    slot and then spending a paid model call nobody would ever receive. Measured
    on the previous implementation, a request whose budget had expired still
    finished its whole handler, and ``asyncio.wait_for`` returned only once it
    had.

    Here the deadline is a cancel scope around ``await self.app(...)`` in the
    SAME task, which is what makes cancellation actually arrive: the semaphore
    waiter, the in-flight HTTPX POST and the pipeline above it are all in that
    task and below it. The exchange is ended only after that call has unwound,
    so the slot is released and the response socket is closed BEFORE the 504 is
    written — a client that retries once it has the 504 cannot find the previous
    attempt still holding the concurrency slot, and no retry or fallback below
    this layer can start a paid POST afterwards.

    Two outcomes, and the second is the one worth stating:

    * the status line has not gone out — answer 504 on the caller's behalf, as
      before;
    * the status line HAS gone out — the exchange cannot be repaired by writing
      a second status line, so it is left untouched and the record carries the
      timeout instead. This needs an outstanding body (a streamed response),
      which no route in this service produces today; the check exists so that a
      future one cannot corrupt the protocol.
    """

    def __init__(self, app: ASGIApp, timeout_seconds: float):
        self.app = app
        self.timeout_seconds = timeout_seconds

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        request = Request(scope, receive)
        # The guard the transport reads: from here on, no model POST for THIS
        # request may start once the budget is spent, whatever happens to the
        # cancellation chain in between.
        set_deadline(self.timeout_seconds)
        exchange = _ResponseExchange(send)
        with anyio.CancelScope(
            deadline=anyio.current_time() + self.timeout_seconds
        ) as cancel_scope:
            token = _ACTIVE_REQUEST_TIMEOUT_SCOPE.set(cancel_scope)
            try:
                await self.app(scope, receive, exchange.send)
            finally:
                _ACTIVE_REQUEST_TIMEOUT_SCOPE.reset(token)
        if not cancel_scope.cancelled_caught:
            return
        mark_timed_out()

        # The total was already on the record; what it could not say is
        # WHERE the time went, which is what the request trace keeps. The
        # cancelled handler leaves its last stage mark behind, so this line
        # names the stage the request died in and how much of its budget each
        # owner had taken: a slot it was still queued for (``llm_slot_wait``),
        # a POST the provider had not answered (``llm_post``, with the
        # in-flight part of that POST included), or this process' own work.
        # That is the whole point of the record — a timeout is not actionable
        # until it says which of the three it was.
        #
        # ``sent_status`` is what the caller was actually given. It is ``-`` on
        # the ordinary path, where the 504 below is the whole answer; a number
        # means the status line went out first and the body died after it, in
        # which case the 504 cannot be delivered and the body is closed empty
        # instead of left dangling. Either way the record is the only place the
        # timeout is reported.
        LOGGER.warning(
            "request timed out route=%s request_id=%s sent_status=%s%s",
            _route_label(request),
            _request_id(request),
            exchange.status_code if exchange.started else UNKNOWN_VALUE,
            timing_fields(current_trace(), include_elapsed=True, include_stage=True),
        )
        if exchange.started:
            # The status line is already on the wire, so the 504 cannot be sent:
            # a second ``http.response.start`` corrupts the exchange for a
            # server. What remains is to not leave the caller waiting for a body
            # that will never come.
            with contextlib.suppress(Exception):
                await exchange.close_body()
            return
        await _send_error(
            exchange.send,
            ApiError(
                ERROR_INTERNAL,
                "request exceeded the server time budget",
                status_code=504,
            ),
            request,
        )


# --------------------------------------------------------------------------
# Dependencies
# --------------------------------------------------------------------------


def _request_id(request: Request) -> str:
    return getattr(request.state, "request_id", "unset")


def _log_llm_failure_diagnostic(request: Request, outcome: object) -> None:
    """Add safe failure detail without allowing logging to replace the outcome."""
    try:
        diagnostic = getattr(outcome, "llm_failure", None)
        if diagnostic is None:
            return
        # Do not interpolate arbitrary outcome metadata or its repr. The core
        # record validates fixed categories and bounded counts on construction.
        if type(diagnostic) is not LLMFailureDiagnostic:
            diagnostic = LLMFailureDiagnostic(reason="unknown")
        LOGGER.warning(
            "llm translation diagnostic request_id=%s reason=%s detail=%s "
            "expected_count=%s actual_count=%s",
            _request_id(request),
            diagnostic.reason,
            diagnostic.detail,
            diagnostic.expected_count if diagnostic.expected_count is not None else "-",
            diagnostic.actual_count if diagnostic.actual_count is not None else "-",
        )
    except Exception:
        # A failing logging sink must not turn an existing 503 into a 500, or
        # emit exception text that could contain a sink's sensitive context.
        pass


class CredentialPoolClosed(RuntimeError):
    """The credential-store worker pool has been shut down (app teardown).

    Grouped with ``sqlite3.Error``/``OSError`` at every call site: from the
    request path's point of view it is one more way for the credential store to
    be momentarily unusable, which is 503 — never 401, and never a bare 500.
    """


def _new_credential_pool(max_workers: int) -> concurrent.futures.ThreadPoolExecutor:
    """A pool whose WIDTH is the bound on concurrent credential-store work."""
    return concurrent.futures.ThreadPoolExecutor(
        max_workers=max_workers, thread_name_prefix="wuwaterm-credential"
    )


async def _in_credential_pool(app: FastAPI, func, *args):
    """Run a credential-store call on this app's OWN bounded thread pool.

    Every blocking call in this process used to go to asyncio's process-wide
    DEFAULT executor, which is also where the UNAUTHENTICATED ``/readyz`` probe
    and the dictionary stage run. Two unauthenticated probes were enough to
    occupy it, and credential verifications then sat in its queue holding
    admission slots — so unauthenticated traffic made the owner's own valid
    token answer 429. Isolating the credential store fixes that at the root:
    nothing an unauthenticated caller can schedule shares these workers.

    The pool ALSO carries the bound. The admission semaphore alone could not:
    when an awaiting task is cancelled its slot is released immediately (it has
    to be, or a verification cancelled while still queued would strand the slot
    forever), while the worker it started keeps running — so under a flood of
    cancellations the number of scrypt derivations actually running at once
    drifted well above the configured maximum. ``max_workers`` is not
    releasable by anything the caller does, so the real bound now holds under
    cancellation. The semaphore keeps its other job: non-queuing ADMISSION, so
    a saturated verifier sheds with 429 before scheduling any scrypt at all.
    """
    loop = asyncio.get_running_loop()
    try:
        pending = loop.run_in_executor(app.state.auth_pool, func, *args)
    except RuntimeError as exc:
        # The pool has been shut down: this request arrived during or after
        # teardown. To every caller here that is the credential store being
        # momentarily unusable — the same class as a locked database — so it
        # is re-raised as something their existing handling already covers,
        # rather than escaping as an unhandled 500. Submission is SYNCHRONOUS,
        # so this catches only the submit; a RuntimeError raised inside `func`
        # surfaces at the await below and is deliberately left alone.
        raise CredentialPoolClosed(str(exc)) from None
    return await pending


async def _require_active_device(
    request: Request, device: Device, *, serve_on_store_error: bool = False
) -> None:
    """Refuse if the device was revoked while this request was in flight.

    Verification takes a snapshot of the device; a revocation that commits
    after it but before an expensive call or before the response would
    otherwise be served on a credential that is no longer valid. This is a
    cheap read run at the TOCTOU seams: before the model call and before
    returning. It NARROWS the window best-effort; it does not close it — a
    revocation that commits after this read is still served.

    ``serve_on_store_error`` controls what a TRANSIENT store failure (database
    locked, disk I/O) means at each seam. Before the model call it is False:
    fail closed with 503, since nothing has been spent yet. After the model
    call it is True: the LLM budget slot and the round trip are already spent,
    so a store read hiccup must not discard a completed translation and invite
    a second paid retry — log it and serve. Either way a DEFINITIVE ``False``
    (a real revocation) still rejects with 401.
    """
    try:
        active = await _in_credential_pool(
            request.app,
            request.app.state.device_store.is_active,
            device.device_id,
        )
    except (sqlite3.Error, OSError, CredentialPoolClosed):
        # A transient store failure on the POST-auth re-check (database is
        # locked, a disk I/O error) is infrastructure, not a credential
        # rejection: answering 401 here would tell a valid device to re-pair.
        LOGGER.warning(
            "device re-check store error route=%s request_id=%s serve=%s",
            _route_label(request),
            _request_id(request),
            serve_on_store_error,
        )
        if serve_on_store_error:
            return
        raise ApiError(
            ERROR_INTERNAL,
            "device re-check is temporarily unavailable",
            status_code=503,
        )
    if not active:
        LOGGER.info(
            "device revoked in flight route=%s request_id=%s",
            _route_label(request),
            _request_id(request),
        )
        raise ApiError(ERROR_UNAUTHORIZED)


def _device_llm_guard(request: Request, device: Device) -> LlmCallGuard:
    """Recheck the device, then spend the shared budget inside the model slot."""

    async def before_llm_call() -> None:
        await _require_active_device(request, device)
        request.app.state.llm_budget()

    return before_llm_call


async def _verified_device(
    request: Request,
    presented: HTTPAuthorizationCredentials | None,
) -> Device:
    if presented is None or presented.scheme.lower() != "bearer":
        raise ApiError(ERROR_UNAUTHORIZED)
    store: DeviceStore = request.app.state.device_store
    slots = request.app.state.auth_slots
    token = presented.credentials.strip()
    if not slots.acquire(blocking=False):
        # The bounded verification pool is full. Shed load HERE, before
        # scheduling another expensive scrypt derivation: an unauthenticated
        # caller must not be able to make the credential check itself the load,
        # and queuing these requests behind the semaphore would do exactly
        # that. Non-queuing admission — the rate-limited code tells the caller
        # to back off, and no worker thread is ever left blocked on the slot.
        LOGGER.info(
            "auth admission shed route=%s request_id=%s",
            _route_label(request),
            _request_id(request),
        )
        raise ApiError(ERROR_RATE_LIMITED)
    # The slot is owned by THIS coroutine and released here, on the loop, not
    # inside the worker: if the awaiting task is cancelled (time budget, client
    # disconnect) while the verification job is still QUEUED, the worker never
    # runs — so a worker-side release would leak the slot permanently and wedge
    # every later request into 429. Releasing early does relax the ADMISSION
    # count while a started worker finishes; the pool's max_workers is what
    # actually bounds concurrent derivations, and that cannot be released.
    try:
        device = await _in_credential_pool(request.app, store.authenticate, token)
    except (sqlite3.Error, OSError, CredentialPoolClosed):
        # The verification READ itself failed (database is locked, a disk I/O
        # error). That is the store being momentarily unusable, not the
        # credential being wrong — answer 503 rather than telling a valid device
        # to re-pair. It leaks nothing probeable: an unreadable store is
        # device-independent, so the response does not vary with the token.
        LOGGER.warning(
            "credential store error on verification route=%s request_id=%s",
            _route_label(request),
            _request_id(request),
        )
        raise ApiError(
            ERROR_INTERNAL,
            "credential store is temporarily unavailable",
            status_code=503,
        )
    finally:
        slots.release()
    if device is None:
        LOGGER.info(
            "auth rejected route=%s request_id=%s",
            _route_label(request),
            _request_id(request),
        )
        raise ApiError(ERROR_UNAUTHORIZED)
    # The credential is now verified, so the principal is known. Recording it
    # HERE rather than after admission is what lets the completion record name
    # the device on the outcomes an operator most wants attributed — the
    # per-device rate limit below, a 403 outside the granted scopes, a
    # revocation caught in flight. The admission shed above is NOT one of them:
    # it fires before anything is verified, so there is no principal to name
    # and it is recorded with none. Nothing branches on this attribute; it
    # exists to be logged.
    request.state.device = device
    return device


async def authenticated_device(
    request: Request,
    presented: Annotated[
        HTTPAuthorizationCredentials | None, Depends(BEARER_SCHEME)
    ] = None,
) -> Device:
    device = await _verified_device(request, presented)
    store: DeviceStore = request.app.state.device_store
    limiter: SlidingWindowRateLimiter = request.app.state.rate_limiter
    if not limiter.allow(device.device_id):
        LOGGER.info(
            "rate limited device=%s request_id=%s",
            redact_id(device.device_id),
            _request_id(request),
        )
        # Deliberately BEFORE record_use: a refused request must not be able to
        # drive an unbounded stream of writes into the credential store.
        raise ApiError(ERROR_RATE_LIMITED)
    # record_use only stamps a row that is still active. A zero count means the
    # device was revoked between verification and admission: reject it now
    # rather than serve a request for a credential that is no longer valid. A
    # transient store failure on this write is infrastructure, not a credential
    # problem, so it becomes 503 rather than a misleading unauthorized/500.
    try:
        updated = await _in_credential_pool(
            request.app, store.record_use, device.device_id
        )
    except (sqlite3.Error, OSError, CredentialPoolClosed):
        LOGGER.warning(
            "credential store error on admission route=%s request_id=%s",
            _route_label(request),
            _request_id(request),
        )
        raise ApiError(
            ERROR_INTERNAL,
            "credential store is temporarily unavailable",
            status_code=503,
        )
    if updated != 1:
        LOGGER.info(
            "auth rejected: device revoked in flight route=%s request_id=%s",
            _route_label(request),
            _request_id(request),
        )
        raise ApiError(ERROR_UNAUTHORIZED)
    return device


async def status_device(
    request: Request,
    presented: Annotated[
        HTTPAuthorizationCredentials | None, Depends(BEARER_SCHEME)
    ] = None,
) -> Device:
    """Verify a meta-scoped device without spending its business allowance."""
    return await _probe_device(
        request, presented, request.app.state.auth_status_rate_limiter, "auth status"
    )


async def capabilities_device(
    request: Request,
    presented: Annotated[
        HTTPAuthorizationCredentials | None, Depends(BEARER_SCHEME)
    ] = None,
) -> Device:
    """Same probe rules as auth status, with an independent per-device window."""
    return await _probe_device(
        request, presented, request.app.state.capabilities_rate_limiter, "capabilities"
    )


async def _probe_device(
    request: Request,
    presented: HTTPAuthorizationCredentials | None,
    limiter: SlidingWindowRateLimiter,
    label: str,
) -> Device:
    device = await _verified_device(request, presented)
    if not device.has_scope(SCOPE_META):
        raise ApiError(ERROR_FORBIDDEN)
    if not limiter.allow(device.device_id):
        LOGGER.info(
            "%s rate limited device=%s request_id=%s",
            label,
            redact_id(device.device_id),
            _request_id(request),
        )
        raise ApiError(ERROR_RATE_LIMITED)
    await _require_active_device(request, device, serve_on_store_error=False)
    return device


def require_scope(scope: str):
    async def dependency(
        device: Annotated[Device, Depends(authenticated_device)],
    ) -> Device:
        if not device.has_scope(scope):
            raise ApiError(ERROR_FORBIDDEN)
        return device

    return dependency


# --------------------------------------------------------------------------
# Application factory
# --------------------------------------------------------------------------


OPENAPI_DESCRIPTION = """
Read-only translation surface for the Wuthering Waves terminology service.

This API uses the application pipeline also used by Telegram command routes
and the in-process private web layer: official dictionary hit first, then a
trusted pinyin hit, then a dictionary-guided model call with official terms
supplied as contextual references. Linked-channel
auto-translation has specialized channel orchestration and is not part of this
API contract. Responses are plain text; rich-text markup is never part of this
contract.

Authentication is a bearer device token issued by the operator. There is no
registration endpoint: tokens are created out of band and can be revoked.
"""


def _apply_openapi_client_limits(
    document: dict[str, Any],
    *,
    long_text_input_limit: int = DEFAULT_LONG_TEXT_INPUT_LIMIT,
) -> dict[str, Any]:
    """Publish schema-only limits after either Pydantic generation path."""
    translation_schema = document["components"]["schemas"]["TranslationRequestBody"]
    text_schema = translation_schema["properties"]["text"]
    if "anyOf" in text_schema:
        variants = text_schema.pop("anyOf", [])
        non_null = [variant for variant in variants if variant.get("type") != "null"]
        if len(non_null) == 1:
            text_schema.update(non_null[0])
        text_schema.pop("default", None)
    review_properties = document["components"]["schemas"]["ReviewRequestBody"][
        "properties"
    ]
    # None is an internal omitted-field sentinel, not an accepted wire value.
    for field in ("alignments", "resolution_context"):
        schema = review_properties.get(field)
        if not isinstance(schema, dict):
            continue
        variants = schema.pop("anyOf", [])
        non_null = [variant for variant in variants if variant.get("type") != "null"]
        if len(non_null) == 1:
            schema.update(non_null[0])
        schema.pop("default", None)
    parameters = document["paths"][f"/{API_VERSION}/terms"]["get"]["parameters"]
    try:
        query_schema = next(
            parameter["schema"] for parameter in parameters if parameter["name"] == "q"
        )
    except StopIteration as exc:
        raise KeyError("OpenAPI terms query parameter q is missing") from exc

    for schema, limit in (
        (text_schema, long_text_input_limit),
        (query_schema, TERM_QUERY_MAX_LENGTH),
        (review_properties["source"], REVIEW_MAX_SIDE_SCALARS),
        (review_properties["target"], REVIEW_MAX_SIDE_SCALARS),
    ):
        nested = schema.get("json_schema_extra")
        if isinstance(nested, dict) and "maxLength" in nested:
            remaining = {
                key: value for key, value in nested.items() if key != "maxLength"
            }
            if remaining:
                schema["json_schema_extra"] = remaining
            else:
                schema.pop("json_schema_extra")
        schema["maxLength"] = limit
    translation_schema["if"] = {
        "properties": {"allow_long_text": {"const": True}},
        "required": ["allow_long_text"],
    }
    translation_schema["then"] = {
        "properties": {"text": {"maxLength": long_text_input_limit}}
    }
    translation_schema["else"] = {
        "properties": {"text": {"maxLength": LLM_INPUT_CHAR_LIMIT}}
    }
    return document


def _install_openapi_client_limits(app: FastAPI) -> None:
    render_openapi = app.openapi

    def openapi() -> dict[str, Any]:
        if app.openapi_schema is None:
            app.openapi_schema = _apply_openapi_client_limits(
                render_openapi(),
                long_text_input_limit=app.state.settings.long_text_input_limit,
            )
        return app.openapi_schema

    app.openapi = openapi  # type: ignore[method-assign]


def create_app(
    settings=None,
    *,
    device_store: DeviceStore | None = None,
    term_service=None,
    translator=None,
    knowledge_runtime: KnowledgeRuntime | None = None,
) -> FastAPI:
    from .settings import (
        ApiSettings,
        DEFAULT_AUTH_STATUS_RATE_LIMIT_PER_MINUTE,
        validate_retired_web_setting,
    )

    resolved = settings or ApiSettings.from_env()
    validate_retired_web_setting(resolved.retired_web_enabled_raw)
    app_owns_knowledge_runtime = False

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        # A pool is created in create_app so an application that never runs a
        # lifespan (the OpenAPI renderer, in-process tests) still has one — but
        # shutdown() is PERMANENT, so the pool cannot also be per-application.
        # An app started twice (two sequential TestClient contexts, an
        # embedding that cycles the ASGI lifespan) would reach a dead executor
        # and answer every credentialed request with a 500. Each cycle gets its
        # own; the one being replaced may have started workers (an app driven
        # through ASGITransport with no lifespan uses it), and is ended without
        # waiting because startup must not block on a join.
        previous = getattr(app.state, "auth_pool", None)
        app.state.auth_pool = _new_credential_pool(resolved.auth_max_concurrency)
        if previous is not None:
            previous.shutdown(wait=False, cancel_futures=True)
        # try/finally, not a bare yield: asynccontextmanager THROWS into the
        # generator when the surrounding context exits with an exception, so a
        # server that fails during its lifespan would otherwise skip teardown
        # entirely and leave the pool's worker threads (and their SQLite
        # handles) to the interpreter's atexit hook. The pool shutdown is
        # nested in its own finally so a translator that raises on close cannot
        # take it with it.
        try:
            yield
        finally:
            closer = getattr(app.state.translator, "aclose", None)
            try:
                if closer is not None:
                    await closer()
            finally:
                kb_closer = (
                    getattr(app.state.knowledge_runtime, "close", None)
                    if app_owns_knowledge_runtime
                    else None
                )
                try:
                    if kb_closer is not None:
                        kb_closer()
                finally:
                    term_closer = getattr(app.state.term_service, "close", None)
                    try:
                        if term_closer is not None:
                            term_closer()
                    finally:
                        # Drop anything still queued and join the workers that already
                        # started, off the loop so the shutdown does not block it.
                        await asyncio.to_thread(
                            app.state.auth_pool.shutdown, True, cancel_futures=True
                        )

    app = FastAPI(
        title="wuwaterm API",
        version=service_version(),
        description=OPENAPI_DESCRIPTION.strip(),
        openapi_url="/openapi.json",
        docs_url=None,
        redoc_url=None,
        lifespan=lifespan,
    )

    app.state.settings = resolved
    app.state.device_store = device_store or DeviceStore(
        resolved.device_db_path,
        guard_legacy_default=resolved.device_db_is_default,
    )
    app.state.term_service = term_service or build_term_service(resolved.db_path)
    if knowledge_runtime is not None:
        app.state.knowledge_runtime = knowledge_runtime
        app.state.translator = translator or build_translator(
            resolved.db_path,
            service=app.state.term_service,
            timeout=resolved.llm_timeout_seconds,
            max_concurrency=resolved.llm_max_concurrency,
            max_transient_retries=resolved.llm_max_transient_retries,
            en_zh_protocol=True,
            knowledge_runtime=app.state.knowledge_runtime,
        )
    elif translator is None:
        app.state.knowledge_runtime = build_knowledge_runtime(
            resolved.knowledge_db_path, logger=LOGGER
        )
        app_owns_knowledge_runtime = True
        app.state.translator = build_translator(
            resolved.db_path,
            service=app.state.term_service,
            timeout=resolved.llm_timeout_seconds,
            max_concurrency=resolved.llm_max_concurrency,
            max_transient_retries=resolved.llm_max_transient_retries,
            en_zh_protocol=True,
            knowledge_runtime=app.state.knowledge_runtime,
        )
    else:
        app.state.translator = translator
        translator_kb_runtime = getattr(translator, "knowledge_runtime", None)
        if isinstance(translator_kb_runtime, KnowledgeRuntime) and (
            resolved.knowledge_db_path is None
            or translator_kb_runtime.path == resolved.knowledge_db_path
        ):
            app.state.knowledge_runtime = translator_kb_runtime
        else:
            resolved_kb_path = (
                resolved.knowledge_db_path
                if resolved.knowledge_db_path is not None
                else getattr(translator, "knowledge_db_path", None)
            )
            app.state.knowledge_runtime = build_knowledge_runtime(
                resolved_kb_path, logger=LOGGER
            )
            app_owns_knowledge_runtime = True
    if app.state.knowledge_runtime.path is not None:
        # Validate once at startup so missing or revision-mismatched files log a
        # sanitized warning immediately and degrade safely without blocking serve.
        app.state.knowledge_runtime.status(app.state.term_service)
    app.state.rate_limiter = SlidingWindowRateLimiter(
        limit=resolved.rate_limit_per_minute
    )
    app.state.auth_status_rate_limiter = SlidingWindowRateLimiter(
        limit=DEFAULT_AUTH_STATUS_RATE_LIMIT_PER_MINUTE
    )
    app.state.capabilities_rate_limiter = SlidingWindowRateLimiter(
        limit=DEFAULT_AUTH_STATUS_RATE_LIMIT_PER_MINUTE
    )
    app.state.llm_budget = LlmCallBudget(resolved.llm_calls_per_minute)
    app.state.translation_cache = build_translation_cache(
        max_entries=resolved.translation_cache_max_entries,
        ttl_seconds=float(resolved.translation_cache_ttl_seconds),
    )
    app.state.metrics = RuntimeMetrics()
    # Two halves of one mechanism, both sized by auth_max_concurrency:
    # `auth_slots` decides ADMISSION without queuing (full -> 429, and no
    # scrypt is ever scheduled), `auth_pool` is the BOUND on how many
    # credential-store calls actually run at once. See _in_credential_pool for
    # why neither alone is enough. Threads are created on demand, so an app
    # that never authenticates never starts one.
    app.state.auth_slots = threading.BoundedSemaphore(resolved.auth_max_concurrency)
    app.state.auth_pool = _new_credential_pool(resolved.auth_max_concurrency)

    # Added last == outermost: the request id wraps everything, so even a
    # failure produced by an inner middleware carries it. The body read and the
    # handler each carry the same time budget, applied where each of them
    # actually runs.
    #
    # The order is also the cancellation order. Each of these is plain ASGI, so
    # the deadline below wraps the body read and the handler in the SAME task
    # and cancelling it reaches them; keeping them here, in this order, is what
    # makes the 504 mean the work has actually stopped rather than merely been
    # given up on.
    app.add_middleware(
        TimeoutMiddleware, timeout_seconds=resolved.request_timeout_seconds
    )
    app.add_middleware(
        BodyLimitMiddleware,
        max_body_bytes=resolved.max_body_bytes,
        read_timeout_seconds=resolved.request_timeout_seconds,
    )
    app.add_middleware(RequestIdMiddleware, metrics=app.state.metrics)

    _register_error_handlers(app)
    _register_routes(app)
    _install_openapi_client_limits(app)
    return app


def _register_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(ApiError)
    async def _api_error(request: Request, exc: ApiError) -> Response:
        return JSONResponse(
            status_code=exc.status_code,
            content=error_body(exc.code, exc.message, _request_id(request)),
        )

    @app.exception_handler(RequestValidationError)
    async def _validation_error(
        request: Request, exc: RequestValidationError
    ) -> Response:
        # The raw pydantic report can echo the submitted text back; the stable
        # envelope deliberately does not.
        return JSONResponse(
            status_code=400,
            content=error_body(
                ERROR_INVALID_REQUEST,
                "request payload is not valid",
                _request_id(request),
            ),
        )

    @app.exception_handler(StarletteHTTPException)
    async def _http_error(request: Request, exc: StarletteHTTPException) -> Response:
        # Unknown paths and unsupported methods are routing failures raised by
        # the framework, not by this application. Without this handler they
        # would answer with the framework's default body and break the one
        # documented non-2xx shape.
        code = _ROUTING_ERROR_CODES.get(exc.status_code, ERROR_INTERNAL)
        return JSONResponse(
            status_code=exc.status_code,
            content=error_body(
                code, MESSAGE_BY_CODE.get(code, "internal error"), _request_id(request)
            ),
        )

    @app.exception_handler(Exception)
    async def _unhandled(request: Request, exc: Exception) -> Response:
        LOGGER.exception(
            "unhandled error route=%s request_id=%s",
            _route_label(request),
            _request_id(request),
        )
        headers = _status_response_headers(request)
        if headers:
            headers[REQUEST_ID_HEADER] = _request_id(request)
        return JSONResponse(
            status_code=500,
            content=error_body(ERROR_INTERNAL, "internal error", _request_id(request)),
            headers=headers,
        )


def _current_capabilities(app: FastAPI) -> tuple[str, ...]:
    kb_status = app.state.knowledge_runtime.status(app.state.term_service)
    return service_capabilities(
        knowledge_retrieval_available=kb_status.available,
        hybrid_rag_available=False,
    )


def _register_routes(app: FastAPI) -> None:
    prefix = f"/{API_VERSION}"

    @app.get("/healthz", response_model=HealthResponseBody, tags=["health"])
    async def healthz() -> HealthResponseBody:
        """Liveness. Answers as long as the process is serving; no auth."""
        return HealthResponseBody(status="ok")

    @app.get(
        "/readyz",
        response_model=HealthResponseBody,
        tags=["health"],
        responses={
            503: {
                "model": ErrorResponseBody,
                "description": (
                    "The terminology database is not readable. Classified as"
                    " `internal`; the 503 status is what distinguishes it."
                ),
            }
        },
    )
    async def readyz(request: Request) -> HealthResponseBody:
        """Readiness: the terminology database is readable right now. No auth."""
        ok = await asyncio.to_thread(probe_database, request.app.state.term_service)
        if not ok:
            raise ApiError(
                ERROR_INTERNAL, "dictionary is not readable", status_code=503
            )
        return HealthResponseBody(status="ready")

    @app.get(
        AUTH_STATUS_PATH,
        status_code=204,
        response_class=Response,
        tags=["authentication"],
        responses={
            204: {
                "description": "Credential is active and has the meta scope",
                "headers": AUTH_STATUS_RESPONSE_HEADERS,
            },
            **{
                code: {**ERROR_RESPONSES[code], "headers": AUTH_STATUS_RESPONSE_HEADERS}
                for code in (400, 401, 403, 413, 429, 500, 503, 504)
            },
        },
    )
    async def auth_status(
        device: Annotated[Device, Depends(status_device)],
    ) -> Response:
        """Verify an active meta-scoped credential without a business quota debit.

        Each request performs full credential verification and uses the shared
        verification concurrency limit. Probes have an independent per-device
        limit of 120 per minute and do not update last-used time. Responses,
        including errors, carry Cache-Control: no-store.
        """
        return Response(status_code=204)

    @app.post(
        f"{prefix}/translations",
        response_model=TranslationResponseBody,
        tags=["translation"],
        responses=ERROR_RESPONSES,
    )
    async def create_translation(
        request: Request,
        body: TranslationRequestBody,
        device: Annotated[Device, Depends(require_scope(SCOPE_TRANSLATE))],
    ) -> JSONResponse:
        """Translate plain text or protected visible segments through the shared pipeline."""
        state = request.app.state
        forced_to_chinese = None if body.to is None else body.to == "zh"
        requested_retrieval_mode = (
            body.context.retrieval_mode if body.context is not None else None
        )
        if requested_retrieval_mode in ("lexical", "hybrid"):
            caps = await asyncio.to_thread(_current_capabilities, request.app)
            if (
                requested_retrieval_mode == "lexical"
                and CAPABILITY_KNOWLEDGE_RETRIEVAL not in caps
            ):
                raise ApiError(
                    ERROR_INVALID_REQUEST,
                    f"{CAPABILITY_KNOWLEDGE_RETRIEVAL} capability is not enabled",
                )
            if (
                requested_retrieval_mode == "hybrid"
                and (
                    CAPABILITY_KNOWLEDGE_RETRIEVAL not in caps
                    or CAPABILITY_HYBRID_RAG not in caps
                )
            ):
                raise ApiError(
                    ERROR_INVALID_REQUEST,
                    f"{CAPABILITY_HYBRID_RAG} capability is not enabled",
                )

        # Before the expensive model call: a device revoked since admission
        # must not spend an LLM budget slot or a model round trip.
        await _require_active_device(request, device)

        set_stage(STAGE_PREPARE_TERMS)
        collector_cm = (
            collect_prompt_references()
            if body.include_prompt_references
            else contextlib.nullcontext()
        )
        if body.protected is not None or body.protected_text is not None:
            is_compat = body.protected_text is not None
            protected_payload = (
                body.protected_text if body.protected_text is not None else body.protected
            )
            assert protected_payload is not None
            structures = tuple(
                ProtectedStructure(original="", visible_context=item.visible_context)
                for item in protected_payload.structures
            )
            with collector_cm as prompt_ref_collector:
                protected_outcome = await translate_protected_request_async(
                    state.term_service,
                    state.translator,
                    ProtectedTranslationJob(
                        visible_segments=tuple(protected_payload.visible_segments),
                        structures=structures,
                        forced_to_chinese=forced_to_chinese,
                        context=_translation_context(body.context),
                        fallback_text=body.text,
                        fallback_to_plain=protected_payload.fallback_to_plain,
                    ),
                    before_llm_call=_device_llm_guard(request, device),
                    offload=asyncio.to_thread,
                    translation_cache=state.translation_cache,
                )
                protected_prompt_snapshot = (
                    prompt_ref_collector.snapshot()
                    if prompt_ref_collector is not None
                    else None
                )
            if protected_outcome.kind == KIND_ERROR:
                await _abort_if_request_deadline_expired(protected_outcome)
            set_stage(STAGE_POSTPROCESS)
            LOGGER.info(
                "translation device=%s kind=%s direction=%s context=%s protected=%s request_id=%s",
                redact_id(device.device_id),
                protected_outcome.kind,
                protected_outcome.direction,
                "off" if body.context is None else "on",
                "on" if protected_outcome.protected_used else "fallback",
                _request_id(request),
            )
            if protected_outcome.kind == KIND_ERROR:
                _log_llm_failure_diagnostic(request, protected_outcome)
                raise ApiError(protected_outcome.error_code or ERROR_INTERNAL)
            await _require_active_device(request, device, serve_on_store_error=True)
            payload: dict[str, Any] = {
                "kind": protected_outcome.kind,
                "text": protected_outcome.text,
                "direction": protected_outcome.direction,
                "dictionary_miss": protected_outcome.dictionary_miss,
                "request_id": _request_id(request),
                "protected_used": protected_outcome.protected_used,
            }
            if is_compat:
                payload["visible_segments"] = list(protected_outcome.translated_segments)
            else:
                payload["translated_segments"] = list(protected_outcome.translated_segments)
            if protected_prompt_snapshot is not None:
                payload["prompt_references"] = project_prompt_references(
                    protected_prompt_snapshot,
                    max_attachment_bytes=PROMPT_REFERENCES_MAX_ATTACHMENT_BYTES,
                )
            return JSONResponse(content=payload)

        assert body.text is not None
        use_dictionary_fallback = (
            body.fallback == "dictionary" or body.dictionary_fallback is True
        )
        input_limit = (
            state.settings.long_text_input_limit
            if body.allow_long_text
            else LLM_INPUT_CHAR_LIMIT
        )
        with collector_cm as prompt_ref_collector:
            outcome = await translate_request_async(
                state.term_service,
                state.translator,
                TranslationJob(
                    text=body.text,
                    forced_to_chinese=forced_to_chinese,
                    context=_translation_context(body.context),
                ),
                input_limit=input_limit,
                before_llm_call=_device_llm_guard(request, device),
                # The dictionary stage opens SQLite and can score every term row.
                # This process serves many requests on one loop, so that work runs
                # on a worker thread instead of blocking every other request (and
                # the request time budget) while it runs.
                offload=asyncio.to_thread,
                allow_dictionary_fallback=use_dictionary_fallback,
                translation_cache=state.translation_cache,
            )
            plain_prompt_snapshot = (
                prompt_ref_collector.snapshot()
                if prompt_ref_collector is not None
                else None
            )
        if outcome.kind == KIND_ERROR:
            await _abort_if_request_deadline_expired(outcome)
        set_stage(STAGE_POSTPROCESS)
        LOGGER.info(
            "translation device=%s kind=%s direction=%s context=%s request_id=%s",
            redact_id(device.device_id),
            outcome.kind,
            outcome.direction,
            "off" if body.context is None else "on",
            _request_id(request),
        )
        kind = outcome.kind
        if kind == "error":
            _log_llm_failure_diagnostic(request, outcome)
            raise ApiError(outcome.error_code or ERROR_INTERNAL)
        if kind == KIND_LLM and not llm_configured():
            # With no model configured the pipeline returns the source text
            # with official terms substituted. That is a reasonable chat
            # fallback, but over HTTP it would look like a successful
            # translation, so this surface refuses instead of pretending.
            LOGGER.info(
                "translation refused: no model configured request_id=%s",
                _request_id(request),
            )
            raise ApiError(ERROR_LLM_UNAVAILABLE, "no translation model is configured")
        # Before returning: close the window between the model call and the
        # response, so a revocation that commits mid-flight is not served. The
        # work is already paid for here, so a transient store read error serves
        # the completed translation (a definitive revocation still 401s).
        await _require_active_device(request, device, serve_on_store_error=True)
        plain_payload: dict[str, Any] = {
            "kind": kind,
            "text": outcome.text,
            "direction": outcome.direction,
            "dictionary_miss": outcome.dictionary_miss,
            "request_id": _request_id(request),
        }
        if plain_prompt_snapshot is not None:
            if body.allow_long_text:
                plain_payload["prompt_references"] = project_prompt_references(
                    plain_prompt_snapshot,
                    max_attachment_bytes=PROMPT_REFERENCES_MAX_ATTACHMENT_BYTES,
                )
            else:
                plain_payload["prompt_references"] = project_prompt_references(
                    plain_prompt_snapshot,
                    base_response=plain_payload,
                    max_response_bytes=PROMPT_REFERENCES_MAX_RESPONSE_BYTES,
                )
        return JSONResponse(content=plain_payload)

    @app.get(
        f"{prefix}/terms",
        response_model=TermsResponseBody,
        tags=["dictionary"],
        responses=ERROR_RESPONSES,
    )
    async def read_terms(
        request: Request,
        device: Annotated[Device, Depends(require_scope(SCOPE_META))],
        q: str = Query(
            description=(
                "Term to look up. Clients should send at most 200 characters. "
                "The server strips surrounding whitespace before its "
                "authoritative limit check; callers must not depend on the "
                "permissive normalized superset."
            ),
        ),
    ) -> TermsResponseBody:
        """Backend-ranked exact or fuzzy dictionary candidates for a query."""
        query = q.strip()
        if not query:
            raise ApiError(ERROR_INVALID_REQUEST, "query parameter q is required")
        if len(query) > TERM_QUERY_MAX_LENGTH:
            raise ApiError(ERROR_INVALID_REQUEST, "query parameter q is too long")
        matches = await asyncio.to_thread(
            lookup_terms, request.app.state.term_service, query
        )
        return TermsResponseBody(
            query=query,
            matches=[
                TermMatchBody(
                    zh=match.zh,
                    en=match.en,
                    category=match.category,
                    score=match.score,
                    reason=match.reason,
                )
                for match in matches
            ],
            request_id=_request_id(request),
        )

    @app.get(
        f"{prefix}/meta",
        response_model=MetaResponseBody,
        tags=["dictionary"],
        responses=ERROR_RESPONSES,
    )
    async def read_meta(
        request: Request,
        device: Annotated[Device, Depends(require_scope(SCOPE_META))],
    ) -> JSONResponse:
        """Service and data provenance. No paths, no secrets, no chat ids."""
        features = _meta_features(request)
        meta = await asyncio.to_thread(service_metadata, request.app.state.term_service)
        payload: dict[str, Any] = {
            "service_version": service_version(),
            "api_version": API_VERSION,
            "schema_version": meta.schema_version,
            "source_profile": meta.source_profile,
            "source_commit": meta.source_commit,
            "source_game_version": meta.source_game_version,
            "source_resource_version": meta.source_resource_version,
            "source_changelist": meta.source_changelist,
            "term_count": meta.term_count,
            "llm_configured": llm_configured(),
            "request_id": _request_id(request),
        }
        headers: dict[str, str] = {PROTOCOL_VERSION_HEADER: PROTOCOL_VERSION}
        if META_FEATURE_CAPABILITIES in features:
            caps = await asyncio.to_thread(_current_capabilities, request.app)
            payload["protocol_version"] = int(PROTOCOL_VERSION)
            payload["capabilities"] = list(caps)
            payload["limits"] = {
                "translation_max_chars": LLM_INPUT_CHAR_LIMIT,
                "long_text_max_chars": request.app.state.settings.long_text_input_limit,
                "protected_max_structures": PROTECTED_MAX_STRUCTURES,
            }
            headers[META_FEATURES_HEADER] = ",".join(sorted(features))
        return JSONResponse(content=payload, headers=headers)

    @app.get(
        f"{prefix}/dictionary",
        response_model=DictionaryIdentityResponseBody,
        tags=["dictionary"],
        responses=ERROR_RESPONSES,
    )
    async def read_dictionary(
        request: Request,
        device: Annotated[Device, Depends(require_scope(SCOPE_META))],
    ) -> DictionaryIdentityResponseBody:
        """Authoritative cryptographic dictionary identity and matching provenance."""
        identity = await asyncio.to_thread(
            dictionary_identity, request.app.state.term_service
        )
        return DictionaryIdentityResponseBody(
            revision=identity.revision,
            schema_version=identity.schema_version,
            source_commit=identity.source_commit,
            source_game_version=identity.source_game_version,
            term_count=identity.term_count,
            request_id=_request_id(request),
        )

    @app.post(
        f"{prefix}/reviews",
        response_model=ReviewResponseBody,
        tags=["review"],
        responses=ERROR_RESPONSES,
    )
    async def create_review(
        request: Request,
        body: ReviewRequestBody,
        device: Annotated[Device, Depends(require_scope(SCOPE_TRANSLATE))],
    ) -> JSONResponse:
        """Review a submitted source/target pair against dictionary constraints.

        `review-v2` callers may opt into additive review features with the
        `X-WuwaTerm-Review-Features` header, comma separated: `dense-128`
        raises the finding page from 32 to 128 (still bounded by the 64 KiB
        JSON ceiling), and `reason-v1` adds a `reason` to each `not_evaluated`
        finding. `ambiguous-mention-v1` (requires `reason-v1`; listed by
        `GET /v1/capabilities`) also reports a one-character resonator name
        the matcher could not settle, but whose surrounding source text gives
        at least two independent kinds of evidence, as a `not_evaluated`
        finding with reason `ambiguous_mention` and its official candidates.
        Such a finding is judged only after the caller resolves it, sorts after
        every other finding and is the first to go when the page is full.
        Without the header the response is byte-identical to the published
        32-finding, seven-key document.
        """
        await _require_active_device(request, device)
        matcher_basis = request.headers.get("X-WuwaTerm-Matcher-Basis")
        use_matcher_basis = body.review_version == "review-v2" and matcher_basis == "1"
        if body.review_version == "review-v2" and matcher_basis not in (None, "1"):
            raise ApiError(
                ERROR_INVALID_REQUEST, "matcher basis capability is not valid"
            )
        features = _review_features(request, body.review_version)
        resolutions = []
        for item in body.resolutions or ():
            dumped = item.model_dump()
            if dumped.get("choice") == "not_a_term":
                dumped = {
                    "mention_id": dumped["mention_id"],
                    "choice": dumped["choice"],
                }
            resolutions.append(dumped)
        alignments = (
            [item.model_dump() for item in body.alignments]
            if body.alignments is not None
            else None
        )
        resolution_context = (
            body.resolution_context.model_dump(exclude_unset=True)
            if body.resolution_context is not None
            else None
        )
        try:
            report = await asyncio.to_thread(
                review_pair,
                request.app.state.term_service,
                body.source,
                body.target,
                body.direction,
                tuple(resolutions),
                review_version=body.review_version,
                alignments=alignments,
                resolution_context=resolution_context,
                require_matcher_revision=use_matcher_basis,
                ambiguous_mentions=REVIEW_FEATURE_AMBIGUOUS_MENTION in features,
            )
        except ReviewRequestError as exc:
            raise ApiError(exc.code, exc.message)
        projected = project_review_report(
            report,
            _request_id(request),
            max_findings=(
                REVIEW_DENSE_MAX_FINDINGS
                if REVIEW_FEATURE_DENSE in features
                else REVIEW_MAX_FINDINGS
            ),
            include_reason=REVIEW_FEATURE_REASON in features,
        )
        if not use_matcher_basis:
            projected.pop("matcher_revision", None)
        findings = projected["findings"]
        LOGGER.info(
            "review device=%s findings=%s truncated=%s request_id=%s",
            redact_id(device.device_id),
            len(findings) if isinstance(findings, list) else 0,
            projected["truncated"],
            _request_id(request),
        )
        await _require_active_device(request, device, serve_on_store_error=True)
        headers = (
            {"X-WuwaTerm-Review-Features": ",".join(sorted(features))}
            if features
            else None
        )
        return JSONResponse(content=projected, headers=headers)

    @app.get(
        f"{prefix}/capabilities",
        response_model=CapabilitiesResponseBody,
        tags=["service"],
        responses=ERROR_RESPONSES,
    )
    async def read_capabilities(
        request: Request,
        device: Annotated[Device, Depends(capabilities_device)],
    ) -> JSONResponse:
        """Optional capabilities this server can serve right now.

        Needs the meta scope and does not spend the business allowance; probes
        have their own per-device limit of 120 per minute. A server without
        this path answers 404, which a client treats as no optional
        capabilities. `/v1/meta` is unchanged.
        """
        caps = await asyncio.to_thread(_current_capabilities, request.app)
        return JSONResponse(
            content={
                "api_version": API_VERSION,
                "capabilities": list(caps),
                "request_id": _request_id(request),
            },
            headers={PROTOCOL_VERSION_HEADER: PROTOCOL_VERSION},
        )

    @app.post(
        f"{prefix}/knowledge/query",
        response_model=KnowledgeQueryResponseBody,
        tags=["knowledge"],
        responses=KNOWLEDGE_ERROR_RESPONSES,
    )
    async def create_knowledge_query(
        request: Request,
        body: KnowledgeQueryRequestBody,
        device: Annotated[Device, Depends(require_scope(SCOPE_META))],
    ) -> KnowledgeQueryResponseBody:
        """Read-only companion domain knowledge retrieval (`knowledge-retrieval-v1`).

        Requires the `meta` scope. Every returned hit is soft background context
        (`lock_eligible: false`) and never creates a mandatory term lock. Returns
        `503 knowledge_unavailable` when no revision-matched companion
        `knowledge.db` is active, and `400 invalid_request` if `mode: "hybrid"`
        is requested when `hybrid-rag-v1` is not enabled.
        """
        if body.mode == "hybrid":
            raise ApiError(
                ERROR_INVALID_REQUEST,
                f"{CAPABILITY_HYBRID_RAG} capability is not enabled",
            )
        await _require_active_device(request, device)
        try:
            result = await asyncio.to_thread(
                query_domain_knowledge,
                request.app.state.term_service,
                request.app.state.knowledge_runtime,
                body.query,
                top_k=body.top_k,
                mode=body.mode,
                categories=body.categories,
                hybrid_rag_available=False,
            )
        except KnowledgeUnavailableError:
            raise ApiError(ERROR_KNOWLEDGE_UNAVAILABLE)
        except ValueError as exc:
            raise ApiError(ERROR_INVALID_REQUEST, str(exc))
        LOGGER.info(
            "knowledge query device=%s mode=%s hits=%s request_id=%s",
            redact_id(device.device_id),
            result.mode_used,
            len(result.hits),
            _request_id(request),
        )
        await _require_active_device(request, device, serve_on_store_error=True)
        return _build_bounded_knowledge_query_response(_request_id(request), result)

    @app.post(
        f"{prefix}/semantic-reviews",
        response_model=SemanticReviewResponseBody,
        tags=["review"],
        responses=ERROR_RESPONSES,
    )
    async def create_semantic_review(
        request: Request,
        body: SemanticReviewRequestBody,
        device: Annotated[Device, Depends(require_scope(SCOPE_TRANSLATE))],
    ) -> Response:
        """Model-backed semantic issues for one paired segment (semantic-review-v1).

        Separate from `/v1/reviews`: it never returns a verdict and never
        produces `verified_constraint`. Each side is at most 2,000 Unicode
        scalars; a longer side is `input_too_long` (422), as on `/v1/reviews`.
        Use it only when `GET /v1/capabilities` lists `semantic-review-v1`;
        otherwise it answers `llm_unavailable` (503) without calling a model.
        Semantic review is experimental and off by default
        (`WUWATERM_SEMANTIC_REVIEW_ENABLED`). At most one model call per request, counted against the same budget,
        concurrency limit and per-device limit as translation. Model output
        that fails validation is not retried: HTTP 200 with
        `status: not_reviewed`.
        """
        for name, text in (("source", body.source), ("target", body.target)):
            if len(text) > SEMANTIC_MAX_SIDE_SCALARS:
                raise ApiError(
                    ERROR_INPUT_TOO_LONG,
                    f"{name} exceeds {SEMANTIC_MAX_SIDE_SCALARS} Unicode scalars",
                )
        await _require_active_device(request, device)
        before = (
            None
            if body.context is None
            else ContextBefore(
                source=body.context.before.source, target=body.context.before.target
            )
        )
        job = SemanticReviewJob(
            source=body.source,
            target=body.target,
            direction=body.direction,
            explain_language=body.explain_language,
            context_before=before,
            precedents=_precedents(body.precedents),
        )
        # Known before the model call and worth recording before it: a request
        # refused at the time budget never returns the direction it was given.
        set_direction(direction_from_target(body.direction))
        set_stage(STAGE_PREPARE_TERMS)
        outcome = await semantic_review_async(
            request.app.state.term_service,
            request.app.state.translator,
            job,
            request_id=_request_id(request),
            before_llm_call=_device_llm_guard(request, device),
            offload=asyncio.to_thread,
        )
        if outcome.error_code is not None:
            await _abort_if_request_deadline_expired(outcome)
        set_stage(STAGE_POSTPROCESS)
        # Lengths, counts and status only: neither text is ever logged.
        LOGGER.info(
            "semantic review device=%s source_len=%s target_len=%s status=%s"
            " issues=%s dropped_unanchored=%s error=%s review_version=%s"
            " request_id=%s",
            redact_id(device.device_id),
            len(body.source),
            len(body.target),
            outcome.status or "-",
            outcome.issue_count,
            outcome.dropped_unanchored,
            outcome.error_code or "-",
            SEMANTIC_REVIEW_VERSION,
            _request_id(request),
        )
        if outcome.error_code is not None or outcome.data is None:
            _log_llm_failure_diagnostic(request, outcome)
            raise ApiError(outcome.error_code or ERROR_INTERNAL)
        await _require_active_device(request, device, serve_on_store_error=True)
        # The engine measured these exact bytes against the byte budget, so
        # they are served as they are rather than re-encoded.
        return Response(content=outcome.data, media_type="application/json")

    @app.post(
        f"{prefix}/structure-checks",
        response_model=StructureCheckResponseBody,
        tags=["review"],
        responses=ERROR_RESPONSES,
    )
    async def create_structure_check(
        request: Request,
        body: StructureCheckRequestBody,
        device: Annotated[Device, Depends(require_scope(SCOPE_TRANSLATE))],
    ) -> StructureCheckResponseBody:
        """Deterministic structure checks for paired segments (structure-check-v1).

        Separate from `/v1/reviews`, whose request and response are unchanged,
        and from `/v1/semantic-reviews`: no model is called, nothing is stored,
        and the same segments always yield the same findings. Each segment is
        checked for an empty target, numbers, placeholders and markup tags, and
        paragraph and line layout. Numbers are compared after NFKC with
        thousands separators removed; Chinese numerals, spelled English numbers
        and list labels are never reported on their own and only account for a
        digit number on the other side.

        1 to 64 segments; each side at most 2,000 Unicode scalars and 20,000
        across all sides, otherwise `input_too_long` (422). Any other malformed
        body, a repeated `segment_id` or an isolated surrogate is
        `invalid_request` (400). At most 16 findings per segment, in a fixed
        order; `omitted_findings` counts the rest. Listed in
        `GET /v1/capabilities` as `structure-check-v1`; counted against the same
        per-device limit as `/v1/reviews`.
        """
        total = 0
        for segment in body.segments:
            for name, text in (("source", segment.source), ("target", segment.target)):
                if len(text) > STRUCTURE_CHECK_MAX_SIDE_SCALARS:
                    raise ApiError(
                        ERROR_INPUT_TOO_LONG,
                        f"{name} exceeds {STRUCTURE_CHECK_MAX_SIDE_SCALARS} Unicode scalars",
                    )
                total += len(text)
        if total > STRUCTURE_CHECK_MAX_TOTAL_SCALARS:
            raise ApiError(
                ERROR_INPUT_TOO_LONG,
                f"segments exceed {STRUCTURE_CHECK_MAX_TOTAL_SCALARS} Unicode scalars"
                " in total",
            )
        await _require_active_device(request, device)
        results = await asyncio.to_thread(
            check_structure,
            tuple(
                StructureCheckSegment(
                    segment_id=item.segment_id, source=item.source, target=item.target
                )
                for item in body.segments
            ),
        )
        # Counts only: neither text is ever logged.
        LOGGER.info(
            "structure check device=%s segments=%s scalars=%s findings=%s"
            " omitted=%s request_id=%s",
            redact_id(device.device_id),
            len(results),
            total,
            sum(len(result.findings) for result in results),
            sum(result.omitted_findings for result in results),
            _request_id(request),
        )
        await _require_active_device(request, device, serve_on_store_error=True)
        return StructureCheckResponseBody(
            request_id=_request_id(request),
            check_version="structure-check-v1",
            checks=list(STRUCTURE_CHECKS),
            segments=[
                StructureSegmentResultBody(
                    index=result.index,
                    segment_id=result.segment_id,
                    findings=[
                        StructureFindingBody(
                            rule_id=finding.rule_id,
                            source_span=_structure_span(finding.source_span),
                            target_span=_structure_span(finding.target_span),
                        )
                        for finding in result.findings
                    ],
                    omitted_findings=result.omitted_findings,
                    layout=StructureLayoutBody(
                        source_paragraphs=result.layout.source_paragraphs,
                        target_paragraphs=result.layout.target_paragraphs,
                        source_lines=result.layout.source_lines,
                        target_lines=result.layout.target_lines,
                    ),
                )
                for result in results
            ],
        )
