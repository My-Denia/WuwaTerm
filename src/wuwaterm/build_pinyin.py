"""Build-only pinyin helpers for generated dictionary rows."""

from __future__ import annotations

from pypinyin import Style, lazy_pinyin

from .normalize import has_cjk, normalize_ascii


def pinyin_for(value: str) -> str:
    if not has_cjk(value):
        return ""
    return normalize_ascii(
        "".join(lazy_pinyin(value, style=Style.NORMAL, errors="ignore"))
    )


def pinyin_abbrev_for(value: str) -> str:
    if not has_cjk(value):
        return ""
    parts = lazy_pinyin(value, style=Style.FIRST_LETTER, errors="ignore")
    return normalize_ascii("".join(parts))
