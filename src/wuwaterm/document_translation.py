"""Stateless document planning, replay and ordered translation (ADR 0030)."""

from __future__ import annotations

import asyncio
import logging
import os
from bisect import bisect_left, bisect_right
from collections.abc import AsyncGenerator, Callable
from contextlib import aclosing
from copy import deepcopy
from dataclasses import dataclass, field, replace
from operator import attrgetter
from typing import TYPE_CHECKING, Any, Coroutine, Literal

from .doc_ledger import (
    DocLedger,
    Done as Done,
    Reference,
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
    select_explicit_renderings,
    select_glossary,
    select_precedents,
)
from .domain_knowledge import DomainKnowledgeCandidate
from .normalize import LINE_BREAKS
from .segmentation import SEGMENT_LIMIT, WHITESPACE, Segment, segment_text
from .semantic_review import ContextBefore, Precedent
from .semantic_review_contract import MAX_CONTEXT_SCALARS
from .sentence import ConfirmedOfficialTerms
from .text_spans import _CJK, paragraph_spans, segment_core, sentence_ranges_v2
from .termbase import UserGlossaryReference
from .translation_plan import (
    MemoryReference,
    OperationExecutionBudget,
    detect_document_register,
    detect_register,
)
from .translation_policy import LLM_INPUT_CHAR_LIMIT

if TYPE_CHECKING:
    from .application import Offload, TranslationOutcome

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
        tail = _split(text, cut, len(text), limit)
        if len(tail) > len(regular):
            return regular
        return (*_split(text, 0, cut, limit), *tail)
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


PROTECTED_MAX_STRUCTURES = 256
PROTECTED_MAX_VISIBLE_CONTEXT_SCALARS = 32
DocumentPlan = tuple[tuple[Segment, ...], set[int]]


@dataclass(frozen=True, slots=True)
class DocumentStructure:
    at: int
    hint: str = ""


@dataclass(frozen=True, slots=True)
class DocumentPart:
    """A piece of the original visible string at index, with string-local offsets."""

    index: int
    lo: int
    hi: int
    text: str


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
    structures: tuple[DocumentStructure, ...] = ()
    fallback_to_plain: bool = False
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
    parts: tuple[DocumentPart, ...] | None = None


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


_AT = attrgetter("at")


def _structure_piece(source: str, start: int, end: int) -> Segment:
    lo, hi = segment_core(source[start:end], 0, end - start)
    return Segment(start, end, start + lo, start + hi, True)


def _split_structures(request: DocumentRequest, units: list[Segment]) -> list[Segment]:
    """Own cuts on the right. Oversized groups stay entirely on the client."""
    items = request.structures
    result: list[Segment] = []
    for unit in units:
        start = unit.start
        used = 0
        i = bisect_left(items, start, key=_AT)
        while i < len(items):
            at = items[i].at
            if at >= unit.end and unit.end != len(request.source):
                break
            j = bisect_right(items, at, lo=i, key=_AT)
            size = j - i
            if used + size > PROTECTED_MAX_STRUCTURES:
                # EOF belongs to the last character. Isolate it if needed.
                cut = min(at, unit.end - 1) if size <= PROTECTED_MAX_STRUCTURES else at
                if start < cut < unit.end:
                    result.append(_structure_piece(request.source, start, cut))
                    start = cut
                used = 0
            if size <= PROTECTED_MAX_STRUCTURES:
                used += size
            i = j
        if start == unit.start:
            result.append(unit)
        else:
            result.append(_structure_piece(request.source, start, unit.end))
    return result


def document_parts(
    request: DocumentRequest, segment: Segment
) -> tuple[DocumentPart, ...]:
    """Map a core to visible strings, preserving empty strings at adjacent tags."""
    items = request.structures
    first = bisect_left(items, segment.start, key=_AT)
    after_start = bisect_right(items, segment.start, lo=first, key=_AT)
    if after_start - first > PROTECTED_MAX_STRUCTURES:
        first = after_start
    last = bisect_left(items, segment.end, lo=first, key=_AT)
    # If the last character and EOF together exceed the cap, no nonempty
    # split can separate them. Leave the whole EOF group to the client.
    if (
        segment.end == len(request.source)
        and len(items) - first <= PROTECTED_MAX_STRUCTURES
    ):
        last = len(items)
    parts = []
    for i in range(first, last + 1):
        origin = items[i - 1].at if i else 0
        end = items[i].at if i < len(items) else len(request.source)
        lo = min(end, max(origin, segment.core_start))
        hi = min(end, max(origin, segment.core_end))
        parts.append(DocumentPart(i, lo - origin, hi - origin, request.source[lo:hi]))
    return tuple(parts)


