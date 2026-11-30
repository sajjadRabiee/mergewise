"""Record (post a finished review), approve, retry and undo, on fakes."""
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from mergewise.application.ports.code_host import HostError, Note, Thread, TokenExpired
from mergewise.application.ports.reviewer_agent import MemberResult, ResultComment, ReviewResult
from mergewise.application.testing import fakes
from mergewise.application.use_cases.errors import Conflict, NotFound
from mergewise.application.use_cases.poll_review_requests import PollReviewRequests, request_review_now
from mergewise.application.use_cases.record_review import RecordReview, has_secret
from mergewise.domain.change_request import ChangeRef, ChangeRequest
from mergewise.domain.connection import Connection, RepoScope
from mergewise.domain.finding import Confidence, FindingKind, Outcome, Severity
from mergewise.domain.review import Review, ReviewStatus, Verdict
from mergewise.domain.review_set import set_key

T0 = datetime(2026, 11, 30, 10, tzinfo=UTC)
A, B = ChangeRef("gl-1", "acme/api", 1), ChangeRef("gl-1", "acme/web", 2)
READ, WRITE = "tok-read-Abc123XyZ", "tok-write-Qrs456TuV"


def cr(ref, head):
    return ChangeRequest(ref, "t", "bob", f"https://x/{ref.key}", "opened", False, "b", "main", "", head, ref == A)


def comment(line=3, body="No backoff here.", severity=Severity.MAJOR, path="src/a.py", old_line=None):
    return ResultComment(path, line, old_line, severity, Confidence.HIGH, FindingKind.FINDING, body, "retry", "logic")


class World:
    def __init__(self, write=True):
        self.stores = fakes.InMemoryStores()
        self.secrets = fakes.InMemorySecretStore()
        self.clock = fakes.FixedClock(T0)
        self.host = fakes.FakeCodeHost(change_requests={A: cr(A, "H1"), B: cr(B, "H2")})
        self.stores.connections.add(Connection("gl-1", "gitlab", "https://gitlab.example.com", "Work", "alice",
                                               RepoScope("all"), T0, None, None))
        self.secrets.put("gl-1", "read", READ)
        if write:
            self.secrets.put("gl-1", "write", WRITE)
        self.built = []

        def hosts(connection, token):
            self.built.append(token)
            return self.host

        for ref in (A, B):
            self.stores.change_requests.upsert(self.host.change_requests[ref], T0)
        self.stores.settings.set("baseline_done:gl-1", "1")
        self.hosts = hosts
        self.record = RecordReview(self.stores, self.secrets, hosts, self.clock)
        self.rid = self.stores.reviews.add(Review(None, "auto", ReviewStatus.RUNNING, {A: "H1", B: "H2"}, T0,
                                                  mine_refs=(A,)))

    def review(self):
        return self.stores.reviews.get(self.rid)

    def result(self, a=None, b=None, error=None, verdict=Verdict.NEEDS_CHANGES, a_head="H1", b_head="H2"):
        members = [MemberResult(A, a, "Summary for api.", head_sha=a_head) if a is not None
                   else MemberResult(A, None, head_sha=a_head),
                   MemberResult(B, b, "", head_sha=b_head) if b is not None else MemberResult(B, None, head_sha=b_head)]
        return ReviewResult(self.rid, verdict, members, error=error)

    def heads(self):
        return {r: self.stores.change_requests.get(r).last_reviewed_head for r in (A, B)}


# ---------- posting ----------

def test_posts_payload_for_mine_member_and_records_everything():
    w = World()
    report = w.record.record(w.rid, w.result(a=[comment()]))
    assert [p[0] for p in w.host.posted] == ["inline", "summary"]
    _, ref, at, body = w.host.posted[0]
    assert ref == A and (at.path, at.line, at.side, at.head_sha, at.base_sha, at.start_sha) == \
        ("src/a.py", 3, "new", "H1", "B", "S") and body == "No backoff here."
    r = w.review()
    assert r.status == ReviewStatus.DONE and r.verdict == Verdict.NEEDS_CHANGES and r.posted_at == T0
    assert r.finished_at == T0 and r.summary_note_ids == ("2",) and not r.nothing_landed
    [c] = w.stores.comments.for_review(w.rid)
    assert (c.ref, c.note_id, c.thread_id, c.path, c.line, c.severity, c.rule, c.posted_head) == \
        (A, "1", "t1", "src/a.py", 3, "major", "retry", "H1")
    assert c.outcome == Outcome.OPEN and c.posted_at == T0
    assert w.heads() == {A: "H1", B: "H2"}
    assert w.stores.reviews.set_heads(set_key([A, B])) == {A: "H1", B: "H2"}
    assert report.posted == 2 and report.status == ReviewStatus.DONE
    assert w.built == [WRITE]  # posting uses the write token only


