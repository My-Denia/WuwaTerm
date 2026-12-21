"""Where a single HTTP request spent its time, as structured log fields.

An operator reading a slow — or timed-out — translation request could see only
the total: the request completed (or was refused at the 90 s budget) after N
milliseconds. That number cannot say whether the request waited for a model
slot, waited for the provider, or was post-processed, and those three have
different owners (this process' concurrency limit, the upstream provider, this
process' own pipeline). This module carries the split.

What is recorded is a small, fixed vocabulary of numbers and stage names:

* ``stage`` — one of the names below, i.e. what the request was DOING when the
  record was written. The stage names are module constants; a caller cannot
  put anything else in the field. For a request that was cancelled at its
  deadline this is the stage it DIED in, not the stage its unwinding restored
  (see :attr:`RequestTrace.stage`).
* ``slot_wait_ms`` — monotonic milliseconds spent awaiting the shared model
  concurrency slot (``SentenceTranslator._current_llm_slots``).
* ``llm_post_ms`` — monotonic milliseconds spent inside the one HTTP POST path
  (``llm_transport.post_chat_completion``), retries included.
* ``llm_calls`` — how many POST attempts were started.
* ``direction`` — ``zh->en``, ``en->zh``, or ``-`` when it is not known yet.
* ``elapsed_ms`` — from the start of this trace (the outermost middleware) to
  the moment the record is written.

Nothing else is recorded, and nothing is recorded that a caller supplied: every
value is either a number this module measured or a constant from this module's
own vocabulary. That is why this file has no way to accept text.

## Why a mutable object in a ContextVar

The trace is created once, by the outermost middleware, and every stage below it
reaches the same object through ``contextvars``. Stage marks MUTATE that object;
they never rebind the variable. That is deliberate: a child task or a worker
thread inherits a COPY of the context, so a mutation of the one shared object is
visible everywhere the request reaches, while rebinding the variable inside the
handler would not be. ``asyncio.to_thread`` — which the API uses for the
dictionary stage — is one such copy.

## The deadline guard

The middleware that bounds a request also arms :func:`set_deadline` here, and
the one place that spends money — ``llm_transport.post_chat_completion`` —
refuses to start a POST once that budget has run out. Cancelling the handler is
what normally stops a request. This guard is the part that cannot be swallowed:
a request that has already been answered must never OCCUR A SECOND model
charge, so the decision is recorded in the trace and re-read at the choke point
rather than relied on to arrive through the cancellation chain.

:func:`remaining_budget_seconds` is the read-only companion of that guard. A
layer that is deciding whether to spend one more model call asks how much of
the request's budget is left, not only whether it is gone; the answer is
derived from the same armed deadline, so the two can never disagree about
whether a budget exists.

## Not a request context

Every helper here is a no-op when no trace is active: ``current()`` is ``None``,
``llm_slot`` behaves exactly like ``async with semaphore``, and the POST hooks
return without touching anything. The bot, the channel adapter, the CLI and the
builder therefore never pay for this beyond one ContextVar lookup, and cannot
break because of it.

## Clock

One clock, ``_monotonic``, for every number this module reports, so the fields
are comparable with each other and a test can substitute a fake. The transport
keeps its own ``time.monotonic()`` measurement for the per-call log line that
already existed; the two describe the same window and are deliberately
independent, so neither can perturb the other's behaviour.
"""

from __future__ import annotations

import asyncio
import contextvars
import logging
import re
import sys
import threading
from collections import deque
from contextlib import asynccontextmanager
from time import monotonic as _monotonic
from typing import Any, AsyncIterator, Final

LOGGER = logging.getLogger(__name__)

# What the request was doing. Only these names may appear in a record.
STAGE_INIT: Final = "init"
STAGE_PREPARE_TERMS: Final = "prepare_terms"
STAGE_LLM_SLOT_WAIT: Final = "llm_slot_wait"
STAGE_LLM_SLOT_HELD: Final = "llm_slot_held"
STAGE_LLM_POST: Final = "llm_post"
STAGE_POSTPROCESS: Final = "postprocess"
STAGE_DONE: Final = "done"

