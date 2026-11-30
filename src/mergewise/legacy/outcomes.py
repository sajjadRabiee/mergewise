"""Outcome of one posted comment, decided from the events the learn tick collected."""
import re

BOT_AUTHORS = {"secscan1"}
# GitLab renders the version as a link: "changed this line in [version 2 of the diff](/…/diffs?diff_id=…)"
# (checked on api!1456), so the bracket is optional.
SYSTEM_NOTE_RE = re.compile(r"changed this line in \[?version \d+ of the diff")
HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+\d+(?:,\d+)? @@")


def is_bot(username: str) -> bool:
    name = (username or "").lower()
    return name in BOT_AUTHORS or "bot" in name


def _changed_old_lines(diff_text: str):
    """Yield the old-side line numbers a unified diff removes or replaces (context lines are not changes)."""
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
        elif raw.startswith("+"):
            continue
        else:
            old += 1


def line_touched(compare_json: dict, file: str, line: int | None) -> bool:
    """True when the compare (posted head -> current head) removes or rewrites `line` of `file` (old side)."""
    if not file or not line:
        return False
    for d in (compare_json or {}).get("diffs") or []:
        if d.get("old_path") != file:
            continue
        if line in set(_changed_old_lines(d.get("diff") or "")):
            return True
    return False


def decide(comment: dict, events: list[dict]) -> tuple[str, str | None]:
    """First match wins: confirm, correct, answer on a question, line changed, MR closed, else open.

    Events are {"type", "payload"} dicts; bot replies were filtered out before they became events.
    """
    replies = [e["payload"] for e in events if e["type"] == "reply"]
    for r in replies:
        if r.get("label") == "confirm":
            return "accepted", f"reply {r.get('note_id')}: confirmed"
    for r in replies:
        if r.get("label") == "correct":
            return "rejected", f"reply {r.get('note_id')}: corrected"
    if comment.get("kind") == "question":
        for r in replies:
            if r.get("label") == "answer":
                return "answered", f"reply {r.get('note_id')}: answered"
    for e in events:
        if e["type"] == "system_note" and SYSTEM_NOTE_RE.search(e["payload"].get("body") or ""):
            return "accepted", f"system note {e['payload'].get('note_id')}: line changed"
        if e["type"] == "commit_touch":
            return "accepted", f"commit changed the line ({e['payload'].get('to')})"
    for e in events:
        if e["type"] == "mr_closed":
            return "ignored", f"MR {e['payload'].get('state')} with no reply and no change to the line"
    return "open", None
