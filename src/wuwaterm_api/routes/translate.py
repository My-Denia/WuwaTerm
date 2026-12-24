"""The translation endpoint.

One route, and the only one that runs the shared translation pipeline end to
end: official dictionary hit, trusted pinyin hit, then a dictionary-guided model
call inside the process-wide model slot and call budget. It owns both request
shapes — plain text and protected visible segments — the prompt-reference
projection only a caller who asked for it receives, and the additive
``protected_used`` / ``translated_segments`` keys a protected request adds.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from collections.abc import AsyncGenerator, Awaitable, Callable
from dataclasses import dataclass
from typing import Annotated, Any

import anyio
from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel
from starlette.types import Receive, Scope, Send

from wuwaterm.application import (
    ERROR_INPUT_TOO_LONG,
    ERROR_INTERNAL,
    ERROR_LLM_BUDGET_EXHAUSTED,
    ERROR_LLM_UNAVAILABLE,
    ERROR_RATE_LIMITED,
    KIND_DICTIONARY_FALLBACK,
    KIND_ERROR,
    KIND_LLM,
    KIND_NOOP,
    PROMPT_REFERENCES_MAX_ATTACHMENT_BYTES,
    PROMPT_REFERENCES_MAX_RESPONSE_BYTES,
    TRANSLATION_STREAM_PROTOCOL_VERSION,
    DraftListener,
    ProtectedStructure,
    ProtectedTranslationJob,
    TranslationContext,
    TranslationJob,
    TranslationPreparation,
    collect_prompt_references,
    llm_configured,
    preflight_translation_stream,
    project_prompt_references,
    resolve_translation_direction,
    translate_protected_request_async,
    translate_request_async,
)
from wuwaterm.logging_utils import redact_id
from wuwaterm.request_trace import STAGE_PREPARE_TERMS, set_stage
from wuwaterm.translation_policy import LLM_INPUT_CHAR_LIMIT

from .. import API_VERSION
from ..auth import SCOPE_TRANSLATE, Device
from ..dependencies import (
    active_device_window,
    check_retrieval_mode_capabilities,
    core_services,
    device_llm_guard,
    finish_llm_stage,
    raise_if_llm_error,
    require_active_device,
    require_scope,
)
from ..errors import MESSAGE_BY_CODE, ApiError
from ..request_record import request_id
from ..schemas import (
    ERROR_RESPONSES,
    ProtectedTextCompatRequestBody,
    ProtectedTextRequestBody,
    TranslationRequestBody,
    TranslationResponseBody,
    TranslationStreamCompleteEventBody,
    TranslationStreamDraftEventBody,
    TranslationStreamErrorEventBody,
    TranslationStreamProgressEventBody,
    TranslationStreamSegmentEventBody,
    TranslationStreamStartEventBody,
    _translation_context,
)


LOGGER = logging.getLogger("wuwaterm_api")

router = APIRouter(prefix=f"/{API_VERSION}")


@dataclass(frozen=True)
class _TranslationInput:
    """One HTTP request's assembled pipeline input, shared by both routes."""

    is_protected: bool
    is_compat: bool
    protected_payload: ProtectedTextRequestBody | ProtectedTextCompatRequestBody | None
    forced_to_chinese: bool | None
    context: TranslationContext | None
    use_dictionary_fallback: bool
    input_limit: int

    @classmethod
    def from_body(
        cls, body: TranslationRequestBody, *, long_text_input_limit: int
    ) -> "_TranslationInput":
        is_protected = body.protected is not None or body.protected_text is not None
        is_compat = body.protected_text is not None
        return cls(
            is_protected=is_protected,
            is_compat=is_compat,
            protected_payload=(
                (body.protected_text if is_compat else body.protected)
                if is_protected
                else None
            ),
            forced_to_chinese=None if body.to is None else body.to == "zh",
            context=_translation_context(body.context),
            use_dictionary_fallback=(
                body.fallback == "dictionary" or body.dictionary_fallback is True
            ),
            input_limit=(
                long_text_input_limit if body.allow_long_text else LLM_INPUT_CHAR_LIMIT
            ),
        )

    def plain_job(self, body: TranslationRequestBody) -> TranslationJob:
        assert body.text is not None
        return TranslationJob(
            text=body.text,
            forced_to_chinese=self.forced_to_chinese,
            context=self.context,
        )

    def protected_job(self, body: TranslationRequestBody) -> ProtectedTranslationJob:
        assert self.protected_payload is not None
        return ProtectedTranslationJob(
            visible_segments=tuple(self.protected_payload.visible_segments),
            structures=tuple(
                ProtectedStructure(original="", visible_context=item.visible_context)
                for item in self.protected_payload.structures
            ),
            forced_to_chinese=self.forced_to_chinese,
            context=self.context,
            fallback_text=body.text,
            fallback_to_plain=self.protected_payload.fallback_to_plain,
        )