_STAGES: Final[frozenset[str]] = frozenset(
    {
        STAGE_INIT, STAGE_PREPARE_TERMS, STAGE_LLM_SLOT_WAIT,
        STAGE_LLM_SLOT_HELD, STAGE_LLM_POST, STAGE_POSTPROCESS, STAGE_DONE,
    }
)

# The pair a model call translates between. Recorded rather than derived later,
# because a request that never returns still has a direction worth knowing.
DIRECTION_EN_TO_ZH: Final = "en->zh"
DIRECTION_ZH_TO_EN: Final = "zh->en"
DIRECTION_UNKNOWN: Final = "-"

_DIRECTIONS: Final[frozenset[str]] = frozenset({DIRECTION_EN_TO_ZH, DIRECTION_ZH_TO_EN})

_CONCRETE_THINKING_MODES: Final[frozenset[str]] = frozenset(
    {"disabled", "minimal", "low", "medium", "high", "xhigh", "max", "ultra", "omit"}
)
_CONFIGURED_THINKING_MODES: Final[frozenset[str]] = _CONCRETE_THINKING_MODES | {"auto"}
_LLM_OUTCOMES: Final[frozenset[str]] = frozenset(
    {"ok", "http_error", "timeout", "connect", "request", "invalid_api_response", "cancelled"}
)
_BUILTIN_PROVIDER_PROFILES: Final[frozenset[str]] = frozenset(
    {
        "openai_compatible_deepseek", "deepseek", "openai_reasoning", "openai",
        "neon_gateway", "neon", "omit_all",
    }
)
_KNOWN_WIRE_EFFORTS: Final[frozenset[str]] = _CONCRETE_THINKING_MODES | {"none", "off"}
_CUSTOM_FINGERPRINT_RE: Final = re.compile(r"^custom:[0-9a-f]{8}$")

UNKNOWN_VALUE: Final = "-"

_STRATEGY_COUNTER_FIELDS: Final[tuple[str, ...]] = (
    "timeout_fallback_attempts",
    "timeout_fallback_succeeded",
    "paragraph_regroup_applied",
    "paragraph_repair_attempts",
    "paragraph_repair_succeeded",
    "placeholder_repair_attempts",
    "placeholder_repair_succeeded",
    "post_verify_repair_attempts",
    "post_verify_repair_succeeded",
    "post_verify_repair_retained",
    "html_fallback_attempts",
    "budget_exhausted",
    "transient_retry_attempts",
    "transient_retry_succeeded",
)


def _safe_token(value: object, allowed: frozenset[str]) -> str | None:
    if type(value) is not str:
        return None
    if value in allowed or value == "custom" or _CUSTOM_FINGERPRINT_RE.fullmatch(value):
        return value
    return "custom"


def _add_ms_since(accumulated: float, started: float | None) -> float:
    return accumulated if started is None else accumulated + (_monotonic() - started) * 1000.0


def direction_from_target(target: str | None) -> str:
    """Pair token from the target language a caller reported.

    ``application.TranslationOutcome.direction`` and the semantic-review
    request body both name the TARGET language (``zh`` or ``en``). Anything
    else becomes ``-``: the field never repeats a caller's string.
    """
    if target == "zh":
        return DIRECTION_EN_TO_ZH
    if target == "en":
        return DIRECTION_ZH_TO_EN
    return DIRECTION_UNKNOWN


