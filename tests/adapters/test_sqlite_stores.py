"""SQLite adapter: every store round-trips, keys are connection-scoped, no secrets."""
import sqlite3
from datetime import UTC, datetime, timedelta

import pytest

from mergewise.adapters.storage.sqlite.db import open_db
from mergewise.adapters.storage.sqlite.repos import SqliteStores
from mergewise.application.ports.store import LessonRecord, StoredComment
from mergewise.domain.change_request import ChangeRef, ChangeRequest
from mergewise.domain.connection import Connection, RepoScope
from mergewise.domain.finding import Outcome
from mergewise.domain.review import Review, ReviewStatus, Verdict
from mergewise.domain.review_set import set_key

T0 = datetime(2026, 11, 30, 10, tzinfo=UTC)
GL = ChangeRef("gl-1", "acme/api", 12)
GH = ChangeRef("gh-2", "acme/api", 12)


@pytest.fixture
def db(tmp_path):
    conn = open_db(tmp_path / "mergewise.sqlite")
    yield conn
    conn.close()


@pytest.fixture(params=["sqlite", "memory"])
def s(request, tmp_path):
    """Every store test runs on SQLite and on the in-memory fakes, so use-case tests on fakes stay honest."""
    if request.param == "memory":
        from mergewise.application.testing.fakes import InMemoryStores
        yield InMemoryStores()
        return
    conn = open_db(tmp_path / "s.sqlite")
    yield SqliteStores(conn)
    conn.close()


def cr(ref=GL, head="H1", state="opened", title="t"):
    return ChangeRequest(ref, title, "bob", f"https://x/{ref.repo}/{ref.number}", state, False, "feat", "main", "d",
                         head, True)


def conn_(cid="gl-1", kind="gitlab"):
    return Connection(cid, kind, "https://gitlab.example.com/gitlab", "Work", "alice",
                      RepoScope("selected", frozenset({"acme/api", "acme/web"})), T0, None, None,
                      read_only=True, verified=True, scopes=("read_api", "read_repository"))


def test_open_db_uses_wal_and_sets_user_version(db):
    assert db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert db.execute("PRAGMA user_version").fetchone()[0] >= 1


def test_migration_idempotent(tmp_path):
    path = tmp_path / "m.sqlite"
    first = open_db(path)
    SqliteStores(first).settings.set("k", "v")
    version = first.execute("PRAGMA user_version").fetchone()[0]
    first.close()
    again = open_db(path)
    assert again.execute("PRAGMA user_version").fetchone()[0] == version
    assert SqliteStores(again).settings.get("k") == "v"
    again.close()


