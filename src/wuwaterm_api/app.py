"""FastAPI application for the wuwaterm HTTP adapter.

This module is the assembly: the app factory, the middleware stack, the error
envelope's handlers, the OpenAPI client limits, and nothing else. The endpoints
live in :mod:`wuwaterm_api.routes` (one module per tag), the guards they depend
on in :mod:`wuwaterm_api.dependencies`, the published wire models in
:mod:`wuwaterm_api.schemas`, and the sanitized request record in
:mod:`wuwaterm_api.request_record`.

Design constraints that show up all over this module:

* Plain text only. The Telegram HTML path is an adapter extension injected by
  the bot; this adapter injects no markup translator, so rich-text markup can
  never leak into the HTTP contract.
* Every failure renders the same envelope with an enumerated code
  (see :mod:`wuwaterm_api.errors`), so a client can branch on ``code`` and
  never on prose.
* Budgets are per process. This adapter has its own translator instance,
  its own LLM concurrency slot count and its own per-minute call budget; they
  are never described as global.
* Three layers are plain ASGI on purpose, in the order that makes a deadline
  cancel the work it owns; see :class:`TimeoutMiddleware`.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import threading
import time
import uuid
from contextlib import asynccontextmanager
from importlib.metadata import PackageNotFoundError, version as package_version
from typing import Any

import anyio
from fastapi import FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette._utils import get_route_path
from starlette.datastructures import MutableHeaders
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.requests import ClientDisconnect
from starlette.staticfiles import StaticFiles
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from wuwaterm.application import (
    ERROR_FORBIDDEN,
    ERROR_INTERNAL,
    ERROR_INPUT_TOO_LONG,
    ERROR_INVALID_REQUEST,
    ERROR_PAYLOAD_TOO_LARGE,
    ERROR_RATE_LIMITED,
    ERROR_UNAUTHORIZED,
    REVIEW_MAX_SIDE_SCALARS,
    KnowledgeRuntime,
    LlmCallBudget,
    SlidingWindowRateLimiter,
    build_knowledge_runtime,
    build_term_service,
    build_translation_cache,
    build_translator,
)
from wuwaterm.request_trace import (
    STAGE_DONE,
    UNKNOWN_VALUE,
    RuntimeMetrics,
    current as current_trace,
    log_strategy_summary,
    mark_timed_out,
    reset as reset_trace,
    set_deadline,
    set_stage,
    start as start_trace,
    timing_fields,
)
from wuwaterm.translation_policy import LLM_INPUT_CHAR_LIMIT

from . import API_VERSION, TERM_QUERY_MAX_LENGTH
from .auth import SCOPE_TRANSLATE, DeviceStore
from .dependencies import (
    ACTIVE_REQUEST_TIMEOUT_SCOPE,
    BEARER_SCHEME,
    authenticated_device,
    new_credential_pool,
    release_document_slot,
)
from .errors import MESSAGE_BY_CODE, ApiError, error_body
from .local import (
    LOCAL_CONTROL_RATE_LIMIT_PER_MINUTE,
    LocalDeviceStore,
    LocalRuntime,
    LocalRuntimeMiddleware,
)
from .request_record import (
    LAUNCH_PREFIX,
    log_request_completed,
    request_id,
    route_label,
)
from .routes import dictionary as dictionary_routes
from .routes import documents as document_routes
from .routes import local_control as local_control_routes
from .routes import review as review_routes
from .routes import system as system_routes
from .routes import translate as translate_routes
from .routes import workbench as workbench_routes
from .routes.system import AUTH_STATUS_PATH
from .settings import DEFAULT_LONG_TEXT_INPUT_LIMIT
from .workbench import (
    LocalWorkbench,
    WorkbenchMiddleware,
    WorkbenchMount,
    register_web_mime_types,
)


# Framework-raised routing failures mapped onto the published vocabulary.
_ROUTING_ERROR_CODES = {
    400: ERROR_INVALID_REQUEST,
    401: ERROR_UNAUTHORIZED,
    403: ERROR_FORBIDDEN,
    404: ERROR_INVALID_REQUEST,
    405: ERROR_INVALID_REQUEST,
    413: ERROR_PAYLOAD_TOO_LARGE,
    429: ERROR_RATE_LIMITED,
}

LOGGER = logging.getLogger("wuwaterm_api")

REQUEST_ID_HEADER = "X-Request-Id"

# A caller that went away before this process could answer. Not an HTTP status
# any client receives: it is what the record says instead of the seeded 500.
CLIENT_GONE_STATUS = 499

# Hard wall-clock ceiling for the SSE streaming translation endpoint. Heartbeat
# keepalives run inside this cancel scope and never extend this deadline.
TRANSLATION_STREAM_PATH = f"/{API_VERSION}/translations/stream"
DOCUMENT_TRANSLATION_PATH = f"/{API_VERSION}/documents/translations"
DOCUMENT_BODY_LIMIT = 4 * 1024 * 1024
DEFAULT_STREAM_TIMEOUT_SECONDS = 300.0
MAX_STREAM_TIMEOUT_SECONDS = 600.0


def service_version() -> str:
    try:
        return package_version("wuwaterm")
    except PackageNotFoundError:  # pragma: no cover - only in odd installs
        return "unknown"


# --------------------------------------------------------------------------
# Middleware
# --------------------------------------------------------------------------


def _new_request_id() -> str:
    return uuid.uuid4().hex


def _status_response_headers(request: Request) -> dict[str, str]:
    """Keep authentication status responses out of caches, including errors."""
    if request.url.path == AUTH_STATUS_PATH:
        return {"Cache-Control": "no-store"}
    if request.url.path == LAUNCH_PREFIX or request.url.path.startswith(
        f"{LAUNCH_PREFIX}/"
    ):
        # The launch link carries a one-time code; the redirect that spends it
        # and the refusal that does not are both worth keeping out of caches.
        return {"Cache-Control": "no-store"}
    if request.url.path == "/v1/local" or request.url.path.startswith(
        "/v1/local/"
    ):
        # The local control surface answers with live process state and may
        # carry a just-updated configuration; no part of it is cacheable.
        return {"Cache-Control": "no-store"}
    return {}


class _ResponseExchange:
    """Relay messages downstream while recording what was actually sent.

    A layer that wants to answer on the caller's behalf needs to know whether
    the exchange below it has already started speaking. Sending a SECOND
    ``http.response.start`` corrupts the exchange for an ASGI server, so a layer
    that discovers after the fact that it must answer for a request it no longer
    owns can only do that while nothing was sent yet — and it has to KNOW which
    case it is in rather than assume.

    ``started`` is set BEFORE the outer ``send`` is awaited, not after it
    returns, and that ordering is the whole point of this class. An ASGI ``send``
    is the point where the status line is committed to the socket; the await
    around it can suspend afterwards (a drain, a TLS write, backpressure), and a
    deadline firing in that window must not conclude that nothing was sent. Read
    the other way round, this class reported ``[200, 504]`` to the server for a
    response that had in fact already started — measured, not theorised.
    """

    def __init__(self, send: Send) -> None:
        self._send = send
        self.started = False
        self.completed = False
        self.status_code: int | None = None

    async def send(self, message: Message) -> None:
        if message["type"] == "http.response.start":
            # Committed to the wire by the call below, whatever that call then
            # does: from here on a second status line must never be written.
            self.started = True
            self.status_code = int(message["status"])
        elif message["type"] == "http.response.body" and not message.get(
            "more_body", False
        ):
            self.completed = True
        await self._send(message)

    async def close_body(self) -> None:
        """Finish a response whose body was abandoned at its deadline.

        A no-op when the body already completed, so this is safe to call on
        every timeout. ``suppress(Exception)`` at the call site is deliberate:
        a server that has already dropped the connection raises here, and that
        is not a second fault worth reporting — the timeout already was one.
        """
        if self.completed:
            return
        await self._send({"type": "http.response.body", "body": b"", "more_body": False})


class RequestIdMiddleware:
    """Mint the correlation id, and record how the request ended.

    A caller-supplied ``X-Request-Id`` used to be accepted when it matched a
    charset that ALSO matches the token shape ``wtd1.<id>.<secret>``, and it was
    then echoed into the auth-reject log line and into the HTTP error envelope.
    A request could therefore route its own credential straight into the logs
    and into a response body. The correlation id is now always generated
    server-side and the inbound header is ignored entirely, so nothing a caller
    sends can be logged or echoed. The generated id is still returned in the
    response header for correlation.

    The completion record lives HERE rather than in a middleware of its own for
    two reasons. This is the outermost layer, so a request refused by the body
    cap or the time budget — before anything is routed — is recorded exactly
    like one that reached a handler; and the id being recorded is the same
    object this layer minted, so a client's report and the server's record
    cannot drift apart through a second lookup.

    The record is emitted from ``finally`` because the application's own
    ``Exception`` handler runs OUTSIDE every user middleware: an unhandled
    failure passes straight through this layer, and the request most worth
    having a record of would otherwise be the one that produces none.

    This layer also BEGINS the request trace, which is the one place that can:
    it is the outermost layer, so everything below it — including a request
    refused before it was routed — is inside the trace it starts. Below it,
    stage marks mutate that object (see :mod:`wuwaterm.request_trace` for why a
    mutation rather than a rebinding), and the ``finally`` resets the variable
    so nothing survives into a context this request owned.

    Plain ASGI rather than ``BaseHTTPMiddleware``. The latter runs the rest of
    the stack in a child task and hands the response back through a stream, so
    a deadline above it can end the exchange while that task keeps running —
    which is exactly the leak this stack was rebuilt to close. A plain wrapper
    also means the header is written where the status line is, instead of a
    second ``http.response.start`` being synthesised.
    """

    def __init__(self, app: ASGIApp, metrics: RuntimeMetrics | None = None) -> None:
        self.app = app
        self.metrics = metrics

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        request = Request(scope, receive)
        correlation_id = _new_request_id()
        request.state.request_id = correlation_id
        cache_headers = _status_response_headers(request)
        trace = start_trace()
        started = time.perf_counter()
        # What the caller gets when the exception escapes to the handler
        # outside this middleware; overwritten as soon as a response exists.
        status_code = 500

        async def sending(message: Message) -> None:
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = int(message["status"])
                headers = MutableHeaders(raw=list(message.get("headers") or []))
                headers[REQUEST_ID_HEADER] = correlation_id
                for name, value in cache_headers.items():
                    headers[name] = value
                message = {**message, "headers": headers.raw}
            await send(message)

        try:
            await self.app(scope, receive, sending)
            set_stage(STAGE_DONE)
        except (ClientDisconnect, asyncio.CancelledError):
            # The caller went away, or the work was cancelled out from under
            # this task at shutdown. Either way nothing was sent, so the seeded
            # 500 would be a lie that costs an operator a hunt for a fault that
            # never happened. Measured rather than assumed: a socket hang-up
            # during the body read surfaces here as ClientDisconnect, not as
            # cancellation. Re-raised untouched — this changes what the record
            # says, not what the request does.
            status_code = CLIENT_GONE_STATUS
            raise
        finally:
            elapsed_seconds = time.perf_counter() - started
            try:
                if get_route_path(scope) == DOCUMENT_TRANSLATION_PATH:
                    LOGGER.info(
                        "document request_id=%s length=%d units=%d structures=%d result=%s",
                        correlation_id,
                        getattr(request.state, "document_length", 0),
                        getattr(request.state, "document_units", 0),
                        getattr(request.state, "document_structures", 0),
                        getattr(request.state, "document_result", status_code),
                    )
                log_request_completed(
                    request, correlation_id, status_code, elapsed_seconds
                )
                log_strategy_summary(correlation_id, trace)
                if self.metrics is not None:
                    self.metrics.record_request(
                        status_code=status_code,
                        elapsed_ms=elapsed_seconds * 1000.0,
                        trace=trace,
                        timed_out=(status_code == 504 or trace.timed_out),
                    )
            except Exception:
                # An exception raised from a `finally` REPLACES the one
                # propagating through it, so a fault while describing a request
                # would become the fault reported for it — the traceback the
                # operator needs, swapped for the one about writing it down.
                # The record is additive by construction: it can be missing, it
                # can never be the thing that goes wrong.
                #
                # Reported WITH the id and the cause: without the id this line
                # says only that some request went unrecorded, and the cause is
                # what makes it actionable. Neither can leak — every value in
                # the record is sanitised by _log_field/_log_principal BEFORE
                # LOGGER.info is reached, so nothing a caller supplied is in
                # flight by the time an exception can carry it.
                #
                # And suppressed, because the fallback goes through the SAME
                # handler chain that just failed. `logging.Handler.handle` does
                # not wrap `filter` or `emit`; it is the stdlib handler
                # implementations that catch their own errors. A handler this
                # service did not install — configure_logging deliberately does
                # not force one — can therefore raise from both calls, and the
                # second one would escape the finally and become the request's
                # outcome. Suppressing Exception and not BaseException keeps
                # cancellation propagating.
                with contextlib.suppress(Exception):
                    LOGGER.warning(
                        "request record could not be written request_id=%s",
                        correlation_id,
                        exc_info=True,
                    )
            finally:
                # The trace belongs to THIS request. Dropping the reference
                # here keeps every mark below a no-op for anything that runs
                # afterwards in the same context, which is what makes the
                # bot/CLI/embedding paths pay nothing for this module.
                reset_trace()


def _error_response(exc: ApiError, request: Request) -> JSONResponse:
    """Render the stable envelope for an answer a layer writes itself.

    A layer that synthesises a response cannot raise: the application's
    exception handlers sit INSIDE the routing app, which either never ran or has
    already unwound. It therefore builds the same document the handlers build
    and sends it itself.
    """
    return JSONResponse(
        status_code=exc.status_code,
        content=error_body(exc.code, exc.message, request_id(request)),
        headers=exc.headers or None,
    )


async def _send_error(send: Send, exc: ApiError, request: Request) -> None:
    """Send the stable envelope as the whole response, from a layer.

    ``_error_response`` builds it; this delivers it. Kept separate because the
    response object is also what a test asserts on, and because sending two
    things at one call site invites sending two on a path that must send one.
    """
    await _error_response(exc, request)(request.scope, request.receive, send)


class BodyLimitMiddleware:
    """Bound both the size and the arrival time of a request body.

    Size alone is not enough: a caller can stay under the cap and still hold a
    request open by trickling bytes. The read therefore carries its own
    deadline, because the body arrives before the handler deadline can apply to
    it. That deadline is this layer's own: it bounds the READ, and it is lifted
    as soon as the body is complete, so a handler that takes its time is not
    charged to it.

    Plain ASGI so that it can answer for the read without ending the exchange
    it has not started: a rejection here is written straight to the caller's
    ``send`` and the app below is never called at all, which is both cheaper
    and the only correct thing to do once the body has been refused.
    """

    def __init__(self, app: ASGIApp, max_body_bytes: int, read_timeout_seconds: float):
        self.app = app
        self.max_body_bytes = max_body_bytes
        self.read_timeout_seconds = read_timeout_seconds
        self.document_slots = asyncio.BoundedSemaphore(2)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        request = Request(scope, receive)
        if scope.get("method") != "POST" or get_route_path(scope) != DOCUMENT_TRANSLATION_PATH:
            await self._read(request, send, self.max_body_bytes)
            return

        # FastAPI reads a typed body before resolving dependencies. Admit
        # this larger payload here, including the normal device window.
        try:
            with anyio.fail_after(self.read_timeout_seconds):
                device = await authenticated_device(request, await BEARER_SCHEME(request))
                if not device.has_scope(SCOPE_TRANSLATE):
                    raise ApiError(ERROR_FORBIDDEN)
        except ApiError as exc:
            await _send_error(send, exc, request)
            return
        except TimeoutError:
            await _send_error(send, ApiError(ERROR_INTERNAL, status_code=504), request)
            return
        request.state.document_device = device
        await self.document_slots.acquire()
        request.state.document_slot = self.document_slots
        try:
            await self._read(request, send, DOCUMENT_BODY_LIMIT)
        finally:
            release_document_slot(request)

    async def _read(self, request: Request, send: Send, limit: int) -> None:
        declared = request.headers.get("content-length")
        if declared is not None:
            try:
                declared_length = int(declared)
            except ValueError:
                await _send_error(
                    send,
                    ApiError(ERROR_INVALID_REQUEST, "content-length is not a number"),
                    request,
                )
                return
            if declared_length < 0:
                await _send_error(
                    send,
                    ApiError(ERROR_INVALID_REQUEST, "content-length is negative"),
                    request,
                )
                return
            if declared_length > limit:
                await _send_error(send, ApiError(ERROR_PAYLOAD_TOO_LARGE), request)
                return
        # A caller can omit content-length or use chunked encoding, so the
        # header is a hint, not the enforcement point. Read incrementally and
        # abort at the cap, so an unauthenticated caller can never make this
        # process hold more than max_body_bytes of request payload.
        received = bytearray()
        try:
            with anyio.fail_after(self.read_timeout_seconds):
                async for chunk in request.stream():
                    if len(received) + len(chunk) > limit:
                        await _send_error(
                            send, ApiError(ERROR_PAYLOAD_TOO_LARGE), request
                        )
                        return
                    received.extend(chunk)
        except TimeoutError:
            LOGGER.warning(
                "request body read timed out route=%s request_id=%s",
                route_label(request),
                request_id(request),
            )
            await _send_error(
                send,
                ApiError(
                    ERROR_INTERNAL,
                    "request body did not arrive within the server time budget",
                    status_code=504,
                ),
                request,
            )
            return

        # Hand the bytes we consumed back to the app below, so the route still
        # sees its own body.
        replay = _replay(request.receive, bytes(received))
        del received
        await self.app(request.scope, replay, send)


def _replay(receive: Receive, body: bytes) -> Receive:
    """A ``receive`` that serves a body this layer already read, once.

    The bytes have arrived and been bounded; letting the app below go back to
    the wire would read the same stream a second time and would also defeat the
    point of the deadline above it — the trickle this layer refused was refused
    on THIS read. After the body there is nothing left to serve, so further
    reads go to the real channel and a disconnect is still observed normally.
    """
    pending: Message | None = {"type": "http.request", "body": body, "more_body": False}

    async def replay() -> Message:
        nonlocal pending
        if pending is not None:
            message, pending = pending, None
            return message
        return await receive()

    return replay


class TimeoutMiddleware:
    """Bound the wall-clock cost of a single request, and cancel what it owns.

    This layer is the reason the stack is plain ASGI. ``BaseHTTPMiddleware``
    runs the rest of the stack in a CHILD task and streams the response back, so
    an outer deadline ended the exchange while the child kept running: the 504
    was returned in milliseconds, and the handler went on waiting for a model
    slot and then spending a paid model call nobody would ever receive. Measured
    on the previous implementation, a request whose budget had expired still
    finished its whole handler, and ``asyncio.wait_for`` returned only once it
    had.

    Here the deadline is a cancel scope around ``await self.app(...)`` in the
    SAME task, which is what makes cancellation actually arrive: the semaphore
    waiter, the in-flight HTTPX POST and the pipeline above it are all in that
    task and below it. The exchange is ended only after that call has unwound,
    so the slot is released and the response socket is closed BEFORE the 504 is
    written — a client that retries once it has the 504 cannot find the previous
    attempt still holding the concurrency slot, and no retry or fallback below
    this layer can start a paid POST afterwards.

    Two outcomes, and the second is the one worth stating:

    * the status line has not gone out — answer 504 on the caller's behalf, as
      before;
    * the status line HAS gone out — the exchange cannot be repaired by writing
      a second status line, so it is left untouched and the record carries the
      timeout instead. This needs an outstanding body (a streamed response),
      which no route in this service produces today; the check exists so that a
      future one cannot corrupt the protocol.
    """

    def __init__(
        self,
        app: ASGIApp,
        timeout_seconds: float,
        *,
        stream_timeout_seconds: float | None = None,
    ):
        self.app = app
        self.timeout_seconds = timeout_seconds
        self.stream_timeout_seconds = (
            stream_timeout_seconds
            if stream_timeout_seconds is not None
            else min(
                max(timeout_seconds * 4.0, DEFAULT_STREAM_TIMEOUT_SECONDS),
                MAX_STREAM_TIMEOUT_SECONDS,
            )
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        request = Request(scope, receive)
        effective_timeout = (
            self.stream_timeout_seconds
            if scope.get("method") == "POST"
            and get_route_path(scope) in (TRANSLATION_STREAM_PATH, DOCUMENT_TRANSLATION_PATH)
            else self.timeout_seconds
        )
        # The guard the transport reads: from here on, no model POST for THIS
        # request may start once the budget is spent, whatever happens to the
        # cancellation chain in between.
        set_deadline(effective_timeout)
        exchange = _ResponseExchange(send)
        with anyio.CancelScope(
            deadline=anyio.current_time() + effective_timeout
        ) as cancel_scope:
            token = ACTIVE_REQUEST_TIMEOUT_SCOPE.set(cancel_scope)
            try:
                await self.app(scope, receive, exchange.send)
            finally:
                ACTIVE_REQUEST_TIMEOUT_SCOPE.reset(token)
        if not cancel_scope.cancelled_caught:
            return
        mark_timed_out()

        # The total was already on the record; what it could not say is
        # WHERE the time went, which is what the request trace keeps. The
        # cancelled handler leaves its last stage mark behind, so this line
        # names the stage the request died in and how much of its budget each
        # owner had taken: a slot it was still queued for (``llm_slot_wait``),
        # a POST the provider had not answered (``llm_post``, with the
        # in-flight part of that POST included), or this process' own work.
        # That is the whole point of the record — a timeout is not actionable
        # until it says which of the three it was.
        #
        # ``sent_status`` is what the caller was actually given. It is ``-`` on
        # the ordinary path, where the 504 below is the whole answer; a number
        # means the status line went out first and the body died after it, in
        # which case the 504 cannot be delivered and the body is closed empty
        # instead of left dangling. Either way the record is the only place the
        # timeout is reported.
        LOGGER.warning(
            "request timed out route=%s request_id=%s sent_status=%s%s",
            route_label(request),
            request_id(request),
            exchange.status_code if exchange.started else UNKNOWN_VALUE,
            timing_fields(current_trace(), include_elapsed=True, include_stage=True),
        )
        if exchange.started:
            # The status line is already on the wire, so the 504 cannot be sent:
            # a second ``http.response.start`` corrupts the exchange for a
            # server. What remains is to not leave the caller waiting for a body
            # that will never come.
            with contextlib.suppress(Exception):
                await exchange.close_body()
            return
        await _send_error(
            exchange.send,
            ApiError(
                ERROR_INTERNAL,
                "request exceeded the server time budget",
                status_code=504,
            ),
            request,
        )


# --------------------------------------------------------------------------
# Application factory
# --------------------------------------------------------------------------


OPENAPI_DESCRIPTION = """
Read-only translation surface for the Wuthering Waves terminology service.

