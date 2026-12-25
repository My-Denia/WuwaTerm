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


def tag_spans(text: str) -> tuple[tuple[int, int], ...]:
    """Half-open spans of inline tag tokens, from the shared markup scanner.

    Each span is exactly one token of :func:`extract_tags`: the tag name, its
    attributes and values (including ``<ano=...>`` annotation values), and the
    closing bracket. Callers that must tell markup from body prose use this
    instead of re-deriving tag boundaries with a second pattern.
    """
    return tuple(match.span() for match in _TAG_RE.finditer(text))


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


def is_blank(text: str) -> bool:
    """No visible scalar: only WHITESPACE and invisible format characters."""
    return all(char in WHITESPACE or unicodedata.category(char) == "Cf" for char in text)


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
# Layer-1 semantic tag-binding check & shadow-mode integrity severity
# (kept outside STRUCTURE_RULES / structure-check-v1 to preserve the wire
# contract locked by OpenAPI, Web BFF and the WASM kernel)
# --------------------------------------------------------------------------

TAG_BINDING_RULE_ID: Literal["tag_binding"] = "tag_binding"
TagIntegritySeverity = Literal["fatal_corruption", "display_only"]
TAG_SEVERITY_FATAL: Literal["fatal_corruption"] = "fatal_corruption"
TAG_SEVERITY_DISPLAY_ONLY: Literal["display_only"] = "display_only"

_TAG_MASK_RE = re.compile(
    rf"{_INTERNAL_PLACEHOLDER_PATTERN}"
    rf"|{CUS_TEMPLATE_RE.pattern}"
    rf"|{_TAG_RE.pattern}"
)
# Numeric anchors: integers, comma-grouped thousands, decimals, dotted versions
# (e.g. `3.7.8`), optional percent sign, and optional bare unit suffix so
# `<b>20秒</b>` and `<b>20s</b>` share the same numeric anchor `20`.
# Full-width characters are normalized per token via NFKC.
_ANCHOR_NUMBER_RE = re.compile(
    r"(?<![A-Za-z0-9_.])"
    r"(?:[0-9０-９]{1,3}(?:[,，][0-9０-９]{3})+(?![0-9０-９])|[0-9０-９]+)"
    r"(?:[.．][0-9０-９]+)*"
    r"[%％]?"
    r"(?![0-9０-９_]|(?!(?:ms|cm|km|sec|min|[smxX])(?![A-Za-z0-9_]))[A-Za-z])"
)
# Latin / code token anchors: model/build codes containing digits (`S0R1`,
# `SOL-3`, `T-G0NG`), underscore/colon identifiers (`foo_bar`, `ns::id`), or
# uppercase abbreviations of length >= 2 (`HP`, `ATK`, `DEF`, `CRIT`).
_ANCHOR_CODE_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9_])[A-Za-z][A-Za-z0-9_]*"
    r"(?:-(?!\d+(?:\.\d+)?[%％])[A-Za-z0-9_]+|::[A-Za-z0-9_]+)*"
    r"(?![A-Za-z0-9_])"
)
# Left-hand uppercase acronym prefix in `<ACR>-<digits>` forms (`HP-100`,
# `HP-1.5`, `SOL-3`), emitted alongside the full code token so target-side
# matching never hides an acronym inside a stat formula.
_HYPHEN_ACRONYM_PREFIX_RE = re.compile(r"^([A-Z]{2,})(?=-\d)")
_GROUP_COMMA_RE = re.compile(r"(?<=\d),(?=\d{3}(?!\d))")
# Loose HTML/game tag scanner for shadow-mode classification so long `<a href=...>`
# URLs (> 96 chars) and unclosed angle-bracket tags are still inspected.
_ANY_TAG_OPEN_CLOSE_RE = re.compile(r"<(/?)([A-Za-z][A-Za-z0-9_-]*)([^<>]*)>")
_UNCLOSED_TAG_RE = re.compile(
    r"<(?:/[A-Za-z]|[A-Za-z][A-Za-z0-9_-]*)(?:[^<>]*)(?=<|$)"
)
_ATTR_PAIR_RE = re.compile(
    r"""([A-Za-z_:][A-Za-z0-9_.:-]*)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'=<>`]+))"""
)
_DISPLAY_ONLY_TAGS: frozenset[str] = frozenset(
    {
        "b",
        "strong",
        "i",
        "em",
        "u",
        "ins",
        "s",
        "strike",
        "del",
        "sub",
        "sup",
        "span",
        "small",
        "mark",
        "code",
        "pre",
        "color",
        "size",
        "br",
    }
)
_SENSITIVE_ATTR_NAMES: frozenset[str] = frozenset(
    {"href", "src", "url", "emoji-id", "data-href", "target"}
)