def test_old_line_comment_anchors_on_the_old_side():
    w = World()
    w.record.record(w.rid, w.result(a=[comment(line=None, old_line=9)]))
    at = w.host.posted[0][2]
    assert (at.line, at.side) == (9, "old")


def test_empty_payload_posts_nothing_but_records_heads():
    w = World()
    w.record.record(w.rid, replace(w.result(a=[]), members=[MemberResult(A, [], "", head_sha="H1"),
                                                         MemberResult(B, None, head_sha="H2")]))
    assert w.host.posted == [] and w.review().status == ReviewStatus.DONE and w.heads() == {A: "H1", B: "H2"}


def test_inline_failure_falls_back_to_a_file_level_note():
    w = World()
    w.host.fail["post_inline"] = HostError(400, "line not in diff")
    w.record.record(w.rid, w.result(a=[comment(), comment(line=None, path="src/b.py", body="File note.")]))
    kinds = [p[0] for p in w.host.posted]
    assert kinds == ["summary", "summary"]  # the fallback note, then the summary
    fallback = w.host.posted[0][2]
    assert "src/a.py:3" in fallback and "src/b.py" in fallback and "File note." in fallback
    r = w.review()
    assert r.status == ReviewStatus.DONE and set(r.summary_note_ids) == {"1", "2"}
    assert {c.note_id for c in w.stores.comments.for_review(w.rid)} == {"1"}


def test_requires_a_running_unposted_auto_review():
    w = World()
    w.stores.reviews.update(replace(w.review(), status=ReviewStatus.STALLED))
    with pytest.raises(Conflict):
        w.record.record(w.rid, w.result(a=[comment()]))
    with pytest.raises(NotFound):
        w.record.record(999, w.result(a=[comment()]))
    assert w.host.posted == []


def test_refuses_duplicate_and_unknown_refs():
    w = World()
    dup = replace(w.result(a=[comment()]), members=[MemberResult(A, [], "", "H1"), MemberResult(A, [], "", "H1")])
    w.record.record(w.rid, dup)
    assert w.review().status == ReviewStatus.FAILED and w.review().error.startswith("duplicate-ref")
    w2 = World()
    other = replace(w2.result(), members=[MemberResult(ChangeRef("gl-1", "acme/x", 9), None)])
    w2.record.record(w2.rid, other)
    assert w2.review().error.startswith("unknown-ref") and w2.host.posted == []


def test_refuses_member_i_do_not_review_and_advances_heads():
    w = World()
    w.record.record(w.rid, w.result(a=[comment()], b=[comment()]))
    r = w.review()
    assert r.status == ReviewStatus.FAILED and r.error.startswith("not-mine") and B.key in r.error
    assert w.host.posted == [] and w.heads() == {A: "H1", B: "H2"}  # not re-reviewed every tick


def test_refuses_a_head_the_review_did_not_start_at():
    w = World()
    w.record.record(w.rid, w.result(a=[comment()], a_head="H0"))
    assert w.review().error.startswith("head-mismatch") and w.host.posted == [] and w.heads()[A] is None


def test_head_moved_on_the_host_posts_nothing():
    w = World()
    w.host.change_requests[A] = cr(A, "H9")
    w.record.record(w.rid, w.result(a=[comment()]))
    r = w.review()
    assert r.status == ReviewStatus.SKIPPED_HEAD_MOVED and w.host.posted == [] and w.heads()[A] is None


def test_closed_change_request_posts_nothing():
    w = World()
    w.host.change_requests[A] = replace(cr(A, "H1"), state="merged")
    w.record.record(w.rid, w.result(a=[comment()]))
    assert w.review().status == ReviewStatus.SKIPPED_CLOSED and w.host.posted == []


@pytest.mark.parametrize("body", [f"token is {WRITE}", f"see {READ}", "glpat-abcdefghijklmnopqrstuvwxyz",
                                  "-----BEGIN PRIVATE KEY-----", "aB3dE5fG7hJ9kL1mN3pQ5rS7tU9vW1xY3zA5bC7dE9"])
def test_refuses_secret_in_payload_and_advances_heads(body):
    w = World()
    w.record.record(w.rid, w.result(a=[comment(body=body)]))
    r = w.review()
    assert r.status == ReviewStatus.FAILED and r.error == "secret-in-payload" and w.host.posted == []
    assert w.heads()[A] == "H1" and body not in str(r)


