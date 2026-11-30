import json
from datetime import datetime, timezone

from mergewise.legacy import db, select
from mergewise.legacy.sets import set_key

A = "acme/api!1"
B = "acme/backend!2"


def gl(ref, sha="H1", branch="b", mine_state="opened"):
    project, iid = ref.rsplit("!", 1)
    return {
        "references": {"full": ref}, "iid": int(iid), "title": "t",
        "author": {"username": "x"}, "web_url": "u", "state": mine_state,
        "source_branch": branch, "description": "", "sha": sha,
    }


def conn(tmp_path):
    return db.connect(tmp_path / "t.sqlite")


def add_set(c, refs, heads, status=None):
    key = set_key(refs)
    c.execute("INSERT INTO sets(key, members_json, last_reviewed_heads_json) VALUES (?,?,?)",
              (key, json.dumps(refs), json.dumps(heads)))
    sid = c.execute("SELECT id FROM sets WHERE key=?", (key,)).fetchone()["id"]
    if status:
        c.execute("INSERT INTO reviews(set_id, kind, status) VALUES (?, 'auto', ?)", (sid, status))
    c.commit()
    return key


def test_new_mr_waits_for_settle(tmp_path):
    c = conn(tmp_path)
    select.upsert_mrs(c, [gl(A)], 0.0, mine=True)
    assert select.due_sets(c, [[A]], 599) == []
    assert select.due_sets(c, [[A]], 600) == [A]


def test_head_change_resets_settle(tmp_path):
    c = conn(tmp_path)
    select.upsert_mrs(c, [gl(A)], 0.0, mine=True)
    add_set(c, [A], {A: "H1"})
    assert select.due_sets(c, [[A]], 700) == []
    select.upsert_mrs(c, [gl(A, "H2")], 1000.0, mine=True)
    assert select.due_sets(c, [[A]], 1500) == []
    assert select.due_sets(c, [[A]], 1600) == [A]


def test_same_head_keeps_head_seen_at(tmp_path):
    c = conn(tmp_path)
    select.upsert_mrs(c, [gl(A)], 0.0, mine=True)
    select.upsert_mrs(c, [gl(A)], 900.0, mine=True)
    assert select.due_sets(c, [[A]], 900) == [A]


def test_baseline_mr_not_reviewed_until_push(tmp_path):
    c = conn(tmp_path)
    select.upsert_mrs(c, [gl(A)], 0.0, mine=True)
    assert select.baseline(c, 0.0) == 1
    assert select.baseline(c, 5.0) == 0  # guarded
    assert select.due_sets(c, [[A]], 10_000) == []
    assert c.execute("SELECT status FROM reviews").fetchone()["status"] == "baseline"
    select.upsert_mrs(c, [gl(A, "H2")], 20_000.0, mine=True)
    assert select.due_sets(c, [[A]], 20_100) == []
    assert select.due_sets(c, [[A]], 20_600) == [A]


def test_set_due_only_when_all_members_settled(tmp_path):
    c = conn(tmp_path)
    select.upsert_mrs(c, [gl(A)], 0.0, mine=True)
    select.upsert_mrs(c, [gl(B)], 500.0, mine=False)
    assert select.due_sets(c, [[A, B]], 700) == []
    assert select.due_sets(c, [[A, B]], 1100) == [set_key([A, B])]


def test_set_not_due_without_my_member(tmp_path):
    c = conn(tmp_path)
    select.upsert_mrs(c, [gl(A), gl(B)], 0.0, mine=False)
    assert select.due_sets(c, [[A, B]], 5000) == []


def test_mine_not_downgraded_in_same_tick(tmp_path):
    c = conn(tmp_path)
    select.upsert_mrs(c, [gl(A)], 0.0, mine=True)
    select.upsert_mrs(c, [gl(A)], 0.0, mine=False)
    assert c.execute("SELECT is_mine_reviewer FROM mrs").fetchone()[0] == 1
    select.upsert_mrs(c, [gl(A)], 300.0, mine=False)
    assert c.execute("SELECT is_mine_reviewer FROM mrs").fetchone()[0] == 0


def test_set_due_when_member_joins(tmp_path):
    c = conn(tmp_path)
    select.upsert_mrs(c, [gl(A), gl(B)], 0.0, mine=True)
    add_set(c, [A], {A: "H1"})  # old set A only; new key A+B has no row
    # member list grew: existing row for the same key lacking a member
    key = set_key([A, B])
    add_set(c, [A, B], {A: "H1"})
    assert select.due_sets(c, [[A, B]], 700) == [key]


def test_new_set_with_non_baseline_member_due(tmp_path):
    c = conn(tmp_path)
    select.upsert_mrs(c, [gl(A)], 0.0, mine=True)
    select.baseline(c, 0.0)
    select.upsert_mrs(c, [gl(B)], 100.0, mine=True)
    assert select.due_sets(c, [[A, B]], 800) == [set_key([A, B])]


