"""Core producer compatibility with the pinned, independently maintained Telegram adapter.

The adapter imports Core's application layer in-process
(`wuwaterm_telegram.core_compat`), so this is an import surface rather than an
HTTP one. Its own `verify_core_compatibility()` probe decides compatibility;
this module never restates the symbol list, because a copy here would drift away
from the check the adapter actually runs at start-up.
"""

from __future__ import annotations

import importlib
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.cross_component

ROOT = Path(__file__).resolve().parents[1]
PIN_PATH = "contracts/telegram-ref.txt"
PACKAGE = "src/wuwaterm_telegram"
ENTRY_POINT = "wuwaterm_telegram.__main__"


def require_telegram(root: str | None, pin: str) -> Path:
    if not root or not re.fullmatch(r"[0-9a-f]{40}", pin):
        raise ValueError("Telegram checkout and a full pinned SHA are required")
    path = Path(root).resolve(strict=True)
    # Inherited Git environment can point git -C at another repository.
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}

    def git(*args: str) -> bytes:
        return subprocess.check_output(["git", "-C", str(path), *args], env=env,
                                       stderr=subprocess.PIPE)

    if Path(os.fsdecode(git("rev-parse", "--show-toplevel")).strip()).resolve() != path:
        raise ValueError("Telegram root must be the checkout root")
    if git("rev-parse", "--verify", "HEAD^{commit}").decode().strip() != pin:
        raise ValueError("Telegram checkout does not match the pin")
    # The pinned commit, not the working tree, names the files, so a file
    # deleted next to an intact checkout is a mismatch rather than a shorter
    # list of files that happen to agree.
    for name in os.fsdecode(git("ls-tree", "-r", "--name-only", f"{pin}:{PACKAGE}")).splitlines():
        local = path / PACKAGE / name
        if not local.is_file() or local.read_bytes() != git("show", f"{pin}:{PACKAGE}/{name}"):
            raise ValueError(f"Telegram source differs from pinned commit: {PACKAGE}/{name}")
    return path


def module_names(telegram_root: Path) -> list[str]:
    """Every importable module of the pinned adapter, sorted lexicographically."""
    names = []
    for path in sorted((telegram_root / "src").rglob("*.py")):
        parts = list(path.relative_to(telegram_root / "src").with_suffix("").parts)
        if parts[-1] == "__init__":
            parts.pop()
            if not parts:
                continue
        names.append(".".join(parts))
    return names


@pytest.fixture
def pinned_adapter(telegram_root: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Import from the pinned checkout only, then drop it from `sys.modules`."""
    monkeypatch.syspath_prepend(str(telegram_root / "src"))
    try:
        yield telegram_root
    finally:
        for name in [name for name in sys.modules
                     if name == "wuwaterm_telegram" or name.startswith("wuwaterm_telegram.")]:
            sys.modules.pop(name)


@pytest.fixture(scope="module")
def telegram_root() -> Path:
    pin = (ROOT / PIN_PATH).read_text().strip()
    return require_telegram(os.environ.get("WUWATERM_TELEGRAM_ROOT"), pin)


def test_pinned_adapter_probe_accepts_the_current_core(pinned_adapter, telegram_root):
    compat = importlib.import_module("wuwaterm_telegram.core_compat")
    assert Path(compat.__file__).resolve() == (
        telegram_root / PACKAGE / "core_compat.py").resolve()
    compat.verify_core_compatibility()


def test_every_pinned_adapter_module_imports_against_the_current_core(pinned_adapter):
    # `wuwaterm_telegram.__main__` runs the command when it is imported, so it is
    # exercised as a process below instead of being imported here.
    names = [name for name in module_names(pinned_adapter)
             if name not in {"wuwaterm_telegram", ENTRY_POINT}]
    assert names
    for name in names:
        importlib.import_module(name)


def test_the_pinned_entry_point_runs_against_the_current_core(pinned_adapter):
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
    env["PYTHONPATH"] = os.pathsep.join(
        [str(pinned_adapter / "src"), env.get("PYTHONPATH", "")]).rstrip(os.pathsep)
    result = subprocess.run([sys.executable, "-m", "wuwaterm_telegram", "--help"],
                            cwd=str(pinned_adapter), env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert "usage: wuwaterm-telegram" in result.stdout
