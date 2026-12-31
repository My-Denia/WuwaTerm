"""Pure span and probe extraction for the companion ``knowledge.db`` reader.

Every probe ``knowledge_db`` hands to SQLite is derived here: the exact-substring
alias probes, the bounded 1/2-gram probes, and the FTS5 trigram phrases, each
paired with the exact ``(start, end)`` span it came from in the original text.

This is a pure matching layer: it imports no ``sqlite3``, opens no file and holds
no state, so probe shapes and budgets can be reasoned about and tested without a
database. ``knowledge_db`` keeps only the storage-coupled reader.

Probe budget: the FTS5 phrase budget is split fairly between the CJK and the
Latin probe family. Charging every phrase to one insertion order let the CJK
3-grams of a long mixed-script paragraph fill the whole budget first, so the
Latin entity or skill name appearing once in that paragraph was never probed
and could not be recalled at all. Each family now keeps half the budget before
the other family's overflow is served.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Sequence
from typing import Literal

from .normalize import has_cjk, normalize_text


_CJK_RUN_RE = re.compile(r"[\u3400-\u9fff]+")
_LATIN_TOKEN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9'_-]*")
_WHITESPACE_ONLY_RE = re.compile(r"[ \t\r\n]+")

# FTS5 ``highlight()`` markers used to recover exact match offsets from SQLite.
FTS_HIGHLIGHT_OPEN = "\x02"
FTS_HIGHLIGHT_CLOSE = "\x03"

_MAX_SHORT_UNIGRAM_PROBES = 4096
_MAX_SHORT_BIGRAM_PROBES = 4096
_MAX_ALIAS_PROBES = 4096
MAX_FTS_PHRASES = 240

# Lightweight deterministic English function/stopword list (~130 words) used to
# suppress noise FTS5 probes (e.g. "for" -> "Forest", "can" -> "Cantarella",
# "on the" -> "Dreamin' on the Edge") while keeping content terms intact.
_EN_FTS_STOPWORDS: frozenset[str] = frozenset(
    {
        "a", "about", "above", "actually", "after", "again", "all", "almost",
        "already", "also", "although", "always", "am", "an", "and", "any", "are",
        "around", "as", "ask", "at", "be", "because", "been", "before", "being",
        "below", "between", "both", "but", "by", "can", "cannot", "come", "could",
        "did", "do", "does", "doing", "done", "during", "each", "either", "enough",
        "even", "ever", "every", "few", "for", "from", "get", "give", "go", "got",
        "had", "has", "have", "having", "he", "her", "here", "him", "his", "how",
        "however", "i", "if", "in", "instead", "into", "is", "it", "its", "just",
        "keep", "know", "let", "like", "made", "make", "making", "many", "may",
        "me", "might", "more", "most", "much", "must", "my", "need", "neither",
        "never", "no", "not", "now", "of", "off", "often", "on", "one", "only",
        "or", "other", "others", "our", "out", "over", "own", "put", "rather",
        "really", "same", "say", "see", "she", "should", "since", "so", "some",
        "still", "such", "take", "than", "that", "the", "their", "them", "then",
        "there", "these", "they", "think", "this", "those", "though", "through",
        "to", "too", "try", "under", "unless", "until", "up", "upon", "us", "use",
        "used", "using", "usually", "very", "want", "was", "way", "ways", "we",
        "were", "what", "when", "where", "whether", "which", "while", "who",
        "whose", "why", "will", "with", "within", "without", "working", "works",
        "would", "yet", "you", "your",
    }
)

# Pure Chinese function characters and common pure-function 3-grams filtered
# from FTS5 probes so everyday grammatical glue (e.g. "的时候", "是不是")
# never fires spurious gloss matches.
_ZH_FUNCTION_CHARS: frozenset[str] = frozenset(
    "的了着过在是从把被让给对向和与跟或及而但就也都很太更最不没无非别再又还才刚"
    "已经正将要会能可该应须得想之其此这那哪什怎吗呢吧啊呀哦嗯啦嘛个些种件条次位"
    "点下上中里外前后左右来去到出进回起完掉开是有为比像如若虽因所则即既"
)
_ZH_STOP_TRIGRAMS: frozenset[str] = frozenset(
    {
        "的时候", "是不是", "会不会", "有没有", "能不能", "怎么样", "为什么",
        "怎么办", "的话就", "还可以", "比较好", "差不多", "基本上", "一般来说",
        "其实就是", "也就是说", "多少钱", "多少抽",
    }
)


def _trimmed_span(text: str) -> tuple[str, tuple[int, int]] | None:
    stripped = text.strip()
    if not stripped:
        return None
    start = len(text) - len(text.lstrip())
    return stripped, (start, start + len(stripped))


def _add_bounded_span(
    bucket: dict[str, set[tuple[int, int]]],
    limit: int,
    value: str,
    span: tuple[int, int],
) -> None:
    if value in bucket:
        bucket[value].add(span)
    elif len(bucket) < limit:
        bucket[value] = {span}


def _is_whitespace_gap(text: str, left_end: int, right_start: int) -> bool:
    """True only when ``text[left_end:right_start]`` is non-empty pure whitespace."""
    return (
        left_end < right_start
        and _WHITESPACE_ONLY_RE.fullmatch(text[left_end:right_start]) is not None
    )


def extract_short_ngram_probes(
    text: str,
) -> tuple[dict[str, set[tuple[int, int]]], dict[str, set[tuple[int, int]]]]:
    """Extract deduplicated ``{ngram: exact_source_spans}`` for bigrams and unigrams."""
    bigrams: dict[str, set[tuple[int, int]]] = {}
    unigrams: dict[str, set[tuple[int, int]]] = {}

    def record(value: str, span: tuple[int, int]) -> None:
        if len(value) == 2:
            _add_bounded_span(bigrams, _MAX_SHORT_BIGRAM_PROBES, value, span)
        elif len(value) == 1:
            _add_bounded_span(unigrams, _MAX_SHORT_UNIGRAM_PROBES, value, span)

    if (trimmed := _trimmed_span(text)) is not None:
        record(normalize_text(trimmed[0]), trimmed[1])

    for match in _CJK_RUN_RE.finditer(text):
        run, base = match.group(0), match.start()
        for idx in range(len(run) - 1):
            record(normalize_text(run[idx : idx + 2]), (base + idx, base + idx + 2))
        for idx, ch in enumerate(run):
            record(normalize_text(ch), (base + idx, base + idx + 1))

    for match in _LATIN_TOKEN_RE.finditer(text):
        record(normalize_text(match.group(0)), (match.start(), match.end()))

    return bigrams, unigrams


def iter_latin_token_spans(text: str) -> list[tuple[str, int, int]]:
    """Return ``(token, start, end)`` spans with outer single quotes trimmed.

    Preserves internal apostrophes (e.g. ``Tiger's``) while stripping wrapping
    quotes from phrases like ``'Electric Amplification'`` so exact alias and
    FTS probes match the bare entity name with exact source offsets.
    """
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


def _is_stop_fts_probe(probe: str) -> bool:
    """Return True when ``probe`` is pure English stopwords or Chinese glue."""
    if has_cjk(probe):
        if len(probe) == 3:
            if probe in _ZH_STOP_TRIGRAMS:
                return True
            if all(ch in _ZH_FUNCTION_CHARS for ch in probe):
                return True
        return False
    parts = [part.strip("'\"`.,!?;:()") for part in probe.split()]
    cleaned_parts = [part for part in parts if part]
    if not cleaned_parts:
        return True
    if all(part.casefold() in _EN_FTS_STOPWORDS for part in cleaned_parts):
        return True
    return False


def _highlighted_spans(highlighted: str) -> list[tuple[int, int]]:
    """Extract ``(start, end)`` offsets in the unhighlighted text from FTS5 markers."""
    if FTS_HIGHLIGHT_OPEN not in highlighted:
        return []
    spans: list[tuple[int, int]] = []
    plain_pos = 0
    open_pos: int | None = None
    for ch in highlighted:
        if ch == FTS_HIGHLIGHT_OPEN:
            open_pos = plain_pos
        elif ch == FTS_HIGHLIGHT_CLOSE:
            if open_pos is not None and plain_pos > open_pos:
                spans.append((open_pos, plain_pos))
            open_pos = None
        else:
            plain_pos += 1
    return spans


def merge_intervals(intervals: list[tuple[int, int]]) -> list[tuple[int, int]]:
    if len(intervals) <= 1:
        return list(intervals)
    ordered = sorted(intervals)
    merged: list[tuple[int, int]] = [ordered[0]]
    for start, end in ordered[1:]:
        prev_start, prev_end = merged[-1]
        if start <= prev_end:
            merged[-1] = (prev_start, max(prev_end, end))
        else:
            merged.append((start, end))
    return merged


def find_case_insensitive_spans(
    column_text: str,
    probe: str,
) -> list[tuple[int, int]] | None:
    """Return merged case-insensitive substring spans, or ``None`` if casefolding shifts indices."""
    if not column_text or not probe:
        return []
    col_folded = column_text.casefold()
    probe_folded = probe.casefold()
    if len(col_folded) != len(column_text) or len(probe_folded) != len(probe):
        return None
    spans: list[tuple[int, int]] = []
    plen = len(probe_folded)
    pos = col_folded.find(probe_folded)
    while pos != -1:
        spans.append((pos, pos + plen))
        pos = col_folded.find(probe_folded, pos + 1)
    return merge_intervals(spans) if len(spans) > 1 else spans


def is_latin_word_char(ch: str) -> bool:
    """True when ``ch`` continues a Latin/numeric word (blocks a word boundary)."""
    return ch.isalnum() and not has_cjk(ch)


def classify_latin_probe_spans(
    column_text: str,
    spans: Sequence[tuple[int, int]],
    probe: str,
) -> Literal["full", "prefix", "none"]:
    if not spans:
        return "none"
    col_len = len(column_text)
    probe_starts_upper = bool(probe) and probe[0].isupper()
    prefix_seen = False
    for start, end in spans:
        if not (0 <= start < end <= col_len):
            continue
        left_ok = start == 0 or not is_latin_word_char(column_text[start - 1])
        right_ok = end == col_len or not is_latin_word_char(column_text[end])
        if left_ok and right_ok:
            return "full"
        if left_ok and probe_starts_upper and len(probe) >= 3:
            prefix_seen = True
    return "prefix" if prefix_seen else "none"


# A capitalized word-start prefix hit really does mean the abbreviation of the
# official word in a short typed query (``Rejuv``, ``Firm``, ``Rejuv set``).
# Full announcement prose or a dialogue line is never that, so a prefix-only hit
# there needs a second probe on the same candidate to count as evidence.
def classify_latin_probe_column_match(
    column_text: str,
    highlighted: str,
    probe: str,
) -> Literal["full", "prefix", "none"]:
    """Classify a Latin FTS5 hit on one column as a word or a word-start prefix.

    ``"full"`` means both edges are word boundaries (``Heart`` in ``Qin Heart``).
    ``"prefix"`` means the match is only anchored at its left edge, which is the
    shape a capitalized abbreviation produces (``Rejuv`` -> ``Rejuvenating``,
    ``Firm`` -> ``Firmament``) and also the shape a full word produces inside a
    longer compound (``Heart`` -> ``Heartpour``). ``"none"`` rejects mid-word
    and suffix substrings (``server`` -> ``Observer``, ``limited`` ->
    ``Unlimited``, ``iOS`` -> ``Helios``, ``UID`` -> ``Guide``) and lowercase
    prefix noise (``for`` -> ``Forest``, ``can`` -> ``Cantarella``, ``share`` ->
    ``Shared``).
    """
    return classify_latin_probe_spans(
        column_text, _highlighted_spans(highlighted), probe
    )


def compute_partial_surface_coverage(
    surface: str,
    matched_probes: Collection[str],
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
        if not probe_cf:
            continue
        is_cjk_probe = has_cjk(probe)
        probe_starts_upper = probe[0].isupper()
        search_from = 0
        while True:
            pos = surface_cf.find(probe_cf, search_from)
            if pos < 0:
                break
            end = pos + len(probe_cf)
            if is_cjk_probe:
                intervals.append((pos, end))
                break
            left_ok = pos == 0 or not is_latin_word_char(surface_cf[pos - 1])
            right_ok = end == surf_len or not is_latin_word_char(surface_cf[end])
            if (left_ok and right_ok) or (left_ok and probe_starts_upper and len(probe) >= 3):
                intervals.append((pos, end))
                break
            search_from = pos + 1
    if not intervals:
        return 0, 0.0
    merged = merge_intervals(intervals)
    covered = sum(end - start for start, end in merged)
    return covered, min(1.0, covered / max(1, surf_len))


def compute_gloss_evidence_stats(
    text: str,
    probe_spans_map: dict[str, tuple[tuple[int, int], ...]],
    matched_probes: Collection[str],
) -> tuple[int, int]:
    """Compute ``(matched_char_len, distinct_feature_count)`` for a gloss hit.

    Deduplicates repeated occurrences of the same probe and counts distinct
    non-stopword content features so pairing a stopword with one content word
    (e.g. ``"the highest"`` + ``"highest"``) counts as 1 feature, not 2, and
    overlapping CJK 3-grams (e.g. ``不会继`` + ``会继承``) measure merged span
    length (4 chars).
    """
    seen_cf: set[str] = set()
    rep_spans: list[tuple[int, int]] = []
    content_features: set[str] = set()
    for probe in sorted(matched_probes):
        cleaned = probe.strip()
        probe_cf = cleaned.casefold()
        if not probe_cf or probe_cf in seen_cf:
            continue
        seen_cf.add(probe_cf)
        if has_cjk(cleaned):
            content_features.add(probe_cf)
            spans = probe_spans_map.get(probe)
            if spans:
                rep_spans.append(spans[0])
        else:
            tokens = [
                part.strip("'\"`.,!?;:()").casefold()
                for part in cleaned.split()
            ]
            non_stop = [tok for tok in tokens if tok and tok not in _EN_FTS_STOPWORDS]
            if not non_stop:
                continue
            content_features.update(non_stop)
            spans = probe_spans_map.get(probe)
            if spans:
                # Only count spans from single-token content probes or multi-word
                # probes whose tokens are all content words so "the highest" does
                # not add "the"'s 3 chars to "highest".
                if len(tokens) == len(non_stop):
                    rep_spans.append(spans[0])
                else:
                    # Attribute only the content-token sub-spans inside the bigram.
                    base_start, base_end = spans[0]
                    seg = text[base_start:base_end]
                    for tok, t_s, t_e in iter_latin_token_spans(seg):
                        if tok.casefold() not in _EN_FTS_STOPWORDS:
                            rep_spans.append((base_start + t_s, base_start + t_e))
    if not rep_spans:
        return 0, len(content_features)
    merged = merge_intervals(rep_spans)
    total = 0
    text_len = len(text)
    for start, end in merged:
        if 0 <= start < end <= text_len:
            total += len(_WHITESPACE_ONLY_RE.sub("", text[start:end]))
    return total, len(content_features)


def extract_alias_probes(text: str) -> dict[str, set[tuple[int, int]]]:
    """Extract deduplicated ``{alias_norm: exact_source_spans}`` from ``text``."""
    probes: dict[str, set[tuple[int, int]]] = {}

    def add(value: str, span: tuple[int, int]) -> None:
        if not value:
            return
        if value in probes:
            probes[value].add(span)
        elif len(probes) < _MAX_ALIAS_PROBES:
            probes[value] = {span}

    trimmed = _trimmed_span(text)
    if trimmed is not None:
        stripped, full_span = trimmed
        add(normalize_text(stripped), full_span)

    for match in _CJK_RUN_RE.finditer(text):
        run = match.group(0)
        base = match.start()
        add(normalize_text(run), (base, match.end()))
        max_n = min(len(run), 8)
        for length in range(max_n, 1, -1):
            for idx in range(len(run) - length + 1):
                add(
                    normalize_text(run[idx : idx + length]),
                    (base + idx, base + idx + length),
                )

    # Mixed-script roles and build notation cross tokenizer boundaries.
    for match in re.finditer(r"(?:[主副][Cc](?![A-Za-z0-9])|(?<![A-Za-z0-9+])0[+]1(?![A-Za-z0-9+]))", text):
        add(normalize_text(match.group()), match.span())

    latin_tokens = iter_latin_token_spans(text)
    for token, start, end in latin_tokens:
        add(normalize_text(token), (start, end))
    for window in (2, 3, 4):
        for idx in range(len(latin_tokens) - window + 1):
            seg = latin_tokens[idx : idx + window]
            if all(
                _is_whitespace_gap(text, seg[pos][2], seg[pos + 1][1])
                for pos in range(window - 1)
            ):
                s0, e1 = seg[0][1], seg[-1][2]
                add(normalize_text(text[s0:e1]), (s0, e1))

    return probes


def quote_fts5_phrase(term: str) -> str:
    escaped = term.replace('"', '""')
    return f'"{escaped}"'


def _add_fts_probe(
    bucket: dict[str, set[tuple[int, int]]],
    value: str,
    span: tuple[int, int],
) -> None:
    cleaned = value.strip()
    if len(cleaned) < 3:
        return
    if _is_stop_fts_probe(cleaned):
        return
    if cleaned in bucket:
        bucket[cleaned].add(span)
    elif len(bucket) < MAX_FTS_PHRASES:
        bucket[cleaned] = {span}


def _extract_cjk_fts_probes(text: str) -> dict[str, set[tuple[int, int]]]:
    probes: dict[str, set[tuple[int, int]]] = {}
    for match in _CJK_RUN_RE.finditer(text):
        run = match.group(0)
        base = match.start()
        if len(run) >= 3:
            if len(run) <= 16:
                _add_fts_probe(probes, run, (base, match.end()))
            for idx in range(0, len(run) - 2):
                _add_fts_probe(probes, run[idx : idx + 3], (base + idx, base + idx + 3))
    return probes


def _extract_latin_fts_probes(text: str) -> dict[str, set[tuple[int, int]]]:
    probes: dict[str, set[tuple[int, int]]] = {}
    latin_tokens = iter_latin_token_spans(text)
    for idx in range(len(latin_tokens) - 1):
        _t1, s1, e1 = latin_tokens[idx]
        _t2, s2, e2 = latin_tokens[idx + 1]
        if not _is_whitespace_gap(text, e1, s2):
            continue
        bigram = text[s1:e2]
        if len(bigram) >= 3:
            _add_fts_probe(probes, bigram, (s1, e2))
    for token, start, end in latin_tokens:
        if len(token) >= 3:
            _add_fts_probe(probes, token, (start, end))
    return probes


def fair_probe_budget(
    cjk_count: int,
    latin_count: int,
    *,
    reserved: int = 0,
) -> tuple[int, int]:
    """Split the FTS5 phrase budget between the CJK and Latin probe families.

    Returns ``(keep_cjk, keep_latin)``. While the total fits, both families keep
    everything, so short text probes are unchanged. Once it does not fit, each
    family is guaranteed half of the remaining budget before the other family's
    overflow is served: a 1,800-character CJK paragraph keeps its own 3-grams
    and still probes the Latin name written inside it, and a long Latin text is
    likewise never starved by stray CJK 3-grams.
    """
    budget = max(MAX_FTS_PHRASES - reserved, 0)
    if cjk_count + latin_count <= budget:
        return cjk_count, latin_count
    share = budget // 2
    if cjk_count <= share:
        keep_cjk = cjk_count
        keep_latin = min(latin_count, budget - keep_cjk)
    elif latin_count <= share:
        keep_latin = latin_count
        keep_cjk = min(cjk_count, budget - keep_latin)
    else:
        keep_cjk, keep_latin = share, budget - share
    return keep_cjk, keep_latin


def extract_fts_probes(
    text: str,
) -> list[tuple[str, tuple[tuple[int, int], ...]]]:
    """Extract FTS5 trigram probes paired with their exact original ``(start, end)`` spans.

    Every probe satisfies ``text[start:end] == probe``, multi-word Latin probes
    only span tokens separated by pure whitespace, and deterministic English
    function stopwords / Chinese pure-function 3-grams are excluded. The phrase
    budget is shared fairly between the CJK and Latin families (see
    :func:`fair_probe_budget`).
    """
    verbatim: dict[str, set[tuple[int, int]]] = {}
    trimmed = _trimmed_span(text)
    if trimmed is not None:
        stripped, full_span = trimmed
        if 3 <= len(stripped) <= 24:
            _add_fts_probe(verbatim, stripped, full_span)
    cjk = _extract_cjk_fts_probes(text)
    latin = _extract_latin_fts_probes(text)
    keep_cjk, keep_latin = fair_probe_budget(
        len(cjk), len(latin), reserved=len(verbatim)
    )
    probes: list[tuple[str, tuple[tuple[int, int], ...]]] = []
    seen: set[str] = set()
    for bucket, keep in ((verbatim, len(verbatim)), (cjk, keep_cjk), (latin, keep_latin)):
        for idx, (probe, spans) in enumerate(bucket.items()):
            if idx >= keep:
                break
            # The verbatim probe repeats the whole-run CJK or single-token Latin
            # probe of a text that is nothing but that run, with the same span.
            if probe in seen:
                continue
            seen.add(probe)
            probes.append((probe, tuple(sorted(spans))))
    return probes
