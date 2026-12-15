"""The browser-facing local workbench hosted by the standalone Core.

``wuwaterm-core workbench`` (also what a bare ``wuwaterm-core`` starts) runs one
loopback process that serves the static WuwaTerm-Web workbench at ``/`` and the
ordinary ``/v1`` API beside it, so the page and the API share an origin and the
browser can reach the API without a proxy. The dictionary, the LLM
configuration and the revision manager are the managed runtime's
(:mod:`wuwaterm_api.local`); this module adds a browser door to that runtime and
never a second copy of it.

What is specific to the browser door, and why each piece exists:

* **One launch link.** The terminal prints a URL carrying a single-use code.
  Opening it exchanges the code for an ``HttpOnly`` session cookie and
  redirects to ``/``. The cookie is the only browser credential; the bearer
  token the API expects never reaches JavaScript and is never printed. The
  session lives in this process's memory, so stopping the process invalidates
  it.
* **One fixed origin.** The workbench listens on loopback and answers only its
  own ``Host``. A request that carries the session cookie is accepted only when
  its ``Origin`` (or, for safe methods, its absence) names this same origin, and
  a non-safe method must state it. That is the CSRF boundary: another page in
  the same browser cannot make the workbench act on its behalf, and a DNS
  rebinding name cannot reach the API by resolving to loopback.
* **A narrower control surface.** A cookie session may read the data status and
  may update, cancel or reconfigure the model. It may not shut the process
  down, import an arbitrary path, hand cleanup a revision list, or redirect the
  download source; those stay on the managed bearer contract.

Never logged from here: the session token, the launch code, or the LLM API key.
"""

from __future__ import annotations

import hmac
import json
import mimetypes
import secrets
import threading
from pathlib import Path

from starlette.requests import Request
from starlette.types import ASGIApp, Receive, Scope, Send

from wuwaterm.application import ERROR_FORBIDDEN, ERROR_INVALID_REQUEST

from .errors import MESSAGE_BY_CODE, error_body
from .request_record import request_id

COOKIE_NAME = "wuwaterm_workbench"
LAUNCH_PREFIX = "/_workbench/launch"

# Paths that answer without a browser session, exactly as they do in every
# other mode: a supervisor probes them and neither reads state nor spends a
# budget.
PUBLIC_PATHS = frozenset({"/healthz", "/readyz"})

# The complete set of local-control operations a browser session may drive.
# Deliberately an allowlist: a route added to the managed surface later is
# refused here until someone decides it belongs in a browser.
BROWSER_LOCAL_REQUESTS = frozenset(
    {
        ("GET", "/v1/local/data/status"),
        ("POST", "/v1/local/data/update"),
        ("POST", "/v1/local/data/cancel"),
        ("POST", "/v1/local/llm-config"),
    }
)

LOCAL_CONTROL_PREFIX = "/v1/local"
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
SAME_ORIGIN_FETCH_SITES = frozenset({"same-origin", "none"})

# Python's mimetypes table is conservative about the few types a modern Web
# build actually ships. Registering them is process-global and additive, and it
# is what lets a browser stream-compile a WASM kernel instead of downloading it
# as an opaque blob.
WEB_MIME_TYPES: tuple[tuple[str, str], ...] = (
    (".wasm", "application/wasm"),
    (".mjs", "text/javascript"),
    (".webmanifest", "application/manifest+json"),
    (".woff2", "font/woff2"),
)


class WorkbenchError(ValueError):
    """The local workbench cannot start with what it was given."""


def validate_web_dir(path: str | Path) -> Path:
    """Return the resolved static build directory, or refuse it.

    The workbench serves the official WuwaTerm-Web assets; it never copies
    them into Core. A directory without ``index.html`` is not that build, and
    starting a browser at a 404 is worse than refusing to start.
    """
    root = Path(path).expanduser()
    try:
        resolved = root.resolve(strict=True)
    except OSError:
        raise WorkbenchError(
            f"the Web workbench assets are missing: {root} "
            "(pass --web-dir with the WuwaTerm-Web static build)"
        ) from None
    if not resolved.is_dir():
        raise WorkbenchError(f"the Web workbench path is not a directory: {resolved}")
    if not (resolved / "index.html").is_file():
        raise WorkbenchError(
            f"the Web workbench directory has no index.html: {resolved} "
            "(pass --web-dir with the WuwaTerm-Web static build)"
        )
    return resolved


