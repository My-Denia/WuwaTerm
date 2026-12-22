"""Bounded local paragraph repair for one plain, unlocked segment.

The paragraph-count repair in ``sentence`` can only move blank lines: when the
model folds a title into the first body paragraph, the answer's lines no longer
answer the source's lines and a regroup cannot put the missing paragraph back.
The alternative to a full retranslation is one bounded edit on the draft --
insert the one missing paragraph's translation, or split one merged draft
paragraph at a real boundary -- so every paragraph that is already good is
kept verbatim.

This module owns the deterministic half of that repair: parsing the model's
one-line patch, deciding whether the edit is safe, applying it, and building the
instruction that asks for it. It is pure: no model, no storage, no prompt
registry. The call itself stays in ``sentence``.

A patch is accepted only when it is narrow enough to audit:

* the draft has exactly one paragraph fewer than the source (a single gap),
* an ``insert`` names a source paragraph that occurs once and copies its
  translation into the gap's position,
* a ``split`` edits one draft paragraph and only inserts a paragraph
  separator: removing the new separator gives the draft back word for word,
* the edit keeps numbers, placeholders and inline tags, does not re-insert text
  the draft already carries (including a near-copy that differs only in
  punctuation), does not re-add a title the draft already fused, does not cut a
  phrase in half, and does not flip a source paragraph's negation.

When any of that is unknown the model can always answer ``[]``. Abstaining
leaves the first answer in place; a wrong patch does not.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from enum import Enum
import json
import re
import unicodedata

from .normalize import layout_text, normalize_text
from .structural_checks import check_segment_structure, paired_tag_integrity

PARAGRAPH_SEPARATOR = "\n\n"
# The value is one paragraph of a translated segment, not a document. The bound
# keeps a runaway answer from turning the repair into a second translation.
MAX_PATCH_VALUE_CHARS = 2000


class PatchRejectionCode(str, Enum):
    """Stable reason codes for a refused patch (observability and regressions).

    The first group is decided before any semantic check: these patches never
    reach a model call in the production path, so their codes say "do not ask".
    The second group is the semantic audit of an otherwise well-formed edit.
    """

    LOCKED_INPUT = "locked_input"
    TAG_DAMAGE = "tag_damage"
    MALFORMED_PATCH = "malformed_patch"
    ABSTAINED = "abstained"
    STRUCTURE_DAMAGE = "structure_damage"
    DIRECTION_MISMATCH = "direction_mismatch"
    LINE_COUNT_MISMATCH = "line_count_mismatch"
    EXACT_DUPLICATE = "exact_duplicate"
    SOURCE_PARAGRAPH_MISSING = "source_paragraph_missing"
    SOURCE_PARAGRAPH_AMBIGUOUS = "source_paragraph_ambiguous"
    PARAGRAPH_COUNT_MISMATCH = "paragraph_count_mismatch"
    SPLIT_KEY_MISMATCH = "split_key_mismatch"
    NUMBER_DAMAGE = "number_damage"
    PLACEHOLDER_DAMAGE = "placeholder_damage"
    NEAR_DUPLICATE = "near_duplicate"
    FUSED_TITLE_REINSERT = "fused_title_reinsert"
    MISPLACED_SPLIT = "misplaced_split"
    POLARITY_INVERSION = "polarity_inversion"
    LENGTH_ANOMALY = "length_anomaly"


@dataclass(frozen=True)
class ParagraphPatch:
    """One bounded edit: ``insert`` a missing paragraph or ``split`` a draft one."""

    kind: str
    key: str
    value: str


@dataclass(frozen=True)
class PatchRejection:
    code: PatchRejectionCode
    detail: str = ""


@dataclass(frozen=True)
class ParagraphPatchRequest:
    """Everything the decision reads about the segment being repaired.

    ``locked_text`` defaults to ``source``. A request carrying any lock (or a
    locked view that differs from the source) is outside the plain arm: the
    repair prompt would have to explain opaque placeholders, and this module
    deliberately does not.
    """

    source: str
    draft: str
    to_chinese: bool = True
    locks: tuple[tuple[str, str, str], ...] = ()
    locked_text: str | None = None


@dataclass(frozen=True)
class PatchDecision:
    """The accepted output, or the structured reason nothing was applied."""

    patch: ParagraphPatch | None
    output: str | None
    rejection: PatchRejection | None

    @property
    def accepted(self) -> bool:
        return self.output is not None

    @property
    def code(self) -> PatchRejectionCode | None:
        return None if self.rejection is None else self.rejection.code


def paragraphs(text: str) -> tuple[str, ...]:
    """Non-empty paragraphs in reading order, stripped at their edges."""
    return tuple(
        block.strip()
        for block in re.split(r"\n[ \t]*\n", text.replace("\r\n", "\n").replace("\r", "\n"))
        if block.strip()
    )


def parse_patch(raw: str | Sequence[object]) -> ParagraphPatch | None:
    """Parse the model's one-line JSON patch; ``None`` means an explicit abstain.

    Accepts the JSON text or an already-decoded sequence. Anything that is not
    exactly ``[]`` or ``["insert"|"split", key, value]`` with non-empty strings
    raises :class:`ValueError` with a fixed, non-source-bearing detail.
    """
    if isinstance(raw, str):
        try:
            decoded = json.loads(raw)
        except (TypeError, ValueError) as exc:
            raise ValueError("patch is not JSON") from exc
    else:
        decoded = raw
    if not isinstance(decoded, (list, tuple)):
        raise ValueError("patch is not a JSON array")
    if len(decoded) == 0:
        return None
    if len(decoded) != 3:
        raise ValueError("patch must hold exactly three items")
    kind, key, value = decoded
    if kind not in ("insert", "split"):
        raise ValueError("patch kind must be insert or split")
    if not isinstance(key, str) or not isinstance(value, str):
        raise ValueError("patch key and value must be strings")
    key = key.strip()
    value = value.strip()
    if not key or not value:
        raise ValueError("patch key and value must be non-empty")
    if len(value) > MAX_PATCH_VALUE_CHARS:
        raise ValueError("patch value is too long")
    if PARAGRAPH_SEPARATOR in value.replace("\r\n", "\n"):
        raise ValueError("patch value must be one paragraph")
    if _has_control_char(value):
        raise ValueError("patch value holds a control character")
    return ParagraphPatch(kind=kind, key=key, value=value)


def decide_patch(
    request: ParagraphPatchRequest,
    raw: str | Sequence[object],
) -> PatchDecision:
    """Audit one patch against the segment and return the spliced output or a code.

    The entry checks run first: locked input, inline-tag damage in the original
    draft, malformed shape, abstain. The single-gap premise is the next gate,
    and only the candidate the patch produces is judged on structure. Numbers
    and placeholders are not scanned at the entry: a draft that lost one is
    exactly what this repair exists for, and the spliced candidate is where
    the real kernel decides whether the patch restored them.
    """
    locked_text = request.source if request.locked_text is None else request.locked_text
    if request.locks or locked_text != request.source:
        return _reject(PatchRejectionCode.LOCKED_INPUT, "plain single-gap arm only")
    if paired_tag_integrity(request.source, request.draft) is False:
        return _reject(PatchRejectionCode.TAG_DAMAGE, "draft broke inline tags")
    try:
        patch = parse_patch(raw)
    except ValueError as exc:
        return _reject(PatchRejectionCode.MALFORMED_PATCH, str(exc))
    if patch is None:
        return _reject(PatchRejectionCode.ABSTAINED, "model declined the edit")

    source_paragraphs = paragraphs(request.source)
    draft_paragraphs = paragraphs(request.draft)
    if not source_paragraphs or not draft_paragraphs:
        return _reject(PatchRejectionCode.MALFORMED_PATCH, "empty source or draft")
    if patch.kind == "insert":
        decision = _decide_insert(request, patch, source_paragraphs, draft_paragraphs)
    else:
        decision = _decide_split(request, patch, source_paragraphs, draft_paragraphs)
    if not decision.accepted or decision.output is None:
        return decision
    return _accept_after_structure(decision, request.source)


def build_patch_instruction(
    source: str,
    draft: str,
    *,
    to_chinese: bool = True,
    max_chars: int = 1500,
) -> str:
    """The bounded in-place repair instruction for one single-gap segment.

    It shows both paragraph inventories so the model edits what exists instead
    of retranslating, and it states the exact patch shapes this module accepts.
    The text is source-derived data; it is bounded so a long segment cannot turn
    the corrective call into a second full request.
    """
    source_paragraphs = paragraphs(source)
    draft_paragraphs = paragraphs(draft)
    direction = "Chinese" if to_chinese else "English"
    lines = [
        "The draft does not match the source's paragraph count "
        f"(source {len(source_paragraphs)}, draft {len(draft_paragraphs)}).",
        "Repair only the missing paragraph with one bounded edit; do not "
        "retranslate paragraphs that are already correct.",
        "Reply with exactly one JSON array and nothing else:",
        '  ["insert", "<exact source paragraph>", "<its translation>"]',
        '  ["split", "<exact draft paragraph>", "<its left part>"]',
        "  []",
        f"Rules: write the translation in {direction}; the inserted source "
        "paragraph must occur exactly once in the source; a split may only "
        "insert a paragraph break at a sentence or clause boundary, and its "
        "left part must be an exact prefix of the draft paragraph; never copy "
        "text the draft already contains; keep every number, placeholder and "
        "inline tag; when no safe edit exists, reply [].",
    ]
    fixed_chars = len("\n".join(lines))
    labels = len("Source paragraphs:") + len("Draft paragraphs:")
    if fixed_chars + labels + 4 > max_chars:
        # The rules prose gives way before the inventories: the model can still
        # act on the paragraph lists, but not on a list it never saw.
        lines_text = "\n".join(lines)[: max(0, max_chars - labels - 4)]
        fixed_chars = len(lines_text)
    else:
        lines_text = "\n".join(lines)
    budget = max(0, max_chars - fixed_chars - labels - 4)
    # Reserve half for the draft: it is the side the model edits, so it is the
    # side that must never be the one truncated away.
    draft_floor = min(budget, max(12 * len(draft_paragraphs), budget // 2))
    source_section = _bounded_inventory(source_paragraphs, budget - draft_floor)
    draft_section = _bounded_inventory(
        draft_paragraphs, budget - len(source_section)
    )
    return (
        f"{lines_text}\nSource paragraphs:\n{source_section}"
        f"\nDraft paragraphs:\n{draft_section}"
    )[:max_chars]


def _bounded_inventory(items: Sequence[str], budget: int) -> str:
    """Numbered paragraph lines that together fit ``budget`` scalars.

    Each line is bounded first, then whole lines are kept while they fit, so a
    section is never cut in the middle of a paragraph it started to show.
    """
    if not items or budget <= 0:
        return ""
    per_line = max(12, budget // len(items) - 6)
    rendered = [
        f"  {index}: {_bounded(paragraph, per_line)}"
        for index, paragraph in enumerate(items)
    ]
    kept: list[str] = []
    used = 0
    for line in rendered:
        cost = len(line) + (1 if kept else 0)
        if used + cost > budget:
            break
        kept.append(line)
        used += cost
    return "\n".join(kept)


def split_is_well_placed(left: str, right: str, *, to_chinese: bool) -> bool:
    """Whether a paragraph break between ``left`` and ``right`` is a real boundary.

    A boundary is punctuation that closes a clause or sentence, optionally
    followed by closing quotes or brackets. Without punctuation the cut is only
    legal when the right side opens a new clause (a subject, connective or
    sentence opener) and the left side does not end on a word that needs its
    complement -- ``禁止 | 进入`` is a verb and its object, not two clauses.
    Fragments that are only punctuation, or that start with a closing bracket,
    are rejected in every case.
    """
    raw_left, raw_right = left, right
    left = left.rstrip()
    right = right.lstrip()
    if not left or not right:
        return False
    if _core_scalars(left) == 0 or _core_scalars(right) == 0:
        return False
    if right[0] in _CLOSING_CHARS:
        return False
    if left[-1] in _OPENING_CHARS:
        return False
    if left[-1] in _BOUNDARY_CHARS:
        return True
    if left[-1] in _CLOSING_CHARS and left[-2:-1] and left[-2] in _BOUNDARY_CHARS:
        return True
    if not to_chinese:
        # An unpunctuated English cut is a word boundary: it must fall on
        # whitespace, and the right side must start a new sentence.
        separated = raw_left != left or raw_right != right
        if not separated:
            return False
        if not right[0].isupper() or not left[-1].isalnum():
            return False
        return not _ends_with_dangling_prefix(left)
    if _ends_with_dangling_prefix(left):
        return False
    return any(right.startswith(opener) for opener in _CLAUSE_OPENERS_ZH)


def _decide_insert(
    request: ParagraphPatchRequest,
    patch: ParagraphPatch,
    source_paragraphs: tuple[str, ...],
    draft_paragraphs: tuple[str, ...],
) -> PatchDecision:
    positions = [i for i, paragraph in enumerate(source_paragraphs) if paragraph == patch.key]
    if not positions:
        return _reject(
            PatchRejectionCode.SOURCE_PARAGRAPH_MISSING,
            "inserted source paragraph is not in the source",
        )
    if len(positions) > 1:
        return _reject(
            PatchRejectionCode.SOURCE_PARAGRAPH_AMBIGUOUS,
            "inserted source paragraph occurs more than once",
        )
    if len(draft_paragraphs) != len(source_paragraphs) - 1:
        return _reject(
            PatchRejectionCode.PARAGRAPH_COUNT_MISMATCH,
            "insert needs exactly one missing paragraph",
        )
    index = positions[0]
    value = patch.value
    if value in request.draft:
        return _reject(PatchRejectionCode.EXACT_DUPLICATE, "value is already in the draft")
    if _near_duplicate(value, draft_paragraphs):
        return _reject(
            PatchRejectionCode.NEAR_DUPLICATE,
            "value nearly repeats text the draft already has",
        )
    if _fused_title_reinsert(
        patch.key, source_paragraphs, draft_paragraphs, index
    ):
        return _reject(
            PatchRejectionCode.FUSED_TITLE_REINSERT,
            "draft already fused a title at the gap",
        )
    direction = _direction_defect(patch.key, value, to_chinese=request.to_chinese)
    if direction is not None:
        return _reject(PatchRejectionCode.DIRECTION_MISMATCH, direction)
    if not _line_count_fits(patch.key, value):
        return _reject(
            PatchRejectionCode.LINE_COUNT_MISMATCH,
            "value has more lines than the source paragraph it replaces",
        )
    source_numbers = _number_tokens(patch.key)
    if not _tokens_covered(source_numbers, _number_tokens(value)):
        return _reject(PatchRejectionCode.NUMBER_DAMAGE, "inserted value lost a number")
    source_placeholders = _placeholder_tokens(patch.key)
    if not _tokens_covered(source_placeholders, _placeholder_tokens(value)):
        return _reject(
            PatchRejectionCode.PLACEHOLDER_DAMAGE,
            "inserted value lost a placeholder",
        )
    polarity = _polarity_defect(patch.key, value, to_chinese=request.to_chinese)
    if polarity is not None:
        return _reject(PatchRejectionCode.POLARITY_INVERSION, polarity)
    if not _length_ratio_ok(patch.key, value, to_chinese=request.to_chinese):
        return _reject(PatchRejectionCode.LENGTH_ANOMALY, "value is far from one paragraph")
    output = PARAGRAPH_SEPARATOR.join(
        (*draft_paragraphs[:index], value, *draft_paragraphs[index:])
    )
    return PatchDecision(patch=patch, output=output, rejection=None)


def _decide_split(
    request: ParagraphPatchRequest,
    patch: ParagraphPatch,
    source_paragraphs: tuple[str, ...],
    draft_paragraphs: tuple[str, ...],
) -> PatchDecision:
    key = patch.key
    if draft_paragraphs.count(key) != 1:
        return _reject(
            PatchRejectionCode.SPLIT_KEY_MISMATCH,
            "split key is not exactly one draft paragraph",
        )
    if not key.startswith(patch.value):
        return _reject(
            PatchRejectionCode.SPLIT_KEY_MISMATCH,
            "split value is not a prefix of the key",
        )
    tail = key[len(patch.value) :]
    if not tail.strip():
        return _reject(PatchRejectionCode.SPLIT_KEY_MISMATCH, "split leaves an empty half")
    if len(draft_paragraphs) + 1 != len(source_paragraphs):
        return _reject(
            PatchRejectionCode.PARAGRAPH_COUNT_MISMATCH,
            "split needs exactly one merged paragraph",
        )
    if not split_is_well_placed(
        patch.value, tail, to_chinese=request.to_chinese
    ):
        return _reject(
            PatchRejectionCode.MISPLACED_SPLIT,
            "split point is not a sentence or clause boundary",
        )
    left = patch.value.rstrip()
    right = tail.lstrip()
    output = _replace_paragraph(
        request.draft, key, f"{left}{PARAGRAPH_SEPARATOR}{right}"
    )
    if output is None:
        return _reject(
            PatchRejectionCode.SPLIT_KEY_MISMATCH,
            "split key is not one whole paragraph",
        )
    return PatchDecision(patch=patch, output=output, rejection=None)


def _replace_paragraph(draft: str, key: str, replacement: str) -> str | None:
    """Replace one whole paragraph, never a substring inside another.

    ``str.replace`` would edit the first textual occurrence even when it sits
    inside a longer paragraph; the paragraph edges (blank line or text edge,
    ignoring the spaces the paragraph split strips) decide instead. Line
    endings are normalized first, and a blank separator may hold spaces, so a
    CRLF draft and a padded blank line behave like a plain one.
    """
    text = draft.replace("\r\n", "\n").replace("\r", "\n")
    for match in re.finditer(re.escape(key), text):
        start, end = match.span()
        before = text[:start]
        after = text[end:]
        starts_block = not before or re.search(r"\n[ \t]*\n\Z", before) is not None
        ends_block = not after or re.match(r"[ \t]*\n[ \t]*\n", after) is not None
        if starts_block and ends_block:
            return before + replacement + after
    return None


def _reject(code: PatchRejectionCode, detail: str = "") -> PatchDecision:
    return PatchDecision(patch=None, output=None, rejection=PatchRejection(code, detail))


def _bounded(text: str, limit: int = 300) -> str:
    flat = " ".join(text.split())
    return flat if len(flat) <= limit else flat[: limit - 1] + "\u2026"


def _has_control_char(text: str) -> bool:
    return any(unicodedata.category(char) == "Cc" and char not in "\n\t" for char in text)


def _core_scalars(text: str) -> int:
    return sum(1 for char in text if char.isalnum())


# --- final structure acceptance -------------------------------------------

# Kernel number rules report the unmatched side with its span. A number that
# the translation wrote in the other script (2 -> 二) is not a loss.
_NUMBER_RULE_IDS = frozenset({"number_missing", "number_unexpected"})


def _accept_after_structure(
    decision: PatchDecision, source: str
) -> PatchDecision:
    """Judge the spliced candidate with the shared structure checks.

    Entry only proves the original draft was not already broken. The patch is
    the change under test, so its candidate goes through the same two checks
    the translation path uses: paired inline tags, then the Layer-1 structure
    report. Number findings whose value survives in another spelling are
    dropped; everything else is a refusal.
    """
    target = decision.output
    assert target is not None
    if paired_tag_integrity(source, target) is False:
        return _reject(
            PatchRejectionCode.TAG_DAMAGE, "spliced candidate broke inline tags"
        )
    report = check_segment_structure(layout_text(source), layout_text(target))
    damaged = sorted(
        {
            finding.rule_id
            for finding in report.findings
            if not _number_finding_is_localized(finding, target)
        }
    )
    if damaged:
        return _reject(
            PatchRejectionCode.STRUCTURE_DAMAGE,
            "spliced candidate damaged: " + ",".join(damaged),
        )
    return decision


def _number_finding_is_localized(finding: object, target: str) -> bool:
    """Whether a kernel number finding has an equivalent spelling in ``target``."""
    rule_id = getattr(finding, "rule_id", "")
    if rule_id not in _NUMBER_RULE_IDS:
        return False
    span = (
        getattr(finding, "source_span", None)
        if rule_id == "number_missing"
        else getattr(finding, "target_span", None)
    )
    text = getattr(span, "text", "") if span is not None else ""
    if not text:
        return False
    return bool(_number_tokens(text) & _number_tokens(target))


# --- direction and layout --------------------------------------------------

_CJK_CHAR_RE = re.compile(r"[\u3400-\u9fff]")
_LATIN_CHAR_RE = re.compile(r"[A-Za-z]")


def _direction_defect(
    source_paragraph: str, value: str, *, to_chinese: bool
) -> str | None:
    """Whether the value is written in the target's script at all.

    A model that answers ``Setting`` for a Chinese direction has not
    translated; a proper noun or a pure-number paragraph is exempt because
    there is nothing to translate in it.
    """
    if not _LATIN_CHAR_RE.search(source_paragraph) and not _CJK_CHAR_RE.search(
        source_paragraph
    ):
        return None
    if to_chinese:
        if _CJK_CHAR_RE.search(value) is None:
            return "value has no Chinese while the target is Chinese"
    elif _LATIN_CHAR_RE.search(value) is None:
        return "value has no Latin while the target is English"
    return None


def _line_count_fits(source_paragraph: str, value: str) -> bool:
    """A one-line source paragraph gets a one-line translation."""
    return value.count("\n") <= source_paragraph.count("\n")


# --- numbers and placeholders ---------------------------------------------

_NUMBER_RE = re.compile(r"\d+(?:[.,]\d+)?")
_CN_NUMERAL_RE = re.compile(r"[零一二三四五六七八九十百千]+")
_PLACEHOLDER_RE = re.compile(r"__WUWA_[A-Z]+_[0-9a-f]{16}_[0-9]+__")
_CN_DIGITS = "零一二三四五六七八九"
_CN_VALUES = {
    "零": 0,
    "一": 1,
    "二": 2,
    "三": 3,
    "四": 4,
    "五": 5,
    "六": 6,
    "七": 7,
    "八": 8,
    "九": 9,
}



# --- numbers and placeholders ---------------------------------------------

_NUMBER_RE = re.compile(r"\d+(?:[.,]\d+)?")
_CN_NUMERAL_RE = re.compile(r"[零一二三四五六七八九十百千]+")
_PLACEHOLDER_RE = re.compile(r"__WUWA_[A-Z]+_[0-9a-f]{16}_[0-9]+__")
_CN_DIGITS = "零一二三四五六七八九"
_CN_VALUES = {
    "零": 0,
    "一": 1,
    "二": 2,
    "三": 3,
    "四": 4,
    "五": 5,
    "六": 6,
    "七": 7,
    "八": 8,
    "九": 9,
}


def _number_tokens(text: str) -> frozenset[str]:
    """Every number spelling a reader could consider the same number.

    A digit string and its Chinese reading are the same number: ``2`` and
    ``二`` must not read as a loss when the direction is into Chinese. The
    digit-by-digit reading is included because years are written that way.
    Internal placeholders are masked first: their nonces are not numbers.
    """
    text = _PLACEHOLDER_RE.sub(" ", text)
    forms: set[str] = set()
    for match in _NUMBER_RE.finditer(text):
        token = match.group(0)
        forms.add(token)
        integer = token.replace(",", "").split(".")[0]
        if integer.isdigit():
            reading = _chinese_numeral(integer)
            if reading:
                forms.add(reading)
            if len(integer) > 1:
                forms.add("".join(_CN_DIGITS[int(digit)] for digit in integer))
    for match in _CN_NUMERAL_RE.finditer(text):
        token = match.group(0)
        forms.add(token)
        value = _chinese_value(token)
        if value is not None:
            forms.add(str(value))
    return frozenset(forms)


def _chinese_value(text: str) -> int | None:
    """Read a plain Chinese numeral (up to the thousands), or ``None``."""
    total = 0
    current = 0
    for char in text:
        if char in _CN_VALUES:
            current = _CN_VALUES[char]
        elif char == "十":
            total += (current or 1) * 10
            current = 0
        elif char == "百":
            total += (current or 1) * 100
            current = 0
        elif char == "千":
            total += (current or 1) * 1000
            current = 0
        else:
            return None
    return total + current


def _chinese_numeral(digits: str) -> str | None:
    if not digits.isdigit() or len(digits) > 4:
        return None
    value = int(digits)
    if value == 0:
        return _CN_DIGITS[0]
    if value < 10:
        return _CN_DIGITS[value]
    if value < 20:
        return "十" + (_CN_DIGITS[value % 10] if value % 10 else "")
    if value < 100:
        return _CN_DIGITS[value // 10] + "十" + (
            _CN_DIGITS[value % 10] if value % 10 else ""
        )
    if value < 1000:
        hundreds, rest = divmod(value, 100)
        head = _CN_DIGITS[hundreds] + "百"
        if rest == 0:
            return head
        if rest < 10:
            return head + "零" + _CN_DIGITS[rest]
        return head + (_chinese_numeral(str(rest)) or "")
    return None


def _placeholder_tokens(text: str) -> frozenset[str]:
    return frozenset(match.group(0) for match in _PLACEHOLDER_RE.finditer(text))


def _tokens_covered(required: frozenset[str], available: frozenset[str]) -> bool:
    return required <= available


# --- duplicate and re-insertion checks -------------------------------------

_NGRAM = 2
_NEAR_JACCARD = 0.8
_NEAR_SIMILARITY = 0.85


def _char_ngrams(text: str, size: int = _NGRAM) -> frozenset[str]:
    if len(text) < size:
        return frozenset({text}) if text else frozenset()
    return frozenset(text[i : i + size] for i in range(len(text) - size + 1))


def _jaccard(left: str, right: str) -> float:
    a = _char_ngrams(left)
    b = _char_ngrams(right)
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def _edit_similarity(left: str, right: str) -> float:
    """Normalized Levenshtein similarity, ``1 - distance / longer length``."""
    if not left or not right:
        return 0.0
    if left == right:
        return 1.0
    previous = list(range(len(right) + 1))
    for i, left_char in enumerate(left, 1):
        current = [i]
        for j, right_char in enumerate(right, 1):
            current.append(
                min(
                    previous[j] + 1,
                    current[j - 1] + 1,
                    previous[j - 1] + (left_char != right_char),
                )
            )
        previous = current
    return 1.0 - previous[-1] / max(len(left), len(right))


def _duplicate_key(text: str) -> str:
    """Punctuation- and space-blind form used only to compare two strings.

    The observed bypass changes the final ``。`` to ``！``; punctuation is not
    meaning here, so it must not be able to hide a copy. The key is never
    emitted or matched against source offsets.
    """
    return "".join(char for char in normalize_text(text) if char.isalnum())


def _near_duplicate(value: str, draft_paragraphs: Sequence[str]) -> bool:
    """Whether ``value`` is the draft's own text with cosmetic changes.

    A punctuation- or space-only variant is the observed failure: the literal
    substring guard misses ``城门关闭了！`` against ``城门关闭了。``. Normalized
    containment catches it, and the n-gram/edit measures catch a paraphrase
    that rewrites a few characters instead of only the ending.
    """
    normalized = _duplicate_key(value)
    if len(normalized) < 3:
        return False
    for paragraph in draft_paragraphs:
        other = _duplicate_key(paragraph)
        if not other:
            continue
        if normalized in other or (len(other) >= 4 and other in normalized):
            return True
        if _jaccard(normalized, other) >= _NEAR_JACCARD:
            return True
        if _edit_similarity(normalized, other) >= _NEAR_SIMILARITY:
            return True
    return False


_INLINE_TITLE_RE = re.compile(r"^\s*[^\s：:，。！？、—\-]{1,12}\s*[：:—\-–]\s*\S")
_SENTENCE_FINAL = "。！？.!?;；"


def _looks_like_heading(paragraph: str) -> bool:
    text = paragraph.strip()
    if not text or "\n" in text or len(text) > 24:
        return False
    return not text.endswith(tuple(_SENTENCE_FINAL))


def _fused_title_reinsert(
    source_paragraph: str,
    source_paragraphs: Sequence[str],
    draft_paragraphs: Sequence[str],
    index: int,
) -> bool:
    """Whether the draft already carries the heading this insert would add.

    The observed case: the draft fused ``Setting`` into ``世界观：城市陷落了。``
    and the patch re-inserts ``设定``. The inline title is a synonym, so the
    check cannot compare the heading itself; it checks the shape -- a short
    unpunctuated source paragraph, the draft paragraph at the gap opening with
    ``title:`` or ``title --``, and the next source paragraph not being an
    inline-title line itself. Only the paragraph at the gap is inspected: an
    earlier one belongs to different source content. A false positive only
    costs an abstain, which leaves the draft alone.
    """
    if not _looks_like_heading(source_paragraph):
        return False
    if index >= len(draft_paragraphs):
        return False
    if not _INLINE_TITLE_RE.match(draft_paragraphs[index]):
        return False
    following = (
        source_paragraphs[index + 1]
        if index + 1 < len(source_paragraphs)
        else ""
    )
    return not _INLINE_TITLE_RE.match(following)


# --- split boundary --------------------------------------------------------

_BOUNDARY_CHARS = frozenset("。！？；：，、…—,.!?;:")
_CLOSING_CHARS = frozenset("”’」』）)】》〕\"'")
_OPENING_CHARS = frozenset("“‘「『（(【《〔")
_CLAUSE_OPENERS_ZH = (
    "但",
    "而",
    "于是",
    "然后",
    "后来",
    "因为",
    "所以",
    "如果",
    "当",
    "虽然",
    "不过",
    "另外",
    "同时",
    "接着",
    "最后",
    "他",
    "她",
    "它",
    "我",
    "你",
    "这",
    "那",
)
# Words that need a complement: cutting right after them splits a phrase.
_DANGLING_PREFIXES_ZH = (
    "禁止",
    "不要",
    "不能",
    "不可",
    "无法",
    "没有",
    "并非",
    "不得",
    "严禁",
    "别",
    "勿",
    "请",
    "让",
    "把",
    "被",
    "在",
    "从",
    "向",
    "对",
    "为",
)
_DANGLING_PREFIXES_EN = frozenset(
    {
        "a",
        "an",
        "the",
        "to",
        "of",
        "and",
        "or",
        "but",
        "not",
        "no",
        "never",
        "for",
        "with",
        "without",
        "in",
        "on",
        "at",
        "by",
        "from",
        "is",
        "was",
        "are",
        "were",
        "be",
    }
)


def _ends_with_dangling_prefix(left: str) -> bool:
    stripped = left.rstrip()
    if any(stripped.endswith(prefix) for prefix in _DANGLING_PREFIXES_ZH):
        return True
    words = re.findall(r"[A-Za-z']+", stripped)
    return bool(words) and words[-1].casefold() in _DANGLING_PREFIXES_EN


# --- polarity and length ---------------------------------------------------

_NEGATION_EN_RE = re.compile(
    r"(?i)(?<![A-Za-z])(?:"
    r"not(?!\s+(?:only|long|to\s+mention))|"
    r"no(?!\s+wonder|\s+matter|\.\s*\d)|"
    r"never|none|nobody|nothing|nowhere|neither|nor|without|"
    r"forbid(?:den)?|prohibit(?:ed)?|den(?:y|ied)|banned|"
    r"cannot|can't|don't|doesn't|didn't|mustn't|shouldn't|won't|"
    r"wasn't|weren't|isn't|aren't|hasn't|haven't|hadn't|couldn't|"
    r"wouldn't|refuse[sd]?"
    r")(?![A-Za-z])"
)
# Chinese negation phrases, never a lone scalar: 无音区, 沉没 and 告别 contain
# 无, 没 and 别 but are not negations, and a false marker rejects a good patch.
_NEGATION_ZH_RE = re.compile(
    r"不是|不会|不要|不能|不可|不得|不准|不许|不该|不应|不再|不曾|"
    r"并未|并不|绝不|从不|毫不|没有|未能|尚未|从未|并非|无法|无需|"
    r"无效|无疑|未(?!来)|禁止|严禁|切勿|拒绝|勿"
)


def _has_negation(text: str, *, to_chinese: bool) -> bool:
    pattern = _NEGATION_ZH_RE if to_chinese else _NEGATION_EN_RE
    return pattern.search(text) is not None


def _polarity_defect(source_paragraph: str, value: str, *, to_chinese: bool) -> str | None:
    """Whether the inserted translation flipped the source's negation.

    A forbidden action translated as ``允许进入`` is worse than no repair, and a
    positive sentence that gains a strong negation is the same error mirrored.
    The check is deliberately coarse -- a negation marker, not a full semantic
    judgment -- so an uncertain pair should have answered ``[]``.
    """
    source_negative = _has_negation(source_paragraph, to_chinese=not to_chinese)
    value_negative = _has_negation(value, to_chinese=to_chinese)
    if source_negative and not value_negative:
        return "source is negative but the inserted value is not"
    if not source_negative and value_negative:
        return "inserted value adds a negation the source does not have"
    return None


def _length_ratio_ok(source_paragraph: str, value: str, *, to_chinese: bool) -> bool:
    source = len(re.sub(r"\s+", "", source_paragraph))
    target = len(re.sub(r"\s+", "", value))
    if source == 0:
        return True
    ratio = target / source
    if to_chinese:
        return 0.08 <= ratio <= 2.0
    return 0.1 <= ratio <= 6.0
