import json

import pytest

from mergewise.legacy import db, gitlab, review
from mergewise.legacy.config import SETTLE_S

P = "acme/pricing"
D = "acme/backend"


def gl(ref, sha="H1", branch="ABC-1-x", author=7, draft=False, description="", state="opened"):
    return {
        "references": {"full": ref}, "iid": int(ref.rsplit("!", 1)[1]), "title": "t",
        "author": {"id": author, "username": "x"}, "web_url": "u", "state": state,
        "source_branch": branch, "description": description, "sha": sha, "draft": draft,
    }


class FakeClient:
    def __init__(self, mine=(), search=None, mrs=None, discussions=None, expired=False, versions=None):
        self.mine, self.search, self.mrs = list(mine), search or {}, mrs or {}
        self.disc = discussions or {}
        self.expired = expired
        self.versions = versions or {}
        self.calls = []

    def mr_versions(self, project, iid):
        self.calls.append(("versions", project, iid))
        r = self.versions.get((project, iid), [])
        if isinstance(r, Exception):
            raise r
        return r

    def reviewer_mrs(self, user_id):
        if self.expired:
            raise gitlab.TokenExpired("401")
        return self.mine

    def search_mrs(self, project, branch):
        self.calls.append(("search", project, branch))
        r = self.search.get((project, branch), [])
        if isinstance(r, Exception):
            raise r
        return r

    def mr(self, project, iid):
        self.calls.append(("mr", project, iid))
        r = self.mrs[(project, iid)]
        if isinstance(r, Exception):
            raise r
        return r

    def discussions(self, project, iid):
        return self.disc.get((project, iid), [])


class FakeRunner:
    def __init__(self):
        self.started, self.reaped = [], 0

    def reap(self, conn, now):
        self.reaped += 1

    def start(self, conn, key, refs, now, **kw):
        self.started.append((key, refs))
        return 1


def conn(tmp_path):
    return db.connect(tmp_path / "t.sqlite")


def baselined(c):
    c.execute("INSERT INTO state(key, value) VALUES ('baseline_done', '1')")
    c.commit()


def test_first_tick_baselines_and_starts_nothing(tmp_path):
    c, r = conn(tmp_path), FakeRunner()
    out = review.tick(c, FakeClient(mine=[gl(f"{P}!1")]), 0.0, runner=r)
    assert out == {"seen": 1, "due": [], "started": None, "blocked": []}
    assert r.started == [] and r.reaped == 1
    assert c.execute("SELECT value FROM state WHERE key='baseline_done'").fetchone()
    assert c.execute("SELECT baseline FROM mrs").fetchone()[0] == 1


def test_excludes_draft_but_not_own_mrs(tmp_path):
    c, r = conn(tmp_path), FakeRunner()
    baselined(c)
    cl = FakeClient(mine=[gl(f"{P}!1", author=4242), gl(f"{P}!2", draft=True)])
    out = review.tick(c, cl, 0.0, runner=r)
    assert out["seen"] == 1
    assert [x["iid"] for x in c.execute("SELECT iid FROM mrs")] == [1]
    out = review.tick(c, cl, float(SETTLE_S), runner=r)
    assert out["started"] == f"{P}!1"


def test_own_mr_in_set_is_readonly_member(tmp_path):
    c, r = conn(tmp_path), FakeRunner()
    baselined(c)
    c.execute("INSERT INTO mrs(project, iid, state) VALUES (?, 9, 'opened')", (D,))
    c.commit()
    own = gl(f"{D}!5", author=4242)
    cl = FakeClient(mine=[gl(f"{P}!1")], search={(D, "ABC-1-x"): [own]})
    review.tick(c, cl, 0.0, runner=r)
    review.tick(c, cl, float(SETTLE_S), runner=r)
    key, refs = r.started[0]
    assert set(refs) == {f"{P}!1", f"{D}!5"}
    assert c.execute("SELECT is_mine_reviewer FROM mrs WHERE project=? AND iid=5", (D,)).fetchone()[0] == 0
    assert c.execute("SELECT is_mine_reviewer FROM mrs WHERE project=? AND iid=1", (P,)).fetchone()[0] == 1


def test_expands_set_with_non_reviewer_member(tmp_path):
    c, r = conn(tmp_path), FakeRunner()
    baselined(c)
    c.execute("INSERT INTO mrs(project, iid, state) VALUES (?, 9, 'opened')", (D,))
    c.commit()
    other = gl(f"{D}!2")
    cl = FakeClient(mine=[gl(f"{P}!1")], search={(D, "ABC-1-x"): [other]})
    review.tick(c, cl, 0.0, runner=r)
    out = review.tick(c, cl, float(SETTLE_S), runner=r)
    assert set(r.started[0][1]) == {f"{P}!1", f"{D}!2"}
    assert out["started"] == r.started[0][0]
    assert c.execute("SELECT is_mine_reviewer FROM mrs WHERE project=? AND iid=2", (D,)).fetchone()[0] == 0


