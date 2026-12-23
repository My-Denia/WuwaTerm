"""The ``/v1/local/*`` control surface of a desktop-managed Core process.

Only mounted when the process was started with ``--local-managed``; a normal
or VPS deployment answers 404 on every path below (the router is not
registered at all). Authentication is the same single managed session token as
the public ``/v1`` routes, through :class:`~wuwaterm_api.local.LocalDeviceStore`,
but these routes have their own per-device window so polling status cannot
spend the translation allowance.

Everything here is process-local: the LLM configuration is kept in memory, the
data revision is chosen by ``active.json`` on disk, and the response documents
never carry a credential. Responses are marked ``Cache-Control: no-store`` by
the request middleware in :mod:`wuwaterm_api.app`.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from wuwaterm.application import warm_model_tls
from wuwaterm.local_data import LocalDataBusyError, LocalDataError, safe_revision_name

from ..auth import Device
from ..dependencies import BEARER_SCHEME, verified_device
from ..errors import (
    RATE_LIMIT_CAUSE_DEVICE_WINDOW,
    ApiError,
    rate_limited,
)
from ..local import (
    LocalAuthError,
    LocalRuntime,
    LocalRuntimeBusyError,
    LocalRuntimeError,
)
from ..request_record import request_id

LOGGER = logging.getLogger("wuwaterm_api")

router = APIRouter(prefix="/v1/local", include_in_schema=False)


async def local_control_device(
    request: Request,
    presented: Annotated[Any, Depends(BEARER_SCHEME)] = None,
) -> Device:
    """Verify the managed session and spend its control window."""
    device = await verified_device(request, presented)
    limiter = request.app.state.local_control_rate_limiter
    if not limiter.allow(device.device_id):
        raise rate_limited(
            RATE_LIMIT_CAUSE_DEVICE_WINDOW, limiter.retry_after(device.device_id)
        )
    return device


LocalDevice = Annotated[Device, Depends(local_control_device)]


class LlmConfigRequest(BaseModel):
    """A partial update: omitted fields keep their current values."""

    model_config = ConfigDict(extra="forbid")

    base_url: str | None = None
    model: str | None = None
    api_key: str | None = Field(
        default=None,
        description="Omitted or null keeps the current key; empty clears it.",
    )
    provider_preset: str | None = None
    timeout_seconds: float | None = None


class DataUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    force: bool = False
    base_url_prefix: str | None = None
    protected_revisions: list[str] | None = None


class DataImportRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    path: str = Field(description="Absolute path to a terms database to import.")
    protected_revisions: list[str] | None = Field(
        default=None,
        description=(
            "Revisions cleanup must keep readable. Omitted (null) disables "
            "cleanup entirely; an explicit list (even []) applies the "
            "active/previous/protected policy."
        ),
    )


def _protected_revisions(value: list[str] | None) -> tuple[str, ...] | None:
    """Validate a protected list while preserving the null/empty distinction."""
    if value is None:
        return None
    if any(not safe_revision_name(name) for name in value):
        raise ApiError(
            "invalid_request", "protected_revisions must be plain revision names"
        )
    return tuple(value)


def _runtime(request: Request) -> LocalRuntime:
    runtime = getattr(request.app.state, "local_runtime", None)
    if runtime is None:  # pragma: no cover - only a misassembled app
        raise ApiError("internal", "local runtime is not assembled")
    return runtime


def _json(payload: dict[str, Any], *, status_code: int = 200) -> JSONResponse:
    return JSONResponse(status_code=status_code, content=payload)


@router.get("/data/status")
async def data_status(request: Request, device: LocalDevice) -> JSONResponse:
    """Bootstrap and revision state, including the first-run unready case.

    In the browser workbench - and only there - the document also carries
    the resolved Web snapshot Core handed in at startup and the classified
    ``error_reason`` behind a failed update. The managed surface keeps its
    exact document: no snapshot, no reason, and the ``error`` text is the
    same string either way.
    """
    workbench = getattr(request.app.state, "workbench", None)
    payload = _runtime(request).status(include_error_reason=workbench is not None)
    if workbench is not None:
        snapshot = getattr(workbench, "snapshot", None)
        if snapshot is not None:
            payload["workbench"] = snapshot.public()
    payload["request_id"] = request_id(request)
    return _json(payload)


@router.post("/llm-config")
async def llm_config(
    request: Request, body: LlmConfigRequest, device: LocalDevice
) -> JSONResponse:
    """Update the in-memory LLM configuration and swap the live translator."""
    runtime = _runtime(request)
    try:
        status = await asyncio.to_thread(
            runtime.update_llm_config, body.model_dump(exclude_unset=True)
        )
    except LocalAuthError as exc:
        raise ApiError("invalid_request", str(exc)) from None
    except LocalRuntimeBusyError:
        raise ApiError(
            "internal",
            "the local runtime could not switch configuration in time",
            status_code=503,
        ) from None
    except LocalRuntimeError as exc:
        raise ApiError("internal", str(exc), status_code=503) from None
    warm_model_tls(runtime.llm_config)
    status["request_id"] = request_id(request)
    return _json(status)


@router.post("/data/update", status_code=202)
async def data_update(
    request: Request, body: DataUpdateRequest, device: LocalDevice
) -> JSONResponse:
    """Start a pinned-source refresh and atomic rebuild in the background."""
    if getattr(request.app.state, "workbench", None) is not None:
        # The browser session may rebuild, but it chooses neither where the
        # data comes from nor what cleanup may delete: those are operator
        # decisions on the managed bearer contract, not page controls.
        if body.base_url_prefix is not None:
            raise ApiError(
                "invalid_request",
                "the local workbench does not accept a download source",
            )
        if body.protected_revisions is not None:
            raise ApiError(
                "invalid_request",
                "the local workbench does not accept a cleanup list",
            )
    protected = _protected_revisions(body.protected_revisions)
    prefix = body.base_url_prefix
    if prefix is not None:
        cleaned = prefix.strip()
        if not cleaned.lower().startswith("https://") or any(
            char.isspace() for char in cleaned
        ):
            raise ApiError(
                "invalid_request", "base_url_prefix must be an HTTPS URL"
            )
        prefix = cleaned
    runtime = _runtime(request)
    if not runtime.request_update(
        force=body.force,
        base_url_prefix=prefix,
        protected_revisions=protected,
    ):
        raise ApiError(
            "invalid_request",
            "a local data update is already running",
            status_code=409,
        )
    return _json({"status": "accepted", "request_id": request_id(request)}, status_code=202)


@router.post("/data/cancel")
async def data_cancel(request: Request, device: LocalDevice) -> JSONResponse:
    cancelled = _runtime(request).cancel_update()
    return _json({"cancelled": cancelled, "request_id": request_id(request)})


@router.post("/data/import")
async def data_import(
    request: Request, body: DataImportRequest, device: LocalDevice
) -> JSONResponse:
    """Validate, copy and activate one external terms database."""
    runtime = _runtime(request)
    protected = _protected_revisions(body.protected_revisions)
    try:
        result = await asyncio.to_thread(
            runtime.import_terms, body.path, protected_revisions=protected
        )
    except LocalDataBusyError:
        raise ApiError(
            "invalid_request",
            "another local data write is in progress",
            status_code=409,
        ) from None
    except LocalRuntimeBusyError:
        raise ApiError(
            "internal",
            "the local runtime could not switch data in time",
            status_code=503,
        ) from None
    except LocalRuntimeError as exc:
        raise ApiError("internal", str(exc), status_code=503) from None
    except LocalDataError as exc:
        raise ApiError("invalid_request", str(exc)) from None
    return _json(
        {
            "revision": result.revision,
            "terms_ready": True,
            "knowledge_ready": result.knowledge_db is not None,
            "request_id": request_id(request),
        }
    )


@router.post("/shutdown", status_code=202)
async def shutdown(request: Request, device: LocalDevice) -> JSONResponse:
    """Drain and stop the process. The response is written first."""
    _runtime(request).request_shutdown()
    return _json({"status": "shutting_down", "request_id": request_id(request)}, status_code=202)