def _build_translation_terminal_payload(
    *,
    req_id: str,
    outcome: Any,
    is_protected: bool,
    is_compat: bool,
    allow_long_text: bool,
    prompt_snapshot: Any,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "kind": outcome.kind,
        "text": outcome.text,
        "direction": outcome.direction,
        "dictionary_miss": outcome.dictionary_miss,
        "request_id": req_id,
    }
    if is_protected:
        payload["protected_used"] = outcome.protected_used
        payload["visible_segments" if is_compat else "translated_segments"] = list(
            outcome.translated_segments
        )
    if prompt_snapshot is not None:
        if is_protected or allow_long_text:
            payload["prompt_references"] = project_prompt_references(
                prompt_snapshot,
                max_attachment_bytes=PROMPT_REFERENCES_MAX_ATTACHMENT_BYTES,
            )
        else:
            payload["prompt_references"] = project_prompt_references(
                prompt_snapshot,
                base_response=payload,
                max_response_bytes=PROMPT_REFERENCES_MAX_RESPONSE_BYTES,
            )
    return payload


async def _execute_translation(
    request: Request,
    device: Device,
    body: TranslationRequestBody,
    translation_input: _TranslationInput,
    *,
    on_segment: Callable[[object, str], Awaitable[None]] | None = None,
    should_cancel: Callable[[], bool] | None = None,
    dictionary_preparation: TranslationPreparation | None = None,
    on_draft: DraftListener | None = None,
) -> tuple[Any, Any]:
    """Run one assembled job inside the device window.

    Returns the outcome and the prompt-reference snapshot. A failed outcome is
    raised as ``ApiError`` so each route maps it to its own transport: the JSON
    route to the error envelope, the SSE producer to an ``error`` event.
    """
    services = core_services(request)
    translation_cache = request.app.state.translation_cache
    async with active_device_window(request, device):
        set_stage(STAGE_PREPARE_TERMS)
        collector_cm = (
            collect_prompt_references()
            if body.include_prompt_references
            else contextlib.nullcontext()
        )
        with collector_cm as prompt_ref_collector:
            if translation_input.is_protected:
                outcome: Any = await translate_protected_request_async(
                    services.term_service,
                    services.translator,
                    translation_input.protected_job(body),
                    before_llm_call=device_llm_guard(request, device),
                    offload=asyncio.to_thread,
                    translation_cache=translation_cache,
                )
            else:
                outcome = await translate_request_async(
                    services.term_service,
                    services.translator,
                    translation_input.plain_job(body),
                    input_limit=translation_input.input_limit,
                    before_llm_call=device_llm_guard(request, device),
                    on_segment=on_segment,
                    should_cancel=should_cancel,
                    offload=asyncio.to_thread,
                    allow_dictionary_fallback=translation_input.use_dictionary_fallback,
                    translation_cache=translation_cache,
                    dictionary_preparation=dictionary_preparation,
                    on_draft=on_draft,
                )
            prompt_snapshot = (
                prompt_ref_collector.snapshot()
                if prompt_ref_collector is not None
                else None
            )
        await finish_llm_stage(outcome, is_error=outcome.kind == KIND_ERROR)
        if outcome.kind == KIND_ERROR:
            raise_if_llm_error(request, outcome, outcome.error_code)
        if (
            not translation_input.is_protected
            and outcome.kind == KIND_LLM
            and not llm_configured(llm_config=services.llm_config)
        ):
            LOGGER.info(
                "translation refused: no model configured request_id=%s",
                request_id(request),
            )
            raise ApiError(ERROR_LLM_UNAVAILABLE, "no translation model is configured")
    return outcome, prompt_snapshot


