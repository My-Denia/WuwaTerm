"""Tests for scripts/build_core_bundle.py packing and archive verification."""

from __future__ import annotations

import hashlib
import io
import json
import tarfile
import zipfile
from pathlib import Path

import pytest

from scripts import build_core_bundle as bundler

SOURCE = "a" * 40
VERSION = "0.29.0"


def _manifest(platform: str = "linux-x64", **overrides) -> bytes:
    document = {
        "format": bundler.FORMAT,
        "version": VERSION,
        "source_commit": SOURCE,
        "platform": platform,
        "entrypoint": bundler.PLATFORMS[platform]["entrypoint"],
        "api_protocol": {"version": "v1", "local_control_version": "local-v1"},
        "data_contract": {"terms_schema_version": 3},
    }
    document.update(overrides)
    return json.dumps(document).encode()


def _bundle(tmp_path: Path, platform: str = "linux-x64") -> Path:
    root = tmp_path / "bundle"
    (root / "_internal").mkdir(parents=True, exist_ok=True)
    entry = root / bundler.PLATFORMS[platform]["entrypoint"]
    entry.write_text("#!/bin/sh\nexit 0\n")
    entry.chmod(0o755)
    (root / "_internal" / "libx.so").write_bytes(b"library")
    return root


def _pack_args(
    tmp_path: Path,
    platform: str = "linux-x64",
    *,
    web: Path | None = None,
    require_web: bool = False,
) -> list[str]:
    _bundle(tmp_path, platform)
    arguments = [
        "--bundle-dir",
        str(tmp_path / "bundle"),
        "--output-dir",
        str(tmp_path / "out"),
        "--platform",
        platform,
        "--version",
        VERSION,
        "--source-commit",
        SOURCE,
    ]
    if web is not None:
        arguments += ["--web-dir", str(web)]
    if require_web:
        arguments.append("--require-web")
    return arguments


def _pack(tmp_path: Path, platform: str = "linux-x64") -> Path:
    assert bundler.main(_pack_args(tmp_path, platform)) == 0
    suffix = bundler.PLATFORMS[platform]["suffix"]
    return tmp_path / "out" / f"wuwaterm-core-{VERSION}-{platform}{suffix}"


STAMP = {
    "format": bundler.WORKBENCH_FORMAT,
    "version": "0.18.0",
    "api_version": "v1",
    "local_control_version": "local-v1",
}


def _stamp(**overrides) -> bytes:
    document = dict(STAMP)
    document.update(overrides)
    return json.dumps(document).encode()


def _web(
    tmp_path: Path, *, index: bool = True, with_stamp: bool = True
) -> Path:
    root = tmp_path / "web"
    (root / "assets").mkdir(parents=True, exist_ok=True)
    if index:
        (root / "index.html").write_text("<!doctype html><div id=\"root\"></div>\n")
    if with_stamp:
        (root / "workbench.json").write_bytes(_stamp())
    (root / "assets" / "app.js").write_text("console.log('workbench')\n")
    kernel = root / bundler.WORKBENCH_WASM
    kernel.parent.mkdir(parents=True, exist_ok=True)
    kernel.write_bytes(b"wasm")
    return root


def _pack_web(tmp_path: Path, platform: str = "linux-x64") -> Path:
    assert bundler.main(_pack_args(tmp_path, platform, web=_web(tmp_path))) == 0
    return tmp_path / "out" / bundler.archive_name(VERSION, platform)


def _archive_names(archive: Path) -> set[str]:
    if archive.name.endswith(".zip"):
        with zipfile.ZipFile(archive) as handle:
            return set(handle.namelist())
    with tarfile.open(archive, "r:gz") as handle:
        return set(handle.getnames())


@pytest.mark.parametrize("platform", ["linux-x64", "windows-x64"])
def test_web_assets_join_the_single_archive_and_keep_the_freeze_clean(
    tmp_path: Path, platform: str
) -> None:
    archive = _pack_web(tmp_path, platform)
    assert archive.name == f"wuwaterm-core-{VERSION}-{platform}{bundler.PLATFORMS[platform]['suffix']}"
    assert bundler.verify_archive(archive) == []
    names = _archive_names(archive)
    assert "wuwaterm-core/web/index.html" in names
    assert "wuwaterm-core/web/wasm/wuwaterm_text_kernel_wasm.wasm" in names
    # The Web tree was read where it lives, never copied into the frozen one.
    assert not (tmp_path / "bundle" / "web").exists()
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    assert hashlib.sha256(_pack_web(tmp_path, platform).read_bytes()).hexdigest() == digest