def register_web_mime_types() -> None:
    """Teach the process the handful of Web types Python may not know."""
    for suffix, content_type in WEB_MIME_TYPES:
        mimetypes.add_type(content_type, suffix)


class WorkbenchStaticFiles:
    """Serve the Web build, but keep the API's own answer for ``/v1``.

    Mounted at ``/`` behind every API route, this is the last thing a request
    can reach. A path under ``/v1`` that got this far matched no route, so the
    API's stable envelope (rather than the static tree's plain text) is what a
    client sees, with the same 405-for-a-write distinction the routing layer
    would have made: a non-read method may simply be the wrong method on a
    route that exists, while a read that reached here is unknown.
    """

    def __init__(self, static: ASGIApp) -> None:
        self.static = static

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        path = str(scope.get("path", ""))
        if scope["type"] == "http" and (path == "/v1" or path.startswith("/v1/")):
            method = str(scope.get("method", "GET")).upper()
            await _send_refusal(
                send,
                Request(scope, receive),
                status=405 if method not in ("GET", "HEAD") else 404,
                code=ERROR_INVALID_REQUEST,
                message=MESSAGE_BY_CODE[ERROR_INVALID_REQUEST],
            )
            return
        await self.static(scope, receive, send)


def workbench_origin(host: str, port: int) -> str:
    """The one origin this process answers, in URL and ``Host`` form."""
    if ":" in host:
        return f"http://[{host}]:{port}"
    return f"http://{host}:{port}"


class LocalWorkbench:
    """One browser session's worth of state, held only in this process.

    The launch code is single-use and the sessions are an in-memory set: ending
    the process is what makes a cookie stop working, which is exactly the
    lifetime the workbench promises. Both are guarded by one lock because the
    launch route runs on the event loop while the server may serve several
    requests at once.
    """

    def __init__(
        self,
        web_dir: str | Path,
        host: str,
        port: int,
        *,
        session_token: str | None = None,
    ) -> None:
        self.web_dir = validate_web_dir(web_dir)
        self.host = host
        self.port = port
        self.origin = workbench_origin(host, port)
        self._netloc = self.origin.split("://", 1)[1]
        self._session_token = session_token or secrets.token_hex(32)
        self._launch_code: str | None = secrets.token_urlsafe(32)
        self._sessions: set[str] = set()
        self._lock = threading.Lock()

    @property
    def session_token(self) -> str:
        """The bearer secret the API authenticates. Held, never printed."""
        return self._session_token

    @property
    def bearer_token(self) -> str:
        return f"wtd1.local.{self._session_token}"

    @property
    def launch_path(self) -> str:
        if self._launch_code is None:  # pragma: no cover - read once at startup
            raise WorkbenchError("the launch link has already been used")
        return f"{LAUNCH_PREFIX}/{self._launch_code}"

    @property
    def launch_url(self) -> str:
        return f"{self.origin}{self.launch_path}"

    @property
    def api_url(self) -> str:
        return f"{self.origin}/v1"

    def consume_launch_code(self, code: object) -> str | None:
        """Spend the launch code and return a new session id, or ``None``.

        Constant-time comparison, because the code is the only thing between a
        local page and this API. A second use never succeeds: the code is
        cleared before the session is created.
        """
        if not isinstance(code, str) or not code:
            return None
        with self._lock:
            pending = self._launch_code
            if pending is None or not hmac.compare_digest(code, pending):
                return None
            self._launch_code = None
            session = secrets.token_hex(32)
            self._sessions.add(session)
            return session

    def session_valid(self, value: object) -> bool:
        if not isinstance(value, str) or not value:
            return False
        with self._lock:
            return any(
                hmac.compare_digest(value, known) for known in self._sessions
            )

    def host_allowed(self, value: object) -> bool:
        """Whether ``Host`` names this process's own loopback authority.

        Exact netloc, not a suffix: a rebinding name that resolves to loopback
        still arrives with its own ``Host`` and is refused, and so is a proxy
        that rewrites it. Ports are part of the authority because this process
        listens on exactly one.
        """
        if not isinstance(value, str):
            return False
        return value.strip().lower() == self._netloc.lower()

    def origin_allowed(self, request: Request) -> bool:
        """Whether a cookie-authenticated request comes from this page.

        ``Origin`` is the browser's own statement and cannot be set by a page
        for another origin. For unsafe methods it is required: a request with
        no ``Origin`` is not a same-origin form/fetch from this page. For safe
        methods it is usually absent on same-origin navigation, so it is
        checked only when present. ``Sec-Fetch-Site``, when the browser sends
        it, adds the same answer in the browser's own vocabulary.
        """
        origin = request.headers.get("origin")
        if origin is not None and origin.rstrip("/").lower() != self.origin.lower():
            return False
        if request.method not in SAFE_METHODS and origin is None:
            return False
        fetch_site = request.headers.get("sec-fetch-site")
        if fetch_site is not None and fetch_site.lower() not in SAME_ORIGIN_FETCH_SITES:
            return False
        return True


