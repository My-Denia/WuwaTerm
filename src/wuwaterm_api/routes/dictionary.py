"""Meta-scoped reads over the dictionary and the companion knowledge base.

Every endpoint here needs the ``meta`` scope and reads a published projection of
the term service: ranked candidates, service provenance, the cryptographic
dictionary identity, the capability list, and the optional knowledge-base
retrieval. Nothing here calls a model, stores anything, or changes state, so the
only budget any of them touches is a per-device request window.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse

from wuwaterm.application import (
    CAPABILITY_HYBRID_RAG,
    ERROR_INVALID_REQUEST,
    ERROR_KNOWLEDGE_UNAVAILABLE,
    ERROR_LOCALIZED_TERMS_UNAVAILABLE,
    LOCALIZED_SOURCE_LANGS,
    PROTECTED_MAX_STRUCTURES,
    TERM_MATCH_LIMIT,
    KnowledgeUnavailableError,
    LocalizedMatchMode,
    LocalizedSourceLang,
    LocalizedTermCandidateMatch,
    LocalizedTermMatch,
    LocalizedTermsUnavailableError,
    dictionary_identity,
    inspect_knowledge,
    llm_configured,
    lookup_localized_term_candidates,
    lookup_localized_terms,
    lookup_official_collisions,
    lookup_terms,
    query_domain_knowledge,
    service_metadata,
)
from wuwaterm.logging_utils import redact_id
from wuwaterm.translation_policy import LLM_INPUT_CHAR_LIMIT

from .. import API_VERSION, TERM_QUERY_MAX_LENGTH
from ..auth import SCOPE_META, Device
from ..dependencies import (
    META_FEATURE_CAPABILITIES,
    META_FEATURES_HEADER,
    PROTOCOL_VERSION,
    PROTOCOL_VERSION_HEADER,
    active_device_window,
    capabilities_device,
    core_services,
    current_capabilities,
    meta_features,
    require_scope,
)
from ..errors import ApiError
from ..request_record import request_id
from ..schemas import (
    ERROR_RESPONSES,
    KNOWLEDGE_ERROR_RESPONSES,
    LOCALIZED_TERMS_ERROR_RESPONSES,
    CapabilitiesResponseBody,
    DictionaryIdentityResponseBody,
    KnowledgeInspectRequestBody,
    KnowledgeInspectResponseBody,
    KnowledgeQueryRequestBody,
    KnowledgeQueryResponseBody,
    LocalizedTermCandidateMatchBody,
    LocalizedTermCandidatesResponseBody,
    LocalizedTermMatchBody,
    LocalizedTermsResponseBody,
    MetaResponseBody,
    OfficialCollisionMatchBody,
    OfficialCollisionsRequestBody,
    OfficialCollisionsResponseBody,
    TermMatchBody,
    TermsResponseBody,
    _build_bounded_knowledge_inspect_response,
    _build_bounded_knowledge_query_response,
)


LOGGER = logging.getLogger("wuwaterm_api")

router = APIRouter(prefix=f"/{API_VERSION}")


@router.get(
    "/terms",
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
        lookup_terms, core_services(request).term_service, query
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
        request_id=request_id(request),
    )


@router.get(
    "/terms/localized",
    response_model=LocalizedTermsResponseBody | LocalizedTermCandidatesResponseBody,
    tags=["dictionary"],
    responses=LOCALIZED_TERMS_ERROR_RESPONSES,
)
async def read_localized_terms(
    request: Request,
    device: Annotated[Device, Depends(require_scope(SCOPE_META))],
    q: str = Query(
        description=(
            "Surface to look up, typed in source_lang. Clients should send at "
            "most 200 characters. The server strips surrounding whitespace "
            "before its authoritative limit check."
        ),
    ),
    source_lang: LocalizedSourceLang = Query(
        description=(
            "Language q is written in: zh, en, ja or ko. Required, because the "
            "script of a query cannot decide it (a kanji name is also valid "
            "Chinese)."
        ),
    ),
    limit: int = Query(
        default=TERM_MATCH_LIMIT,
        ge=1,
        le=TERM_MATCH_LIMIT,
        description=(
            "Maximum matches to return (1..5, the same ceiling GET /v1/terms "
            "answers with)."
        ),
    ),
    match: LocalizedMatchMode = Query(
        default="exact",
        description=(
            "Matching mode. `exact` (default) keeps the original contract: only "
            "normalized equality, and each match is {zh, en, ja, ko, category}. "
            "`candidates` (localized-terms-candidates-v1) also returns normalized "
            "prefix and substring matches, ordered exact, prefix, contains, with a "
            "required match_kind on every match."
        ),
    ),
) -> LocalizedTermsResponseBody | LocalizedTermCandidatesResponseBody:
    """Cross-language term lookup (`localized-terms-v1`).

    Needs the `meta` scope like the other dictionary reads. With the default
    `match=exact` every match carries the official Chinese, English, Japanese
    and Korean surfaces the term has (`null` for a language the source does not
    localize). `match=candidates` widens the same query to prefix and substring
    matches without any schema upgrade, and the endpoint answers `503
    localized_terms_unavailable` when the mounted dictionary was built before
    schema 3 or carries no localized data.
    """
    query = q.strip()
    if not query:
        raise ApiError(ERROR_INVALID_REQUEST, "query parameter q is required")
    if len(query) > TERM_QUERY_MAX_LENGTH:
        raise ApiError(ERROR_INVALID_REQUEST, "query parameter q is too long")
    # Both lookups run inside the guard; building the response bodies stays
    # outside it, so a pydantic ValidationError (a ValueError subclass) is
    # never misreported as a bad source_lang.
    candidates: list[LocalizedTermCandidateMatch] = []
    matches: list[LocalizedTermMatch] = []
    try:
        if match == "candidates":
            candidates = await asyncio.to_thread(
                lookup_localized_term_candidates,
                core_services(request).term_service,
                query,
                source_lang=source_lang,
                limit=limit,
            )
        else:
            matches = await asyncio.to_thread(
                lookup_localized_terms,
                core_services(request).term_service,
                query,
                source_lang=source_lang,
                limit=limit,
            )
    except LocalizedTermsUnavailableError:
        raise ApiError(ERROR_LOCALIZED_TERMS_UNAVAILABLE)
    except ValueError:
        # The wire model already restricts source_lang; this only guards a
        # direct call path that bypassed the enum.
        raise ApiError(
            ERROR_INVALID_REQUEST,
            "query parameter source_lang must be one of "
            + ", ".join(LOCALIZED_SOURCE_LANGS),
        )
    if match == "candidates":
        return LocalizedTermCandidatesResponseBody(
            query=query,
            source_lang=source_lang,
            matches=[
                LocalizedTermCandidateMatchBody(
                    zh=candidate.zh,
                    en=candidate.en,
                    ja=candidate.ja,
                    ko=candidate.ko,
                    category=candidate.category,
                    match_kind=candidate.match_kind,
                )
                for candidate in candidates
            ],
            request_id=request_id(request),
        )
    return LocalizedTermsResponseBody(
        query=query,
        source_lang=source_lang,
        matches=[
            LocalizedTermMatchBody(
                zh=entry.zh,
                en=entry.en,
                ja=entry.ja,
                ko=entry.ko,
                category=entry.category,
            )
            for entry in matches
        ],
        request_id=request_id(request),
    )


@router.post(
    "/terms/official-collisions",
    response_model=OfficialCollisionsResponseBody,
    tags=["dictionary"],
    responses=ERROR_RESPONSES,
)
async def read_official_collisions(
    request: Request,
    body: OfficialCollisionsRequestBody,
    device: Annotated[Device, Depends(require_scope(SCOPE_META))],
) -> OfficialCollisionsResponseBody:
    """Exact official terms for a batch of source surfaces (`official-term-collisions-v1`).

    Same scope and per-device window as `GET /v1/terms`. The answer keeps the
    input order, ignores blank and duplicate sources, and is empty for a source
    with no exact official term on the requested side.
    """
    direction = "en" if body.direction == "en_to_zh" else "zh"
    hits = await asyncio.to_thread(
        lookup_official_collisions,
        core_services(request).term_service,
        [(source, direction) for source in body.sources],
    )
    return OfficialCollisionsResponseBody(
        direction=body.direction,
        matches=[
            OfficialCollisionMatchBody(
                source=hit.source, zh=hit.zh, en=hit.en, direction=hit.direction
            )
            for hit in hits
        ],
        request_id=request_id(request),
    )


@router.get(
    "/meta",
    response_model=MetaResponseBody,
    tags=["dictionary"],
    responses=ERROR_RESPONSES,
)
async def read_meta(
    request: Request,
    device: Annotated[Device, Depends(require_scope(SCOPE_META))],
) -> JSONResponse:
    """Service and data provenance. No paths, no secrets, no chat ids."""
    features = meta_features(request)
    meta = await asyncio.to_thread(service_metadata, core_services(request).term_service)
    payload: dict[str, Any] = {
        "service_version": request.app.version,
        "api_version": API_VERSION,
        "schema_version": meta.schema_version,
        "source_profile": meta.source_profile,
        "source_commit": meta.source_commit,
        "source_game_version": meta.source_game_version,
        "source_resource_version": meta.source_resource_version,
        "source_changelist": meta.source_changelist,
        "term_count": meta.term_count,
        "llm_configured": llm_configured(
            llm_config=core_services(request).llm_config
        ),
        "request_id": request_id(request),
    }
    headers: dict[str, str] = {PROTOCOL_VERSION_HEADER: PROTOCOL_VERSION}
    if META_FEATURE_CAPABILITIES in features:
        caps = await asyncio.to_thread(current_capabilities, core_services(request))
        payload["protocol_version"] = int(PROTOCOL_VERSION)
        payload["capabilities"] = list(caps)
        payload["limits"] = {
            "translation_max_chars": LLM_INPUT_CHAR_LIMIT,
            "long_text_max_chars": request.app.state.settings.long_text_input_limit,
            "protected_max_structures": PROTECTED_MAX_STRUCTURES,
        }
        headers[META_FEATURES_HEADER] = ",".join(sorted(features))
    return JSONResponse(content=payload, headers=headers)


@router.get(
    "/dictionary",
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
        dictionary_identity, core_services(request).term_service
    )
    return DictionaryIdentityResponseBody(
        revision=identity.revision,
        schema_version=identity.schema_version,
        source_commit=identity.source_commit,
        source_game_version=identity.source_game_version,
        term_count=identity.term_count,
        request_id=request_id(request),
    )


@router.get(
    "/capabilities",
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
    caps = await asyncio.to_thread(current_capabilities, core_services(request))
    return JSONResponse(
        content={
            "api_version": API_VERSION,
            "capabilities": list(caps),
            "request_id": request_id(request),
        },
        headers={PROTOCOL_VERSION_HEADER: PROTOCOL_VERSION},
    )


@router.post(
    "/knowledge/query",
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
    async with active_device_window(request, device):
        try:
            result = await asyncio.to_thread(
                query_domain_knowledge,
                core_services(request).term_service,
                core_services(request).knowledge_runtime,
                body.query,
                top_k=body.top_k,
                mode=body.mode,
                categories=body.categories,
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
            request_id(request),
        )
    return _build_bounded_knowledge_query_response(request_id(request), result)


@router.post(
    "/knowledge/inspect",
    response_model=KnowledgeInspectResponseBody,
    tags=["knowledge"],
    responses=ERROR_RESPONSES,
)
async def create_knowledge_inspect(
    request: Request,
    body: KnowledgeInspectRequestBody,
    device: Annotated[Device, Depends(require_scope(SCOPE_META))],
) -> KnowledgeInspectResponseBody:
    """Zero-LLM contextual inspection over terms.db and companion knowledge.db (`knowledge-inspect-v1`).

    Requires the `meta` scope. Uses only indexed SQLite lookups with no extra
    in-memory caches and gracefully returns `200 OK` with `examples: []`,
    `examples_available: false`, and `knowledge_status: "corpus_free"` or
    `"unavailable"` when the companion knowledge base lacks a corpus or is not
    installed.
    """
    async with active_device_window(request, device):
        try:
            result = await asyncio.to_thread(
                inspect_knowledge,
                core_services(request).term_service,
                core_services(request).knowledge_runtime,
                body.surface,
                direction=body.direction,
                context_excerpt=body.context_excerpt,
                include_examples=body.include_examples,
                limit=body.limit,
            )
        except ValueError as exc:
            raise ApiError(ERROR_INVALID_REQUEST, str(exc))
        LOGGER.info(
            "knowledge inspect device=%s status=%s provenance=%s examples=%s request_id=%s",
            redact_id(device.device_id),
            result.knowledge_status,
            result.provenance or "none",
            len(result.examples),
            request_id(request),
        )
    return _build_bounded_knowledge_inspect_response(request_id(request), result)