class RequestTrace:
    """Mutable stage state for one request; see the module docstring.

    Constructed by :func:`start` and reachable through :func:`current`. Read the
    properties from outside; the ``_``-prefixed members are the primitives the
    helpers below use.
    """

    __slots__ = (
        "started_at",
        "_stage",
        "_stage_stack",
        "_slot_wait_ms",
        "_slot_wait_started",
        "_llm_post_ms",
        "_llm_post_started",
        "_llm_calls",
        "_direction",
        "_deadline_at",
        "_stop_stage",
        "_configured_thinking",
        "_initial_thinking_mode",
        "_requested_effort",
        "_effective_effort",
        "_provider_profile",
        "_cancelled",
        "_timeout_fallback_attempts",
        "_timeout_fallback_succeeded",
        "_paragraph_regroup_applied",
        "_paragraph_repair_attempts",
        "_paragraph_repair_succeeded",
        "_placeholder_repair_attempts",
        "_placeholder_repair_succeeded",
        "_post_verify_repair_attempts",
        "_post_verify_repair_succeeded",
        "_post_verify_repair_retained",
        "_html_fallback_attempts",
        "_budget_exhausted",
        "_transient_retry_attempts",
        "_transient_retry_succeeded",
        "_timed_out",
        "_llm_outcomes",
        "_cache_hits",
        "_cache_misses",
    )

    def __init__(self) -> None:
        self.started_at = _monotonic()
        self._stage = STAGE_INIT
        self._stage_stack: list[str] = []
        self._slot_wait_ms = 0.0
        self._slot_wait_started: float | None = None
        self._llm_post_ms = 0.0
        self._llm_post_started: float | None = None
        self._llm_calls = 0
        self._direction = DIRECTION_UNKNOWN
        self._deadline_at: float | None = None
        self._stop_stage: str | None = None
        self._configured_thinking = UNKNOWN_VALUE
        self._initial_thinking_mode = UNKNOWN_VALUE
        self._requested_effort = UNKNOWN_VALUE
        self._effective_effort = UNKNOWN_VALUE
        self._provider_profile = UNKNOWN_VALUE
        self._cancelled = False
        self._timeout_fallback_attempts = 0
        self._timeout_fallback_succeeded = 0
        self._paragraph_regroup_applied = 0
        self._paragraph_repair_attempts = 0
        self._paragraph_repair_succeeded = 0
        self._placeholder_repair_attempts = 0
        self._placeholder_repair_succeeded = 0
        self._post_verify_repair_attempts = 0
        self._post_verify_repair_succeeded = 0
        self._post_verify_repair_retained = 0
        self._html_fallback_attempts = 0
        self._budget_exhausted = 0
        self._transient_retry_attempts = 0
        self._transient_retry_succeeded = 0
        self._timed_out = False
        self._llm_outcomes: dict[str, int] = {}
        self._cache_hits = 0
        self._cache_misses = 0

    # -- what a record is written from -------------------------------------

    @property
    def stage(self) -> str:
        """What the request was doing when it stopped, or is doing now.

        For a request cancelled at its deadline these differ. A span that opens
        a stage also restores the one it was in when it closes, which is what
        nesting is for — so by the time the deadline layer writes its record,
        the unwind has ALREADY put the enclosing stage back, and reporting that
        would name ``prepare_terms`` for a request that spent its whole budget
        queued for a model slot. The span that was cancelled therefore records
        the stage in force at that moment (:meth:`_note_cancellation`), and it
        wins here: a timeout record has to say where the time went.
        """
        return self._stop_stage if self._stop_stage is not None else self._stage

    @property
    def slot_wait_ms(self) -> float:
        """Accumulated slot wait, including a wait still in progress."""
        return _add_ms_since(self._slot_wait_ms, self._slot_wait_started)

    @property
    def llm_post_ms(self) -> float:
        """Accumulated POST time, including a POST still in progress."""
        return _add_ms_since(self._llm_post_ms, self._llm_post_started)

    @property
    def llm_calls(self) -> int:
        return self._llm_calls

    @property
    def direction(self) -> str:
        return self._direction

    @property
    def elapsed_ms(self) -> float:
        return (_monotonic() - self.started_at) * 1000.0

    @property
    def configured_thinking(self) -> str:
        return self._configured_thinking

    @property
    def initial_thinking_mode(self) -> str:
        return self._initial_thinking_mode

    @property
    def requested_effort(self) -> str:
        return self._requested_effort

    @property
    def effective_effort(self) -> str:
        return self._effective_effort

    @property
    def provider_profile(self) -> str:
        return self._provider_profile

    @property
    def cancelled(self) -> bool:
        return self._cancelled

    @property
    def timeout_fallback_attempts(self) -> int:
        return self._timeout_fallback_attempts

    @property
    def timeout_fallback_succeeded(self) -> int:
        return self._timeout_fallback_succeeded

    @property
    def paragraph_regroup_applied(self) -> int:
        return self._paragraph_regroup_applied

    @property
    def post_verify_repair_attempts(self) -> int:
        return self._post_verify_repair_attempts

    @property
    def post_verify_repair_succeeded(self) -> int:
        return self._post_verify_repair_succeeded

    @property
    def post_verify_repair_retained(self) -> int:
        return self._post_verify_repair_retained

    @property
    def paragraph_repair_attempts(self) -> int:
        return self._paragraph_repair_attempts

    @property
    def paragraph_repair_succeeded(self) -> int:
        return self._paragraph_repair_succeeded

    @property
    def placeholder_repair_attempts(self) -> int:
        return self._placeholder_repair_attempts

    @property
    def placeholder_repair_succeeded(self) -> int:
        return self._placeholder_repair_succeeded

    @property
    def html_fallback_attempts(self) -> int:
        return self._html_fallback_attempts

    @property
    def budget_exhausted(self) -> int:
        return self._budget_exhausted

    @property
    def transient_retry_attempts(self) -> int:
        return self._transient_retry_attempts

    @property
    def transient_retry_succeeded(self) -> int:
        return self._transient_retry_succeeded

    @property
    def timed_out(self) -> bool:
        return self._timed_out

    @property
    def llm_outcomes(self) -> dict[str, int]:
        return dict(self._llm_outcomes)

    @property
    def cache_hits(self) -> int:
        return self._cache_hits

    @property
    def cache_misses(self) -> int:
        return self._cache_misses

    @property
    def llm_involved(self) -> bool:
        """Whether this request got as far as the model stage."""
        return self._llm_calls > 0 or self._slot_wait_ms > 0.0

    @property
    def has_strategy_activity(self) -> bool:
        """Whether any execution strategy, thinking mode, or budget bound fired."""
        return (
            self._configured_thinking != UNKNOWN_VALUE
            or self._initial_thinking_mode != UNKNOWN_VALUE
            or any(getattr(self, f"_{name}") > 0 for name in _STRATEGY_COUNTER_FIELDS)
        )

    def _note_cancellation(self) -> None:
        if (
            self._stop_stage is None
            and isinstance(sys.exc_info()[1], asyncio.CancelledError)
            and not corrective_timer_expired()
        ):
            self._stop_stage = self._stage

    def _push_stage(self, name: str) -> None:
        self._stage_stack.append(self._stage)
        self._stage = name if name in _STAGES else STAGE_INIT

    def _pop_stage(self) -> None:
        if self._stage_stack:
            self._stage = self._stage_stack.pop()

    def _finish_slot_wait(self) -> None:
        if self._slot_wait_started is not None:
            self._slot_wait_ms = _add_ms_since(self._slot_wait_ms, self._slot_wait_started)
            self._slot_wait_started = None

    def _finish_llm_post(self) -> None:
        if self._llm_post_started is not None:
            self._llm_post_ms = _add_ms_since(self._llm_post_ms, self._llm_post_started)
            self._llm_post_started = None


