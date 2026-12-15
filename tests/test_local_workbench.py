"""The local browser workbench: launch link, session, origin guard, static host."""

from __future__ import annotations

import asyncio
import shutil
import socket
from pathlib import Path

import httpx
import pytest

from tests.conftest import build_settings, make_terms_db
from wuwaterm.local_data import LocalDataLayout
from wuwaterm.models import TermRecord
from wuwaterm_api.app import create_app
from wuwaterm_api.local import LocalDeviceStore, LocalRuntime
from wuwaterm_api.workbench import LocalWorkbench, workbench_origin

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


def _workbench_app(tmp_path: Path, *, db_path: Path | None = None):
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
    workbench = LocalWorkbench(web, "127.0.0.1", 8788, session_token=TOKEN)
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

    # Ctrl+Break on Windows must join the Ctrl+C cleanup path instead of the
    # console default, which would skip the CLI's finally blocks.
    with pytest.raises(KeyboardInterrupt):
        core_cli._workbench_sigbreak(21, None)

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
