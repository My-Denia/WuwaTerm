"""Core producer compatibility with the pinned, independently maintained Telegram adapter.

The adapter imports Core's application layer in-process
(`wuwaterm_telegram.core_compat`), so this is an import surface rather than an
HTTP one. Its own `verify_core_compatibility()` probe decides compatibility;
this module never restates the symbol list, because a copy here would drift away
from the check the adapter actually runs at start-up.
"""

from __future__ import annotations

import importlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
PIN_PATH = "contracts/telegram-ref.txt"
PACKAGE = "src/wuwaterm_telegram"
ENTRY_POINT = "wuwaterm_telegram.__main__"


def git_env() -> dict[str, str]:
    """Inherited Git environment can point git -C at another repository."""
    return {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}


def require_telegram(root: str | None, pin: str) -> Path:
    if not root or not re.fullmatch(r"[0-9a-f]{40}", pin):
        raise ValueError("Telegram checkout and a full pinned SHA are required")
    path = Path(root).resolve(strict=True)
    env = git_env()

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
    """Every importable module of the pinned adapter, deepest first."""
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


def test_the_pin_and_the_job_that_reads_it_are_committed():
    pin = (ROOT / PIN_PATH).read_text().strip()
    assert re.fullmatch(r"[0-9a-f]{40}", pin)
    config = json.loads((ROOT / "contracts/ci-source-epochs.json").read_bytes())
    workflow = yaml.load((ROOT / ".github/workflows/ci.yml").read_text(), Loader=yaml.BaseLoader)
    job = workflow["jobs"]["telegram-contract"]
    assert job["name"] == config["jobs"]["split_telegram"]
    read_pin = next(step for step in job["steps"] if step.get("id") == "telegram")
    assert PIN_PATH in read_pin["run"]
    contract = next(step for step in job["steps"]
                    if "tests/test_telegram_contract.py" in step.get("run", ""))
    assert contract["env"]["WUWATERM_TELEGRAM_ROOT"] == "${{ github.workspace }}/telegram"


def test_telegram_checkout_rejects_missing_wrong_and_modified_source(tmp_path):
    with pytest.raises(ValueError):
        require_telegram(None, "a" * 40)
    with pytest.raises(ValueError):
        require_telegram(str(tmp_path), "bad-pin")
    env = git_env()

    def git(*args: str) -> str:
        return subprocess.check_output(["git", "-C", str(tmp_path), *args], env=env,
                                       stderr=subprocess.PIPE).decode().strip()

    files = {"__init__.py": '"""synthetic."""\n', "core_compat.py": "PINNED = True\n"}
    git("init", "-q")
    for name, text in files.items():
        file = tmp_path / PACKAGE / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text)
    git("add", ".")
    git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "fixture")
    sha = git("rev-parse", "HEAD")
    assert require_telegram(str(tmp_path), sha) == tmp_path.resolve()
    with pytest.raises(ValueError, match="pin"):
        require_telegram(str(tmp_path), "a" * 40)
    with pytest.raises(ValueError, match="checkout root"):
        require_telegram(str(tmp_path / PACKAGE), sha)
    (tmp_path / PACKAGE / "core_compat.py").write_text("PINNED = False\n")
    with pytest.raises(ValueError, match="differs"):
        require_telegram(str(tmp_path), sha)
    (tmp_path / PACKAGE / "core_compat.py").unlink()
    with pytest.raises(ValueError, match="differs"):
        require_telegram(str(tmp_path), sha)


def test_module_names_include_the_package_init_and_nested_modules(tmp_path):
    package = tmp_path / PACKAGE
    nested = package / "nested"
    nested.mkdir(parents=True)
    for name in ("__init__.py", "bot.py"):
        (package / name).write_text("")
    for name in ("__init__.py", "job.py"):
        (nested / name).write_text("")
    assert module_names(tmp_path) == ["wuwaterm_telegram", "wuwaterm_telegram.bot",
                                      "wuwaterm_telegram.nested", "wuwaterm_telegram.nested.job"]


@pytest.mark.cross_component
def test_pinned_adapter_probe_accepts_the_current_core(pinned_adapter, telegram_root):
    compat = importlib.import_module("wuwaterm_telegram.core_compat")
    assert Path(compat.__file__).resolve() == (
        telegram_root / PACKAGE / "core_compat.py").resolve()
    compat.verify_core_compatibility()


@pytest.mark.cross_component
def test_every_pinned_adapter_module_imports_against_the_current_core(pinned_adapter):
    # `wuwaterm_telegram.__main__` runs the command when it is imported, so it is
    # exercised as a process below instead of being imported here.
    names = [name for name in module_names(pinned_adapter)
             if name not in {"wuwaterm_telegram", ENTRY_POINT}]
    assert names
    for name in names:
        importlib.import_module(name)


@pytest.mark.cross_component
def test_the_pinned_entry_point_runs_against_the_current_core(pinned_adapter):
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
    env["PYTHONPATH"] = os.pathsep.join(
        [str(pinned_adapter / "src"), env.get("PYTHONPATH", "")]).rstrip(os.pathsep)
    result = subprocess.run([sys.executable, "-m", "wuwaterm_telegram", "--help"],
                            cwd=str(pinned_adapter), env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert "usage: wuwaterm-telegram" in result.stdout
