"""A review of one set of change requests at given heads."""
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Literal

from .change_request import ChangeRef
from .finding import Severity


class ReviewStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    DONE = "done"
    STALLED = "stalled"
    FAILED = "failed"
    SKIPPED_CLOSED = "skipped-closed"
    SKIPPED_HEAD_MOVED = "skipped-head-moved"
    BASELINE = "baseline"
    UNDONE = "undone"  # done, then undone: unreplied notes deleted, heads still count as reviewed


class Verdict(StrEnum):
    NONE = "none"
    NEEDS_CHANGES = "needs_changes"
    CRITICAL = "critical"

    @classmethod
    def for_severities(cls, severities: Iterable[Severity]) -> "Verdict":
        """A blocker is critical; any other comment needs changes; no comment is none."""
        sev = set(severities)
        if Severity.BLOCKER in sev:
            return cls.CRITICAL
        return cls.NEEDS_CHANGES if sev else cls.NONE

    @classmethod
    def worst(cls, verdicts: Iterable["Verdict"]) -> "Verdict":
        order = [cls.NONE, cls.NEEDS_CHANGES, cls.CRITICAL]
        return max(verdicts, key=order.index, default=cls.NONE)


ReviewKind = Literal["auto", "manual"]


@dataclass(frozen=True)
class Review:
    id: int | None
    kind: ReviewKind
    status: ReviewStatus
    heads: dict[ChangeRef, str]
    started_at: datetime | None
    finished_at: datetime | None = None
    verdict: Verdict | None = None
    error: str | None = None
    mine_refs: tuple[ChangeRef, ...] = ()
    posted_at: datetime | None = None
    retry_requested_at: datetime | None = None
    nothing_landed: bool = False
    terminal: str | None = None
    pid: int | None = None
    summary_note_ids: tuple[str, ...] = field(default=())
