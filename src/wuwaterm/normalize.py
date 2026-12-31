"""Normalization helpers for term matching."""

from __future__ import annotations

import re
import unicodedata

# Match str.splitlines(), including a CRLF pair as one line ending.
LINE_BREAKS = "\n\r\v\f\x1c\x1d\x1e\x85\u2028\u2029"
LINE_BREAK_RE = re.compile(r"\r\n|[" + LINE_BREAKS + "]")
TAG_RE = re.compile(r"<[^>]+>")
SPACE_RE = re.compile(r"\s+")
BLANK_LINES_RE = re.compile(r"\n{3,}")
# CJK Ext A, CJK Unified, CJK Compatibility Ideographs, CJK Ext B-F.
CJK_RE = re.compile(r"[㐀-䶿一-鿿豈-﫿\U00020000-\U0002ebef]")
LATIN_RE = re.compile(r"[A-Za-z]")
_NON_ASCII_ALNUM_RE = re.compile(r"[^0-9A-Za-z]+")


def has_isolated_surrogate(text: str) -> bool:
    return any("\ud800" <= char <= "\udfff" for char in text)


def has_surrogate_or_nul(text: str) -> bool:
    return "\x00" in text or has_isolated_surrogate(text)


def is_cjk_character(char: str) -> bool:
    """Matching range for one character, narrower than direction detection."""
    return "\u3400" <= char <= "\u9fff"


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
    (``[Wuthering Waves 3.7]``) are never silently deleted.
    """
    value = unicodedata.normalize("NFKC", value)
    value = value.replace("\r\n", "\n").replace("\r", "\n")
    lines = [SPACE_RE.sub(" ", line).strip() for line in value.splitlines()]
    value = "\n".join(lines)
    value = BLANK_LINES_RE.sub("\n\n", value)
    return value.strip()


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
