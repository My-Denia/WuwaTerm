"""The shared Web workbench archive reader used by Web release and Core."""

from __future__ import annotations

import io
import json
import tarfile

import pytest

from wuwaterm import workbench_archive as archive

STAMP = {
    "format": "wuwaterm-workbench-v1",
    "version": "0.19.0",
    "api_version": "v1",
    "local_control_version": "local-v1",
}
PROTOCOL = {"api_version": "v1", "local_control_version": "local-v1"}


def _archive_bytes(entries: list[tuple[str, bytes]]) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        for name, data in entries:
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def _valid_entries() -> list[tuple[str, bytes]]:
    return [
        ("index.html", b"<html></html>"),
        ("workbench.json", json.dumps(STAMP).encode()),
        ("wasm/wuwaterm_text_kernel_wasm.wasm", b"\x00asm\x01\x00\x00\x00"),
        ("assets/app.js", b"console.log(1)"),
    ]


def test_inspects_and_unpacks_in_one_pass(tmp_path) -> None:
    data = _archive_bytes(_valid_entries())
    stamp = archive.inspect_workbench_archive(
        io.BytesIO(data), expected_version="0.19.0", **PROTOCOL
    )
    assert stamp.version == "0.19.0"

    target = tmp_path / "out"
    archive.inspect_workbench_archive(
        io.BytesIO(data), extract_to=target, expected_version="0.19.0", **PROTOCOL
    )
    assert (target / "index.html").read_bytes() == b"<html></html>"
    assert (target / "wasm" / "wuwaterm_text_kernel_wasm.wasm").read_bytes().startswith(
        b"\x00asm"
    )
    # The same pass never overwrites an existing file.
    with pytest.raises(archive.WorkbenchArchiveError):
        archive.inspect_workbench_archive(
            io.BytesIO(data), extract_to=target, **PROTOCOL
        )


@pytest.mark.parametrize(
    ("entries", "message"),
    [
        (
            [
                ("index.html", b"x"),
                ("workbench.json", json.dumps(STAMP).encode()),
            ],
            "has no wasm/",
        ),
        (
            [
                ("workbench.json", json.dumps(STAMP).encode()),
                ("wasm/wuwaterm_text_kernel_wasm.wasm", b"\x00asm\x01\x00\x00\x00"),
            ],
            "has no index.html",
        ),
        (
            [
                ("index.html", b"x"),
                ("wasm/wuwaterm_text_kernel_wasm.wasm", b"\x00asm\x01\x00\x00\x00"),
            ],
            "has no workbench.json",
        ),
        (_valid_entries() + [("../escape", b"x")], "path traversal"),
        (_valid_entries() + [("Index.html", b"x")], "case-folding duplicate"),
        (_valid_entries() + [("a", b"x"), ("a/b", b"x")], "directory prefix"),
        (_valid_entries() + [("a/b", b"x"), ("a", b"x")], "directory prefix"),
        (_valid_entries() + [("CON", b"x")], "device name"),
        (_valid_entries() + [("ab:c", b"x")], "reserved character"),
        (_valid_entries() + [("a.", b"x")], "trailing dot"),
        (
            [
                ("index.html", b"x"),
                ("workbench.json", json.dumps(STAMP).encode()),
                ("wasm/wuwaterm_text_kernel_wasm.wasm", b"not wasm"),
            ],
            "not a WebAssembly module",
        ),
        (
            [
                ("index.html", b"x"),
                ("workbench.json", b"{}"),
                ("wasm/wuwaterm_text_kernel_wasm.wasm", b"\x00asm\x01\x00\x00\x00"),
            ],
            "workbench format",
        ),
        (
            [
                ("index.html", b"x"),
                (
                    "workbench.json",
                    json.dumps({**STAMP, "api_version": "v2"}).encode(),
                ),
                ("wasm/wuwaterm_text_kernel_wasm.wasm", b"\x00asm\x01\x00\x00\x00"),
            ],
            "API version",
        ),
    ],
)
def test_refuses_unsafe_or_incomplete_archives(entries, message) -> None:
    with pytest.raises(archive.WorkbenchArchiveError, match=message):
        archive.inspect_workbench_archive(
            io.BytesIO(_archive_bytes(entries)), **PROTOCOL
        )
