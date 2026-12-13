"""Bounded read-only document anchor for one translation request.

ADR 0021's Companion Design adds one read-only metadata block beside the
previous-segment context of ADR 0019: the active Markdown heading, a document
title/topic and recently established entity mentions from earlier segments. It
exists because ``TranslationContext.before`` carries only the immediately
preceding segment, so a long guide loses the section it is in.

What this module guarantees, because the rules are the reason it exists:

* **Bounded.** ``MAX_DOCUMENT_ANCHOR_SCALARS`` covers topic plus heading plus
  every entity together, and each field has its own smaller bound. Exceeding the
  total raises on :class:`DocumentAnchor` and clamps in
  :func:`bounded_anchor_fields`, so a foreign context object cannot widen it.
* **Read-only.** Nothing here participates in ``term_preparation`` or
  ``skill_references`` admission (ADR 0017), and nothing here is or creates a
  placeholder lock or a cross-segment sense lock (ADR 0019 decision 4). The value
  is prompt background only.
* **Deterministic.** :func:`extract_document_anchor` reads only the segments it
  is given and the index it is given; the same input always produces the same
  anchor, with no dictionary, model or clock involved.

Pure: standard library only, no storage, no matcher, no transport.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

MAX_DOCUMENT_ANCHOR_BASE_SCALARS = 280
MAX_DOCUMENT_ANCHOR_SCALARS = 420
MAX_DOCUMENT_ANCHOR_TOPIC_SCALARS = 120
MAX_DOCUMENT_ANCHOR_HEADING_SCALARS = 120
MAX_DOCUMENT_ANCHOR_ENTITY_SCALARS = 60
MAX_DOCUMENT_ANCHOR_ENTITIES = 8
MAX_DOCUMENT_ANCHOR_ESTABLISHED_RENDERINGS = 6
MAX_DOCUMENT_ANCHOR_RENDERING_SIDE_SCALARS = 60
# How far back the extractor looks for a heading or an entity mention. A bound,
# not a tuning knob: the anchor is background for one segment.
ANCHOR_SEGMENT_WINDOW = 8

_HEADING_RE = re.compile(r"^ {0,3}(#{1,6})[ \t]+(.*?)[ \t]*#*[ \t]*$")
_QUOTED_SPAN_RE = re.compile(r"[《「『“]([^《》「」『』“”\n]{1,40})[》」』”]")
_ASCII_QUOTED_SPAN_RE = re.compile(r'"([^"\n]{1,40})"')
_BOOK_TITLE_RE = re.compile(r"《([^《》\n]{1,40})》")
_OTHER_QUOTE_SPAN_RE = re.compile(r"[“「『]([^“”「」『』\n]{1,40})[”」』]")
_LATIN_TOKEN_RE = re.compile(r"[A-Za-z][A-Za-z0-9'’\-]*")
_SPEAKER_LINE_RE = re.compile(r"^[ \t]*(?:[-*+>]|[0-9]+[.)])?[ \t]*([^:\n：]{1,30}?)[ \t]*[:：][ \t]*(\S.*)$")
# Bracketed bilingual names are harvested only in two positively bounded
# forms: a whole-line standalone ``name（译名）`` line, and a Latin proper
# name annotated with a pure-CJK name in parentheses. Mid-sentence CJK
# left sides have no reliable word boundary (``欢迎锁暝（Suoming）！``)
# and are never harvested.
_WHOLE_LINE_BRACKET_PARTS_RE = re.compile(
    r"^(?P<left>[^（(，。；：、,.!?！？「『“”\"']{1,30}?)[ \t]*[（(](?P<right>[^（）()，。；：、,.!?！？「『“”\"']{1,30})[）)]$"
)
# The only lowercase words a strict Title Case name may contain, as middle
# words. One set feeds both the annotated-bracket regex below and
# ``_is_strict_latin_name`` so the two can never drift apart.
_STRICT_TITLE_CONNECTORS = frozenset({"of", "the", "in", "on", "to", "for", "and"})
# The Latin side keeps those connectors as lowercase middle words, so
# ``City of Echoes（回音城）`` annotates the full name, never just its tail
# word; ``_is_strict_latin_name`` re-validates the captured shape (at most
# six tokens, hence ``{0,5}`` after the first word).
_ANNOTATED_LATIN_BRACKET_RE = re.compile(
    r"(?<![A-Za-z0-9])(?P<latin>[A-Z][A-Za-z0-9'’\-]*"
    r"(?:[ \t]+(?:[A-Z][A-Za-z0-9'’\-]*|" + "|".join(sorted(_STRICT_TITLE_CONNECTORS)) + r")){0,5})"
    r"[ \t]*[（(](?P<cjk>[\u4e00-\u9fff]{1,12})[）)]"
)
_LATIN_NAME_RE = re.compile(r"[A-Z][A-Za-z0-9'’\-]{1,}")
_LIST_MARKER_RE = re.compile(r"^[ \t]*(?:[-*+>]|[0-9]+[.)])[ \t]+")
# A capitalized English function word is capitalized because it starts a
# sentence, not because it names anything. Counting them would make ``The`` or
# ``This`` the most active "entity" of any prose document, ahead of the actual
# names, so they are not candidates at all. Casefolded: ``The`` and ``the`` are
# the same word. Quoted spans are never filtered; the author marked those.
_ENGLISH_FUNCTION_WORDS = frozenset(
    {
        "a", "about", "across", "after", "again", "against", "all", "along",
        "also", "although", "among", "an", "and", "another", "any", "are",
        "around", "as", "at", "be", "because", "before", "behind", "being",
        "below", "beside", "between", "beyond", "both", "but", "by", "can",
        "could", "despite", "did", "do", "does", "during", "each", "either",
        "else", "even", "every", "except", "far", "few", "for", "from",
        "further", "had", "has", "have", "he", "her", "here", "hers",
        "herself", "him", "himself", "his", "how", "however", "i", "if",
        "in", "inside", "into", "is", "it", "its", "itself", "just", "may",
        "me", "might", "more", "most", "much", "must", "my", "myself",
        "neither", "no", "nor", "not", "now", "of", "off", "on", "once",
        "only", "or", "other", "our", "ours", "ourselves", "out", "outside",
        "over", "own", "same", "she", "should", "since", "so", "some",
        "still", "such", "than", "that", "the", "their", "theirs", "them",
        "themselves", "then", "there", "these", "they", "this", "those",
        "though", "through", "thus", "to", "today", "too", "toward", "towards",
        "under", "unless", "until", "up", "upon", "us", "very", "was", "we",
        "were", "what", "when", "where", "whether", "which", "while", "who",
        "whom", "why", "will", "with", "within", "without", "would", "yet",
        "you", "your", "yours", "yourself", "yourselves",
    }
)


def _has_isolated_surrogate(text: str) -> bool:
    return any("\ud800" <= char <= "\udfff" for char in text)


def _clean(text: object) -> str:
    if not isinstance(text, str):
        return ""
    return "".join(
        char for char in text if not _has_isolated_surrogate(char) and char != "\x00"
    )


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit]


@dataclass(frozen=True)
class DocumentAnchor:
    """Read-only document background for one request, bounded as a whole."""

    topic: str = ""
    section_heading: str = ""
    active_entities: tuple[str, ...] = ()
    established_renderings: tuple[tuple[str, str], ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.topic, str):
            raise ValueError("document anchor topic must be a string")
        if not isinstance(self.section_heading, str):
            raise ValueError("document anchor section_heading must be a string")
        if not isinstance(self.active_entities, tuple) or not all(
            isinstance(entity, str) for entity in self.active_entities
        ):
            raise ValueError("document anchor active_entities must be a tuple of strings")
        if not isinstance(self.established_renderings, tuple) or not all(
            isinstance(pair, tuple)
            and len(pair) == 2
            and isinstance(pair[0], str)
            and isinstance(pair[1], str)
            for pair in self.established_renderings
        ):
            raise ValueError(
                "document anchor established_renderings must be a tuple of (source, target) string pairs"
            )
        if len(self.topic) > MAX_DOCUMENT_ANCHOR_TOPIC_SCALARS:
            raise ValueError(
                "document anchor topic exceeds "
                f"{MAX_DOCUMENT_ANCHOR_TOPIC_SCALARS} scalars"
            )
        if len(self.section_heading) > MAX_DOCUMENT_ANCHOR_HEADING_SCALARS:
            raise ValueError(
                "document anchor section_heading exceeds "
                f"{MAX_DOCUMENT_ANCHOR_HEADING_SCALARS} scalars"
            )
        if len(self.active_entities) > MAX_DOCUMENT_ANCHOR_ENTITIES:
            raise ValueError(
                "document anchor carries more than "
                f"{MAX_DOCUMENT_ANCHOR_ENTITIES} entities"
            )
        if any(
            len(entity) > MAX_DOCUMENT_ANCHOR_ENTITY_SCALARS
            for entity in self.active_entities
        ):
            raise ValueError(
                "document anchor entity exceeds "
                f"{MAX_DOCUMENT_ANCHOR_ENTITY_SCALARS} scalars"
            )
        if len(self.established_renderings) > MAX_DOCUMENT_ANCHOR_ESTABLISHED_RENDERINGS:
            raise ValueError(
                "document anchor carries more than "
                f"{MAX_DOCUMENT_ANCHOR_ESTABLISHED_RENDERINGS} established_renderings"
            )
        for source, target in self.established_renderings:
            if (
                not source.strip()
                or not target.strip()
                or len(source) > MAX_DOCUMENT_ANCHOR_RENDERING_SIDE_SCALARS
                or len(target) > MAX_DOCUMENT_ANCHOR_RENDERING_SIDE_SCALARS
            ):
                raise ValueError(
                    "document anchor established_renderings sides must be non-empty "
                    f"and at most {MAX_DOCUMENT_ANCHOR_RENDERING_SIDE_SCALARS} scalars"
                )
            if (
                _has_isolated_surrogate(source)
                or "\x00" in source
                or _has_isolated_surrogate(target)
                or "\x00" in target
            ):
                raise ValueError(
                    "document anchor established_renderings contains an isolated surrogate or NUL"
                )
        if self.base_scalar_count > MAX_DOCUMENT_ANCHOR_BASE_SCALARS:
            raise ValueError(
                "document anchor topic, section_heading, and active_entities exceed "
                f"{MAX_DOCUMENT_ANCHOR_BASE_SCALARS} scalars in total"
            )
        if self.scalar_count > MAX_DOCUMENT_ANCHOR_SCALARS:
            raise ValueError(
                "document anchor exceeds "
                f"{MAX_DOCUMENT_ANCHOR_SCALARS} scalars in total"
            )

    @property
    def base_scalar_count(self) -> int:
        return (
            len(self.topic)
            + len(self.section_heading)
            + sum(len(entity) for entity in self.active_entities)
        )

    @property
    def scalar_count(self) -> int:
        return self.base_scalar_count + sum(
            len(src) + len(tgt) for src, tgt in self.established_renderings
        )

    @property
    def is_empty(self) -> bool:
        return not (
            self.topic.strip()
            or self.section_heading.strip()
            or self.active_entities
            or self.established_renderings
        )

    def as_prompt_dict(self) -> dict[str, object]:
        """The bounded shape the anchor contributes to a prompt."""
        payload: dict[str, object] = {
            "topic": self.topic,
            "section_heading": self.section_heading,
            "active_entities": list(self.active_entities),
        }
        if self.established_renderings:
            payload["established_renderings"] = [
                {"source": source, "target": target}
                for source, target in self.established_renderings
            ]
        return payload


def bounded_anchor_parts(
    anchor: object,
) -> tuple[str, str, tuple[str, ...], tuple[tuple[str, str], ...]]:
    """Clamp any anchor-like object (including established_renderings), never raising.

    A context object is caller data, so the render path cannot assume it is a
    :class:`DocumentAnchor`. Fields outside the cap are cut here instead of
    reaching a prompt, and a value that is not a string is dropped.
    """
    # Strip first: a whitespace-only field is not background, and rendering it
    # would add an empty block to a prompt that asked for nothing.
    topic = _clip(
        _clean(getattr(anchor, "topic", "")).strip(),
        MAX_DOCUMENT_ANCHOR_TOPIC_SCALARS,
    )
    heading = _clip(
        _clean(getattr(anchor, "section_heading", "")).strip(),
        MAX_DOCUMENT_ANCHOR_HEADING_SCALARS,
    )
    raw_entities = getattr(anchor, "active_entities", ())
    entities: list[str] = []
    used = len(topic) + len(heading)
    if isinstance(raw_entities, Iterable) and not isinstance(
        raw_entities, (str, bytes)
    ):
        for item in raw_entities:
            if len(entities) >= MAX_DOCUMENT_ANCHOR_ENTITIES:
                break
            entity = _clip(_clean(item), MAX_DOCUMENT_ANCHOR_ENTITY_SCALARS).strip()
            if not entity or entity in entities:
                continue
            if used + len(entity) > MAX_DOCUMENT_ANCHOR_BASE_SCALARS:
                break
            entities.append(entity)
            used += len(entity)
    raw_renderings = getattr(anchor, "established_renderings", ())
    renderings: list[tuple[str, str]] = []
    seen_renderings: set[tuple[str, str]] = set()
    if isinstance(raw_renderings, Iterable) and not isinstance(
        raw_renderings, (str, bytes)
    ):
        for item in raw_renderings:
            if len(renderings) >= MAX_DOCUMENT_ANCHOR_ESTABLISHED_RENDERINGS:
                break
            raw_src: object
            raw_tgt: object
            if isinstance(item, (tuple, list)) and len(item) == 2:
                raw_src, raw_tgt = item[0], item[1]
            elif isinstance(item, dict):
                raw_src, raw_tgt = item.get("source"), item.get("target")
            else:
                raw_src = getattr(item, "source", None)
                raw_tgt = getattr(item, "target", None)
            source = _clip(
                _clean(raw_src), MAX_DOCUMENT_ANCHOR_RENDERING_SIDE_SCALARS
            ).strip()
            target = _clip(
                _clean(raw_tgt), MAX_DOCUMENT_ANCHOR_RENDERING_SIDE_SCALARS
            ).strip()
            if not source or not target:
                continue
            dedupe = (source.casefold(), target.casefold())
            if dedupe in seen_renderings:
                continue
            pair_scalars = len(source) + len(target)
            if used + pair_scalars > MAX_DOCUMENT_ANCHOR_SCALARS:
                break
            seen_renderings.add(dedupe)
            renderings.append((source, target))
            used += pair_scalars
    return topic, heading, tuple(entities), tuple(renderings)


def bounded_anchor_fields(
    anchor: object,
) -> tuple[str, str, tuple[str, ...]]:
    """Clamp topic, section_heading, and active_entities, never raising."""
    topic, heading, entities, _renderings = bounded_anchor_parts(anchor)
    return topic, heading, entities


def build_document_anchor(
    *,
    topic: str = "",
    section_heading: str = "",
    active_entities: Sequence[str] = (),
    established_renderings: Sequence[tuple[str, str]] = (),
) -> DocumentAnchor:
    """Build a clamped anchor from arbitrary input.

    The bounded constructor for callers that hold text of unknown size (a
    client, an evaluation script, :func:`extract_document_anchor`). It never
    raises on oversized input; it cuts to the bounds.
    """
    topic_value, heading_value, entities, renderings = bounded_anchor_parts(
        _AnchorInput(
            topic,
            section_heading,
            tuple(active_entities),
            tuple(established_renderings),
        )
    )
    return DocumentAnchor(
        topic=topic_value,
        section_heading=heading_value,
        active_entities=entities,
        established_renderings=renderings,
    )


@dataclass(frozen=True)
class _AnchorInput:
    topic: str
    section_heading: str
    active_entities: tuple[str, ...]
    established_renderings: tuple[tuple[str, str], ...] = ()


def _heading_of(line: str) -> str | None:
    match = _HEADING_RE.match(line)
    if match is None:
        return None
    text = match.group(2).strip()
    return text or None


def _first_line_title(segment: str) -> str | None:
    for line in segment.splitlines():
        candidate = _LIST_MARKER_RE.sub("", line.strip())
        heading = _heading_of(candidate)
        if heading is not None:
            candidate = heading
        candidate = candidate.strip()
        if candidate:
            return candidate
    return None


def _active_entities(segments: Sequence[str]) -> tuple[str, ...]:
    counts: dict[str, int] = {}
    order: dict[str, int] = {}
    position = 0
    for segment in segments:
        for match in _QUOTED_SPAN_RE.finditer(segment):
            span = match.group(1).strip()
            if span:
                counts[span] = counts.get(span, 0) + 1
                order.setdefault(span, position)
                position += 1
        for match in _LATIN_NAME_RE.finditer(segment):
            token = match.group(0)
            if token.casefold() in _ENGLISH_FUNCTION_WORDS:
                continue
            counts[token] = counts.get(token, 0) + 1
            order.setdefault(token, position)
            position += 1
    ranked = sorted(
        (name for name, count in counts.items() if count >= 2),
        key=lambda name: (-counts[name], -order[name]),
    )
    return tuple(ranked)


def _rendering_key(source: str) -> str:
    return source.strip().casefold()


def _clean_rendering_side(text: str) -> str:
    return _clean(text).strip()[:MAX_DOCUMENT_ANCHOR_RENDERING_SIDE_SCALARS].strip()


def _line_title_candidate(line: str) -> str:
    candidate = _LIST_MARKER_RE.sub("", line.strip())
    candidate = _heading_of(candidate) or candidate
    return candidate.strip().strip("“”「」『』《》\"'").strip()


def extract_established_renderings(
    source_text: str,
    target_text: str,
    *,
    official_pairs: Sequence[tuple[str, str]] = (),
    already_established: Sequence[tuple[str, str]] = (),
) -> tuple[tuple[str, str], ...]:
    """Deterministically harvest renderings one finished segment established.

    Pure and line-aligned: official pairs verified present on both sides come
    first, then per-line patterns that can only pair within the same line --
    speaker labels (``Speaker:``), a uniquely paired quoted/book-title span,
    a bracketed bilingual name whose other side is retained verbatim, and a
    whole-line short title. Cross-line fallback pairing never happens: when
    the two texts do not have the same line count, only official pairs are
    returned. First rendering per source wins; sources already established
    are never re-emitted with a different target.
    """
    if not isinstance(source_text, str) or not isinstance(target_text, str):
        return ()
    source_text = _clean(source_text)
    target_text = _clean(target_text)
    established: dict[str, str] = {}
    for pair in already_established:
        if isinstance(pair, (tuple, list)) and len(pair) == 2:
            src = _clean_rendering_side(str(pair[0]))
            tgt = _clean_rendering_side(str(pair[1]))
            if src and tgt:
                established.setdefault(_rendering_key(src), tgt)
    harvested: list[tuple[str, str]] = []

    def harvest(source: object, target: object) -> None:
        src = _clean_rendering_side(source) if isinstance(source, str) else ""
        tgt = _clean_rendering_side(target) if isinstance(target, str) else ""
        if not src or not tgt or src == tgt:
            return
        key = _rendering_key(src)
        if key in established:
            return
        established[key] = tgt
        harvested.append((src, tgt))

    for pair in official_pairs:
        if not isinstance(pair, (tuple, list)) or len(pair) != 2:
            continue
        src, tgt = str(pair[0]), str(pair[1])
        if src and tgt and src in source_text and tgt in target_text:
            harvest(src, tgt)

    source_lines = source_text.splitlines()
    target_lines = target_text.splitlines()
    if len(source_lines) != len(target_lines):
        return tuple(harvested)
    aligned = list(zip(source_lines, target_lines, strict=True))

    # Speaker labels: the same line index carries the label on both sides.
    for src_line, tgt_line in aligned:
        src_match = _SPEAKER_LINE_RE.match(src_line)
        tgt_match = _SPEAKER_LINE_RE.match(tgt_line)
        if src_match is None or tgt_match is None:
            continue
        label = _line_title_candidate(src_match.group(1))
        if label and not any(ch in label for ch in "，。；！？,.!?;"):
            harvest(label, _line_title_candidate(tgt_match.group(1)))

    # Quoted spans: exactly one per side on the line, so pairing is unique.
    # A span counts only with proper-name evidence: book-title marks
    # (《》/「」/『』), or an English Title Case name. Curly/ASCII-quoted
    # dialogue (``“我们走”`` / "Let's go") is speech, never a name.
    def _is_proper_latin_span(span: str) -> bool:
        tokens = _LATIN_TOKEN_RE.findall(span)
        if not tokens or len(tokens) > 4:
            return False
        for index, token in enumerate(tokens):
            if "'" in token or "’" in token or not token[0].isupper():
                return False
            if token.casefold() in _ENGLISH_FUNCTION_WORDS and not (
                index == 0 and token.casefold() == "the" and len(tokens) > 1
            ):
                return False
        return True

    def _is_strict_latin_name(span: str, *, min_tokens: int = 1) -> bool:
        """Strict Title Case proper-name shape for a Latin span.

        Every content word is capitalized, no contractions, first/last
        words are never function words or pronouns, and only small
        connectors (of/the/in/on/to/for/and) may appear lowercase in the
        middle. Single words like ``Suoming`` pass with ``min_tokens=1``;
        quoted dialogue like ``Let's go`` or ``My name is Lock`` never do.
        """
        if any("\u4e00" <= ch <= "\u9fff" for ch in span):
            return False
        tokens = _LATIN_TOKEN_RE.findall(span)
        if not min_tokens <= len(tokens) <= 6:
            return False
        for index, token in enumerate(tokens):
            if "'" in token or "’" in token:
                return False
            folded = token.casefold()
            if index in (0, len(tokens) - 1):
                if not token[0].isupper() or folded in _ENGLISH_FUNCTION_WORDS:
                    return False
            elif folded in _STRICT_TITLE_CONNECTORS:
                continue
            elif not token[0].isupper() or folded in _ENGLISH_FUNCTION_WORDS:
                return False
        return True

    def _span_base_clean(
        span: str, kind: str, line: str, start: int, end: int
    ) -> bool:
        if not span or any(ch in span for ch in "。！？.!?"):
            return False
        if kind == "book":
            # Only 《...》 is positive title evidence on its own; 「」/『』
            # are everyday dialogue quotes and get no free pass.
            return True
        # Standalone quoted lines and speech after a speaker colon are
        # dialogue, not name mentions, whatever they contain.
        remainder = (line[:start] + line[end:]).strip(" \t，。；！？.!?;：:")
        if not remainder:
            return False
        speaker_match = _SPEAKER_LINE_RE.match(line)
        if speaker_match is not None and start >= speaker_match.start(2):
            return False
        return True

    def _spans(line: str) -> list[tuple[str, str]]:
        found = [
            (m.start(), m.end(), m.group(1).strip(), "book")
            for m in _BOOK_TITLE_RE.finditer(line)
        ] + [
            (m.start(), m.end(), m.group(1).strip(), "other")
            for m in _OTHER_QUOTE_SPAN_RE.finditer(line)
        ] + [
            (m.start(), m.end(), m.group(1).strip(), "other")
            for m in _ASCII_QUOTED_SPAN_RE.finditer(line)
        ]
        return [
            (span, kind)
            for start, end, span, kind in sorted(found)
            if _span_base_clean(span, kind, line, start, end)
        ]

    for src_line, tgt_line in aligned:
        src_spans = _spans(src_line)
        tgt_spans = _spans(tgt_line)
        if len(src_spans) == 1 and len(tgt_spans) == 1:
            (src_span, src_kind), (tgt_span, tgt_kind) = src_spans[0], tgt_spans[0]
            # Pair-level evidence only: a 《》 title on either side, or an
            # English side that is a >=2-word strict Title Case name.
            # Single-word ordinary quotes ("Run", "Suoming") never pair.
            if (
                src_kind == "book"
                or tgt_kind == "book"
                or _is_strict_latin_name(src_span, min_tokens=2)
                or _is_strict_latin_name(tgt_span, min_tokens=2)
            ):
                harvest(src_span, tgt_span)

    # Bracketed bilingual names, positively bounded forms only: a
    # whole-line standalone ``name（译名）`` on both sides (one side retained
    # verbatim anchors the pair), or a Latin proper name annotated with a
    # pure-CJK name. Mid-sentence CJK brackets are never harvested.
    bracket_line_indexes: set[int] = set()

    def _whole_line_side_ok(token: str) -> bool:
        if not token:
            return False
        latin_tokens = _LATIN_TOKEN_RE.findall(token)
        if latin_tokens:
            return _is_strict_latin_name(" ".join(latin_tokens))
        # Pure CJK side: only a short standalone name, never a clause.
        return 1 <= len(token) <= 6

    def _whole_line_bracket(line: str) -> tuple[str, str] | None:
        candidate = _LIST_MARKER_RE.sub("", line.strip())
        match = _WHOLE_LINE_BRACKET_PARTS_RE.match(candidate)
        if match is None:
            return None
        left = match.group("left").strip()
        right = match.group("right").strip()
        if not (_whole_line_side_ok(left) and _whole_line_side_ok(right)):
            return None
        return (left, right) if left and right else None

    def _annotated_brackets(line: str) -> list[tuple[str, str]]:
        found: list[tuple[str, str]] = []
        for match in _ANNOTATED_LATIN_BRACKET_RE.finditer(line):
            latin = match.group("latin")
            # A sentence-initial capitalized function word (``In the Black
            # Shores（黑海岸）`` / ``The City of Echoes（回音城）``) is bridged
            # into the capture by the lowercase connector and would make
            # strict validation reject the whole name, skipping past the
            # bracket entirely. Strip leading function-word tokens by
            # offset (preserving the captured spacing) and validate the
            # remainder; possessive tokens are never stripped.
            start = 0
            for token in _LATIN_TOKEN_RE.finditer(latin):
                text = token.group(0)
                if "'" in text or "’" in text:
                    break
                if text.casefold() not in _ENGLISH_FUNCTION_WORDS:
                    break
                start = token.end()
            candidate = latin[start:].strip(" \t")
            if _is_strict_latin_name(candidate):
                found.append((candidate, match.group("cjk")))
        return found

    def _matches_whole_line_bracket(line: str) -> bool:
        candidate = _LIST_MARKER_RE.sub("", line.strip())
        return _WHOLE_LINE_BRACKET_PARTS_RE.match(candidate) is not None

    for line_index, (src_line, tgt_line) in enumerate(aligned):
        # A rejected bracket line must never re-enter via the short-title
        # fallback, so raw whole-line bracket shape alone marks the line.
        if _matches_whole_line_bracket(src_line) or _matches_whole_line_bracket(tgt_line):
            bracket_line_indexes.add(line_index)
        src_whole = _whole_line_bracket(src_line)
        tgt_whole = _whole_line_bracket(tgt_line)
        if src_whole is not None and tgt_whole is not None:
            src_left, src_right = src_whole
            tgt_left, tgt_right = tgt_whole
            if src_left == tgt_left and src_right != tgt_right:
                harvest(src_right, tgt_right)
            elif src_right == tgt_right and src_left != tgt_left:
                harvest(src_left, tgt_left)
            elif src_left == tgt_right and src_right == tgt_left:
                harvest(src_left, tgt_left)
            continue
        src_annotations = _annotated_brackets(src_line)
        tgt_annotations = _annotated_brackets(tgt_line)
        matched_latin = {
            latin for latin, _cjk in src_annotations
        } & {latin for latin, _cjk in tgt_annotations}
        for src_latin, src_cjk in src_annotations:
            if src_latin not in matched_latin:
                continue
            for tgt_latin, tgt_cjk in tgt_annotations:
                if tgt_latin == src_latin and tgt_cjk != src_cjk:
                    harvest(src_cjk, tgt_cjk)
        if src_annotations and not tgt_annotations:
            for latin, cjk in src_annotations:
                if cjk in tgt_line:
                    harvest(latin, cjk)
                elif latin in tgt_line:
                    harvest(cjk, latin)
        elif tgt_annotations and not src_annotations:
            for latin, cjk in tgt_annotations:
                if cjk in src_line:
                    harvest(cjk, latin)
                elif latin in src_line:
                    harvest(latin, cjk)

    # Whole-line short titles with sentence punctuation excluded. A line
    # already paired by brackets never also falls back to a title pair, and
    # dialogue-quoted lines (``“我们走”``) are speech, not titles.
    def _title_evidence(title: str, line: str) -> bool:
        stripped = line.strip()
        if (
            stripped.startswith(("“", '"', "「", "『"))
            and stripped.endswith(("”", '"', "」", "』"))
            and not stripped.startswith("《")
        ):
            return False
        latin_tokens = _LATIN_TOKEN_RE.findall(title)
        if latin_tokens and not _is_proper_latin_span(title):
            return False
        return True

    for line_index, (src_line, tgt_line) in enumerate(aligned):
        if line_index in bracket_line_indexes:
            continue
        src_title = _line_title_candidate(src_line)
        tgt_title = _line_title_candidate(tgt_line)
        if (
            src_title
            and tgt_title
            and len(src_title) <= 24
            and len(tgt_title) <= 24
            and not any(ch in src_title for ch in "，。；！？,.!?;:")
            and not any(ch in tgt_title for ch in "，。；！？,.!?;:")
            and _SPEAKER_LINE_RE.match(src_line) is None
            and _title_evidence(src_title, src_line)
            and _title_evidence(tgt_title, tgt_line)
        ):
            harvest(src_title, tgt_title)
    return tuple(harvested)


def extract_document_anchor(
    segments: Sequence[str],
    current_index: int,
    *,
    established_renderings: Sequence[tuple[str, str]] = (),
) -> DocumentAnchor:
    """The read-only anchor for segment ``current_index`` of ``segments``.

    Pure and deterministic, and bounded in work as well as in output: it reads
    at most ``ANCHOR_SEGMENT_WINDOW`` preceding segments for the heading and the
    entities, and the same number of segments at the start of the document for
    the title, so no call touches more than ``2 * ANCHOR_SEGMENT_WINDOW``
    segments however long the document is. ``topic`` is the first level-1
    heading in the document head (or, failing that, the first non-blank line of
    the first non-empty segment there); ``section_heading`` is the nearest
    Markdown heading in the window of preceding segments; ``active_entities``
    are quoted spans and Latin names that occur at least twice in that same
    window, most frequent and most recent first.

    ``segments`` are the document's segments in order (segment cores are what a
    caller has). ``current_index`` is the segment being translated. Out-of-range
    indices raise :class:`ValueError`: an anchor for a segment the caller does
    not have would silently describe the wrong place.
    """
    if not 0 <= current_index < len(segments):
        raise ValueError("current_index must address one of the given segments")
    window_start = max(0, current_index - ANCHOR_SEGMENT_WINDOW)
    preceding = list(segments[window_start:current_index])
    # The title belongs to the document's head, so both topic passes read the
    # same bounded prefix instead of walking every preceding segment.
    topic_scan = list(segments[: min(current_index, ANCHOR_SEGMENT_WINDOW)])
    topic = ""
    for segment in topic_scan:
        for line in segment.splitlines():
            match = _HEADING_RE.match(line)
            if match is not None and match.group(1) == "#":
                topic = match.group(2).strip()
                break
        if topic:
            break
    if not topic and preceding:
        for segment in topic_scan:
            candidate = _first_line_title(segment)
            if candidate:
                topic = candidate
                break
    heading = ""
    for segment in reversed(preceding):
        for line in reversed(segment.splitlines()):
            candidate = _heading_of(line)
            if candidate is not None:
                heading = candidate
                break
        if heading:
            break
    entities = _active_entities(preceding)
    return build_document_anchor(
        topic=topic,
        section_heading=heading,
        active_entities=entities,
        established_renderings=tuple(established_renderings),
    )
