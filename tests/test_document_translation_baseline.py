"""What Core's own long-document path sends the model, call by call.

``allow_long_text`` over JSON and over the SSE stream, against the frozen
requests in ``tests/fixtures/document-translation-baseline``. The web group of
the same baseline is ``web/tests/contracts/document-translation-baseline``.
``UPDATE_DOCUMENT_BASELINE=1`` re-records.
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterator

import httpx
import pytest

from tests._document_baseline import (
    FIXTURES,
    BaselineStack,
    decode_lines,
    load_text,
    scrubbed_names,
)

SCENARIOS = sorted(path.stem for path in (FIXTURES / "legacy").glob("*.json"))


@pytest.fixture(scope="module")
def stack() -> Iterator[BaselineStack]:
    running = BaselineStack()
    try:
        yield running
    finally:
        running.close()


@pytest.mark.parametrize("name", SCENARIOS)
def test_legacy_long_document_requests(
    name: str, stack: BaselineStack, monkeypatch: pytest.MonkeyPatch
) -> None:
    for variable in scrubbed_names(os.environ):
        monkeypatch.delenv(variable)
    for variable, value in stack.environment().items():
        monkeypatch.setenv(variable, value)
    scenario = json.loads((FIXTURES / "legacy" / f"{name}.json").read_text("utf-8"))
    expected_path = FIXTURES / "expected" / "legacy" / f"{name}.json"
    update = os.environ.get("UPDATE_DOCUMENT_BASELINE") == "1"
    expected = None if update else json.loads(expected_path.read_text("utf-8"))
    source = load_text(scenario["source"])
    inputs = {"source": source}
    core = stack.start(
        responses=None
        if expected is None
        else [decode_lines(expected, lines, inputs) for lines in expected["responses"]],
        defects=scenario["upstream"].get("defects"),
        overrides=scenario["upstream"].get("overrides"),
    )
    body = {"text": source, "to": scenario["to"], "allow_long_text": True}
    if "context" in scenario:
        body["context"] = scenario["context"]
    path = "/v1/translations/stream" if scenario["path"] == "sse" else "/v1/translations"
    response = httpx.post(
        core.base_url + path,
        json=body,
        headers={"authorization": f"Bearer {core.token}"},
        timeout=60,
        trust_env=False,
    )
    actual = stack.record(inputs)
    assert response.status_code == 200, response.text
    if scenario["path"] == "sse":
        assert "event: complete" in response.text, response.text[-500:]
    else:
        assert response.json()["kind"] == "llm"
    if expected is None:
        text = json.dumps(actual, ensure_ascii=False, indent=1, sort_keys=True)
        expected_path.write_text(text + "\n", encoding="utf-8")
        return
    assert len(actual["calls"]) == len(expected["calls"]), "number of model calls"
    for number, (call, frozen) in enumerate(zip(actual["calls"], expected["calls"]), 1):
        assert call == frozen, f"model call {number}"
    assert actual["blocks"] == expected["blocks"]
