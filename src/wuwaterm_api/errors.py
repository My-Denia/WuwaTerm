"""Stable error envelope for the HTTP adapter.

Every non-2xx response has exactly this shape::

    {"error": {"code": "<enumerated code>", "message": "<short text>"},
     "request_id": "<id>"}

A refusal may carry response HEADERS beside that body — `Retry-After` and the
rate-limit cause on a `429` — because the envelope is a published contract and
the header is the additive channel for what a client can act on.

Codes come from :mod:`wuwaterm.application`. Messages are short, English and
operator-facing; they never contain paths, credentials or upstream response
text.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from typing import Any

from wuwaterm.application import (
    ERROR_FORBIDDEN,
    ERROR_INPUT_TOO_LONG,
    ERROR_INTERNAL,
    ERROR_INVALID_REQUEST,
    ERROR_KNOWLEDGE_UNAVAILABLE,
    ERROR_LLM_BUDGET_EXHAUSTED,
    ERROR_LLM_UNAVAILABLE,
    ERROR_LOCALIZED_TERMS_UNAVAILABLE,
    ERROR_PAYLOAD_TOO_LARGE,
    ERROR_RATE_LIMITED,
    ERROR_UNAUTHORIZED,
)


STATUS_BY_CODE: dict[str, int] = {
    ERROR_UNAUTHORIZED: 401,
    ERROR_FORBIDDEN: 403,
    ERROR_RATE_LIMITED: 429,
    ERROR_PAYLOAD_TOO_LARGE: 413,
    ERROR_INVALID_REQUEST: 400,
    ERROR_INPUT_TOO_LONG: 422,
    ERROR_LLM_UNAVAILABLE: 503,
    ERROR_LLM_BUDGET_EXHAUSTED: 503,
    ERROR_INTERNAL: 500,
}

# Endpoint-specific error statuses kept out of the frozen core ErrorDetailBody
# enum (STATUS_BY_CODE) so `/v1/reviews` and legacy contract schemas stay
# byte-identical.
ENDPOINT_STATUS_BY_CODE: dict[str, int] = {
    "done_misaligned": 422,
    ERROR_KNOWLEDGE_UNAVAILABLE: 503,
    ERROR_LOCALIZED_TERMS_UNAVAILABLE: 503,
}

# Short, stable, operator-facing wording per code.
MESSAGE_BY_CODE: dict[str, str] = {
    "done_misaligned": "completed spans are unordered, overlapping or misaligned",
    ERROR_UNAUTHORIZED: "missing or invalid device credential",
    ERROR_FORBIDDEN: "device credential lacks the required scope",
    ERROR_RATE_LIMITED: "request rate limit exceeded for this device",
    ERROR_PAYLOAD_TOO_LARGE: "request body is larger than the configured limit",
    ERROR_INVALID_REQUEST: "request payload is not valid",
    ERROR_INPUT_TOO_LONG: "input text is longer than the translation limit",
    ERROR_LLM_UNAVAILABLE: "translation provider is unavailable",
    ERROR_LLM_BUDGET_EXHAUSTED: "translation call budget is exhausted",
    ERROR_KNOWLEDGE_UNAVAILABLE: "domain knowledge base is unavailable",
    ERROR_LOCALIZED_TERMS_UNAVAILABLE: (
        "localized term data is unavailable for this dictionary"
    ),
    ERROR_INTERNAL: "internal error",
}


class ApiError(Exception):
    """An error that renders as the stable envelope."""

    def __init__(
        self,
        code: str,
        message: str | None = None,
        *,
        status_code: int | None = None,
        headers: Mapping[str, str] | None = None,
        detail: str | None = None,
    ) -> None:
        self.code = code
        self.message = message or MESSAGE_BY_CODE.get(code, MESSAGE_BY_CODE[ERROR_INTERNAL])
        self.detail = detail
        self.status_code = (
            status_code
            or STATUS_BY_CODE.get(code)
            or ENDPOINT_STATUS_BY_CODE.get(code, 500)
        )
        # Headers travel with the error so a refusal can say what the body
        # deliberately does not: how long to wait, and which budget ran out.
        # The envelope itself stays the published `{error, request_id}` shape.
        self.headers: dict[str, str] = dict(headers) if headers is not None else {}
        super().__init__(f"{code}: {self.message}")


# Why a 429 was answered. Two limits can refuse a request and a client's next
# move differs: one is this device's own sliding window, the other is the
# process-wide admission bound for unauthenticated verification work. They used
# to be the same 429 with the same message, so a client could only guess.
#
# Both travel as response headers rather than as body fields, because the
# `{error, request_id}` envelope is a published contract. They are deliberately
# NOT added to docs/api/openapi.json either: that snapshot's `/v1/reviews`
# subset is hash-frozen for byte identity, and the 429 documents itself through
# the shared error-response entry every route reuses. The headers are described
# in docs/architecture.md instead.
RATE_LIMIT_CAUSE_HEADER = "X-WuwaTerm-Rate-Limit-Cause"
RATE_LIMIT_CAUSE_DEVICE_WINDOW = "device-window"
RATE_LIMIT_CAUSE_AUTH_CAPACITY = "auth-capacity"
# `Retry-After` is present only when a window exists to read it from: the
# admission bound is a count of in-flight verifications, not a duration, so
# there is no honest number for it.


def rate_limited(
    cause: str, retry_after_seconds: float | None = None
) -> ApiError:
    """A 429 that names the budget that refused it and, if any, when it refills.

    Only what the client can see changes: the status, the code, the message and
    the admit/deny decision are the ones this service already answered with.
    """
    headers = {RATE_LIMIT_CAUSE_HEADER: cause}
    if retry_after_seconds is not None:
        # Delta-seconds, and never "0": a client that reads zero retries in a
        # tight loop against a window that has not actually reopened.
        headers["Retry-After"] = str(max(1, math.ceil(retry_after_seconds)))
    return ApiError(ERROR_RATE_LIMITED, headers=headers)


def error_body(
    code: str,
    message: str,
    request_id: str,
    *,
    detail: str | None = None,
) -> dict[str, Any]:
    error: dict[str, Any] = {"code": code, "message": message}
    if detail is not None:
        error["detail"] = detail
    return {
        "error": error,
        "request_id": request_id,
    }
