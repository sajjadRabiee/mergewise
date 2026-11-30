"""Store ports: the repositories use cases persist through. The SQLite adapter implements them."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal, Protocol, runtime_checkable

from mergewise.domain.change_request import ChangeRef, ChangeRequest
from mergewise.domain.connection import Connection, HostKind
from mergewise.domain.finding import Outcome
from mergewise.domain.review import Review

Job = Literal["review", "learn"]


@dataclass(frozen=True)
class TrackedChangeRequest:
    """A change request as the service tracks it: when its head was first seen, and the last head reviewed."""

    cr: ChangeRequest
    head_seen_at: datetime | None
    last_reviewed_head: str | None
    baseline: bool = False  # counted as reviewed at go-live (the connection's first poll), never really reviewed
    ever_requested: bool = False  # I was a requested reviewer at some point (kept after the host drops me)


@dataclass(frozen=True)
class StoredComment:
    id: int | None
    review_id: int
    ref: ChangeRef
    thread_id: str | None
    note_id: str | None
    path: str | None
    line: int | None
    rule: str | None
    pass_: str | None
    severity: str
    confidence: str
    kind: str
    body: str
    other_ref: str | None
    posted_at: datetime | None
    posted_head: str | None
    web_url: str | None = None
    outcome: Outcome = Outcome.OPEN
    outcome_at: datetime | None = None
    outcome_evidence: str | None = None


@dataclass(frozen=True)
class RunRecord:
    id: int | None
    job: Job
    started_at: datetime
    finished_at: datetime | None = None
    result: str | None = None
    error: str | None = None


@dataclass(frozen=True)
class LessonRecord:
    id: int | None
    connection_id: str
    repo: str | None
    file: str
    heading: str
    text: str
    source_comment_ids: tuple[int, ...] = field(default=())
    written_at: datetime | None = None
    undone_at: datetime | None = None


@dataclass(frozen=True)
class EventRecord:
    id: int
    comment_id: int | None
    type: str
    at: datetime
    payload: dict


@runtime_checkable
class EventRepo(Protocol):
    """What happened to posted comments (replies, line changes, closes), and the model's refuted/fact notes."""

    def add(self, comment_id: int | None, type: str, at: datetime, payload: dict) -> int: ...

    def for_comment(self, comment_id: int) -> list[EventRecord]: ...

    def unattached(self, types: tuple[str, ...]) -> list[EventRecord]: ...


@runtime_checkable
class ConnectionRepo(Protocol):
    def next_id(self, host_kind: HostKind) -> str:
        """The id the next added connection gets. Only add() reserves it: a failed add never uses one up."""
        ...

    def add(self, connection: Connection) -> None: ...

    def save(self, connection: Connection) -> None: ...

    def get(self, connection_id: str) -> Connection | None: ...

    def list(self) -> list[Connection]: ...

    def remove(self, connection_id: str) -> None: ...


@runtime_checkable
class ChangeRequestRepo(Protocol):
    def upsert(self, cr: ChangeRequest, seen_at: datetime) -> TrackedChangeRequest:
        """Store the change request; a new head (or a new row) gets head_seen_at=seen_at, an unchanged head keeps
        its time. last_reviewed_head and baseline are kept; ever_requested becomes true once i_am_reviewer is."""
        ...

    def get(self, ref: ChangeRef) -> TrackedChangeRequest | None: ...

    def list_open(self, connection_id: str | None = None) -> list[TrackedChangeRequest]: ...

    def mark_closed(self, connection_id: str, open_refs: set[ChangeRef]) -> list[ChangeRef]:
        """Every open row of the connection not in open_refs becomes closed; returns those refs."""
        ...

    def set_last_reviewed_head(self, ref: ChangeRef, head: str | None, baseline: bool = False) -> None: ...

    def set_head_seen_at(self, ref: ChangeRef, at: datetime) -> None: ...

    def recent_repos(self, connection_id: str, since: datetime) -> set[str]:
        """Repos of the connection with an open change request or a head first seen at or after `since`."""
        ...


@runtime_checkable
class ReviewRepo(Protocol):
    def add(self, review: Review) -> int: ...

    def get(self, review_id: int) -> Review | None: ...

    def update(self, review: Review) -> None: ...

    def active(self) -> Review | None:
        """The queued or running review, if any (one at a time)."""
        ...

    def list(self, limit: int = 50, before: int | None = None) -> list[Review]: ...

    def for_set(self, set_key: str) -> list[Review]:
        """Reviews of this set, newest first."""
        ...

    def set_heads(self, set_key: str) -> dict[ChangeRef, str] | None:
        """The heads the set was last reviewed at, or None when it never was."""
        ...

    def save_set_heads(self, set_key: str, heads: dict[ChangeRef, str]) -> None: ...

    def with_ref(self, ref: ChangeRef) -> list[Review]:
        """Reviews whose heads include `ref`, newest first."""
        ...

    def summary_note_ids(self) -> set[str]: ...


@runtime_checkable
class CommentRepo(Protocol):
    def add(self, comment: StoredComment) -> int: ...

    def get(self, comment_id: int) -> StoredComment | None: ...

    def for_review(self, review_id: int) -> list[StoredComment]: ...

    def open(self) -> list[StoredComment]: ...

    def note_ids(self) -> set[str]:
        """Ids of every note the tool posted (so its own notes never count as a hand review)."""
        ...

    def with_outcomes(self, outcomes: tuple[Outcome, ...]) -> list[StoredComment]: ...

    def delete_for_review(self, review_id: int, keep_note_ids: set[str]) -> None:
        """Drop a review's comment rows, except those whose note is in keep_note_ids (undo)."""
        ...

    def set_outcome(self, comment_id: int, outcome: Outcome, at: datetime, evidence: str | None) -> None: ...


@runtime_checkable
class RunRepo(Protocol):
    def start(self, job: Job, at: datetime) -> int: ...

    def finish(self, run_id: int, at: datetime, result: str | None, error: str | None) -> None: ...

    def recent(self, limit: int = 20) -> list[RunRecord]: ...


@runtime_checkable
class SettingsRepo(Protocol):
    """Small key/value state: settings, pause reason, Review now requests, cursors."""

    def get(self, key: str) -> str | None: ...

    def set(self, key: str, value: str) -> None: ...

    def delete(self, key: str) -> None: ...

    def keys(self, prefix: str = "") -> list[str]: ...


@runtime_checkable
class LessonRepo(Protocol):
    def add(self, lesson: LessonRecord) -> int: ...

    def get(self, lesson_id: int) -> LessonRecord | None: ...

    def list(self, limit: int = 200) -> list[LessonRecord]: ...

    def mark_undone(self, lesson_id: int, at: datetime) -> None: ...