def test_no_column_named_like_token(db):
    tables = [r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")]
    for t in tables:
        for col in db.execute(f"PRAGMA table_info({t})"):
            assert "token" not in col[1].lower() and "secret" not in col[1].lower(), (t, col[1])


def test_connections_round_trip_and_ids(s):
    assert s.connections.next_id("gitlab") == "gl-1" and s.connections.next_id("github") == "gh-1"  # a peek
    c = conn_()
    s.connections.add(c)
    assert s.connections.get("gl-1") == c
    with pytest.raises(ValueError):
        s.connections.add(c)
    changed = Connection(**{**c.__dict__, "label": "New", "last_error": "token-expired", "last_ok_at": T0,
                            "scope": RepoScope("all")})
    s.connections.save(changed)
    assert s.connections.get("gl-1") == changed and s.connections.list() == [changed]
    s.connections.remove("gl-1")
    assert s.connections.get("gl-1") is None and s.connections.list() == []
    assert s.connections.next_id("gitlab") == "gl-2"  # ids are never reused


def test_two_connections_same_repo_number(s):
    s.change_requests.upsert(cr(GL, title="gitlab one"), T0)
    s.change_requests.upsert(cr(GH, title="github one"), T0)
    assert s.change_requests.get(GL).cr.title == "gitlab one"
    assert s.change_requests.get(GH).cr.title == "github one"
    assert [r.cr.ref for r in s.change_requests.list_open("gh-2")] == [GH]
    assert s.change_requests.mark_closed("gl-1", set()) == [GL]
    assert s.change_requests.get(GH).cr.state == "opened"


def test_change_request_head_seen_and_reviewed(s):
    row = s.change_requests.upsert(cr(head="H1"), T0)
    assert row.head_seen_at == T0 and row.last_reviewed_head is None and not row.baseline
    assert s.change_requests.upsert(cr(head="H1"), T0 + timedelta(minutes=5)).head_seen_at == T0
    s.change_requests.set_last_reviewed_head(GL, "H1", baseline=True)
    row = s.change_requests.upsert(cr(head="H2"), T0 + timedelta(minutes=9))
    assert row.head_seen_at == T0 + timedelta(minutes=9) and row.last_reviewed_head == "H1" and row.baseline
    s.change_requests.set_head_seen_at(GL, T0)
    assert s.change_requests.get(GL).head_seen_at == T0 and s.change_requests.get(GL).cr == cr(head="H2")


def review(status=ReviewStatus.RUNNING, heads=None):
    return Review(None, "auto", status, heads or {GL: "H1", GH: "H9"}, T0, mine_refs=(GL,))


def test_reviews_round_trip_active_and_sets(s):
    rid = s.reviews.add(review())
    got = s.reviews.get(rid)
    assert got.id == rid and got.heads == {GL: "H1", GH: "H9"} and got.mine_refs == (GL,)
    assert s.reviews.active().id == rid
    done = Review(**{**got.__dict__, "status": ReviewStatus.DONE, "verdict": Verdict.NEEDS_CHANGES,
                     "finished_at": T0 + timedelta(minutes=9), "posted_at": T0, "nothing_landed": True,
                     "terminal": "t7", "pid": 123, "summary_note_ids": ("n1", "n2"), "error": None})
    s.reviews.update(done)
    assert s.reviews.get(rid) == done and s.reviews.active() is None
    rid2 = s.reviews.add(review(ReviewStatus.FAILED))
    assert [r.id for r in s.reviews.list(limit=10)] == [rid2, rid]
    assert [r.id for r in s.reviews.list(limit=10, before=rid2)] == [rid]
    key = set_key([GL, GH])
    assert [r.id for r in s.reviews.for_set(key)] == [rid2, rid]
    assert s.reviews.set_heads(key) is None
    s.reviews.save_set_heads(key, {GL: "H1", GH: "H9"})
    assert s.reviews.set_heads(key) == {GL: "H1", GH: "H9"}


def test_comments_round_trip_and_outcomes(s):
    rid = s.reviews.add(review())
    c = StoredComment(None, rid, GL, "d1", "n1", "a.py", 3, "rule-x", "correctness", "major", "high", "finding",
                      "body", None, T0, "H1", "https://x/n1")
    cid = s.comments.add(c)
    assert s.comments.get(cid).ref == GL and s.comments.get(cid).body == "body"
    assert [x.id for x in s.comments.for_review(rid)] == [cid] and [x.id for x in s.comments.open()] == [cid]
    s.comments.set_outcome(cid, Outcome.ACCEPTED, T0, "reply n2: confirmed")
    got = s.comments.get(cid)
    assert (got.outcome, got.outcome_at, got.outcome_evidence) == (Outcome.ACCEPTED, T0, "reply n2: confirmed")
    assert s.comments.open() == []


def test_runs_settings_lessons(s):
    r1 = s.runs.start("review", T0)
    s.runs.finish(r1, T0 + timedelta(seconds=4), "seen=4 due=0", None)
    r2 = s.runs.start("learn", T0 + timedelta(seconds=9))
    assert [r.id for r in s.runs.recent()] == [r2, r1] and s.runs.recent()[1].result == "seen=4 due=0"
    s.settings.set("force:gl-1:acme/api:12", "x")
    s.settings.set("force:gh-2:acme/api:12", "y")
    s.settings.set("paused", "1")
    assert s.settings.keys("force:") == ["force:gh-2:acme/api:12", "force:gl-1:acme/api:12"]
    s.settings.delete("paused")
    assert s.settings.get("paused") is None
    lid = s.lessons.add(LessonRecord(None, "gl-1", "acme/api", "lessons/gl-1/acme-api.md", "Conventions", "text",
                                     (1, 2), T0))
    assert s.lessons.get(lid).source_comment_ids == (1, 2)
    s.lessons.mark_undone(lid, T0)
    assert s.lessons.get(lid).undone_at == T0 and [x.id for x in s.lessons.list()] == [lid]


def test_store_satisfies_ports(s):
    from mergewise.application.ports import store as ports

    for name, proto in [("connections", ports.ConnectionRepo), ("change_requests", ports.ChangeRequestRepo),
                        ("reviews", ports.ReviewRepo), ("comments", ports.CommentRepo), ("runs", ports.RunRepo),
                        ("settings", ports.SettingsRepo), ("lessons", ports.LessonRepo)]:
        assert isinstance(getattr(s, name), proto), name


def test_bad_status_rejected_by_schema(db):
    with pytest.raises(sqlite3.IntegrityError):
        db.execute("INSERT INTO reviews(set_key, kind, status, heads_json) VALUES ('k', 'auto', 'bogus', '{}')")


def test_recent_repos_open_or_seen_since(s):
    s.change_requests.upsert(cr(ChangeRef("gl-1", "acme/old", 1)), T0 - timedelta(days=40))
    s.change_requests.mark_closed("gl-1", set())
    s.change_requests.upsert(cr(ChangeRef("gl-1", "acme/recent", 2)), T0 - timedelta(days=3))
    s.change_requests.mark_closed("gl-1", set())
    s.change_requests.upsert(cr(ChangeRef("gl-1", "acme/open", 3)), T0 - timedelta(days=90))
    s.change_requests.upsert(cr(ChangeRef("gh-2", "acme/other", 4)), T0)
    assert s.change_requests.recent_repos("gl-1", T0 - timedelta(days=30)) == {"acme/recent", "acme/open"}


def test_known_note_ids_and_reviews_with_ref(s):
    rid = s.reviews.add(Review(None, "auto", ReviewStatus.DONE, {GL: "H1"}, T0, summary_note_ids=("s1",)))
    s.reviews.add(Review(None, "auto", ReviewStatus.DONE, {GH: "H9"}, T0))
    s.comments.add(StoredComment(None, rid, GL, "d1", "n1", None, None, None, None, "nit", "low", "finding", "b",
                                 None, T0, "H1"))
    assert s.comments.note_ids() == {"n1"} and s.reviews.summary_note_ids() == {"s1"}
    assert [r.id for r in s.reviews.with_ref(GL)] == [rid]
    assert s.reviews.with_ref(ChangeRef("gl-1", "acme/api", 1)) == []


def test_undone_status_round_trips(s):
    rid = s.reviews.add(review(ReviewStatus.UNDONE))
    assert s.reviews.get(rid).status == ReviewStatus.UNDONE


def test_migration_from_v1_keeps_reviews(tmp_path):
    import sqlite3 as sq

    from mergewise.adapters.storage.sqlite import db as dbmod

    path = tmp_path / "v1.sqlite"
    conn = sq.connect(path)
    sql = dict(dbmod._migrations())[1]
    for stmt in dbmod._statements(sql):
        conn.execute(stmt)
    conn.execute("PRAGMA user_version = 1")
    conn.execute("INSERT INTO reviews(set_key, kind, status, heads_json) VALUES ('k', 'auto', 'done', '{}')")
    conn.execute("INSERT INTO comments(review_id, connection_id, repo, number, severity, confidence, kind, body) "
                 "VALUES (1, 'gl-1', 'acme/api', 1, 'nit', 'low', 'finding', 'b')")
    conn.commit()
    conn.close()
    upgraded = open_db(path)
    assert upgraded.execute("SELECT status FROM reviews").fetchall()[0][0] == "done"
    upgraded.execute("UPDATE reviews SET status = 'undone'")
    assert upgraded.execute("SELECT count(*) FROM comments").fetchone()[0] == 1
    assert upgraded.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    assert upgraded.execute("PRAGMA foreign_key_check").fetchall() == []
    upgraded.close()


def test_delete_comments_of_a_review_keeping_some(s):
    rid = s.reviews.add(review())
    other = s.reviews.add(review())
    for rv, note in ((rid, "n1"), (rid, "n2"), (rid, None), (other, "n3")):
        s.comments.add(StoredComment(None, rv, GL, "d", note, None, None, None, None, "nit", "low", "finding", "b",
                                     None, T0, "H1"))
    s.comments.delete_for_review(rid, keep_note_ids={"n2"})
    assert [c.note_id for c in s.comments.for_review(rid)] == ["n2"]
    assert [c.note_id for c in s.comments.for_review(other)] == ["n3"]


def test_events_per_comment_and_global(s):
    rid = s.reviews.add(review())
    cid = s.comments.add(StoredComment(None, rid, GL, "d", "n1", None, None, None, None, "nit", "low", "finding", "b",
                                       None, T0, "H1"))
    s.events.add(cid, "reply", T0, {"note_id": "r1", "label": "confirm"})
    s.events.add(cid, "closed", T0, {"state": "merged"})
    s.events.add(None, "fact", T0, {"ref": GL.key, "text": "t", "review_id": rid})
    assert [(e.type, e.payload) for e in s.events.for_comment(cid)] == [
        ("reply", {"note_id": "r1", "label": "confirm"}), ("closed", {"state": "merged"})]
    assert [e.payload["text"] for e in s.events.unattached(("fact", "refuted"))] == ["t"]


def test_comments_with_outcomes(s):
    rid = s.reviews.add(review())
    ids = [s.comments.add(StoredComment(None, rid, GL, "d", f"n{i}", None, None, "r", None, "nit", "low", "finding",
                                        "b", None, T0, "H1")) for i in range(3)]
    s.comments.set_outcome(ids[0], Outcome.REJECTED, T0, None)
    s.comments.set_outcome(ids[2], Outcome.ACCEPTED, T0, None)
    assert [c.id for c in s.comments.with_outcomes((Outcome.REJECTED, Outcome.ACCEPTED))] == [ids[0], ids[2]]


def test_ever_requested_is_remembered(s):
    s.change_requests.upsert(cr(), T0)  # i_am_reviewer True
    s.change_requests.upsert(ChangeRequest(GL, "t", "bob", "u", "opened", False, "feat", "main", "d", "H2", False), T0)
    assert s.change_requests.get(GL).ever_requested and not s.change_requests.get(GL).cr.i_am_reviewer
    s.change_requests.upsert(ChangeRequest(GH, "t", "bob", "u", "opened", False, "feat", "main", "d", "H1", False), T0)
    assert not s.change_requests.get(GH).ever_requested
