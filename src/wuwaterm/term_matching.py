"""Pure dictionary-surface admission and term span selection.

The builder and sentence translation use the same exact default. Prepared
plain and protected translation and review-v2's source side may opt into the
admissible NFKC and middle-dot spellings of a dictionary surface.
"""

from __future__ import annotations

import re
import threading
import unicodedata
from bisect import bisect_right
from collections import OrderedDict, defaultdict, deque
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any

from .cjk_span import (
    fold_hant,
    SINGLE_CHAR_NAME_MENTION,
    classify_single_character_mention,
    native_lexicon_gate,
)
from .domain_knowledge import TrustTier
from .english_plural import (
    admits_number_inflection,
    plural_forms,
    plural_suffix_candidates as _plural_suffix_candidates,
)
from .models import TermEntry
from .name_boundary import NameBoundary
from .native_kernel import TermScanner, build_gated_matcher
from .normalize import is_cjk_character
from .term_classification import is_derived_name_entry



def uninflected_english_surfaces(entries: Iterable[TermEntry]) -> frozenset[str]:
    """English surfaces that stay exact because they only name people."""
    by_surface: dict[str, set[str]] = {}
    for entry in entries:
        if entry.en and "\n" not in entry.en and "\n" not in entry.zh:
            by_surface.setdefault(entry.en, set()).add(entry.category)
    return frozenset(
        surface
        for surface, categories in by_surface.items()
        if not admits_number_inflection(categories)
    )


@dataclass(frozen=True)
class SourceSpan:
    start: int
    end: int
    source: str


@dataclass(frozen=True)
class TermSpan(SourceSpan):
    official: tuple[str, str]
    order: int


def reference_span_admitted(
    span: SourceSpan, context_text: str, context_offset: int
) -> bool:
    """Apply review's one-character admission to an already selected span.

    A one-character dictionary surface is eligible, but only the surrounding
    text can say whether this occurrence names someone: 欢迎椿 does, the 椿
    inside 红椿蕊 does not. Translation and review consult the same helper, so
    whichever name reaches the model is also the name review reports.
    """
    return (
        len(span.source) != 1
        or not is_cjk_character(span.source)
        or classify_single_character_mention(
            context_text, context_offset + span.start, context_offset + span.end
        )
        == SINGLE_CHAR_NAME_MENTION
    )


def _is_ascii_word_char(char: str) -> bool:
    return char.isascii() and char.isalnum()


def is_eligible_lockable(source: str, official: tuple[str, str, str]) -> bool:
    return (
        (
            len(source) >= 2
            or (
                len(source) == 1
                and source == official[0]
                and official[2] == "resonator"
                and is_cjk_character(source)
            )
        )
        and bool(official[0])
        and bool(official[1])
        and "\n" not in official[0]
        and "\n" not in official[1]
    )


_MIDDLE_DOTS = ("\u00b7", "\u30fb", "\uff65")
_ANY_MIDDLE_DOT = frozenset(_MIDDLE_DOTS)


def _nfkc_spelling(source: str) -> str:
    """Return the pure NFKC spelling of a dictionary surface.

    ``normalize_text`` also removes every space and casefolds, which would
    compare different text. Prepared input keeps its spacing and case, so only
    the NFKC step describes how a raw surface can occur there: fullwidth
    punctuation, compatibility ideographs and other ``NFKC`` folds are the
    original channel this spelling has always carried.
    """
    return unicodedata.normalize("NFKC", source)


def _written_with_dot(spelling: str, dot: str) -> str:
    """Return ``spelling`` with every middle dot written as ``dot``."""
    for existing in _MIDDLE_DOTS:
        spelling = spelling.replace(existing, dot)
    return spelling


def spelling_candidates(source: str) -> tuple[str, ...]:
    """Return the spellings beside the exact surface that the channel locates.

    The pure NFKC spelling is always a candidate of its own: fullwidth
    punctuation, compatibility ideographs and other NFKC folds keep their
    original channel, including a name whose dots are not all the same
    character. A base string that contains a middle dot also yields the same
    string written with each dot as ``·``, ``・`` or halfwidth ``･``, once for
    the raw surface and once for its NFKC spelling; prepared text folds ``･``
    into ``・`` while protected and reviewed text stay raw. The rewritings are
    uniform and never combined.
    """
    if source.isascii():
        return ()
    prepared = _nfkc_spelling(source)
    if prepared == source and _ANY_MIDDLE_DOT.isdisjoint(source):
        return ()
    candidates: list[str] = [] if prepared == source else [prepared]
    bases = (source,) if prepared == source else (source, prepared)
    for base in bases:
        if _ANY_MIDDLE_DOT.isdisjoint(base):
            continue
        for dot in _MIDDLE_DOTS:
            spelling = _written_with_dot(base, dot)
            if spelling != source and spelling not in candidates:
                candidates.append(spelling)
    return tuple(candidates)


def admissible_nfkc_spellings(
    sources: dict[str, tuple[str, str, str]],
    variants: Iterable[tuple[str, tuple[str, str, str]]],
    excluded: frozenset[str],
) -> frozenset[str]:
    """Return every spelling the runtime may locate beside the exact surfaces.

    Prepared text is NFKC while dictionary surfaces are stored raw, so a
    surface such as ``镜锁妄世，心照红尘`` never occurs in prepared text, and a
    surface stored with ``·`` never occurs where the text writes ``・`` or
    ``･``. ``spelling_candidates`` closes both gaps. Each candidate is
    admitted on its own spelling, never through the surface that produced it:

    - neither the surface nor the spelling is excluded, so a spelling change
      cannot bypass either exclusion metadata key;
    - the spelling restores exactly one official pair: every surface that
      offers it, any exact surface it spells and any synthesized case
      variant it equals restore the same pair. A different-official
      collision adds no candidate instead of choosing a new winner by
      iteration order, and it blocks only the colliding spelling: the same
      surface keeps its other spellings.

    The runtime's prepared plain-text and protected paths and review-v2's
    source side consult this set; the selector's default and the builder's
    corpus measurement keep exact matching.
    """
    # Only candidate spellings are indexed; an exact surface is looked up when
    # a candidate spells it, so the map stays the size of the changed surfaces
    # rather than the whole dictionary.
    owners: dict[str, set[tuple[str, str]]] = {}
    offered: set[str] = set()
    for source, official in sources.items():
        for spelling in spelling_candidates(source):
            owners.setdefault(spelling, set()).add((official[0], official[1]))
            if source not in excluded:
                offered.add(spelling)
    for surface, official in variants:
        owners.setdefault(surface, set()).add((official[0], official[1]))
    admitted: set[str] = set()
    for spelling in offered:
        pairs = owners[spelling]
        exact = sources.get(spelling)
        if exact is not None:
            pairs = pairs | {(exact[0], exact[1])}
        if len(pairs) == 1 and spelling not in excluded:
            admitted.add(spelling)
    return frozenset(admitted)


# Categories whose English surfaces also lock when typed all-lowercase or
# all-caps. On the 3.7 dictionary resonator surfaces almost never appear in
# another casing in official English text, while speaker, item, skill and
# core_term surfaces often are ordinary words in other casings (It, Wish,
# Focus, Echo). Other categories keep exact-surface matching.
CASE_VARIANT_CATEGORIES = frozenset({"resonator"})


def _is_latin_surface(text: str) -> bool:
    """Whether ``text`` carries a Latin letter and no Chinese character."""
    if text.isascii():
        return any(map(str.isalpha, text))
    return not any(map(is_cjk_character, text)) and any(
        char.isalpha() and unicodedata.name(char, "").startswith("LATIN ")
        for char in text
    )


