#!/usr/bin/env python3
"""Four-window chunking probe over real long documents.

The translator cuts long text with ``segmentation-v1`` at a 1,800-scalar window.
Every segment is a separate model call that repeats the whole system prompt, so
a wider window trades fewer calls and less repeated prompt against longer
requests and a coarser context. This probe measures that trade on local
manuscripts for ``1800 / 3000 / 4500 / 6000`` and reports, per window:

* segment and call counts (an empty core is never sent);
* hard cuts, largest and mean core;
* paragraph boundaries kept on a segment boundary;
* base-window boundary retention (how many 1,800 boundaries survive);
* repeated system-prompt tokens and the saving against 1,800;
* the three ``DocLedger`` policies (``legacy_tail`` / ``auto_off`` /
  ``auto_advisory``) replayed on documents that have a reference translation.

``--live`` additionally translates every segment of the selected windows
through the configured endpoint with a 45 s timeout, and reports P50/P95/max
latency and a gate result. The quality gate ("required attribution / reference /
consistency fixes down 30 %") needs the W1-4 Dev gold set; until it exists the
gate is reported as undecided, never as a made-up number.

Offline by default: no network request, no API key, no model.
"""

from __future__ import annotations

import argparse
import asyncio
import bisect
from dataclasses import dataclass
import json
import math
from pathlib import Path
import statistics
import sys
import time
from typing import Awaitable, Callable, Sequence

SCRIPT_DIR = Path(__file__).resolve().parent
ROOT = SCRIPT_DIR.parent
for candidate in (SCRIPT_DIR, ROOT / "src"):
    if str(candidate) not in sys.path:
        sys.path.insert(0, str(candidate))

from probe_document_brief import (  # noqa: E402
    AUTHORITY_AUTO,
    AUTHORITY_OFFICIAL,
    AUTHORITY_USER,
    LEDGER_MODE_AUTO_OFF,
    LEDGER_MODES,
    DocLedger,
    Document,
    LedgerSimulation,
    estimate_tokens,
    load_documents,
    load_rendering_rows,
    run_ledger_simulation,
)
from wuwaterm.document_anchor import (  # noqa: E402
    MAX_DOCUMENT_ANCHOR_ESTABLISHED_RENDERINGS,
    DocumentAnchor,
    EstablishedRendering,
    extract_established_renderings,
)
from wuwaterm.llm_transport import (  # noqa: E402
    LLMTranslationError,
    llm_configured,
    post_chat_completion,
    resolve_llm_config,
)
from wuwaterm.semantic_review import ContextBefore  # noqa: E402
from wuwaterm.segmentation import segment_text  # noqa: E402
from wuwaterm.text_spans import paragraph_ranges  # noqa: E402
from wuwaterm.translation_plan import (  # noqa: E402
    TranslationPlan,
    build_translation_prompt,
)

WINDOWS: tuple[int, ...] = (1800, 3000, 4500, 6000)
DEFAULT_TIMEOUT_SECONDS = 45.0
DEFAULT_MAX_REQUESTS = 40
QUALITY_GATE_DROP = 0.30


# ---------------------------------------------------------------------------
# Offline window statistics
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class WindowStats:
    window: int
    segments: int
    calls: int
    empty_core_segments: int
    hard_cut_segments: int
    total_core: int
    max_core: int
    mean_core: float
    paragraphs: int
    paragraphs_split: int
    boundary_retention_vs_base: float | None
    system_prompt_tokens: int
    repeated_prompt_tokens: int
    prompt_token_savings_vs_base: int

    def to_dict(self) -> dict[str, object]:
        return {
            "window": self.window,
            "segments": self.segments,
            "calls": self.calls,
            "empty_core_segments": self.empty_core_segments,
            "hard_cut_segments": self.hard_cut_segments,
            "total_core": self.total_core,
            "max_core": self.max_core,
            "mean_core": round(self.mean_core, 1),
            "paragraphs": self.paragraphs,
            "paragraphs_split": self.paragraphs_split,
            "paragraph_keep_rate": (
                None
                if not self.paragraphs
                else round(1 - self.paragraphs_split / self.paragraphs, 4)
            ),
            "boundary_retention_vs_base": self.boundary_retention_vs_base,
            "system_prompt_tokens": self.system_prompt_tokens,
            "repeated_prompt_tokens": self.repeated_prompt_tokens,
            "prompt_token_savings_vs_base": self.prompt_token_savings_vs_base,
        }


