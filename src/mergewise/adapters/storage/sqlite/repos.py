"""SQLite implementations of the store ports. The connection runs in autocommit; multi-statement writes use
explicit transactions."""
from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime

from mergewise.application.ports.store import (
    EventRecord,
    LessonRecord,
    RunRecord,
    StoredComment,
    TrackedChangeRequest,
)
from mergewise.domain.change_request import ChangeRef, ChangeRequest
from mergewise.domain.connection import Connection, HostKind, RepoScope
from mergewise.domain.finding import Outcome
from mergewise.domain.review import Review, ReviewStatus, Verdict
from mergewise.domain.review_set import set_key


def _ts(dt: datetime | None) -> str | None:
    return dt.isoformat() if dt is not None else None


def _dt(s: str | None) -> datetime | None:
    return datetime.fromisoformat(s) if s else None


def _bool(v) -> bool | None:
    return None if v is None else bool(v)


class _Base:
    def __init__(self, conn: sqlite3.Connection, lock: threading.RLock):
        self.db = conn
        self._lock = lock

    @contextmanager
    def _tx(self):
        with self._lock:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                yield
            except BaseException:
                self.db.execute("ROLLBACK")
                raise
            self.db.execute("COMMIT")

    def _one(self, sql: str, args=()) -> sqlite3.Row | None:
        with self._lock:
            return self.db.execute(sql, args).fetchone()

    def _all(self, sql: str, args=()) -> list[sqlite3.Row]:
        with self._lock:
            return self.db.execute(sql, args).fetchall()

    def _run(self, sql: str, args=()) -> sqlite3.Cursor:
        with self._lock:
            return self.db.execute(sql, args)


class SqliteConnections(_Base):
    _SEQ = "seq:connections"

    def next_id(self, host_kind: HostKind) -> str:
        row = self._one("SELECT value FROM state WHERE key = ?", (self._SEQ,))
        return f"{'gl' if host_kind == 'gitlab' else 'gh'}-{(int(row['value']) if row else 0) + 1}"

    def _reserve(self, connection_id: str) -> None:
        """Ids are never reused: the counter only grows, past every numbered id ever added."""
        n = connection_id.rsplit("-", 1)[-1]
        if not n.isdigit():
            return
        self.db.execute("INSERT INTO state(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET "
                        "value = CAST(MAX(CAST(state.value AS INTEGER), CAST(excluded.value AS INTEGER)) AS TEXT)",
                        (self._SEQ, n))

    @staticmethod
    def _args(c: Connection) -> tuple:
        return (c.host_kind, c.base_url, c.label, c.account, c.scope.mode, json.dumps(sorted(c.scope.repos)),
                None if c.read_only is None else int(c.read_only), int(c.verified), json.dumps(list(c.scopes)),
                _ts(c.created_at), _ts(c.last_ok_at), c.last_error, c.id)

    def add(self, connection: Connection) -> None:
        try:
            with self._tx():
                self.db.execute("INSERT INTO connections(host_kind, base_url, label, account, scope_mode, "
                                "scope_repos_json, read_only, verified, scopes_json, created_at, last_ok_at, "
                                "last_error, id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)", self._args(connection))
                self._reserve(connection.id)
        except sqlite3.IntegrityError as e:
            raise ValueError(f"connection {connection.id} exists") from e

    def save(self, connection: Connection) -> None:
        self._run("UPDATE connections SET host_kind=?, base_url=?, label=?, account=?, scope_mode=?, "
                  "scope_repos_json=?, read_only=?, verified=?, scopes_json=?, created_at=?, last_ok_at=?, "
                  "last_error=? WHERE id=?", self._args(connection))

    @staticmethod
    def _row(r: sqlite3.Row) -> Connection:
        return Connection(
            id=r["id"], host_kind=r["host_kind"], base_url=r["base_url"], label=r["label"], account=r["account"],
            scope=RepoScope(r["scope_mode"], frozenset(json.loads(r["scope_repos_json"]))),
            created_at=_dt(r["created_at"]), last_ok_at=_dt(r["last_ok_at"]), last_error=r["last_error"],
            read_only=_bool(r["read_only"]), verified=bool(r["verified"]), scopes=tuple(json.loads(r["scopes_json"])))

    def get(self, connection_id: str) -> Connection | None:
        r = self._one("SELECT * FROM connections WHERE id = ?", (connection_id,))
        return self._row(r) if r else None

    def list(self) -> list[Connection]:
        return [self._row(r) for r in self._all("SELECT * FROM connections ORDER BY id")]

    def remove(self, connection_id: str) -> None:
        self._run("DELETE FROM connections WHERE id = ?", (connection_id,))