def offline_spellings(
    sources: dict[str, tuple[str, str, str]], excluded: frozenset[str],
) -> tuple[dict[str, tuple[str, str, str]], frozenset[str]]:
    """Resolve offline name aliases and compatibility spellings before exclusions.

    All exact records count towards ambiguity, even if an excluded spelling
    will disappear from the final matcher. Only resonator names allow lower
    and upper case. A length-changing conversion would invalidate offsets.
    """
    names = {
        source: record for source, record in sources.items()
        if record[2] in CASE_VARIANT_CATEGORIES and source == record[1] and source not in excluded
    }
    owners: dict[str, set[tuple[str, str]]] = {name.casefold(): set() for name in names}
    for source, record in sources.items():
        pairs = owners.get(source.casefold())
        if pairs is not None and is_eligible_lockable(source, record) and _is_latin_surface(source):
            pairs.add((record[0], record[1]))

    variants: dict[str, tuple[str, str, str]] = {}
    for name, record in names.items():
        if len(owners[name.casefold()]) == 1:
            for spelling in (name.lower(), name.upper()):
                if spelling not in sources and spelling != "encore" and len(spelling) == len(name):
                    variants.setdefault(spelling, record)
    return variants, admissible_nfkc_spellings(sources, variants.items(), excluded)


def _is_latin_word_char(char: str) -> bool:
    return _is_ascii_word_char(char) or (
        char.isalpha() and unicodedata.name(char, "").startswith("LATIN ")
    )


def has_latin_word_boundaries(text: str, start: int, end: int) -> bool:
    """Reject a Latin-script match glued to surrounding Latin letters or digits.

    Adjacent CJK text stays allowed.
    """
    if start > 0 and _is_latin_word_char(text[start - 1]):
        return False
    if end < len(text) and _is_latin_word_char(text[end]):
        return False
    return True


_KIND_EXACT = 0
_KIND_NFKC = 1
_KIND_PLURAL = 2
_KIND_PROJECTED = 3

# (kind, order, match_len, span_source, official, gate_text)
# - EXACT:  span_source == surface, gate_text == surface
# - NFKC:   span_source == raw surface, gate_text == candidate spelling
# - PLURAL: span_source == inflected surface, gate_text == base surface
# - PROJECTED: raw owner, gated on the folded spelling and verified against source
_ACPattern = tuple[int, int, int, str, tuple[str, str], str]


class TermSpanMatcher:
    """Immutable Rust-backed gated Aho-Corasick term span matcher.

    Compiled once per dictionary snapshot (or cached by lockable tuple
    identity for standalone callers) to scan text in native Rust
    ``GatedTermMatcher`` while preserving exact, NFKC-spelling,
    plural-inflection, ``exact_bounds`` priority, boundary-gate, and global
    longest non-overlapping selection semantics of :func:`select_term_spans`.

    With a ``name_boundary`` a selected name that cuts a longer, unrecorded
    name (卡洛 in 卡洛娅) is withdrawn here, before any caller sees the span.
    ``withdrawn=True`` asks for exactly those spans instead, for a reader that
    searches the text by other means.
    """

    __slots__ = (
        "_native",
        "lockable",
        "nfkc_spellings",
        "include_plural",
        "uninflected",
        "name_boundary",
        "pattern_count",
        "state_count",
    )

    def __init__(
        self,
        *,
        lockable: tuple[tuple[str, tuple[str, str]], ...],
        nfkc_spellings: frozenset[str],
        include_plural: bool,
        uninflected: frozenset[str],
        native: Any,
        name_boundary: NameBoundary | None = None,
    ) -> None:
        self.lockable = lockable
        self.nfkc_spellings = nfkc_spellings
        self.include_plural = include_plural
        self.uninflected = uninflected
        self.name_boundary = name_boundary
        self._native = native
        self.pattern_count = int(native.pattern_count())
        self.state_count = int(native.state_count())

    @classmethod
    def build(
        cls,
        lockable: tuple[tuple[str, tuple[str, str]], ...],
        *,
        nfkc_spellings: frozenset[str] = frozenset(),
        include_plural: bool = True,
        uninflected: frozenset[str],
        official_equivalent_sources: frozenset[str] = frozenset(),
        name_boundary: NameBoundary | None = None,
    ) -> TermSpanMatcher:
        """Compile one matcher for ``lockable``.

        ``official_equivalent_sources`` names lockable surfaces that are
        official spellings of their canonical pair without being either
        canonical surface; native ``zh-Hant`` rows are their only producer.
        The native gate calls a pattern official when the matched text equals
        one of its official surfaces, and only an official surface skips the
        Latin-alias boundary rule. Naming such a source as its own Chinese
        surface makes the gate answer official for it, while
        :meth:`_rows_to_spans` still reports the canonical pair from
        ``lockable``.
        """
        def rows() -> Iterator[tuple[str, _ACPattern]]:
            for order, (source, official) in enumerate(lockable):
                if not source:
                    continue
                # The gate only asks whether the matched spelling is one of
                # these two, so the owner's own surface stands for both.
                exact = (
                    (source, "")
                    if source in official or source in official_equivalent_sources
                    else ("", "")
                )
                yield source, (_KIND_EXACT, order, len(source), source, exact, "")
                # Unlike a compatibility alias, a literal owner can compete
                # even when several dictionary surfaces fold to this spelling.
                folded = _nfkc_spelling(source)
                if folded != source:
                    yield folded, (
                        _KIND_PROJECTED, order, len(folded), source, exact, folded
                    )
                if nfkc_spellings:
                    for spelling in spelling_candidates(source):
                        if spelling in nfkc_spellings:
                            yield spelling, (
                                _KIND_NFKC, order, len(spelling), source, official, spelling
                            )
                if include_plural and source not in uninflected and official[1] not in uninflected:
                    for suffix in _plural_suffix_candidates(source, official):
                        inflected = source + suffix
                        yield inflected, (
                            _KIND_PLURAL, order, len(inflected), inflected, (source, ""), source
                        )

        native = build_gated_matcher(rows(), native_lexicon_gate())
        return cls(
            lockable=lockable,
            nfkc_spellings=nfkc_spellings,
            include_plural=include_plural,
            uninflected=uninflected,
            native=native,
            name_boundary=name_boundary,
        )

    def can_serve(
        self,
        *,
        allow_plural_inflection: bool,
        nfkc_spellings: frozenset[str],
        uninflected: frozenset[str],
    ) -> bool:
        if allow_plural_inflection and (
            not self.include_plural
            or (uninflected is not self.uninflected and uninflected != self.uninflected)
        ):
            return False
        if not nfkc_spellings:
            return True
        if (
            nfkc_spellings is self.nfkc_spellings
            or nfkc_spellings == self.nfkc_spellings
        ):
            return True
        return nfkc_spellings <= self.nfkc_spellings

    def _native_nfkc_filter(self, nfkc_spellings: frozenset[str]) -> set[str] | None:
        if (
            nfkc_spellings
            and nfkc_spellings is not self.nfkc_spellings
            and nfkc_spellings != self.nfkc_spellings
        ):
            return set(nfkc_spellings)
        return None

    def _rows_to_spans(
        self,
        rows: Iterable[tuple[int, int, int, str]],
        context_text: str,
        context_offset: int,
        withdrawn: bool,
    ) -> list[TermSpan]:
        lockable = self.lockable
        boundary = self.name_boundary
        if boundary is None:
            if withdrawn:
                return []
        else:
            rows = [
                row
                for row in rows
                if boundary.cuts_longer_name(
                    context_text, context_offset + row[0], context_offset + row[1]
                )
                is withdrawn
            ]
        return [
            TermSpan(
                start=int(start),
                end=int(end),
                source=str(source),
                official=lockable[int(order)][1],
                order=int(order),
            )
            for start, end, order, source in rows
        ]

    def select_spans(
        self,
        text: str,
        context_text: str,
        context_offset: int,
        *,
        allow_plural_inflection: bool = False,
        nfkc_spellings: frozenset[str] = frozenset(),
        withdrawn: bool = False,
    ) -> list[TermSpan]:
        if not text or self.pattern_count == 0:
            return []
        rows = self._native.select_spans(
            text,
            context_text,
            context_offset,
            allow_plural_inflection,
            bool(nfkc_spellings),
            self._native_nfkc_filter(nfkc_spellings),
        )
        return self._rows_to_spans(rows, context_text, context_offset, withdrawn)