def test_linked_ref_404_does_not_block_start(tmp_path):
    c, r = conn(tmp_path), FakeRunner()
    baselined(c)
    desc = f"see https://gitlab.example.com/{D}/-/merge_requests/2 and {D}!3"
    cl = FakeClient(mine=[gl(f"{P}!1", description=desc)],
                    mrs={(D, 2): gl(f"{D}!2"), (D, 3): gitlab.GitLabError(404, "nf")})
    review.tick(c, cl, 0.0, runner=r)
    out = review.tick(c, cl, float(SETTLE_S), runner=r)
    assert set(r.started[0][1]) == {f"{P}!1", f"{D}!2"}  # 404 on !3 is definitive: not a member
    assert out["started"] == r.started[0][0]
    assert c.execute("SELECT count(*) FROM runs WHERE error LIKE '%404%'").fetchone()[0] >= 1


def test_search_error_is_recorded_and_tick_survives(tmp_path):
    c, r = conn(tmp_path), FakeRunner()
    baselined(c)
    c.execute("INSERT INTO mrs(project, iid, state) VALUES (?, 9, 'opened')", (D,))
    c.commit()
    cl = FakeClient(mine=[gl(f"{P}!1")], search={(D, "ABC-1-x"): gitlab.GitLabError(500, "x")})
    review.tick(c, cl, 0.0, runner=r)
    out = review.tick(c, cl, float(SETTLE_S), runner=r)
    # mine and D!9, the open MR that makes D a searched project (the failed search keeps it open)
    assert out["seen"] == 2 and out["started"] is None
    assert c.execute("SELECT count(*) FROM runs").fetchone()[0] >= 1


def hand(note_id, at="1970-01-01T01:00:00Z", author=4242):
    return [{"notes": [{"id": note_id, "author": {"id": author}, "created_at": at}]}]


def test_hand_reviewed_mr_skipped(tmp_path):
    c, r = conn(tmp_path), FakeRunner()
    baselined(c)
    cl = FakeClient(mine=[gl(f"{P}!1")], discussions={(P, 1): hand(500)})
    review.tick(c, cl, 0.0, runner=r)
    out = review.tick(c, cl, float(SETTLE_S), runner=r)
    assert out["started"] is None and r.started == []
    assert c.execute("SELECT last_reviewed_head FROM mrs").fetchone()[0] == "H1"
    # not due again at the same head
    assert review.tick(c, cl, 2.0 * SETTLE_S, runner=r)["due"] == []


def test_my_approval_system_note_does_not_count_as_hand_review(tmp_path):
    c, r = conn(tmp_path), FakeRunner()
    baselined(c)
    approval = [{"individual_note": True, "notes": [{"id": 500, "system": True, "body": "approved this merge request",
                                                     "author": {"id": 4242}, "created_at": "1970-01-01T01:00:00Z"}]}]
    cl = FakeClient(mine=[gl(f"{P}!1")], discussions={(P, 1): approval})
    review.tick(c, cl, 0.0, runner=r)
    assert review.tick(c, cl, float(SETTLE_S), runner=r)["started"] == f"{P}!1"


def test_own_posted_note_does_not_count_as_hand_review(tmp_path):
    c, r = conn(tmp_path), FakeRunner()
    baselined(c)
    c.execute("INSERT INTO comments(note_id) VALUES (500)")
    c.commit()
    cl = FakeClient(mine=[gl(f"{P}!1")], discussions={(P, 1): hand(500)})
    review.tick(c, cl, 0.0, runner=r)
    assert review.tick(c, cl, float(SETTLE_S), runner=r)["started"] == f"{P}!1"


def test_only_one_set_started_per_tick(tmp_path):
    c, r = conn(tmp_path), FakeRunner()
    baselined(c)
    cl = FakeClient(mine=[gl(f"{P}!1", branch="a"), gl(f"{P}!2", branch="b")])
    review.tick(c, cl, 0.0, runner=r)
    out = review.tick(c, cl, float(SETTLE_S), runner=r)
    assert len(r.started) == 1
    assert len(out["due"]) == 2 and out["started"] == out["due"][0]


def test_token_expired_propagates_without_marking(tmp_path):
    c, r = conn(tmp_path), FakeRunner()
    with pytest.raises(gitlab.TokenExpired):
        review.tick(c, FakeClient(expired=True), 0.0, runner=r)
    assert c.execute("SELECT count(*) FROM mrs").fetchone()[0] == 0
    assert c.execute("SELECT count(*) FROM state").fetchone()[0] == 0


def test_closed_mr_dropped_from_groups(tmp_path):
    c, r = conn(tmp_path), FakeRunner()
    baselined(c)
    review.tick(c, FakeClient(mine=[gl(f"{P}!1")]), 0.0, runner=r)
    out = review.tick(c, FakeClient(mine=[]), float(SETTLE_S), runner=r)
    assert out["seen"] == 0 and r.started == []
    assert c.execute("SELECT state FROM mrs").fetchone()[0] == "closed"


def test_dry_run_writes_nothing(tmp_path):
    path = tmp_path / "t.sqlite"
    c = db.connect(path)
    r = FakeRunner()
    cl = FakeClient(mine=[gl(f"{P}!1")])
    c.commit()
    before = path.read_bytes()
    out = review.tick(c, cl, 0.0, runner=r, dry_run=True)
    assert out == {"seen": 1, "due": [], "started": None, "blocked": [], "would_baseline": True}
    assert r.started == [] and r.reaped == 0
    assert path.read_bytes() == before
    assert c.execute("SELECT count(*) FROM state").fetchone()[0] == 0
    assert c.execute("SELECT count(*) FROM mrs").fetchone()[0] == 0


