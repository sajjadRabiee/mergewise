"""RunReview: start one reviewer job for a due set, then watch it (timeout, invalid result), on fakes."""
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from mergewise.application.ports.reviewer_agent import (
    AgentHandle,
    Extension,
    MemberResult,
    ResultError,
    ReviewResult,
)
from mergewise.application.testing import fakes
from mergewise.application.use_cases.errors import Busy, Invalid
from mergewise.application.use_cases.run_review import RunReview
from mergewise.domain.change_request import ChangeRef, ChangeRequest
from mergewise.domain.connection import Connection, RepoScope
from mergewise.domain.review import ReviewStatus, Verdict

T0 = datetime(2026, 11, 30, 10, tzinfo=UTC)
A, B = ChangeRef("gl-1", "acme/api", 1), ChangeRef("gl-1", "acme/web", 2)
EXT = Extension("metrics", "fragment")


def world(tmp_path, timeout=1800):
    stores, secrets, agent = fakes.InMemoryStores(), fakes.InMemorySecretStore(), fakes.FakeAgent()
    stores.connections.add(Connection("gl-1", "gitlab", "https://gitlab.example.com", "Work", "alice",
                                      RepoScope("all"), T0, None, None))
    secrets.put("gl-1", "read", "tok-SECRET")
    for ref, head in ((A, "H1"), (B, "H2")):
        stores.change_requests.upsert(ChangeRequest(ref, "t", "bob", "u", "opened", False, "b", "main", "", head,
                                                    ref == A), T0)
    clock = fakes.FixedClock(T0)
    run = RunReview(stores, secrets, agent, clock, work_root=tmp_path / "work", extensions=[EXT],
                    review_timeout_s=lambda: timeout, demoted_rules=lambda ref: ("style:x",) if ref == A else ())
    return run, stores, agent, clock


def test_start_records_a_running_review_and_starts_one_job(tmp_path):
    run, stores, agent, _ = world(tmp_path)
    rid = run.start([A, B], (A,), T0)
    review = stores.reviews.get(rid)
    assert review.status == ReviewStatus.RUNNING and review.heads == {A: "H1", B: "H2"} and review.mine_refs == (A,)
    assert review.started_at == T0 and review.pid == 40000 + rid
    job = agent.started[0]
    assert job.review_id == rid and job.refs == [A, B] and job.mine_refs == (A,) and job.host_kind == "gitlab"
    assert job.work_dir == tmp_path / "work" / str(rid) and job.read_token == "tok-SECRET"
    assert job.read_token_env == "MERGEWISE_READ_TOKEN" and job.extensions == [EXT]
    assert job.base_url == "https://gitlab.example.com" and job.demoted_rules == ("style:x",)
    assert "tok-SECRET" not in repr(job)


def test_start_refuses_while_a_review_runs(tmp_path):
    run, _, agent, _ = world(tmp_path)
    run.start([A], (A,), T0)
    with pytest.raises(Busy):
        run.start([B], (), T0)
    assert len(agent.started) == 1


def test_start_refuses_a_set_across_connections(tmp_path):
    run, *_ = world(tmp_path)
    with pytest.raises(Invalid):
        run.start([A, ChangeRef("gh-2", "acme/api", 1)], (A,), T0)


def test_start_without_read_token_fails_the_review(tmp_path):
    run, stores, agent, _ = world(tmp_path)
    run.secrets.delete("gl-1", "read")
    with pytest.raises(Invalid):
        run.start([A], (A,), T0)
    assert agent.started == [] and stores.reviews.active() is None
    assert stores.reviews.list()[0].status == ReviewStatus.FAILED and stores.reviews.list()[0].error == "no-read-token"


def test_agent_start_failure_stalls_the_review(tmp_path):
    run, stores, agent, _ = world(tmp_path)
    agent.fail_start = OSError("claude not found")
    with pytest.raises(OSError):
        run.start([A], (A,), T0)
    r = stores.reviews.list()[0]
    assert r.status == ReviewStatus.STALLED and r.error.startswith("start failed") and stores.reviews.active() is None


def test_check_nothing_running(tmp_path):
    run, *_ = world(tmp_path)
    assert run.check() is None


def test_check_running_under_the_timeout(tmp_path):
    run, _, agent, clock = world(tmp_path)
    run.start([A], (A,), T0)
    clock.advance(seconds=60)
    assert run.check() is None and agent.stopped == []


def test_check_stalls_and_stops_a_review_over_the_timeout(tmp_path):
    run, stores, agent, clock = world(tmp_path, timeout=600)
    rid = run.start([A], (A,), T0)
    clock.advance(seconds=601)
    assert run.check() is None
    r = stores.reviews.get(rid)
    assert r.status == ReviewStatus.STALLED and r.error == "timeout" and agent.stopped == [rid]
    assert r.finished_at == clock.now()


