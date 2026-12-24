"""Wire models and pure wire projection helpers for the HTTP adapter.

Everything here is a pydantic request or response body, a literal that spells
out a published vocabulary, or a pure function that maps a plain value onto the
wire. No route is registered here, no middleware is declared, and no
application, credential or budget is read: importing this module builds
nothing. It depends on pydantic and on the application layer's published
constants and value types, and on nothing else.

Field names ARE the wire names; the projection helpers preserve the published
envelope byte for byte, including the bounded knowledge response. Route modules
import these names directly, and a caller reaches them here rather than through
``wuwaterm_api.app``, which re-exports none of them. This module never imports
``wuwaterm_api.app``.
"""

from __future__ import annotations

import json
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from wuwaterm.application import (
    ENTITY_PROFILE_PRONOUNS,
    KNOWLEDGE_RETRIEVAL_MODES,
    MAX_DOCUMENT_ANCHOR_BASE_SCALARS,
    MAX_DOCUMENT_ANCHOR_ENTITIES,
    MAX_DOCUMENT_ANCHOR_ENTITY_PROFILE_SCALARS,
    MAX_DOCUMENT_ANCHOR_ENTITY_PROFILES,
    MAX_DOCUMENT_ANCHOR_ENTITY_SCALARS,
    MAX_DOCUMENT_ANCHOR_ESTABLISHED_RENDERINGS,
    MAX_DOCUMENT_ANCHOR_HEADING_SCALARS,
    MAX_DOCUMENT_ANCHOR_PATH_LEVELS,
    MAX_DOCUMENT_ANCHOR_PATH_SCALARS,
    MAX_DOCUMENT_ANCHOR_PROFILE_ADDRESS_SCALARS,
    MAX_DOCUMENT_ANCHOR_RENDERING_SIDE_SCALARS,
    MAX_DOCUMENT_ANCHOR_SCALARS,
    MAX_DOCUMENT_ANCHOR_TOPIC_SCALARS,
    MAX_MEMORY_REFERENCE_SIDE_SCALARS,
    MAX_MEMORY_REFERENCES,
    MAX_TERMBASE_ID_SCALARS,
    MAX_TERMBASE_NOTE_SCALARS,
    MAX_TERMBASE_SOURCE_SCALARS,
    MAX_TERMBASE_TARGET_SCALARS,
    MAX_USER_GLOSSARY_REFERENCES,
    MEMORY_REFERENCE_MATCH_KINDS,
    OFFICIAL_COLLISION_MAX_SOURCES,
    PROTECTED_MAX_STRUCTURES,
    PROTECTED_MAX_VISIBLE_CONTEXT_SCALARS,
    RENDERING_AUTHORITIES,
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
    SEMANTIC_TERM_EFFECTS,
    STRUCTURE_CHECK_MAX_FINDINGS,
    STRUCTURE_CHECK_MAX_SEGMENTS,
    STRUCTURE_CHECK_MAX_SIDE_SCALARS,
    STRUCTURE_CHECKS,
    STRUCTURE_RULES,
    TARGETED_REPAIR_MAX_REPLACEMENT_SCALARS,
    TARGETED_REPAIR_MAX_SIDE_SCALARS,
    TARGETED_REVIEW_MAX_SEGMENTS,
    TARGETED_REVIEW_MAX_SIDE_SCALARS,
    TARGETED_REVIEW_REASONS,
    TERMBASE_DIRECTIONS,
    TERMBASE_KINDS,
    Choice,
    ContextBefore,
    DocumentRequest,
    DocumentStructure,
    Done,
    Example,
    resolve_translation_direction,
    DocumentAnchor,
    DomainKnowledgeQueryResult,
    EntityProfile,
    EstablishedRendering,
    project_knowledge_query_result,
    INSPECT_DEFAULT_EXAMPLES,
    INSPECT_MAX_CONTEXT_EXCERPT_SCALARS,
    INSPECT_MAX_EXAMPLES,
    INSPECT_MAX_RESPONSE_BYTES,
    INSPECT_MAX_SURFACE_SCALARS,
    INSPECT_MIN_EXAMPLES,
    KnowledgeDecisionReason,
    KnowledgeInspectResult,
    KnowledgeInspectStatus,
    KnowledgeProvenance,
    LocalizedMatchKind,
    LocalizedSourceLang,
    MemoryReference,
    Precedent,
    TranslationContext,
    StructureSpan,
    UserGlossaryReference,
)


# --------------------------------------------------------------------------
# Wire models (field names ARE the wire names; no renaming layer anywhere)
# --------------------------------------------------------------------------


def _validate_protected_shape(model: Any) -> Any:
    """One more visible segment than structures, and no isolated surrogates.

    Shared by ``ProtectedTextRequestBody`` and its deprecated compat alias so
    the two cannot drift apart in what they accept.
    """
    if len(model.visible_segments) != len(model.structures) + 1:
        raise ValueError("one more visible segment than structures is required")
    if any(_has_isolated_surrogate(seg) for seg in model.visible_segments) or any(
        _has_isolated_surrogate(item.visible_context) for item in model.structures
    ):
        raise ValueError("protected payload contains an isolated surrogate")
    return model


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
        return _validate_protected_shape(self)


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
        return _validate_protected_shape(self)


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
    include_drafts: bool = Field(
        default=False,
        description=(
            "Opt-in for POST /v1/translations/stream only. When true, the "
            "stream adds `draft` events while the model is still writing a "
            "segment. The other events and the checks stay the same. "
            "Kept at top level so older servers ignore it safely."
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
            "SHA-256 revision of the companion knowledge database if this call's "
            "prompt includes any term candidate or background fact from that "
            "database, or null otherwise. When only background facts appear, "
            "`items` can be empty."
        ),
    )


PromptReferenceKind = Literal[
    "locked_term",
    "dictionary_reference",
    "domain_knowledge",
    "user_glossary",
    "memory_reference",
]


class PromptReferenceItemBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: PromptReferenceKind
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


class LocalizedTermMatchBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    zh: str = Field(description="Official Chinese surface.")
    en: str = Field(description="Official English surface.")
    ja: str | None = Field(
        description="Official Japanese surface, or null when the source does not localize this term."
    )
    ko: str | None = Field(
        description="Official Korean surface, or null when the source does not localize this term."
    )
    category: str = Field(description="Dictionary category of the matched term.")


class LocalizedTermsResponseBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    query: str = Field(description="The query after surrounding whitespace was stripped.")
    source_lang: LocalizedSourceLang = Field(
        description=(
            "Language the query was matched in, exactly as the caller stated it "
            "(`zh`, `en`, `ja` or `ko`). The script of the query never decides this."
        )
    )
    matches: list[LocalizedTermMatchBody] = Field(
        description=(
            "Exact matches in deterministic dictionary order, at most `limit`. "
            "Empty when nothing matches."
        )
    )
    request_id: str


class LocalizedTermCandidateMatchBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    zh: str = Field(description="Official Chinese surface.")
    en: str = Field(description="Official English surface.")
    ja: str | None = Field(
        description="Official Japanese surface, or null when the source does not localize this term."
    )
    ko: str | None = Field(
        description="Official Korean surface, or null when the source does not localize this term."
    )
    category: str = Field(description="Dictionary category of the matched term.")
    match_kind: LocalizedMatchKind = Field(
        description=(
            "Tier that produced this candidate, strongest first: `exact` for a "
            "normalized equality, `prefix` for a normalized prefix match, "
            "`contains` for a normalized substring match."
        )
    )


class LocalizedTermCandidatesResponseBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    query: str = Field(description="The query after surrounding whitespace was stripped.")
    source_lang: LocalizedSourceLang = Field(
        description=(
            "Language the query was matched in, exactly as the caller stated it "
            "(`zh`, `en`, `ja` or `ko`). The script of the query never decides this."
        )
    )
    matches: list[LocalizedTermCandidateMatchBody] = Field(
        description=(
            "Distinct meanings ordered exact, then prefix, then contains (each "
            "non-exact tier by source surface length and stable dictionary "
            "order), at most `limit`. Empty when nothing matches."
        )
    )
    request_id: str


class TermsResponseBody(BaseModel):
    query: str
    matches: list[TermMatchBody]
    request_id: str


class OfficialCollisionsRequestBody(BaseModel):
    """One direction and a bounded batch of source surfaces to check."""

    model_config = ConfigDict(extra="forbid")

    direction: Literal["en_to_zh", "zh_to_en"] = Field(
        description=(
            "Which side the sources are written in: `en_to_zh` for English "
            "sources matched against official Chinese, `zh_to_en` for the "
            "reverse."
        )
    )
    sources: list[str] = Field(
        min_length=1,
        max_length=OFFICIAL_COLLISION_MAX_SOURCES,
        description=(
            "Source surfaces to check. Blank entries are ignored, duplicates "
            "are checked once, and at most "
            f"{OFFICIAL_COLLISION_MAX_SOURCES} entries are accepted."
        ),
    )


class OfficialCollisionMatchBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source: str = Field(description="The source surface exactly as submitted, stripped.")
    zh: str = Field(description="Official Chinese surface of the matched term.")
    en: str = Field(description="Official English surface of the matched term.")
    direction: Literal["en", "zh"] = Field(
        description="The lookup side that matched: `en` or `zh`."
    )


class OfficialCollisionsResponseBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    direction: Literal["en_to_zh", "zh_to_en"]
    matches: list[OfficialCollisionMatchBody] = Field(
        description="Exact official terms for the submitted sources, in input order."
    )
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


# What `/readyz` answers per dependency, and nothing more: no path, no SQL, no
# credential detail, no free text. `dictionary` and `devices` are the two this
# process cannot serve a request without, so both gate the status code;
# `knowledge` is reported and does not gate, because the companion knowledge
# base is optional by design and its absence is the documented
# dictionary-only mode rather than a broken process.
GatingComponentState = Literal["ok", "unavailable"]
KnowledgeComponentState = Literal["ok", "degraded", "unconfigured"]


class ReadinessComponentsBody(BaseModel):
    dictionary: GatingComponentState
    devices: GatingComponentState
    knowledge: KnowledgeComponentState


class ReadyResponseBody(BaseModel):
    status: Literal["ready"]
    components: ReadinessComponentsBody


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
    "document-translation-v1",
    "hybrid-rag-v1",
    "knowledge-inspect-v1",
    "knowledge-retrieval-v1",
    "localized-terms-candidates-v1",
    "localized-terms-v1",
    "long-doc-ledger-v1",
    "long-text-translation-v1",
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
SemanticCategory = Literal[SEMANTIC_CATEGORIES]  # type: ignore[valid-type]
SemanticConfidence = Literal[SEMANTIC_CONFIDENCES]  # type: ignore[valid-type]
SemanticTermEffect = Literal[SEMANTIC_TERM_EFFECTS]  # type: ignore[valid-type]
_HEX64_PATTERN = r"^[0-9a-f]{64}$"
_ISSUE_HEX_PATTERN = r"^[0-9a-f]{32}$"


def _has_isolated_surrogate(text: str) -> bool:
    return any("\ud800" <= char <= "\udfff" for char in text)


def _has_control_nul(text: str) -> bool:
    return "\x00" in text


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


class UserGlossaryReferenceBody(BaseModel):
    """Non-binding local termbase entry (wuwaterm-termbase-v1, ADR 0021)."""

    model_config = ConfigDict(extra="forbid")
    id: str = Field(
        min_length=1,
        max_length=MAX_TERMBASE_ID_SCALARS,
        description="Client-local entry identifier (1..64 Unicode scalars).",
    )
    source: str = Field(
        min_length=1,
        max_length=MAX_TERMBASE_SOURCE_SCALARS,
        description="Source surface string (1..120 Unicode scalars).",
    )
    target: str = Field(
        min_length=1,
        max_length=MAX_TERMBASE_TARGET_SCALARS,
        description="Preferred target rendering (1..160 Unicode scalars).",
    )
    direction: Literal[TERMBASE_DIRECTIONS] = Field(  # type: ignore[valid-type]
        description="Target language direction (`en` or `zh`)."
    )
    kind: Literal[TERMBASE_KINDS] = Field(  # type: ignore[valid-type]
        description=(
            "Preference kind (`community_term`, `preferred_term`, or `do_not_translate`)."
        )
    )
    note: str = Field(
        default="",
        max_length=MAX_TERMBASE_NOTE_SCALARS,
        description="Optional short contextual note (0..160 Unicode scalars).",
    )

    @model_validator(mode="after")
    def validate_fields(self) -> "UserGlossaryReferenceBody":
        for field_name in ("id", "source", "target", "note"):
            value = getattr(self, field_name)
            if _has_isolated_surrogate(value) or _has_control_nul(value):
                raise ValueError(
                    f"user glossary {field_name} contains an isolated surrogate or NUL"
                )
        if not self.id.strip() or not self.source.strip() or not self.target.strip():
            raise ValueError("user glossary id, source, and target must not be blank")
        return self


