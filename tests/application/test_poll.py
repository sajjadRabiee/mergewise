"""One review tick, on fakes."""
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from mergewise.application.ports.code_host import HostError, Note, Thread, TokenExpired
from mergewise.application.testing import fakes
from mergewise.application.use_cases.errors import Busy
from mergewise.application.use_cases.poll_review_requests import PollReviewRequests, request_review_now
from mergewise.domain.change_request import ChangeRef, ChangeRequest
from mergewise.domain.connection import Connection, RepoScope
from mergewise.domain.review import Review, ReviewStatus
from mergewise.domain.review_set import set_key

T0 = datetime(2026, 11, 30, 10, tzinfo=UTC)
SETTLE = 600
A = ChangeRef("gl-1", "acme/api", 1)
B = ChangeRef("gl-1", "acme/web", 2)
C = ChangeRef("gl-1", "acme/cli", 3)
RX = r"(?<![A-Za-z0-9])[A-Z][A-Z0-9]+-\d+(?![A-Za-z0-9])"


def cr(ref, head="H1", branch=None, mine=True, draft=False, author="bob", state="opened", desc=""):
    return ChangeRequest(ref, f"title {ref.number}", author, f"https://x/{ref.key}", state, draft,
                         branch or f"b{ref.number}", "main", desc, head, mine)


class Starter:
    def __init__(self, stores):
        self.stores = stores
        self.calls = []
        self.busy = False
        self.fail = None

    def __call__(self, refs, mine_refs, now):
        if self.busy or self.stores.reviews.active() is not None:
            raise Busy("a review is running")
        if self.fail:
            raise self.fail
        heads = {r: self.stores.change_requests.get(r).cr.head_sha for r in refs}
        rid = self.stores.reviews.add(Review(None, "auto", ReviewStatus.RUNNING, heads, now, mine_refs=tuple(mine_refs)))
        self.calls.append((list(refs), tuple(mine_refs)))
        return rid


class World:
    def __init__(self, *hosts):
        self.stores = fakes.InMemoryStores()
        self.secrets = fakes.InMemorySecretStore()
        self.clock = fakes.FixedClock(T0)
        self.hosts = {}
        for i, h in enumerate(hosts or [fakes.FakeCodeHost()]):
            cid = ["gl-1", "gh-2", "gl-3"][i]
            self.stores.connections.add(Connection(cid, "gitlab" if cid.startswith("gl") else "github",
                                                   "https://gitlab.example.com", cid, "alice", RepoScope("all"), T0,
                                                   None, None))
            self.secrets.put(cid, "read", f"tok-{cid}")
            self.hosts[cid] = h
        self.start = Starter(self.stores)
        self.poll = PollReviewRequests(self.stores, self.secrets, lambda c, tok: self.hosts[c.id], self.clock,
                                       settle_s=lambda: SETTLE, ticket_key_regex=RX, starter=self.start)

    @property
    def host(self):
        return self.hosts["gl-1"]

    def tick(self, advance=None):
        if advance is not None:
            self.clock.advance(seconds=advance)
        return self.poll.poll()

    def tracked(self, ref):
        return self.stores.change_requests.get(ref)


def live(*crs, **kw):
    """A world whose first tick (the baseline) has run with nothing open; `crs` then appear."""
    w = World(fakes.FakeCodeHost(**kw))
    w.tick()
    w.host.review_requests = list(crs)
    return w


def settled(w):
    """First sighting now, then one settle window later."""
    w.tick()
    return w.tick(advance=SETTLE)


# ---------- baseline ----------

def test_first_tick_baselines_and_starts_nothing():
    w = World(fakes.FakeCodeHost(review_requests=[cr(A)]))
    report = w.tick()
    assert report.started is None and report.seen == 1
    t = w.tracked(A)
    assert t.last_reviewed_head == "H1" and t.baseline
    report = w.tick(advance=SETTLE * 2)
    assert report.started is None and report.due == []  # baselined: not due


def test_baselined_change_request_is_due_after_a_new_push():
    w = World(fakes.FakeCodeHost(review_requests=[cr(A)]))
    w.tick()
    w.host.review_requests = [cr(A, head="H2")]
    w.tick()
    assert w.tick(advance=SETTLE).started == set_key([A])