def test_check_marks_failed_with_invalid_result_when_no_result_appears(tmp_path):
    run, stores, agent, _ = world(tmp_path)
    rid = run.start([A], (A,), T0)
    agent.finish(AgentHandle(rid, "headless"))
    assert run.check() is None
    r = stores.reviews.get(rid)
    assert r.status == ReviewStatus.FAILED and r.error.startswith("invalid-result") and stores.reviews.active() is None


def test_check_refuses_a_result_naming_members_outside_the_review(tmp_path):
    run, stores, agent, _ = world(tmp_path)
    rid = run.start([A], (A,), T0)
    agent.results[rid] = ReviewResult(rid, Verdict.NONE, [MemberResult(B, [], "")])
    agent.finish(AgentHandle(rid, "headless"))
    assert run.check() is None
    assert stores.reviews.get(rid).error == f"invalid-result: member {B.key} is not in this review"


def test_check_hands_a_good_result_to_record(tmp_path):
    run, stores, agent, _ = world(tmp_path)
    rid = run.start([A, B], (A,), T0)
    result = ReviewResult(rid, Verdict.NONE, [MemberResult(A, [], "Fine."), MemberResult(B, None)])
    agent.results[rid] = result
    agent.finish(AgentHandle(rid, "headless"))
    done = run.check()
    assert done.review.id == rid and done.result == result
    assert stores.reviews.get(rid).status == ReviewStatus.RUNNING  # record finishes it


def test_check_keeps_other_errors_as_code_and_message(tmp_path):
    run, stores, agent, _ = world(tmp_path)
    rid = run.start([A], (A,), T0)
    agent.results[rid] = ResultError("invalid-result", "members must be a non-empty list")
    agent.finish(AgentHandle(rid, "headless"))
    run.check()
    assert stores.reviews.get(rid).error == "invalid-result: members must be a non-empty list"


def test_handle_of_a_herdr_review(tmp_path):
    run, stores, _, _ = world(tmp_path)
    rid = run.start([A], (A,), T0)
    stores.reviews.update(replace(stores.reviews.get(rid), terminal="t42", pid=None))
    h = run.handle_of(stores.reviews.get(rid))
    assert h == AgentHandle(rid, "herdr", terminal="t42", pid=None, work_dir=tmp_path / "work" / str(rid))


def test_only_one_job_even_when_start_is_called_twice_quickly(tmp_path):
    run, _, agent, clock = world(tmp_path)
    run.start([A], (A,), T0)
    clock.advance(seconds=1)
    with pytest.raises(Busy):
        run.start([A], (A,), clock.now() + timedelta(seconds=1))
    assert len(agent.started) == 1


def test_start_passes_since_heads_to_the_job(tmp_path):
    run, _, agent, _ = world(tmp_path)
    run.start([A, B], (A,), T0, since_heads={A: "H0"})
    assert agent.started[0].since_heads == {A: "H0"}


def test_a_review_stuck_after_posting_started_is_failed_after_a_grace_period(tmp_path):
    run, stores, _agent, clock = world(tmp_path)
    rid = run.start([A], (A,), T0)
    stores.reviews.update(replace(stores.reviews.get(rid), posted_at=T0))  # record crashed mid-post
    clock.advance(seconds=599)
    assert run.check() is None and stores.reviews.active() is not None
    clock.advance(seconds=2)
    assert run.check() is None
    r = stores.reviews.get(rid)
    assert r.status == ReviewStatus.FAILED and r.error.startswith("post-interrupted") and stores.reviews.active() is None
    assert not r.nothing_landed  # unknown what landed: never retried automatically


def test_the_work_dir_is_cleaned_up_after_every_ending(tmp_path):
    from mergewise.application.ports.reviewer_agent import ResultError

    run, stores, agent, clock = world(tmp_path, timeout=600)
    rid = run.start([A], (A,), T0)
    agent.results[rid] = ReviewResult(rid, Verdict.NONE, [MemberResult(A, [], "")])
    agent.finish(AgentHandle(rid, "headless"))
    run.check()
    assert agent.cleaned == [rid]
    stores.reviews.update(replace(stores.reviews.get(rid), status=ReviewStatus.DONE))
    rid2 = run.start([A], (A,), T0)
    clock.advance(seconds=601)
    run.check()  # timeout
    rid3 = None
    stores.reviews.update(replace(stores.reviews.get(rid2), status=ReviewStatus.STALLED))
    rid3 = run.start([A], (A,), clock.now())
    agent.results[rid3] = ResultError("invalid-result", "x")
    agent.finish(AgentHandle(rid3, "headless"))
    run.check()
    assert agent.cleaned == [rid, rid2, rid3]


def test_a_secret_in_a_result_error_message_is_never_stored(tmp_path):
    from mergewise.application.ports.reviewer_agent import ResultError

    run, stores, agent, _ = world(tmp_path)
    rid = run.start([A], (A,), T0)
    agent.results[rid] = ResultError("invalid-result", "review_id is 'tok-SECRET', not 1")
    agent.finish(AgentHandle(rid, "headless"))
    run.check()
    assert "tok-SECRET" not in stores.reviews.get(rid).error and "redacted" in stores.reviews.get(rid).error