def plan_document(request: DocumentRequest) -> DocumentPlan:
    """Validate all ranges before yielding even the first pending unit."""
    source = request.source
    if request.preset == "legacy_long":
        if request.scope is not None or request.done or request.structures:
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
    if request.structures:
        if request.fallback_to_dictionary:
            raise ValueError("invalid_structures")
        previous = 0
        for item in request.structures:
            if (
                not previous <= item.at <= len(source)
                or len(item.hint) > PROTECTED_MAX_VISIBLE_CONTEXT_SCALARS
            ):
                raise ValueError("invalid_structures")
            previous = item.at
    scopes = request.scope
    if scopes is None:
        scopes = () if not source and request.structures else ((0, len(source)),)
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

    if request.structures:
        units = _split_structures(request, units)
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
_OPENERS = frozenset("([{（【《「『“‘«‹")
_CLOSERS = frozenset(")]}）】》」』”’»›")
_DASH_OR_SLASH = frozenset("-–—―/")
_PREFIX_SYMBOLS = frozenset("$€£¥#@+")
_SUFFIX_SYMBOLS = frozenset("%‰°")
_RIGHT_NO_SPACE_PUNCT = frozenset(",;:!?，。！？、；：")
_CLOSING_QUOTE_FOLLOWERS = (
    _CLOSERS | _DASH_OR_SLASH | _RIGHT_NO_SPACE_PUNCT | frozenset(".…")
)
_OPENING_QUOTE_PRECEDERS = _OPENERS | _DASH_OR_SLASH


def _is_cjk_char(char: str) -> bool:
    return bool(_CJK.fullmatch(char))


def _is_non_cjk_word(char: str) -> bool:
    return char.isalnum() and not _is_cjk_char(char)


def _is_ascii_spaces(text: str) -> bool:
    return bool(text) and not text.strip(" ")


def _is_inline_pair(source: str, left: Segment, right: Segment) -> bool:
    if left.core_start >= left.core_end or right.core_start >= right.core_end:
        return False
    if left.end != right.start:
        return False
    gap = source[left.core_end : right.core_start]
    return not any(ch in LINE_BREAKS for ch in gap)


def _delivery_segment(
    source: str, segments: tuple[Segment, ...], index: int, *, to_chinese: bool
) -> Segment:
    """Absorb ASCII spaces between same-line segments on en->zh delivery."""
    s = segments[index]
    if not to_chinese or s.core_start >= s.core_end:
        return s
    core_start, core_end = s.core_start, s.core_end
    if (
        index > 0
        and core_start > s.start
        and _is_inline_pair(source, segments[index - 1], s)
        and _is_ascii_spaces(source[segments[index - 1].core_end : core_start])
        and _is_ascii_spaces(source[s.start : core_start])
    ):
        core_start = s.start
    if (
        index + 1 < len(segments)
        and core_end < s.end
        and _is_inline_pair(source, s, segments[index + 1])
        and _is_ascii_spaces(source[core_end : segments[index + 1].core_start])
        and _is_ascii_spaces(source[core_end : s.end])
    ):
        core_end = s.end
    if (core_start, core_end) == (s.core_start, s.core_end):
        return s
    return replace(s, core_start=core_start, core_end=core_end)


