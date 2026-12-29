"""Post-translation structural verification and regrouping helpers.

Paragraph regrouping and template/markup helpers live here alongside the thin
FFI façade to the Rust ``_wuwaterm_text_kernel`` Layer 1 structure checks
(``check_segment_structure`` / ``check_segments_batch``, ``structure-check-v1``,
ADR 0022). Keeping them outside ``sentence`` and ``translation_plan`` ensures
both pure-matching validation and LLM execution share one deterministic
implementation without touching storage or network layers.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
import re
import statistics
from typing import Literal
import unicodedata

from . import native_kernel as _native_kernel
from .text_spans import WHITESPACE, paragraph_ranges, segment_core

# Absorbing one line into another and giving a third away as two leaves the
# count where it was, and shifts the content: from the absorbing line to the
# giving one, each answer line answers the source line before it, and after that
# they agree again. Regrouping such an answer would carry text across a break.
#
# Both events are read from a per-line share ratio,
# ``(answer line / answer total) / (source line / source total)``. The ratio
# cancels the translation's overall expansion and each source line's own
# length, so a line that absorbed a naturally long neighbour still reads as two
# lines' worth of text rather than as a local peak against short ones. It also
# does not dilute as the segment grows, which is why this guard is a per-line
# test rather than a check on the two sides' running shares: a one-line shift
# moves the running share by 1/N (5% at 20 lines, 2.2% at 45), while a faithful
# answer at +/-35% per-line length noise already reaches a 5% running-share gap
# at p99, so that signal cannot separate the two at any N.
_MERGED_LINE_SHARE = 1.4
# A merged line also stands this clear of the segment's median line, so a
# whole-answer length bias cannot lift an ordinary line over the bound above.
# The two bounds work together: the first keeps an ordinary line out, the second
# keeps a line out whose segment runs long or short as a whole. 1.3 rather than
# a rounder 1.5 because a merge of two unequal lines lands lower: a line of 40
# with a neighbour of 30 holds 1.75 lines' worth, and a 20% noise draw that
# comes out short leaves 1.42, which a 1.5 peer bound on a median of 1.0 denies,
# while the split bounds below are what keep faithful answers out.
_MERGED_LINE_PEER = 1.3
# The neighbour a merged line absorbed, as a fraction of its own length: a merge
# of two very unequal lines moves too little text to tell from variation.
_ABSORBED_NEIGHBOUR_SHARE = 0.75
# One line left with well under its own text. 0.60 rather than a tighter 0.55:
# a split whose two halves both come out long leaves the shorter half at about
# 0.59 (40, 30, 20, 30 answered as 56, 16, 18, 18 has one at 0.593), which a 0.55
# bound misses while 0.60 catches it, and no faithful line reaches 0.60 at the
# +/-35% per-line noise this guard is calibrated against.
_SPLIT_LINE_SHARE = 0.60
# Or the two halves of one line split in two: each half this small, and the two
# together holding one line's worth (a split conserves the line's text, so their
# ratios sum to about 1 however unevenly the model cut it).
_SPLIT_PAIR_LINE_SHARE = 0.65
_SPLIT_PAIR_TOTAL = (0.75, 1.25)


@dataclass(frozen=True)
class ParagraphStructureReport:
    """Comparison of paragraph and line layout between source and translation."""

    source_counts: tuple[int, ...]
    answer_counts: tuple[int, ...]
    source_paragraphs: int
    answer_paragraphs: int
    source_lines: int
    answer_lines: int
    paragraphs_match: bool
    lines_match: bool
    crossing_cuts: bool
    merged_and_split: bool
    regroupable: bool


def has_text(line: str) -> bool:
    """Whether ``line`` contains at least one non-WHITESPACE scalar."""
    return any(char not in WHITESPACE for char in line)


def paragraph_line_counts(text: str) -> list[int]:
    """Non-empty lines in each segmentation-v1 paragraph region of ``text``."""
    return [
        sum(1 for line in text[start:end].split("\n") if has_text(line))
        for start, end in paragraph_ranges(text)
    ]


# Internal opaque tokens are never visible text. Their fixed 35-character
# spelling must not distort the merged/split line-length heuristic, which
# compares lines by share of the segment: a short line carrying a lock or a
# structural placeholder would otherwise read as several lines long. Each
# token counts as one scalar, whatever term or markup it stands for.
_INTERNAL_PLACEHOLDER_PATTERN = r"__WUWA_(?:TERM|HTML)_[0-9a-f]{16}_[0-9]{4,}__"
_INTERNAL_PLACEHOLDER_RE = re.compile(_INTERNAL_PLACEHOLDER_PATTERN)


def line_scalar_counts(text: str) -> list[int]:
    """Non-whitespace scalars of each non-empty line, in reading order."""
    return [
        sum(
            1
            for char in _INTERNAL_PLACEHOLDER_RE.sub("\ufffd", line)
            if char not in WHITESPACE
        )
        for line in text.split("\n")
        if has_text(line)
    ]


def cumulative_cuts(layout: Sequence[int]) -> frozenset[int]:
    """Where each paragraph ends, counted in non-empty lines."""
    total = 0
    cuts: set[int] = set()
    for count in layout[:-1]:
        total += count
        cuts.add(total)
    return frozenset(cuts)


def line_share_ratios(
    source_counts: Sequence[int], answer_counts: Sequence[int]
) -> list[float]:
    """How many source lines' worth of text each answer line carries."""
    source_total = sum(source_counts)
    answer_total = sum(answer_counts)
    if source_total <= 0 or answer_total <= 0:
        return []
    return [
        (answer / answer_total) / (source / source_total)
        for source, answer in zip(source_counts, answer_counts, strict=True)
    ]