@dataclass(frozen=True)
class _ParsedTagPair:
    signature: tuple[str, str]
    open_end: int
    close_start: int


@dataclass(frozen=True)
class _TagPairScan:
    pairs: tuple[_ParsedTagPair, ...]
    has_unbalanced: bool


@dataclass(frozen=True)
class _AnchorHit:
    key: str
    start: int
    end: int
    text: str


def _scan_paired_tags(text: str) -> _TagPairScan:
    """Scan inline tags using the same stack-pairing discipline as the kernel."""
    open_stack: list[tuple[str, str, int]] = []
    open_by_name: dict[str, list[int]] = {}
    pairs: list[_ParsedTagPair] = []
    has_unbalanced = False

    for match in _TAG_RE.finditer(text):
        token = match.group(0)
        is_closing = bool(match.group(1))
        name = match.group(2)
        if token.endswith("/>"):
            continue
        if not is_closing:
            rest = token[1 + len(name) : -1]
            sig = attribute_signature(name, rest)
            open_by_name.setdefault(name, []).append(len(open_stack))
            open_stack.append((name, sig, match.end()))
            continue
        positions = open_by_name.get(name)
        if not positions:
            has_unbalanced = True
            continue
        target_pos = positions[-1]
        while len(open_stack) > target_pos + 1:
            dangling_name, _dangling_sig, _dangling_end = open_stack.pop()
            open_by_name[dangling_name].pop()
            has_unbalanced = True
        opener_name, opener_sig, opener_end = open_stack.pop()
        open_by_name[opener_name].pop()
        pairs.append(
            _ParsedTagPair(
                signature=(opener_name, opener_sig),
                open_end=opener_end,
                close_start=match.start(),
            )
        )

    if open_stack:
        has_unbalanced = True
    return _TagPairScan(pairs=tuple(pairs), has_unbalanced=has_unbalanced)


def _mask_markup_preserving_offsets(text: str) -> str:
    """Replace tags, `{Cus:...}` directives and internal tokens with spaces."""
    return _TAG_MASK_RE.sub(lambda m: " " * len(m.group(0)), text)


def _normalize_numeric_anchor(raw: str) -> str:
    """Normalize width, thousands separators, and single-dot decimal zeros."""
    norm = unicodedata.normalize("NFKC", raw)
    has_percent = norm.endswith("%")
    body = norm[:-1] if has_percent else norm
    body = _GROUP_COMMA_RE.sub("", body)
    if body.count(".") == 1:
        body = body.rstrip("0").rstrip(".") or "0"
    return f"num:{body}%" if has_percent else f"num:{body}"


def _classify_code_token(raw: str) -> str | None:
    """Return a normalized anchor key for Latin/code tokens, or None for prose."""
    token = raw.rstrip(".")
    if not token:
        return None
    has_digit = any(ch.isdigit() for ch in token)
    has_code_punct = "_" in token or "::" in token
    if has_digit or has_code_punct:
        return f"tok:{token.casefold()}"
    if len(token) >= 2 and token.isalpha() and token.isupper():
        # Exact uppercase match avoids colliding `IN`/`ON`/`AT` with prose words.
        return f"acr:{token}"
    return None


