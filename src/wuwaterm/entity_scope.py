"""Document- and occurrence-scoped entity evidence for one translation request.

Two failures motivate this module, and they pull in opposite directions.

A name that also belongs to another work (``Lucy`` exists in both Wuthering
Waves and Zenless Zone Zero) must not drag Wuthering Waves dossier facts into a
document about the other game. But the same name inside a real Wuthering Waves
document must keep its dossier even when the domain marker sits in a different
paragraph. The resolution is three separated layers:

* **entity** -- which official record a surface names,
* **surface form** -- how distinctive that spelling is (``莫宁`` and ``Lucy``
  collide with other games and ordinary English; ``爱弥斯`` or
  ``Xeno-Domain Hacking`` do not),
* **context scope** -- where in the document the evidence holds.

A distinctive official surface qualifies on its own. A colliding one qualifies
only from document-level evidence: a non-self distinctive Wuwa anchor anywhere
in the document, an explicit work declaration, or a user-confirmed term -- and
never inside a chapter that has switched to another work. A name can never
prove its own document is Wuthering Waves, so a bare ``Lucy`` proves nothing.

The second failure is the near name: an unrecorded proper name (``Lucielle``)
that is one or two edits from an official entity (``Lucilla``). Injecting the
official dossier there invites the model to substitute the known character.
:class:`NearNameGuard` therefore blocks those official entity ids from soft
reference/archive injection, and after generation reports (never rewrites) an
answer that produced the official rendering even though the source never named
it. Not knowing is allowed; usurping is not.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from enum import Enum
import re
import unicodedata

from .cjk_span import is_ordinary_cjk_word
from .domain_knowledge import HOMOGRAPH_ENGLISH_WORDS, has_query_domain_context

# --- surface classification ------------------------------------------------


class SurfaceScope(str, Enum):
    """How much a surface can prove by itself.

    ``DISTINCTIVE`` is a surface a reader would attribute to one work: a
    multi-word title, a coined Latin word, a long CJK name. ``COLLIDING`` is a
    surface other works and ordinary language also use: a common English word
    or given name, a short (<= 2 CJK scalars) Chinese name. The split is
    deliberately conservative: an unknown single Latin token is treated as
    colliding until the document says otherwise, because a wrong
    ``DISTINCTIVE`` injects a foreign dossier while a wrong ``COLLIDING`` only
    withholds one.
    """

    DISTINCTIVE = "distinctive"
    COLLIDING = "colliding"


_CJK_RE = re.compile(r"[\u3400-\u9fff]")
_LATIN_TOKEN_RE = re.compile(r"[A-Za-z][A-Za-z'’\-]*")
_SHORT_CJK_SURFACE = 2
# Common English given names, generic language knowledge rather than any
# game's roster: a single capitalized token that is also a common first name
# is exactly the shape that collides across works (Lucy, Anna, Rebecca).
_COMMON_ENGLISH_GIVEN_NAMES: frozenset[str] = frozenset(
    {
        "adam", "alex", "alice", "amber", "amy", "anna", "anne", "anthony",
        "arthur", "ashley", "ava", "bella", "ben", "brian", "carol", "catherine",
        "charlie", "charlotte", "chloe", "chris", "claire", "daniel", "david",
        "diana", "diego", "dylan", "edward", "ella", "emily", "emma", "eric",
        "ethan", "eva", "frank", "gabriel", "george", "grace", "hannah", "harry",
        "helen", "henry", "hope", "jack", "james", "jane", "jason", "jessica",
        "john", "julia", "kate", "kevin", "laura", "leo", "lily", "lucas",
        "lucy", "luke", "maria", "mark", "mary", "maya", "mia", "michael",
        "nina", "noah", "oliver", "olivia", "oscar", "paul", "peter", "rachel",
        "rebecca", "rose", "ryan", "sadie", "sam", "sarah", "sophia", "stella",
        "thomas", "victor", "victoria", "william", "zoe",
    }
)


def classify_surface(surface: str) -> SurfaceScope:
    """Classify one surface form as distinctive or collision-prone.

    Generic rules only -- script, length, word count, and the shared ordinary
    word lexicons -- so a new character or item is classified without being
    listed anywhere.
    """
    text = unicodedata.normalize("NFKC", surface).strip()
    if not text:
        return SurfaceScope.COLLIDING
    if _CJK_RE.search(text):
        cjk_chars = sum(1 for char in text if _CJK_RE.match(char))
        if cjk_chars <= _SHORT_CJK_SURFACE:
            return SurfaceScope.COLLIDING
        if is_ordinary_cjk_word(text):
            return SurfaceScope.COLLIDING
        return SurfaceScope.DISTINCTIVE
    tokens = _LATIN_TOKEN_RE.findall(text)
    if len(tokens) >= 2:
        return SurfaceScope.DISTINCTIVE
    token = tokens[0] if tokens else text
    folded = token.casefold()
    if (
        folded in HOMOGRAPH_ENGLISH_WORDS
        or folded in _COMMON_ENGLISH_GIVEN_NAMES
        or len(token) <= 3
    ):
        return SurfaceScope.COLLIDING
    return SurfaceScope.DISTINCTIVE


def _name_key(value: str) -> str:
    """Casefolded alphanumeric key; punctuation and spacing never matter."""
    folded = unicodedata.normalize("NFKC", value).casefold()
    return "".join(char for char in folded if char.isalnum())


# --- work declarations and chapter state -----------------------------------

WUWA_WORK = "wuwa"

# Other works named in a document. Only the works a player can switch to in one
# text matter; the list is generic product knowledge, not a Wuwa roster.
_WORK_PATTERNS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("wuwa", (r"wuthering\s+waves", r"鸣潮", r"\bwuwa\b")),
    ("zzz", (r"zenless\s+zone\s+zero", r"绝区零")),
    (
        "star_rail",
        (r"honkai:?\s*star\s*rail", r"崩坏[：:]\s*星穹铁道", r"崩铁", r"星穹铁道"),
    ),
    ("genshin", (r"genshin\s+impact", r"原神")),
    ("honkai_impact", (r"honkai\s+impact", r"崩坏3", r"崩坏三")),
    ("lol", (r"league\s+of\s+legends", r"英雄联盟")),
    ("arknights", (r"arknights", r"明日方舟")),
    ("azur_lane", (r"azur\s+lane", r"碧蓝航线")),
    ("pgr", (r"punishing:?\s*gray\s*raven", r"战双帕弥什", r"战双")),
    ("blue_archive", (r"blue\s+archive", r"蔚蓝档案", r"碧蓝档案")),
    ("nikke", (r"nikke", r"胜利女神")),
)
# Short abbreviations are matched case-sensitively: ``lol`` is ordinary prose,
# ``LoL`` is the game.
_WORK_ABBREVIATIONS: tuple[tuple[str, str], ...] = (
    ("zzz", "ZZZ"),
    ("star_rail", "HSR"),
    ("lol", "LoL"),
)
_WORK_PATTERN_RES: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (work, re.compile(pattern, re.IGNORECASE))
    for work, patterns in _WORK_PATTERNS
    for pattern in patterns
) + tuple(
    (work, re.compile(rf"(?<![A-Za-z]){re.escape(abbr)}(?![A-Za-z])"))
    for work, abbr in _WORK_ABBREVIATIONS
)


def _paragraph_spans(text: str) -> tuple[tuple[int, int], ...]:
    spans: list[tuple[int, int]] = []
    start = 0
    for match in re.finditer(r"\n[ \t]*\n", text):
        if text[start : match.start()].strip():
            spans.append((start, match.start()))
        start = match.end()
    if text[start:].strip():
        spans.append((start, len(text)))
    return tuple(spans)


def declared_works(text: str) -> frozenset[str]:
    """Works a text names explicitly (``Wuthering Waves``, ``ZZZ``, ``原神``)."""
    return frozenset(
        work for work, pattern in _WORK_PATTERN_RES if pattern.search(text) is not None
    )


@dataclass(frozen=True)
class ChapterWorkState:
    """The work the document is talking about at one paragraph span."""

    start: int
    end: int
    declared: frozenset[str]
    active: str | None


def chapter_work_states(text: str) -> tuple[ChapterWorkState, ...]:
    """Running work context per paragraph, in reading order.

    A paragraph that names another work switches the context for itself and
    every later paragraph until a Wuthering Waves declaration switches it
    back. A paragraph naming several works keeps the other work active:
    ambiguity must not unlock a Wuwa dossier.
    """
    states: list[ChapterWorkState] = []
    active: str | None = None
    for start, end in _paragraph_spans(text):
        declared = declared_works(text[start:end])
        if declared:
            others = declared - {WUWA_WORK}
            active = sorted(others)[0] if others else WUWA_WORK
        states.append(
            ChapterWorkState(start=start, end=end, declared=declared, active=active)
        )
    return tuple(states)


def active_work_at(
    text: str, position: int, states: Sequence[ChapterWorkState] | None = None
) -> str | None:
    """Work context at ``position`` (the paragraph containing it)."""
    current = chapter_work_states(text) if states is None else states
    for state in current:
        if state.start <= position < state.end:
            return state.active
    return current[-1].active if current else None


# --- document-level evidence ----------------------------------------------


def document_wuwa_anchors(
    source_text: str,
    *,
    official_surfaces: Iterable[str] = (),
    confirmed_terms: Iterable[str] = (),
) -> tuple[str, ...]:
    """Document-level evidence that this text is about Wuthering Waves.

    Three independent kinds, in a stable order: a Wuwa domain marker anywhere
    in the text, an official surface that is distinctive enough to be
    self-qualifying and actually occurs, and a user-confirmed term. The caller
    supplies the last two; nothing here is specific to one character or patch.
    """
    anchors: list[str] = []
    if has_query_domain_context(source_text):
        anchors.append("wuwa-domain-marker")
    for surface in official_surfaces:
        if (
            surface
            and surface in source_text
            and classify_surface(surface) is SurfaceScope.DISTINCTIVE
        ):
            anchors.append(surface)
    for term in confirmed_terms:
        if term and term in source_text:
            anchors.append(term)
    return tuple(dict.fromkeys(anchors))


def _has_non_self_anchor(anchors: Sequence[str], surface: str) -> bool:
    own = _name_key(surface)
    return any(
        anchor == "wuwa-domain-marker" or _name_key(anchor) != own
        for anchor in anchors
    )


# --- archive injection scope ----------------------------------------------


class ArchiveDropReason(str, Enum):
    NEAR_NAME = "near_name"
    OTHER_WORK = "other_work"
    NO_WUWA_CONTEXT = "no_wuwa_context"


@dataclass(frozen=True)
class ArchiveFact:
    """One dossier fact the prompt could inject for a named entity.

    ``anchored`` marks the facts that only make sense inside the work (ability,
    outfit, signature weapon); a generic fact (pronoun, gender) is always
    admissible and carries no work-specific claim.
    """

    surface: str
    entity_id: str
    anchored: bool = True
    label: str = ""
    # Source offset of the occurrence this fact belongs to. The caller that
    # has the real mention passes it; otherwise the first occurrence decides.
    position: int | None = None


@dataclass(frozen=True)
class DroppedArchiveFact:
    fact: ArchiveFact
    reason: ArchiveDropReason
    work: str | None = None


@dataclass(frozen=True)
class ArchiveScopeDecision:
    kept: tuple[ArchiveFact, ...]
    dropped: tuple[DroppedArchiveFact, ...]
    anchors: tuple[str, ...]

    @property
    def has_wuwa_context(self) -> bool:
        return bool(self.anchors)


def scope_archive_facts(
    source_text: str,
    facts: Sequence[ArchiveFact],
    *,
    official_surfaces: Iterable[str] = (),
    confirmed_terms: Iterable[str] = (),
    near_name_guard: NearNameGuard | None = None,
    work_states: Sequence[ChapterWorkState] | None = None,
) -> ArchiveScopeDecision:
    """Keep only the dossier facts this document and chapter authorize.

    Generic facts pass. An anchored fact passes when its surface is distinctive,
    or when the document holds a non-self Wuwa anchor and the paragraph it
    occurs in has not switched to another work. A near-name block wins over
    both: an unrecorded name close to an official one must not receive that
    official's dossier even in a Wuwa document.
    """
    anchors = document_wuwa_anchors(
        source_text,
        official_surfaces=official_surfaces,
        confirmed_terms=confirmed_terms,
    )
    states = chapter_work_states(source_text) if work_states is None else work_states
    blocked = (
        frozenset(near_name_guard.blocked_entity_ids())
        if near_name_guard is not None
        else frozenset()
    )
    kept: list[ArchiveFact] = []
    dropped: list[DroppedArchiveFact] = []
    for fact in facts:
        if not fact.anchored:
            kept.append(fact)
            continue
        if fact.entity_id in blocked:
            dropped.append(
                DroppedArchiveFact(fact, ArchiveDropReason.NEAR_NAME)
            )
            continue
        position = (
            fact.position
            if fact.position is not None
            else source_text.find(fact.surface)
        )
        work = active_work_at(
            source_text, position if position >= 0 else 0, states
        )
        if work not in (None, WUWA_WORK):
            dropped.append(
                DroppedArchiveFact(fact, ArchiveDropReason.OTHER_WORK, work)
            )
            continue
        if classify_surface(fact.surface) is SurfaceScope.DISTINCTIVE:
            kept.append(fact)
            continue
        if _has_non_self_anchor(anchors, fact.surface):
            kept.append(fact)
            continue
        dropped.append(
            DroppedArchiveFact(fact, ArchiveDropReason.NO_WUWA_CONTEXT, work)
        )
    return ArchiveScopeDecision(
        kept=tuple(kept), dropped=tuple(dropped), anchors=anchors
    )


# --- near-name isolation --------------------------------------------------


@dataclass(frozen=True)
class OfficialName:
    """One official record's source surface and (optional) target rendering."""

    entity_id: str
    surface: str
    target: str = ""
    aliases: tuple[str, ...] = ()