def merged_line_indices(
    source_counts: Sequence[int],
    answer_counts: Sequence[int],
    ratios: Sequence[float],
) -> list[int]:
    """Answer lines that carry their own source line and a neighbour."""
    source_total = sum(source_counts)
    answer_total = sum(answer_counts)
    if source_total <= 0 or answer_total <= 0 or not ratios:
        return []
    source_shares = [count / source_total for count in source_counts]
    answer_shares = [count / answer_total for count in answer_counts]
    peer = statistics.median(ratios)
    merged: list[int] = []
    for index, ratio in enumerate(ratios):
        if ratio >= _MERGED_LINE_SHARE and ratio >= peer * _MERGED_LINE_PEER:
            merged.append(index)
            continue
        own = source_shares[index]
        excess = abs(answer_shares[index] - own)
        if excess <= 0:
            continue
        for other in (index + 1, index - 1):
            if not 0 <= other < len(source_counts):
                continue
            if source_shares[other] < own * _ABSORBED_NEIGHBOUR_SHARE:
                continue
            if abs(answer_shares[index] - (own + source_shares[other])) <= excess / 2:
                merged.append(index)
                break
    return merged


def split_line_indices(ratios: Sequence[float]) -> list[int]:
    """Answer lines that gave text away, on their own or as two halves."""
    split = [index for index, ratio in enumerate(ratios) if ratio <= _SPLIT_LINE_SHARE]
    for index in range(len(ratios) - 1):
        left, right = ratios[index], ratios[index + 1]
        if (
            left <= _SPLIT_PAIR_LINE_SHARE
            and right <= _SPLIT_PAIR_LINE_SHARE
            and _SPLIT_PAIR_TOTAL[0] <= left + right <= _SPLIT_PAIR_TOTAL[1]
        ):
            split.append(index)
    return split


def lines_merged_and_split(source: str, answer: str) -> bool:
    """Whether ``answer`` merged one line and split another."""
    source_counts = line_scalar_counts(source)
    answer_counts = line_scalar_counts(answer)
    if len(source_counts) != len(answer_counts) or len(source_counts) < 2:
        return False
    ratios = line_share_ratios(source_counts, answer_counts)
    if not ratios:
        return False
    if not merged_line_indices(source_counts, answer_counts, ratios):
        return False
    return bool(split_line_indices(ratios))