_MATCHER_CACHE_LOCK = threading.Lock()
_MATCHER_CACHE_MAXSIZE = 8
# Kept as OrderedDict rather than cachetools.LRUCache because superset lookup
# scans entries in MRU-to-LRU order without mutating LRU recency for non-hits.
_MATCHER_CACHE: OrderedDict[
    tuple[int, frozenset[str], bool, frozenset[str]], TermSpanMatcher
] = OrderedDict()


def _get_or_build_matcher(
    lockable: tuple[tuple[str, tuple[str, str]], ...],
    *,
    allow_plural_inflection: bool,
    nfkc_spellings: frozenset[str],
    uninflected: frozenset[str],
) -> TermSpanMatcher:
    lockable_id = id(lockable)
    exact_key = (lockable_id, nfkc_spellings, allow_plural_inflection, uninflected)
    with _MATCHER_CACHE_LOCK:
        cached = _MATCHER_CACHE.get(exact_key)
        if cached is not None and cached.lockable is lockable:
            _MATCHER_CACHE.move_to_end(exact_key)
            return cached
        # Reuse a superset matcher already compiled for the same lockable tuple
        # (for example, one compiled with plural support serving a non-plural call).
        for key, candidate in reversed(_MATCHER_CACHE.items()):
            if (
                key[0] == lockable_id
                and candidate.lockable is lockable
                and candidate.can_serve(
                    allow_plural_inflection=allow_plural_inflection,
                    nfkc_spellings=nfkc_spellings,
                    uninflected=uninflected,
                )
            ):
                _MATCHER_CACHE.move_to_end(key)
                return candidate

    built = TermSpanMatcher.build(
        lockable,
        nfkc_spellings=nfkc_spellings,
        include_plural=allow_plural_inflection,
        uninflected=uninflected,
    )
    with _MATCHER_CACHE_LOCK:
        _MATCHER_CACHE[exact_key] = built
        _MATCHER_CACHE.move_to_end(exact_key)
        while len(_MATCHER_CACHE) > _MATCHER_CACHE_MAXSIZE:
            _MATCHER_CACHE.popitem(last=False)
    return built


def resolve_matcher(
    lockable: tuple[tuple[str, tuple[str, str]], ...],
    *,
    allow_plural_inflection: bool,
    nfkc_spellings: frozenset[str],
    uninflected: frozenset[str],
    matcher: TermSpanMatcher | None,
) -> TermSpanMatcher:
    if matcher is not None and matcher.can_serve(
        allow_plural_inflection=allow_plural_inflection,
        nfkc_spellings=nfkc_spellings,
        uninflected=uninflected,
    ):
        return matcher
    return _get_or_build_matcher(
        lockable,
        allow_plural_inflection=allow_plural_inflection,
        nfkc_spellings=nfkc_spellings,
        uninflected=uninflected,
    )


def select_term_spans(
    text: str,
    lockable: tuple[tuple[str, tuple[str, str]], ...],
    context_text: str,
    context_offset: int,
    *,
    allow_plural_inflection: bool = False,
    nfkc_spellings: frozenset[str] = frozenset(),
    uninflected: frozenset[str],
    matcher: TermSpanMatcher | None = None,
) -> list[TermSpan]:
    """Return the term spans ``text`` locks, ordered by start position.

    ``context_text`` is the surrounding visible text that ``text`` starts at
    ``context_offset`` in; plain text passes itself with offset 0.

    ``allow_plural_inflection`` is the C1 opt-in, default off: when true, a
    bounded trailing English plural (``s``/``es`` per
    ``_plural_suffix_candidates``) is admitted past the exact-surface match
    for exact English surfaces ending in an ASCII letter, with the suffix
    consumed into the span so restore replaces the inflected form whole.
    It is enabled only by the translation paths that already know the target
    is Chinese; every other caller (public ``lock_terms``, the builder's
    exclusion mining) keeps exact current behavior.

    ``nfkc_spellings`` is the runtime's explicit prepared-text opt-in,
    default empty: it holds admissible spellings, not surfaces. Each lockable
    surface contributes its :func:`spelling_candidates` that appear in the
    set, so the span covers the actual matched text while keeping the raw
    dictionary surface. The runtime supplies only spellings that are
    unambiguous and not excluded, decided on the spelling itself;
    the builder measurement and every other caller stay exact.

    ``matcher`` optionally supplies a pre-compiled :class:`TermSpanMatcher`
    owned by the caller's immutable dictionary snapshot, avoiding repeated
    automaton lookup or construction.
    """
    if not text or not lockable:
        return []
    active = resolve_matcher(
        lockable,
        allow_plural_inflection=allow_plural_inflection,
        nfkc_spellings=nfkc_spellings,
        uninflected=uninflected,
        matcher=matcher,
    )
    return active.select_spans(
        text,
        context_text,
        context_offset,
        allow_plural_inflection=allow_plural_inflection,
        nfkc_spellings=nfkc_spellings,
    )


def exact_lockable_source_records(
    entries: Iterable[TermEntry],
) -> dict[str, tuple[str, str, str]]:
    # Preserve an established surface's primary when derived candidates share
    # it. A derived row never displaces the row the dictionary already had;
    # the model path exposes competing pairs separately.
    sources: dict[str, tuple[str, str, str]] = {}
    for entry in sorted(entries, key=is_derived_name_entry):
        if "\n" in entry.zh or "\n" in entry.en:
            continue
        official = (entry.zh, entry.en, entry.category)
        if entry.zh:
            sources.setdefault(entry.zh, official)
        if entry.en:
            sources.setdefault(entry.en, official)
    return sources


def exact_lockable_sources(
    entries: Iterable[TermEntry],
) -> tuple[tuple[str, tuple[str, str]], ...]:
    """Return the eligible exact dictionary surfaces free text can lock.

    This is the runtime lockable set before case variants and free-text
    exclusions, in runtime order, for the builder's corpus measurement.
    """
    return tuple(
        (source, (official[0], official[1]))
        for source, official in exact_lockable_source_records(entries).items()
        if is_eligible_lockable(source, official)
    )


# Priority is stable across DB row orders. More specific labels win duplicate pairs.
_LABELS = (
    "共鸣者", "武器", "合鸣效果", "鸣潮任务分类", "技能类型", "属性", "游戏专词",
    "鸣潮地点", "声骸", "技能", "加载提示标题", "相机", "游戏道具", "角色/说话人",
    "游戏文献/设定", "探索工具", "外观", "称号", "属性词条", "角色标签", "势力",
    "生物", "界面/活动短语", "玩家常用词",
)
_LABEL_RANK = {label: rank for rank, label in enumerate(_LABELS)}
_CATEGORY_LABELS = {
    "resonator": "共鸣者", "weapon": "武器", "sonata_effect": "合鸣效果",
    "sonata_fetter": "合鸣效果", "element": "属性", "echo": "声骸", "monster": "声骸",
    "lore_tip": "加载提示标题", "camera": "相机", "item": "游戏道具", "lore_item": "游戏道具",
    "speaker": "角色/说话人", "mentioned_npc": "角色/说话人", "exploration_tool": "探索工具",
    "outfit": "外观", "player_title": "称号", "property": "属性词条", "role_tag": "角色标签",
    "influence": "势力", "animal": "生物", "official_phrase": "界面/活动短语",
    "community_expression": "玩家常用词",
    **dict.fromkeys(("location", "area", "geography", "country"), "鸣潮地点"),
    **dict.fromkeys(("lore_doc", "lore_story", "lore_term"), "游戏文献/设定"),
    **dict.fromkeys(("skill", "combat_skill", "resonance_ability", "resonant_chain", "weapon_passive"), "技能"),
}
_GRAMMAR = frozenset(("it", "everyone", "nearby", "talk", "旁边", "交谈", "众人"))


