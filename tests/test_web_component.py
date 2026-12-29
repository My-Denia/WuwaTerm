"""Web workbench selection, release probing and the Core CLI wiring."""

from __future__ import annotations

import hashlib
import io
import json
import sys
import tarfile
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


def _tar(root: Path) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for entry in sorted(root.rglob("*")):
            if entry.is_file():
                archive.add(
                    entry,
                    arcname=entry.relative_to(root).as_posix(),
                    recursive=False,
                )
    return buffer.getvalue()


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


def _release(version: str, *, archive: bytes | None = None, **changes) -> dict:
    tag = f"web-v{version}"
    base = f"https://github.com/My-Denia/WuwaTerm/releases/download/{tag}"
    name = f"wuwaterm-web-workbench-v{version}.tar.gz"
    if archive is not None:
        changes = {
            "size": len(archive),
            "sha256": hashlib.sha256(archive).hexdigest(),
            **changes,
        }
    manifest = _manifest(version, **changes)
    archive_sha = json.loads(manifest)["workbench"]["sha256"]
    sums = (
        f"{hashlib.sha256(manifest).hexdigest()}  web-release-manifest.json\n"
        f"{archive_sha}  {name}\n"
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
            "name": name,
            "size": json.loads(manifest)["workbench"]["size"],
            "browser_download_url": f"{base}/{name}",
        },
    ]
    return {
        "document": {
            "tag_name": tag,
            "draft": False,
            "prerelease": False,
            "assets": assets,
        },
        "documents": {
            f"{base}/web-release-manifest.json": manifest,
            f"{base}/SHA256SUMS": sums,
        },
        "archive_url": f"{base}/{name}",
        "archive": archive,
    }


def _fake_github(
    monkeypatch: pytest.MonkeyPatch,
    releases: list[dict],
    *,
    redirect: str = "https://objects.githubusercontent.com/{name}",
) -> None:
    records = [release["document"] for release in releases]
    documents: dict[str, bytes] = {}
    archives: dict[str, bytes | None] = {}
    for release in releases:
        documents.update(release["documents"])
        archives[release["archive_url"]] = release["archive"]

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.startswith("https://api.github.com/repos/My-Denia/WuwaTerm/releases"):
            page = int(parse_qs(urlsplit(url).query)["page"][0])
            return httpx.Response(200, json=records if page == 1 else [])
        if url in documents:
            return httpx.Response(200, content=documents[url])
        if url in archives:
            data = archives[url]
            if data is None:
                return httpx.Response(500)
            name = url.rsplit("/", 1)[-1]
            return httpx.Response(302, headers={"location": redirect.format(name=name)})
        for archive_url, data in archives.items():
            name = archive_url.rsplit("/", 1)[-1]
            if data is not None and url == redirect.format(name=name):
                return httpx.Response(200, content=data)
        return httpx.Response(404)

    def client() -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(handler))

    monkeypatch.setattr(web, "_github_client", client)


