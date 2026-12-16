"""Normalization helpers for term matching."""

from __future__ import annotations

import re
import unicodedata
from functools import lru_cache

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


@lru_cache(maxsize=4096)
def _compose_pair(left: str, right: str) -> str | None:
    """Canonical composition of one pair, or ``None`` when it does not compose."""
    composed = unicodedata.normalize("NFC", left + right)
    return composed if len(composed) == 1 else None


def _canonical_order(items: list[tuple[str, int]]) -> list[tuple[str, int]]:
    """Apply canonical ordering to decomposed characters, keeping sources."""
    ordered: list[tuple[str, int]] = []
    pending: list[tuple[str, int]] = []
    for item in items:
        if unicodedata.combining(item[0]):
            pending.append(item)
        else:
            if pending:
                ordered.extend(
                    sorted(pending, key=lambda pair: unicodedata.combining(pair[0]))
                )
                pending.clear()
            ordered.append(item)
    if pending:
        ordered.extend(sorted(pending, key=lambda pair: unicodedata.combining(pair[0])))
    return ordered


def _canonical_compose(items: list[tuple[str, int]]) -> list[list]:
    """Compose canonically ordered characters, merging their source indexes."""
    composed: list[list] = []
    starter: int | None = None
    last_combining = 0
    for char, source in items:
        combining = unicodedata.combining(char)
        if starter is not None and (last_combining < combining or last_combining == 0):
            pair = _compose_pair(composed[starter][0], char)
            if pair is not None:
                composed[starter][0] = pair
                composed[starter][1].append(source)
                continue
        composed.append([char, [source]])
        if combining == 0:
            starter = len(composed) - 1
        last_combining = combining
    return composed


def _nfkc_source_spans(value: str) -> tuple[str, list[int], list[int]]:
    """NFKC text plus each source character's span in it.

    ``starts[i]..ends[i]`` is where ``value[i]`` ended up. Compatibility
    decomposition can expand one character into several and canonical
    composition can merge several into one, so the two strings do not share
    indexes.
    """
    decomposed = [
        (part, index)
        for index, char in enumerate(value)
        for part in unicodedata.normalize("NFKD", char)
    ]
    composed = _canonical_compose(_canonical_order(decomposed))
    text = "".join(char for char, _sources in composed)
    starts = [-1] * len(value)
    ends = [-1] * len(value)
    for position, (_char, sources) in enumerate(composed):
        for source in sources:
            if starts[source] < 0:
                starts[source] = position
            ends[source] = position + 1
    return text, starts, ends


def _lf_matching_view(normalized: str) -> tuple[str, list[tuple[int, int]]]:
    """LF-only matching text plus each matching character's NFKC span."""
    pieces: list[str] = []
    origins: list[tuple[int, int]] = []
    position = 0
    for match in LINE_BREAK_RE.finditer(normalized):
        for index in range(position, match.start()):
            pieces.append(normalized[index])
            origins.append((index, index + 1))
        pieces.append("\n")
        origins.append((match.start(), match.end()))
        position = match.end()
    for index in range(position, len(normalized)):
        pieces.append(normalized[index])
        origins.append((index, index + 1))
    return "".join(pieces), origins


def _wrapper_spans(matching: str) -> list[tuple[int, int]]:
    """Merged spans of every existing wrapper pattern in the matching copy."""
    spans = sorted(
        match.span()
        for pattern in _WRAPPER_PATTERNS
        for match in pattern.finditer(matching)
        if match.end() > match.start()
    )
    merged: list[tuple[int, int]] = []
    for start, end in spans:
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    return merged


def _horizontal_space(char: str) -> bool:
    return char.isspace() and char not in "\n\r"


def _deletion_ranges(deleted: bytearray) -> list[tuple[int, int]]:
    ranges: list[tuple[int, int]] = []
    index = 0
    while index < len(deleted):
        if not deleted[index]:
            index += 1
            continue
        start = index
        while index < len(deleted) and deleted[index]:
            index += 1
        ranges.append((start, index))
    return ranges