class DocumentAnchorRenderingBody(BaseModel):
    """Read-only established (source, target) rendering pair for document consistency."""

    model_config = ConfigDict(extra="forbid")
    source: str = Field(
        min_length=1,
        max_length=MAX_DOCUMENT_ANCHOR_RENDERING_SIDE_SCALARS,
        description="Source surface established earlier in the document.",
    )
    target: str = Field(
        min_length=1,
        max_length=MAX_DOCUMENT_ANCHOR_RENDERING_SIDE_SCALARS,
        description="Established target rendering (read-only consistency hint).",
    )
    authority: Literal[RENDERING_AUTHORITIES] = Field(  # type: ignore[valid-type]
        default="auto",
        description=(
            "Who stands behind this rendering: `human` for one a translator "
            "confirmed, `auto` for one earlier model output established (the "
            "default, and what every pair sent before this field meant)."
        ),
    )

    @model_validator(mode="after")
    def validate_fields(self) -> "DocumentAnchorRenderingBody":
        for field_name in ("source", "target"):
            value = getattr(self, field_name)
            if _has_isolated_surrogate(value) or _has_control_nul(value):
                raise ValueError(
                    f"established_renderings {field_name} contains an isolated surrogate or NUL"
                )
        if not self.source.strip() or not self.target.strip():
            raise ValueError("established_renderings source and target must not be blank")
        return self


class DocumentAnchorEntityProfileBody(BaseModel):
    """One character's rendering, pronoun and form of address (long-doc-ledger-v1)."""

    model_config = ConfigDict(extra="forbid")
    name: str = Field(
        min_length=1,
        max_length=MAX_DOCUMENT_ANCHOR_ENTITY_SCALARS,
        description="Source-language name of the character (1..60 scalars).",
    )
    rendering: str = Field(
        default="",
        max_length=MAX_DOCUMENT_ANCHOR_RENDERING_SIDE_SCALARS,
        description=(
            "Target-language rendering the manuscript uses (0..60 scalars). "
            "Dropped from the prompt when an official term owns the surface; "
            "the pronoun and the address still render."
        ),
    )
    pronoun: Literal[ENTITY_PROFILE_PRONOUNS] = Field(  # type: ignore[valid-type]
        default="",
        description=(
            "Pronoun the manuscript uses for this character: `he`, `she`, "
            "`it`, `they`, or the empty string for not stated."
        ),
    )
    address: str = Field(
        default="",
        max_length=MAX_DOCUMENT_ANCHOR_PROFILE_ADDRESS_SCALARS,
        description="Form-of-address or honorific hint (0..24 scalars).",
    )

    @model_validator(mode="after")
    def validate_fields(self) -> "DocumentAnchorEntityProfileBody":
        for field_name in ("name", "rendering", "address"):
            value = getattr(self, field_name)
            if _has_isolated_surrogate(value) or _has_control_nul(value):
                raise ValueError(
                    f"entity_profiles {field_name} contains an isolated surrogate or NUL"
                )
        if not self.name.strip():
            raise ValueError("entity_profiles name must not be blank")
        # These fields are compared, deduplicated and rendered verbatim, so
        # surrounding whitespace makes two cards that look the same in a
        # manuscript two different people. Rejecting it here keeps the same
        # rule `EntityProfile` enforces, instead of letting the route raise a
        # 500 on a body the wire accepted.
        for field_name in ("name", "rendering", "address"):
            value = getattr(self, field_name)
            if value != value.strip():
                raise ValueError(
                    f"entity_profiles {field_name} must not have leading or trailing "
                    "whitespace"
                )
        return self


class DocumentAnchorBody(BaseModel):
    """Bounded read-only document background for one request (ADR 0021).

    Base budget: ``topic`` + ``section_heading`` (or ``section_path``) +
    ``active_entities`` <= 280 Unicode scalars. Total budget including
    ``established_renderings`` and ``entity_profiles`` <= 720 Unicode scalars.
    A body without the ``long-doc-ledger-v1`` fields is byte-identical to the
    one this model accepted before them.
    """

    model_config = ConfigDict(extra="forbid")
    topic: str = Field(
        default="",
        max_length=MAX_DOCUMENT_ANCHOR_TOPIC_SCALARS,
        description=(
            "Document title or topic (0..120 Unicode scalars; shares the 280-scalar "
            "base anchor budget with section_heading, section_path and active_entities)."
        ),
    )
    section_heading: str = Field(
        default="",
        max_length=MAX_DOCUMENT_ANCHOR_HEADING_SCALARS,
        description=(
            "Active Markdown section heading (0..120 Unicode scalars; shares the "
            "280-scalar base anchor budget with topic, section_path and "
            "active_entities). Ignored for rendering when `section_path` is set."
        ),
    )
    section_path: list[
        Annotated[str, Field(max_length=MAX_DOCUMENT_ANCHOR_HEADING_SCALARS)]
    ] = Field(
        default_factory=list,
        max_length=MAX_DOCUMENT_ANCHOR_PATH_LEVELS,
        description=(
            "long-doc-ledger-v1, optional. Heading breadcrumb from the top of the "
            "document down to this segment (at most 3 levels, 120 scalars in "
            "total, within the 280-scalar base anchor budget). Replaces "
            "`section_heading` when set; omitted keeps the pre-ledger behaviour."
        ),
    )
    active_entities: list[
        Annotated[str, Field(max_length=MAX_DOCUMENT_ANCHOR_ENTITY_SCALARS)]
    ] = Field(
        default_factory=list,
        max_length=MAX_DOCUMENT_ANCHOR_ENTITIES,
        description=(
            "Recently active entity mentions (at most 8 items, each <= 60 scalars; "
            "shares the 280-scalar base anchor budget with topic, section_heading "
            "and section_path, within the 720-scalar total anchor budget)."
        ),
    )
    established_renderings: list[DocumentAnchorRenderingBody] = Field(
        default_factory=list,
        max_length=MAX_DOCUMENT_ANCHOR_ESTABLISHED_RENDERINGS,
        description=(
            "Optional read-only established (source, target) renderings from earlier "
            "segments (at most 12 pairs, each side <= 60 scalars, one per source; "
            "shares the 720-scalar total anchor budget; never creates term locks). "
            "Send only the pairs this segment or the one before it needs."
        ),
    )
    entity_profiles: list[DocumentAnchorEntityProfileBody] = Field(
        default_factory=list,
        max_length=MAX_DOCUMENT_ANCHOR_ENTITY_PROFILES,
        description=(
            "long-doc-ledger-v1, optional. Character cards (at most 6 items, 180 "
            "scalars in total) carrying a name, a rendering, a pronoun and a form "
            "of address. Background for pronoun and address consistency only; "
            "never a term lock, and an official term always wins."
        ),
    )

    @model_validator(mode="after")
    def validate_bounds(self) -> "DocumentAnchorBody":
        for value in (
            self.topic,
            self.section_heading,
            *self.section_path,
            *self.active_entities,
        ):
            if _has_isolated_surrogate(value) or _has_control_nul(value):
                raise ValueError("document_anchor contains an isolated surrogate or NUL")
        if any(
            len(entity) > MAX_DOCUMENT_ANCHOR_ENTITY_SCALARS
            for entity in self.active_entities
        ):
            raise ValueError(
                f"document_anchor entity exceeds {MAX_DOCUMENT_ANCHOR_ENTITY_SCALARS} scalars"
            )
        if any(not level.strip() for level in self.section_path):
            raise ValueError("document_anchor section_path levels must not be blank")
        if sum(len(level) for level in self.section_path) > (
            MAX_DOCUMENT_ANCHOR_PATH_SCALARS
        ):
            raise ValueError(
                "document_anchor section_path exceeds "
                f"{MAX_DOCUMENT_ANCHOR_PATH_SCALARS} scalars in total"
            )
        base_scalars = (
            len(self.topic)
            + len(self.section_heading)
            + sum(len(level) for level in self.section_path)
            + sum(len(entity) for entity in self.active_entities)
        )
        if base_scalars > MAX_DOCUMENT_ANCHOR_BASE_SCALARS:
            raise ValueError(
                "document_anchor topic, section_heading, section_path, and "
                f"active_entities exceed {MAX_DOCUMENT_ANCHOR_BASE_SCALARS} scalars in total"
            )
        profile_scalars = sum(
            len(item.name) + len(item.rendering) + len(item.pronoun) + len(item.address)
            for item in self.entity_profiles
        )
        if profile_scalars > MAX_DOCUMENT_ANCHOR_ENTITY_PROFILE_SCALARS:
            raise ValueError(
                "document_anchor entity_profiles exceed "
                f"{MAX_DOCUMENT_ANCHOR_ENTITY_PROFILE_SCALARS} scalars in total"
            )
        total_scalars = (
            base_scalars
            + profile_scalars
            + sum(
                len(pair.source) + len(pair.target)
                for pair in self.established_renderings
            )
        )
        if total_scalars > MAX_DOCUMENT_ANCHOR_SCALARS:
            raise ValueError(
                f"document_anchor exceeds {MAX_DOCUMENT_ANCHOR_SCALARS} scalars in total"
            )
        return self