def test_manifest_carries_the_workbench_protocol() -> None:
    manifest = web.parse_release_manifest(_manifest(), expected_version="0.19.0")
    assert manifest.workbench.archive == "wuwaterm-web-workbench-v0.19.0.tar.gz"
    assert manifest.workbench.stamp.format == "wuwaterm-workbench-v1"

    for field, value in (
        ("format", "wuwaterm-workbench-v2"),
        ("api_version", "v2"),
        ("local_control_version", "local-v2"),
        ("version", "0.18.0"),
    ):
        with pytest.raises(web.WorkbenchIncompatible):
            web.parse_release_manifest(_manifest(**{field: value}))
    for change in (
        {"archive": "other.tar.gz"},
        {"size": 0},
        {"sha256": "A" * 64},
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

    # An explicit directory whose stamp version is only whitespace has no
    # usable version: the directory still wins, the version is unknown.
    blank = _workbench(tmp_path / "blank-version", "   ")
    unresolved = web.resolve_workbench_dir(blank, builtin, state_dir=state)
    assert unresolved.source == "--web-dir"
    assert unresolved.version is None


def test_missing_editor_or_truncated_entry_keeps_workbench_usable(tmp_path: Path) -> None:
    state = tmp_path / "state"
    builtin = _workbench(tmp_path / "builtin", "0.18.0")
    sizes = {"assets/index.js": 2, "assets/editor.js": 3}
    source = _workbench(tmp_path / "build", asset_sizes=sizes)
    (source / "assets").mkdir()
    (source / "assets/index.js").write_bytes(b"ab")
    archive = tmp_path / "web.tar.gz"
    archive.write_bytes(_tar(source))
    with pytest.raises(web.WebComponentError, match="editor.js"):
        web.install_workbench(archive, version="0.19.0", state_dir=state)

    (source / "assets/editor.js").write_bytes(b"abc")
    archive.write_bytes(_tar(source))
    active = web.install_workbench(archive, version="0.19.0", state_dir=state)
    web.select_version("0.19.0", web_dir=builtin, state_dir=state)
    assert web.resolve_workbench_dir(None, builtin, state_dir=state).source == "installed"
    for name in sizes:
        file = active / name
        old = file.read_bytes()
        if name.endswith("index.js"):
            file.write_bytes(old[:1])
        else:
            file.unlink()
        chosen = web.resolve_workbench_dir(None, builtin, state_dir=state)
        assert chosen.source == "built-in" and name in (chosen.note or "")
        assert web.read_selection_version(state) == "0.19.0"
        file.write_bytes(old)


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


def test_update_follows_the_asset_redirect_and_selects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = tmp_path / "state"
    builtin = _workbench(tmp_path / "builtin", "0.18.0")
    candidate = _workbench(tmp_path / "candidate", "0.19.0")
    _fake_github(monkeypatch, [_release("0.19.0", archive=_tar(candidate))])

    result = web.update_workbench(web_dir=builtin, state_dir=state)
    assert result["action"] == "installed"
    assert web.read_selection_version(state) == "0.19.0"
    assert (state / "web-versions" / "0.19.0" / "index.html").is_file()
    # The next start serves the installed build.
    assert (
        web.resolve_workbench_dir(None, builtin, state_dir=state).source
        == "installed"
    )


@pytest.mark.parametrize(
    ("redirect", "message"),
    [
        ("https://evil.example/{name}", "only GitHub"),
        ("http://github.com/{name}", "GitHub redirect"),
    ],
)
def test_update_refuses_an_unsafe_redirect(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    redirect: str,
    message: str,
) -> None:
    builtin = _workbench(tmp_path / "builtin", "0.18.0")
    archive = _tar(_workbench(tmp_path / "candidate", "0.19.0"))
    _fake_github(
        monkeypatch, [_release("0.19.0", archive=archive)], redirect=redirect
    )
    # Both a foreign host and a redirect the shared transport refuses reach
    # the CLI as WebComponentError, never as a traceback from another type.
    with pytest.raises(web.WebComponentError, match=message):
        web.update_workbench(web_dir=builtin, state_dir=tmp_path / "state")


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


def test_update_refuses_a_broken_install_before_downloading(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = tmp_path / "state"
    builtin = _workbench(tmp_path / "builtin", "0.18.0")
    broken = state / "web-versions" / "0.20.0"
    broken.mkdir(parents=True)
    (broken / "leftover").write_text("x", encoding="utf-8")
    # No archive is published: reaching the download would fail differently.
    _fake_github(monkeypatch, [_release("0.20.0")])

    with pytest.raises(web.WebComponentError, match="remove .* to reinstall"):
        web.update_workbench(web_dir=builtin, state_dir=state)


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
    selected = parser.parse_args(["web", "select", "0.19.0", "--web-dir", "~/web"])
    assert selected.version == "0.19.0"
    assert selected.web_dir == "~/web"
    updated = parser.parse_args(["web", "update", "--json"])
    assert updated.json is True
