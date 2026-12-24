"""Request-scoped guards and header negotiation every handler depends on.

A handler states what a request has to be — an authenticated device with the
scope, that device still active when expensive work starts and again before the
answer is written, a per-device window that still admits this call, a request
feature this protocol version understands — and this module answers it. It sits
below the routes and above the credential store.

It is separate from :mod:`wuwaterm_api.app` on purpose: the app factory mounts
the routers, so a route that imported the factory would be a cycle. Everything
here is written against ``request.app.state``; the device store, the three
rate-limit windows, the LLM call budget and the bounded credential pool are all
created by ``create_app`` and nothing in this module builds them. The
dictionary, the knowledge base, the translator and the model settings are the
exception: a handler reads those through :func:`core_services`.

Blocking credential work runs on that dedicated pool rather than on the
process-wide default executor, and the reasoning for that is on
:func:`in_credential_pool`.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import logging
import sqlite3
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from contextvars import ContextVar
from typing import Annotated, Any

import anyio
import anyio.lowlevel
from fastapi import Depends, FastAPI, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from wuwaterm.application import (
    CAPABILITY_HYBRID_RAG,
    CAPABILITY_KNOWLEDGE_RETRIEVAL,
    DocumentRuntime,
    ERROR_FORBIDDEN,
    ERROR_INTERNAL,
    ERROR_INVALID_REQUEST,
    ERROR_UNAUTHORIZED,
    LLMFailureDiagnostic,
    LLMTranslationError,
    LlmCallGuard,
    REVIEW_FEATURE_AMBIGUOUS_MENTION,
    SlidingWindowRateLimiter,
    service_capabilities,
)
from wuwaterm.logging_utils import redact_id
from wuwaterm.request_trace import STAGE_POSTPROCESS, deadline_expired, set_stage

from .auth import SCOPE_META, Device, DeviceStore
from .errors import (
    RATE_LIMIT_CAUSE_AUTH_CAPACITY,
    RATE_LIMIT_CAUSE_DEVICE_WINDOW,
    ApiError,
    rate_limited,
)
from .request_record import request_id, route_label


LOGGER = logging.getLogger("wuwaterm_api")


def core_services(request: Request) -> Any:
    """The dictionary, knowledge base, translator and model settings to use.

    In local managed mode these are the generation the request has held since it
    arrived (:class:`~wuwaterm_api.local.LocalRuntimeMiddleware`), so a swap
    cannot change them halfway; ``app.state`` does not carry them there. Every
    other deployment opens them once, on ``app.state``, under the same names.
    """
    return getattr(request.state, "core_generation", request.app.state)


def release_document_slot(request: Request) -> None:
    """Release the read/replay permit before translation or on early exit."""
    slot = request.scope["state"].pop("document_slot", None)
    if slot is not None:
        slot.release()


@asynccontextmanager
async def document_runtime(request: Request) -> AsyncIterator[DocumentRuntime]:
    """Hold a consistent translator, dictionary and model for one unit."""
    state = request.app.state
    runtime = state.local_runtime
    services = state if runtime is None else runtime.acquire()
    try:
        yield DocumentRuntime(
            services.term_service, services.translator, services.llm_config,
            state.translation_cache,
        )
    finally:
        if runtime is not None:
            runtime.release(services)


# --------------------------------------------------------------------------
# Request feature negotiation
# --------------------------------------------------------------------------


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


def parse_feature_header(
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


def meta_features(request: Request) -> frozenset[str]:
    """Parse the caller's meta feature header, failing closed."""
    return parse_feature_header(
        request, META_FEATURES_HEADER, META_FEATURES, label="meta"
    )


def review_features(request: Request, review_version: str) -> frozenset[str]:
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
    tokens = parse_feature_header(
        request, REVIEW_FEATURES_HEADER, REVIEW_FEATURES, label="review"
    )
    if REVIEW_FEATURE_AMBIGUOUS_MENTION in tokens and REVIEW_FEATURE_REASON not in tokens:
        raise ApiError(
            ERROR_INVALID_REQUEST, "ambiguous-mention-v1 requires reason-v1"
        )
    return tokens