class MemoryReferenceBody(BaseModel):
    """Read-only confirmed translation-memory style reference (user-memory-context-v1)."""

    model_config = ConfigDict(extra="forbid")
    source: str = Field(
        min_length=1,
        max_length=MAX_MEMORY_REFERENCE_SIDE_SCALARS,
        description="Confirmed source segment text (1..400 Unicode scalars).",
    )
    target: str = Field(
        min_length=1,
        max_length=MAX_MEMORY_REFERENCE_SIDE_SCALARS,
        description="Confirmed target segment text (1..400 Unicode scalars).",
    )
    match_kind: Literal[MEMORY_REFERENCE_MATCH_KINDS] = Field(  # type: ignore[valid-type]
        description=(
            "How this confirmed memory pair matched the current segment "
            "(`similar`, `normalized`, or `masked`). Read-only style reference only."
        )
    )

    @model_validator(mode="after")
    def validate_fields(self) -> "MemoryReferenceBody":
        for field_name in ("source", "target"):
            value = getattr(self, field_name)
            if _has_isolated_surrogate(value) or _has_control_nul(value):
                raise ValueError(
                    f"memory reference {field_name} contains an isolated surrogate or NUL"
                )
        if not self.source.strip() or not self.target.strip():
            raise ValueError("memory reference source and target must not be blank")
        return self