def segment_starts(text: str, window: int) -> tuple[int, ...]:
    """Starts of the segments that would actually be sent (non-empty core)."""
    return tuple(
        segment.start
        for segment in segment_text(text, window)
        if segment.core_end > segment.core_start
    )


def analyze_window(
    text: str,
    window: int,
    *,
    base_starts: Sequence[int] | None = None,
    base_repeated_prompt_tokens: int | None = None,
    system_prompt_tokens: int = 0,
) -> WindowStats:
    """Measure one window on one document.

    ``boundary_retention_vs_base`` is the share of the 1,800-window segment
    starts that are still segment starts at this window; a wider window that
    keeps a boundary kept its paragraph whole. ``paragraph_keep_rate`` is the
    share of paragraphs that no segment boundary cuts through.
    """
    segments = segment_text(text, window)
    sent = [item for item in segments if item.core_end > item.core_start]
    starts = {item.start for item in sent}
    paragraphs = paragraph_ranges(text)
    ordered_starts = sorted(starts)
    split = 0
    for start, end in paragraphs:
        index = bisect.bisect_right(ordered_starts, start)
        if index < len(ordered_starts) and ordered_starts[index] < end:
            split += 1
    retention: float | None = None
    if base_starts is not None:
        base = tuple(offset for offset in base_starts if offset)
        retention = (
            1.0
            if not base
            else round(sum(1 for offset in base if offset in starts) / len(base), 4)
        )
    cores = [item.core_end - item.core_start for item in sent]
    repeated = len(sent) * system_prompt_tokens
    savings = (
        0
        if base_repeated_prompt_tokens is None
        else base_repeated_prompt_tokens - repeated
    )
    return WindowStats(
        window=window,
        segments=len(segments),
        calls=len(sent),
        empty_core_segments=len(segments) - len(sent),
        hard_cut_segments=sum(1 for item in segments if item.hard_cut),
        total_core=sum(cores),
        max_core=max(cores, default=0),
        mean_core=(sum(cores) / len(cores)) if cores else 0.0,
        paragraphs=len(paragraphs),
        paragraphs_split=split,
        boundary_retention_vs_base=retention,
        system_prompt_tokens=system_prompt_tokens,
        repeated_prompt_tokens=repeated,
        prompt_token_savings_vs_base=savings,
    )


def system_prompt_tokens(*, to_chinese: bool = False) -> int:
    """Token estimate of the production system prompt for a minimal plan.

    One fixed number per direction makes the repeated-prompt comparison across
    windows honest. A real segment can add dictionary or register lines on top;
    this is the floor every call pays.
    """
    plan = TranslationPlan(
        "", "", "", (), (), to_chinese, context=_ProbeContext(before=None)
    )
    built = build_translation_prompt(plan)
    return estimate_tokens(built.messages[0]["content"])


# ---------------------------------------------------------------------------
# Ledger mode comparison
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ModeTotals:
    mode: str
    runs: int
    authoritative_entries: int = 0
    advisory_entries: int = 0
    suppressed_auto: int = 0
    hard_violations: int = 0
    advisory_warnings: int = 0
    before_chars: int = 0

    def plus(self, simulation: LedgerSimulation) -> "ModeTotals":
        return ModeTotals(
            mode=self.mode,
            runs=self.runs + 1,
            authoritative_entries=self.authoritative_entries
            + simulation.authoritative_entries,
            advisory_entries=self.advisory_entries + simulation.advisory_entries,
            suppressed_auto=self.suppressed_auto + simulation.suppressed_auto,
            hard_violations=self.hard_violations + simulation.hard_violations,
            advisory_warnings=self.advisory_warnings + simulation.advisory_warnings,
            before_chars=self.before_chars + simulation.before_chars,
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "mode": self.mode,
            "runs": self.runs,
            "authoritative_entries": self.authoritative_entries,
            "advisory_entries": self.advisory_entries,
            "suppressed_auto": self.suppressed_auto,
            "hard_violations": self.hard_violations,
            "advisory_warnings": self.advisory_warnings,
            "before_chars": self.before_chars,
        }