# --------------------------------------------------------------------------
# The deadline a request runs under
#
# ``TimeoutMiddleware`` opens the cancel scope and publishes it here; the
# model-call guards below read it back so a spent deadline is reported as the
# 504 it is.
# --------------------------------------------------------------------------


ACTIVE_REQUEST_TIMEOUT_SCOPE: ContextVar[anyio.CancelScope | None] = ContextVar(
    "ACTIVE_REQUEST_TIMEOUT_SCOPE", default=None
)


async def abort_if_request_deadline_expired(outcome: object) -> None:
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
    cancel_scope = ACTIVE_REQUEST_TIMEOUT_SCOPE.get()
    if cancel_scope is None:
        return
    cancel_scope.cancel()
    await anyio.lowlevel.checkpoint()


# --------------------------------------------------------------------------
# Credential store and admission
# --------------------------------------------------------------------------


# The bearer scheme is declared so a generated client can configure the
# credential. auto_error is off because this API answers with its own envelope
# instead of the framework's default body.
BEARER_SCHEME = HTTPBearer(auto_error=False, description="Device token.")


def log_llm_failure_diagnostic(request: Request, outcome: object) -> None:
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
            request_id(request),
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


def new_credential_pool(max_workers: int) -> concurrent.futures.ThreadPoolExecutor:
    """A pool whose WIDTH is the bound on concurrent credential-store work."""
    return concurrent.futures.ThreadPoolExecutor(
        max_workers=max_workers, thread_name_prefix="wuwaterm-credential"
    )


async def in_credential_pool(app: FastAPI, func, *args):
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


async def run_credential_store_call(
    request: Request,
    func,
    *args,
    error_log: str,
    error_message: str,
    serve_on_error: bool | None = None,
):
    try:
        return await in_credential_pool(request.app, func, *args), False
    except (sqlite3.Error, OSError, CredentialPoolClosed):
        if serve_on_error is None:
            LOGGER.warning(
                f"{error_log} route=%s request_id=%s",
                route_label(request),
                request_id(request),
            )
        else:
            LOGGER.warning(
                f"{error_log} route=%s request_id=%s serve=%s",
                route_label(request),
                request_id(request),
                serve_on_error,
            )
            if serve_on_error:
                return None, True
        raise ApiError(ERROR_INTERNAL, error_message, status_code=503)


async def require_active_device(
    request: Request, device: Device, *, serve_on_store_error: bool = False
) -> None:
    """Refuse if the device was revoked while this request was in flight."""
    active, served_on_error = await run_credential_store_call(
        request,
        request.app.state.device_store.is_active,
        device.device_id,
        error_log="device re-check store error",
        error_message="device re-check is temporarily unavailable",
        serve_on_error=serve_on_store_error,
    )
    if served_on_error:
        return
    if not active:
        LOGGER.info(
            "device revoked in flight route=%s request_id=%s",
            route_label(request),
            request_id(request),
        )
        raise ApiError(ERROR_UNAUTHORIZED)


@asynccontextmanager
async def active_device_window(request: Request, device: Device):
    """Recheck device revocation before expensive work and again before serving."""
    await require_active_device(request, device)
    yield
    await require_active_device(request, device, serve_on_store_error=True)


def device_llm_guard(request: Request, device: Device) -> LlmCallGuard:
    """Recheck the device, then spend the shared budget inside the model slot."""

    async def before_llm_call() -> None:
        await require_active_device(request, device)
        budget = request.app.state.llm_budget
        try:
            budget()
        except LLMTranslationError:
            # A provider quota refusal has the same public error code. Only
            # a local refusal has a window whose recovery time we know.
            if getattr(request.state, "document_device", None) is not None:
                request.state.document_retry_after = budget.retry_after()
            raise

    return before_llm_call


