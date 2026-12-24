"""Where a translation request spent its time, asserted on the records.

Two questions an operator could not answer from the existing records, and this
module pins the answers:

* a request refused at the time budget said only that it *was* refused. The
  trace records the stage it died in, so a 504 distinguishes "waiting for this
  process' model slot" from "waiting for the provider" from "our own work".
* a completed request said only how long it took. For one that reached the
  model, the completion record now carries the same split.

The numbers are asserted twice over: once against the code path that produces
them (a real semaphore, a real POST through ``llm_transport``), and once through
the whole ASGI stack, where the trace crosses Starlette's middleware task
boundary and ``asyncio.to_thread`` — the two places a `contextvars` design can
silently stop working.

The privacy half is asserted on captured records rather than by reading the
source: every field added here is a number or a token from a fixed vocabulary,
so the failure worth catching is a field that starts carrying something else.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from pathlib import Path

from fastapi.testclient import TestClient
import httpx
import pytest

import wuwaterm.request_trace as request_trace
from wuwaterm import llm_transport
from wuwaterm.sentence import SentenceTranslator
from wuwaterm_api.app import create_app
from wuwaterm_api.auth import TOKEN_SCHEME, DeviceStore
from wuwaterm_api.settings import ApiSettings

LOGGER_NAME = "wuwaterm_api"
COMPLETION_PREFIX = "request complete "
TIMEOUT_PREFIX = "request timed out "

# A secret the operator supplies; the service never mints one.
TEST_SECRET = "unguessable-material-for-tests-0123456789abcdef"
API_KEY = "sk-stage-trace-test-key"

BASE_FIELDS = {"request_id", "method", "route", "status", "duration_ms", "device"}
STAGE_FIELDS = {"slot_wait_ms", "llm_post_ms", "llm_calls", "direction"}
TIMEOUT_FIELDS = (
    {"route", "request_id", "elapsed_ms", "stage", "sent_status"}
    | {"slot_wait_ms", "llm_post_ms", "llm_calls", "direction"}
)

# Long enough to be unmistakable in a millisecond field, short enough that the
# whole file stays well under a second of real waiting.
HOLD_SECONDS = 0.15
POST_SECONDS = 0.03
# The request budget for tests that need the request to REACH a stage before the
# budget ends. The budget starts at the middleware, so authentication, body read
# and pipeline set-up spend it first; under CPU contention that set-up alone has
# outlasted 200 ms and the request timed out at ``init``, never reaching the
# stage under test. One second keeps a wide margin and still only waits for the
# one deadline.
REQUEST_BUDGET_SECONDS = 1.0


# --------------------------------------------------------------------------
# Harness
# --------------------------------------------------------------------------


def build_app(tmp_path: Path, db_path: Path, **overrides):
    defaults = dict(
        db_path=db_path,
        device_db_path=tmp_path / "api-state" / "devices.db",
        rate_limit_per_minute=100,
        llm_calls_per_minute=100,
        llm_max_concurrency=1,
        max_body_bytes=2048,
        request_timeout_seconds=30.0,
    )
    defaults.update(overrides)
    settings = ApiSettings(**defaults)
    store = DeviceStore(settings.device_db_path)
    store.initialize()
    return create_app(settings, device_store=store), store


def issue_device(store, name: str = "owner desktop", scopes=None):
    device = store.issue(name, scopes, secret=TEST_SECRET)
    return device, f"{TOKEN_SCHEME}.{device.device_id}.{TEST_SECRET}"


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def run(coro):
    return asyncio.run(coro)


async def call(app, method: str, url: str, **kwargs):
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://api.test"
    ) as client:
        return await client.request(method, url, **kwargs)


def llm_env(monkeypatch) -> None:
    monkeypatch.setenv("WUWATERM_OPENAI_BASE_URL", "http://127.0.0.1:4000/v1")
    monkeypatch.setenv("WUWATERM_OPENAI_API_KEY", API_KEY)
    monkeypatch.setenv("WUWATERM_OPENAI_MODEL", "stage-trace-model")


def answering_transport(delay: float = 0.0, content: str = "Translated sentence."):
    """A real transport round trip: the trace instruments the real POST path."""

    async def handler(request: httpx.Request) -> httpx.Response:
        if delay:
            await asyncio.sleep(delay)
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    return httpx.MockTransport(handler)


def hanging_transport(delay: float = 30.0):
    """A POST the provider does not answer inside the request's budget."""

    async def handler(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(delay)
        return httpx.Response(
            200, json={"choices": [{"message": {"content": "Translated sentence."}}]}
        )

    return httpx.MockTransport(handler)


class Recorder(logging.Handler):
    """Captures what a harm would actually write, ``Handler.format`` included."""

    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)

    @property
    def messages(self) -> list[str]:
        return [self.format(record) for record in self.records]