def test_dry_run_after_baseline_lists_due_starts_nothing(tmp_path):
    c, r = conn(tmp_path), FakeRunner()
    baselined(c)
    cl = FakeClient(mine=[gl(f"{P}!1")])
    review.tick(c, cl, 0.0, runner=r)
    out = review.tick(c, cl, float(SETTLE_S), runner=r, dry_run=True)
    assert out == {"seen": 1, "due": [f"{P}!1"], "started": None, "blocked": [], "would_baseline": False}
    assert r.started == []


def _seed_set_with_nonmine_b(c):
    baselined(c)
    c.execute("INSERT INTO mrs(project, iid, state) VALUES (?, 9, 'opened')", (D,))
    c.commit()
    A, B = f"{P}!1", f"{D}!2"
    cl = FakeClient(mine=[gl(A)], search={(D, "ABC-1-x"): [gl(B)]})
    r = FakeRunner()
    review.tick(c, cl, 0.0, runner=r)
    return A, B, cl


def test_expansion_failure_keeps_previous_members_open(tmp_path):
    c, r = conn(tmp_path), FakeRunner()
    A, B, _ = _seed_set_with_nonmine_b(c)
    key = "+".join(sorted([A, B]))
    c.execute("INSERT INTO sets(key, members_json, last_reviewed_heads_json) VALUES (?,?,?)",
              (key, json.dumps([A, B]), json.dumps({A: "H0", B: "H0"})))
    c.commit()
    bad = FakeClient(mine=[gl(A)], search={(D, "ABC-1-x"): gitlab.GitLabError(500, "x")})
    out = review.tick(c, bad, float(SETTLE_S), runner=r)
    assert c.execute("SELECT state FROM mrs WHERE project=? AND iid=2", (D,)).fetchone()[0] == "opened"
    assert out["seen"] == 2 and out["started"] is None and r.started == []
    assert c.execute("SELECT count(*) FROM sets").fetchone()[0] == 1


def test_expansion_failure_starts_nothing(tmp_path):
    c, r = conn(tmp_path), FakeRunner()
    baselined(c)
    c.execute("INSERT INTO mrs(project, iid, state) VALUES (?, 9, 'opened')", (D,))
    c.commit()
    cl = FakeClient(mine=[gl(f"{P}!1")], search={(D, "ABC-1-x"): gitlab.GitLabError(500, "x")})
    review.tick(c, cl, 0.0, runner=r)
    out = review.tick(c, cl, float(SETTLE_S), runner=r)
    assert out["due"] == [f"{P}!1"] and out["started"] is None and r.started == []
    assert out["blocked"] == [f"{P}!1"]


def test_hand_reviewed_set_not_due_next_tick(tmp_path):
    c, r = conn(tmp_path), FakeRunner()
    baselined(c)
    A = f"{P}!1"
    c.execute("INSERT INTO sets(key, members_json, last_reviewed_heads_json) VALUES (?,?,?)",
              (A, json.dumps([A]), json.dumps({A: "H0"})))
    c.commit()
    cl = FakeClient(mine=[gl(A)], discussions={(P, 1): hand(500)})
    review.tick(c, cl, 0.0, runner=r)
    review.tick(c, cl, float(SETTLE_S), runner=r)
    assert json.loads(c.execute("SELECT last_reviewed_heads_json FROM sets").fetchone()[0]) == {A: "H1"}
    # even if mrs.last_reviewed_head were lost, the set's recorded heads keep it not due
    c.execute("UPDATE mrs SET last_reviewed_head=NULL")
    c.commit()
    assert review.tick(c, cl, 3.0 * SETTLE_S, runner=r)["due"] == []
    assert r.started == []


def test_runner_busy_returns_none(tmp_path):
    from mergewise.legacy.runner import RunnerBusy

    class Busy(FakeRunner):
        def start(self, *a, **k):
            raise RunnerBusy("busy")

    c = conn(tmp_path)
    baselined(c)
    cl = FakeClient(mine=[gl(f"{P}!1")])
    review.tick(c, cl, 0.0, runner=Busy())
    out = review.tick(c, cl, float(SETTLE_S), runner=Busy())
    assert out == {"seen": 1, "due": [f"{P}!1"], "started": None, "blocked": []}


def test_manual_record_then_tick_does_not_crash(tmp_path, monkeypatch):
    """C1: the hand path records an MR the service has never seen; the next tick must not die on its row."""
    import time

    from mergewise.legacy import cli

    monkeypatch.setattr("mergewise.legacy.config.DB_PATH", tmp_path / "live.sqlite")
    posted = {"head_sha": "H1", "summary_note_id": 88, "posted": [
        {"file": "a.php", "line": 3, "discussion_id": "d1", "note_id": 77, "fallback": False, "body": "x"}]}
    f = tmp_path / "post.json"
    f.write_text(json.dumps(posted))
    assert cli.main(["record", str(f), "--manual", "--project", P, "--iid", "1"]) == 0
    c, r = db.connect(tmp_path / "live.sqlite"), FakeRunner()
    baselined(c)
    out = review.tick(c, FakeClient(mine=[gl(f"{P}!1", sha="H1")]), time.time() + SETTLE_S + 1, runner=r)
    assert out["started"] is None and r.started == []


