"""What a reader may see of a segment while the model is still writing it.

A draft is unchecked model output. It never enters a manuscript, a cache or a
translation memory: the validated segment replaces it.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable

from .protected_text import PLACEHOLDER_PREFIX

DRAFT_INTERVAL_SECONDS = 0.5

# A Latin stop ends a sentence only once whitespace follows it, so ``3.8`` and
# an answer that has just written ``3.`` do not count.
_SENTENCE_END_RE = re.compile(
    r"""\n|[。！？…][”’」』）】]*|[.!?]["'”’)\]]*(?=\s)"""
)
_MARKUP_RE = re.compile(rf"<[A-Za-z/!|]|{PLACEHOLDER_PREFIX}")


def finished_sentences(answer: str) -> str:
    """The whole sentences or lines of a growing answer, up to any markup.

    Only the checked segment can tell a tag of the text from the model's own
    ``<think>``, and it alone has every internal placeholder restored.
    """
    shown = _MARKUP_RE.split(answer, maxsplit=1)[0]
    end = 0
    for match in _SENTENCE_END_RE.finditer(shown):
        end = match.end()
    return shown[:end].strip()


class DraftFeed:
    """Publish the finished sentences of one segment's answer as it grows.

    The first sentence goes out at once, later ones at most every
    ``DRAFT_INTERVAL_SECONDS``. When a retry starts the answer over, its first
    sentence replaces the draft of the failed attempt.
    """

    def __init__(self, publish: Callable[[str], None]) -> None:
        self._publish = publish
        self._chunks: list[str] = []
        self._published = ""
        self.reset()

    def reset(self) -> None:
        """Start a fresh attempt without republishing an identical draft."""
        self._chunks.clear()
        self._next_at = float("-inf")
        self._pending = False

    def __call__(self, piece: str) -> None:
        if not piece:
            return
        # A Latin stop can be confirmed by whitespace in the next delta.
        # Closing quotes can also extend a previously finished sentence.
        if not self._pending:
            # Include a possible stop before split closing quotes and spaces.
            probe = piece
            if self._chunks and self._chunks[-1][-1] in """.!?"'”’)]""":
                probe = "." + piece
            self._pending = piece[0] in "”’」』）】" or _SENTENCE_END_RE.search(probe) is not None
        self._chunks.append(piece)
        if not self._pending:
            return
        now = time.monotonic()
        if now < self._next_at:
            return
        self._pending = False
        draft = finished_sentences("".join(self._chunks))
        if draft and draft != self._published:
            self._published = draft
            self._next_at = now + DRAFT_INTERVAL_SECONDS
            self._publish(draft)