def test_each_connection_baselines_on_its_own_first_poll():
    w = World(fakes.FakeCodeHost(), fakes.FakeCodeHost())
    w.tick()
    G = ChangeRef("gh-2", "acme/api", 1)
    w.hosts["gl-1"].review_requests = [cr(A)]
    w.hosts["gh-2"].review_requests = [cr(G)]
    w.tick(advance=SETTLE)
    assert not w.tracked(A).baseline and not w.tracked(G).baseline


# ---------- settle ----------

def test_settle_window_then_due():
    w = live(cr(A))
    assert w.tick().started is None
    assert w.tick(advance=SETTLE - 1).started is None
    report = w.tick(advance=1)
    assert report.started == set_key([A]) and w.start.calls == [([A], (A,))]


def test_settle_uses_push_time_of_current_head_capped_at_now():
    w = live(cr(A), pushed={(A, "H1"): T0 - timedelta(seconds=SETTLE)})
    assert w.tick().started == set_key([A])
    w2 = live(cr(A), pushed={(A, "H1"): T0 + timedelta(days=1)})
    w2.tick()
    assert w2.tracked(A).head_seen_at == T0


def test_settle_falls_back_to_now_when_push_time_fails():
    w = live(cr(A), fail={"pushed_at": HostError(502)})
    w.host.fail = {}
    w.host.fail["pushed_at"] = HostError(502)
    w.tick()
    assert w.tracked(A).head_seen_at == T0


def test_unchanged_head_makes_no_push_time_call():
    w = live(cr(A))
    w.tick()
    calls = w.host.calls.count("pushed_at")
    w.tick(advance=10)
    assert w.host.calls.count("pushed_at") == calls


def test_new_head_restarts_the_settle_window():
    w = live(cr(A))
    w.tick()
    w.host.review_requests = [cr(A, head="H2")]
    assert w.tick(advance=SETTLE - 5).started is None
    assert w.tick(advance=SETTLE - 5).started is None
    assert w.tick(advance=10).started == set_key([A])


# ---------- what is reviewed ----------

def test_excludes_draft_but_not_own():
    w = live(cr(A, draft=True), cr(B, author="alice"))
    report = settled(w)
    assert report.started == set_key([B]) and w.tracked(A) is None


def test_own_mr_is_reviewed():
    w = live(cr(A, author="alice"))
    assert settled(w).started == set_key([A])


def test_only_one_set_started_per_tick():
    w = live(cr(A), cr(B))
    report = settled(w)
    assert len(w.start.calls) == 1 and len(report.due) == 2


def test_closed_change_request_dropped():
    w = live(cr(A), cr(B))
    w.tick()
    w.host.review_requests = [cr(B)]
    report = w.tick(advance=SETTLE)
    assert w.tracked(A).cr.state == "closed" and report.due == [[B]]


def test_same_repo_number_on_two_connections_are_separate():
    gl, gh = fakes.FakeCodeHost(), fakes.FakeCodeHost()
    w = World(gl, gh)
    w.tick()
    G = ChangeRef("gh-2", "acme/api", 1)
    gl.review_requests, gh.review_requests = [cr(A, branch="same")], [cr(G, branch="same")]
    report = settled(w)
    assert sorted(map(sorted, report.due)) == [[G], [A]] and w.tracked(A) != w.tracked(G)


# ---------- cross-repo sets ----------

def test_expands_set_with_non_reviewer_member_found_by_branch():
    w = live(cr(A, branch="ABC-1-x"), branches={("acme/web", "ABC-1-x"): [cr(B, branch="ABC-1-x", mine=True)]})
    w.stores.change_requests.upsert(replace(cr(B), state="opened"), T0 - timedelta(days=1))  # acme/web is known
    report = settled(w)
    assert report.started == set_key([A, B])
    assert w.start.calls[-1] == ([A, B], (A,)) and not w.tracked(B).cr.i_am_reviewer


def test_expansion_searches_open_and_recently_active_repos_only():
    w = live(cr(A, branch="feat"))
    w.stores.change_requests.upsert(cr(B), T0 - timedelta(days=3))
    w.stores.change_requests.upsert(cr(C), T0 - timedelta(days=60))
    w.stores.change_requests.mark_closed("gl-1", set())
    w.tick()
    searched = sorted(r for r, _ in w.host.searched)
    assert searched == ["acme/web"]