def check_paragraph_structure(source: str, answer: str) -> ParagraphStructureReport:
    """Analyze paragraph counts, line counts, crossing breaks, and merge/splits."""
    source_counts = tuple(paragraph_line_counts(source))
    answer_counts = tuple(paragraph_line_counts(answer))
    source_paragraphs = len(source_counts)
    answer_paragraphs = len(answer_counts)
    source_lines = sum(source_counts)
    answer_lines = sum(answer_counts)
    paragraphs_match = source_paragraphs == answer_paragraphs
    lines_match = source_lines == answer_lines
    source_cuts = cumulative_cuts(source_counts)
    answer_cuts = cumulative_cuts(answer_counts)
    crossing_cuts = (
        not paragraphs_match
        and lines_match
        and not (answer_cuts <= source_cuts or source_cuts <= answer_cuts)
    )
    merged_split = (
        not paragraphs_match
        and lines_match
        and not crossing_cuts
        and lines_merged_and_split(source, answer)
    )
    regroupable = (
        not paragraphs_match
        and lines_match
        and not crossing_cuts
        and not merged_split
    )
    return ParagraphStructureReport(
        source_counts=source_counts,
        answer_counts=answer_counts,
        source_paragraphs=source_paragraphs,
        answer_paragraphs=answer_paragraphs,
        source_lines=source_lines,
        answer_lines=answer_lines,
        paragraphs_match=paragraphs_match,
        lines_match=lines_match,
        crossing_cuts=crossing_cuts,
        merged_and_split=merged_split,
        regroupable=regroupable,
    )


def regrouped_answer_paragraph_ranges(
    source: str, answer: str
) -> tuple[tuple[int, int], ...] | None:
    """Ranges of ``answer`` regrouped into the paragraphs of ``source``.

    ``None`` unless :func:`check_paragraph_structure` calls the pair
    regroupable. Otherwise each range is an offset pair
    into the original ``answer``, from the first non-empty line of its group
    to the last: blank lines the model put inside a group lie inside its
    range, blank lines between groups lie outside every range. Lines are read
    inside the core of ``answer``, as in regrouping, so whitespace outside the
    core belongs to no range.
    """
    report = check_paragraph_structure(source, answer)
    if not report.regroupable:
        return None
    start, end = segment_core(answer, 0, len(answer))
    lines: list[tuple[int, int]] = []
    offset = start
    for line in answer[start:end].split("\n"):
        line_end = offset + len(line)
        if has_text(line):
            lines.append((offset, line_end))
        offset = line_end + 1
    ranges: list[tuple[int, int]] = []
    index = 0
    for count in report.source_counts:
        ranges.append((lines[index][0], lines[index + count - 1][1]))
        index += count
    return tuple(ranges)


def regroup_lines_into_source_paragraphs(source: str, answer: str) -> str:
    """Put the lines of ``answer`` back into the paragraphs of ``source`` when safe."""
    grouped = regrouped_answer_paragraph_ranges(source, answer)
    if grouped is None:
        return answer
    start, end = segment_core(answer, 0, len(answer))
    paragraphs = [
        "\n".join(line for line in answer[lo:hi].split("\n") if has_text(line))
        for lo, hi in grouped
    ]
    # Keep the source's own blank lines between paragraphs (a protected source
    # is not normalized, so consecutive blank lines must survive regrouping),
    # but not the indentation or trailing spaces around them: those belong to
    # the source lines, and the answer lines keep their own.
    ranges = paragraph_ranges(source)
    body = paragraphs[0]
    for index, paragraph in enumerate(paragraphs[1:], start=1):
        _, core_end = segment_core(source, *ranges[index - 1])
        gap = source[core_end : ranges[index][0]]
        body += gap[gap.index("\n") : gap.rindex("\n") + 1] + paragraph
    return answer[:start] + body + answer[end:]


def extract_placeholders(text: str) -> tuple[str, ...]:
    """Return opaque WuwaTerm, template and markup placeholders in reading order."""
    return tuple(match.group() for match in _MARKUP_RE.finditer(text))


def extract_tags(text: str) -> tuple[str, ...]:
    """Return inline tag tokens in reading order, from the shared markup scanner.

    ``SapTag`` wrappers are client pluralization, not translatable structure,
    so they are never listed here (the same exclusion the scanner applies).
    """
    return tuple(match.group() for match in _TAG_RE.finditer(text))


