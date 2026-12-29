"""Managed local runtime, /v1/local control surface and data revision rules."""

from __future__ import annotations

import hashlib
import io
import json
import os
import queue
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from dataclasses import replace
from functools import partial
from pathlib import Path

import asyncio
import httpx
import pytest

from tests.conftest import (
    build_settings,
    get,
    make_knowledge_db,
    make_terms_db,
    post,
    provenance,
)
from wuwaterm.constants import get_source_profile
from wuwaterm.data_source import DataSourceError
from wuwaterm.db import create_database
from wuwaterm.knowledge_builder import EntitySpec
from wuwaterm.knowledge_db import compute_terms_db_revision
from wuwaterm.local_data import (
    ActiveRevision,
    LocalDataBusyError,
    LocalDataLayout,
    UpdateCancelled,
    dictionary_revision,
    import_terms_database,
    terms_database_is_current_build,
    unique_revision,
    update_revision,
)
from wuwaterm.models import TermRecord
from wuwaterm.sentence import SentenceTranslator
from wuwaterm_api.app import create_app
from wuwaterm_api.local import (
    LocalDeviceStore,
    LocalRuntime,
    LocalRuntimeError,
    empty_llm_config,
    read_session_bootstrap,
)

TOKEN = "a" * 64
AUTH = f"wtd1.local.{TOKEN}"
RECORDS = (
    TermRecord(
        category="角色",
        source_file="RoleInfo.json",
        source_id="1304",
        text_key="RoleInfo_1304_Name",
        zh="今汐",
        en="Jinhsi",
    ),
    TermRecord(
        category="武器",
        source_file="WeaponConf.json",
        source_id="2101",
        text_key="WeaponConf_2101_WeaponName",
        zh="纹秋",
        en="Autumntrace",
    ),
)
KNOWLEDGE_ENTITIES = (
    EntitySpec(
        entity_id="term:jinhsi",
        entity_type="term",
        source_file="RoleInfo.json",
        source_id="1304",
        zh="今汐",
        en="Jinhsi",
    ),
)


def _localized_records(*, zh_hant: bool) -> tuple[TermRecord, ...]:
    """The same two terms with old (ja/ko only) or current localizations."""
    records = []
    for record in RECORDS:
        surfaces = (
            ("ja", f"{record.zh}・日"),
            ("ko", f"{record.en}・韓"),
        )
        if zh_hant:
            surfaces += (("zh-Hant", f"{record.zh}・繁"),)
        records.append(replace(record, localizations=surfaces))
    return tuple(records)


def _write_dictionary_db(
    path: Path,
    records: tuple[TermRecord, ...],
    *,
    profile=None,
    commit: str | None = None,
    game_version: str = "2.4",
) -> Path:
    source_profile = profile or get_source_profile()
    create_database(
        path,
        records=records,
        source_profile=source_profile,
        source_provenance=provenance(
            commit=commit or source_profile.pinned_commit,
            game_version=game_version,
        ),
    )
    return path


def _legacy_localization_schema(db_path: Path) -> None:
    """Give a schema-3 database the pre-zh-Hant table CHECK and no builder flag."""
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("PRAGMA foreign_keys = OFF")
        conn.execute(
            "CREATE TABLE term_localizations_legacy ("
            "term_id INTEGER NOT NULL REFERENCES terms(id) ON DELETE CASCADE, "
            "lang TEXT NOT NULL CHECK (lang IN ('ja', 'ko')), "
            "surface TEXT NOT NULL, normalized TEXT NOT NULL, "
            "PRIMARY KEY (term_id, lang)) WITHOUT ROWID"
        )
        conn.execute(
            "INSERT INTO term_localizations_legacy"
            "(term_id, lang, surface, normalized) "
            "SELECT term_id, lang, surface, normalized FROM term_localizations"
        )
        conn.execute("DROP TABLE term_localizations")
        conn.execute(
            "ALTER TABLE term_localizations_legacy RENAME TO term_localizations"
        )
        conn.execute(
            "CREATE INDEX idx_localizations_lookup "
            "ON term_localizations(lang, normalized)"
        )
        conn.execute("DELETE FROM metadata WHERE key = 'terms_builder_version'")
        conn.commit()
    finally:
        conn.close()


def _strip_terms_builder_flag(db_path: Path) -> None:
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("DELETE FROM metadata WHERE key = 'terms_builder_version'")
        conn.commit()
    finally:
        conn.close()


def _zh_hant_rows(db_path: Path) -> int:
    conn = sqlite3.connect(db_path)
    try:
        return int(
            conn.execute(
                "SELECT COUNT(*) FROM term_localizations WHERE lang = 'zh-Hant'"
            ).fetchone()[0]
        )
    finally:
        conn.close()


def _managed_app(
    tmp_path: Path,
    *,
    data_dir: Path | None = None,
    db_path: Path | None = None,
    **settings_overrides,
):
    """A managed app over a data directory holding one active revision."""
    data = data_dir if data_dir is not None else tmp_path / "data"
    layout = LocalDataLayout(data)
    if layout.read_active() is None and db_path is not None:
        revision = "rev-one"
        layout.revision_dir(revision).mkdir(parents=True)
        shutil.copy2(db_path, layout.terms_db_path(revision))
        layout.write_active(
            revision,
            terms=True,
            knowledge=False,
            source_game_version="2.4",
            pinned_commit="commit-v1",
        )
    settings = build_settings(
        tmp_path, db_path or tmp_path / "terms.db", **settings_overrides
    )
    runtime = LocalRuntime(data, settings)
    store = LocalDeviceStore(TOKEN)
    app = create_app(
        settings,
        device_store=store,
        local_managed=True,
        local_runtime=runtime,
    )
    return runtime, app


@pytest.fixture()
def dictionary_db(tmp_path: Path) -> Path:
    db_path = tmp_path / "fixture-terms.db"
    make_terms_db(db_path, records=RECORDS)
    return db_path


def test_local_surface_is_absent_outside_managed_mode(tmp_path: Path, dictionary_db: Path):
    settings = build_settings(tmp_path, dictionary_db)
    app = create_app(settings, device_store=LocalDeviceStore(TOKEN))
    for method, path in (
        ("GET", "/v1/local/data/status"),
        ("POST", "/v1/local/shutdown"),
        ("POST", "/v1/local/data/import"),
    ):
        response = get(app, path, token=AUTH) if method == "GET" else post(
            app, path, {}, token=AUTH
        )
        assert response.status_code == 404, (method, path, response.text)


def test_managed_token_guards_public_and_local_routes(tmp_path: Path, dictionary_db: Path):
    _runtime, app = _managed_app(tmp_path, db_path=dictionary_db)

    assert get(app, "/v1/meta", token=AUTH).status_code == 200
    assert get(app, "/v1/capabilities", token=AUTH).status_code == 200
    collisions = post(
        app,
        "/v1/terms/official-collisions",
        {"direction": "en_to_zh", "sources": ["Jinhsi"]},
        token=AUTH,
    )
    assert collisions.status_code == 200
    assert collisions.json()["matches"] == [
        {"source": "Jinhsi", "zh": "今汐", "en": "Jinhsi", "direction": "en"}
    ]
    status = get(app, "/v1/local/data/status", token=AUTH)
    assert status.status_code == 200
    assert status.headers["cache-control"] == "no-store"

    invalid = f"wtd1.local.{'b' * 64}"
    assert get(app, "/v1/meta", token=invalid).status_code == 401
    assert get(app, "/v1/local/data/status", token=invalid).status_code == 401
    assert get(app, "/v1/local/data/status").status_code == 401


