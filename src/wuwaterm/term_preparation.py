"""Prepare selected terms for translation without owning the model or database.

Plain and protected text share span decisions and placeholder numbering. The
caller supplies a dictionary snapshot and controls whether prepared plain text
may use its admissible NFKC spellings.
"""

from __future__ import annotations

import bisect
import re
import secrets
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Literal

from .cjk_span import (
    SINGLE_CHAR_AMBIGUOUS_MENTION,
    SINGLE_CHAR_NAME_MENTION,
    classify_single_character_mention,
)
from .domain_knowledge import has_query_domain_context
from .english_plural import number_variants, plural_forms
from .normalize import LINE_BREAK_RE, LINE_BREAKS, match_view
from .text_spans import clause_units
from .protected_text import ProtectedText
from .single_char_context import (
    ContextEntity,
    ContextEvaluation,
    RequestContextIndex,
    evaluate_ambiguous_mention,
)
from .skill_references import SkillReference, skill_occurrences
from .term_matching import (
    ReferenceCandidates,
    SoftCasingMatch,
    SoftCasingReferenceIndex,
    TermSpan,
    TermSpanMatcher,
    has_latin_word_boundaries,
    is_cjk_character,
    reference_span_admitted,
    select_term_spans,
    resolve_matcher,
    spelling_candidates,
)


# Names can be ordinary words in English; the model needs context to choose.
# In the other direction every term is a reference so English can inflect it.
CONTEXTUAL_REFERENCE_CATEGORIES = frozenset({"resonator", "speaker"})

Lockable = tuple[tuple[str, tuple[str, str]], ...]
Lock = tuple[str, str, str]

_SCOPED_ORIGINS = frozenset({"scoped_skill_stem", "derived_soft_casing"})
_PARAGRAPH_GATED_ORIGINS = frozenset(
    {"derived_soft_casing", "dictionary_soft_casing"}
)
_SCOPED_REASONS = frozenset(
    {
        "single_char_name_mention",
        "ambiguous_alternative",
        "soft_casing",
        "local_skill_action",
    }
)
_OPAQUE_PLACEHOLDER_RE = re.compile(r"__WUWA_(?:TERM|HTML)_[0-9a-f]{16}_[0-9]{4,}__")
# One inline markup tag or template field on a single line. A snippet that
# starts or ends inside one is not context, it is half a token.
_INLINE_MARKUP_RE = re.compile(r"<[^<>\n]{0,120}>|\{[^{}\n]{1,64}\}")
SCOPED_SNIPPET_RADIUS = 6
SCOPED_ALL_OCCURRENCES_THRESHOLD = 4


class _ShiftMap:
    """Prefix sums of placeholder replacements for O(log n) coordinate shifts.

    A replacement pairs the source end offset of a locked span with the length
    delta the placeholder added at that offset. Selected spans are ordered and
    disjoint, so the offsets rise and a coordinate's model position is the sum
    of the deltas at or before it. Keeping the running total once answers every
    later lookup with one binary search instead of another linear sum.
    """

    __slots__ = ("_edges", "_cumulative")

    def __init__(self, replacements: Sequence[tuple[int, int]]) -> None:
        edges: list[int] = []
        cumulative: list[int] = []
        total = 0
        for edge, delta in replacements:
            total += delta
            edges.append(edge)
            cumulative.append(total)
        self._edges = edges
        self._cumulative = cumulative

    def at(self, position: int) -> int:
        """Total delta applied at or before ``position``."""
        index = bisect.bisect_right(self._edges, position) - 1
        return self._cumulative[index] if index >= 0 else 0

    def shifted(self, position: int) -> int:
        """Model-text coordinate of a source coordinate."""
        return position + self.at(position)


@dataclass(frozen=True)
class TermOccurrence:
    """One matched occurrence of a dictionary term inside a visible segment.

    ``start`` and ``end`` index the visible segment at ``segment_index``.
    ``model_start`` and ``model_end`` index the final ``locked_text`` handed to
    the model (after term and structural placeholder substitution).

    ``position`` is explainable evidence authority, not a second match:
    ``admitted`` means the occurrence may name the entity here; ``uncertain``
    means only formal shape (quotation, or a one-word name continued by an
    unknown capitalized word) suggests another use, with no local context
    that keeps it. An uncertain occurrence keeps its exact coordinates and the
    dictionary pair, so the prompt can mark it ``POSSIBLY at:`` and later
    position checks can protect the preserved source name; it is never a
    hard ``NOT at:``.
    """

    start: int
    end: int
    matched_text: str
    segment_index: int = 0
    model_start: int | None = None
    model_end: int | None = None
    # Excluded from repr so existing snapshots of a default occurrence stay
    # byte-identical; position is behavior, not presentation.
    position: Literal["admitted", "uncertain"] = field(
        default="admitted", repr=False
    )

    @property
    def admitted(self) -> bool:
        return self.position == "admitted"

    @property
    def uncertain(self) -> bool:
        return self.position == "uncertain"

    def shifted_model(self, delta: int) -> TermOccurrence:
        if self.model_start is None or self.model_end is None:
            return self
        return TermOccurrence(
            start=self.start,
            end=self.end,
            matched_text=self.matched_text,
            segment_index=self.segment_index,
            model_start=self.model_start + delta,
            model_end=self.model_end + delta,
            position=self.position,
        )


@dataclass(frozen=True)
class TermReference:
    """Structured dictionary reference handed to the LLM as contextual guidance."""

    source: str
    zh: str
    en: str
    category: str
    occurrences: tuple[TermOccurrence, ...] = ()
    origin: str = "dictionary"
    reason: str = ""

    def dedupe_key(self) -> tuple[str, str, str, str]:
        return (self.source, self.zh, self.en, self.category)

    def as_tuple(self) -> tuple[str, str, str, str]:
        return (self.source, self.zh, self.en, self.category)


Reference = TermReference


@dataclass(frozen=True)
class AmbiguousMention:
    """A one-character name surface whose occurrence is ``ambiguous_mention``.

    It records state only: it is never a placeholder lock, never a
    ``TermReference``, and never evidence for selective locking or for
    paragraph-level derived gating. ``occurrence`` carries the same visible and
    model-text coordinates as a reference occurrence; ``evaluation`` holds the
    request-local evidence from ``single_char_context``.
    """

    source: str
    zh: str
    en: str
    category: str
    occurrence: TermOccurrence
    evaluation: ContextEvaluation

    def shifted_model(self, delta: int) -> AmbiguousMention:
        return AmbiguousMention(
            source=self.source,
            zh=self.zh,
            en=self.en,
            category=self.category,
            occurrence=self.occurrence.shifted_model(delta),
            evaluation=self.evaluation,
        )


@dataclass(frozen=True)
class PreparedTerms:
    locked_text: str
    locks: tuple[Lock, ...]
    references: tuple[TermReference, ...]
    ambiguous: tuple[AmbiguousMention, ...] = ()


def new_placeholder_prefix(source_text: str) -> str:
    while True:
        prefix = f"__WUWA_TERM_{secrets.token_hex(8)}_"
        if prefix not in source_text:
            return prefix


def is_contextual_reference(category: str, *, to_chinese: bool) -> bool:
    """Return whether a category reaches the model as a reference.

    English needs number and articles, so every category is a reference in
    that direction. In Chinese, names remain references because the same
    English surface can be an ordinary word; other categories are locked.
    """
    if not to_chinese:
        return True
    return category in CONTEXTUAL_REFERENCE_CATEGORIES


def is_occurrence_scoped_reference(ref: TermReference) -> bool:
    """Return whether ``ref`` applies only to specific admitted occurrences.

    Three mechanisms are unconditionally occurrence-scoped: single-character
    CJK resonator/speaker mentions, bounded closed-class 2-character skill
    stems, and a reference carrying a position-uncertain occurrence. Legacy
    tuple references without occurrences remain global references.
    """
    return (
        ref.origin == "scoped_skill_stem"
        or ref.reason == "single_char_name_mention"
        or (len(ref.source) == 1 and is_cjk_character(ref.source) and bool(ref.occurrences))
        or any(not occ.admitted for occ in ref.occurrences)
    )


def _is_paragraph_gated_reference(ref: TermReference) -> bool:
    """Return whether ``ref`` came from paragraph-gated admission.

    Both the derived soft-casing channel and the case-relaxed channel for
    established official English names are gated by the natural paragraph, so
    both are promoted to the scoped block when ``locked_text`` also contains an
    occurrence the gate withheld.
    """
    return ref.origin in _PARAGRAPH_GATED_ORIGINS or ref.reason in {
        "soft_casing",
        "reference_only",
    }


def _has_valid_model_occurrences(ref: TermReference) -> bool:
    return bool(ref.occurrences) and all(
        type(occ.model_start) is int and type(occ.model_end) is int
        for occ in ref.occurrences
    )


def _single_char_sources(
    lockable: Lockable,
) -> Sequence[tuple[str, tuple[str, str]]]:
    """The single-character CJK lockable surfaces, without rescanning the dictionary.

    ``LockableSnapshot.eligible_lockable`` carries this request-invariant
    subset, so the hot path reads it instead of walking ~20k surfaces in each
    of the five preparation passes that only care about one-character names.
    A plain lockable tuple (a public ``lock_terms`` caller, a test) is filtered
    once per call, which is still one scan instead of five.
    """
    indexed = getattr(lockable, "single_char_sources", None)
    if indexed is not None:
        return indexed
    return tuple(
        (source, official)
        for source, official in lockable
        if len(source) == 1 and is_cjk_character(source)
    )


def _raw_surface_spans(text: str, surface: str) -> list[tuple[int, int]]:
    """Find every raw occurrence of ``surface`` in ``text``.

    Latin-only surfaces require Latin word boundaries so ``tuner`` does not
    collide with ``retuner`` or ``tuners``; CJK surfaces match substrings.
    """
    if not surface:
        return []
    is_latin_only = not any(is_cjk_character(ch) for ch in surface) and any(
        ch.isalpha() for ch in surface
    )
    spans: list[tuple[int, int]] = []
    pos = text.find(surface)
    while pos != -1:
        end = pos + len(surface)
        if not is_latin_only or has_latin_word_boundaries(text, pos, end):
            spans.append((pos, end))
        pos = text.find(surface, pos + 1)
    return spans


def _is_strictly_enclosed(
    span: tuple[int, int], global_occ_spans: Sequence[tuple[int, int]]
) -> bool:
    start, end = span
    return any(
        g_start <= start and end <= g_end and (g_start < start or end < g_end)
        for g_start, g_end in global_occ_spans
    )


# A known Latin surface can stand inside a longer unknown proper name
# (``Aster Voss``) or as a quoted label (``the exhibit labeled
# "Aster"``). Shape alone cannot say that occurrence is an ordinary word or a
# different person, so it never produces a hard exclusion: it only marks the
# occurrence uncertain. An official full name, an explicit alias frame, or
# (for a quoted spelling) local game context keeps it admitted.
_QUOTE_PAIRS: Mapping[str, str] = {
    "\u201c": "\u201d",
    "\u2018": "\u2019",
    "\u300c": "\u300d",
    "\u300e": "\u300f",
    '"': '"',
}
# Capitalized grammar words are not the unknown second half of a proper name:
# ``Aster The Brave`` is a title, not a different person named ``The``.
_CAPITALIZED_FUNCTION_WORDS = frozenset(
    {
        "a", "an", "and", "as", "at", "but", "by", "for", "from", "he",
        "her", "his", "i", "in", "is", "it", "its", "of", "on", "or",
        "she", "that", "the", "their", "they", "this", "to", "was", "we",
        "were", "with", "you",
    }
)
# Syntax that states the quoted spelling is the entity's own other name.
_EXPLICIT_ALIAS_MARKERS = ("known as", "aka", "a.k.a.", "alias", "aliased as")