def _extend_deletion_seams(
    value: str, ranges: list[tuple[int, int]]
) -> list[tuple[int, int]]:
    """Absorb the horizontal whitespace a marker deletion exposes.

    Whitespace after the marker always goes, so ``line #spoiler`` does not keep
    a trailing space. Whitespace before it goes only at a line edge, so words
    on both sides of a deleted marker keep one separating space.
    """
    extended: list[tuple[int, int]] = []
    for start, end in ranges:
        line_start = value.rfind("\n", 0, start) + 1
        line_end = value.find("\n", end)
        if line_end < 0:
            line_end = len(value)
        elif line_end > line_start and value[line_end - 1] == "\r":
            line_end -= 1
        # Walk out over the adjacent whitespace instead of scanning the whole
        # line: the walk is exactly what may be absorbed, so the total stays
        # linear in the text length.
        left = start
        while left > line_start and _horizontal_space(value[left - 1]):
            left -= 1
        right = end
        while right < line_end and _horizontal_space(value[right]):
            right += 1
        has_left = left > line_start
        has_right = right < line_end
        if not has_left or not has_right:
            start = left
        end = right
        if extended and start <= extended[-1][1]:
            extended[-1] = (extended[-1][0], max(end, extended[-1][1]))
        else:
            extended.append((start, end))
    return extended


def _drop_emptied_wrapper_lines(value: str, ranges: list[tuple[int, int]]) -> str:
    """Remove lines that only held wrapper furniture, keeping real blank lines."""
    contents: list[str] = []
    dropped: list[bool] = []
    line_start = 0
    range_index = 0
    for line in value.splitlines(keepends=True):
        line_end = line_start + len(line)
        while range_index < len(ranges) and ranges[range_index][1] <= line_start:
            range_index += 1
        index = range_index
        pieces: list[str] = []
        position = line_start
        touched = False
        while index < len(ranges) and ranges[index][0] < line_end:
            start, end = ranges[index]
            if end > line_start:
                touched = True
                pieces.append(value[position : max(start, line_start)])
                position = min(end, line_end)
            index += 1
        pieces.append(value[position:line_end])
        content = "".join(pieces)
        contents.append(content)
        dropped.append(touched and not content.strip())
        line_start = line_end
    # A dropped marker line between two blank lines leaves two blank lines;
    # keep a single paragraph separator by dropping the later one.
    for index in range(1, len(contents) - 1):
        if dropped[index] and not dropped[index - 1] and not dropped[index + 1]:
            if not contents[index - 1].strip() and not contents[index + 1].strip():
                dropped[index + 1] = True
    return "".join(
        content for content, drop in zip(contents, dropped) if not drop
    )


def _trim_blank_edges(value: str) -> str:
    lines = value.splitlines(keepends=True)
    while lines and not lines[0].strip():
        lines.pop(0)
    while lines and not lines[-1].strip():
        lines.pop()
    return "".join(lines)


def _strip_wrapper_spans_preserving_source(value: str) -> str:
    """Remove wrapper markers from ``value`` without rewriting the rest."""
    normalized, starts, ends = _nfkc_source_spans(value)
    matching, origins = _lf_matching_view(normalized)
    spans = _wrapper_spans(matching)
    if not spans:
        return value
    covered = bytearray(len(normalized))
    for start, end in spans:
        low = origins[start][0]
        high = origins[end - 1][1]
        covered[low:high] = b"\x01" * (high - low)
    # A source character goes only when its whole normalized output is inside
    # a wrapper span; a character that merely overlaps one stays, so a marker
    # boundary can never truncate body text.
    deleted = bytearray(len(value))
    for index in range(len(value)):
        start, end = starts[index], ends[index]
        if start >= 0 and end > start and 0 not in covered[start:end]:
            deleted[index] = 1
    ranges = _extend_deletion_seams(value, _deletion_ranges(deleted))
    if not ranges:
        return value
    result = _drop_emptied_wrapper_lines(value, ranges)
    result = _trim_blank_edges(result)
    return result.rstrip(LINE_BREAKS)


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