@contextlib.contextmanager
def captured_records():
    """Attach a handler to the root logger, which is where ``serve`` writes."""
    recorder = Recorder()
    root = logging.getLogger()
    previous_level = root.level
    root.addHandler(recorder)
    root.setLevel(logging.INFO)
    try:
        yield recorder
    finally:
        root.removeHandler(recorder)
        root.setLevel(previous_level)


def parse_record(message: str, prefix: str) -> dict[str, str]:
    """Split a record the way a collector does: whitespace, then the first `=`."""
    assert message.startswith(prefix), message
    parsed: dict[str, str] = {}
    for token in message[len(prefix) :].split(" "):
        key, separator, value = token.partition("=")
        assert separator == "=", token
        assert key not in parsed, token
        parsed[key] = value
    return parsed


def completions(recorder: Recorder) -> list[dict[str, str]]:
    return [
        parse_record(message, COMPLETION_PREFIX)
        for message in recorder.messages
        if message.startswith(COMPLETION_PREFIX)
    ]


def timeouts(recorder: Recorder) -> list[dict[str, str]]:
    return [
        parse_record(message, TIMEOUT_PREFIX)
        for message in recorder.messages
        if message.startswith(TIMEOUT_PREFIX)
    ]


# --------------------------------------------------------------------------
# The split itself
# --------------------------------------------------------------------------


def test_slot_wait_and_the_post_are_attributed_to_different_fields(
    sample_db, monkeypatch
):
    """Contention is slot wait; the POST is post time; neither is the other.

    Driven through the real ``_call_llm_async_limited`` and the real
    ``llm_transport.post_chat_completion`` path, because that is where the two
    spans are opened: a test that replaced either would prove nothing about the
    wiring.
    """
    llm_env(monkeypatch)
    translator = SentenceTranslator(
        sample_db,
        llm_max_concurrency=1,
        llm_transport=answering_transport(POST_SECONDS),
    )
    traces: dict[str, request_trace.RequestTrace] = {}

    async def one(name: str) -> None:
        traces[name] = request_trace.start()
        try:
            await translator._call_llm_async_limited(
                "Padded source.", (), to_chinese=True
            )
        finally:
            request_trace.reset()

    async def scenario() -> None:
        # Uncontended: the slot is free, so only the POST can account for time.
        await one("solo")
        # Contended: one request holds the only slot while another queues.
        slots = translator._current_llm_slots()
        await slots.acquire()
        queued = asyncio.create_task(one("queued"))
        try:
            await asyncio.sleep(HOLD_SECONDS)
        finally:
            slots.release()
        await queued

    run(scenario())

    solo, queued_trace = traces["solo"], traces["queued"]
    assert solo.llm_calls == queued_trace.llm_calls == 1

    # An uncontended request waited for nothing, and its post time is the POST.
    assert solo.slot_wait_ms < HOLD_SECONDS * 1000 * 0.5, solo.slot_wait_ms
    assert solo.llm_post_ms >= POST_SECONDS * 1000 * 0.8, solo.llm_post_ms

    # The queued one waited about as long as the slot was held, and that time is
    # in slot_wait_ms only: its own POST is the same short POST as anyone's.
    assert queued_trace.slot_wait_ms >= HOLD_SECONDS * 1000 * 0.8, (
        queued_trace.slot_wait_ms
    )
    assert queued_trace.slot_wait_ms > queued_trace.llm_post_ms
    assert queued_trace.llm_post_ms < HOLD_SECONDS * 1000, queued_trace.llm_post_ms

    # The direction is recorded by the layer that decided it.
    assert solo.direction == request_trace.DIRECTION_EN_TO_ZH


def test_outside_a_request_every_mark_is_a_no_op(sample_db, monkeypatch):
    """The bot, the channel adapter and the CLI run with no trace at all."""
    llm_env(monkeypatch)
    assert request_trace.current() is None

    # Marks must be safe to call from those paths, and must record nothing.
    request_trace.set_stage(request_trace.STAGE_LLM_POST)
    request_trace.set_direction(request_trace.DIRECTION_ZH_TO_EN)
    request_trace.begin_llm_post()
    request_trace.end_llm_post()
    request_trace.reset()
    assert request_trace.current() is None
    assert request_trace.completion_fields(None) == ""

    translator = SentenceTranslator(
        sample_db, llm_max_concurrency=1, llm_transport=answering_transport()
    )

    async def scenario() -> str:
        # ``llm_slot`` must be exactly ``async with semaphore`` with no trace:
        # acquired while inside, released on the way out, and nothing recorded.
        independent = asyncio.Semaphore(1)
        async with request_trace.llm_slot(independent):
            assert independent.locked()
        assert not independent.locked()
        assert not independent._waiters
        return await translator._call_llm_async_limited(
            "Padded source.", (), to_chinese=False
        )

    assert run(scenario()) == "Translated sentence."
    assert request_trace.current() is None

    # And the transport alone, which is what a Telegram translation does.
    async def once() -> str:
        async with httpx.AsyncClient(
            transport=answering_transport()
        ) as client:
            return await llm_transport.post_chat_completion(
                client, [{"role": "user", "content": "x"}], purpose="translation"
            )

    assert run(once()) == "Translated sentence."


# --------------------------------------------------------------------------
# The 504 record
# --------------------------------------------------------------------------


def test_a_timed_out_request_reports_the_stage_it_was_in(
    tmp_path, sample_db, monkeypatch
):
    """Lowest budget, marker text: the record names the stage, not the text."""
    llm_env(monkeypatch)
    app, store = build_app(
        tmp_path,
        sample_db,
        request_timeout_seconds=REQUEST_BUDGET_SECONDS,
        llm_max_concurrency=1,
    )
    app.state.translator._llm_transport = answering_transport()
    _, token = issue_device(store)
    source = "这是一句标记为绝不能出现在日志里的句子。"

    async def scenario():
        # The only slot is held by somebody else, so the request under test can
        # only be QUEUED. It is held until the request has ended: ASGITransport
        # does not return until the whole application call has unwound, which
        # the deadline guarantees by cancelling the queued waiter. Releasing the
        # slot on a timer instead would race the budget.
        slots = app.state.translator._current_llm_slots()
        await slots.acquire()
        task = asyncio.create_task(
            call(
                app, "POST", "/v1/translations", json={"text": source},
                headers=bearer(token),
            )
        )
        try:
            return await asyncio.wait_for(task, 10)
        finally:
            slots.release()
            if not task.done():
                task.cancel()
                with contextlib.suppress(BaseException):
                    await task

    with captured_records() as recorder:
        response = run(scenario())

    assert response.status_code == 504, response.text
    assert response.json()["error"]["code"] == "internal"
    records = timeouts(recorder)
    assert len(records) == 1, recorder.messages
    record = records[0]
    assert set(record) == TIMEOUT_FIELDS, record
    assert record["request_id"] == response.json()["request_id"]
    assert record["route"] == "/v1/translations"
    assert record["stage"] == "llm_slot_wait"
    assert record["llm_calls"] == "0"
    assert record["llm_post_ms"] == "0.0"
    assert record["direction"] == "zh->en"
    assert float(record["elapsed_ms"]) >= REQUEST_BUDGET_SECONDS * 1000 * 0.95
    # A wait with no acquisition still records the time waited, and it is inside
    # the elapsed time rather than beside it.
    waited = float(record["slot_wait_ms"])
    assert waited > 0.0, record
    assert waited <= float(record["elapsed_ms"]), record

    stream = "\n".join(recorder.messages)
    for forbidden in (source, TEST_SECRET, token, API_KEY, "stage-trace-model"):
        assert forbidden not in stream
        assert forbidden not in response.text