def test_first_run_starts_unready_then_import_activates(tmp_path: Path, dictionary_db: Path):
    data = tmp_path / "data"
    _runtime, app = _managed_app(tmp_path, data_dir=data)

    assert get(app, "/healthz").status_code == 200
    readiness = get(app, "/readyz")
    assert readiness.status_code == 503
    assert readiness.json()["error"]["code"] == "internal"
    assert "components" not in readiness.json()

    status = get(app, "/v1/local/data/status", token=AUTH).json()
    assert status["state"] == "unready"
    assert status["terms_ready"] is False
    assert status["knowledge_ready"] is False
    assert status["revision"] is None
    # No read path may create a dictionary or a device store.
    assert not (data / ".unready" / "terms.db").exists()
    assert not (tmp_path / "api-state" / "devices.db").exists()

    # An authenticated dictionary read answers the canonical 503 while the
    # generation is unready - not the 500 a query against the deliberately
    # absent .unready path would raise. Authentication still comes first.
    for path in ("/v1/terms?q=Jinhsi", "/v1/dictionary"):
        refused = get(app, path, token=AUTH)
        assert refused.status_code == 503, (path, refused.text)
        assert refused.json()["error"]["code"] == "internal"
        assert get(app, path).status_code == 401

    # A model may already be configured on a first run, but nothing that reads
    # the dictionary can work yet, so the probe advertises only what answers
    # from memory.
    configured = post(
        app,
        "/v1/local/llm-config",
        {
            "base_url": "https://example.invalid/v1",
            "model": "test-model",
            "api_key": "secret-key-material",
        },
        token=AUTH,
    )
    assert configured.status_code == 200, configured.text
    assert get(app, "/v1/capabilities", token=AUTH).json()["capabilities"] == [
        "structure-check-v1"
    ]

    # Structure checks are pure in-memory: on the same unready generation they
    # keep the translate scope and the per-device window and answer 200.
    structure = post(
        app,
        "/v1/structure-checks",
        {
            "check_version": "structure-check-v1",
            "segments": [
                {"segment_id": "s1", "source": "Hello 1", "target": "你好"}
            ],
        },
        token=AUTH,
    )
    assert structure.status_code == 200, structure.text
    assert structure.json()["segments"][0]["segment_id"] == "s1"

    imported = post(
        app, "/v1/local/data/import", {"path": str(dictionary_db)}, token=AUTH
    )
    assert imported.status_code == 200, imported.text
    assert imported.json()["terms_ready"] is True

    # The import publishes a new generation, so the very next read is served
    # and the probe offers the full capability set of that generation again.
    assert get(app, "/v1/terms?q=Jinhsi", token=AUTH).status_code == 200
    assert get(app, "/v1/dictionary", token=AUTH).status_code == 200
    capabilities = get(app, "/v1/capabilities", token=AUTH).json()["capabilities"]
    assert {
        "structure-check-v1",
        "dictionary-identity-v1",
        "protected-translation-v1",
    } <= set(capabilities)

    readiness = get(app, "/readyz")
    assert readiness.status_code == 200
    assert readiness.json()["components"]["dictionary"] == "ok"
    status = get(app, "/v1/local/data/status", token=AUTH).json()
    assert status["state"] == "ready_terms_only"
    assert status["terms_ready"] is True
    assert status["revision"] == imported.json()["revision"]


def test_llm_config_hot_update_is_visible_and_never_echoes_the_key(
    tmp_path: Path, dictionary_db: Path
):
    _runtime, app = _managed_app(tmp_path, db_path=dictionary_db)

    assert get(app, "/v1/meta", token=AUTH).json()["llm_configured"] is False

    updated = post(
        app,
        "/v1/local/llm-config",
        {
            "base_url": "https://example.invalid/v1",
            "model": "test-model",
            "api_key": "secret-key-material",
        },
        token=AUTH,
    )
    assert updated.status_code == 200, updated.text
    assert "secret-key-material" not in updated.text
    assert updated.json()["api_key_configured"] is True

    assert get(app, "/v1/meta", token=AUTH).json()["llm_configured"] is True
    capabilities = get(app, "/v1/capabilities", token=AUTH).json()["capabilities"]
    assert "protected-translation-v1" in capabilities

    # Omitted key keeps the old one; an explicit empty key clears it.
    kept = post(
        app, "/v1/local/llm-config", {"model": "second-model"}, token=AUTH
    )
    assert kept.json()["api_key_configured"] is True
    assert get(app, "/v1/meta", token=AUTH).json()["llm_configured"] is True
    cleared = post(app, "/v1/local/llm-config", {"api_key": ""}, token=AUTH)
    assert cleared.json()["api_key_configured"] is False
    assert get(app, "/v1/meta", token=AUTH).json()["llm_configured"] is False


def test_data_update_runs_in_background_and_cancels(
    tmp_path: Path, dictionary_db: Path, monkeypatch: pytest.MonkeyPatch
):
    runtime, app = _managed_app(tmp_path, db_path=dictionary_db)
    started = threading.Event()

    def fake_update(layout, **kwargs):
        started.set()
        while not kwargs["cancel_event"].is_set():
            time.sleep(0.01)
        raise UpdateCancelled("cancelled")

    monkeypatch.setattr("wuwaterm_api.local.update_revision", fake_update)
    accepted = post(app, "/v1/local/data/update", {}, token=AUTH)
    assert accepted.status_code == 202
    assert started.wait(5.0)
    assert get(app, "/v1/local/data/status", token=AUTH).json()["updating"] is True

    cancelled = post(app, "/v1/local/data/cancel", {}, token=AUTH)
    assert cancelled.status_code == 200
    assert cancelled.json()["cancelled"] is True
    assert runtime._update_thread is not None
    runtime._update_thread.join(5.0)
    assert not runtime.is_updating()
    status = get(app, "/v1/local/data/status", token=AUTH).json()
    assert status["state"] == "cancelled"
    assert status["error"] is None


@pytest.mark.parametrize(
    ("failure", "expected_error"),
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
            id="classified",
        ),
        pytest.param(
            DataSourceError("boom at /example/private/BinData/role/roleinfo.json"),
            "DataSourceError: local data operation failed",
            id="unclassified",
        ),
    ],
)
def test_update_failure_reports_safe_error_and_keeps_live_revision(
    tmp_path: Path,
    dictionary_db: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    failure: DataSourceError,
    expected_error: str,
):
    runtime, app = _managed_app(tmp_path, db_path=dictionary_db)
    active = runtime.layout.read_active()
    revision = runtime.generation.revision
    assert active is not None

    def fail_update(layout, **kwargs):
        raise failure

    monkeypatch.setattr("wuwaterm_api.local.update_revision", fail_update)
    assert post(app, "/v1/local/data/update", {}, token=AUTH).status_code == 202
    assert runtime._update_thread is not None
    runtime._update_thread.join(10.0)
    assert not runtime.is_updating()

    status = get(app, "/v1/local/data/status", token=AUTH).json()
    assert status["state"] == "error"
    assert status["error"] == expected_error
    if failure.reason is None:
        assert (
            "local data update failed error=DataSourceError: boom at BinData/role/roleinfo.json"
            in caplog.messages
        )
    # The browser-only projections stay off the managed surface entirely.
    assert "error_reason" not in status
    assert "workbench" not in status
    # A failed attempt never publishes: the old dictionary stays live and the
    # pointer still names the same revision.
    assert status["revision"] == revision
    assert status["terms_ready"] is True
    assert runtime.layout.read_active() == active


def _asgi_request(
    app, path: str, payload: dict[str, object], *, client: str = "reads"
) -> tuple[asyncio.Task[None], list[str]]:
    """Start one POST as a server would, so the test owns the client's end.

    ``client`` either reads everything or has ``left``: the server reports the
    disconnect and drops what is sent.
    """
    body = json.dumps(payload).encode()
    incoming = [{"type": "http.request", "body": body, "more_body": False}]
    received: list[str] = []

    async def receive():
        if incoming:
            return incoming.pop()
        if client != "left":
            await asyncio.Event().wait()
        return {"type": "http.disconnect"}

    async def send(message):
        if message.get("body"):
            received.append(message["body"].decode())

    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.4"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "root_path": "",
        "query_string": b"",
        "headers": [
            (b"authorization", f"Bearer {AUTH}".encode()),
            (b"content-type", b"application/json"),
            (b"content-length", str(len(body)).encode()),
        ],
        "client": ("127.0.0.1", 1),
        "server": ("api.test", 80),
    }
    return asyncio.create_task(app(scope, receive, send)), received