def _enclosing_quote(
    text: str, start: int, end: int
) -> tuple[int, int] | None:
    """The quote pair that directly encloses ``text[start:end]``, if any."""
    if start <= 0 or end >= len(text):
        return None
    if _QUOTE_PAIRS.get(text[start - 1]) != text[end]:
        return None
    return start - 1, end + 1


def _states_explicit_alias(text: str, quote_start: int) -> bool:
    """Whether the text right before a quote explicitly calls it an alias."""
    prefix = text[:quote_start].rstrip().casefold()
    return any(prefix.endswith(marker) for marker in _EXPLICIT_ALIAS_MARKERS)


def name_position_anchor(
    text: str, start: int, end: int
) -> tuple[tuple[str, str] | None, str | None]:
    """Local anchor that keeps a doubtful name occurrence identifiable.

    Returns ``(quote_pair, continuation)``: the occurrence is enclosed in a
    quote pair, or a capitalized word follows it through spaces. A retry that
    keeps the anchor but replaces the source spelling before it with the
    official translation has overwritten the preserved name; one that
    translates an unrelated occurrence of the same surface has not.
    """
    quote = _enclosing_quote(text, start, end)
    if quote is not None:
        return (text[quote[0]], text[quote[1]]), None
    match = re.match(r"[ \t]+([A-Z][A-Za-z'\u2019\-]*)", text[end:])
    return None, match.group(1) if match is not None else None


def _following_capitalized_tokens(
    text: str, start: int, *, limit: int = 2
) -> tuple[tuple[int, int, str], ...]:
    """Capitalized Latin words continuing the run after ``start``.

    Only the first two are needed: one word can be a surname-like fragment,
    a second word already makes the continuation a title or descriptor.
    """
    tokens: list[tuple[int, int, str]] = []
    pos = start
    while len(tokens) < limit:
        match = re.match(r"[ \t]+([A-Z][A-Za-z0-9'\u2019\-]*)", text[pos:])
        if match is None:
            break
        token = match.group(1)
        if token.casefold() in _CAPITALIZED_FUNCTION_WORDS:
            break
        token_start = pos + match.start(1)
        token_end = pos + match.end(1)
        if not has_latin_word_boundaries(text, token_start, token_end):
            break
        tokens.append((token_start, token_end, token))
        pos = token_end
    return tuple(tokens)


def _lowercase_latin_words(text: str) -> frozenset[str]:
    """Casefolded Latin words the request itself writes lowercase.

    A capitalized continuation that also appears lowercase in the same request
    is an ordinary word (a title, a stat, a topic), not the second half of a
    person's name. This reads the request's own usage instead of an English
    word list.
    """
    return frozenset(
        match.group(0).casefold()
        for match in re.finditer(r"[A-Za-z][A-Za-z'\u2019\-]*", text)
        if match.group(0)[0].islower()
    )


_SHORT_TITLE_MAX_LEN = 40
_SHORT_TITLE_EVIDENCE_WINDOW = 64
_TITLE_SENTENCE_END = frozenset("。！？!?；;.…")


def _line_bounds(text: str, pos: int) -> tuple[int, int]:
    line_start = max(text.rfind(ch, 0, pos) for ch in LINE_BREAKS) + 1
    following = LINE_BREAK_RE.search(text, pos)
    line_end = following.start() if following is not None else len(text)
    return line_start, line_end


def _short_title_position(
    text: str,
    start: int,
    end: int,
    known_spans: Sequence[tuple[int, int]],
) -> bool:
    """Whether this fragment sits in a short title with independent evidence.

    A title line continues with lowercase running words after the name
    (``Aster Build in a Guide``), unlike a bare two-word name
    (``Aster Voss``). It is also short, has no sentence punctuation, and the
    next 64 characters carry at least two selected official spans. The check
    never looks at the whole document or at same-name occurrences elsewhere.
    """
    line_start, line_end = _line_bounds(text, start)
    line = text[line_start:line_end]
    if not line or len(line) > _SHORT_TITLE_MAX_LEN:
        return False
    if any(ch in _TITLE_SENTENCE_END for ch in line):
        return False
    if (
        re.search(r"(?<![A-Za-z0-9])[a-z][a-z0-9'\u2019\-]*", text[end:line_end])
        is None
    ):
        return False
    window_end = min(len(text), line_end + _SHORT_TITLE_EVIDENCE_WINDOW)
    evidence = {
        span
        for span in known_spans
        if line_end <= span[0] and span[1] <= window_end
    }
    return len(evidence) >= 2


def _uncertain_latin_name_spans(
    text: str,
    selected: Sequence[TermSpan],
    categories: Mapping[str, str],
    known_spans: Sequence[tuple[int, int]] | None = None,
) -> frozenset[tuple[int, int]]:
    """Selected Latin occurrences whose position evidence is only formal.

    This is not a rejection. Two shapes raise doubt without settling it:

    - a quoted spelling that is not clause-initial and carries no game
      context (``the exhibit labeled "Aster"``), while a clause-initial
      ``"Aster" nodded`` stays an ordinary emphasis/dialogue mention;
    - a one-word name directly followed by one unknown capitalized word
      (``Aster Voss``).

    For a quoted spelling, local game context in the same clause keeps the
    occurrence admitted. A selected official term covering the occurrence, an
    explicit alias frame (``known as "Aster"``), or a longer capitalized
    continuation (``Aster Build Guide`` is a title, not a two-word person)
    keeps it admitted too. The fragment rule never reads clause context: a
    known character elsewhere in the sentence does not vouch for an unknown
    full name. A lone odd name is marked
    uncertain instead of being upgraded to the known character, and nothing
    here produces the hard ``NOT at:`` exclusion.

    The authority order is: official full name and explicit alias first;
    then local domain context; then formal shape, which can only lower the
    obligation to uncertain. A multi-word capitalized continuation and a
    left-hand compound (``Voss Aster``) are deliberately not judged.
    """
    if not selected:
        return frozenset()
    selected_spans = tuple(
        (span.start, span.end) for span in selected
    ) if known_spans is None else tuple(known_spans)
    latin = tuple(
        (span.start, span.end, span.source)
        for span in selected
        if span.source and span.source.isascii() and any(ch.isalpha() for ch in span.source)
    )
    if not latin:
        return frozenset()
    units = clause_units(text)
    lowercase_words = _lowercase_latin_words(text)
    uncertain: set[tuple[int, int]] = set()
    for start, end, surface in latin:
        if any(
            other_start < start and end < other_end
            for other_start, other_end in selected_spans
        ):
            continue
        quote = _enclosing_quote(text, start, end)
        if quote is not None:
            unit = next(
                (item for item in units if item[0] <= start and end <= item[1]),
                None,
            )
            context = (
                text[unit[0] : unit[1]] if unit is not None else text[start:end]
            )
            clause_initial = unit is not None and all(
                ch.isspace() or ch in _QUOTE_PAIRS
                for ch in text[unit[0] : start]
            )
            if (
                not clause_initial
                and not _states_explicit_alias(text, quote[0])
                and not has_query_domain_context(context)
            ):
                uncertain.add((start, end))
            continue
        if (
            len(surface.split()) != 1
            or categories.get(surface, "") not in CONTEXTUAL_REFERENCE_CATEGORIES
        ):
            # A fragment reading is about person names. Element, item and
            # location terms keep their reference beside a capitalized word.
            continue
        run = _following_capitalized_tokens(text, end)
        if not run:
            continue
        token_start, token_end, token_text = run[0]
        if len(run) > 1:
            # A multi-token continuation is a title or descriptor, not a
            # two-word person name.
            continue
        if token_text.isupper() and len(token_text) > 1:
            # Acronyms (DMG, ATK) are not surnames.
            continue
        if any(
            other_start < token_end and token_start < other_end
            for other_start, other_end in selected_spans
        ):
            continue
        folded = token_text.casefold()
        if {folded, *number_variants(folded)} & lowercase_words:
            continue
        if _short_title_position(
            text, start, end, selected_spans
        ):
            continue
        uncertain.add((start, end))
    return frozenset(uncertain)


@dataclass(frozen=True)
class ReferencePartition:
    """One prompt partition plus the scans it already paid for.

    Prompt assembly needs the same partition again for scoped rendering, so
    the raw surface occurrences and the global span list are handed back
    instead of being recomputed by every later reader.
    """

    global_refs: tuple[TermReference, ...]
    scoped_refs: tuple[TermReference, ...]
    global_spans: tuple[tuple[int, int], ...]
    raw_spans: Mapping[str, tuple[tuple[int, int], ...]]


def partition_references(
    locked_text: str,
    references: Sequence[TermReference],
) -> ReferencePartition:
    """Split references into global vs. occurrence-scoped prompt blocks.

    Unconditionally occurrence-scoped references (single-char CJK names and
    ``scoped_skill_stem``) always enter the scoped block, and so does any
    reference carrying a position-uncertain occurrence (a quoted spelling or
    a one-word name continued by an unknown capitalized word), so its
    admitted and uncertain positions can be told apart with ``ONLY at:`` /
    ``POSSIBLY at:``.
    Paragraph-gated derived references (``derived_soft_casing`` and
    ``reference_only``) are promoted to the scoped block whenever
    ``locked_text`` contains at least one unadmitted occurrence not strictly
    enclosed by a global reference; when all occurrences in ``locked_text``
    are admitted they remain global.
    """
    scoped_indices: set[int] = {
        idx
        for idx, ref in enumerate(references)
        if is_occurrence_scoped_reference(ref)
    }
    raw_spans: dict[str, tuple[tuple[int, int], ...]] = {}
    view: _MatchView | None = None

    def raw(surface: str) -> tuple[tuple[int, int], ...]:
        nonlocal view
        spans = raw_spans.get(surface)
        if spans is None:
            if view is None:
                view = _MatchView(locked_text)
            spans = view.surface_spans(surface)
            raw_spans[surface] = spans
        return spans

    global_occ_spans: tuple[tuple[int, int], ...] = ()
    changed = True
    while changed:
        changed = False
        global_occ_spans = tuple(
            (occ.model_start, occ.model_end)
            for idx, ref in enumerate(references)
            if idx not in scoped_indices
            for occ in ref.occurrences
            if occ.admitted
            and type(occ.model_start) is int
            and type(occ.model_end) is int
        )

        for idx, ref in enumerate(references):
            if idx in scoped_indices:
                continue
            if not (
                _is_paragraph_gated_reference(ref)
                and _has_valid_model_occurrences(ref)
            ):
                continue
            admitted_set = {
                (occ.model_start, occ.model_end)
                for occ in ref.occurrences
                if occ.admitted
                and type(occ.model_start) is int
                and type(occ.model_end) is int
            }
            has_unadmitted = any(
                span not in admitted_set
                and not _is_strictly_enclosed(span, global_occ_spans)
                for span in raw(ref.source)
            )
            if has_unadmitted:
                scoped_indices.add(idx)
                changed = True

    # The snippet renderer and mixed-name lock must see the same unadmitted
    # occurrences as the scope decision, in final model coordinates.
    for idx in scoped_indices:
        raw(references[idx].source)
    return ReferencePartition(
        global_refs=tuple(
            ref for idx, ref in enumerate(references) if idx not in scoped_indices
        ),
        scoped_refs=tuple(
            ref for idx, ref in enumerate(references) if idx in scoped_indices
        ),
        global_spans=global_occ_spans,
        raw_spans=raw_spans,
    )


