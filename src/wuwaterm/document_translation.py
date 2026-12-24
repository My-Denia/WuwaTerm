"""Stateless document planning, replay and ordered translation (ADR 0030)."""

from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import AsyncGenerator, Callable
from contextlib import aclosing
from copy import deepcopy
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, Coroutine, Literal

from .doc_ledger import (
    DocLedger,
    DocumentLedger,
)
from .document_anchor import (
    DocumentAnchor,
    EntityProfile,
    SectionPathTracker,
    extract_document_anchor,
)
from .document_selection import (
    Choice,
    Example,
    select_examples,
    select_glossary,
    select_precedents,
)
from .domain_knowledge import DomainKnowledgeCandidate
from .segmentation import SEGMENT_LIMIT, WHITESPACE, Segment, segment_text
from .semantic_review import ContextBefore, Precedent
from .semantic_review_contract import MAX_CONTEXT_SCALARS
from .sentence import ConfirmedOfficialTerms
from .text_spans import paragraph_spans, sentence_ranges_v2
from .termbase import UserGlossaryReference
from .translation_plan import (
    MemoryReference,
    OperationExecutionBudget,
    detect_document_register,
    detect_register,
)
from .translation_policy import LLM_INPUT_CHAR_LIMIT

if TYPE_CHECKING:
    from .application import TranslationOutcome

LOGGER = logging.getLogger(__name__)

# Long-text translation execution window. ``segmentation-v1`` keeps its
# cross-end wire contract at ``SEGMENT_LIMIT = 1800``; this is the
# application's own per-call window for translating a long manuscript, where
# 4,500 scalars lands ordinary long documents in a single call (the Dev-16
# measurement: 16/16 single-shot, -52.9% calls, -53.1% repeated system tokens,
# zero hard cuts). An operator may override it inside the safe range.
DEFAULT_TRANSLATION_SEGMENT_LIMIT = 4500
MIN_TRANSLATION_SEGMENT_LIMIT = 400
MAX_TRANSLATION_SEGMENT_LIMIT = 12_000
TRANSLATION_SEGMENT_LIMIT_ENV = "WUWATERM_TRANSLATION_SEGMENT_LIMIT"


def resolve_translation_segment_limit(explicit: int | None = None) -> int:
    """Resolve the long-text execution window with a bounded env override.

    ``segmentation-v1`` itself stays at ``SEGMENT_LIMIT = 1800``; this is the
    application's per-call slicing limit for long manuscript translation.
    """
    if explicit is not None:
        if (
            isinstance(explicit, bool)
            or not isinstance(explicit, int)
            or not MIN_TRANSLATION_SEGMENT_LIMIT
            <= explicit
            <= MAX_TRANSLATION_SEGMENT_LIMIT
        ):
            raise ValueError(
                "segment_limit must be an integer between "
                f"{MIN_TRANSLATION_SEGMENT_LIMIT} and "
                f"{MAX_TRANSLATION_SEGMENT_LIMIT}"
            )
        return explicit
    raw = os.getenv(TRANSLATION_SEGMENT_LIMIT_ENV, "").strip()
    if not raw:
        return DEFAULT_TRANSLATION_SEGMENT_LIMIT
    try:
        value = int(raw, 10)
    except ValueError:
        LOGGER.warning(
            "invalid %s; using %s",
            TRANSLATION_SEGMENT_LIMIT_ENV,
            DEFAULT_TRANSLATION_SEGMENT_LIMIT,
        )
        return DEFAULT_TRANSLATION_SEGMENT_LIMIT
    if not MIN_TRANSLATION_SEGMENT_LIMIT <= value <= MAX_TRANSLATION_SEGMENT_LIMIT:
        LOGGER.warning(
            "%s=%s is outside [%s, %s]; using %s",
            TRANSLATION_SEGMENT_LIMIT_ENV,
            raw,
            MIN_TRANSLATION_SEGMENT_LIMIT,
            MAX_TRANSLATION_SEGMENT_LIMIT,
            DEFAULT_TRANSLATION_SEGMENT_LIMIT,
        )
        return DEFAULT_TRANSLATION_SEGMENT_LIMIT
    return value


def plan_translation_stream_segments(
    text: str, *, segment_limit: int | None = None
) -> tuple[Segment, ...]:
    """Share exact offsets between SSE preflight and delivery."""
    limit = resolve_translation_segment_limit(segment_limit)
    regular = tuple(segment_text(text, limit=limit))
    if len(text) <= limit or not regular or regular[0].end <= 1800:
        return regular
    # Keep the first complete paragraph group. Repack the tail with the
    # usual window, retaining native whitespace ownership and hard cuts.
    spans = paragraph_spans(text, single_newline_paragraphs=True)
    for (_, end), (cut, _) in zip(spans, spans[1:]):
        if cut > 1800:
            break
        if end - regular[0].core_start < 600:
            continue
        tail = segment_text(text[cut:], limit=limit)
        if len(tail) > len(regular):
            return regular
        return (
            *segment_text(text[:cut], limit=limit),
            *(
                Segment(
                    s.start + cut,
                    s.end + cut,
                    s.core_start + cut,
                    s.core_end + cut,
                    s.hard_cut,
                )
                for s in tail
            ),
        )
    return regular


KnowledgeRetrievalMode = Literal["auto", "off", "lexical", "hybrid"]
KNOWLEDGE_RETRIEVAL_MODES: tuple[KnowledgeRetrievalMode, ...] = (
    "auto",
    "off",
    "lexical",
    "hybrid",
)


@dataclass(frozen=True)
class TranslationContext:
    """Explicit document context for one translation (translation-context-v1).

    ``before`` is the previous segment and its translation, read-only.
    ``precedents`` are human choices scoped to one earlier occurrence
    (ADR 0019). A present context, even an empty one, also switches on the
    context prompt rules; ``None`` keeps the original prompt byte for byte.

    Two further members are read-only prompt background and carry the same
    promise: an absent or empty value renders nothing, so a request that does
    not set them keeps its bytes.

    * ``document_anchor`` — the bounded active heading, document topic and
      recent entity mentions (ADR 0021 Companion Design 2). It never enters
      ``term_preparation`` or ``skill_references`` admission and never creates a
      lock.
    * ``user_glossary_references`` — matched ``wuwaterm-termbase-v1`` entries
      (ADR 0021 §3). They render as non-binding preference lines, never as
      ``__WUWA_TERM_...__`` placeholders, and an entry that collides with an
      official surface in the same segment is dropped.
    * ``memory_references`` — bounded read-only confirmed translation-memory
      style/phrasing examples (at most 3 items, <= 400 scalars/side). Never
      enters ``term_preparation`` admission or ``LockedSentence.locks``, never
      triggers model-skip, and official game terms strictly take precedence.
    * ``domain_knowledge_candidates`` — opt-in companion ``knowledge.db`` soft
      background candidates (default empty). They render strictly as read-only
      background references, never enter ``LockedSentence.locks``, and require
      ``lock_eligible is False``.
    * ``retrieval_mode`` — opt-in knob for domain knowledge retrieval
      (``auto`` | ``off`` | ``lexical`` | ``hybrid``). ``auto`` uses a mounted,
      revision-matched companion ``knowledge.db`` when available (no-op when
      unmounted); ``off`` disables KB retrieval for this request; ``lexical``
      and ``hybrid`` fail closed unless the server has the corresponding
      capability.
    """

    before: ContextBefore | None = None
    precedents: tuple[Precedent, ...] = ()
    document_anchor: DocumentAnchor | None = None
    user_glossary_references: tuple[UserGlossaryReference, ...] = ()
    domain_knowledge_candidates: tuple[DomainKnowledgeCandidate, ...] = ()
    retrieval_mode: KnowledgeRetrievalMode = "auto"
    memory_references: tuple[MemoryReference, ...] = ()
    # Optional explicit text register (announcement|guide|dialogue|general).
    # ``None`` derives the register deterministically from the source text at
    # prompt-build time; an explicit value overrides that derivation and is
    # part of the translation-cache context identity when present.
    register: str | None = None
    # Internal source coordinates only. Never serialized into the prompt.
    archive_document: tuple[str, int] | None = field(default=None, repr=False)


def segment_register(
    core: str,
    *,
    explicit: str | None,
    document: str,
) -> str | None:
    """The register to pass for one segment, or None to let the plan derive it.

    An explicit caller register wins everywhere. Otherwise a segment with no
    strong local signal inherits the document's dominant register; a segment
    with its own signal keeps it, and None keeps the plan's own derivation (and
    the request cache key, which records an explicit register) byte-identical.
    """
    if explicit is not None:
        return explicit
    if document != "general" and detect_register(core) == "general":
        return document
    return None


Reference = tuple[str, str, str]  # kind, source, target


@dataclass(frozen=True)
class Done:
    start: int
    end: int
    target: str = ""
    origin: Literal["machine", "human"] = "machine"
    baseline: str | None = None
    refs: tuple[Reference, ...] = ()