_active: contextvars.ContextVar[RequestTrace | None] = contextvars.ContextVar(
    "wuwaterm_request_trace", default=None
)


_corrective_timer: contextvars.ContextVar[asyncio.Timeout | None] = (
    contextvars.ContextVar("corrective_timer", default=None)
)


@asynccontextmanager
async def corrective_timer(timer: asyncio.Timeout) -> AsyncIterator[None]:
    """Distinguish a local repair timeout from cancellation of the request."""
    token = _corrective_timer.set(timer)
    try:
        async with timer:
            yield
    finally:
        _corrective_timer.reset(token)


def corrective_timer_expired() -> bool:
    timer = _corrective_timer.get()
    if timer is None or not timer.expired():
        return False
    # A concurrent outer cancellation still owns the request's stop stage.
    task = asyncio.current_task()
    return task is not None and task.cancelling() == 1


def start() -> RequestTrace:
    """Begin the trace for the request running in this context."""
    trace = RequestTrace()
    _active.set(trace)
    return trace


def reset() -> None:
    """Forget the trace for this context; later marks become no-ops."""
    _active.set(None)


def current() -> RequestTrace | None:
    """The trace for the request in this context, or ``None`` outside one."""
    return _active.get()


def set_stage(name: str) -> None:
    """Record what the request is doing now. No-op outside a request."""
    trace = _active.get()
    if trace is not None:
        trace._stage = name if name in _STAGES else STAGE_INIT
        trace._stage_stack.clear()