class SqliteChangeRequests(_Base):
    @staticmethod
    def _row(r: sqlite3.Row) -> TrackedChangeRequest:
        cr = ChangeRequest(
            ref=ChangeRef(r["connection_id"], r["repo"], r["number"]), title=r["title"], author=r["author"],
            web_url=r["web_url"], state=r["state"], draft=bool(r["draft"]), source_branch=r["source_branch"],
            target_branch=r["target_branch"], description=r["description"], head_sha=r["head_sha"],
            i_am_reviewer=bool(r["i_am_reviewer"]))
        return TrackedChangeRequest(cr, _dt(r["head_seen_at"]), r["last_reviewed_head"], bool(r["baseline"]),
                                    bool(r["ever_requested"]))

    def upsert(self, cr: ChangeRequest, seen_at: datetime) -> TrackedChangeRequest:
        ref = cr.ref
        with self._tx():
            self.db.execute(
                "INSERT INTO change_requests(connection_id, repo, number, title, author, web_url, state, draft, "
                "source_branch, target_branch, description, head_sha, i_am_reviewer, head_seen_at, ever_requested) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(connection_id, repo, number) DO UPDATE SET title=excluded.title, "
                "author=excluded.author, web_url=excluded.web_url, state=excluded.state, draft=excluded.draft, "
                "source_branch=excluded.source_branch, target_branch=excluded.target_branch, "
                "description=excluded.description, i_am_reviewer=excluded.i_am_reviewer, "
                "ever_requested=MAX(change_requests.ever_requested, excluded.ever_requested), "
                "head_seen_at=CASE WHEN change_requests.head_sha = excluded.head_sha "
                "THEN change_requests.head_seen_at ELSE excluded.head_seen_at END, head_sha=excluded.head_sha",
                (ref.connection_id, ref.repo, ref.number, cr.title, cr.author, cr.web_url, cr.state, int(cr.draft),
                 cr.source_branch, cr.target_branch, cr.description, cr.head_sha, int(cr.i_am_reviewer),
                 _ts(seen_at), int(cr.i_am_reviewer)))
            row = self.db.execute("SELECT * FROM change_requests WHERE connection_id=? AND repo=? AND number=?",
                                  (ref.connection_id, ref.repo, ref.number)).fetchone()
        return self._row(row)

    def get(self, ref: ChangeRef) -> TrackedChangeRequest | None:
        r = self._one("SELECT * FROM change_requests WHERE connection_id=? AND repo=? AND number=?",
                      (ref.connection_id, ref.repo, ref.number))
        return self._row(r) if r else None

    def list_open(self, connection_id: str | None = None) -> list[TrackedChangeRequest]:
        sql = "SELECT * FROM change_requests WHERE state = 'opened'"
        args: tuple = ()
        if connection_id is not None:
            sql, args = sql + " AND connection_id = ?", (connection_id,)
        rows = [self._row(r) for r in self._all(sql, args)]
        return sorted(rows, key=lambda t: t.cr.ref.key)

    def mark_closed(self, connection_id: str, open_refs: set[ChangeRef]) -> list[ChangeRef]:
        closed = []
        with self._tx():
            for r in self.db.execute("SELECT repo, number FROM change_requests WHERE connection_id=? "
                                     "AND state='opened'", (connection_id,)).fetchall():
                ref = ChangeRef(connection_id, r["repo"], r["number"])
                if ref not in open_refs:
                    self.db.execute("UPDATE change_requests SET state='closed' WHERE connection_id=? AND repo=? "
                                    "AND number=?", (connection_id, ref.repo, ref.number))
                    closed.append(ref)
        return sorted(closed)

    def set_last_reviewed_head(self, ref: ChangeRef, head: str | None, baseline: bool = False) -> None:
        self._run("UPDATE change_requests SET last_reviewed_head=?, baseline=? WHERE connection_id=? AND repo=? "
                  "AND number=?", (head, int(baseline), ref.connection_id, ref.repo, ref.number))

    def set_head_seen_at(self, ref: ChangeRef, at: datetime) -> None:
        self._run("UPDATE change_requests SET head_seen_at=? WHERE connection_id=? AND repo=? AND number=?",
                  (_ts(at), ref.connection_id, ref.repo, ref.number))

    def recent_repos(self, connection_id: str, since: datetime) -> set[str]:
        rows = self._all("SELECT DISTINCT repo, state, head_seen_at FROM change_requests WHERE connection_id = ?",
                         (connection_id,))
        return {r["repo"] for r in rows
                if r["state"] == "opened" or (r["head_seen_at"] and _dt(r["head_seen_at"]) >= since)}


