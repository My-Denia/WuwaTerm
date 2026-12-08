"""FastAPI application for the wuwaterm HTTP adapter.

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
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import logging
import re
import sqlite3
import threading
import time
import uuid
from contextlib import asynccontextmanager
from contextvars import ContextVar
from importlib.metadata import PackageNotFoundError, version as package_version
from typing import Annotated, Any
from urllib.parse import unquote

import anyio
import anyio.lowlevel
from fastapi import Depends, FastAPI, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from starlette.datastructures import MutableHeaders
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.requests import ClientDisconnect
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from wuwaterm.application import (
    CAPABILITY_HYBRID_RAG,
    CAPABILITY_KNOWLEDGE_RETRIEVAL,
    ERROR_FORBIDDEN,
    ERROR_INPUT_TOO_LONG,
    ERROR_KNOWLEDGE_UNAVAILABLE,
    ERROR_LLM_UNAVAILABLE,
    ERROR_INTERNAL,
    ERROR_INVALID_REQUEST,
    ERROR_PAYLOAD_TOO_LARGE,
    ERROR_RATE_LIMITED,
    ERROR_UNAUTHORIZED,
    KIND_ERROR,
    KIND_LLM,
    PROMPT_REFERENCES_MAX_ATTACHMENT_BYTES,
    PROMPT_REFERENCES_MAX_RESPONSE_BYTES,
    PROTECTED_MAX_STRUCTURES,
    REVIEW_DENSE_MAX_FINDINGS,
    REVIEW_FEATURE_AMBIGUOUS_MENTION,
    REVIEW_MAX_FINDINGS,
    REVIEW_MAX_SIDE_SCALARS,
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
    KnowledgeRuntime,
    KnowledgeUnavailableError,
    LLMFailureDiagnostic,
    LlmCallBudget,
    ProtectedStructure,
    ProtectedTranslationJob,
    RepairEdit,
    SemanticReviewJob,
    LlmCallGuard,
    ReviewRequestError,
    SlidingWindowRateLimiter,
    StructureCheckSegment,
    TargetedReviewSegment,
    TranslationJob,
    build_knowledge_runtime,
    build_term_service,
    build_translation_cache,
    build_translator,
    check_structure,
    collect_prompt_references,
    dictionary_identity,
    llm_configured,
    lookup_terms,
    probe_database,
    project_prompt_references,
    project_review_report,
    preview_targeted_repair,
    query_domain_knowledge,
    review_pair,
    select_review_targets,
    semantic_review_async,
    service_capabilities,
    service_metadata,
    translate_protected_request_async,
    translate_request_async,
)
from wuwaterm.logging_utils import redact_id
from wuwaterm.request_trace import (
    STAGE_DONE,
    STAGE_POSTPROCESS,
    STAGE_PREPARE_TERMS,
    UNKNOWN_VALUE,
    RuntimeMetrics,
    completion_fields,
    current as current_trace,
    deadline_expired,
    direction_from_target,
    log_strategy_summary,
    mark_timed_out,
    reset as reset_trace,
    set_deadline,
    set_direction,
    set_stage,
    start as start_trace,
    timing_fields,
)
from wuwaterm.translation_policy import LLM_INPUT_CHAR_LIMIT

from . import API_VERSION, TERM_QUERY_MAX_LENGTH
from .auth import (
    SCOPE_META,
    SCOPE_TRANSLATE,
    TOKEN_SCHEME,
    Device,
    DeviceStore,
    probe_device_store,
)
from .errors import (
    MESSAGE_BY_CODE,
    RATE_LIMIT_CAUSE_AUTH_CAPACITY,
    RATE_LIMIT_CAUSE_DEVICE_WINDOW,
    ApiError,
    error_body,
    rate_limited,
)
from .metrics import (
    CONTENT_TYPE as METRICS_CONTENT_TYPE,
    allow_scrape,
    render_metrics,
)
from .schemas import (
    CapabilitiesResponseBody,
    DictionaryIdentityResponseBody,
    ERROR_RESPONSES,
    ErrorResponseBody,
    HealthResponseBody,
    KNOWLEDGE_ERROR_RESPONSES,
    KnowledgeQueryRequestBody,
    KnowledgeQueryResponseBody,
    MetaResponseBody,
    ReadinessComponentsBody,
    ReadyResponseBody,
    ReviewRequestBody,
    ReviewResponseBody,
    SemanticReviewRequestBody,
    SemanticReviewResponseBody,
    StructureCheckRequestBody,
    StructureCheckResponseBody,
    StructureFindingBody,
    StructureLayoutBody,
    StructureSegmentResultBody,
    TargetedRepairPreviewRequestBody,
    TargetedRepairPreviewResponseBody,
    TargetedRepairStructureDeltaBody,
    TargetedReviewRequestBody,
    TargetedReviewResponseBody,
    TargetedReviewTargetBody,
    TermMatchBody,
    TermsResponseBody,
    TranslationRequestBody,
    TranslationResponseBody,
    _build_bounded_knowledge_query_response,
    _precedents,
    _structure_span,
    _translation_context,
)
from .settings import DEFAULT_LONG_TEXT_INPUT_LIMIT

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
AUTH_STATUS_PATH = f"/{API_VERSION}/auth/status"
AUTH_STATUS_RESPONSE_HEADERS = {
    "Cache-Control": {"description": "Always no-store", "schema": {"type": "string"}},
    "X-Request-Id": {"description": "Server-generated request ID", "schema": {"type": "string"}},
}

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


def _parse_feature_header(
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


def _meta_features(request: Request) -> frozenset[str]:
    """Parse the caller's meta feature header, failing closed."""
    return _parse_feature_header(
        request, META_FEATURES_HEADER, META_FEATURES, label="meta"
    )


