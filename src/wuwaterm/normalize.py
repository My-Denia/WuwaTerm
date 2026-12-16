"""Normalization helpers for term matching."""

from __future__ import annotations

import re
import unicodedata

# Match str.splitlines(), including a CRLF pair as one line ending.
LINE_BREAKS = "\n\r\v\f\x1c\x1d\x1e\x85\u2028\u2029"
LINE_BREAK_RE = re.compile(r"\r\n|[" + LINE_BREAKS + "]")
TAG_RE = re.compile(r"<[^>]+>")
SPACE_RE = re.compile(r"\s+")
# Marker-form matching only. Both patterns once matched bare words anywhere,
# which deleted real prose ("Wuthering Waves 2.1 brings..." lost its subject,
# "Major spoilers ahead" became "Majors ahead") and mangled URLs like
# example.com/ww2.0. Bracketed/hashtag tags still strip anywhere in a line;
# bare word forms only as a line-leading label or a whole decorated line.
_VERSION_TAG_CORE = r"(?:ww|wuthering\s*waves)\s*\d+(?:\.\d+){1,2}"
VERSION_TAG_RE = re.compile(
    rf"(?im)(?:[\[(（【]\s*{_VERSION_TAG_CORE}\s*[\])）】])|(?:^\s*{_VERSION_TAG_CORE}\s*$)"
)
_SPOILER_WORDS = r"(?:spoilers|spoiler|spoliers|spolier|剧透)"
SPOILER_RE = re.compile(
    rf"(?im)(?:[\[(（【]\s*{_SPOILER_WORDS}\s*[:：-]?\s*[\])）】])"
    # Horizontal whitespace only ([^\S\n]): a plain \s* here would consume the
    # newline after a line-ending "#spoiler" and merge adjacent content lines.
    # Require a boundary after the keyword (no word character, and no hyphen
    # followed by non-whitespace) so "#spoilersafe", "#spoiler-free", and
    # "#剧透警告" are preserved while "#spoiler- 今汐" and "#剧透：今汐" strip.
    rf"|(?:#{_SPOILER_WORDS}(?!\w|-(?=\S))[^\S\n]*(?:[:：]|-(?=\s|$))?[^\S\n]*)"
    rf"|(?:^\s*{_SPOILER_WORDS}\s*[:：-]\s*)"
    rf"|(?:^[\s*_#-]*{_SPOILER_WORDS}[\s*_#:：-]*$)"
)
# Horizontal whitespace only ([^\S\n]) so blank paragraph separators before a
# quoted line are preserved rather than swallowed across lines.
QUOTE_BAR_RE = re.compile(
    r"(?m)^[^\S\n]*(?:[|｜│┃▌▍▏]+[^\S\n]*|>{1,}(?:[^\S\n]+|$))+"
)
BLANK_LINES_RE = re.compile(r"\n{3,}")
# CJK Ext A, CJK Unified, CJK Compatibility Ideographs, CJK Ext B-F.
CJK_RE = re.compile(r"[㐀-䶿一-鿿豈-﫿\U00020000-\U0002ebef]")
LATIN_RE = re.compile(r"[A-Za-z]")
_NON_ASCII_ALNUM_RE = re.compile(r"[^0-9A-Za-z]+")


def strip_markup(value: str) -> str:
    value = TAG_RE.sub("", value)
    value = value.replace("\\n", "\n")
    return value.strip()


def clean_source_text(value: str) -> str:
    value = strip_markup(value)
    if value.startswith("dnt/"):
        value = value[4:]
    return value.strip()


def normalize_text(value: str) -> str:
    value = unicodedata.normalize("NFKC", value)
    value = SPACE_RE.sub("", value)
    return value.casefold()


def layout_text(value: str) -> str:
    """LF-only view for translation layout checks, never for source offsets."""
    return LINE_BREAK_RE.sub("\n", value)


def normalize_prose_text(value: str) -> str:
    """Normalize line endings and spacing while preserving user prose verbatim.

    Generic Core translation uses this path so line-leading comparators
    (``>50%``), hashtags (``#spoilersafe``), and version headers
    (``[Wuthering Waves 3.7]``) are never silently deleted outside explicit
    Telegram wrapper cleanup.
    """
    value = unicodedata.normalize("NFKC", value)
    value = value.replace("\r\n", "\n").replace("\r", "\n")
    lines = [SPACE_RE.sub(" ", line).strip() for line in value.splitlines()]
    value = "\n".join(lines)
    value = BLANK_LINES_RE.sub("\n\n", value)
    return value.strip()