class SqliteReviews(_Base):
    @staticmethod
    def _args(r: Review) -> tuple:
        return (set_key(list(r.heads)), r.kind, str(r.status), json.dumps({k.key: v for k, v in r.heads.items()}),
                json.dumps([x.key for x in r.mine_refs]), _ts(r.started_at), _ts(r.finished_at),
                None if r.verdict is None else str(r.verdict), r.error, _ts(r.posted_at), _ts(r.retry_requested_at),
                int(r.nothing_landed), r.terminal, r.pid, json.dumps(list(r.summary_note_ids)))

    _COLS = ("set_key, kind, status, heads_json, mine_refs_json, started_at, finished_at, verdict, error, posted_at, "
             "retry_requested_at, nothing_landed, terminal, pid, summary_note_ids_json")

    @staticmethod
    def _row(r: sqlite3.Row) -> Review:
        return Review(
            id=r["id"], kind=r["kind"], status=ReviewStatus(r["status"]),
            heads={ChangeRef.parse_key(k): v for k, v in json.loads(r["heads_json"]).items()},
            started_at=_dt(r["started_at"]), finished_at=_dt(r["finished_at"]),
            verdict=Verdict(r["verdict"]) if r["verdict"] else None, error=r["error"],
            mine_refs=tuple(ChangeRef.parse_key(k) for k in json.loads(r["mine_refs_json"])),
            posted_at=_dt(r["posted_at"]), retry_requested_at=_dt(r["retry_requested_at"]),
            nothing_landed=bool(r["nothing_landed"]), terminal=r["terminal"], pid=r["pid"],
            summary_note_ids=tuple(json.loads(r["summary_note_ids_json"])))

    def add(self, review: Review) -> int:
        cur = self._run(f"INSERT INTO reviews({self._COLS}) VALUES ({','.join('?' * 15)})", self._args(review))
        return cur.lastrowid

    def get(self, review_id: int) -> Review | None:
        r = self._one("SELECT * FROM reviews WHERE id = ?", (review_id,))
        return self._row(r) if r else None

    def update(self, review: Review) -> None:
        sets = ", ".join(f"{c.strip()}=?" for c in self._COLS.split(","))
        cur = self._run(f"UPDATE reviews SET {sets} WHERE id = ?", (*self._args(review), review.id))
        if cur.rowcount != 1:
            raise KeyError(review.id)

    def active(self) -> Review | None:
        r = self._one("SELECT * FROM reviews WHERE status IN ('queued','running') ORDER BY id LIMIT 1")
        return self._row(r) if r else None

    def list(self, limit: int = 50, before: int | None = None) -> list[Review]:
        if before is None:
            rows = self._all("SELECT * FROM reviews ORDER BY id DESC LIMIT ?", (limit,))
        else:
            rows = self._all("SELECT * FROM reviews WHERE id < ? ORDER BY id DESC LIMIT ?", (before, limit))
        return [self._row(r) for r in rows]

    def for_set(self, set_key: str) -> list[Review]:
        return [self._row(r) for r in self._all("SELECT * FROM reviews WHERE set_key = ? ORDER BY id DESC",
                                                (set_key,))]

    def set_heads(self, set_key: str) -> dict[ChangeRef, str] | None:
        r = self._one("SELECT last_reviewed_heads_json FROM review_sets WHERE key = ?", (set_key,))
        if r is None:
            return None
        return {ChangeRef.parse_key(k): v for k, v in json.loads(r[0]).items()}

    def with_ref(self, ref: ChangeRef) -> list[Review]:
        rows = self._all("SELECT * FROM reviews WHERE instr(heads_json, ?) > 0 ORDER BY id DESC", (json.dumps(ref.key),))
        return [r for r in (self._row(x) for x in rows) if ref in r.heads]

    def summary_note_ids(self) -> set[str]:
        return {i for r in self._all("SELECT summary_note_ids_json FROM reviews")
                for i in json.loads(r[0] or "[]")}

    def save_set_heads(self, set_key: str, heads: dict[ChangeRef, str]) -> None:
        self._run("INSERT INTO review_sets(key, last_reviewed_heads_json) VALUES (?, ?) "
                  "ON CONFLICT(key) DO UPDATE SET last_reviewed_heads_json = excluded.last_reviewed_heads_json",
                  (set_key, json.dumps({k.key: v for k, v in heads.items()})))


