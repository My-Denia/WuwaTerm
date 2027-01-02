"""Pure span and probe extraction for ``knowledge.db`` (no sqlite3, no I/O).

Every probe is paired with exact ``(start, end)`` Unicode scalar offsets in
the original text. The FTS5 phrase budget splits fairly between CJK and Latin
families so a long mixed-script paragraph never starves the minority script.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Sequence
from typing import Literal

from .normalize import has_cjk, normalize_text


_CJK_RUN_RE = re.compile(r"[\u3400-\u9fff]+")
_LATIN_TOKEN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9'_-]*")
_MIXED_ROLE_RE = re.compile(
    r"(?:[主副][Cc](?![A-Za-z0-9])|(?<![A-Za-z0-9+])0[+]1(?![A-Za-z0-9+]))"
)
_WHITESPACE_ONLY_RE = re.compile(r"[ \t\r\n]+")

FTS_HIGHLIGHT_OPEN = "\x02"
FTS_HIGHLIGHT_CLOSE = "\x03"

_MAX_SHORT_PROBES = 4096
_MAX_ALIAS_PROBES = 4096
MAX_FTS_PHRASES = 240

_EN_FTS_STOPWORDS: frozenset[str] = frozenset(
    "a about above actually after again all almost already also although always am an and any are "
    "around as ask at be because been before being below between both but by can cannot come could "
    "did do does doing done during each either enough even ever every few for from get give go got "
    "had has have having he her here him his how however i if in instead into is it its just keep "
    "know let like made make making many may me might more most much must my need neither never no "
    "not now of off often on one only or other others our out over own put rather really same say "
    "see she should since so some still such take than that the their them then there these they "
    "think this those though through to too try under unless until up upon us use used using usually "
    "very want was way ways we were what when where whether which while who whose why will with "
    "within without working works would yet you your".split()
)
_ZH_FUNCTION_CHARS: frozenset[str] = frozenset(
    "的了着过在是从把被让给对向和与跟或及而但就也都很太更最不没无非别再又还才刚"
    "已经正将要会能可该应须得想之其此这那哪什怎吗呢吧啊呀哦嗯啦嘛个些种件条次位"
    "点下上中里外前后左右来去到出进回起完掉开是有为比像如若虽因所则即既"
)
_ZH_STOP_TRIGRAMS: frozenset[str] = frozenset(
    "的时候 是不是 会不会 有没有 能不能 怎么样 为什么 怎么办 的话就 还可以 "
    "比较好 差不多 基本上 一般来说 其实就是 也就是说 多少钱 多少抽".split()
)


def _trimmed_span(text: str) -> tuple[str, tuple[int, int]] | None:
    stripped = text.strip()
    if not stripped:
        return None
    start = len(text) - len(text.lstrip())
    return stripped, (start, start + len(stripped))


def _add_span(
    bucket: dict[str, set[tuple[int, int]]],
    limit: int,
    value: str,
    span: tuple[int, int],
) -> None:
    if not value:
        return
    if value in bucket:
        bucket[value].add(span)
    elif len(bucket) < limit:
        bucket[value] = {span}


def _is_whitespace_gap(text: str, left_end: int, right_start: int) -> bool:
    return (
        left_end < right_start
        and _WHITESPACE_ONLY_RE.fullmatch(text[left_end:right_start]) is not None
    )


def iter_latin_token_spans(text: str) -> list[tuple[str, int, int]]:
    """Return ``(token, start, end)`` spans with outer single quotes trimmed."""
    tokens: list[tuple[str, int, int]] = []
    for match in _LATIN_TOKEN_RE.finditer(text):
        start, end = match.start(), match.end()
        while start < end and text[start] == "'":
            start += 1
        while end > start and text[end - 1] == "'":
            end -= 1
        if start < end:
            tokens.append((text[start:end], start, end))
    return tokens


def extract_short_ngram_probes(
    text: str,
) -> tuple[dict[str, set[tuple[int, int]]], dict[str, set[tuple[int, int]]]]:
    """Extract deduplicated ``{ngram: exact_source_spans}`` for bigrams and unigrams."""
    bigrams: dict[str, set[tuple[int, int]]] = {}
    unigrams: dict[str, set[tuple[int, int]]] = {}

    def record(value: str, span: tuple[int, int]) -> None:
        if len(value) == 2:
            _add_span(bigrams, _MAX_SHORT_PROBES, value, span)
        elif len(value) == 1:
            _add_span(unigrams, _MAX_SHORT_PROBES, value, span)

    if (trimmed := _trimmed_span(text)) is not None:
        record(normalize_text(trimmed[0]), trimmed[1])

    # U+3400..U+9FFF is NFKC/casefold/whitespace invariant; slice directly.
    for match in _CJK_RUN_RE.finditer(text):
        run, base = match.group(0), match.start()
        for idx in range(len(run) - 1):
            _add_span(bigrams, _MAX_SHORT_PROBES, run[idx : idx + 2], (base + idx, base + idx + 2))
        for idx, ch in enumerate(run):
            _add_span(unigrams, _MAX_SHORT_PROBES, ch, (base + idx, base + idx + 1))

    for match in _LATIN_TOKEN_RE.finditer(text):
        tok = match.group(0)
        if len(tok) <= 2:
            record(normalize_text(tok), (match.start(), match.end()))

    return bigrams, unigrams


def extract_alias_probes(text: str) -> dict[str, set[tuple[int, int]]]:
    """Extract deduplicated ``{alias_norm: exact_source_spans}`` from ``text``."""
    probes: dict[str, set[tuple[int, int]]] = {}

    if (trimmed := _trimmed_span(text)) is not None:
        _add_span(probes, _MAX_ALIAS_PROBES, normalize_text(trimmed[0]), trimmed[1])

    for match in _CJK_RUN_RE.finditer(text):
        run, base = match.group(0), match.start()
        _add_span(probes, _MAX_ALIAS_PROBES, run, (base, match.end()))
        for length in range(min(len(run), 8), 1, -1):
            for idx in range(len(run) - length + 1):
                _add_span(probes, _MAX_ALIAS_PROBES, run[idx : idx + length], (base + idx, base + idx + length))

    for match in _MIXED_ROLE_RE.finditer(text):
        _add_span(probes, _MAX_ALIAS_PROBES, normalize_text(match.group()), match.span())

    latin_tokens = iter_latin_token_spans(text)
    for token, start, end in latin_tokens:
        _add_span(probes, _MAX_ALIAS_PROBES, normalize_text(token), (start, end))
    for window in (2, 3, 4):
        for idx in range(len(latin_tokens) - window + 1):
            seg = latin_tokens[idx : idx + window]
            if all(_is_whitespace_gap(text, seg[p][2], seg[p + 1][1]) for p in range(window - 1)):
                s0, e1 = seg[0][1], seg[-1][2]
                _add_span(probes, _MAX_ALIAS_PROBES, normalize_text(text[s0:e1]), (s0, e1))

    return probes


def _is_stop_fts_probe(probe: str) -> bool:
    if has_cjk(probe):
        return len(probe) == 3 and (
            probe in _ZH_STOP_TRIGRAMS or all(ch in _ZH_FUNCTION_CHARS for ch in probe)
        )
    parts = [p.strip("'\"`.,!?;:()") for p in probe.split()]
    cleaned = [p for p in parts if p]
    return not cleaned or all(p.casefold() in _EN_FTS_STOPWORDS for p in cleaned)


def quote_fts5_phrase(term: str) -> str:
    return '"' + term.replace('"', '""') + '"'


def fair_probe_budget(cjk_count: int, latin_count: int, *, reserved: int = 0) -> tuple[int, int]:
    """Split ``MAX_FTS_PHRASES`` fairly between CJK and Latin probe families."""
    budget = max(MAX_FTS_PHRASES - reserved, 0)
    if cjk_count + latin_count <= budget:
        return cjk_count, latin_count
    share = budget // 2
    if cjk_count <= share:
        return cjk_count, min(latin_count, budget - cjk_count)
    if latin_count <= share:
        return min(cjk_count, budget - latin_count), latin_count
    return share, budget - share


def extract_fts_probes(text: str) -> list[tuple[str, tuple[tuple[int, int], ...]]]:
    """Extract FTS5 trigram probes paired with exact original ``(start, end)`` spans."""
    def add_fts(bucket: dict[str, set[tuple[int, int]]], value: str, span: tuple[int, int]) -> None:
        cleaned = value.strip()
        if len(cleaned) >= 3 and not _is_stop_fts_probe(cleaned):
            _add_span(bucket, MAX_FTS_PHRASES, cleaned, span)

    verbatim: dict[str, set[tuple[int, int]]] = {}
    if (trimmed := _trimmed_span(text)) is not None and 3 <= len(trimmed[0]) <= 24:
        add_fts(verbatim, trimmed[0], trimmed[1])

    cjk: dict[str, set[tuple[int, int]]] = {}
    for match in _CJK_RUN_RE.finditer(text):
        run, base = match.group(0), match.start()
        if len(run) >= 3:
            if len(run) <= 16:
                add_fts(cjk, run, (base, match.end()))
            for idx in range(len(run) - 2):
                add_fts(cjk, run[idx : idx + 3], (base + idx, base + idx + 3))

    latin: dict[str, set[tuple[int, int]]] = {}
    tokens = iter_latin_token_spans(text)
    for idx in range(len(tokens) - 1):
        if _is_whitespace_gap(text, tokens[idx][2], tokens[idx + 1][1]):
            s1, e2 = tokens[idx][1], tokens[idx + 1][2]
            add_fts(latin, text[s1:e2], (s1, e2))
    for token, start, end in tokens:
        add_fts(latin, token, (start, end))

    keep_cjk, keep_latin = fair_probe_budget(len(cjk), len(latin), reserved=len(verbatim))
    probes: list[tuple[str, tuple[tuple[int, int], ...]]] = []
    seen: set[str] = set()
    for bucket, keep in ((verbatim, len(verbatim)), (cjk, keep_cjk), (latin, keep_latin)):
        for idx, (probe, spans) in enumerate(bucket.items()):
            if idx >= keep:
                break
            if probe not in seen:
                seen.add(probe)
                probes.append((probe, tuple(sorted(spans))))
    return probes


def merge_intervals(intervals: list[tuple[int, int]]) -> list[tuple[int, int]]:
    if len(intervals) <= 1:
        return list(intervals)
    ordered = sorted(intervals)
    merged: list[tuple[int, int]] = [ordered[0]]
    for start, end in ordered[1:]:
        if start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def _highlighted_spans(highlighted: str) -> list[tuple[int, int]]:
    if FTS_HIGHLIGHT_OPEN not in highlighted:
        return []
    spans: list[tuple[int, int]] = []
    pos, open_pos = 0, None
    for ch in highlighted:
        if ch == FTS_HIGHLIGHT_OPEN:
            open_pos = pos
        elif ch == FTS_HIGHLIGHT_CLOSE:
            if open_pos is not None and pos > open_pos:
                spans.append((open_pos, pos))
            open_pos = None
        else:
            pos += 1
    return spans


def find_case_insensitive_spans(column_text: str, probe: str) -> list[tuple[int, int]] | None:
    """Return merged case-insensitive substring spans, or ``None`` if lengths shift."""
    if not column_text or not probe:
        return []
    col_folded, probe_folded = column_text.lower(), probe.lower()
    if len(col_folded) != len(column_text) or len(probe_folded) != len(probe):
        return None
    spans: list[tuple[int, int]] = []
    plen, pos = len(probe_folded), col_folded.find(probe_folded)
    while pos != -1:
        spans.append((pos, pos + plen))
        pos = col_folded.find(probe_folded, pos + 1)
    return merge_intervals(spans) if len(spans) > 1 else spans


def is_latin_word_char(ch: str) -> bool:
    return ch.isalnum() and not has_cjk(ch)


def classify_latin_probe_spans(
    column_text: str, spans: Sequence[tuple[int, int]], probe: str
) -> Literal["full", "prefix", "none"]:
    if not spans:
        return "none"
    col_len = len(column_text)
    upper = bool(probe) and probe[0].isupper()
    prefix_seen = False
    for start, end in spans:
        if not (0 <= start < end <= col_len):
            continue
        left_ok = start == 0 or not is_latin_word_char(column_text[start - 1])
        right_ok = end == col_len or not is_latin_word_char(column_text[end])
        if left_ok and right_ok:
            return "full"
        if left_ok and upper and len(probe) >= 3:
            prefix_seen = True
    return "prefix" if prefix_seen else "none"


def classify_latin_probe_column_match(
    column_text: str, highlighted: str, probe: str
) -> Literal["full", "prefix", "none"]:
    return classify_latin_probe_spans(column_text, _highlighted_spans(highlighted), probe)


def compute_partial_surface_coverage(
    surface: str, matched_probes: Collection[str]
) -> tuple[int, float]:
    """Compute unique matched character count and coverage ratio on ``surface``."""
    stripped = surface.strip()
    if not stripped:
        return 0, 0.0
    surface_cf = stripped.casefold()
    surf_len = len(surface_cf)
    intervals: list[tuple[int, int]] = []
    for probe in {p.strip() for p in matched_probes if p.strip()}:
        probe_cf = probe.casefold()
        is_cjk, upper = has_cjk(probe), probe[0].isupper()
        pos = surface_cf.find(probe_cf)
        while pos >= 0:
            end = pos + len(probe_cf)
            if is_cjk:
                intervals.append((pos, end))
                break
            left_ok = pos == 0 or not is_latin_word_char(surface_cf[pos - 1])
            right_ok = end == surf_len or not is_latin_word_char(surface_cf[end])
            if (left_ok and right_ok) or (left_ok and upper and len(probe) >= 3):
                intervals.append((pos, end))
                break
            pos = surface_cf.find(probe_cf, pos + 1)
    if not intervals:
        return 0, 0.0
    covered = sum(end - start for start, end in merge_intervals(intervals))
    return covered, min(1.0, covered / max(1, surf_len))


def compute_gloss_evidence_stats(
    text: str,
    probe_spans_map: dict[str, tuple[tuple[int, int], ...]],
    matched_probes: Collection[str],
) -> tuple[int, int]:
    """Compute ``(matched_char_len, distinct_feature_count)`` for a gloss hit."""
    seen_cf: set[str] = set()
    rep_spans: list[tuple[int, int]] = []
    features: set[str] = set()
    for probe in sorted(matched_probes):
        cleaned = probe.strip()
        probe_cf = cleaned.casefold()
        if not probe_cf or probe_cf in seen_cf:
            continue
        seen_cf.add(probe_cf)
        spans = probe_spans_map.get(probe)
        if has_cjk(cleaned):
            features.add(probe_cf)
            if spans:
                rep_spans.append(spans[0])
            continue
        tokens = [p.strip("'\"`.,!?;:()").casefold() for p in cleaned.split()]
        non_stop = [t for t in tokens if t and t not in _EN_FTS_STOPWORDS]
        if not non_stop:
            continue
        features.update(non_stop)
        if spans:
            if len(tokens) == len(non_stop):
                rep_spans.append(spans[0])
            else:
                b0, b1 = spans[0]
                for tok, t_s, t_e in iter_latin_token_spans(text[b0:b1]):
                    if tok.casefold() not in _EN_FTS_STOPWORDS:
                        rep_spans.append((b0 + t_s, b0 + t_e))
    if not rep_spans:
        return 0, len(features)
    text_len = len(text)
    total = sum(
        len(_WHITESPACE_ONLY_RE.sub("", text[s:e]))
        for s, e in merge_intervals(rep_spans)
        if 0 <= s < e <= text_len
    )
    return total, len(features)
