"""The fakes every use-case test runs on satisfy the ports, and behave like the real thing where it matters."""
from datetime import UTC, datetime, timedelta

import pytest

from mergewise.application.ports.clock import Clock
from mergewise.application.ports.code_host import CodeHost, CodePosition, TokenExpired
from mergewise.application.ports.reviewer_agent import ReviewerAgent, ReviewJob
from mergewise.application.ports.secrets import SecretStore
from mergewise.application.ports.store import (
    ChangeRequestRepo,
    CommentRepo,
    ConnectionRepo,
    LessonRepo,
    ReviewRepo,
    RunRepo,
    SettingsRepo,
)
from mergewise.application.testing import fakes
from mergewise.domain.change_request import ChangeRef

T0 = datetime(2026, 11, 30, 10, tzinfo=UTC)


def test_fakes_satisfy_protocols():
    stores = fakes.InMemoryStores()
    assert isinstance(fakes.FakeCodeHost(), CodeHost)
    assert isinstance(fakes.FakeAgent(), ReviewerAgent)
    assert isinstance(fakes.InMemorySecretStore(), SecretStore)
    assert isinstance(fakes.FixedClock(T0), Clock)
    for store, proto in [(stores.connections, ConnectionRepo), (stores.change_requests, ChangeRequestRepo),
                         (stores.reviews, ReviewRepo), (stores.comments, CommentRepo), (stores.runs, RunRepo),
                         (stores.settings, SettingsRepo), (stores.lessons, LessonRepo)]:
        assert isinstance(store, proto), proto.__name__


def test_fixed_clock_advances():
    clock = fakes.FixedClock(T0)
    clock.advance(seconds=30)
    assert clock.now() == T0 + timedelta(seconds=30)


def test_fake_host_paginates_repos():
    host = fakes.FakeCodeHost(repos=[fakes.repo(f"acme/r{i}") for i in range(5)], page_size=2)
    first = host.list_accessible_repos()
    second = host.list_accessible_repos(page=first.next_page)
    third = host.list_accessible_repos(page=second.next_page)
    assert [r.full_name for r in first.repos] == ["acme/r0", "acme/r1"] and third.next_page is None
    assert [r.full_name for r in host.list_accessible_repos(query="r3").repos] == ["acme/r3"]


def test_fake_host_raises_configured_errors_and_records_posts():
    ref = ChangeRef("gl-1", "acme/api", 1)
    host = fakes.FakeCodeHost(fail={"whoami": TokenExpired("gl-1")})
    with pytest.raises(TokenExpired):
        host.whoami()
    host.post_inline(ref, CodePosition("a.py", 3, "new", "H", "B", "S"), "x")
    host.post_summary(ref, "s")
    assert [p[0] for p in host.posted] == ["inline", "summary"]


def test_fake_secret_store_round_trip():
    s = fakes.InMemorySecretStore()
    s.put("gl-1", "read", "tok")
    assert s.get("gl-1", "read") == "tok" and s.get("gl-1", "write") is None
    s.delete("gl-1", "read")
    assert s.get("gl-1", "read") is None


def test_fake_agent_runs_jobs_and_returns_scripted_result(tmp_path):
    agent = fakes.FakeAgent()
    job = ReviewJob(1, [ChangeRef("gl-1", "acme/api", 1)], "gitlab", tmp_path, "MERGEWISE_READ_TOKEN", [])
    h = agent.start(job)
    assert agent.status(h) == "running" and agent.started == [job]
    agent.finish(h)
    assert agent.status(h) == "exited"


def test_views_hold_no_token_fields():
    import dataclasses
    import re

    from mergewise.application import dto

    for view in (dto.ConnectionView, dto.TestResult, dto.RepoView, dto.RepoPageView):
        names = [f.name for f in dataclasses.fields(view)]
        assert not [n for n in names if re.search(r"token$", n) and n != "has_write_token"], view.__name__
    assert "read_token" in [f.name for f in dataclasses.fields(dto.AddConnection)]


def test_add_connection_repr_hides_tokens():
    from mergewise.application import dto

    cmd = dto.AddConnection("gitlab", "https://gitlab.example.com", "Work", "tok-SECRET", "tok-WRITE")
    assert "tok-SECRET" not in repr(cmd) and "tok-WRITE" not in repr(cmd)
    upd = dto.UpdateConnection(read_token="tok-SECRET")
    assert "tok-SECRET" not in repr(upd)
