"""Core producer compatibility with the pinned, independently maintained Telegram adapter.

The adapter talks to Core over `/v1` only. Its HTTP client, from the pinned
revision, runs here against the real routes of this source tree with only the
model faked, so a request field Core stops reading or a response field it renames
fails in the Core change that does it. The adapter's own CI runs against a
released Core and cannot see an unreleased one.
"""

from __future__ import annotations

import importlib
import os
import re
import subprocess
import sys
from pathlib import Path

import httpx
import pytest

from wuwaterm.sentence import SentenceTranslator
from wuwaterm_api.app import create_app
from wuwaterm_api.auth import DeviceStore

from tests._product_test_helpers import ScriptedLlm, clear_llm_env, enable_llm_env
from tests.conftest import build_settings, run
from tests.test_api import issue_device

pytestmark = pytest.mark.cross_component

ROOT = Path(__file__).resolve().parents[1]
PIN_PATH = "contracts/telegram-ref.txt"
PACKAGE = "src/wuwaterm_telegram"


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


@pytest.fixture(scope="module")
def telegram_root() -> Path:
    pin = (ROOT / PIN_PATH).read_text().strip()
    return require_telegram(os.environ.get("WUWATERM_TELEGRAM_ROOT"), pin)


@pytest.fixture
def adapter(telegram_root: Path, monkeypatch: pytest.MonkeyPatch):
    """The pinned adapter's modules, dropped from `sys.modules` afterwards."""
    monkeypatch.syspath_prepend(str(telegram_root / "src"))
    try:
        module = importlib.import_module("wuwaterm_telegram.core_backend")
        assert Path(module.__file__).resolve() == (
            telegram_root / PACKAGE / "core_backend.py").resolve()
        yield module
    finally:
        for name in [name for name in sys.modules
                     if name == "wuwaterm_telegram" or name.startswith("wuwaterm_telegram.")]:
            sys.modules.pop(name)


def client_for(adapter, tmp_path: Path, db_path: Path):
    """The adapter's client on this tree's routes; the model repeats its input."""
    settings = build_settings(tmp_path, db_path, max_body_bytes=65536)
    store = DeviceStore(settings.device_db_path)
    store.initialize()
    _, token = issue_device(store, "telegram")
    echo = ScriptedLlm(responder=lambda _, body, i: body["messages"][-1]["content"])
    app = create_app(
        settings, device_store=store,
        translator=SentenceTranslator(db_path, llm_transport=httpx.MockTransport(echo)),
    )
    return adapter.HttpCoreBackend(
        "https://core.invalid", api_token=token,
        transport=httpx.ASGITransport(app=app),
    )


def test_the_adapter_reads_translations_from_this_core(
    adapter, tmp_path, sample_db, monkeypatch
):
    enable_llm_env(monkeypatch)
    limit = importlib.import_module("wuwaterm_telegram.document").LLM_INPUT_CHAR_LIMIT

    async def scenario():
        client = client_for(adapter, tmp_path, sample_db)
        try:
            return (
                await client.translate_text("不存在词条"),
                await client.translate_text("测" * limit, to_chinese=False),
                await client.translate_text(
                    "今天天气很好。", html="<b>今天</b>天气很好。", to_chinese=False),
                await client.lookup_exact("今汐"),
                await client.term_review("今汐登场。", "Jinhsi appears.", "en"),
                await client.term_review("今汐登场。", "Someone appears.", "en"),
                # A term with two official names, both used; then a paragraph
                # the target does not have.
                await client.term_review(
                    "巧手烹调很好。", "Life Skill or Skillful Cooking.", "en"),
                await client.term_review("今汐登场。\n\n守岸人也在。", "Jinhsi appears.", "en"),
            )
        finally:
            await client.aclose()

    short, longest, formatted, term, review, untranslated, both, unpaired = run(scenario())
    assert (short.kind, short.error_code, short.to_chinese) == ("llm", None, False)
    assert short.dictionary_miss is True
    # The adapter's own copy of the single-request limit still fits.
    assert (longest.kind, longest.error_code) == ("llm", None)
    assert (formatted.error_code, formatted.markup_used) == (None, True)
    assert "<b>" in formatted.text
    assert term == "Jinhsi"
    assert review.verified == 1
    # The adapter skips verified terms, so only the others show what it reads.
    (missing,) = untranslated.findings
    assert missing.source_span.text == "今汐"
    assert ("今汐", "Jinhsi") in missing.candidates
    (two_names,) = both.findings
    assert two_names.target_span.text in ("Life Skill", "Skillful Cooking")
    assert [item.reason for item in unpaired.findings] == ["no_target_region"] * 2


def test_the_adapter_gets_a_dictionary_answer_without_a_model(
    adapter, tmp_path, sample_db, monkeypatch
):
    clear_llm_env(monkeypatch)

    async def scenario():
        client = client_for(adapter, tmp_path, sample_db)
        try:
            return await client.translate_text(
                "今汐登场。", to_chinese=False, allow_dictionary_fallback=True)
        finally:
            await client.aclose()

    outcome = run(scenario())
    assert (outcome.kind, outcome.error_code) == ("dictionary_fallback", None)
    assert "Jinhsi" in outcome.text