def _needs_inline_space(
    left: str,
    right: str,
    *,
    to_chinese: bool,
    source_left: str,
    source_right: str,
    source_gap: str,
    client_gap: str,
) -> bool:
    """Whether an inline continuation unit needs a leading ASCII space."""
    if not left or not right or client_gap:
        return False
    if left[-1] in WHITESPACE or left[-1].isspace():
        return False
    if right[0] in WHITESPACE or right[0].isspace():
        return False
    if not source_gap and source_left and source_right:
        s_l, s_r = source_left[-1], source_right[0]
        if s_l.isascii() and s_l.isalnum() and s_r.isascii() and s_r.isalnum():
            return False
        if (
            s_l in ".,．"
            and s_r.isdigit()
            and len(source_left) >= 2
            and source_left[-2].isdigit()
        ):
            return False
        if (s_l == "…" and s_r == "…") or (s_l == "." and s_r == "."):
            return False
        if s_l in "-–—―" and s_r in "-–—―":
            return False

    l_ch, r_ch = left[-1], right[0]
    if to_chinese:
        if _is_non_cjk_word(l_ch) and _is_non_cjk_word(r_ch):
            return not (l_ch.isdigit() and r_ch.isdigit() and not source_gap)
        if source_gap and (
            (_is_cjk_char(l_ch) and _is_non_cjk_word(r_ch))
            or (_is_non_cjk_word(l_ch) and _is_cjk_char(r_ch))
        ):
            return True
        if l_ch in ".!?,;:)]}" and _is_non_cjk_word(r_ch):
            return not (
                l_ch == "."
                and r_ch.isdigit()
                and len(left) >= 2
                and left[-2].isdigit()
                and not source_gap
            )
        if _is_non_cjk_word(l_ch) and r_ch in "([{":
            return True
        return False

    if l_ch in _OPENERS or l_ch in _DASH_OR_SLASH or l_ch in _PREFIX_SYMBOLS:
        return False
    if l_ch in "\"'" and (
        len(left) == 1
        or left[-2] in WHITESPACE
        or left[-2].isspace()
        or left[-2] in _OPENING_QUOTE_PRECEDERS
    ):
        return False
    if (
        r_ch in _CLOSERS
        or r_ch in _DASH_OR_SLASH
        or r_ch in _SUFFIX_SYMBOLS
        or r_ch in _RIGHT_NO_SPACE_PUNCT
    ):
        return False
    if r_ch in ".…":
        is_ellipsis = r_ch == "…" or right.startswith("...")
        return is_ellipsis and l_ch in ".!?" and not left.endswith("..")
    if r_ch in "\"'":
        if r_ch == "'" and l_ch.isalnum():
            return False
        if (
            len(right) == 1
            or right[1] in WHITESPACE
            or right[1].isspace()
            or right[1] in _CLOSING_QUOTE_FOLLOWERS
        ):
            return False
    if l_ch.isdigit() and r_ch.isdigit():
        return False
    return True


def _join_prefix(
    source: str,
    segments: tuple[Segment, ...],
    index: int,
    wire_s: Segment,
    done: dict[int, Done],
    chunk_text: str,
    *,
    to_chinese: bool,
) -> str:
    if not chunk_text or index <= 0:
        return ""
    s = segments[index]
    prev_s = segments[index - 1]
    if not _is_inline_pair(source, prev_s, s):
        return ""
    prev_done = done.get(prev_s.start)
    if prev_done is None or not prev_done.target:
        return ""
    prev_wire = _delivery_segment(source, segments, index - 1, to_chinese=to_chinese)
    return (
        " "
        if _needs_inline_space(
            prev_done.target,
            chunk_text,
            to_chinese=to_chinese,
            source_left=source[prev_s.core_start : prev_s.core_end],
            source_right=source[s.core_start : s.core_end],
            source_gap=source[prev_s.core_end : s.core_start],
            client_gap=(
                source[prev_wire.core_end : prev_wire.end]
                + source[wire_s.start : wire_s.core_start]
            ),
        )
        else ""
    )


def _strip_parts_outer_ws(
    parts: tuple[DocumentPart, ...],
) -> tuple[DocumentPart, ...]:
    """Strip outer segmentation whitespace across parts so joining matches text."""
    items = list(parts)
    for i, part in enumerate(items):
        trimmed = part.text.lstrip(_WS)
        if trimmed != part.text:
            items[i] = replace(part, text=trimmed)
        if trimmed:
            break
    for i in range(len(items) - 1, -1, -1):
        part = items[i]
        trimmed = part.text.rstrip(_WS)
        if trimmed != part.text:
            items[i] = replace(part, text=trimmed)
        if trimmed:
            break
    return tuple(items)


