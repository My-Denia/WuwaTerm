"""Stateless manuscript translation. Only checked segments are durable."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from bisect import bisect_right
from collections.abc import AsyncGenerator
from contextlib import aclosing
from dataclasses import asdict, replace
from functools import partial
from typing import Annotated, Any

import anyio
from starlette.types import Scope, Receive, Send
from fastapi import APIRouter, Depends, Request
from fastapi.responses import StreamingResponse

from wuwaterm.application import (
    ERROR_INTERNAL,
    ERROR_INVALID_REQUEST,
    ERROR_LLM_BUDGET_EXHAUSTED,
    ERROR_LLM_UNAVAILABLE,
    ERROR_RATE_LIMITED,
    Complete,
    CompletedSegment,
    Draft,
    OperationExecutionBudget,
    STRUCTURAL_RETRY_MIN_REMAINING_SECONDS,
    Unit,
    document_events,
    llm_failure_detail_for_wire,
    plan_document,
)
from wuwaterm.request_trace import remaining_budget_seconds
from .. import API_VERSION
from ..auth import Device, SCOPE_TRANSLATE
from ..dependencies import (
    device_llm_guard,
    document_runtime,
    log_llm_failure_diagnostic,
    release_document_slot,
    require_active_device,
    require_scope,
)
from ..errors import ApiError, MESSAGE_BY_CODE
from ..request_record import request_id
from ..schemas import (
    DOCUMENT_EVENT_MODELS,
    ERROR_RESPONSES,
    DocumentErrorResponseBody,
    DocumentTranslationRequest,
)

LOGGER = logging.getLogger("wuwaterm_api")

router = APIRouter(prefix=f"/{API_VERSION}")

STREAM_KEEPALIVE_SECONDS = 15.0

# JSON leaves these scalars raw inside strings (``ensure_ascii=False``), but
# an SSE client that splits lines with Python's ``str.splitlines`` treats them
# as line breaks and cuts one ``data:`` line in half. Escaping them keeps one
# data line per event; a JSON parser restores the original scalar.
_SSE_LINE_BREAK_ESCAPES = str.maketrans(
    {"\u0085": r"\u0085", "\u2028": r"\u2028", "\u2029": r"\u2029"}
)


def encode_sse(event: str, payload: dict[str, Any]) -> str:
    data = json.dumps(
        payload, ensure_ascii=False, allow_nan=False, separators=(",", ":")
    ).translate(_SSE_LINE_BREAK_ESCAPES)
    return f"event: {event}\ndata: {data}\n\n"


async def with_keepalives(frames: AsyncGenerator[str, None]) -> AsyncGenerator[str, None]:
    """Send comments during a slow frame without restarting the pending work."""
    async with aclosing(frames):
        while True:
            pending = asyncio.ensure_future(anext(frames))
            try:
                while not pending.done():
                    ready, _ = await asyncio.wait((pending,), timeout=STREAM_KEEPALIVE_SECONDS)
                    if not ready:
                        yield ": keepalive\n\n"
                frame = pending.result()
            except StopAsyncIteration:
                return
            finally:
                if not pending.done():
                    pending.cancel()
                with anyio.CancelScope(shield=True):
                    await asyncio.gather(pending, return_exceptions=True)
            yield frame


class _DocumentStream(StreamingResponse):
    """Watch disconnects even on ASGI 2.4 while no model bytes are arriving."""

    body_iterator: AsyncGenerator[str, None]

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        async with aclosing(self.body_iterator), anyio.create_task_group() as group:

            async def watch_disconnect() -> None:
                await self.listen_for_disconnect(receive)
                group.cancel_scope.cancel()

            group.start_soon(watch_disconnect)
            try:
                await self.stream_response(send)
            finally:
                group.cancel_scope.cancel()


def _frame(name: str, **payload: Any) -> str:
    DOCUMENT_EVENT_MODELS[name].model_validate(payload)
    return encode_sse(name, payload)


@router.post(
    "/documents/translations",
    tags=["translation"],
    response_class=StreamingResponse,
    responses={
        **ERROR_RESPONSES,
        422: {
            "model": DocumentErrorResponseBody,
            "description": "Invalid document ranges or size",
        },
        200: {
            "description": "Document SSE. Store only segment events. Resume with the same scope and updated done.",
            "content": {"text/event-stream": {"schema": {"type": "string"}}},
        },
    },
)
async def translate_document_stream(
    request: Request,
    body: DocumentTranslationRequest,
    device: Annotated[Device, Depends(require_scope(SCOPE_TRANSLATE))],
) -> StreamingResponse:
    """Translate in source order, acquiring current resources for each pending unit."""

    def prepare():
        job = body.to_job()
        preference = request.headers.get("prefer", "")
        if body.done and preference == "resume":
            job = replace(job, resume=True)
        elif match := re.fullmatch(r"retranslate=([0-9a-f]{32})", preference):
            job = replace(job, retranslation=match[1])
        return job, plan_document(job)

    try:
        job, plan = await asyncio.to_thread(prepare)
    except ValueError as exc:
        if str(exc) == "done_misaligned":
            raise ApiError("done_misaligned") from None
        raise ApiError(ERROR_INVALID_REQUEST, status_code=422) from None

    _, pending = plan
    remaining = len(pending)
    scopes = job.scope if job.scope is not None else ((0, len(job.source)),)
    starts = [lo for lo, _ in scopes]
    units = remaining
    for item in job.done:
        index = bisect_right(starts, item.start) - 1
        if index >= 0 and item.end <= scopes[index][1]:
            units += 1
    budget = OperationExecutionBudget.for_segments(remaining)
    if body.max_model_calls is not None and budget.max_total_calls is not None:
        budget.max_total_calls = min(body.max_model_calls, budget.max_total_calls)
    req_id = request_id(request)
    request.state.document_length = len(job.source)
    request.state.document_units = units
    request.state.document_result = "disconnected"

    def complete(reason: str | None = None, *, retry_after: float = 0) -> str:
        request.state.document_result = reason or "done"
        return _frame(
            "complete",
            status="partial" if reason else "done",
            usage={"model_calls": budget.calls_used},
            **({"reason": reason} if reason else {}),
            **({"retry_after": retry_after} if retry_after > 0 else {}),
        )

    def error(code: str, *, detail: str | None = None) -> str:
        if code == ERROR_LLM_BUDGET_EXHAUSTED:
            return complete(
                "rate_limited",
                retry_after=getattr(request.state, "document_retry_after", 0),
            )
        if code == ERROR_RATE_LIMITED:
            return complete("rate_limited")
        if code not in MESSAGE_BY_CODE:
            code = ERROR_INTERNAL
        request.state.document_result = code
        return _frame(
            "error",
            request_id=req_id,
            code=code,
            message=MESSAGE_BY_CODE[code],
            **({"detail": detail} if detail is not None else {}),
            retryable=code in (ERROR_INTERNAL, ERROR_LLM_UNAVAILABLE),
            usage={"model_calls": budget.calls_used},
        )

    async def frames() -> AsyncGenerator[str, None]:
        delivered = False
        events = document_events(
            job,
            partial(document_runtime, request),
            plan=plan,
            execution_budget=budget,
            offload=asyncio.to_thread,
            before_llm_call=device_llm_guard(request, device),
        )
        try:
            async with aclosing(events):
                # Reconstruct the prefix while the two-reader admission slot is
                # held. The iterator yields Unit before it acquires a runtime.
                event = await anext(events)
                release_document_slot(request)
                yield _frame(
                    "start",
                    request_id=req_id,
                    direction="zh" if job.to_chinese else "en",
                    units=units,
                    remaining=remaining,
                )
                while True:
                    if isinstance(event, Complete):
                        if event.error is None:
                            yield complete(event.reason)
                        else:
                            log_llm_failure_diagnostic(request, event.error)
                            failure = event.error.llm_failure
                            if failure and failure.reason == "rate_limit":
                                yield complete("rate_limited")
                            else:
                                err_code = event.error.error_code or ERROR_INTERNAL
                                err_detail = (
                                    llm_failure_detail_for_wire(failure)
                                    if err_code == ERROR_LLM_UNAVAILABLE
                                    else None
                                )
                                yield error(err_code, detail=err_detail)
                        return
                    if isinstance(event, Unit):
                        # Reserve capacity and time only before starting a new
                        # upstream call or single-group fallback, not for
                        # subsequent groups streaming from an active batch.
                        if event.starts_call:
                            if (
                                budget.remaining_calls is not None
                                and budget.remaining_calls < 2
                            ):
                                yield complete("call_limit")
                                return
                            left = remaining_budget_seconds()
                            if delivered and left is not None:
                                state = request.app.state
                                timeout = state.settings.llm_timeout_seconds
                                if state.local_runtime is not None:
                                    config = state.local_runtime.generation.llm_config
                                    if (
                                        config is not None
                                        and config.timeout_seconds is not None
                                    ):
                                        timeout = config.timeout_seconds
                                if left < timeout + STRUCTURAL_RETRY_MIN_REMAINING_SECONDS:
                                    yield complete("time_limit")
                                    return
                        segment = event.segment
                        bounds = dict(
                            start=segment.start,
                            end=segment.end,
                            core_start=segment.core_start,
                            core_end=segment.core_end,
                        )
                        yield _frame("unit", **bounds)
                        # Observe queued disconnects before model admission.
                        await anyio.lowlevel.checkpoint()
                    elif isinstance(event, Draft):
                        yield _frame(
                            "draft", start=event.unit.segment.start, text=event.text
                        )
                    elif isinstance(event, CompletedSegment):
                        await require_active_device(request, device)
                        delivered = True
                        result = event.result
                        extra: dict[str, Any] = {}
                        if result.parts is not None:
                            extra["parts"] = [asdict(part) for part in result.parts]
                        if result.prompt_references is not None:
                            extra["prompt_references"] = result.prompt_references
                        yield _frame(
                            "segment",
                            **bounds,
                            text=event.done.target,
                            kind=result.outcome.kind,
                            dictionary_miss=result.outcome.dictionary_miss,
                            **extra,
                        )
                    # Reserve time to deliver a terminal frame before the
                    # outer request deadline tears down the connection.
                    left = remaining_budget_seconds()
                    with anyio.fail_after(
                        None if left is None else max(0, left - 0.25)
                    ):
                        event = await anext(events)
        except TimeoutError:
            yield complete("time_limit")
        except ApiError as exc:
            yield error(exc.code, detail=exc.detail)
        except Exception as exc:
            LOGGER.error(
                "document translation failed request_id=%s error_type=%s",
                req_id,
                type(exc).__name__,
            )
            yield error(ERROR_INTERNAL)

    return _DocumentStream(
        with_keepalives(frames()),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )
