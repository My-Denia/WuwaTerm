"""The process surface: liveness, readiness, the credential probe and scrape.

These endpoints answer questions about *this process* rather than about a
translation, and they share one property: none of them spends the business call
budget. ``/healthz`` and ``/readyz`` answer a supervisor without any credential,
the scrape endpoint answers only a loopback scraper, and ``/v1/auth/status``
verifies a credential through its own meta-scope probe window so an operator can
check a token without debiting it.

``/metrics`` gets a router of its own because ``create_app`` mounts it only when
the operator turned it on; see the mounting comment there.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Annotated

from fastapi import APIRouter, Depends, Request, Response

from wuwaterm.application import ERROR_FORBIDDEN, ERROR_INTERNAL, probe_database

from .. import API_VERSION
from ..auth import Device, probe_device_store
from ..dependencies import core_services, status_device
from ..errors import ApiError
from ..metrics import CONTENT_TYPE as METRICS_CONTENT_TYPE, allow_scrape, render_metrics
from ..request_record import request_id
from ..schemas import (
    ERROR_RESPONSES,
    ErrorResponseBody,
    HealthResponseBody,
    ReadinessComponentsBody,
    ReadyResponseBody,
)


LOGGER = logging.getLogger("wuwaterm_api")

router = APIRouter()
metrics_router = APIRouter()

AUTH_STATUS_PATH = f"/{API_VERSION}/auth/status"
AUTH_STATUS_RESPONSE_HEADERS = {
    "Cache-Control": {"description": "Always no-store", "schema": {"type": "string"}},
    "X-Request-Id": {"description": "Server-generated request ID", "schema": {"type": "string"}},
}


@router.get("/healthz", response_model=HealthResponseBody, tags=["health"])
async def healthz() -> HealthResponseBody:
    """Liveness. Answers as long as the process is serving; no auth."""
    return HealthResponseBody(status="ok")


@router.get(
    "/readyz",
    response_model=ReadyResponseBody,
    tags=["health"],
    responses={
        503: {
            "model": ErrorResponseBody,
            "description": (
                "The terminology database or the credential store is not"
                " readable. Classified as `internal`; the 503 status is what"
                " distinguishes it."
            ),
        }
    },
)
async def readyz(request: Request) -> ReadyResponseBody:
    """Readiness: what this process needs to answer a request is readable now.

    Three components, one literal each, and nothing else in the body: no
    path, no SQL, no credential detail. `dictionary` and `devices` gate the
    answer because a request that reaches either and fails is already a 5xx;
    `knowledge` is reported without gating because the companion knowledge
    base is optional by design.
    """
    services = core_services(request)
    # Every component is a cheap bounded read rather than a fresh diagnosis:
    # an in-memory row count, one read-only open of a single-row query, and a
    # stat of the companion file. Deliberately uncached: a cache would have
    # to decide what to do with the probes it collapsed, and the concurrency
    # this endpoint is already required to have — two simultaneous probes
    # must really run, not queue behind one another — is worth more than the
    # reads it would save.
    dictionary_ok, devices_ok, knowledge_status = await asyncio.gather(
        asyncio.to_thread(probe_database, services.term_service),
        asyncio.to_thread(probe_device_store, request.app.state.device_store),
        asyncio.to_thread(services.knowledge_runtime.status, services.term_service),
    )
    components = ReadinessComponentsBody(
        dictionary="ok" if dictionary_ok else "unavailable",
        devices="ok" if devices_ok else "unavailable",
        knowledge=(
            "ok"
            if knowledge_status.available
            else (
                "unconfigured"
                if knowledge_status.reason == "unconfigured"
                else "degraded"
            )
        ),
    )
    if not (dictionary_ok and devices_ok):
        LOGGER.warning(
            "readiness probe failed dictionary=%s devices=%s request_id=%s",
            components.dictionary,
            components.devices,
            request_id(request),
        )
        raise ApiError(
            ERROR_INTERNAL, "a dependency is not readable", status_code=503
        )
    return ReadyResponseBody(status="ready", components=components)


@router.get(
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


@metrics_router.get("/metrics", include_in_schema=False, response_class=Response)
async def metrics(request: Request) -> Response:
    """Process counters for a local Prometheus scraper. No device credential.

    Answered only to a loopback peer that carries no proxy forwarding
    header; that is the whole authorization, because a scrape cannot
    present a device credential and a forwarding proxy is the one thing
    that can make a remote caller look local. Nothing here is in the
    OpenAPI document: the published contract is the ``/v1`` surface, and
    adding this route must be invisible to every client that builds
    against it.
    """
    if not allow_scrape(
        request.client.host if request.client is not None else None,
        request.headers.keys(),
    ):
        raise ApiError(
            ERROR_FORBIDDEN,
            "metrics are served only to a loopback scraper without a"
            " forwarding header",
        )
    # The same probe /readyz answers from: an in-memory row count, not a
    # query against the file, so a 30 s scrape costs nothing measurable.
    ready = await asyncio.to_thread(
        probe_database, core_services(request).term_service
    )
    return Response(
        content=render_metrics(
            runtime=request.app.state.metrics.snapshot(),
            cache=request.app.state.translation_cache.stats(),
            ready=ready,
        ),
        headers={"Content-Type": METRICS_CONTENT_TYPE},
    )