class _History:
    def __init__(self, request: DocumentRequest, segments: tuple[Segment, ...]):
        self.request = request
        self.units = segments
        self.segments: list[Segment] = []
        self.cores: list[str] = []
        self.open_block: Done | None = None
        self.entries: list[Done] = []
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
                select_explicit_renderings(
                    self.request.source, self.segments, index, self.request.choices
                )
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
                self.entries.clear()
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
                entries=(
                    (self.request.source[d.start : d.end], d) for d in self.entries
                ),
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
                    current = Done(block.start, current.end, target)
                    block = None
            if block:
                if self.derive:
                    self._commit(block, self.ledger, self.sections)
                self.entries.clear()
            if done is not None:
                self.entries.append(done)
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
    plan: DocumentPlan | None = None,
    offload: Offload | None = None,
) -> AsyncGenerator[Unit | Draft | CompletedSegment | Complete]:
    """Each call owns its runtime lease. No lease survives segment delivery."""

    def prepare() -> tuple[DocumentPlan, _History, dict[int, Done], int]:
        prepared = plan if plan is not None else plan_document(request)
        segments, pending = prepared
        history = _History(request, segments)
        done = {d.start: d for d in request.done}
        first = 0
        while first < len(segments) and segments[first].start not in pending:
            first += 1
        if first < len(segments):
            for i in range(first):
                if should_cancel is not None and should_cancel():
                    raise asyncio.CancelledError()
                history.feed(i, done.get(segments[i].start), ConfirmedOfficialTerms())
        return prepared, history, done, first

    # The prefix can cover almost 200,000 scalars on the final resume.
    (segments, pending), history, done, first = (
        await offload(prepare) if offload else prepare()
    )
    budget = execution_budget or OperationExecutionBudget.for_segments(
        sum(s.start in pending and s.core_start < s.core_end for s in segments)
    )

    def replay(start: int, stop: int) -> None:
        for i in range(start, stop):
            if should_cancel is not None and should_cancel():
                raise asyncio.CancelledError()
            history.feed(i, done.get(segments[i].start), ConfirmedOfficialTerms())

    count = 0
    index = first
    while index < len(segments):
        if should_cancel is not None and should_cancel():
            raise asyncio.CancelledError()
        if segments[index].start not in pending:
            stop = index + 1
            while stop < len(segments) and segments[stop].start not in pending:
                stop += 1
            if stop < len(segments):
                if offload:
                    await offload(replay, index, stop)
                else:
                    replay(index, stop)
            index = stop
            continue
        s = segments[index]
        wire_s = _delivery_segment(
            request.source, segments, index, to_chinese=request.to_chinese
        )
        unit = Unit(wire_s, index)
        yield unit
        core = request.source[s.core_start : s.core_end]
        call = UnitCall(
            unit,
            core,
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
                    draft_text = event.text.strip(_WS)
                    if draft_text:
                        prefix = _join_prefix(
                            request.source,
                            segments,
                            index,
                            wire_s,
                            done,
                            draft_text,
                            to_chinese=request.to_chinese,
                        )
                        yield Draft(event.unit, prefix + draft_text)
                else:
                    result = event
        if result.outcome.failed:
            yield Complete(budget.calls_used, "error", result.outcome)
            return
        text = result.outcome.text.strip(_WS) if call.core else ""
        parts = _strip_parts_outer_ws(result.parts) if result.parts else result.parts
        prefix = _join_prefix(
            request.source,
            segments,
            index,
            wire_s,
            done,
            text,
            to_chinese=request.to_chinese,
        )
        if prefix:
            text = prefix + text
            if parts:
                parts = (replace(parts[0], text=prefix + parts[0].text), *parts[1:])
        if parts is not result.parts:
            result = replace(result, parts=parts)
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
        done[s.start] = finished
        history.feed(index, finished, result.official)
        count += 1
        yield CompletedSegment(unit, finished, result)
        if count == len(pending):
            break
        if request.max_units is not None and count >= request.max_units:
            yield Complete(budget.calls_used, "unit_limit")
            return
        index += 1
    yield Complete(budget.calls_used)
