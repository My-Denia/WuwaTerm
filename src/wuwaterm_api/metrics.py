"""Prometheus exposition for the loopback-only ``GET /metrics`` endpoint.

``/healthz`` and ``/readyz`` answer one question each — is the process serving,
and can the dictionary be read — and say nothing else. The rest of what an
operator needs when the service is slow is already counted in this process: the
runtime metrics in :mod:`wuwaterm.request_trace` and the bounded translation
cache. Until now those numbers were reachable only as log lines. A scraper needs
numbers, not sentences.

Deliberate limits, in the order they matter:

* **No third-party dependency.** ``prometheus_client`` would be another package
  in the runtime image, kept current for a few dozen series in a text format
  that is a handful of lines each. The escaping is three replacements. Nothing
  here runs when the endpoint is off, and nothing here is imported by a code
  path that serves a request.
* **Integer counters only, no derived rates.** A rate exported as a gauge is the
  rate over the process lifetime, not over the scrape interval, and a scraper
  that computes it from two samples can never be talked into believing the
  wrong interval. The latency summaries in the runtime snapshot are likewise
  left out: they describe a bounded ring of the last N requests, so they are not
  cumulative and cannot be aggregated across processes.
* **Low cardinality or nothing.** Every series has a fixed name and at most a
  label whose value is one of a module constant vocabulary. Two maps in the
  runtime snapshot are deliberately NOT exported: the thinking-mode counts can
  hold a ``custom:<8 hex>`` fingerprint, whose value space is open, and the
  per-direction table adds a second label dimension for a number the aggregate
  already carries. One series per family forever, not one per request.
* **One writer per series.** Cache lookups are counted twice in this process: by
  the store itself (hits, misses, evictions, entries, bytes) and by the
  per-request trace, which aggregates the same lookups into the runtime
  snapshot. Only the store is exported, so one scrape can never show two
  different numbers under one name.
* **No caller-supplied text.** Every value is an integer this process counted or
  a boolean it measured. There is no code path here that copies a request, a
  device id, a credential or a translation into the body.

What the endpoint answers is decided in :mod:`wuwaterm_api.app`; whether it may
answer at all is :func:`allow_scrape` here, next to the address test it depends
on, so both can be exercised without building an application.
"""

from __future__ import annotations

import ipaddress
import re
from typing import Any, Iterable, Mapping

# Prometheus text exposition format 0.0.4. The charset is part of the required
# value, not an HTTP default: a client that assumes ISO-8859-1 would misread a
# label, and there is no label here that is not pure ASCII anyway.
CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"

PREFIX = "wuwaterm_"

# The proxy headers this deployment can put in front of the API (ADR 0012: one
# reverse proxy route, loopback target). A request that carries any of them did
# not originate on this host's loopback stack by itself — something forwarded it
# — and a forwarded request must never be able to read process counters. Matched
# case-insensitively; presence alone is enough, so an empty value is refused
# too.
EDGE_HEADERS = frozenset(
    {"x-forwarded-for", "forwarded", "x-real-ip", "x-wuwaterm-edge"}
)

_METRIC_NAME = re.compile(r"[a-zA-Z_:][a-zA-Z0-9_:]*")
_LABEL_NAME = re.compile(r"[a-zA-Z_][a-zA-Z0-9_]*")


def client_is_loopback(host: object) -> bool:
    """Return whether ``host`` is a literal loopback address.

    ``::1``, any ``127.0.0.0/8`` address and an IPv4-mapped IPv6 loopback
    (``::ffff:127.0.0.1``, which is what a dual-stack listener reports for an
    IPv4 client) are loopback. Everything else is not, including a hostname:
    ``localhost`` is resolved and therefore not accepted, for the same reason
    :func:`wuwaterm_api.settings.validate_loopback_bind` does not accept it. A
    missing peer address is not loopback either.
    """
    if not isinstance(host, str):
        return False
    candidate = host.strip()
    if not candidate:
        return False
    try:
        address = ipaddress.ip_address(candidate)
    except ValueError:
        return False
    # ``is_loopback`` on an IPv6Address is only true for ``::1`` in older
    # interpreters, so unwrap the mapped form first and read the test on the
    # address family that actually came in.
    mapped = getattr(address, "ipv4_mapped", None)
    if mapped is not None:
        address = mapped
    return address.is_loopback


