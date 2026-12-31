"""Whether a document is about Wuthering Waves, and how much a name can prove.

``_unanchored_prose`` in ``translation_plan`` asks two questions here before it
withholds dictionary references from ordinary English prose:

* **surface form** -- how distinctive a spelling is (``白芷`` and ``Lucy``
  overlap with ordinary words or names in other games; ``爱弥斯`` or
  ``Xeno-Domain Hacking`` do not),
* **document evidence** -- a domain marker anywhere in the document, a
  distinctive official surface that occurs in it, or a user-confirmed term.

A colliding name never proves its own document is about Wuthering Waves, so a
bare ``Lucy`` proves nothing.
"""

from __future__ import annotations

from collections.abc import Iterable
from enum import Enum
import re
import unicodedata

from .cjk_span import is_ordinary_cjk_word
from .domain_knowledge import (
    HOMOGRAPH_ENGLISH_WORDS,
    WUWA_GAME_TITLE_PATTERNS,
    has_query_domain_context,
    is_homograph_risk_surface,
    is_shared_combat_phrase,
)

# --- surface classification ------------------------------------------------


class SurfaceScope(str, Enum):
    """How much a surface can prove by itself.

    ``DISTINCTIVE`` is a surface a reader would attribute to one work: a
    multi-word title, a coined Latin word, a long or non-ordinary CJK name.
    ``COLLIDING`` is a surface other works and ordinary language also use: a
    common English word or given name, an everyday Chinese word, a single
    scalar.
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


def classify_surface(surface: str) -> SurfaceScope:
    """Classify one surface as distinctive or collision-prone.

    Generic rules only -- script, word count, the shared ordinary-word lexicons
    and the native Chinese lexicon -- so a new character or item is classified
    without being listed anywhere.
    """
    if _form_is_colliding(surface):
        return SurfaceScope.COLLIDING
    return SurfaceScope.DISTINCTIVE


def is_distinctive_core_term(surface: str) -> bool:
    """A single Latin label can be shared across games even if it is coined."""
    if not _CJK_RE.search(surface) and (
        len(_LATIN_TOKEN_RE.findall(surface)) < 2 or is_shared_combat_phrase(surface)
    ):
        return False
    return classify_surface(surface) is SurfaceScope.DISTINCTIVE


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


# --- work declarations ------------------------------------------------------

WUWA_WORK = "wuwa"

# Other works named in a document. Only the works a player can switch to in one
# text matter; the list is generic product knowledge, not a Wuwa roster.
_WORK_PATTERNS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("wuwa", WUWA_GAME_TITLE_PATTERNS),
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


def declared_works(text: str) -> frozenset[str]:
    """Works a text names explicitly (``Wuthering Waves``, ``ZZZ``, ``原神``)."""
    return frozenset(
        work for work, pattern in _WORK_PATTERN_RES if pattern.search(text) is not None
    )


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


def _surface_occurs(text: str, surface: str) -> bool:
    """Whole-surface occurrence: word boundaries for Latin, plain for CJK."""
    surface = surface.strip()
    if not surface:
        return False
    if _CJK_RE.search(surface):
        return surface in text
    pattern = re.compile(
        r"(?<![A-Za-z0-9])" + re.escape(surface) + r"(?![A-Za-z0-9])",
        re.IGNORECASE,
    )
    return pattern.search(text) is not None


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