def test_linked_change_request_joins_the_set():
    w = live(cr(A), links={A: {B}}, change_requests={B: cr(B, mine=False)})
    assert settled(w).started == set_key([A, B])


def test_linked_ref_404_does_not_block_start():
    w = live(cr(A), links={A: {B}}, fail={"get_change_request": HostError(404)})
    report = settled(w)
    assert report.started == set_key([A]) and report.blocked == []


def test_search_error_blocks_only_the_affected_set_and_tick_survives():
    w = live(cr(A, branch="x"), cr(C, branch="y"), fail={"find_by_branch": HostError(500)})
    w.stores.change_requests.upsert(cr(B), T0)
    w.host.review_requests = [cr(A, branch="x")]
    report = settled(w)
    assert set_key([A]) in report.blocked and report.started is None and "gl-1" not in report.errors


def test_expansion_failure_keeps_previous_members_open():
    w = live(cr(A, branch="x"), branches={("acme/web", "x"): [cr(B, branch="x", mine=False)]})
    w.stores.change_requests.upsert(cr(B, branch="x", mine=False), T0 - timedelta(days=1))
    w.tick()
    w.host.fail["find_by_branch"] = HostError(500)
    w.tick()
    assert w.tracked(B).cr.state == "opened"


# ---------- hand reviews ----------

def thread(author_id="1", at=None, note_id="n9", system=False):
    return Thread("d9", (Note(note_id, "alice", author_id, "looks wrong", at or T0 + timedelta(seconds=5), system),))


def test_hand_reviewed_change_request_skipped_and_not_due_again():
    w = live(cr(A), threads={A: [thread()]})
    report = settled(w)
    assert report.started is None and w.tracked(A).last_reviewed_head == "H1"
    assert w.tick(advance=SETTLE).due == []


def test_system_note_and_own_posted_note_do_not_count_as_hand_review():
    w = live(cr(A), threads={A: [thread(system=True), thread(note_id="p1")]})
    rid = w.stores.reviews.add(Review(None, "auto", ReviewStatus.DONE, {B: "X"}, T0))
    from mergewise.application.ports.store import StoredComment
    w.stores.comments.add(StoredComment(None, rid, B, "d", "p1", None, None, None, None, "nit", "low", "finding", "b",
                                        None, T0, "X"))
    assert settled(w).started == set_key([A])


def test_someone_elses_or_older_thread_does_not_count():
    w = live(cr(A), threads={A: [thread(author_id="7"), thread(at=T0 - timedelta(days=1))]})
    assert settled(w).started == set_key([A])


# ---------- failures, pause, busy ----------

def test_failed_review_at_heads_is_not_retried_until_a_new_push():
    w = live(cr(A))
    settled(w)
    rid = w.start.calls and w.stores.reviews.active().id
    w.stores.reviews.update(replace(w.stores.reviews.get(rid), status=ReviewStatus.FAILED))
    assert w.tick(advance=SETTLE).started is None
    w.host.review_requests = [cr(A, head="H2")]
    assert w.tick(advance=SETTLE).started is None  # new head: settle again
    assert w.tick(advance=SETTLE).started == set_key([A])


@pytest.mark.parametrize("reason", ["write-token", "write-keychain"])
def test_write_token_pause_starts_nothing_on_that_connection(reason):
    w = live(cr(A))
    w.stores.settings.set("paused_reason:gl-1", reason)
    report = settled(w)
    assert report.started is None and report.due == [[A]] and report.paused == {"gl-1": reason}


def test_a_paused_connection_does_not_stop_the_others():
    gl, gh = fakes.FakeCodeHost(), fakes.FakeCodeHost()
    w = World(gl, gh)
    w.tick()
    G = ChangeRef("gh-2", "acme/api", 1)
    gl.review_requests, gh.review_requests = [cr(A)], [cr(G)]
    w.stores.settings.set("paused_reason:gl-1", "write-token")
    assert settled(w).started == set_key([G])


def test_busy_starter_starts_nothing_and_keeps_review_now():
    w = live(cr(A))
    w.tick()
    request_review_now(w.stores.settings, A, "H1", w.clock.now())
    w.start.busy = True
    assert w.tick().started is None
    assert w.stores.settings.keys("force:") == [f"force:{A.key}"]
    w.start.busy = False
    assert w.tick().started == set_key([A])
    assert w.stores.settings.keys("force:") == []


