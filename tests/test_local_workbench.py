"""The local browser workbench: launch link, session, origin guard, static host."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import socket
import threading
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from tests.conftest import build_settings, make_terms_db
from wuwaterm.constants import API_VERSION, LOCAL_CONTROL_VERSION
from wuwaterm.data_source import DataSourceError
from wuwaterm.local_data import LocalDataError, LocalDataLayout, UpdateCancelled
from wuwaterm.models import TermRecord
from wuwaterm_api.app import create_app
from wuwaterm_api.local import LocalDeviceStore, LocalRuntime
from wuwaterm_api.workbench import (
    LocalWorkbench,
    WorkbenchSnapshot,
    workbench_origin,
)

TOKEN = "c" * 64
AUTH = f"wtd1.local.{TOKEN}"
ORIGIN = "http://127.0.0.1:8788"
RECORDS = (
    TermRecord(
        category="角色",
        source_file="RoleInfo.json",
        source_id="1304",
        text_key="RoleInfo_1304_Name",
        zh="今汐",
        en="Jinhsi",
    ),
)


@pytest.fixture()
def dictionary_db(tmp_path: Path) -> Path:
    db_path = tmp_path / "fixture-terms.db"
    make_terms_db(db_path, records=RECORDS)
    return db_path


def _workbench_app(
    tmp_path: Path,
    *,
    db_path: Path | None = None,
    snapshot: WorkbenchSnapshot | None = None,
):
    """A workbench over one active revision, with a minimal Web build."""
    web = tmp_path / "web"
    web.mkdir()
    (web / "index.html").write_text(
        "<!doctype html><title>workbench</title>", encoding="utf-8"
    )
    (web / "app.js").write_text("console.log('workbench')", encoding="utf-8")
    data = tmp_path / "data"
    if db_path is not None:
        layout = LocalDataLayout(data)
        revision = "rev-one"
        layout.revision_dir(revision).mkdir(parents=True)
        shutil.copy2(db_path, layout.terms_db_path(revision))
        layout.write_active(
            revision, terms=True, knowledge=False, pinned_commit="commit-v1"
        )
    settings = build_settings(tmp_path, db_path or tmp_path / "terms.db")
    runtime = LocalRuntime(data, settings)
    workbench = LocalWorkbench(
        web, "127.0.0.1", 8788, session_token=TOKEN, snapshot=snapshot
    )
    app = create_app(
        settings,
        device_store=LocalDeviceStore(TOKEN),
        term_service=runtime.term_service,
        translator=runtime.translator,
        knowledge_runtime=runtime.knowledge_runtime,
        local_managed=True,
        local_runtime=runtime,
        workbench=workbench,
    )
    runtime.attach(app)
    return runtime, app, workbench


def _write_web_build(root: Path, version: str) -> Path:
    """One minimal served build: entry page, WASM kernel and stamp."""
    root.mkdir(parents=True, exist_ok=True)
    (root / "index.html").write_text(
        "<!doctype html><title>workbench</title>", encoding="utf-8"
    )
    (root / "wasm").mkdir(exist_ok=True)
    (root / "wasm" / "wuwaterm_text_kernel_wasm.wasm").write_bytes(
        b"\x00asm\x01\x00\x00\x00"
    )
    stamp = {
        "format": "wuwaterm-workbench-v1",
        "version": version,
        "api_version": API_VERSION,
        "local_control_version": LOCAL_CONTROL_VERSION,
    }
    (root / "workbench.json").write_text(json.dumps(stamp), encoding="utf-8")
    return root


def test_workbench_launch_session_origin_and_browser_surface(
    tmp_path: Path, dictionary_db: Path
):
    _runtime, app, workbench = _workbench_app(tmp_path, db_path=dictionary_db)

    async def scenario() -> None:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url=ORIGIN
        ) as client:
            # Nothing is readable before the launch link, not even the page.
            assert (await client.get("/")).status_code == 401

            launch_path = workbench.launch_path
            launched = await client.get(launch_path, follow_redirects=False)
            assert launched.status_code == 302
            assert launched.headers["location"] == "/"
            assert launched.headers["cache-control"] == "no-store"
            cookie = launched.headers["set-cookie"].lower()
            assert "httponly" in cookie
            assert "samesite=strict" in cookie
            assert "path=/" in cookie
            assert "secure" not in cookie

            index = await client.get("/")
            assert index.status_code == 200
            assert "workbench" in index.text
            asset = await client.get("/app.js")
            assert asset.status_code == 200
            assert "console.log" in asset.text

            # The printed link is spent by the first use, but the browser
            # that already holds the session goes back to the page instead
            # of being shown an error.
            again = await client.get(launch_path, follow_redirects=False)
            assert again.status_code == 302
            assert again.headers["location"] == "/"
            assert again.headers["cache-control"] == "no-store"

            # The four operations a page may drive.
            status = await client.get("/v1/local/data/status")
            assert status.status_code == 200
            assert status.json()["state"] == "ready_terms_only"
            generation = status.json()["generation"]
            assert (
                await client.post(
                    "/v1/local/data/cancel", headers={"Origin": ORIGIN}
                )
            ).status_code == 200
            secret = "sk-browser-test-key"
            configured = await client.post(
                "/v1/local/llm-config",
                json={"model": "browser-model", "api_key": secret},
                headers={"Origin": ORIGIN},
            )
            assert configured.status_code == 200
            # The answer is the non-secret projection: the key is reported as
            # configured, never echoed back, and the live generation moved
            # exactly once for the swap.
            assert configured.json()["api_key_configured"] is True
            assert "api_key" not in configured.json()
            assert secret not in configured.text
            swapped = await client.get("/v1/local/data/status")
            assert swapped.status_code == 200
            assert swapped.json()["generation"] == generation + 1
            assert swapped.json()["llm"]["model"] == "browser-model"
            assert set(swapped.json()["llm"]) == {
                "base_url",
                "model",
                "api_key_configured",
                "provider_preset",
                "timeout_seconds",
                "configured",
            }
            assert swapped.json()["llm"]["api_key_configured"] is True
            assert secret not in swapped.text

            # Every other local operation stays out of reach: not mounted,
            # so the routing 404 rather than a route that refuses inside.
            assert (
                await client.post(
                    "/v1/local/shutdown", headers={"Origin": ORIGIN}
                )
            ).status_code == 404
            assert (
                await client.post(
                    "/v1/local/data/import",
                    json={"path": str(dictionary_db)},
                    headers={"Origin": ORIGIN},
                )
            ).status_code == 404

            # The page chooses neither the download source nor cleanup.
            assert (
                await client.post(
                    "/v1/local/data/update",
                    json={"base_url_prefix": "https://example.invalid"},
                    headers={"Origin": ORIGIN},
                )
            ).status_code == 400
            assert (
                await client.post(
                    "/v1/local/data/update",
                    json={"protected_revisions": []},
                    headers={"Origin": ORIGIN},
                )
            ).status_code == 400

            # Origin is required on a write and enforced on every API read.
            assert (
                await client.post("/v1/local/data/cancel")
            ).status_code == 403
            cross_origin = await client.post(
                "/v1/local/data/cancel",
                headers={"Origin": "https://evil.invalid"},
            )
            assert cross_origin.status_code == 403
            # A refusal is as uncacheable as the page it guards.
            assert cross_origin.headers["cache-control"] == "no-store"
            assert (
                await client.get(
                    "/v1/terms",
                    params={"q": "Jinhsi"},
                    headers={"Origin": "https://evil.invalid"},
                )
            ).status_code == 403

            # Ordinary business goes through the same session.
            terms = await client.get("/v1/terms", params={"q": "Jinhsi"})
            assert terms.status_code == 200

            # An unmatched API path still answers the API envelope, not the
            # static tree's plain 404, and a known path with the wrong method
            # still answers 405 - the static mount does not swallow either.
            unknown = await client.get("/v1/does-not-exist")
            assert unknown.status_code == 404
            assert unknown.json()["error"]["code"] == "invalid_request"
            assert (
                await client.post(
                    "/v1/does-not-exist", headers={"Origin": ORIGIN}
                )
            ).status_code == 404
            assert (await client.get("/v1/translations")).status_code == 405

            # A rebinding name is refused even with the session.
            rebinding = await client.get(
                "/", headers={"Host": "evil.invalid:8788"}
            )
            assert rebinding.status_code == 403

        # A browser without the session gets the reason and the next step,
        # not a link that can never work again.
        async with httpx.AsyncClient(
            transport=transport, base_url=ORIGIN
        ) as fresh:
            spent = await fresh.get(launch_path, follow_redirects=False)
            assert spent.status_code == 404
            assert spent.headers["cache-control"] == "no-store"
            assert "Restart the workbench" in spent.text
            root = await fresh.get("/")
            assert root.status_code == 401
            assert "already been used" in root.text

        # A bearer request keeps the managed contract for what is mounted;
        # the workbench's own surface stays exactly the browser's four.
        async with httpx.AsyncClient(
            transport=transport,
            base_url=ORIGIN,
            headers={"Authorization": f"Bearer {AUTH}"},
        ) as managed:
            assert (await managed.post("/v1/local/shutdown")).status_code == 404
            assert (await managed.get("/v1/local/data/status")).status_code == 200

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("failure", "expected_error", "expected_reason"),
    [
        pytest.param(
            DataSourceError(
                "HTTP 404 fetching https://mirror.invalid/example/path",
                reason="http_status",
                http_status=404,
                resource="BinData/role/roleinfo.json",
            ),
            "DataSourceError: download failed with HTTP 404 "
            "(BinData/role/roleinfo.json)",
            "http_status",
            id="classified",
        ),
        pytest.param(
            DataSourceError("boom at /example/private/path"),
            "DataSourceError: local data operation failed",
            None,
            id="unclassified-data-source",
        ),
        # The English words a classified timeout would render: the reason
        # must never be parsed back out of a LocalDataError's text.
        pytest.param(
            LocalDataError("download timed out"),
            "download timed out",
            None,
            id="local-data-error",
        ),
        pytest.param(
            RuntimeError("boom at /example/private/path"),
            "RuntimeError: local data operation failed",
            None,
            id="unknown",
        ),
    ],
)
def test_browser_status_exposes_snapshot_and_safe_error_reason(
    tmp_path: Path,
    dictionary_db: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure: BaseException,
    expected_error: str,
    expected_reason: str | None,
):
    platform = "windows" if os.name == "nt" else "posix"
    # An explicit directory with no stamp: the version is unknown, but the
    # snapshot itself still holds - and it carries no path.
    snapshot = WorkbenchSnapshot(version=None, source="--web-dir", platform=platform)
    runtime, app, workbench = _workbench_app(
        tmp_path, db_path=dictionary_db, snapshot=snapshot
    )

    def fail_update(layout, **kwargs):
        raise failure

    monkeypatch.setattr("wuwaterm_api.local.update_revision", fail_update)

    async def scenario() -> None:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url=ORIGIN
        ) as client:
            launched = await client.get(workbench.launch_path, follow_redirects=False)
            assert launched.status_code == 302

            initial = (await client.get("/v1/local/data/status")).json()
            assert initial["error"] is None
            assert initial["error_reason"] is None
            assert initial["workbench"] == {
                "version": None,
                "source": "--web-dir",
                "platform": platform,
            }

            accepted = await client.post(
                "/v1/local/data/update", json={}, headers={"Origin": ORIGIN}
            )
            assert accepted.status_code == 202
            assert runtime._update_thread is not None
            runtime._update_thread.join(10.0)
            assert not runtime.is_updating()

            payload = (await client.get("/v1/local/data/status")).json()
            # The error text keeps its managed behaviour exactly; only the
            # browser projection adds the reason, and only the validated
            # classification counts as one.
            assert payload["state"] == "error"
            assert payload["error"] == expected_error
            assert payload["error_reason"] == expected_reason
            assert payload["workbench"] == {
                "version": None,
                "source": "--web-dir",
                "platform": platform,
            }

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("kind", "expected_version", "expected_source", "expected_hint"),
    [
        pytest.param("built-in", "0.18.0", "built-in", True, id="built-in"),
        pytest.param("installed", "0.19.0", "installed", False, id="installed"),
        pytest.param(
            "explicit-invalid-stamp",
            None,
            "--web-dir",
            False,
            id="explicit-invalid-stamp",
        ),
    ],
)
def test_workbench_start_snapshot_and_hint_follow_the_resolved_source(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    kind: str,
    expected_version: str | None,
    expected_source: str,
    expected_hint: bool,
):
    from wuwaterm import core_cli

    platform = "windows" if os.name == "nt" else "posix"
    builtin = _write_web_build(tmp_path / "builtin", "0.18.0")
    state = tmp_path / "state"
    state.mkdir()
    argv = [
        "workbench",
        "--data-dir",
        str(tmp_path / "data"),
        "--port",
        "0",
    ]
    if kind == "installed":
        _write_web_build(state / "web-versions" / "0.19.0", "0.19.0")
        (state / "web-selection.json").write_text(
            json.dumps({"format": 1, "version": "0.19.0"}), encoding="utf-8"
        )
    elif kind == "explicit-invalid-stamp":
        # A whitespace-only stamp version is no version: the start still
        # serves the explicit directory, with the version unknown.
        explicit = _write_web_build(tmp_path / "explicit", "   ")
        argv += ["--web-dir", str(explicit)]

    captured: dict[str, object] = {}

    async def fake_run(
        app,
        runtime,
        *,
        host,
        port,
        log_level,
        sockets=None,
        on_started=None,
        wait_for_exit=None,
    ) -> int:
        if on_started is not None:
            await on_started(object())
        return 0

    def fake_create_app(settings, **kwargs):
        captured.update(kwargs)
        return SimpleNamespace(state=SimpleNamespace())

    monkeypatch.setattr(core_cli, "_run_local_server", fake_run)
    monkeypatch.setattr(core_cli, "_default_web_dir", lambda: builtin)
    monkeypatch.setattr("wuwaterm.web_component.user_data_root", lambda: state)
    monkeypatch.setattr("wuwaterm_api.app.create_app", fake_create_app)
    monkeypatch.delenv("WUWATERM_API_PORT", raising=False)
    monkeypatch.delenv("WUWATERM_API_BIND", raising=False)

    assert core_cli.main(argv) == 0
    out = capsys.readouterr().out
    workbench = captured["workbench"]
    assert workbench.snapshot.public() == {
        "version": expected_version,
        "source": expected_source,
        "platform": platform,
    }
    assert (
        f"Web:       {expected_version or 'unknown'} ({expected_source})" in out
    )
    assert ("wuwaterm-core web update" in out) is expected_hint
    assert str(tmp_path) not in out


def test_error_reason_clears_on_retry_cancel_and_success(
    tmp_path: Path, dictionary_db: Path, monkeypatch: pytest.MonkeyPatch
):
    runtime, _app, _workbench = _workbench_app(tmp_path, db_path=dictionary_db)
    classified = DataSourceError(
        "HTTP 404 fetching https://mirror.invalid/example/path",
        reason="http_status",
        http_status=404,
        resource="BinData/role/roleinfo.json",
    )
    expected_error = (
        "DataSourceError: download failed with HTTP 404 "
        "(BinData/role/roleinfo.json)"
    )

    def join_update() -> None:
        assert runtime._update_thread is not None
        runtime._update_thread.join(10.0)
        assert not runtime.is_updating()

    def fail(layout, **kwargs):
        raise classified

    monkeypatch.setattr("wuwaterm_api.local.update_revision", fail)
    assert runtime.request_update() is True
    join_update()
    failed = runtime.status(include_error_reason=True)
    assert failed["error"] == expected_error
    assert failed["error_reason"] == "http_status"

    # Retry: a fresh attempt clears the old classification while it runs,
    # then the same failure classifies again.
    entered = threading.Event()
    release = threading.Event()

    def blocked_fail(layout, **kwargs):
        entered.set()
        release.wait(10.0)
        raise classified

    monkeypatch.setattr("wuwaterm_api.local.update_revision", blocked_fail)
    try:
        assert runtime.request_update() is True
        assert entered.wait(10.0)
        retrying = runtime.status(include_error_reason=True)
        assert retrying["state"] == "downloading"
        assert retrying["error"] is None
        assert retrying["error_reason"] is None
    finally:
        release.set()
    join_update()
    assert runtime.status(include_error_reason=True)["error_reason"] == "http_status"

    # Cancel: the classification goes with the error it described.
    cancel_entered = threading.Event()

    def cancellable(layout, cancel_event=None, **kwargs):
        cancel_entered.set()
        assert cancel_event is not None
        cancel_event.wait(10.0)
        raise UpdateCancelled("update cancelled")

    monkeypatch.setattr("wuwaterm_api.local.update_revision", cancellable)
    assert runtime.request_update() is True
    assert cancel_entered.wait(10.0)
    assert runtime.cancel_update() is True
    join_update()
    cancelled = runtime.status(include_error_reason=True)
    assert cancelled["state"] == "cancelled"
    assert cancelled["error"] is None
    assert cancelled["error_reason"] is None

    # Success: activation clears both, and the revision stays ready.
    def succeed(layout, activate=None, **kwargs):
        pointer = layout.read_active()
        assert pointer is not None
        activate(pointer)

    monkeypatch.setattr("wuwaterm_api.local.update_revision", succeed)
    assert runtime.request_update() is True
    join_update()
    succeeded = runtime.status(include_error_reason=True)
    assert succeeded["state"] == "ready_terms_only"
    assert succeeded["error"] is None
    assert succeeded["error_reason"] is None


def test_workbench_cli_dispatches_bare_invocation_and_handles_port_conflict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from wuwaterm import core_cli
    from wuwaterm_api.workbench import WorkbenchError, validate_web_dir

    seen: dict[str, object] = {}

    def fake_workbench(args) -> int:
        seen.update(vars(args))
        return 0

    monkeypatch.setattr(core_cli, "_cmd_workbench", fake_workbench)
    assert core_cli.main([]) == 0
    assert seen["command"] == "workbench"
    assert seen["data_dir"] == core_cli._default_data_dir()
    assert seen["web_dir"] is None
    assert seen["open_browser"] is False

    # The default data directory is the user's, so moving the working
    # directory never moves the dictionary.
    default_data_dir = core_cli._default_data_dir()
    assert Path(default_data_dir).is_absolute()
    monkeypatch.chdir(tmp_path)
    assert core_cli._default_data_dir() == default_data_dir

    # A leading option belongs to the default command too.
    assert core_cli.main(["--port", "0"]) == 0
    assert seen["port"] == 0

    # A directory without index.html is not a Web build.
    with pytest.raises(WorkbenchError):
        validate_web_dir(tmp_path / "not-a-web-build")

    # HTTP's default port is omitted by browsers in Host and Origin.
    assert workbench_origin("127.0.0.1", 80) == "http://127.0.0.1"
    assert workbench_origin("::1", 8788) == "http://[::1]:8788"

    holder = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    holder.bind(("127.0.0.1", 0))
    holder.listen()
    port = int(holder.getsockname()[1])
    try:
        bound, chosen, notice = core_cli._bind_workbench_socket(
            "127.0.0.1", port, explicit=False
        )
        try:
            assert chosen != port
            assert notice is not None and str(chosen) in notice
        finally:
            bound.close()
        with pytest.raises(WorkbenchError):
            core_cli._bind_workbench_socket("127.0.0.1", port, explicit=True)
    finally:
        holder.close()


def test_launch_path_is_redacted_before_it_reaches_the_record():
    from starlette.requests import Request

    from wuwaterm_api.request_record import route_label

    code = "a" * 43
    request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": f"/_workbench/launch/{code}",
            "headers": [],
        }
    )
    assert route_label(request) == "/_workbench/launch/<redacted>"