def test_packing_refuses_a_web_dir_without_index(tmp_path: Path) -> None:
    with pytest.raises(SystemExit, match="no index.html"):
        bundler.main(_pack_args(tmp_path, web=_web(tmp_path, index=False)))


def test_packing_refuses_an_unusable_web_workbench(tmp_path: Path) -> None:
    with pytest.raises(SystemExit, match="no workbench.json"):
        bundler.main(_pack_args(tmp_path, web=_web(tmp_path, with_stamp=False)))


@pytest.mark.parametrize(
    ("overrides", "fragment"),
    [
        ({"index.html": None}, "no index.html"),
        ({"workbench.json": None}, "no workbench.json"),
        ({bundler.WORKBENCH_WASM: None}, f"no {bundler.WORKBENCH_WASM}"),
        ({"workbench.json": b"{not json"}, "not valid JSON"),
        ({"workbench.json": b"[]"}, "not a JSON object"),
        ({"workbench.json": _stamp(format="other")}, "format is not"),
        ({"workbench.json": _stamp(version="   ")}, "has no version"),
        ({"workbench.json": _stamp(api_version="v2")}, "api_version"),
        (
            {"workbench.json": _stamp(local_control_version="local-v2")},
            "local_control_version",
        ),
    ],
)
def test_workbench_problems_checks_the_stamp(
    overrides: dict[str, bytes | None], fragment: str
) -> None:
    members = _workbench_members(**overrides)
    problems = bundler.workbench_problems(
        members,
        members.__getitem__,
        {"version": "v1", "local_control_version": "local-v1"},
    )
    assert any(fragment in problem for problem in problems), problems


def test_workbench_problems_does_not_accept_a_field_missing_on_both_sides() -> None:
    members = _workbench_members(
        **{"workbench.json": _stamp(api_version=None, local_control_version=None)}
    )
    problems = bundler.workbench_problems(members, members.__getitem__, {})
    assert any("api_version" in problem for problem in problems), problems
    assert any("local_control_version" in problem for problem in problems), problems


def test_workbench_problems_reports_an_unreadable_stamp() -> None:
    def read(name: str) -> bytes:
        raise OSError(13, "Permission denied")

    problems = bundler.workbench_problems(
        {"index.html", "workbench.json", bundler.WORKBENCH_WASM},
        read,
        {"version": "v1", "local_control_version": "local-v1"},
    )
    assert any("unreadable" in problem for problem in problems), problems


def _workbench_members(**overrides: bytes | None) -> dict[str, bytes]:
    members: dict[str, bytes | None] = {
        "index.html": b"<html></html>",
        "workbench.json": _stamp(),
        bundler.WORKBENCH_WASM: b"wasm",
    }
    members.update(overrides)
    return {name: value for name, value in members.items() if value is not None}


@pytest.mark.parametrize("directory", [False, True])
def test_packing_refuses_a_symlink_in_the_web_tree(
    tmp_path: Path, directory: bool
) -> None:
    web = _web(tmp_path)
    if directory:
        outside = tmp_path / "outside-dir"
        outside.mkdir()
        (outside / "hidden.js").write_text("outside")
        link = web / "linked"
    else:
        outside = tmp_path / "outside.js"
        outside.write_text("outside")
        link = web / "assets" / "linked.js"
    try:
        link.symlink_to(outside, target_is_directory=directory)
    except OSError:
        pytest.skip("this host cannot create a symlink")
    with pytest.raises(SystemExit, match="symlink"):
        bundler.main(_pack_args(tmp_path, web=web))


def test_packing_refuses_two_web_trees(tmp_path: Path) -> None:
    root = _bundle(tmp_path)
    (root / "web").mkdir()
    (root / "web" / "index.html").write_text("already here")
    with pytest.raises(SystemExit, match="two Web trees"):
        bundler.main(_pack_args(tmp_path, web=_web(tmp_path)))