@pytest.mark.parametrize(
    "ending",
    ["stream-completes", "model-fails", "plain-client-left", "stream-cancelled"],
)
def test_swaps_do_not_wait_for_a_translation_that_keeps_its_own_generation(
    tmp_path: Path,
    dictionary_db: Path,
    monkeypatch: pytest.MonkeyPatch,
    ending: str,
):
    """One held translation, a model swap and two dictionary swaps behind it.

    Swaps and lookups finish while the translation is still held; it finishes
    with the model and dictionary it started with, and those close once, after
    its last model call.
    """
    calls: list[tuple[str, bool]] = []
    closed: queue.Queue[str] = queue.Queue()

    async def scenario() -> None:
        held = asyncio.Event()
        answer = asyncio.Event()

        async def model(request: httpx.Request) -> httpx.Response:
            payload = json.loads(request.content)
            calls.append((payload["model"], "Jinhsi" in json.dumps(payload["messages"])))
            held.set()
            try:
                await answer.wait()
            finally:
                closed.put("model call")
            if ending == "model-fails":
                return httpx.Response(400)
            if len(calls) == 1:
                # Retried, so the translation still has a model call to make
                # after the swaps.
                return httpx.Response(503, headers={"Retry-After": "0"})
            message = {"content": "Jinhsi greets everyone in the city."}
            return httpx.Response(
                200, json={"choices": [{"message": message, "finish_reason": "stop"}]}
            )

        monkeypatch.setattr(
            "wuwaterm.application.SentenceTranslator",
            partial(SentenceTranslator, llm_transport=httpx.MockTransport(model)),
        )
        runtime, app = _managed_app(
            tmp_path, db_path=dictionary_db, max_body_bytes=65536
        )
        runtime.bind_loop(asyncio.get_running_loop())
        runtime.update_llm_config(
            {"base_url": "https://llm.invalid/v1", "model": "old", "api_key": "key"}
        )
        old = runtime.generation

        def watch(name: str, resource: object, method: str) -> None:
            real = getattr(resource, method)

            def recorded():
                closed.put(name)
                return real()

            monkeypatch.setattr(resource, method, recorded)

        watch("terms", old.term_service, "close")
        watch("knowledge", old.knowledge_runtime, "close")
        watch("translator", old.translator, "aclose")

        source = "今汐在城里向每一个人问好，然后慢慢走回家。"
        plain = ending == "plain-client-left"
        translation, received = _asgi_request(
            app,
            "/v1/translations" if plain else "/v1/documents/translations",
            {"text" if plain else "source": source, "to": "en"},
            client="left" if plain else "reads",
        )
        await asyncio.wait_for(held.wait(), 20.0)

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://api.test",
            headers={"Authorization": f"Bearer {AUTH}"},
            timeout=None,
        ) as client:
            # Without a key, only the held translation still has a model.
            saved = await client.post(
                "/v1/local/llm-config",
                json={"model": "new", "api_key": "", "timeout_seconds": 12.5},
            )
            assert saved.status_code == 200, saved.text
            assert runtime.generation.translator.llm_timeout_seconds == 12.5
            for number, english in enumerate(("Changli", "Camellya")):
                source = tmp_path / f"new-{number}.db"
                make_terms_db(source, records=(replace(RECORDS[0], en=english),))
                # An empty list turns cleanup on: the held revision is neither
                # the active one nor, after two swaps, the previous one.
                imported = await client.post(
                    "/v1/local/data/import",
                    json={"path": str(source), "protected_revisions": []},
                )
                assert imported.status_code == 200, imported.text
                terms = await client.get("/v1/terms", params={"q": "今汐"})
                assert [match["en"] for match in terms.json()["matches"]] == [english]

        assert not translation.done()
        assert closed.empty()

        if ending == "stream-cancelled":
            translation.cancel()
            with pytest.raises(asyncio.CancelledError):
                await translation
        else:
            answer.set()
            await asyncio.wait_for(translation, 20.0)
        order = [
            await asyncio.to_thread(closed.get, timeout=10.0)
            for _ in range(len(calls) + 3)
        ]
        assert order[: len(calls)] == ["model call"] * len(calls)
        assert sorted(order[len(calls) :]) == ["knowledge", "terms", "translator"]

        if ending in ("stream-completes", "plain-client-left"):
            assert len(calls) == 2
        if ending == "stream-completes":
            assert received[-1].startswith("event: complete")
        if ending == "model-fails":
            assert received[-1].startswith("event: error")
        assert set(calls) == {("old", True)}

        watch("terms", runtime.generation.term_service, "close")
        await asyncio.to_thread(runtime.close)

    asyncio.run(scenario())
    # The old generation closed exactly once, the current one with the runtime.
    assert closed.get_nowait() == "terms"
    assert closed.empty()


def test_a_swap_in_the_middle_of_a_request_does_not_change_its_answer(
    tmp_path: Path, dictionary_db: Path, monkeypatch: pytest.MonkeyPatch
):
    runtime, app = _managed_app(tmp_path, db_path=dictionary_db)
    from wuwaterm_api.routes import dictionary

    read_metadata = dictionary.service_metadata

    def read_then_swap(service):
        metadata = read_metadata(service)
        runtime.update_llm_config(
            {"base_url": "https://llm.invalid/v1", "model": "new", "api_key": "key"}
        )
        return metadata

    def meta() -> tuple[bool, bool]:
        response = get(
            app,
            "/v1/meta",
            token=AUTH,
            headers={"X-WuwaTerm-Meta-Features": "capabilities-v1"},
        )
        assert response.status_code == 200, response.text
        body = response.json()
        return body["llm_configured"], "protected-translation-v1" in body["capabilities"]

    monkeypatch.setattr(dictionary, "service_metadata", read_then_swap)
    assert meta() == (False, False)
    assert meta() == (True, True)


def _write_revision(layout: LocalDataLayout, name: str, db_path: Path | None = None) -> Path:
    directory = layout.revision_dir(name)
    directory.mkdir(parents=True)
    target = directory / "terms.db"
    if db_path is not None:
        shutil.copy2(db_path, target)
    return directory


