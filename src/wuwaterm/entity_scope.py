"""Document- and occurrence-scoped entity evidence for one translation request.

A name that also belongs to another work (``Lucy`` exists in both Wuthering
Waves and Zenless Zone Zero) must not drag Wuthering Waves dossier facts into a
document about the other game. But the same name inside a real Wuthering Waves
document must keep its dossier even when the domain marker sits in a different
paragraph. The resolution is three separated layers:

* **entity** -- which official record a surface names,
* **surface form** -- how distinctive that spelling is (``白芷`` and ``Lucy``
  overlap with ordinary words or names in other games; ``爱弥斯`` or
  ``Xeno-Domain Hacking`` do not),
* **context scope** -- where in the document the evidence holds.

A distinctive official surface qualifies on its own. A colliding one qualifies
only from document-level evidence: a non-self distinctive Wuwa anchor anywhere
in the document, an explicit work declaration, or a user-confirmed term -- and
never inside a chapter that has switched to another work. A name can never
prove its own document is Wuthering Waves, so a bare ``Lucy`` proves nothing.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from enum import Enum
import re
import unicodedata

from .cjk_span import is_ordinary_cjk_word
from .domain_knowledge import (
    HOMOGRAPH_ENGLISH_WORDS,
    has_query_domain_context,
    is_homograph_risk_surface,
)
from .text_spans import paragraph_spans

# --- surface classification ------------------------------------------------


class SurfaceScope(str, Enum):
    """How much a surface can prove by itself.

    ``DISTINCTIVE`` is a surface a reader would attribute to one work: a
    multi-word title, a coined Latin word, a long or non-ordinary CJK name.
    ``COLLIDING`` is a surface other works and ordinary language also use: a
    common English word or given name, an everyday Chinese word, a single
    scalar. The split is deliberately conservative: an unknown single Latin
    token is treated as colliding until the document says otherwise, because a
    wrong ``DISTINCTIVE`` injects a foreign dossier while a wrong
    ``COLLIDING`` only withholds one.
    """

    DISTINCTIVE = "distinctive"
    COLLIDING = "colliding"


_CJK_RE = re.compile(r"[\u3400-\u9fff]")
_LATIN_TOKEN_RE = re.compile(r"[A-Za-z][A-Za-z'’\-]*")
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
# Common vocabulary cannot independently establish a game context.
_COMMON_ENGLISH_WORDS: frozenset[str] = frozenset(
    {
        "ability", "about", "above", "accept", "across", "action", "add",
        "after", "again", "against", "age", "agree", "air", "all", "allow",
        "almost", "alone", "along", "already", "also", "although", "always",
        "among", "amount", "another", "answer", "any", "appear", "apply",
        "area", "around", "ask", "attack", "august", "away", "back", "bad",
        "base", "become", "before", "begin", "behind", "believe", "below",
        "best", "better", "between", "big", "body", "book", "both", "brand",
        "bring", "build", "business", "buy", "call", "camera", "campaign",
        "can", "care", "carry", "case", "cause", "center", "certain",
        "chance", "change", "chapter", "character", "check", "child", "choose",
        "city", "class", "clear", "close", "come", "common", "company",
        "complete", "consider", "continue", "control", "cost", "could",
        "country", "course", "create", "current", "cut", "dark", "data",
        "day", "deal", "decide", "deep", "describe", "design", "detail",
        "develop", "die", "different", "difficult", "direct", "do", "doctor",
        "door", "down", "draw", "drive", "drop", "during", "each", "early",
        "east", "easy", "edge", "effect", "effort", "eight", "either", "else",
        "end", "energy", "enjoy", "enough", "ensure", "enter", "entire",
        "even", "event", "ever", "every", "example", "expect", "experience",
        "explain", "eye", "face", "fact", "fall", "family", "far", "fast",
        "father", "feel", "few", "field", "fight", "figure", "fill", "film",
        "final", "find", "fine", "fire", "first", "five", "follow", "food",
        "foot", "for", "force", "form", "forward", "four", "free", "friend",
        "from", "front", "full", "fund", "future", "game", "general", "get",
        "girl", "give", "glass", "go", "goal", "good", "government", "great",
        "green", "ground", "group", "grow", "guy", "hair", "half", "hand",
        "happen", "happy", "hard", "have", "head", "health", "hear", "heart",
        "heavy", "help", "her", "here", "high", "him", "his", "history",
        "hold", "home", "hope", "horse", "hospital", "hot", "hour", "house",
        "how", "however", "huge", "human", "hundred", "idea", "image",
        "imagine", "impact", "important", "improve", "include", "increase",
        "indeed", "industry", "inside", "instead", "interest", "into", "issue",
        "item", "its", "job", "join", "just", "keep", "key", "kid", "kill",
        "kind", "king", "know", "land", "language", "large", "last", "late",
        "later", "laugh", "law", "lead", "learn", "leave", "left", "leg",
        "less", "let", "letter", "level", "lie", "life", "light", "like",
        "line", "list", "listen", "little", "live", "local", "long", "look",
        "lose", "loss", "lot", "love", "low", "main", "major", "make", "man",
        "manage", "many", "market", "match", "material", "matter", "mean",
        "measure", "meet", "member", "mention", "message", "method", "middle",
        "might", "mile", "mind", "minute", "miss", "model", "modern", "moment",
        "money", "month", "more", "morning", "most", "mother", "move", "movie",
        "much", "music", "must", "name", "nation", "nature", "near", "need",
        "network", "never", "new", "news", "next", "nice", "night", "nine",
        "none", "north", "note", "nothing", "notice", "now", "number", "occur",
        "off", "offer", "office", "often", "oil", "old", "once", "one", "only",
        "open", "order", "other", "our", "out", "over", "own", "page", "paper",
        "parent", "part", "party", "pass", "past", "pay", "peace", "people",
        "per", "perhaps", "period", "person", "phone", "pick", "picture",
        "piece", "place", "plan", "plant", "play", "player", "point",
        "police", "policy", "political", "poor", "popular", "position",
        "possible", "power", "practice", "prepare", "present", "president",
        "press", "pretty", "prevent", "price", "private", "probably", "problem",
        "process", "produce", "product", "program", "project", "property",
        "protect", "provide", "public", "pull", "purpose", "push", "put",
        "quality", "question", "quick", "quite", "race", "raise", "range",
        "rate", "rather", "reach", "read", "ready", "real", "reason",
        "receive", "recent", "record", "red", "reduce", "region", "remain",
        "remember", "remove", "report", "represent", "require", "research",
        "resource", "respond", "response", "result", "return", "reveal",
        "rich", "right", "rise", "risk", "road", "rock", "role", "room",
        "rule", "run", "safe", "same", "save", "say", "scene", "school",
        "science", "score", "sea", "season", "seat", "second", "section",
        "security", "see", "seek", "seem", "sell", "send", "sense", "series",
        "serious", "serve", "service", "set", "seven", "several", "shake",
        "share", "she", "shoot", "short", "should", "show", "side", "sign",
        "significant", "similar", "simple", "since", "sing", "single", "sister",
        "sit", "site", "six", "size", "skill", "skin", "small", "smile",
        "social", "soldier", "some", "son", "song", "soon", "sort", "sound",
        "source", "south", "space", "speak", "special", "spend", "sport",
        "spring", "staff", "stage", "stand", "standard", "star", "start",
        "state", "station", "stay", "step", "still", "stock", "stop",
        "store", "story", "strong", "student", "study", "stuff", "style",
        "subject", "success", "such", "suddenly", "summer", "support", "sure",
        "surface", "system", "table", "take", "talk", "task", "teach", "team",
        "technology", "tell", "term", "test", "text", "than", "thank", "that",
        "their", "them", "then", "there", "these", "they", "thing", "think",
        "third", "this", "those", "though", "thought", "thousand", "three",
        "through", "throw", "thus", "time", "today", "together", "tonight",
        "too", "top", "total", "touch", "toward", "town", "trade", "train",
        "travel", "tree", "trial", "true", "truth", "try", "turn", "two",
        "type", "under", "understand", "unit", "until", "up", "upon", "us",
        "use", "usually", "value", "various", "verify", "very", "view", "visit", "voice",
        "wait", "walk", "wall", "want", "war", "watch", "water", "way",
        "wear", "week", "weight", "well", "west", "what", "when", "where",
        "whether", "which", "while", "white", "who", "whole", "why", "wide",
        "wife", "will", "win", "wind", "window", "wish", "with", "within",
        "without", "woman", "wonder", "word", "work", "world", "worry",
        "would", "write", "wrong", "year", "yes", "yet", "young", "your",
    }
)


def classify_surface(
    surface: str, *, aliases: Iterable[str] = ()
) -> SurfaceScope:
    """Classify one entity's surface forms as distinctive or collision-prone.

    Generic rules only -- script, word count, the shared ordinary-word lexicons
    and the native Chinese lexicon -- so a new character or item is classified
    without being listed anywhere. An entity is as distinctive as its *least*
    distinctive known form: ``露西`` alone looks like a coined name, but with
    its English alias ``Lucy`` (a common given name) it is collision-prone, and
    that is the form another game's document is likely to use.
    """
    forms = (surface, *aliases)
    if any(_form_is_colliding(form) for form in forms):
        return SurfaceScope.COLLIDING
    return SurfaceScope.DISTINCTIVE


def _form_is_colliding(surface: str) -> bool:
    text = unicodedata.normalize("NFKC", surface).strip()
    if not text:
        return True
    if _CJK_RE.search(text):
        # The pinned ordinary-word lexicon covers everyday homographs (世界观,
        # 白芷); every other Chinese name -- two scalars included (莫宁, 今汐)
        # -- is specific enough to stand on its own.
        return is_homograph_risk_surface(text) or is_ordinary_cjk_word(text)
    tokens = _LATIN_TOKEN_RE.findall(text)
    if len(tokens) >= 2:
        return False
    token = tokens[0] if tokens else text
    folded = token.casefold()
    return (
        folded in HOMOGRAPH_ENGLISH_WORDS
        or folded in _COMMON_ENGLISH_GIVEN_NAMES
        or folded in _COMMON_ENGLISH_WORDS
        or len(token) <= 3
    )


def is_weak_name(category: str, zh: str, en: str) -> bool:
    """True when a pair's spelling alone cannot be attributed to this game.

    A speaker row is a dialogue label (a person's name, a job title, a
    bystander description such as ``Drunk Customer``), a common given name is
    shared by every work (``Anna``), and a skill named by an ordinary phrase is
    just that phrase in other text. Such a pair needs the document itself to
    show which game it is about. Category and spelling decide; no roster is
    listed anywhere.
    """
    english = en.strip()
    if category == "speaker" or english.casefold() in _COMMON_ENGLISH_GIVEN_NAMES:
        return True
    return category == "skill" and (
        classify_surface(zh, aliases=(english,)) is SurfaceScope.COLLIDING
    )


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


def _paragraph_spans(
    text: str, *, single_newline_paragraphs: bool = False
) -> tuple[tuple[int, int], ...]:
    """Paragraph spans from the shared segmentation view.

    ``text_spans.paragraph_spans`` is the one definition of a paragraph in
    Core: blank-line blocks normally, one line per paragraph when a non-context
    request has no blank lines. This module does not carry its own splitter.
    """
    if not text:
        return ()
    return paragraph_spans(
        text, single_newline_paragraphs=single_newline_paragraphs
    )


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


def chapter_work_states(
    text: str, *, single_newline_paragraphs: bool = False
) -> tuple[ChapterWorkState, ...]:
    """Running work context per paragraph, in reading order.

    A paragraph that names another work switches the context for itself and
    every later paragraph until a Wuthering Waves declaration switches it
    back. A paragraph naming both -- a comparison such as ``Unlike Genshin
    Impact, Wuthering Waves has...`` -- keeps Wuthering Waves active: the
    paragraph is about this work, and it must not poison the paragraphs after
    it. Only a paragraph that names another work *without* Wuwa switches.
    """
    states: list[ChapterWorkState] = []
    active: str | None = None
    for start, end in _paragraph_spans(
        text, single_newline_paragraphs=single_newline_paragraphs
    ):
        declared = declared_works(text[start:end])
        if declared:
            active = (
                WUWA_WORK if WUWA_WORK in declared else sorted(declared)[0]
            )
        states.append(
            ChapterWorkState(start=start, end=end, declared=declared, active=active)
        )
    return tuple(states)


def active_work_at(
    text: str, position: int, states: Sequence[ChapterWorkState] | None = None
) -> str | None:
    """Work context at ``position``; the previous paragraph in blank space.

    A position before the first paragraph is undetermined (``None``), not the
    last paragraph's work. A position in the blank space between paragraphs
    keeps the paragraph before it, which is how a dossier anchored at a
    mention behaves when the caller's offset lands on surrounding whitespace.
    """
    current = chapter_work_states(text) if states is None else states
    if not current:
        return None
    for state in current:
        if state.start <= position < state.end:
            return state.active
    if position < current[0].start:
        return None
    previous: ChapterWorkState | None = None
    for state in current:
        if state.end <= position:
            previous = state
        else:
            break
    return previous.active if previous is not None else None


# --- document-level evidence ----------------------------------------------


# Protect exclusive phrases containing otherwise generic combat terms.
_RESONANCE_PHRASE_RE = re.compile(
    r"(?<![A-Za-z0-9])resonance\s+(?:skill|liberation|chain)(?![A-Za-z0-9])",
    re.IGNORECASE,
)

# Latin terms the full query marker set accepts but the prompt-only set
# deliberately excludes: shared with other action games or generic English.
# ``domain_knowledge`` has no public prompt-only entry point and this change
# may not edit it, so the prompt view is derived by masking exactly these from
# the text and asking the public query check again -- one marker list, no
# private import.
_CROSS_GAME_LATIN_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:electro|aero|havoc|gauntlets?|overworld|sonata|concerto|"
    r"rectifiers?|fusion|resonance|forte|liberation|energy\s+regen|sub-dps|"
    r"main\s+dps|quickswap|tds)(?![A-Za-z0-9])",
    re.IGNORECASE,
)


def _has_prompt_wuwa_marker(text: str) -> bool:
    """Wuwa domain marker under the prompt-only (not general query) set."""
    if _RESONANCE_PHRASE_RE.search(text):
        return True
    return has_query_domain_context(_CROSS_GAME_LATIN_RE.sub(" ", text))


def _surface_match(text: str, surface: str) -> re.Match[str] | None:
    """Whole-surface occurrence: word boundaries for Latin, plain for CJK."""
    surface = surface.strip()
    if not surface:
        return None
    if _CJK_RE.search(surface):
        return re.search(re.escape(surface), text)
    pattern = re.compile(
        r"(?<![A-Za-z0-9])" + re.escape(surface) + r"(?![A-Za-z0-9])",
        re.IGNORECASE,
    )
    return pattern.search(text)


def _surface_occurs(text: str, surface: str) -> bool:
    return _surface_match(text, surface) is not None


def document_wuwa_anchors(
    source_text: str,
    *,
    official_surfaces: Iterable[str] = (),
    confirmed_terms: Iterable[str] = (),
) -> tuple[str, ...]:
    """Document-level evidence that this text is about Wuthering Waves.

    Three independent kinds, in a stable order: a prompt-level Wuwa domain
    marker anywhere in the text (the general query set would let cross-game
    combat words such as ``Sub-DPS`` or ``Energy Regen`` qualify), an official
    surface that is distinctive enough to be self-qualifying and actually
    occurs as a whole surface, and a user-confirmed term. The caller supplies
    the last two; nothing here is specific to one character or patch.
    """
    anchors: list[str] = []
    if _has_prompt_wuwa_marker(source_text):
        anchors.append("wuwa-domain-marker")
    for surface in official_surfaces:
        if (
            surface
            and _surface_occurs(source_text, surface)
            and classify_surface(surface) is SurfaceScope.DISTINCTIVE
        ):
            anchors.append(surface)
    for term in confirmed_terms:
        if term and _surface_occurs(source_text, term):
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
    # Every other known spelling of the same entity. Distinctiveness is judged
    # on the least distinctive form, so ``露西`` with alias ``Lucy`` collides.
    aliases: tuple[str, ...] = ()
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
    work_states: Sequence[ChapterWorkState] | None = None,
    single_newline_paragraphs: bool = False,
) -> ArchiveScopeDecision:
    """Keep only the dossier facts this document and chapter authorize.

    Generic facts pass. A fact whose surface the user confirmed explicitly
    passes on that confirmation alone -- the confirmation is the authorization,
    so it is not filtered out as self-referential. Otherwise an anchored fact
    passes when its surface is distinctive, or when the document holds a
    non-self Wuwa anchor and the paragraph it occurs in has not switched to
    another work.
    """
    confirmed_terms = tuple(confirmed_terms)
    confirmed_here = tuple(
        term for term in confirmed_terms if _surface_occurs(source_text, term)
    )
    anchors = document_wuwa_anchors(
        source_text,
        official_surfaces=official_surfaces,
        confirmed_terms=confirmed_terms,
    )
    states = work_states
    if states is None:
        # The shared splitter preserves blank-line blocks even in line mode.
        states = chapter_work_states(
            source_text,
            single_newline_paragraphs=single_newline_paragraphs
            or len(declared_works(source_text)) > 1,
        )
    kept: list[ArchiveFact] = []
    dropped: list[DroppedArchiveFact] = []
    for fact in facts:
        if not fact.anchored:
            kept.append(fact)
            continue
        position = fact.position
        if position is None:
            occurrence = _surface_match(source_text, fact.surface)
            position = occurrence.start() if occurrence else 0
        work = active_work_at(
            source_text, position if position >= 0 else 0, states
        )
        if work not in (None, WUWA_WORK):
            dropped.append(
                DroppedArchiveFact(fact, ArchiveDropReason.OTHER_WORK, work)
            )
            continue
        if any(
            _name_key(term) == _name_key(fact.surface) for term in confirmed_here
        ):
            kept.append(fact)
            continue
        if (
            classify_surface(fact.surface, aliases=fact.aliases)
            is SurfaceScope.DISTINCTIVE
        ):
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