def strip_telegram_wrapper_noise(
    value: str, *, keep_paragraphs: bool = False, preserve_source: bool = False
) -> str:
    """Strip explicit Telegram screenshot/wrapper markers before translation.

    Paragraph blank lines are always kept (``normalize_prose_text``).
    ``keep_paragraphs`` no longer changes the result; it is accepted only so
    existing adapter calls (``keep_paragraphs=True``) keep working.

    The default returns the folded NFKC view: line endings are unified,
    whitespace is collapsed, and the text is stripped. Released adapters
    (Telegram 0.14.0 and earlier) also use that view to resolve translation
    direction, so it stays the default.

    ``preserve_source=True`` is the fidelity path. Wrapper markers are located
    on the same NFKC copy, but only their exact source spans are removed; every
    other character keeps its source form, including full-width punctuation,
    consecutive whitespace, indentation, paragraph blank lines, emoji and
    combining sequences. Adapters that need both views call this twice: keep
    the default result for direction and pass ``preserve_source=True`` for the
    text sent to Core. Adopt the fidelity path for the request text once the
    adapter resolves direction from the default view; the folded default can
    retire when no supported adapter sends its result to Core as source text.
    """

    if preserve_source:
        return _strip_wrapper_spans_preserving_source(value)
    value = unicodedata.normalize("NFKC", value)
    value = value.replace("\r\n", "\n").replace("\r", "\n")
    value = VERSION_TAG_RE.sub("", value)
    value = SPOILER_RE.sub("", value)
    value = QUOTE_BAR_RE.sub("", value)
    return normalize_prose_text(value)


_WRAPPER_PATTERNS = (VERSION_TAG_RE, SPOILER_RE, QUOTE_BAR_RE)


def match_view(
    source: str, *, cuts: set[int] | None = None, normalize: bool = True
) -> tuple[str, dict[int, int], dict[int, int]]:
    """Case-sensitive retrieval text with boundaries in the visible source.

    Returns ``(text, original, normalized)``: the view, its view-offset to
    source-offset map, and the reverse. A compatibility expansion may contain
    several apparent words; only its outer boundaries can delimit a real
    source span. Never fold spaces or combine marks across a protected segment
    boundary (``cuts``). An already-normalized source keeps the identity fast
    path, and both maps stay empty.
    """
    text = source
    original: dict[int, int] = {}
    normalized: dict[int, int] = {}
    if not normalize or (
        unicodedata.is_normalized("NFKC", source)
        and not re.search(r"[^\S\n ]|  ", source)
    ):
        return text, original, normalized
    pieces: list[str] = []
    start = offset = 0
    original[0] = normalized[0] = 0
    while start < len(source):
        end = start + 1
        if source[start] in LINE_BREAKS:
            piece = "\n"
            if source.startswith("\r\n", start):
                if cuts and end in cuts:
                    # A tag can fall between CR and LF. Keep its boundary
                    # addressable without inventing a second line break.
                    piece = " "
                else:
                    end += 1
        elif source[start].isspace():
            while (
                end < len(source) and not (cuts and end in cuts)
                and source[end].isspace() and source[end] not in LINE_BREAKS
            ):
                end += 1
            piece = " "
        else:
            while (
                end < len(source) and not (cuts and end in cuts)
                and unicodedata.combining(source[end])
            ):
                end += 1
            piece = unicodedata.normalize("NFKC", source[start:end])
        pieces.append(piece)
        offset += len(piece)
        original[offset] = end
        normalized[end] = offset
        start = end
    text = "".join(pieces)
    return text, original, normalized


def _horizontal_space(char: str) -> bool:
    return char.isspace() and char not in LINE_BREAKS


def _merge_wrapper_blocks(value: str, spans: list[tuple[int, int]]) -> list[list[int]]:
    """Merge markers that are adjacent or separated only by horizontal space.

    Each block is ``[start, end, last_gap]``. ``last_gap`` is the index of the
    last whitespace character that sat *between* two markers, never one from
    inside a marker: only explicit non-marker intervals may supply a
    separator. ``spans`` is in finditer order, so no sorting is needed. A line
    break between two markers keeps them apart.
    """
    blocks: list[list[int]] = []
    for start, end in spans:
        if blocks and all(
            _horizontal_space(char) for char in value[blocks[-1][1] : start]
        ):
            if start > blocks[-1][1]:
                blocks[-1][2] = start - 1
            blocks[-1][1] = max(blocks[-1][1], end)
        else:
            blocks.append([start, end, -1])
    return blocks


