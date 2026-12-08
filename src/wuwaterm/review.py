"""Dictionary-backed pair review on submitted Unicode scalar coordinates.

This module is domain core. It reads the terminology database through
``TermService`` and must not import ``sentence`` or construct a translator.
Offsets are counted on the submitted source/target strings (Unicode scalars,
half-open), never on ``prepare_text`` output.
"""

from __future__ import annotations

import bisect
from collections import deque
import hashlib
import json
import logging
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass

from .cjk_span import (
    MATCHER_REVISION,
    SINGLE_CHAR_AMBIGUOUS_MENTION,
    SINGLE_CHAR_NAME_MENTION,
    classify_single_character_mention,
    crosses_cjk_word_boundary,
    single_character_compound_at,
)
from .constants import (
    CATEGORY_ORDER,
    FREE_TEXT_LOCK_EXCLUSIONS_KEY,
    FREE_TEXT_LOCK_ZH_EXCLUSIONS_KEY,
)
from .english_plural import number_variants, plural_forms
from .exclusion_metadata import (
    parse_free_text_lock_exclusions,
    parse_free_text_zh_lock_exclusions,
)
from .lookup import (
    ReviewSnapshot,
    TermService,
    derived_reference_only_sources,
    dictionary_revision,
)
from .models import TermEntry
from .single_char_context import (
    ContextEntity,
    RequestContextIndex,
    evaluate_ambiguous_mention,
)
from .text_spans import (
    WHITESPACE as WHITESPACE,
    paragraph_ranges as paragraph_ranges,
    review_sentence_ranges_v2 as _review_sentence_ranges_v2,
    segment_core as segment_core,
    sentence_ranges as _sentence_ranges,
    sentence_ranges_v2 as sentence_ranges_v2,
)

LOGGER = logging.getLogger(__name__)

RULE_VERSION = "review-v1"
RULE_VERSION_V2 = "review-v2"
RULE_TERM_PAIR = "review.term_pair"
RULE_SENTENCE_MEANING = "review.sentence_meaning"
MAX_SIDE_SCALARS = 2000
MAX_ALIGNMENTS = 64
CHOICE_OFFICIAL_PAIR = "official_pair"
CHOICE_NOT_A_TERM = "not_a_term"
VERDICT_VERIFIED = "verified_constraint"
VERDICT_CONFLICT = "confirmed_conflict"
VERDICT_NEEDS_REVIEW = "needs_review"
VERDICT_NOT_EVALUATED = "not_evaluated"
# Why review-v2 left a mention unassessed. The default HTTP projection does
# not carry it, because both clients reject unknown finding keys; it appears on
# the wire only when the request enables the ``reason-v1``
# ``X-WuwaTerm-Review-Features`` capability, and is omitted otherwise.
REASON_NOT_A_TERM = "not_a_term"
REASON_ORDINARY_WORD = "ordinary_word"
REASON_NO_TARGET_REGION = "no_target_region"
REASON_FOUND_OUTSIDE_REGION = "found_outside_region"
REASON_AMBIGUOUS_REPEAT = "ambiguous_repeat"
# A one-character resonator name the classifier could not settle
# (``ambiguous_mention``) whose request-local evidence met the
# ``single_char_context`` threshold. review-v2 reports it only when the caller
# asks for ``ambiguous-mention-v1``; it is never judged unless the caller
# resolves it, so it can never become a verified constraint or a conflict on
# its own.
REASON_AMBIGUOUS_MENTION = "ambiguous_mention"
_SURROGATE_MIN = "\ud800"
_SURROGATE_MAX = "\udfff"

# Categories whose English form is a proper name. A translation spells such a
# name in its plural or not at all; accepting a reversed singular would make the
# name answer to an unrelated word (Mars / Mar, Wishes / Wish).
_PLURAL_ONLY_CATEGORIES = frozenset({"resonator", "speaker"})


class ReviewRequestError(ValueError):
    """Input the review engine refuses. ``code`` is an application error code."""

    def __init__(self, code: str, message: str = "") -> None:
        self.code = code
        self.message = message or code
        super().__init__(self.message)


@dataclass(frozen=True)
class ReviewResolution:
    mention_id: str
    choice: str
    zh: str | None = None
    en: str | None = None
    candidate_id: str | None = None


@dataclass(frozen=True)
class ReviewSpan:
    start: int
    end: int
    text: str


@dataclass(frozen=True)
class ReviewSource:
    source_file: str
    source_id: str


@dataclass(frozen=True)
class ReviewCandidate:
    zh: str
    en: str
    category: str
    sources: tuple[ReviewSource, ...]
    candidate_id: str | None = None


@dataclass(frozen=True)
class ReviewFinding:
    id: str
    verdict: str
    rule_id: str
    source_span: ReviewSpan
    target_span: ReviewSpan | None
    candidates: tuple[ReviewCandidate, ...]
    candidates_truncated: bool = False
    reason: str | None = None


@dataclass(frozen=True)
class ReviewDictionary:
    schema_version: str | None
    source_commit: str | None
    term_count: int
    revision: str | None = None


@dataclass(frozen=True)
class ReviewCoverage:
    evaluated: int
    not_evaluated: int
    rules: tuple[str, ...]


@dataclass(frozen=True)
class ReviewReport:
    source_revision: str
    target_revision: str
    rule_version: str
    dictionary: ReviewDictionary
    coverage: ReviewCoverage
    findings: tuple[ReviewFinding, ...]
    truncated: bool = False
    matcher_revision: str | None = None


@dataclass(frozen=True)
class _TermSpan:
    start: int
    end: int
    source: str
    order: int


@dataclass(frozen=True)
class ReviewAlignment:
    source: ReviewSpan
    target: ReviewSpan | None


@dataclass(frozen=True)
class ReviewResolutionContext:
    source_revision: str
    rule_version: str
    dictionary_revision: str
    matcher_revision: str | None = None


def mention_id(start: int, end: int, text: str) -> str:
    return f"{start}:{end}:{text}"


def _span_mention_id(source: str, start: int, end: int) -> str:
    """review-v2 mention id of the source span the report shows.

    A plural mention keeps its dictionary surface for candidates, but the
    span it was read from is the inflected word. Clients rebuild a mention id
    from ``source_span`` before submitting a resolution, so the id must be
    that span, never the surface: an exact span is unchanged, a plural span
    carries the inflected word the client sees.
    """
    return mention_id(start, end, source[start:end])


def text_revision(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _has_isolated_surrogate(text: str) -> bool:
    return any(_SURROGATE_MIN <= char <= _SURROGATE_MAX for char in text)


def _is_ascii_word_char(char: str) -> bool:
    return char.isascii() and char.isalnum()


def _ascii_word_boundaries_ok(text: str, start: int, end: int, source: str) -> bool:
    if not source:
        return False
    if (
        _is_ascii_word_char(source[0])
        and start > 0
        and _is_ascii_word_char(text[start - 1])
    ):
        return False
    if (
        _is_ascii_word_char(source[-1])
        and end < len(text)
        and _is_ascii_word_char(text[end])
    ):
        return False
    return True


def _source_priority(entry: TermEntry) -> int:
    if entry.source_id.startswith("OccupationConfig_") and entry.source_id.endswith(
        "_Name"
    ):
        return 0
    if "RoleInfo" in entry.source_file:
        return 1
    if entry.category == "speaker":
        return 8
    return 5


def _validate_side(name: str, text: object) -> str:
    if not isinstance(text, str) or text == "":
        raise ReviewRequestError(
            "invalid_request", f"{name} must be a non-empty string"
        )
    if _has_isolated_surrogate(text):
        raise ReviewRequestError(
            "invalid_request", f"{name} contains an isolated surrogate"
        )
    if len(text) > MAX_SIDE_SCALARS:
        raise ReviewRequestError(
            "input_too_long", f"{name} exceeds {MAX_SIDE_SCALARS} Unicode scalars"
        )
    return text


def _validate_direction(direction: object) -> str:
    if direction not in {"en", "zh"}:
        raise ReviewRequestError("invalid_request", "direction must be en or zh")
    return direction


def _coerce_resolution(item: object) -> ReviewResolution:
    if isinstance(item, ReviewResolution):
        resolution = item
    elif isinstance(item, dict):
        mention_id_value = item.get("mention_id")
        choice = item.get("choice")
        if not isinstance(mention_id_value, str) or not mention_id_value:
            raise ReviewRequestError(
                "invalid_request", "resolution mention_id is required"
            )
        if choice not in {CHOICE_OFFICIAL_PAIR, CHOICE_NOT_A_TERM}:
            raise ReviewRequestError(
                "invalid_request", "resolution choice is not valid"
            )
        allowed = (
            {"mention_id", "choice", "zh", "en"}
            if choice == CHOICE_OFFICIAL_PAIR
            else {"mention_id", "choice"}
        )
        if set(item) != allowed:
            raise ReviewRequestError("invalid_request", "resolution keys are not valid")
        zh = item.get("zh") if choice == CHOICE_OFFICIAL_PAIR else None
        en = item.get("en") if choice == CHOICE_OFFICIAL_PAIR else None
        if choice == CHOICE_OFFICIAL_PAIR and (
            not isinstance(zh, str) or not zh or not isinstance(en, str) or not en
        ):
            raise ReviewRequestError(
                "invalid_request", "official_pair requires zh and en"
            )
        resolution = ReviewResolution(
            mention_id=mention_id_value, choice=choice, zh=zh, en=en
        )
    else:
        raise ReviewRequestError("invalid_request", "resolution is not valid")
    if resolution.choice == CHOICE_OFFICIAL_PAIR and (
        not resolution.zh or not resolution.en
    ):
        raise ReviewRequestError("invalid_request", "official_pair requires zh and en")
    if resolution.choice not in {CHOICE_OFFICIAL_PAIR, CHOICE_NOT_A_TERM}:
        raise ReviewRequestError("invalid_request", "resolution choice is not valid")
    if not resolution.mention_id:
        raise ReviewRequestError("invalid_request", "resolution mention_id is required")
    return resolution


def _coerce_resolution_v2(item: object) -> ReviewResolution:
    if not isinstance(item, dict):
        raise ReviewRequestError("invalid_request", "resolution is not valid")
    mention_id_value = item.get("mention_id")
    choice = item.get("choice")
    if not isinstance(mention_id_value, str) or not mention_id_value:
        raise ReviewRequestError("invalid_request", "resolution mention_id is required")
    if choice not in {CHOICE_OFFICIAL_PAIR, CHOICE_NOT_A_TERM}:
        raise ReviewRequestError("invalid_request", "resolution choice is not valid")
    allowed = (
        {"mention_id", "choice", "candidate_id"}
        if choice == CHOICE_OFFICIAL_PAIR
        else {"mention_id", "choice"}
    )
    if set(item) != allowed:
        raise ReviewRequestError("invalid_request", "resolution keys are not valid")
    candidate_id = item.get("candidate_id")
    if choice == CHOICE_OFFICIAL_PAIR and (
        not isinstance(candidate_id, str) or not candidate_id
    ):
        raise ReviewRequestError(
            "invalid_request", "official_pair requires candidate_id"
        )
    return ReviewResolution(
        mention_id=mention_id_value,
        choice=choice,
        candidate_id=candidate_id if choice == CHOICE_OFFICIAL_PAIR else None,
    )


def _coerce_resolution_context(item: object) -> ReviewResolutionContext:
    base = {"source_revision", "rule_version", "dictionary_revision"}
    allowed = (base, base | {"matcher_revision"})
    if not isinstance(item, dict) or set(item) not in allowed:
        raise ReviewRequestError("invalid_request", "resolution_context is not valid")
    source_revision = item["source_revision"]
    rule_version = item["rule_version"]
    dictionary_revision = item["dictionary_revision"]
    matcher = item.get("matcher_revision")
    if "matcher_revision" in item and (not isinstance(matcher, str) or not matcher):
        raise ReviewRequestError("invalid_request", "resolution_context is not valid")
    if (
        not isinstance(source_revision, str)
        or not source_revision
        or not isinstance(rule_version, str)
        or not rule_version
        or not isinstance(dictionary_revision, str)
        or not dictionary_revision
    ):
        raise ReviewRequestError("invalid_request", "resolution_context is not valid")
    return ReviewResolutionContext(
        source_revision=source_revision,
        rule_version=rule_version,
        dictionary_revision=dictionary_revision,
        matcher_revision=matcher if isinstance(matcher, str) else None,
    )


def _dictionary_snapshot(service: TermService) -> ReviewDictionary:
    metadata = service.metadata()
    return ReviewDictionary(
        schema_version=metadata.get("schema_version"),
        source_commit=metadata.get("source_commit"),
        term_count=service.term_count(),
    )


def _canonical_json(value: object) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
    ).encode("utf-8")