def set_direction(direction: str) -> None:
    """Record the language pair. Anything but a known token becomes ``-``."""
    trace = _active.get()
    if trace is not None:
        trace._direction = direction if direction in _DIRECTIONS else DIRECTION_UNKNOWN


@asynccontextmanager
async def llm_slot(semaphore: asyncio.Semaphore) -> AsyncIterator[None]:
    """Hold the model concurrency slot, recording the wait as its own stage."""
    trace = _active.get()
    if trace is None:
        async with semaphore:
            yield
        return
    trace._push_stage(STAGE_LLM_SLOT_WAIT)
    trace._slot_wait_started = _monotonic()
    try:
        async with semaphore:
            trace._finish_slot_wait()
            trace._stage = STAGE_LLM_SLOT_HELD
            yield
    finally:
        trace._note_cancellation()
        trace._finish_slot_wait()
        trace._pop_stage()


def set_deadline(seconds: float) -> None:
    """Arm the guard that keeps a request from starting work after its budget."""
    trace = _active.get()
    if trace is not None:
        trace._deadline_at = _monotonic() + seconds


def deadline_expired() -> bool:
    """Whether this request's own budget is already spent."""
    trace = _active.get()
    return trace is not None and trace._deadline_at is not None and _monotonic() >= trace._deadline_at


def remaining_budget_seconds() -> float | None:
    """Seconds left of this request's budget, or ``None`` when there is none."""
    trace = _active.get()
    if trace is None or trace._deadline_at is None:
        return None
    return max(0.0, trace._deadline_at - _monotonic())


def begin_llm_post() -> None:
    """Mark the start of one model HTTP POST attempt. No-op outside a request."""
    trace = _active.get()
    if trace is not None:
        trace._llm_calls += 1
        trace._llm_post_started = _monotonic()
        trace._push_stage(STAGE_LLM_POST)


def end_llm_post() -> None:
    """Accumulate the attempt and leave the ``llm_post`` stage. Idempotent."""
    trace = _active.get()
    if trace is not None:
        trace._note_cancellation()
        trace._finish_llm_post()
        trace._pop_stage()


def timing_fields(
    trace: RequestTrace | None,
    *,
    include_elapsed: bool = False,
    include_stage: bool = False,
) -> str:
    """Render the timing fields as one leading-space-delimited fragment."""
    parts: list[str] = []
    if include_elapsed:
        parts.append(
            f"elapsed_ms={trace.elapsed_ms:.1f}" if trace is not None else f"elapsed_ms={UNKNOWN_VALUE}"
        )
    if include_stage:
        parts.append(f"stage={trace.stage}" if trace is not None else f"stage={UNKNOWN_VALUE}")
    vals = (
        (UNKNOWN_VALUE, UNKNOWN_VALUE, UNKNOWN_VALUE, UNKNOWN_VALUE)
        if trace is None
        else (f"{trace.slot_wait_ms:.1f}", f"{trace.llm_post_ms:.1f}", str(trace.llm_calls), trace.direction)
    )
    parts.extend(
        f"{k}={v}"
        for k, v in zip(("slot_wait_ms", "llm_post_ms", "llm_calls", "direction"), vals, strict=True)
    )
    return " " + " ".join(parts)


def completion_fields(trace: RequestTrace | None) -> str:
    """The timing split for a completion record, or ``""`` when there is none."""
    return "" if trace is None or not trace.llm_involved else timing_fields(trace)


def note_thinking(configured: str, initial: str) -> None:
    """Record configured and initial thinking modes for the active request."""
    trace = _active.get()
    if trace is None:
        return
    if type(configured) is str and configured in _CONFIGURED_THINKING_MODES:
        trace._configured_thinking = configured
    if type(initial) is str and initial in _CONCRETE_THINKING_MODES:
        trace._initial_thinking_mode = initial
        trace._requested_effort = initial


def note_effort_resolution(
    *,
    requested_effort: str | None = None,
    effective_effort: str | None = None,
    provider_profile: str | None = None,
) -> None:
    """Record resolved reasoning effort and provider profile for the active request."""
    trace = _active.get()
    if trace is None:
        return
    if type(requested_effort) is str and requested_effort in _CONCRETE_THINKING_MODES:
        trace._requested_effort = requested_effort
    if effective_effort is not None and (token := _safe_token(effective_effort, _KNOWN_WIRE_EFFORTS)) is not None:
        trace._effective_effort = token
    if provider_profile is not None and (token := _safe_token(provider_profile, _BUILTIN_PROVIDER_PROFILES)) is not None:
        trace._provider_profile = token


