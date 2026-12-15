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
        "api_protocol": {"version": "v1"},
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


def _pack(tmp_path: Path, platform: str = "linux-x64") -> Path:
    root = _bundle(tmp_path, platform)
    output = tmp_path / "out"
    assert (
        bundler.main(
            [
                "--bundle-dir",
                str(root),
                "--output-dir",
                str(output),
                "--platform",
                platform,
                "--version",
                VERSION,
                "--source-commit",
                SOURCE,
            ]
        )
        == 0
    )
    suffix = bundler.PLATFORMS[platform]["suffix"]
    return output / f"wuwaterm-core-{VERSION}-{platform}{suffix}"


def _web(tmp_path: Path, *, index: bool = True) -> Path:
    root = tmp_path / "web"
    (root / "assets").mkdir(parents=True, exist_ok=True)
    (root / "wasm").mkdir(exist_ok=True)
    if index:
        (root / "index.html").write_text("<!doctype html><div id=\"root\"></div>\n")
    (root / "assets" / "app.js").write_text("console.log('workbench')\n")
    (root / "wasm" / "wuwaterm_text_kernel_wasm.wasm").write_bytes(b"wasm")
    return root


def _pack_pair(tmp_path: Path, platform: str = "linux-x64") -> tuple[Path, Path]:
    root = _bundle(tmp_path, platform)
    output = tmp_path / "out"
    assert (
        bundler.main(
            [
                "--bundle-dir",
                str(root),
                "--output-dir",
                str(output),
                "--platform",
                platform,
                "--version",
                VERSION,
                "--source-commit",
                SOURCE,
                "--web-dir",
                str(_web(tmp_path)),
            ]
        )
        == 0
    )
    return (
        output / bundler.archive_name(VERSION, platform),
        output / bundler.archive_name(VERSION, platform, workbench=True),
    )


def _archive_names(archive: Path) -> set[str]:
    if archive.name.endswith(".zip"):
        with zipfile.ZipFile(archive) as handle:
            return set(handle.namelist())
    with tarfile.open(archive, "r:gz") as handle:
        return set(handle.getnames())


@pytest.mark.parametrize("platform", ["linux-x64", "windows-x64"])
def test_workbench_packing_shares_the_program_and_keeps_the_freeze_clean(
    tmp_path: Path, platform: str
) -> None:
    core, workbench = _pack_pair(tmp_path, platform)
    assert bundler.verify_archive(core) == []
    assert bundler.verify_archive(workbench) == []
    core_names = _archive_names(core)
    workbench_names = _archive_names(workbench)
    # One frozen directory: the lightweight archive is exactly the program,
    # the workbench archive adds the Web build, and neither was copied into
    # the other's source tree.
    assert core_names <= workbench_names
    assert not any(name.startswith("wuwaterm-core/web/") for name in core_names)
    assert "wuwaterm-core/web/index.html" in workbench_names
    assert "wuwaterm-core/web/wasm/wuwaterm_text_kernel_wasm.wasm" in workbench_names
    assert not (tmp_path / "bundle" / "web").exists()
    first = (
        hashlib.sha256(core.read_bytes()).hexdigest(),
        hashlib.sha256(workbench.read_bytes()).hexdigest(),
    )
    second_core, second_workbench = _pack_pair(tmp_path, platform)
    assert (
        hashlib.sha256(second_core.read_bytes()).hexdigest(),
        hashlib.sha256(second_workbench.read_bytes()).hexdigest(),
    ) == first


def test_packing_refuses_a_web_dir_without_index(tmp_path: Path) -> None:
    root = _bundle(tmp_path)
    with pytest.raises(SystemExit):
        bundler.main(
            [
                "--bundle-dir",
                str(root),
                "--output-dir",
                str(tmp_path / "out"),
                "--platform",
                "linux-x64",
                "--version",
                VERSION,
                "--source-commit",
                SOURCE,
                "--web-dir",
                str(_web(tmp_path, index=False)),
            ]
        )


def test_packing_refuses_two_web_trees(tmp_path: Path) -> None:
    root = _bundle(tmp_path)
    (root / "web").mkdir()
    (root / "web" / "index.html").write_text("already here")
    with pytest.raises(SystemExit):
        bundler.main(
            [
                "--bundle-dir",
                str(root),
                "--output-dir",
                str(tmp_path / "out"),
                "--platform",
                "linux-x64",
                "--version",
                VERSION,
                "--source-commit",
                SOURCE,
                "--web-dir",
                str(_web(tmp_path)),
            ]
        )


def test_verify_rejects_a_workbench_archive_without_the_page(tmp_path: Path) -> None:
    archive = tmp_path / f"wuwaterm-workbench-{VERSION}-linux-x64.tar.gz"
    _tar(
        archive,
        {
            "wuwaterm-core/core-manifest.json": _manifest(),
            "wuwaterm-core/wuwaterm-core": b"entry",
        },
    )
    assert any("no web/index.html" in p for p in bundler.verify_archive(archive))


def test_verify_rejects_web_assets_in_the_lightweight_archive(tmp_path: Path) -> None:
    archive = tmp_path / f"wuwaterm-core-{VERSION}-linux-x64.tar.gz"
    _tar(
        archive,
        {
            "wuwaterm-core/core-manifest.json": _manifest(),
            "wuwaterm-core/wuwaterm-core": b"entry",
            "wuwaterm-core/web/index.html": b"page",
        },
    )
    assert any("carries Web assets" in p for p in bundler.verify_archive(archive))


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
