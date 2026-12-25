#!/usr/bin/env python3
"""Smoke an installed Core wheel/sdist against its actual consumer surface.

Checks only the imports still used by real wheel consumers:
- ``WuwaTerm-Windows`` (source/CI installs): ``wuwaterm.core_cli``,
  ``wuwaterm.constants.get_source_profile``,
  ``wuwaterm.native_kernel`` (``compress_ranges``, ``require_native_module``),
  and ``wuwaterm.db`` (``SCHEMA``, ``SCHEMA_VERSION``).
- ``api`` extra (``wuwaterm-api`` / standalone Core bundle): ``wuwaterm_api.app``
  health route.
- ``build`` extra (offline dictionary build): ``wuwaterm.build_pinyin``.
"""

from __future__ import annotations

import argparse
import importlib.util
from pathlib import Path
import sqlite3
import tempfile


def _assert_retired_absent() -> None:
    assert importlib.util.find_spec("telegram") is None
    assert importlib.util.find_spec("wuwaterm.bot") is None
    assert importlib.util.find_spec("wuwaterm.telegram_html") is None
    assert importlib.util.find_spec("wuwaterm_api.web") is None


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=("core", "api", "build"), default="core")
    mode = parser.parse_args().mode
    _assert_retired_absent()

    import wuwaterm.core_cli  # noqa: F401
    from wuwaterm.constants import get_source_profile
    from wuwaterm.db import SCHEMA, SCHEMA_VERSION, initialize
    from wuwaterm.native_kernel import compress_ranges, require_native_module

    assert importlib.util.find_spec("wuwaterm.core_cli") is not None
    assert get_source_profile().name
    assert SCHEMA and SCHEMA_VERSION
    assert compress_ranges([65, 66, 67, 70]) == [(65, 67), (70, 70)]
    if importlib.util.find_spec("_wuwaterm_text_kernel") is not None:
        assert getattr(require_native_module(), "KERNEL_VERSION", None)

    if mode == "api":
        from fastapi.testclient import TestClient
        from wuwaterm_api.app import create_app
        from wuwaterm_api.settings import ApiSettings

        with tempfile.TemporaryDirectory(prefix="wuwaterm-package-smoke-") as temp:
            db_path = Path(temp) / "fixture.db"
            with sqlite3.connect(db_path) as db:
                initialize(db)
                db.commit()
            app = create_app(
                ApiSettings(db_path=db_path, device_db_path=Path(temp) / "devices.db")
            )
            with TestClient(app) as client:
                assert client.get("/healthz").status_code == 200
    elif mode == "build":
        from wuwaterm.build_pinyin import pinyin_for

        assert pinyin_for("声骸") == "shenghai"

    _assert_retired_absent()
    print(f"installed {mode} public-interface smoke passed")


if __name__ == "__main__":
    main()
