"""The one route a browser session starts from: the launch link.

Mounted only by the local workbench (``wuwaterm-core workbench``). It is a
plain GET so the terminal can print a clickable URL; the code in the path is
single-use, is spent by :class:`~wuwaterm_api.workbench.LocalWorkbench`, and
never survives into the record because the router template, not the concrete
path, is what the request log writes down.
"""

from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import RedirectResponse

from wuwaterm.application import ERROR_INVALID_REQUEST

from ..errors import ApiError
from ..workbench import COOKIE_NAME, LAUNCH_PREFIX

router = APIRouter(include_in_schema=False)


@router.get(f"{LAUNCH_PREFIX}/{{code}}")
async def launch(request: Request, code: str) -> RedirectResponse:
    """Exchange the printed code for an HttpOnly session, then show the page."""
    workbench = getattr(request.app.state, "workbench", None)
    if workbench is None:  # pragma: no cover - only a misassembled app
        raise ApiError(ERROR_INVALID_REQUEST, status_code=404)
    session = workbench.consume_launch_code(code)
    if session is None:
        # One wording for "never existed" and "already used": the difference
        # is not something the caller needs, and the link is the secret.
        raise ApiError(
            ERROR_INVALID_REQUEST,
            "the launch link is not valid",
            status_code=404,
        )
    response = RedirectResponse("/", status_code=302)
    # Host-only (no Domain), path-wide, unreadable by JavaScript, and not sent
    # on a cross-site request. No Secure: this is plain HTTP on loopback, and a
    # Secure cookie would simply never be stored.
    response.set_cookie(
        COOKIE_NAME,
        session,
        path="/",
        httponly=True,
        samesite="strict",
        secure=False,
    )
    return response
