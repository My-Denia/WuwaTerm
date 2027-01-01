"""The one sanitized record this adapter writes about a request.

Two things live here, and they are the same thing: the correlation id a request
is served under, and the fields an operator gets to read about it afterwards.
Every value a caller can influence is rendered before it reaches a log line, and
a value that cannot be rendered as one inert token is escaped or replaced; the
reasoning for each choice sits with the code that makes it.

The middleware writes the record and the error handlers report the refusal; both
put the same id in front of the caller, and both read it back through
:func:`request_id`, so a client's report and the server's record cannot drift
apart through a second lookup.
"""

from __future__ import annotations

import logging
import re
from urllib.parse import unquote

from starlette.requests import Request

from wuwaterm.logging_utils import redact_id
from wuwaterm.request_trace import completion_fields
from wuwaterm.request_trace import current as current_trace

from .auth import TOKEN_SCHEME


LOGGER = logging.getLogger("wuwaterm_api")


# --------------------------------------------------------------------------
# Correlation id
# --------------------------------------------------------------------------


def request_id(request: Request) -> str:
    return getattr(request.state, "request_id", "unset")


# --------------------------------------------------------------------------
# Field rendering
#
# Everything below decides what an operator reads about a request, and it runs
# on values a caller supplied, so each helper states the hazard it closes.
# --------------------------------------------------------------------------


_PLAIN_LOG_FIELD = re.compile(r"[A-Za-z0-9._:/@+-]+")
RAW_TARGET_LOG_LIMIT = 80
KNOWN_METHODS = frozenset(
    {"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "TRACE", "CONNECT"}
)
OTHER_METHOD = "other"
RENDERED_LOG_LIMIT = 160
TRUNCATION_MARK = "~"
NO_PRINCIPAL = "-"


_CREDENTIAL_MARKER = f"{TOKEN_SCHEME}."
CREDENTIAL_SHAPED_TARGET = "credential-shaped"

# The workbench launch link carries a single-use code in its path. A well-formed
# GET is named by its route template, but a wrong method, Host or trailing slash
# never matches a route, and the fallback below would record the code verbatim.
# Lives here, beside the rule that depends on it, and is imported by the
# workbench so the route and the redaction cannot drift apart.
LAUNCH_PREFIX = "/_workbench/launch"


def log_field(value: object, limit: int) -> str:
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


def could_carry_a_credential(path: str) -> bool:
    """Whether the part of a target that could be LOGGED could be a token.

    Decoded to a fixed point first. The server percent-decodes once, so a
    caller (or a proxy tidying a URL) that encodes the scheme twice hands us
    `%77td1.` — which a literal search does not see, while one more decode
    recovers a working credential from the recorded line. Matching the family
    rather than one spelling of it is the whole point.

    Called with the prefix that could be WRITTEN, never the whole target: see
    route_label for why that is both sufficient and necessary.
    """
    seen = path
    while True:
        if _CREDENTIAL_MARKER in seen.lower():
            return True
        decoded = unquote(seen)
        if decoded == seen:
            return False
        seen = decoded


def route_label(request: Request) -> str:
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
       record, not about hiding what a caller wrote in its own request. The
       workbench launch prefix is the one exception: its tail is a
       single-use secret, so it is redacted before this rendering.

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
    if path == LAUNCH_PREFIX or path.startswith(f"{LAUNCH_PREFIX}/"):
        return f"{LAUNCH_PREFIX}/<redacted>"
    # The credential check reads only the prefix that can reach the record, and
    # that is exactly right in both directions. SUFFICIENT: what a reader can
    # recover from the rendered value is this prefix and nothing else, so a
    # credential outside it is already unrecoverable from the log. NECESSARY:
    # decoding the whole target is quadratic — one nested layer is removed per
    # pass while every pass rescans the rest — and this runs on the event loop
    # for an unauthenticated request, so a padded target would be a way to stall
    # the process rather than merely to be logged oddly.
    if could_carry_a_credential(path[:RAW_TARGET_LOG_LIMIT]):
        return CREDENTIAL_SHAPED_TARGET
    return log_field(path, RAW_TARGET_LOG_LIMIT)


def method_label(request: Request) -> str:
    """The request method when it is one, else that it was not one of them."""
    method = str(request.method)
    return method if method in KNOWN_METHODS else OTHER_METHOD


def log_principal(request: Request) -> str:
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


# --------------------------------------------------------------------------
# The record
# --------------------------------------------------------------------------


def log_request_completed(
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
    route = route_label(request)
    quiet_probe = status_code == 200 and route in {"/healthz", "/metrics"}
    log = LOGGER.debug if quiet_probe else LOGGER.info
    log(
        "request complete request_id=%s method=%s route=%s status=%s "
        "duration_ms=%.1f device=%s%s",
        request_id,
        method_label(request),
        route,
        status_code,
        elapsed_seconds * 1000.0,
        log_principal(request),
        completion_fields(current_trace()),
    )
