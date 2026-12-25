"""What Core's own long-document path sends the model, call by call.

Replay the Web baseline through the document SSE endpoint and legacy
``allow_long_text`` through both JSON and SSE. ``UPDATE_DOCUMENT_BASELINE=1``
re-records only the legacy group.
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterator
from dataclasses import asdict, replace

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


def _document_body(request, direction):
    body = {
        "source": request.source,
        "document_memory": request.document_memory,
        "include_prompt_references": request.include_prompt_references,
        "include_drafts": request.include_drafts,
        "done": [],
        "choices": [asdict(item) for item in request.choices],
        "profiles": [asdict(item) for item in request.profiles],
        "glossary": [asdict(item) for item in request.glossary],
        "examples": [asdict(item) for item in request.examples],
    }
    if direction:
        body["to"] = direction
    if request.max_units is not None:
        body["max_units"] = request.max_units
    if request.scope is not None:
        body["scope"] = [{"start": a, "end": b} for a, b in request.scope]
    for item in request.done:
        entry = {
            "start": item.start,
            "end": item.end,
            "target": item.target,
            "origin": item.origin,
        }
        if request.document_memory:
            entry["baseline"] = item.baseline
            entry["refs"] = [
                {"kind": kind, "source": source, "target": target}
                for kind, source, target in item.refs
            ]
        body["done"].append(entry)
    return body


def _post_document(client, request, direction):
    from wuwaterm.application import Done

    response = client.post(
        "/v1/documents/translations", json=_document_body(request, direction)
    )
    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("text/event-stream")
    seen = {(item.start, item.end) for item in request.done}
    completed = []
    pending = None
    events = []
    for frame in response.text.strip().split("\n\n"):
        if frame.startswith(":"):
            continue
        event, data = frame.split("\n")
        event = event.removeprefix("event: ")
        payload = json.loads(data.removeprefix("data: "))
        events.append(event)
        assert event != "error", payload
        if event == "start":
            assert payload["direction"] == ("zh" if request.to_chinese else "en")
        elif event == "unit":
            assert pending is None
            pending = (payload["start"], payload["end"])
            assert pending not in seen
            seen.add(pending)
        elif event == "segment":
            assert pending == (payload["start"], payload["end"])
            refs = tuple(
                (
                    item["kind"],
                    item["source"] or item["en" if request.to_chinese else "zh"],
                    item["zh" if request.to_chinese else "en"],
                )
                for item in (payload.get("prompt_references") or {}).get("items", [])
            )
            completed.append(Done(*pending, target=payload["text"], refs=refs))
            pending = None
    assert events[0] == "start" and events[-1] == "complete" and pending is None
    if request.max_units is not None and payload["status"] == "partial":
        assert len(completed) == request.max_units
        assert payload["reason"] == "unit_limit"
    else:
        assert payload["status"] == "done"
    return completed, payload["status"]


def _post_document_all(client, request, direction):
    """Drive the multi-unit document loop until done or max_units is reached."""
    limit = request.max_units
    current = request
    delivered = []
    while True:
        remaining_limit = None if limit is None else max(1, limit - len(delivered))
        step, status = _post_document(
            client, replace(current, max_units=remaining_limit), direction
        )
        delivered.extend(step)
        if status == "done" or (limit is not None and len(delivered) >= limit):
            return delivered
        previous = sorted((*current.done, *step), key=lambda d: d.start)
        current = replace(current, done=tuple(previous))


def _replay_web(name, scenario, stack, expected, inputs, *, pause=False):
    from tests._document_scenarios import requests_for
    from wuwaterm.application import Done

    core = stack.start(
        responses=[
            decode_lines(expected, lines, inputs) for lines in expected["responses"]
        ],
        **scenario.get("upstream", {}),
    )
    completed: list[Done] = []
    direction = scenario.get("direction")
    try:
        with httpx.Client(
            base_url=core.base_url,
            headers={"authorization": f"Bearer {core.token}"},
            timeout=60,
            trust_env=False,
        ) as client:
            for request in requests_for(
                name, scenario, inputs["source"], inputs.get("target", ""), completed
            ):
                if pause:
                    first, _ = _post_document(
                        client, replace(request, max_units=1), direction
                    )
                    previous = sorted((*request.done, *first), key=lambda d: d.start)
                    request = replace(request, done=tuple(previous))
                completed[:] = _post_document_all(client, request, direction)
    finally:
        stack.stop()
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
    actual = _replay_web(name, scenario, stack, expected, inputs)
    assert actual == frozen
    if name.startswith("aligned-gaps"):
        # The first gap now belongs to a three-paragraph bilingual block.
        resumed = _replay_web(name, scenario, stack, expected, inputs, pause=True)
        assert resumed == frozen
