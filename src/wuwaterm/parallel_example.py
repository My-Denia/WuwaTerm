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


def valid_pair(item: ParallelExample) -> bool:
    if (
        item.match_kind not in ("exact", "near", "related")
        or not re.fullmatch(r"[\w.:-]{1,160}", item.text_key)
        or len(item.source_fragment) > 48
    ):
        return False
    for side in (item.zh, item.en, item.source_fragment or None):
        if side is not None and (
            len(side) > 600 or not side.strip() or re.search(r"[\x00\ud800-\udfff<>{}]", side)
            or _DEVELOPER_TEXT.search(side) or extract_placeholders(side)
        ):
            return False
    return normalize_text(item.zh) != normalize_text(item.en) and numbers_match(item.zh, item.en)


def is_label(item: ParallelExample) -> bool:
    return len(item.en.split()) < 4 and not re.search(r"[。！？.!?]", item.zh + item.en)


def render_parallel_example(item: ParallelExample) -> str | None:
    """Serialize only complete evidence. Source keys stay local to the reader."""
    if is_label(item) or not valid_pair(item):
        return None
    row = dict(match_kind=item.match_kind, zh=item.zh, en=item.en)
    if item.source_fragment:
        row["source_fragment"] = item.source_fragment
    encoded = json.dumps(row, ensure_ascii=False, separators=(",", ":"))
    return encoded if len(encoded) <= 900 else None
