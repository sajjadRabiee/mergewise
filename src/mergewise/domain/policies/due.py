"""Is a set due for a review now? A pure port of the legacy select.set_status / due_sets.

The caller gathers the facts from the store (MemberState per member, SetHistory for the set) and this decides.
"""
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from ..change_request import ChangeRef
from .settle import is_settled

SetStatus = Literal["running", "reviewed", "failed", "settle", "due"]


@dataclass(frozen=True)
class MemberState:
    ref: ChangeRef
    open: bool
    mine: bool  # I am a requested reviewer of this member
    head_sha: str | None
    last_reviewed_head: str | None
    head_seen_at: datetime | None


@dataclass(frozen=True)
class SetHistory:
    running: bool  # a review of this set is queued or running
    last_reviewed_heads: dict[ChangeRef, str] | None  # None: the set has never been reviewed as a set
    failed_at_heads: bool  # the latest review at the current heads failed or stalled
    retry_refusal: str | None  # why that failed review may not be retried (Review now), or None
    baseline_only: bool  # some member counts as reviewed only through the go-live baseline
    redo_allowed: bool = False  # the review at these heads was undone: Review now may review them again


def set_status(members: list[MemberState], history: SetHistory, now: datetime, settle_s: int,
               forced: bool = False) -> tuple[SetStatus, str | None] | None:
    """(status, detail), or None when a member is not open or none is mine.

    `forced` (Review now): the settle window does not apply, a baseline-only member does not count as reviewed,
    and a failed review counts as retried unless the retry rules refuse it (detail: why). Not forced, a set that
    counts as reviewed only through baseline members has detail "baseline".
    """
    if any(not m.open for m in members) or not any(m.mine for m in members):
        return None
    if history.running:
        return "running", None

    def reviewed() -> tuple[SetStatus, str | None]:
        return "reviewed", "baseline" if history.baseline_only else None

    baseline_blocks = forced and (history.baseline_only or history.redo_allowed)
    if all(m.head_sha == m.last_reviewed_head for m in members) and not baseline_blocks:
        return reviewed()
    if history.last_reviewed_heads is not None:
        last = history.last_reviewed_heads
        changed = any(m.ref not in last or last[m.ref] != m.head_sha for m in members)
        if not changed and not baseline_blocks:
            return reviewed()
        if history.failed_at_heads:
            why = history.retry_refusal if forced else "failed at head"
            if why is not None:
                return "failed", why
    if not forced and not all(is_settled(m.head_seen_at, now, settle_s) for m in members):
        return "settle", None
    return "due", None


def order_due(sets: Iterable[tuple[list[ChangeRef], datetime | None, bool]]) -> list[list[ChangeRef]]:
    """Due sets (refs, newest head seen, forced) in start order: forced first, then the longest settled."""
    def key(s):
        refs, newest, forced = s
        return (not forced, newest.timestamp() if newest else float("inf"), "+".join(sorted(r.key for r in refs)))
    return [refs for refs, _, _ in sorted(sets, key=key)]