def test_secret_scan_allows_shas_and_identifiers():
    assert not has_secret("commit 9f2c1ab0aa9f2c1ab0aa9f2c1ab0aa9f2c1ab0aa0011 changed get_user_by_id_and_tenant", [])
    assert not has_secret("snake_case_identifier_that_is_quite_long_but_not_random", [])


def test_result_error_fails_without_posting_or_advancing():
    w = World()
    w.record.record(w.rid, w.result(a=[comment()], error="sha-mismatch"))
    r = w.review()
    assert r.status == ReviewStatus.FAILED and r.error == "sha-mismatch" and w.host.posted == []
    assert w.heads() == {A: None, B: None}


def test_no_write_token_stores_the_review_posts_nothing():
    w = World(write=False)
    w.record.record(w.rid, w.result(a=[comment()]))
    r = w.review()
    assert r.status == ReviewStatus.DONE and r.nothing_landed and w.host.posted == [] and w.built == []
    [c] = w.stores.comments.for_review(w.rid)
    assert c.posted_at is None and c.note_id is None
    assert w.heads() == {A: "H1", B: "H2"}


def test_post_401_fails_restores_heads_and_pauses():
    w = World()
    w.host.fail["post_inline"] = TokenExpired("gl-1")
    w.host.fail["post_summary"] = TokenExpired("gl-1")
    w.record.record(w.rid, w.result(a=[comment()]))
    r = w.review()
    assert r.status == ReviewStatus.FAILED and r.error == "write-token" and r.nothing_landed
    assert w.heads() == {A: None, B: None} and w.stores.settings.get("paused_reason:gl-1") == "write-token"


def test_fetch_401_with_write_token_is_write_token():
    w = World()
    w.host.fail["get_change_request"] = TokenExpired("gl-1")
    w.record.record(w.rid, w.result(a=[comment()]))
    assert w.review().error == "write-token" and w.stores.settings.get("paused_reason:gl-1") == "write-token"


def test_partial_post_failure_keeps_heads_and_never_reposts():
    w = World()
    w.host.fail["post_summary"] = HostError(500, "boom")
    w.record.record(w.rid, w.result(a=[comment()]))
    r = w.review()
    assert r.status == ReviewStatus.FAILED and r.error.startswith("post-failed") and not r.nothing_landed
    assert w.heads()[A] == "H1" and r.posted_at == T0
    with pytest.raises(Conflict):
        w.record.record(w.rid, w.result(a=[comment()]))


def thread(note_id="n9", author_id="1", at=None, system=False, replies=()):
    notes = (Note(note_id, "alice", author_id, "x", at or T0 + timedelta(minutes=1), system),) + tuple(replies)
    return Thread(f"d-{note_id}", notes)


def test_refuses_when_hand_reviewed_during_the_run():
    w = World()
    w.host.threads = {A: [thread()]}
    w.record.record(w.rid, w.result(a=[comment()]))
    r = w.review()
    assert r.error == "hand-reviewed" and w.host.posted == [] and w.heads()[A] == "H1"


@pytest.mark.parametrize("t", [thread(system=True), thread(author_id="7"), thread(at=T0 - timedelta(days=1))])
def test_system_foreign_or_old_threads_do_not_block(t):
    w = World()
    w.host.threads = {A: [t]}
    w.record.record(w.rid, w.result(a=[comment()]))
    assert w.review().status == ReviewStatus.DONE


def test_own_auto_notes_do_not_block():
    w = World()
    old = w.stores.reviews.add(Review(None, "auto", ReviewStatus.DONE, {A: "H0"}, T0, summary_note_ids=("n9",)))
    assert old
    w.host.threads = {A: [thread()]}
    w.record.record(w.rid, w.result(a=[comment()]))
    assert w.review().status == ReviewStatus.DONE


# ---------- retry ----------

def failed_world(**kw):
    w = World()
    w.stores.reviews.update(replace(w.review(), status=ReviewStatus.FAILED, finished_at=T0, **kw))
    return w


def test_retry_reopens_the_set_at_its_heads():
    w = failed_world()
    w.stores.change_requests.set_last_reviewed_head(A, "H1")
    w.record.retry(w.rid)
    r = w.review()
    assert r.retry_requested_at == T0 and w.heads() == {A: None, B: None}
    assert w.stores.reviews.set_heads(set_key([A, B])) == {}


@pytest.mark.parametrize("kw,why", [({"posted_at": T0}, "posting-started"),
                                    ({"error": "hand-reviewed"}, "hand-reviewed")])
