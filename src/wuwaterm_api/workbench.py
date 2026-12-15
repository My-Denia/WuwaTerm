"""The browser-facing local workbench hosted by the standalone Core.

``wuwaterm-core workbench`` (also what a bare ``wuwaterm-core`` starts) runs one
loopback process that serves the static WuwaTerm-Web workbench at ``/`` and the
ordinary ``/v1`` API beside it, so the page and the API share one origin and the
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
  may update, cancel or reconfigure the model. The workbench mounts those four
  operations and no others; shutting the process down, importing an arbitrary
  path, handing cleanup a revision list or redirecting the download source are
  not reachable from the page at all (the managed mode keeps them).

Never logged from here: the session token, the launch code, or the LLM API key.
"""

from __future__ import annotations

import hmac
import mimetypes
import secrets
import threading
from dataclasses import dataclass
from pathlib import Path

from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse
from starlette.routing import Match, Mount
from starlette.types import ASGIApp, Receive, Scope, Send

from wuwaterm.application import ERROR_FORBIDDEN

from .errors import error_body
from .local import local_bearer_token
from .request_record import LAUNCH_PREFIX, request_id

COOKIE_NAME = "wuwaterm_workbench"

# Paths that answer without a browser session, exactly as they do in every
# other mode: a supervisor probes them and neither reads state nor spends a
# budget.
PUBLIC_PATHS = frozenset({"/healthz", "/readyz"})

SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
SAME_ORIGIN_FETCH_SITES = frozenset({"same-origin", "none"})

# Path families the API owns. A request below one of them that reached the
# static mount matched no route, so it must get the routing answer (404, or 405
# for a known path with the wrong method) rather than the static tree's.
API_OWNED_PATHS = frozenset(
    {"/v1", "/healthz", "/readyz", "/metrics", "/openapi.json"}
)
API_OWNED_PREFIXES = ("/v1/", "/_workbench/")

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


WORKBENCH_SOURCES = frozenset({"built-in", "installed", "--web-dir"})
WORKBENCH_PLATFORMS = frozenset({"windows", "posix"})


@dataclass(frozen=True)
class WorkbenchSnapshot:
    """The resolved Web build a start serves, captured once at startup.

    ``core_cli`` builds this from the resolution it already made - which
    build, from which source - and hands it in; nothing later re-reads the
    selection or the network to refresh it, and a running process keeps
    serving the build it opened. ``version`` is ``None`` when the served
    directory carries no readable stamp (an explicit ``--web-dir`` can be a
    plain static build): the source still holds, only the version is
    unknown. The path is deliberately not part of the snapshot: the browser
    status exposes the version, source and platform, never a local path.
    """

    version: str | None
    source: str
    platform: str

    def __post_init__(self) -> None:
        if self.source not in WORKBENCH_SOURCES:
            raise ValueError("unknown Web workbench source")
        if self.platform not in WORKBENCH_PLATFORMS:
            raise ValueError("unknown Web workbench platform")
        if self.version is not None and (
            not isinstance(self.version, str) or not self.version.strip()
        ):
            raise ValueError("invalid Web workbench version")

    def public(self) -> dict[str, str | None]:
        """The browser-facing projection: version, source and platform only."""
        return {
            "version": self.version,
            "source": self.source,
            "platform": self.platform,
        }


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


class WorkbenchMount(Mount):
    """The Web build at ``/``, except where the API owns the answer.

    Starlette tries routes in order and a ``Mount`` matches every path, so
    mounted last it would still swallow a later route's partial match: a known
    path with the wrong method would become a static 404 instead of 405, an
    unknown API path would lose its envelope, and the request record would name
    the static fallback instead of the route template. Declining the API's own
    path families here restores the framework's own answer without a second
    copy of the route table.
    """

    def matches(self, scope: Scope) -> tuple[Match, Scope]:
        if scope["type"] == "http":
            path = str(scope.get("path", ""))
            if path in API_OWNED_PATHS or path.startswith(API_OWNED_PREFIXES):
                return Match.NONE, {}
        return super().matches(scope)


def workbench_origin(host: str, port: int) -> str:
    """The one origin this process answers, in URL and ``Host`` form."""
    authority = f"[{host}]" if ":" in host else host
    if port == 80:
        # Browsers leave the HTTP default port out of Host and Origin, so
        # keeping it would make --port 80 refuse its own page.
        return f"http://{authority}"
    return f"http://{authority}:{port}"