def _extend_deletion_seams(value: str, blocks: list[list[int]]) -> list[list[int]]:
    """Turn wrapper blocks into deletion ranges, keeping one separator.

    A block with content on both sides keeps exactly one whitespace character
    taken only from outside the markers: the right outer run, else the last
    gap between markers, else the left outer run. Without such whitespace the
    block is deleted as it is, so adjacent markers never invent a space. At a
    line edge the exposed whitespace is absorbed. Lines are split on every
    LINE_BREAKS kind, and each walk only covers the whitespace it may absorb,
    so the work stays linear in the text length.
    """
    ranges: list[list[int]] = []
    offset = 0
    index = 0
    for line in value.splitlines(keepends=True):
        line_end = offset + len(line)
        content_end = offset + len(line.rstrip(LINE_BREAKS))
        while index < len(blocks) and blocks[index][1] <= offset:
            index += 1
        local = index
        while local < len(blocks) and blocks[local][0] < line_end:
            start, end, gap = blocks[local]
            left = max(start, offset)
            while left > offset and _horizontal_space(value[left - 1]):
                left -= 1
            right = min(end, content_end)
            while right < content_end and _horizontal_space(value[right]):
                right += 1
            has_left = left > offset
            has_right = right < content_end
            keep = -1
            if has_left and has_right:
                if right > end:
                    keep = right - 1
                elif gap >= start:
                    keep = gap
                elif left < start:
                    keep = start - 1
            if keep < left:
                ranges.append([left, right])
            else:
                if keep > left:
                    ranges.append([left, keep])
                if keep + 1 < right:
                    ranges.append([keep + 1, right])
            local += 1
        offset = line_end
    return ranges


def _drop_emptied_wrapper_lines(value: str, ranges: list[list[int]]) -> str:
    """Remove only lines whose real content the wrapper deletion emptied."""
    kept: list[str] = []
    offset = 0
    index = 0
    for line in value.splitlines(keepends=True):
        line_end = offset + len(line)
        while index < len(ranges) and ranges[index][1] <= offset:
            index += 1
        local = index
        pieces: list[str] = []
        position = offset
        touched = False
        while local < len(ranges) and ranges[local][0] < line_end:
            start, end = ranges[local]
            if end > offset:
                touched = True
                pieces.append(value[position : max(start, offset)])
                position = min(end, line_end)
            local += 1
        pieces.append(value[position:line_end])
        content = "".join(pieces)
        had_content = bool(line.rstrip(LINE_BREAKS).strip())
        if not (touched and had_content and not content.strip()):
            kept.append(content)
        offset = line_end
    return "".join(kept)


def _strip_wrapper_round(value: str, pattern: re.Pattern[str]) -> str:
    """Remove one wrapper kind; the next kind then sees the remaining text."""
    text, original, _normalized = match_view(value)
    spans: list[tuple[int, int]] = []
    for match in pattern.finditer(text):
        start, end = match.span()
        while start < end and text[start].isspace():
            start += 1
        while end > start and text[end - 1].isspace():
            end -= 1
        if start >= end:
            continue
        if original:
            # Only a fully mapped range may be deleted; a boundary inside a
            # compatibility expansion would otherwise truncate its source.
            if start not in original or end not in original:
                continue
            start, end = original[start], original[end]
        spans.append((start, end))
    if not spans:
        return value
    blocks = _merge_wrapper_blocks(value, spans)
    ranges = _extend_deletion_seams(value, blocks)
    if not ranges:
        return value
    return _drop_emptied_wrapper_lines(value, ranges)


def _strip_wrapper_spans_preserving_source(value: str) -> str:
    """Remove wrapper markers from ``value`` without rewriting the rest."""
    for pattern in _WRAPPER_PATTERNS:
        value = _strip_wrapper_round(value, pattern)
    return value


def normalize_ascii(value: str) -> str:
    if not value.isascii():
        value = unicodedata.normalize("NFKD", value)
        value = "".join(ch for ch in value if not unicodedata.combining(ch))
    value = _NON_ASCII_ALNUM_RE.sub("", value)
    return value.casefold()


def count_cjk(text: str) -> int:
    return len(CJK_RE.findall(text))


def count_latin(text: str) -> int:
    return len(LATIN_RE.findall(text))


def has_cjk(text: str) -> bool:
    """True when the text contains at least one CJK ideograph.

    Used to pick translation direction: Chinese source -> English (the
    default), English/Latin source -> Chinese.
    """
    return CJK_RE.search(text) is not None