def _extract_anchor_occurrences(
    text: str,
    *,
    atomic_tok_keys: frozenset[str] | None = None,
) -> list[_AnchorHit]:
    """Extract code tokens and standalone numeric anchors.

    When ``atomic_tok_keys`` is ``None`` (source side), every recognized ``tok:``
    code token stays atomic so its inner digits and acronym prefix never pollute
    independent anchors (e.g. ``SOL-3`` never interferes with a standalone ``3``).
    When ``atomic_tok_keys`` is provided (target side), tokens present in the
    source stay atomic while newly merged tokens (e.g. ``HP-100`` formed by
    stripping a tag between ``HP-`` and ``100``) expand their inner numeric and
    ``<ACR>-<digits>`` acronym-prefix anchors.
    """
    masked = _mask_markup_preserving_offsets(text)
    hits: list[_AnchorHit] = []
    atomic_spans: list[tuple[int, int]] = []
    for match in _ANCHOR_CODE_TOKEN_RE.finditer(masked):
        raw = match.group(0)
        key = _classify_code_token(raw)
        if key is None:
            continue
        start, end = match.start(), match.end()
        hits.append(_AnchorHit(key=key, start=start, end=end, text=text[start:end]))
        if not key.startswith("tok:"):
            continue
        if atomic_tok_keys is None or key in atomic_tok_keys:
            atomic_spans.append((start, end))
            continue
        prefix_match = _HYPHEN_ACRONYM_PREFIX_RE.match(raw)
        if prefix_match is not None:
            prefix = prefix_match.group(1)
            prefix_end = start + len(prefix)
            hits.append(
                _AnchorHit(
                    key=f"acr:{prefix}",
                    start=start,
                    end=prefix_end,
                    text=text[start:prefix_end],
                )
            )
    span_idx = 0
    for match in _ANCHOR_NUMBER_RE.finditer(masked):
        start, end = match.start(), match.end()
        while span_idx < len(atomic_spans) and atomic_spans[span_idx][1] <= start:
            span_idx += 1
        if (
            span_idx < len(atomic_spans)
            and atomic_spans[span_idx][0] <= start
            and end <= atomic_spans[span_idx][1]
        ):
            continue
        raw = match.group(0)
        hits.append(
            _AnchorHit(
                key=_normalize_numeric_anchor(raw),
                start=start,
                end=end,
                text=text[start:end],
            )
        )
    hits.sort(key=lambda hit: (hit.start, hit.end))
    return hits


def _span_position_for_pairs(
    start: int, end: int, pairs: Sequence[_ParsedTagPair]
) -> Literal["inside", "outside", "straddles"]:
    """Whether ``[start, end)`` lies inside any pair, outside all, or crosses one."""
    for pair in pairs:
        if start >= pair.open_end and end <= pair.close_start:
            return "inside"
    for pair in pairs:
        if not (end <= pair.open_end or start >= pair.close_start):
            return "straddles"
    return "outside"


def _find_entity_spans(masked: str, term: str) -> list[tuple[int, int]]:
    """Find occurrences of ``term`` in masked text with ASCII word boundaries."""
    if not term:
        return []
    is_ascii_word = term.isascii() and any(ch.isalnum() for ch in term)
    if is_ascii_word:
        pattern = re.compile(
            rf"(?<![A-Za-z0-9_]){re.escape(term)}(?![A-Za-z0-9_])",
            re.IGNORECASE,
        )
        return [(m.start(), m.end()) for m in pattern.finditer(masked)]
    spans: list[tuple[int, int]] = []
    start = 0
    while True:
        idx = masked.find(term, start)
        if idx < 0:
            break
        spans.append((idx, idx + len(term)))
        start = idx + len(term)
    return spans