def test_a_request_waiting_for_the_provider_reports_the_post_stage(
    tmp_path, sample_db, monkeypatch
):
    """The in-flight POST counts, so the record says where the time is."""
    llm_env(monkeypatch)
    app, store = build_app(
        tmp_path,
        sample_db,
        request_timeout_seconds=REQUEST_BUDGET_SECONDS,
        llm_max_concurrency=1,
    )
    # Answered late, not never: an unanswered POST would outlive the test if
    # the deadline failed to cancel it.
    app.state.translator._llm_transport = hanging_transport(
        REQUEST_BUDGET_SECONDS * 5
    )
    _, token = issue_device(store)
    source = "这是另一句绝不能出现在日志里的句子。"

    with captured_records() as recorder:
        response = run(
            call(
                app,
                "POST",
                "/v1/translations",
                json={"text": source},
                headers=bearer(token),
            )
        )

    assert response.status_code == 504, response.text
    records = timeouts(recorder)
    assert len(records) == 1, recorder.messages
    record = records[0]
    assert set(record) == TIMEOUT_FIELDS, record
    assert record["stage"] == "llm_post"
    assert record["llm_calls"] == "1"
    assert record["direction"] == "zh->en"
    # Acquiring a free slot can still take measurable time. The hanging POST
    # must account for far more time: its cancelled attempt is still counted.
    waited = float(record["slot_wait_ms"])
    posted = float(record["llm_post_ms"])
    assert 0.0 <= waited < posted / 10, record
    assert posted <= float(record["elapsed_ms"]), record
    assert float(record["elapsed_ms"]) >= REQUEST_BUDGET_SECONDS * 1000 * 0.95

    stream = "\n".join(recorder.messages)
    for forbidden in (source, TEST_SECRET, token, API_KEY):
        assert forbidden not in stream


# --------------------------------------------------------------------------
# The completion record
# --------------------------------------------------------------------------


def test_a_completed_model_request_carries_the_split(tmp_path, sample_db, monkeypatch):
    llm_env(monkeypatch)
    app, store = build_app(tmp_path, sample_db, llm_max_concurrency=1)
    app.state.translator._llm_transport = answering_transport(POST_SECONDS)
    _, token = issue_device(store)

    with captured_records() as recorder:
        response = run(
            call(
                app,
                "POST",
                "/v1/translations",
                json={"text": "这是一句没有词典命中的完整句子。"},
                headers=bearer(token),
            )
        )

    assert response.status_code == 200, response.text
    [record] = completions(recorder)
    assert set(record) == BASE_FIELDS | STAGE_FIELDS, record
    assert record["llm_calls"] == "1"
    assert record["direction"] == "zh->en"
    assert float(record["llm_post_ms"]) >= POST_SECONDS * 1000 * 0.8
    assert float(record["slot_wait_ms"]) < float(record["duration_ms"])


def test_a_request_that_never_reached_the_model_keeps_the_old_shape(
    tmp_path, sample_db, monkeypatch
):
    """A record for a dictionary or metadata read is byte-for-byte what it was."""
    llm_env(monkeypatch)
    app, store = build_app(tmp_path, sample_db)
    _, token = issue_device(store)

    with captured_records() as recorder:
        response = run(call(app, "GET", "/v1/meta", headers=bearer(token)))

    assert response.status_code == 200, response.text
    [record] = completions(recorder)
    assert set(record) == BASE_FIELDS, record


def test_two_concurrent_requests_keep_their_own_split(tmp_path, sample_db, monkeypatch):
    """The trace is per request: a neighbour's direction never lands here.

    The middleware starts the trace and the handler mutates it, and those run in
    different tasks (and, for the dictionary stage, a different thread). This
    asserts the two requests that share a process and a semaphore are still told
    apart in their own records.
    """
    llm_env(monkeypatch)
    app, store = build_app(tmp_path, sample_db, llm_max_concurrency=2)

    async def answering(request: httpx.Request) -> httpx.Response:
        # Echo the locked user text so every opaque placeholder survives and
        # both requests answer 200; this test is about per-request accounting.
        await asyncio.sleep(POST_SECONDS / 3)
        body = json.loads(request.content)
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": body["messages"][-1]["content"]}}]},
        )

    app.state.translator._llm_transport = httpx.MockTransport(answering)
    _, token = issue_device(store)
    to_chinese = "需要翻译的一个中文句子"
    to_english = "Echo replies in this concurrent example sentence."

    async def scenario():
        return await asyncio.gather(
            call(app, "POST", "/v1/translations", json={"text": to_chinese},
                 headers=bearer(token)),
            call(app, "POST", "/v1/translations", json={"text": to_english},
                 headers=bearer(token)),
        )

    with captured_records() as recorder:
        responses = run(scenario())

    by_id: dict[str, dict[str, str]] = {}
    for message in recorder.messages:
        if not message.startswith(COMPLETION_PREFIX):
            continue
        record = parse_record(message, COMPLETION_PREFIX)
        by_id[record["request_id"]] = record
    assert len(by_id) == 2, recorder.messages
    for response in responses:
        record = by_id[response.json()["request_id"]]
        assert record["llm_calls"] == "1", record
        assert float(record["llm_post_ms"]) > 0.0, record
    assert by_id[responses[0].json()["request_id"]]["direction"] == "zh->en"
    assert by_id[responses[1].json()["request_id"]]["direction"] == "en->zh"


