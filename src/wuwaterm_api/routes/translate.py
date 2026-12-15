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
import logging
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse

from wuwaterm.application import (
    ERROR_LLM_UNAVAILABLE,
    KIND_ERROR,
    KIND_LLM,
    PROMPT_REFERENCES_MAX_ATTACHMENT_BYTES,
    PROMPT_REFERENCES_MAX_RESPONSE_BYTES,
    ProtectedStructure,
    ProtectedTranslationJob,
    TranslationJob,
    collect_prompt_references,
    llm_configured,
    project_prompt_references,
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
    device_llm_guard,
    finish_llm_stage,
    raise_if_llm_error,
    require_scope,
)
from ..errors import ApiError
from ..local import effective_llm_config
from ..request_record import request_id
from ..schemas import (
    ERROR_RESPONSES,
    TranslationRequestBody,
    TranslationResponseBody,
    _translation_context,
)


LOGGER = logging.getLogger("wuwaterm_api")

router = APIRouter(prefix=f"/{API_VERSION}")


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
    forced_to_chinese = None if body.to is None else body.to == "zh"
    await check_retrieval_mode_capabilities(
        request, body.context.retrieval_mode if body.context is not None else None
    )

    async with active_device_window(request, device):
        set_stage(STAGE_PREPARE_TERMS)
        collector_cm = (
            collect_prompt_references()
            if body.include_prompt_references
            else contextlib.nullcontext()
        )
        is_protected = body.protected is not None or body.protected_text is not None
        is_compat = body.protected_text is not None
        if is_protected:
            protected_payload = (
                body.protected_text if is_compat else body.protected
            )
            assert protected_payload is not None
            structures = tuple(
                ProtectedStructure(original="", visible_context=item.visible_context)
                for item in protected_payload.structures
            )
            with collector_cm as prompt_ref_collector:
                outcome: Any = await translate_protected_request_async(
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
                    before_llm_call=device_llm_guard(request, device),
                    offload=asyncio.to_thread,
                    translation_cache=state.translation_cache,
                )
                prompt_snapshot = (
                    prompt_ref_collector.snapshot()
                    if prompt_ref_collector is not None
                    else None
                )
        else:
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
                    before_llm_call=device_llm_guard(request, device),
                    offload=asyncio.to_thread,
                    allow_dictionary_fallback=use_dictionary_fallback,
                    translation_cache=state.translation_cache,
                )
                prompt_snapshot = (
                    prompt_ref_collector.snapshot()
                    if prompt_ref_collector is not None
                    else None
                )

        await finish_llm_stage(outcome, is_error=outcome.kind == KIND_ERROR)
        if is_protected:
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
        if outcome.kind == KIND_ERROR:
            raise_if_llm_error(request, outcome, outcome.error_code)
        if not is_protected and outcome.kind == KIND_LLM and not llm_configured(
            llm_config=effective_llm_config(request.app)
        ):
            LOGGER.info(
                "translation refused: no model configured request_id=%s",
                request_id(request),
            )
            raise ApiError(ERROR_LLM_UNAVAILABLE, "no translation model is configured")

    payload: dict[str, Any] = {
        "kind": outcome.kind,
        "text": outcome.text,
        "direction": outcome.direction,
        "dictionary_miss": outcome.dictionary_miss,
        "request_id": request_id(request),
    }
    if is_protected:
        payload["protected_used"] = outcome.protected_used
        payload["visible_segments" if is_compat else "translated_segments"] = list(
            outcome.translated_segments
        )
    if prompt_snapshot is not None:
        if is_protected or body.allow_long_text:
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
    return JSONResponse(content=payload)