def check_tag_binding(
    source: str,
    target: str,
    *,
    entity_pairs: Sequence[tuple[str, str]] = (),
) -> tuple[StructureFinding, ...]:
    """Check whether objective anchors stay inside their source inline tags.

    Detects cases where a paired inline tag in ``source`` exclusively holds an
    objective anchor (numeric value/percentage/star count, Latin/code token,
    or caller-supplied official entity mapping), the matching ``(name, attrs)``
    tag pair still exists in ``target``, yet the anchor appears exclusively
    *outside* that tag in ``target`` (for example,
    ``<b>5星</b>共鸣者`` -> ``5-Star <b>Resonator</b>``).

    Legal bilingual reordering (``<b>5星</b><i>共鸣者</i>`` ->
    ``<i>Resonator</i> of <b>5-Star</b>``), prose-only modifiers without
    anchors, anchors that already appear both inside and outside the tag on
    either side, and completely dropped tags (handled by
    ``placeholder_missing`` / ``paired_tag_integrity``) yield no finding.

    This rule is intentionally separate from ``check_segment_structure`` so
    ``structure-check-v1`` wire contracts remain unchanged.
    """
    source_scan = _scan_paired_tags(source)
    if not source_scan.pairs:
        return ()
    target_scan = _scan_paired_tags(target)
    if not target_scan.pairs:
        return ()

    source_by_sig: dict[tuple[str, str], list[_ParsedTagPair]] = {}
    for pair in source_scan.pairs:
        source_by_sig.setdefault(pair.signature, []).append(pair)
    target_by_sig: dict[tuple[str, str], list[_ParsedTagPair]] = {}
    for pair in target_scan.pairs:
        target_by_sig.setdefault(pair.signature, []).append(pair)

    shared_sigs = [sig for sig in source_by_sig if sig in target_by_sig]
    if not shared_sigs:
        return ()

    source_hits = _extract_anchor_occurrences(source)
    source_tok_keys = frozenset(
        hit.key for hit in source_hits if hit.key.startswith("tok:")
    )
    target_hits = _extract_anchor_occurrences(target, atomic_tok_keys=source_tok_keys)
    source_masked = _mask_markup_preserving_offsets(source) if entity_pairs else ""
    target_masked = _mask_markup_preserving_offsets(target) if entity_pairs else ""

    findings: list[StructureFinding] = []
    seen_spans: set[tuple[tuple[int, int], tuple[int, int]]] = set()

    for sig in shared_sigs:
        src_pairs = source_by_sig[sig]
        tgt_pairs = target_by_sig[sig]

        src_inside: dict[str, _AnchorHit] = {}
        src_outside: set[str] = set()
        for hit in source_hits:
            pos = _span_position_for_pairs(hit.start, hit.end, src_pairs)
            if pos == "inside":
                src_inside.setdefault(hit.key, hit)
            elif pos == "outside":
                src_outside.add(hit.key)

        exclusive_src = {
            key: hit for key, hit in src_inside.items() if key not in src_outside
        }
        if exclusive_src:
            tgt_inside: set[str] = set()
            tgt_outside: dict[str, _AnchorHit] = {}
            for hit in target_hits:
                if hit.key not in exclusive_src:
                    continue
                pos = _span_position_for_pairs(hit.start, hit.end, tgt_pairs)
                if pos == "inside":
                    tgt_inside.add(hit.key)
                elif pos == "outside":
                    tgt_outside.setdefault(hit.key, hit)

            for key, src_hit in exclusive_src.items():
                if key in tgt_inside or key not in tgt_outside:
                    continue
                tgt_hit = tgt_outside[key]
                span_key = ((src_hit.start, src_hit.end), (tgt_hit.start, tgt_hit.end))
                if span_key in seen_spans:
                    continue
                seen_spans.add(span_key)
                findings.append(
                    StructureFinding(
                        rule_id=TAG_BINDING_RULE_ID,
                        source_span=StructureSpan(
                            src_hit.start, src_hit.end, src_hit.text
                        ),
                        target_span=StructureSpan(
                            tgt_hit.start, tgt_hit.end, tgt_hit.text
                        ),
                    )
                )

        if not entity_pairs:
            continue
        for src_name, tgt_name in entity_pairs:
            if not src_name or not tgt_name:
                continue
            src_spans = _find_entity_spans(source_masked, src_name)
            if not src_spans:
                continue
            src_ent_inside: tuple[int, int] | None = None
            src_ent_outside = False
            for start, end in src_spans:
                pos = _span_position_for_pairs(start, end, src_pairs)
                if pos == "inside" and src_ent_inside is None:
                    src_ent_inside = (start, end)
                elif pos == "outside":
                    src_ent_outside = True
            if src_ent_inside is None or src_ent_outside:
                continue

            tgt_candidates: list[tuple[int, int]] = []
            tgt_candidates.extend(_find_entity_spans(target_masked, tgt_name))
            if src_name != tgt_name:
                tgt_candidates.extend(_find_entity_spans(target_masked, src_name))
            if not tgt_candidates:
                continue
            tgt_ent_inside = False
            tgt_ent_outside: tuple[int, int] | None = None
            for start, end in sorted(set(tgt_candidates)):
                pos = _span_position_for_pairs(start, end, tgt_pairs)
                if pos == "inside":
                    tgt_ent_inside = True
                elif pos == "outside" and tgt_ent_outside is None:
                    tgt_ent_outside = (start, end)
            if tgt_ent_inside or tgt_ent_outside is None:
                continue
            span_key = (src_ent_inside, tgt_ent_outside)
            if span_key in seen_spans:
                continue
            seen_spans.add(span_key)
            findings.append(
                StructureFinding(
                    rule_id=TAG_BINDING_RULE_ID,
                    source_span=StructureSpan(
                        src_ent_inside[0],
                        src_ent_inside[1],
                        source[src_ent_inside[0] : src_ent_inside[1]],
                    ),
                    target_span=StructureSpan(
                        tgt_ent_outside[0],
                        tgt_ent_outside[1],
                        target[tgt_ent_outside[0] : tgt_ent_outside[1]],
                    ),
                )
            )

    return tuple(findings)