_dictionary_revision = dictionary_revision


def _candidate_id(
    zh: str,
    en: str,
    category: str,
    sources: Sequence[ReviewSource],
) -> str:
    provenance = sorted((source.source_file, source.source_id) for source in sources)
    return hashlib.sha256(
        _canonical_json(("wuwaterm-review-candidate-v1", zh, en, category, provenance))
    ).hexdigest()


_REVIEW_AC_EXACT = 0
_REVIEW_AC_PLURAL = 1
# (kind, order, pattern_len, dictionary_surface, matched_text)
_ReviewACPattern = tuple[int, int, int, str, str]


class _TargetSurfaceLookup:
    """Precomputed first-char/length tables for O(|target|) dictionary span lookup."""

    __slots__ = ("surfaces", "exact_lengths", "compounds", "folded_lengths")

    def __init__(
        self,
        surfaces: frozenset[str],
        exact_lengths: dict[str, tuple[int, ...]],
        compounds: dict[str, tuple[str, ...]],
        folded_lengths: dict[str, tuple[int, ...]],
    ) -> None:
        self.surfaces = surfaces
        self.exact_lengths = exact_lengths
        self.compounds = compounds
        self.folded_lengths = folded_lengths

    @classmethod
    def build(cls, raw_surfaces: Iterable[str]) -> _TargetSurfaceLookup:
        surfaces = frozenset(
            surface
            for surface in raw_surfaces
            if len(surface) >= 2 and "\n" not in surface
        )
        exact_sets: dict[str, set[int]] = {}
        compound_lists: dict[str, list[str]] = {}
        folded_sets: dict[str, set[int]] = {}
        for surface in surfaces:
            exact_sets.setdefault(surface[0], set()).add(len(surface))
            if " " in surface:
                folded = surface.lower()
                compound_lists.setdefault(folded, []).append(surface)
                folded_sets.setdefault(folded[0], set()).add(len(folded))
        return cls(
            surfaces=surfaces,
            exact_lengths={ch: tuple(lens) for ch, lens in exact_sets.items()},
            compounds={k: tuple(v) for k, v in compound_lists.items()},
            folded_lengths={ch: tuple(lens) for ch, lens in folded_sets.items()},
        )

    def find_spans(
        self,
        target: str,
        excluded: frozenset[str] | set[str],
    ) -> frozenset[tuple[int, int]]:
        if not self.surfaces or not target:
            return frozenset()
        surfaces = self.surfaces
        exact_lengths = self.exact_lengths
        compounds = self.compounds
        folded_lengths = self.folded_lengths
        limit = len(target)
        found: set[tuple[int, int]] = set()
        for start in range(limit):
            char = target[start]
            lens = exact_lengths.get(char)
            if lens is not None:
                for size in lens:
                    end = start + size
                    if end > limit:
                        continue
                    candidate = target[start:end]
                    if (
                        candidate in surfaces
                        and candidate not in excluded
                        and _ascii_word_boundaries_ok(target, start, end, candidate)
                    ):
                        found.add((start, end))
            if folded_lengths:
                flens = folded_lengths.get(char.lower())
                if flens is not None:
                    for size in flens:
                        end = start + size
                        if end > limit:
                            continue
                        candidate = target[start:end]
                        if " " not in candidate:
                            continue
                        originals = compounds.get(candidate.lower())
                        if originals is None:
                            continue
                        if any(
                            orig not in excluded for orig in originals
                        ) and _ascii_word_boundaries_ok(
                            target, start, end, candidate
                        ):
                            found.add((start, end))
        return frozenset(found)


class _ReviewIndex:
    """Immutable cached review-v2 surface index and Aho-Corasick mention matcher."""

    __slots__ = (
        "surfaces",
        "reference_only_sources",
        "single_char_resonators",
        "target_lookup_en",
        "target_lookup_zh",
        "_children",
        "_fail",
        "_outputs",
        "_has_patterns",
    )

    def __init__(
        self,
        *,
        surfaces: dict[str, list[TermEntry]],
        reference_only_sources: frozenset[str],
        single_char_resonators: tuple[tuple[int, str, str], ...],
        target_lookup_en: _TargetSurfaceLookup,
        target_lookup_zh: _TargetSurfaceLookup,
        children: tuple[dict[str, int], ...],
        fail: tuple[int, ...],
        outputs: tuple[tuple[_ReviewACPattern, ...] | None, ...],
        has_patterns: bool,
    ) -> None:
        self.surfaces = surfaces
        self.reference_only_sources = reference_only_sources
        self.single_char_resonators = single_char_resonators
        self.target_lookup_en = target_lookup_en
        self.target_lookup_zh = target_lookup_zh
        self._children = children
        self._fail = fail
        self._outputs = outputs
        self._has_patterns = has_patterns

    @classmethod
    def build(
        cls,
        entries: Sequence[TermEntry],
        *,
        reference_only_sources: frozenset[str] | None = None,
    ) -> _ReviewIndex:
        surfaces = _surface_index(entries)
        ref_only = (
            reference_only_sources
            if reference_only_sources is not None
            else derived_reference_only_sources(entries)
        )
        children: list[dict[str, int]] = [{}]
        fail: list[int] = [0]
        raw_outputs: list[list[_ReviewACPattern] | None] = [None]
        has_patterns = False
        single_char: list[tuple[int, str, str]] = []

        def add_pattern(pattern: str, record: _ReviewACPattern) -> None:
            nonlocal has_patterns
            if not pattern:
                return
            state = 0
            for ch in pattern:
                node = children[state]
                nxt = node.get(ch)
                if nxt is None:
                    nxt = len(children)
                    node[ch] = nxt
                    children.append({})
                    fail.append(0)
                    raw_outputs.append(None)
                state = nxt
            bucket = raw_outputs[state]
            if bucket is None:
                raw_outputs[state] = [record]
            else:
                bucket.append(record)
            has_patterns = True

        for order, (surface, surface_entries) in enumerate(surfaces.items()):
            add_pattern(
                surface, (_REVIEW_AC_EXACT, order, len(surface), surface, surface)
            )
            if len(surface) == 1 and _is_cjk_character(surface):
                winner = _winning_entry(surface_entries)
                if surface == winner.zh and winner.category == "resonator":
                    single_char.append((order, surface, winner.en))
            if any(entry.en == surface for entry in surface_entries):
                for inflected in plural_forms(surface):
                    add_pattern(
                        inflected,
                        (
                            _REVIEW_AC_PLURAL,
                            order,
                            len(inflected),
                            surface,
                            inflected,
                        ),
                    )

        outputs: list[tuple[_ReviewACPattern, ...] | None] = [None] * len(children)
        queue: deque[int] = deque()
        for child in children[0].values():
            fail[child] = 0
            child_raw = raw_outputs[child]
            if child_raw is not None:
                outputs[child] = tuple(child_raw)
            queue.append(child)

        while queue:
            state = queue.popleft()
            state_children = children[state]
            if not state_children:
                continue
            state_fail = fail[state]
            for ch, child in state_children.items():
                f = state_fail
                while f != 0 and ch not in children[f]:
                    f = fail[f]
                target = children[f].get(ch, 0)
                fail[child] = target
                child_raw = raw_outputs[child]
                target_out = outputs[target]
                if child_raw is None:
                    if target_out is not None:
                        outputs[child] = target_out
                elif target_out is None:
                    outputs[child] = tuple(child_raw)
                else:
                    outputs[child] = (*child_raw, *target_out)
                queue.append(child)

        return cls(
            surfaces=surfaces,
            reference_only_sources=ref_only,
            single_char_resonators=tuple(single_char),
            target_lookup_en=_TargetSurfaceLookup.build(
                entry.en for entry in entries if entry.en
            ),
            target_lookup_zh=_TargetSurfaceLookup.build(
                entry.zh for entry in entries if entry.zh
            ),
            children=tuple(children),
            fail=tuple(fail),
            outputs=tuple(outputs),
            has_patterns=has_patterns,
        )

    def collect_mentions(
        self,
        source: str,
        *,
        eligible: Callable[[int, int, str, Sequence[TermEntry]], bool] | None = None,
        allow_plural_inflection: bool = False,
        excluded_sources: frozenset[str] = frozenset(),
    ) -> list[_TermSpan]:
        if not source or not self._has_patterns:
            return []

        children = self._children
        fail = self._fail
        outputs = self._outputs
        surfaces = self.surfaces

        exact_hits: list[tuple[int, int, int, str]] = []
        plural_hits: list[tuple[int, int, int, str, str]] = []

        state = 0
        cur_children = children[0]
        for pos, ch in enumerate(source):
            nxt = cur_children.get(ch)
            while nxt is None and state != 0:
                state = fail[state]
                cur_children = children[state]
                nxt = cur_children.get(ch)
            if nxt is not None:
                state = nxt
                cur_children = children[state]
                outs = outputs[state]
                if outs is not None:
                    end = pos + 1
                    for kind, order, length, surface, matched in outs:
                        if kind == _REVIEW_AC_EXACT:
                            exact_hits.append((end - length, end, order, surface))
                        elif allow_plural_inflection:
                            plural_hits.append(
                                (end - length, end, order, surface, matched)
                            )

        spans: list[_TermSpan] = []
        for start, end, order, surface in exact_hits:
            allowed = _ascii_word_boundaries_ok(source, start, end, surface)
            if allowed and eligible is not None:
                allowed = eligible(start, end, surface, surfaces[surface])
            if allowed:
                spans.append(
                    _TermSpan(start=start, end=end, source=surface, order=order)
                )

        if allow_plural_inflection and plural_hits:
            exact_bounds = {(span.start, span.end) for span in spans}
            for start, end, order, surface, inflected in plural_hits:
                if (
                    surface not in excluded_sources
                    and (start, end) not in exact_bounds
                    and _ascii_word_boundaries_ok(source, start, end, inflected)
                    and (
                        eligible is None
                        or eligible(start, end, surface, surfaces[surface])
                    )
                ):
                    spans.append(
                        _TermSpan(start=start, end=end, source=surface, order=order)
                    )

        if not spans:
            return []

        selected: list[_TermSpan] = []
        occupied: list[tuple[int, int]] = []
        for span in sorted(
            spans,
            key=lambda item: (
                -(item.end - item.start),
                item.order,
                item.start,
                item.source,
            ),
        ):
            if any(span.start < end and start < span.end for start, end in occupied):
                continue
            selected.append(span)
            occupied.append((span.start, span.end))
        selected.sort(key=lambda item: (item.start, -item.end, item.source))
        return selected


