"""Protocol-neutral visible text interleaved with opaque source structure.

Adapters decide what is structural and provide its visible-context contribution.
Core never interprets the original structure or decodes it.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
import re
import secrets


# Every internal placeholder starts with this, for a term lock or a structure.
PLACEHOLDER_PREFIX = "__WUWA_"
_RESERVED_PLACEHOLDER = re.compile(r"__WUWA_HTML_[0-9a-f]{16}_[0-9]{4,}__")


def new_structure_placeholder_prefix(source: str) -> str:
    """Return a fresh structural placeholder prefix absent from ``source``."""
    while True:
        prefix = f"{PLACEHOLDER_PREFIX}HTML_{secrets.token_hex(8)}_"
        if prefix not in source:
            return prefix


def has_unexpected_structure_placeholder(
    source: str, target: str, *, prefix: str | None = None
) -> bool:
    """Whether ``target`` introduces HTML placeholders absent from ``source``."""
    if prefix and target.count(prefix) > source.count(prefix):
        return True
    tgt_counts = Counter(_RESERVED_PLACEHOLDER.findall(target))
    if not tgt_counts:
        return False
    src_counts = Counter(_RESERVED_PLACEHOLDER.findall(source))
    return any(n > src_counts.get(tok, 0) for tok, n in tgt_counts.items())
# English word separation across an opaque structure. The structure is never
# inspected: only an ASCII word character on the right, and on the left either
# one or an English closing bracket, can need a space. Sentence punctuation
# (``. , ; : ! ?``) is deliberately absent.
_ENGLISH_RIGHT_CLOSERS = frozenset(")]}»”")


class ProtectedTextIntegrityError(ValueError):
    """A model response lost, duplicated, reordered or invented structure."""


@dataclass(frozen=True)
class ProtectedStructure:
    """An opaque source string and its contribution to displayed context."""

    original: str
    visible_context: str = ""

    def __post_init__(self) -> None:
        if type(self.original) is not str or type(self.visible_context) is not str:
            raise TypeError("structure and visible context must be strings")


@dataclass(frozen=True)
class ProtectedText:
    """Alternating visible segments and opaque structures, beginning with text.

    A structure occurs between each pair of visible segments. Empty segments
    allow adjacent structures and structures at either end. The generated
    placeholders are private to this instance and never expose original bytes.
    """

    visible_segments: tuple[str, ...]
    structures: tuple[ProtectedStructure, ...] = ()
    placeholder_prefix: str | None = field(default=None, repr=False, compare=False)
    placeholder_offset: int = field(default=0, repr=False, compare=False)
    _prefix: str = field(init=False, repr=False, compare=False)
    _placeholders: tuple[str, ...] = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        if type(self.visible_segments) is not tuple or not all(
            type(segment) is str for segment in self.visible_segments
        ):
            raise TypeError("visible segments must be a tuple of strings")
        if type(self.structures) is not tuple or not all(
            type(structure) is ProtectedStructure for structure in self.structures
        ):
            raise TypeError("structures must be a tuple of ProtectedStructure")
        if len(self.visible_segments) != len(self.structures) + 1:
            raise ValueError("one more visible segment than structures is required")
        prefix = self.placeholder_prefix
        if prefix is None:
            source = "".join(self.visible_segments) + "".join(
                item.original + item.visible_context for item in self.structures
            )
            # Retain the existing token spelling during the Telegram compatibility
            # period; its contents and interpretation are protocol-neutral.
            prefix = new_structure_placeholder_prefix(source)
        object.__setattr__(self, "_prefix", prefix)
        object.__setattr__(self, "_placeholders", tuple(
            f"{prefix}{self.placeholder_offset + index:04d}__"
            for index in range(len(self.structures))
        ))

    @property
    def placeholder_lengths(self) -> tuple[int, ...]:
        """Widths of the structural placeholders in the model text."""
        return tuple(map(len, self._placeholders))

    def for_model(self, segments: tuple[str, ...] | None = None) -> str:
        """Interleave visible text with generated opaque placeholders."""
        parts = self.visible_segments if segments is None else segments
        if len(parts) != len(self.structures) + 1:
            raise ProtectedTextIntegrityError("visible segment count changed")
        output: list[str] = []
        for segment, placeholder in zip(parts, self._placeholders, strict=False):
            output.extend((segment, placeholder))
        output.append(parts[-1])
        return "".join(output)

    def restore(self, translated: str) -> ProtectedText:
        """Validate all placeholders and return translated visible segments."""
        cursor = 0
        segments: list[str] = []
        for placeholder in self._placeholders:
            if translated.count(placeholder) != 1:
                raise ProtectedTextIntegrityError("structural placeholder count changed")
            position = translated.find(placeholder, cursor)
            if position < 0:
                raise ProtectedTextIntegrityError("structural placeholder order changed")
            segments.append(translated[cursor:position])
            cursor = position + len(placeholder)
        segments.append(translated[cursor:])
        unprotected = "".join(segments)
        if self._prefix in unprotected or _RESERVED_PLACEHOLDER.search(unprotected):
            raise ProtectedTextIntegrityError("unknown structural placeholder")
        return ProtectedText(tuple(segments), self.structures)

    def with_english_word_spacing(self) -> ProtectedText:
        """Insert one space where English words meet across a structure.

        Chinese source text carries no spaces, so an English answer can run a
        word into the next one across a placeholder (``</b>The``). This is a
        protocol-neutral boundary rule, not markup parsing: a structure is
        opaque here, so only the visible characters on each side are read. A
        space is added only when the structure displays no visible context of
        its own (an entity does), both sides are non-empty without adjacent
        whitespace, the right side starts with an ASCII letter or digit, and
        the left side ends with an ASCII letter/digit or an English closing
        bracket (``)]}»”``). Sentence punctuation on the left (``. , ; : ! ?``)
        and anything else -- CJK neighbours, ``%``, ``-``, quotes -- leave the
        boundary untouched. The space goes to the left segment after a word
        character (the outside of an opening tag and the inside of a closing
        one render the same) and to the right segment after a closing bracket,
        so the common ``</b>Word`` shape becomes ``</b> Word``.
        """
        if not self.structures:
            return self
        segments = list(self.visible_segments)
        changed = False
        for index, structure in enumerate(self.structures):
            left, right = segments[index], segments[index + 1]
            if structure.visible_context or not left or not right:
                continue
            if left[-1].isspace() or right[0].isspace():
                continue
            if not (right[0].isascii() and right[0].isalnum()):
                continue
            left_is_word = left[-1].isascii() and left[-1].isalnum()
            if not left_is_word and left[-1] not in _ENGLISH_RIGHT_CLOSERS:
                continue
            if left_is_word:
                segments[index] = left + " "
            else:
                segments[index + 1] = " " + right
            changed = True
        if not changed:
            return self
        return ProtectedText(tuple(segments), self.structures)

    def render(self) -> str:
        """Restore the exact original structures into visible text."""
        output: list[str] = []
        for segment, structure in zip(
            self.visible_segments, self.structures, strict=False
        ):
            output.extend((segment, structure.original))
        output.append(self.visible_segments[-1])
        return "".join(output)