def carries_edge_header(names: Iterable[object]) -> bool:
    """Return whether any header name is a proxy forwarding header."""
    for name in names:
        if isinstance(name, str) and name.strip().lower() in EDGE_HEADERS:
            return True
    return False


def allow_scrape(client_host: object, header_names: Iterable[object]) -> bool:
    """Return whether this request may read the metrics body.

    Both conditions are required and neither is a substitute for the other: a
    loopback peer with a forwarding header is exactly what a reverse proxy on
    this host looks like, and it must be refused.
    """
    return not carries_edge_header(header_names) and client_is_loopback(
        client_host
    )


def _count(source: Mapping[str, Any], *path: str) -> int:
    """Read one integer counter out of a nested snapshot.

    A missing or non-integer value is a defect in the caller's source, not a
    runtime condition the endpoint should paper over: an omitted series is
    indistinguishable from a zero, and a zero is a claim.
    """
    value: Any = source
    for key in path:
        value = value[key]
    if type(value) is not int:
        raise TypeError("metric source value is not an integer counter")
    return value


def _value(raw: object) -> str:
    """Render one sample value in the exposition format."""
    if type(raw) is bool or not isinstance(raw, (int, float)):
        raise TypeError("metric value is not a number")
    if isinstance(raw, float):
        if raw != raw or raw in (float("inf"), float("-inf")):
            raise ValueError("metric value is not finite")
        return repr(raw)
    return str(raw)