def _review_index_for(snapshot: ReviewSnapshot) -> _ReviewIndex:
    cache = snapshot.derived_cache
    if cache is None:
        return _ReviewIndex.build(snapshot.entries)
    cached = cache.review_index
    if isinstance(cached, _ReviewIndex):
        return cached
    with cache.lock:
        cached = cache.review_index
        if isinstance(cached, _ReviewIndex):
            return cached
        ref_only = cache.derived_reference_only
        if ref_only is None:
            ref_only = derived_reference_only_sources(snapshot.entries)
            cache.derived_reference_only = ref_only
        built = _ReviewIndex.build(
            snapshot.entries, reference_only_sources=ref_only
        )
        cache.review_index = built
        return built


def _automatic_term_exclusions_for(snapshot: ReviewSnapshot) -> frozenset[str]:
    cache = snapshot.derived_cache
    if cache is None:
        return _automatic_term_exclusions(snapshot.metadata)
    key = (
        snapshot.metadata.get(FREE_TEXT_LOCK_EXCLUSIONS_KEY),
        snapshot.metadata.get(FREE_TEXT_LOCK_ZH_EXCLUSIONS_KEY),
    )
    if cache.auto_exclusions is not None and cache.auto_exclusions_key == key:
        return cache.auto_exclusions
    parsed = _automatic_term_exclusions(snapshot.metadata)
    with cache.lock:
        cache.auto_exclusions_key = key
        cache.auto_exclusions = parsed
    return parsed


def _surface_index(
    entries: Sequence[TermEntry],
) -> dict[str, list[TermEntry]]:
    surfaces: dict[str, list[TermEntry]] = {}
    for entry in entries:
        if "\n" in entry.zh or "\n" in entry.en:
            continue
        if entry.zh:
            surfaces.setdefault(entry.zh, []).append(entry)
        if entry.en and entry.en != entry.zh:
            surfaces.setdefault(entry.en, []).append(entry)
    return surfaces


def _automatic_term_exclusions(metadata: dict[str, str]) -> frozenset[str]:
    """Return surfaces the official corpus uses as ordinary words.

    Both free-text exclusion metadata keys supply the same corpus evidence —
    a surface locked at least ten times whose official parallel line carried
    the official form in under one fifth of those lines — so automatic term
    discovery treats such a surface as an ordinary word unless the user says
    otherwise. Each key is read independently: a missing key is the normal
    state of a database built without it and contributes nothing; an invalid
    value is warned about and contributes nothing from that key while the
    other key still applies. It decides whether an unresolved mention asserts
    a terminology constraint, and it also keeps an excluded ordinary word out
    of the synthesized-plural pass, because sentence locking removes excluded
    surfaces before selecting spans; candidates are unaffected either way.
    """
    surfaces: set[str] = set()
    for key, parser in (
        (FREE_TEXT_LOCK_EXCLUSIONS_KEY, parse_free_text_lock_exclusions),
        (FREE_TEXT_LOCK_ZH_EXCLUSIONS_KEY, parse_free_text_zh_lock_exclusions),
    ):
        value = metadata.get(key)
        if value is None:
            continue
        try:
            rows = parser(value)
        except (TypeError, ValueError):
            LOGGER.warning(
                "ignoring invalid %s metadata; no automatic term exclusions "
                "were applied from that key",
                key,
            )
            continue
        surfaces.update(surface for surface, _occurrences, _aligned in rows)
    return frozenset(surfaces)


def _is_cjk_character(char: str) -> bool:
    # Same range as sentence._is_cjk_character. This module must not import
    # sentence; the review tests pin the shared one-character results.
    return "\u3400" <= char <= "\u9fff"


def _v2_one_character_eligible(
    text: str,
    start: int,
    end: int,
    surface: str,
    entries: Sequence[TermEntry],
) -> bool:
    """Qualify a one-character source mention the way the translator referenced it.

    The winning entry is the lowest CATEGORY_ORDER record for this surface,
    which is the record entries() yields first. A one-character span stays
    only when that record is the surface's own Chinese resonator name and the
    character is a name mention — the same question sentence.py asks before it
    hands the character to the model as a term reference. So a name the
    translator was told about is not silently unreviewed: 欢迎椿 and 快找椿 are
    references and are reviewed, while the tree 椿 in 香椿拌豆腐 is neither.

    The narrow sentence-lock whitelist is deliberately not reused here. It
    admitted 给椿 and dropped 欢迎椿, which is the gap this replaces: a model
    that mistranslated the referenced name got no finding at all. It does
    survive for the everyday standalone character 心 through
    single_character_name_mention_at, because widening it there would make
    心很重要 and 她的心很痛 findings about the resonator Hsin.
    """
    if len(surface) != 1:
        return True
    winner = min(
        entries, key=lambda entry: CATEGORY_ORDER.get(entry.category, 999)
    )
    return (
        surface == winner.zh
        and winner.category == "resonator"
        and _is_cjk_character(surface)
        and classify_single_character_mention(text, start, end)
        == SINGLE_CHAR_NAME_MENTION
    )


def _winning_entry(entries: Sequence[TermEntry]) -> TermEntry:
    return min(entries, key=lambda entry: CATEGORY_ORDER.get(entry.category, 999))


def _context_entities(
    mentions: Sequence[_TermSpan],
    surfaces: dict[str, list[TermEntry]],
    excluded_sources: frozenset[str],
) -> tuple[ContextEntity, ...]:
    """The review's own admitted, non-derived dictionary mentions as entities.

    These are the source mentions review-v2 judges, one-character name
    mentions included, minus every surface it already treats as prose (an
    ordinary-word exclusion or a derived name). An ambiguous mention is never
    among them, so one uncertain character cannot vouch for another.
    """
    entities: list[ContextEntity] = []
    for mention in mentions:
        if mention.source in excluded_sources:
            continue
        winner = _winning_entry(surfaces[mention.source])
        entities.append(
            ContextEntity(
                start=mention.start,
                end=mention.end,
                source=mention.source,
                zh=winner.zh,
                en=winner.en,
                category=winner.category,
            )
        )
    return tuple(entities)


def _ambiguous_mention_spans(
    source: str,
    surfaces: dict[str, list[TermEntry]],
    mentions: Sequence[_TermSpan],
    excluded_sources: frozenset[str],
    *,
    single_char_resonators: Sequence[tuple[int, str, str]] | None = None,
) -> list[_TermSpan]:
    """One-character names that are ``ambiguous_mention`` yet well supported.

    The surfaces are the ones ``_v2_one_character_eligible`` would admit (the
    winning record is the surface's own Chinese resonator name) at positions
    the classifier calls ``ambiguous_mention`` instead of ``name_mention``,
    outside every selected mention. A position is kept only when
    ``single_char_context`` finds at least two independent kinds of evidence
    in this source text, one of them an entity kind. Nothing read here comes
    from outside the submitted source.
    """
    found: list[tuple[_TermSpan, str]] = []
    if single_char_resonators is not None:
        candidates_iter: Iterable[tuple[int, str, str]] = (
            (order, surface, official_en)
            for order, surface, official_en in single_char_resonators
            if surface not in excluded_sources
        )
    else:
        candidates_list: list[tuple[int, str, str]] = []
        for order, surface in enumerate(surfaces):
            if (
                len(surface) != 1
                or not _is_cjk_character(surface)
                or surface in excluded_sources
            ):
                continue
            winner = _winning_entry(surfaces[surface])
            if surface != winner.zh or winner.category != "resonator":
                continue
            candidates_list.append((order, surface, winner.en))
        candidates_iter = candidates_list

    for order, surface, official_en in candidates_iter:
        start = source.find(surface)
        while start != -1:
            end = start + 1
            if not any(
                mention.start < end and start < mention.end for mention in mentions
            ) and (
                classify_single_character_mention(source, start, end)
                == SINGLE_CHAR_AMBIGUOUS_MENTION
            ):
                found.append(
                    (
                        _TermSpan(start=start, end=end, source=surface, order=order),
                        official_en,
                    )
                )
            start = source.find(surface, start + 1)
    if not found:
        return []
    index = RequestContextIndex(
        source,
        paragraphs=paragraph_ranges(source),
        entities=_context_entities(mentions, surfaces, excluded_sources),
    )
    admitted = [
        span
        for span, official_en in found
        if evaluate_ambiguous_mention(
            index, span.start, span.end, source=span.source, en=official_en
        ).admitted_as_low_constraint
    ]
    admitted.sort(key=lambda item: (item.start, -item.end, item.source))
    return admitted


def _collect_mentions(
    source: str,
    surfaces: dict[str, list[TermEntry]],
    *,
    eligible: Callable[[int, int, str, Sequence[TermEntry]], bool] | None = None,
    allow_plural_inflection: bool = False,
    excluded_sources: frozenset[str] = frozenset(),
) -> list[_TermSpan]:
    spans: list[_TermSpan] = []
    for order, surface in enumerate(surfaces):
        start = source.find(surface)
        while start != -1:
            end = start + len(surface)
            # eligible is set only by review-v2. The default leaves the
            # frozen v1 span set unchanged.
            allowed = _ascii_word_boundaries_ok(source, start, end, surface)
            if allowed and eligible is not None:
                allowed = eligible(start, end, surface, surfaces[surface])
            if allowed:
                spans.append(
                    _TermSpan(start=start, end=end, source=surface, order=order)
                )
            start = source.find(surface, start + 1)
    if allow_plural_inflection:
        # A legitimately plural English source still mentions its dictionary
        # term: "Type-S Restoratives" is one mention of "Type-S Restorative".
        # The span covers the inflected word while the mention keeps the
        # dictionary surface, so candidates and mention identity are the
        # singular ones. An exact surface already admitted at the same bounds
        # wins, so an independent dictionary plural entry is never shadowed
        # by another entry's synthesized plural.
        exact_bounds = {(span.start, span.end) for span in spans}
        for order, surface in enumerate(surfaces):
            if surface in excluded_sources:
                # Sentence locking removes an excluded ordinary word before
                # selecting spans, so "It" is never inflected to "Its"; the
                # review must not invent that plural mention either, or the
                # possessive spends a finding the locked text never had.
                continue
            entries = surfaces[surface]
            if not any(entry.en == surface for entry in entries):
                continue
            # Sentence locking admits the same bounded plural through
            # plural_forms and nothing else, so review reads exactly the
            # spellings the translator was told about. Reversing a plural here
            # would invent mentions the lock set never had ("Mar" for the
            # speaker "Mars", "Message" for "Messages") and spend findings on
            # text the translator never referenced.
            for inflected in plural_forms(surface):
                start = source.find(inflected)
                while start != -1:
                    end = start + len(inflected)
                    if (
                        (start, end) not in exact_bounds
                        and _ascii_word_boundaries_ok(source, start, end, inflected)
                        and (eligible is None or eligible(start, end, surface, entries))
                    ):
                        spans.append(
                            _TermSpan(
                                start=start, end=end, source=surface, order=order
                            )
                        )
                    start = source.find(inflected, start + 1)
    selected: list[_TermSpan] = []
    occupied: list[tuple[int, int]] = []
    for span in sorted(
        spans,
        key=lambda item: (
            -(item.end - item.start),
            item.order,
            item.start,
            item.source,
        ),
    ):
        if any(span.start < end and start < span.end for start, end in occupied):
            continue
        selected.append(span)
        occupied.append((span.start, span.end))
    selected.sort(key=lambda item: (item.start, -item.end, item.source))
    return selected


