"""The learn tick: follow every open posted comment to a final outcome, log it once, turn outcomes into lessons.

Read-only towards GitLab (the client is the read-only one). It writes SQLite, decisions.jsonl (append only),
state.json (last_learn) and lesson files (append under a heading, with a lock).
"""
import json
import os
import subprocess
import sys
import time
from datetime import datetime

from . import classify as classify_mod
from . import config, gitlab, lessons, outcomes
from .db import get_state, set_state

BODY_MAX = 2000
REPLIES_TIMEOUT_S = 600
# replies.py prints the oldest rows first and cuts at --limit: a full page means more rows are waiting
REPLIES_LIMIT = 2000
# state key: where the next replies.py scan starts (its --since). Kept apart from state.json last_learn, which only
# moves for projects present in the output: a quiet project must not hold the scan window open forever.
CURSOR_KEY = "replies_since"


class _Budget:
    """Time left in this tick; past it the tick stops classifying and the rest waits for the next tick."""

    def __init__(self, seconds, clock):
        self.clock = clock
        self.deadline = None if seconds is None else clock() + seconds
        self.stopped = False

    def out(self) -> bool:
        if self.deadline is not None and not self.stopped and self.clock() >= self.deadline:
            self.stopped = True
        return self.stopped


def _iso(now: float) -> str:
    return datetime.fromtimestamp(now).isoformat()


def _event(conn, comment_id, type_, now, payload) -> None:
    conn.execute("INSERT INTO events(comment_id, type, at, payload_json) VALUES (?,?,?,?)",
                 (comment_id, type_, _iso(now), json.dumps(payload, ensure_ascii=False, sort_keys=True)))


def _events(conn, comment_id) -> list[dict]:
    return [{"type": r["type"], "payload": json.loads(r["payload_json"] or "{}")}
            for r in conn.execute("SELECT type, payload_json FROM events WHERE comment_id=? ORDER BY id", (comment_id,))]


# ---- decisions.jsonl ------------------------------------------------------------------------------------------

FATES = ("auto-posted", "posted-outcome")