def _gender_switch_signature(token: str) -> str:
    """Normalize a `{Male=...;Female=...}` switch to its branch keys."""
    if not _GENDER_SWITCH_RE.fullmatch(token):
        return token
    parts = [part.split("=", 1)[0] + "=" for part in token[1:-1].split(";")]
    return "{" + ";".join(parts) + "}"


def _non_tag_placeholder_counts(text: str) -> Counter[str]:
    """Multiset of non-tag placeholders/template params in ``text``."""
    counts: Counter[str] = Counter()
    for token in extract_placeholders(text):
        if _TAG_RE.fullmatch(token):
            continue
        counts[_gender_switch_signature(token)] += 1
    return counts


def _sensitive_tag_attr_counts(text: str) -> Counter[tuple[str, str, str]]:
    """Multiset of ``(tag_name, attr_name, attr_value)`` for links and media IDs."""
    counts: Counter[tuple[str, str, str]] = Counter()
    for match in _ANY_TAG_OPEN_CLOSE_RE.finditer(text):
        if match.group(1):
            continue
        name = match.group(2).lower()
        raw_attrs = match.group(3)
        if not raw_attrs:
            continue
        for attr_match in _ATTR_PAIR_RE.finditer(raw_attrs):
            attr_name = attr_match.group(1).lower()
            if attr_name not in _SENSITIVE_ATTR_NAMES:
                continue
            attr_val = attr_match.group(2) or attr_match.group(3) or attr_match.group(4) or ""
            counts[(name, attr_name, attr_val)] += 1
    return counts


def _link_opener_counts(text: str) -> Counter[str]:
    """Multiset of exact normalized ``<a ...>`` opener payloads in ``text``."""
    counts: Counter[str] = Counter()
    for match in _ANY_TAG_OPEN_CLOSE_RE.finditer(text):
        if match.group(1) or match.group(2).lower() != "a":
            continue
        raw_attrs = " ".join(match.group(3).split())
        counts[raw_attrs] += 1
    return counts


def _visible_prose_text(text: str) -> str:
    """Strip inline HTML/game tags while preserving placeholders and visible prose."""
    return _ANY_TAG_OPEN_CLOSE_RE.sub("", _TAG_RE.sub("", text))


