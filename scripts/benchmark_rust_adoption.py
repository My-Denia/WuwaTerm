#!/usr/bin/env python3
"""On-demand Rust / PyO3 adoption benchmark for WuwaTerm.

Isolated-subprocess cold import/AC-build RSS, first-call and warm p50/p95 for segment,
gated select, term preparation, structure check, review-v2 and a combined request.
Pure-Python runs are asserted never to dispatch native; E2E is a component sum.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import statistics
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from wuwaterm import native_gate, native_kernel  # noqa: E402
from wuwaterm.cjk_span import native_lexicon_gate  # noqa: E402
from wuwaterm.db import connect, initialize, insert_records  # noqa: E402
from wuwaterm.lookup import TermService  # noqa: E402
from wuwaterm.models import TermRecord  # noqa: E402
from wuwaterm.native_gate import build_gated_matcher  # noqa: E402
from wuwaterm.normalize import normalize_prose_text  # noqa: E402
from wuwaterm.review import RULE_VERSION_V2, review_pair  # noqa: E402
from wuwaterm.structural_checks import check_segment_structure  # noqa: E402
from wuwaterm.term_matching import TermSpanMatcher, select_term_spans  # noqa: E402
from wuwaterm.term_preparation import new_placeholder_prefix, prepare_term_segment  # noqa: E402


def _measure(fn: Callable[[], Any], *, warmup: int, iterations: int) -> dict[str, float]:
    """One first call, then warm samples: first/p50/p95 in milliseconds."""

    def _once() -> float:
        t0 = time.perf_counter()
        fn()
        return (time.perf_counter() - t0) * 1000.0

    first_ms = _once()
    for _ in range(max(0, warmup - 1)):
        fn()
    ordered = sorted(_once() for _ in range(iterations))
    p95 = ordered[max(0, min(len(ordered) - 1, round(len(ordered) * 0.95) - 1))]
    return {"first_ms": round(first_ms, 4), "p50_ms": round(statistics.median(ordered), 4),
            "p95_ms": round(p95, 4)}

_RSS_HELPER = """
import json, resource, sys, time
from pathlib import Path
def _rss():
    status = Path('/proc/self/status')
    if status.is_file():
        for line in status.read_text().splitlines():
            if line.startswith('VmRSS:'):
                return int(line.split()[1]) / 1024.0
    maxrss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return maxrss / (1024.0 * 1024.0 if sys.platform == 'darwin' else 1024.0)