def is_gender_switch(text: str) -> bool:
    """Whether ``text`` is one ``{Male=...;Female=...}`` switch.

    A Chinese answer may separate the values with a fullwidth semicolon.
    """
    return _GENDER_SWITCH_RE.fullmatch(text.replace("；", ";")) is not None


def same_tag_repair_body(source: str, draft: str, retry: str) -> bool:
    """Compare prose in order, allowing tag edits and whitespace regrouping.

    A lone angle-bracket word or phrase can be prose (e.g. <Traveler>).
    A mismatched opener may lack its own closer, but an explicit attribute
    assignment still identifies markup (e.g. <color=Red>text</te>).
    """

    def closing_names(text: str) -> set[str]:
        return {m[2] for m in _TAG_RE.finditer(text) if m[1]}

    source_names = closing_names(source)

    def body(text: str) -> list[str]:
        names = source_names | closing_names(text)

        def keep_prose(match: re.Match[str]) -> str:
            token = match[0]
            if match[2] in names or token.endswith("/>"):
                return ""
            rest = token[1 + len(match[2]) : -1]
            attrs = token[1:-1] if rest.startswith("=") else rest.lstrip()
            if _ATTR_PAIR_RE.match(attrs):
                return ""
            return token

        return _TAG_RE.sub(keep_prose, text).split()

    return body(draft) == body(retry)


def paired_tag_integrity(source: str, target: str) -> bool | None:
    """Whether ``target`` preserves the valid paired inline tags of ``source``.

    Returns ``None`` when ``source`` has no valid paired tag this fragment can
    judge on its own -- no tag at all, only ordinary angle brackets, lone
    placeholders or unpaired text, or a pair that is completed in another
    segment of a long document -- ``True`` when every such pair is preserved,
    and ``False`` when one is definitely lost, mismatched, duplicated in the
    wrong place or re-parented.

    Preservation compares the tag tree of both sides: the same tag names, the
    exact same attributes, the same number of occurrences of each tag, and the
    same nesting. A complete sibling subtree may move; a tag may not change
    its parent or split its pair. ``<ano=...>`` carries a localizable
    annotation value and is judged apart from every other attribute. Ordinary
    angle brackets, standalone placeholders and text that is not a tag never
    make the answer ``False``.

    The single implementation is the shared Rust kernel: this function only
    delegates to ``native_kernel.paired_tag_integrity``, which the kernel
    bridge validates against the loaded extension.
    """
    return _native_kernel.paired_tag_integrity(source, target)


def attribute_signature(name: str, rest: str) -> str:
    """One tag's attribute text, with ``ano``'s localizable reading dropped.

    Thin delegate to the shared kernel rule (``native_kernel.attribute_signature``)
    so the translation layer never reimplements the reading boundary. Every
    other attribute keeps its exact order, spacing and quoting.
    """
    return _native_kernel.attribute_signature(name, rest)


# --------------------------------------------------------------------------
# structure-check-v1: shared markup patterns, contract types & FFI façade
# --------------------------------------------------------------------------

STRUCTURE_CHECK_VERSION: Literal["structure-check-v1"] = "structure-check-v1"
STRUCTURE_CHECKS = ("empty_target", "numbers", "placeholders", "paragraphs")
# Wire order of findings inside one segment; truncation keeps the first ones.
STRUCTURE_RULES = (
    "empty_target",
    "paragraph_count_mismatch",
    "line_count_mismatch",
    "placeholder_missing",
    "placeholder_unexpected",
    "tag_unbalanced",
    "number_missing",
    "number_unexpected",
)