def _logged(path, comment_id) -> bool:
    """One line per track line: keyed on the comment row (fallback comments share one note id)."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return False
    for l in lines:
        try:
            d = json.loads(l)
        except ValueError:
            continue
        if isinstance(d, dict) and d.get("fate") in FATES and d.get("comment_id") == comment_id:
            return True
    return False


def _fate(conn, c) -> str:
    """`auto-posted` for comments the service posted; `posted-outcome` for hand-path ones (`record --manual`): their
    pick was already logged as `posted` by the hand path, so this line only carries the outcome."""
    row = conn.execute("SELECT kind FROM reviews WHERE id=?", (c["review_id"],)).fetchone()
    return "posted-outcome" if row and row["kind"] == "manual" else "auto-posted"


def _append_decision(conn, c, outcome: str, wrong: bool, now: float) -> None:
    path = config.MEMORY_DIR / "decisions.jsonl"
    if _logged(path, c["id"]):  # a crash after the append, before the DB update
        return
    reason = ("wrong" if wrong else "not-worth-it") if outcome == "rejected" else None
    line = {"ts": datetime.fromtimestamp(now).astimezone().isoformat(timespec="seconds"), "project": c["project"],
            "iid": c["iid"], "pass": c["pass"], "rule": c["rule"], "severity": c["severity"],
            "confidence": c["confidence"], "file": c["file"], "line": c["line"], "note_id": c["note_id"],
            "comment_id": c["id"], "fate": _fate(conn, c), "outcome": outcome, "reason": reason, "edit": None}
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(line, ensure_ascii=False) + "\n")


# ---- step 1: follow each open comment ------------------------------------------------------------------------

class _Mrs:
    """One discussions + mr fetch per MR per tick."""

    def __init__(self, client):
        self.client, self.disc, self.mr = client, {}, {}

    def discussions(self, project, iid):
        if (project, iid) not in self.disc:
            self.disc[(project, iid)] = self.client.discussions(project, iid)
        return self.disc[(project, iid)]

    def get(self, project, iid):
        if (project, iid) not in self.mr:
            self.mr[(project, iid)] = self.client.mr(project, iid)
        return self.mr[(project, iid)]


def _follow(conn, mrs: _Mrs, client, c, now, classify) -> bool:
    """Collect new events for one open comment and finalise it when `decide` says so. True when finalised."""
    events = _events(conn, c["id"])
    seen_notes = {e["payload"].get("note_id") for e in events if e["type"] in ("reply", "system_note")}
    discussion = next((d for d in mrs.discussions(c["project"], c["iid"]) if d.get("id") == c["discussion_id"]), None)
    notes = (discussion or {}).get("notes") or []

    for n in notes:
        if n["id"] == c["note_id"] or n["id"] in seen_notes:
            continue
        if n.get("system"):
            _event(conn, c["id"], "system_note", now, {"note_id": n["id"], "body": (n.get("body") or "")[:500]})
            continue
        author = n.get("author") or {}
        if outcomes.is_bot(author.get("username")) or author.get("id") == config.USER_ID:
            continue
        body = n.get("body") or ""
        conn.commit()  # never hold a write transaction while claude classifies (other threads/processes write)
        label = classify(body, c["body"] or "")
        payload = {"note_id": n["id"], "author": author.get("username"), "created_at": n.get("created_at"),
                   "body": body[:BODY_MAX], "label": label["label"], "rule_text": label.get("rule_text")}
        if label.get("wrong"):
            payload["wrong"] = True
        _event(conn, c["id"], "reply", now, payload)

    if any(n.get("resolved") for n in notes) and not any(e["type"] == "resolved" for e in events):
        _event(conn, c["id"], "resolved", now, {})

    # never hold a write transaction across a GitLab call (mr, compare): each event above is written once
    # (seen_notes, the resolved check), so committing them before a call that may fail is safe
    conn.commit()
    mr = mrs.get(c["project"], c["iid"])
    head = mr.get("sha")
    done = {e["payload"].get("to") for e in events if e["type"] in ("commit_touch", "head_checked", "compare_failed")}
    if c["posted_head"] and head and head != c["posted_head"] and head not in done \
            and not any(e["type"] == "commit_touch" for e in events):
        base = {"from": c["posted_head"], "to": head}
        try:
            touched = outcomes.line_touched(client.compare(c["project"], c["posted_head"], head), c["file"], c["line"])
            _event(conn, c["id"], "commit_touch" if touched else "head_checked", now, base)
        except gitlab.GitLabError as exc:
            if exc.status != 404:
                raise
            _event(conn, c["id"], "compare_failed", now, {**base, "status": 404})  # force-push: head is gone
    if mr.get("state") in ("merged", "closed") and not any(e["type"] == "mr_closed" for e in events):
        _event(conn, c["id"], "mr_closed", now, {"state": mr["state"]})

    events = _events(conn, c["id"])
    outcome, evidence = outcomes.decide(dict(c), events)
    if outcome != "open":
        wrong = any(e["type"] == "reply" and e["payload"].get("wrong") for e in events)
        _append_decision(conn, c, outcome, wrong, now)
        conn.execute("UPDATE comments SET outcome=?, outcome_at=?, outcome_evidence=? WHERE id=?",
                     (outcome, _iso(now), evidence, c["id"]))
    conn.commit()
    return outcome != "open"


# ---- step 2: replies on lines we did not post -----------------------------------------------------------------

def _run_replies(since: str) -> list[dict]:
    env = {k: os.environ[k] for k in ("HOME", "PATH", "USER", "LOGNAME") if k in os.environ}
    env["GITLAB_TOKEN"] = gitlab.get_token("readonly")  # the script only reads
    env["GITLAB_HOST"] = config.HOST
    cmd = [sys.executable, str(config.SKILL_DIR / "scripts/replies.py"), "--since", since,
           "--user-id", str(config.USER_ID), "--limit", str(REPLIES_LIMIT)]
    proc = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=REPLIES_TIMEOUT_S,
                          stdin=subprocess.DEVNULL)
    if proc.returncode != 0:
        raise RuntimeError(f"replies.py exited {proc.returncode}: {proc.stderr[:200]}")
    return json.loads(proc.stdout or "[]")


def _read_state() -> dict:
    try:
        return json.loads((config.MEMORY_DIR / "state.json").read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return {}


def _write_state(state: dict) -> None:
    path = config.MEMORY_DIR / "state.json"
    tmp = path.with_name("state.json.tmp")
    tmp.write_text(json.dumps(state, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def _ts(s: str) -> float:
    return datetime.fromisoformat(s).timestamp()


def _since(state: dict, now: float) -> str:
    stamps = list((state.get("last_learn") or {}).values()) or [state.get("built_at") or _iso(now - 86400)]
    return min(stamps, key=_ts)


def _coverage(conn, now, classify, replies_fn, touched: set, res: dict, budget: _Budget) -> None:
    """Every reply replies.py finds since the scan cursor. The cursor moves to now only after a complete scan;
    after a cut (the --limit page was full, or the time budget ran out) only to the newest row handled, and never
    past a reply that could not be classified. last_learn moves for projects with rows handled here (to the newest
    one); after a complete scan also for the others, to the scan time (the hand path's learn offer then stops for a
    covered quiet project). A project with an unclassified reply never moves (one with no key yet gets the scan's
    start). The scan starts at the cursor, or later when every last_learn stamp is later (a hand learn ran)."""
    state = _read_state()
    since = stored = get_state(conn, CURSOR_KEY)
    if stored is None:
        since = _since(state, now)
    elif state.get("last_learn"):
        # a hand `mr-review learn` moved every project's last_learn past the cursor: those replies are learned.
        # Only real last_learn stamps count, never _since's fallback window (it would skip past the cursor).
        since = max(stored, _since(state, now), key=_ts)
    try:
        rows = replies_fn(since)
    except gitlab.TokenExpired:
        raise
    except Exception as exc:  # the script failing must not stop the other steps
        res["replies_error"] = repr(exc)[:200]
        return
    complete = len(rows) < REPLIES_LIMIT
    newest: dict[str, str] = {}
    blocked: set[str] = set()
    cursor, held = None, False  # cursor: newest row handled before the first unclassified one
    for r in sorted(rows, key=lambda r: _ts(r["created_at"])):
        project = r["project"]
        if not outcomes.is_bot(r.get("author")):
            tracked = r.get("my_note_id") and conn.execute(
                "SELECT 1 FROM comments WHERE project=? AND iid=? AND note_id=?",
                (project, r["iid"], r["my_note_id"])).fetchone()
            seen = conn.execute("SELECT 1 FROM events WHERE comment_id IS NULL AND type='reply_seen' AND payload_json=?",
                                (json.dumps({"note_id": r["note_id"]}),)).fetchone()
            if not (tracked or seen):
                if budget.out():
                    complete = False
                    break
                try:
                    label = classify(r["body"], r.get("my_note_body") or "")
                except classify_mod.ClassifyError:
                    blocked.add(project)
                    res["errors"] += 1
                    held = True
                    continue
                _learn_reply(conn, r, label, now, touched, res)
            newest[project] = max(newest.get(project, r["created_at"]), r["created_at"], key=_ts)
        if not held:
            cursor = r["created_at"]

    scan_time = datetime.fromtimestamp(now).astimezone().isoformat(timespec="milliseconds")
    if complete and not held:
        cursor = scan_time
    old = get_state(conn, CURSOR_KEY)
    if cursor and (old is None or _ts(cursor) > _ts(old)):
        set_state(conn, CURSOR_KEY, cursor)

    last = state.setdefault("last_learn", {})
    changed = False
    for project in sorted(blocked - set(last)):
        # a project's first reply could not be classified: its key starts at this scan's start, so min(last_learn),
        # which the next scan may start at, stays before that reply until it is handled
        last[project] = since
        changed = True
    for project, stamp in newest.items():
        if project in blocked:
            continue
        if project not in last or _ts(stamp) > _ts(last[project]):
            last[project] = stamp
            changed = True
    if complete:  # not cut by --limit or the budget: a project absent from the output had no replies up to now
        for project in list(last):
            if project not in newest and project not in blocked and _ts(scan_time) > _ts(last[project]):
                last[project] = scan_time
                changed = True
    if changed:
        _write_state(state)


def _learn_reply(conn, r: dict, label: dict, now, touched: set, res: dict) -> None:
    project = r["project"]
    _event(conn, None, "reply_seen", now, {"note_id": r["note_id"]})
    res["replies"] += 1
    text, heading = label.get("rule_text"), None
    if r["kind"] == "reply_to_mine" and label["label"] == "correct" and text:
        heading = "False alarms"
    elif r["kind"] == "on_my_mr" and text:
        heading = "Conventions"
    text = lessons.reply_bullet(r["author"], project, r["iid"], text) if heading else None
    if heading and text and not lessons.is_known(conn, text):
        lessons.write(conn, {"file": lessons.lesson_file(project), "heading": heading, "text": text,
                             "source_comment_ids": [], "project": project, "iid": r["iid"]}, now)
        res["lessons"] += 1
        touched.add(project)
    conn.commit()


# ---- the tick -------------------------------------------------------------------------------------------------

def tick(conn, client, now, classify=classify_mod.reply, replies=None, budget_s=None, clock=time.monotonic,
         **kw) -> dict:
    """One learn tick. `budget_s`: stop classifying after this many seconds (the service passes one; the
    rest is picked up by the next tick, nothing is lost)."""
    res = {"checked": 0, "finalised": 0, "replies": 0, "lessons": 0, "errors": 0}
    touched: set[str] = set()
    mrs = _Mrs(client)
    budget = _Budget(budget_s, clock)

    for c in conn.execute("SELECT * FROM comments WHERE outcome='open' ORDER BY id").fetchall():
        if budget.out():
            break
        res["checked"] += 1
        try:
            if _follow(conn, mrs, client, c, now, classify):
                res["finalised"] += 1
                touched.add(c["project"])
        except (gitlab.TokenExpired, KeyboardInterrupt):
            raise
        except (gitlab.GitLabError, classify_mod.ClassifyError):
            conn.rollback()
            res["errors"] += 1  # retried next tick; nothing was finalised

    if not budget.out():
        _coverage(conn, now, classify, replies or _run_replies, touched, res, budget)
    if budget.stopped:
        res["budget_stopped"] = True

    for r in conn.execute("SELECT DISTINCT payload_json FROM events WHERE comment_id IS NULL AND type IN ('refuted','fact')"):
        project = json.loads(r["payload_json"] or "{}").get("project")
        if project:
            touched.add(project)
    for project in sorted(touched):
        for proposal in lessons.derive(conn, project):
            lessons.write(conn, proposal, now)
            res["lessons"] += 1
    return res