def _term_label(row: TermEntry) -> str:
    if row.category == "core_term":
        path = row.source_file.lower()
        if row.text_key.startswith("QuestType_") or "/questtype/" in path:
            return "鸣潮任务分类"
        if "skilltype.json" in path:
            return "技能类型"
        if "elementinfo.json" in path:
            return "属性"
    return _CATEGORY_LABELS.get(row.category, "游戏专词")


@dataclass(frozen=True, slots=True)
class GlossarySense:
    source: str
    target: str
    category: str
    label: str = ""
    entity_id: str | None = None
    trust_tier: TrustTier | None = None
    uppercase: bool = False
    canonical: str = ""


@dataclass(frozen=True, slots=True)
class GlossaryReference:
    source: str
    zh: str
    en: str
    category: str
    label: str
    entity_id: str | None = None
    trust_tier: TrustTier | None = None


@dataclass(frozen=True, slots=True)
class AtomicFact:
    category: str
    fact_text: str
    anchors: tuple[tuple[str, str], ...]
    keywords: tuple[str, ...]
    priority: int
    subject_zh: str
    subject_en: str


@dataclass(frozen=True, slots=True)
class KnowledgeDomainData:
    skill_owners_zh: Mapping[str, frozenset[str]] = field(default_factory=dict)
    skill_owners_en: Mapping[str, frozenset[str]] = field(default_factory=dict)
    resonator_pronouns: tuple[tuple[str, str, str], ...] = ()
    atomic_facts: tuple[AtomicFact, ...] = ()


@dataclass(frozen=True, slots=True)
class ScanAnalysis:
    references: tuple[GlossaryReference, ...]
    domain_cards: tuple[str, ...] = ()
    forte_note: bool = False


_GENERIC_LOW_SNR_PHRASE_EN = frozenset({
    "dmg", "skill", "defeat", "talk", "hp", "atk", "def", "sta", "dodge",
    "failed", "tutorial", "ascension", "resonance", "remnant", "target",
    "nearby", "location", "state", "status", "quantity", "enter", "exit",
    "confirm", "cancel", "continue", "back", "complete", "completed", "open",
    "close", "obtain", "use", "view", "select", "tap", "hold", "press",
    "start", "end", "next", "previous", "skip", "retry", "quit", "save",
    "load", "delete", "edit", "reset", "clear", "check", "claim", "locked",
    "unlocked", "active", "inactive", "normal", "hard", "easy", "medium",
    "time", "level", "rank", "score", "reward", "rewards", "details", "info",
    "settings", "audio", "video", "graphics", "controls", "language", "help",
    "none", "all", "other", "more", "less", "max", "min", "total", "current",
    "default", "custom", "auto", "manual", "yes", "no", "ok", "apply",
    "attack", "defense", "energy", "shield", "heal", "healing", "buff",
    "debuff", "crit", "bonus", "effect", "effects", "range", "speed", "cost",
    "cooldown", "duration", "stacks", "stack", "charge", "charged", "stance",
    "mode", "phase", "stage", "wave", "waves", "boss", "enemy", "enemies",
    "ally", "allies", "team", "party", "squad", "member", "character",
    "weapon", "item", "items", "material", "materials", "event", "quest",
    "story", "chapter", "act", "scene", "dialogue", "voice", "note", "notes",
    "archive", "record", "report", "map", "area", "zone", "region", "world",
    "city", "town", "village", "camp", "base", "tower", "domain", "challenge",
    "victory", "draw", "success", "error", "warning", "notice", "tip", "tips",
    "guide", "rule", "rules", "point", "points", "limit", "upgrade",
    "building", "build", "clears", "support", "sustain", "burst",
    "focus", "flow", "light", "dark", "frost", "flame", "wind", "thunder",
})
_GENERIC_LOW_SNR_PHRASE_ZH = frozenset({
    "伤害", "共鸣", "技能", "击败", "交谈", "生命", "闪避", "防御", "攻击",
    "挑战失败", "教学", "突破", "耐力", "回音", "目标", "附近", "位置", "状态",
    "数量", "进入", "退出", "确认", "取消", "继续", "返回", "完成", "开启",
    "关闭", "获得", "使用", "查看", "选择", "点击", "长按", "开始", "结束",
    "跳过", "重试", "保存", "删除", "重置", "领取", "详情", "设置", "帮助",
    "全部", "其他", "更多", "当前", "默认", "自动", "手动", "效果", "范围",
    "速度", "消耗", "冷却", "持续", "层数", "阶段", "敌人", "队友", "队伍",
    "角色", "武器", "道具", "材料", "活动", "任务", "剧情", "章节", "对话",
    "语音", "笔记", "档案", "记录", "报告", "地图", "区域", "世界", "挑战",
    "胜利", "失败", "提示", "规则", "点数", "上限", "基础", "高级", "普通",
    "升级", "强化", "探索", "战斗", "回复", "治疗", "护盾", "增益",
})
# Ordinary English/Chinese words that collide with minor game entries or
# real-world / cross-game prose. "encore" and "安可" are handled dynamically
# via resonator presence detection so Encore still matches in WuWa contexts.
_ALWAYS_DROP_ORDINARY_EN = frozenset({
    "guardian", "stream", "host", "unyielding", "parry", "team", "teams",
    "kill", "discipline", "reflection", "myself", "chaos", "play", "archive",
    "veteran", "owner", "mist", "photo", "photos", "camera", "autumn", "beyond",
    "rotation", "place", "them", "removed", "removes", "devours", "devoured",
    "exchanged", "exchanges", "knowing", "triumph", "unbending", "influence",
    "dominance", "physical", "unknown", "trace", "type", "student", "girl",
    "child", "home", "note", "core", "star", "upgrade", "main quest", "main quests",
    "basic attack", "heavy attack", "resonance", "echo", "echoes", "left behind",
    "young woman", "shield", "level", "support", "sustain", "conductor",
    "monday", "master", "tone", "def", "the montelli family",
})
_ALWAYS_DROP_ORDINARY_ZH = frozenset({
    "主角", "学生", "女孩", "孩童", "小孩", "小孩子", "剧本", "照片", "广播",
    "怪物", "研究员", "少女", "女青年", "年轻女性", "极限", "索拉", "摩托",
    "物理", "等级", "未知", "雾气", "印象", "类别", "家", "共鸣", "伤害",
    "技能", "生命", "防御", "核心", "余响", "档案", "观察", "纪律", "护盾",
    "返场", "演出", "剧组", "灯光", "观众", "指挥", "主持", "主持人", "克制",
    "不屈", "初心", "热忱", "余韵", "灯火", "烟火", "旅人", "工匠", "船夫",
    "夜雨", "矿区", "黑市", "账本", "卷宗", "补给", "药房", "香囊", "风铃",
    "轻云", "周一", "医生", "上班族", "米糕", "干花", "人气",
})
_GENERIC_SKILL_GUARD_EN = frozenset({
    "snapshot", "remembrance", "montage", "slow motion", "clip it", "resolution",
    "blueprint", "convergence", "recursion", "decoupling", "boundedness",
    "tempest", "closing remark", "abloom", "first embrace", "lingering scent",
    "variation", "augment", "trance", "shiver", "melody", "rune", "runes",
    "full stop", "overflow", "high noon", "stormfront", "justice calls",
    "take the bait", "duel technique", "second heartbeat", "chambered round",
    "burgeoning", "seedbed", "epiphyte", "twining", "fine snow", "frostedge",
    "foreclaiming", "frostblight", "one, two, three", "flawless",
})
_GENERIC_SKILL_GUARD_ZH = frozenset({
    "抓拍", "铭记", "蒙太奇", "慢镜头", "剪辑", "解算", "蓝图", "归敛",
    "递归", "解耦", "有界", "暴风雨", "致辞", "生花", "初拥", "残香",
    "育种", "温床", "侵占", "缠绕", "细雪", "霜锋", "流响", "符文", "句点",
    "溢彩", "迷离", "颤栗", "午时已至", "暴雨将至", "路见不平", "愿者上钩",
    "决斗技巧", "第二次心跳", "压弹入膛", "天衣无缝", "凝神", "沐光", "驭时",
})
_ANCHOR_REQUIRED_CATEGORIES = frozenset({
    "speaker", "mentioned_npc", "lore_story", "lore_tip", "lore_doc", "item", "lore_item",
    "weapon_passive", "resonant_chain", "skill", "resonance_ability", "official_phrase",
})
_SPEAKER_RIGHT_PARTICLES = frozenset("的了和与在是要有会也都不就说看给让把被向对从")
_FORTE_WORD_RE = re.compile(r"\bforte\b", re.IGNORECASE)
_CONCERT_EN_RE = re.compile(
    r"\b(concert|orchestra|violinist|cellist|pianist|symphony|recital)\b", re.IGNORECASE
)
_ENCORE_CAP_RE = re.compile(r"(?<!solo )(?<!concert )(?<!an )\bEncore\b")
_ENCORE_ZH_EXPLICIT_RE = re.compile(r"(共鸣者安可|安可队|安可主C|安可声骸)")

