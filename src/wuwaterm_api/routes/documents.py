"""Stateless manuscript translation. Only checked segments are durable."""

from __future__ import annotations

from bisect import bisect_right
from collections.abc import AsyncGenerator, Callable
from contextlib import aclosing
from dataclasses import asdict
from functools import partial
from typing import Annotated, Any, ParamSpec, TypeVar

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
    Unit,
    document_events,
    plan_document,
)
from wuwaterm.request_trace import remaining_budget_seconds
from .. import API_VERSION
from ..auth import Device, SCOPE_TRANSLATE
from ..dependencies import (
    device_llm_guard,
    document_runtime,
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
from .translate import encode_sse

router = APIRouter(prefix=f"/{API_VERSION}")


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


_P = ParamSpec("_P")
_R = TypeVar("_R")


async def _offload(
    func: Callable[_P, _R], /, *args: _P.args, **kwargs: _P.kwargs
) -> _R:
    # Join short database reads before releasing their generation on disconnect.
    return await anyio.to_thread.run_sync(partial(func, *args, **kwargs))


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
    try:
        job = body.to_job()
        plan = await _offload(plan_document, job)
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

    def complete(reason: str | None = None) -> str:
        request.state.document_result = reason or "done"
        return _frame(
            "complete",
            status="partial" if reason else "done",
            usage={"model_calls": budget.calls_used},
            **({"reason": reason} if reason else {}),
        )

    def error(code: str) -> str:
        if code in (ERROR_RATE_LIMITED, ERROR_LLM_BUDGET_EXHAUSTED):
            return complete("rate_limited")
        if code not in MESSAGE_BY_CODE:
            code = ERROR_INTERNAL
        request.state.document_result = code
        return _frame(
            "error",
            request_id=req_id,
            code=code,
            message=MESSAGE_BY_CODE[code],
            retryable=code in (ERROR_INTERNAL, ERROR_LLM_UNAVAILABLE),
            usage={"model_calls": budget.calls_used},
        )

    async def frames() -> AsyncGenerator[str, None]:
        events = document_events(
            job,
            partial(document_runtime, request),
            plan=plan,
            execution_budget=budget,
            offload=_offload,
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
                        elif (
                            event.error.llm_failure
                            and event.error.llm_failure.reason == "rate_limit"
                        ):
                            yield complete("rate_limited")
                        elif (
                            event.error.llm_failure
                            and event.error.llm_failure.reason == "operation_budget"
                        ):
                            yield complete("call_limit")
                        else:
                            yield error(event.error.error_code or ERROR_INTERNAL)
                        return
                    if isinstance(event, Unit):
                        # Reserve capacity for a repair or protected fallback.
                        if (
                            budget.remaining_calls is not None
                            and budget.remaining_calls < 2
                        ):
                            yield complete("call_limit")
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
            yield error(exc.code)
        except Exception:
            yield error(ERROR_INTERNAL)

    return _DocumentStream(
        frames(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )
