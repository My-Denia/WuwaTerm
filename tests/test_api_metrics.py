"""``GET /metrics``: loopback-only process counters, off unless asked for.

Three properties are worth a test and the rest follows from them:

* off is the default, and off must look like a path that does not exist — an
  endpoint that answers "403, and by the way the switch exists" tells a scanner
  something about the host that it did not have to be told;
* on, the body is a well-formed exposition document whose numbers are the ones
  this process actually counted, not a plausible-looking copy;
* the address and the forwarding header are the whole authorization, so both
  have to be refused independently, and neither may be satisfied by anything a
  caller controls.

The published contract is deliberately absent from every case here: the route is
not in the OpenAPI document, and adding it must not move a byte of it.
"""

from __future__ import annotations

import asyncio
import json
import re
import sqlite3
from pathlib import Path

import httpx
import pytest

from wuwaterm_api.app import create_app
from wuwaterm_api.auth import DeviceStore
from wuwaterm_api.metrics import (
    CONTENT_TYPE,
    allow_scrape,
    carries_edge_header,
    client_is_loopback,
    render_metrics,
)
from wuwaterm_api.settings import (
    ApiConfigError,
    ApiSettings,
    validate_metrics_enabled_setting,
)

ROOT = Path(__file__).resolve().parents[1]

LOOPBACK_PEER = ("127.0.0.1", 40000)
MAPPED_LOOPBACK_PEER = ("::ffff:127.0.0.1", 40000)
REMOTE_PEER = ("203.0.113.7", 40000)

# One sample line: a name, an optional label set whose values are the escaped
# form the format allows, and a numeric value.
SAMPLE = re.compile(
    r'^(?P<name>[a-zA-Z_:][a-zA-Z0-9_:]*)'
    r'(?:{(?P<labels>[a-zA-Z_][a-zA-Z0-9_]*="(?:[^"\\\n]|\\.)*"'
    r'(?:,[a-zA-Z_][a-zA-Z0-9_]*="(?:[^"\\\n]|\\.)*")*)})?'
    r' (?P<value>-?(?:[0-9]+(?:\.[0-9]+)?|\.[0-9]+)(?:[eE][-+]?[0-9]+)?)$'
)


def build_app(tmp_path: Path, db_path: Path, *, metrics_enabled: bool):
    settings = ApiSettings(
        db_path=db_path,
        device_db_path=tmp_path / "api-state" / "devices.db",
        metrics_enabled=metrics_enabled,
        metrics_enabled_raw="1" if metrics_enabled else "0",
    )
    store = DeviceStore(settings.device_db_path)
    store.initialize()
    return create_app(settings, device_store=store)


def run(coro):
    return asyncio.run(coro)


async def request(
    app, path: str, *, headers=None, client=LOOPBACK_PEER, method: str = "GET"
):
    transport = httpx.ASGITransport(app=app, client=client)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://api.test"
    ) as http:
        return await http.request(method, path, headers=headers or {})


def scrape(app, *, headers=None, client=LOOPBACK_PEER):
    return run(request(app, "/metrics", headers=headers, client=client))


def samples(body: str) -> dict[str, str]:
    return {
        line.split(" ", 1)[0]: line.split(" ", 1)[1]
        for line in body.splitlines()
        if line and not line.startswith("#")
    }


