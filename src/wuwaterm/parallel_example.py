"""Storage-independent parallel evidence and prompt validation."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass

from .normalize import normalize_text
from .structural_checks import check_segment_structure, extract_placeholders


@dataclass(frozen=True)
class ParallelExample:
    text_key: str
    zh: str
    en: str
    match_kind: str
    source_fragment: str = ""
    skill: tuple[str, str] | None = None
    skill_of: tuple[str, str] | None = None


_DEVELOPER_TEXT = re.compile(
    r"(?<![a-z])(?:dnt|tba|tbd|todo|placeholder)(?![a-z])|test(?:/|1-)|"
    r"测试(?:文本|用例)|prefabtextitem_empty|^\s*(?:test|测试)(?:\s|[:：.!。]|$)", re.I
)


def numbers_match(source: str, candidate: str) -> bool:
    if not re.search(r"\d", source) and not re.search(r"\d", candidate):
        return True
    return not any(
        finding.rule_id in ("number_missing", "number_unexpected")
        for finding in check_segment_structure(source, candidate).findings
    )


def _valid_pair(item: ParallelExample) -> bool:
    effect = item.match_kind in ("skill_resume", "skill_describe")
    if effect:
        if not item.skill or not item.skill_of or not item.source_fragment:
            return False
    elif item.skill or item.skill_of:
        return False
    if (
        (not effect and item.match_kind not in ("exact", "near", "related"))
        or not re.fullmatch(r"[\w.:-]{1,160}", item.text_key)
        or (not effect and len(item.source_fragment) > 48)
    ):
        return False
    names = (*(item.skill or ()), *(item.skill_of or ()))
    if any(len(name) > 100 for name in names):
        return False
    for side in (item.zh, item.en, item.source_fragment or None, *names):
        if side is not None and (
            len(side) > 600 or not side.strip() or re.search(r"[\x00\ud800-\udfff<>{}]", side)
            or _DEVELOPER_TEXT.search(side) or extract_placeholders(side)
        ):
            return False
    return normalize_text(item.zh) != normalize_text(item.en) and numbers_match(item.zh, item.en)


def render_parallel_example(item: ParallelExample) -> str | None:
    """Serialize only complete evidence. Source keys stay local to the reader."""
    if len(item.en.split()) < 4 and not re.search(r"[。！？.!?]", item.zh + item.en):
        return None
    if not _valid_pair(item):
        return None
    row: dict[str, object] = dict(match_kind=item.match_kind, zh=item.zh, en=item.en)
    if item.skill and item.skill_of:
        row["skill"] = dict(zh=item.skill[0], en=item.skill[1])
        row["skill_of"] = dict(zh=item.skill_of[0], en=item.skill_of[1])
    if item.source_fragment:
        row["source_fragment"] = item.source_fragment
    encoded = json.dumps(row, ensure_ascii=False, separators=(",", ":"))
    return encoded if len(encoded) <= 900 else None