def test_network_error_counts_as_failed_expansion(tmp_path):
    c, r = conn(tmp_path), FakeRunner()
    baselined(c)
    desc = f"{D}!3"
    cl = FakeClient(mine=[gl(f"{P}!1", description=desc)], mrs={(D, 3): OSError("timed out")})
    review.tick(c, cl, 0.0, runner=r)
    out = review.tick(c, cl, float(SETTLE_S), runner=r)
    assert out["due"] == [f"{P}!1"] and out["started"] is None and r.started == []


def test_expansion_failure_blocks_only_affected_sets(tmp_path):
    """I5: a failed search in D holds back sets with a D member or my MR whose search failed; others start."""
    c, r = conn(tmp_path), FakeRunner()
    baselined(c)
    c.execute("INSERT INTO mrs(project, iid, state) VALUES (?, 9, 'opened')", (D,))
    c.commit()
    hurt, fine = gl(f"{P}!1", branch="ABC-1-x"), gl(f"{P}!2", branch="other")
    cl = FakeClient(mine=[hurt, fine], search={(D, "ABC-1-x"): gitlab.GitLabError(500, "x")})
    review.tick(c, cl, 0.0, runner=r)
    out = review.tick(c, cl, float(SETTLE_S), runner=r)
    assert out["blocked"] == [f"{P}!1"]
    assert out["started"] == f"{P}!2" and [k for k, _ in r.started] == [f"{P}!2"]


def test_set_with_member_of_failed_project_is_blocked(tmp_path):
    c, r = conn(tmp_path), FakeRunner()
    A, B, _ = _seed_set_with_nonmine_b(c)
    # D's search fails for another of my MRs: the A+B set has a D member, so it is held back too
    other = gl(f"{P}!3", branch="zzz")
    bad = FakeClient(mine=[gl(A), other], search={(D, "ABC-1-x"): [gl(B)], (D, "zzz"): gitlab.GitLabError(502, "x")})
    out = review.tick(c, bad, float(SETTLE_S), runner=r)
    key = "+".join(sorted([A, B]))
    assert out["blocked"] == [key]  # !3 is new this tick: not settled, so not due yet
    assert out["started"] is None and r.started == []


@pytest.mark.parametrize("reason", ["write-token", "write-keychain"])
def test_write_token_pause_starts_nothing(tmp_path, reason):
    c, r = conn(tmp_path), FakeRunner()
    baselined(c)
    cl = FakeClient(mine=[gl(f"{P}!1")])
    review.tick(c, cl, 0.0, runner=r)
    db.set_state(c, "paused_reason", reason)
    out = review.tick(c, cl, float(SETTLE_S), runner=r)
    assert out["due"] == [f"{P}!1"] and out["started"] is None and out["paused"] == reason
    assert r.started == [] and r.reaped == 2  # reaping still runs


def test_hand_check_commits_before_the_next_discussions_call(tmp_path):
    """I3: a hand-reviewed member's UPDATE is committed before GitLab is asked about the next member."""
    c, r = conn(tmp_path), FakeRunner()
    baselined(c)
    c.execute("INSERT INTO mrs(project, iid, state) VALUES (?, 9, 'opened')", (D,))  # D is a known project
    c.commit()
    in_tx = []

    class Watch(FakeClient):
        def discussions(self, project, iid):
            in_tx.append(c.in_transaction)
            return super().discussions(project, iid)

    cl = Watch(mine=[gl(f"{P}!1")], search={(D, "ABC-1-x"): [gl(f"{D}!2")]},
               discussions={(P, 1): hand(500), (D, 2): hand(501)})
    review.tick(c, cl, 0.0, runner=r)
    review.tick(c, cl, float(SETTLE_S), runner=r)
    assert len(in_tx) == 2 and in_tx == [False, False] and r.started == []


# ---- item 6: the settle window runs from when the current head was pushed (MR diff versions) ----

def iso(epoch):
    from datetime import datetime, timezone

    return datetime.fromtimestamp(epoch, timezone.utc).isoformat().replace("+00:00", "Z")


def version(sha, pushed):
    return {"id": 1, "head_commit_sha": sha, "base_commit_sha": "B", "start_commit_sha": "S",
            "created_at": iso(pushed), "state": "collected"}


def seen_at(c, iid=1):
    return float(c.execute("SELECT head_seen_at FROM mrs WHERE iid=?", (iid,)).fetchone()[0])


def versions_calls(cl):
    return [x for x in cl.calls if x[0] == "versions"]


T = 100_000.0


def test_settle_uses_push_time_of_current_head(tmp_path):
    c, r = conn(tmp_path), FakeRunner()
    baselined(c)
    pushed = T - SETTLE_S - 60
    cl = FakeClient(mine=[gl(f"{P}!1", sha="H2")],
                    versions={(P, 1): [version("H2", pushed), version("H1", pushed - 5000)]})
    out = review.tick(c, cl, T, runner=r)
    assert seen_at(c) == pushed
    assert out["started"] == f"{P}!1"  # first seen now, but pushed more than the settle window ago