def _candidates_for(
    entries: Sequence[TermEntry], *, include_id: bool = False
) -> tuple[ReviewCandidate, ...]:
    grouped: dict[tuple[str, str, str], list[ReviewSource]] = {}
    first_entry: dict[tuple[str, str, str], TermEntry] = {}
    for entry in entries:
        key = (entry.zh, entry.en, entry.category)
        first_entry.setdefault(key, entry)
        sources = grouped.setdefault(key, [])
        source = ReviewSource(source_file=entry.source_file, source_id=entry.source_id)
        if source not in sources:
            sources.append(source)
    candidates: list[ReviewCandidate] = []
    for zh, en, category in grouped:
        candidate_sources = tuple(grouped[(zh, en, category)])
        candidates.append(
            ReviewCandidate(
                zh=zh,
                en=en,
                category=category,
                sources=candidate_sources,
                candidate_id=(
                    _candidate_id(zh, en, category, candidate_sources)
                    if include_id
                    else None
                ),
            )
        )
    candidates.sort(
        key=lambda candidate: (
            CATEGORY_ORDER.get(candidate.category, 999),
            _source_priority(
                first_entry[(candidate.zh, candidate.en, candidate.category)]
            ),
            len(candidate.zh),
            candidate.en,
            candidate.zh,
        )
    )
    return tuple(candidates)


_sentence_ranges_v2 = sentence_ranges_v2
_core = segment_core
_paragraph_ranges = paragraph_ranges


def _coerce_alignment_span(name: str, item: object, text: str) -> ReviewSpan:
    if not isinstance(item, dict) or set(item) != {"start", "end", "text"}:
        raise ReviewRequestError("invalid_request", f"{name} span is not valid")
    start = item.get("start")
    end = item.get("end")
    span_text = item.get("text")
    if type(start) is not int or type(end) is not int:  # bool is not an offset
        raise ReviewRequestError("invalid_request", f"{name} offsets must be integers")
    if start < 0 or start >= end or end > len(text):
        raise ReviewRequestError("invalid_request", f"{name} span is out of bounds")
    if not isinstance(span_text, str) or text[start:end] != span_text:
        raise ReviewRequestError("invalid_request", f"{name} span text is stale")
    return ReviewSpan(start=start, end=end, text=span_text)


def _coerce_alignments(
    items: object,
    source: str,
    target: str,
    mentions: Sequence[_TermSpan],
) -> tuple[ReviewAlignment, ...]:
    if not isinstance(items, Sequence) or isinstance(items, (str, bytes, bytearray)):
        raise ReviewRequestError("invalid_request", "alignments must be an array")
    if len(items) > MAX_ALIGNMENTS:
        raise ReviewRequestError(
            "invalid_request", f"alignments exceeds {MAX_ALIGNMENTS} entries"
        )
    alignments: list[ReviewAlignment] = []
    previous_source_end = -1
    previous_target_end = -1
    for item in items:
        if not isinstance(item, dict) or set(item) != {"source", "target"}:
            raise ReviewRequestError("invalid_request", "alignment keys are not valid")
        source_span = _coerce_alignment_span("source", item["source"], source)
        target_value = item["target"]
        target_span = (
            None
            if target_value is None
            else _coerce_alignment_span("target", target_value, target)
        )
        if source_span.start < previous_source_end:
            raise ReviewRequestError(
                "invalid_request", "alignment source spans overlap or are unordered"
            )
        if target_span is not None and target_span.start < previous_target_end:
            raise ReviewRequestError(
                "invalid_request", "alignment target spans overlap or are unordered"
            )
        for mention in mentions:
            if (
                mention.start < source_span.start < mention.end
                or mention.start < source_span.end < mention.end
            ):
                raise ReviewRequestError(
                    "invalid_request", "alignment source boundary cuts a term mention"
                )
        previous_source_end = source_span.end
        if target_span is not None:
            previous_target_end = target_span.end
        alignments.append(ReviewAlignment(source=source_span, target=target_span))
    return tuple(alignments)


def _mapped_alignment(
    mention: _TermSpan,
    alignments: Sequence[ReviewAlignment],
) -> ReviewAlignment | None:
    for alignment in alignments:
        if (
            alignment.source.start <= mention.start
            and mention.end <= alignment.source.end
        ):
            return alignment
    return None


def _mapped_target_range(
    mention: _TermSpan,
    alignments: Sequence[ReviewAlignment],
) -> tuple[int, int] | None:
    alignment = _mapped_alignment(mention, alignments)
    if alignment is None or alignment.target is None:
        return None
    return (alignment.target.start, alignment.target.end)


def _paragraph_pairing(
    source: str, target: str
) -> tuple[tuple[ReviewAlignment, ...], frozenset[tuple[int, int]]]:
    """Pair regions by paragraph when the two sentence counts differ.

    A translation often writes a list marker the source does not ("I." for
    "一、"), so the sentence counts differ although every paragraph still
    answers its own. Paragraph regions are the segmentation-v1 ones, and when
    both sides have the same number of them, paragraph i pairs with paragraph
    i. Inside a pair whose sentence counts agree the sentences pair one to
    one, exactly as on the equal-count path. Inside a pair whose counts still
    differ the whole paragraph is one region, and its source range is returned
    in the guarded set because the sentence order no longer says which
    mention answers which occurrence. A different number of paragraphs, or a
    side with none, maps nothing.
    """
    source_paragraphs = _paragraph_ranges(source)
    target_paragraphs = _paragraph_ranges(target)
    if not source_paragraphs or len(source_paragraphs) != len(target_paragraphs):
        return (), frozenset()
    regions: list[ReviewAlignment] = []
    guarded: set[tuple[int, int]] = set()
    for (s_lo, s_hi), (t_lo, t_hi) in zip(
        source_paragraphs, target_paragraphs, strict=True
    ):
        source_sentences = _review_sentence_ranges_v2(source[s_lo:s_hi])
        target_sentences = _review_sentence_ranges_v2(target[t_lo:t_hi])
        if len(source_sentences) == len(target_sentences):
            for (a, b), (c, d) in zip(
                source_sentences, target_sentences, strict=True
            ):
                regions.append(
                    ReviewAlignment(
                        source=_span_at(source, s_lo + a, s_lo + b),
                        target=_span_at(target, t_lo + c, t_lo + d),
                    )
                )
        else:
            regions.append(
                ReviewAlignment(
                    source=_span_at(source, s_lo, s_hi),
                    target=_span_at(target, t_lo, t_hi),
                )
            )
            guarded.add((s_lo, s_hi))
    return tuple(regions), frozenset(guarded)


def _sentence_index(ranges: Sequence[tuple[int, int]], start: int) -> int | None:
    for index, (lo, hi) in enumerate(ranges):
        if lo <= start < hi:
            return index
    if ranges and start == ranges[-1][1]:
        return len(ranges) - 1
    return None


def _find_occurrences(text: str, needle: str) -> list[tuple[int, int]]:
    if not needle:
        return []
    found: list[tuple[int, int]] = []
    start = 0
    while True:
        index = text.find(needle, start)
        if index == -1:
            break
        end = index + len(needle)
        if _ascii_word_boundaries_ok(text, index, end, needle):
            found.append((index, end))
        start = index + 1
    return found


def _find_occurrences_v2(
    text: str, needle: str, *, single_character_name: bool = False
) -> list[tuple[int, int]]:
    """Qualify an occurrence in its full target context, before range filtering.

    Single-character Chinese resonator names cannot be satisfied by their
    character occurring in an ordinary compound. Source mention collection
    remains intentionally conservative; applying its entire whitelist to
    targets would discard supported true-name contexts such as 与椿组队.
    Other single-character forms (祂) and multicharacter policy are unchanged.
    """
    found: list[tuple[int, int]] = []
    for start, end in _find_occurrences(text, needle):
        if crosses_cjk_word_boundary(text, start, end):
            continue
        if single_character_name and single_character_compound_at(text, start, end):
            continue
        found.append((start, end))
    return found


def _official_form(candidate: ReviewCandidate, direction: str) -> str:
    return candidate.en if direction == "en" else candidate.zh


def _candidate_forms(
    candidates: Sequence[ReviewCandidate], direction: str
) -> tuple[str, ...]:
    """Every official form of every candidate, in candidate order."""
    return tuple(
        dict.fromkeys(_official_form(candidate, direction) for candidate in candidates)
    )


def _target_occurrences(
    candidates: Sequence[ReviewCandidate],
    direction: str,
    forms: Sequence[str],
) -> Callable[[str, str], list[tuple[int, int]]]:
    """Return the one qualified-occurrence finder review-v2 uses on a target.

    The judge and the repeat guard both read targets through this, so a form
    that counts as an occurrence for one counts for the other. ``forms`` are
    the forms being searched for: a bounded English plural or singular variant
    that is itself one of them stays exact.
    """
    # Restrict compound qualification to actual one-character resonator
    # candidate forms, both automatic and selected and in elsewhere search.
    # Selection does not make a substring an occurrence of the chosen name.
    single_character_names = {
        candidate.zh for candidate in candidates
        if direction == "zh" and candidate.category == "resonator"
        and len(candidate.zh) == 1 and _is_cjk_character(candidate.zh)
    }

    # direction == "en": the target may spell an official English form as its
    # bounded singular/plural variant ("Resonators", "Waveworn Phenomenon",
    # "Main Quest"), and the span then covers the whole inflected word. A
    # variant that is itself another candidate's exact form stays exact, so an
    # ambiguous dictionary keeps its existing exact-form verdicts.
    #
    # Names take the plural-only rule: reversing a name would manufacture a
    # different proper noun, so the speaker "Mars" must never accept the month
    # "Mar" and "Wishes" must never accept "Wish". Every other category also
    # accepts the singular, because a Chinese term is just as often translated
    # in the singular (海蚀 -> "Waveworn Phenomenon").
    #
    # The whole candidate set, not just the forms this mention asserts, owns
    # the exact spellings: after selecting "Wave", its plural "Waves" is still
    # the other candidate's official form and must not become an inflection of
    # the chosen one.
    all_candidate_forms = frozenset(_candidate_forms(candidates, direction))
    name_forms = {
        _official_form(candidate, direction)
        for candidate in candidates
        if candidate.category in _PLURAL_ONLY_CATEGORIES
    }
    plural_variants = {
        form: (
            tuple(
                variant
                for variant in (
                    plural_forms(form)
                    if form in name_forms
                    else number_variants(form)
                )
                if variant not in all_candidate_forms
            )
            if direction == "en"
            else ()
        )
        for form in forms
    }

    def occurrences(text: str, form: str) -> list[tuple[int, int]]:
        found = _find_occurrences_v2(
            text, form, single_character_name=form in single_character_names
        )
        for variant in plural_variants.get(form, ()):
            found.extend(_find_occurrences_v2(text, variant))
        return sorted(found)

    return occurrences