def compare_ledger_modes(
    source: str,
    reference: str,
    *,
    window: int,
    modes: Sequence[str],
    confirmed: Sequence[tuple[str, str, str]] = (),
    tail_scalars: int | None = None,
) -> dict[str, LedgerSimulation]:
    """Replay one document through every ledger policy at one window.

    The reference translation drives the harvest and the post-check, so the
    comparison isolates the authority policy: same segments, same harvested
    pairs, only what may cross a segment boundary changes.
    """
    source_segments = [
        source[item.core_start : item.core_end]
        for item in segment_text(source, window)
        if item.core_end > item.core_start
    ]
    target_segments = [
        reference[item.core_start : item.core_end]
        for item in segment_text(reference, window)
        if item.core_end > item.core_start
    ]
    if len(source_segments) != len(target_segments):
        # Different segment counts mean the pair is not aligned at this
        # window; replaying it would compare unrelated pieces. Skip honestly.
        return {}
    return {
        mode: run_ledger_simulation(
            source_segments,
            target_segments,
            mode=mode,
            confirmed=confirmed,
            tail_scalars=tail_scalars,
        )
        for mode in modes
    }


# ---------------------------------------------------------------------------
# Live latency (opt-in)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class LatencyStats:
    samples: int
    timeouts: int
    errors: int
    p50_ms: float | None
    p95_ms: float | None
    max_ms: float | None

    def to_dict(self) -> dict[str, object]:
        return {
            "samples": self.samples,
            "timeouts": self.timeouts,
            "errors": self.errors,
            "p50_ms": self.p50_ms,
            "p95_ms": self.p95_ms,
            "max_ms": self.max_ms,
        }


def percentile(values: Sequence[float], fraction: float) -> float | None:
    """Nearest-rank percentile (no interpolation, no hidden assumptions)."""
    if not values:
        return None
    ordered = sorted(values)
    rank = max(1, math.ceil(fraction * len(ordered)))
    return ordered[rank - 1]


def summarize_latencies(
    latencies_ms: Sequence[float], *, timeouts: int = 0, errors: int = 0
) -> LatencyStats:
    return LatencyStats(
        samples=len(latencies_ms),
        timeouts=timeouts,
        errors=errors,
        p50_ms=percentile(latencies_ms, 0.50),
        p95_ms=percentile(latencies_ms, 0.95),
        max_ms=max(latencies_ms) if latencies_ms else None,
    )


def evaluate_window_gate(
    window: int,
    stats: LatencyStats,
    *,
    calls: int,
    baseline_calls: int | None = None,
    quality_drop: float | None = None,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
) -> dict[str, object]:
    """Apply the pre-registered window gates to one live window.

    ``quality_drop`` is the share of required attribution/reference/consistency
    fixes that disappeared. It stays ``None`` until the W1-4 Dev gold set
    exists, and the overall status is then ``undecided`` -- never a pass.
    """
    timeout_ok = stats.timeouts == 0
    errors_ok = stats.errors == 0
    p95_ok = stats.p95_ms is not None and stats.p95_ms <= timeout_seconds * 1000.0
    calls_ok = baseline_calls is None or calls <= baseline_calls
    quality_ok = None if quality_drop is None else quality_drop >= QUALITY_GATE_DROP
    if not (timeout_ok and errors_ok and p95_ok and calls_ok) or quality_ok is False:
        status = "fail"
    elif quality_ok is None:
        status = "undecided"
    else:
        status = "pass"
    return {
        "window": window,
        "status": status,
        "timeouts": stats.timeouts,
        "timeouts_ok": timeout_ok,
        "errors": stats.errors,
        "errors_ok": errors_ok,
        "p95_ms": stats.p95_ms,
        "p95_ok": p95_ok,
        "calls": calls,
        "baseline_calls": baseline_calls,
        "calls_not_increased": calls_ok,
        "required_fix_drop": quality_drop,
        "required_fix_drop_ok": quality_ok,
        "quality_gate": (
            "undecided: W1-4 Dev gold not ready" if quality_ok is None else "measured"
        ),
    }