This API is the Core HTTP surface consumed by independent clients in their
own repositories (Web, Windows desktop, and the standalone Telegram bot):
official dictionary hit first, then a trusted pinyin hit, then a
dictionary-guided model call with official terms supplied as contextual
references. Linked-channel auto-translation has specialized channel
orchestration and is not part of this API contract. Responses are plain
text; rich-text markup is never part of this
contract.

Authentication is a bearer device token issued by the operator. There is no
registration endpoint: tokens are created out of band and can be revoked.
"""


def _apply_openapi_client_limits(
    document: dict[str, Any],
    *,
    long_text_input_limit: int = DEFAULT_LONG_TEXT_INPUT_LIMIT,
) -> dict[str, Any]:
    """Publish schema-only limits after either Pydantic generation path."""
    translation_schema = document["components"]["schemas"]["TranslationRequestBody"]
    text_schema = translation_schema["properties"]["text"]
    review_properties = document["components"]["schemas"]["ReviewRequestBody"]["properties"]
    # None is an internal omitted-field sentinel, not an accepted wire value.
    for schema in (
        text_schema,
        review_properties.get("alignments"),
        review_properties.get("resolution_context"),
    ):
        if isinstance(schema, dict) and "anyOf" in schema:
            non_null = [v for v in schema.pop("anyOf", []) if v.get("type") != "null"]
            if len(non_null) == 1:
                schema.update(non_null[0])
            schema.pop("default", None)
    parameters = document["paths"][f"/{API_VERSION}/terms"]["get"]["parameters"]
    try:
        query_schema = next(p["schema"] for p in parameters if p["name"] == "q")
    except StopIteration as exc:
        raise KeyError("OpenAPI terms query parameter q is missing") from exc
    # The localized terms endpoint carries the same server-side q limit. It is
    # looked up leniently so a caller rendering a partial document keeps the
    # pre-existing behavior.
    localized_parameters = (
        document["paths"].get(f"/{API_VERSION}/terms/localized", {})
        .get("get", {})
        .get("parameters", [])
    )
    localized_query_schema = next(
        (p["schema"] for p in localized_parameters if p["name"] == "q"), None
    )

    limits = [
        (text_schema, long_text_input_limit),
        (query_schema, TERM_QUERY_MAX_LENGTH),
        (review_properties["source"], REVIEW_MAX_SIDE_SCALARS),
        (review_properties["target"], REVIEW_MAX_SIDE_SCALARS),
    ]
    if localized_query_schema is not None:
        limits.append((localized_query_schema, TERM_QUERY_MAX_LENGTH))

    for schema, limit in limits:
        nested = schema.get("json_schema_extra")
        if isinstance(nested, dict) and "maxLength" in nested:
            remaining = {k: v for k, v in nested.items() if k != "maxLength"}
            if remaining:
                schema["json_schema_extra"] = remaining
            else:
                schema.pop("json_schema_extra")
        schema["maxLength"] = limit
    translation_schema["if"] = {
        "properties": {"allow_long_text": {"const": True}},
        "required": ["allow_long_text"],
    }
    translation_schema["then"] = {"properties": {"text": {"maxLength": long_text_input_limit}}}
    translation_schema["else"] = {"properties": {"text": {"maxLength": LLM_INPUT_CHAR_LIMIT}}}
    return document


def _install_openapi_client_limits(app: FastAPI) -> None:
    from pydantic.json_schema import models_json_schema
    from .schemas import DOCUMENT_EVENT_MODELS

    render_openapi = app.openapi

    def openapi() -> dict[str, Any]:
        if app.openapi_schema is None:
            app.openapi_schema = _apply_openapi_client_limits(
                render_openapi(),
                long_text_input_limit=app.state.settings.long_text_input_limit,
            )
            # A stream has several JSON payloads behind one response type.
            # Advertise each event by name, sharing the usual component refs.
            refs, definitions = models_json_schema(
                [(model, "validation") for model in DOCUMENT_EVENT_MODELS.values()],
                ref_template="#/components/schemas/{model}",
            )
            schemas = app.openapi_schema["components"]["schemas"]
            for key, value in definitions["$defs"].items():
                schemas.setdefault(key, value)
            operation = app.openapi_schema["paths"][DOCUMENT_TRANSLATION_PATH]["post"]
            operation["x-sse-events"] = {
                name: refs[model, "validation"] for name, model in DOCUMENT_EVENT_MODELS.items()
            }
        return app.openapi_schema

    app.openapi = openapi  # type: ignore[method-assign]


def create_app(
    settings=None,
    *,
    device_store: DeviceStore | LocalDeviceStore | None = None,
    term_service=None,
    translator=None,
    knowledge_runtime: KnowledgeRuntime | None = None,
    local_managed: bool = False,
    local_runtime: LocalRuntime | None = None,
    workbench: LocalWorkbench | None = None,
) -> FastAPI:
    from .settings import (
        ApiSettings,
        DEFAULT_AUTH_STATUS_RATE_LIMIT_PER_MINUTE,
        validate_metrics_enabled_setting,
        validate_retired_web_setting,
    )

    resolved = settings or ApiSettings.from_env()
    validate_retired_web_setting(resolved.retired_web_enabled_raw)
    if workbench is not None and not local_managed:
        # The workbench is a browser front end for the managed runtime; without
        # that runtime its control routes would not exist and its session would
        # authenticate against nothing.
        raise ValueError("the local workbench requires local_managed mode")
    # Every path that serves constructs the application through here, so the
    # strict parse of the observability switch belongs here rather than in
    # from_env, which also runs for `device revoke`.
    validate_metrics_enabled_setting(resolved.metrics_enabled_raw)
    app_owns_knowledge_runtime = False

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        previous = getattr(app.state, "auth_pool", None)
        app.state.auth_pool = new_credential_pool(resolved.auth_max_concurrency)
        if previous is not None:
            previous.shutdown(wait=False, cancel_futures=True)
        async with contextlib.AsyncExitStack() as stack:
            stack.push_async_callback(
                asyncio.to_thread, app.state.auth_pool.shutdown, True, cancel_futures=True
            )
            # The managed runtime owns the current generation across hot
            # swaps; closing the handles here would close what it is still
            # serving (and close a shared knowledge runtime twice).
            if local_runtime is None:
                if (term_closer := getattr(app.state.term_service, "close", None)) is not None:
                    stack.callback(term_closer)
                if (
                    app_owns_knowledge_runtime
                    and (kb_closer := getattr(app.state.knowledge_runtime, "close", None)) is not None
                ):
                    stack.callback(kb_closer)
                if (closer := getattr(app.state.translator, "aclose", None)) is not None:
                    stack.push_async_callback(closer)
            yield

    app = FastAPI(
        title="wuwaterm API",
        version=service_version(),
        description=OPENAPI_DESCRIPTION.strip(),
        openapi_url="/openapi.json",
        docs_url=None,
        redoc_url=None,
        lifespan=lifespan,
    )

    app.state.settings = resolved
    app.state.local_managed = local_managed
    app.state.local_runtime = local_runtime
    # Browser door state: the launch code, the live sessions and the static
    # build directory. None outside workbench mode, where no route or
    # middleware reads it.
    app.state.workbench = workbench
    app.state.device_store = (
        device_store
        if device_store is not None
        else DeviceStore(
            resolved.device_db_path,
            guard_legacy_default=resolved.device_db_is_default,
        )
    )
    if local_runtime is None:
        # Managed deployments lease these resources per request or per
        # document unit. Nothing is left here to go stale.
        app.state.term_service = term_service or build_term_service(resolved.db_path)
        if knowledge_runtime is not None:
            app.state.knowledge_runtime = knowledge_runtime
        elif translator is not None and isinstance(
            (translator_kb := getattr(translator, "knowledge_runtime", None)),
            KnowledgeRuntime,
        ) and (
            resolved.knowledge_db_path is None
            or translator_kb.path == resolved.knowledge_db_path
        ):
            app.state.knowledge_runtime = translator_kb
        else:
            kb_path = (
                resolved.knowledge_db_path
                if resolved.knowledge_db_path is not None
                else (getattr(translator, "knowledge_db_path", None) if translator is not None else None)
            )
            app.state.knowledge_runtime = build_knowledge_runtime(kb_path, logger=LOGGER)
            app_owns_knowledge_runtime = True
        app.state.translator = translator or build_translator(
            resolved.db_path,
            service=app.state.term_service,
            timeout=resolved.llm_timeout_seconds,
            max_concurrency=resolved.llm_max_concurrency,
            max_transient_retries=resolved.llm_max_transient_retries,
            en_zh_protocol=True,
            knowledge_runtime=app.state.knowledge_runtime,
        )
        if app.state.knowledge_runtime.path is not None:
            # Validate once at startup so missing or revision-mismatched files log a
            # sanitized warning immediately and degrade safely without blocking serve.
            app.state.knowledge_runtime.status(app.state.term_service)
        # No explicit configuration: the model settings come from the environment.
        app.state.llm_config = None
    app.state.rate_limiter = SlidingWindowRateLimiter(
        limit=resolved.rate_limit_per_minute
    )
    app.state.auth_status_rate_limiter = SlidingWindowRateLimiter(
        limit=DEFAULT_AUTH_STATUS_RATE_LIMIT_PER_MINUTE
    )
    app.state.capabilities_rate_limiter = SlidingWindowRateLimiter(
        limit=DEFAULT_AUTH_STATUS_RATE_LIMIT_PER_MINUTE
    )
    if local_managed:
        # Independent of the business window: a desktop polling status must
        # not spend translation allowance, and the control surface is small.
        app.state.local_control_rate_limiter = SlidingWindowRateLimiter(
            limit=LOCAL_CONTROL_RATE_LIMIT_PER_MINUTE
        )
        if local_runtime is not None:
            # Document streams take shorter leases in document_runtime.
            app.add_middleware(LocalRuntimeMiddleware, runtime=local_runtime)
    app.state.llm_budget = LlmCallBudget(resolved.llm_calls_per_minute)
    app.state.translation_cache = build_translation_cache(
        max_entries=resolved.translation_cache_max_entries,
        ttl_seconds=float(resolved.translation_cache_ttl_seconds),
    )
    app.state.metrics = RuntimeMetrics()
    # Two halves of one mechanism, both sized by auth_max_concurrency:
    # `auth_slots` decides ADMISSION without queuing (full -> 429, and no
    # scrypt is ever scheduled), `auth_pool` is the BOUND on how many
    # credential-store calls actually run at once. See
    # dependencies.in_credential_pool for why neither alone is enough. Threads
    # are created on demand, so an app that never authenticates never starts
    # one.
    app.state.auth_slots = threading.BoundedSemaphore(resolved.auth_max_concurrency)
    app.state.auth_pool = new_credential_pool(resolved.auth_max_concurrency)

    # Added last == outermost: the request id wraps everything, so even a
    # failure produced by an inner middleware carries it. The body read and the
    # handler each carry the same time budget, applied where each of them
    # actually runs.
    #
    # The order is also the cancellation order. Each of these is plain ASGI, so
    # the deadline below wraps the body read and the handler in the SAME task
    # and cancelling it reaches them; keeping them here, in this order, is what
    # makes the 504 mean the work has actually stopped rather than merely been
    # given up on.
    app.add_middleware(
        TimeoutMiddleware, timeout_seconds=resolved.request_timeout_seconds
    )
    app.add_middleware(
        BodyLimitMiddleware,
        max_body_bytes=resolved.max_body_bytes,
        read_timeout_seconds=resolved.request_timeout_seconds,
    )
    if workbench is not None:
        # Inside the request record (so a refusal is logged) and outside the
        # body read (so a cross-origin request is refused before its body is
        # read at all).
        app.add_middleware(WorkbenchMiddleware, workbench=workbench)
    app.add_middleware(RequestIdMiddleware, metrics=app.state.metrics)

    _register_error_handlers(app)
    _register_routes(app)
    _install_openapi_client_limits(app)
    return app


def _register_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(ApiError)
    async def _api_error(request: Request, exc: ApiError) -> Response:
        return _error_response(exc, request)

    @app.exception_handler(RequestValidationError)
    async def _validation_error(
        request: Request, exc: RequestValidationError
    ) -> Response:
        if get_route_path(request.scope) == DOCUMENT_TRANSLATION_PATH:
            if any(e["type"] == "string_too_long" and e["loc"] == ("body", "source")
                   for e in exc.errors()):
                return _error_response(ApiError(ERROR_INPUT_TOO_LONG), request)
            return _error_response(ApiError(ERROR_INVALID_REQUEST, status_code=422), request)
        # The raw pydantic report can echo the submitted text back; the stable
        # envelope deliberately does not.
        return JSONResponse(
            status_code=400,
            content=error_body(
                ERROR_INVALID_REQUEST,
                "request payload is not valid",
                request_id(request),
            ),
        )

    @app.exception_handler(StarletteHTTPException)
    async def _http_error(request: Request, exc: StarletteHTTPException) -> Response:
        # Unknown paths and unsupported methods are routing failures raised by
        # the framework, not by this application. Without this handler they
        # would answer with the framework's default body and break the one
        # documented non-2xx shape.
        code = _ROUTING_ERROR_CODES.get(exc.status_code, ERROR_INTERNAL)
        return JSONResponse(
            status_code=exc.status_code,
            content=error_body(
                code, MESSAGE_BY_CODE.get(code, "internal error"), request_id(request)
            ),
        )

    @app.exception_handler(Exception)
    async def _unhandled(request: Request, exc: Exception) -> Response:
        LOGGER.exception(
            "unhandled error route=%s request_id=%s",
            route_label(request),
            request_id(request),
        )
        headers = _status_response_headers(request)
        if headers:
            headers[REQUEST_ID_HEADER] = request_id(request)
        return JSONResponse(
            status_code=500,
            content=error_body(ERROR_INTERNAL, "internal error", request_id(request)),
            headers=headers,
        )


# --------------------------------------------------------------------------
# Route mounting
#
# One include per module, so the surface this process serves is readable in
# one place. Order does not affect matching: every path here is a literal, and
# the framework names an unsupported method by the template it partially
# matched, not by the first route that could have.
# --------------------------------------------------------------------------


def _register_routes(app: FastAPI) -> None:
    app.include_router(system_routes.router)
    app.include_router(dictionary_routes.router)
    app.include_router(translate_routes.router)
    app.include_router(document_routes.router)
    app.include_router(review_routes.router)

    # Registered only when the operator turned it on. An unregistered path
    # answers the routing 404 for every method, which is exactly what "this host
    # does not serve metrics" should look like externally; leaving the route in
    # place and refusing inside it would answer 405 to a POST and so confirm
    # that something is mounted there.
    if app.state.settings.metrics_enabled:
        app.include_router(system_routes.metrics_router)
    if app.state.local_managed:
        # Only a desktop-managed process mounts the control surface. A normal
        # or VPS deployment leaves every /v1/local path unregistered, which is
        # the routing 404 rather than a route that refuses inside. The browser
        # workbench gets the four operations it is allowed to drive, built from
        # those same endpoints.
        if app.state.workbench is not None:
            app.include_router(workbench_routes.browser_local_router)
        else:
            app.include_router(local_control_routes.router)
    if app.state.workbench is not None:
        # The launch link is the only browser entry point; the page and its
        # assets are mounted below it, after every API route so /v1 is never
        # shadowed by the static tree.
        app.include_router(workbench_routes.router)
        register_web_mime_types()
        # Appended rather than app.mount(): the Mount subclass declines the
        # paths the API owns, and mount() would wrap it in a plain Mount that
        # matches everything first.
        app.router.routes.append(
            WorkbenchMount(
                "/",
                app=StaticFiles(directory=app.state.workbench.web_dir, html=True),
                name="workbench",
            )
        )