def _asserted_forms(
    candidates: Sequence[ReviewCandidate],
    direction: str,
    resolution: ReviewResolution | None,
    automatic_term_excluded: bool,
) -> tuple[str, ...]:
    """The official forms a mention asserts; see ``_OccurrenceModel``.

    An ``official_pair`` naming no current candidate asserts nothing here;
    the judge rejects that request.
    """
    if resolution is not None:
        if resolution.choice == CHOICE_NOT_A_TERM:
            return ()
        if resolution.choice == CHOICE_OFFICIAL_PAIR:
            for candidate in candidates:
                if candidate.candidate_id == resolution.candidate_id:
                    return (_official_form(candidate, direction),)
            return ()
    if automatic_term_excluded:
        return ()
    return _candidate_forms(candidates, direction)


def _find_dictionary_spans(
    target: str, surfaces: frozenset[str]
) -> frozenset[tuple[int, int]]:
    """Every occurrence of a dictionary surface in ``target``."""
    return _TargetSurfaceLookup.build(surfaces).find_spans(target, frozenset())


class _ContainmentIndex:
    """Answers whether a span lies strictly inside one of a fixed span set."""

    def __init__(self, spans: Iterable[tuple[int, int]]) -> None:
        # Sorted by start, longer first; reach[i] is the furthest end among
        # the first i spans. Every span before a key either starts earlier or
        # starts there and ends later, so it strictly contains that span
        # exactly when it reaches at least as far.
        ordered = sorted(set(spans), key=lambda span: (span[0], -span[1]))
        self._keys = [(start, -end) for start, end in ordered]
        self._reach = [-1]
        for _start, end in ordered:
            self._reach.append(max(self._reach[-1], end))

    def strictly_contains(self, span: tuple[int, int]) -> bool:
        position = bisect.bisect_left(self._keys, (span[0], -span[1]))
        return self._reach[position] >= span[1]


class _OccurrenceModel:
    """The one set of target occurrences review-v2 credits to a mention.

    The rule, on every mapping path:

    - A mention asserts the forms ``_asserted_forms`` gives it: every
      candidate's form while unresolved, only the selected candidate's form
      after ``official_pair``, none after ``not_a_term`` or as an unresolved
      ordinary word. Each form also answers to its bounded inflection.
    - Those forms, and only those, are what the mention is judged on, what it
      claims in a guarded paragraph, and what it reserves.
    - An occurrence qualifies on the full target (word boundaries, the
      one-character name rule, inflection) and is available unless it lies
      strictly inside an occurrence of a form some mention reserves, or of a
      longer form among the mention's own candidates whatever is selected:
      the longest match wins ("Echo" inside a reserved "Echo Set" is not an
      Echo, nor inside its own candidate "Echo Set" after "Echo" is chosen).
      Another mention's unselected candidates reserve nothing.
      Equal spans stay available to every form that reaches them, so an
      exact "Echoes" and the plural of "Echo" compete for it.
    - A resolution on the shorter mention changes only what that mention
      asserts and reserves. It never releases a span a longer mention still
      reserves: confirming 声骸 = Echo while 声骸套装 asserts "Echo Set"
      leaves the inner Echo unavailable, so a missing 声骸 is a conflict.
    - The dictionary supplies enclosing forms too. A longer official target
      form owns its span even when the source never mentioned it, so the
      "Echo" of a target "Echo Set" is never a standalone 声骸 hit
      (``_find_dictionary_spans``). Ordinary-word exclusions and a dismissed
      term keep their surfaces out of that set: neither may create a reserved
      span out of a word the review already treats as prose.

    The judge, its elsewhere veto and the repeat guard all read occurrences
    here, so none of them can disagree about which spans a mention could take.
    """

    def __init__(
        self,
        target: str,
        direction: str,
        reserving: Iterable[tuple[Sequence[ReviewCandidate], tuple[str, ...]]],
        dictionary_forms: Iterable[str] = (),
        *,
        dictionary_spans: frozenset[tuple[int, int]] | None = None,
    ) -> None:
        self._target = target
        self._direction = direction
        asserted: set[tuple[int, int]] = set()
        for candidates, forms in reserving:
            finder = _target_occurrences(candidates, direction, forms)
            for form in forms:
                asserted.update(finder(target, form))
        self._asserted = _ContainmentIndex(asserted)
        if dictionary_spans is not None:
            self._dictionary = _ContainmentIndex(dictionary_spans)
        else:
            frozenset_forms = (
                dictionary_forms
                if isinstance(dictionary_forms, frozenset)
                else frozenset(dictionary_forms)
            )
            self._dictionary = _ContainmentIndex(
                _find_dictionary_spans(target, frozenset_forms)
            )
        self._own: dict[str, _ContainmentIndex] = {}
        self._cache: dict[
            tuple[str, tuple[str, ...], str], list[tuple[int, int]]
        ] = {}

    def claimed_by_mention(
        self,
        span: tuple[int, int],
        surface: str,
        candidates: Sequence[ReviewCandidate],
    ) -> bool:
        """Whether a span the review cannot credit is enclosed by a term it knows.

        Two different enclosures look the same in the occurrence list. If the
        longer candidate belongs to this mention, or a sibling mention asserts
        that longer form, the review itself has established the longer term as
        what the source meant, so a missing shorter term is a real omission and
        a conflict. If the longer form merely exists in the dictionary, nothing
        in the source claimed it, and the text may legitimately use that other
        term; the finding then goes to a reader instead.
        """
        return self._asserted.strictly_contains(
            span
        ) or self._own_candidates(surface, candidates).strictly_contains(span)

    def _own_candidates(
        self, surface: str, candidates: Sequence[ReviewCandidate]
    ) -> _ContainmentIndex:
        """Occurrences of every form among the mention's own candidates."""
        index = self._own.get(surface)
        if index is None:
            forms = _candidate_forms(candidates, self._direction)
            finder = _target_occurrences(candidates, self._direction, forms)
            index = _ContainmentIndex(
                span for form in forms for span in finder(self._target, form)
            )
            self._own[surface] = index
        return index

    def occurrences(
        self,
        surface: str,
        candidates: Sequence[ReviewCandidate],
        forms: tuple[str, ...],
    ) -> Callable[[str, str], list[tuple[int, int]]]:
        """Available occurrences of one of ``forms`` for a mention of surface."""
        qualified = _target_occurrences(candidates, self._direction, forms)

        def available(text: str, form: str) -> list[tuple[int, int]]:
            if text is not self._target:
                raise ValueError("the occurrence model reads only its own target")
            key = (surface, forms, form)
            found = self._cache.get(key)
            if found is None:
                own = self._own_candidates(surface, candidates)
                found = [
                    span
                    for span in qualified(text, form)
                    if not self._asserted.strictly_contains(span)
                    and not self._dictionary.strictly_contains(span)
                    and not own.strictly_contains(span)
                ]
                self._cache[key] = found
            return list(found)

        return available

    def claim(
        self,
        surface: str,
        candidates: Sequence[ReviewCandidate],
        forms: tuple[str, ...],
        region: tuple[int, int],
    ) -> frozenset[tuple[int, int]]:
        """Every span in region that one of a mention's asserted forms can take.

        Used spans are deliberately not subtracted: the claim describes the
        region, not how far the review has got.
        """
        available = self.occurrences(surface, candidates, forms)
        lo, hi = region
        return frozenset(
            span
            for form in forms
            for span in available(self._target, form)
            if lo <= span[0] and span[1] <= hi
        )


# Above this many mentions in one region the exact assignment search is
# skipped and the cheaper per-claim bound decides ambiguity.
_MAX_MATCHING_MENTIONS = 8


def _non_overlapping_count(spans: frozenset[tuple[int, int]]) -> int:
    """How many of these spans can be taken at once without overlapping."""
    count = 0
    last_end = -1
    for start, end in sorted(spans, key=lambda span: (span[1], span[0])):
        if start >= last_end:
            count += 1
            last_end = end
    return count


def _ambiguous_claims(claims: Sequence[frozenset[tuple[int, int]]]) -> list[bool]:
    """Mark every claim whose region cannot say which occurrence it owns.

    A claim is the set of available target spans one mention could take
    (see ``_OccurrenceModel``). Claims whose spans overlap, directly or
    through another claim, form one group: an exact "Echoes" and the plural
    of "Echo" reach for the same span. A group is ambiguous when its members
    cannot all be placed on distinct, non-overlapping occurrences, and then
    every member is, so no mention is credited with an occurrence another one
    may own. Counting distinct spans per claim is not enough: a mention with
    two official forms present can take either, so it does not compete with a
    neighbour that can take only one of them.

    A mention that can take no span at all competes with nobody and is never
    ambiguous; its judge reports the missing occurrence itself.

    Mentions of one term carry the same claim, so the work runs per distinct
    claim, and grouping is a sweep over spans sorted by start: a paragraph
    with hundreds of mentions stays linear-logarithmic.
    """
    active = [index for index, claim in enumerate(claims) if claim]
    flagged = [False] * len(claims)
    if not active:
        return flagged
    kinds: dict[frozenset[tuple[int, int]], int] = {}
    kind_of = [kinds.setdefault(claims[index], len(kinds)) for index in active]

    parent = list(range(len(kinds)))

    def find(index: int) -> int:
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index

    def join(left: int, right: int) -> None:
        parent[find(left)] = find(right)

    kept = list(kinds)
    owners: dict[tuple[int, int], list[int]] = {}
    for kind, claim in enumerate(kept):
        for span in claim:
            owners.setdefault(span, []).append(kind)
    reach, reach_kind = -1, -1
    for span in sorted(owners):
        first, *others = owners[span]
        for other in others:
            join(first, other)
        if span[0] < reach:
            # The span reaching furthest so far starts no later and ends
            # after this start, so the two overlap.
            join(first, reach_kind)
        if span[1] > reach:
            reach, reach_kind = span[1], first

    # One entry per mention, duplicates included: two mentions of one term
    # carry the same claim and still compete for the same occurrence.
    group_claims: dict[int, list[frozenset[tuple[int, int]]]] = {}
    for position, kind in enumerate(kind_of):
        group_claims.setdefault(find(kind), []).append(claims[active[position]])
    ambiguous_groups: set[int] = set()
    for group, members_claims in group_claims.items():
        reachable = _matching_size(members_claims)
        if reachable is None:
            # The search ran out of budget: keep the conservative reading that
            # a claim shorter than the group is under-supplied.
            if any(
                0 < _non_overlapping_count(claim) < len(members_claims)
                for claim in members_claims
            ):
                ambiguous_groups.add(group)
            continue
        if reachable < len(members_claims):
            ambiguous_groups.add(group)
    for position, kind in enumerate(kind_of):
        if find(kind) in ambiguous_groups:
            flagged[active[position]] = True
    return flagged