def test_settle_falls_back_to_now_when_no_version_matches(tmp_path):
    c, r = conn(tmp_path), FakeRunner()
    baselined(c)
    cl = FakeClient(mine=[gl(f"{P}!1", sha="H2")], versions={(P, 1): [version("H1", T - 5000)]})
    out = review.tick(c, cl, T, runner=r)
    assert seen_at(c) == T and out["started"] is None


def test_settle_versions_error_falls_back(tmp_path):
    c, r = conn(tmp_path), FakeRunner()
    baselined(c)
    cl = FakeClient(mine=[gl(f"{P}!1")], versions={(P, 1): gitlab.GitLabError(500, "x")})
    out = review.tick(c, cl, T, runner=r)
    assert seen_at(c) == T and out["started"] is None
    # a dead token is not a fallback: the tick stops (and the service pauses)
    c2 = db.connect(tmp_path / "t2.sqlite")
    baselined(c2)
    with pytest.raises(gitlab.TokenExpired):
        review.tick(c2, FakeClient(mine=[gl(f"{P}!1")], versions={(P, 1): gitlab.TokenExpired("401")}), T, runner=r)


def test_unchanged_head_makes_no_versions_call(tmp_path):
    c, r = conn(tmp_path), FakeRunner()
    baselined(c)
    in_tx = []

    class Watch(FakeClient):
        def mr_versions(self, project, iid):
            in_tx.append(c.in_transaction)  # never across an open write transaction (I3)
            return super().mr_versions(project, iid)

    cl = Watch(mine=[gl(f"{P}!1", sha="H1")], versions={(P, 1): [version("H1", T - 10)]})
    review.tick(c, cl, T, runner=r)
    first = len(versions_calls(cl))
    assert first >= 1 and in_tx and not any(in_tx)
    review.tick(c, cl, T + 300, runner=r)
    review.tick(c, cl, T + 600, runner=r)
    assert len(versions_calls(cl)) == first and seen_at(c) == T - 10
    # a push: one call, and the new head's own push time
    cl.mine = [gl(f"{P}!1", sha="H2")]
    cl.versions[(P, 1)] = [version("H2", T + 800), version("H1", T - 10)]
    review.tick(c, cl, T + 900, runner=r)
    assert len(versions_calls(cl)) == first + 1 and seen_at(c) == T + 800


def test_old_commit_pushed_now_still_waits(tmp_path):
    """The commit is dated a year ago (author-controlled), but it was pushed just now: the version's created_at
    counts, so the MR still waits the full settle window."""
    c, r = conn(tmp_path), FakeRunner()
    baselined(c)
    mr = {**gl(f"{P}!1", sha="H1"), "updated_at": iso(T - 365 * 86400)}
    cl = FakeClient(mine=[mr], versions={(P, 1): [version("H1", T)]})
    cl.commits = lambda project, iid: [{"id": "H1", "committed_date": iso(T - 365 * 86400),
                                        "authored_date": iso(T - 365 * 86400)}]
    assert review.tick(c, cl, T, runner=r)["started"] is None
    assert seen_at(c) == T
    assert review.tick(c, cl, T + SETTLE_S - 1, runner=r)["started"] is None
    assert review.tick(c, cl, T + SETTLE_S, runner=r)["started"] == f"{P}!1"


def test_push_time_in_the_future_is_capped_at_now(tmp_path):
    c, r = conn(tmp_path), FakeRunner()
    baselined(c)
    cl = FakeClient(mine=[gl(f"{P}!1")], versions={(P, 1): [version("H1", T + 3600)]})  # GitLab clock ahead
    review.tick(c, cl, T, runner=r)
    assert seen_at(c) == T


def test_backfill_runs_once(tmp_path):
    """Rows the service saw before item 6 (head unchanged since, e.g. acme/billing!75): one backfill from the
    versions makes them due at once; rows already reviewed at their head are not asked about."""
    c, r = conn(tmp_path), FakeRunner()
    baselined(c)
    c.execute("INSERT INTO mrs(project, iid, head_sha, head_seen_at, state, is_mine_reviewer, source_branch) "
              "VALUES (?, 1, 'H1', ?, 'opened', 1, 'a')", (P, T - 60))
    c.execute("INSERT INTO mrs(project, iid, head_sha, head_seen_at, state, is_mine_reviewer, source_branch, "
              "last_reviewed_head) VALUES (?, 2, 'H2', ?, 'opened', 1, 'b', 'H2')", (P, T - 60))
    c.commit()
    pushed = T - 86400
    cl = FakeClient(mine=[gl(f"{P}!1", sha="H1", branch="a"), gl(f"{P}!2", sha="H2", branch="b")],
                    versions={(P, 1): [version("H1", pushed)], (P, 2): [version("H2", pushed)]})
    out = review.tick(c, cl, T, runner=r)
    assert versions_calls(cl) == [("versions", P, 1)]
    assert seen_at(c, 1) == pushed and seen_at(c, 2) == T - 60
    assert out["started"] == f"{P}!1"
    assert db.get_state(c, "settle_backfill_v1")
    review.tick(c, cl, T + 300, runner=r)
    assert versions_calls(cl) == [("versions", P, 1)]  # never again


# ---- Review now: a force request (state key force:<ref>) from the dashboard ----

A1 = f"{P}!1"