# ---------- Review now ----------

def force(w, ref=A, head="H1"):
    request_review_now(w.stores.settings, ref, head, w.clock.now())


def test_review_now_bypasses_settle_and_clears_on_start():
    w = live(cr(A))
    w.tick()
    force(w)
    assert w.tick().started == set_key([A]) and w.stores.settings.keys("force:") == []


def test_review_now_dropped_when_the_head_moved():
    w = live(cr(A))
    w.tick()
    force(w)
    w.host.change_requests = {A: cr(A, head="H2")}
    assert w.tick().started is None and w.stores.settings.keys("force:") == []


def test_review_now_cleared_when_merged_or_no_longer_mine():
    w = live(cr(A), cr(B))
    w.tick()
    force(w, A)
    force(w, B)
    w.host.change_requests = {A: cr(A, state="merged")}
    w.host.review_requests = [cr(A)]  # B left my list
    w.tick()
    assert w.stores.settings.keys("force:") == []


def test_review_now_refetch_error_uses_the_listed_head():
    w = live(cr(A))
    w.tick()
    force(w)
    w.host.fail["get_change_request"] = HostError(502)
    assert w.tick().started == set_key([A])


def test_review_now_older_than_an_hour_is_dropped():
    w = live(cr(A))
    w.tick()
    force(w)
    w.clock.advance(seconds=3601)
    w.host.review_requests = [cr(A, head="H1")]
    w.poll.settle_s = lambda: 10**6
    assert w.tick().started is None and w.stores.settings.keys("force:") == []


def test_review_now_acts_as_retry_of_a_failed_review():
    w = live(cr(A))
    settled(w)
    rid = w.stores.reviews.active().id
    w.stores.reviews.update(replace(w.stores.reviews.get(rid), status=ReviewStatus.FAILED))
    w.clock.advance(seconds=1)
    force(w)
    assert w.tick().started == set_key([A])


@pytest.mark.parametrize("change", [{"posted_at": T0}, {"error": "hand-reviewed: x"}])
def test_review_now_refused_where_retry_is_and_cleared(change):
    w = live(cr(A))
    settled(w)
    rid = w.stores.reviews.active().id
    w.stores.reviews.update(replace(w.stores.reviews.get(rid), status=ReviewStatus.FAILED, **change))
    w.clock.advance(seconds=1)
    force(w)
    assert w.tick().started is None and w.stores.settings.keys("force:") == []


def test_review_now_retries_posting_started_when_nothing_landed():
    w = live(cr(A))
    settled(w)
    rid = w.stores.reviews.active().id
    w.stores.reviews.update(replace(w.stores.reviews.get(rid), status=ReviewStatus.FAILED, posted_at=T0,
                                    nothing_landed=True))
    w.clock.advance(seconds=1)
    force(w)
    assert w.tick().started == set_key([A])


def test_review_now_on_reviewed_heads_is_refused_and_cleared():
    w = live(cr(A))
    w.tick()
    w.stores.change_requests.set_last_reviewed_head(A, "H1")
    force(w)
    assert w.tick().started is None and w.stores.settings.keys("force:") == []


def test_review_now_starts_a_baselined_set():
    w = World(fakes.FakeCodeHost(review_requests=[cr(A)]))
    w.tick()
    assert w.tick(advance=SETTLE).started is None
    force(w)
    assert w.tick().started == set_key([A])


def test_review_now_dropped_when_a_review_of_it_started_after_the_request():
    w = live(cr(A))
    w.tick()
    force(w)
    w.clock.advance(seconds=5)
    w.stores.reviews.add(Review(None, "auto", ReviewStatus.FAILED, {A: "H1"}, w.clock.now()))
    assert w.tick().started is None and w.stores.settings.keys("force:") == []


def test_review_now_cleared_when_start_fails():
    w = live(cr(A))
    w.tick()
    force(w)
    w.start.fail = RuntimeError("spawn failed")
    with pytest.raises(RuntimeError):
        w.tick()
    assert w.stores.settings.keys("force:") == []