# --------------------------------------------------------------------------
# Fields cannot carry anything else
# --------------------------------------------------------------------------


def test_the_post_hooks_pair_once_per_attempt():
    """An end without a begin, or a second end, is a no-op rather than a fault."""
    request_trace.start()
    try:
        request_trace.end_llm_post()
        trace = request_trace.current()
        assert trace is not None
        assert (trace.llm_calls, trace.llm_post_ms) == (0, 0.0)

        request_trace.begin_llm_post()
        request_trace.end_llm_post()
        request_trace.end_llm_post()
        assert trace.llm_calls == 1
        assert trace.llm_post_ms >= 0.0
        assert trace.stage == request_trace.STAGE_INIT
    finally:
        request_trace.reset()


def test_the_vocabulary_is_closed():
    """Every value is a number this module measured or one of its own tokens."""
    trace = request_trace.RequestTrace()

    request_trace.start()
    try:
        # A caller's text cannot reach a field even if one is passed by mistake.
        request_trace.set_direction("秘密 en->zh 秘密")
        request_trace.set_stage("秘密")
        current = request_trace.current()
        assert current is not None
        assert current.direction == request_trace.DIRECTION_UNKNOWN
        assert current.stage == request_trace.STAGE_INIT
    finally:
        request_trace.reset()

    rendered = request_trace.timing_fields(
        trace, include_elapsed=True, include_stage=True
    )
    assert rendered.startswith(" ")
    keys = {token.partition("=")[0] for token in rendered.split()}
    assert keys == {"elapsed_ms", "stage"} | {
        "slot_wait_ms",
        "llm_post_ms",
        "llm_calls",
        "direction",
    }
    assert "秘密" not in rendered


def test_a_record_is_written_for_every_request_not_only_traced_ones(
    tmp_path, sample_db
):
    """Without a trace the timeout record still has the fields, as `-`."""
    assert request_trace.timing_fields(
        None, include_elapsed=True, include_stage=True
    ) == (
        " elapsed_ms=- stage=- slot_wait_ms=- llm_post_ms=- llm_calls=- direction=-"
    )


@pytest.mark.parametrize(
    "target, token",
    [("zh", request_trace.DIRECTION_EN_TO_ZH),
     ("en", request_trace.DIRECTION_ZH_TO_EN),
     (None, request_trace.DIRECTION_UNKNOWN),
     ("秘密", request_trace.DIRECTION_UNKNOWN)],
)
def test_direction_from_target_is_closed(target, token):
    assert request_trace.direction_from_target(target) == token


def test_remaining_budget_is_none_outside_a_request():
    """No trace means no budget is known, which is not a budget of zero."""
    assert request_trace.current() is None
    assert request_trace.remaining_budget_seconds() is None


def test_remaining_budget_is_none_for_a_request_with_no_deadline():
    request_trace.start()
    try:
        assert request_trace.remaining_budget_seconds() is None
        request_trace.set_deadline(30.0)
        assert request_trace.remaining_budget_seconds() is not None
    finally:
        request_trace.reset()


def test_remaining_budget_counts_down_and_stops_at_zero():
    """An expired deadline reports 0.0, so a caller compares against a bound."""
    request_trace.start()
    try:
        request_trace.set_deadline(0.3)
        first = request_trace.remaining_budget_seconds()
        assert first is not None and 0.0 < first <= 0.3

        request_trace.set_deadline(0.05)
        assert request_trace.deadline_expired() is False
        time.sleep(0.08)
        assert request_trace.deadline_expired() is True
        assert request_trace.remaining_budget_seconds() == 0.0
    finally:
        request_trace.reset()