def classify_tag_integrity_failure(
    source: str,
    target: str,
    findings: Sequence[StructureFinding] | None = None,
) -> TagIntegritySeverity:
    """Shadow-mode classifier: ``fatal_corruption`` vs ``display_only``.

    Pure helper for offline replay and telemetry only; it does not alter
    current delivery gating. Fails closed toward ``fatal_corruption`` whenever
    an output is empty, loses/duplicates/invents a non-tag placeholder or
    template parameter, breaks tag balance/parsing, drops or alters link or
    sensitive attributes (e.g. ``<a href=...>``), drops a display tag
    completely, introduces a tag signature absent from ``source``, or carries
    ``number_missing`` / ``number_unexpected`` / ``tag_binding`` findings.

    Returns ``display_only`` only when the divergence is limited to legal
    splitting or re-nesting of balanced pure display formatting tags already
    present in ``source`` with all semantic anchors and links intact.
    """
    if not is_blank(source) and is_blank(target):
        return TAG_SEVERITY_FATAL
    if not is_blank(_visible_prose_text(source)) and is_blank(
        _visible_prose_text(target)
    ):
        return TAG_SEVERITY_FATAL

    active_findings = (
        check_segment_structure(source, target).findings
        if findings is None
        else tuple(findings)
    )
    finding_rules = {finding.rule_id for finding in active_findings}
    if finding_rules & {
        "empty_target",
        "tag_unbalanced",
        "number_missing",
        "number_unexpected",
        TAG_BINDING_RULE_ID,
    }:
        return TAG_SEVERITY_FATAL

    for finding in active_findings:
        if finding.rule_id not in ("placeholder_missing", "placeholder_unexpected"):
            continue
        span = finding.source_span or finding.target_span
        if span is None or not _TAG_RE.fullmatch(span.text):
            return TAG_SEVERITY_FATAL

    if _non_tag_placeholder_counts(source) != _non_tag_placeholder_counts(target):
        return TAG_SEVERITY_FATAL

    if len(_UNCLOSED_TAG_RE.findall(target)) > len(_UNCLOSED_TAG_RE.findall(source)):
        return TAG_SEVERITY_FATAL

    if check_tag_binding(source, target):
        return TAG_SEVERITY_FATAL

    if _link_opener_counts(source) != _link_opener_counts(target):
        return TAG_SEVERITY_FATAL
    if _sensitive_tag_attr_counts(source) != _sensitive_tag_attr_counts(target):
        return TAG_SEVERITY_FATAL

    source_scan = _scan_paired_tags(source)
    target_scan = _scan_paired_tags(target)
    if target_scan.has_unbalanced:
        return TAG_SEVERITY_FATAL

    source_sig_counts = Counter(pair.signature for pair in source_scan.pairs)
    target_sig_counts = Counter(pair.signature for pair in target_scan.pairs)

    # Every tag signature appearing in target must exist in source, and every
    # non-display tag must keep its exact pair count.
    for sig, tgt_count in target_sig_counts.items():
        if sig not in source_sig_counts:
            return TAG_SEVERITY_FATAL
        if sig[0].lower() not in _DISPLAY_ONLY_TAGS and tgt_count != source_sig_counts[sig]:
            return TAG_SEVERITY_FATAL

    # No source tag pair may be completely dropped, and non-display tags may
    # not change count. Display tags may split (tgt_count >= src_count) or
    # re-nest as long as they remain balanced and preserve attributes.
    for sig, src_count in source_sig_counts.items():
        tgt_count = target_sig_counts.get(sig, 0)
        if sig[0].lower() not in _DISPLAY_ONLY_TAGS:
            if tgt_count != src_count:
                return TAG_SEVERITY_FATAL
        elif tgt_count < src_count:
            return TAG_SEVERITY_FATAL

    # Self-closing tags (including `<br/>`) cannot be legally split or
    # re-nested; any loss or invention is fatal corruption.
    source_self_closing_tokens = Counter(
        t for t in extract_tags(source) if t.endswith("/>")
    )
    target_self_closing_tokens = Counter(
        t for t in extract_tags(target) if t.endswith("/>")
    )
    if source_self_closing_tokens != target_self_closing_tokens:
        return TAG_SEVERITY_FATAL

    return TAG_SEVERITY_DISPLAY_ONLY


