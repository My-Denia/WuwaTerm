"""Shared fixtures, transports, and DB builders for product unit tests."""

from __future__ import annotations

import json
import subprocess
import sys
from collections.abc import Callable, Iterable, Sequence
from pathlib import Path
from typing import Any

import httpx

from wuwaterm.constants import SOURCE_PROFILES
from wuwaterm.db import connect, initialize, insert_records
from wuwaterm.models import TermRecord

DEFAULT_LLM_BASE_URL = "http://127.0.0.1:4000/v1"
DEFAULT_LLM_API_KEY = "test-key"
DEFAULT_LLM_MODEL = "test-model"
DEFAULT_LLM_ENV_VARS = (
    "WUWATERM_OPENAI_BASE_URL",
    "OPENAI_BASE_URL",
    "WUWATERM_OPENAI_API_KEY",
    "OPENAI_API_KEY",
    "WUWATERM_OPENAI_MODEL",
    "WUWATERM_SEMANTIC_REVIEW_MODEL",
)


def pin_version_fields() -> tuple[str, str, str]:
    """Game version, resource version and changelist of the active source pin."""
    pin = SOURCE_PROFILES["arikatsu"]
    return (
        pin.expected_game_version,
        pin.expected_resource_version,
        pin.expected_changelist,
    )


def pin_readme() -> bytes:
    """Upstream root README stating the active source pin's version fields."""
    game, resource, changelist = pin_version_fields()
    return (
        f"# WW_Data\n\n> Game Version: {game}</br>\n"
        f"> Resource Version: {resource}</br>\n> Changelist: {changelist}\n"
    ).encode("utf-8")


def enable_llm_env(
    monkeypatch: Any,
    *,
    base_url: str = DEFAULT_LLM_BASE_URL,
    api_key: str = DEFAULT_LLM_API_KEY,
    model: str = DEFAULT_LLM_MODEL,
    semantic_enabled: bool | None = None,
) -> None:
    monkeypatch.setenv("WUWATERM_OPENAI_BASE_URL", base_url)
    monkeypatch.setenv("WUWATERM_OPENAI_API_KEY", api_key)
    monkeypatch.setenv("WUWATERM_OPENAI_MODEL", model)
    monkeypatch.delenv("WUWATERM_SEMANTIC_REVIEW_MODEL", raising=False)
    if semantic_enabled is True:
        monkeypatch.setenv("WUWATERM_SEMANTIC_REVIEW_ENABLED", "1")
    elif semantic_enabled is False:
        monkeypatch.delenv("WUWATERM_SEMANTIC_REVIEW_ENABLED", raising=False)


def clear_llm_env(monkeypatch: Any, *, extra: Iterable[str] = ()) -> None:
    for name in (*DEFAULT_LLM_ENV_VARS, *extra):
        monkeypatch.delenv(name, raising=False)


def make_terms_db(
    db_path: Path,
    records: Sequence[TermRecord],
    *,
    metadata: Sequence[tuple[str, str]] = (
        ("schema_version", "2"),
        ("source_commit", "test-commit"),
    ),
) -> Path:
    with connect(db_path) as conn:
        initialize(conn)
        if metadata:
            conn.executemany(
                "INSERT INTO metadata(key, value) VALUES (?, ?)", metadata
            )
        if records:
            insert_records(conn, records)
        conn.commit()
    return db_path


def add_terms(
    db_path: Path,
    records: Sequence[TermRecord],
    *,
    clear: bool = False,
) -> Path:
    with connect(db_path) as conn:
        if clear:
            conn.execute("DELETE FROM terms")
        if records:
            insert_records(conn, records)
        conn.commit()
    return db_path


def exclusion_metadata_json(rows: Iterable[Sequence[object]], **overrides: Any) -> str:
    value: dict[str, Any] = {
        "version": 1,
        "min_occurrences": 10,
        "max_aligned_ratio": [1, 5],
        "surfaces": [list(row) for row in rows],
    }
    value.update(overrides)
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def lowercase_pairs_json(rows: Iterable[Sequence[object]]) -> str:
    value = {
        "version": 1,
        "min_occurrences": 10,
        "max_capitalized_ratio": [1, 5],
        "pairs": [list(row) for row in rows],
    }
    return json.dumps(value, ensure_ascii=False)


def set_metadata_value(db_path: Path, key: str, value: str) -> None:
    with connect(db_path) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO metadata(key, value) VALUES (?, ?)",
            (key, value),
        )
        conn.commit()


def llm_json_response(
    content: str | None,
    *,
    finish_reason: str | None = None,
    extra_message: dict[str, Any] | None = None,
    **top_level: Any,
) -> httpx.Response:
    message: dict[str, Any] = {"role": "assistant", "content": content}
    if extra_message:
        message.update(extra_message)
    choice: dict[str, Any] = {"index": 0, "message": message}
    if finish_reason is not None:
        choice["finish_reason"] = finish_reason
    payload: dict[str, Any] = {"choices": [choice], **top_level}
    return httpx.Response(200, json=payload)


def translation_source(message: str) -> str:
    """Read a translation request as a mock provider, preserving source whitespace."""
    marker = "<source>\n"
    closing = "\n</source>"
    assert message.endswith(closing), f"expected trailing </source>: {message!r}"
    if message.startswith(marker):
        return message[len(marker):-len(closing)]
    sep = "\n\n" + marker
    idx = message.rfind(sep)
    assert idx != -1, f"missing <source> block in user message: {message!r}"
    return message[idx + len(sep):-len(closing)]


class ScriptedLlm:
    """Mock chat-completions handler that records requests and serves queued answers."""

    def __init__(
        self,
        *answers: Any,
        responder: Callable[[httpx.Request, dict[str, Any], int], Any] | None = None,
    ) -> None:
        self.requests: list[httpx.Request] = []
        self.bodies: list[dict[str, Any]] = []
        self.read_timeouts: list[float] = []
        self.answers = list(answers)
        self.responder = responder

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        body = json.loads(request.content)
        self.bodies.append(body)
        timeout_ext = request.extensions.get("timeout")
        if isinstance(timeout_ext, dict) and "read" in timeout_ext:
            self.read_timeouts.append(float(timeout_ext["read"]))

        if self.responder is not None:
            answer = self.responder(request, body, len(self.requests) - 1)
        else:
            answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]

        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, httpx.Response):
            return answer
        content = answer if isinstance(answer, str) else json.dumps(answer, ensure_ascii=False)
        return llm_json_response(content)

    @property
    def calls(self) -> int:
        return len(self.requests)

    @property
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self)

    def body(self, index: int = -1) -> dict[str, Any]:
        return self.bodies[index]

    def system(self, index: int = -1) -> str:
        return self.bodies[index]["messages"][0]["content"]

    def user(self, index: int = -1) -> str:
        return self.bodies[index]["messages"][-1]["content"]


def resolution_context_for(report: Any, **overrides: Any) -> dict[str, object]:
    context: dict[str, object] = {
        "source_revision": report.source_revision,
        "rule_version": report.rule_version,
        "dictionary_revision": report.dictionary.revision,
        "matcher_revision": report.matcher_revision,
    }
    context.update(overrides)
    return context


def run_sqlite_probe(db_path: Path, sql: str) -> tuple[int, str]:
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import sqlite3, sys; "
                "c = sqlite3.connect(sys.argv[1], timeout=0.0, isolation_level=None); "
                "c.execute(sys.argv[2])"
            ),
            str(db_path),
            sql,
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    return proc.returncode, proc.stderr
