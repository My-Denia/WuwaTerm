"""The standalone Core entry point: ``wuwaterm-core``.

Two audiences share one executable:

* a bare Core on a machine or in a container, which wants the same commands
  ``wuwaterm`` already offers plus a version document and an offline
  self-check;
* a desktop client that launches Core as a child process on a loopback port
  (``serve --local-managed``), authenticates it with one session token on
  stdin, and manages its dictionary and model configuration over
  ``/v1/local/*``.

Everything in this module is orchestration. The revision manager is
:mod:`wuwaterm.local_data`, the managed runtime is :mod:`wuwaterm_api.local`,
and the HTTP surface is :mod:`wuwaterm_api.app`.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import signal
import socket
import ssl
import sys
import tempfile
import threading
import webbrowser
from dataclasses import replace
from importlib.metadata import PackageNotFoundError, version as package_version
from importlib.resources import files as resource_files
from pathlib import Path

from wuwaterm import cli as core_commands
from wuwaterm.constants import (
    API_VERSION,
    LOCAL_CONTROL_VERSION,
    get_source_profile,
)
from wuwaterm.local_data import (
    MIN_READABLE_TERMS_SCHEMA,
    TERMS_SCHEMA_VERSION,
    user_data_root,
)
from wuwaterm.name_boundary import load_name_boundary_table
from wuwaterm.native_kernel import load_native_module

# Written beside a frozen Core executable by scripts/build_core_bundle.py; the
# only in-band record of the commit a standalone bundle was built from.
CORE_MANIFEST_NAME = "core-manifest.json"

# Subcommands that are exactly the existing Core CLI. Forwarding the raw
# argument list keeps one parser as the authority for their flags and help.
FORWARDED_COMMANDS = frozenset(
    {"refresh-data", "build-db", "build-kb", "counts", "lookup", "sentence"}
)


def service_version() -> str:
    try:
        return package_version("wuwaterm")
    except PackageNotFoundError:  # pragma: no cover - only in odd installs
        return "unknown"


def native_kernel_version() -> str | None:
    try:
        module = load_native_module()
    except Exception:  # noqa: BLE001 - the version document must still print
        return None
    if module is None:
        return None
    value = getattr(module, "KERNEL_VERSION", None)
    return str(value) if value is not None else None


def _frozen_source_commit() -> str | None:
    """The source commit recorded beside a frozen Core executable.

    A standalone bundle is built from exactly one commit and ships
    ``core-manifest.json`` next to its executable, while the release
    environment carries no ``WUWATERM_SOURCE_COMMIT`` - so the manifest is the
    only in-band record there. It is read from the executable's own directory,
    never the working directory: a bundle is run from wherever the user
    extracted it. A source checkout keeps its old semantics and reports the
    environment value only.
    """
    if not getattr(sys, "frozen", False):
        return None
    try:
        document = json.loads(
            Path(sys.executable)
            .resolve()
            .with_name(CORE_MANIFEST_NAME)
            .read_text(encoding="utf-8")
        )
    except (OSError, ValueError):
        return None
    if not isinstance(document, dict):
        return None
    commit = document.get("source_commit")
    if not isinstance(commit, str) or not commit.strip():
        return None
    return commit.strip()


def _source_commit() -> str | None:
    explicit = os.environ.get("WUWATERM_SOURCE_COMMIT", "").strip()
    return explicit or _frozen_source_commit()


def _version_document() -> dict[str, object]:
    profile = get_source_profile()
    return {
        "version": service_version(),
        # The environment wins when an operator sets it; a frozen bundle
        # otherwise reads the commit its manifest recorded. The identity of
        # the served dictionary is a separate document (GET /v1/dictionary)
        # read from the database itself.
        "source_commit": _source_commit(),
        "api_version": API_VERSION,
        "local_control_version": LOCAL_CONTROL_VERSION,
        "native_kernel_version": native_kernel_version(),
        "terms_schema_version": TERMS_SCHEMA_VERSION,
        "min_readable_terms_schema": MIN_READABLE_TERMS_SCHEMA,
        "data_profile": profile.name,
        "game_version": profile.expected_game_version,
        "data_commit": profile.pinned_commit,
    }


def _cmd_version(args: argparse.Namespace) -> int:
    document = _version_document()
    if args.json:
        print(json.dumps(document, indent=2, sort_keys=True))
        return 0
    for key in sorted(document):
        value = document[key]
        print(f"{key}: {'-' if value is None else value}")
    return 0


# --------------------------------------------------------------------------
# Offline self-check
# --------------------------------------------------------------------------


def _check_native_kernel() -> dict[str, object]:
    module = load_native_module()
    if module is None:
        raise RuntimeError("the native text kernel is not installed")
    version = getattr(module, "KERNEL_VERSION", None)
    # A loaded extension that cannot segment text is not a working kernel.
    ranges = module.sentence_ranges("One sentence. Two sentences.")
    if not ranges:
        raise RuntimeError("the native text kernel returned no sentence ranges")
    return {"version": str(version) if version is not None else None}


def _check_tls() -> dict[str, object]:
    context = ssl.create_default_context()
    if context is None:  # pragma: no cover - create_default_context never returns None
        raise RuntimeError("no TLS context")
    return {"openssl": ssl.OPENSSL_VERSION}


def _check_data_resources() -> dict[str, object]:
    package = resource_files("wuwaterm")
    words = package.joinpath("cjk_words.txt").read_text(encoding="utf-8")
    if not words.strip():
        raise RuntimeError("cjk_words.txt is empty")
    aliases = json.loads(
        package.joinpath("curated_aliases.json").read_text(encoding="utf-8")
    )
    if not isinstance(aliases, (dict, list)):
        raise RuntimeError("curated_aliases.json has an unexpected shape")
    return {
        "cjk_words": len(words.splitlines()),
        "curated_aliases": len(aliases),
        "name_boundary_source": load_name_boundary_table().source_commit,
    }


def _check_app_assembly() -> dict[str, object]:
    from wuwaterm_api.app import create_app
    from wuwaterm_api.settings import ApiSettings

    with tempfile.TemporaryDirectory(prefix="wuwaterm-self-check-") as tmp:
        root = Path(tmp)
        settings = ApiSettings(
            db_path=root / "terms.db",
            device_db_path=root / "devices.db",
            knowledge_db_path=None,
        )
        app = create_app(settings)
        paths = set(app.openapi().get("paths", {}))
        for expected in ("/healthz", "/readyz", f"/{API_VERSION}/terms"):
            if expected not in paths:
                raise RuntimeError(f"the application is missing {expected}")
        # Assembly must not have touched the filesystem it was pointed at.
        leftovers = sorted(entry.name for entry in root.iterdir())
        if leftovers:
            raise RuntimeError("application assembly created local state")
    return {"routes": len(paths)}


def _cmd_self_check(args: argparse.Namespace) -> int:
    checks: dict[str, object] = {}
    ok = True
    for name, check in (
        ("native_kernel", _check_native_kernel),
        ("tls", _check_tls),
        ("data_resources", _check_data_resources),
        ("app_assembly", _check_app_assembly),
    ):
        try:
            detail = check()
        except Exception as exc:  # noqa: BLE001 - reported as a check, never raised
            checks[name] = {"ok": False, "error": type(exc).__name__}
            ok = False
        else:
            checks[name] = {"ok": True, **detail}
    document = {"ok": ok, "version": service_version(), "checks": checks}
    print(json.dumps(document, indent=2, sort_keys=True))
    return 0 if ok else 1


# --------------------------------------------------------------------------
# serve
# --------------------------------------------------------------------------


def _process_alive(pid: int) -> bool:
    """Whether ``pid`` still runs, on POSIX and on Windows without extra deps."""
    if pid <= 0:
        return True
    if os.name == "nt":
        import ctypes

        windll = getattr(ctypes, "windll", None)
        if windll is None:  # pragma: no cover - only a broken Windows build
            return False
        kernel32 = windll.kernel32
        synchronize = 0x00100000
        handle = kernel32.OpenProcess(synchronize, False, pid)
        if not handle:
            return False
        try:
            # WAIT_TIMEOUT means the process object exists but has not exited.
            return kernel32.WaitForSingleObject(handle, 0) == 0x102
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _start_stdin_watcher(eof: threading.Event) -> None:
    """Watch stdin for EOF on a daemon thread.

    A thread rather than ``loop.add_reader``: the latter does not cover pipes
    on Windows, and the reader is a daemon so a still-open stdin never delays
    process exit.
    """

    def reader() -> None:
        try:
            while True:
                line = sys.stdin.readline()
                if line == "":
                    eof.set()
                    return
        except Exception:  # noqa: BLE001 - a closed stdin is an exit signal
            eof.set()

    threading.Thread(target=reader, name="wuwaterm-stdin-watch", daemon=True).start()


def _bound_port(server, requested: int) -> int:
    if requested:
        return requested
    for bound in getattr(server, "servers", ()) or ():
        for sock in getattr(bound, "sockets", ()) or ():
            try:
                address = sock.getsockname()
            except OSError:
                continue
            if isinstance(address, tuple) and len(address) >= 2:
                return int(address[1])
    return requested


async def _wait_for_managed_exit(
    server,
    runtime,
    *,
    parent_pid: int | None,
    watch_stdin: bool,
) -> None:
    stdin_eof = threading.Event()
    if watch_stdin:
        _start_stdin_watcher(stdin_eof)
    while not server.should_exit:
        if runtime.shutdown_requested() or stdin_eof.is_set():
            return
        if parent_pid is not None and not _process_alive(parent_pid):
            return
        await asyncio.sleep(0.1 if parent_pid is None else 0.5)


def _load_local_settings(args: argparse.Namespace):
    """Environment and overrides, validated the same way in both local modes."""
    from wuwaterm_api.cli import configure_logging
    from wuwaterm_api.local import LOCAL_MANAGED_RATE_LIMIT_PER_MINUTE
    from wuwaterm_api.settings import (
        ApiSettings,
        validate_log_level,
        validate_loopback_bind,
        validate_managed_port,
        validate_serve_numeric_settings,
    )

    settings = ApiSettings.from_env()
    validate_serve_numeric_settings(settings)
    configure_logging(validate_log_level(settings.log_level))
    # Loopback only, by the same guard (and the same refusal of a hostname) as
    # the ordinary serve path.
    host = validate_loopback_bind(args.host or settings.bind)
    port = validate_managed_port(settings.port if args.port is None else args.port)
    if not os.environ.get("WUWATERM_API_RATE_LIMIT_PER_MINUTE", "").strip():
        # One owner on one machine: the shared-service default would throttle
        # a batch translation. An explicit value in the environment still
        # wins.
        settings = replace(
            settings, rate_limit_per_minute=LOCAL_MANAGED_RATE_LIMIT_PER_MINUTE
        )
    return settings, host, port


async def _run_local_server(
    app,
    runtime,
    *,
    host: str,
    port: int,
    log_level: str,
    sockets: list[socket.socket] | None = None,
    on_started=None,
    wait_for_exit=None,
) -> int:
    """Run one uvicorn server and own its whole lifecycle.

    Both local modes start, wait and stop the same way; only what is printed
    once it listens and what ends it differ. ``on_started`` runs after the
    socket answers, so every line it prints is true when it appears.
    ``wait_for_exit`` is for a mode that can be asked to stop from inside
    (managed shutdown, parent exit); without it the server serves until it is
    interrupted.
    """
    import uvicorn

    from wuwaterm_api.server import CoreServer

    runtime.bind_loop(asyncio.get_running_loop())
    server = CoreServer(
        uvicorn.Config(
            app,
            host=host,
            port=port,
            log_level=log_level,
            access_log=False,
        )
    )
    serve_task = asyncio.create_task(server.serve(sockets=sockets))
    try:
        while not server.started and not serve_task.done():
            await asyncio.sleep(0.02)
        if not server.started:
            # A startup failure must not disappear into the shutdown below:
            # await the finished task so its reason reaches stderr.
            try:
                await serve_task
            except SystemExit as exc:  # uvicorn exits this way on a bind failure
                return int(exc.code or 1)
            except Exception as exc:  # noqa: BLE001 - one line, no traceback on a CLI
                print(
                    f"error: the local server stopped before it started: {exc}",
                    file=sys.stderr,
                )
            return 1
        if on_started is not None:
            await on_started(server)
        if wait_for_exit is not None:
            await wait_for_exit(server)
            # The wait only observes why the process should stop (shutdown
            # route, stdin EOF, parent exit); uvicorn's serve() finishes when
            # it sees should_exit. Setting it here is what turns that reason
            # into an actual stop instead of waiting forever on serve_task.
            server.should_exit = True
        await serve_task
        return 0
    finally:
        server.should_exit = True
        if not serve_task.done():
            with contextlib.suppress(Exception):
                await serve_task


def _serve_local(args: argparse.Namespace) -> int:
    from wuwaterm_api.app import create_app
    from wuwaterm_api.local import (
        LocalAuthError,
        LocalDeviceStore,
        LocalRuntime,
        read_session_bootstrap,
    )
    from wuwaterm_api.settings import ApiConfigError

    if not args.data_dir:
        print("error: --local-managed requires --data-dir <DIR>", file=sys.stderr)
        return 2
    if not args.auth_stdin:
        print("error: --local-managed requires --auth-stdin", file=sys.stderr)
        return 2
    if args.parent_pid is not None and args.parent_pid <= 0:
        print("error: --parent-pid must be a positive process id", file=sys.stderr)
        return 2
    try:
        settings, host, port = _load_local_settings(args)
    except ApiConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    try:
        bootstrap = read_session_bootstrap(sys.stdin)
    except LocalAuthError:
        # Fixed wording, never the input: a malformed bootstrap is usually
        # credential material pasted from the wrong place.
        print(
            "error: invalid local session bootstrap on stdin "
            "(expected JSON with a 64-hex session_token, or the token alone)",
            file=sys.stderr,
        )
        return 2
    runtime = None
    try:
        runtime = LocalRuntime(
            args.data_dir,
            settings,
            llm_config=bootstrap.llm.config,
            provider_preset=bootstrap.llm.provider_preset,
        )
        app = create_app(
            settings,
            device_store=LocalDeviceStore(bootstrap.session_token),
            term_service=runtime.term_service,
            translator=runtime.translator,
            knowledge_runtime=runtime.knowledge_runtime,
            local_managed=True,
            local_runtime=runtime,
        )
        runtime.attach(app)

        async def on_started(server) -> None:
            status = runtime.status()
            handshake = {
                "ready": True,
                "host": host,
                "port": _bound_port(server, port),
                "pid": os.getpid(),
                "core_version": service_version(),
                "api_version": API_VERSION,
                "local_control_version": LOCAL_CONTROL_VERSION,
                "terms_ready": bool(status["terms_ready"]),
                "knowledge_ready": bool(status["knowledge_ready"]),
            }
            print(json.dumps(handshake, sort_keys=True), flush=True)

        async def wait_for_exit(server) -> None:
            await _wait_for_managed_exit(
                server, runtime, parent_pid=args.parent_pid, watch_stdin=True
            )

        return asyncio.run(
            _run_local_server(
                app,
                runtime,
                host=host,
                port=port,
                log_level=args.log_level,
                on_started=on_started,
                wait_for_exit=wait_for_exit,
            )
        )
    except KeyboardInterrupt:  # pragma: no cover - interactive stop
        return 0
    except Exception as exc:  # noqa: BLE001 - reported without a traceback on a CLI
        print(f"error: managed Core failed: {type(exc).__name__}", file=sys.stderr)
        return 1
    finally:
        if runtime is not None:
            runtime.close()


def _cmd_serve(args: argparse.Namespace) -> int:
    if args.local_managed:
        return _serve_local(args)
    from wuwaterm_api.auth import DeviceStoreError
    from wuwaterm_api.cli import serve
    from wuwaterm_api.settings import ApiConfigError

    try:
        return serve(
            argparse.Namespace(host=args.host, port=args.port, log_level=args.log_level)
        )
    except (DeviceStoreError, ApiConfigError) as exc:
        # A bad bind, port, numeric setting or device store is a configuration
        # answer, not a crash: the same concise exit the wuwaterm-api CLI gives.
        print(f"error: {exc}", file=sys.stderr)
        return 2


# --------------------------------------------------------------------------
# workbench
# --------------------------------------------------------------------------


def _default_web_dir() -> Path:
    """The Web assets directory when none was passed.

    A frozen Core is unpacked beside its ``web/`` directory, so the
    executable's own directory is the answer - never the working directory,
    for the same reason the manifest in :func:`_frozen_source_commit` is read
    from there. A source checkout carries no such directory; ``--web-dir``
    points at the WuwaTerm-Web build there.
    """
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent / "web"
    return Path("web")


def _default_data_dir() -> str:
    """Where the workbench keeps its revisions when nothing was passed.

    Anchored to the user's data directory, never to the working directory:
    the bundle is started from wherever it was unpacked - a shortcut, another
    folder, a read-only directory - and every start must find the same
    dictionary. The root itself is shared with the installed Web workbench
    store, which sits beside ``core-data`` rather than inside it.
    """
    return str(user_data_root() / "core-data")


def _bind_workbench_socket(
    host: str, port: int, *, explicit: bool
) -> tuple[socket.socket, int, str | None]:
    """Bind the workbench listener before the server starts.

    Uvicorn binds on startup, which would make a port conflict an error after
    the process already looks started and could leave the printed address a
    guess. Binding first lets the default case fall back to an OS-assigned
    port, lets an explicitly requested port fail with one clear sentence, and
    hands uvicorn the very socket that was checked - so nothing can take the
    port in between.

    Returns the bound socket, its port, and a one-line notice when the
    requested port was not available and the fallback was used.
    """
    from wuwaterm_api.workbench import WorkbenchError

    family = socket.AF_INET6 if ":" in host else socket.AF_INET

    def attempt(value: int) -> socket.socket:
        candidate = socket.socket(family, socket.SOCK_STREAM)
        if os.name == "nt":
            # Windows: SO_REUSEADDR lets a second process bind a port that is
            # already listening, so a conflict would go unnoticed and two
            # processes would share it. Exclusive use is what makes the bind
            # fail, which the fallback and the explicit-port error rely on.
            exclusive = getattr(socket, "SO_EXCLUSIVEADDRUSE", None)
            if exclusive is not None:
                candidate.setsockopt(socket.SOL_SOCKET, exclusive, 1)
        else:
            # POSIX: a just-closed listener in TIME_WAIT must not look like a
            # conflict.
            candidate.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            candidate.bind((host, value))
        except OSError:
            candidate.close()
            raise
        return candidate

    try:
        bound = attempt(port)
    except OSError as exc:
        if explicit:
            raise WorkbenchError(
                f"the workbench cannot listen on {host}:{port}: "
                f"{exc.strerror or 'address unavailable'}"
            ) from exc
        try:
            fallback = attempt(0)
        except OSError as fallback_error:
            raise WorkbenchError(
                "the workbench cannot listen on any loopback port"
            ) from fallback_error
        actual = int(fallback.getsockname()[1])
        return fallback, actual, f"port {port} is not available; using {actual} instead"
    # Even an explicit 0 means "any port": the address printed and the origin
    # the browser session is fixed to must be the one actually bound.
    return bound, int(bound.getsockname()[1]), None


def _open_browser(url: str) -> None:
    """Open the launch link when a browser exists; never fail the server.

    A headless machine, a missing default browser or a browser that cannot be
    started are all ordinary: the printed link is the real interface, and the
    workbench must keep serving while the user opens it by hand.
    """
    try:
        opened = webbrowser.open(url)
    except (webbrowser.Error, OSError) as exc:
        print(
            f"note: could not open a browser ({exc}); open the link above yourself.",
            file=sys.stderr,
        )
        return
    if not opened:
        print(
            "note: no browser was opened; open the link above yourself.",
            file=sys.stderr,
        )


def _cmd_workbench(args: argparse.Namespace) -> int:
    """Serve the browser workbench and the managed runtime from one process."""
    from wuwaterm_api.app import create_app
    from wuwaterm_api.local import LocalDeviceStore, LocalRuntime
    from wuwaterm_api.settings import ApiConfigError
    from wuwaterm_api.workbench import (
        LocalWorkbench,
        WorkbenchError,
        WorkbenchSnapshot,
        validate_web_dir,
    )

    try:
        settings, host, port = _load_local_settings(args)
        # An explicit --web-dir wins and keeps validate_web_dir's original
        # entry check; otherwise a selected installed build is considered and
        # the built-in one is the fallback. This never touches the network.
        from wuwaterm.web_component import resolve_workbench_dir

        web = resolve_workbench_dir(args.web_dir, _default_web_dir())
        web_dir = validate_web_dir(web.path)
    except (ApiConfigError, WorkbenchError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    # The resolution above is the one read this start ever makes: the
    # snapshot carries its version and source (the version is None for an
    # explicit directory with no readable, valid stamp), and the browser
    # status later exposes exactly this, never a path.
    snapshot = WorkbenchSnapshot(
        version=web.version,
        source=web.source,
        platform="windows" if os.name == "nt" else "posix",
    )
    # A port from --port or the environment was asked for; the built-in
    # default may move out of the way instead of failing.
    explicit_port = args.port is not None or bool(
        os.environ.get("WUWATERM_API_PORT", "").strip()
    )
    try:
        sock, bound_port, notice = _bind_workbench_socket(
            host, port, explicit=explicit_port
        )
    except WorkbenchError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    # The origin is known only after binding, and both the session guard and
    # the printed links are built from it.
    workbench = LocalWorkbench(web_dir, host, bound_port, snapshot=snapshot)
    # Ctrl+Break is the only console event Windows can aim at a new process
    # group. Installing this before uvicorn does means uvicorn restores it and
    # its final re-raise becomes the KeyboardInterrupt handled below, instead
    # of the console default that skips every ``finally`` block.
    sigbreak = getattr(signal, "SIGBREAK", None)
    previous_sigbreak = (
        signal.signal(sigbreak, signal.default_int_handler) if sigbreak is not None else None
    )
    runtime = None
    try:
        runtime = LocalRuntime(args.data_dir, settings)
        app = create_app(
            settings,
            device_store=LocalDeviceStore(workbench.session_token),
            term_service=runtime.term_service,
            translator=runtime.translator,
            knowledge_runtime=runtime.knowledge_runtime,
            # The browser drives the managed runtime, so it is assembled
            # exactly as a desktop-managed process: same runtime, same /v1,
            # and the browser subset of /v1/local, with the workbench door in
            # front of all of it.
            local_managed=True,
            local_runtime=runtime,
            workbench=workbench,
        )
        runtime.attach(app)

        async def on_started(server) -> None:
            if notice:
                print(notice, flush=True)
            if web.note:
                print(f"note: {web.note}", flush=True)
            # The version and its source are printed only once the socket
            # answers, so the line describes what this process really serves.
            print(
                f"Web:       {web.version or 'unknown'} ({web.source})",
                flush=True,
            )
            if web.source == "built-in":
                # The one discovery line for the independent Web line: the
                # built-in build is the only source a later ``web update``
                # can replace on the next start. An installed build already
                # came from that command, and an explicit --web-dir would
                # be misled by the hint - it always wins over the store.
                print(
                    "Web update: run 'wuwaterm-core web update' "
                    "to install a newer one (next start).",
                    flush=True,
                )
            # Printed only once the socket answers, so every line is true when
            # it appears, and flushed: the link is useless sitting in a pipe
            # buffer. The launch link spends a single-use code; the root
            # address is the one the browser can reuse once it holds the
            # session cookie.
            print(f"Workbench: {workbench.launch_url}", flush=True)
            print(f"Root:      {workbench.root_url}", flush=True)
            print(f"Port:      {bound_port}", flush=True)
            print("Press Ctrl+C to stop the workbench.", flush=True)
            if args.open_browser:
                await asyncio.to_thread(_open_browser, workbench.launch_url)

        return asyncio.run(
            _run_local_server(
                app,
                runtime,
                host=host,
                port=bound_port,
                log_level=args.log_level,
                sockets=[sock],
                on_started=on_started,
            )
        )
    except KeyboardInterrupt:  # pragma: no cover - interactive stop
        return 0
    except Exception as exc:  # noqa: BLE001 - reported without a traceback on a CLI
        print(f"error: the workbench failed: {type(exc).__name__}", file=sys.stderr)
        return 1
    finally:
        if sigbreak is not None:
            signal.signal(
                sigbreak,
                previous_sigbreak
                if previous_sigbreak is not None
                else signal.SIG_DFL,
            )
        if runtime is not None:
            runtime.close()
        with contextlib.suppress(OSError):
            sock.close()


# --------------------------------------------------------------------------
# web
# --------------------------------------------------------------------------


def _cmd_web(args: argparse.Namespace) -> int:
    """Inspect, install and select the static Web workbench."""
    from wuwaterm import web_component as web

    web_dir = getattr(args, "web_dir", None) or _default_web_dir()
    try:
        if args.web_command == "status":
            document = web.status_document(web_dir=web_dir)
            print(
                json.dumps(document, indent=2, sort_keys=True)
                if args.json
                else web.render_status(document)
            )
            return 0
        if args.web_command == "check":
            document = web.check_update(web_dir=web_dir)
            print(
                json.dumps(document, indent=2, sort_keys=True)
                if args.json
                else web.render_check(document)
            )
            return 0
        if args.web_command == "update":
            document = web.update_workbench(web_dir=web_dir)
            print(
                json.dumps(document, indent=2, sort_keys=True)
                if args.json
                else web.render_update(document)
            )
            return 0
        if args.web_command == "select":
            path = web.select_version(args.version, web_dir=web_dir)
            print(
                f"Selected Web workbench {args.version}; it starts on the "
                f"next run ({path})."
            )
            return 0
        if args.web_command == "restore":
            removed = web.restore_builtin()
            if removed:
                print(
                    "Restored the built-in Web workbench; installed versions "
                    "are kept."
                )
            else:
                print(
                    "The built-in Web workbench was already in use; installed "
                    "versions are kept."
                )
            return 0
    except web.WebComponentError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:  # pragma: no cover - interactive stop
        return 0
    return 2


# --------------------------------------------------------------------------
# Parser
# --------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="wuwaterm-core",
        description=(
            "Standalone WuwaTerm Core: dictionary builds, the HTTP service, "
            "and the desktop-managed runtime."
        ),
        epilog=(
            "forwarded commands, run by the wuwaterm CLI: "
            + ", ".join(sorted(FORWARDED_COMMANDS))
        ),
    )
    sub = parser.add_subparsers(dest="command", required=True)

    version = sub.add_parser("version", help="print the runtime version document")
    version.add_argument("--json", action="store_true", help="emit JSON")
    version.set_defaults(func=_cmd_version)

    check = sub.add_parser(
        "self-check", help="offline checks of the kernel, TLS, resources and app"
    )
    check.set_defaults(func=_cmd_self_check)

    serve = sub.add_parser("serve", help="run the HTTP server")
    serve.add_argument("--host", default=None, help="override WUWATERM_API_BIND")
    serve.add_argument(
        "--port",
        type=int,
        default=None,
        help=(
            "override WUWATERM_API_PORT (0 asks the OS for a free port, "
            "only with --local-managed)"
        ),
    )
    serve.add_argument(
        "--log-level",
        default="info",
        help="uvicorn's own server log level (not the request records)",
    )
    serve.add_argument(
        "--local-managed",
        action="store_true",
        help="desktop-managed mode: loopback only, stdin session token, /v1/local",
    )
    serve.add_argument(
        "--data-dir",
        default=None,
        help="revision directory (active.json + revisions/) for managed mode",
    )
    serve.add_argument(
        "--auth-stdin",
        action="store_true",
        help="read the session bootstrap line from stdin (managed mode)",
    )
    serve.add_argument(
        "--parent-pid",
        type=int,
        default=None,
        help="exit when this process disappears (managed mode)",
    )
    serve.set_defaults(func=_cmd_serve)

    workbench = sub.add_parser(
        "workbench",
        help="serve the local Web workbench and the API on loopback",
        description=(
            "Serve the WuwaTerm-Web workbench at / and the /v1 API from one "
            "loopback process, with a one-time launch link. This is what a "
            "bare `wuwaterm-core` starts."
        ),
    )
    workbench.add_argument("--host", default=None, help="override WUWATERM_API_BIND")
    workbench.add_argument(
        "--port",
        type=int,
        default=None,
        help=(
            "override WUWATERM_API_PORT (0 asks the OS for a free port); an "
            "occupied port falls back to a free one unless it was asked for"
        ),
    )
    workbench.add_argument(
        "--web-dir",
        default=None,
        help=(
            "WuwaTerm-Web static build served at / (default: web beside a "
            "frozen executable, or ./web)"
        ),
    )
    workbench.add_argument(
        "--data-dir",
        default=_default_data_dir(),
        help=(
            "revision directory (active.json + revisions/) for the local "
            "runtime [default: %(default)s]"
        ),
    )
    workbench.add_argument(
        "--log-level",
        default="info",
        help="uvicorn's own server log level (not the request records)",
    )
    workbench.add_argument(
        "--open-browser",
        action="store_true",
        help="open the launch link in the default browser",
    )
    workbench.set_defaults(func=_cmd_workbench)

    web = sub.add_parser(
        "web",
        help="inspect, install and select the static Web workbench",
        description=(
            "The Web workbench served by `workbench` comes from the build "
            "shipped beside Core or from a verified web-v* release installed "
            "under the user's data directory. These commands never change a "
            "running workbench: a selection applies to the next start."
        ),
    )
    web_sub = web.add_subparsers(dest="web_command", required=True)
    web_dir_help = (
        "the built-in Web build (default: web beside a frozen executable, "
        "or ./web)"
    )

    web_status = web_sub.add_parser(
        "status", help="show the built-in, selected and installed builds"
    )
    web_status.add_argument("--web-dir", default=None, help=web_dir_help)
    web_status.add_argument("--json", action="store_true", help="emit JSON")
    web_status.set_defaults(func=_cmd_web)

    web_check = web_sub.add_parser(
        "check", help="look for the newest compatible Web release"
    )
    web_check.add_argument("--web-dir", default=None, help=web_dir_help)
    web_check.add_argument("--json", action="store_true", help="emit JSON")
    web_check.set_defaults(func=_cmd_web)

    web_update = web_sub.add_parser(
        "update", help="download, verify and select the newest compatible Web release"
    )
    web_update.add_argument("--web-dir", default=None, help=web_dir_help)
    web_update.add_argument("--json", action="store_true", help="emit JSON")
    web_update.set_defaults(func=_cmd_web)

    web_select = web_sub.add_parser(
        "select", help="use one already installed build on the next start"
    )
    web_select.add_argument("--web-dir", default=None, help=web_dir_help)
    web_select.add_argument("version", help="an installed X.Y.Z version")
    web_select.set_defaults(func=_cmd_web)

    web_restore = web_sub.add_parser(
        "restore", help="go back to the built-in build, keeping installed versions"
    )
    web_restore.set_defaults(func=_cmd_web)

    return parser


def main(argv: list[str] | None = None) -> int:
    raw = sys.argv[1:] if argv is None else list(argv)
    if not raw or (raw[0].startswith("-") and raw[0] not in ("-h", "--help")):
        # No command is the "give me the workbench" case: a user who unpacked
        # the bundle once runs the program and gets a page. A leading option
        # belongs to that default too, so `--port 9000` works without spelling
        # the subcommand; `--help` still shows the whole command list.
        raw = ["workbench", *raw]
    if raw[0] in FORWARDED_COMMANDS:
        return core_commands.main(raw)
    parser = build_parser()
    args = parser.parse_args(raw)
    return int(args.func(args))


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