def _escape_label_value(raw: str) -> str:
    """Escape one label value as the exposition format requires.

    Backslash, double quote and newline, in that order: the backslash first, so
    the escape it introduces is not escaped again.
    """
    return raw.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def render_metrics(
    *,
    runtime: Mapping[str, Any],
    cache: Mapping[str, Any],
    ready: bool,
) -> str:
    """Render the current counters as a Prometheus 0.0.4 text body.

    ``runtime`` is :meth:`wuwaterm.request_trace.RuntimeMetrics.snapshot` and
    ``cache`` is :meth:`wuwaterm.translation_cache.TranslationCache.stats`, so
    the numbers are the ones the service already keeps; ``ready`` is the same
    probe ``GET /readyz`` reads. The body ends with a newline, which the format
    requires to terminate the last sample.
    """
    lines: list[str] = []
    declared: set[str] = set()

    def family(name: str, kind: str, help_text: str) -> None:
        if not name.startswith(PREFIX) or not _METRIC_NAME.fullmatch(name):
            raise ValueError("metric name is not a valid wuwaterm_ family")
        if name in declared:
            raise ValueError("metric family is declared twice")
        if kind not in ("counter", "gauge"):
            raise ValueError("metric family has an unsupported type")
        if not help_text or "\n" in help_text:
            raise ValueError("metric family help must be a single line")
        declared.add(name)
        lines.append(f"# HELP {name} {help_text}")
        lines.append(f"# TYPE {name} {kind}")

    def sample(name: str, value: object, *, labels: tuple[tuple[str, str], ...] = ()) -> None:
        if name not in declared:
            raise ValueError("metric sample has no declared family")
        rendered = name
        if labels:
            for key, _text in labels:
                if not _LABEL_NAME.fullmatch(key):
                    raise ValueError("metric label name is invalid")
            rendered += "{" + ",".join(
                f'{key}="{_escape_label_value(text)}"'
                for key, text in labels
            ) + "}"
        lines.append(f"{rendered} {_value(value)}")

    family("wuwaterm_up", "gauge", "1 while this API process is serving.")
    sample("wuwaterm_up", 1)
    family(
        "wuwaterm_ready",
        "gauge",
        "1 while the terminology database is readable, otherwise 0.",
    )
    sample("wuwaterm_ready", 1 if ready else 0)

    family(
        "wuwaterm_requests_total",
        "counter",
        "Completed HTTP requests observed by this process.",
    )
    sample("wuwaterm_requests_total", _count(runtime, "requests", "total"))
    family(
        "wuwaterm_requests_succeeded_total",
        "counter",
        "Completed HTTP requests answered with a 2xx or 3xx status.",
    )
    sample(
        "wuwaterm_requests_succeeded_total",
        _count(runtime, "requests", "succeeded"),
    )
    family(
        "wuwaterm_requests_client_error_total",
        "counter",
        "Completed HTTP requests answered with a 4xx status.",
    )
    sample(
        "wuwaterm_requests_client_error_total",
        _count(runtime, "requests", "client_error"),
    )
    family(
        "wuwaterm_requests_server_error_total",
        "counter",
        "Completed HTTP requests answered with a 5xx status, timeouts included.",
    )
    sample(
        "wuwaterm_requests_server_error_total",
        _count(runtime, "requests", "server_error"),
    )
    family(
        "wuwaterm_requests_timed_out_total",
        "counter",
        "Completed HTTP requests that ran out of their time budget. A subset of"
        " the 5xx count, not an additional outcome.",
    )
    sample(
        "wuwaterm_requests_timed_out_total",
        _count(runtime, "requests", "timed_out"),
    )
    family(
        "wuwaterm_requests_client_gone_total",
        "counter",
        "Requests whose caller disconnected before an answer was written.",
    )
    sample(
        "wuwaterm_requests_client_gone_total",
        _count(runtime, "requests", "client_gone"),
    )

    family(
        "wuwaterm_llm_requests_total",
        "counter",
        "Translation requests that involved at least one model call.",
    )
    sample("wuwaterm_llm_requests_total", _count(runtime, "llm", "requests"))
    family(
        "wuwaterm_llm_requests_succeeded_total",
        "counter",
        "Model-involving requests answered with a 2xx or 3xx status.",
    )
    sample(
        "wuwaterm_llm_requests_succeeded_total", _count(runtime, "llm", "succeeded")
    )
    family(
        "wuwaterm_llm_requests_timed_out_total",
        "counter",
        "Model-involving requests that ran out of their time budget.",
    )
    sample(
        "wuwaterm_llm_requests_timed_out_total", _count(runtime, "llm", "timed_out")
    )
    family(
        "wuwaterm_llm_requests_failed_total",
        "counter",
        "Model-involving requests that failed for a reason other than a timeout.",
    )
    sample("wuwaterm_llm_requests_failed_total", _count(runtime, "llm", "failed"))
    family(
        "wuwaterm_llm_calls_total",
        "counter",
        "Chat-completion POST attempts started, retries included.",
    )
    sample("wuwaterm_llm_calls_total", _count(runtime, "llm", "calls_total"))
    family(
        "wuwaterm_llm_transient_retry_attempts_total",
        "counter",
        "Transient retries this process started after a retryable failure.",
    )
    sample(
        "wuwaterm_llm_transient_retry_attempts_total",
        _count(runtime, "strategy", "transient_retry", "attempts"),
    )
    family(
        "wuwaterm_llm_transient_retry_succeeded_total",
        "counter",
        "Transient retries that ended in a usable answer.",
    )
    sample(
        "wuwaterm_llm_transient_retry_succeeded_total",
        _count(runtime, "strategy", "transient_retry", "succeeded"),
    )

    family(
        "wuwaterm_translation_cache_lookups_total",
        "counter",
        "Bounded translation-cache lookups by result.",
    )
    sample(
        "wuwaterm_translation_cache_lookups_total",
        _count(cache, "hits"),
        labels=(("result", "hit"),),
    )
    sample(
        "wuwaterm_translation_cache_lookups_total",
        _count(cache, "misses"),
        labels=(("result", "miss"),),
    )
    family(
        "wuwaterm_translation_cache_evictions_total",
        "counter",
        "Translation-cache entries evicted by expiry or by the entry and byte"
        " bounds.",
    )
    sample(
        "wuwaterm_translation_cache_evictions_total", _count(cache, "evictions")
    )
    family(
        "wuwaterm_translation_cache_entries",
        "gauge",
        "Translation-cache entries held right now.",
    )
    sample("wuwaterm_translation_cache_entries", _count(cache, "entries"))
    family(
        "wuwaterm_translation_cache_bytes",
        "gauge",
        "Bytes the translation cache accounts for right now.",
    )
    sample("wuwaterm_translation_cache_bytes", _count(cache, "bytes"))

    return "\n".join(lines) + "\n"