def references_need_scope_instruction(references: Sequence[TermReference]) -> bool:
    """Return whether any reference needs the scoped-reference explanation.

    Plain single-meaning multi-character references keep the pre-admission
    prompt bytes unchanged. Scoped mechanisms opt into the explanation:
    an admitted one-character name mention, a surface with competing official
    pairs, a soft-cased derived name, or a bounded local skill stem.
    """
    seen_pairs_by_source: dict[str, set[tuple[str, str]]] = {}
    for ref in references:
        if ref.origin in _SCOPED_ORIGINS or ref.reason in _SCOPED_REASONS:
            return True
        if is_occurrence_scoped_reference(ref):
            return True
        pairs = seen_pairs_by_source.setdefault(ref.source, set())
        pairs.add((ref.zh, ref.en))
        if len(pairs) > 1:
            return True
    return False


def validated_reference_ranges(
    text: str,
    references: Sequence[TermReference],
    *,
    to_chinese: bool,
    extra_scoped: Sequence[TermReference] = (),
) -> list[dict[str, object]]:
    """Build and validate occurrence ranges against the exact model input.

    Validates every occurrence-scoped reference (admitted single-character CJK
    names, ``origin == "scoped_skill_stem"``, and any dynamically promoted
    scoped references in ``extra_scoped``). Every emitted coordinate is checked
    against ``text`` (the actual user message after placeholders) before any
    request leaves the process.
    """
    extra_ids = {id(ref) for ref in extra_scoped}
    raw_spans: list[tuple[int, int, str, str | None]] = []
    for ref in references:
        if not is_occurrence_scoped_reference(ref) and id(ref) not in extra_ids:
            continue
        is_skill_stem = ref.origin == "scoped_skill_stem"
        if not isinstance(ref.source, str) or not ref.source or not ref.occurrences:
            raise ValueError("reference range does not match the model input")
        target: str | None = None
        if is_skill_stem:
            target = ref.zh if to_chinese else ref.en
            if not isinstance(target, str) or not target:
                raise ValueError("reference range does not match the model input")
        for occ in ref.occurrences:
            start = occ.model_start
            end = occ.model_end
            # The exact surface always passes. A variant spelling passes only
            # when the occurrence recorded it *and* the channel derives it
            # from this surface, so a recorded matched_text cannot vouch for
            # a range the matcher would never have located.
            if (
                type(start) is not int
                or type(end) is not int
                or start < 0
                or end <= start
                or end > len(text)
                or not (
                    text[start:end] == ref.source
                    or (
                        text[start:end] == occ.matched_text
                        and _recorded_spelling_supported(ref.source, occ.matched_text)
                    )
                )
            ):
                raise ValueError("reference range does not match the model input")
            raw_spans.append((start, end, ref.source, target))

    if not raw_spans:
        return []

    ordered = sorted(
        set(raw_spans),
        key=lambda item: (item[0], item[1], item[2], item[3] or ""),
    )
    grouped: dict[tuple[str, str | None], list[list[int]]] = {}
    for start, end, source, target in ordered:
        grouped.setdefault((source, target), []).append([start, end])

    payload: list[dict[str, object]] = []
    for (source, target), ranges in grouped.items():
        entry: dict[str, object] = {"source": source, "ranges": ranges}
        if target is not None:
            entry["target"] = target
        payload.append(entry)
    return payload


def _recorded_spelling_supported(source: str, matched_text: str) -> bool:
    """Whether ``matched_text`` is a spelling the matcher may derive from ``source``.

    The matcher locates the exact surface, its admissible NFKC spellings and a
    bounded English plural of either. Validation accepts exactly that set: a
    recorded ``matched_text`` alone never vouches for a range the matcher could
    not have located.
    """
    actual = _MatchView(matched_text).text
    actual_folded = actual.casefold()
    for form in (source, *spelling_candidates(source)):
        if actual == form:
            return True
        # The soft-casing channel is case-insensitive and adds a bounded
        # plural, so ``echoes`` is a spelling of ``Echo`` as much as
        # ``Echoes`` is.
        if actual_folded in {plural.casefold() for plural in plural_forms(form)}:
            return True
    return False


def _snap_out_of_markup(
    text: str, pos: int, *, forward: bool, lower_bound: int, upper_bound: int
) -> int:
    """Move a snippet edge out of an inline tag or template field.

    A radius cut that lands inside ``<color=#FFD700>`` or ``{0}`` hands the
    model half a token, which it then tends to "clean up" by dropping the tag
    from its answer. Snapping to the token edge on the same side keeps the
    snippet markup-balanced.
    """
    for match in _INLINE_MARKUP_RE.finditer(text, lower_bound, upper_bound):
        if match.start() >= pos:
            break
        if match.start() < pos < match.end():
            return match.end() if forward else match.start()
    return pos


def _local_context_snippet(
    text: str,
    start: int,
    end: int,
    *,
    radius: int | None = SCOPED_SNIPPET_RADIUS,
    window_bounds: tuple[int, int] | None = None,
) -> str:
    """Extract a bounded single-line local context snippet marking ``text[start:end]``.

    ``radius=None`` uses the full line (or ``window_bounds`` when given for a
    whole-paragraph escalation). Any internal newlines are collapsed to spaces
    so every scoped reference remains one line.
    """
    if window_bounds is None:
        line_start = max(text.rfind(ch, 0, start) for ch in LINE_BREAKS) + 1
        following = LINE_BREAK_RE.search(text, end)
        line_end = following.start() if following else len(text)
    else:
        line_start, line_end = window_bounds

    left_bound = line_start
    right_bound = line_end
    for match in _OPAQUE_PLACEHOLDER_RE.finditer(text, line_start, line_end):
        if match.end() <= start and match.end() > left_bound:
            left_bound = match.end()
        elif match.start() >= end and match.start() < right_bound:
            right_bound = match.start()
            break

    lo = left_bound if radius is None else max(left_bound, start - radius)
    hi = right_bound if radius is None else min(right_bound, end + radius)
    lo = _snap_out_of_markup(
        text, lo, forward=False, lower_bound=left_bound, upper_bound=right_bound
    )
    hi = _snap_out_of_markup(
        text, hi, forward=True, lower_bound=left_bound, upper_bound=right_bound
    )
    left = LINE_BREAK_RE.sub(" ", text[lo:start])
    right = LINE_BREAK_RE.sub(" ", text[end:hi])
    return f"{left}「{text[start:end]}」{right}".strip()


def _disambiguate_scoped_snippets(
    locked_text: str,
    groups: Mapping[str, Sequence[tuple[int, int]]],
    *,
    radius: int = SCOPED_SNIPPET_RADIUS,
) -> dict[str, list[str]]:
    """Build labelled snippets that never collide across labels.

    One call serves every position class (`ONLY at`, `POSSIBLY at`, `NOT at`).
    Repeating spans of the same label share one snippet, so a hundred equal
    ``Alpha Voss`` positions stay one line instead of inflating to a hundred.
    Only a snippet that appears under two different labels escalates, and every
    span carrying it escalates together:

    1. wider same-line windows (12, 24, 48, 96, full line);
    2. full natural paragraph;
    3. 1-based paragraph prefix ``[P{n}]`` when colliding spans cross paragraphs;
    4. exact scalar range ``[start,end)`` when identical text recurs in one
       paragraph.
    """
    maps: dict[str, dict[tuple[int, int], str]] = {
        label: {
            span: _local_context_snippet(locked_text, *span, radius=radius)
            for span in spans
        }
        for label, spans in groups.items()
        if spans
    }

    def cross_collisions() -> set[str]:
        labels_by_value: dict[str, set[str]] = {}
        for label, mapping in maps.items():
            for value in set(mapping.values()):
                labels_by_value.setdefault(value, set()).add(label)
        return {
            value for value, labels in labels_by_value.items() if len(labels) > 1
        }

    collisions = cross_collisions()
    if collisions:
        for step_radius in (12, 24, 48, 96, None):
            if step_radius is not None and step_radius <= radius:
                continue
            for mapping in maps.values():
                for span, value in list(mapping.items()):
                    if value in collisions:
                        mapping[span] = _local_context_snippet(
                            locked_text, *span, radius=step_radius
                        )
            collisions = cross_collisions()
            if not collisions:
                break

    if collisions:
        para_spans = _paragraph_spans(locked_text)
        for mapping in maps.values():
            for span, value in list(mapping.items()):
                if value in collisions:
                    p_idx = _paragraph_index(para_spans, span[0])
                    mapping[span] = _local_context_snippet(
                        locked_text,
                        *span,
                        radius=None,
                        window_bounds=para_spans[p_idx],
                    )
        collisions = cross_collisions()
        for value in list(collisions):
            matching = [
                (label, span)
                for label, mapping in maps.items()
                for span, snippet in mapping.items()
                if snippet == value
            ]
            p_nums = {
                _paragraph_index(para_spans, span[0]) + 1 for _label, span in matching
            }
            if len(p_nums) > 1:
                for label, span in matching:
                    p_num = _paragraph_index(para_spans, span[0]) + 1
                    maps[label][span] = f"[P{p_num}] {maps[label][span]}"
        collisions = cross_collisions()

    if collisions:
        for mapping in maps.values():
            for span, value in list(mapping.items()):
                if value in collisions:
                    mapping[span] = f"{value} [{span[0]},{span[1]})"

    return {
        label: list(dict.fromkeys(maps[label][span] for span in spans))
        for label, spans in groups.items()
        if label in maps
    }