# Shared with `extract_placeholders` and `attribution_candidates`.
_GENDER_SWITCH_RE = re.compile(
    r"\{[A-Za-z_][A-Za-z0-9_]*=[^{};<>\n]{0,64}"
    r"(?:;[A-Za-z_][A-Za-z0-9_]*=[^{};<>\n]{0,64})+\}"
)
_TAG_RE = re.compile(
    r"<(/?)(?!SapTag(?=[=>/\s]))([A-Za-z][A-Za-z0-9_-]{0,31})(?:[ =/][^<>\n]{0,96})?>"
)
_MARKUP_RE = re.compile(
    rf"{_INTERNAL_PLACEHOLDER_PATTERN}"
    r"|\{\{[^{}\s]{1,64}\}\}"
    rf"|{_GENDER_SWITCH_RE.pattern}"
    r"|\{[^{}\s]{1,64}\}"
    rf"|{_TAG_RE.pattern}"
    r"|(?<![A-Za-z0-9])%(?:\d+\$)?[+\-#]*0*(?:[1-9]\d*)?(?:\.\d+)?"
    r"[diouxXeEfFgGcrs](?![A-Za-z0-9])"
)
_ATTR_PAIR_RE = re.compile(
    r"""([A-Za-z_:][A-Za-z0-9_.:-]*)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'=<>`]+))"""
)
CUS_TEMPLATE_RE = re.compile(r"\{Cus:[A-Za-z]{1,16},[^{}<>\n]{0,160}\}")
SAP_TAG_RE = re.compile(r"</?SapTag(?:[ =/][^<>\n]{0,96})?>")
BUILD_RE = re.compile(
    r"(?<![A-Za-z0-9])[SsCc](?P<s1>[0-9])(?:[ \t]?[Rr](?P<r1>[0-9]))?(?![A-Za-z0-9])"
    r"|(?<![A-Za-z0-9])[Rr](?P<r2>[0-9])(?![A-Za-z0-9])"
    r"|(?<![0-9.+\-−–×*/=<>])(?P<s3>[0-6])\+(?P<r3>[1-5])(?![0-9.+\-−–×*/=<>%倍xX])"
    r"|(?<![0-9.])(?P<s4>[0-6])链(?:(?P<r4>[0-9])精)?(?![接条])"
)


@dataclass(frozen=True)
class StructureSpan:
    """Half-open Unicode scalar range of the submitted side, with its text."""

    start: int
    end: int
    text: str


@dataclass(frozen=True)
class StructureFinding:
    rule_id: str
    source_span: StructureSpan | None = None
    target_span: StructureSpan | None = None


@dataclass(frozen=True)
class StructureLayout:
    source_paragraphs: int
    target_paragraphs: int
    source_lines: int
    target_lines: int


@dataclass(frozen=True)
class SegmentStructureReport:
    findings: tuple[StructureFinding, ...]
    layout: StructureLayout


def _materialize_structure_report(
    raw: tuple[
        Sequence[
            tuple[str, tuple[int, int, str] | None, tuple[int, int, str] | None]
        ],
        tuple[int, int, int, int],
    ],
) -> SegmentStructureReport:
    raw_findings, raw_layout = raw
    findings = tuple(
        StructureFinding(
            rule_id=rule_id,
            source_span=None if src is None else StructureSpan(*src),
            target_span=None if tgt is None else StructureSpan(*tgt),
        )
        for rule_id, src, tgt in raw_findings
    )
    return SegmentStructureReport(findings=findings, layout=StructureLayout(*raw_layout))


def check_segment_structure(source: str, target: str) -> SegmentStructureReport:
    """Layer 1 deterministic checks for one paired segment (structure-check-v1).

    A blank source has nothing to compare and yields no finding. A blank
    target for a non-blank source yields only ``empty_target``: every other
    check would restate it. Delegates directly to ``_wuwaterm_text_kernel``.
    """
    mod = _native_kernel.require_native_module()
    return _materialize_structure_report(mod.check_segment_structure(source, target))


def check_segments_batch(
    segments: Sequence[tuple[str, str]]
) -> list[SegmentStructureReport]:
    """Batch Layer 1 structure checks across segments in a single FFI call."""
    if not segments:
        return []
    mod = _native_kernel.require_native_module()
    raw_reports = mod.check_segments_batch(list(segments))
    return [_materialize_structure_report(raw) for raw in raw_reports]


# --------------------------------------------------------------------------
# Streaming whole-document group splitter and alignment validator
# --------------------------------------------------------------------------