@dataclass(frozen=True)
class _ProbeContext:
    """The slice of ``TranslationContext`` the prompt builder reads."""

    before: ContextBefore | None
    precedents: tuple[object, ...] = ()
    document_anchor: DocumentAnchor | None = None


def build_probe_context(
    ledger: DocLedger, previous_core: str, previous_target: str
) -> _ProbeContext:
    """A minimal TranslationContext-like object for the production prompt."""
    context = ledger.context_for_next(previous_core, previous_target)
    renderings = tuple(
        EstablishedRendering(
            entry.source,
            entry.target,
            "human" if entry.authority != AUTHORITY_AUTO else "auto",
        )
        for entry in (*context.authoritative, *context.advisory)
    )[:MAX_DOCUMENT_ANCHOR_ESTABLISHED_RENDERINGS]
    anchor = DocumentAnchor(established_renderings=renderings) if renderings else None
    before = (
        None
        if context.before is None
        else ContextBefore(source=context.before[0], target=context.before[1])
    )

    return _ProbeContext(before=before, document_anchor=anchor)


async def run_live_window(
    source: str,
    *,
    window: int,
    ledger_mode: str,
    call: Callable[..., Awaitable[str]],
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    to_chinese: bool = False,
    confirmed: Sequence[tuple[str, str, str]] = (),
    baseline_calls: int | None = None,
) -> dict[str, object]:
    """Translate a document segment by segment at one window, live.

    ``call`` is injected so a test can drive the loop without a network. A
    timeout ends that document's window (the gate is already failed) instead of
    continuing to spend on a channel that just proved it is too slow.
    """
    segments = [
        source[item.core_start : item.core_end]
        for item in segment_text(source, window)
        if item.core_end > item.core_start
    ]
    ledger = DocLedger(ledger_mode)
    for surface, target, authority in confirmed:
        ledger.record(surface, target, authority)
    latencies: list[float] = []
    timeouts = 0
    errors = 0
    previous_core = ""
    previous_target = ""
    for index, core in enumerate(segments):
        ledger.advance(index)
        context = build_probe_context(ledger, previous_core, previous_target)
        plan = TranslationPlan(core, core, core, (), (), to_chinese, context=context)
        messages = build_translation_prompt(plan).messages
        started = time.perf_counter()
        try:
            answer = await call(
                messages,
                timeout_seconds=timeout_seconds,
            )
        except (TimeoutError, asyncio.TimeoutError):
            timeouts += 1
            break
        except LLMTranslationError as exc:
            if getattr(exc, "reason", None) == "timeout":
                timeouts += 1
            else:
                errors += 1
            break
        except Exception:  # noqa: BLE001 - a probe counts, it does not retry
            errors += 1
            break
        latencies.append((time.perf_counter() - started) * 1000.0)
        for surface, target in extract_established_renderings(core, answer):
            ledger.record(surface, target, AUTHORITY_AUTO)
        previous_core = core
        previous_target = answer
    stats = summarize_latencies(latencies, timeouts=timeouts, errors=errors)
    return {
        "window": window,
        "ledger_mode": ledger_mode,
        "stats": stats.to_dict(),
        "gate": evaluate_window_gate(
            window,
            stats,
            calls=len(segments),
            baseline_calls=baseline_calls,
            timeout_seconds=timeout_seconds,
        ),
        "authoritative_entries": len(ledger.authoritative()),
        "advisory_entries": len(ledger.advisory()),
        "suppressed_auto": len(ledger.suppressed_auto),
    }


# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------