def note_cancelled() -> None:
    """Mark the active request trace as observing explicit or task cancellation."""
    if (trace := _active.get()) is not None:
        trace._cancelled = True


def note_timeout_fallback(*, succeeded: bool) -> None:
    """Record one timeout fallback attempt and whether it rescued the call."""
    if (trace := _active.get()) is not None:
        trace._timeout_fallback_attempts += 1
        trace._timeout_fallback_succeeded += int(succeeded)


def note_paragraph_regroup() -> None:
    """Record that conservative paragraph regrouping reshaped an answer."""
    if (trace := _active.get()) is not None:
        trace._paragraph_regroup_applied += 1


def note_paragraph_repair(*, succeeded: bool) -> None:
    """Record one paragraph-repair attempt and whether it matched layout."""
    if (trace := _active.get()) is not None:
        trace._paragraph_repair_attempts += 1
        trace._paragraph_repair_succeeded += int(succeeded)


def note_placeholder_repair(*, succeeded: bool) -> None:
    """Record one placeholder-repair attempt and whether the answer restored."""
    if (trace := _active.get()) is not None:
        trace._placeholder_repair_attempts += 1
        trace._placeholder_repair_succeeded += int(succeeded)


def note_post_verify_repair(*, succeeded: bool) -> None:
    """Record one deterministic post-verify corrective call and whether it was kept."""
    if (trace := _active.get()) is not None:
        trace._post_verify_repair_attempts += 1
        trace._post_verify_repair_succeeded += int(succeeded)


def note_post_verify_repair_retained() -> None:
    """Record one corrective call whose answer kept the draft unchanged."""
    if (trace := _active.get()) is not None:
        trace._post_verify_repair_attempts += 1
        trace._post_verify_repair_retained += 1


def note_html_fallback() -> None:
    """Record one HTML-to-plain fallback inside a translation operation."""
    if (trace := _active.get()) is not None:
        trace._html_fallback_attempts += 1


def note_budget_exhausted() -> None:
    """Record that an operation execution budget stopped an extra call."""
    if (trace := _active.get()) is not None:
        trace._budget_exhausted += 1


def note_transient_retry(*, succeeded: bool) -> None:
    """Record one transient transport retry attempt and whether it succeeded."""
    if (trace := _active.get()) is not None:
        trace._transient_retry_attempts += 1
        trace._transient_retry_succeeded += int(succeeded)


def note_llm_outcome(outcome: str) -> None:
    """Record the outcome vocabulary token for one attempted LLM POST."""
    if (trace := _active.get()) is not None:
        token = outcome if type(outcome) is str and outcome in _LLM_OUTCOMES else UNKNOWN_VALUE
        trace._llm_outcomes[token] = trace._llm_outcomes.get(token, 0) + 1


def mark_timed_out() -> None:
    """Mark the active request trace as ended by wall-clock timeout."""
    if (trace := _active.get()) is not None:
        trace._timed_out = True


def note_cache_hit(hit: bool) -> None:
    """Record a translation cache hit or miss on the active request trace."""
    if (trace := _active.get()) is not None:
        if hit:
            trace._cache_hits += 1
        else:
            trace._cache_misses += 1


def strategy_fields(trace: RequestTrace | None) -> str:
    """Render fixed-vocabulary strategy counters for structured logging."""
    t = trace
    return (
        f"configured_thinking={UNKNOWN_VALUE if t is None else t.configured_thinking} "
        f"initial_thinking={UNKNOWN_VALUE if t is None else t.initial_thinking_mode} "
        f"timeout_fallback={0 if t is None else t.timeout_fallback_succeeded}/{0 if t is None else t.timeout_fallback_attempts} "
        f"paragraph_regroup={0 if t is None else t.paragraph_regroup_applied} "
        f"paragraph_repair={0 if t is None else t.paragraph_repair_succeeded}/{0 if t is None else t.paragraph_repair_attempts} "
        f"placeholder_repair={0 if t is None else t.placeholder_repair_succeeded}/{0 if t is None else t.placeholder_repair_attempts} "
        f"post_verify_repair={0 if t is None else t.post_verify_repair_succeeded}/{0 if t is None else t.post_verify_repair_attempts} "
        f"post_verify_retained={0 if t is None else t.post_verify_repair_retained} "
        f"html_fallback={0 if t is None else t.html_fallback_attempts} "
        f"budget_exhausted={0 if t is None else t.budget_exhausted} "
        f"transient_retry={0 if t is None else t.transient_retry_succeeded}/{0 if t is None else t.transient_retry_attempts}"
    )