def test_request_review_now_stores_head_and_time():
    s = fakes.InMemorySettings()
    request_review_now(s, A, "H1", T0)
    assert json.loads(s.get(f"force:{A.key}")) == {"at": T0.isoformat(), "head": "H1", "scope": "full", "since": None}


# ---------- connections fail independently (Review Focus 3) ----------

def test_revoked_token_isolated():
    a, b = fakes.FakeCodeHost(), fakes.FakeCodeHost()
    w = World(a, b)
    w.tick()
    G = ChangeRef("gh-2", "acme/api", 1)
    a.review_requests, b.review_requests = [cr(A)], [cr(G)]
    a.fail["list_review_requests"] = TokenExpired("gl-1")
    report = settled(w)
    assert report.errors == {"gl-1": "token-expired"} and report.started == set_key([G])
    assert w.stores.connections.get("gl-1").last_error == "token-expired"
    assert w.stores.connections.get("gh-2").last_error is None
    assert w.stores.connections.get("gh-2").last_ok_at == w.clock.now()
    a.fail.clear()
    w.tick()
    assert w.stores.connections.get("gl-1").last_error is None


def test_host_error_and_missing_token_are_per_connection():
    a, b = fakes.FakeCodeHost(fail={"list_review_requests": HostError(503)}), fakes.FakeCodeHost()
    w = World(a, b)
    w.secrets.delete("gh-2", "read")
    report = w.tick()
    assert report.errors == {"gl-1": "host-error 503", "gh-2": "no-read-token"}


def test_review_requests_poll_once_per_connection_not_per_repo():
    w = live(cr(A), cr(B), cr(C))
    w.tick()
    assert w.host.calls.count("list_review_requests") == 2


def test_review_now_changes_scope_passes_since_heads_to_the_starter():
    w = live(cr(A))
    w.tick()
    w.stores.change_requests.set_last_reviewed_head(A, "H0")
    seen = {}
    original = w.start.__call__

    def start(refs, mine_refs, now, since_heads=None):
        seen["since"] = since_heads
        return original(refs, mine_refs, now)

    w.poll.starter = start
    request_review_now(w.stores.settings, A, "H1", w.clock.now(), scope="changes", since="H0")
    assert w.tick().started == set_key([A]) and seen["since"] == {A: "H0"}


def test_review_now_full_scope_passes_no_since_heads():
    w = live(cr(A))
    w.tick()
    seen = {}

    def start(refs, mine_refs, now, **kw):
        seen.update(kw)
        return w.start(refs, mine_refs, now)

    w.poll.starter = start
    request_review_now(w.stores.settings, A, "H1", w.clock.now(), scope="full")
    w.tick()
    assert seen == {}


# ---------- who is "mine" (GitHub: requested now, or requested before and reviewed since) ----------

def test_drive_by_reviewed_pr_is_never_mine():
    w = live(cr(A, mine=False))  # found only by reviewed-by: never requested
    settled(w)
    assert w.start.calls == [] and (w.tracked(A) is None or not w.tracked(A).cr.i_am_reviewer)


def test_requested_then_reviewed_stays_mine():
    w = live(cr(A))
    w.tick()
    assert w.tracked(A).ever_requested
    w.host.review_requests = [cr(A, head="H2", mine=False)]  # GitHub dropped me from requested after my review
    w.tick()
    assert w.tracked(A).cr.i_am_reviewer
    assert w.tick(advance=SETTLE).started == set_key([A])


def test_removed_before_review_is_dropped():
    w = live(cr(A))
    w.tick()
    w.host.review_requests = []  # the author removed me before I reviewed: in neither search
    w.tick(advance=SETTLE)
    assert w.tracked(A).cr.state == "closed" and w.start.calls == []


def test_expansion_never_leaves_the_connections_repo_scope():
    w = live(cr(A, branch="x"), links={A: {B}}, change_requests={B: cr(B, mine=False)},
             branches={("acme/web", "x"): [cr(B, branch="x", mine=False)]})
    w.stores.connections.save(replace(w.stores.connections.get("gl-1"), scope=RepoScope("selected", frozenset({"acme/api"}))))
    w.stores.change_requests.upsert(cr(B, mine=False), T0)  # acme/web was seen before
    report = settled(w)
    assert report.started == set_key([A])  # B (an unwatched repo) is not pulled in
    assert ("acme/web", "x") not in w.host.searched and "get_change_request" not in w.host.calls