def build_offline_report(
    documents: Sequence[Document],
    *,
    windows: Sequence[int] = WINDOWS,
    modes: Sequence[str] = LEDGER_MODES,
    confirmed: Sequence[tuple[str, str, str]] = (),
    to_chinese: bool = False,
    tail_scalars: int | None = None,
) -> dict[str, object]:
    """Per-document window table plus the aggregated ledger comparison."""
    prompt_tokens = system_prompt_tokens(to_chinese=to_chinese)
    per_document: list[dict[str, object]] = []
    totals = {mode: ModeTotals(mode=mode, runs=0) for mode in modes}
    brief_triggered = 0
    skipped_pairs = 0
    for document in documents:
        base_starts = segment_starts(document.source, windows[0])
        base_stats = analyze_window(
            document.source,
            windows[0],
            system_prompt_tokens=prompt_tokens,
        )
        rows = [
            analyze_window(
                document.source,
                window,
                base_starts=base_starts,
                base_repeated_prompt_tokens=base_stats.repeated_prompt_tokens,
                system_prompt_tokens=prompt_tokens,
            ).to_dict()
            for window in windows
        ]
        mode_rows: dict[str, dict[str, object]] = {}
        if document.reference is not None:
            for window in windows:
                simulations = compare_ledger_modes(
                    document.source,
                    document.reference,
                    window=window,
                    modes=modes,
                    confirmed=confirmed,
                    tail_scalars=tail_scalars,
                )
                skipped_pairs += int(not simulations)
                mode_rows[str(window)] = {
                    mode: simulation.to_dict()
                    for mode, simulation in simulations.items()
                }
                for mode, simulation in simulations.items():
                    totals[mode] = totals[mode].plus(simulation)
        if len(document.source) > 1500 or len(base_starts) > 1:
            brief_triggered += 1
        per_document.append(
            {
                "document_id": document.id,
                "chars": len(document.source),
                "has_reference": document.reference is not None,
                "windows": rows,
                "modes": mode_rows,
            }
        )
    return {
        "dry_run": True,
        "windows": list(windows),
        "system_prompt_tokens": prompt_tokens,
        "documents": per_document,
        "mode_totals": {mode: totals[mode].to_dict() for mode in modes},
        "brief_triggered_documents": brief_triggered,
        "mode_skipped_pairs": skipped_pairs,
        "notes": [
            "Token counts are the probe's conservative estimate, not a tokenizer or a bill.",
            "The quality gate needs the W1-4 Dev gold set and is reported as undecided until then.",
            "A corpus document is local scratch data and is never committed.",
        ],
    }


def _human_summary(report: dict[str, object]) -> str:
    lines = [
        f"system prompt tokens: {report['system_prompt_tokens']}",
        "window  calls  max_core  para_keep  base_keep  prompt_save",
    ]
    totals: dict[int, list[dict[str, object]]] = {}
    for document in report["documents"]:  # type: ignore[union-attr]
        for row in document["windows"]:
            totals.setdefault(int(row["window"]), []).append(row)
    for window in sorted(totals):
        rows = totals[window]
        calls = sum(int(row["calls"]) for row in rows)
        max_core = max(int(row["max_core"]) for row in rows)
        para = sum(int(row["paragraphs"]) - int(row["paragraphs_split"]) for row in rows)
        para_all = sum(int(row["paragraphs"]) for row in rows)
        base = [row["boundary_retention_vs_base"] for row in rows]
        base_avg = (
            round(statistics.fmean(float(value) for value in base if value is not None), 4)
            if any(value is not None for value in base)
            else None
        )
        saved = sum(int(row["prompt_token_savings_vs_base"]) for row in rows)
        lines.append(
            f"{window:>6}  {calls:>5}  {max_core:>8}  "
            f"{(para / para_all if para_all else 0):>9.3f}  "
            f"{('n/a' if base_avg is None else f'{base_avg:.3f}'):>9}  {saved:>11}"
        )
    lines.append("mode totals:")
    for mode, row in report["mode_totals"].items():  # type: ignore[union-attr]
        lines.append(
            f"  {mode}: auth={row['authoritative_entries']} "
            f"advisory={row['advisory_entries']} suppressed={row['suppressed_auto']} "
            f"hard={row['hard_violations']} warn={row['advisory_warnings']} "
            f"tail_chars={row['before_chars']}"
        )
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--corpus", type=Path, help="corpus directory with */zh.txt")
    parser.add_argument(
        "--text", action="append", default=[], type=Path, metavar="FILE",
        help="a document file (repeatable)",
    )
    parser.add_argument(
        "--windows", nargs="+", type=int, default=list(WINDOWS),
        help="window sizes to compare",
    )
    parser.add_argument(
        "--modes", nargs="+", choices=LEDGER_MODES, default=list(LEDGER_MODES)
    )
    parser.add_argument(
        "--glossary", type=Path, help="JSON rendering rows seeded as confirmed"
    )
    parser.add_argument("--limit", type=int)
    parser.add_argument("--to-chinese", action="store_true")
    parser.add_argument("--json-out", type=Path)
    parser.add_argument("--quiet", action="store_true")
    parser.add_argument(
        "--live", action="store_true",
        help="translate the selected windows through the configured endpoint",
    )
    parser.add_argument("--model")
    parser.add_argument(
        "--timeout-seconds", type=float, default=DEFAULT_TIMEOUT_SECONDS
    )
    parser.add_argument("--max-requests", type=int, default=DEFAULT_MAX_REQUESTS)
    parser.add_argument("--max-output-tokens", type=int)
    parser.add_argument(
        "--tail-scalars", type=int,
        help="override the per-mode tail (0 disables it)",
    )
    parser.add_argument("--ledger-mode", choices=LEDGER_MODES, default=LEDGER_MODE_AUTO_OFF)
    return parser