def force(c, ref=A1, at=0.0, head="H1"):
    db.set_state(c, f"force:{ref}", json.dumps({"at": at, "head": head}))


def forced(c, ref=A1):
    return db.get_state(c, f"force:{ref}") is not None


def failed_review(c, ref=A1, head="H1", status="failed", error=None, posted=False, nothing_landed=0):
    sid = c.execute("INSERT INTO sets(key, members_json, last_reviewed_heads_json) VALUES (?,?,'{}') "
                    "ON CONFLICT(key) DO UPDATE SET key=key RETURNING id", (ref, json.dumps([ref]))).fetchone()[0]
    c.execute("INSERT INTO reviews(set_id, kind, status, heads_json, error, posted_at, nothing_landed) "
              "VALUES (?, 'auto', ?, ?, ?, ?, ?)",
              (sid, status, json.dumps({ref: head}), error, "2026-11-18T09:00:00" if posted else None,
               nothing_landed))
    c.commit()


def test_force_bypasses_settle_and_clears_on_start(tmp_path):
    c, r = conn(tmp_path), FakeRunner()
    baselined(c)
    cl = FakeClient(mine=[gl(A1)], mrs={(P, 1): gl(A1)})
    assert review.tick(c, cl, 0.0, runner=r)["started"] is None  # just pushed: settling
    force(c)
    out = review.tick(c, cl, 1.0, runner=r)
    assert out["started"] == A1 and r.started == [(A1, [A1])]
    assert not forced(c)


def test_force_refetch_finding_a_new_head_drops_the_request(tmp_path):
    """The reviewer list can lag a push: the forced MR is fetched on its own. Its head moved from the one the
    request was made at, so the request is dropped and the new head waits the settle window."""
    c, r = conn(tmp_path), FakeRunner()
    baselined(c)
    cl = FakeClient(mine=[gl(A1, sha="H1")], mrs={(P, 1): gl(A1, sha="H2")})
    review.tick(c, cl, 0.0, runner=r)
    assert ("mr", P, 1) not in cl.calls  # no force: no extra call
    force(c, head="H1")
    out = review.tick(c, cl, 1.0, runner=r)
    assert ("mr", P, 1) in cl.calls and out["started"] is None and not forced(c)
    assert c.execute("SELECT head_sha FROM mrs WHERE iid=1").fetchone()[0] == "H2"


def test_force_refetch_finding_it_merged_clears_the_key(tmp_path):
    c, r = conn(tmp_path), FakeRunner()
    baselined(c)
    cl = FakeClient(mine=[gl(A1)], mrs={(P, 1): gl(A1, state="merged")})
    review.tick(c, cl, 0.0, runner=r)
    force(c)
    assert review.tick(c, cl, 1.0, runner=r)["started"] is None and not forced(c)


def test_force_refetch_error_falls_back_to_the_listed_head(tmp_path):
    c, r = conn(tmp_path), FakeRunner()
    baselined(c)
    cl = FakeClient(mine=[gl(A1)], mrs={(P, 1): gitlab.GitLabError(500, "x")})
    review.tick(c, cl, 0.0, runner=r)
    force(c)
    assert review.tick(c, cl, 1.0, runner=r)["started"] == A1
    dead = FakeClient(mine=[gl(A1)], mrs={(P, 1): gitlab.TokenExpired("401")})
    force(c)
    with pytest.raises(gitlab.TokenExpired):
        review.tick(c, dead, 2.0, runner=r)


def test_force_key_cleared_when_mr_no_longer_open_or_mine(tmp_path):
    c, r = conn(tmp_path), FakeRunner()
    baselined(c)
    review.tick(c, FakeClient(mine=[gl(A1)]), 0.0, runner=r)
    force(c)
    review.tick(c, FakeClient(mine=[]), 1.0, runner=r)
    assert not forced(c) and r.started == []
    force(c, f"{P}!77")  # never seen at all
    review.tick(c, FakeClient(mine=[]), 2.0, runner=r)
    assert not forced(c, f"{P}!77")


def test_force_acts_as_retry_of_a_failed_review_at_the_heads(tmp_path):
    c, r = conn(tmp_path), FakeRunner()
    baselined(c)
    cl = FakeClient(mine=[gl(A1)], mrs={(P, 1): gl(A1)})
    review.tick(c, cl, 0.0, runner=r)
    failed_review(c, status="stalled")
    assert review.tick(c, cl, 2.0 * SETTLE_S, runner=r)["due"] == []  # blocked until a push or Retry
    force(c)
    assert review.tick(c, cl, 2.0 * SETTLE_S + 1, runner=r)["started"] == A1 and not forced(c)


@pytest.mark.parametrize("kw", [{"posted": True}, {"error": "hand-reviewed"},
                                {"error": f"not-mine: {A1} not marked"}, {"error": "secret-in-payload"}])
def test_force_refused_where_retry_is(tmp_path, kw):
    """Posting started with nothing_landed unset, or an advance-type refusal: force must not review it again."""
    c, r = conn(tmp_path), FakeRunner()
    baselined(c)
    cl = FakeClient(mine=[gl(A1)], mrs={(P, 1): gl(A1)})
    review.tick(c, cl, 0.0, runner=r)
    failed_review(c, **kw)
    force(c)
    out = review.tick(c, cl, 1.0, runner=r)
    assert out["started"] is None and r.started == []
    assert not forced(c)  # refused for good at these heads: it must not linger to bypass settle on the next push


