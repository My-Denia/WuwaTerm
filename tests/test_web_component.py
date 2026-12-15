"""The installed Web workbench store, archive checks, and the web commands."""

from __future__ import annotations

import hashlib
import io
import json
import tarfile
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from wuwaterm import web_component as web


def _tree(
    root: Path,
    *,
    version: str = "0.19.0",
    api_version: str = "v1",
    local_control_version: str = "local-v1",
    platform: str | None = None,
    wasm: bytes | None = b"\x00asm\x01\x00\x00\x00",
    index: bool = True,
) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    if index:
        (root / "index.html").write_text("<!doctype html><title>web</title>", "utf-8")
    (root / "assets").mkdir(exist_ok=True)
    (root / "assets" / "app.js").write_text("console.log('web')", "utf-8")
    metadata: dict[str, object] = {
        "format": web.WORKBENCH_FORMAT,
        "version": version,
        "api_version": api_version,
        "local_control_version": local_control_version,
    }
    if platform is not None:
        metadata["platform"] = platform
    (root / "workbench.json").write_text(json.dumps(metadata), "utf-8")
    if wasm is not None:
        (root / "wasm").mkdir(exist_ok=True)
        (root / "wasm" / "kernel.wasm").write_bytes(wasm)
    return root


def _archive(tmp_path: Path, root: Path, name: str | None = None) -> Path:
    path = tmp_path / (name or "wuwaterm-web-workbench-v0.19.0.tar.gz")
    with tarfile.open(path, "w:gz") as archive:
        for entry in sorted(root.rglob("*")):
            archive.add(entry, arcname=entry.relative_to(root).as_posix(), recursive=False)
    return path


def _archive_bytes(root: Path) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for entry in sorted(root.rglob("*")):
            archive.add(entry, arcname=entry.relative_to(root).as_posix(), recursive=False)
    return buffer.getvalue()


def _copy_with_members(
    source: Path, target: Path, extras: list[tuple[tarfile.TarInfo, bytes | None]]
) -> None:
    with tarfile.open(source, "r:gz") as src, tarfile.open(target, "w:gz") as dst:
        for member in src:
            data = src.extractfile(member) if member.isreg() else None
            dst.addfile(member, data)
        for info, data in extras:
            dst.addfile(info, io.BytesIO(data) if data is not None else None)


def _member(name: str, *, kind: bytes = tarfile.REGTYPE, linkname: str = "") -> tarfile.TarInfo:
    info = tarfile.TarInfo(name)
    info.type = kind
    info.linkname = linkname
    return info


def _manifest(
    version: str = "0.19.0",
    *,
    archive: str | None = None,
    size: int = 1234,
    sha256: str = "a" * 64,
    platform: str | None = None,
) -> bytes:
    workbench: dict[str, object] = {
        "archive": archive or web.WEB_ARCHIVE_TEMPLATE.format(version=version),
        "size": size,
        "sha256": sha256,
    }
    if platform is not None:
        workbench["platform"] = platform
    document = {
        "format": web.WEB_RELEASE_FORMAT,
        "release_tag": f"web-v{version}",
        "product_tag": f"v{version}",
        "version": version,
        "workbench": workbench,
    }
    return json.dumps(document).encode()


# --------------------------------------------------------------------------
# Protocol, versions and paths
# --------------------------------------------------------------------------


def test_versions_and_tags_are_strict() -> None:
    assert web.parse_version("0.19.0") == (0, 19, 0)
    assert web.parse_version("10.0.12") == (10, 0, 12)
    for bad in ("01.2.3", "1.2", "1.2.3-rc.1", "1.2.3.4", "", None, 3):
        assert web.parse_version(bad) is None
    assert web.stable_web_version("web-v0.19.0") == "0.19.0"
    assert web.stable_web_version("web-v0.19.0-rc.1") is None
    assert web.stable_web_version("v0.19.0") is None
    assert web.stable_web_version(None) is None