class TranslationContextBody(BaseModel):
    """Read-only context, human precedents, and opt-in user memory/glossary references."""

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
    user_glossary_references: list[UserGlossaryReferenceBody] = Field(
        default_factory=list,
        max_length=MAX_USER_GLOSSARY_REFERENCES,
        description=(
            "user-memory-context-v1, opt-in. Non-binding local termbase entries "
            "(at most 16). Entries colliding with official dictionary terms are "
            "dropped before prompt rendering; never persisted or logged."
        ),
    )
    document_anchor: DocumentAnchorBody | None = Field(
        default=None,
        description=(
            "user-memory-context-v1, opt-in. Bounded read-only document background "
            "(topic, section heading or breadcrumb, active entities, optional "
            "established renderings and character profiles)."
        ),
    )
    memory_references: list[MemoryReferenceBody] = Field(
        default_factory=list,
        max_length=MAX_MEMORY_REFERENCES,
        description=(
            "user-memory-context-v1, opt-in. Bounded read-only confirmed translation "
            "memory examples (at most 3 items, <= 400 scalars/side). Style/phrasing "
            "reference only; official game terms strictly win; never skips the model."
        ),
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
    document_anchor = (
        None
        if body.document_anchor is None
        else DocumentAnchor(
            topic=body.document_anchor.topic,
            section_heading=body.document_anchor.section_heading,
            active_entities=tuple(body.document_anchor.active_entities),
            established_renderings=tuple(
                EstablishedRendering(
                    source=pair.source,
                    target=pair.target,
                    authority=pair.authority,
                )
                for pair in body.document_anchor.established_renderings
            ),
            section_path=tuple(body.document_anchor.section_path),
            entity_profiles=tuple(
                EntityProfile(
                    name=profile.name,
                    rendering=profile.rendering,
                    pronoun=profile.pronoun,
                    address=profile.address,
                )
                for profile in body.document_anchor.entity_profiles
            ),
        )
    )
    user_glossary = tuple(
        UserGlossaryReference(
            id=item.id,
            source=item.source,
            target=item.target,
            direction=item.direction,
            kind=item.kind,
            note=item.note,
        )
        for item in body.user_glossary_references
    )
    memory_references = tuple(
        MemoryReference(
            source=item.source,
            target=item.target,
            match_kind=item.match_kind,
        )
        for item in body.memory_references
    )
    return TranslationContext(
        before=before,
        precedents=_precedents(body.precedents),
        document_anchor=document_anchor,
        user_glossary_references=user_glossary,
        memory_references=memory_references,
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


def _cap(value: str, max_scalars: int, max_json_bytes: int) -> str:
    """The capped, non-empty-preserving form of ``value``; the flag is dropped."""
    return _cap_json_text(
        value, max_scalars=max_scalars, max_json_bytes=max_json_bytes
    )[0]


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
    # Field projection (provenance, match reasons, context caps, relation
    # caps) is the shared layer's job; this HTTP adapter only validates the
    # projected dict onto the wire models and then layers the 48 KiB staged
    # trim below on top.
    response = KnowledgeQueryResponseBody(
        **project_knowledge_query_result(result, request_id=request_id)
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
    provenance = response.source_provenance
    for field in (
        "source_profile",
        "source_commit",
        "source_game_version",
        "source_resource_version",
        "source_changelist",
    ):
        current = getattr(provenance, field)
        if current is not None:
            setattr(provenance, field, _cap(current, 96, 192))
    for hit in response.hits:
        hit.source_file = _cap(hit.source_file, 160, 256)
        hit.source_id = _cap(hit.source_id, 96, 128)
        hit.match_reason.matched_spans = hit.match_reason.matched_spans[
            :_KNOWLEDGE_MAX_SPANS_PER_HIT
        ]
        hit.match_reason.anchor_entity_ids = [
            _cap(aid, 96, 128)
            for aid in hit.match_reason.anchor_entity_ids[:_KNOWLEDGE_MAX_ANCHORS_PER_HIT]
        ]

    if _knowledge_response_wire_bytes(response) <= max_response_bytes:
        return response

    # Stage 4b (last-resort fallback for adversarial oversized legacy fields).
    for hit in response.hits:
        hit.entity_id = _cap(hit.entity_id, 96, 128)
        hit.source_surface = _cap(hit.source_surface, 120, 360)
        hit.zh = _cap(hit.zh, 120, 360)
        hit.en = _cap(hit.en, 200, 360)
        hit.entity_type = _cap(hit.entity_type, 48, 96)

    return response


# --------------------------------------------------------------------------
# Streaming translation SSE event contracts (translation-stream-v1)
# --------------------------------------------------------------------------


class TranslationStreamSegmentSpanBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    index: int = Field(ge=0)
    start: int = Field(
        ge=0,
        description="Half-open start offset in Unicode scalars into the source text.",
    )
    end: int = Field(
        ge=0,
        description="Half-open end offset in Unicode scalars into the source text.",
    )


class TranslationStreamStartEventBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_id: str
    protocol_version: Literal[1] = 1
    direction: Literal["en", "zh"]
    total_segments: int = Field(ge=1)
    segments: list[TranslationStreamSegmentSpanBody]


class TranslationStreamSegmentEventBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    index: int = Field(ge=0)
    start: int = Field(
        ge=0,
        description="Half-open start offset in Unicode scalars into the source text.",
    )
    end: int = Field(
        ge=0,
        description="Half-open end offset in Unicode scalars into the source text.",
    )
    text: str
    kind: Literal["noop", "exact", "fuzzy", "llm", "dictionary_fallback"]
    dictionary_miss: bool
    preview: Literal[True] = Field(
        default=True,
        description=(
            "Preview segment only. Clients must not auto-commit preview segments "
            "to translation memory until `event: complete` arrives."
        ),
    )


class TranslationStreamDraftEventBody(TranslationStreamSegmentSpanBody):
    text: str = Field(
        min_length=1,
        description=(
            "All finished sentences of this segment so far, unchecked. Replaces "
            "the previous draft of the segment; `segment` replaces it in turn."
        ),
    )


class TranslationStreamProgressEventBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    completed_segments: int = Field(ge=0)
    total_segments: int = Field(ge=1)
    stage: str


class TranslationStreamCompleteEventBody(TranslationResponseBody):
    """Terminal SSE event mirroring POST /v1/translations after full validation."""


class TranslationStreamErrorEventBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_id: str
    code: ErrorCode
    message: str
    completed_segments: int = Field(ge=0)
    retryable: bool


# --------------------------------------------------------------------------
# Zero-LLM contextual knowledge inspect (knowledge-inspect-v1)
# --------------------------------------------------------------------------

KNOWLEDGE_INSPECT_MAX_RESPONSE_BYTES = INSPECT_MAX_RESPONSE_BYTES


class KnowledgeInspectRequestBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    surface: str = Field(
        min_length=1,
        max_length=INSPECT_MAX_SURFACE_SCALARS,
        description="Surface form to inspect without calling any LLM (1..200 characters).",
    )
    direction: Literal["en", "zh"] | None = Field(
        default=None,
        description=(
            "Optional target direction (`en` for zh->en lookup, `zh` for en->zh "
            "lookup). Omit to inspect across available languages."
        ),
    )
    context_excerpt: str | None = Field(
        default=None,
        max_length=INSPECT_MAX_CONTEXT_EXCERPT_SCALARS,
        description="Optional surrounding context excerpt (at most 400 characters) used to rank examples.",
    )
    include_examples: bool = Field(
        default=True,
        description="Include official bilingual examples from parallel_text when available.",
    )
    limit: int = Field(
        default=INSPECT_DEFAULT_EXAMPLES,
        ge=INSPECT_MIN_EXAMPLES,
        le=INSPECT_MAX_EXAMPLES,
        description="Maximum number of official bilingual examples to return (1..5).",
    )

    @model_validator(mode="after")
    def validate_inspect_payload(self) -> "KnowledgeInspectRequestBody":
        if not self.surface.strip():
            raise ValueError("surface must not be blank")
        if _has_isolated_surrogate(self.surface) or _has_control_nul(self.surface):
            raise ValueError("surface contains an isolated surrogate or NUL")
        if self.context_excerpt is not None and (
            _has_isolated_surrogate(self.context_excerpt)
            or _has_control_nul(self.context_excerpt)
        ):
            raise ValueError("context_excerpt contains an isolated surrogate or NUL")
        return self


class InspectDictionaryMetaBody(BaseModel):
    model_config = ConfigDict(extra="forbid", from_attributes=True)
    revision: str = Field(pattern=_HEX64_PATTERN)
    schema_version: str | None
    source_commit: str | None
    source_game_version: str | None


class InspectOfficialMatchBody(BaseModel):
    model_config = ConfigDict(extra="forbid", from_attributes=True)
    zh: str
    en: str
    ja: str | None
    ko: str | None
    category: str
    dictionary: InspectDictionaryMetaBody


class InspectDossierRelationBody(BaseModel):
    model_config = ConfigDict(extra="forbid", from_attributes=True)
    relation_type: str
    target: str
    label_zh: str
    label_en: str


class InspectDossierBody(BaseModel):
    model_config = ConfigDict(extra="forbid", from_attributes=True)
    card_id: str
    entity_id: str
    entity_type: str
    field_role: str
    zh: str
    zh_hant: str
    en: str
    pronoun: str
    summary: str
    relations: list[InspectDossierRelationBody]


class InspectSenseBody(BaseModel):
    model_config = ConfigDict(extra="forbid", from_attributes=True)
    surface: str
    en_norm: str
    field_role: str
    key_family: str
    occurrence_count: int = Field(ge=0)
    is_multi_translation: bool
    is_multi_role: bool


class InspectPhraseBody(BaseModel):
    model_config = ConfigDict(extra="forbid", from_attributes=True)
    phrase_zh: str
    phrase_en: str
    support: int = Field(ge=0)
    dice: float
    pmi: float


class InspectRelationBody(BaseModel):
    model_config = ConfigDict(extra="forbid", from_attributes=True)
    relation_type: str
    direction: Literal["outgoing", "incoming"]
    related_entity_id: str
    related_zh: str
    related_en: str
    source_file: str


class InspectDialogueInfoBody(BaseModel):
    model_config = ConfigDict(extra="forbid", from_attributes=True)
    state_key: str
    speaker_zh: str | None = None
    speaker_en: str | None = None
    previous_zh: str | None = None
    previous_en: str | None = None
    following_zh: str | None = None
    following_en: str | None = None


class InspectExampleBody(BaseModel):
    model_config = ConfigDict(extra="forbid", from_attributes=True)
    text_key: str
    zh: str
    en: str
    match_kind: Literal["exact", "linked", "fts"]
    dialogue: InspectDialogueInfoBody | None = None


class KnowledgeInspectResponseBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_id: str
    surface: str
    provenance: KnowledgeProvenance | None = Field(
        description=(
            "Unified four-state provenance model. Core produces "
            "`official_confirmed`, `retrieval_candidate`, or "
            "`unrecorded_model`, or `null` when there is no exact official "
            "match and the companion knowledge base is unavailable. Clients "
            "may overlay the fourth state, `user_confirmed`, from local user "
            "confirmations."
        )
    )
    provenance_reason: str
    knowledge_status: KnowledgeInspectStatus = Field(
        description=(
            "Companion knowledge base status: `available` (with parallel corpus "
            "rows), `corpus_free` (KB loaded without parallel corpus rows), or "
            "`unavailable` (unconfigured, missing, mismatched, or unreadable)."
        )
    )
    knowledge_revision: str | None = Field(default=None, pattern=_HEX64_PATTERN)
    official: InspectOfficialMatchBody | None
    dossiers: list[InspectDossierBody]
    senses: list[InspectSenseBody]
    phrases: list[InspectPhraseBody]
    relations: list[InspectRelationBody]
    examples: list[InspectExampleBody]
    examples_available: bool
    truncated: bool = False
    truncated_reason: Literal["byte_limit"] | None = None


def _inspect_response_wire_bytes(body: KnowledgeInspectResponseBody) -> int:
    return len(
        json.dumps(
            body.model_dump(mode="json"),
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
        ).encode("utf-8")
    )


def _build_bounded_knowledge_inspect_response(
    request_id: str,
    result: KnowledgeInspectResult,
    *,
    max_response_bytes: int = KNOWLEDGE_INSPECT_MAX_RESPONSE_BYTES,
) -> KnowledgeInspectResponseBody:
    """Build a ``KnowledgeInspectResponseBody`` strictly bounded to 16 KiB UTF-8.

    Trims lists progressively from lowest priority upward and marks
    ``truncated=True`` with ``truncated_reason="byte_limit"`` whenever anything
    is removed.
    """
    response = KnowledgeInspectResponseBody(
        request_id=request_id,
        surface=result.surface,
        provenance=result.provenance,
        provenance_reason=result.provenance_reason,
        knowledge_status=result.knowledge_status,
        knowledge_revision=result.knowledge_revision,
        official=(
            InspectOfficialMatchBody.model_validate(
                result.official, from_attributes=True
            )
            if result.official is not None
            else None
        ),
        dossiers=[
            InspectDossierBody.model_validate(d, from_attributes=True)
            for d in result.dossiers
        ],
        senses=[
            InspectSenseBody.model_validate(s, from_attributes=True)
            for s in result.senses
        ],
        phrases=[
            InspectPhraseBody.model_validate(p, from_attributes=True)
            for p in result.phrases
        ],
        relations=[
            InspectRelationBody.model_validate(r, from_attributes=True)
            for r in result.relations
        ],
        examples=[
            InspectExampleBody.model_validate(ex, from_attributes=True)
            for ex in result.examples
        ],
        examples_available=result.examples_available,
        truncated=False,
        truncated_reason=None,
    )

    if _inspect_response_wire_bytes(response) <= max_response_bytes:
        return response

    response.truncated = True
    response.truncated_reason = "byte_limit"

    # Trim lower-priority collections progressively until within 16 KiB.
    for attr in ("examples", "relations", "phrases", "senses", "dossiers"):
        items = getattr(response, attr)
        while items and _inspect_response_wire_bytes(response) > max_response_bytes:
            items.pop()
        if _inspect_response_wire_bytes(response) <= max_response_bytes:
            return response

    if response.official is not None and _inspect_response_wire_bytes(response) > max_response_bytes:
        response.official.zh = _cap(response.official.zh, 120, 360)
        response.official.en = _cap(response.official.en, 200, 360)
        if response.official.ja is not None:
            response.official.ja = _cap(response.official.ja, 120, 360)
        if response.official.ko is not None:
            response.official.ko = _cap(response.official.ko, 120, 360)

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


# --------------------------------------------------------------------------
# Targeted review targets and repair preview (ADR 0024 stages 2-5)
# --------------------------------------------------------------------------

TargetedReviewReason = Literal[TARGETED_REVIEW_REASONS]  # type: ignore[valid-type]
TargetedReviewVersion = Literal["targeted-review-v1"]
TargetedRepairVersion = Literal["targeted-repair-v1"]


class TargetedReviewSegmentBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    segment_id: str | None = Field(
        default=None,
        pattern=r"^[A-Za-z0-9._:-]{1,128}$",
        description="Optional client label, echoed back. Unique within a request.",
    )
    source: str = Field(
        description="Source text of one paired segment. At most 2,000 Unicode scalars.",
        json_schema_extra={"maxLength": TARGETED_REVIEW_MAX_SIDE_SCALARS},
    )
    target: str = Field(
        description="The translation of that segment. At most 2,000 Unicode scalars.",
        json_schema_extra={"maxLength": TARGETED_REVIEW_MAX_SIDE_SCALARS},
    )


class TargetedReviewRequestBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    targets_version: TargetedReviewVersion
    direction: Literal["en", "zh"] = Field(
        description="Target language of every submitted translation."
    )
    segments: list[TargetedReviewSegmentBody] = Field(
        min_length=1,
        max_length=TARGETED_REVIEW_MAX_SEGMENTS,
        description=(
            "1 to 64 paired segments, at most 20,000 Unicode scalars across all"
            " sources and targets together."
        ),
    )

    @model_validator(mode="after")
    def validate_segments(self) -> "TargetedReviewRequestBody":
        labels = [item.segment_id for item in self.segments if item.segment_id is not None]
        if len(set(labels)) != len(labels):
            raise ValueError("segment_id is repeated")
        if any(
            _has_isolated_surrogate(item.source) or _has_isolated_surrogate(item.target)
            for item in self.segments
        ):
            raise ValueError("text contains an isolated surrogate")
        return self


class TargetedReviewTargetBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    index: int = Field(ge=0, description="Position of the segment in the request.")
    segment_id: str | None
    priority: int = Field(
        ge=1,
        description=(
            "1 for the reason that blocks a release, 5 for the weakest one; equal"
            " to 1 + the position of the first reason in `reasons` of the response."
        ),
    )
    reasons: list[TargetedReviewReason] = Field(
        min_length=1,
        description="Why this segment needs a look, most urgent first.",
    )


class TargetedReviewResponseBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_id: str
    targets_version: TargetedReviewVersion
    reasons: list[TargetedReviewReason] = Field(
        description="Every reason this server can report, most urgent first."
    )
    segments_checked: int = Field(ge=0, description="Segments examined; not the targets.")
    targets: list[TargetedReviewTargetBody] = Field(
        description="Only the segments that need a look, most urgent first."
    )


class TargetedRepairSpanBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    start: int = Field(
        description=(
            "Half-open start in Unicode scalars of the target as submitted, before"
            " any normalization."
        )
    )
    end: int = Field(description="Half-open end in Unicode scalars; at most 200 past start.")
    text: str = Field(
        description=(
            "The submitted target sliced at [start, end). A mismatch is refused"
            " rather than applied."
        )
    )


class TargetedRepairEditBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    target_span: TargetedRepairSpanBody
    replacement: str = Field(
        description=(
            "Text that takes the place of the span. At most 240 Unicode scalars;"
            " a longer one is `input_too_long` (422), not a schema error."
        ),
        json_schema_extra={"maxLength": TARGETED_REPAIR_MAX_REPLACEMENT_SCALARS},
    )


class TargetedRepairPreviewRequestBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    repair_version: TargetedRepairVersion
    segment_id: str | None = Field(
        default=None,
        pattern=r"^[A-Za-z0-9._:-]{1,128}$",
        description="Optional client label, echoed back.",
    )
    source: str = Field(
        description="Source text of the paired segment. At most 2,000 Unicode scalars.",
        json_schema_extra={"maxLength": TARGETED_REPAIR_MAX_SIDE_SCALARS},
    )
    target: str = Field(
        description="The translation to edit. At most 2,000 Unicode scalars.",
        json_schema_extra={"maxLength": TARGETED_REPAIR_MAX_SIDE_SCALARS},
    )
    direction: Literal["en", "zh"] = Field(
        description="Target language of the submitted translation."
    )
    edit: TargetedRepairEditBody

    @model_validator(mode="after")
    def reject_isolated_surrogates(self) -> "TargetedRepairPreviewRequestBody":
        texts = [self.source, self.target, self.edit.target_span.text, self.edit.replacement]
        if any(_has_isolated_surrogate(text) for text in texts):
            raise ValueError("text contains an isolated surrogate")
        return self


class TargetedRepairStructureDeltaBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    resolved_rules: list[StructureRuleId] = Field(
        description="Layer 1 rules the submitted target broke and the repaired one does not."
    )
    introduced_rules: list[StructureRuleId] = Field(
        description="Layer 1 rules the repair newly breaks; an empty list is required"
        " for `safe_to_apply`."
    )


class TargetedRepairPreviewResponseBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_id: str
    repair_version: TargetedRepairVersion
    segment_id: str | None
    repaired_target: str = Field(
        description=(
            "The target with the edit applied in memory. Nothing is stored or"
            " applied server-side; the client decides."
        )
    )
    target_revision_before: str = Field(pattern=_HEX64_PATTERN)
    target_revision_after: str = Field(pattern=_HEX64_PATTERN)
    term_effect: SemanticTermEffect
    structure_delta: TargetedRepairStructureDeltaBody
    attribution_cleared: bool = Field(
        description=(
            "True when the submitted target raised a number-attribution candidate"
            " and the repaired one does not."
        )
    )
    safe_to_apply: bool = Field(
        description=(
            "True only when the repair introduces no Layer 1 rule and does not"
            " break a verified official term."
        )
    )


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


# Document requests carry the manuscript, never a precomputed prompt context.
class _DocumentBody(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class DocumentRangeBody(_DocumentBody):
    """Half-open Unicode scalar offsets into the original source."""

    start: int
    end: int


class DocumentReferenceBody(_DocumentBody):
    kind: PromptReferenceKind
    source: str
    target: str


class DocumentDoneBody(DocumentRangeBody):
    target: str = ""
    origin: Literal["human", "machine"]
    baseline: str | None = None
    refs: list[DocumentReferenceBody] = Field(default_factory=list)


class DocumentChoiceBody(DocumentRangeBody):
    choice: Literal[SEMANTIC_PRECEDENT_CHOICES]  # type: ignore[valid-type]
    rendering: str | None = Field(
        default=None, min_length=1, max_length=SEMANTIC_MAX_PRECEDENT_RENDERING_SCALARS
    )

    @model_validator(mode="after")
    def validate_choice(self) -> "DocumentChoiceBody":
        if (self.choice == "not_a_term") != (self.rendering is None):
            raise ValueError("rendering is null exactly for not_a_term")
        if self.end - self.start > SEMANTIC_MAX_PRECEDENT_SURFACE_SCALARS:
            raise ValueError("choice surface is too long")
        return self


class DocumentExampleBody(MemoryReferenceBody, DocumentRangeBody):
    """Translation-memory hit with the editor paragraph's source range."""


class DocumentStructureBody(_DocumentBody):
    at: int = Field(ge=0)
    hint: str = Field(max_length=PROTECTED_MAX_VISIBLE_CONTEXT_SCALARS)


class DocumentTranslationRequest(_DocumentBody):
    """Resume by resubmitting the same scope with completed units in source order."""

    source: str = Field(max_length=200_000)
    to: Literal["en", "zh"] | None = None
    scope: list[DocumentRangeBody] | None = None
    done: list[DocumentDoneBody] = Field(default_factory=list)
    choices: list[DocumentChoiceBody] = Field(default_factory=list)
    profiles: list[DocumentAnchorEntityProfileBody] = Field(
        default_factory=list, max_length=MAX_DOCUMENT_ANCHOR_ENTITY_PROFILES
    )
    glossary: list[UserGlossaryReferenceBody] = Field(default_factory=list)
    examples: list[DocumentExampleBody] = Field(default_factory=list)
    structures: list[DocumentStructureBody] = Field(default_factory=list)
    fallback_to_plain: bool = False
    fallback: Literal["dictionary"] | None = None
    document_memory: bool = True
    retrieval_mode: Literal[KNOWLEDGE_RETRIEVAL_MODES] = "auto"  # type: ignore[valid-type]
    include_prompt_references: bool = False
    include_drafts: bool = False
    max_units: int | None = Field(default=None, ge=1)
    max_model_calls: int | None = Field(default=None, ge=1)

    @model_validator(mode="after")
    def validate_document(self) -> "DocumentTranslationRequest":
        if not self.source and not self.structures:
            raise ValueError("empty document")
        if self.structures and self.fallback:
            raise ValueError("dictionary fallback is unavailable for protected text")
        for spans in (self.choices, self.examples):
            if any(
                not 0 <= item.start < item.end <= len(self.source) for item in spans
            ):
                raise ValueError("invalid document reference range")
        if not self.document_memory and (
            self.choices
            or self.profiles
            or any(item.baseline is not None or item.refs for item in self.done)
        ):
            raise ValueError("document history requires document_memory")
        if self.profiles:
            DocumentAnchorBody(entity_profiles=self.profiles)
        return self

    def to_job(self) -> DocumentRequest:
        direction = self.to or resolve_translation_direction(self.source)
        return DocumentRequest(
            source=self.source,
            to_chinese=direction == "zh",
            scope=None
            if self.scope is None
            else tuple((s.start, s.end) for s in self.scope),
            done=tuple(
                Done(
                    item.start,
                    item.end,
                    item.target,
                    item.origin,
                    item.baseline,
                    tuple((ref.kind, ref.source, ref.target) for ref in item.refs),
                )
                for item in self.done
            ),
            choices=tuple(Choice(**item.model_dump()) for item in self.choices),
            profiles=tuple(
                EntityProfile(**item.model_dump()) for item in self.profiles
            ),
            glossary=tuple(
                UserGlossaryReference(**item.model_dump()) for item in self.glossary
            ),
            examples=tuple(Example(**item.model_dump()) for item in self.examples),
            structures=tuple(DocumentStructure(s.at, s.hint) for s in self.structures),
            fallback_to_plain=self.fallback_to_plain,
            fallback_to_dictionary=self.fallback == "dictionary",
            document_memory=self.document_memory,
            retrieval_mode=self.retrieval_mode,
            include_prompt_references=self.include_prompt_references,
            include_drafts=self.include_drafts,
            max_units=self.max_units,
        )


class DocumentStartEventBody(_DocumentBody):
    request_id: str
    direction: Literal["en", "zh"]
    units: int = Field(ge=0)
    remaining: int = Field(ge=0)


class DocumentUnitEventBody(DocumentRangeBody):
    core_start: int
    core_end: int


class DocumentDraftEventBody(_DocumentBody):
    start: int
    text: str


class DocumentPartBody(_DocumentBody):
    index: int
    lo: int
    hi: int
    text: str


class DocumentSegmentEventBody(DocumentUnitEventBody):
    text: str
    kind: Literal["noop", "exact", "fuzzy", "llm", "dictionary_fallback"]
    parts: list[DocumentPartBody] | None = None
    prompt_references: PromptReferencesBody | None = None
    dictionary_miss: bool


class DocumentUsageBody(_DocumentBody):
    model_calls: int = Field(ge=0)


class DocumentCompleteEventBody(_DocumentBody):
    status: Literal["done", "partial"]
    reason: Literal["unit_limit", "time_limit", "rate_limited", "call_limit"] | None = (
        None
    )
    retry_after: float | None = Field(default=None, ge=0)
    usage: DocumentUsageBody


class DocumentErrorEventBody(_DocumentBody):
    request_id: str
    code: ErrorCode
    message: str
    retryable: bool
    retry_after: float | None = Field(default=None, ge=0)
    usage: DocumentUsageBody


DOCUMENT_EVENT_MODELS: dict[str, type[BaseModel]] = {
    "start": DocumentStartEventBody,
    "unit": DocumentUnitEventBody,
    "draft": DocumentDraftEventBody,
    "segment": DocumentSegmentEventBody,
    "complete": DocumentCompleteEventBody,
    "error": DocumentErrorEventBody,
}


class DocumentErrorDetailBody(_DocumentBody):
    code: Literal["done_misaligned", "invalid_request", "input_too_long"]
    message: str


class DocumentErrorResponseBody(_DocumentBody):
    error: DocumentErrorDetailBody
    request_id: str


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


LocalizedTermsErrorCode = Literal[
    "unauthorized",
    "forbidden",
    "rate_limited",
    "payload_too_large",
    "invalid_request",
    "input_too_long",
    "llm_unavailable",
    "llm_budget_exhausted",
    "localized_terms_unavailable",
    "internal",
]


class LocalizedTermsErrorDetailBody(BaseModel):
    code: LocalizedTermsErrorCode = Field(
        description="Enumerated failure classification for /v1/terms/localized."
    )
    message: str = Field(description="Short operator-facing text.")


class LocalizedTermsErrorResponseBody(BaseModel):
    error: LocalizedTermsErrorDetailBody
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

LOCALIZED_TERMS_ERROR_RESPONSES: dict[int | str, dict[str, Any]] = {
    **ERROR_RESPONSES,
    503: {
        "model": LocalizedTermsErrorResponseBody,
        "description": (
            "The mounted dictionary has no readable localized term data "
            "(`localized_terms_unavailable`) or a credential-store dependency is "
            "temporarily unavailable (`internal`). Retryable once the server "
            "serves a schema-3 dictionary."
        ),
    },
}