def test_force_retries_posting_started_when_nothing_landed(tmp_path):
    c, r = conn(tmp_path), FakeRunner()
    baselined(c)
    cl = FakeClient(mine=[gl(A1)], mrs={(P, 1): gl(A1)})
    review.tick(c, cl, 0.0, runner=r)
    failed_review(c, posted=True, nothing_landed=1)
    force(c)
    assert review.tick(c, cl, 1.0, runner=r)["started"] == A1


def test_force_refused_when_reviewed_at_heads_and_cleared(tmp_path):
    c, r = conn(tmp_path), FakeRunner()
    baselined(c)
    c.execute("INSERT INTO sets(key, members_json, last_reviewed_heads_json) VALUES (?,?,?)",
              (A1, json.dumps([A1]), json.dumps({A1: "H1"})))
    c.commit()
    cl = FakeClient(mine=[gl(A1)], mrs={(P, 1): gl(A1)})
    review.tick(c, cl, 0.0, runner=r)
    force(c)
    assert review.tick(c, cl, 1.0, runner=r)["started"] is None and not forced(c)
    # the next push waits the settle window as usual
    cl.mine, cl.mrs = [gl(A1, sha="H2")], {(P, 1): gl(A1, sha="H2")}
    assert review.tick(c, cl, 2.0, runner=r)["started"] is None
    assert review.tick(c, cl, 2.0 + SETTLE_S, runner=r)["started"] == A1


def test_force_hand_reviewed_is_skipped_and_cleared(tmp_path):
    c, r = conn(tmp_path), FakeRunner()
    baselined(c)
    cl = FakeClient(mine=[gl(A1)], mrs={(P, 1): gl(A1)}, discussions={(P, 1): hand(500)})
    review.tick(c, cl, 0.0, runner=r)
    force(c)
    assert review.tick(c, cl, 1.0, runner=r)["started"] is None and r.started == [] and not forced(c)


def test_force_queued_while_another_review_runs_then_starts_first(tmp_path):
    from mergewise.legacy.runner import RunnerBusy

    class Busy(FakeRunner):
        def start(self, *a, **k):
            raise RunnerBusy("busy")

    c, r = conn(tmp_path), FakeRunner()
    baselined(c)
    B2 = f"{P}!2"
    cl = FakeClient(mine=[gl(A1, branch="a"), gl(B2, branch="b")], mrs={(P, 2): gl(B2, branch="b")})
    cl.versions = {(P, 1): [version("H1", 0.0)], (P, 2): [version("H1", 100.0)]}
    review.tick(c, cl, 100.0, runner=r)
    force(c, B2)
    out = review.tick(c, cl, 200.0, runner=Busy())
    assert out["started"] is None and forced(c, B2)  # stays queued
    out = review.tick(c, cl, 100.0 + SETTLE_S, runner=r)  # both due now; !1 settled longer, but !2 is forced
    assert out["started"] == B2 and r.started[0][0] == B2 and not forced(c, B2)


def test_force_cleared_when_start_fails(tmp_path):
    """runner.start stalled the review it inserted: a surviving key would retry it every tick."""
    class Broken(FakeRunner):
        def start(self, *a, **k):
            raise OSError("herdr exploded")

    c, r = conn(tmp_path), FakeRunner()
    baselined(c)
    cl = FakeClient(mine=[gl(A1)], mrs={(P, 1): gl(A1)})
    review.tick(c, cl, 0.0, runner=r)
    force(c)
    with pytest.raises(OSError):
        review.tick(c, cl, 1.0, runner=Broken())
    assert not forced(c)


def test_force_waits_while_blocked_or_write_paused(tmp_path):
    c, r = conn(tmp_path), FakeRunner()
    baselined(c)
    cl = FakeClient(mine=[gl(A1)], mrs={(P, 1): gl(A1)})
    review.tick(c, cl, 0.0, runner=r)
    db.set_state(c, "paused_reason", "write-token")
    force(c)
    out = review.tick(c, cl, 1.0, runner=r)
    assert out["started"] is None and out["due"] == [A1] and forced(c)


# ---- fix round 1: baselined MRs can be forced; the request expires ----

def baseline_first(c, cl):
    """The first tick baselines every open MR (status='baseline' review row, heads counted as reviewed)."""
    review.tick(c, cl, 0.0, runner=FakeRunner())
    assert db.get_state(c, "baseline_done")


def test_non_forced_baselined_set_is_not_due(tmp_path):
    c, r = conn(tmp_path), FakeRunner()
    cl = FakeClient(mine=[gl(A1)], mrs={(P, 1): gl(A1)})
    baseline_first(c, cl)
    out = review.tick(c, cl, 10.0 * SETTLE_S, runner=r)
    assert out["due"] == [] and r.started == []


def test_force_starts_a_baselined_set_and_clears_the_key(tmp_path):
    c, r = conn(tmp_path), FakeRunner()
    cl = FakeClient(mine=[gl(A1)], mrs={(P, 1): gl(A1)})
    baseline_first(c, cl)
    force(c, at=5.0)
    out = review.tick(c, cl, 10.0, runner=r)
    assert out["started"] == A1 and r.started == [(A1, [A1])] and not forced(c)


