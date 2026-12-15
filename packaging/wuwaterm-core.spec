# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller ``--onedir`` specification for the standalone Core runtime.

Produces ``dist/wuwaterm-core/wuwaterm-core[.exe]``: the CLI plus the HTTP
service, the managed runtime and the native text kernel. It deliberately
carries no Qt binding and no dictionary or TextMap: a Core package is a
program, and the dictionary arrives later through ``/v1/local/data/*``, a
deployment data directory, or an offline ``build-db`` (which is why the
``build`` extra's pypinyin is collected here).

Build from the repository root:

    pyinstaller --noconfirm --clean packaging/wuwaterm-core.spec

Windows is a first-class target here, so the spec states the two things that
are easy to lose there: the console subsystem (this is a CLI that a desktop
parent supervises over pipes) and the OpenSSL DLLs the ``ssl`` extension
loads, which PyInstaller's ``_ssl`` hook normally binds but which a custom
``excludes`` list must never filter out.
"""

import importlib.util
import sys
from pathlib import Path

from PyInstaller.utils.hooks import collect_submodules, copy_metadata

ROOT = Path(SPECPATH).resolve().parent
SRC = ROOT / "src"

# Only the two package data files the runtime reads from the installed
# package. The dictionary (``.db``) and upstream TextMaps are data a user
# provides, never part of the program.
datas = [
    (str(SRC / "wuwaterm" / "cjk_words.txt"), "wuwaterm"),
    (str(SRC / "wuwaterm" / "curated_aliases.json"), "wuwaterm"),
]
try:
    # service_version() reads the installed distribution's metadata.
    datas += copy_metadata("wuwaterm")
except Exception:
    pass

hiddenimports = [
    # The kernel is imported by name through importlib, so static analysis
    # cannot see it.
    "_wuwaterm_text_kernel",
    # The TLS stack is loaded by the interpreter, not by an import statement.
    "_ssl",
    "_hashlib",
    # Uvicorn resolves its loop, HTTP and lifespan implementations by string.
    "uvicorn.logging",
    "uvicorn.loops.auto",
    "uvicorn.loops.asyncio",
    "uvicorn.protocols.http.auto",
    "uvicorn.protocols.http.h11_impl",
    "uvicorn.protocols.websockets.auto",
    "uvicorn.lifespan.on",
    "wuwaterm_api.app",
    "wuwaterm_api.cli",
    "wuwaterm_api.local",
    "wuwaterm_api.routes.local_control",
]
# pypinyin is the `build` extra, and a Core must be able to build a
# dictionary offline: db.insert_records imports wuwaterm.build_pinyin, which
# imports pypinyin. Refuse a freeze that cannot, rather than shipping a Core
# whose data path fails only at runtime.
if importlib.util.find_spec("pypinyin") is None:
    raise SystemExit(
        "wuwaterm-core.spec: pypinyin is not installed; install the "
        "`build` extra so the frozen Core can build a dictionary offline"
    )
hiddenimports += collect_submodules("pypinyin")

# No GUI toolkit is ever imported by this program. Naming the common ones as
# exclusions keeps a stray transitive import (or a developer machine that has
# them installed) from turning a Core build into a multi-hundred-megabyte one.
excludes = [
    "PySide6",
    "PyQt5",
    "PyQt6",
    "tkinter",
    "matplotlib",
    "numpy",
    "pandas",
]

a = Analysis(
    [str(SRC / "wuwaterm" / "core_cli.py")],
    pathex=[str(SRC)],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=excludes,
    noarchive=False,
)
pyz = PYZ(a.pure)

if sys.platform == "win32":
    # The ssl extension links against libssl/libcrypto; a frozen build that
    # loses them fails at bootstrap with "DLL load failed". PyInstaller's _ssl
    # hook normally collects them, so refuse the build instead of silently
    # shipping a Core that cannot speak HTTPS to a model endpoint.
    openssl = [
        binary
        for binary in a.binaries
        if Path(binary[0]).name.lower().startswith(("libssl", "libcrypto"))
    ]
    if not openssl:
        raise SystemExit(
            "wuwaterm-core.spec: the OpenSSL DLLs were not collected; "
            "refusing to build a Core without TLS"
        )

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="wuwaterm-core",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    # A CLI supervised over pipes: stdout is the readiness handshake channel,
    # so it must stay a console application on every platform.
    console=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name="wuwaterm-core",
)
