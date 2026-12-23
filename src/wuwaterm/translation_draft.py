"""What a reader may see of a segment while the model is still writing it.

A draft is unchecked model output. It never enters a manuscript, a cache or a
translation memory: the validated segment replaces it.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable

DRAFT_INTERVAL_SECONDS = 0.5

# A Latin stop ends a sentence only once whitespace follows it, so ``3.8`` and
# an answer that has just written ``3.`` do not count.
_SENTENCE_END_RE = re.compile(
    r"""\n|[。！？…][”’」』）】]*|[.!?]["'”’)\]]*(?=\s)"""
)
_UNFINISHED_TAG_RE = re.compile(r"<[A-Za-z/][^<>]*\Z")


def finished_sentences(answer: str) -> str:
    """The prefix of a growing answer that ends with a whole sentence or line."""
    end = 0
    for match in _SENTENCE_END_RE.finditer(answer):
        end = match.end()
    return _UNFINISHED_TAG_RE.sub("", answer[:end]).strip()


class DraftFeed:
    """Publish the finished sentences of one segment's answer as it grows.

    The first sentence goes out at once, later ones at most every
    ``DRAFT_INTERVAL_SECONDS``. A draft is always longer than the one before
    it, also when a retry starts the answer over.
    """

    def __init__(self, publish: Callable[[str], None]) -> None:
        self._publish = publish
        self._published_length = 0
        self._next_at = float("-inf")

    def __call__(self, answer: str) -> None:
        now = time.monotonic()
        if now < self._next_at:
            return
        draft = finished_sentences(answer)
        if len(draft) <= self._published_length:
            return
        self._published_length = len(draft)
        self._next_at = now + DRAFT_INTERVAL_SECONDS
        self._publish(draft)