@dataclass(frozen=True)
class NearNameMatch:
    candidate: str
    official: OfficialName
    distance: int


@dataclass(frozen=True)
class NearNameAlert:
    """A first answer that produced an official rendering the source never named."""

    official: OfficialName
    rendering: str
    start: int
    end: int
    rule: str = "near_name_usurpation"


# An edit budget of two covers a one- or two-character slip in ordinary names.
# Longer names get one more edit of slack only when the normalized similarity
# still reads as the same name (Lucielle/Lucilla: three edits over eight
# scalars); the prefix requirement keeps unrelated names apart.
_NEAR_MAX_DISTANCE = 2
_NEAR_LONG_NAME_DISTANCE = 3
_NEAR_LONG_NAME_MIN_LENGTH = 8
_NEAR_LONG_NAME_SIMILARITY = 0.6
_NEAR_MIN_LENGTH = 4
_NEAR_MIN_LENGTH_RATIO = 0.6
_NEAR_MIN_LATIN_PREFIX = 2
_LATIN_CANDIDATE_RE = re.compile(r"[A-Z][A-Za-z'’\-]+")
_CJK_RUN_RE = re.compile(r"[\u3400-\u9fff]+")
# Bound on the windows one official name may probe. The first-scalar prefilter
# below already cuts the scan by an order of magnitude; this cap keeps a long
# document with many official names from turning the guard into a quadratic
# pass. A skipped window can only cost a missed block, never a wrong one.
_MAX_NEAR_WINDOWS_PER_NAME = 4000


