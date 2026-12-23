"""Build-only pinyin helpers for generated dictionary rows."""

from __future__ import annotations

from pypinyin import Style, lazy_pinyin

from .normalize import has_cjk, normalize_ascii


def pinyin_forms(value: str) -> tuple[str, str]:
    if not has_cjk(value):
        return "", ""
    parts = lazy_pinyin(value, style=Style.NORMAL, errors="ignore")
    return normalize_ascii("".join(parts)), normalize_ascii("".join(part[:1] for part in parts))


def pinyin_for(value: str) -> str:
    return pinyin_forms(value)[0]


def pinyin_abbrev_for(value: str) -> str:
    return pinyin_forms(value)[1]