def test_verify_rejects_web_assets_without_the_page(tmp_path: Path) -> None:
    archive = tmp_path / f"wuwaterm-core-{VERSION}-linux-x64.tar.gz"
    _tar(
        archive,
        {
            "wuwaterm-core/core-manifest.json": _manifest(),
            "wuwaterm-core/wuwaterm-core": b"entry",
            "wuwaterm-core/web/workbench.json": _stamp(),
            f"wuwaterm-core/web/{bundler.WORKBENCH_WASM}": b"wasm",
        },
    )
    assert any("no index.html" in p for p in bundler.verify_archive(archive))


def test_require_web_without_a_web_dir_is_refused_before_writing(
    tmp_path: Path,
) -> None:
    with pytest.raises(SystemExit):
        bundler.main(_pack_args(tmp_path, require_web=True))
    assert not (tmp_path / "out").exists()


def test_verify_accepts_require_web_without_a_web_dir(tmp_path: Path) -> None:
    assert bundler.main(["--verify", str(_pack_web(tmp_path)), "--require-web"]) == 0


def test_verify_require_web_accepts_a_stamped_workbench(tmp_path: Path) -> None:
    assert bundler.verify_archive(_pack_web(tmp_path), require_web=True) == []


def test_verify_require_web_refuses_a_cli_only_archive(tmp_path: Path) -> None:
    archive = _pack(tmp_path)
    assert bundler.verify_archive(archive) == []
    assert any(
        "no web/" in problem
        for problem in bundler.verify_archive(archive, require_web=True)
    )


def _tar(
    path: Path, entries: dict[str, bytes], modes: dict[str, int] | None = None
) -> None:
    with tarfile.open(path, "w:gz") as handle:
        for name, data in entries.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = (modes or {}).get(name, 0o644)
            handle.addfile(info, io.BytesIO(data))


@pytest.mark.parametrize("platform", ["linux-x64", "windows-x64"])
def test_packing_is_deterministic_and_verifies(tmp_path: Path, platform: str) -> None:
    first = _pack(tmp_path, platform)
    digest = hashlib.sha256(first.read_bytes()).hexdigest()
    second = _pack(tmp_path, platform)
    assert hashlib.sha256(second.read_bytes()).hexdigest() == digest
    assert bundler.verify_archive(first) == []
    manifest = json.loads((tmp_path / "out" / "core-manifest.json").read_text())
    assert manifest["platform"] == platform
    assert manifest["entrypoint"] == bundler.PLATFORMS[platform]["entrypoint"]
    assert manifest["source_commit"] == SOURCE


def test_verify_rejects_a_tampered_archive(tmp_path: Path) -> None:
    archive = _pack(tmp_path)
    archive.write_bytes(archive.read_bytes() + b"tamper")
    assert "sha256 sidecar does not match the archive" in bundler.verify_archive(archive)


def test_verify_rejects_a_missing_sidecar(tmp_path: Path) -> None:
    archive = _pack(tmp_path)
    archive.with_name(archive.name + ".sha256").unlink()
    assert "sha256 sidecar is missing" in bundler.verify_archive(archive)


@pytest.mark.parametrize(
    ("name", "fragment"),
    [
        ("", "empty member path"),
        (".", "empty member path"),
        ("/evil", "absolute member path"),
        ("\\evil", "absolute member path"),
        ("C:\\evil", "drive-qualified member path"),
        ("../evil", "path traversal"),
        ("wuwaterm-core/../evil", "path traversal"),
        ("wuwaterm-core\\..\\evil", "path traversal"),
        ("wuwaterm-core/../../etc/passwd", "path traversal"),
        ("other/file", f"outside {bundler.ARCHIVE_ROOT}/"),
        ("wuwaterm-core/_internal/libx.so", None),
    ],
)
def test_member_paths_are_normalized(name: str, fragment: str | None) -> None:
    problems = bundler._member_path_problems(name)
    if fragment is None:
        assert problems == []
    else:
        assert any(fragment in problem for problem in problems), problems


def test_verify_rejects_a_traversal_member(tmp_path: Path) -> None:
    archive = tmp_path / "bundle.tar.gz"
    _tar(
        archive,
        {
            "wuwaterm-core/core-manifest.json": _manifest(),
            "wuwaterm-core/wuwaterm-core": b"entry",
            "wuwaterm-core/../../evil": b"escaped",
        },
    )
    assert any("path traversal" in p for p in bundler.verify_archive(archive))