def _damerau_levenshtein(left: str, right: str) -> int:
    """Optimal-string-alignment distance: insert, delete, substitute, transpose."""
    if left == right:
        return 0
    if not left:
        return len(right)
    if not right:
        return len(left)
    rows = [[0] * (len(right) + 1) for _ in range(len(left) + 1)]
    for i in range(len(left) + 1):
        rows[i][0] = i
    for j in range(len(right) + 1):
        rows[0][j] = j
    for i in range(1, len(left) + 1):
        for j in range(1, len(right) + 1):
            cost = 0 if left[i - 1] == right[j - 1] else 1
            rows[i][j] = min(
                rows[i - 1][j] + 1,
                rows[i][j - 1] + 1,
                rows[i - 1][j - 1] + cost,
            )
            if (
                i > 1
                and j > 1
                and left[i - 1] == right[j - 2]
                and left[i - 2] == right[j - 1]
            ):
                rows[i][j] = min(rows[i][j], rows[i - 2][j - 2] + 1)
    return rows[len(left)][len(right)]


def _near_name_distance(candidate: str, official: str) -> int | None:
    """Edit distance when the two read as one name, else ``None``.

    Both sides are already normalized keys. Exact equality is not a near name
    (that is a real mention), and the length/prefix bounds keep an unrelated
    short word from matching a long name by edit budget alone.
    """
    if candidate == official or len(candidate) < _NEAR_MIN_LENGTH:
        return None
    shorter, longer = sorted((len(candidate), len(official)))
    if shorter / longer < _NEAR_MIN_LENGTH_RATIO:
        return None
    both_latin = candidate.isascii()
    prefix = 0
    for left_char, right_char in zip(candidate, official):
        if left_char != right_char:
            break
        prefix += 1
    if both_latin and prefix < _NEAR_MIN_LATIN_PREFIX:
        return None
    distance = _damerau_levenshtein(candidate, official)
    if distance <= _NEAR_MAX_DISTANCE:
        return distance
    if (
        max(len(candidate), len(official)) >= _NEAR_LONG_NAME_MIN_LENGTH
        and 1.0 - distance / max(len(candidate), len(official))
        >= _NEAR_LONG_NAME_SIMILARITY
    ):
        return distance
    return None