def format_scoped_reference_lines(
    locked_text: str,
    references: Sequence[TermReference],
    *,
    to_chinese: bool,
    radius: int = SCOPED_SNIPPET_RADIUS,
    compress_threshold: int = SCOPED_ALL_OCCURRENCES_THRESHOLD,
    partition: ReferencePartition | None = None,
) -> tuple[str, ...]:
    """Render occurrence-scoped references with local context snippets.

    Validates all scoped occurrence coordinates fail-closed via
    ``validated_reference_ranges`` first. Includes both unconditionally
    occurrence-scoped references and paragraph-gated derived references that
    have unadmitted occurrences in ``locked_text``.

    Compression to ``(all occurrences in this text)`` is allowed ONLY when
    ``locked_text`` contains zero other raw occurrences of ``ref.source``
    (``raw_other_count == 0``, including occurrences covered by longer global
    terms). Whenever any other raw occurrence exists — even if covered by a
    longer global term — ``ONLY at:`` snippets are preserved without adding
    global-term spans into ``NOT at:``. A position-uncertain occurrence is
    rendered as ``POSSIBLY at:`` and never lets the compression claim every
    occurrence is admitted.

    ``partition`` is the result a caller already computed for exactly this
    ``locked_text`` and ``references`` (``build_translation_prompt`` does); it
    is reused instead of partitioning the same references twice.
    """
    if partition is None:
        partition = partition_references(locked_text, references)
    scoped_refs = partition.scoped_refs
    validated_reference_ranges(
        locked_text,
        references,
        to_chinese=to_chinese,
        extra_scoped=scoped_refs,
    )

    global_occ_spans = partition.global_spans

    lines: list[str] = []
    for ref in scoped_refs:
        target = ref.zh if to_chinese else ref.en
        if not target or target == ref.source:
            # An identity pair carries no guidance; rendering it as
            # ``Changli = Changli`` only spends prompt budget.
            continue
        admitted_spans = sorted(
            {
                (occ.model_start, occ.model_end)
                for occ in ref.occurrences
                if occ.admitted
                and type(occ.model_start) is int
                and type(occ.model_end) is int
            }
        )
        uncertain_spans = sorted(
            {
                (occ.model_start, occ.model_end)
                for occ in ref.occurrences
                if occ.uncertain
                and type(occ.model_start) is int
                and type(occ.model_end) is int
            }
        )
        if not admitted_spans and not uncertain_spans:
            continue
        admitted_set = set(admitted_spans)
        uncertain_set = set(uncertain_spans)
        other_spans: set[tuple[int, int]] = {
            span
            for span in partition.raw_spans[ref.source]
            if span not in admitted_set and span not in uncertain_set
        }
        raw_other_count = len(other_spans)
        not_at_spans: list[tuple[int, int]] = [
            span
            for span in sorted(other_spans)
            if not _is_strictly_enclosed(span, global_occ_spans)
        ]

        header = f"{ref.source} = {target} ({ref.category})"
        if (
            raw_other_count == 0
            and not uncertain_spans
            and len(admitted_spans) > compress_threshold
        ):
            lines.append(f"{header} — (all occurrences in this text)")
            continue
        rendered = _disambiguate_scoped_snippets(
            locked_text,
            {
                "only": admitted_spans,
                "possibly": uncertain_spans,
                "not": not_at_spans,
            },
            radius=radius,
        )
        only_snippets = rendered.get("only", [])
        possibly_snippets = rendered.get("possibly", [])
        not_snippets = rendered.get("not", [])
        parts: list[str] = []
        if only_snippets:
            parts.append(f"ONLY at: {'; '.join(only_snippets)}")
        if possibly_snippets:
            parts.append(f"POSSIBLY at: {'; '.join(possibly_snippets)}")
        if not_snippets:
            parts.append(f"NOT at: {'; '.join(not_snippets)}")
        if parts:
            lines.append(f"{header} — " + " | ".join(parts))
    return tuple(lines)


def _paragraph_spans(
    text: str,
    *,
    single_newline_paragraphs: bool = False,
) -> tuple[tuple[int, int], ...]:
    """Group original line ranges, ignoring blank lines outside the body.

    Plain text without context uses line-level admission only when no blank
    line separates two non-empty lines. Context and protected requests keep
    single line breaks inside the same paragraph.
    """
    lines: list[tuple[int, int]] = []
    paragraphs: list[tuple[int, int]] = []
    offset = 0
    new_paragraph = True
    for line in text.splitlines(keepends=True):
        end = offset + len(line.rstrip(LINE_BREAKS))
        if line.isspace():
            new_paragraph = True
        else:
            if single_newline_paragraphs:
                lines.append((offset, end))
            if new_paragraph:
                paragraphs.append((offset, end))
            else:
                paragraphs[-1] = (paragraphs[-1][0], end)
            new_paragraph = False
        offset += len(line)
    if single_newline_paragraphs and len(paragraphs) == 1:
        return tuple(lines)
    return tuple(paragraphs) or ((0, len(text)),)


def _paragraph_index(spans: Sequence[tuple[int, int]], offset: int) -> int:
    """Return the paragraph holding ``offset``, or the last one when none does.

    ``spans`` is the ordered, disjoint output of :func:`_paragraph_spans`, so
    the only paragraph that can hold the offset is the last one starting at or
    before it. One binary search replaces the linear scan every caller used to
    pay; the inclusive end and the last-paragraph fallback keep the exact
    behavior at paragraph boundaries and in the gaps between them.
    """
    if not spans:
        return 0
    index = bisect.bisect_right(spans, offset, key=lambda span: span[0]) - 1
    if index >= 0 and spans[index][0] <= offset <= spans[index][1]:
        return index
    return len(spans) - 1


def _soft_casing_evidence_paragraphs(
    context_text: str,
    para_spans: Sequence[tuple[int, int]],
    official_paragraphs: frozenset[int],
    matches: Sequence[SoftCasingMatch],
    context_offset: int,
) -> frozenset[int]:
    """Return paragraphs where a case-relaxed English spelling may be a reference.

    The same paragraph granularity as the derived soft-casing gate applies, and
    a paragraph qualifies through one of two signals:

    - it already holds a non-derived official dictionary span
      (``official_paragraphs``), the gate derived references already use;
    - it carries an explicit Wuthering Waves domain marker
      (``domain_knowledge.has_query_domain_context``): ``resonator``, ``tacet``,
      ``sonata``, ``Wuthering Waves`` and the other curated markers name the
      game themselves.

    Nothing else qualifies, in particular not the relaxed spelling itself. A
    lowercase English word, and equally a lowercase two-word phrase, is often
    ordinary English (``echo``, ``old man``), so a paragraph that says nothing
    else about the game stays untouched. Only the paragraphs that contain a
    match are examined, so an unaffected request pays nothing.
    """
    paragraphs = {
        _paragraph_index(para_spans, context_offset + match.start)
        for match in matches
    }
    evidence: set[int] = set(paragraphs & official_paragraphs)
    for paragraph in paragraphs - evidence:
        start, end = para_spans[paragraph]
        if has_query_domain_context(context_text[start:end]):
            evidence.add(paragraph)
    return frozenset(evidence)


# A lowercase "lullaby" is ordinary English in a singing or humming
# sentence, while the official 安魂/Lullaby row is a game term. Only that one
# pair, only that exact spelling, and only the local grammar of one occurrence
# is withheld; every other meaning and occurrence keeps its reference.
_LULLABY_SPELLING = "lullaby"
_LULLABY_OFFICIAL_PAIR = ("安魂", "Lullaby")
_LULLABY_CONTEXT_CHARS = 64
_LULLABY_SING_OR_HUM = r"(?:sing|sings|sang|sung|singing|hum|hums|hummed|humming)"
_LULLABY_KINSHIP = (
    r"(?:mother|mama|mom|mommy|father|papa|dad|daddy|baby|grandmother|"
    r"grandma|grandfather|grandpa|sister|brother|son|daughter|child)"
)
# "singing a lullaby", "hum mama’s lullaby": one song verb touching the noun,
# optionally with a recipient and a determiner.
_LULLABY_SUNG_LEFT_RE = re.compile(
    rf"\b{_LULLABY_SING_OR_HUM}\s+"
    r"(?:(?:me|you|him|her|us|them)\s+)?"
    rf"(?:(?:a|an|the|my|your|his|her|its|our|their|this|that|some|any)"
    rf"|[^\W_]+['\u2019]s)?\s*$",
    re.IGNORECASE,
)
# "the lullaby her mother used to sing": a kinship subject and its sing/hum
# predicate. An intervening verb may describe equipment instead.
_LULLABY_SUNG_RIGHT_RE = re.compile(
    rf"^\s*(?:(?:my|your|his|her|its|our|their|the)\s+)?{_LULLABY_KINSHIP}"
    rf"\s+(?:used\s+to\s+)?{_LULLABY_SING_OR_HUM}\b",
    re.IGNORECASE,
)


def _lullaby_reads_as_song(
    context_text: str,
    para_spans: Sequence[tuple[int, int]],
    start: int,
    end: int,
) -> bool:
    """Return whether one lowercase ``lullaby`` occurrence is ordinary English.

    ``start`` and ``end`` are context coordinates. Both lookarounds are a
    fixed window clamped to the occurrence's own paragraph, so neither a
    distant verb nor one across a paragraph break can suppress the official
    安魂/Lullaby reference.
    """
    paragraph_start, paragraph_end = para_spans[_paragraph_index(para_spans, start)]
    left = context_text[max(paragraph_start, start - _LULLABY_CONTEXT_CHARS) : start]
    if _LULLABY_SUNG_LEFT_RE.search(left):
        return True
    right = context_text[end : min(paragraph_end, end + _LULLABY_CONTEXT_CHARS)]
    return _LULLABY_SUNG_RIGHT_RE.match(right) is not None


def _collect_soft_casing_references(
    context_text: str,
    matches: Sequence[SoftCasingMatch],
    *,
    evidence: frozenset[int],
    para_spans: Sequence[tuple[int, int]],
    context_offset: int,
    selected: Sequence[TermSpan],
    occurrence_at: Callable[[int, int], TermOccurrence | None],
    references: list[TermReference],
    index_by_key: dict[tuple[str, str, str, str], int],
    categories: Mapping[str, str],
) -> None:
    """Attach admitted case-relaxed spellings as references, never as locks.

    A relaxation of casing and number is a hint about which official pair a
    lowercase English word probably means, so it always stays a reference: no
    placeholder is produced and ``locked_text`` is unchanged. Spans the
    selector already owns are skipped, as is an occurrence overlapping one
    already taken here, so one stretch of text yields one reference line.
    """
    occupied = [(span.start, span.end) for span in selected]
    accepted: list[tuple[int, int]] = []
    for match in sorted(matches, key=lambda item: (item.start - item.end, item.start)):
        if _paragraph_index(para_spans, context_offset + match.start) not in evidence:
            continue
        if any(match.start < end and start < match.end for start, end in occupied):
            continue
        if any(match.start < end and start < match.end for start, end in accepted):
            continue
        accepted.append((match.start, match.end))
        occurrence = occurrence_at(match.start, match.end)
        if occurrence is None:
            continue
        for zh, en in match.pairs:
            if (
                match.spelling == _LULLABY_SPELLING
                and (zh, en) == _LULLABY_OFFICIAL_PAIR
                and _lullaby_reads_as_song(
                    context_text,
                    para_spans,
                    context_offset + match.start,
                    context_offset + match.end,
                )
            ):
                continue
            _append_reference_occurrence(
                references,
                index_by_key,
                source=match.spelling,
                zh=zh,
                en=en,
                category=categories.get(en) or categories.get(zh) or "",
                occurrence=occurrence,
                origin="dictionary_soft_casing",
                reason="soft_casing",
            )


def _paragraphs_with_official_terms(
    context_text: str,
    para_spans: Sequence[tuple[int, int]],
    *,
    lockable: Lockable,
    single_char_sources: Sequence[tuple[str, tuple[str, str]]] | None = None,
    categories: Mapping[str, str],
    reference_only: frozenset[str],
    allow_plural_inflection: bool,
    nfkc_spellings: frozenset[str],
    preselected: Sequence[TermSpan] | None = None,
    preselected_offset: int = 0,
    matcher: TermSpanMatcher | None = None,
) -> frozenset[int]:
    """Return paragraph indices containing >=1 non-derived official dictionary hit.

    Counts both primary non-``reference_only`` dictionary spans and admitted
    single-character resonator/speaker mentions so derived common-noun and
    soft-casing references are gated at natural-paragraph granularity.
    """
    if preselected is not None and preselected_offset == 0:
        primary_spans = list(preselected)
    else:
        primary_spans = [
            span
            for span in select_term_spans(
                context_text,
                lockable,
                context_text,
                0,
                allow_plural_inflection=allow_plural_inflection,
                nfkc_spellings=nfkc_spellings,
                matcher=matcher,
            )
            if reference_span_admitted(span, context_text, 0)
        ]

    qualifying: set[int] = {
        _paragraph_index(para_spans, span.start)
        for span in primary_spans
        if span.source not in reference_only
    }
    for source, _official in (
        _single_char_sources(lockable)
        if single_char_sources is None
        else single_char_sources
    ):
        if categories.get(source, "") not in CONTEXTUAL_REFERENCE_CATEGORIES:
            continue
        start = context_text.find(source)
        while start != -1:
            end = start + 1
            if not any(span.start <= start < span.end for span in primary_spans) and (
                classify_single_character_mention(context_text, start, end)
                == SINGLE_CHAR_NAME_MENTION
            ):
                qualifying.add(_paragraph_index(para_spans, start))
            start = context_text.find(source, start + 1)
    return frozenset(qualifying)