@dataclass(frozen=True)
class DocumentRequest:
    source: str
    to_chinese: bool
    scope: tuple[tuple[int, int], ...] | None = None
    done: tuple[Done, ...] = ()
    choices: tuple[Choice, ...] = ()
    profiles: tuple[EntityProfile, ...] = ()
    glossary: tuple[UserGlossaryReference, ...] = ()
    examples: tuple[Example, ...] = ()
    document_memory: bool = True
    include_prompt_references: bool = False
    include_drafts: bool = False
    fallback_to_dictionary: bool = False
    retrieval_mode: KnowledgeRetrievalMode = "auto"
    max_units: int | None = None
    preset: Literal["document", "legacy_long"] = "document"
    segment_limit: int | None = None
    stream_first_window: bool = False
    context: TranslationContext | None = None


@dataclass(frozen=True)
class Unit:
    segment: Segment
    index: int


@dataclass(frozen=True)
class UnitCall:
    unit: Unit
    core: str
    context: TranslationContext
    budget: OperationExecutionBudget
    on_draft: Callable[[str], None] | None
    collect_official: bool


@dataclass(frozen=True)
class UnitResult:
    outcome: TranslationOutcome
    official: ConfirmedOfficialTerms = ConfirmedOfficialTerms()
    prompt_references: dict[str, Any] | None = None


@dataclass(frozen=True)
class Draft:
    unit: Unit
    text: str


@dataclass(frozen=True)
class CompletedSegment:
    unit: Unit
    done: Done
    result: UnitResult


@dataclass(frozen=True)
class Complete:
    model_calls: int
    reason: Literal["unit_limit", "error"] | None = None
    error: TranslationOutcome | None = None


TranslateUnit = Callable[[UnitCall], Coroutine[Any, Any, UnitResult]]


def _split(source: str, start: int, end: int, limit: int) -> list[Segment]:
    return [
        Segment(
            start + s.start,
            start + s.end,
            start + s.core_start,
            start + s.core_end,
            s.hard_cut,
        )
        for s in segment_text(source[start:end], limit=limit)
    ]


def plan_document(request: DocumentRequest) -> tuple[tuple[Segment, ...], set[int]]:
    """Validate all ranges before yielding even the first pending unit."""
    source = request.source
    if request.preset == "legacy_long":
        if request.scope is not None or request.done:
            raise ValueError("legacy_long requires a whole document")
        segments = (
            plan_translation_stream_segments(
                source, segment_limit=request.segment_limit
            )
            if request.stream_first_window
            else tuple(
                segment_text(
                    source,
                    limit=resolve_translation_segment_limit(request.segment_limit),
                )
            )
        )
        return segments, {s.start for s in segments}
    if len(source) > 200_000:
        raise ValueError("input_too_long")
    scopes = request.scope if request.scope is not None else ((0, len(source)),)
    units: list[Segment] = []
    cursor = 0
    for start, end in scopes:
        if not cursor <= start < end <= len(source):
            raise ValueError("invalid_scope")
        limit = (
            LLM_INPUT_CHAR_LIMIT
            if len(scopes) == 1 and end - start <= LLM_INPUT_CHAR_LIMIT
            else SEGMENT_LIMIT
        )
        units.extend(_split(source, start, end, limit))
        cursor = end

    pending = {s.start for s in units}
    history: list[Segment] = []
    cursor = pos = 0
    for d in request.done:
        if not cursor <= d.start < d.end <= len(source):
            raise ValueError("done_misaligned")
        cursor = d.end
        while pos < len(units) and units[pos].end <= d.start:
            pos += 1
        if pos < len(units) and units[pos].start < d.end:
            if (units[pos].start, units[pos].end) != (d.start, d.end):
                raise ValueError("done_misaligned")
            pending.remove(d.start)
        else:
            text = source[d.start : d.end]
            lo = d.start + len(text) - len(text.lstrip(_WS))
            history.append(
                Segment(
                    d.start, d.end, lo, max(lo, d.start + len(text.rstrip(_WS))), False
                )
            )
    table: list[Segment] = []
    cursor = 0
    for unit in sorted(units + history, key=lambda s: s.start):
        if cursor < unit.start and source[cursor : unit.start].strip(_WS):
            table.extend(_split(source, cursor, unit.start, SEGMENT_LIMIT))
        table.append(unit)
        cursor = unit.end
    if cursor < len(source):
        table.extend(_split(source, cursor, len(source), SEGMENT_LIMIT))
    return tuple(table), pending


