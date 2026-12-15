"""The self-host installer archive: contents, manifest and verification."""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import tarfile
from pathlib import Path

from scripts.package_selfhost import (
    MANIFEST_NAME,
    PACKAGE_STEM,
    REQUIRED_FILES,
    build_archive,
    main,
    verify_archive,
)

VERSION = "9.9.9"
PREFIX = f"{PACKAGE_STEM}-{VERSION}"


def _members(archive: Path) -> dict[str, bytes]:
    with tarfile.open(archive, mode="r:gz") as tar:
        found: dict[str, bytes] = {}
        for member in tar.getmembers():
            if not member.isfile():
                continue
            extracted = tar.extractfile(member)
            assert extracted is not None
            found[member.name] = extracted.read()
        return found


def test_archive_holds_exactly_the_runtime_inputs(tmp_path: Path):
    archive = build_archive(tmp_path, version=VERSION)
    assert archive.name == f"{PREFIX}.tar.gz"
    assert verify_archive(archive) == []

    members = _members(archive)
    expected = {f"{PREFIX}/{relative}" for relative in REQUIRED_FILES}
    expected.add(f"{PREFIX}/{MANIFEST_NAME}")
    assert set(members) == expected

    manifest = json.loads(members[f"{PREFIX}/{MANIFEST_NAME}"])
    assert manifest["format"] == 1
    assert manifest["version"] == VERSION
    assert set(manifest["files"]) == set(REQUIRED_FILES)
    for relative, record in manifest["files"].items():
        assert record["sha256"] == hashlib.sha256(members[f"{PREFIX}/{relative}"]).hexdigest()
        assert len(record["mode"]) == 4
        assert isinstance(record["requires"], list)
    assert "docker" in manifest["requires"]["commands"]
    assert manifest["requires"]["python"] == ">=3.11"
    assert manifest["files"]["deploy/setup.sh"]["mode"] == "0755"


def test_archive_is_reproducible(tmp_path: Path):
    first = build_archive(tmp_path / "one", version=VERSION)
    second = build_archive(tmp_path / "two", version=VERSION)
    assert hashlib.sha256(first.read_bytes()).hexdigest() == hashlib.sha256(
        second.read_bytes()
    ).hexdigest()


def _rewrite(archive: Path, target: Path, replace: dict[str, bytes] | None = None, extra: dict[str, bytes] | None = None) -> Path:
    replace = replace or {}
    extra = extra or {}
    with tarfile.open(archive, mode="r:gz") as source:
        entries = {
            member.name: (member, source.extractfile(member).read())
            for member in source.getmembers()
            if member.isfile()
        }
    with open(target, "wb") as raw:
        with gzip.GzipFile(fileobj=raw, mode="wb", mtime=0) as compressed:
            with tarfile.open(fileobj=compressed, mode="w") as tar:
                for name, (member, data) in entries.items():
                    payload = replace.get(name, data)
                    info = tarfile.TarInfo(name)
                    info.size = len(payload)
                    info.mode = member.mode
                    info.mtime = 0
                    tar.addfile(info, io.BytesIO(payload))
                for name, payload in extra.items():
                    info = tarfile.TarInfo(name)
                    info.size = len(payload)
                    info.mode = 0o644
                    info.mtime = 0
                    tar.addfile(info, io.BytesIO(payload))
    return target


def test_verify_rejects_a_changed_file(tmp_path: Path):
    archive = build_archive(tmp_path, version=VERSION)
    tampered = _rewrite(
        archive,
        tmp_path / "tampered.tar.gz",
        replace={f"{PREFIX}/deploy/setup.sh": b"#!/bin/sh\nexit 0\n"},
    )
    problems = verify_archive(tampered)
    assert any("sha256 mismatch" in problem for problem in problems)


def test_verify_rejects_private_files(tmp_path: Path):
    archive = build_archive(tmp_path, version=VERSION)
    tampered = _rewrite(
        archive,
        tmp_path / "private.tar.gz",
        extra={f"{PREFIX}/.env": b"SECRET=1\n"},
    )
    problems = verify_archive(tampered)
    assert any("private path" in problem for problem in problems)
    assert any("unexpected archive entries" in problem for problem in problems)


def test_verify_rejects_links_and_escaping_paths(tmp_path: Path):
    archive = build_archive(tmp_path, version=VERSION)
    tampered = tmp_path / "unsafe.tar.gz"
    with tarfile.open(archive, mode="r:gz") as source:
        entries = [
            (member, source.extractfile(member).read())
            for member in source.getmembers()
            if member.isfile()
        ]
    with tarfile.open(tampered, mode="w:gz") as tar:
        for member, data in entries:
            tar.addfile(member, io.BytesIO(data))
        link = tarfile.TarInfo(f"{PREFIX}/deploy/link")
        link.type = tarfile.SYMTYPE
        link.linkname = "/etc/passwd"
        tar.addfile(link)
        escape = tarfile.TarInfo(f"{PREFIX}/../escape")
        tar.addfile(escape)
    problems = verify_archive(tampered)
    assert any("unsupported member type" in problem for problem in problems)
    assert any("unsafe member path" in problem for problem in problems)


def test_main_builds_then_verifies(tmp_path: Path, capsys):
    assert main(["--output-dir", str(tmp_path), "--version", VERSION]) == 0
    archive = tmp_path / f"{PREFIX}.tar.gz"
    assert archive.is_file()
    assert capsys.readouterr().out.strip() == str(archive)
    assert main(["--verify", str(archive)]) == 0
    assert "selfhost package ok" in capsys.readouterr().out
