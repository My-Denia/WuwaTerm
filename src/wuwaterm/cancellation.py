"""Cooperative cancellation checkpoints shared by the long-running builds."""

from __future__ import annotations

from collections.abc import Callable

# How many items one checkpoint covers. The checker runs between items, never
# inside the work one item does, so a stop request is observed without
# changing what an item computes.
CANCEL_CHECK_BATCH = 128


def observe_cancellation(check_cancelled: Callable[[], None] | None) -> None:
    """Run the caller's cancellation checker when one was supplied."""
    if check_cancelled is not None:
        check_cancelled()