# Compact high-precision community mechanics/slang cards (WuWa-anchored only).
_COMMUNITY_SLANG_ENTRIES: tuple[tuple[tuple[str, ...], tuple[str, ...], str | None, str | None], ...] = (
    (("海墟",), ("whiwa",), "WhiWa=冥歌海墟(简称海墟)", "海墟=冥歌海墟(Whimpering Wastes)"),
    (("深塔",), ("toa",), "ToA=逆境深塔(简称深塔)", "深塔=逆境深塔(Tower of Adversity / ToA)"),
    (("中塔",), ("middle toa", "middle tower of adversity", "hazard tower"), "middle ToA=逆境深塔中塔", "中塔=Hazard Tower / middle Tower of Adversity (middle ToA)"),
    (("全息6",), ("difficulty vi tactical hologram", "tactical hologram difficulty vi", "hologram 6"), "Difficulty VI Tactical Hologram=全息战略·难度VI(全息6)", "全息6=Difficulty VI Tactical Hologram"),
    (("轻云套", "轻云五件套"), (), None, "轻云套=轻云出月(Moonlit Clouds)"),
    (("合轴",), ("quickswap",), "quickswap=合轴/速切", "合轴=quickswap"),
    (("脱手",), ("off-field",), "off-field=脱手/后台", "脱手=off-field"),
    (("0+1",), ("s0r1",), "S0R1=0+1(0链+专武)", "0+1=S0R1 (0 Sequences + R1 signature)"),
    (("2+1",), ("s2r1",), "S2R1=2+1(2链+专武)", "2+1=S2R1 (2 Sequences + R1 signature)"),
    (("专武",), ("signature weapon",), "signature weapon=专武", "专武=signature weapon"),
    (("小保底", "大保底", "歪了", "歪掉"), ("50/50", "guaranteed pity"), "50/50=小保底; guaranteed pity=大保底", "小保底=50/50; 大保底=guaranteed pity; 歪=lose 50/50"),
    (("大攻击",), ("atk%",), "ATK%=大攻击(百分比攻击)", "大攻击=ATK%"),
    (("小攻击",), ("flat atk",), "Flat ATK=小攻击(固定攻击)", "小攻击=Flat ATK"),
    (("小防御",), ("flat def",), "Flat DEF=小防御(固定防御)", "小防御=Flat DEF"),
    (("小生命",), ("flat hp",), "Flat HP=小生命(固定生命)", "小生命=Flat HP"),
    (("双暴", "双爆"), ("cr/cd",), "CR/CD=双暴(暴击/暴伤)", "双暴=Crit Rate / Crit DMG (CR/CD)"),
    (("43311", "44111"), ("4-3-3-1-1", "4-4-1-1-1"), "4-3-3-1-1=43311声骸配装", "43311/44111=4-3-3-1-1 / 4-4-1-1-1 Echo Cost setup"),
    (("打满协奏", "协奏", "满协奏"), ("concerto",), "Concerto=协奏能量", "协奏=Concerto Energy"),
    (("变奏入场", "变奏"), ("intro skill",), "Intro Skill=变奏技能", "变奏/变奏入场=Intro Skill / Intro entry"),
    (("延奏",), ("outro skill",), "Outro Skill=延奏技能", "延奏=Outro Skill"),
    (("共鸣模态",), ("resonance mode",), "Resonance Mode=共鸣模态", "共鸣模态=Resonance Mode"),
    (("偏谐",), ("off-tune",), "Off-Tune=偏谐", "偏谐=Off-Tune"),
    (("主C", "副C"), (), None, "主C=Main DPS; 副C=Sub-DPS"),
    (("吃满拐",), (), None, "吃满拐=receive full team buffs"),
    (("手部乘区",), (), None, "手部乘区=mechanical skill / execution"),
    (("波片",), ("waveplates", "waveplate"), "Waveplates=结晶波片", "波片=Waveplates"),
    (("共鸣链",), ("sequences",), "Sequences=共鸣链", "共鸣链=Resonance Chain / Sequences"),
)
_SLANG_EN_PATTERNS: tuple[tuple[tuple[re.Pattern[str] | str, ...], str | None], ...] = tuple(
    (
        tuple(
            re.compile(rf"\b{re.escape(trigger)}\b")
            if trigger.replace("-", "").replace(" ", "").isalnum()
            else trigger
            for trigger in en_trigs
        ),
        note_ez,
    )
    for _zh_trigs, en_trigs, note_ez, _note_ze in _COMMUNITY_SLANG_ENTRIES
)
_SLANG_ZH_TRIGGERS: tuple[tuple[tuple[str, ...], str | None], ...] = tuple(
    (tuple(fold_hant(t) for t in zh_trigs), note_ze)
    for zh_trigs, _en_trigs, _note_ez, note_ze in _COMMUNITY_SLANG_ENTRIES
)


def _strip_corner_brackets(text: str) -> str:
    stripped = text.strip()
    if stripped.startswith("【") and stripped.endswith("】") and len(stripped) > 2:
        return stripped[1:-1].strip()
    return stripped


def _apostrophes(text: str) -> str:
    return text.replace("’", "'").replace("‘", "'")


def _source_spans(raw: str, nfkc: str, *, casefold: bool) -> list[tuple[int, int]]:
    """Project each folded scalar back to its contributing source interval."""
    # NFKD(raw) and NFD(NFKC(raw)) have the same components. Canonical
    # reordering is stable for equal components, so consume each in source
    # order. This also handles composition across starters (Hangul Jamo).
    origins: dict[str, deque[int]] = defaultdict(deque)
    for index, char in enumerate(raw):
        for part in unicodedata.normalize("NFKD", char):
            origins[part].append(index)

    spans = []
    for char in nfkc:
        indices = [origins[part].popleft() for part in unicodedata.normalize("NFD", char)]
        span = min(indices), max(indices) + 1
        spans.extend([span] * (len(char.casefold()) if casefold else 1))
    return spans


