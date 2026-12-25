"""Every endpoint that judges a source/target pair, under one published tag.

Five routes: the deterministic pair review, the model-backed semantic review,
the deterministic structure check, and the two stateless stages of ADR 0024 —
which segments deserve a second look (`targeted-review-v1`) and what one bounded
edit would change (`targeted-repair-v1`). They share a scope, a per-device
window and a versioned response contract; only the semantic review spends a
model call, and nothing here stores anything.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Annotated

from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import JSONResponse

from wuwaterm.application import (
    ERROR_INPUT_TOO_LONG,
    ERROR_INVALID_REQUEST,
    REVIEW_DENSE_MAX_FINDINGS,
    REVIEW_FEATURE_AMBIGUOUS_MENTION,
    REVIEW_MAX_FINDINGS,
    SEMANTIC_MAX_SIDE_SCALARS,
    SEMANTIC_REVIEW_VERSION,
    STRUCTURE_CHECK_MAX_SIDE_SCALARS,
    STRUCTURE_CHECK_MAX_TOTAL_SCALARS,
    STRUCTURE_CHECKS,
    TARGETED_REPAIR_MAX_SIDE_SCALARS,
    TARGETED_REPAIR_VERSION,
    TARGETED_REVIEW_MAX_SIDE_SCALARS,
    TARGETED_REVIEW_MAX_TOTAL_SCALARS,
    TARGETED_REVIEW_REASONS,
    TARGETED_REVIEW_VERSION,
    ContextBefore,
    RepairEdit,
    ReviewRequestError,
    SemanticReviewJob,
    StructureCheckSegment,
    TargetedReviewSegment,
    check_structure,
    preview_targeted_repair,
    project_review_report,
    review_pair,
    select_review_targets,
    semantic_review_async,
)
from wuwaterm.logging_utils import redact_id
from wuwaterm.request_trace import (
    STAGE_PREPARE_TERMS,
    direction_from_target,
    set_direction,
    set_stage,
)

from .. import API_VERSION
from ..auth import SCOPE_TRANSLATE, Device
from ..dependencies import (
    REVIEW_FEATURE_DENSE,
    REVIEW_FEATURE_REASON,
    active_device_window,
    core_services,
    device_llm_guard,
    finish_llm_stage,
    raise_if_llm_error,
    require_scope,
    review_features,
)
from ..errors import ApiError
from ..request_record import request_id
from ..schemas import (
    ERROR_RESPONSES,
    ReviewRequestBody,
    ReviewResponseBody,
    SemanticReviewRequestBody,
    SemanticReviewResponseBody,
    StructureCheckRequestBody,
    StructureCheckResponseBody,
    StructureFindingBody,
    StructureLayoutBody,
    StructureSegmentResultBody,
    TRANSLATION_ERROR_RESPONSES,
    TargetedRepairPreviewRequestBody,
    TargetedRepairPreviewResponseBody,
    TargetedRepairStructureDeltaBody,
    TargetedReviewRequestBody,
    TargetedReviewResponseBody,
    TargetedReviewTargetBody,
    _precedents,
    _structure_span,
)


LOGGER = logging.getLogger("wuwaterm_api")

router = APIRouter(prefix=f"/{API_VERSION}")


@router.post(
    "/reviews",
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
    async with active_device_window(request, device):
        matcher_basis = request.headers.get("X-WuwaTerm-Matcher-Basis")
        use_matcher_basis = body.review_version == "review-v2" and matcher_basis == "1"
        if body.review_version == "review-v2" and matcher_basis not in (None, "1"):
            raise ApiError(
                ERROR_INVALID_REQUEST, "matcher basis capability is not valid"
            )
        features = review_features(request, body.review_version)
        resolutions = [
            {"mention_id": d["mention_id"], "choice": d["choice"]}
            if (d := item.model_dump()).get("choice") == "not_a_term"
            else d
            for item in (body.resolutions or ())
        ]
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
                core_services(request).term_service,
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
            request_id(request),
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
            request_id(request),
        )
    headers = (
        {"X-WuwaTerm-Review-Features": ",".join(sorted(features))}
        if features
        else None
    )
    return JSONResponse(content=projected, headers=headers)


@router.post(
    "/semantic-reviews",
    response_model=SemanticReviewResponseBody,
    tags=["review"],
    responses=TRANSLATION_ERROR_RESPONSES,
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
    async with active_device_window(request, device):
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
        set_direction(direction_from_target(body.direction))
        set_stage(STAGE_PREPARE_TERMS)
        outcome = await semantic_review_async(
            core_services(request).term_service,
            core_services(request).translator,
            job,
            request_id=request_id(request),
            before_llm_call=device_llm_guard(request, device),
            offload=asyncio.to_thread,
        )
        await finish_llm_stage(outcome, is_error=outcome.error_code is not None)
        LOGGER.info(
            "semantic review device=%s source_len=%s target_len=%s status=%s"
            " issues=%s dropped_unanchored=%s error=%s review_version=%s"
            " request_id=%s",
            redact_id(device.device_id), len(body.source), len(body.target),
            outcome.status or "-", outcome.issue_count, outcome.dropped_unanchored,
            outcome.error_code or "-", SEMANTIC_REVIEW_VERSION, request_id(request),
        )
        if outcome.error_code is not None or outcome.data is None:
            raise_if_llm_error(request, outcome, outcome.error_code)
    return Response(content=outcome.data, media_type="application/json")


@router.post(
    "/structure-checks",
    response_model=StructureCheckResponseBody,
    tags=["review"],
    responses=ERROR_RESPONSES,
)
async def create_structure_check(
    request: Request,
    body: StructureCheckRequestBody,
    device: Annotated[
        Device, Depends(require_scope(SCOPE_TRANSLATE, dictionary_backed=False))
    ],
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
    async with active_device_window(request, device):
        results = await asyncio.to_thread(
            check_structure,
            tuple(
                StructureCheckSegment(
                    segment_id=item.segment_id, source=item.source, target=item.target
                )
                for item in body.segments
            ),
        )
        LOGGER.info(
            "structure check device=%s segments=%s scalars=%s findings=%s"
            " omitted=%s request_id=%s",
            redact_id(device.device_id), len(results), total,
            sum(len(result.findings) for result in results),
            sum(result.omitted_findings for result in results),
            request_id(request),
        )
    return StructureCheckResponseBody(
        request_id=request_id(request),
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


@router.post(
    "/reviews/targets",
    response_model=TargetedReviewResponseBody,
    tags=["review"],
    responses=ERROR_RESPONSES,
)
async def create_review_targets(
    request: Request,
    body: TargetedReviewRequestBody,
    device: Annotated[Device, Depends(require_scope(SCOPE_TRANSLATE))],
) -> TargetedReviewResponseBody:
    """Which segments deserve a second look, and why (targeted-review-v1).

    Stage 2 of ADR 0024, deterministic and stateless: no model is called,
    nothing is stored, and the same segments always select the same
    targets. Each segment is read once by the Layer 1 checks, once by
    review-v2 under one shared dictionary snapshot, and once by the
    attribution/polarity/length readers; a segment with none of those
    signals is not returned at all.

    1 to 64 segments; each side at most 2,000 Unicode scalars and 20,000
    across all sides, otherwise `input_too_long` (422). Any other
    malformed body, a repeated `segment_id` or an isolated surrogate is
    `invalid_request` (400). Targets are ordered by `priority` and then by
    request position, and `reasons` is the fixed vocabulary this server
    reports, most urgent first. Listed in `GET /v1/capabilities` as
    `targeted-review-v1`; counted against the same per-device limit as
    `/v1/reviews`.
    """
    total = 0
    for segment in body.segments:
        for name, text in (("source", segment.source), ("target", segment.target)):
            if len(text) > TARGETED_REVIEW_MAX_SIDE_SCALARS:
                raise ApiError(
                    ERROR_INPUT_TOO_LONG,
                    f"{name} exceeds {TARGETED_REVIEW_MAX_SIDE_SCALARS}"
                    " Unicode scalars",
                )
            total += len(text)
    if total > TARGETED_REVIEW_MAX_TOTAL_SCALARS:
        raise ApiError(
            ERROR_INPUT_TOO_LONG,
            f"segments exceed {TARGETED_REVIEW_MAX_TOTAL_SCALARS} Unicode scalars"
            " in total",
        )
    async with active_device_window(request, device):
        targets = await asyncio.to_thread(
            select_review_targets,
            core_services(request).term_service,
            tuple(
                TargetedReviewSegment(
                    segment_id=item.segment_id,
                    source=item.source,
                    target=item.target,
                )
                for item in body.segments
            ),
            body.direction,
        )
        LOGGER.info(
            "targeted review device=%s segments=%s targets=%s request_id=%s",
            redact_id(device.device_id),
            len(body.segments),
            len(targets),
            request_id(request),
        )
    return TargetedReviewResponseBody(
        request_id=request_id(request),
        targets_version=TARGETED_REVIEW_VERSION,
        reasons=list(TARGETED_REVIEW_REASONS),
        segments_checked=len(body.segments),
        targets=[
            TargetedReviewTargetBody(
                index=target.index,
                segment_id=target.segment_id,
                priority=target.priority,
                reasons=list(target.reasons),
            )
            for target in targets
        ],
    )


@router.post(
    "/reviews/repair-preview",
    response_model=TargetedRepairPreviewResponseBody,
    tags=["review"],
    responses=ERROR_RESPONSES,
)
async def create_repair_preview(
    request: Request,
    body: TargetedRepairPreviewRequestBody,
    device: Annotated[Device, Depends(require_scope(SCOPE_TRANSLATE))],
) -> TargetedRepairPreviewResponseBody:
    """What one bounded edit would do, before anyone applies it
    (targeted-repair-v1).

    Stages 4 and 5 of ADR 0024, deterministic and stateless: no model is
    called, nothing is stored, and nothing is applied server-side. The edit
    replaces `target_span` of the submitted target with `replacement` in
    memory and the same segment is rechecked: review-v2's `term_effect`,
    the Layer 1 rules the edit resolves and introduces, and whether a
    number-attribution candidate is gone. `safe_to_apply` is true only when
    the repair introduces no Layer 1 rule and does not break a verified
    official term.

    The span must describe the submitted target exactly: `0 <= start <=
    end <= len(target)` and `target[start:end] == text`, at most 200
    scalars, with a replacement of at most 240. A span that does not match
    answers `invalid_request` (422) rather than editing the wrong
    characters, an exceeded limit answers `input_too_long` (422), and a
    repaired target past 2,000 scalars is refused the same way. Listed in
    `GET /v1/capabilities` as `targeted-repair-v1`; counted against the same
    per-device limit as `/v1/reviews`.
    """
    for name, text in (("source", body.source), ("target", body.target)):
        if len(text) > TARGETED_REPAIR_MAX_SIDE_SCALARS:
            raise ApiError(
                ERROR_INPUT_TOO_LONG,
                f"{name} exceeds {TARGETED_REPAIR_MAX_SIDE_SCALARS} Unicode scalars",
            )
    async with active_device_window(request, device):
        try:
            preview = await asyncio.to_thread(
                preview_targeted_repair,
                core_services(request).term_service,
                body.source,
                body.target,
                body.direction,
                RepairEdit(
                    start=body.edit.target_span.start,
                    end=body.edit.target_span.end,
                    text=body.edit.target_span.text,
                    replacement=body.edit.replacement,
                ),
            )
        except ReviewRequestError as exc:
            # Both refusals are "input rejected" (422): the code says which
            # one, and neither is a malformed body the schema could catch.
            raise ApiError(exc.code, exc.message, status_code=422)
        LOGGER.info(
            "repair preview device=%s span=%s effect=%s resolved=%s"
            " introduced=%s safe=%s request_id=%s",
            redact_id(device.device_id),
            body.edit.target_span.end - body.edit.target_span.start,
            preview.term_effect,
            len(preview.resolved_rules),
            len(preview.introduced_rules),
            preview.safe_to_apply,
            request_id(request),
        )
    return TargetedRepairPreviewResponseBody(
        request_id=request_id(request),
        repair_version=TARGETED_REPAIR_VERSION,
        segment_id=body.segment_id,
        repaired_target=preview.repaired_target,
        target_revision_before=preview.target_revision_before,
        target_revision_after=preview.target_revision_after,
        term_effect=preview.term_effect,
        structure_delta=TargetedRepairStructureDeltaBody(
            resolved_rules=list(preview.resolved_rules),
            introduced_rules=list(preview.introduced_rules),
        ),
        attribution_cleared=preview.attribution_cleared,
        safe_to_apply=preview.safe_to_apply,
    )