# --------------------------------------------------------------------------
# Streaming whole-document group splitter and alignment validator
# --------------------------------------------------------------------------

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


_HTML_PLACEHOLDER_RE = re.compile(r"__WUWA_HTML_[0-9a-f]{16}_[0-9]{4,}__")


def _html_placeholders(text: str) -> list[str]:
    return _HTML_PLACEHOLDER_RE.findall(text)


def _is_html_ph_only(line: str) -> bool:
    return bool(_HTML_PLACEHOLDER_RE.search(line)) and not has_text(_HTML_PLACEHOLDER_RE.sub("", line))


def _stream_token_shifted(
    src_sigs: Sequence[LineSignature],
    tgt_sigs: Sequence[LineSignature],
    k: int,
    line_group: Sequence[int] | None = None,
) -> bool:
    """True only when a locally-unique token moved to an adjacent line (intra-group HTML moves allowed)."""
    missing = src_sigs[k].tokens - tgt_sigs[k].tokens
    return any(
        (
            k > 0
            and tok in tgt_sigs[k - 1].tokens
            and tok not in src_sigs[k - 1].tokens
            and not (tok.startswith("ph:__WUWA_HTML_") and line_group and line_group[k - 1] == line_group[k])
        )
        or (
            k + 1 < len(tgt_sigs)
            and tok in tgt_sigs[k + 1].tokens
            and (k + 1 >= len(src_sigs) or tok not in src_sigs[k + 1].tokens)
            and not (tok.startswith("ph:__WUWA_HTML_") and line_group and line_group[k + 1] == line_group[k])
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
        self.group_sources = tuple(group_sources)
        self.group_bounds: list[tuple[int, int]] = []
        self._group_term_ph_counts: list[Counter[str]] = []
        self._html_ph_owner: dict[str, int] = {}
        self._line_group: list[int] = []
        self._src_html_only: list[bool] = []
        self._src_sigs: list[LineSignature] = []
        offset = 0
        for g_idx, src in enumerate(self.group_sources):
            lines = [line for line in src.split("\n") if has_text(line)]
            self.group_bounds.append((offset, offset + len(lines)))
            self._group_term_ph_counts.append(internal_placeholder_counts(src, term_only=True))
            for tok in _html_placeholders(src):
                self._html_ph_owner[tok] = g_idx
            self._line_group.extend([g_idx] * len(lines))
            self._src_html_only.extend(_is_html_ph_only(line) for line in lines)
            self._src_sigs.extend(line_signature(line) for line in lines)
            offset += len(lines)
        self.total_expected = offset
        self._raw_lines: list[str] = []
        self._tgt_raw_indices: list[int] = []
        self._group_extra_raw: dict[int, list[int]] = {}
        self._tgt_sigs: list[LineSignature] = []
        self._pending_tail = ""
        self.committed_count = 0
        self.aborted = False
        self.abort_reason: str | None = None

    def _slice_group(self, g_idx: int) -> str:
        lo, hi = self.group_bounds[g_idx]
        if lo >= hi:
            return ""
        raw_lo = self._tgt_raw_indices[lo]
        raw_hi = self._tgt_raw_indices[hi - 1]
        if extra := self._group_extra_raw.get(g_idx):
            raw_lo = min(raw_lo, extra[0])
            raw_hi = max(raw_hi, extra[-1])
        return "\n".join(self._raw_lines[raw_lo : raw_hi + 1])

    def _commit_up_to(self, max_group_exclusive: int, cutoff: int | None) -> list[tuple[int, str]]:
        ready: list[tuple[int, str]] = []
        while self.committed_count < max_group_exclusive:
            g_idx = self.committed_count
            if cutoff is not None and self.group_bounds[g_idx][1] > cutoff:
                break
            sliced = self._slice_group(g_idx)
            if internal_placeholder_counts(sliced, term_only=True) != self._group_term_ph_counts[g_idx]:
                self.aborted = True
                self.abort_reason = f"placeholder_mismatch@{g_idx}"
                break
            ready.append((g_idx, sliced))
            self.committed_count += 1
        return ready

    def current_group_draft(self) -> tuple[int, str]:
        """Current uncommitted group index and its accumulated streamed text."""
        g_idx = min(self.committed_count, len(self.group_bounds) - 1)
        lo, hi = self.group_bounds[g_idx]
        seen = len(self._tgt_raw_indices)
        if seen <= lo:
            return g_idx, self._pending_tail
        raw_hi = self._tgt_raw_indices[min(hi, seen) - 1]
        parts = list(self._raw_lines[self._tgt_raw_indices[lo] : raw_hi + 1])
        if seen < hi and self._pending_tail:
            parts.extend(self._raw_lines[raw_hi + 1 :])
            parts.append(self._pending_tail)
        return g_idx, "\n".join(parts)

    def _push_line(self, line: str) -> str | None:
        raw_idx = len(self._raw_lines)
        self._raw_lines.append(line)
        if not has_text(line):
            return None
        k = len(self._tgt_sigs)
        html_phs = _html_placeholders(line)
        if html_phs and _is_html_ph_only(line) and not (k < self.total_expected and self._src_html_only[k]):
            owners = {self._html_ph_owner.get(tok) for tok in html_phs}
            known = {o for o in owners if o is not None}
            if len(known) > 1:
                return f"html_cross_group@{k}"
            if len(owners) == 1 and known:
                owner = next(iter(known))
                cur_g = self._line_group[k] if k < self.total_expected else len(self.group_bounds) - 1
                valid = (owner == cur_g and owner >= self.committed_count) or (
                    k < self.total_expected and k == self.group_bounds[cur_g][0]
                    and owner == cur_g - 1 >= self.committed_count and cur_g not in self._group_extra_raw
                )
                if not valid:
                    return f"html_cross_group@{k}"
                self._group_extra_raw.setdefault(owner, []).append(raw_idx)
                return None
        if k >= self.total_expected:
            return "line_count_exceeded"
        if any((o := self._html_ph_owner.get(t)) is not None and o != self._line_group[k] for t in html_phs):
            return f"html_cross_group@{k}"
        sig = line_signature(line)
        self._tgt_raw_indices.append(raw_idx)
        self._tgt_sigs.append(sig)
        neighbors = tuple(self._src_sigs[j] for j in (k - 1, k + 1) if 0 <= j < self.total_expected)
        if not _stream_struct_compatible(self._src_sigs[k], sig, neighbors):
            return f"struct_mismatch@{k}"
        if _stream_token_shifted(self._src_sigs, self._tgt_sigs, k, self._line_group):
            return f"token_shift@{k}"
        if k > 0 and _stream_token_shifted(self._src_sigs, self._tgt_sigs, k - 1, self._line_group):
            return f"token_shift@{k - 1}"
        return None

    def _collect_ready(self) -> list[tuple[int, str]]:
        n, n_groups = len(self._tgt_sigs), len(self.group_bounds)
        if self.committed_count >= n_groups - 1:
            return []
        k_chk = n - 2
        if k_chk < self.group_bounds[self.committed_count][1] or not _strong_anchor_confirms(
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
            err = self._push_line(line)
            if err is not None:
                self.aborted, self.abort_reason = True, err
                return committed
            committed.extend(self._collect_ready())
            if self.aborted:
                return committed
        return committed

    def finish(self) -> list[tuple[int, str]]:
        """Finalize at normal stream end (non-truncated ``finish_reason``)."""
        if self.aborted:
            return []
        if self._pending_tail:
            tail, self._pending_tail = self._pending_tail, ""
            err = self._push_line(tail)
            if err is not None:
                self.aborted, self.abort_reason = True, err
                return []
        if len(self._tgt_sigs) != self.total_expected:
            self.aborted = True
            self.abort_reason = f"eof_line_count:{len(self._tgt_sigs)}!={self.total_expected}"
            return []
        return self._commit_up_to(len(self.group_bounds), None)
