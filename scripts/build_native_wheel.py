#!/usr/bin/env python3
"""Build the optional PyO3 wheel for the Rust text kernel.

Cargo compiles ``crates/wuwaterm-text-kernel-py``; this script only assembles
the wheel (the extension plus its ``dist-info``) so the delivery chain does not
need maturin. The runtime image installs the result with ``uv pip install``.

The source commit is embedded in the extension (``SOURCE_COMMIT``) so a
delivered image can prove the wheel came from the tree it ships with.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
from pathlib import Path
import subprocess
import sys
import tomllib
import zipfile

ROOT = Path(__file__).resolve().parents[1]
DIST_NAME = "wuwaterm-text-kernel"
MODULE_NAME = "_wuwaterm_text_kernel"
# Fixed zip timestamps keep the wheel bytes reproducible across builds.
ZIP_TIME = (1980, 1, 1, 0, 0, 0)


def _workspace_version() -> str:
    with (ROOT / "crates" / "Cargo.toml").open("rb") as handle:
        return tomllib.load(handle)["workspace"]["package"]["version"]


def _target_tags(python: str) -> tuple[str, str, str, str]:
    code = (
        "import sysconfig;"
        "print(sysconfig.get_config_var('EXT_SUFFIX'));"
        "print(sysconfig.get_platform())"
    )
    out = subprocess.run(
        [python, "-c", code], check=True, capture_output=True, text=True
    ).stdout.splitlines()
    ext_suffix, platform = out[0], out[1]
    # .cpython-311-x86_64-linux-gnu.so -> cpython-311
    soabi = ext_suffix.split(".")[1]
    major_minor = soabi.split("-")[1]
    py_tag = "cp" + major_minor
    platform_tag = platform.replace("-", "_").replace(".", "_")
    return ext_suffix, py_tag, py_tag, platform_tag


def _digest(data: bytes) -> str:
    return "sha256=" + base64.urlsafe_b64encode(hashlib.sha256(data).digest()).decode().rstrip("=")


def _member(name: str, data: bytes, mode: int = 0o644) -> tuple[str, bytes, int]:
    return name, data, mode


def build(out_dir: Path, *, commit: str, python: str) -> Path:
    version = _workspace_version()
    ext_suffix, py_tag, abi_tag, platform_tag = _target_tags(python)

    env = dict(__import__("os").environ)
    env["PYO3_PYTHON"] = python
    env["WUWATERM_KERNEL_SOURCE_COMMIT"] = commit
    subprocess.run(
        [
            "cargo",
            "build",
            "--locked",
            "--release",
            "-p",
            "wuwaterm-text-kernel-py",
            "--features",
            "extension-module",
        ],
        cwd=ROOT / "crates",
        env=env,
        check=True,
    )
    shared = ROOT / "crates" / "target" / "release" / "lib_wuwaterm_text_kernel.so"
    if not shared.is_file():
        raise SystemExit(f"cargo did not produce {shared}")

    dist_info = f"wuwaterm_text_kernel-{version}.dist-info"
    metadata = (
        "Metadata-Version: 2.1\n"
        f"Name: {DIST_NAME}\n"
        f"Version: {version}\n"
        "Summary: Optional native Rust text kernel for WuwaTerm.\n"
        "License: MIT\n"
        "Requires-Python: >=3.11\n"
        "\n"
    ).encode()
    wheel = (
        "Wheel-Version: 1.0\n"
        "Generator: wuwaterm-build-native-wheel\n"
        "Root-Is-Purelib: false\n"
        f"Tag: {py_tag}-{abi_tag}-{platform_tag}\n"
        "\n"
    ).encode()

    members = [
        _member(f"{MODULE_NAME}{ext_suffix}", shared.read_bytes(), 0o755),
        _member(f"{dist_info}/METADATA", metadata),
        _member(f"{dist_info}/WHEEL", wheel),
    ]
    record_lines = [
        f"{name},{_digest(data)},{len(data)}" for name, data, _mode in members
    ]
    record_lines.append(f"{dist_info}/RECORD,,")
    members.append(
        _member(f"{dist_info}/RECORD", ("\n".join(record_lines) + "\n").encode())
    )

    out_dir.mkdir(parents=True, exist_ok=True)
    filename = f"wuwaterm_text_kernel-{version}-{py_tag}-{abi_tag}-{platform_tag}.whl"
    target = out_dir / filename
    with zipfile.ZipFile(target, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, data, mode in members:
            info = zipfile.ZipInfo(name, date_time=ZIP_TIME)
            info.external_attr = (0o100000 | mode) << 16
            archive.writestr(info, data)
    return target


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--commit", required=True)
    parser.add_argument("--python", default=sys.executable)
    args = parser.parse_args(argv)
    print(build(args.out, commit=args.commit, python=args.python))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