_WS = "".join(WHITESPACE)


class _History:
    def __init__(self, request: DocumentRequest, segments: tuple[Segment, ...]):
        self.request = request
        self.units = segments
        self.segments: list[Segment] = []
        self.cores: list[str] = []
        self.open_block: Done | None = None
        self.seed = (
            request.context
            if request.context and request.preset == "legacy_long"
            else TranslationContext()
        )
        self.before = self.seed.before
        self.previous = ""
        self.sections = SectionPathTracker()
        self.ledger = DocumentLedger(replay_choices=bool(request.choices))
        self.confirmed = DocLedger()
        self.legacy = request.preset == "legacy_long"
        self.derive = request.document_memory and self.seed.document_anchor is None
        self.register = "general"
        if self.legacy:
            cores = [
                request.source[s.core_start : s.core_end]
                for s in segments
                if s.core_start < s.core_end
            ]
            self.derive &= len(cores) > 1
            if len(cores) > 1 and self.seed.register is None:
                self.register = detect_document_register(cores)
        self.sentences = (
            sentence_ranges_v2(request.source)
            if request.document_memory and request.choices
            else []
        )

    def _anchor(self, index: int) -> DocumentAnchor | None:
        if not self.derive or (self.legacy and not index):
            return self.seed.document_anchor
        core = self.cores[index]
        if self.legacy:
            return extract_document_anchor(
                self.cores,
                index,
                section_path=self.sections.path,
                established_renderings=self.confirmed.project(core, self.previous),
            )
        if self.request.choices:
            self.ledger.set_explicit(
                (self.request.source[c.start : c.end], c.rendering)
                for c in self.request.choices
                if c.choice != "not_a_term"
                and c.rendering
                and 0 <= c.start < c.end <= self.segments[index].core_start
            )
        # The last block can still grow. Project it without committing its
        # harvest twice if the next translation also fits.
        ledger, sections = self.ledger, self.sections
        if self.open_block:
            if self.segments[index].core_end - self.open_block.start <= SEGMENT_LIMIT:
                ledger = ledger.projection_copy()
                sections = deepcopy(sections)
                self._commit(self.open_block, ledger, sections)
            else:
                self._commit(self.open_block, ledger, sections)
                self.open_block = None
        base = extract_document_anchor(
            self.cores,
            index,
            section_path=sections.path,
            entity_profiles=self.request.profiles,
        )
        pairs = ledger.project(core, self.previous, used_scalars=base.scalar_count)
        if pairs:
            return replace(base, established_renderings=pairs)
        return None if base.is_empty else base

    def context(self, index: int) -> TranslationContext:
        r, s = self.request, self.units[index]
        core = r.source[s.core_start : s.core_end]
        index = len(self.cores)
        self.cores.append(core)
        self.segments.append(s)
        try:
            return self._context(index, s, core)
        finally:
            self.cores.pop()
            self.segments.pop()

    def _context(self, index: int, s: Segment, core: str) -> TranslationContext:
        r = self.request
        return replace(
            self.seed,
            before=self.before,
            document_anchor=self._anchor(index),
            retrieval_mode=r.retrieval_mode,
            precedents=select_precedents(
                r.source, self.segments, index, r.choices, self.sentences
            )
            if r.document_memory and r.choices
            else self.seed.precedents,
            user_glossary_references=select_glossary(core, r.to_chinese, r.glossary)
            if r.glossary
            else self.seed.user_glossary_references,
            memory_references=select_examples(s, r.examples)
            if r.examples
            else self.seed.memory_references,
            register=segment_register(
                core, explicit=self.seed.register, document=self.register
            ),
            archive_document=(r.source, s.core_start) if self.legacy else None,
        )

    def _commit(
        self, block: Done, ledger: DocumentLedger, sections: SectionPathTracker
    ) -> None:
        core = self.request.source[block.start : block.end]
        sections.feed(core)
        if core and block.target:
            ledger.feed(
                core,
                block.target,
                human=block.origin == "human",
                baseline=block.baseline,
                refs=block.refs,
            )

    def feed(
        self, index: int, done: Done | None, official: ConfirmedOfficialTerms
    ) -> None:
        s = self.units[index]
        core = self.request.source[s.core_start : s.core_end]
        target = done.target.strip(_WS) if done else ""
        if self.legacy:
            self.cores.append(core)
            self.segments.append(s)
            if not core:
                return
            if self.derive:
                self.sections.feed(core)
                self.confirmed.feed(
                    core, official.routine_surfaces, official.context_sensitive
                )
        else:
            block = self.open_block
            current = (
                replace(done, start=s.core_start, end=s.core_end, target=target)
                if done
                else None
            )
            if block and current:
                gap = self.request.source[block.end : current.start]
                if (
                    current.end - block.start <= SEGMENT_LIMIT
                    and not gap.strip(_WS)
                    and len(block.target) + len(gap) + len(target) <= SEGMENT_LIMIT
                ):
                    self.cores.pop()
                    self.segments.pop()
                    target = block.target + gap + target
                    core = self.request.source[block.start : current.end]
                    s = replace(s, start=block.start, core_start=block.start)
                    # Unedited machine text is its own baseline. Human-only
                    # entries without a baseline confirm all their renderings.
                    human = block.origin == "human" or current.origin == "human"
                    baseline = None
                    if human:

                        def prior(item: Done) -> str:
                            return (
                                item.target
                                if item.origin == "machine"
                                else item.baseline or ""
                            )

                        baseline = prior(block) + gap + prior(current)
                    current = Done(
                        block.start,
                        current.end,
                        target,
                        "human" if human else "machine",
                        baseline,
                        block.refs + current.refs,
                    )
                    block = None
            if block and self.derive:
                self._commit(block, self.ledger, self.sections)
            self.open_block = current
            self.cores.append(core)
            self.segments.append(s)
            if current is None and self.derive:
                self.sections.feed(core)
        self.previous = core
        self.before = (
            ContextBefore(core[-MAX_CONTEXT_SCALARS:], target[-MAX_CONTEXT_SCALARS:])
            if core or target
            else None
        )