_GROUP_COMMA_RE = re.compile(r"(?<=\d),(?=\d{3}(?!\d))")
_STREAM_HEADING_RE = re.compile(r"^[ \t]*(#{1,6})[ \t]+\S")
_STREAM_TABLE_ROW_RE = re.compile(r"^[ \t]*\|.*\|[ \t]*$")
_STREAM_UL_RE = re.compile(r"^[ \t]*[-*+•][ \t]+\S")
_STREAM_OL_RE = re.compile(r"^[ \t]*(\d+)[.)、](?!\d)[ \t]+\S")
_STREAM_TOKEN_RE = re.compile(
    rf"{_INTERNAL_PLACEHOLDER_PATTERN}"
    r"|\{[^{}\s]{1,40}\}"
    r"|(?<![A-Za-z0-9_.])(?:[0-9０-９]+[.．][0-9０-９]+(?:[.．][0-9０-９]+)*"
    r"|[0-9０-９]{1,3}(?:[,，][0-9０-９]{3})+|[0-9０-９]{2,}|[0-9０-９]+[%％])(?![A-Za-z0-9_])"
)


def _normalize_stream_token(raw: str) -> str:
    if raw.startswith(("__WUWA_", "{")):
        return "ph:" + raw
    norm = unicodedata.normalize("NFKC", raw).strip()
    pct = norm.endswith("%")
    body = _GROUP_COMMA_RE.sub("", norm[:-1] if pct else norm)
    if body.count(".") == 1:
        body = body.rstrip("0").rstrip(".") or "0"
    return f"num:{body}%" if pct else f"num:{body}"


@dataclass(frozen=True, slots=True)
class LineSignature:
    """Deterministic structural and token anchors for one non-empty line."""

    heading: int
    table_row: bool
    ul: bool
    ol: str | None
    tokens: frozenset[str]
    non_ws_len: int

    @property
    def is_list(self) -> bool:
        return self.ul or self.ol is not None

    @property
    def markers(self) -> frozenset[str]:
        if not self.ol:
            return self.tokens
        ordinal = unicodedata.normalize("NFKC", self.ol).lstrip("0") or "0"
        return self.tokens | {"item:" + ordinal}


def line_signature(line: str) -> LineSignature:
    """Extract structural and distinctive-token anchors for one non-empty line."""
    hm, om = _STREAM_HEADING_RE.match(line), _STREAM_OL_RE.match(line)
    return LineSignature(
        heading=len(hm.group(1)) if hm else 0,
        table_row=bool(_STREAM_TABLE_ROW_RE.match(line)),
        ul=bool(_STREAM_UL_RE.match(line)),
        ol=om.group(1) if om else None,
        tokens=frozenset(_normalize_stream_token(m.group(0)) for m in _STREAM_TOKEN_RE.finditer(line)),
        non_ws_len=sum(1 for ch in line if ch not in WHITESPACE),
    )


def _stream_struct_compatible(
    src: LineSignature, tgt: LineSignature, neighbors: tuple[LineSignature, ...]
) -> bool:
    if src.heading > 0:
        if tgt.heading != src.heading:
            return False
    elif tgt.heading > 0 and (any(n.heading == tgt.heading for n in neighbors) or src.non_ws_len > 50):
        return False
    if src.table_row != tgt.table_row:
        return False
    if src.is_list and not tgt.is_list:
        return False
    return not (not src.is_list and tgt.is_list and any(n.is_list for n in neighbors))


def _is_isolated_match(prev_s: object, s: object, next_s: object, prev_t: object, t: object, next_t: object) -> bool:
    return bool(s) and t == s and prev_s != s and prev_t != s and next_s != s and next_t != s