def _span_category(
    source: str, official: tuple[str, str], categories: Mapping[str, str]
) -> str:
    zh, en = official
    return categories.get(source) or categories.get(en) or categories.get(zh) or ""


def _context_entities(
    context_text: str,
    *,
    lockable: Lockable,
    single_char_sources: Sequence[tuple[str, tuple[str, str]]] | None = None,
    categories: Mapping[str, str],
    reference_only: frozenset[str],
    allow_plural_inflection: bool,
    nfkc_spellings: frozenset[str],
    preselected: Sequence[TermSpan] | None = None,
    matcher: TermSpanMatcher | None = None,
) -> tuple[ContextEntity, ...]:
    """Admitted, non-derived official entities in the visible request text.

    The same admission ``_paragraphs_with_official_terms`` counts: primary
    dictionary spans outside ``reference_only`` plus one-character
    resonator/speaker occurrences that are ``name_mention``. An
    ``ambiguous_mention`` is never an entity, so no uncertain character can
    vouch for another.
    """
    if preselected is not None:
        primary_spans = list(preselected)
    else:
        primary_spans = [
            span
            for span in select_term_spans(
                context_text,
                lockable,
                context_text,
                0,
                allow_plural_inflection=allow_plural_inflection,
                nfkc_spellings=nfkc_spellings,
                matcher=matcher,
            )
            if reference_span_admitted(span, context_text, 0)
        ]
    entities: list[ContextEntity] = [
        ContextEntity(
            start=span.start,
            end=span.end,
            source=span.source,
            zh=span.official[0],
            en=span.official[1],
            category=_span_category(span.source, span.official, categories),
        )
        for span in primary_spans
        if span.source not in reference_only
    ]
    for source, official in (
        _single_char_sources(lockable)
        if single_char_sources is None
        else single_char_sources
    ):
        category = categories.get(source, "")
        if category not in CONTEXTUAL_REFERENCE_CATEGORIES:
            continue
        start = context_text.find(source)
        while start != -1:
            end = start + 1
            if not any(span.start <= start < span.end for span in primary_spans) and (
                classify_single_character_mention(context_text, start, end)
                == SINGLE_CHAR_NAME_MENTION
            ):
                entities.append(
                    ContextEntity(
                        start=start,
                        end=end,
                        source=source,
                        zh=official[0],
                        en=official[1],
                        category=category,
                    )
                )
            start = context_text.find(source, start + 1)
    return tuple(entities)


def _has_ambiguous_single_char_candidate(
    context_text: str,
    single_char_sources: Sequence[tuple[str, tuple[str, str]]],
    categories: Mapping[str, str],
) -> bool:
    for source, _official in single_char_sources:
        if categories.get(source, "") not in CONTEXTUAL_REFERENCE_CATEGORIES:
            continue
        start = context_text.find(source)
        while start != -1:
            if (
                classify_single_character_mention(context_text, start, start + 1)
                == SINGLE_CHAR_AMBIGUOUS_MENTION
            ):
                return True
            start = context_text.find(source, start + 1)
    return False


def _ambiguous_context_index(
    context_text: str,
    para_spans: Sequence[tuple[int, int]],
    *,
    lockable: Lockable,
    single_char_sources: Sequence[tuple[str, tuple[str, str]]] | None = None,
    categories: Mapping[str, str],
    reference_only: frozenset[str],
    allow_plural_inflection: bool,
    nfkc_spellings: frozenset[str],
    preselected: Sequence[TermSpan] | None = None,
    matcher: TermSpanMatcher | None = None,
) -> RequestContextIndex:
    return RequestContextIndex(
        context_text,
        paragraphs=para_spans,
        entities=_context_entities(
            context_text,
            lockable=lockable,
            single_char_sources=single_char_sources,
            categories=categories,
            reference_only=reference_only,
            allow_plural_inflection=allow_plural_inflection,
            nfkc_spellings=nfkc_spellings,
            preselected=preselected,
            matcher=matcher,
        ),
    )


def _span_decision(
    span: TermSpan,
    categories: Mapping[str, str],
    reference_only: frozenset[str],
    to_chinese: bool | None,
    *,
    choices: tuple[tuple[str, str, str], ...] = (),
    soft_sources: frozenset[str] = frozenset(),
) -> tuple[Literal["lock", "reference", "keep"], str, bool, bool]:
    zh, en = span.official
    # An inflected span is not a dictionary key; its official surface is.
    category = (
        categories.get(span.source)
        or categories.get(en)
        or categories.get(zh)
        or (choices[0][2] if choices else "")
        or ""
    )
    ambiguous = len({(pair_zh, pair_en) for pair_zh, pair_en, _c in choices}) > 1
    is_soft = span.source in soft_sources
    if span.source in reference_only or is_soft or ambiguous:
        return ("keep" if to_chinese is None else "reference"), category, ambiguous, is_soft
    if to_chinese is not None and category and is_contextual_reference(
        category, to_chinese=to_chinese
    ):
        return "reference", category, ambiguous, is_soft
    return "lock", category, ambiguous, is_soft


def _merge_occurrences(
    existing: tuple[TermOccurrence, ...],
    added: tuple[TermOccurrence, ...],
) -> tuple[TermOccurrence, ...]:
    merged: list[TermOccurrence] = list(existing)
    seen = set(existing)
    for occ in added:
        if occ not in seen:
            seen.add(occ)
            merged.append(occ)
    merged.sort(key=lambda item: (item.segment_index, item.start, item.end))
    return tuple(merged)


def _append_reference_occurrence(
    references: list[TermReference],
    index_by_key: dict[tuple[str, str, str, str], int],
    *,
    source: str,
    zh: str,
    en: str,
    category: str,
    occurrence: TermOccurrence,
    origin: str = "dictionary",
    reason: str = "",
) -> None:
    key = (source, zh, en, category)
    existing_index = index_by_key.get(key)
    if existing_index is None:
        index_by_key[key] = len(references)
        references.append(
            TermReference(
                source=source,
                zh=zh,
                en=en,
                category=category,
                occurrences=(occurrence,),
                origin=origin,
                reason=reason,
            )
        )
        return
    existing = references[existing_index]
    references[existing_index] = TermReference(
        source=existing.source,
        zh=existing.zh,
        en=existing.en,
        category=existing.category,
        occurrences=_merge_occurrences(existing.occurrences, (occurrence,)),
        origin=existing.origin,
        reason=existing.reason,
    )


def _collect_single_char_mentions(
    text: str,
    context_text: str,
    context_offset: int,
    single_char_sources: Sequence[tuple[str, tuple[str, str]]],
    categories: Mapping[str, str],
    selected: Sequence[TermSpan],
    occurrence_at: Callable[[int, int], TermOccurrence | None],
    references: list[TermReference],
    index_by_key: dict[tuple[str, str, str, str], int],
    context_index: Callable[[], RequestContextIndex],
    view: _MatchView,
) -> tuple[AmbiguousMention, ...]:
    """Reference admitted one-character names and record the ambiguous ones.

    One pass per candidate surface answers both questions the classifier can
    give. A ``name_mention`` too loosely situated to lock (椿 in 欢迎椿, unlike
    the 椿 of 香椿 or 红椿蕊) becomes guidance, never a forced substitution, and
    the selected spans keep their precedence. An ``ambiguous_mention`` (红椿蕊,
    椿姐, 心很重要) is only recorded with its request-local evaluation: it is
    never a lock, a reference, or evidence for another mention.
    """
    ambiguous: list[AmbiguousMention] = []
    for source, official in single_char_sources:
        category = categories.get(source, "")
        if category not in CONTEXTUAL_REFERENCE_CATEGORIES:
            continue
        start = text.find(source)
        while start != -1:
            end = start + 1
            context_start = context_offset + start
            occ = occurrence_at(start, end)
            if occ is not None and not any(span.start <= start < span.end for span in selected):
                kind = classify_single_character_mention(
                    context_text, context_start, context_start + 1
                )
                if kind == SINGLE_CHAR_NAME_MENTION:
                    _append_reference_occurrence(
                        references,
                        index_by_key,
                        source=source,
                        zh=official[0],
                        en=official[1],
                        category=category,
                        occurrence=occ,
                        origin="dictionary",
                        reason="single_char_name_mention",
                    )
                elif kind == SINGLE_CHAR_AMBIGUOUS_MENTION:
                    ambiguous.append(
                        AmbiguousMention(
                            source=source,
                            zh=official[0],
                            en=official[1],
                            category=category,
                            occurrence=occ,
                            evaluation=view.source_evaluation(
                                evaluate_ambiguous_mention(
                                    context_index(),
                                    context_start,
                                    context_start + 1,
                                    source=source,
                                    en=official[1],
                                )
                            ),
                        )
                    )
            start = text.find(source, start + 1)
    ambiguous.sort(key=lambda item: (item.occurrence.start, item.source))
    return tuple(ambiguous)


def _shift_ambiguous_after_locks(
    ambiguous: Sequence[AmbiguousMention], deltas: Sequence[tuple[int, int]]
) -> tuple[AmbiguousMention, ...]:
    """Move ambiguous model coordinates past placeholders added by selective locking."""
    if not deltas:
        return tuple(ambiguous)
    shifts = _ShiftMap(deltas)
    shifted: list[AmbiguousMention] = []
    for mention in ambiguous:
        model_start = mention.occurrence.model_start
        if type(model_start) is not int:
            shifted.append(mention)
            continue
        shifted.append(mention.shifted_model(shifts.at(model_start)))
    return tuple(shifted)


def format_ambiguous_mention_lines(
    locked_text: str,
    ambiguous: Sequence[AmbiguousMention],
    *,
    to_chinese: bool,
    radius: int = SCOPED_SNIPPET_RADIUS,
) -> tuple[str, ...]:
    """Render low-constraint lines for ambiguous mentions that met the threshold.

    Only ``evaluation.admitted_as_low_constraint`` entries are rendered. Every
    rendered coordinate is checked against ``locked_text`` (the exact model
    input) first and a mismatch raises ``ValueError`` before any request is
    sent. Nothing here adds a lock or a ``TermReference``.
    """
    grouped: dict[tuple[str, str, str], list[tuple[int, int]]] = {}
    for mention in ambiguous:
        if not mention.evaluation.admitted_as_low_constraint:
            continue
        start = mention.occurrence.model_start
        end = mention.occurrence.model_end
        if (
            type(start) is not int
            or type(end) is not int
            or start < 0
            or end <= start
            or end > len(locked_text)
            or locked_text[start:end] != mention.source
        ):
            raise ValueError("ambiguous mention range does not match the model input")
        target = mention.zh if to_chinese else mention.en
        grouped.setdefault((mention.source, target, mention.category), []).append(
            (start, end)
        )
    lines: list[str] = []
    for (source, target, category), spans in grouped.items():
        snippets = list(
            dict.fromkeys(
                _local_context_snippet(locked_text, start, end, radius=radius)
                for start, end in sorted(set(spans))
            )
        )
        lines.append(
            f"{source} = {target} ({category}) — POSSIBLY at: {'; '.join(snippets)}"
        )
    return tuple(lines)