_NFKC_1TO1_CHARS: set[str] = {chr(cp) for cp in range(128)}
_NFKC_NON_1TO1_CHARS: set[str] = set()
_NFKC_CHAR_CACHE_MAX = 16384


def _is_nfkc_1to1_line(line: str) -> bool:
    """Whether every char in ``line`` has a 1-scalar starter NFKD (strict 1:1 when lengths match)."""
    chars = set(line)
    if chars <= _NFKC_1TO1_CHARS:
        return True
    if not chars.isdisjoint(_NFKC_NON_1TO1_CHARS):
        return False
    for ch in chars - _NFKC_1TO1_CHARS:
        kd = unicodedata.normalize("NFKD", ch)
        if len(kd) == 1 and unicodedata.combining(kd) == 0:
            if len(_NFKC_1TO1_CHARS) < _NFKC_CHAR_CACHE_MAX:
                _NFKC_1TO1_CHARS.add(ch)
        else:
            if len(_NFKC_NON_1TO1_CHARS) < _NFKC_CHAR_CACHE_MAX:
                _NFKC_NON_1TO1_CHARS.add(ch)
            return False
    return True


def _project_hits(
    raw: str, nfkc: str, hits: Sequence[tuple[int, int, int]], *, casefold: bool,
) -> Iterator[tuple[int, int]]:
    """Project ordered native hits one matching line at a time, even within a group."""
    # LF survives normalization, blocks composition and cannot occur in a key.
    base = folded = index = 0
    for line, composed in zip(raw.split("\n"), nfkc.split("\n"), strict=True):
        width = len(composed.casefold()) if casefold else len(composed)
        limit = folded + width
        if hits[index][0] < limit:
            # Equal lengths alone can hide simultaneous composition and expansion.
            # When every char has a 1-scalar starter NFKD and lengths match,
            # no composition, reordering, or expansion occurred -> strict 1:1.
            spans = None
            if line != composed or width != len(line):
                if not (len(line) == len(composed) == width and _is_nfkc_1to1_line(line)):
                    spans = _source_spans(line, composed, casefold=casefold)
            while hits[index][0] < limit:
                start, end, _ = hits[index]
                if spans is None:
                    yield base + start - folded, base + end - folded
                else:
                    matched = spans[start - folded:end - folded]
                    yield base + min(a for a, _ in matched), base + max(b for _, b in matched)
                index += 1
                if index == len(hits):
                    return
        base += len(line) + 1
        folded = limit + 1