class SqliteComments(_Base):
    _COLS = ("review_id, connection_id, repo, number, thread_id, note_id, path, line, rule, pass, severity, "
             "confidence, kind, body, other_ref, posted_at, posted_head, web_url, outcome, outcome_at, "
             "outcome_evidence")

    @staticmethod
    def _row(r: sqlite3.Row) -> StoredComment:
        return StoredComment(
            id=r["id"], review_id=r["review_id"], ref=ChangeRef(r["connection_id"], r["repo"], r["number"]),
            thread_id=r["thread_id"], note_id=r["note_id"], path=r["path"], line=r["line"], rule=r["rule"],
            pass_=r["pass"], severity=r["severity"], confidence=r["confidence"], kind=r["kind"], body=r["body"],
            other_ref=r["other_ref"], posted_at=_dt(r["posted_at"]), posted_head=r["posted_head"],
            web_url=r["web_url"], outcome=Outcome(r["outcome"]), outcome_at=_dt(r["outcome_at"]),
            outcome_evidence=r["outcome_evidence"])

    def add(self, c: StoredComment) -> int:
        args = (c.review_id, c.ref.connection_id, c.ref.repo, c.ref.number, c.thread_id, c.note_id, c.path, c.line,
                c.rule, c.pass_, c.severity, c.confidence, c.kind, c.body, c.other_ref, _ts(c.posted_at),
                c.posted_head, c.web_url, str(c.outcome), _ts(c.outcome_at), c.outcome_evidence)
        return self._run(f"INSERT INTO comments({self._COLS}) VALUES ({','.join('?' * 21)})", args).lastrowid

    def get(self, comment_id: int) -> StoredComment | None:
        r = self._one("SELECT * FROM comments WHERE id = ?", (comment_id,))
        return self._row(r) if r else None

    def for_review(self, review_id: int) -> list[StoredComment]:
        return [self._row(r) for r in self._all("SELECT * FROM comments WHERE review_id = ? ORDER BY id",
                                                (review_id,))]

    def open(self) -> list[StoredComment]:
        return [self._row(r) for r in self._all("SELECT * FROM comments WHERE outcome = 'open' ORDER BY id")]

    def note_ids(self) -> set[str]:
        return {r[0] for r in self._all("SELECT note_id FROM comments WHERE note_id IS NOT NULL")}

    def with_outcomes(self, outcomes) -> list[StoredComment]:
        marks = ",".join("?" * len(outcomes))
        return [self._row(r) for r in self._all(f"SELECT * FROM comments WHERE outcome IN ({marks}) ORDER BY id",
                                                tuple(str(o) for o in outcomes))]

    def delete_for_review(self, review_id: int, keep_note_ids: set[str]) -> None:
        keep = sorted(keep_note_ids)
        marks = ",".join("?" * len(keep))
        clause = f" AND (note_id IS NULL OR note_id NOT IN ({marks}))" if keep else ""
        self._run(f"DELETE FROM comments WHERE review_id = ?{clause}", (review_id, *keep))

    def set_outcome(self, comment_id: int, outcome: Outcome, at: datetime, evidence: str | None) -> None:
        self._run("UPDATE comments SET outcome=?, outcome_at=?, outcome_evidence=? WHERE id=?",
                  (str(outcome), _ts(at), evidence, comment_id))