def _collect_scoped_skill_references(
    text: str,
    context_text: str,
    context_offset: int,
    selected: list[TermSpan],
    categories: Mapping[str, str],
    occurrence_at: Callable[[int, int], TermOccurrence | None],
    skill_refs: tuple[SkillReference, ...],
    references: list[TermReference],
    index_by_key: dict[tuple[str, str, str, str], int],
) -> None:
    """Attach bounded closed-class 2-char skill-stem references on zh->en."""
    if not skill_refs:
        return
    game_actions = tuple(
        (context_offset + span.start - 1, context_offset + span.end)
        for span in selected
        if span.start > 0
        and text[span.start - 1] == "切"
        and categories.get(span.source) in CONTEXTUAL_REFERENCE_CATEGORIES
    )
    for occurrence in skill_occurrences(
        text, context_text, context_offset, skill_refs, game_actions
    ):
        if any(
            span.start < occurrence.end and occurrence.start < span.end
            for span in selected
        ):
            continue
        candidate = occurrence.reference
        occ = occurrence_at(occurrence.start, occurrence.end)
        if occ is None:
            continue
        _append_reference_occurrence(
            references,
            index_by_key,
            source=candidate.surface,
            zh=candidate.zh,
            en=candidate.en,
            category=candidate.category,
            occurrence=occ,
            origin="scoped_skill_stem",
            reason="local_skill_action",
        )


def _longer_reference_shares_official_target(
    ref: TermReference, global_refs: Sequence[TermReference]
) -> bool:
    """Return whether a longer global reference already names ``ref``'s target.

    ``心`` also opens ``心月狐 = Hsin the Moon Fox``, and ``Hsin`` is the
    official English of both. Hard-locking the one-character mention puts that
    official word in the prompt twice -- once as a locked placeholder's target
    and once as part of the longer term's own line -- and the model then writes
    the placeholder where the longer term's name belongs, which is exactly the
    ``duplicate_placeholder`` rejection this avoids. Leaving the mention as an
    occurrence-scoped reference keeps its official translation in the prompt
    without asking the model to hold the same word in two unrelated forms.
    """
    if not ref.en or not ref.source:
        return False
    pattern = re.compile(rf"\b{re.escape(ref.en)}\b", re.IGNORECASE)
    return any(
        len(other.source) > 1
        and ref.source in other.source
        and bool(other.en)
        and pattern.search(other.en) is not None
        for other in global_refs
    )


def _lock_mixed_single_char_names_with_deltas(
    locked_text: str,
    locks: Sequence[Lock],
    references: Sequence[TermReference],
    *,
    placeholder_prefix: str,
    placeholder_offset: int = 0,
) -> tuple[
    str, tuple[Lock, ...], tuple[TermReference, ...], tuple[tuple[int, int], ...]
]:
    """Selectively lock admitted single-char CJK names when mixed with unadmitted ones.

    On ``zh->en``, when an admitted single-character resonator/speaker name
    coexists in ``locked_text`` with at least one unadmitted raw occurrence of
    the same character that no longer *global* reference encloses
    (``raw_other_count > 0`` — ordinary prose such as ``心很重要``, a novel
    compound such as ``红椿蕊``, or a quoted ``「心」``), keeping ``心 = Hsin``
    in the system prompt triggers negative priming under
    ``thinking: disabled``. Replacing only the admitted spans with opaque
    placeholders (whose ``Locked terms:`` lines expose only the English
    target, never the Chinese source character) and removing the reference
    eliminates leakage while leaving unmixed names (``raw_other_count == 0``,
    which now includes characters that appear only inside longer global
    references such as ``心月狐`` and ``核心``) as contextual references.

    A mixed name is also left as a reference when a longer global reference
    already carries its official target beside the same source character
    (``心`` next to ``心月狐 = Hsin the Moon Fox``): locking it would show
    ``Hsin`` both as a placeholder target and inside the longer term, which is
    the shape that made the model reuse one placeholder across the longer
    term's mentions.
    """
    pairs_by_source: dict[str, set[tuple[str, str]]] = {}
    for ref in references:
        pairs_by_source.setdefault(ref.source, set()).add((ref.zh, ref.en))

    # A ``心`` inside ``心月狐`` / ``应世心`` / ``核心`` is already accounted for
    # by that longer term's own prompt line, so it is not evidence of the
    # negative priming this locking exists for. Counting it would hard-lock a
    # one-character name in a document that never uses the character on its
    # own. Only a raw occurrence that a longer term the model actually reads as
    # a reference encloses counts: a longer surface that
    # ``partition_references()`` routes into the scoped block (a
    # paragraph-gated derived name, a bounded skill stem) is shown as a local
    # snippet keyed to its own admitted occurrences, so it does not make the
    # character behind it unambiguous and must not suppress this lock.
    partition = partition_references(locked_text, references)
    global_refs = partition.global_refs
    longer_reference_spans: list[tuple[int, int]] = [
        (occ.model_start, occ.model_end)
        for other in global_refs
        if len(other.source) > 1
        for occ in other.occurrences
        if type(occ.model_start) is int and type(occ.model_end) is int
    ]

    spans_to_lock: list[tuple[int, int, str, str]] = []
    removed_indices: set[int] = set()
    for idx, ref in enumerate(references):
        if (
            ref.reason != "single_char_name_mention"
            or ref.category not in CONTEXTUAL_REFERENCE_CATEGORIES
            or len(ref.source) != 1
            or not is_cjk_character(ref.source)
            or len(pairs_by_source.get(ref.source, ())) != 1
            or not _has_valid_model_occurrences(ref)
            or _longer_reference_shares_official_target(ref, global_refs)
        ):
            continue
        admitted_spans = sorted(
            {
                (occ.model_start, occ.model_end)
                for occ in ref.occurrences
                if type(occ.model_start) is int and type(occ.model_end) is int
            }
        )
        admitted_set = set(admitted_spans)
        raw_other_count = sum(
            1
            for span in partition.raw_spans[ref.source]
            if span not in admitted_set
            and not _is_strictly_enclosed(span, longer_reference_spans)
        )
        if raw_other_count == 0:
            continue
        removed_indices.add(idx)
        for start, end in admitted_spans:
            spans_to_lock.append((start, end, ref.zh, ref.en))

    if not spans_to_lock:
        return locked_text, tuple(locks), tuple(references), ()

    spans_to_lock.sort(key=lambda item: (item[0], item[1]))
    new_parts: list[str] = []
    new_locks: list[Lock] = list(locks)
    deltas: list[tuple[int, int]] = []
    cursor = 0
    for start, end, zh, en in spans_to_lock:
        if start < cursor:
            continue
        new_parts.append(locked_text[cursor:start])
        placeholder = f"{placeholder_prefix}{placeholder_offset + len(new_locks):04d}__"
        new_parts.append(placeholder)
        new_locks.append((placeholder, zh, en))
        deltas.append((end, len(placeholder) - (end - start)))
        cursor = end
    new_parts.append(locked_text[cursor:])
    updated_text = "".join(new_parts)
    shifts = _ShiftMap(deltas)

    updated_refs: list[TermReference] = []
    for idx, ref in enumerate(references):
        if idx in removed_indices:
            continue
        shifted_occs: list[TermOccurrence] = []
        for occ in ref.occurrences:
            if type(occ.model_start) is int and type(occ.model_end) is int:
                shift = shifts.at(occ.model_start)
                shifted_occs.append(
                    TermOccurrence(
                        start=occ.start,
                        end=occ.end,
                        matched_text=occ.matched_text,
                        segment_index=occ.segment_index,
                        model_start=occ.model_start + shift,
                        model_end=occ.model_end + shift,
                        position=occ.position,
                    )
                )
            else:
                shifted_occs.append(occ)
        updated_refs.append(
            TermReference(
                source=ref.source,
                zh=ref.zh,
                en=ref.en,
                category=ref.category,
                occurrences=tuple(shifted_occs),
                origin=ref.origin,
                reason=ref.reason,
            )
        )
    return updated_text, tuple(new_locks), tuple(updated_refs), tuple(deltas)


def _resolve_extended_lockable(
    lockable: Lockable,
    candidates: ReferenceCandidates,
    soft_sources: frozenset[str],
    extended_lockable: Lockable | None,
) -> Lockable:
    if extended_lockable is not None:
        return extended_lockable
    return lockable + tuple(
        (source, (choices[0][0], choices[0][1]))
        for source, choices in candidates.items()
        if source in soft_sources and choices
    )


class _MatchView:
    """Case-sensitive retrieval text with boundaries in the visible source.

    A compatibility expansion may contain several apparent words. Only its
    outer boundaries can delimit a real source span. Never fold spaces or
    combine marks across a protected segment boundary.
    """

    def __init__(
        self, source: str, *, cuts: set[int] | None = None, normalize: bool = True,
        excluded: frozenset[str] = frozenset(),
    ) -> None:
        self.source = source
        self.excluded = excluded
        self.text, self.original, self.normalized = match_view(
            source, cuts=cuts, normalize=normalize
        )

    def surface_spans(self, surface: str) -> tuple[tuple[int, int], ...]:
        """Project every spelling back to the text used for local snippets."""
        found: set[tuple[int, int]] = set()
        spellings = (surface, *spelling_candidates(surface))
        for spelling in {_MatchView(item).text for item in spellings}:
            for start, end in _raw_surface_spans(self.text, spelling):
                if self.aligned(start, end):
                    found.add(self.source_span(start, end))
        return tuple(sorted(found))

    def segment(self, source: str, start: int) -> tuple[str, int]:
        if not self.normalized:
            return source, start
        offset = self.normalized[start]
        return self.text[offset:self.normalized[start + len(source)]], offset

    def aligned(self, start: int, end: int) -> bool:
        return not self.original or (start in self.original and end in self.original)

    def source_span(self, start: int, end: int) -> tuple[int, int]:
        if not self.original:
            return start, end
        return self.original[start], self.original[end]

    def allowed(self, start: int, end: int) -> bool:
        if not self.aligned(start, end):
            return False
        if not self.original or not self.excluded:
            return True
        lo, hi = self.source_span(start, end)
        return self.source[lo:hi] not in self.excluded

    def select(
        self,
        parts: list[tuple[str, int]],
        lockable: Lockable,
        matcher: TermSpanMatcher | None,
        *,
        allow_plural_inflection: bool,
        nfkc_spellings: frozenset[str],
    ) -> list[list[TermSpan]]:
        """Select all channels together, using the original fast path when unchanged."""
        if not lockable:
            return [[] for _ in parts]
        active = resolve_matcher(
            lockable,
            matcher=matcher,
            nfkc_spellings=nfkc_spellings,
            allow_plural_inflection=allow_plural_inflection,
        )
        if self.text == self.source:
            return active.select_spans_batch(
                self.text,
                parts,
                allow_plural_inflection=allow_plural_inflection,
                nfkc_spellings=nfkc_spellings,
            )
        return active.select_projected_spans_batch(
            self.text,
            self.source,
            self.original,
            [(self.normalized[start], self.normalized[start + len(part)]) for part, start in parts],
            self.excluded,
            allow_plural_inflection=allow_plural_inflection,
            nfkc_spellings=nfkc_spellings,
        )

    def source_evaluation(self, evaluation: ContextEvaluation) -> ContextEvaluation:
        if not self.original:
            return evaluation
        hits = []
        for hit in evaluation.hits:
            supports = tuple(
                self.source_span(a, b) for a, b in hit.supports if self.aligned(a, b)
            )
            if supports:
                hits.append(replace(hit, supports=supports))
        return ContextEvaluation(tuple(hits))