async def verified_device(
    request: Request,
    presented: HTTPAuthorizationCredentials | None,
) -> Device:
    if presented is None or presented.scheme.lower() != "bearer":
        raise ApiError(ERROR_UNAUTHORIZED)
    store: DeviceStore = request.app.state.device_store
    slots = request.app.state.auth_slots
    token = presented.credentials.strip()
    if not slots.acquire(blocking=False):
        LOGGER.info(
            "auth admission shed route=%s request_id=%s",
            route_label(request),
            request_id(request),
        )
        # No Retry-After: this bound is a count of in-flight verifications, not
        # a window, so any number would be invented.
        raise rate_limited(RATE_LIMIT_CAUSE_AUTH_CAPACITY)
    try:
        device, _ = await run_credential_store_call(
            request,
            store.authenticate,
            token,
            error_log="credential store error on verification",
            error_message="credential store is temporarily unavailable",
        )
    finally:
        slots.release()
    if device is None:
        LOGGER.info(
            "auth rejected route=%s request_id=%s",
            route_label(request),
            request_id(request),
        )
        raise ApiError(ERROR_UNAUTHORIZED)
    request.state.device = device
    return device


async def authenticated_device(
    request: Request,
    presented: Annotated[
        HTTPAuthorizationCredentials | None, Depends(BEARER_SCHEME)
    ] = None,
) -> Device:
    # The document body gate already charged the admission window.
    admitted: Device | None = getattr(request.state, "document_device", None)
    if admitted is not None:
        return admitted
    device = await verified_device(request, presented)
    store: DeviceStore = request.app.state.device_store
    if not request.app.state.rate_limiter.allow(device.device_id):
        LOGGER.info(
            "rate limited device=%s request_id=%s",
            redact_id(device.device_id),
            request_id(request),
        )
        raise rate_limited(
            RATE_LIMIT_CAUSE_DEVICE_WINDOW,
            request.app.state.rate_limiter.retry_after(device.device_id),
        )
    updated, _ = await run_credential_store_call(
        request,
        store.record_use,
        device.device_id,
        error_log="credential store error on admission",
        error_message="credential store is temporarily unavailable",
    )
    if updated != 1:
        LOGGER.info(
            "auth rejected: device revoked in flight route=%s request_id=%s",
            route_label(request),
            request_id(request),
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
    return await probe_device(
        request, presented, request.app.state.auth_status_rate_limiter, "auth status"
    )


async def capabilities_device(
    request: Request,
    presented: Annotated[
        HTTPAuthorizationCredentials | None, Depends(BEARER_SCHEME)
    ] = None,
) -> Device:
    """Same probe rules as auth status, with an independent per-device window."""
    return await probe_device(
        request, presented, request.app.state.capabilities_rate_limiter, "capabilities"
    )


async def probe_device(
    request: Request,
    presented: HTTPAuthorizationCredentials | None,
    limiter: SlidingWindowRateLimiter,
    label: str,
) -> Device:
    device = await verified_device(request, presented)
    if not device.has_scope(SCOPE_META):
        raise ApiError(ERROR_FORBIDDEN)
    if not limiter.allow(device.device_id):
        LOGGER.info(
            "%s rate limited device=%s request_id=%s",
            label,
            redact_id(device.device_id),
            request_id(request),
        )
        raise rate_limited(
            RATE_LIMIT_CAUSE_DEVICE_WINDOW,
            limiter.retry_after(device.device_id),
        )
    await require_active_device(request, device, serve_on_store_error=False)
    return device


def require_dictionary_ready(request: Request) -> None:
    """Refuse a dictionary-backed route while the managed generation is unready.

    Only a managed process can be serving without a dictionary: on a first run
    its generation points the term service at a path that deliberately does not
    exist (``LocalDataLayout.unready_terms_path``), so a query raises
    ``FileNotFoundError`` and would surface as a 500. The answer comes from the
    generation this request holds, so a concurrent import or update cannot swap
    it underneath this request and the next one already sees the generation that
    was published.

    A process with no local runtime is left exactly as it was: a normal
    deployment has no generation to consult, so a genuinely broken database
    still reaches its own error handling instead of being relabelled "not
    ready". That is the line this guard must not cross - it refuses the known
    first-run state, it never turns an arbitrary failure into a 503.
    """
    services = core_services(request)
    if getattr(request.state, "document_device", None) is not None:
        runtime = request.app.state.local_runtime
        if runtime is not None:
            # Inspect only the immutable readiness flag. Each unit takes
            # its own lease when it actually needs the live handles.
            services = runtime.generation
    if getattr(services, "terms_ready", True):
        return
    LOGGER.warning(
        "dictionary not ready route=%s request_id=%s",
        route_label(request),
        request_id(request),
    )
    raise ApiError(ERROR_INTERNAL, "the dictionary is not ready", status_code=503)


def require_scope(scope: str, *, dictionary_backed: bool = True):
    async def dependency(
        request: Request,
        device: Annotated[Device, Depends(authenticated_device)],
    ) -> Device:
        if not device.has_scope(scope):
            raise ApiError(ERROR_FORBIDDEN)
        # After authentication and the scope check, so an unauthenticated
        # caller still gets 401 and never learns the readiness state, and
        # before the handler touches the term service. A handler that answers
        # from memory alone (structure checks) is not dictionary-backed: it
        # keeps its scope, window and authentication, and answers on a first
        # run instead of inheriting this refusal.
        if dictionary_backed:
            require_dictionary_ready(request)
        return device

    return dependency


# --------------------------------------------------------------------------
# Capabilities and the model stage
# --------------------------------------------------------------------------


def current_capabilities(services: Any) -> tuple[str, ...]:
    if not getattr(services, "terms_ready", True):
        # First run: no dictionary exists yet, so only the capabilities that
        # answer from memory can actually work - whatever model happens to be
        # configured. After the first import the generation is ready and the
        # full probe below runs again.
        return service_capabilities(
            dictionary_ready=False,
            llm_config=services.llm_config,
        )
    kb_status = services.knowledge_runtime.status(services.term_service)
    probe = getattr(services.term_service, "localized_terms_available", None)
    localized_terms = bool(probe()) if callable(probe) else False
    return service_capabilities(
        knowledge_retrieval_available=kb_status.available,
        localized_terms_available=localized_terms,
        llm_config=services.llm_config,
    )


async def check_retrieval_mode_capabilities(
    request: Request, requested_mode: str | None
) -> None:
    if requested_mode not in ("lexical", "hybrid"):
        return
    caps = await asyncio.to_thread(current_capabilities, core_services(request))
    if requested_mode == "lexical" and CAPABILITY_KNOWLEDGE_RETRIEVAL not in caps:
        raise ApiError(
            ERROR_INVALID_REQUEST,
            f"{CAPABILITY_KNOWLEDGE_RETRIEVAL} capability is not enabled",
        )
    if requested_mode == "hybrid" and (
        CAPABILITY_KNOWLEDGE_RETRIEVAL not in caps or CAPABILITY_HYBRID_RAG not in caps
    ):
        raise ApiError(
            ERROR_INVALID_REQUEST, f"{CAPABILITY_HYBRID_RAG} capability is not enabled"
        )


async def finish_llm_stage(outcome: object, *, is_error: bool) -> None:
    if is_error:
        await abort_if_request_deadline_expired(outcome)
    set_stage(STAGE_POSTPROCESS)


def raise_if_llm_error(
    request: Request, outcome: object, error_code: str | None
) -> None:
    log_llm_failure_diagnostic(request, outcome)
    raise ApiError(error_code or ERROR_INTERNAL)