def _name_present(source_key: str, surface: str) -> bool:
    """Whether ``surface`` occurs, tolerating plural/possessive inflection.

    The key keeps letters only, so ``Lucilla's`` and ``Lucillas`` both contain
    ``lucilla``. That is exactly the exclusion the near-name check needs: an
    inflected mention is a mention, not an unknown neighbour.
    """
    key = _name_key(surface)
    return bool(key) and key in source_key


def _candidate_windows(
    source_text: str, official_key: str
) -> tuple[str, ...]:
    """Source substrings worth comparing with this official name.

    Only windows that start with the official name's first scalar are kept:
    a near name that changes the opening character is not the same name, and
    the prefilter keeps the scan linear in practice.
    """
    windows: list[str] = []
    first = official_key[:1]
    if official_key.isascii():
        for match in _LATIN_CANDIDATE_RE.finditer(source_text):
            window = _name_key(match.group(0))
            if window[:1] == first:
                windows.append(window)
    else:
        width = len(official_key)
        for match in _CJK_RUN_RE.finditer(source_text):
            run = match.group(0)
            for size in range(max(1, width - 2), width + 3):
                for start in range(0, max(0, len(run) - size) + 1):
                    if run[start] != first:
                        continue
                    windows.append(_name_key(run[start : start + size]))
                    if len(windows) >= _MAX_NEAR_WINDOWS_PER_NAME:
                        return tuple(
                            dict.fromkeys(window for window in windows if window)
                        )
    return tuple(dict.fromkeys(window for window in windows if window))