class SqliteRuns(_Base):
    @staticmethod
    def _row(r: sqlite3.Row) -> RunRecord:
        return RunRecord(r["id"], r["job"], _dt(r["started_at"]), _dt(r["finished_at"]), r["result"], r["error"])

    def start(self, job, at: datetime) -> int:
        return self._run("INSERT INTO runs(job, started_at) VALUES (?, ?)", (job, _ts(at))).lastrowid

    def finish(self, run_id: int, at: datetime, result: str | None, error: str | None) -> None:
        self._run("UPDATE runs SET finished_at=?, result=?, error=? WHERE id=?", (_ts(at), result, error, run_id))

    def recent(self, limit: int = 20) -> list[RunRecord]:
        return [self._row(r) for r in self._all("SELECT * FROM runs ORDER BY id DESC LIMIT ?", (limit,))]


class SqliteSettings(_Base):
    def get(self, key: str) -> str | None:
        r = self._one("SELECT value FROM state WHERE key = ?", (key,))
        return r[0] if r else None

    def set(self, key: str, value: str) -> None:
        self._run("INSERT INTO state(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                  (key, value))

    def delete(self, key: str) -> None:
        self._run("DELETE FROM state WHERE key = ?", (key,))

    def keys(self, prefix: str = "") -> list[str]:
        esc = prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        return [r[0] for r in self._all("SELECT key FROM state WHERE key LIKE ? ESCAPE '\\' ORDER BY key",
                                        (esc + "%",))]


class SqliteLessons(_Base):
    @staticmethod
    def _row(r: sqlite3.Row) -> LessonRecord:
        return LessonRecord(r["id"], r["connection_id"], r["repo"], r["file"], r["heading"], r["text"],
                            tuple(json.loads(r["source_comment_ids_json"])), _dt(r["written_at"]), _dt(r["undone_at"]))

    def add(self, lesson: LessonRecord) -> int:
        return self._run(
            "INSERT INTO lessons(connection_id, repo, file, heading, text, source_comment_ids_json, written_at, "
            "undone_at) VALUES (?,?,?,?,?,?,?,?)",
            (lesson.connection_id, lesson.repo, lesson.file, lesson.heading, lesson.text,
             json.dumps(list(lesson.source_comment_ids)), _ts(lesson.written_at), _ts(lesson.undone_at))).lastrowid

    def get(self, lesson_id: int) -> LessonRecord | None:
        r = self._one("SELECT * FROM lessons WHERE id = ?", (lesson_id,))
        return self._row(r) if r else None

    def list(self, limit: int = 200) -> list[LessonRecord]:
        return [self._row(r) for r in self._all("SELECT * FROM lessons ORDER BY id DESC LIMIT ?", (limit,))]

    def mark_undone(self, lesson_id: int, at: datetime) -> None:
        self._run("UPDATE lessons SET undone_at = ? WHERE id = ?", (_ts(at), lesson_id))


class SqliteEvents(_Base):
    @staticmethod
    def _row(r: sqlite3.Row) -> EventRecord:
        return EventRecord(r["id"], r["comment_id"], r["type"], _dt(r["at"]), json.loads(r["payload_json"] or "{}"))

    def add(self, comment_id, type, at, payload) -> int:
        return self._run("INSERT INTO events(comment_id, type, at, payload_json) VALUES (?,?,?,?)",
                         (comment_id, type, _ts(at), json.dumps(payload, ensure_ascii=False, sort_keys=True))).lastrowid

    def for_comment(self, comment_id: int) -> list[EventRecord]:
        return [self._row(r) for r in self._all("SELECT * FROM events WHERE comment_id = ? ORDER BY id", (comment_id,))]

    def unattached(self, types) -> list[EventRecord]:
        marks = ",".join("?" * len(types))
        return [self._row(r) for r in self._all(
            f"SELECT * FROM events WHERE comment_id IS NULL AND type IN ({marks}) ORDER BY id", tuple(types))]


class SqliteStores:
    """One attribute per store port, sharing one connection and one lock (the service is threaded)."""

    def __init__(self, conn: sqlite3.Connection):
        lock = threading.RLock()
        self.db = conn
        self.connections = SqliteConnections(conn, lock)
        self.change_requests = SqliteChangeRequests(conn, lock)
        self.reviews = SqliteReviews(conn, lock)
        self.comments = SqliteComments(conn, lock)
        self.runs = SqliteRuns(conn, lock)
        self.settings = SqliteSettings(conn, lock)
        self.lessons = SqliteLessons(conn, lock)
        self.events = SqliteEvents(conn, lock)
