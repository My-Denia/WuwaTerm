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

from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from enum import Enum
import json
import re
import unicodedata

from .normalize import normalize_text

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

    The entry checks run first and in this order: locked input, broken inline
    tags, malformed shape, abstain, lost numbers/placeholders. They are the
    cases where asking the model was the mistake, so the production path never
    spends a call on them.
    """
    locked_text = request.source if request.locked_text is None else request.locked_text
    if request.locks or locked_text != request.source:
        return _reject(PatchRejectionCode.LOCKED_INPUT, "plain single-gap arm only")
    tag_defect = paired_tag_defect(request.source, request.draft)
    if tag_defect is not None:
        return _reject(PatchRejectionCode.TAG_DAMAGE, tag_defect)
    try:
        patch = parse_patch(raw)
    except ValueError as exc:
        return _reject(PatchRejectionCode.MALFORMED_PATCH, str(exc))
    if patch is None:
        return _reject(PatchRejectionCode.ABSTAINED, "model declined the edit")
    number_detail = _lost_source_tokens(
        request.source, request.draft, _digit_tokens
    )
    if number_detail:
        return _reject(PatchRejectionCode.NUMBER_DAMAGE, number_detail)
    placeholder_detail = _lost_source_tokens(
        request.source, request.draft, _placeholder_tokens
    )
    if placeholder_detail:
        return _reject(PatchRejectionCode.PLACEHOLDER_DAMAGE, placeholder_detail)

    source_paragraphs = paragraphs(request.source)
    draft_paragraphs = paragraphs(request.draft)
    if not source_paragraphs or not draft_paragraphs:
        return _reject(PatchRejectionCode.MALFORMED_PATCH, "empty source or draft")
    if patch.kind == "insert":
        return _decide_insert(request, patch, source_paragraphs, draft_paragraphs)
    return _decide_split(request, patch, source_paragraphs, draft_paragraphs)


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
    total = len(source_paragraphs) + len(draft_paragraphs)
    room = max_chars - fixed_chars - labels - 2 * total
    per_paragraph = max(40, room // max(1, total))
    lines.append("Source paragraphs:")
    lines.extend(
        f"  {index}: {_bounded(paragraph, per_paragraph)}"
        for index, paragraph in enumerate(source_paragraphs)
    )
    lines.append("Draft paragraphs:")
    lines.extend(
        f"  {index}: {_bounded(paragraph, per_paragraph)}"
        for index, paragraph in enumerate(draft_paragraphs)
    )
    return "\n".join(lines)[:max_chars]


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
    if _fused_title_reinsert(patch.key, draft_paragraphs, index):
        return _reject(
            PatchRejectionCode.FUSED_TITLE_REINSERT,
            "draft already fused a title at the gap",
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
    ignoring the spaces the paragraph split strips) decide instead.
    """
    for match in re.finditer(re.escape(key), draft):
        start, end = match.span()
        before = draft[:start]
        after = draft[end:]
        starts_block = not before or before.rstrip(" \t").endswith("\n\n")
        ends_block = not after or after.lstrip(" \t").startswith("\n\n")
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


# --- inline tags -----------------------------------------------------------

_TAG_RE = re.compile(r"<\s*(/?)\s*([A-Za-z][A-Za-z0-9]*)\b[^<>]*>")


def _tag_counts(text: str) -> Counter[str]:
    return Counter(match.group(2).casefold() for match in _TAG_RE.finditer(text))


def _tags_are_balanced(text: str) -> bool:
    stack: list[str] = []
    for match in _TAG_RE.finditer(text):
        name = match.group(2).casefold()
        if match.group(1):
            if not stack or stack[-1] != name:
                return False
            stack.pop()
        else:
            stack.append(name)
    return not stack


def paired_tag_defect(source: str, target: str) -> str | None:
    """Fixed-vocabulary tag defect between source and target, or ``None``.

    Counts are compared as a multiset, so a repeated tag cannot hide behind one
    restored pair, and the target must nest correctly. The detail string names
    the defect class only, never source text.
    """
    source_counts = _tag_counts(source)
    target_counts = _tag_counts(target)
    if not source_counts:
        return "unexpected_tag" if target_counts else None
    if target_counts != source_counts:
        return "tag_count_mismatch"
    if not _tags_are_balanced(target):
        return "tag_nesting"
    return None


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


def _digit_tokens(text: str) -> frozenset[str]:
    """ASCII digit groups only, placeholders masked.

    The entry check compares the source with the draft, and there a bare
    Chinese numeral character is usually a word (一个, 一天), not a number.
    The insert-value check below uses the wider :func:`_number_tokens` forms
    instead, because it compares one source paragraph with its translation.
    """
    return frozenset(
        match.group(0)
        for match in _NUMBER_RE.finditer(_PLACEHOLDER_RE.sub(" ", text))
    )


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


def _lost_source_tokens(
    source: str,
    target: str,
    extract: Callable[[str], frozenset[str]],
) -> str:
    """Detail for a token class the target dropped, or ``""``.

    ``extract`` is one of the two token readers above. Every spelling that the
    source carries must still appear somewhere in the target; the check is per
    token class so the caller can report the class it lost.
    """
    missing = extract(source) - extract(target)
    if not missing:
        return ""
    return f"missing {len(missing)} token(s)"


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
    draft_paragraphs: Sequence[str],
    index: int,
) -> bool:
    """Whether the draft already carries the heading this insert would add.

    The observed case: the draft fused ``Setting`` into ``世界观：城市陷落了。``
    and the patch re-inserts ``设定``. The inline title is a synonym, so the
    check cannot compare the heading itself; it checks the shape -- a short
    unpunctuated source paragraph plus a neighbouring draft paragraph that
    opens with ``title:`` or ``title --``. A false positive only costs an
    abstain, which leaves the draft alone.
    """
    if not _looks_like_heading(source_paragraph):
        return False
    neighbours = []
    if index > 0:
        neighbours.append(draft_paragraphs[index - 1])
    if index < len(draft_paragraphs):
        neighbours.append(draft_paragraphs[index])
    return any(_INLINE_TITLE_RE.match(paragraph) for paragraph in neighbours)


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
    r"(?i)(?<![A-Za-z])(?:not|no|never|none|nobody|nothing|nowhere|neither|nor|"
    r"without|forbid(?:den)?|prohibit(?:ed)?|den(?:y|ied)|cannot|can't|don't|"
    r"doesn't|didn't|mustn't|shouldn't|won't|refuse[sd]?)(?![A-Za-z])"
)
# Negation markers, used only to catch a flipped insert. The Chinese set
# leaves out characters that are far more often part of a positive word or a
# name (非 in 非常, 莫 in 莫宁, bare 别 in 特别, 未 in 未来): a false marker would
# reject a good patch, and a missed marker only costs an abstain.
_NEGATION_ZH_RE = re.compile(
    r"不(?!久|仅|但|过)|没(?:有|了)?|无法|无需|无效|无疑|"
    r"无(?![论数比辜敌])|未(?!来)|禁止|严禁|切勿|勿|"
    r"(?<!特)别(?![人的])|并非|绝不|从未|拒绝|不得|不能|不可"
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