class WorkbenchMiddleware:
    """The browser door in front of the managed application.

    A bearer request keeps the managed contract untouched. A cookie request is
    translated into that same bearer inside this process, then bounded to the
    operations the browser may drive. Static files need the session too, so the
    page is only readable through the launch link.
    """

    def __init__(self, app: ASGIApp, workbench: LocalWorkbench) -> None:
        self.app = app
        self.workbench = workbench

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        request = Request(scope, receive)
        if not self.workbench.host_allowed(request.headers.get("host")):
            await _send_refusal(
                send,
                request,
                status=403,
                code=ERROR_FORBIDDEN,
                message="the workbench accepts only its own loopback origin",
            )
            return

        path = scope.get("path", "")
        if path.startswith(f"{LAUNCH_PREFIX}/") or path in PUBLIC_PATHS:
            await self.app(scope, receive, send)
            return

        session_ok = self.workbench.session_valid(
            request.cookies.get(COOKIE_NAME)
        )
        is_api = path == "/v1" or path.startswith("/v1/")
        if is_api:
            if not request.headers.get("authorization"):
                if not session_ok:
                    # No browser session and no bearer: the normal auth
                    # dependency answers the canonical 401, exactly as outside
                    # the workbench.
                    await self.app(scope, receive, send)
                    return
                if not self.workbench.origin_allowed(request):
                    await _send_refusal(
                        send,
                        request,
                        status=403,
                        code=ERROR_FORBIDDEN,
                        message="the workbench accepts requests only from its own page",
                    )
                    return
                if path == LOCAL_CONTROL_PREFIX or (
                    path.startswith(f"{LOCAL_CONTROL_PREFIX}/")
                    and (request.method, path) not in BROWSER_LOCAL_REQUESTS
                ):
                    await _send_refusal(
                        send,
                        request,
                        status=403,
                        code=ERROR_FORBIDDEN,
                        message="the workbench does not expose this local operation",
                    )
                    return
                _inject_bearer(scope, self.workbench.bearer_token)
            # A bearer request keeps the managed contract untouched; a cookie
            # request now carries the same header the managed path expects.
            await self.app(scope, receive, send)
            return

        if not session_ok:
            await _send_session_required(send)
            return
        await self.app(scope, receive, send)


def _inject_bearer(scope: Scope, token: str) -> None:
    """Add the in-process bearer to a cookie-authenticated request.

    Appended rather than merged into an existing value: the caller already had
    no ``Authorization`` (the middleware checked), and the dependency reads the
    header exactly as it would from a managed client.
    """
    headers = [
        (name, value)
        for name, value in scope["headers"]
        if name.lower() != b"authorization"
    ]
    headers.append((b"authorization", f"Bearer {token}".encode("ascii")))
    scope["headers"] = headers


async def _send_refusal(
    send: Send,
    request: Request,
    *,
    status: int,
    code: str,
    message: str,
) -> None:
    """Answer with the stable envelope, from a layer that cannot raise.

    This middleware sits outside the routing app's exception handlers, so it
    writes the document those handlers would have written.
    """
    body = json.dumps(
        error_body(code, message, request_id(request)), separators=(",", ":")
    ).encode("utf-8")
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"content-type", b"application/json"),
                (b"cache-control", b"no-store"),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})


async def _send_session_required(send: Send) -> None:
    """Explain the one way into the workbench, without naming any secret."""
    body = (
        "This is the local WuwaTerm workbench.\n"
        "Open the launch link printed in the terminal that started it.\n"
    ).encode("utf-8")
    await send(
        {
            "type": "http.response.start",
            "status": 401,
            "headers": [
                (b"content-type", b"text/plain; charset=utf-8"),
                (b"cache-control", b"no-store"),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})