def log_strategy_summary(request_id: str, trace: RequestTrace | None) -> None:
    """Emit a separate non-sensitive strategy log line on ``wuwaterm.request_trace``."""
    if trace is None or not trace.has_strategy_activity:
        return
    LOGGER.info(
        "llm strategy request_id=%s direction=%s %s",
        request_id,
        trace.direction,
        strategy_fields(trace),
    )


def _rate(num: int | float, den: int | float) -> float | None:
    if den <= 0:
        return None
    return round(float(num) / float(den), 4)


def _percentile(sorted_vals: list[float], q: float) -> float:
    n = len(sorted_vals)
    if n == 1:
        return sorted_vals[0]
    pos = q * (n - 1)
    lo = int(pos)
    hi = min(lo + 1, n - 1)
    frac = pos - lo
    return sorted_vals[lo] * (1.0 - frac) + sorted_vals[hi] * frac


def _ratio_block(attempts: int, succeeded: int) -> dict[str, int | float | None]:
    """The attempts/succeeded/rescue_rate triple every strategy counter reports."""
    return {
        "attempts": attempts,
        "succeeded": succeeded,
        "rescue_rate": _rate(succeeded, attempts),
    }


def _latency_summary(values: deque[float]) -> dict[str, int | float | None]:
    if not values:
        return {"count": 0, "mean": None, "p50": None, "p95": None, "max": None}
    ordered = sorted(values)
    n = len(ordered)
    return {
        "count": n,
        "mean": round(sum(ordered) / n, 3),
        "p50": round(_percentile(ordered, 0.50), 3),
        "p95": round(_percentile(ordered, 0.95), 3),
        "max": round(ordered[-1], 3),
    }