def test_retry_refusals(kw, why):
    w = failed_world(**kw)
    with pytest.raises(Conflict) as e:
        w.record.retry(w.rid)
    assert why in str(e.value)


def test_nothing_landed_failure_can_be_retried():
    w = failed_world(posted_at=T0, nothing_landed=True)
    w.record.retry(w.rid)
    assert w.review().retry_requested_at == T0


def test_retry_of_a_done_review_is_refused():
    w = World()
    w.stores.reviews.update(replace(w.review(), status=ReviewStatus.DONE))
    with pytest.raises(Conflict):
        w.record.retry(w.rid)


# ---------- approve ----------

def done_world(severity=Severity.MINOR):
    w = World()
    w.record.record(w.rid, w.result(a=[comment(severity=severity)]))
    w.host.posted.clear()
    return w


def test_approve_after_a_clean_done_review():
    w = done_world()
    w.record.approve(A)
    assert w.host.posted == [("approve", A)]


def test_approve_refused_after_a_blocker_or_major():
    w = done_world(Severity.MAJOR)
    with pytest.raises(Conflict):
        w.record.approve(A)
    assert w.host.posted == []


def test_approve_needs_a_done_review_and_a_write_token():
    w = World()
    with pytest.raises(Conflict):
        w.record.approve(A)
    w2 = done_world()
    w2.secrets.delete("gl-1", "write")
    with pytest.raises(Conflict) as e:
        w2.record.approve(A)
    assert e.value.code == "no-write-token"


# ---------- undo ----------

def test_undo_deletes_unreplied_notes_and_keeps_replied_ones():
    w = done_world()  # inline note "1" in thread "t1", summary note "2" in thread "t2"
    reply = Note("r1", "bob", "7", "Fixed, thanks.", T0 + timedelta(hours=1))
    w.host.threads = {A: [Thread("t1", (Note("1", "alice", "1", "x", T0), reply)),
                          Thread("t2", (Note("2", "alice", "1", "summary", T0),))]}
    out = w.record.undo(w.rid)
    assert out.deleted == 1 and out.kept_with_replies == ["1"]
    assert ("delete", A, "2") in w.host.posted and ("delete", A, "1") not in w.host.posted
    assert [c.note_id for c in w.stores.comments.for_review(w.rid)] == ["1"]
    r = w.review()
    assert r.status == ReviewStatus.UNDONE and r.summary_note_ids == ()
    assert w.heads()[A] == "H1"


def test_undo_my_own_reply_does_not_keep_a_note():
    w = done_world()
    mine = Note("r2", "alice", "1", "Also here.", T0 + timedelta(hours=1))
    w.host.threads = {A: [Thread("t1", (Note("1", "alice", "1", "x", T0), mine))]}
    assert w.record.undo(w.rid).kept_with_replies == []


def test_undo_needs_the_write_token():
    w = done_world()
    w.secrets.delete("gl-1", "write")
    with pytest.raises(Conflict) as e:
        w.record.undo(w.rid)
    assert e.value.code == "no-write-token" and w.review().status == ReviewStatus.DONE


def test_undo_only_a_done_review():
    w = World()
    with pytest.raises(Conflict):
        w.record.undo(w.rid)


def poll(w):
    return PollReviewRequests(w.stores, w.secrets, w.hosts, w.clock, settle_s=lambda: 0,
                              ticket_key_regex=r"[A-Z]+-\d+", starter=w.start)


def with_starter(w):
    w.started = []

    def start(refs, mine, now):
        if w.stores.reviews.active() is not None:
            from mergewise.application.use_cases.errors import Busy
            raise Busy()
        w.started.append(refs)
        return w.stores.reviews.add(Review(None, "auto", ReviewStatus.RUNNING,
                                           {r: w.stores.change_requests.get(r).cr.head_sha for r in refs}, now))
    w.start = start
    w.host.review_requests = [cr(A, "H1")]
    w.host.branches = {("acme/web", "b"): [cr(B, "H2")]}  # same branch: one set, as when it was reviewed
    return w


def test_undone_review_is_not_reviewed_again_on_the_next_tick():
    w = with_starter(done_world())
    w.host.threads = {}
    w.record.undo(w.rid)
    w.clock.advance(minutes=30)
    report = poll(w).poll()
    assert report.started is None and w.started == []


def test_review_now_still_works_after_undo():
    w = with_starter(done_world())
    w.host.threads = {}
    w.record.undo(w.rid)
    w.clock.advance(minutes=30)
    request_review_now(w.stores.settings, A, "H1", w.clock.now())
    report = poll(w).poll()
    assert report.started is not None and w.started and A in w.started[0]


