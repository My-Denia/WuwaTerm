"""Web workbench selection, release probing and the Core CLI wiring."""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from wuwaterm import web_component as web

STAMP = {
    "format": "wuwaterm-workbench-v1",
    "version": "0.19.0",
    "api_version": "v1",
    "local_control_version": "local-v1",
}


def _workbench(root: Path, version: str = "0.19.0", **changes) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "index.html").write_text("<!doctype html>", "utf-8")
    (root / "wasm").mkdir(exist_ok=True)
    (root / "wasm" / "wuwaterm_text_kernel_wasm.wasm").write_bytes(
        b"\x00asm\x01\x00\x00\x00"
    )
    document = {**STAMP, "version": version, **changes}
    (root / "workbench.json").write_text(json.dumps(document), "utf-8")
    return root


def _installed(state: Path, version: str, **changes) -> Path:
    return _workbench(state / "web-versions" / version, version, **changes)


def _manifest(release_version: str = "0.19.0", **changes) -> bytes:
    workbench = {
        "archive": f"wuwaterm-web-workbench-v{release_version}.tar.gz",
        "size": 100,
        "sha256": "a" * 64,
        "format": "wuwaterm-workbench-v1",
        "version": release_version,
        "api_version": "v1",
        "local_control_version": "local-v1",
    }
    workbench.update(changes)
    return json.dumps(
        {
            "format": "wuwaterm-web-release-v1",
            "release_tag": f"web-v{release_version}",
            "product_tag": f"v{release_version}",
            "version": release_version,
            "workbench": workbench,
        }
    ).encode()


def _release(version: str, **changes):
    tag = f"web-v{version}"
    base = f"https://github.com/My-Denia/WuwaTerm/releases/download/{tag}"
    manifest = _manifest(version, **changes)
    archive = f"wuwaterm-web-workbench-v{version}.tar.gz"
    sums = (
        f"{hashlib.sha256(manifest).hexdigest()}  web-release-manifest.json\n"
        f"{'a' * 64}  {archive}\n"
    ).encode()
    assets = [
        {
            "name": "web-release-manifest.json",
            "size": len(manifest),
            "browser_download_url": f"{base}/web-release-manifest.json",
        },
        {
            "name": "SHA256SUMS",
            "size": len(sums),
            "browser_download_url": f"{base}/SHA256SUMS",
        },
        {
            "name": archive,
            "size": 100,
            "browser_download_url": f"{base}/{archive}",
        },
    ]
    documents = {
        f"{base}/web-release-manifest.json": manifest,
        f"{base}/SHA256SUMS": sums,
    }
    return (
        {"tag_name": tag, "draft": False, "prerelease": False, "assets": assets},
        documents,
        archive,
    )


def _fake_github(monkeypatch: pytest.MonkeyPatch, releases) -> None:
    records = [release for release, _documents, _archive in releases]
    documents: dict[str, bytes] = {}
    archives: set[str] = set()
    for _release_document, docs, archive in releases:
        documents.update(docs)
        archives.add(archive)

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.startswith("https://api.github.com/repos/My-Denia/WuwaTerm/releases"):
            page = int(parse_qs(urlsplit(url).query)["page"][0])
            return httpx.Response(200, json=records if page == 1 else [])
        if url in documents:
            return httpx.Response(200, content=documents[url])
        if any(url.endswith(f"/{archive}") for archive in archives):
            return httpx.Response(500)  # a download in this test is a failure
        return httpx.Response(404)

    def client() -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(handler))

    monkeypatch.setattr(web, "_github_client", client)


def test_manifest_carries_the_workbench_protocol() -> None:
    manifest = web.parse_release_manifest(_manifest(), expected_version="0.19.0")
    assert manifest.workbench.archive == "wuwaterm-web-workbench-v0.19.0.tar.gz"
    assert manifest.workbench.format == "wuwaterm-workbench-v1"
    web.check_workbench_protocol(manifest)

    for field, value in (
        ("format", "wuwaterm-workbench-v2"),
        ("api_version", "v2"),
        ("local_control_version", "local-v2"),
    ):
        with pytest.raises(web.WorkbenchIncompatible):
            web.check_workbench_protocol(
                web.parse_release_manifest(_manifest(**{field: value}))
            )
    for change in (
        {"archive": "other.tar.gz"},
        {"size": 0},
        {"sha256": "A" * 64},
        {"version": "0.18.0"},
    ):
        with pytest.raises(web.WebComponentError):
            web.parse_release_manifest(_manifest(**change))