def test_workbench_metadata_is_the_protocol_statement() -> None:
    metadata = web.parse_workbench_metadata(
        {
            "format": web.WORKBENCH_FORMAT,
            "version": "0.19.0",
            "api_version": "v1",
            "local_control_version": "local-v1",
            "platform": "selfhost",
        }
    )
    assert metadata.version == "0.19.0"
    assert metadata.platform == "selfhost"

    cases = [
        ({"format": "other"}, "format"),
        ({"version": "0.19"}, "version"),
        ({"api_version": "v2"}, "API"),
        ({"local_control_version": "local-v2"}, "local control"),
        ({"platform": "windows-x64"}, "only the 'selfhost'"),
    ]
    for change, message in cases:
        document = {
            "format": web.WORKBENCH_FORMAT,
            "version": "0.19.0",
            "api_version": "v1",
            "local_control_version": "local-v1",
            **change,
        }
        with pytest.raises(web.WebComponentError, match=message):
            web.parse_workbench_metadata(document)
    with pytest.raises(web.WebComponentError, match="expected 0.20.0"):
        web.parse_workbench_metadata(
            {
                "format": web.WORKBENCH_FORMAT,
                "version": "0.19.0",
                "api_version": "v1",
                "local_control_version": "local-v1",
            },
            expected_version="0.20.0",
        )