"""


def _isolated(setup: str, body: str, *, runs: int, extra: str = "") -> dict[str, float]:
    """Run ``setup`` then time ``body`` in fresh interpreters; return medians."""
    code = "\n".join(
        [
            _RSS_HELPER, setup, "rss_before = _rss()", "t0 = time.perf_counter()", body,
            "payload = {'ms': (time.perf_counter() - t0) * 1000.0,",
            "           'rss_before_mib': rss_before, 'rss_after_mib': _rss()}",
            extra + "\nprint(json.dumps(payload))",
        ]
    )
    env = dict(os.environ, PYTHONPATH=str(SRC_DIR))
    rows = []
    for _ in range(runs):
        proc = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True,
                              text=True, check=True)
        rows.append(json.loads(proc.stdout))
    numeric = [key for key, value in rows[0].items() if isinstance(value, (int, float))]
    return {key: round(statistics.median(row[key] for row in rows), 3) for key in numeric}


def _cold_import(stmt: str, *, runs: int) -> dict[str, float]:
    row = _isolated("", stmt, runs=runs)
    return {"median_ms": row["ms"], "rss_mib": row["rss_after_mib"]}

def _ac_setup(db_path: Path | None) -> str:
    tail = "\nsurfaces = [surface for surface, _ in lockable]"
    if db_path is not None and db_path.is_file():
        return (
            "from wuwaterm.lookup import TermService\n"
            "from wuwaterm.term_matching import exact_lockable_sources\n"
            f"lockable = exact_lockable_sources(TermService({str(db_path)!r}).entries())"
            + tail
        )
    return (
        "import sys\n"
        f"sys.path.insert(0, {str(ROOT / 'scripts')!r})\n"
        "from benchmark_rust_adoption import _synthetic_surfaces\n"
        "lockable = _synthetic_surfaces(2000)" + tail
    )


def _ac_build(mode: str, *, db_path: Path | None, runs: int) -> dict[str, Any]:
    """AC build time and RSS delta in a clean subprocess, no MultiText heap churn."""
    setup = _ac_setup(db_path)
    if mode == "native_only":
        setup += ("\nfrom wuwaterm import native_kernel\n"
                  "assert native_kernel.native_kernel_available()")
        body = "scanner = native_kernel.TermScanner(surfaces, prefer_native=True)"
    else:
        body = ("from wuwaterm.term_matching import TermSpanMatcher\n"
                "matcher = TermSpanMatcher.build(lockable, include_plural=False)")
    row = _isolated(setup, body, runs=runs, extra="payload['surfaces'] = len(surfaces)")
    return {
        "available": True, "isolated_subprocess": True, "surface_count": int(row["surfaces"]),
        "build_ms": row["ms"], "rss_before_mib": row["rss_before_mib"],
        "rss_after_mib": row["rss_after_mib"],
        "rss_delta_mib": max(0.0, round(row["rss_after_mib"] - row["rss_before_mib"], 2)),
    }


_ZH_UNIT = (
    "在黑海岸的共鸣者汐汐开启了声骸技能，准备前往今州城处理v3.7版本更新（1.2倍效率）。"
    "共鸣解放与共鸣回路将在3.5秒内完成充能，🌊请注意延奏技能与变奏技能衔接。\n"
)
_EN_UNIT = (
    "The Resonator in The Black Shores activated Echo Skill at Jinzhou for v3.7 "
    "(1.2x rate). Resonance Liberation and Forte Circuit charge within 3.5 seconds "
    "before Outro Skill.\n"
)


def _synthetic_surfaces(count: int = 2000) -> tuple[tuple[str, tuple[str, str]], ...]:
    base = [("声骸", "Echo"), ("声骸技能", "Echo Skill"), ("共鸣者", "Resonator"),
            ("黑海岸", "The Black Shores"), ("今州城", "Jinzhou"), ("鸣潮", "Wuthering Waves"),
            ("共鸣解放", "Resonance Liberation"), ("共鸣回路", "Forte Circuit"),
            ("变奏技能", "Intro Skill"), ("延奏技能", "Outro Skill")]
    items = [(zh, (zh, en)) for zh, en in base] + [(en, (zh, en)) for zh, en in base[:5]]
    while len(items) < count:
        idx = len(items)
        zh, en = f"合成术语{idx:04d}", f"SyntheticTerm{idx:04d}"
        items += [(zh, (zh, en)), (en, (zh, en))]
    return tuple(items[:count])


def _synthetic_text(target_scalars: int, unit: str) -> str:
    return (unit * max(1, target_scalars // len(unit) + 2))[:target_scalars]

def _load_workloads(data_dir: Path | None) -> dict[str, Any]:
    db_path = data_dir / "cjk-census-3.7.db" if data_dir is not None else None
    if db_path is not None and db_path.is_file():
        service = TermService(db_path)
        try:
            lockable = service.snapshot().lockable_snapshot().eligible_lockable
        finally:
            service.close()
    else:
        db_path, lockable = None, _synthetic_surfaces(2000)
    return {"db_path": db_path, "lockable": lockable,
            "long_2000": (_synthetic_text(2000, _ZH_UNIT), _synthetic_text(2000, _EN_UNIT))}


def _synthetic_db(path: Path, lockable: tuple[tuple[str, tuple[str, str]], ...]) -> Path:
    unique = dict.fromkeys((zh, en) for _, (zh, en) in lockable if zh and en)
    records = [TermRecord("term", "bench/synthetic.json", str(index), f"k{index}", zh, en)
               for index, (zh, en) in enumerate(list(unique)[:300])]
    with connect(path) as conn:
        initialize(conn)
        conn.executemany("INSERT INTO metadata(key, value) VALUES (?, ?)",
                         [("schema_version", "2"), ("source_commit", "synthetic-bench")])
        insert_records(conn, records)
    return path


@contextmanager
def _pure_python_group() -> Iterator[list[str]]:
    """Run the baseline with the Rust gate off; record any native dispatch left."""
    from wuwaterm import cjk_span

    calls: list[str] = []
    targets = [(native_kernel, "_load_native_module", "kernel"),
               (native_gate, "load_native_module", "gate")]
    originals = [(obj, attr, getattr(obj, attr)) for obj, attr, _ in targets]

    def _counting(name: str, loader: Callable[..., Any]) -> Callable[..., Any]:
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            module = loader(*args, **kwargs)
            if module is not None:
                calls.append(name)
            return module

        return wrapper

    for obj, attr, name in targets:
        setattr(obj, attr, _counting(name, getattr(obj, attr)))
    gate, tried = cjk_span._NATIVE_GATE, cjk_span._NATIVE_GATE_TRIED
    cjk_span._NATIVE_GATE, cjk_span._NATIVE_GATE_TRIED = None, True
    try:
        yield calls
    finally:
        cjk_span._NATIVE_GATE, cjk_span._NATIVE_GATE_TRIED = gate, tried
        for obj, attr, loader in originals:
            setattr(obj, attr, loader)


def run_benchmark(
    *, quick: bool, data_dir: Path | None,
    warmup: int | None = None, iterations: int | None = None,
) -> dict[str, Any]:
    w_iters = warmup if warmup is not None else (1 if quick else 3)
    n_iters = iterations if iterations is not None else (5 if quick else 20)
    if data_dir is None or not data_dir.is_dir():
        data_dir = ROOT / "data" if (ROOT / "data").is_dir() else None
    workloads = _load_workloads(data_dir)
    lockable = workloads["lockable"]
    src, tgt = workloads["long_2000"]
    native_available = native_kernel.native_kernel_available()
    digit_parity = (
        native_kernel._native_digit_parity_ok(native_kernel._load_native_module())
        if native_available else None
    )

    cold_runs = 2 if quick else 5
    baseline = _cold_import("pass", runs=cold_runs)
    spans = _cold_import("import wuwaterm.text_spans, wuwaterm.segmentation", runs=cold_runs)
    spans["rss_delta_mib"] = round(spans["rss_mib"] - baseline["rss_mib"], 2)
    pyo3: dict[str, Any] = {"available": False}
    if native_available:
        pyo3 = _cold_import("import _wuwaterm_text_kernel", runs=cold_runs)
        pyo3.update(available=True, rss_delta_mib=round(pyo3["rss_mib"] - baseline["rss_mib"], 2))
    ac_runs = 2 if quick else 3
    ac_isolated = {
        mode: _ac_build(mode, db_path=workloads["db_path"], runs=ac_runs)
        for mode in ("python_only", "native_only")
        if native_available or mode == "python_only"
    }
    ac_isolated.setdefault("native_only", {"available": False})

    py_matcher = TermSpanMatcher.build(lockable, include_plural=False)
    native_matcher: TermSpanMatcher | None = None
    if native_available and (gate := native_lexicon_gate()) is not None:
        native_matcher = TermSpanMatcher.build(
            lockable,
            include_plural=False,
            native_factory=lambda patterns: build_gated_matcher(patterns, gate),
        )

    def _lock(text: str, matcher: Any) -> Any:
        return prepare_term_segment(
            text, lockable=lockable, context_text=text, context_offset=0,
            categories={}, reference_only=frozenset(), to_chinese=None,
            allow_plural_inflection=False, nfkc_spellings=frozenset(),
            placeholder_prefix=new_placeholder_prefix(text), matcher=matcher,
        )

    def _request(matcher: Any, prefer_native: bool) -> None:
        norm = normalize_prose_text(src)
        native_kernel.segment_text(norm, prefer_native=prefer_native)
        _lock(norm, matcher)
        check_segment_structure(src, tgt, prefer_native=prefer_native)

    rows: list[tuple[str, Callable[[], Any], Callable[[], Any] | None]] = [
        ("segment_text", lambda: native_kernel.segment_text(src, prefer_native=False),
         (lambda: native_kernel.segment_text(src, prefer_native=True))
         if native_available and digit_parity else None),
        ("select_term_spans",
         lambda: select_term_spans(src, lockable, src, 0, matcher=py_matcher),
         (lambda: select_term_spans(src, lockable, src, 0, matcher=native_matcher))
         if native_matcher else None),
        ("term_preparation", lambda: _lock(src, py_matcher),
         (lambda: _lock(src, native_matcher)) if native_matcher else None),
        ("structure_check", lambda: check_segment_structure(src, tgt, prefer_native=False),
         (lambda: check_segment_structure(src, tgt, prefer_native=True))
         if native_available and digit_parity else None),
        ("single_request", lambda: _request(py_matcher, False),
         (lambda: _request(native_matcher, True)) if native_matcher and digit_parity else None),
    ]
    with _pure_python_group() as calls:
        pure_stats = {
            name: _measure(py_fn, warmup=w_iters, iterations=n_iters)
            for name, py_fn, _ in rows
        }
    if calls:
        raise AssertionError(f"pure-Python path dispatched {calls[:3]} to native")
    components = {
        name: {"python": pure_stats[name],
               "native": _measure(native_fn, warmup=w_iters, iterations=n_iters)
               if native_fn else None}
        for name, _, native_fn in rows
    }

    with tempfile.TemporaryDirectory(prefix="wuwaterm-bench-") as tmpdir:
        db_path = workloads["db_path"] or _synthetic_db(Path(tmpdir) / "bench.db", lockable)

        def _review(prefer_native: bool) -> dict[str, float]:
            service, iters = TermService(db_path), max(1, min(n_iters, 10))
            def call() -> Any:
                return review_pair(service, src, tgt, "en", review_version=RULE_VERSION_V2)
            try:
                if prefer_native:
                    return _measure(call, warmup=w_iters, iterations=iters)
                with _pure_python_group() as calls, mock.patch.dict(
                    os.environ, {"WUWATERM_DISABLE_NATIVE_KERNEL": "1"}
                ):
                    stats = _measure(call, warmup=w_iters, iterations=iters)
                if calls:
                    raise AssertionError(f"review-v2 pure path dispatched {calls[:3]} to native")
                return stats
            finally:
                service.close()

        review = {"python": _review(False), "native": _review(True) if native_available else None}

    return {
        "schema_version": "rust-adoption-bench-v2",
        "mode": "quick" if quick else "full",
        "environment": {
            "python_version": platform.python_version(),
            "platform": f"{sys.platform}-{platform.machine()}",
            "native_kernel_available": native_available,
            "native_digit_parity_ok": digit_parity,
        },
        "cold_start": {
            "python_baseline": baseline, "python_text_spans_import": spans,
            "pyo3_module_import": pyo3, "ac_build_isolated": ac_isolated,
        },
        "product_workflows": {
            "long_2000": {"source_scalars": len(src), "target_scalars": len(tgt),
                          "components": components},
            "review_v2": {"review_version": RULE_VERSION_V2, **review},
        },
    }


def format_markdown(report: dict[str, Any]) -> str:
    env = report["environment"]
    lines = [
        f"# Rust / PyO3 Adoption Benchmark ({report['mode']})", "",
        f"- Python `{env['python_version']}`, `{env['platform']}`",
        f"- native `{env['native_kernel_available']}` (digit parity "
        f"`{env['native_digit_parity_ok']}`)", "",
        "| Metric | Python p50 / p95 (ms) | Rust p50 / p95 (ms) | Speedup |",
        "| --- | --- | --- | --- |",
    ]

    def _cell(stats: dict[str, Any] | None) -> str:
        p50 = stats.get("p50_ms", stats.get("build_ms")) if stats else None
        return "-" if p50 is None else f"{p50:.4f} / {stats.get('p95_ms', p50):.4f}"

    components = report["product_workflows"]["long_2000"]["components"]
    ac = report["cold_start"]["ac_build_isolated"]
    review = report["product_workflows"]["review_v2"]
    rows = [("AC build (isolated)", ac["python_only"], ac["native_only"]),
            ("review-v2", review["python"], review["native"])]
    rows += [(name, item["python"], item["native"]) for name, item in components.items()]
    for label, py_stats, native_stats in rows:
        py_p50 = (py_stats or {}).get("p50_ms", (py_stats or {}).get("build_ms"))
        native_p50 = (native_stats or {}).get("p50_ms", (native_stats or {}).get("build_ms"))
        speedup = f"{py_p50 / native_p50:.2f}x" if py_p50 and native_p50 else "-"
        lines.append(f"| {label} | {_cell(py_stats)} | {_cell(native_stats)} | {speedup} |")

    request = components["single_request"]
    lines += ["", f"- single request first call: Python `{request['python']['first_ms']}` ms, "
              f"Rust `{request['native']['first_ms'] if request['native'] else '-'}` ms",
              "", "E2E is a component sum; warm p50/p95 is the metric."]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Measure Rust / PyO3 adoption (on demand).")
    parser.add_argument("--json", action="store_true", help="Emit JSON instead of Markdown")
    parser.add_argument("--json-out", type=Path, default=None, help="Also write JSON here")
    parser.add_argument("--quick", action="store_true", help="Fast CI-friendly subset")
    parser.add_argument("--data-dir", type=Path, default=None)
    parser.add_argument("--wheel-path", type=Path, default=None, help="Accepted, not measured")
    args = parser.parse_args(argv)

    report = run_benchmark(quick=args.quick, data_dir=args.data_dir)
    text = json.dumps(report, ensure_ascii=False, indent=2)
    print(text if args.json else format_markdown(report))
    if args.json_out is not None:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(text + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