def _strong_anchor_confirms(
    src_sigs: Sequence[LineSignature], tgt_sigs: Sequence[LineSignature], k: int
) -> bool:
    """Whether line ``k`` locally proves zero net line shift (requires k+1 seen)."""
    if k <= 0 or k >= len(src_sigs) or k >= len(tgt_sigs):
        return False
    s, t = src_sigs[k], tgt_sigs[k]
    ps, pt = src_sigs[k - 1], tgt_sigs[k - 1]
    ns = src_sigs[k + 1] if k + 1 < len(src_sigs) else None
    nt = tgt_sigs[k + 1] if k + 1 < len(tgt_sigs) else None
    for attr in ("heading", "ol"):
        if _is_isolated_match(
            getattr(ps, attr), getattr(s, attr), None if ns is None else getattr(ns, attr),
            getattr(pt, attr), getattr(t, attr), None if nt is None else getattr(nt, attr),
        ):
            return True
    # Multi-line block starts cannot catch merge(k-1, k); confirm only block-end or singleton.
    for attr in ("table_row", "is_list"):
        p_s, c_s, n_s = getattr(ps, attr), getattr(s, attr), False if ns is None else getattr(ns, attr)
        p_t, c_t, n_t = getattr(pt, attr), getattr(t, attr), False if nt is None else getattr(nt, attr)
        if (p_s and not c_s and p_t and not c_t) or (
            not p_s and c_s and not p_t and c_t and ns is not None and not n_s and nt is not None and not n_t
        ):
            return True
    shared = s.tokens & t.tokens
    if shared:
        nearby = {tok for j in (k - 2, k - 1, k + 1, k + 2) if 0 <= j < len(src_sigs) for tok in src_sigs[j].tokens}
        unique = shared - nearby
        if unique and not (unique & pt.tokens) and (nt is None or not (unique & nt.tokens)):
            return True
    return False


def _stream_token_shifted(
    src_sigs: Sequence[LineSignature], tgt_sigs: Sequence[LineSignature], k: int
) -> bool:
    """True only when a locally-unique token moved to an adjacent line (a shift)."""
    missing = src_sigs[k].tokens - tgt_sigs[k].tokens
    return any(
        (k > 0 and tok in tgt_sigs[k - 1].tokens and tok not in src_sigs[k - 1].tokens)
        or (
            k + 1 < len(tgt_sigs)
            and tok in tgt_sigs[k + 1].tokens
            and (k + 1 >= len(src_sigs) or tok not in src_sigs[k + 1].tokens)
        )
        for tok in missing
    )


def internal_placeholder_counts(text: str, *, term_only: bool = False) -> Counter[str]:
    """Multiset of internal ``__WUWA_(TERM|HTML)_...__`` tokens in ``text``."""
    tokens = _INTERNAL_PLACEHOLDER_RE.findall(text)
    if term_only:
        tokens = [tok for tok in tokens if tok.startswith("__WUWA_TERM_")]
    return Counter(tokens)


