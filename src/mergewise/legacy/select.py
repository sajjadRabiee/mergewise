"""Selection: which cross-repo sets are due for an automatic review now."""
import json
import sqlite3
from datetime import datetime

from . import config, settings
from .db import get_state, set_state
from .sets import group, mr_ref, set_key

FORCE_PREFIX = "force:"


def split_ref(ref: str) -> tuple[str, int]:
    project, iid = ref.rsplit("!", 1)
    return project, int(iid)


def upsert_mrs(conn: sqlite3.Connection, mrs: list[dict], now: float, mine: bool, pushed_at=None) -> None:
    """Store the MRs. `head_seen_at` (where the settle window starts) is set only for a new row or a new head:
    `pushed_at(project, iid, head)` (a GitLab call, made with no write transaction open) gives when that head was
    pushed, else now. An unchanged head keeps its stored value and costs no call."""
    for mr in mrs:
        ref = mr_ref(mr)
        project, iid = split_ref(ref)
        head = mr.get("sha")
        row = conn.execute(
            "SELECT head_sha, is_mine_reviewer FROM mrs WHERE project = ? AND iid = ?",
            (project, iid),
        ).fetchone()
        mine_key = f"mine_at:{ref}"
        if mine:
            is_mine = 1
            set_state(conn, mine_key, repr(now))
        elif row and row["is_mine_reviewer"] and get_state(conn, mine_key) == repr(now):
            is_mine = 1  # already seen in my list during this tick
        else:
            is_mine = 0
        fields = (
            mr.get("title"),
            (mr.get("author") or {}).get("username"),
            mr.get("web_url"),
            mr.get("state"),
            mr.get("source_branch"),
            mr.get("description"),
        )
        new_head = row is None or row["head_sha"] != head
        seen_value = now
        if new_head and head and pushed_at is not None:
            conn.commit()  # no write transaction across the GitLab call
            pushed = pushed_at(project, iid, head)
            if pushed is not None:
                seen_value = min(pushed, now)  # never in the future (clock skew)
        if row is None:
            conn.execute(
                "INSERT INTO mrs(project, iid, title, author, web_url, state, source_branch, "
                "description, head_sha, head_seen_at, is_mine_reviewer) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (project, iid, *fields, head, seen_value, is_mine),
            )
        else:
            # a new head restarts the settle window; an unchanged head keeps it (a row written by the hand path
            # may have none yet)
            seen = "?" if new_head else "COALESCE(head_seen_at, ?)"
            conn.execute(
                "UPDATE mrs SET title=?, author=?, web_url=?, state=?, source_branch=?, "
                f"description=?, head_sha=?, is_mine_reviewer=?, head_seen_at={seen} WHERE project=? AND iid=?",
                (*fields, head, is_mine, seen_value, project, iid),
            )
    conn.commit()


def push_time(versions, head: str) -> float | None:
    """When `head` was pushed: the newest `created_at` among the MR diff versions whose `head_commit_sha` is `head`
    (a force-push back to an older head counts from its latest push). None when no version matches. Never commit
    dates: they are set by the author, and an old commit pushed now must still wait the settle window."""
    stamps = []
    for v in versions if isinstance(versions, list) else []:
        if not isinstance(v, dict) or v.get("head_commit_sha") != head or not isinstance(v.get("created_at"), str):
            continue
        try:
            stamps.append(_epoch(v["created_at"]))
        except ValueError:
            continue
    return max(stamps) if stamps else None


def seen_at(row, now: float) -> float:
    """When the row's head was first seen; a missing value counts as just now (not settled)."""
    v = row["head_seen_at"]
    return now if v is None else float(v)