def _tar_with_directory(path: Path, directory: str) -> None:
    with tarfile.open(path, "w:gz") as handle:
        for name, data in (
            ("wuwaterm-core/core-manifest.json", _manifest()),
            ("wuwaterm-core/wuwaterm-core", b"entry"),
        ):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            handle.addfile(info, io.BytesIO(data))
        info = tarfile.TarInfo(directory)
        info.type = tarfile.DIRTYPE
        handle.addfile(info)


def test_verify_rejects_a_traversal_directory_entry(tmp_path: Path) -> None:
    """A directory entry is checked before it is skipped."""
    archive = tmp_path / "bundle.tar.gz"
    _tar_with_directory(archive, "../escape/")
    assert any("path traversal" in p for p in bundler.verify_archive(archive))


def test_verify_rejects_a_traversal_zip_directory_entry(tmp_path: Path) -> None:
    archive = tmp_path / "bundle.zip"
    with zipfile.ZipFile(archive, "w") as handle:
        handle.writestr("wuwaterm-core/core-manifest.json", _manifest("windows-x64"))
        handle.writestr("../escape/", b"")
    assert any("path traversal" in p for p in bundler.verify_archive(archive))


def test_verify_rejects_a_tar_symlink(tmp_path: Path) -> None:
    archive = tmp_path / "bundle.tar.gz"
    with tarfile.open(archive, "w:gz") as handle:
        data = _manifest()
        info = tarfile.TarInfo("wuwaterm-core/core-manifest.json")
        info.size = len(data)
        handle.addfile(info, io.BytesIO(data))
        link = tarfile.TarInfo("wuwaterm-core/link")
        link.type = tarfile.SYMTYPE
        link.linkname = "/etc/passwd"
        handle.addfile(link)
    assert any("unsupported member type" in p for p in bundler.verify_archive(archive))


def test_verify_rejects_a_zip_symlink(tmp_path: Path) -> None:
    archive = tmp_path / "bundle.zip"
    with zipfile.ZipFile(archive, "w") as handle:
        handle.writestr("wuwaterm-core/core-manifest.json", _manifest("windows-x64"))
        info = zipfile.ZipInfo("wuwaterm-core/link")
        info.external_attr = 0o120777 << 16
        handle.writestr(info, "/etc/passwd")
    assert any("unsupported member type" in p for p in bundler.verify_archive(archive))


def test_verify_rejects_a_broken_manifest(tmp_path: Path) -> None:
    archive = tmp_path / "bundle.tar.gz"
    _tar(
        archive,
        {
            "wuwaterm-core/core-manifest.json": b"{not json",
            "wuwaterm-core/wuwaterm-core": b"entry",
        },
    )
    assert bundler.verify_archive(archive) == ["sha256 sidecar is missing", "core-manifest.json is not valid JSON"]


@pytest.mark.parametrize(("mode", "executable"), [(0o644, False), (0o755, True)])
def test_verify_checks_the_linux_entrypoint_mode(
    tmp_path: Path, mode: int, executable: bool
) -> None:
    archive = tmp_path / "bundle.tar.gz"
    _tar(
        archive,
        {
            "wuwaterm-core/core-manifest.json": _manifest(),
            "wuwaterm-core/wuwaterm-core": b"entry",
        },
        modes={"wuwaterm-core/wuwaterm-core": mode},
    )
    problems = bundler.verify_archive(archive)
    assert any("not executable" in p for p in problems) == (not executable), problems


def test_workbench_smoke_env_isolates_host_data_directories(tmp_path: Path) -> None:
    from scripts import core_bundle_smoke

    env = core_bundle_smoke._smoke_env(
        tmp_path,
        base={
            "LOCALAPPDATA": "/host/local",
            "XDG_DATA_HOME": "/host/xdg",
            "PATH": "/bin",
        },
    )
    assert env["PATH"] == "/bin"
    for name in ("LOCALAPPDATA", "XDG_DATA_HOME"):
        isolated = Path(env[name])
        assert isolated.is_absolute()
        assert isolated.is_relative_to(tmp_path)
        assert isolated.is_dir()