def prepare_term_segment(
    text: str,
    *,
    lockable: Lockable,
    context_text: str,
    context_offset: int,
    categories: Mapping[str, str],
    reference_only: frozenset[str],
    to_chinese: bool | None,
    allow_plural_inflection: bool,
    nfkc_spellings: frozenset[str],
    placeholder_prefix: str,
    en_zh_soft_categories: Sequence[str] = (),
    placeholder_offset: int = 0,
    segment_index: int = 0,
    reference_candidates: ReferenceCandidates | None = None,
    soft_sources: frozenset[str] | None = None,
    context_gated_reference_only: frozenset[str] = frozenset(),
    official_context_paragraphs: frozenset[int] | None = None,
    paragraph_spans: tuple[tuple[int, int], ...] | None = None,
    single_newline_paragraphs: bool = False,
    skill_refs: tuple[SkillReference, ...] = (),
    defer_mixed_single_char_locking: bool = False,
    ambiguous_context_index: RequestContextIndex | None = None,
    matcher: TermSpanMatcher | None = None,
    extended_lockable: Lockable | None = None,
    extended_matcher_factory: Callable[[], TermSpanMatcher] | None = None,
    soft_casing_index: SoftCasingReferenceIndex | None = None,
    match_view: _MatchView | None = None,
    preselected_spans: Sequence[TermSpan] | None = None,
    preselected_extended_spans: Sequence[TermSpan] | None = None,
    position_spans: Sequence[tuple[int, int]] | None = None,
) -> PreparedTerms:
    """Prepare one visible segment; offsets refer to its full visible context.

    ``ambiguous_context_index`` lets a multi-segment caller evaluate ambiguous
    one-character mentions against the whole request once; without it the
    index is built lazily from ``context_text`` the first time an ambiguous
    occurrence is found.
    """
    candidates = reference_candidates if (to_chinese is not None and reference_candidates) else {}
    if soft_sources is None:
        if to_chinese is not None and candidates:
            soft_sources = frozenset(
                candidates.keys() - {source for source, _official in lockable}
            )
        else:
            soft_sources = frozenset()

    # All admission, context windows and overlap decisions use retrieval
    # coordinates. Only materialization below reads the original segment.
    view = match_view or _MatchView(
        context_text, cuts={context_offset, context_offset + len(text)},
        normalize=to_chinese is not None,
        excluded=getattr(lockable, "excluded_sources", frozenset()),
    )
    source, source_offset = text, context_offset
    text, context_offset = view.segment(source, source_offset)
    context_text = view.text

    def local_span(left: int, right: int) -> tuple[int, int]:
        lo, hi = view.source_span(context_offset + left, context_offset + right)
        return lo - source_offset, hi - source_offset

    if preselected_spans is None:
        selected, = view.select(
            [(source, source_offset)], lockable, matcher,
            allow_plural_inflection=allow_plural_inflection,
            nfkc_spellings=nfkc_spellings,
        )
    else:
        selected = list(preselected_spans)
    if to_chinese is not None:
        selected = [
            span
            for span in selected
            if reference_span_admitted(span, context_text, context_offset)
        ]
    primary_selected = selected
    single_char_sources: Sequence[tuple[str, tuple[str, str]]] = (
        _single_char_sources(lockable) if to_chinese is not None else ()
    )

    # Case-relaxed spellings of official English surfaces (``echoes``,
    # ``waveplates``, a lowercase ``tacet field``) are located against this
    # segment's own words, and every one of them is a reference: none can
    # become a placeholder.
    soft_matches: Sequence[SoftCasingMatch] = ()
    if to_chinese is True and soft_casing_index:
        soft_matches = [
            match for match in soft_casing_index.matches(text, context_text, context_offset)
            if view.allowed(context_offset + match.start, context_offset + match.end)
        ]

    # Paragraph-level non-derived official term context gates both derived
    # common-noun references (context_gated_reference_only) and derived
    # soft-casing hints (soft_sources). Isolated ordinary paragraphs such as
    # "我们学校的教学楼很旧。" or "The energy core of a star." stay free of
    # game hints even inside a multi-paragraph request containing game terms
    # in other paragraphs. Case-relaxed spellings obey the same gate.
    needs_para_gate = to_chinese is not None and (
        (bool(soft_sources) and any(key in text for key in soft_sources))
        or (
            bool(context_gated_reference_only)
            and any(span.source in context_gated_reference_only for span in selected)
        )
        or bool(soft_matches)
    )
    para_spans: tuple[tuple[int, int], ...] = ()
    official_paragraphs: frozenset[int] = frozenset()
    if needs_para_gate:
        para_spans = (
            paragraph_spans
            if paragraph_spans is not None
            else _paragraph_spans(
                context_text,
                single_newline_paragraphs=single_newline_paragraphs,
            )
        )
        if official_context_paragraphs is not None:
            official_paragraphs = official_context_paragraphs
        else:
            official_paragraphs = _paragraphs_with_official_terms(
                context_text,
                para_spans,
                lockable=lockable,
                single_char_sources=single_char_sources,
                categories=categories,
                reference_only=reference_only,
                allow_plural_inflection=allow_plural_inflection,
                nfkc_spellings=(
                    nfkc_spellings if context_text == text else frozenset()
                ),
                preselected=selected if context_text == text else None,
                preselected_offset=context_offset,
                matcher=matcher,
            )

    if (
        to_chinese is not None
        and soft_sources
        and official_paragraphs
        and any(key in text for key in soft_sources)
    ):
        if preselected_extended_spans is not None:
            raw_extended: Sequence[TermSpan] = preselected_extended_spans
        else:
            active_extended_lockable = _resolve_extended_lockable(
                lockable, candidates, soft_sources, extended_lockable
            )
            active_extended_matcher = (
                extended_matcher_factory()
                if extended_matcher_factory is not None
                else None
            )
            raw_extended, = view.select(
                [(source, source_offset)], active_extended_lockable, active_extended_matcher,
                allow_plural_inflection=allow_plural_inflection,
                nfkc_spellings=nfkc_spellings,
            )
        selected = [
            span
            for span in raw_extended
            if reference_span_admitted(span, context_text, context_offset)
            and (
                span.source not in soft_sources
                or _paragraph_index(para_spans, context_offset + span.start)
                in official_paragraphs
            )
        ]

    mapped_selected = tuple(
        replace(
            span,
            start=span.start + context_offset,
            end=span.end + context_offset,
        )
        for span in selected
    )
    uncertain_name_spans = (
        _uncertain_latin_name_spans(
            view.text,
            mapped_selected,
            categories,
            known_spans=(
                position_spans
                if position_spans is not None
                else tuple((span.start, span.end) for span in mapped_selected)
            ),
        )
        if to_chinese is True
        else frozenset()
    )
    parts: list[str] = []
    locks: list[Lock] = []
    references: list[TermReference] = []
    index_by_key: dict[tuple[str, str, str, str], int] = {}
    # Source end offsets and length deltas of spans turned into placeholders so
    # occurrences added later carry exact model-text coordinates.
    replacements: list[tuple[int, int]] = []
    output_length = 0
    index = 0
    for span in selected:
        start, end = local_span(span.start, span.end)
        parts.append(source[index:start])
        output_length += start - index
        zh, en = span.official
        choices = candidates.get(span.source) or candidates.get(en) or ()
        decision, category, ambiguous, is_soft = _span_decision(
            span,
            categories,
            reference_only,
            to_chinese,
            choices=choices,
            soft_sources=soft_sources,
        )
        # Choose guidance before emitting any placeholder. The dictionary
        # spelling names the pair, while each occurrence keeps its inflection.
        soft_reference = (
            decision == "lock"
            and to_chinese is True
            and bool(en)
            and (not en_zh_soft_categories or category in en_zh_soft_categories)
        )
        if soft_reference:
            decision = "reference"
            # A single pair may occur in multiple tables. Preserve the exact
            # dictionary owner's category, not the candidate table's rank.
            owner = categories.get(en) or categories.get(zh) or category or "core_term"
            choices = ((zh, en, owner),)
        if decision == "lock":
            placeholder = f"{placeholder_prefix}{placeholder_offset + len(locks):04d}__"
            parts.append(placeholder)
            locks.append((placeholder, zh, en))
            replacements.append((end, len(placeholder) - (end - start)))
            output_length += len(placeholder)
        else:
            parts.append(source[start:end])
            suppressed_derived = (
                decision == "reference"
                and span.source in context_gated_reference_only
                and _paragraph_index(para_spans, context_offset + span.start)
                not in official_paragraphs
            )
            if decision == "reference" and not suppressed_derived:
                is_single_char_name = len(span.source) == 1 and is_cjk_character(
                    span.source
                )
                origin = "derived_soft_casing" if is_soft else "dictionary"
                if is_single_char_name:
                    reason = "single_char_name_mention"
                elif is_soft:
                    reason = "soft_casing"
                elif ambiguous:
                    reason = "ambiguous_alternative"
                elif span.source in reference_only:
                    reason = "reference_only"
                else:
                    reason = "contextual"
                occ = TermOccurrence(
                    start=start,
                    end=end,
                    matched_text=source[start:end],
                    segment_index=segment_index,
                    model_start=output_length,
                    model_end=output_length + (end - start),
                    position=(
                        "uncertain"
                        if (
                            span.start + context_offset,
                            span.end + context_offset,
                        )
                        in uncertain_name_spans
                        else "admitted"
                    ),
                )
                for choice_zh, choice_en, choice_category in choices or (
                    (zh, en, category),
                ):
                    _append_reference_occurrence(
                        references,
                        index_by_key,
                        source=en if soft_reference else span.source,
                        zh=choice_zh,
                        en=choice_en,
                        category=choice_category,
                        occurrence=occ,
                        origin=origin,
                        reason="soft_reference" if soft_reference else reason,
                    )
            output_length += end - start
        index = end

    shifts = _ShiftMap(replacements)

    def occurrence_at(left: int, right: int) -> TermOccurrence | None:
        if not view.aligned(context_offset + left, context_offset + right):
            return None
        lo, hi = local_span(left, right)
        model_start = shifts.shifted(lo)
        return TermOccurrence(
            lo, hi, source[lo:hi], segment_index, model_start, model_start + hi - lo
        )

    ambiguous_mentions: tuple[AmbiguousMention, ...] = ()
    if to_chinese is not None:
        index_cache: list[RequestContextIndex] = (
            [ambiguous_context_index] if ambiguous_context_index is not None else []
        )

        def context_index() -> RequestContextIndex:
            if not index_cache:
                if para_spans:
                    paragraphs = para_spans
                elif paragraph_spans is not None:
                    paragraphs = paragraph_spans
                else:
                    paragraphs = _paragraph_spans(
                        context_text,
                        single_newline_paragraphs=single_newline_paragraphs,
                    )
                index_cache.append(
                    _ambiguous_context_index(
                        context_text,
                        paragraphs,
                        lockable=lockable,
                        single_char_sources=single_char_sources,
                        categories=categories,
                        reference_only=reference_only,
                        allow_plural_inflection=allow_plural_inflection,
                        nfkc_spellings=(
                            nfkc_spellings if context_text == text else frozenset()
                        ),
                        preselected=(
                            primary_selected
                            if context_text == text and context_offset == 0
                            else None
                        ),
                        matcher=matcher,
                    )
                )
            return index_cache[0]

        ambiguous_mentions = _collect_single_char_mentions(
            text,
            context_text,
            context_offset,
            single_char_sources,
            categories,
            selected,
            occurrence_at,
            references,
            index_by_key,
            context_index,
            view,
        )
    if soft_matches and para_spans:
        _collect_soft_casing_references(
            context_text,
            soft_matches,
            evidence=_soft_casing_evidence_paragraphs(
                context_text,
                para_spans,
                official_paragraphs,
                soft_matches,
                context_offset,
            ),
            para_spans=para_spans,
            context_offset=context_offset,
            selected=selected,
            occurrence_at=occurrence_at,
            references=references,
            index_by_key=index_by_key,
            categories=categories,
        )
    if to_chinese is False and skill_refs:
        _collect_scoped_skill_references(
            text,
            context_text,
            context_offset,
            selected,
            categories,
            occurrence_at,
            skill_refs,
            references,
            index_by_key,
        )
    parts.append(source[index:])
    assembled_text = "".join(parts)
    if to_chinese is False and not defer_mixed_single_char_locking:
        final_text, final_locks, final_refs, deltas = (
            _lock_mixed_single_char_names_with_deltas(
                assembled_text,
                locks,
                references,
                placeholder_prefix=placeholder_prefix,
                placeholder_offset=placeholder_offset,
            )
        )
        return PreparedTerms(
            final_text,
            final_locks,
            final_refs,
            _shift_ambiguous_after_locks(ambiguous_mentions, deltas),
        )
    return PreparedTerms(
        assembled_text, tuple(locks), tuple(references), ambiguous_mentions
    )