def open_rows(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute("SELECT * FROM mrs WHERE state = 'opened'").fetchall()


def ref_of(row: sqlite3.Row) -> str:
    return f"{row['project']}!{row['iid']}"


def baseline(conn: sqlite3.Connection, now: float) -> int:
    if get_state(conn, "baseline_done"):
        return 0
    rows = open_rows(conn)
    by_ref = {ref_of(r): r for r in rows}
    dicts = [
        {
            "references": {"full": ref},
            "source_branch": r["source_branch"],
            "title": r["title"],
            "description": r["description"],
        }
        for ref, r in by_ref.items()
    ]
    stamp = datetime.fromtimestamp(now).isoformat()
    for refs in group(dicts):
        heads = {ref: by_ref[ref]["head_sha"] for ref in refs}
        key = set_key(refs)
        conn.execute(
            "INSERT INTO sets(key, members_json, last_reviewed_heads_json, created_at) "
            "VALUES (?,?,?,?) ON CONFLICT(key) DO UPDATE SET "
            "members_json = excluded.members_json, "
            "last_reviewed_heads_json = excluded.last_reviewed_heads_json",
            (key, json.dumps(refs), json.dumps(heads), stamp),
        )
        set_id = conn.execute("SELECT id FROM sets WHERE key = ?", (key,)).fetchone()["id"]
        conn.execute(
            "INSERT INTO reviews(set_id, kind, status, heads_json, started_at, finished_at) "
            "VALUES (?, 'auto', 'baseline', ?, ?, ?)",
            (set_id, json.dumps(heads), stamp, stamp),
        )
    conn.execute("UPDATE mrs SET baseline = 1, last_reviewed_head = head_sha WHERE state = 'opened'")
    conn.commit()
    set_state(conn, "baseline_done", "1")
    return len(rows)


def _epoch(created_at: str) -> float:
    return datetime.fromisoformat(created_at.replace("Z", "+00:00")).timestamp()


def hand_reviewed_at_head(
    discussions: list[dict], head_seen_at: float, known_note_ids: set[int]
) -> bool:
    """the user started a thread after `head_seen_at` that the job did not post. GitLab system notes ("approved this
    merge request", "requested changes", ...) are authored by him too but are not a review."""
    for d in discussions:
        notes = d.get("notes") or []
        if not notes:
            continue
        first = notes[0]
        if first.get("system"):
            continue
        if (
            (first.get("author") or {}).get("id") == config.USER_ID
            and _epoch(first["created_at"]) >= head_seen_at
            and first["id"] not in known_note_ids
        ):
            return True
    return False


def _heads(raw) -> dict:
    try:
        heads = json.loads(raw or "{}")
    except ValueError:
        return {}
    return heads if isinstance(heads, dict) else {}


def failed_review_at_heads(conn: sqlite3.Connection, set_id: int, heads: dict):
    """The latest auto review of this set at exactly these heads, when it failed or stalled and Retry was not
    pressed; else None. Such a set waits for a new push (other heads), the dashboard Retry, or Review now."""
    for r in conn.execute("SELECT * FROM reviews WHERE set_id = ? AND kind = 'auto' ORDER BY id DESC", (set_id,)):
        if _heads(r["heads_json"]) == heads:
            return r if r["status"] in ("failed", "stalled") and r["retry_requested_at"] is None else None
    return None


def failed_at_heads(conn: sqlite3.Connection, set_id: int, heads: dict) -> bool:
    """The latest auto review of this set at exactly these heads failed or stalled, and Retry was not pressed.

    Such a set waits for a new push (other heads) or the dashboard Retry; it is not retried every tick.
    """
    return failed_review_at_heads(conn, set_id, heads) is not None


def current_heads(conn: sqlite3.Connection, set_id: int) -> dict | None:
    """{ref: mrs.head_sha} of the set's members now; None when the set row or a member row is missing."""
    s = conn.execute("SELECT members_json FROM sets WHERE id=?", (set_id,)).fetchone()
    try:
        members = json.loads(s["members_json"]) if s else None
    except ValueError:
        members = None
    if not isinstance(members, list):
        return None
    heads = {}
    for ref in members:
        project, _, iid = str(ref).rpartition("!")
        m = conn.execute("SELECT head_sha FROM mrs WHERE project=? AND iid=?",
                         (project, int(iid) if iid.isdigit() else -1)).fetchone()
        if m is None:
            return None
        heads[ref] = m["head_sha"]
    return heads


def retry_refusal(conn: sqlite3.Connection, r) -> str | None:
    """Why a failed or stalled review may not be retried (the dashboard Retry, or Review now acting as one); None
    when it may. Only the latest auto review of its set, only at the heads the set has now, never one record
    refused on purpose (it counted the heads as reviewed), and never one whose posting started unless record
    marked that nothing landed: a retry must not review anything twice."""
    from .record import ADVANCE_REFUSALS

    if r["status"] not in ("stalled", "failed"):
        return f"review is {r['status']}, not stalled or failed"
    if r["set_id"] is None:
        return "review has no set"
    latest = conn.execute("SELECT MAX(id) FROM reviews WHERE set_id=? AND kind='auto'", (r["set_id"],)).fetchone()[0]
    if r["kind"] != "auto" or r["id"] != latest:
        return "not the latest auto review of its set"
    try:
        heads = json.loads(r["heads_json"] or "{}")
    except ValueError:
        heads = None
    if not isinstance(heads, dict) or heads != current_heads(conn, r["set_id"]):
        return "the set's heads moved on since this review"
    refusal = (r["error"] or "").split(":", 1)[0]
    if refusal in ADVANCE_REFUSALS:
        return f"{refusal}: record counted these heads as reviewed"
    if r["posted_at"] is not None and not r["nothing_landed"]:
        return "posting-started"
    return None


def known_note_ids(conn: sqlite3.Connection, auto_only: bool = False) -> set[int]:
    """Note ids the job knows: posted comments and summary/fallback notes (only those of auto reviews if asked)."""
    if auto_only:
        rows = conn.execute("SELECT c.note_id FROM comments c JOIN reviews r ON r.id = c.review_id "
                            "WHERE c.note_id IS NOT NULL AND r.kind = 'auto'")
    else:
        rows = conn.execute("SELECT note_id FROM comments WHERE note_id IS NOT NULL")
    ids = {r["note_id"] for r in rows}
    kind = " AND kind = 'auto'" if auto_only else ""
    for r in conn.execute(f"SELECT summary_note_ids_json FROM reviews WHERE summary_note_ids_json IS NOT NULL{kind}"):
        ids.update(int(i) for i in json.loads(r["summary_note_ids_json"]) or [])
    return ids


def groups(rows) -> list[list[str]]:
    """The cross-repo sets of these mrs rows."""
    return group([{"references": {"full": ref_of(r)}, "source_branch": r["source_branch"], "title": r["title"],
                   "description": r["description"]} for r in rows])


def forced_refs(conn: sqlite3.Connection) -> set[str]:
    """MRs the user asked to review now from the dashboard (state key `force:<ref>`)."""
    return {r["key"].removeprefix(FORCE_PREFIX)
            for r in conn.execute("SELECT key FROM state WHERE key LIKE 'force:%'").fetchall()}


def request_force(conn: sqlite3.Connection, ref: str, head: str | None, now: float) -> None:
    """Record a Review now request for `ref` at the head it was made at."""
    set_state(conn, FORCE_PREFIX + ref, json.dumps({"at": now, "head": head}))


def force_request(conn: sqlite3.Connection, ref: str) -> dict | None:
    """The stored request {at (epoch), head}; None when missing or unreadable."""
    try:
        req = json.loads(get_state(conn, FORCE_PREFIX + ref) or "")
    except ValueError:
        return None
    at = req.get("at") if isinstance(req, dict) else None
    if not isinstance(at, (int, float)) or isinstance(at, bool):
        return None
    return req


def _local_epoch(stamp) -> float | None:
    try:
        return datetime.fromisoformat(stamp).timestamp() if stamp else None
    except (TypeError, ValueError):
        return None


def _reviews_of(conn: sqlite3.Connection, ref: str, cols: str):
    """Reviews whose heads include `ref` (instr narrows, the JSON decides), with their heads."""
    for r in conn.execute(f"SELECT {cols}, heads_json FROM reviews WHERE instr(heads_json, ?) > 0",
                          (json.dumps(ref),)):
        heads = _heads(r["heads_json"])
        if ref in heads:
            yield r, heads


def force_expired(conn: sqlite3.Connection, ref: str, req: dict | None, now: float) -> bool:
    """The request is used up or too old: unreadable, older than FORCE_TTL_S, or an auto review of this MR started
    after it was made (that review answered it; a request left behind would retry it at once if it failed)."""
    if req is None or now - req["at"] > config.FORCE_TTL_S:
        return True
    for r, _ in _reviews_of(conn, ref, "kind, status, started_at"):
        started = _local_epoch(r["started_at"])
        if r["kind"] == "auto" and r["status"] != "baseline" and started is not None and started > req["at"]:
            return True
    return False


def baseline_only(conn: sqlite3.Connection, ref: str, head: str | None) -> bool:
    """`head` counts as reviewed for `ref` only because go-live baselined it: a `baseline` review row has `ref` at
    `head`, and no done review (auto, or a hand-path manual one) and no auto review whose posting started has `ref`
    at `head`. Matched per ref across all review rows: the sets grouped at go-live need not be today's sets."""
    if not head:
        return False
    base = False
    for r, heads in _reviews_of(conn, ref, "kind, status, set_id, posted_at"):
        if heads[ref] != head:
            continue
        if r["status"] == "baseline":
            base = True
        elif r["status"] == "done" and (r["kind"] == "auto" or (r["kind"] == "manual" and r["set_id"] is None)):
            return False
        elif r["kind"] == "auto" and r["posted_at"] is not None:
            return False
    return base


def clear_force(conn: sqlite3.Connection, refs) -> None:
    for ref in refs:
        conn.execute("DELETE FROM state WHERE key = ?", (FORCE_PREFIX + ref,))
    conn.commit()


def set_status(conn: sqlite3.Connection, refs: list[str], now: float, forced: bool = False):
    """(status, detail) of a set now, or None when a member is not open or none is mine. Status is one of
    running (a review of it is queued or running), reviewed (at the heads it has now), failed (the latest review
    at these heads failed or stalled), settle (a head is younger than the settle window), due.

    `forced` (Review now): the settle window does not apply, a member reviewed only by the go-live baseline
    (baseline_only) does not count as reviewed, and a failed review counts as retried unless the Retry rules refuse
    it (detail: why). It never makes a set really reviewed at its heads, or a running one, due. Not forced, a set
    that counts as reviewed only through baseline members has detail "baseline".
    """
    members = []
    for ref in refs:
        project, iid = split_ref(ref)
        row = conn.execute("SELECT * FROM mrs WHERE project = ? AND iid = ?", (project, iid)).fetchone()
        if row is None or row["state"] != "opened":
            return None
        members.append(row)
    if not any(m["is_mine_reviewer"] for m in members):
        return None
    srow = conn.execute("SELECT id, last_reviewed_heads_json FROM sets WHERE key = ?", (set_key(refs),)).fetchone()
    if srow is not None and conn.execute("SELECT 1 FROM reviews WHERE set_id = ? AND status IN ('queued','running')",
                                         (srow["id"],)).fetchone():
        return "running", None
    base_cache = []

    def any_baseline() -> bool:
        if not base_cache:
            base_cache.append(any(baseline_only(conn, ref, m["head_sha"]) for ref, m in zip(refs, members)))
        return base_cache[0]

    def reviewed():
        return "reviewed", "baseline" if any_baseline() else None

    # every member reviewed at its head (baseline, record, a hand review, or `record --manual`, which writes no set
    # row): the tick skips such a set anyway (review._tick skip_all)
    if all(m["head_sha"] == m["last_reviewed_head"] for m in members) and not (forced and any_baseline()):
        return reviewed()
    if srow is not None:
        last = _heads(srow["last_reviewed_heads_json"])
        changed = any(ref not in last or last[ref] != m["head_sha"] for ref, m in zip(refs, members))
        if not changed and not (forced and any_baseline()):
            return reviewed()
        failed = failed_review_at_heads(conn, srow["id"], {ref: m["head_sha"] for ref, m in zip(refs, members)})
        if failed is not None:
            why = retry_refusal(conn, failed) if forced else "failed at head"
            if why is not None:
                return "failed", why
    if not forced and any(now - seen_at(m, now) < settings.settle_s(conn) for m in members):
        return "settle", None
    return "due", None


def due_sets(conn: sqlite3.Connection, groups: list[list[str]], now: float, forced: set[str] = frozenset()) -> list[str]:
    """Keys of the sets to review now: sets with a forced (Review now) member first, then the one whose newest
    head settled longest ago first."""
    due = []
    for refs in groups:
        is_forced = any(ref in forced for ref in refs)
        st = set_status(conn, refs, now, forced=is_forced)
        if st is None or st[0] != "due":
            continue
        newest = max(seen_at(conn.execute("SELECT head_seen_at FROM mrs WHERE project = ? AND iid = ?",
                                          split_ref(ref)).fetchone(), now) for ref in refs)
        due.append((not is_forced, newest, set_key(refs)))
    return [key for _, _, key in sorted(due)]


def mark_closed(conn: sqlite3.Connection, open_refs: set[str]) -> None:
    for row in conn.execute("SELECT project, iid FROM mrs WHERE state != 'closed'").fetchall():
        ref = f"{row['project']}!{row['iid']}"
        if ref in open_refs:
            continue
        conn.execute("UPDATE mrs SET state = 'closed' WHERE project = ? AND iid = ?", (row["project"], row["iid"]))
        conn.execute("DELETE FROM state WHERE key = ?", (f"mine_at:{ref}",))
        for s in conn.execute("SELECT id, members_json FROM sets").fetchall():
            if ref in json.loads(s["members_json"]):
                conn.execute(
                    "UPDATE reviews SET status = 'skipped-closed' WHERE set_id = ? AND status = 'queued'",
                    (s["id"],),
                )
    conn.commit()