def test_remaining_budget_reads_the_same_deadline_the_guard_reads():
    """One armed deadline answers both questions, so they cannot disagree."""
    request_trace.start()
    try:
        request_trace.set_deadline(0.05)
        assert request_trace.remaining_budget_seconds() > 0.0
        assert request_trace.deadline_expired() is False
        time.sleep(0.08)
        assert request_trace.remaining_budget_seconds() == 0.0
        assert request_trace.deadline_expired() is True
    finally:
        request_trace.reset()


_METRICS_SMALL_PARAGRAPH_SOURCE = "The title line.\n\nFirst body line.\nSecond body line."
_METRICS_MERGED_PARAGRAPH_ANSWER = "第一行\n第二行"
_METRICS_REPAIRED_PARAGRAPH_ANSWER = "标题行\n\n第一行\n第二行"
_METRICS_REGROUP_ZH_SOURCE = "标题行\n\n第二行"
_METRICS_REGROUP_EN_UNGROUPED = "Title line\nSecond line"
_METRICS_REGROUP_EN_EXPECTED = "Title line\n\nSecond line"
_METRICS_TIMEOUT_BUDGET_SECONDS = 1.0


class _MetricsListHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.INFO)
        self.messages: list[tuple[str, str]] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.messages.append((record.name, self.format(record)))


def _make_metrics_app(tmp_path: Path, sample_db: Path, *, request_timeout: float = 30.0):
    settings = ApiSettings(
        db_path=sample_db,
        device_db_path=tmp_path / "api-state" / "devices.db",
        rate_limit_per_minute=100,
        llm_calls_per_minute=100,
        llm_max_concurrency=2,
        request_timeout_seconds=request_timeout,
    )
    store = DeviceStore(settings.device_db_path)
    store.initialize()
    device = store.issue("metrics-desktop", secret=TEST_SECRET)
    token = f"{TOKEN_SCHEME}.{device.device_id}.{TEST_SECRET}"
    return create_app(settings, device_store=store), token


def _parse_metrics_kv(tail: str) -> dict[str, str]:
    parsed: dict[str, str] = {}
    for token in tail.strip().split():
        key, sep, value = token.partition("=")
        assert sep == "=", token
        parsed[key] = value
    return parsed