def _matching_size(
    claims: Sequence[frozenset[tuple[int, int]]],
) -> int | None:
    """How many of these claims can be satisfied at once, or None if too big.

    The crude "claim shorter than the group" test marks a mention ambiguous
    even when a compatible assignment exists: one mention with two official
    forms present (it reports needs_review anyway) and another with one do not
    compete for the same span when the first can take the other form. What
    matters is whether every competing mention can be placed on a distinct,
    non-overlapping occurrence.
    """
    if not claims:
        return 0
    if len(claims) > _MAX_MATCHING_MENTIONS:
        # Hundreds of mentions in one region is the pathological case the
        # per-claim bound already handles; a full search would cost more than
        # the answer is worth.
        return None
    assigned = _allocate_occurrences(
        [sorted(claim, key=lambda span: (span[0], span[1])) for claim in claims],
        budget=4000,
    )
    if assigned is None:
        return None
    return sum(1 for span in assigned if span is not None)


def _span_at(text: str, start: int, end: int) -> ReviewSpan:
    return ReviewSpan(start=start, end=end, text=text[start:end])


def _elsewhere_has_form(
    target: str,
    sentence: tuple[int, int],
    forms: Sequence[str],
    *,
    occurrences: Callable[[str, str], list[tuple[int, int]]] = _find_occurrences,
) -> bool:
    lo, hi = sentence
    for form in forms:
        for start, end in occurrences(target, form):
            if start < lo or end > hi:
                return True
    return False


def _spans_overlap(left: tuple[int, int], right: tuple[int, int]) -> bool:
    return left[0] < right[1] and right[0] < left[1]


def _span_available(span: tuple[int, int], used: set[tuple[int, int]]) -> bool:
    return all(not _spans_overlap(span, taken) for taken in used)


def _next_unused(
    occurrences: Sequence[tuple[int, int]], used: set[tuple[int, int]]
) -> tuple[int, int] | None:
    for span in occurrences:
        if _span_available(span, used):
            return span
    return None


def _judge_mention(
    *,
    source: str,
    target: str,
    direction: str,
    mention: _TermSpan,
    candidates: tuple[ReviewCandidate, ...],
    source_sentences: Sequence[tuple[int, int]],
    target_sentences: Sequence[tuple[int, int]],
    used_target: set[tuple[int, int]],
    resolution: ReviewResolution | None,
) -> ReviewFinding:
    finding_id = mention_id(mention.start, mention.end, mention.source)
    source_span = _span_at(source, mention.start, mention.end)
    source_index = _sentence_index(source_sentences, mention.start)
    corresponding: tuple[int, int] | None = None
    if (
        source_index is not None
        and target_sentences
        and source_index < len(target_sentences)
    ):
        corresponding = target_sentences[source_index]

    if resolution is not None and resolution.choice == CHOICE_NOT_A_TERM:
        return ReviewFinding(
            id=finding_id,
            verdict=VERDICT_NOT_EVALUATED,
            rule_id=RULE_TERM_PAIR,
            source_span=source_span,
            target_span=None,
            candidates=candidates,
        )

    selected: ReviewCandidate | None = None
    if resolution is not None and resolution.choice == CHOICE_OFFICIAL_PAIR:
        for candidate in candidates:
            if candidate.zh == resolution.zh and candidate.en == resolution.en:
                selected = candidate
                break
        if selected is None:
            raise ReviewRequestError(
                "invalid_request",
                "official_pair is not a candidate of this mention",
            )

    forms = (
        (_official_form(selected, direction),)
        if selected is not None
        else tuple(
            dict.fromkeys(
                _official_form(candidate, direction) for candidate in candidates
            )
        )
    )

    if corresponding is None:
        return ReviewFinding(
            id=finding_id,
            verdict=VERDICT_NOT_EVALUATED,
            rule_id=RULE_TERM_PAIR,
            source_span=source_span,
            target_span=None,
            candidates=candidates,
        )

    lo, hi = corresponding
    region = target[lo:hi]
    in_region: dict[str, list[tuple[int, int]]] = {}
    appearing: list[str] = []
    for form in forms:
        local = []
        for start, end in _find_occurrences(region, form):
            absolute = (lo + start, lo + end)
            if _span_available(absolute, used_target):
                local.append(absolute)
        in_region[form] = local
        if local:
            appearing.append(form)

    if selected is not None:
        chosen_form = _official_form(selected, direction)
        hit = _next_unused(in_region.get(chosen_form, ()), used_target)
        if hit is not None:
            used_target.add(hit)
            return ReviewFinding(
                id=finding_id,
                verdict=VERDICT_VERIFIED,
                rule_id=RULE_TERM_PAIR,
                source_span=source_span,
                target_span=_span_at(target, hit[0], hit[1]),
                candidates=candidates,
            )
        if _elsewhere_has_form(target, corresponding, forms):
            return ReviewFinding(
                id=finding_id,
                verdict=VERDICT_NOT_EVALUATED,
                rule_id=RULE_TERM_PAIR,
                source_span=source_span,
                target_span=None,
                candidates=candidates,
            )
        mismatch = None
        for form, hits in in_region.items():
            if form == chosen_form:
                continue
            mismatch = _next_unused(hits, used_target)
            if mismatch is not None:
                break
        target_span = (
            _span_at(target, mismatch[0], mismatch[1]) if mismatch is not None else None
        )
        return ReviewFinding(
            id=finding_id,
            verdict=VERDICT_CONFLICT,
            rule_id=RULE_TERM_PAIR,
            source_span=source_span,
            target_span=target_span,
            candidates=candidates,
        )

    if len(appearing) > 1:
        hit = _next_unused(in_region[appearing[0]], used_target)
        if hit is not None:
            used_target.add(hit)
        return ReviewFinding(
            id=finding_id,
            verdict=VERDICT_NEEDS_REVIEW,
            rule_id=RULE_TERM_PAIR,
            source_span=source_span,
            target_span=_span_at(target, hit[0], hit[1]) if hit is not None else None,
            candidates=candidates,
        )

    if appearing:
        hit = _next_unused(in_region[appearing[0]], used_target)
        if hit is not None:
            used_target.add(hit)
            return ReviewFinding(
                id=finding_id,
                verdict=VERDICT_VERIFIED,
                rule_id=RULE_TERM_PAIR,
                source_span=source_span,
                target_span=_span_at(target, hit[0], hit[1]),
                candidates=candidates,
            )

    if _elsewhere_has_form(target, corresponding, forms):
        return ReviewFinding(
            id=finding_id,
            verdict=VERDICT_NOT_EVALUATED,
            rule_id=RULE_TERM_PAIR,
            source_span=source_span,
            target_span=None,
            candidates=candidates,
        )
    return ReviewFinding(
        id=finding_id,
        verdict=VERDICT_NEEDS_REVIEW,
        rule_id=RULE_TERM_PAIR,
        source_span=source_span,
        target_span=None,
        candidates=candidates,
    )


def _lowercase_ordinary_hit(
    target: str,
    forms: Sequence[str],
    region: tuple[int, int],
    direction: str,
    candidates: Sequence[ReviewCandidate],
) -> bool:
    """Whether the mapped region spells the term as an ordinary lowercase word.

    An official English form is capitalized because it names the game's
    concept. A target that writes the same word in lowercase is using it as
    an ordinary noun, and the source mention asserts no terminology
    constraint: 升级 -> "upgrade the core", 核心 -> "the planet's core". Both
    spellings count, including the regular singular and plural of each
    (upgrade/upgrades, core/cores), because the ordinary use chooses its own
    number.

    Names are excluded (resonator, speaker): a lowercase spelling of a proper
    name is a casing decision, not evidence that the sentence means an
    ordinary word, and `_PLURAL_ONLY_CATEGORIES` already governs those.
    """
    if direction != "en" or not candidates or not forms:
        return False
    if any(
        candidate.category in _PLURAL_ONLY_CATEGORIES for candidate in candidates
    ):
        return False
    if any(form != form.capitalize() for form in forms):
        return False
    lo, hi = region
    for form in forms:
        lowered = form.lower()
        spellings = {lowered, *number_variants(lowered), *plural_forms(lowered)}
        for spelling in spellings:
            if not spelling or spelling == form:
                continue
            for start, end in _find_occurrences(target, spelling):
                if lo <= start and end <= hi:
                    return True
    return False


def _allocate_occurrences(
    candidates: Sequence[Sequence[tuple[int, int]]],
    *,
    budget: int = 20000,
) -> list[tuple[int, int] | None] | None:
    """Give each competing mention one span, no two assigned spans overlapping.

    Taking the first free span mention by mention is not enough: the official
    forms "Red Echo" and "Echo Red" inside "Echo Red Echo Red. Red Echo."
    interleave, so a left-to-right sweep can spend the span the next mention
    needs while a compatible assignment exists. The search therefore tries
    the mentions most constrained first (fewest candidate spans) and
    backtracks until every mention is placed, leaving a mention unassigned
    when none of its spans is free. The node budget bounds the worst case:
    exhausting it returns ``None``, and every caller then credits no span at
    all, so a pathological region degrades to an unassessed entry instead of
    a long request or an invented owner. A search that finishes inside the
    budget without a complete assignment returns the partial one that assigns
    the most mentions, whose assigned spans still never overlap.

    ``candidates[i]`` holds mention i's available spans in reading order.
    """
    assigned: list[tuple[int, int] | None] = [None] * len(candidates)
    order = sorted(range(len(candidates)), key=lambda index: (len(candidates[index]), index))
    # Assigned spans never overlap, so keeping their starts sorted makes the
    # conflict test one binary search instead of a scan of every taken span.
    taken: list[tuple[int, int]] = []
    starts: list[int] = []
    best_count = 0
    best_assigned: list[tuple[int, int] | None] = list(assigned)
    nodes = 0

    def conflicts(span: tuple[int, int]) -> bool:
        position = bisect.bisect_left(starts, span[0])
        if position and taken[position - 1][1] > span[0]:
            return True
        return position < len(taken) and taken[position][0] < span[1]

    def place(position: int, count: int) -> bool:
        nonlocal nodes, best_count, best_assigned
        remaining = len(order) - position
        # Even assigning every mention still to come would not beat the best
        # partial assignment already recorded, so this subtree cannot matter.
        if count + remaining <= best_count:
            return False
        if count > best_count:
            best_count = count
            best_assigned = list(assigned)
        if remaining == 0:
            # Every position is decided: only placing all of them is the
            # complete assignment the search is looking for.
            return count == len(order)
        nodes += 1
        if nodes > budget:
            return False
        index = order[position]
        for span in candidates[index]:
            if conflicts(span):
                continue
            slot = bisect.bisect_left(starts, span[0])
            starts.insert(slot, span[0])
            taken.insert(slot, span)
            assigned[index] = span
            if place(position + 1, count + 1):
                return True
            taken.pop(slot)
            starts.pop(slot)
            assigned[index] = None
        # No span of this mention is free: keep the mentions already placed
        # instead of failing the whole assignment, and look for more further
        # on so the partial assignment is the largest one.
        return place(position + 1, count)

    if not place(0, 0):
        return None if nodes > budget else best_assigned
    return assigned