def test_startup_prefers_a_compatible_selection_and_falls_back(
    tmp_path: Path,
) -> None:
    state = tmp_path / "state"
    builtin = _workbench(tmp_path / "builtin", "0.18.0")
    _installed(state, "0.19.0")

    assert (
        web.resolve_workbench_dir(None, builtin, state_dir=state).source
        == "built-in"
    )
    web.write_selection_version(state, "0.19.0")
    selected = web.resolve_workbench_dir(None, builtin, state_dir=state)
    assert selected.source == "installed"
    assert selected.version == "0.19.0"

    # A missing version, an incompatible one and one older than the built-in
    # all fall back to the built-in build with an explanation.
    web.write_selection_version(state, "0.17.0")
    missing = web.resolve_workbench_dir(None, builtin, state_dir=state)
    assert missing.source == "built-in" and "unusable" in (missing.note or "")

    _installed(state, "0.21.0", api_version="v2")
    web.write_selection_version(state, "0.21.0")
    incompatible = web.resolve_workbench_dir(None, builtin, state_dir=state)
    assert incompatible.source == "built-in"
    assert "API version" in (incompatible.note or "")

    _workbench(builtin, "0.20.0")
    web.write_selection_version(state, "0.19.0")
    older = web.resolve_workbench_dir(None, builtin, state_dir=state)
    assert older.source == "built-in"
    assert "not downgrading" in (older.note or "")

    # An explicit directory wins over the store.
    explicit = web.resolve_workbench_dir(
        state / "web-versions" / "0.19.0", builtin, state_dir=state
    )
    assert explicit.source == "--web-dir"


def test_select_refuses_a_version_below_the_builtin(tmp_path: Path) -> None:
    state = tmp_path / "state"
    builtin = _workbench(tmp_path / "builtin", "0.20.0")
    _installed(state, "0.19.0")
    with pytest.raises(web.WebComponentError, match="newer than 0.19.0"):
        web.select_version("0.19.0", web_dir=builtin, state_dir=state)

    _workbench(builtin, "0.18.0")
    web.select_version("0.19.0", web_dir=builtin, state_dir=state)
    assert web.read_selection_version(state) == "0.19.0"
    assert web.restore_builtin(state_dir=state) is True
    assert web.read_selection_version(state) is None


def test_frozen_default_web_dir_is_beside_the_executable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from wuwaterm import core_cli

    executable = tmp_path / "bundle" / "wuwaterm-core"
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(executable))
    assert core_cli._default_web_dir() == executable.resolve().parent / "web"

    monkeypatch.delattr(sys, "frozen", raising=False)
    monkeypatch.chdir(tmp_path)
    assert core_cli._default_web_dir() == Path("web")


def test_check_picks_the_newest_compatible_release(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    builtin = _workbench(tmp_path / "builtin", "0.18.0")
    _fake_github(
        monkeypatch,
        [
            _release("0.19.0"),
            _release("0.20.0"),
            _release("0.21.0", api_version="v2"),
        ],
    )
    result = web.check_update(web_dir=builtin)
    # Newest first: 0.21 is skipped at the probe, 0.20 is the answer.
    assert result["available"] == "0.20.0"
    assert result["current"] == "0.18.0"


def test_update_reuses_an_installed_version_without_downloading(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = tmp_path / "state"
    builtin = _workbench(tmp_path / "builtin", "0.18.0")
    _installed(state, "0.20.0")
    _fake_github(
        monkeypatch,
        [
            _release("0.20.0"),
            _release("0.21.0", api_version="v2"),
        ],
    )
    result = web.update_workbench(web_dir=builtin, state_dir=state)
    assert result["action"] == "selected"
    assert web.read_selection_version(state) == "0.20.0"


def test_rate_limit_is_an_explicit_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    builtin = _workbench(tmp_path / "builtin", "0.18.0")

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            403,
            headers={"x-ratelimit-remaining": "0", "x-ratelimit-reset": "1700000000"},
        )

    monkeypatch.setattr(
        web,
        "_github_client",
        lambda: httpx.Client(transport=httpx.MockTransport(handler)),
    )
    with pytest.raises(web.WebComponentError, match="rate limit"):
        web.check_update(web_dir=builtin)


def test_core_cli_parses_the_web_commands() -> None:
    from wuwaterm import core_cli

    parser = core_cli.build_parser()
    status = parser.parse_args(["web", "status"])
    assert status.web_command == "status"
    assert status.func is core_cli._cmd_web
    selected = parser.parse_args(["web", "select", "0.19.0"])
    assert selected.version == "0.19.0"
    updated = parser.parse_args(["web", "update", "--json"])
    assert updated.json is True
