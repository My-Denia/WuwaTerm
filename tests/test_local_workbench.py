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
from wuwaterm_api.workbench import LocalWorkbench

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

            # The printed link is spent by the first use.
            again = await client.get(
                launch_path, follow_redirects=False
            )
            assert again.status_code == 404

            # The four operations a page may drive.
            status = await client.get("/v1/local/data/status")
            assert status.status_code == 200
            assert status.json()["state"] == "ready_terms_only"
            assert (
                await client.post(
                    "/v1/local/data/cancel", headers={"Origin": ORIGIN}
                )
            ).status_code == 200
            configured = await client.post(
                "/v1/local/llm-config",
                json={"model": "browser-model"},
                headers={"Origin": ORIGIN},
            )
            assert configured.status_code == 200

            # Every other local operation stays out of reach.
            assert (
                await client.post(
                    "/v1/local/shutdown", headers={"Origin": ORIGIN}
                )
            ).status_code == 403
            assert (
                await client.post(
                    "/v1/local/data/import",
                    json={"path": str(dictionary_db)},
                    headers={"Origin": ORIGIN},
                )
            ).status_code == 403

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
            assert (
                await client.post(
                    "/v1/local/data/cancel",
                    headers={"Origin": "https://evil.invalid"},
                )
            ).status_code == 403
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
            # static tree's plain 404.
            unknown = await client.get("/v1/does-not-exist")
            assert unknown.status_code == 404
            assert unknown.json()["error"]["code"] == "invalid_request"

            # A rebinding name is refused even with the session.
            rebinding = await client.get(
                "/", headers={"Host": "evil.invalid:8788"}
            )
            assert rebinding.status_code == 403

        # A bearer request keeps the managed contract: the browser door does
        # not narrow what a managed client can do.
        async with httpx.AsyncClient(
            transport=transport,
            base_url=ORIGIN,
            headers={"Authorization": f"Bearer {AUTH}"},
        ) as managed:
            assert (await managed.post("/v1/local/shutdown")).status_code == 202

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
    assert seen["data_dir"] == core_cli.DEFAULT_WORKBENCH_DATA_DIR
    assert seen["web_dir"] is None
    assert seen["open_browser"] is False

    # A leading option belongs to the default command too.
    assert core_cli.main(["--port", "0"]) == 0
    assert seen["port"] == 0

    # A directory without index.html is not a Web build.
    with pytest.raises(WorkbenchError):
        validate_web_dir(tmp_path / "not-a-web-build")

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