def test_api_runtime_metrics_and_strategy_summary_end_to_end(
    monkeypatch, tmp_path: Path, sample_db: Path
):
    monkeypatch.setenv("WUWATERM_OPENAI_BASE_URL", "https://metrics.invalid/v1")
    monkeypatch.setenv("WUWATERM_OPENAI_API_KEY", "sk-metrics-key")
    monkeypatch.setenv("WUWATERM_OPENAI_MODEL", "metrics-model")
    monkeypatch.setenv("WUWATERM_TRANSLATION_THINKING_EN_ZH", "low")
    monkeypatch.delenv("WUWATERM_TRANSLATION_THINKING_ZH_EN", raising=False)

    app, token = _make_metrics_app(tmp_path, sample_db)
    headers = {"Authorization": f"Bearer {token}"}
    script: list[str | Exception] = [
        "你好世界。",
        _METRICS_MERGED_PARAGRAPH_ANSWER,
        '["insert","The title line.","标题行"]',
        _METRICS_REGROUP_EN_UNGROUPED,
    ]
    call_idx = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal call_idx
        item = script[call_idx]
        call_idx += 1
        if isinstance(item, Exception):
            raise item
        return httpx.Response(200, json={"choices": [{"message": {"content": item}}]})

    app.state.translator._llm_transport = httpx.MockTransport(handler)

    recorder = _MetricsListHandler()
    root = logging.getLogger()
    prev_level = root.level
    root.addHandler(recorder)
    root.setLevel(logging.INFO)
    try:
        with TestClient(app) as client:
            r1 = client.post("/v1/translations", json={"text": "声骸"}, headers=headers)
            assert r1.status_code == 200
            assert r1.json()["kind"] == "exact"

            r2 = client.post(
                "/v1/translations", json={"text": "Hello world."}, headers=headers
            )
            assert r2.status_code == 200
            assert r2.json()["text"] == "你好世界。"

            r3 = client.post(
                "/v1/translations",
                json={"text": _METRICS_SMALL_PARAGRAPH_SOURCE, "to": "zh", "context": {}},
                headers=headers,
            )
            assert r3.status_code == 200
            assert r3.json()["text"] == _METRICS_REPAIRED_PARAGRAPH_ANSWER

            r4 = client.post(
                "/v1/translations",
                json={"text": _METRICS_REGROUP_ZH_SOURCE, "to": "en", "context": {}},
                headers=headers,
            )
            assert r4.status_code == 200
            assert r4.json()["text"] == _METRICS_REGROUP_EN_EXPECTED

        timeout_app, timeout_token = _make_metrics_app(
            tmp_path / "timeout", sample_db, request_timeout=_METRICS_TIMEOUT_BUDGET_SECONDS
        )
        timeout_headers = {"Authorization": f"Bearer {timeout_token}"}

        async def slow_handler(_request: httpx.Request) -> httpx.Response:
            await asyncio.sleep(_METRICS_TIMEOUT_BUDGET_SECONDS * 5)
            return httpx.Response(200, json={"choices": [{"message": {"content": "late"}}]})

        timeout_app.state.translator._llm_transport = httpx.MockTransport(slow_handler)
        with TestClient(timeout_app) as tclient:
            r5 = tclient.post(
                "/v1/translations",
                json={"text": "这句请求会在传输阶段超时。"},
                headers=timeout_headers,
            )
            assert r5.status_code == 504
    finally:
        root.removeHandler(recorder)
        root.setLevel(prev_level)

    assert call_idx == len(script)

    snap = app.state.metrics.snapshot()
    assert snap["requests"]["total"] == 4
    assert snap["requests"]["succeeded"] == 4
    assert snap["requests"]["timed_out"] == 0
    assert snap["requests"]["success_rate"] == 1.0

    assert snap["llm"]["requests"] == 3
    assert snap["llm"]["succeeded"] == 3
    assert snap["llm"]["calls_total"] == 4
    assert snap["llm"]["avg_calls_per_request"] == 1.3333
    assert snap["llm"]["outcomes"] == {"ok": 4}
    assert snap["llm"]["by_direction"]["en->zh"] == {
        "requests": 2,
        "succeeded": 2,
        "timed_out": 0,
        "calls": 3,
        "avg_calls_per_request": 1.5,
    }
    assert snap["llm"]["by_direction"]["zh->en"] == {
        "requests": 1,
        "succeeded": 1,
        "timed_out": 0,
        "calls": 1,
        "avg_calls_per_request": 1.0,
    }
    assert snap["latency_ms"]["request_elapsed"]["count"] == 4
    assert snap["latency_ms"]["llm_post"]["count"] == 3
    assert snap["strategy"]["configured_thinking"] == {"low": 2, "disabled": 1}
    assert snap["strategy"]["initial_thinking"] == {"low": 2, "disabled": 1}
    assert snap["strategy"]["paragraph_regroup_applied"] == 1
    assert snap["strategy"]["paragraph_repair"] == {
        "attempts": 1,
        "succeeded": 1,
        "rescue_rate": 1.0,
    }
    assert snap["strategy"]["html_fallback_attempts"] == 0
    assert snap["strategy"]["budget_exhausted_count"] == 0

    tsnap = timeout_app.state.metrics.snapshot()
    assert tsnap["requests"]["total"] == 1
    assert tsnap["requests"]["timed_out"] == 1
    assert tsnap["requests"]["timeout_rate"] == 1.0
    assert tsnap["llm"]["timed_out"] == 1
    assert tsnap["llm"]["timeout_rate"] == 1.0

    completion_records = [
        msg for name, msg in recorder.messages if name == "wuwaterm_api" and msg.startswith("request complete ")
    ]
    strategy_records = [
        (name, msg) for name, msg in recorder.messages if msg.startswith("llm strategy ")
    ]
    assert len(completion_records) == 5
    for msg in completion_records:
        parsed = _parse_metrics_kv(msg[len("request complete ") :])
        assert set(parsed) in (BASE_FIELDS, BASE_FIELDS | STAGE_FIELDS)
    assert len(strategy_records) == 4
    for name, msg in strategy_records:
        assert name == "wuwaterm.request_trace"
        assert _METRICS_SMALL_PARAGRAPH_SOURCE not in msg
        assert _METRICS_REGROUP_ZH_SOURCE not in msg
        assert TEST_SECRET not in msg