def test_off_by_default_and_indistinguishable_from_a_path_that_does_not_exist(
    tmp_path: Path, sample_db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("WUWATERM_API_METRICS_ENABLED", raising=False)
    assert ApiSettings.from_env().metrics_enabled is False

    app = build_app(tmp_path, sample_db, metrics_enabled=False)
    refused = scrape(app)
    unknown = run(request(app, "/metrics-is-not-a-route"))

    assert refused.status_code == 404
    assert unknown.status_code == 404
    # Byte-identical envelope, apart from the per-request id: nothing about the
    # switch is observable from outside.
    assert refused.json()["error"] == unknown.json()["error"]
    assert "wuwaterm_requests_total" not in refused.text

    # And the path is not registered at all, so no method reveals it: a route
    # that answered 405 here would confirm that something is mounted there.
    for method in ("POST", "HEAD", "OPTIONS", "PUT"):
        response = run(request(app, "/metrics", method=method))
        assert response.status_code == 404, method
        # A HEAD response carries no body by definition; the others must show
        # the routing envelope itself, not merely the same status.
        if response.content:
            assert response.json()["error"] == unknown.json()["error"], method


def test_a_loopback_scrape_returns_counters_that_actually_moved(
    tmp_path: Path, sample_db: Path
) -> None:
    app = build_app(tmp_path, sample_db, metrics_enabled=True)
    cache = app.state.translation_cache

    # One lookup that cannot be served, one entry stored, one that is.
    assert cache.get("missing-key") is None
    assert cache.put("kept-key", text="与测试无关的原文", to_chinese=False) is True
    assert cache.get("kept-key") is not None

    response = scrape(app)

    assert response.status_code == 200
    assert response.headers["content-type"] == CONTENT_TYPE
    body = response.text
    assert body.endswith("\n")

    seen = samples(body)
    assert seen["wuwaterm_translation_cache_lookups_total{result=\"hit\"}"] == "1"
    assert seen["wuwaterm_translation_cache_lookups_total{result=\"miss\"}"] == "1"
    assert seen["wuwaterm_translation_cache_entries"] == "1"
    assert int(seen["wuwaterm_translation_cache_bytes"]) > 0
    assert seen["wuwaterm_up"] == "1"
    assert seen["wuwaterm_ready"] == "1"
    # The number of requests includes this scrape the next time it is asked:
    # the counter is read after the handler for the previous one finished.
    later = samples(scrape(app).text)
    assert int(later["wuwaterm_requests_total"]) == int(
        seen["wuwaterm_requests_total"]
    ) + 1


def test_the_body_carries_nothing_a_caller_supplied(
    tmp_path: Path, sample_db: Path
) -> None:
    app = build_app(tmp_path, sample_db, metrics_enabled=True)
    response = scrape(
        app,
        headers={
            "Authorization": "Bearer wtd1.aaaaaaaaaaaaaaaa.deadbeefdeadbeefdeadbeef",
            "X-Client-Note": "caller-supplied-note-9f3c",
        },
    )

    assert response.status_code == 200
    for secret in (
        "wtd1.aaaaaaaaaaaaaaaa",
        "deadbeefdeadbeefdeadbeef",
        "caller-supplied-note-9f3c",
    ):
        assert secret not in response.text


@pytest.mark.parametrize(
    "header",
    [
        "X-Forwarded-For",
        "X-Forwarded-Proto",
        "X-Forwarded-Host",
        "Forwarded",
        "X-Real-IP",
        "X-WuwaTerm-Edge",
    ],
)
def test_any_forwarding_header_is_refused_even_from_loopback(
    tmp_path: Path, sample_db: Path, header: str
) -> None:
    app = build_app(tmp_path, sample_db, metrics_enabled=True)

    response = scrape(app, headers={header: "203.0.113.7"})

    assert response.status_code == 403
    assert response.json()["error"]["code"] == "forbidden"
    assert "wuwaterm_" not in response.text


@pytest.mark.parametrize(
    "header",
    [
        "x-forwarded-for",
        "X-FORWARDED-FOR",
        "X-Forwarded-Proto",
        "x-forwarded-host",
        "forwarded",
        "x-real-ip",
        "x-wuwATerm-edge",
    ],
)
def test_forwarding_headers_are_matched_case_insensitively(
    tmp_path: Path, sample_db: Path, header: str
) -> None:
    app = build_app(tmp_path, sample_db, metrics_enabled=True)

    # An empty value still counts: presence is the signal, not content.
    assert scrape(app, headers={header: ""}).status_code == 403


def test_a_non_loopback_peer_is_refused(tmp_path: Path, sample_db: Path) -> None:
    app = build_app(tmp_path, sample_db, metrics_enabled=True)

    response = scrape(app, client=REMOTE_PEER)

    assert response.status_code == 403
    assert "wuwaterm_" not in response.text


def test_an_ipv4_mapped_loopback_peer_is_accepted(
    tmp_path: Path, sample_db: Path
) -> None:
    app = build_app(tmp_path, sample_db, metrics_enabled=True)

    response = scrape(app, client=MAPPED_LOOPBACK_PEER)

    assert response.status_code == 200


def test_a_request_with_no_peer_address_is_refused(
    tmp_path: Path, sample_db: Path
) -> None:
    app = build_app(tmp_path, sample_db, metrics_enabled=True)

    transport_client = None
    transport = httpx.ASGITransport(app=app, client=transport_client)

    async def go():
        async with httpx.AsyncClient(
            transport=transport, base_url="http://api.test"
        ) as http:
            return await http.get("/metrics")

    response = run(go())
    assert response.status_code == 403


def test_the_address_and_header_tests_are_literal_and_independent() -> None:
    for accepted in ("127.0.0.1", "127.0.0.2", "::1", "::ffff:127.0.0.1", " 127.0.0.1 "):
        assert client_is_loopback(accepted) is True, accepted
    # A hostname is resolved, never inspected, so it is not accepted here — and
    # neither is a routable address that merely looks local.
    for refused in (
        "localhost",
        "",
        "   ",
        None,
        12345,
        "0.0.0.0",
        "::",
        "::ffff:8.8.8.8",
        "10.0.0.1",
        "127.0.0.1.nip.io",
    ):
        assert client_is_loopback(refused) is False, refused

    assert carries_edge_header(["accept", "x-forwarded-for"]) is True
    assert carries_edge_header(["ACCEPT", "Forwarded"]) is True
    assert carries_edge_header(["accept", "X-WuwaTerm-Edge"]) is True
    # The scheme-only header a minimal reverse proxy sets, and the host one:
    # a proxy that adds neither the address header nor this one would otherwise
    # re-publish the endpoint without meaning to.
    assert carries_edge_header(["accept", "X-Forwarded-Proto"]) is True
    assert carries_edge_header(["accept", "X-Forwarded-Host"]) is True
    assert carries_edge_header(["accept", "x-forwarded-for-extra"]) is False
    # An almost-name is not the name: the check is on the exact header, not a
    # prefix of a family.
    assert carries_edge_header(["accept", "x-wuwaterterm-edge"]) is False
    assert carries_edge_header(["accept", None, 7]) is False

    # A forwarding header wins over a loopback peer: that is the shape of a
    # reverse proxy sitting on the same host.
    assert allow_scrape("127.0.0.1", ["x-forwarded-for"]) is False
    assert allow_scrape("127.0.0.1", ["accept"]) is True
    assert allow_scrape(REMOTE_PEER[0], ["accept"]) is False


def test_the_document_is_well_formed_exposition_text() -> None:
    runtime = {
        "requests": {
            "total": 3,
            "succeeded": 2,
            "client_error": 0,
            "server_error": 1,
            "timed_out": 0,
            "client_gone": 0,
        },
        "llm": {
            "requests": 2,
            "succeeded": 1,
            "timed_out": 0,
            "failed": 1,
            "calls_total": 4,
        },
        "strategy": {"transient_retry": {"attempts": 1, "succeeded": 1}},
    }
    cache = {"hits": 5, "misses": 1, "evictions": 0, "entries": 1, "bytes": 64}

    body = render_metrics(runtime=runtime, cache=cache, ready=False)

    assert body.endswith("\n")
    declared: dict[str, str] = {}
    seen: set[str] = set()
    for line in body.splitlines():
        assert line, "a blank line would split the document"
        if line.startswith("# HELP "):
            name, _, help_text = line[len("# HELP "):].partition(" ")
            assert name.startswith("wuwaterm_"), line
            assert help_text, line
            assert name not in declared, line
            declared[name] = "help"
            continue
        if line.startswith("# TYPE "):
            name, _, kind = line[len("# TYPE "):].partition(" ")
            assert declared.get(name) == "help", line
            assert kind in ("counter", "gauge"), line
            declared[name] = kind
            continue
        match = SAMPLE.fullmatch(line)
        assert match, line
        name = match.group("name")
        assert declared.get(name) in ("counter", "gauge"), line
        seen.add(name)

    # No family is declared without a sample, and HELP always precedes TYPE and
    # the samples it describes.
    assert seen == set(declared)
    # Every family is a fixed name; the only label set is the two-valued cache
    # result, so a scrape can never add a series.
    labelled = {line for line in body.splitlines() if "{" in line}
    assert labelled == {
        'wuwaterm_translation_cache_lookups_total{result="hit"} 5',
        'wuwaterm_translation_cache_lookups_total{result="miss"} 1',
    }
    assert 'wuwaterm_ready 0' in body
    assert 'wuwaterm_llm_transient_retry_attempts_total 1' in body


def test_a_malformed_source_is_a_defect_not_a_zero() -> None:
    runtime = {
        "requests": {"total": "3"},
        "llm": {"requests": 0, "succeeded": 0, "timed_out": 0, "failed": 0, "calls_total": 0},
        "strategy": {"transient_retry": {"attempts": 0, "succeeded": 0}},
    }
    cache = {"hits": 0, "misses": 0, "evictions": 0, "entries": 0, "bytes": 0}

    with pytest.raises(TypeError):
        render_metrics(runtime=runtime, cache=cache, ready=True)


def test_the_metrics_route_is_not_part_of_the_published_contract(
    tmp_path: Path, sample_db: Path
) -> None:
    enabled = build_app(tmp_path, sample_db, metrics_enabled=True).openapi()
    disabled = build_app(tmp_path, sample_db, metrics_enabled=False).openapi()

    assert "/metrics" not in enabled["paths"]
    assert "/metrics" not in disabled["paths"]
    # Turning the endpoint on does not describe it, so it cannot move.
    assert json.dumps(enabled, sort_keys=True) == json.dumps(disabled, sort_keys=True)


def test_the_switch_is_off_unless_the_operator_asks_for_it(
    monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("WUWATERM_API_METRICS_ENABLED", raising=False)
    assert ApiSettings.from_env().metrics_enabled is False

    monkeypatch.setenv("WUWATERM_API_METRICS_ENABLED", "")
    assert ApiSettings.from_env().metrics_enabled is False

    for raw in ("1", "true", "TRUE", " yes ", "on"):
        monkeypatch.setenv("WUWATERM_API_METRICS_ENABLED", raw)
        settings = ApiSettings.from_env()
        assert settings.metrics_enabled is True, raw
        assert settings.metrics_enabled_raw == raw.strip(), raw

    for raw in ("0", "false", "no", "off", "OFF"):
        monkeypatch.setenv("WUWATERM_API_METRICS_ENABLED", raw)
        assert ApiSettings.from_env().metrics_enabled is False, raw


def test_an_unrecognised_word_refuses_to_serve_rather_than_silently_staying_off(
    tmp_path: Path, sample_db: Path
) -> None:
    for accepted in ("", "  ", "1", "yes", "0", "off", " TRUE "):
        validate_metrics_enabled_setting(accepted)

    for refused in ("enabled", "y", "2", "tru", "on;off"):
        with pytest.raises(ApiConfigError):
            validate_metrics_enabled_setting(refused)
    # Settings never reflect a raw environment value back.
    with pytest.raises(ApiConfigError) as raised:
        validate_metrics_enabled_setting("s3cr3t-looking-value-7a1")
    assert "s3cr3t-looking-value-7a1" not in str(raised.value)

    # `from_env` stays lenient so a typo cannot block `device revoke`; the
    # application constructor is where it is refused.
    settings = ApiSettings(
        db_path=sample_db,
        device_db_path=tmp_path / "api-state" / "devices.db",
        metrics_enabled_raw="enabled",
    )
    with pytest.raises(ApiConfigError):
        create_app(settings)


def test_the_setting_is_documented_where_operators_read_it() -> None:
    compose = (ROOT / "deploy" / "docker-compose.yml").read_text(encoding="utf-8")
    api_section = compose.split("  wuwaterm-api:", 1)[1].split("  wuwaterm-builder:", 1)[0]
    example = (ROOT / ".env.example").read_text(encoding="utf-8")

    assert "WUWATERM_API_METRICS_ENABLED=0" in example
    # Nothing in the Compose file turns the endpoint on: exposing it is the
    # operator's line to edit, in their own .env, not a default.
    assert "WUWATERM_API_METRICS_ENABLED" not in api_section


def test_readiness_reports_the_probe_readyz_answers(
    tmp_path: Path, sample_db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Readiness is the same probe /readyz reads, so it must be able to say no."""
    app = build_app(tmp_path, sample_db, metrics_enabled=True)
    assert samples(scrape(app).text)["wuwaterm_ready"] == "1"

    def unavailable() -> int:
        raise sqlite3.DatabaseError("dictionary is unreadable")

    monkeypatch.setattr(app.state.term_service, "term_count", unavailable)

    response = scrape(app)

    assert response.status_code == 200
    assert samples(response.text)["wuwaterm_ready"] == "0"