async def _execute(
    call: UnitCall, translate: TranslateUnit, drafts: bool
) -> AsyncGenerator[Draft | UnitResult]:
    if not drafts:
        yield await translate(call)
        return
    # A slow reader needs only the latest cumulative preview.
    changed = asyncio.Event()
    loop = asyncio.get_running_loop()
    latest: str | None = None

    def publish(text: str) -> None:
        nonlocal latest
        latest = text
        loop.call_soon_threadsafe(changed.set)

    task = asyncio.create_task(translate(replace(call, on_draft=publish)))
    task.add_done_callback(lambda _: changed.set())
    try:
        while not task.done() or latest is not None:
            await changed.wait()
            changed.clear()
            if latest is not None:
                text, latest = latest, None
                yield Draft(call.unit, text)
        yield await task
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def translate_document(
    request: DocumentRequest,
    translate: TranslateUnit,
    *,
    execution_budget: OperationExecutionBudget | None = None,
    should_cancel: Callable[[], bool] | None = None,
) -> AsyncGenerator[Unit | Draft | CompletedSegment | Complete]:
    """Each call owns its runtime lease. No lease survives segment delivery."""
    segments, pending = plan_document(request)
    history = _History(request, segments)
    budget = execution_budget or OperationExecutionBudget.for_segments(
        sum(s.start in pending and s.core_start < s.core_end for s in segments)
    )
    done = {d.start: d for d in request.done}
    count = 0
    for index, s in enumerate(segments):
        if should_cancel is not None and should_cancel():
            raise asyncio.CancelledError()
        if s.start not in pending:
            history.feed(index, done.get(s.start), ConfirmedOfficialTerms())
            continue
        if request.max_units is not None and count >= request.max_units:
            yield Complete(budget.calls_used, "unit_limit")
            return
        unit = Unit(s, index)
        yield unit
        call = UnitCall(
            unit,
            request.source[s.core_start : s.core_end],
            history.context(index),
            budget,
            None,
            history.legacy and history.derive and index + 1 < len(segments),
        )
        async with aclosing(
            _execute(call, translate, request.include_drafts)
        ) as events:
            async for event in events:
                if isinstance(event, Draft):
                    yield event
                else:
                    result = event
        if result.outcome.failed:
            yield Complete(budget.calls_used, "error", result.outcome)
            return
        text = result.outcome.text.strip(_WS) if call.core else ""
        refs: tuple[Reference, ...] = ()
        if request.include_prompt_references and result.prompt_references:
            refs = tuple(
                (
                    item["kind"],
                    item["source"] or item["en" if request.to_chinese else "zh"],
                    item["zh" if request.to_chinese else "en"],
                )
                for item in result.prompt_references["items"]
            )
        finished = Done(s.start, s.end, text, refs=refs)
        history.feed(index, finished, result.official)
        count += 1
        yield CompletedSegment(unit, finished, result)
    yield Complete(budget.calls_used)