class StreamingGroupSplitter:
    """Incrementally split a streamed whole-batch translation into source groups.

    Splits by non-empty lines so blank-line changes never cause false aborts,
    defers unanchored groups until a later locally-unique anchor matches or
    normal EOF confirms the total line count, and verifies each group's
    internal placeholder multiset matches its source before committing.
    """

    def __init__(self, group_sources: Sequence[str]) -> None:
        self.group_bounds: list[range] = []
        self._group_ph_counts: list[Counter[str]] = []
        self._src_sigs: list[LineSignature] = []
        # A marker used in several passages identifies none of them.
        self._owners: dict[str, range | None] = {}
        for src in group_sources:
            lines = [line for line in src.split("\n") if has_text(line)]
            start = len(self._src_sigs)
            group = range(start, start + len(lines))
            self.group_bounds.append(group)
            self._group_ph_counts.append(internal_placeholder_counts(src))
            for line in lines:
                sig = line_signature(line)
                self._src_sigs.append(sig)
                for key in sig.markers:
                    if self._owners.setdefault(key, group) is not group:
                        self._owners[key] = None
        self.total_expected = len(self._src_sigs)
        self._raw_lines: list[str] = []
        self._tgt_raw_indices: list[int] = []
        self._tgt_sigs: list[LineSignature] = []
        self._pending_tail = ""
        self.committed_count = 0
        self.aborted = False
        self.abort_reason: str | None = None

    def _slice_group(self, g_idx: int) -> str:
        group = self.group_bounds[g_idx]
        if not group:
            return ""
        start, stop = self._tgt_raw_indices[group.start], self._tgt_raw_indices[group.stop - 1] + 1
        return "\n".join(self._raw_lines[start:stop])

    def _commit_up_to(self, max_group_exclusive: int, cutoff: int | None) -> list[tuple[int, str]]:
        ready: list[tuple[int, str]] = []
        while self.committed_count < max_group_exclusive:
            g_idx = self.committed_count
            if cutoff is not None and self.group_bounds[g_idx].stop > cutoff:
                break
            sliced = self._slice_group(g_idx)
            if internal_placeholder_counts(sliced) != self._group_ph_counts[g_idx]:
                self.aborted = True
                self.abort_reason = f"placeholder_mismatch@{g_idx}"
                break
            ready.append((g_idx, sliced))
            self.committed_count += 1
        return ready

    def current_group_draft(self) -> tuple[int, str]:
        """Current uncommitted group index and streamed text from its start."""
        g_idx = min(self.committed_count, len(self.group_bounds) - 1)
        lo = self.group_bounds[g_idx].start
        start = self._tgt_raw_indices[lo] if len(self._tgt_raw_indices) > lo else len(self._raw_lines)
        return g_idx, "\n".join((*self._raw_lines[start:], self._pending_tail))

    def _push_line(self, line: str, committed: list[tuple[int, str]]) -> str | None:
        raw_idx = len(self._raw_lines)
        self._raw_lines.append(line)
        if not has_text(line):
            return None
        k = len(self._tgt_sigs)
        if k >= self.total_expected:
            return "line_count_exceeded"
        sig = line_signature(line)
        self._tgt_raw_indices.append(raw_idx)
        self._tgt_sigs.append(sig)
        neighbors = tuple(self._src_sigs[j] for j in (k - 1, k + 1) if 0 <= j < self.total_expected)
        if not _stream_struct_compatible(self._src_sigs[k], sig, neighbors):
            return f"struct_mismatch@{k}"
        if _stream_token_shifted(self._src_sigs, self._tgt_sigs, k):
            return f"token_shift@{k}"
        if k > 0 and _stream_token_shifted(self._src_sigs, self._tgt_sigs, k - 1):
            return f"token_shift@{k - 1}"
        # This line can confirm a boundary *before* its own group. Preserve
        # that earlier result even if this group needs a fresh request.
        committed.extend(self._collect_ready())
        if self.aborted:
            return self.abort_reason
        # Equal line counts can mask a swap across distant groups. Require
        # evidence in both directions. Losing a number alone is a review issue.
        if self._owners:
            wanted, received = self._src_sigs[k].markers, sig.markers
            if (
                wanted != received
                and any(self._owners[key] is not None for key in wanted - received)
                and any((owner := self._owners.get(key)) is not None and k not in owner for key in received - wanted)
            ):
                return f"group_shift@{k}"
        return None

    def _collect_ready(self) -> list[tuple[int, str]]:
        n, n_groups = len(self._tgt_sigs), len(self.group_bounds)
        if self.committed_count >= n_groups - 1:
            return []
        k_chk = n - 2
        if k_chk < self.group_bounds[self.committed_count].stop or not _strong_anchor_confirms(
            self._src_sigs, self._tgt_sigs, k_chk
        ):
            return []
        return self._commit_up_to(n_groups - 1, k_chk)

    def feed(self, delta: str) -> list[tuple[int, str]]:
        """Feed one streamed chunk; return newly verified ``(group_idx, text)``."""
        if self.aborted or not delta:
            return []
        self._pending_tail += delta
        committed: list[tuple[int, str]] = []
        while "\n" in self._pending_tail:
            line, self._pending_tail = self._pending_tail.split("\n", 1)
            err = self._push_line(line, committed)
            if err is not None:
                self.aborted, self.abort_reason = True, err
                return committed
        return committed

    def finish(self) -> list[tuple[int, str]]:
        """Finalize at normal stream end (non-truncated ``finish_reason``)."""
        if self.aborted:
            return []
        # Flush the last line through the same boundary checks as a newline.
        committed = self.feed("\n") if self._pending_tail else []
        if self.aborted:
            return committed
        if len(self._tgt_sigs) != self.total_expected:
            self.aborted = True
            self.abort_reason = f"eof_line_count:{len(self._tgt_sigs)}!={self.total_expected}"
            return committed
        committed.extend(self._commit_up_to(len(self.group_bounds), None))
        return committed