@router.post(
    "/translations",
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
    await check_retrieval_mode_capabilities(
        request, body.context.retrieval_mode if body.context is not None else None
    )
    translation_input = _TranslationInput.from_body(
        body, long_text_input_limit=state.settings.long_text_input_limit
    )
    outcome, prompt_snapshot = await _execute_translation(
        request, device, body, translation_input
    )
    if translation_input.is_protected:
        LOGGER.info(
            "translation device=%s kind=%s direction=%s context=%s protected=%s request_id=%s",
            redact_id(device.device_id), outcome.kind, outcome.direction,
            "off" if body.context is None else "on",
            "on" if outcome.protected_used else "fallback", request_id(request),
        )
    else:
        LOGGER.info(
            "translation device=%s kind=%s direction=%s context=%s request_id=%s",
            redact_id(device.device_id), outcome.kind, outcome.direction,
            "off" if body.context is None else "on", request_id(request),
        )
    return JSONResponse(
        content=_build_translation_terminal_payload(
            req_id=request_id(request),
            outcome=outcome,
            is_protected=translation_input.is_protected,
            is_compat=translation_input.is_compat,
            allow_long_text=body.allow_long_text,
            prompt_snapshot=prompt_snapshot,
        )
    )


# --------------------------------------------------------------------------
# Streaming translation (translation-stream-v1, SSE)
# --------------------------------------------------------------------------

STREAM_QUEUE_MAXSIZE = 32
STREAM_KEEPALIVE_SECONDS = 15.0
STREAM_DISCONNECT_POLL_SECONDS = 1.0
_RETRYABLE_STREAM_ERROR_CODES = frozenset(
    {
        ERROR_LLM_UNAVAILABLE,
        ERROR_LLM_BUDGET_EXHAUSTED,
        ERROR_RATE_LIMITED,
        ERROR_INTERNAL,
    }
)


_STREAM_EVENT_MODELS: dict[str, type[BaseModel]] = {
    "start": TranslationStreamStartEventBody,
    "draft": TranslationStreamDraftEventBody,
    "segment": TranslationStreamSegmentEventBody,
    "progress": TranslationStreamProgressEventBody,
    "complete": TranslationStreamCompleteEventBody,
    "error": TranslationStreamErrorEventBody,
}


# JSON leaves these scalars raw inside strings (``ensure_ascii=False``), but
# an SSE client that splits lines with Python's ``str.splitlines`` treats them
# as line breaks and cuts one ``data:`` line in half. Escaping them keeps one
# data line per event; a JSON parser restores the original scalar.
_SSE_LINE_BREAK_ESCAPES = str.maketrans(
    {"\u0085": r"\u0085", "\u2028": r"\u2028", "\u2029": r"\u2029"}
)


def _format_sse_event(event: str, payload: dict[str, Any]) -> str:
    model_cls = _STREAM_EVENT_MODELS.get(event)
    if model_cls is not None:
        model_cls.model_validate(payload)
    return encode_sse(event, payload)


def encode_sse(event: str, payload: dict[str, Any]) -> str:
    data = json.dumps(
        payload, ensure_ascii=False, allow_nan=False, separators=(",", ":")
    ).translate(_SSE_LINE_BREAK_ESCAPES)
    return f"event: {event}\ndata: {data}\n\n"


async def with_keepalives(frames: AsyncGenerator[str, None]) -> AsyncGenerator[str, None]:
    """Send comments during a slow frame without restarting the pending work."""
    async with contextlib.aclosing(frames):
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


class _TranslationStreamResponse(StreamingResponse):
    """End the event generator, and the translation it runs, with the response.

    Cancelled while ``send`` is blocked on a client that stopped reading, the
    generator is left suspended at its ``yield``. Until it was garbage collected
    its producer would keep calling the model for a request that is over, with a
    dictionary that request no longer holds.
    """

    body_iterator: AsyncGenerator[str, None]

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        async with contextlib.aclosing(self.body_iterator):
            await super().__call__(scope, receive, send)


@router.post(
    "/translations/stream",
    tags=["translation"],
    responses={
        200: {
            "description": (
                "Server-Sent Events stream (`translation-stream-v1`). Emits "
                "`start`, `segment` (`preview: true`), `progress`, and terminal "
                "`complete` or `error` events with Unicode scalar half-open "
                "`[start, end)` offsets. With `include_drafts`, a segment may "
                "be preceded by `draft` events (`index`, `start`, `end`, "
                "`text`): unchecked text that replaces the segment's previous "
                "draft, is never counted as progress and must not be stored. "
                "After `error`, discard every draft that no `segment` replaced. "
                "Protected requests, dictionary hits and cached translations "
                "send none."
            ),
            "content": {
                "text/event-stream": {
                    "schema": {"type": "string"},
                }
            },
        },
        **ERROR_RESPONSES,
    },
)
async def create_translation_stream(
    request: Request,
    body: TranslationRequestBody,
    device: Annotated[Device, Depends(require_scope(SCOPE_TRANSLATE))],
) -> StreamingResponse:
    """Stream segment-level translation previews followed by validated completion."""
    state = request.app.state
    services = core_services(request)
    req_id = request_id(request)
    await check_retrieval_mode_capabilities(
        request, body.context.retrieval_mode if body.context is not None else None
    )
    await require_active_device(request, device)

    translation_input = _TranslationInput.from_body(
        body, long_text_input_limit=state.settings.long_text_input_limit
    )
    is_protected = translation_input.is_protected
    is_compat = translation_input.is_compat
    model_ready = llm_configured(llm_config=services.llm_config)
    dictionary_preparation: TranslationPreparation | None = None

    if is_protected:
        protected_payload = translation_input.protected_payload
        assert protected_payload is not None
        if (
            sum(len(seg) for seg in protected_payload.visible_segments)
            > LLM_INPUT_CHAR_LIMIT
        ):
            raise ApiError(ERROR_INPUT_TOO_LONG)
        has_visible = any(seg.strip() for seg in protected_payload.visible_segments)
        if has_visible and not model_ready:
            raise ApiError(ERROR_LLM_UNAVAILABLE, "no translation model is configured")
        combined_visible = "".join(
            seg + (item.visible_context if item is not None else "")
            for seg, item in zip(
                protected_payload.visible_segments,
                [*protected_payload.structures, None],
                strict=True,
            )
        )
        direction = (
            body.to
            if body.to is not None
            else resolve_translation_direction(
                combined_visible, forced_to_chinese=translation_input.forced_to_chinese
            )
        )
        segment_spans = [{"index": 0, "start": 0, "end": len(combined_visible)}]
        is_long_plain = False
        preflight_outcome = None
    else:
        assert body.text is not None
        preflight = await preflight_translation_stream(
            services.term_service,
            services.translator,
            translation_input.plain_job(body),
            input_limit=translation_input.input_limit,
            offload=asyncio.to_thread,
        )
        if preflight.outcome is not None and preflight.outcome.kind == KIND_ERROR:
            raise_if_llm_error(request, preflight.outcome, preflight.outcome.error_code)
        if (
            preflight.outcome is None
            and not translation_input.use_dictionary_fallback
            and not model_ready
        ):
            raise ApiError(ERROR_LLM_UNAVAILABLE, "no translation model is configured")
        direction = (
            preflight.outcome.direction
            if preflight.outcome is not None
            else ("zh" if preflight.to_chinese else "en")
        )
        is_long_plain = preflight.is_long_plain
        preflight_outcome = preflight.outcome
        dictionary_preparation = preflight.dictionary_preparation
        if is_long_plain and preflight.segments:
            segment_spans = [
                {"index": idx, "start": seg.start, "end": seg.end}  # type: ignore[attr-defined]
                for idx, seg in enumerate(preflight.segments)
            ]
        else:
            segment_spans = [{"index": 0, "start": 0, "end": len(body.text)}]

    total_segments = len(segment_spans)
    span_index_by_bounds = {
        (span["start"], span["end"]): span["index"] for span in segment_spans
    }
    queue: asyncio.Queue[str | None] = asyncio.Queue(maxsize=STREAM_QUEUE_MAXSIZE)
    cancelled = asyncio.Event()

    async def enqueue(frame: str) -> None:
        if cancelled.is_set():
            raise asyncio.CancelledError()
        await queue.put(frame)

    async def emit_error(code: str, completed_segments: int) -> None:
        safe_code = code if code in MESSAGE_BY_CODE else ERROR_INTERNAL
        await enqueue(
            _format_sse_event(
                "error",
                {
                    "request_id": req_id,
                    "code": safe_code,
                    "message": MESSAGE_BY_CODE[safe_code],
                    "completed_segments": completed_segments,
                    "retryable": safe_code in _RETRYABLE_STREAM_ERROR_CODES,
                },
            )
        )

    async def producer() -> None:
        completed_segments = 0
        try:
            await enqueue(
                _format_sse_event(
                    "start",
                    {
                        "request_id": req_id,
                        "protocol_version": TRANSLATION_STREAM_PROTOCOL_VERSION,
                        "direction": direction,
                        "total_segments": total_segments,
                        "segments": segment_spans,
                    },
                )
            )
            await enqueue(
                _format_sse_event(
                    "progress",
                    {
                        "completed_segments": 0,
                        "total_segments": total_segments,
                        "stage": "translating",
                    },
                )
            )
            if not is_protected and preflight_outcome is not None:
                preflight_prompt_snapshot = None
                if body.include_prompt_references:
                    with collect_prompt_references() as preflight_collector:
                        preflight_prompt_snapshot = preflight_collector.snapshot()
                await enqueue(
                    _format_sse_event(
                        "segment",
                        {
                            "index": 0,
                            "start": segment_spans[0]["start"],
                            "end": segment_spans[0]["end"],
                            "text": preflight_outcome.text,
                            "kind": preflight_outcome.kind,
                            "dictionary_miss": preflight_outcome.dictionary_miss,
                            "preview": True,
                        },
                    )
                )
                completed_segments = 1
                await enqueue(
                    _format_sse_event(
                        "progress",
                        {
                            "completed_segments": completed_segments,
                            "total_segments": total_segments,
                            "stage": "finalizing",
                        },
                    )
                )
                await enqueue(
                    _format_sse_event(
                        "complete",
                        _build_translation_terminal_payload(
                            req_id=req_id,
                            outcome=preflight_outcome,
                            is_protected=False,
                            is_compat=False,
                            allow_long_text=body.allow_long_text,
                            prompt_snapshot=preflight_prompt_snapshot,
                        ),
                    )
                )
                return

            on_segment: Callable[[object, str], Awaitable[None]] | None = None
            if not is_protected and is_long_plain:
                source_text = body.text
                assert source_text is not None
                emitted_indexes: set[int] = set()

                async def _emit_segment(segment: object, translated_core: str) -> None:
                    nonlocal completed_segments
                    if cancelled.is_set():
                        raise asyncio.CancelledError()
                    seg_start = int(getattr(segment, "start"))
                    seg_end = int(getattr(segment, "end"))
                    core_start = int(getattr(segment, "core_start"))
                    core_end = int(getattr(segment, "core_end"))
                    seg_index = span_index_by_bounds.get(
                        (seg_start, seg_end), completed_segments
                    )
                    if seg_index in emitted_indexes:
                        return
                    emitted_indexes.add(seg_index)
                    seg_text = (
                        source_text[seg_start:core_start]
                        + translated_core
                        + source_text[core_end:seg_end]
                        if core_start != core_end
                        else translated_core
                    )
                    seg_kind = (
                        KIND_NOOP
                        if core_start == core_end
                        else (KIND_LLM if model_ready else KIND_DICTIONARY_FALLBACK)
                    )
                    await enqueue(
                        _format_sse_event(
                            "segment",
                            {
                                "index": seg_index,
                                "start": seg_start,
                                "end": seg_end,
                                "text": seg_text,
                                "kind": seg_kind,
                                "dictionary_miss": False,
                                "preview": True,
                            },
                        )
                    )
                    completed_segments += 1
                    await enqueue(
                        _format_sse_event(
                            "progress",
                            {
                                "completed_segments": completed_segments,
                                "total_segments": total_segments,
                                "stage": "translating",
                            },
                        )
                    )

                on_segment = _emit_segment

            def _emit_draft(index: int, draft: str) -> None:
                # Runs inside the model read, so it never waits. While the
                # client has not taken the last frame this draft is dropped:
                # the next one carries its text too.
                if not cancelled.is_set() and queue.empty():
                    queue.put_nowait(
                        _format_sse_event(
                            "draft", {**segment_spans[index], "text": draft}
                        )
                    )

            outcome, prompt_snapshot = await _execute_translation(
                request,
                device,
                body,
                translation_input,
                on_segment=on_segment,
                should_cancel=cancelled.is_set,
                dictionary_preparation=dictionary_preparation,
                on_draft=_emit_draft if body.include_drafts else None,
            )

            if not is_long_plain:
                await enqueue(
                    _format_sse_event(
                        "segment",
                        {
                            "index": 0,
                            "start": segment_spans[0]["start"],
                            "end": segment_spans[0]["end"],
                            "text": outcome.text,
                            "kind": outcome.kind,
                            "dictionary_miss": outcome.dictionary_miss,
                            "preview": True,
                        },
                    )
                )
                completed_segments = 1

            await enqueue(
                _format_sse_event(
                    "progress",
                    {
                        "completed_segments": completed_segments,
                        "total_segments": total_segments,
                        "stage": "finalizing",
                    },
                )
            )
            await enqueue(
                _format_sse_event(
                    "complete",
                    _build_translation_terminal_payload(
                        req_id=req_id,
                        outcome=outcome,
                        is_protected=is_protected,
                        is_compat=is_compat,
                        allow_long_text=body.allow_long_text,
                        prompt_snapshot=prompt_snapshot,
                    ),
                )
            )
        except asyncio.CancelledError:
            raise
        except ApiError as exc:
            if not cancelled.is_set():
                await emit_error(exc.code, completed_segments)
        except Exception as exc:
            # The message and traceback can carry source text or internal
            # paths; only the error type is safe for production logs.
            LOGGER.error(
                "streaming translation failed request_id=%s error_type=%s",
                req_id,
                type(exc).__name__,
            )
            if not cancelled.is_set():
                await emit_error(ERROR_INTERNAL, completed_segments)
        finally:
            if not cancelled.is_set():
                with contextlib.suppress(asyncio.CancelledError):
                    await queue.put(None)

    async def event_stream() -> AsyncGenerator[str, None]:
        task = asyncio.create_task(producer())
        try:
            while True:
                if await request.is_disconnected():
                    cancelled.set()
                    break
                try:
                    item = await asyncio.wait_for(
                        queue.get(), timeout=STREAM_DISCONNECT_POLL_SECONDS
                    )
                except asyncio.TimeoutError:
                    if await request.is_disconnected():
                        cancelled.set()
                        break
                    continue
                if item is None:
                    break
                yield item
        finally:
            cancelled.set()
            if not task.done():
                task.cancel()
            with anyio.CancelScope(shield=True):
                with contextlib.suppress(asyncio.CancelledError):
                    await task

    return _TranslationStreamResponse(
        with_keepalives(event_stream()),
        media_type="text/event-stream; charset=utf-8",
        headers={
            "Cache-Control": "no-store",
            "X-Accel-Buffering": "no",
        },
    )