def test_state_directory_is_beside_core_data(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_DATA_HOME", "/tmp/example-share")
    monkeypatch.setenv("LOCALAPPDATA", "/tmp/example-local")
    state = web.web_state_dir()
    if __import__("os").name == "nt":
        assert state == Path("/tmp/example-local") / "WuwaTerm"
    else:
        assert state == Path("/tmp/example-share") / "wuwaterm"


# --------------------------------------------------------------------------
# Selection and startup resolution
# --------------------------------------------------------------------------


def test_selection_round_trip_and_startup_resolution(tmp_path: Path) -> None:
    state = tmp_path / "state"
    builtin = _tree(tmp_path / "builtin", version="0.18.0")
    installed = _tree(tmp_path / "installed", version="0.19.0")
    archive = _archive(tmp_path, installed)
    web.install_workbench(archive, version="0.19.0", state_dir=state)

    # No pointer: the built-in build starts.
    assert web.read_selection_version(state) is None
    assert web.resolve_workbench_dir(None, builtin, state_dir=state).source == "built-in"

    web.write_selection_version(state, "0.19.0")
    assert web.read_selection_version(state) == "0.19.0"
    selected = web.resolve_workbench_dir(None, builtin, state_dir=state)
    assert selected.source == "installed"
    assert selected.version == "0.19.0"
    assert selected.path == state / "web-versions" / "0.19.0"

    # A pointer to something absent falls back with a note, never an error.
    web.write_selection_version(state, "0.17.0")
    missing = web.resolve_workbench_dir(None, builtin, state_dir=state)
    assert missing.source == "built-in"
    assert "unusable" in (missing.note or "")

    # An explicit directory wins and is not checked against the store.
    explicit = web.resolve_workbench_dir(installed, builtin, state_dir=state)
    assert explicit.source == "--web-dir"
    assert explicit.path == installed
    assert explicit.version == "0.19.0"


def test_resolution_never_downgrades_below_the_builtin(tmp_path: Path) -> None:
    state = tmp_path / "state"
    builtin = _tree(tmp_path / "builtin", version="0.20.0")
    installed = _tree(tmp_path / "installed", version="0.19.0")
    web.install_workbench(_archive(tmp_path, installed), version="0.19.0", state_dir=state)
    web.write_selection_version(state, "0.19.0")

    resolution = web.resolve_workbench_dir(None, builtin, state_dir=state)
    assert resolution.source == "built-in"
    assert resolution.version == "0.20.0"
    assert "not downgrading" in (resolution.note or "")


def test_select_restore_and_status(tmp_path: Path) -> None:
    state = tmp_path / "state"
    builtin = _tree(tmp_path / "builtin", version="0.18.0")
    installed = _tree(tmp_path / "installed", version="0.19.0")
    web.install_workbench(_archive(tmp_path, installed), version="0.19.0", state_dir=state)

    with pytest.raises(web.WebComponentError, match="not installed"):
        web.select_version("0.20.0", state_dir=state)
    web.select_version("0.19.0", state_dir=state)
    assert web.read_selection_version(state) == "0.19.0"

    document = web.status_document(web_dir=builtin, state_dir=state)
    assert document["active"]["source"] == "installed"
    assert document["selected"] == "0.19.0"
    assert [entry["version"] for entry in document["installed"]] == ["0.19.0"]
    assert "0.19.0 (installed)" in web.render_status(document)

    assert web.restore_builtin(state_dir=state) is True
    assert web.restore_builtin(state_dir=state) is False
    assert web.read_selection_version(state) is None
    document = web.status_document(web_dir=builtin, state_dir=state)
    assert document["active"]["source"] == "built-in"


# --------------------------------------------------------------------------
# Archive inspection and installation
# --------------------------------------------------------------------------


def test_archive_requires_entry_metadata_and_wasm(tmp_path: Path) -> None:
    for kwargs, message in (
        ({"index": False}, "index.html"),
        ({"wasm": None}, "WASM"),
    ):
        root = _tree(tmp_path / f"tree-{len(message)}", **kwargs)
        archive = _archive(tmp_path, root, name=f"missing-{len(message)}.tar.gz")
        with pytest.raises(web.WebComponentError, match=message):
            web.inspect_workbench_archive(archive)

    root = _tree(tmp_path / "bad-wasm", wasm=b"not a wasm module")
    archive = _archive(tmp_path, root, name="bad-wasm.tar.gz")
    with pytest.raises(web.WebComponentError, match="WASM module"):
        web.install_workbench(
            archive, version="0.19.0", state_dir=tmp_path / "bad-wasm-state"
        )
    assert not (tmp_path / "bad-wasm-state" / "web-versions" / "0.19.0").exists()


def test_archive_refuses_links_traversal_and_folded_duplicates(
    tmp_path: Path,
) -> None:
    root = _tree(tmp_path / "tree")
    clean = _archive(tmp_path, root)

    cases = [
        (
            _member("link", kind=tarfile.SYMTYPE, linkname="/etc/passwd"),
            None,
            "link or special",
        ),
        (_member("../escape.txt"), b"x", "escapes the root"),
        (_member("ASSETS/app.js"), b"x", "collide after folding"),
        (_member("assets/../index.html"), b"x", "escapes the root"),
    ]
    for index, (info, data, message) in enumerate(cases):
        target = tmp_path / f"hostile-{index}.tar.gz"
        _copy_with_members(clean, target, [(info, data)])
        with pytest.raises(web.WebComponentError, match=message):
            web.inspect_workbench_archive(target)


def test_archive_limits_are_enforced(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _tree(tmp_path / "tree")
    archive = _archive(tmp_path, root)

    monkeypatch.setattr(web, "MAX_ARCHIVE_FILES", 2)
    with pytest.raises(web.WebComponentError, match="more than 2 members"):
        web.inspect_workbench_archive(archive)
    monkeypatch.setattr(web, "MAX_ARCHIVE_FILES", 20_000)

    monkeypatch.setattr(web, "MAX_UNPACKED_BYTES", 10)
    with pytest.raises(web.WebComponentError, match="unpacks to more than"):
        web.inspect_workbench_archive(archive)


def test_install_is_atomic_and_keeps_older_versions(tmp_path: Path) -> None:
    state = tmp_path / "state"
    archives: dict[str, Path] = {}
    for version in ("0.19.0", "0.20.0"):
        root = _tree(tmp_path / f"tree-{version}", version=version)
        archives[version] = _archive(
            tmp_path,
            root,
            name=web.WEB_ARCHIVE_TEMPLATE.format(version=version),
        )
        target = web.install_workbench(archives[version], version=version, state_dir=state)
        assert target == state / "web-versions" / version
    assert sorted(entry.name for entry in (state / "web-versions").iterdir()) == [
        "0.19.0",
        "0.20.0",
    ]

    # Reinstalling the same version reuses the complete tree, never overwrites.
    marker = state / "web-versions" / "0.19.0" / "marker"
    marker.write_text("keep", encoding="utf-8")
    web.install_workbench(archives["0.19.0"], version="0.19.0", state_dir=state)
    assert marker.read_text(encoding="utf-8") == "keep"

    # An existing but unusable directory is refused, not deleted.
    broken = state / "web-versions" / "0.21.0"
    broken.mkdir()
    (broken / "leftover").write_text("x", encoding="utf-8")
    root = _tree(tmp_path / "tree-0.21.0", version="0.21.0")
    archive = _archive(
        tmp_path, root, name=web.WEB_ARCHIVE_TEMPLATE.format(version="0.21.0")
    )
    with pytest.raises(web.WebComponentError, match="remove .* to reinstall"):
        web.install_workbench(archive, version="0.21.0", state_dir=state)
    assert (broken / "leftover").is_file()


# --------------------------------------------------------------------------
# Release documents
# --------------------------------------------------------------------------


def test_release_manifest_validation() -> None:
    manifest = web.parse_release_manifest(_manifest(), expected_version="0.19.0")
    assert manifest.version == "0.19.0"
    assert manifest.workbench.archive == "wuwaterm-web-workbench-v0.19.0.tar.gz"
    assert manifest.workbench.size == 1234
    assert manifest.workbench.platform is None

    cases = [
        ({"archive": "wuwaterm-web-workbench-v0.19.0.zip"}, "expected"),
        ({"size": True}, "size"),
        ({"size": 0}, "size"),
        ({"sha256": "A" * 64}, "SHA-256"),
        ({"platform": "windows-x64"}, "selfhost"),
    ]
    for change, message in cases:
        with pytest.raises(web.WebComponentError, match=message):
            web.parse_release_manifest(_manifest(**change))
    with pytest.raises(web.WebComponentError, match="expected 0.20.0"):
        web.parse_release_manifest(_manifest(), expected_version="0.20.0")
    with pytest.raises(web.WebComponentError, match="unknown format"):
        document = json.loads(_manifest())
        document["format"] = "other"
        web.parse_release_manifest(json.dumps(document).encode())


def test_sums_parsing() -> None:
    digest = "a" * 64
    assert web.parse_sums(f"{digest}  one.tar.gz\n".encode()) == {"one.tar.gz": digest}
    for bad in (
        b"",
        b"not a digest  file\n",
        f"{'a' * 64}  same\n{'b' * 64}  same\n".encode(),
        f"{'a' * 64}\n".encode(),
    ):
        if bad == b"":
            assert web.parse_sums(bad) == {}
            continue
        with pytest.raises(web.WebComponentError):
            web.parse_sums(bad)


def test_github_urls_stay_on_github_and_https() -> None:
    for good in (
        "https://api.github.com/repos/My-Denia/WuwaTerm/releases",
        "https://github.com/My-Denia/WuwaTerm/releases/download/web-v0.19.0/x.tar.gz",
        "https://objects.githubusercontent.com/some/path",
    ):
        assert web._validate_github_url(good) == good
    for bad in (
        "http://github.com/x",
        "https://evil.example/x",
        "https://github.com.evil.example/x",
        "https://user:secret@github.com/x",
        "https://github.com:8443/x",
        "https://github.com/a/../b",
    ):
        with pytest.raises(web.WebComponentError):
            web._validate_github_url(bad)


# --------------------------------------------------------------------------
# GitHub-backed check and update, over a fake transport
# --------------------------------------------------------------------------


class _FakeReleases:
    """A tiny GitHub release host: two pages, one installable Web release."""

    API = "https://api.github.com/repos/My-Denia/WuwaTerm/releases"

    def __init__(self, tmp_path: Path) -> None:
        self.version = "0.19.0"
        self.tag = f"web-v{self.version}"
        self.base = (
            f"https://github.com/My-Denia/WuwaTerm/releases/download/{self.tag}"
        )
        root = _tree(tmp_path / "release-web", version=self.version)
        self.archive_bytes = _archive_bytes(root)
        self.archive_name = web.WEB_ARCHIVE_TEMPLATE.format(version=self.version)
        self.manifest_bytes = _manifest(
            self.version,
            size=len(self.archive_bytes),
            sha256=hashlib.sha256(self.archive_bytes).hexdigest(),
        )
        self.sums_bytes = (
            f"{hashlib.sha256(self.manifest_bytes).hexdigest()}  {web.WEB_MANIFEST_NAME}\n"
            f"{hashlib.sha256(self.archive_bytes).hexdigest()}  {self.archive_name}\n"
        ).encode()
        self.assets = [
            {
                "name": web.WEB_MANIFEST_NAME,
                "size": len(self.manifest_bytes),
                "browser_download_url": f"{self.base}/{web.WEB_MANIFEST_NAME}",
            },
            {
                "name": web.WEB_SUMS_NAME,
                "size": len(self.sums_bytes),
                "browser_download_url": f"{self.base}/{web.WEB_SUMS_NAME}",
            },
            {
                "name": self.archive_name,
                "size": len(self.archive_bytes),
                "browser_download_url": f"{self.base}/{self.archive_name}",
            },
        ]
        self.pages = {
            1: [
                {
                    "tag_name": "web-v0.20.0",
                    "draft": False,
                    "prerelease": False,
                    "assets": [],
                },
                {
                    "tag_name": self.tag,
                    "draft": False,
                    "prerelease": False,
                    "assets": self.assets,
                },
            ],
            2: [],
        }
        self.serve_archive = True
        self.archive_requests = 0

    def handler(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.startswith(self.API):
            page = int(parse_qs(urlsplit(url).query)["page"][0])
            return httpx.Response(200, json=self.pages.get(page, []))
        if url == f"{self.base}/{web.WEB_MANIFEST_NAME}":
            return httpx.Response(200, content=self.manifest_bytes)
        if url == f"{self.base}/{web.WEB_SUMS_NAME}":
            return httpx.Response(200, content=self.sums_bytes)
        if url == f"{self.base}/{self.archive_name}":
            self.archive_requests += 1
            if not self.serve_archive:
                return httpx.Response(500)
            return httpx.Response(
                302,
                headers={
                    "location": f"https://objects.githubusercontent.com/{self.archive_name}"
                },
            )
        if url == f"https://objects.githubusercontent.com/{self.archive_name}":
            if not self.serve_archive:
                return httpx.Response(500)
            return httpx.Response(200, content=self.archive_bytes)
        return httpx.Response(404)

    def client(self) -> httpx.Client:
        return httpx.Client(
            transport=httpx.MockTransport(self.handler),
            headers={"User-Agent": "test"},
        )


def _fake_host(
    monkeypatch: pytest.MonkeyPatch, fake: _FakeReleases
) -> None:
    monkeypatch.setattr(web, "RELEASES_PER_PAGE", 2)
    monkeypatch.setattr(web, "_github_client", fake.client)


def test_check_and_update_over_github(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = tmp_path / "state"
    builtin = _tree(tmp_path / "builtin", version="0.18.0")
    fake = _FakeReleases(tmp_path)
    _fake_host(monkeypatch, fake)

    checked = web.check_update(web_dir=builtin, state_dir=state)
    assert checked["available"] == "0.19.0"
    assert checked["current"] == "0.18.0"
    assert fake.archive_requests == 0

    updated = web.update_workbench(web_dir=builtin, state_dir=state)
    assert updated["action"] == "installed"
    assert updated["version"] == "0.19.0"
    assert web.read_selection_version(state) == "0.19.0"
    assert (state / "web-versions" / "0.19.0" / "index.html").is_file()
    assert fake.archive_requests == 1

    # Without a pointer the already installed build is selected, not fetched.
    web.clear_selection(state)
    fake.serve_archive = False
    again = web.update_workbench(web_dir=builtin, state_dir=state)
    assert again["action"] == "selected"
    assert fake.archive_requests == 1

    # With every release at or below the floor, nothing is probed.
    fake.pages = {1: [{"tag_name": fake.tag, "draft": False, "prerelease": False, "assets": []}]}
    up_to_date = web.update_workbench(web_dir=builtin, state_dir=state)
    assert up_to_date["action"] == "up-to-date"


def test_check_reports_github_rate_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = tmp_path / "state"
    builtin = _tree(tmp_path / "builtin", version="0.18.0")

    def rate_limited(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            403,
            headers={"x-ratelimit-remaining": "0", "x-ratelimit-reset": "1700000000"},
        )

    monkeypatch.setattr(
        web,
        "_github_client",
        lambda: httpx.Client(transport=httpx.MockTransport(rate_limited)),
    )
    with pytest.raises(web.WebComponentError, match="rate limit"):
        web.check_update(web_dir=builtin, state_dir=state)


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