@dataclass(frozen=True)
class NearNameGuard:
    """What the near-name check found, and the output rule that follows.

    ``matches`` is the list of unrecorded candidates close to an official
    name. It blocks those official ids from soft reference/archive injection
    and seeds :meth:`check`, which reports an official rendering in the answer
    only when the source never named that official. It never replaces text.
    """

    matches: tuple[NearNameMatch, ...]

    def blocked_entity_ids(self) -> tuple[str, ...]:
        return tuple(
            dict.fromkeys(match.official.entity_id for match in self.matches)
        )

    def check(self, answer: str) -> tuple[NearNameAlert, ...]:
        alerts: list[NearNameAlert] = []
        seen: set[tuple[str, int, int]] = set()
        for match in self.matches:
            rendering = match.official.target.strip()
            if not rendering:
                continue
            start = 0
            while True:
                position = answer.find(rendering, start)
                if position < 0:
                    break
                key = (match.official.entity_id, position, position + len(rendering))
                if key not in seen:
                    seen.add(key)
                    alerts.append(
                        NearNameAlert(
                            official=match.official,
                            rendering=rendering,
                            start=position,
                            end=position + len(rendering),
                        )
                    )
                start = position + len(rendering)
        return tuple(sorted(alerts, key=lambda alert: (alert.start, alert.end)))


def build_near_name_guard(
    source_text: str,
    official_names: Sequence[OfficialName],
) -> NearNameGuard:
    """Find unrecorded names that sit too close to an official entity.

    An official name that the source really mentions (including a plural or
    possessive) is never a near name. Otherwise every plausible source window
    is compared with the official surface and its aliases, and the closest
    official wins for each candidate.
    """
    source_key = _name_key(source_text)
    best: dict[str, NearNameMatch] = {}
    for official in official_names:
        variants = tuple(
            dict.fromkeys(
                _name_key(value)
                for value in (official.surface, *official.aliases)
                if value.strip()
            )
        )
        if not variants:
            continue
        if any(_name_present(source_key, variant) for variant in variants):
            continue
        for variant in variants:
            for candidate in _candidate_windows(source_text, variant):
                distance = _near_name_distance(candidate, variant)
                if distance is None:
                    continue
                current = best.get(candidate)
                if current is None or distance < current.distance:
                    best[candidate] = NearNameMatch(
                        candidate=candidate,
                        official=official,
                        distance=distance,
                    )
    return NearNameGuard(
        matches=tuple(best[key] for key in sorted(best))
    )


def guard_near_name_output(
    guard: NearNameGuard, answer: str
) -> tuple[NearNameAlert, ...]:
    """Convenience wrapper for :meth:`NearNameGuard.check`."""
    return guard.check(answer)