def test_refuted_and_facts_are_kept_for_learning():
    w = World()
    result = replace(w.result(a=[comment()]), raw={
        "refuted": [{"ref": A.key, "rule": "n-plus-one", "file": "a.py", "line": 3, "refutation": "loop reads a cache"}],
        "facts": [{"ref": A.key, "text": "the export table has 2M rows"}, "not an object"]})
    w.record.record(w.rid, result)
    kinds = [(e.type, e.payload.get("review_id"), e.payload.get("ref")) for e in
             w.stores.events.unattached(("refuted", "fact"))]
    assert kinds == [("refuted", w.rid, A.key), ("fact", w.rid, A.key)]


def test_secret_refusal_keeps_no_model_notes():
    w = World()
    w.record.record(w.rid, replace(w.result(a=[comment(body=f"x {WRITE}")]),
                                   raw={"facts": [{"ref": A.key, "text": "t"}]}))
    assert w.stores.events.unattached(("fact",)) == []


def test_a_401_part_way_keeps_exact_records_and_retry_never_reposts():
    w = World()
    w.host.fail["post_summary"] = TokenExpired("gl-1")  # the inline comment lands, then the token dies
    w.record.record(w.rid, w.result(a=[comment()]))
    r = w.review()
    assert [p[0] for p in w.host.posted] == ["inline"]
    assert r.status == ReviewStatus.FAILED and r.error == "write-token" and not r.nothing_landed
    [c] = w.stores.comments.for_review(w.rid)
    assert c.note_id == "1" and c.posted_at == T0
    assert w.heads()[A] == "H1"  # something landed: counted as reviewed
    with pytest.raises(Conflict) as e:
        w.record.retry(w.rid)
    assert "posting-started" in str(e.value)


def test_post_payload_reports_a_partial_outcome_on_401():
    from mergewise.application.ports.code_host import DiffRefs
    from mergewise.application.use_cases.record_review import post_payload

    host = fakes.FakeCodeHost(fail={"post_summary": TokenExpired("gl-1")})
    out = post_payload(host, A, DiffRefs("B", "S", "H1"), [comment()], "Summary")
    assert out.token_expired and len(out.inline) == 1 and out.landed == 1


def test_approve_refuses_when_the_head_moved_since_the_review():
    w = done_world()
    w.host.change_requests[A] = cr(A, "H9-unreviewed")
    with pytest.raises(Conflict) as e:
        w.record.approve(A)
    assert e.value.code == "head-moved" and w.host.posted == []


def test_approve_pins_the_reviewed_head_at_the_host():
    w = done_world()
    w.record.approve(A)
    assert w.host.approved_heads == {A: "H1"}


def test_a_member_left_out_of_the_result_is_never_counted_as_reviewed():
    w = World()
    only_a = replace(w.result(a=[comment()]), members=[MemberResult(A, [comment()], "S", head_sha="H1")])
    w.record.record(w.rid, only_a)
    r = w.review()
    assert r.status == ReviewStatus.FAILED and r.error == f"invalid-result: missing member {B.key}"
    assert w.host.posted == [] and w.heads() == {A: None, B: None}


SECRETISH = "glpat-abcdefghijklmnopqrstuvwxyz"


def test_a_secret_in_the_reviewers_error_is_never_stored():
    w = World()
    w.record.record(w.rid, w.result(a=[comment()], error=f"401 using {SECRETISH}"))
    assert SECRETISH not in (w.review().error or "") and "redacted" in w.review().error


def test_secrets_in_facts_and_refuted_are_never_stored():
    w = World()
    raw = {"facts": [{"ref": A.key, "text": f"token {READ} found"}, {"ref": A.key, "text": "plain fact"}],
           "refuted": [{"ref": A.key, "rule": "r", "refutation": SECRETISH}]}
    w.record.record(w.rid, replace(w.result(a=[comment()]), raw=raw))
    stored = str([e.payload for e in w.stores.events.unattached(("fact", "refuted"))])
    assert READ not in stored and SECRETISH not in stored and "plain fact" in stored


def test_a_write_token_failure_pauses_only_its_connection():
    w = World()
    w.host.fail["post_inline"] = TokenExpired("gl-1")
    w.record.record(w.rid, w.result(a=[comment()]))
    assert w.stores.settings.get("paused_reason:gl-1") == "write-token"
    assert w.stores.settings.get("paused_reason") is None