class LocalWorkbench:
    """One browser session's worth of state, held only in this process.

    The launch code is single-use and there is at most one session: opening
    the link again reuses the cookie that already exists, and ending the
    process is what makes the cookie stop working, which is exactly the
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
        snapshot: WorkbenchSnapshot | None = None,
    ) -> None:
        self.web_dir = validate_web_dir(web_dir)
        self.host = host
        self.port = port
        # The already-resolved, read-only snapshot ``core_cli`` passes in.
        # ``None`` keeps the pre-snapshot behaviour: the browser status says
        # nothing about the Web build instead of guessing at it.
        self.snapshot = snapshot
        self.origin = workbench_origin(host, port)
        self._netloc = self.origin.split("://", 1)[1]
        self._session_token = session_token or secrets.token_hex(32)
        self._launch_code: str | None = secrets.token_urlsafe(32)
        self._session: str | None = None
        self._lock = threading.Lock()

    @property
    def session_token(self) -> str:
        """The bearer secret the API authenticates. Held, never printed."""
        return self._session_token

    @property
    def bearer_token(self) -> str:
        return local_bearer_token(self._session_token)

    @property
    def launch_path(self) -> str:
        if self._launch_code is None:  # pragma: no cover - read once at startup
            raise WorkbenchError("the launch link has already been used")
        return f"{LAUNCH_PREFIX}/{self._launch_code}"

    @property
    def launch_url(self) -> str:
        return f"{self.origin}{self.launch_path}"

    @property
    def launch_pending(self) -> bool:
        with self._lock:
            return self._launch_code is not None

    @property
    def root_url(self) -> str:
        return f"{self.origin}/"

    def consume_launch_code(self, code: object) -> str | None:
        """Spend the launch code and return the session id, or ``None``.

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
            self._session = secrets.token_hex(32)
            return self._session

    def session_valid(self, value: object) -> bool:
        if not isinstance(value, str) or not value:
            return False
        with self._lock:
            session = self._session
        return session is not None and hmac.compare_digest(value, session)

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

    A request without the browser cookie is left to the ordinary bearer
    authentication, exactly as outside the workbench. A request carrying the
    cookie is this page's: its origin is checked and it is given the same
    in-process bearer the managed routes expect. What the browser may reach is
    decided by which routes are mounted, not by a second path list here.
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
                request,
                send,
                status=403,
                code=ERROR_FORBIDDEN,
                message="the workbench accepts only its own loopback origin",
            )
            return

        path = str(scope.get("path", ""))
        if path.startswith(f"{LAUNCH_PREFIX}/") or path in PUBLIC_PATHS:
            await self.app(scope, receive, send)
            return

        session_ok = self.workbench.session_valid(
            request.cookies.get(COOKIE_NAME)
        )
        is_api = path == "/v1" or path.startswith("/v1/")
        if is_api:
            if session_ok:
                if not self.workbench.origin_allowed(request):
                    await _send_refusal(
                        request,
                        send,
                        status=403,
                        code=ERROR_FORBIDDEN,
                        message="the workbench accepts requests only from its own page",
                    )
                    return
                _inject_bearer(scope, self.workbench.bearer_token)
            # Without the cookie the ordinary auth dependency answers, with
            # the same 401 a managed client outside the workbench would get.
            await self.app(scope, receive, send)
            return

        if not session_ok:
            await _send_session_required(request, send, self.workbench)
            return
        await self.app(scope, receive, send)


def _inject_bearer(scope: Scope, token: str) -> None:
    """Give a cookie-authenticated request the in-process bearer.

    Replaces any ``Authorization`` the caller sent rather than keeping it: the
    cookie session is the credential for this request, and a page-supplied
    header must not widen what it can do. The managed dependency reads the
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
    request: Request,
    send: Send,
    *,
    status: int,
    code: str,
    message: str,
) -> None:
    """Answer with the stable envelope, from a layer that cannot raise.

    This middleware sits outside the routing app's exception handlers, so it
    writes the document those handlers would have written.
    """
    response = JSONResponse(
        error_body(code, message, request_id(request)),
        status_code=status,
        headers={"Cache-Control": "no-store"},
    )
    await response(request.scope, request.receive, send)


async def _send_session_required(
    request: Request, send: Send, workbench: LocalWorkbench
) -> None:
    """Explain the one way into the workbench, without naming any secret."""
    if workbench.launch_pending:
        lines: tuple[str, ...] = (
            "This is the local WuwaTerm workbench.",
            "Open the launch link printed in the terminal that started it.",
        )
    else:
        lines = (
            "This is the local WuwaTerm workbench.",
            "The launch link has already been used. Restart the workbench to",
            "print a new one, then open it in this browser.",
        )
    response = PlainTextResponse(
        "\n".join(lines) + "\n",
        status_code=401,
        headers={"Cache-Control": "no-store"},
    )
    await response(request.scope, request.receive, send)
