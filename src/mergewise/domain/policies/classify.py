"""The outcome of one posted comment, decided from what happened after it was posted. A pure port of the legacy
outcomes module; host adapters turn host events (replies, system notes, pushes, closes) into Events."""
import re
from collections.abc import Iterable
from dataclasses import dataclass, field

from ..finding import Outcome

HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+\d+(?:,\d+)? @@")


@dataclass(frozen=True)
class Event:
    """`reply` (payload: label confirm|correct|answer, note_id), `line_changed` (the host says the line changed),
    `commit_touch` (a later commit rewrote the line; payload: to), `closed` (payload: state)."""

    type: str
    payload: dict = field(default_factory=dict)


@dataclass(frozen=True)
class FileDiff:
    old_path: str
    diff: str  # unified diff text of one file
    new_path: str | None = None  # None: same as old_path
    new_file: bool = False
    deleted_file: bool = False
    renamed_file: bool = False


def is_bot(username: str | None, extra: Iterable[str] = ()) -> bool:
    name = (username or "").lower()
    return bool(name) and (name in {e.lower() for e in extra} or "bot" in name)


def _changed_old_lines(diff_text: str):
    """The old-side line numbers a unified diff removes or replaces (context lines are not changes)."""
    old = None
    for raw in diff_text.split("\n"):
        m = HUNK_RE.match(raw)
        if m:
            old = int(m.group(1))
            continue
        if old is None or raw.startswith("\\"):
            continue
        if raw.startswith("-"):
            yield old
            old += 1
        elif not raw.startswith("+"):
            old += 1


def line_touched(diffs: Iterable[FileDiff], path: str | None, line: int | None) -> bool:
    """True when the diff (posted head -> current head) removes or rewrites `line` of `path` (old side)."""
    if not path or not line:
        return False
    return any(d.old_path == path and line in set(_changed_old_lines(d.diff)) for d in diffs)


def decide(kind: str, events: list[Event]) -> tuple[Outcome, str | None]:
    """First match wins: confirm, correct, answer (questions only), line changed, closed, else open.
    Bot replies are filtered out before they become events."""
    replies = [e.payload for e in events if e.type == "reply"]
    for r in replies:
        if r.get("label") == "confirm":
            return Outcome.ACCEPTED, f"reply {r.get('note_id')}: confirmed"
    for r in replies:
        if r.get("label") == "correct":
            return Outcome.REJECTED, f"reply {r.get('note_id')}: corrected"
    if kind == "question":
        for r in replies:
            if r.get("label") == "answer":
                return Outcome.ANSWERED, f"reply {r.get('note_id')}: answered"
    for e in events:
        if e.type == "line_changed":
            return Outcome.ACCEPTED, f"note {e.payload.get('note_id')}: line changed"
        if e.type == "commit_touch":
            return Outcome.ACCEPTED, f"commit changed the line ({e.payload.get('to')})"
    for e in events:
        if e.type == "closed":
            return Outcome.IGNORED, f"{e.payload.get('state')} with no reply and no change to the line"
    return Outcome.OPEN, None
