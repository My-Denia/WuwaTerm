"""Managed local runtime, /v1/local control surface and data revision rules."""

from __future__ import annotations

import io
import json
import os
import shutil
import threading
import time
from pathlib import Path

import pytest

from tests.conftest import build_settings, get, make_terms_db, post
from wuwaterm.local_data import (
    ActiveRevision,
    LocalDataLayout,
    UpdateCancelled,
    unique_revision,
)
from wuwaterm.models import TermRecord
from wuwaterm_api.app import create_app
from wuwaterm_api.local import (
    LocalDeviceStore,
    LocalRuntime,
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


def _managed_app(tmp_path: Path, *, data_dir: Path | None = None, db_path: Path | None = None):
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
    settings = build_settings(tmp_path, db_path or tmp_path / "terms.db")
    runtime = LocalRuntime(data, settings)
    store = LocalDeviceStore(TOKEN)
    app = create_app(
        settings,
        device_store=store,
        term_service=runtime.term_service,
        translator=runtime.translator,
        knowledge_runtime=runtime.knowledge_runtime,
        local_managed=True,
        local_runtime=runtime,
    )
    runtime.attach(app)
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

    imported = post(
        app, "/v1/local/data/import", {"path": str(dictionary_db)}, token=AUTH
    )
    assert imported.status_code == 200, imported.text
    assert imported.json()["terms_ready"] is True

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
    assert "long-text-translation-v1" in capabilities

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


def test_cleanup_protects_active_previous_and_named_revisions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    layout = LocalDataLayout(tmp_path / "data")
    for name in ("active-rev", "previous-rev", "protected-rev", "stale-rev", "stale-two"):
        directory = layout.revision_dir(name)
        directory.mkdir(parents=True)
        (directory / "terms.db").write_bytes(b"sqlite")
    layout.write_active(
        "active-rev", terms=True, knowledge=False, pinned_commit="commit-v1"
    )
    now = time.time()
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

    assert set(deleted) == {"stale-rev"}
    for kept in ("active-rev", "previous-rev", "protected-rev", "stale-two"):
        assert layout.revision_dir(kept).is_dir()
    assert layout.read_active() == ActiveRevision(
        revision="active-rev",
        terms=True,
        knowledge=False,
        source_game_version=None,
        pinned_commit="commit-v1",
    )


def test_unique_revision_coexists_for_the_same_pinned_commit():
    first = unique_revision("a96f6c6e")
    second = unique_revision("a96f6c6e")
    assert first != second
    assert first.startswith("a96f6c6e-r")
    assert second.startswith("a96f6c6e-r")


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


def test_core_cli_version_and_self_check(capsys: pytest.CaptureFixture[str]):
    from wuwaterm import core_cli
    from wuwaterm.native_kernel import load_native_module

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

    if load_native_module() is None:
        pytest.skip("the native text kernel is not installed in this environment")
    assert core_cli.main(["self-check"]) == 0
    checked = json.loads(capsys.readouterr().out)
    assert checked["ok"] is True
    assert checked["checks"]["app_assembly"]["ok"] is True
    assert checked["checks"]["native_kernel"]["ok"] is True