def test_running_set_not_due_again(tmp_path):
    c = conn(tmp_path)
    select.upsert_mrs(c, [gl(A, "H2")], 0.0, mine=True)
    add_set(c, [A], {A: "H1"}, status="running")
    assert select.due_sets(c, [[A]], 5000) == []


def test_closed_mr_skips_queued_review(tmp_path):
    c = conn(tmp_path)
    select.upsert_mrs(c, [gl(A), gl(B)], 0.0, mine=True)
    add_set(c, [A], {A: "H1"}, status="queued")
    select.mark_closed(c, {B})
    assert c.execute("SELECT state FROM mrs WHERE iid=1").fetchone()[0] == "closed"
    assert c.execute("SELECT state FROM mrs WHERE iid=2").fetchone()[0] == "opened"
    assert c.execute("SELECT status FROM reviews").fetchone()[0] == "skipped-closed"
    assert db.get_state(c, "mine_at:" + A) is None


def disc(note_id, created, author=4242, extra=()):
    first = {"id": note_id, "author": {"id": author}, "created_at": created}
    return {"notes": [first, *extra]}


def iso(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat().replace("+00:00", "Z")


def test_hand_review_note_detected():
    assert select.hand_reviewed_at_head([disc(5, iso(2000))], 1000.0, set())


def test_job_note_not_counted_as_hand_review():
    assert not select.hand_reviewed_at_head([disc(5, iso(2000))], 1000.0, {5})


def test_job_summary_note_not_counted(tmp_path):
    c = conn(tmp_path)
    add_set(c, [A], {A: "H1"}, status="done")
    c.execute("UPDATE reviews SET summary_note_ids_json = '[7]'")
    known = {n for r in c.execute("SELECT summary_note_ids_json FROM reviews") for n in json.loads(r[0])}
    assert known == {7}
    assert not select.hand_reviewed_at_head([disc(7, iso(2000))], 1000.0, known)


def test_reply_in_thread_not_counted():
    d = disc(1, iso(500), author=42, extra=[{"id": 9, "author": {"id": 4242}, "created_at": iso(2000)}])
    assert not select.hand_reviewed_at_head([d], 1000.0, set())


def test_system_note_by_me_is_not_a_hand_review():
    """GitLab writes "approved this merge request" as a system note authored by the approver."""
    d = {"individual_note": True, "notes": [{"id": 5, "system": True, "body": "approved this merge request",
                                             "author": {"id": 4242}, "created_at": iso(2000)}]}
    assert not select.hand_reviewed_at_head([d], 1000.0, set())


def test_other_author_and_before_head_not_counted():
    assert not select.hand_reviewed_at_head([disc(5, iso(2000), author=3)], 1000.0, set())
    assert not select.hand_reviewed_at_head([disc(5, iso(900))], 1000.0, set())


def test_old_commit_date_pushed_late_still_detected():
    # commit authored a day earlier, pushed (head_seen_at) late; note created after the push
    head_seen_at = 100_000.0
    assert select.hand_reviewed_at_head([disc(5, iso(head_seen_at + 60))], head_seen_at, set())


def test_new_key_all_baseline_with_push_is_due(tmp_path):
    c = conn(tmp_path)
    select.upsert_mrs(c, [gl(A), gl("x/y!3")], 0.0, mine=True)
    select.baseline(c, 0.0)
    c.execute("DELETE FROM sets")
    c.commit()
    assert select.due_sets(c, [[A, "x/y!3"]], 5000) == []
    select.upsert_mrs(c, [gl(A, "H2"), gl("x/y!3")], 6000.0, mine=True)
    assert select.due_sets(c, [[A, "x/y!3"]], 7000) == [set_key([A, "x/y!3"])]


def test_set_with_closed_member_not_due(tmp_path):
    c = conn(tmp_path)
    select.upsert_mrs(c, [gl(A), gl(B)], 0.0, mine=True)
    select.mark_closed(c, {A})
    assert select.due_sets(c, [[A, B]], 5000) == []


def test_queued_set_not_due_again(tmp_path):
    c = conn(tmp_path)
    select.upsert_mrs(c, [gl(A, "H2")], 0.0, mine=True)
    add_set(c, [A], {A: "H1"}, status="queued")
    assert select.due_sets(c, [[A]], 5000) == []


def test_null_head_seen_at_filled_and_never_crashes(tmp_path):
    c = conn(tmp_path)
    c.execute("INSERT INTO mrs(project, iid, head_sha, state, is_mine_reviewer) VALUES ('acme/pricing', 1, 'H1', "
              "'opened', 1)")
    c.commit()
    assert select.due_sets(c, [[A]], 5000) == []  # NULL counts as just seen: not settled, no TypeError
    select.upsert_mrs(c, [gl(A)], 100.0, mine=True)
    assert float(c.execute("SELECT head_seen_at FROM mrs").fetchone()[0]) == 100.0
    select.upsert_mrs(c, [gl(A)], 900.0, mine=True)  # unchanged head keeps the first value
    assert float(c.execute("SELECT head_seen_at FROM mrs").fetchone()[0]) == 100.0


# ---- C2: a failed or stalled review waits for a new push or Retry; due order is oldest first ----

def add_review(c, key, heads, status, retry=None):
    sid = c.execute("SELECT id FROM sets WHERE key=?", (key,)).fetchone()["id"]
    c.execute("INSERT INTO reviews(set_id, kind, status, heads_json, retry_requested_at) VALUES (?, 'auto', ?, ?, ?)",
              (sid, status, json.dumps(heads), retry))
    c.commit()


def test_failed_review_not_due_again_at_same_heads(tmp_path):
    c = conn(tmp_path)
    select.upsert_mrs(c, [gl(A, "H2")], 0.0, mine=True)
    key = add_set(c, [A], {A: "H1"})
    add_review(c, key, {A: "H2"}, "failed")
    assert select.due_sets(c, [[A]], 5000) == []


def test_failed_review_due_after_new_push(tmp_path):
    c = conn(tmp_path)
    select.upsert_mrs(c, [gl(A, "H2")], 0.0, mine=True)
    key = add_set(c, [A], {A: "H1"})
    add_review(c, key, {A: "H2"}, "failed")
    select.upsert_mrs(c, [gl(A, "H3")], 1000.0, mine=True)
    assert select.due_sets(c, [[A]], 1000 + 600) == [key]


def test_stalled_review_waits_for_retry(tmp_path):
    c = conn(tmp_path)
    select.upsert_mrs(c, [gl(A, "H2")], 0.0, mine=True)
    key = add_set(c, [A], {A: "H1"})
    add_review(c, key, {A: "H2"}, "stalled")
    assert select.due_sets(c, [[A]], 5000) == []
    # an older failure at other heads does not matter; the latest review at the current heads decides
    add_review(c, key, {A: "H0"}, "done")
    assert select.due_sets(c, [[A]], 5000) == []


def test_retry_makes_failed_set_due(tmp_path):
    from mergewise.legacy import service

    c = conn(tmp_path)
    select.upsert_mrs(c, [gl(A, "H2")], 0.0, mine=True)
    key = add_set(c, [A], {A: "H2"})
    add_review(c, key, {A: "H2"}, "failed")
    rid = c.execute("SELECT max(id) FROM reviews").fetchone()[0]
    assert select.due_sets(c, [[A]], 5000) == []
    assert service.api_retry(c, {"review_id": rid}) == (200, {"ok": True})
    assert select.due_sets(c, [[A]], 5000) == [key]
    # the retried review fails again at the same heads: waits again
    add_review(c, key, {A: "H2"}, "failed")
    assert select.due_sets(c, [[A]], 5000) == []


def test_skipped_head_moved_is_due_after_settle(tmp_path):
    c = conn(tmp_path)
    select.upsert_mrs(c, [gl(A, "H1")], 0.0, mine=True)
    key = add_set(c, [A], {})
    add_review(c, key, {A: "H1"}, "skipped-head-moved")
    select.upsert_mrs(c, [gl(A, "H2")], 1000.0, mine=True)
    assert select.due_sets(c, [[A]], 1500) == []
    assert select.due_sets(c, [[A]], 1600) == [key]


def test_due_order_oldest_first(tmp_path):
    c = conn(tmp_path)
    X, Y, Z = "g/x!1", "g/y!2", "g/z!3"
    select.upsert_mrs(c, [gl(Y)], 0.0, mine=True)     # busy MR, but first seen early ...
    select.upsert_mrs(c, [gl(Z)], 100.0, mine=True)
    select.upsert_mrs(c, [gl(X)], 200.0, mine=True)
    select.upsert_mrs(c, [gl(Y, "H2")], 300.0, mine=True)  # ... and pushed again: now the newest
    assert select.due_sets(c, [[X], [Y], [Z]], 5000) == [Z, X, Y]


def test_push_time_takes_the_latest_push_of_the_head():
    vs = [{"head_commit_sha": "A", "created_at": iso(3000)},  # force-pushed back to A
          {"head_commit_sha": "B", "created_at": iso(2000)},
          {"head_commit_sha": "A", "created_at": iso(1000)},
          {"head_commit_sha": "A", "created_at": "not a date"}, "junk", {"head_commit_sha": "A"}]
    assert select.push_time(vs, "A") == 3000.0
    assert select.push_time(vs, "C") is None
    assert select.push_time(None, "A") is None