def test_cleanup_protects_active_readable_previous_and_named_revisions(
    tmp_path: Path,
    dictionary_db: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    layout = LocalDataLayout(tmp_path / "data")
    _write_revision(layout, "active-rev", dictionary_db)
    _write_revision(layout, "previous-rev", dictionary_db)
    _write_revision(layout, "protected-rev", dictionary_db)
    _write_revision(layout, "stale-rev", dictionary_db)
    _write_revision(layout, "stale-two", dictionary_db)
    # An empty SQLite file and a symlink: neither may be chosen as the
    # rollback target, however new the empty one looks.
    empty = _write_revision(layout, "empty-rev")
    sqlite3.connect(empty / "terms.db").close()
    (layout.revisions_dir / "link-rev").symlink_to(layout.revision_dir("stale-rev"))
    layout.write_active(
        "active-rev", terms=True, knowledge=False, pinned_commit="commit-v1"
    )
    now = time.time()
    os.utime(layout.revision_dir("empty-rev"), (now + 100, now + 100))
    os.utime(layout.revision_dir("previous-rev"), (now, now))
    os.utime(layout.revision_dir("stale-rev"), (now - 100, now - 100))
    os.utime(layout.revision_dir("protected-rev"), (now - 200, now - 200))
    os.utime(layout.revision_dir("stale-two"), (now - 300, now - 300))

    real_rmtree = shutil.rmtree

    def guarded_rmtree(path, *args, **kwargs):
        if Path(path).name == "stale-two":
            raise PermissionError("still open elsewhere")
        return real_rmtree(path, *args, **kwargs)

    monkeypatch.setattr("wuwaterm.local_data.shutil.rmtree", guarded_rmtree)
    deleted = layout.cleanup(keep="active-rev", protected_revisions=["protected-rev"])

    # empty-rev is newest but unreadable, so previous-rev is the protected
    # previous; stale-rev is the only safely removable revision.
    assert set(deleted) == {"stale-rev", "empty-rev"}
    for kept in ("active-rev", "previous-rev", "protected-rev", "stale-two"):
        assert layout.revision_dir(kept).is_dir()
    assert (layout.revisions_dir / "link-rev").is_symlink()
    assert layout.read_active() == ActiveRevision(
        revision="active-rev",
        terms=True,
        knowledge=False,
        source_game_version=None,
        pinned_commit="commit-v1",
    )


def test_cleanup_without_a_protected_list_deletes_nothing(tmp_path: Path):
    layout = LocalDataLayout(tmp_path / "data")
    for name in ("active-rev", "stale-rev"):
        _write_revision(layout, name)
        (layout.revision_dir(name) / "terms.db").write_bytes(b"not read")
    assert layout.cleanup(keep="active-rev") == []
    assert layout.revision_dir("stale-rev").is_dir()


def test_unique_revision_coexists_for_the_same_pinned_commit():
    first = unique_revision("a96f6c6e")
    second = unique_revision("a96f6c6e")
    assert first != second
    assert first.startswith("a96f6c6e-r")
    assert second.startswith("a96f6c6e-r")


def test_import_terms_database_flushes_the_copy_through_a_writable_handle(
    tmp_path: Path,
    dictionary_db: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """Windows cannot flush a read-only handle; the imported file stays read-only.

    The managed import in v0.29.0 answered HTTP 500 on Windows with Errno 9
    (Bad file descriptor) because the temporary copy was fsynced through its
    ``rb`` handle. The writable handle that wrote the copy must be the one
    flushed, and a flush failure must still fail the import.
    """
    layout = LocalDataLayout(tmp_path / "data")
    source_digest = hashlib.sha256(dictionary_db.read_bytes()).hexdigest()
    real_fsync = os.fsync

    def windows_fsync(fd: int) -> None:
        # A zero-length write is a portable probe of the handle's access
        # mode: EBADF on a read-only descriptor, exactly the Windows
        # FlushFileBuffers failure, and 0 on a writable one.
        os.write(fd, b"")
        real_fsync(fd)

    monkeypatch.setattr("wuwaterm.local_data.os.fsync", windows_fsync)
    materialized = import_terms_database(layout, dictionary_db)

    assert materialized.terms_db.is_file()
    active = layout.read_active()
    assert active is not None and active.revision == materialized.revision
    assert hashlib.sha256(dictionary_db.read_bytes()).hexdigest() == source_digest

    # A failed flush is an import failure, not a copied-but-unflushed success.
    def failing_fsync(fd: int) -> None:
        raise OSError("flush failed")

    monkeypatch.setattr("wuwaterm.local_data.os.fsync", failing_fsync)
    with pytest.raises(OSError, match="flush failed"):
        import_terms_database(LocalDataLayout(tmp_path / "failed"), dictionary_db)
    assert not (tmp_path / "failed" / "active.json").exists()


def test_official_collisions_direction_filter_and_input_rules(
    tmp_path: Path, dictionary_db: Path
):
    _runtime, app = _managed_app(tmp_path, db_path=dictionary_db)
    en_to_zh = post(
        app,
        "/v1/terms/official-collisions",
        {"direction": "en_to_zh", "sources": ["Jinhsi", "", "Jinhsi", "unknown"]},
        token=AUTH,
    )
    assert en_to_zh.status_code == 200
    assert en_to_zh.json()["matches"] == [
        {"source": "Jinhsi", "zh": "今汐", "en": "Jinhsi", "direction": "en"}
    ]
    zh_to_en = post(
        app,
        "/v1/terms/official-collisions",
        {"direction": "zh_to_en", "sources": ["今汐"]},
        token=AUTH,
    )
    assert zh_to_en.json()["matches"] == [
        {"source": "今汐", "zh": "今汐", "en": "Jinhsi", "direction": "zh"}
    ]
    # A Chinese surface is not an English source.
    wrong_side = post(
        app,
        "/v1/terms/official-collisions",
        {"direction": "en_to_zh", "sources": ["今汐"]},
        token=AUTH,
    )
    assert wrong_side.json()["matches"] == []
    assert (
        post(
            app,
            "/v1/terms/official-collisions",
            {"direction": "sideways", "sources": ["x"]},
            token=AUTH,
        ).status_code
        == 400
    )
    assert (
        post(
            app,
            "/v1/terms/official-collisions",
            {"direction": "en_to_zh", "sources": ["x"] * 257},
            token=AUTH,
        ).status_code
        == 400
    )


def test_session_bootstrap_accepts_bare_token_and_json():
    bare = read_session_bootstrap(io.StringIO(f"{TOKEN}\n"))
    assert bare.session_token == TOKEN
    assert bare.llm.config.is_configured() is False
    assert bare.llm.config == empty_llm_config()

    document = read_session_bootstrap(
        io.StringIO(
            json.dumps(
                {
                    "session_token": TOKEN,
                    "llm_config": {
                        "base_url": "https://example.invalid/v1",
                        "model": "m",
                        "api_key": "k",
                        "provider_preset": "openai_reasoning",
                    },
                }
            )
            + "\n"
        )
    )
    assert document.session_token == TOKEN
    assert document.llm.config.is_configured() is True
    assert document.llm.provider_preset == "openai_reasoning"

    for bad in ("", "abc\n", json.dumps({"session_token": "A" * 64}) + "\n", "{not json\n"):
        with pytest.raises(Exception):
            read_session_bootstrap(io.StringIO(bad))


def test_core_cli_version_and_self_check(
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    from wuwaterm import core_cli
    from wuwaterm.native_kernel import load_native_module

    # The help must name every command this entry point forwards, from the
    # same set the dispatch uses rather than a second hand-kept list.
    help_text = core_cli.build_parser().format_help()
    for command in core_cli.FORWARDED_COMMANDS:
        assert command in help_text

    assert core_cli.main(["version", "--json"]) == 0
    document = json.loads(capsys.readouterr().out)
    assert document["api_version"] == "v1"
    assert document["local_control_version"] == "local-v1"
    assert document["terms_schema_version"] == "3"
    assert document["min_readable_terms_schema"] == "2"
    assert document["data_profile"]
    assert document["data_commit"]
    assert set(document) == {
        "version",
        "source_commit",
        "api_version",
        "local_control_version",
        "native_kernel_version",
        "terms_schema_version",
        "min_readable_terms_schema",
        "data_profile",
        "game_version",
        "data_commit",
    }

    # A frozen bundle records its commit beside the executable, and the
    # working directory must never be consulted for it - so the decoy below is
    # the directory this process actually runs in.
    monkeypatch.delenv("WUWATERM_SOURCE_COMMIT", raising=False)
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    (tmp_path / "core-manifest.json").write_text(
        json.dumps({"source_commit": "d" * 40}), encoding="utf-8"
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(bundle / "wuwaterm-core"))
    # No manifest beside the executable yet: the decoy in the working
    # directory is not a substitute.
    assert core_cli.main(["version", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["source_commit"] is None

    (bundle / "core-manifest.json").write_text(
        json.dumps({"source_commit": "b" * 40}), encoding="utf-8"
    )
    assert core_cli.main(["version", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["source_commit"] == "b" * 40

    # A launcher symlink resolves to the real executable, where the manifest
    # lives; the link's own directory holds nothing.
    launcher = tmp_path / "bin" / "wuwaterm-core"
    launcher.parent.mkdir()
    launcher.symlink_to(bundle / "wuwaterm-core")
    monkeypatch.setattr(sys, "executable", str(launcher))
    assert core_cli.main(["version", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["source_commit"] == "b" * 40

    # A source checkout keeps the old semantics: no manifest is read, even
    # with one in the working directory.
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    assert core_cli.main(["version", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["source_commit"] is None

    if load_native_module() is None:
        pytest.skip("the native text kernel is not installed in this environment")
    assert core_cli.main(["self-check"]) == 0
    checked = json.loads(capsys.readouterr().out)
    assert checked["ok"] is True
    assert checked["checks"]["app_assembly"]["ok"] is True
    assert checked["checks"]["native_kernel"]["ok"] is True


def test_one_writer_session_across_processes_and_after_failures(tmp_path: Path):
    """A second instance reports busy; the slot is released on exit and error."""
    data = tmp_path / "data"
    script = (
        "import sys\n"
        "from wuwaterm.local_data import LocalDataLayout\n"
        "with LocalDataLayout(sys.argv[1]).write_session():\n"
        "    print('locked', flush=True)\n"
        "    sys.stdin.readline()\n"
    )
    holder = subprocess.Popen(
        [sys.executable, "-c", script, str(data)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        env=os.environ.copy(),
    )
    try:
        assert holder.stdout is not None
        assert holder.stdout.readline().strip() == "locked"
        second = LocalDataLayout(data)
        with pytest.raises(LocalDataBusyError):
            with second.write_session():
                pass
    finally:
        if holder.poll() is None and holder.stdin is not None:
            try:
                holder.stdin.write("release\n")
                holder.stdin.flush()
            except OSError:
                pass
        try:
            holder.wait(timeout=10)
        except subprocess.TimeoutExpired:
            holder.kill()
            holder.wait(timeout=10)
    assert holder.returncode == 0

    with second.write_session():
        # The same layout is one writer, not a re-entrant slot.
        with pytest.raises(LocalDataBusyError):
            with second.write_session():
                pass
    with pytest.raises(RuntimeError):
        with second.write_session():
            raise RuntimeError("boom")
    with second.write_session():
        pass


def test_activation_of_an_unloadable_candidate_keeps_the_live_library(
    tmp_path: Path, dictionary_db: Path
):
    runtime, _app = _managed_app(tmp_path, db_path=dictionary_db)
    previous = runtime.layout.read_active()
    assert previous is not None
    broken = runtime.layout.revision_dir("broken-rev")
    broken.mkdir(parents=True)
    (broken / "terms.db").write_bytes(b"not a dictionary")

    with pytest.raises(LocalRuntimeError):
        runtime._activate_pointer(
            ActiveRevision(revision="broken-rev", terms=True, knowledge=False)
        )

    assert runtime.layout.read_active() == previous
    status = runtime.status()
    assert status["revision"] == previous.revision
    assert status["generation"] == 0
    assert runtime.generation.term_service.term_count() > 0
    assert status["llm"]["configured"] is False
    assert "api_key" not in status["llm"]


def test_llm_config_swap_publishes_one_generation_snapshot(
    tmp_path: Path, dictionary_db: Path
):
    runtime, app = _managed_app(tmp_path, db_path=dictionary_db)
    before = runtime.generation
    assert before.number == 0
    assert before.llm.configured is False

    updated = post(
        app,
        "/v1/local/llm-config",
        {
            "base_url": "https://example.invalid/v1",
            "model": "snapshot-model",
            "api_key": "snapshot-key",
            "provider_preset": "openai_reasoning",
        },
        token=AUTH,
    )
    assert updated.status_code == 200, updated.text

    after = runtime.generation
    assert after.number == before.number + 1
    assert after.llm.config.model == "snapshot-model"
    assert after.llm.provider_preset == "openai_reasoning"
    # A model swap replaces the translator, never the dictionary handle.
    assert after.term_service is before.term_service
    # status() reads that one value: no field can come from an older swap.
    status = runtime.status()
    assert status["generation"] == after.number
    assert status["llm"] == after.llm.public()


def _publish_complete_revision(
    layout: LocalDataLayout, name: str, dictionary_db: Path
) -> None:
    """Write the revision another instance would have published."""
    layout.revision_dir(name).mkdir(parents=True)
    terms = layout.terms_db_path(name)
    shutil.copy2(dictionary_db, terms)
    make_knowledge_db(
        layout.knowledge_db_path(name),
        terms_db_revision=compute_terms_db_revision(terms),
        entities=KNOWLEDGE_ENTITIES,
    )


def _publish_drifted_complete_revision(
    layout: LocalDataLayout, name: str, *, profile
) -> Path:
    """Write a same-pin complete revision whose knowledge base is stale.

    The dictionary is built from the pinned source the way a real update
    validates it (current terms schema, the pinned commit in its own
    metadata), so a rebuild can reuse it. The knowledge base starts out
    current and is then given the pre-#594 builder identity (version 2
    and a fingerprint that is not this build's) - exactly the drift an
    upgraded user carries. Returns the terms path.
    """
    layout.revision_dir(name).mkdir(parents=True)
    terms = layout.terms_db_path(name)
    create_database(
        terms,
        records=RECORDS,
        source_profile=profile,
        source_provenance=provenance(commit=profile.pinned_commit),
    )
    make_knowledge_db(
        layout.knowledge_db_path(name),
        terms_db_revision=compute_terms_db_revision(terms),
        entities=KNOWLEDGE_ENTITIES,
        commit=profile.pinned_commit,
    )
    layout.source_dir(name).mkdir()
    with sqlite3.connect(layout.knowledge_db_path(name)) as conn:
        conn.execute(
            "UPDATE kb_metadata SET value = '2' WHERE key = 'kb_builder_version'"
        )
        conn.execute(
            "UPDATE kb_metadata SET value = ? "
            "WHERE key = 'kb_feature_fingerprint'",
            ("f" * 64,),
        )
        conn.commit()
    layout.write_active(
        name,
        terms=True,
        knowledge=True,
        source_game_version="2.4",
        pinned_commit=profile.pinned_commit,
    )
    return terms


def _publish_localized_complete_revision(
    layout: LocalDataLayout,
    name: str,
    *,
    zh_hant: bool,
    profile,
    with_knowledge: bool,
    legacy_schema: bool = False,
) -> Path:
    """Write a same-pin revision with a current or pre-zh-Hant schema-3 dictionary."""
    layout.revision_dir(name).mkdir(parents=True)
    terms = layout.terms_db_path(name)
    _write_dictionary_db(
        terms,
        _localized_records(zh_hant=zh_hant),
        profile=profile,
    )
    if legacy_schema:
        _legacy_localization_schema(terms)
    if with_knowledge:
        make_knowledge_db(
            layout.knowledge_db_path(name),
            terms_db_revision=compute_terms_db_revision(terms),
            entities=KNOWLEDGE_ENTITIES,
            commit=profile.pinned_commit,
        )
    layout.source_dir(name).mkdir(exist_ok=True)
    layout.write_active(
        name,
        terms=True,
        knowledge=with_knowledge,
        source_game_version="2.4",
        pinned_commit=profile.pinned_commit,
    )
    return terms


def _stub_dictionary_upgrade(
    monkeypatch: pytest.MonkeyPatch, profile, *, fail_first: bool = False
) -> list[tuple[Path, Path]]:
    """Rebuild both databases from the reused source with current localizations."""
    built: list[tuple[Path, Path]] = []
    failures_left = [1 if fail_first else 0]
    monkeypatch.setattr(
        "wuwaterm.data_source.inspect_data_source", lambda *args, **kwargs: None
    )

    def must_not_download(*args, **kwargs):
        raise AssertionError("the pinned source tree must be reused")

    monkeypatch.setattr(
        "wuwaterm.data_source.fetch_pinned_source_http", must_not_download
    )

    def fake_build_terms(source, db_path, *, profile_name, check_cancelled=None):
        built.append((Path(source), Path(db_path)))
        if failures_left[0]:
            failures_left[0] -= 1
            raise RuntimeError("synthetic terms build failure")
        _write_dictionary_db(
            Path(db_path),
            _localized_records(zh_hant=True),
            profile=profile,
        )
        return len(RECORDS)

    monkeypatch.setattr("wuwaterm.builder.build_database_atomic", fake_build_terms)

    def fake_build_knowledge(
        source, knowledge_db, *, terms_db_path, profile_name, check_cancelled=None
    ):
        make_knowledge_db(
            knowledge_db,
            terms_db_revision=compute_terms_db_revision(terms_db_path),
            entities=KNOWLEDGE_ENTITIES,
            commit=profile.pinned_commit,
        )

    monkeypatch.setattr(
        "wuwaterm.knowledge_builder.build_knowledge_database",
        fake_build_knowledge,
    )
    return built


def _stub_knowledge_rebuild(
    monkeypatch: pytest.MonkeyPatch, profile, *, fail_first: bool = False
) -> list[Path]:
    """Rebuild only the knowledge base, reusing source and dictionary.

    Returns the knowledge paths the fake builder was asked for, in order.
    With ``fail_first`` the first build raises, so a test can prove the
    failed attempt leaves the old revision active and serving.
    """
    built: list[Path] = []
    failures_left = [1 if fail_first else 0]
    monkeypatch.setattr(
        "wuwaterm.data_source.inspect_data_source", lambda *args, **kwargs: None
    )

    def must_not_download(*args, **kwargs):
        raise AssertionError("the pinned source tree must be reused")

    monkeypatch.setattr(
        "wuwaterm.data_source.fetch_pinned_source_http", must_not_download
    )

    def must_not_rebuild_terms(*args, **kwargs):
        raise AssertionError("the validated dictionary must be reused")

    monkeypatch.setattr(
        "wuwaterm.builder.build_database_atomic", must_not_rebuild_terms
    )

    def fake_build_knowledge(
        source, knowledge_db, *, terms_db_path, profile_name, check_cancelled=None
    ):
        built.append(Path(knowledge_db))
        if failures_left[0]:
            failures_left[0] -= 1
            raise RuntimeError("synthetic knowledge build failure")
        make_knowledge_db(
            knowledge_db,
            terms_db_revision=compute_terms_db_revision(terms_db_path),
            entities=KNOWLEDGE_ENTITIES,
            commit=profile.pinned_commit,
        )

    monkeypatch.setattr(
        "wuwaterm.knowledge_builder.build_knowledge_database",
        fake_build_knowledge,
    )
    return built


@pytest.mark.parametrize("cancel_during", ["terms", "knowledge"])
def test_update_cancellation_inside_build_keeps_the_active_revision(
    tmp_path: Path, dictionary_db: Path, monkeypatch: pytest.MonkeyPatch, cancel_during: str
):
    layout = LocalDataLayout(tmp_path / "data")
    revision = "old-revision"
    _publish_complete_revision(layout, revision, dictionary_db)
    layout.write_active(
        revision,
        terms=True,
        knowledge=True,
        source_game_version="2.4",
        pinned_commit="commit-v1",
    )
    monkeypatch.setattr(
        "wuwaterm.data_source.inspect_data_source", lambda *args, **kwargs: None
    )
    monkeypatch.setattr(
        "wuwaterm.data_source.fetch_pinned_source_http", lambda *args, **kwargs: None
    )
    cancel = threading.Event()

    def cancel_inside_build(check_cancelled):
        cancel.set()
        check_cancelled()
        pytest.fail("cancellation must interrupt the active build")

    def fake_terms_build(source, db_path, *, profile_name, check_cancelled=None):
        if cancel_during == "terms":
            cancel_inside_build(check_cancelled)
        return 0

    def fake_knowledge_build(
        source, db_path, *, terms_db_path, profile_name, check_cancelled=None
    ):
        assert cancel_during == "knowledge"
        cancel_inside_build(check_cancelled)

    monkeypatch.setattr("wuwaterm.builder.build_database_atomic", fake_terms_build)
    monkeypatch.setattr(
        "wuwaterm.knowledge_builder.build_knowledge_database",
        fake_knowledge_build,
    )

    with pytest.raises(UpdateCancelled):
        update_revision(layout, cancel_event=cancel, force=True)

    assert cancel.is_set()
    active = layout.read_active()
    assert active is not None and active.revision == revision
    assert [entry.name for entry in layout.revisions_dir.iterdir()] == [revision]


def test_update_adopts_a_complete_revision_another_instance_published(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    profile = get_source_profile()
    current_db = _write_dictionary_db(
        tmp_path / "current-terms.db",
        RECORDS,
        profile=profile,
        commit="commit-v1",
    )
    runtime, _app = _managed_app(tmp_path, db_path=current_db)
    layout = runtime.layout
    _publish_complete_revision(layout, "rev-two", current_db)
    layout.write_active(
        "rev-two",
        terms=True,
        knowledge=True,
        source_game_version="2.4",
        pinned_commit="commit-v1",
    )
    monkeypatch.setattr(
        "wuwaterm_api.local.pinned_source_commit", lambda: "commit-v1"
    )

    def must_not_rebuild(*args, **kwargs):
        raise AssertionError("a complete published revision must be adopted")

    monkeypatch.setattr("wuwaterm_api.local.update_revision", must_not_rebuild)

    assert runtime.request_update(force=False) is True
    assert runtime._update_thread is not None
    runtime._update_thread.join(10.0)
    assert not runtime.is_updating()
    assert runtime.generation.revision == "rev-two"
    assert runtime.generation.terms_builder_current is True
    assert runtime.generation.knowledge_ready is True
    status = runtime.status()
    assert status["state"] == "ready"
    assert status["revision"] == "rev-two"
    assert status["generation"] == 1


@pytest.mark.parametrize(
    "with_knowledge", [True, False], ids=["current-kb", "terms-only"]
)
def test_plain_update_rebuilds_an_old_localization_dictionary(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    with_knowledge: bool,
):
    profile = get_source_profile()
    data = tmp_path / "data"
    layout = LocalDataLayout(data)
    terms = _publish_localized_complete_revision(
        layout,
        "rev-old",
        zh_hant=False,
        profile=profile,
        with_knowledge=with_knowledge,
        legacy_schema=True,
    )

    runtime, _app = _managed_app(tmp_path, data_dir=data, db_path=terms)
    # The old schema-3 dictionary stays readable and serving, but it is not the
    # current build, so a plain update must not short-circuit.
    assert runtime.generation.revision == "rev-old"
    assert runtime.generation.terms_ready is True
    assert runtime.generation.terms_builder_current is False
    assert runtime.generation.knowledge_ready is with_knowledge
    assert runtime.status()["state"] == (
        "ready" if with_knowledge else "ready_terms_only"
    )

    built = _stub_dictionary_upgrade(monkeypatch, profile, fail_first=True)

    def join_update() -> None:
        assert runtime._update_thread is not None
        runtime._update_thread.join(20.0)
        assert not runtime.is_updating()

    # A failed rebuild leaves the old generation serving and the pointer on it.
    assert runtime.request_update(force=False) is True
    join_update()
    failed = runtime.status()
    assert failed["state"] == "error"
    assert failed["revision"] == "rev-old"
    assert runtime.generation.revision == "rev-old"
    assert layout.read_active() == ActiveRevision(
        revision="rev-old",
        terms=True,
        knowledge=with_knowledge,
        source_game_version="2.4",
        pinned_commit=profile.pinned_commit,
    )

    # The retry rebuilds from the reused source and publishes the new build.
    assert runtime.request_update(force=False) is True
    join_update()
    assert len(built) == 2
    assert all(source == layout.source_dir("rev-old") for source, _ in built)
    status = runtime.status()
    assert status["state"] == "ready"
    assert status["revision"] != "rev-old"
    assert runtime.generation.terms_builder_current is True
    active = layout.read_active()
    assert active is not None and active.revision == status["revision"]
    assert active.knowledge is True
    assert _zh_hant_rows(layout.terms_db_path(active.revision)) > 0

    # Once the dictionary is current, a plain update short-circuits again.
    rebuilt_revision = status["revision"]
    assert runtime.request_update(force=False) is True
    assert not runtime.is_updating()
    assert len(built) == 2
    assert runtime.status()["revision"] == rebuilt_revision


def test_plain_update_rebuilds_an_old_terms_revision_another_instance_published(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    profile = get_source_profile()
    initial = _write_dictionary_db(
        tmp_path / "initial.db", RECORDS, profile=profile, commit="commit-v1"
    )
    runtime, _app = _managed_app(tmp_path, db_path=initial)
    layout = runtime.layout
    _publish_localized_complete_revision(
        layout,
        "rev-two",
        zh_hant=False,
        profile=profile,
        with_knowledge=True,
        legacy_schema=True,
    )
    built = _stub_dictionary_upgrade(monkeypatch, profile)

    assert runtime.request_update(force=False) is True
    assert runtime._update_thread is not None
    runtime._update_thread.join(20.0)
    assert not runtime.is_updating()

    # Adopting the published old-schema revision is not enough: it is readable
    # but stale, so the update rebuilds it instead of reporting ready.
    assert len(built) == 1
    status = runtime.status()
    assert status["state"] == "ready"
    assert status["revision"] != "rev-two"
    assert runtime.generation.terms_builder_current is True
    active = layout.read_active()
    assert active is not None and active.revision == status["revision"]
    assert _zh_hant_rows(layout.terms_db_path(active.revision)) > 0


@pytest.mark.parametrize(
    ("records", "strip_flag"),
    [
        pytest.param(RECORDS, False, id="no-localization"),
        pytest.param(
            _localized_records(zh_hant=False), False, id="localized-subset"
        ),
        pytest.param(
            _localized_records(zh_hant=False), True, id="preflag-current-schema"
        ),
    ],
)
def test_current_schema_partial_or_unflagged_dictionary_is_not_stale(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    records,
    strip_flag: bool,
):
    profile = get_source_profile()
    data = tmp_path / "data"
    layout = LocalDataLayout(data)
    layout.revision_dir("custom").mkdir(parents=True)
    terms = layout.terms_db_path("custom")
    _write_dictionary_db(terms, records, profile=profile)
    if strip_flag:
        _strip_terms_builder_flag(terms)
    make_knowledge_db(
        layout.knowledge_db_path("custom"),
        terms_db_revision=compute_terms_db_revision(terms),
        entities=KNOWLEDGE_ENTITIES,
        commit=profile.pinned_commit,
    )
    layout.write_active(
        "custom",
        terms=True,
        knowledge=True,
        source_game_version="2.4",
        pinned_commit=profile.pinned_commit,
    )
    runtime, _app = _managed_app(tmp_path, data_dir=data, db_path=terms)
    assert runtime.generation.terms_builder_current is True
    assert runtime.generation.knowledge_ready is True

    def must_not_rebuild(*args, **kwargs):
        raise AssertionError("a current schema dictionary must not rebuild")

    monkeypatch.setattr("wuwaterm_api.local.update_revision", must_not_rebuild)
    assert runtime.request_update(force=False) is True
    assert not runtime.is_updating()
    assert runtime._update_thread is None
    assert runtime.status()["state"] == "ready"


def test_import_switches_same_terms_with_different_localizations(tmp_path: Path):
    profile = get_source_profile()
    layout = LocalDataLayout(tmp_path / "data")
    old_db = _write_dictionary_db(
        tmp_path / "old.db", _localized_records(zh_hant=False), profile=profile
    )
    new_db = _write_dictionary_db(
        tmp_path / "new.db", _localized_records(zh_hant=True), profile=profile
    )
    conn = sqlite3.connect(old_db)
    try:
        old_localized_revision = conn.execute(
            "SELECT value FROM metadata WHERE key = 'localized_terms_revision'"
        ).fetchone()[0]
    finally:
        conn.close()
    # A stale derived metadata value must not hide the real localized change:
    # imports compare the actual rows, not only the recorded digest.
    conn = sqlite3.connect(new_db)
    try:
        conn.execute(
            "UPDATE metadata SET value = ? WHERE key = 'localized_terms_revision'",
            (old_localized_revision,),
        )
        conn.commit()
    finally:
        conn.close()

    first = import_terms_database(layout, old_db)
    second = import_terms_database(layout, new_db)
    assert dictionary_revision(new_db) == dictionary_revision(old_db)
    assert first.revision == dictionary_revision(old_db)
    assert second.revision != first.revision
    active = layout.read_active()
    assert active is not None and active.revision == second.revision
    assert _zh_hant_rows(layout.terms_db_path(second.revision)) > 0
    # The earlier revision was never overwritten by the mismatched import.
    assert _zh_hant_rows(layout.terms_db_path(first.revision)) == 0

    # Re-importing the same new content reuses that revision instead of
    # accumulating duplicates.
    before = {entry.name for entry in layout.revisions_dir.iterdir()}
    repeated = import_terms_database(layout, new_db)
    assert repeated.revision == second.revision
    assert {entry.name for entry in layout.revisions_dir.iterdir()} == before

    # Switching back reuses the old revision with its old localizations.
    back = import_terms_database(layout, old_db)
    assert back.revision == first.revision
    assert _zh_hant_rows(layout.terms_db_path(first.revision)) == 0


@pytest.mark.parametrize(
    ("first_legacy", "second_legacy"),
    [(True, False), (False, True)],
    ids=["legacy-to-current-unflagged", "current-unflagged-to-legacy"],
)
def test_import_distinguishes_unflagged_schema3_localization_check(
    tmp_path: Path, first_legacy: bool, second_legacy: bool
):
    profile = get_source_profile()
    layout = LocalDataLayout(tmp_path / "data")
    current_db = _write_dictionary_db(
        tmp_path / "current.db",
        _localized_records(zh_hant=False),
        profile=profile,
    )
    _strip_terms_builder_flag(current_db)
    legacy_db = _write_dictionary_db(
        tmp_path / "legacy.db",
        _localized_records(zh_hant=False),
        profile=profile,
    )
    _legacy_localization_schema(legacy_db)

    first_db = legacy_db if first_legacy else current_db
    second_db = legacy_db if second_legacy else current_db
    first = import_terms_database(layout, first_db)
    second = import_terms_database(layout, second_db)
    assert dictionary_revision(first_db) == dictionary_revision(second_db)
    assert first.revision != second.revision
    active = layout.read_active()
    assert active is not None and active.revision == second.revision
    assert terms_database_is_current_build(
        layout.terms_db_path(second.revision)
    ) is (not second_legacy)
    assert terms_database_is_current_build(
        layout.terms_db_path(first.revision)
    ) is (not first_legacy)


def test_import_switches_same_terms_when_result_metadata_differs(tmp_path: Path):
    profile = get_source_profile()
    layout = LocalDataLayout(tmp_path / "data")
    first_db = _write_dictionary_db(
        tmp_path / "first.db",
        _localized_records(zh_hant=True),
        profile=profile,
        game_version="2.4",
    )
    changed_db = _write_dictionary_db(
        tmp_path / "changed.db",
        _localized_records(zh_hant=True),
        profile=profile,
        game_version="2.5",
    )
    first = import_terms_database(layout, first_db)
    second = import_terms_database(layout, changed_db)
    assert dictionary_revision(changed_db) == dictionary_revision(first_db)
    assert second.revision != first.revision
    active = layout.read_active()
    assert active is not None and active.revision == second.revision
    assert active.source_game_version == "2.5"


def test_update_reuses_the_dictionary_when_only_knowledge_is_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    profile = get_source_profile()
    data = tmp_path / "data"
    layout = LocalDataLayout(data)
    revision = "terms-only"
    layout.revision_dir(revision).mkdir(parents=True)
    terms = layout.terms_db_path(revision)
    create_database(
        terms,
        records=RECORDS,
        source_profile=profile,
        source_provenance=provenance(commit=profile.pinned_commit),
    )
    layout.source_dir(revision).mkdir()
    layout.write_active(
        revision,
        terms=True,
        knowledge=False,
        source_game_version="2.4",
        pinned_commit=profile.pinned_commit,
    )

    runtime, _app = _managed_app(tmp_path, data_dir=data, db_path=terms)
    assert runtime.status()["state"] == "ready_terms_only"

    built = _stub_knowledge_rebuild(monkeypatch, profile)

    assert runtime.request_update(force=False) is True
    assert runtime._update_thread is not None
    runtime._update_thread.join(20.0)
    assert not runtime.is_updating()
    assert built
    status = runtime.status()
    assert status["state"] == "ready"
    assert status["knowledge_ready"] is True
    assert status["revision"] != revision
    active = layout.read_active()
    assert active is not None
    assert active.revision == status["revision"]
    assert dictionary_revision(layout.terms_db_path(active.revision)) == (
        dictionary_revision(terms)
    )


def test_plain_update_rebuilds_a_same_pin_revision_with_a_stale_kb_builder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    profile = get_source_profile()
    data = tmp_path / "data"
    layout = LocalDataLayout(data)
    terms = _publish_drifted_complete_revision(layout, "rev-drifted", profile=profile)

    runtime, _app = _managed_app(tmp_path, data_dir=data, db_path=terms)
    # The old library keeps serving after the upgrade: readable, and its
    # status is still ready - it is just not built by the current builder.
    assert runtime.generation.revision == "rev-drifted"
    assert runtime.generation.knowledge_ready is True
    assert runtime.status()["state"] == "ready"

    built = _stub_knowledge_rebuild(monkeypatch, profile, fail_first=True)

    def join_update() -> None:
        assert runtime._update_thread is not None
        runtime._update_thread.join(20.0)
        assert not runtime.is_updating()

    # A plain update must not report the drifted artifact as current. The
    # first rebuild fails, and the failure loses nothing: the pointer and
    # the live generation still serve the old, readable revision.
    assert runtime.request_update(force=False) is True
    join_update()
    failed = runtime.status()
    assert failed["state"] == "error"
    assert failed["revision"] == "rev-drifted"
    assert failed["terms_ready"] is True
    assert failed["knowledge_ready"] is True
    active = layout.read_active()
    assert active is not None and active.revision == "rev-drifted"

    # The retry rebuilds the knowledge base with the current builder,
    # reusing the validated dictionary (same terms revision).
    assert runtime.request_update(force=False) is True
    join_update()
    assert len(built) == 2
    status = runtime.status()
    assert status["state"] == "ready"
    assert status["revision"] != "rev-drifted"
    active = layout.read_active()
    assert active is not None and active.revision == status["revision"]
    assert dictionary_revision(layout.terms_db_path(active.revision)) == (
        dictionary_revision(terms)
    )

    # The rebuilt library is current: a plain update now short-circuits -
    # it reports ready without starting a thread or rebuilding anything.
    rebuilt_revision = status["revision"]
    assert runtime.request_update(force=False) is True
    assert not runtime.is_updating()
    assert len(built) == 2
    status = runtime.status()
    assert status["state"] == "ready"
    assert status["revision"] == rebuilt_revision


def test_plain_update_rebuilds_a_drifted_revision_another_instance_published(
    tmp_path: Path, dictionary_db: Path, monkeypatch: pytest.MonkeyPatch
):
    profile = get_source_profile()
    runtime, _app = _managed_app(tmp_path, db_path=dictionary_db)
    layout = runtime.layout
    terms = _publish_drifted_complete_revision(layout, "rev-two", profile=profile)
    built = _stub_knowledge_rebuild(monkeypatch, profile)

    assert runtime.request_update(force=False) is True
    assert runtime._update_thread is not None
    runtime._update_thread.join(20.0)
    assert not runtime.is_updating()

    # Adopting the published revision is not enough: it is readable but
    # stale, so the update rebuilds it instead of reporting ready.
    assert len(built) == 1
    status = runtime.status()
    assert status["state"] == "ready"
    assert status["revision"] != "rev-two"
    active = layout.read_active()
    assert active is not None and active.revision == status["revision"]
    assert dictionary_revision(layout.terms_db_path(active.revision)) == (
        dictionary_revision(terms)
    )


def test_failed_import_removes_only_the_revision_it_created(
    tmp_path: Path, dictionary_db: Path
):
    layout = LocalDataLayout(tmp_path / "data")

    def refuse(pointer: ActiveRevision) -> None:
        raise LocalRuntimeError("activation refused")

    with pytest.raises(LocalRuntimeError):
        import_terms_database(layout, dictionary_db, activate=refuse)
    # The directory this call created is gone; no pointer was published.
    assert list(layout.revisions_dir.iterdir()) == []
    assert layout.read_active() is None

    # An existing revision is history: a failed publish keeps it.
    revision = dictionary_revision(dictionary_db)
    existing = layout.revision_dir(revision)
    existing.mkdir(parents=True)
    shutil.copy2(dictionary_db, layout.terms_db_path(revision))
    with pytest.raises(LocalRuntimeError):
        import_terms_database(layout, dictionary_db, activate=refuse)
    assert existing.is_dir()
    assert layout.read_active() is None


def _pump_lines(stream):
    """Drain a text stream in a thread so the test can read with a timeout."""
    lines: queue.Queue[str | None] = queue.Queue()

    def pump() -> None:
        try:
            for line in stream:
                lines.put(line)
        finally:
            lines.put(None)

    threading.Thread(target=pump, daemon=True).start()
    return lines


def _start_managed_core(
    tmp_path: Path, *, parent_pid: int | None = None
) -> tuple[subprocess.Popen[str], queue.Queue[str | None]]:
    """Run the real managed Core in an empty data directory."""
    root = Path(__file__).resolve().parents[1]
    env = os.environ.copy()
    for name in ("WUWATERM_API_PORT", "WUWATERM_API_BIND", "WUWATERM_API_AUTH_TOKEN"):
        env.pop(name, None)
    env["PYTHONPATH"] = f"{root / 'src'}{os.pathsep}{env.get('PYTHONPATH', '')}"
    command = [
        sys.executable,
        "-m",
        "wuwaterm.core_cli",
        "serve",
        "--local-managed",
        "--data-dir",
        str(tmp_path / "data"),
        "--auth-stdin",
        "--port",
        "0",
        "--log-level",
        "warning",
    ]
    if parent_pid is not None:
        command += ["--parent-pid", str(parent_pid)]
    proc = subprocess.Popen(
        command,
        cwd=tmp_path,
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    assert proc.stdin is not None
    # The token is written to the child's stdin, never to a command line,
    # an assertion message or the captured output.
    proc.stdin.write(json.dumps({"session_token": TOKEN}) + "\n")
    proc.stdin.flush()
    assert proc.stdout is not None
    return proc, _pump_lines(proc.stdout)


def _stop(proc: subprocess.Popen[str], *, timeout: float = 20.0) -> None:
    """Wait for a real exit; a hang is the failure this test exists for."""
    try:
        code = proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=10)
        pytest.fail("the managed Core did not exit after its lifecycle ended")
    assert code == 0


@pytest.mark.parametrize("ending", ["stdin_eof", "shutdown_route", "parent_exit"])
def test_managed_core_exits_on_every_lifecycle_ending(
    tmp_path: Path, ending: str
):
    """A managed process must actually stop once it is asked to.

    The wait only observes the reason (stdin EOF, the shutdown route, a gone
    parent); uvicorn keeps serving until should_exit is set. Each case runs a
    real process, so a missing should_exit is a hang, not a mocked return.
    """
    parent = None
    if ending == "parent_exit":
        parent = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(60)"]
        )
    proc, stdout_lines = _start_managed_core(
        tmp_path, parent_pid=parent.pid if parent is not None else None
    )
    try:
        line = stdout_lines.get(timeout=60)
        assert line is not None, "the managed Core exited before it listened"
        handshake = json.loads(line)
        assert handshake["ready"] is True
        if ending == "stdin_eof":
            assert proc.stdin is not None
            proc.stdin.close()
        elif ending == "shutdown_route":
            response = httpx.post(
                f"http://127.0.0.1:{handshake['port']}/v1/local/shutdown",
                headers={"Authorization": f"Bearer {AUTH}"},
                timeout=10,
            )
            assert response.status_code == 202
        else:
            assert parent is not None
            parent.kill()
            parent.wait(timeout=10)
        _stop(proc)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=10)
        if parent is not None and parent.poll() is None:
            parent.kill()
            parent.wait(timeout=10)


def test_local_upgrade_from_old_manifest_fetches_only_missing_tables_and_completes_kb(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from tests._product_test_helpers import pin_readme
    from wuwaterm import data_source as ds_mod
    from wuwaterm import knowledge_builder as kb_mod
    from wuwaterm.constants import (
        ARIKATSU_REQUIRED_SOURCE_FILES,
        KNOWLEDGE_ARCHIVE_TABLE_PATHS,
    )
    from wuwaterm.knowledge_db import KnowledgeBaseReader
    from wuwaterm.local_data import source_manifest_is_current

    profile = get_source_profile("arikatsu")
    payloads: dict[str, bytes] = {
        rel: b"[]\n" for rel in ARIKATSU_REQUIRED_SOURCE_FILES if rel.endswith(".json")
    }
    payloads["README.md"] = pin_readme()
    payloads["BinData/role/roleinfo.json"] = json.dumps(
        [{"Id": 1001, "Name": "RoleInfo_1001_Name", "NickName": "", "RoleType": 1}]
    ).encode("utf-8")
    payloads["BinData/favor/favorroleinfo.json"] = json.dumps(
        [{"Id": 1, "RoleId": 1001, "Sex": "FavorRoleInfo_1001_Sex", "CVNameCn": "FavorRoleInfo_1001_CN"}]
    ).encode("utf-8")
    mt_rows = [
        ("RoleInfo_1001_Name", "清风", "清風", "Qingfeng"),
        ("FavorRoleInfo_1001_Sex", "女", "女", "Female"),
        ("FavorRoleInfo_1001_CN", "声优甲", "聲優甲", "VA Alpha"),
    ]
    for idx, lang in enumerate(("zh-Hans", "zh-Hant", "en")):
        payloads[f"Textmaps/{lang}/multi_text/MultiText.json"] = json.dumps(
            [{"Id": r[0], "Content": r[idx + 1], "RedirectDbIndex": 0} for r in mt_rows],
            ensure_ascii=False,
        ).encode("utf-8")

    # 0.40.0-style install: current terms/kb builders, but 46-file .wuwaterm-source.json
    # missing the 15 archive-only tables.
    archive_only = set(KNOWLEDGE_ARCHIVE_TABLE_PATHS.values()) - {
        "BinData/role/roleinfo.json", "BinData/influence/country.json", "BinData/monster_Info/monsterinfo.json",
        "BinData/skill/skill.json", "BinData/Term/termconfig.json", "BinData/item/iteminfo.json",
    }
    data = tmp_path / "data"
    layout = LocalDataLayout(data)
    old_rev = "rev-040"
    layout.revision_dir(old_rev).mkdir(parents=True)
    old_source = layout.source_dir(old_rev)
    old_hashes: dict[str, str] = {}
    for rel in ARIKATSU_REQUIRED_SOURCE_FILES:
        if rel in archive_only:
            continue
        target = old_source / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(payloads[rel])
        old_hashes[rel] = hashlib.sha256(payloads[rel]).hexdigest()
    (old_source / ds_mod.HTTP_SOURCE_METADATA_FILENAME).write_text(
        json.dumps({"format_version": 1, "fetch_method": "http", "profile": profile.name,
                    "repo_url": profile.repo_url, "commit": profile.pinned_commit, "files": old_hashes}),
        encoding="utf-8",
    )
    old_terms = _write_dictionary_db(layout.terms_db_path(old_rev), RECORDS, profile=profile)
    make_knowledge_db(
        layout.knowledge_db_path(old_rev),
        terms_db_revision=compute_terms_db_revision(old_terms),
        entities=KNOWLEDGE_ENTITIES,
        commit=profile.pinned_commit,
    )
    layout.write_active(old_rev, terms=True, knowledge=True,
                        source_game_version=profile.expected_game_version, pinned_commit=profile.pinned_commit)

    fetched: list[str] = []
    seed_dirs: list[object] = []
    fail_http = [True]
    real_fetch = ds_mod.fetch_pinned_source_http

    def _handler(request: httpx.Request) -> httpx.Response:
        # New revision dir must not receive a copied terms.db before download finishes
        # (otherwise a SIGKILL mid-download leaves a half-baked revision that beats old_rev in cleanup).
        for entry in layout.revisions_dir.iterdir():
            if entry.name != old_rev:
                assert not (entry / "terms.db").exists()
        if fail_http[0]:
            return httpx.Response(503)
        rel = str(request.url).split(f"/{profile.pinned_commit}/", 1)[1]
        fetched.append(rel)
        return httpx.Response(200, content=payloads[rel])

    def _wrapped_fetch(*args, **kwargs):
        seed_dirs.append(kwargs.get("seed_dir"))
        return real_fetch(*args, **kwargs, transport=httpx.MockTransport(_handler))

    monkeypatch.setattr(ds_mod, "fetch_pinned_source_http", _wrapped_fetch)
    monkeypatch.setattr("wuwaterm.builder.build_database_atomic",
                        lambda *_a, **_kw: pytest.fail("current terms.db must be reused"))
    monkeypatch.setattr(kb_mod, "load_curated_aliases", lambda *_a, **_kw: ())
    monkeypatch.setattr(kb_mod, "is_ordinary_cjk_word", lambda _s: False)

    runtime, _app = _managed_app(tmp_path, data_dir=data, db_path=old_terms)
    try:
        assert runtime.generation.terms_builder_current is True
        assert runtime.generation.knowledge_builder_current is True
        assert runtime.generation.source_manifest_current is False
        assert runtime.status()["data_current"] is False

        # Failed incremental download keeps old revision live and usable.
        assert runtime.request_update(force=False) is True
        assert runtime._update_thread is not None
        runtime._update_thread.join(20.0)
        assert runtime.status()["state"] == "error"
        assert runtime.generation.revision == old_rev
        assert runtime.generation.term_service.term_count() == len(RECORDS)

        # force=True must not reuse the incomplete cache as seed_dir.
        assert runtime.request_update(force=True) is True
        runtime._update_thread.join(20.0)
        assert seed_dirs[-1] is None

        # Retry fetches only the 15 missing files, reuses terms.db, publishes complete KB.
        fail_http[0] = False
        assert runtime.request_update(force=False) is True
        runtime._update_thread.join(30.0)
        status = runtime.status()
        assert status["state"] == "ready" and status["revision"] != old_rev
        assert status["data_current"] is True
        assert set(fetched) == archive_only
        assert runtime.generation.source_manifest_current is True

        new_rev = status["revision"]
        # Deleting the old revision must leave hard-linked cached files intact.
        shutil.rmtree(layout.revision_dir(old_rev))
        assert ds_mod.inspect_data_source(layout.source_dir(new_rev), profile.name).commit == profile.pinned_commit
        with KnowledgeBaseReader(
            layout.knowledge_db_path(new_rev),
            expected_terms_db_revision=compute_terms_db_revision(layout.terms_db_path(new_rev)),
        ) as reader:
            dossiers = reader.query_dossiers_for_entities(["resonator:1001"])
            assert any(d.card_id == "role:1001" and d.pronoun == "she/her" for d in dossiers)
            assert reader.is_negative_shield("声优甲") == "hard"

        # Current revision short-circuits; deleting source/ (offline/cleaned) stays current.
        assert runtime.request_update(force=False) is True and not runtime.is_updating()
        # Two further builds on the same pin need no network. Even releases
        # that left the HTTP cache on the previous revision can catch up.
        fetched.clear()
        stages: list[str] = []
        rebuilt = update_revision(
            layout, protected_revisions=[], on_progress=lambda stage, _: stages.append(stage)
        )
        assert stages == ["building_knowledge"]
        assert seed_dirs[-1] == layout.source_dir(new_rev)
        cached = layout.source_dir(rebuilt.revision)
        assert ds_mod.inspect_data_source(cached, profile.name).commit == profile.pinned_commit
        shutil.rmtree(cached)
        assert source_manifest_is_current(layout, rebuilt.revision) is True
        # Restoring an older cache from backup can make that folder newer
        # than the active revision. Keep the one that actually served users.
        later = time.time() + 60
        os.utime(layout.revision_dir(new_rev), (later, later))
        recovered = update_revision(layout, protected_revisions=[])
        assert layout.terms_db_path(rebuilt.revision).is_file()
        assert not fetched and seed_dirs[-1] == layout.source_dir(new_rev)
        assert not layout.revision_dir(new_rev).exists()
        assert ds_mod.inspect_data_source(
            layout.source_dir(recovered.revision), profile.name
        ).commit == profile.pinned_commit
    finally:
        runtime.close()