def _review_features(request: Request, review_version: str) -> frozenset[str]:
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
    tokens = _parse_feature_header(
        request, REVIEW_FEATURES_HEADER, REVIEW_FEATURES, label="review"
    )
    if REVIEW_FEATURE_AMBIGUOUS_MENTION in tokens and REVIEW_FEATURE_REASON not in tokens:
        raise ApiError(
            ERROR_INVALID_REQUEST, "ambiguous-mention-v1 requires reason-v1"
        )
    return tokens


def _status_response_headers(request: Request) -> dict[str, str]:
    """Keep authentication status responses out of caches, including errors."""
    if request.url.path == AUTH_STATUS_PATH:
        return {"Cache-Control": "no-store"}
    return {}


_PLAIN_LOG_FIELD = re.compile(r"[A-Za-z0-9._:/@+-]+")
RAW_TARGET_LOG_LIMIT = 80
KNOWN_METHODS = frozenset(
    {"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "TRACE", "CONNECT"}
)
OTHER_METHOD = "other"
RENDERED_LOG_LIMIT = 160
TRUNCATION_MARK = "~"
NO_PRINCIPAL = "-"
CLIENT_GONE_STATUS = 499
_CREDENTIAL_MARKER = f"{TOKEN_SCHEME}."
CREDENTIAL_SHAPED_TARGET = "credential-shaped"


def service_version() -> str:
    try:
        return package_version("wuwaterm")
    except PackageNotFoundError:  # pragma: no cover - only in odd installs
        return "unknown"


# --------------------------------------------------------------------------
# Wire models
#
# The request/response bodies and the pure wire projection helpers live in
# ``wuwaterm_api.schemas`` and are imported above. They depend on nothing in
# this module, so a reader can check a published schema without reading the
# middleware, and this module stays about the HTTP surface: authentication,
# budgets, middleware, routes and the error envelope.
# --------------------------------------------------------------------------


# The bearer scheme is declared so a generated client can configure the
# credential. auto_error is off because this API answers with its own envelope
# instead of the framework's default body.
BEARER_SCHEME = HTTPBearer(auto_error=False, description="Device token.")


# --------------------------------------------------------------------------
# Middleware
# --------------------------------------------------------------------------


def _new_request_id() -> str:
    return uuid.uuid4().hex


def _log_field(value: object, limit: int) -> str:
    """Render a caller-influenced value as one inert, unsplittable token."""
    text = str(value)
    clipped = text[:limit]
    if clipped == text and _PLAIN_LOG_FIELD.fullmatch(text):
        return text
    # The two replacements are not cosmetic: see the forged-fields hazard above.
    rendered = repr(clipped).replace(" ", "\\x20").replace("=", "\\x3d")
    # Marked when EITHER bound bit. Escaping alone does not say "shortened" —
    # a value can be escaped for having a control character in it and still be
    # complete — so without this a clipped target reads as the whole of what
    # arrived, which is the one thing the bound exists to prevent.
    if clipped != text or len(rendered) > RENDERED_LOG_LIMIT:
        rendered = rendered[:RENDERED_LOG_LIMIT] + TRUNCATION_MARK
    return rendered


def _could_carry_a_credential(path: str) -> bool:
    """Whether the part of a target that could be LOGGED could be a token.

    Decoded to a fixed point first. The server percent-decodes once, so a
    caller (or a proxy tidying a URL) that encodes the scheme twice hands us
    `%77td1.` — which a literal search does not see, while one more decode
    recovers a working credential from the recorded line. Matching the family
    rather than one spelling of it is the whole point.

    Called with the prefix that could be WRITTEN, never the whole target: see
    _route_label for why that is both sufficient and necessary.
    """
    seen = path
    while True:
        if _CREDENTIAL_MARKER in seen.lower():
            return True
        decoded = unquote(seen)
        if decoded == seen:
            return False
        seen = decoded


def _route_label(request: Request) -> str:
    """Three cases, in this order.

    1. the request matched a route → its TEMPLATE. Repository text: it cannot
       carry anything, and it gives one record shape per endpoint instead of
       one per spelling a caller invents. An unsupported METHOD on a known
       route is one of these — ``APIRoute.matches`` records a partial match
       before the method is refused, so a 405 is named by its template.
    2. it matched nothing and could be a credential → a fixed label, below.
    3. anything else → the decoded target, which is the one identifying thing
       left, rendered so that it cannot carry an escape sequence, forge a
       field, or run past the line. A target that needs none of that is
       recorded as it stands; the guarantee is about the FORM reaching the
       record, not about hiding what a caller wrote in its own request.

    The framework's automatic trailing-slash redirect is case 3, not case 1: it
    is produced without a route ever being matched. So is ``/openapi.json``,
    which is registered as a plain route with no ``matches`` override — its
    fallback rendering is byte-identical to its template, so the record reads
    the same either way.
    """
    template = getattr(request.scope.get("route"), "path", None)
    if isinstance(template, str) and template:
        return template
    path = str(request.scope.get("path", ""))
    # The credential check reads only the prefix that can reach the record, and
    # that is exactly right in both directions. SUFFICIENT: what a reader can
    # recover from the rendered value is this prefix and nothing else, so a
    # credential outside it is already unrecoverable from the log. NECESSARY:
    # decoding the whole target is quadratic — one nested layer is removed per
    # pass while every pass rescans the rest — and this runs on the event loop
    # for an unauthenticated request, so a padded target would be a way to stall
    # the process rather than merely to be logged oddly.
    if _could_carry_a_credential(path[:RAW_TARGET_LOG_LIMIT]):
        return CREDENTIAL_SHAPED_TARGET
    return _log_field(path, RAW_TARGET_LOG_LIMIT)


def _method_label(request: Request) -> str:
    """The request method when it is one, else that it was not one of them."""
    method = str(request.method)
    return method if method in KNOWN_METHODS else OTHER_METHOD


def _log_principal(request: Request) -> str:
    """The redacted device principal, or ``-`` when none was authenticated.

    Always the redaction helper's output. A raw device id is a stable
    identifier for a person's machine and belongs in the credential store, not
    in an operations log.

    This is a rule about what the SERVICE writes down of what it knows. It is
    not, and cannot be, a rule about byte sequences: a caller may put anything
    in its own request target, including sixteen hexadecimal characters, and a
    record of that discloses nothing the caller did not already have. Trying to
    recognise identifier-shaped substrings in caller data would trade real
    diagnostic value for an enumeration that never closes.
    """
    device = getattr(request.state, "device", None)
    if device is None:
        return NO_PRINCIPAL
    return redact_id(device.device_id)


def _log_request_completed(
    request: Request, request_id: str, status_code: int, elapsed_seconds: float
) -> None:
    """The one record per request an operator correlates a client report with.

    Fields, in order: the server-minted correlation id, the method, the route,
    the status, how long it took, and which device asked. That is deliberately
    everything and nothing more — no request text, no credential, no header a
    caller controls.

    ``duration_ms`` is measured to the point the response is ready, not to the
    last byte the client receives: the middleware that times it hands the
    response on to be sent. Every response this service produces is a small
    complete JSON document, so the difference is transmission time, and what
    the number is useful for — which stage of the pipeline the request spent
    its time in — is on this side of it either way.

    A request that reached the model gains one trailing group of fields —
    ``slot_wait_ms``, ``llm_post_ms``, ``llm_calls``, ``direction`` — which
    splits that duration into the three waits that have different owners: this
    process' concurrency slot, the provider's response, and everything else.
    The group is all-or-nothing and is absent from every record for a request
    that never got that far, so the shape of an ordinary record is unchanged.
    Every value in it is a number this process measured or a token from a fixed
    vocabulary (see :mod:`wuwaterm.request_trace`), so it adds no exposure: a
    caller cannot put anything into it.
    """
    LOGGER.info(
        "request complete request_id=%s method=%s route=%s status=%s "
        "duration_ms=%.1f device=%s%s",
        request_id,
        _method_label(request),
        _route_label(request),
        status_code,
        elapsed_seconds * 1000.0,
        _log_principal(request),
        completion_fields(current_trace()),
    )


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
        request_id = _new_request_id()
        request.state.request_id = request_id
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
                headers[REQUEST_ID_HEADER] = request_id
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
                _log_request_completed(
                    request, request_id, status_code, elapsed_seconds
                )
                log_strategy_summary(request_id, trace)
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
                        request_id,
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
        content=error_body(exc.code, exc.message, _request_id(request)),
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

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        request = Request(scope, receive)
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
            if declared_length > self.max_body_bytes:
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
                    received.extend(chunk)
                    if len(received) > self.max_body_bytes:
                        await _send_error(
                            send, ApiError(ERROR_PAYLOAD_TOO_LARGE), request
                        )
                        return
        except TimeoutError:
            LOGGER.warning(
                "request body read timed out route=%s request_id=%s",
                _route_label(request),
                _request_id(request),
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
        await self.app(scope, _replay(receive, bytes(received)), send)


def _replay(receive: Receive, body: bytes) -> Receive:
    """A ``receive`` that serves a body this layer already read, once.

    The bytes have arrived and been bounded; letting the app below go back to
    the wire would read the same stream a second time and would also defeat the
    point of the deadline above it — the trickle this layer refused was refused
    on THIS read. After the body there is nothing left to serve, so further
    reads go to the real channel and a disconnect is still observed normally.
    """
    served = False

    async def replay() -> Message:
        nonlocal served
        if not served:
            served = True
            return {"type": "http.request", "body": body, "more_body": False}
        return await receive()

    return replay


_ACTIVE_REQUEST_TIMEOUT_SCOPE: ContextVar[anyio.CancelScope | None] = ContextVar(
    "_ACTIVE_REQUEST_TIMEOUT_SCOPE", default=None
)


async def _abort_if_request_deadline_expired(outcome: object) -> None:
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
    cancel_scope = _ACTIVE_REQUEST_TIMEOUT_SCOPE.get()
    if cancel_scope is None:
        return
    cancel_scope.cancel()
    await anyio.lowlevel.checkpoint()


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

    def __init__(self, app: ASGIApp, timeout_seconds: float):
        self.app = app
        self.timeout_seconds = timeout_seconds

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        request = Request(scope, receive)
        # The guard the transport reads: from here on, no model POST for THIS
        # request may start once the budget is spent, whatever happens to the
        # cancellation chain in between.
        set_deadline(self.timeout_seconds)
        exchange = _ResponseExchange(send)
        with anyio.CancelScope(
            deadline=anyio.current_time() + self.timeout_seconds
        ) as cancel_scope:
            token = _ACTIVE_REQUEST_TIMEOUT_SCOPE.set(cancel_scope)
            try:
                await self.app(scope, receive, exchange.send)
            finally:
                _ACTIVE_REQUEST_TIMEOUT_SCOPE.reset(token)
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
            _route_label(request),
            _request_id(request),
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
# Dependencies
# --------------------------------------------------------------------------


def _request_id(request: Request) -> str:
    return getattr(request.state, "request_id", "unset")


def _log_llm_failure_diagnostic(request: Request, outcome: object) -> None:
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
            _request_id(request),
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


def _new_credential_pool(max_workers: int) -> concurrent.futures.ThreadPoolExecutor:
    """A pool whose WIDTH is the bound on concurrent credential-store work."""
    return concurrent.futures.ThreadPoolExecutor(
        max_workers=max_workers, thread_name_prefix="wuwaterm-credential"
    )


async def _in_credential_pool(app: FastAPI, func, *args):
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


async def _run_credential_store_call(
    request: Request,
    func,
    *args,
    error_log: str,
    error_message: str,
    serve_on_error: bool | None = None,
):
    try:
        return await _in_credential_pool(request.app, func, *args), False
    except (sqlite3.Error, OSError, CredentialPoolClosed):
        if serve_on_error is None:
            LOGGER.warning(
                f"{error_log} route=%s request_id=%s",
                _route_label(request),
                _request_id(request),
            )
        else:
            LOGGER.warning(
                f"{error_log} route=%s request_id=%s serve=%s",
                _route_label(request),
                _request_id(request),
                serve_on_error,
            )
            if serve_on_error:
                return None, True
        raise ApiError(ERROR_INTERNAL, error_message, status_code=503)


async def _require_active_device(
    request: Request, device: Device, *, serve_on_store_error: bool = False
) -> None:
    """Refuse if the device was revoked while this request was in flight."""
    active, served_on_error = await _run_credential_store_call(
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
            _route_label(request),
            _request_id(request),
        )
        raise ApiError(ERROR_UNAUTHORIZED)


@asynccontextmanager
async def _active_device_window(request: Request, device: Device):
    """Recheck device revocation before expensive work and again before serving."""
    await _require_active_device(request, device)
    yield
    await _require_active_device(request, device, serve_on_store_error=True)


def _device_llm_guard(request: Request, device: Device) -> LlmCallGuard:
    """Recheck the device, then spend the shared budget inside the model slot."""

    async def before_llm_call() -> None:
        await _require_active_device(request, device)
        request.app.state.llm_budget()

    return before_llm_call


async def _verified_device(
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
            _route_label(request),
            _request_id(request),
        )
        # No Retry-After: this bound is a count of in-flight verifications, not
        # a window, so any number would be invented.
        raise rate_limited(RATE_LIMIT_CAUSE_AUTH_CAPACITY)
    try:
        device, _ = await _run_credential_store_call(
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
            _route_label(request),
            _request_id(request),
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
    device = await _verified_device(request, presented)
    store: DeviceStore = request.app.state.device_store
    if not request.app.state.rate_limiter.allow(device.device_id):
        LOGGER.info(
            "rate limited device=%s request_id=%s",
            redact_id(device.device_id),
            _request_id(request),
        )
        raise rate_limited(
            RATE_LIMIT_CAUSE_DEVICE_WINDOW,
            request.app.state.rate_limiter.retry_after(device.device_id),
        )
    updated, _ = await _run_credential_store_call(
        request,
        store.record_use,
        device.device_id,
        error_log="credential store error on admission",
        error_message="credential store is temporarily unavailable",
    )
    if updated != 1:
        LOGGER.info(
            "auth rejected: device revoked in flight route=%s request_id=%s",
            _route_label(request),
            _request_id(request),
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
    return await _probe_device(
        request, presented, request.app.state.auth_status_rate_limiter, "auth status"
    )


async def capabilities_device(
    request: Request,
    presented: Annotated[
        HTTPAuthorizationCredentials | None, Depends(BEARER_SCHEME)
    ] = None,
) -> Device:
    """Same probe rules as auth status, with an independent per-device window."""
    return await _probe_device(
        request, presented, request.app.state.capabilities_rate_limiter, "capabilities"
    )


async def _probe_device(
    request: Request,
    presented: HTTPAuthorizationCredentials | None,
    limiter: SlidingWindowRateLimiter,
    label: str,
) -> Device:
    device = await _verified_device(request, presented)
    if not device.has_scope(SCOPE_META):
        raise ApiError(ERROR_FORBIDDEN)
    if not limiter.allow(device.device_id):
        LOGGER.info(
            "%s rate limited device=%s request_id=%s",
            label,
            redact_id(device.device_id),
            _request_id(request),
        )
        raise rate_limited(
            RATE_LIMIT_CAUSE_DEVICE_WINDOW,
            limiter.retry_after(device.device_id),
        )
    await _require_active_device(request, device, serve_on_store_error=False)
    return device


def require_scope(scope: str):
    async def dependency(
        device: Annotated[Device, Depends(authenticated_device)],
    ) -> Device:
        if not device.has_scope(scope):
            raise ApiError(ERROR_FORBIDDEN)
        return device

    return dependency


# --------------------------------------------------------------------------
# Application factory
# --------------------------------------------------------------------------


OPENAPI_DESCRIPTION = """
Read-only translation surface for the Wuthering Waves terminology service.

This API uses the application pipeline also used by Telegram command routes
and the in-process private web layer: official dictionary hit first, then a
trusted pinyin hit, then a dictionary-guided model call with official terms
supplied as contextual references. Linked-channel
auto-translation has specialized channel orchestration and is not part of this
API contract. Responses are plain text; rich-text markup is never part of this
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

    for schema, limit in (
        (text_schema, long_text_input_limit),
        (query_schema, TERM_QUERY_MAX_LENGTH),
        (review_properties["source"], REVIEW_MAX_SIDE_SCALARS),
        (review_properties["target"], REVIEW_MAX_SIDE_SCALARS),
    ):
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
    render_openapi = app.openapi

    def openapi() -> dict[str, Any]:
        if app.openapi_schema is None:
            app.openapi_schema = _apply_openapi_client_limits(
                render_openapi(),
                long_text_input_limit=app.state.settings.long_text_input_limit,
            )
        return app.openapi_schema

    app.openapi = openapi  # type: ignore[method-assign]


def create_app(
    settings=None,
    *,
    device_store: DeviceStore | None = None,
    term_service=None,
    translator=None,
    knowledge_runtime: KnowledgeRuntime | None = None,
) -> FastAPI:
    from .settings import (
        ApiSettings,
        DEFAULT_AUTH_STATUS_RATE_LIMIT_PER_MINUTE,
        validate_metrics_enabled_setting,
        validate_retired_web_setting,
    )

    resolved = settings or ApiSettings.from_env()
    validate_retired_web_setting(resolved.retired_web_enabled_raw)
    # Every path that serves constructs the application through here, so the
    # strict parse of the observability switch belongs here rather than in
    # from_env, which also runs for `device revoke`.
    validate_metrics_enabled_setting(resolved.metrics_enabled_raw)
    app_owns_knowledge_runtime = False

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        previous = getattr(app.state, "auth_pool", None)
        app.state.auth_pool = _new_credential_pool(resolved.auth_max_concurrency)
        if previous is not None:
            previous.shutdown(wait=False, cancel_futures=True)
        async with contextlib.AsyncExitStack() as stack:
            stack.push_async_callback(
                asyncio.to_thread, app.state.auth_pool.shutdown, True, cancel_futures=True
            )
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
    app.state.device_store = device_store or DeviceStore(
        resolved.device_db_path, guard_legacy_default=resolved.device_db_is_default
    )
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
    app.state.rate_limiter = SlidingWindowRateLimiter(
        limit=resolved.rate_limit_per_minute
    )
    app.state.auth_status_rate_limiter = SlidingWindowRateLimiter(
        limit=DEFAULT_AUTH_STATUS_RATE_LIMIT_PER_MINUTE
    )
    app.state.capabilities_rate_limiter = SlidingWindowRateLimiter(
        limit=DEFAULT_AUTH_STATUS_RATE_LIMIT_PER_MINUTE
    )
    app.state.llm_budget = LlmCallBudget(resolved.llm_calls_per_minute)
    app.state.translation_cache = build_translation_cache(
        max_entries=resolved.translation_cache_max_entries,
        ttl_seconds=float(resolved.translation_cache_ttl_seconds),
    )
    app.state.metrics = RuntimeMetrics()
    # Two halves of one mechanism, both sized by auth_max_concurrency:
    # `auth_slots` decides ADMISSION without queuing (full -> 429, and no
    # scrypt is ever scheduled), `auth_pool` is the BOUND on how many
    # credential-store calls actually run at once. See _in_credential_pool for
    # why neither alone is enough. Threads are created on demand, so an app
    # that never authenticates never starts one.
    app.state.auth_slots = threading.BoundedSemaphore(resolved.auth_max_concurrency)
    app.state.auth_pool = _new_credential_pool(resolved.auth_max_concurrency)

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
    app.add_middleware(RequestIdMiddleware, metrics=app.state.metrics)

    _register_error_handlers(app)
    _register_routes(app)
    _install_openapi_client_limits(app)
    return app


def _register_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(ApiError)
    async def _api_error(request: Request, exc: ApiError) -> Response:
        return JSONResponse(
            status_code=exc.status_code,
            content=error_body(exc.code, exc.message, _request_id(request)),
            headers=exc.headers or None,
        )

    @app.exception_handler(RequestValidationError)
    async def _validation_error(
        request: Request, exc: RequestValidationError
    ) -> Response:
        # The raw pydantic report can echo the submitted text back; the stable
        # envelope deliberately does not.
        return JSONResponse(
            status_code=400,
            content=error_body(
                ERROR_INVALID_REQUEST,
                "request payload is not valid",
                _request_id(request),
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
                code, MESSAGE_BY_CODE.get(code, "internal error"), _request_id(request)
            ),
        )

    @app.exception_handler(Exception)
    async def _unhandled(request: Request, exc: Exception) -> Response:
        LOGGER.exception(
            "unhandled error route=%s request_id=%s",
            _route_label(request),
            _request_id(request),
        )
        headers = _status_response_headers(request)
        if headers:
            headers[REQUEST_ID_HEADER] = _request_id(request)
        return JSONResponse(
            status_code=500,
            content=error_body(ERROR_INTERNAL, "internal error", _request_id(request)),
            headers=headers,
        )


def _current_capabilities(app: FastAPI) -> tuple[str, ...]:
    kb_status = app.state.knowledge_runtime.status(app.state.term_service)
    return service_capabilities(
        knowledge_retrieval_available=kb_status.available,
        hybrid_rag_available=False,
    )


async def _check_retrieval_mode_capabilities(
    request: Request, requested_mode: str | None
) -> None:
    if requested_mode not in ("lexical", "hybrid"):
        return
    caps = await asyncio.to_thread(_current_capabilities, request.app)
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


async def _finish_llm_stage(outcome: object, *, is_error: bool) -> None:
    if is_error:
        await _abort_if_request_deadline_expired(outcome)
    set_stage(STAGE_POSTPROCESS)


def _raise_if_llm_error(
    request: Request, outcome: object, error_code: str | None
) -> None:
    _log_llm_failure_diagnostic(request, outcome)
    raise ApiError(error_code or ERROR_INTERNAL)


def _register_routes(app: FastAPI) -> None:
    prefix = f"/{API_VERSION}"

    @app.get("/healthz", response_model=HealthResponseBody, tags=["health"])
    async def healthz() -> HealthResponseBody:
        """Liveness. Answers as long as the process is serving; no auth."""
        return HealthResponseBody(status="ok")

    @app.get(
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
        service = request.app.state.term_service
        # Every component is a cheap bounded read rather than a fresh diagnosis:
        # an in-memory row count, one read-only open of a single-row query, and a
        # stat of the companion file. Deliberately uncached: a cache would have
        # to decide what to do with the probes it collapsed, and the concurrency
        # this endpoint is already required to have — two simultaneous probes
        # must really run, not queue behind one another — is worth more than the
        # reads it would save.
        dictionary_ok, devices_ok, knowledge_status = await asyncio.gather(
            asyncio.to_thread(probe_database, service),
            asyncio.to_thread(probe_device_store, request.app.state.device_store),
            asyncio.to_thread(request.app.state.knowledge_runtime.status, service),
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
                _request_id(request),
            )
            raise ApiError(
                ERROR_INTERNAL, "a dependency is not readable", status_code=503
            )
        return ReadyResponseBody(status="ready", components=components)

    # Registered only when the operator turned it on. An unregistered path
    # answers the routing 404 for every method, which is exactly what "this host
    # does not serve metrics" should look like externally; leaving the route in
    # place and refusing inside it would answer 405 to a POST and so confirm
    # that something is mounted there.
    if app.state.settings.metrics_enabled:

        @app.get("/metrics", include_in_schema=False, response_class=Response)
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
                probe_database, request.app.state.term_service
            )
            return Response(
                content=render_metrics(
                    runtime=request.app.state.metrics.snapshot(),
                    cache=request.app.state.translation_cache.stats(),
                    ready=ready,
                ),
                headers={"Content-Type": METRICS_CONTENT_TYPE},
            )

    @app.get(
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

    @app.post(
        f"{prefix}/translations",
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
        await _check_retrieval_mode_capabilities(
            request, body.context.retrieval_mode if body.context is not None else None
        )

        async with _active_device_window(request, device):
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
                        before_llm_call=_device_llm_guard(request, device),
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
                        before_llm_call=_device_llm_guard(request, device),
                        offload=asyncio.to_thread,
                        allow_dictionary_fallback=use_dictionary_fallback,
                        translation_cache=state.translation_cache,
                    )
                    prompt_snapshot = (
                        prompt_ref_collector.snapshot()
                        if prompt_ref_collector is not None
                        else None
                    )

            await _finish_llm_stage(outcome, is_error=outcome.kind == KIND_ERROR)
            if is_protected:
                LOGGER.info(
                    "translation device=%s kind=%s direction=%s context=%s protected=%s request_id=%s",
                    redact_id(device.device_id), outcome.kind, outcome.direction,
                    "off" if body.context is None else "on",
                    "on" if outcome.protected_used else "fallback", _request_id(request),
                )
            else:
                LOGGER.info(
                    "translation device=%s kind=%s direction=%s context=%s request_id=%s",
                    redact_id(device.device_id), outcome.kind, outcome.direction,
                    "off" if body.context is None else "on", _request_id(request),
                )
            if outcome.kind == KIND_ERROR:
                _raise_if_llm_error(request, outcome, outcome.error_code)
            if not is_protected and outcome.kind == KIND_LLM and not llm_configured():
                LOGGER.info(
                    "translation refused: no model configured request_id=%s",
                    _request_id(request),
                )
                raise ApiError(ERROR_LLM_UNAVAILABLE, "no translation model is configured")

        payload: dict[str, Any] = {
            "kind": outcome.kind,
            "text": outcome.text,
            "direction": outcome.direction,
            "dictionary_miss": outcome.dictionary_miss,
            "request_id": _request_id(request),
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

    @app.get(
        f"{prefix}/terms",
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
            lookup_terms, request.app.state.term_service, query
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
            request_id=_request_id(request),
        )

    @app.get(
        f"{prefix}/meta",
        response_model=MetaResponseBody,
        tags=["dictionary"],
        responses=ERROR_RESPONSES,
    )
    async def read_meta(
        request: Request,
        device: Annotated[Device, Depends(require_scope(SCOPE_META))],
    ) -> JSONResponse:
        """Service and data provenance. No paths, no secrets, no chat ids."""
        features = _meta_features(request)
        meta = await asyncio.to_thread(service_metadata, request.app.state.term_service)
        payload: dict[str, Any] = {
            "service_version": service_version(),
            "api_version": API_VERSION,
            "schema_version": meta.schema_version,
            "source_profile": meta.source_profile,
            "source_commit": meta.source_commit,
            "source_game_version": meta.source_game_version,
            "source_resource_version": meta.source_resource_version,
            "source_changelist": meta.source_changelist,
            "term_count": meta.term_count,
            "llm_configured": llm_configured(),
            "request_id": _request_id(request),
        }
        headers: dict[str, str] = {PROTOCOL_VERSION_HEADER: PROTOCOL_VERSION}
        if META_FEATURE_CAPABILITIES in features:
            caps = await asyncio.to_thread(_current_capabilities, request.app)
            payload["protocol_version"] = int(PROTOCOL_VERSION)
            payload["capabilities"] = list(caps)
            payload["limits"] = {
                "translation_max_chars": LLM_INPUT_CHAR_LIMIT,
                "long_text_max_chars": request.app.state.settings.long_text_input_limit,
                "protected_max_structures": PROTECTED_MAX_STRUCTURES,
            }
            headers[META_FEATURES_HEADER] = ",".join(sorted(features))
        return JSONResponse(content=payload, headers=headers)

    @app.get(
        f"{prefix}/dictionary",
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
            dictionary_identity, request.app.state.term_service
        )
        return DictionaryIdentityResponseBody(
            revision=identity.revision,
            schema_version=identity.schema_version,
            source_commit=identity.source_commit,
            source_game_version=identity.source_game_version,
            term_count=identity.term_count,
            request_id=_request_id(request),
        )

    @app.post(
        f"{prefix}/reviews",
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
        async with _active_device_window(request, device):
            matcher_basis = request.headers.get("X-WuwaTerm-Matcher-Basis")
            use_matcher_basis = body.review_version == "review-v2" and matcher_basis == "1"
            if body.review_version == "review-v2" and matcher_basis not in (None, "1"):
                raise ApiError(
                    ERROR_INVALID_REQUEST, "matcher basis capability is not valid"
                )
            features = _review_features(request, body.review_version)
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
                    request.app.state.term_service,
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
                _request_id(request),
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
                _request_id(request),
            )
        headers = (
            {"X-WuwaTerm-Review-Features": ",".join(sorted(features))}
            if features
            else None
        )
        return JSONResponse(content=projected, headers=headers)

    @app.get(
        f"{prefix}/capabilities",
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
        caps = await asyncio.to_thread(_current_capabilities, request.app)
        return JSONResponse(
            content={
                "api_version": API_VERSION,
                "capabilities": list(caps),
                "request_id": _request_id(request),
            },
            headers={PROTOCOL_VERSION_HEADER: PROTOCOL_VERSION},
        )

    @app.post(
        f"{prefix}/knowledge/query",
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
        async with _active_device_window(request, device):
            try:
                result = await asyncio.to_thread(
                    query_domain_knowledge,
                    request.app.state.term_service,
                    request.app.state.knowledge_runtime,
                    body.query,
                    top_k=body.top_k,
                    mode=body.mode,
                    categories=body.categories,
                    hybrid_rag_available=False,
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
                _request_id(request),
            )
        return _build_bounded_knowledge_query_response(_request_id(request), result)

    @app.post(
        f"{prefix}/semantic-reviews",
        response_model=SemanticReviewResponseBody,
        tags=["review"],
        responses=ERROR_RESPONSES,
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
        async with _active_device_window(request, device):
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
                request.app.state.term_service,
                request.app.state.translator,
                job,
                request_id=_request_id(request),
                before_llm_call=_device_llm_guard(request, device),
                offload=asyncio.to_thread,
            )
            await _finish_llm_stage(outcome, is_error=outcome.error_code is not None)
            LOGGER.info(
                "semantic review device=%s source_len=%s target_len=%s status=%s"
                " issues=%s dropped_unanchored=%s error=%s review_version=%s"
                " request_id=%s",
                redact_id(device.device_id), len(body.source), len(body.target),
                outcome.status or "-", outcome.issue_count, outcome.dropped_unanchored,
                outcome.error_code or "-", SEMANTIC_REVIEW_VERSION, _request_id(request),
            )
            if outcome.error_code is not None or outcome.data is None:
                _raise_if_llm_error(request, outcome, outcome.error_code)
        return Response(content=outcome.data, media_type="application/json")

    @app.post(
        f"{prefix}/structure-checks",
        response_model=StructureCheckResponseBody,
        tags=["review"],
        responses=ERROR_RESPONSES,
    )
    async def create_structure_check(
        request: Request,
        body: StructureCheckRequestBody,
        device: Annotated[Device, Depends(require_scope(SCOPE_TRANSLATE))],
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
        async with _active_device_window(request, device):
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
                _request_id(request),
            )
        return StructureCheckResponseBody(
            request_id=_request_id(request),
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

    @app.post(
        f"{prefix}/reviews/targets",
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
        async with _active_device_window(request, device):
            targets = await asyncio.to_thread(
                select_review_targets,
                request.app.state.term_service,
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
                _request_id(request),
            )
        return TargetedReviewResponseBody(
            request_id=_request_id(request),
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

    @app.post(
        f"{prefix}/reviews/repair-preview",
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
        async with _active_device_window(request, device):
            try:
                preview = await asyncio.to_thread(
                    preview_targeted_repair,
                    request.app.state.term_service,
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
                _request_id(request),
            )
        return TargetedRepairPreviewResponseBody(
            request_id=_request_id(request),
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
