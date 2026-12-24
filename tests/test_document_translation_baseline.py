"""What Core's own long-document path sends the model, call by call.

``allow_long_text`` over JSON and over the SSE stream, against the frozen
requests in ``tests/fixtures/document-translation-baseline``. The web group of
the same baseline is ``web/tests/contracts/document-translation-baseline``.
``UPDATE_DOCUMENT_BASELINE=1`` re-records.
"""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import Iterator
from dataclasses import replace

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
    path = (
        "/v1/translations/stream" if scenario["path"] == "sse" else "/v1/translations"
    )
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


async def _replay_web(name, scenario, stack, expected, inputs, *, pause=False):
    from contextlib import asynccontextmanager
    from tests._document_scenarios import requests_for
    from wuwaterm.application import (
        DocumentRuntime,
        build_term_service,
        build_translator,
        document_events,
    )
    from wuwaterm.document_translation import Complete, CompletedSegment, Unit

    stack.stop()
    stack.upstream.begin(
        responses=[
            decode_lines(expected, lines, inputs) for lines in expected["responses"]
        ],
        **scenario.get("upstream", {}),
    )
    service = build_term_service(stack.terms_db)
    translator = build_translator(
        stack.terms_db,
        service=service,
        knowledge_db_path=stack.knowledge_db,
        en_zh_protocol=True,
    )

    @asynccontextmanager
    async def acquire():
        yield DocumentRuntime(service, translator)

    completed = []
    try:

        def rounds():
            for request in requests_for(
                name, scenario, inputs["source"], inputs.get("target", ""), completed
            ):
                if pause:
                    yield replace(request, max_units=1)
                    previous = sorted(
                        (*request.done, *completed), key=lambda d: d.start
                    )
                    request = replace(request, done=tuple(previous))
                yield request

        for request in rounds():
            seen = {(item.start, item.end) for item in request.done}
            completed.clear()
            async for event in document_events(request, acquire):
                if isinstance(event, Unit):
                    span = (event.segment.start, event.segment.end)
                    assert span not in seen
                    seen.add(span)
                elif isinstance(event, CompletedSegment):
                    completed.append(event.done)
            assert isinstance(event, Complete) and event.error is None, event
    finally:
        await translator.aclose()
    return stack.upstream.calls


def _web_inputs(name):
    scenario = json.loads((FIXTURES / "web" / f"{name}.json").read_text("utf-8"))
    recording = scenario.get("sameCallsAs", name)
    expected = json.loads(
        (FIXTURES / "expected" / "web" / f"{recording}.json").read_text("utf-8")
    )
    inputs = {k: load_text(scenario[k]) for k in ("source", "target") if k in scenario}
    for index, step in enumerate(scenario["steps"]):
        if "text" in step:
            inputs[f"step{index}"] = load_text(step["text"])
    frozen = [
        {
            **call["params"],
            "messages": [
                {
                    **message,
                    "content": decode_lines(expected, message["content"], inputs),
                }
                for message in call["messages"]
            ],
        }
        for call in expected["calls"]
    ]
    return scenario, expected, inputs, frozen


@pytest.mark.parametrize(
    "name", sorted(p.stem for p in (FIXTURES / "web").glob("*.json"))
)
def test_document_requests(name, stack, monkeypatch):
    for variable in scrubbed_names(os.environ):
        monkeypatch.delenv(variable)
    for variable, value in stack.environment().items():
        monkeypatch.setenv(variable, value)
    scenario, expected, inputs, frozen = _web_inputs(name)
    if name == "manuscript-memory-1900":
        # The very same source already has an independently recorded
        # whole-text request and answer in the quick workspace.
        assert len(frozen) == 2
        _, expected, quick_inputs, frozen = _web_inputs("quick-whole-1900")
        assert quick_inputs["source"] == inputs["source"] and len(frozen) == 1
    changes = json.loads((FIXTURES / "document-changes.json").read_text("utf-8"))
    # Only replace explicitly frozen system-message lines. Every other
    # byte, including the source, model parameters and retries, must match.
    for edit in reversed(changes.get(name, [])):
        system = frozen[edit["call"] - 1]["messages"][0]
        assert system["role"] == "system"
        lines = system["content"].split("\n")
        start = edit["first"] - 1
        lines[start : start + edit["remove"]] = edit["lines"]
        system["content"] = "\n".join(lines)
    actual = asyncio.run(_replay_web(name, scenario, stack, expected, inputs))
    assert actual == frozen
    if name.startswith("aligned-gaps"):
        # The first gap now belongs to a three-paragraph bilingual block.
        resumed = asyncio.run(
            _replay_web(name, scenario, stack, expected, inputs, pause=True)
        )
        assert resumed == frozen