class RuntimeMetrics:
    """Thread-safe in-process aggregator for request, latency, cost, and strategy metrics."""

    def __init__(self, *, sample_window: int = 512) -> None:
        if sample_window < 1:
            raise ValueError("sample_window must be at least 1")
        self._lock = threading.Lock()
        self._sample_window = sample_window
        self._req: dict[str, int] = {
            "total": 0, "succeeded": 0, "client_error": 0,
            "server_error": 0, "timed_out": 0, "client_gone": 0,
        }
        self._llm: dict[str, int] = {
            "requests": 0, "succeeded": 0, "timed_out": 0, "failed": 0, "calls_total": 0,
        }
        self._llm_outcomes: dict[str, int] = {}
        self._by_direction: dict[str, dict[str, int]] = {}
        self._latencies: dict[str, deque[float]] = {
            "request_elapsed": deque(maxlen=sample_window),
            "slot_wait": deque(maxlen=sample_window),
            "llm_post": deque(maxlen=sample_window),
        }
        self._thinking_counts: dict[str, dict[str, int]] = {
            "configured_thinking": {}, "initial_thinking": {},
        }
        self._counters: dict[str, int] = {
            name: 0 for name in (*_STRATEGY_COUNTER_FIELDS, "cache_hits", "cache_misses")
        }

    def record_request(
        self,
        *,
        status_code: int,
        elapsed_ms: float,
        trace: RequestTrace | None,
        timed_out: bool = False,
    ) -> None:
        """Record metrics for one finished HTTP request without retaining caller text."""
        is_timed_out = timed_out or status_code == 504 or (trace is not None and trace.timed_out)
        is_succeeded = 200 <= status_code < 400 and not is_timed_out
        bounded_elapsed = max(0.0, float(elapsed_ms))

        with self._lock:
            self._req["total"] += 1
            if is_timed_out:
                self._req["timed_out"] += 1
            if is_succeeded:
                self._req["succeeded"] += 1
            elif status_code == 499:
                self._req["client_gone"] += 1
            elif 400 <= status_code < 500:
                self._req["client_error"] += 1
            elif 500 <= status_code < 600:
                self._req["server_error"] += 1

            self._latencies["request_elapsed"].append(bounded_elapsed)
            if trace is None:
                return

            if trace.llm_involved:
                self._latencies["slot_wait"].append(max(0.0, float(trace.slot_wait_ms)))
                self._latencies["llm_post"].append(max(0.0, float(trace.llm_post_ms)))

            outcomes = trace.llm_outcomes
            if trace.llm_involved or trace.has_strategy_activity or outcomes:
                self._llm["requests"] += 1
                outcome_bucket = "succeeded" if is_succeeded else ("timed_out" if is_timed_out else "failed")
                self._llm[outcome_bucket] += 1
                self._llm["calls_total"] += trace.llm_calls

                bucket = self._by_direction.setdefault(
                    trace.direction, {"requests": 0, "succeeded": 0, "timed_out": 0, "calls": 0}
                )
                bucket["requests"] += 1
                if is_succeeded:
                    bucket["succeeded"] += 1
                elif is_timed_out:
                    bucket["timed_out"] += 1
                bucket["calls"] += trace.llm_calls

                for outcome_key, count in outcomes.items():
                    self._llm_outcomes[outcome_key] = self._llm_outcomes.get(outcome_key, 0) + count

            for key, value in (
                ("configured_thinking", trace.configured_thinking),
                ("initial_thinking", trace.initial_thinking_mode),
            ):
                if value != UNKNOWN_VALUE:
                    counts = self._thinking_counts[key]
                    counts[value] = counts.get(value, 0) + 1
            for name in self._counters:
                self._counters[name] += getattr(trace, name)

    def snapshot(self) -> dict[str, Any]:
        """Return a JSON-serializable snapshot of aggregated metrics."""
        with self._lock:
            c = self._counters
            return {
                "requests": {
                    **self._req,
                    "success_rate": _rate(self._req["succeeded"], self._req["total"]),
                    "timeout_rate": _rate(self._req["timed_out"], self._req["total"]),
                },
                "llm": {
                    **self._llm,
                    "success_rate": _rate(self._llm["succeeded"], self._llm["requests"]),
                    "timeout_rate": _rate(self._llm["timed_out"], self._llm["requests"]),
                    "avg_calls_per_request": _rate(self._llm["calls_total"], self._llm["requests"]),
                    "outcomes": dict(sorted(self._llm_outcomes.items())),
                    "by_direction": {
                        direction: {
                            **entry,
                            "avg_calls_per_request": _rate(entry["calls"], entry["requests"]),
                        }
                        for direction, entry in sorted(self._by_direction.items())
                    },
                },
                "latency_ms": {
                    name: _latency_summary(samples) for name, samples in self._latencies.items()
                },
                "strategy": {
                    "configured_thinking": dict(sorted(self._thinking_counts["configured_thinking"].items())),
                    "initial_thinking": dict(sorted(self._thinking_counts["initial_thinking"].items())),
                    "timeout_fallback": _ratio_block(c["timeout_fallback_attempts"], c["timeout_fallback_succeeded"]),
                    "paragraph_regroup_applied": c["paragraph_regroup_applied"],
                    "paragraph_repair": _ratio_block(c["paragraph_repair_attempts"], c["paragraph_repair_succeeded"]),
                    "placeholder_repair": _ratio_block(c["placeholder_repair_attempts"], c["placeholder_repair_succeeded"]),
                    "post_verify_repair": {
                        **_ratio_block(c["post_verify_repair_attempts"], c["post_verify_repair_succeeded"]),
                        "retained": c["post_verify_repair_retained"],
                    },
                    "html_fallback_attempts": c["html_fallback_attempts"],
                    "budget_exhausted_count": c["budget_exhausted"],
                    "transient_retry": _ratio_block(c["transient_retry_attempts"], c["transient_retry_succeeded"]),
                },
                "cache": {
                    "hits": c["cache_hits"],
                    "misses": c["cache_misses"],
                    "hit_rate": _rate(c["cache_hits"], c["cache_hits"] + c["cache_misses"]),
                },
            }
