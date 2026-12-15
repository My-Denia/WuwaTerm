"""The routes a browser session starts from: the launch link and its surface.

Mounted only by the local workbench (``wuwaterm-core workbench``). The launch
link is a plain GET so the terminal can print a clickable URL; the code in the
path is single-use, is spent by
:class:`~wuwaterm_api.workbench.LocalWorkbench`, and never survives into the
record because the router template, not the concrete path, is what the request
log writes down.

The browser's local-control surface is built here from the managed endpoints
themselves. Mounting a subset, instead of mounting everything and refusing
inside the middleware, is what makes "not available" the routing 404 for every
method - the same answer an absent path gets outside the workbench.
"""

from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import PlainTextResponse, RedirectResponse, Response

from ..request_record import LAUNCH_PREFIX
from ..workbench import COOKIE_NAME
from . import local_control

router = APIRouter(include_in_schema=False)

# Exactly the operations the page may drive: read the data status, start or
# cancel a rebuild, configure the model. Shutdown, data import and the
# operator-only fields of an update stay on the managed surface, which the
# workbench does not mount.
browser_local_router = APIRouter(prefix="/v1/local", include_in_schema=False)
browser_local_router.add_api_route(
    "/data/status", local_control.data_status, methods=["GET"]
)
browser_local_router.add_api_route(
    "/data/update", local_control.data_update, methods=["POST"], status_code=202
)
browser_local_router.add_api_route(
    "/data/cancel", local_control.data_cancel, methods=["POST"]
)
browser_local_router.add_api_route(
    "/llm-config", local_control.llm_config, methods=["POST"]
)


@router.get(f"{LAUNCH_PREFIX}/{{code}}")
async def launch(request: Request, code: str) -> Response:
    """Exchange the printed code for an HttpOnly session, then show the page."""
    workbench = getattr(request.app.state, "workbench", None)
    if workbench is None:  # pragma: no cover - only a misassembled app
        return PlainTextResponse("the workbench is not assembled\n", status_code=404)
    session = workbench.consume_launch_code(code)
    if session is None:
        # Clicking the printed link again is ordinary once the code is spent,
        # so a browser that already holds the session goes straight to the
        # page. Anyone else gets an answer that says what to do, not a JSON
        # error pointing at a link that can never work.
        if workbench.session_valid(request.cookies.get(COOKIE_NAME)):
            return RedirectResponse("/", status_code=302)
        return PlainTextResponse(
            "The launch link is invalid or has already been used. "
            "Restart the workbench to print a new one.\n",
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