def _live_report(
    documents: Sequence[Document],
    args: argparse.Namespace,
    confirmed: Sequence[tuple[str, str, str]],
) -> dict[str, object]:
    if not llm_configured():
        base_url, _key, model = resolve_llm_config()
        raise SystemExit(
            "no LLM configuration for --live "
            f"(base_url={'set' if base_url else 'missing'}, model={model or 'missing'})"
        )

    import httpx

    planned = sum(
        len(
            [
                item
                for item in segment_text(document.source, window)
                if item.core_end > item.core_start
            ]
        )
        for document in documents
        for window in args.windows
    )
    if planned > args.max_requests:
        raise SystemExit(
            f"{planned} requests would exceed the {args.max_requests} budget; "
            "nothing was sent"
        )

    async def run() -> list[dict[str, object]]:
        rows: list[dict[str, object]] = []
        async with httpx.AsyncClient(timeout=args.timeout_seconds) as client:

            async def call(
                messages: Sequence[dict[str, str]], *, timeout_seconds: float
            ) -> str:
                return await asyncio.wait_for(
                    post_chat_completion(
                        client,
                        list(messages),
                        purpose="chunking_probe",
                        model=args.model,
                        max_tokens=args.max_output_tokens,
                        timeout_seconds=timeout_seconds,
                    ),
                    timeout=timeout_seconds,
                )

            for document in documents:
                baseline_calls = len(
                    [
                        item
                        for item in segment_text(document.source, min(args.windows))
                        if item.core_end > item.core_start
                    ]
                )
                for window in args.windows:
                    row = await run_live_window(
                        document.source,
                        window=window,
                        ledger_mode=args.ledger_mode,
                        call=call,
                        timeout_seconds=args.timeout_seconds,
                        to_chinese=args.to_chinese,
                        confirmed=confirmed,
                        baseline_calls=baseline_calls,
                    )
                    row["document_id"] = document.id
                    rows.append(row)
        return rows

    rows = asyncio.run(run())
    return {
        "live": True,
        "ledger_mode": args.ledger_mode,
        "timeout_seconds": args.timeout_seconds,
        "windows": rows,
    }


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    documents = load_documents(
        texts=args.text, corpus=args.corpus, limit=args.limit
    )
    if not documents:
        default_corpus = (
            ROOT / "data" / "eval-corpus" / "wuwaterm-real-manuscripts-20261110"
        )
        if default_corpus.is_dir():
            documents = load_documents(corpus=default_corpus)
    if not documents:
        raise SystemExit(
            "no documents: pass --text/--corpus (the manuscript corpus is local scratch data)"
        )
    confirmed = (
        load_rendering_rows(
            args.glossary,
            allowed_authorities=(AUTHORITY_OFFICIAL, AUTHORITY_USER),
        )
        if args.glossary
        else ()
    )
    if args.live:
        report = _live_report(documents, args, confirmed)
    else:
        report = build_offline_report(
            documents,
            windows=args.windows,
            modes=args.modes,
            confirmed=confirmed,
            to_chinese=args.to_chinese,
            tail_scalars=args.tail_scalars,
        )
    rendered = json.dumps(report, ensure_ascii=False, indent=2)
    if args.json_out:
        args.json_out.write_text(rendered + "\n", encoding="utf-8")
    if not args.quiet:
        print(_human_summary(report) if not args.live else rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