class UnifiedLexiconScanner:
    """Two directional automata built once per validated dictionary/KB pair."""

    def __init__(
        self,
        entries: Sequence[TermEntry],
        traditional: Sequence[tuple[int, str, str]],
        exclusions: frozenset[str],
        knowledge: Iterable[tuple[bool, GlossarySense]] = (),
        *,
        lowercase_pairs: frozenset[tuple[str, str]] = frozenset(),
        name_boundary: NameBoundary | None = None,
        domain_data: KnowledgeDomainData | None = None,
    ) -> None:
        excluded_en = {s.casefold() for s in exclusions}
        tables: tuple[dict[str, dict[str, GlossarySense]], ...] = ({}, {})
        knowledge_items = tuple(knowledge)
        domain = domain_data or KnowledgeDomainData()

        self._name_boundary = name_boundary
        self._skill_owners_zh = domain.skill_owners_zh
        self._skill_owners_en = domain.skill_owners_en
        self._atomic_facts = domain.atomic_facts

        # Canonical non-speaker maps from dictionary, knowledge entities, and
        # atomic fact anchors eliminate conflicting speaker variants at build time.
        canonical_en_to_zh: dict[str, set[str]] = defaultdict(set)
        canonical_zh_to_en: dict[str, set[str]] = defaultdict(set)
        for row in entries:
            if row.category == "speaker":
                continue
            szh, sen = _strip_corner_brackets(row.zh), _strip_corner_brackets(row.en)
            if szh and sen:
                canonical_en_to_zh[sen.casefold()].add(fold_hant(szh))
                canonical_zh_to_en[fold_hant(szh)].add(sen.casefold())
        for english, sense in knowledge_items:
            if sense.category in ("speaker", "mentioned_npc"):
                continue
            if english:
                sen = _strip_corner_brackets(sense.canonical or sense.source)
                szh = _strip_corner_brackets(sense.target)
            else:
                szh = _strip_corner_brackets(sense.canonical or sense.source)
                sen = _strip_corner_brackets(sense.target)
            if szh and sen:
                canonical_en_to_zh[sen.casefold()].add(fold_hant(szh))
                canonical_zh_to_en[fold_hant(szh)].add(sen.casefold())
        for fact in domain.atomic_facts:
            if fact.subject_zh and fact.subject_en:
                canonical_en_to_zh[fact.subject_en.casefold()].add(fold_hant(fact.subject_zh))
                canonical_zh_to_en[fold_hant(fact.subject_zh)].add(fact.subject_en.casefold())
            for azh, aen in fact.anchors:
                if azh and aen:
                    canonical_en_to_zh[aen.casefold()].add(fold_hant(azh))
                    canonical_zh_to_en[fold_hant(azh)].add(aen.casefold())

        # Resonator metadata for strict presence checks and compact pronoun cards.
        resonator_pairs: dict[str, tuple[str, str]] = {}
        for row in entries:
            if row.category == "resonator" and row.zh and row.en:
                resonator_pairs.setdefault(fold_hant(row.zh), (row.zh, row.en))
        self._resonator_pronouns: dict[str, tuple[str, str, str]] = {}
        for rzh, ren, pron in domain.resonator_pronouns:
            if rzh and ren:
                resonator_pairs.setdefault(fold_hant(rzh), (rzh, ren))
                if pron:
                    self._resonator_pronouns[fold_hant(rzh)] = (rzh, ren, pron)
        self._resonators: tuple[tuple[str, str, re.Pattern[str] | None], ...] = tuple(
            (
                rzh,
                ren,
                re.compile(rf"\b{re.escape(ren)}\b") if ren and len(ren) >= 3 and ren.casefold() != "encore" else None,
            )
            for rzh, ren in sorted(resonator_pairs.values())
        )
        self._resonator_en_by_zh_folded: dict[str, str] = {
            fold_hant(rzh): ren.casefold() for rzh, ren, _pat in self._resonators if ren
        }

        def _is_speaker_conflict(zh_val: str, en_val: str) -> bool:
            zh_f = fold_hant(zh_val)
            en_c = en_val.casefold()
            canon_zhs = canonical_en_to_zh.get(en_c)
            if canon_zhs and zh_f not in canon_zhs:
                return True
            canon_ens = canonical_zh_to_en.get(zh_f)
            if canon_ens and en_c not in canon_ens:
                return True
            return False

        def add(english: bool, sense: GlossarySense, *, single: bool = False) -> None:
            surface = _strip_corner_brackets(_apostrophes(unicodedata.normalize("NFKC", sense.source)))
            target = _strip_corner_brackets(sense.target)
            canonical = _strip_corner_brackets(sense.canonical) if sense.canonical else ""
            if not target or any(c in surface or c in target for c in "\r\n"):
                return
            if len(surface) < 2 and not (single and surface and is_cjk_character(surface)):
                return
            if english and not any(c.isalpha() for c in surface):
                return
            key = surface.casefold() if english else fold_hant(surface)
            if key in _GRAMMAR:
                return
            if english and key in _ALWAYS_DROP_ORDINARY_EN:
                return
            if not english and key in _ALWAYS_DROP_ORDINARY_ZH:
                return
            if sense.category in ("lore_doc", "lore_story", "lore_tip") and (
                (english and len(surface.split()) == 1) or (not english and len(surface) <= 2)
            ):
                return
            zh_val = target if english else (canonical or surface)
            en_val = (canonical or surface) if english else target
            if sense.category == "official_phrase" and (
                en_val.casefold() in _GENERIC_LOW_SNR_PHRASE_EN
                or fold_hant(zh_val) in _GENERIC_LOW_SNR_PHRASE_ZH
            ):
                return
            if sense.category in ("speaker", "mentioned_npc") and _is_speaker_conflict(zh_val, en_val):
                return
            if (zh_val, en_val) in lowercase_pairs and (
                len(en_val.split()) == 1 or sense.category in ("speaker", "mentioned_npc")
            ):
                return
            if sense.category in ("speaker", "item", "lore_item", "official_phrase"):
                if (key in excluded_en if english else surface in exclusions or key in exclusions):
                    return
            table = tables[english]
            if sense.category == "camera" and key not in table:
                return
            bucket = table.setdefault(key, {})
            if sense.category == "official_phrase" and bucket:
                if next(iter(bucket.values())).category != "official_phrase":
                    return
            label = sense.label or _CATEGORY_LABELS.get(sense.category, "游戏专词")
            target_key = target.casefold() if target.isascii() else fold_hant(target)
            old = bucket.get(target_key)
            if old is None or _LABEL_RANK[label] < _LABEL_RANK[old.label]:
                bucket[target_key] = replace(
                    sense, source=surface, target=target, canonical=canonical, label=label,
                    uppercase=sense.uppercase and (old is None or old.uppercase),
                )

        categories: dict[str, set[str]] = {}
        by_id = {row.id: row for row in entries}
        for row in entries:
            label = _term_label(row)
            add(False, GlossarySense(row.zh, row.en, row.category, label, canonical=row.zh), single=row.category == "resonator")
            add(True, GlossarySense(row.en, row.zh, row.category, label, canonical=row.en))
            categories.setdefault(_strip_corner_brackets(row.en), set()).add(row.category)
        for term_id, hant, _ in traditional:
            owner = by_id.get(term_id)
            if owner is None:
                continue
            add(False, GlossarySense(
                hant, owner.en, owner.category, _term_label(owner), canonical=owner.zh,
            ), single=owner.category == "resonator")
        for name, cats in categories.items():
            if not admits_number_inflection(cats):
                continue
            key = _apostrophes(unicodedata.normalize("NFKC", name)).strip().casefold()
            if key in tables[1]:
                for plural in plural_forms(name):
                    if plural.casefold() != key:
                        for base in tuple(tables[1][key].values()):
                            add(True, replace(base, source=plural))
        # The reader emits entities and aliases before camera senses and gap fillers.
        for english, sense in knowledge_items:
            add(english, sense, single=not english and sense.category == "resonator")

        # When a surface carries any canonical non-speaker sense, drop speaker/NPC senses.
        for table in tables:
            for key, bucket in list(table.items()):
                if any(s.category not in ("speaker", "mentioned_npc") for s in bucket.values()):
                    for tkey in [k for k, v in bucket.items() if v.category in ("speaker", "mentioned_npc")]:
                        del bucket[tkey]
                if not bucket:
                    del table[key]

        # Equal-length overlaps use pattern order in the native selector.
        # Sort by folded spelling, independently of SQLite insertion order.
        self._scanners: list[TermScanner] = []
        self._senses: list[list[tuple[GlossarySense, ...]]] = []
        for table in tables:
            keys = sorted(table)
            self._scanners.append(TermScanner(keys))
            self._senses.append([
                tuple(sorted(table[key].values(), key=lambda s: (_LABEL_RANK[s.label], s.target)))
                for key in keys
            ])

    def _present_resonators(self, text: str) -> tuple[frozenset[str], frozenset[str]]:
        """Detect explicitly present resonators, guarding single-char names and Encore."""
        folded = fold_hant(text)
        present_zh: set[str] = set()
        present_en: set[str] = set()
        for rzh, ren, en_pat in self._resonators:
            hit = False
            if en_pat is not None and en_pat.search(text):
                hit = True
            elif ren and ren.casefold() == "encore":
                if _ENCORE_CAP_RE.search(text) and not _CONCERT_EN_RE.search(text):
                    hit = True
            if not hit and rzh:
                if len(rzh) == 1 and is_cjk_character(rzh):
                    if any(
                        marker in text
                        for marker in (
                            f"岁主「{rzh}」", f"岁主『{rzh}』", f"共鸣者{rzh}",
                            f"{rzh}（{ren}）", f"{rzh}({ren})",
                        )
                    ):
                        hit = True
                    else:
                        f_char = fold_hant(rzh)
                        pos = folded.find(f_char)
                        while pos != -1:
                            if classify_single_character_mention(text, pos, pos + 1) == SINGLE_CHAR_NAME_MENTION:
                                hit = True
                                break
                            pos = folded.find(f_char, pos + 1)
                elif rzh == "安可":
                    if "返场安可" in text or "音乐厅" in text or "弦乐" in text:
                        hit = bool(_ENCORE_ZH_EXPLICIT_RE.search(text))
                    else:
                        hit = fold_hant(rzh) in folded
                else:
                    hit = fold_hant(rzh) in folded
            if hit:
                present_zh.add(fold_hant(rzh))
                if ren:
                    present_en.add(ren.casefold())
        return frozenset(present_zh), frozenset(present_en)

    def _build_domain_cards(
        self,
        text: str,
        *,
        to_chinese: bool,
        has_wuwa_anchor: bool,
        present_res_zh: frozenset[str],
        present_res_en: frozenset[str],
    ) -> tuple[str, ...]:
        if not has_wuwa_anchor:
            return ()
        cards: list[str] = []
        seen: set[str] = set()
        folded_src = fold_hant(text)
        lower_src = text.casefold()

        # 1. Compact resonator pronouns for explicitly present resonators.
        pron_items: list[str] = []
        for rzh in sorted(present_res_zh):
            info = self._resonator_pronouns.get(rzh)
            if info:
                zh, en, pron = info
                short_p = "she" if "she" in pron else ("he" if "he" in pron else pron)
                pron_items.append(f"{en}/{zh}({short_p})")
        if pron_items:
            cards.append("Pronouns: " + ", ".join(pron_items))

        # 2. Validated kb_atomic_facts strictly for explicitly present characters.
        for fact in self._atomic_facts:
            szh, sen = fact.subject_zh, fact.subject_en
            cat = fact.category
            if cat in ("combat_branch", "combat_mechanic"):
                if fold_hant(szh) not in present_res_zh and sen.casefold() not in present_res_en:
                    continue
                if fact.keywords and not any(
                    (k.casefold() in lower_src if k.isascii() else fold_hant(k) in folded_src)
                    for k in fact.keywords
                ):
                    continue
            elif cat == "favor_address":
                if "职称" in fact.fact_text:
                    subj_ok = fold_hant(szh) in present_res_zh or (
                        bool(sen) and bool(re.search(rf"\b{re.escape(sen)}\b", text))
                    )
                    title_ok = any(
                        (k.casefold() in lower_src if k.isascii() else fold_hant(k) in folded_src)
                        for k in fact.keywords
                    )
                    if not (subj_ok and title_ok):
                        continue
                else:
                    if not all(
                        (bool(azh) and fold_hant(azh) in folded_src)
                        or (bool(aen) and bool(re.search(rf"\b{re.escape(aen)}\b", text, re.IGNORECASE)))
                        for azh, aen in fact.anchors
                    ):
                        continue
            if fact.fact_text not in seen:
                seen.add(fact.fact_text)
                cards.append(fact.fact_text)

        # 3. High-precision community mechanics/slang abbreviations (only triggered terms).
        slang_lines: list[str] = []
        if to_chinese:
            for patterns, note_ez in _SLANG_EN_PATTERNS:
                if note_ez and note_ez not in seen and any(
                    (pat.search(lower_src) is not None if isinstance(pat, re.Pattern) else pat in lower_src)
                    for pat in patterns
                ):
                    seen.add(note_ez)
                    slang_lines.append(note_ez)
        else:
            for triggers, note_ze in _SLANG_ZH_TRIGGERS:
                if note_ze and note_ze not in seen and any(t in folded_src for t in triggers):
                    seen.add(note_ze)
                    slang_lines.append(note_ze)
        if slang_lines:
            cards.append("Terms/Slang: " + "; ".join(slang_lines))

        return tuple(cards)

    def scan(self, text: str, *, to_chinese: bool) -> tuple[GlossaryReference, ...]:
        return self.scan_groups((text,), to_chinese=to_chinese)[0]

    def analyze(self, text: str, *, to_chinese: bool) -> ScanAnalysis:
        grouped, analysis = self.analyze_groups((text,), to_chinese=to_chinese, document_text=text)
        return ScanAnalysis(
            references=grouped[0],
            domain_cards=analysis.domain_cards,
            forte_note=analysis.forte_note,
        )

    def scan_groups(
        self, groups: Sequence[str], *, to_chinese: bool,
    ) -> tuple[tuple[GlossaryReference, ...], ...]:
        grouped, _ = self.analyze_groups(groups, to_chinese=to_chinese)
        return grouped

    def analyze_groups(
        self,
        groups: Sequence[str],
        *,
        to_chinese: bool,
        document_text: str | None = None,
    ) -> tuple[tuple[tuple[GlossaryReference, ...], ...], ScanAnalysis]:
        """Scan once per group with A1+ denoising, zero truncation, and domain cards."""
        if not groups:
            return (), ScanAnalysis(())
        # Lexicon entries cannot contain newlines. The separator prevents
        # matches across units and preserves word boundaries at both edges.
        raw = _apostrophes("\n".join(groups))
        doc_scope = raw if document_text is None else _apostrophes(document_text)
        present_res_zh, present_res_en = self._present_resonators(doc_scope)

        starts = [0]
        for group in groups[:-1]:
            starts.append(starts[-1] + len(group) + 1)
        nfkc = unicodedata.normalize("NFKC", raw)
        normalized = nfkc.casefold() if to_chinese else fold_hant(nfkc)
        hits = self._scanners[to_chinese].scan_and_select(normalized)
        projection = None
        if hits and (nfkc != raw or len(normalized) != len(nfkc)):
            if not (len(raw) == len(nfkc) == len(normalized) and _is_nfkc_1to1_line(raw)):
                projection = _project_hits(raw, nfkc, hits, casefold=to_chinese)
        seen: set[tuple[int, int]] = set()
        raw_groups: list[list[GlossaryReference]] = [[] for _ in groups]
        for start, end, idx in hits:
            offset, stop = (start, end) if projection is None else next(projection)
            group_index = bisect_right(starts, offset) - 1
            if (group_index, idx) in seen:
                continue
            source = raw[offset:stop]
            if to_chinese:
                neighbors = normalized[max(0, start - 1):start] + normalized[end:end + 1]
                if any(ch.isascii() and ch.isalnum() for ch in neighbors):
                    continue
                # Drop all-lowercase English ordinary-word collisions.
                if source.islower():
                    continue
                norm_s = source.casefold()
                if norm_s == "encore" and "encore" not in present_res_en:
                    continue
            else:
                group_start = starts[group_index]
                group_text = groups[group_index]
                local_start = offset - group_start
                local_end = stop - group_start
                norm_s = fold_hant(source)
                if norm_s == "安可" and "安可" not in present_res_zh:
                    continue
                # Strict single-char CJK filter (eliminates 心 -> Hsin false recall).
                if len(source) == 1 and is_cjk_character(source):
                    if (
                        norm_s not in present_res_zh
                        and classify_single_character_mention(group_text, local_start, local_end)
                        != SINGLE_CHAR_NAME_MENTION
                    ):
                        continue
                # 2-char CJK name-boundary filter.
                if (
                    len(source) == 2
                    and self._name_boundary is not None
                    and all(is_cjk_character(c) for c in source)
                    and self._name_boundary.cuts_longer_name(group_text, local_start, local_end)
                ):
                    continue

            choices: list[GlossarySense] = []
            for s in self._senses[to_chinese][idx]:
                if s.uppercase and not source.isupper():
                    continue
                if to_chinese and s.category == "official_phrase" and not source[0].isupper():
                    continue
                # Drop speaker/NPC substring when glued to a continuing CJK word.
                if not to_chinese and s.category in ("speaker", "mentioned_npc"):
                    group_start = starts[group_index]
                    group_text = groups[group_index]
                    local_end = stop - group_start
                    if (
                        local_end < len(group_text)
                        and is_cjk_character(group_text[local_end])
                        and group_text[local_end] not in _SPEAKER_RIGHT_PARTICLES
                    ):
                        continue
                # Guard generic single-word/common skills behind explicit owner presence.
                if s.category in ("skill", "combat_skill"):
                    if to_chinese and norm_s in _GENERIC_SKILL_GUARD_EN:
                        if not (self._skill_owners_en.get(norm_s, frozenset()) & present_res_en):
                            continue
                    elif not to_chinese and norm_s in _GENERIC_SKILL_GUARD_ZH:
                        if not (self._skill_owners_zh.get(norm_s, frozenset()) & present_res_zh):
                            continue
                choices.append(s)

            if choices:
                seen.add((group_index, idx))
                display = choices[0].source if to_chinese else source
                for sense in choices[:3]:
                    canonical = sense.canonical or display
                    zh, en = (sense.target, canonical) if to_chinese else (canonical, sense.target)
                    raw_groups[group_index].append(GlossaryReference(
                        display, zh, en, sense.category, sense.label, sense.entity_id, sense.trust_tier,
                    ))

        has_wuwa_anchor = any(
            ref.category not in _ANCHOR_REQUIRED_CATEGORIES
            for group_refs in raw_groups
            for ref in group_refs
        )
        filtered_groups: list[tuple[GlossaryReference, ...]] = []
        combined: list[GlossaryReference] = []
        seen_combined: set[tuple[str, str]] = set()
        for group_refs in raw_groups:
            kept: list[GlossaryReference] = []
            seen_group: set[tuple[str, str]] = set()
            for ref in group_refs:
                if not has_wuwa_anchor and ref.category in _ANCHOR_REQUIRED_CATEGORIES:
                    continue
                pair_key = (ref.source, ref.zh if to_chinese else ref.en)
                if pair_key in seen_group:
                    continue
                seen_group.add(pair_key)
                kept.append(ref)
                if pair_key not in seen_combined:
                    seen_combined.add(pair_key)
                    combined.append(ref)
            filtered_groups.append(tuple(kept))

        domain_cards = self._build_domain_cards(
            doc_scope,
            to_chinese=to_chinese,
            has_wuwa_anchor=has_wuwa_anchor,
            present_res_zh=present_res_zh,
            present_res_en=present_res_en,
        )
        forte_note = bool(
            to_chinese and has_wuwa_anchor and _FORTE_WORD_RE.search(doc_scope)
        )
        return tuple(filtered_groups), ScanAnalysis(
            references=tuple(combined),
            domain_cards=domain_cards,
            forte_note=forte_note,
        )