def _judge_mention_v2(
    *,
    source: str,
    target: str,
    direction: str,
    mention: _TermSpan,
    candidates: tuple[ReviewCandidate, ...],
    corresponding: tuple[int, int] | None,
    assigned: tuple[int, int] | None,
    resolution: ReviewResolution | None,
    occurrence_model: _OccurrenceModel,
    automatic_term_excluded: bool = False,
    ambiguous_repeat: bool = False,
) -> ReviewFinding:
    """Judge one mention against its mapped target range.

    ``assigned`` is the occurrence the region's allocation gave this mention
    (see ``_allocate_occurrences``); the judge never takes one itself, so a
    mention cannot be credited with an occurrence another mention needs.

    ``ambiguous_repeat`` is set when the mapped region holds fewer qualified
    occurrences than the mentions that could take them: it cannot say which
    mention an occurrence answers, so the mention is left unassessed instead
    of being credited or blamed.
    """
    finding_id = _span_mention_id(source, mention.start, mention.end)
    source_span = _span_at(source, mention.start, mention.end)

    def not_evaluated(reason: str) -> ReviewFinding:
        return ReviewFinding(
            id=finding_id,
            verdict=VERDICT_NOT_EVALUATED,
            rule_id=RULE_TERM_PAIR,
            source_span=source_span,
            target_span=None,
            candidates=candidates,
            reason=reason,
        )

    if resolution is not None and resolution.choice == CHOICE_NOT_A_TERM:
        return not_evaluated(REASON_NOT_A_TERM)

    selected: ReviewCandidate | None = None
    if resolution is not None and resolution.choice == CHOICE_OFFICIAL_PAIR:
        for candidate in candidates:
            if candidate.candidate_id == resolution.candidate_id:
                selected = candidate
                break
        if selected is None:
            raise ReviewRequestError(
                "invalid_request",
                "official_pair candidate_id is not current for this mention",
            )

    if resolution is None and automatic_term_excluded:
        # The official corpus uses this exact surface as an ordinary word, so
        # its automatic discovery asserts no terminology constraint: the
        # finding stays, with every candidate, but nothing is evaluated and
        # no target span is claimed. An explicit official_pair resolution
        # runs the authoritative check above; not_a_term is user intent.
        return not_evaluated(REASON_ORDINARY_WORD)

    forms = _asserted_forms(candidates, direction, resolution, automatic_term_excluded)
    occurrences = occurrence_model.occurrences(mention.source, candidates, forms)

    if corresponding is None:
        return not_evaluated(REASON_NO_TARGET_REGION)

    if ambiguous_repeat:
        # Decided on the forms the mention asserts, a selected pair included:
        # a confirmed conflict on a translation that is in fact correct is
        # the outcome to avoid, so a selection does not lift the guard.
        return not_evaluated(REASON_AMBIGUOUS_REPEAT)

    lo, hi = corresponding
    in_region: dict[str, list[tuple[int, int]]] = {}
    appearing: list[str] = []
    for form in forms:
        # Qualify against the full text, then retain whole occurrences in
        # the mapped range. Arbitrary character alignments remain valid;
        # their edges simply cannot manufacture new English word boundaries.
        local = [
            (start, end)
            for start, end in occurrences(target, form)
            if lo <= start and end <= hi
        ]
        in_region[form] = local
        if local:
            appearing.append(form)

    if selected is not None:
        chosen_form = _official_form(selected, direction)
        if assigned is not None:
            return ReviewFinding(
                id=finding_id,
                verdict=VERDICT_VERIFIED,
                rule_id=RULE_TERM_PAIR,
                source_span=source_span,
                target_span=_span_at(target, assigned[0], assigned[1]),
                candidates=candidates,
            )
        if in_region.get(chosen_form):
            # The region does spell the selected pair, but the occurrence was
            # needed by a mention whose claim came first. Crediting it twice
            # would be wrong and blaming the translation would be worse.
            return ReviewFinding(
                id=finding_id,
                verdict=VERDICT_NEEDS_REVIEW,
                rule_id=RULE_TERM_PAIR,
                source_span=source_span,
                target_span=None,
                candidates=candidates,
            )
        qualified_spans = [
            (start, end)
            for start, end in _target_occurrences(candidates, direction, forms)(
                target, chosen_form
            )
            if lo <= start and end <= hi
        ]
        if qualified_spans:
            # The selected form is spelled in the region but is not available:
            # it sits inside a longer form. When that longer form is one this
            # review knows from the source, the shorter term is genuinely
            # missing and the conflict stands; when only the dictionary has it,
            # the text may be naming that other term, so the finding is left
            # for a reader.
            enclosed_by_mention = any(
                occurrence_model.claimed_by_mention(span, mention.source, candidates)
                for span in qualified_spans
            )
            return ReviewFinding(
                id=finding_id,
                verdict=(
                    VERDICT_CONFLICT
                    if enclosed_by_mention
                    else VERDICT_NEEDS_REVIEW
                ),
                rule_id=RULE_TERM_PAIR,
                source_span=source_span,
                target_span=None,
                candidates=candidates,
            )
        if _elsewhere_has_form(target, corresponding, forms, occurrences=occurrences):
            return not_evaluated(REASON_FOUND_OUTSIDE_REGION)
        mismatch: tuple[int, int] | None = None
        for form, hits in in_region.items():
            if form == chosen_form:
                continue
            if hits:
                mismatch = hits[0]
                break
        return ReviewFinding(
            id=finding_id,
            verdict=VERDICT_CONFLICT,
            rule_id=RULE_TERM_PAIR,
            source_span=source_span,
            target_span=(
                _span_at(target, mismatch[0], mismatch[1])
                if mismatch is not None
                else None
            ),
            candidates=candidates,
        )

    if len(appearing) > 1:
        # An unresolved mention with several official forms in its region
        # cannot say which meaning the translation used: it reports
        # needs_review and holds no occurrence, so a single-meaning mention
        # that needs that span is not starved by it.
        return ReviewFinding(
            id=finding_id,
            verdict=VERDICT_NEEDS_REVIEW,
            rule_id=RULE_TERM_PAIR,
            source_span=source_span,
            target_span=(
                _span_at(target, in_region[appearing[0]][0][0], in_region[appearing[0]][0][1])
                if in_region[appearing[0]]
                else None
            ),
            candidates=candidates,
        )

    if assigned is not None:
        return ReviewFinding(
            id=finding_id,
            verdict=VERDICT_VERIFIED,
            rule_id=RULE_TERM_PAIR,
            source_span=source_span,
            target_span=_span_at(target, assigned[0], assigned[1]),
            candidates=candidates,
        )

    if _elsewhere_has_form(target, corresponding, forms, occurrences=occurrences):
        return not_evaluated(REASON_FOUND_OUTSIDE_REGION)
    if _lowercase_ordinary_hit(target, forms, corresponding, direction, candidates):
        return not_evaluated(REASON_ORDINARY_WORD)
    return ReviewFinding(
        id=finding_id,
        verdict=VERDICT_NEEDS_REVIEW,
        rule_id=RULE_TERM_PAIR,
        source_span=source_span,
        target_span=None,
        candidates=candidates,
    )


def review_pair(
    service: TermService,
    source: str,
    target: str,
    direction: str,
    resolutions: Sequence[object] = (),
    *,
    review_version: str = RULE_VERSION,
    alignments: object = None,
    resolution_context: object = None,
    require_matcher_revision: bool = True,
    ambiguous_mentions: bool = False,
) -> ReviewReport:
    """Review a pair under the explicitly selected additive protocol.

    ``ambiguous_mentions`` is the ``ambiguous-mention-v1`` opt-in of review-v2.
    Off (the default) the report is exactly the one review-v2 gave before the
    feature existed.
    """
    if review_version == RULE_VERSION:
        if (
            alignments is not None
            or resolution_context is not None
            or ambiguous_mentions
        ):
            raise ReviewRequestError(
                "invalid_request", "review-v1 does not accept v2 request fields"
            )
        return _review_pair_v1(service, source, target, direction, resolutions)
    if review_version == RULE_VERSION_V2:
        return _review_pair_v2(
            service,
            source,
            target,
            direction,
            resolutions,
            alignments=alignments,
            resolution_context=resolution_context,
            require_matcher_revision=require_matcher_revision,
            ambiguous_mentions=ambiguous_mentions,
        )
    raise ReviewRequestError("invalid_request", "review_version is not supported")


def _review_pair_v1(
    service: TermService,
    source: str,
    target: str,
    direction: str,
    resolutions: Sequence[object],
) -> ReviewReport:
    """The frozen v1 path; keep its reads, segmentation, and choices unchanged."""
    source = _validate_side("source", source)
    target = _validate_side("target", target)
    direction = _validate_direction(direction)
    parsed_resolutions = tuple(_coerce_resolution(item) for item in resolutions)
    dictionary = _dictionary_snapshot(service)
    surfaces = _surface_index(service.entries())
    mentions = _collect_mentions(source, surfaces)
    source_sentences = _sentence_ranges(source)
    target_sentences = _sentence_ranges(target)
    used_target: set[tuple[int, int]] = set()
    findings: list[ReviewFinding] = []
    seen_resolution_ids: set[str] = set()
    by_id: dict[str, ReviewResolution] = {}
    for resolution in parsed_resolutions:
        if resolution.mention_id in by_id:
            raise ReviewRequestError(
                "invalid_request", "duplicate resolution mention_id"
            )
        by_id[resolution.mention_id] = resolution

    for mention in mentions:
        candidates = _candidates_for(surfaces[mention.source])
        finding_id = mention_id(mention.start, mention.end, mention.source)
        mention_resolution = by_id.get(finding_id)
        if mention_resolution is not None:
            seen_resolution_ids.add(finding_id)
        findings.append(
            _judge_mention(
                source=source,
                target=target,
                direction=direction,
                mention=mention,
                candidates=candidates,
                source_sentences=source_sentences,
                target_sentences=target_sentences,
                used_target=used_target,
                resolution=mention_resolution,
            )
        )

    missing = set(by_id) - seen_resolution_ids
    if missing:
        raise ReviewRequestError(
            "invalid_request", "resolution mention_id does not match a finding"
        )

    evaluated = sum(
        1
        for finding in findings
        if finding.verdict in {VERDICT_VERIFIED, VERDICT_CONFLICT, VERDICT_NEEDS_REVIEW}
    )
    not_evaluated = 1 + sum(
        1 for finding in findings if finding.verdict == VERDICT_NOT_EVALUATED
    )
    return ReviewReport(
        source_revision=text_revision(source),
        target_revision=text_revision(target),
        rule_version=RULE_VERSION,
        dictionary=dictionary,
        coverage=ReviewCoverage(
            evaluated=evaluated,
            not_evaluated=not_evaluated,
            rules=(RULE_TERM_PAIR, RULE_SENTENCE_MEANING),
        ),
        findings=tuple(findings),
        truncated=False,
    )