def prepare_protected_terms(
    protected: ProtectedText,
    *,
    lockable: Lockable,
    categories: Mapping[str, str],
    reference_only: frozenset[str],
    to_chinese: bool | None,
    allow_plural_inflection: bool,
    placeholder_prefix: str,
    en_zh_soft_categories: Sequence[str] = (),
    reference_candidates: ReferenceCandidates | None = None,
    soft_sources: frozenset[str] | None = None,
    context_gated_reference_only: frozenset[str] = frozenset(),
    skill_refs: tuple[SkillReference, ...] = (),
    matcher: TermSpanMatcher | None = None,
    nfkc_spellings: frozenset[str] = frozenset(),
    extended_lockable: Lockable | None = None,
    extended_matcher_factory: Callable[[], TermSpanMatcher] | None = None,
    soft_casing_index: SoftCasingReferenceIndex | None = None,
) -> PreparedTerms:
    """Merge segment results in source order with one placeholder namespace."""
    segments = protected.visible_segments
    context_parts: list[str] = []
    offsets: list[int] = []
    offset = 0
    for index, segment in enumerate(segments):
        offsets.append(offset)
        context_parts.append(segment)
        offset += len(segment)
        if index < len(protected.structures):
            context = protected.structures[index].visible_context
            context_parts.append(context)
            offset += len(context)
    context_text = "".join(context_parts)

    segment_pairs = list(zip(segments, offsets, strict=True))
    view = _MatchView(
        context_text,
        cuts={pos for part, start in segment_pairs for pos in (start, start + len(part))},
        normalize=to_chinese is not None,
        excluded=getattr(lockable, "excluded_sources", frozenset()),
    )
    query_context = view.text
    segment_match_offsets = tuple(
        view.segment(segment, start)[1] for segment, start in segment_pairs
    )

    candidates = reference_candidates if (to_chinese is not None and reference_candidates) else {}
    single_char_sources: Sequence[tuple[str, tuple[str, str]]] = (
        _single_char_sources(lockable) if to_chinese is not None else ()
    )
    resolved_soft_sources: frozenset[str] = frozenset()
    para_spans: tuple[tuple[int, int], ...] | None = None
    official_paragraphs: frozenset[int] | None = None
    # The case-relaxed channel needs the same one-per-request precomputation:
    # without it every visible segment re-derives the paragraph spans and the
    # official paragraphs for the whole context on its own.
    soft_casing_matches = (
        soft_casing_index.matches(query_context)
        if to_chinese is True and soft_casing_index
        else ()
    )
    soft_casing_hits = bool(soft_casing_matches)
    need_official_paragraphs = False
    if (
        to_chinese is not None and (candidates or context_gated_reference_only)
    ) or soft_casing_hits:
        if soft_sources is not None:
            resolved_soft_sources = soft_sources
        elif candidates:
            primary_sources = {source for source, _official in lockable}
            resolved_soft_sources = frozenset(candidates.keys() - primary_sources)
        if (
            (resolved_soft_sources and any(source in query_context for source in resolved_soft_sources))
            or (
                context_gated_reference_only
                and any(source in query_context for source in context_gated_reference_only)
            )
            or soft_casing_hits
        ):
            need_official_paragraphs = True

    need_ambiguous_index = (
        to_chinese is not None
        and _has_ambiguous_single_char_candidate(
            query_context, single_char_sources, categories
        )
    )

    need_context_spans = need_official_paragraphs or need_ambiguous_index
    batch_results = view.select(
        [(context_text, 0), *segment_pairs] if need_context_spans else segment_pairs,
        lockable,
        matcher,
        allow_plural_inflection=allow_plural_inflection,
        nfkc_spellings=nfkc_spellings,
    )
    context_primary: list[TermSpan] | None = None
    if need_context_spans:
        context_primary = [
            span
            for span in batch_results[0]
            if reference_span_admitted(span, query_context, 0)
        ]
        segment_primary_spans = batch_results[1:]
    else:
        segment_primary_spans = batch_results

    if need_official_paragraphs:
        para_spans = _paragraph_spans(query_context)
        official_paragraphs = _paragraphs_with_official_terms(
            query_context,
            para_spans,
            lockable=lockable,
            single_char_sources=single_char_sources,
            categories=categories,
            reference_only=reference_only,
            allow_plural_inflection=allow_plural_inflection,
            nfkc_spellings=nfkc_spellings,
            preselected=context_primary,
            preselected_offset=0,
            matcher=matcher,
        )

    ambiguous_index: RequestContextIndex | None = None
    if need_ambiguous_index:
        ambiguous_index = _ambiguous_context_index(
            query_context,
            para_spans if para_spans is not None else _paragraph_spans(query_context),
            lockable=lockable,
            single_char_sources=single_char_sources,
            categories=categories,
            reference_only=reference_only,
            allow_plural_inflection=allow_plural_inflection,
            nfkc_spellings=nfkc_spellings,
            preselected=context_primary,
            matcher=matcher,
        )

    segment_extended_spans: list[list[TermSpan] | None] = [None] * len(segments)
    if (
        to_chinese is not None
        and resolved_soft_sources
        and official_paragraphs
    ):
        soft_indices = []
        for idx, (segment, start) in enumerate(segment_pairs):
            query = view.segment(segment, start)[0]
            if any(source in query for source in resolved_soft_sources):
                soft_indices.append(idx)
        if soft_indices:
            active_extended_lockable = _resolve_extended_lockable(
                lockable, candidates, resolved_soft_sources, extended_lockable
            )
            active_extended_matcher = (
                extended_matcher_factory()
                if extended_matcher_factory is not None
                else None
            )
            extended_batch = view.select(
                [segment_pairs[idx] for idx in soft_indices],
                active_extended_lockable,
                active_extended_matcher,
                allow_plural_inflection=allow_plural_inflection,
                nfkc_spellings=nfkc_spellings,
            )
            for idx, spans in zip(soft_indices, extended_batch, strict=True):
                segment_extended_spans[idx] = spans

    # The position check reads the whole visible context, while selection runs
    # per segment. Carry every segment's selected spans in context coordinates
    # so a term in a following segment (or behind the next inline tag) is still
    # recognized as a selected official word.
    position_spans: tuple[tuple[int, int], ...] = tuple(
        (
            span.start + segment_match_offsets[index],
            span.end + segment_match_offsets[index],
        )
        for index in range(len(segments))
        for spans in (
            segment_primary_spans[index],
            segment_extended_spans[index] or (),
        )
        for span in spans
    )
    if context_primary:
        position_spans += tuple((span.start, span.end) for span in context_primary)
    position_spans += tuple(
        (match.start, match.end) for match in soft_casing_matches
    )

    locked_segments: list[str] = []
    locks: list[Lock] = []
    references: list[TermReference] = []
    ambiguous: list[AmbiguousMention] = []
    index_by_key: dict[tuple[str, str, str, str], int] = {}
    model_offset = 0
    placeholder_lengths = protected.placeholder_lengths
    for segment_index, (segment, offset) in enumerate(segment_pairs):
        prepared = prepare_term_segment(
            segment,
            lockable=lockable,
            context_text=context_text,
            context_offset=offset,
            categories=categories,
            reference_only=reference_only,
            to_chinese=to_chinese,
            allow_plural_inflection=allow_plural_inflection,
            nfkc_spellings=nfkc_spellings,
            placeholder_prefix=placeholder_prefix,
            en_zh_soft_categories=en_zh_soft_categories,
            placeholder_offset=len(locks),
            segment_index=segment_index,
            reference_candidates=candidates,
            soft_sources=resolved_soft_sources,
            context_gated_reference_only=context_gated_reference_only,
            official_context_paragraphs=official_paragraphs,
            paragraph_spans=para_spans,
            skill_refs=skill_refs,
            defer_mixed_single_char_locking=True,
            ambiguous_context_index=ambiguous_index,
            matcher=matcher,
            extended_lockable=extended_lockable,
            extended_matcher_factory=extended_matcher_factory,
            soft_casing_index=soft_casing_index,
            match_view=view,
            preselected_spans=segment_primary_spans[segment_index],
            preselected_extended_spans=segment_extended_spans[segment_index],
            position_spans=position_spans,
        )
        locked_segments.append(prepared.locked_text)
        locks.extend(prepared.locks)
        ambiguous.extend(
            mention.shifted_model(model_offset) for mention in prepared.ambiguous
        )
        for reference in prepared.references:
            shifted = tuple(occ.shifted_model(model_offset) for occ in reference.occurrences)
            key = reference.dedupe_key()
            existing_index = index_by_key.get(key)
            if existing_index is None:
                index_by_key[key] = len(references)
                references.append(
                    TermReference(
                        source=reference.source,
                        zh=reference.zh,
                        en=reference.en,
                        category=reference.category,
                        occurrences=shifted,
                        origin=reference.origin,
                        reason=reference.reason,
                    )
                )
            else:
                existing = references[existing_index]
                references[existing_index] = TermReference(
                    source=existing.source,
                    zh=existing.zh,
                    en=existing.en,
                    category=existing.category,
                    occurrences=_merge_occurrences(existing.occurrences, shifted),
                    origin=existing.origin,
                    reason=existing.reason,
                )
        model_offset += len(prepared.locked_text)
        if segment_index < len(protected.structures):
            model_offset += placeholder_lengths[segment_index]

    assembled = protected.for_model(tuple(locked_segments))
    if to_chinese is False:
        final_text, final_locks, final_refs, deltas = (
            _lock_mixed_single_char_names_with_deltas(
                assembled,
                locks,
                references,
                placeholder_prefix=placeholder_prefix,
                placeholder_offset=0,
            )
        )
        return PreparedTerms(
            final_text,
            final_locks,
            final_refs,
            _shift_ambiguous_after_locks(ambiguous, deltas),
        )
    return PreparedTerms(assembled, tuple(locks), tuple(references), tuple(ambiguous))