def test_force_baselined_but_hand_reviewed_by_thread_is_skipped(tmp_path):
    c, r = conn(tmp_path), FakeRunner()
    cl = FakeClient(mine=[gl(A1)], mrs={(P, 1): gl(A1)}, discussions={(P, 1): hand(500)})
    baseline_first(c, cl)
    force(c, at=5.0)
    out = review.tick(c, cl, 10.0, runner=r)
    assert out["started"] is None and r.started == [] and not forced(c)


def test_force_baselined_then_done_at_the_head_is_reviewed(tmp_path):
    """An auto review done at the head after go-live makes the head reviewed: force no longer applies."""
    c, r = conn(tmp_path), FakeRunner()
    cl = FakeClient(mine=[gl(A1)], mrs={(P, 1): gl(A1)})
    baseline_first(c, cl)
    c.execute("INSERT INTO reviews(set_id, kind, status, heads_json) VALUES (NULL, 'auto', 'done', ?)",
              (json.dumps({A1: "H1"}),))
    c.commit()
    force(c, at=5.0)
    assert review.tick(c, cl, 10.0, runner=r)["started"] is None and not forced(c)


def test_force_request_older_than_an_hour_is_dropped(tmp_path):
    c, r = conn(tmp_path), FakeRunner()
    baselined(c)
    cl = FakeClient(mine=[gl(A1)], mrs={(P, 1): gl(A1)})
    review.tick(c, cl, 0.0, runner=r)
    force(c, at=0.0)
    out = review.tick(c, cl, 3601.0, runner=r)  # settled by now anyway: started without the force
    assert not forced(c) and ("mr", P, 1) not in cl.calls and out["started"] == A1


def test_force_dropped_when_the_listed_head_moved(tmp_path):
    c, r = conn(tmp_path), FakeRunner()
    baselined(c)
    cl = FakeClient(mine=[gl(A1, sha="H1")], mrs={(P, 1): gl(A1, sha="H1")})
    review.tick(c, cl, 0.0, runner=r)
    force(c, head="H1")
    cl.mine, cl.mrs = [gl(A1, sha="H2")], {(P, 1): gl(A1, sha="H2")}
    out = review.tick(c, cl, 1.0, runner=r)
    assert out["started"] is None and not forced(c)


def test_force_dropped_when_a_review_of_it_started_after_the_request(tmp_path):
    """The API checked nothing was running, then a tick started this MR's review: the request is used up."""
    from datetime import datetime

    c, r = conn(tmp_path), FakeRunner()
    baselined(c)
    cl = FakeClient(mine=[gl(A1)], mrs={(P, 1): gl(A1)})
    review.tick(c, cl, 0.0, runner=r)
    failed_review(c, status="stalled")
    c.execute("UPDATE reviews SET started_at=?", (datetime.fromtimestamp(50.0).isoformat(),))
    c.commit()
    force(c, at=40.0)
    assert review.tick(c, cl, 60.0, runner=r)["started"] is None and not forced(c)
    force(c, at=55.0)  # made after that review started: it acts as its Retry
    assert review.tick(c, cl, 60.0, runner=r)["started"] == A1


def test_expand_searches_only_projects_with_open_mrs(tmp_path):
    """A project the service only knows through closed or merged MRs is not searched for the branch."""
    c, r = conn(tmp_path), FakeRunner()
    baselined(c)
    old, live = "old/gone", "live/repo"
    c.execute("INSERT INTO mrs(project, iid, state) VALUES (?, 9, 'closed')", (old,))
    c.execute("INSERT INTO mrs(project, iid, state) VALUES (?, 8, 'merged')", (old,))
    c.execute("INSERT INTO mrs(project, iid, state) VALUES (?, 7, 'opened')", (live,))
    c.commit()
    cl = FakeClient(mine=[gl(f"{P}!1")])
    review.tick(c, cl, 0.0, runner=r)
    searched = {call[1] for call in cl.calls if call[0] == "search"}
    assert live in searched and old not in searched and P not in searched


def test_expand_searches_projects_seen_in_the_lookback_window(tmp_path):
    """A project known only through a merged MR is still searched while that MR's head was seen within
    EXPANSION_LOOKBACK_S (30 days); one last seen 40 days ago is not."""
    from mergewise.legacy.config import EXPANSION_LOOKBACK_S

    assert EXPANSION_LOOKBACK_S == 30 * 86400
    c, r = conn(tmp_path), FakeRunner()
    baselined(c)
    now = 100 * 86400.0
    recent, stale = "recent/repo", "stale/repo"
    c.execute("INSERT INTO mrs(project, iid, state, head_seen_at) VALUES (?, 3, 'merged', ?)", (recent, str(now - 10 * 86400)))
    c.execute("INSERT INTO mrs(project, iid, state, head_seen_at) VALUES (?, 4, 'merged', ?)", (stale, str(now - 40 * 86400)))
    c.commit()
    cl = FakeClient(mine=[gl(f"{P}!1")])
    review.tick(c, cl, now, runner=r)
    searched = {call[1] for call in cl.calls if call[0] == "search"}
    assert recent in searched and stale not in searched