def _review_pair_v2(
    service: TermService,
    source: str,
    target: str,
    direction: str,
    resolutions: Sequence[object],
    *,
    alignments: object,
    resolution_context: object,
    require_matcher_revision: bool,
    ambiguous_mentions: bool = False,
) -> ReviewReport:
    source = _validate_side("source", source)
    target = _validate_side("target", target)
    direction = _validate_direction(direction)
    parsed_resolutions = tuple(_coerce_resolution_v2(item) for item in resolutions)

    snapshot = service.review_snapshot()
    entries = snapshot.entries
    dictionary_revision = (
        snapshot.revision
        if snapshot.revision is not None
        else _dictionary_revision(entries)
    )
    dictionary = ReviewDictionary(
        schema_version=snapshot.metadata.get("schema_version"),
        source_commit=snapshot.metadata.get("source_commit"),
        term_count=snapshot.term_count,
        revision=dictionary_revision,
    )
    current_source_revision = text_revision(source)
    if parsed_resolutions:
        if resolution_context is None:
            raise ReviewRequestError(
                "invalid_request", "nonempty resolutions require resolution_context"
            )
        context = _coerce_resolution_context(resolution_context)
        if (
            context.source_revision != current_source_revision
            or context.rule_version != RULE_VERSION_V2
            or context.dictionary_revision != dictionary_revision
            or (
                (require_matcher_revision or context.matcher_revision is not None)
                and context.matcher_revision != MATCHER_REVISION
            )
        ):
            raise ReviewRequestError("invalid_request", "resolution_context is stale")
    elif resolution_context is not None:
        _coerce_resolution_context(resolution_context)

    review_index = _review_index_for(snapshot)
    surfaces = review_index.surfaces
    # A derived name is a contextual reference, never a constraint: its Chinese
    # surface is usually an everyday word (教学楼, 能量袋) and no official row
    # pairs it in a context that tells the two apart. Review therefore treats
    # it like an ordinary-word exclusion instead of reporting a miss.
    automatic_exclusions = (
        _automatic_term_exclusions_for(snapshot)
        | review_index.reference_only_sources
    )
    mentions = review_index.collect_mentions(
        source,
        eligible=lambda start, end, surface, entries: (
            _v2_one_character_eligible(source, start, end, surface, entries)
            and not crosses_cjk_word_boundary(source, start, end)
        ),
        # The English side of an en->zh review is the source, so that is where
        # a plural English term must still be recognized. The zh->en source is
        # Chinese and its plural gap is on the target side instead.
        allow_plural_inflection=direction == "zh",
        # The plural pass must skip the same ordinary words: sentence locking
        # removes excluded surfaces before selecting spans, so a possessive
        # "Its" is never an "It" mention.
        excluded_sources=automatic_exclusions,
    )
    if alignments is None:
        source_sentences = _review_sentence_ranges_v2(source)
        target_sentences = _review_sentence_ranges_v2(target)
        if len(source_sentences) == len(target_sentences):
            mappings = tuple(
                ReviewAlignment(
                    source=_span_at(source, source_range[0], source_range[1]),
                    target=_span_at(target, target_range[0], target_range[1]),
                )
                for source_range, target_range in zip(
                    source_sentences, target_sentences, strict=True
                )
            )
        else:
            # Paragraph pairing still splits a paragraph whose sentence counts
            # agree into one-to-one sentence regions. Each such sentence is an
            # anchor: a mention's occurrence has to fall inside its own region,
            # and one that appears only in another sentence is reported as
            # found outside the region rather than credited. Inside one region
            # the wording stays free, so "Echo of Jinhsi" still answers a
            # source sentence naming both terms in the opposite order.
            #
            # The guarded set is no longer needed as a special case: every
            # mapped region now runs the same claim and allocation step.
            mappings, _guarded_regions = _paragraph_pairing(source, target)
    else:
        mappings = _coerce_alignments(alignments, source, target, mentions)

    findings: list[ReviewFinding] = []
    seen_resolution_ids: set[str] = set()
    by_id: dict[str, ReviewResolution] = {}
    for resolution in parsed_resolutions:
        if resolution.mention_id in by_id:
            raise ReviewRequestError(
                "invalid_request", "duplicate resolution mention_id"
            )
        by_id[resolution.mention_id] = resolution

    # ambiguous-mention-v1: a well-supported ambiguous name is reported as
    # not_evaluated with its candidates. Only an explicit resolution moves it
    # into the judged set, where it is checked exactly like any other mention;
    # left alone it asserts nothing, claims nothing and reserves nothing.
    unresolved_ambiguous: list[_TermSpan] = []
    if ambiguous_mentions:
        resolved_ambiguous: list[_TermSpan] = []
        for candidate_span in _ambiguous_mention_spans(
            source,
            surfaces,
            mentions,
            automatic_exclusions,
            single_char_resonators=review_index.single_char_resonators,
        ):
            candidate_id = _span_mention_id(
                source, candidate_span.start, candidate_span.end
            )
            if candidate_id in by_id:
                resolved_ambiguous.append(candidate_span)
            else:
                unresolved_ambiguous.append(candidate_span)
        if resolved_ambiguous:
            mentions = sorted(
                [*mentions, *resolved_ambiguous],
                key=lambda item: (item.start, -item.end, item.source),
            )

    candidates_by_surface = {
        mention.source: _candidates_for(surfaces[mention.source], include_id=True)
        for mention in mentions
    }

    # What each mention asserts decides what it is judged on, what it claims
    # in its region, and what it reserves (see _OccurrenceModel).
    asserted = [
        _asserted_forms(
            candidates_by_surface[mention.source],
            direction,
            by_id.get(_span_mention_id(source, mention.start, mention.end)),
            mention.source in automatic_exclusions,
        )
        for mention in mentions
    ]
    # Ordinary-word exclusions and dismissed terms keep their surfaces out of
    # the enclosing-form set: a word the review already treats as prose must
    # not reserve a span for a term.
    # A term the reviewer dismissed, or the official corpus uses as an
    # ordinary word, encloses nothing: 声骸套装 dismissed as prose means the
    # "Echo Set" the target spells is prose too, so a 声骸 mention may still
    # answer its own "Echo" inside it.
    unasserted_forms = {
        _official_form(candidate, direction)
        for mention in mentions
        if (
            mention.source in automatic_exclusions
            or (
                by_id.get(_span_mention_id(source, mention.start, mention.end))
                is not None
                and by_id[
                    _span_mention_id(source, mention.start, mention.end)
                ].choice
                == CHOICE_NOT_A_TERM
            )
        )
        for candidate in candidates_by_surface[mention.source]
    }
    excluded_dictionary_forms: frozenset[str] | set[str] = (
        automatic_exclusions | unasserted_forms
        if unasserted_forms
        else automatic_exclusions
    )
    target_lookup = (
        review_index.target_lookup_en
        if direction == "en"
        else review_index.target_lookup_zh
    )
    occurrence_model = _OccurrenceModel(
        target,
        direction,
        [
            (candidates_by_surface[mention.source], forms)
            for mention, forms in zip(mentions, asserted, strict=True)
            if forms
        ],
        dictionary_spans=target_lookup.find_spans(target, excluded_dictionary_forms),
    )

    # Each mapped region decides on its own which occurrence answers which
    # mention: only the region's own text can say that. Regions never overlap
    # in the target, so a decision inside one cannot starve another.
    regions = [_mapped_target_range(mention, mappings) for mention in mentions]
    by_region: dict[tuple[int, int], list[int]] = {}
    for index, region in enumerate(regions):
        if region is not None and asserted[index]:
            by_region.setdefault(region, []).append(index)

    claims: list[frozenset[tuple[int, int]]] = [
        frozenset() for _ in mentions
    ]
    for region, indexes in by_region.items():
        for index in indexes:
            claims[index] = occurrence_model.claim(
                mentions[index].source,
                candidates_by_surface[mentions[index].source],
                asserted[index],
                region,
            )
    ambiguous: set[int] = set()
    for region, indexes in by_region.items():
        for index, flagged in zip(
            indexes,
            _ambiguous_claims([claims[index] for index in indexes]),
            strict=True,
        ):
            if flagged:
                ambiguous.add(index)

    # Allocation: one occurrence per mention, no two the same or overlapping.
    # A mention whose region already cannot tell its occurrence apart is left
    # unassessed, and a mention with several official forms present reports
    # needs_review without holding any, so neither can starve a mention whose
    # meaning is unambiguous.
    assigned: list[tuple[int, int] | None] = [None] * len(mentions)
    for region, indexes in by_region.items():
        lo, hi = region
        competitors: list[int] = []
        competing_spans: list[list[tuple[int, int]]] = []
        for index in indexes:
            if index in ambiguous:
                continue
            forms = asserted[index]
            candidates = candidates_by_surface[mentions[index].source]
            available = occurrence_model.occurrences(
                mentions[index].source, candidates, forms
            )
            per_form = {
                form: [
                    span
                    for span in available(target, form)
                    if lo <= span[0] and span[1] <= hi
                ]
                for form in forms
            }
            appearing = [form for form in forms if per_form[form]]
            if len(appearing) != 1:
                # Either nothing to take, or several meanings: the judge
                # reports needs_review and nobody loses a span to it.
                continue
            competitors.append(index)
            competing_spans.append(per_form[appearing[0]])
        if not competitors:
            continue
        allocated = _allocate_occurrences(competing_spans)
        if allocated is None:
            # The search budget ran out before a complete assignment was
            # found. Crediting nothing is the honest outcome: the judge then reports
            # needs_review instead of inventing an owner for an occurrence.
            allocated = [None] * len(competing_spans)
        for index, span in zip(competitors, allocated, strict=True):
            assigned[index] = span

    for index, mention in enumerate(mentions):
        candidates = candidates_by_surface[mention.source]
        finding_id = _span_mention_id(source, mention.start, mention.end)
        mention_resolution = by_id.get(finding_id)
        if mention_resolution is not None:
            seen_resolution_ids.add(finding_id)
        findings.append(
            _judge_mention_v2(
                source=source,
                target=target,
                direction=direction,
                mention=mention,
                candidates=candidates,
                corresponding=regions[index],
                assigned=assigned[index],
                resolution=mention_resolution,
                occurrence_model=occurrence_model,
                automatic_term_excluded=mention.source in automatic_exclusions,
                ambiguous_repeat=index in ambiguous,
            )
        )

    # Reported after every judged mention, so a page that has to drop
    # findings drops these first.
    for unresolved in unresolved_ambiguous:
        findings.append(
            ReviewFinding(
                id=_span_mention_id(source, unresolved.start, unresolved.end),
                verdict=VERDICT_NOT_EVALUATED,
                rule_id=RULE_TERM_PAIR,
                source_span=_span_at(source, unresolved.start, unresolved.end),
                target_span=None,
                candidates=_candidates_for(
                    surfaces[unresolved.source], include_id=True
                ),
                reason=REASON_AMBIGUOUS_MENTION,
            )
        )

    if set(by_id) - seen_resolution_ids:
        raise ReviewRequestError(
            "invalid_request", "resolution mention_id does not match a finding"
        )

    evaluated = sum(
        1
        for finding in findings
        if finding.verdict in {VERDICT_VERIFIED, VERDICT_CONFLICT, VERDICT_NEEDS_REVIEW}
    )
    not_evaluated = 1 + sum(
        1 for finding in findings if finding.verdict == VERDICT_NOT_EVALUATED
    )
    return ReviewReport(
        source_revision=current_source_revision,
        target_revision=text_revision(target),
        rule_version=RULE_VERSION_V2,
        matcher_revision=MATCHER_REVISION,
        dictionary=dictionary,
        coverage=ReviewCoverage(
            evaluated=evaluated,
            not_evaluated=not_evaluated,
            rules=(RULE_TERM_PAIR, RULE_SENTENCE_MEANING),
        ),
        findings=tuple(findings),
        truncated=False,
    )
