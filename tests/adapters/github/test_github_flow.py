"""The use cases (add a connection, poll, record) driven through GitHubHost on fixtures: the same engine as GitLab."""
import copy
from datetime import UTC, datetime

from ghfakes import FakeTransport, fixture

from mergewise.adapters.hosts.github.host import GitHubHost
from mergewise.application.dto import AddConnection
from mergewise.application.ports.reviewer_agent import MemberResult, ResultComment, ReviewResult
from mergewise.application.testing import fakes
from mergewise.application.use_cases.manage_connections import ManageConnections
from mergewise.application.use_cases.poll_review_requests import PollReviewRequests
from mergewise.application.use_cases.record_review import RecordReview
from mergewise.application.use_cases.run_review import RunReview
from mergewise.domain.change_request import ChangeRef
from mergewise.domain.finding import Confidence, FindingKind, Severity
from mergewise.domain.review import ReviewStatus, Verdict

T0 = datetime(2026, 11, 30, 10, tzinfo=UTC)
PR7 = ChangeRef("gh-1", "acme/cli", 7)


def search(call):
    q = call["query"]["q"][0]
    return (200, {}, fixture("search_requested.json") if "review-requested:@me" in q else {"items": []})


def test_github_end_to_end(tmp_path):
    pull7 = fixture("pull_7.json")
    routes = {
        ("GET", "/user"): (200, {"x-oauth-scopes": "repo"}, fixture("user.json")),
        ("GET", "/search/issues"): search,
        ("GET", "/repos/acme/cli/pulls/7"): lambda call: (200, {}, pull7),
        ("GET", "/repos/acme/cli/pulls/7/comments"): (200, {}, []),
        ("GET", "/repos/acme/cli/issues/7/comments"): (200, {}, []),
        ("POST", "/repos/acme/cli/pulls/7/comments"): (201, {}, {"id": 901, "html_url": "u"}),
        ("POST", "/repos/acme/cli/issues/7/comments"): (201, {}, {"id": 902, "html_url": "v"}),
    }
    t = FakeTransport(routes)
    stores, secrets, clock, agent = fakes.InMemoryStores(), fakes.InMemorySecretStore(), fakes.FixedClock(T0), \
        fakes.FakeAgent()

    def hosts(connection, token):
        return GitHubHost(connection, token, transport=t)

    view = ManageConnections(stores.connections, secrets, hosts, clock).add_connection(
        AddConnection("github", "https://github.com", "GH", "ghp_SECRET_classic", "ghp_SECRET_write", "all"))
    assert view.id == "gh-1" and not view.verified and view.scopes == ("repo",)  # classic: accepted, not verified

    run = RunReview(stores, secrets, agent, clock, tmp_path / "work", [], review_timeout_s=lambda: 1800)
    poll = PollReviewRequests(stores, secrets, hosts, clock, settle_s=lambda: 0,
                              ticket_key_regex=r"[A-Z]+-\d+", starter=run.start)
    poll.poll()  # baseline
    pull7 = copy.deepcopy(pull7)
    pull7["head"]["sha"] = "newhead1"
    routes[("GET", "/repos/acme/cli/pulls/7")] = lambda call: (200, {}, pull7)
    report = poll.poll()
    assert report.started == PR7.key and agent.started[0].host_kind == "github"
    rid = stores.reviews.active().id
    result = ReviewResult(rid, Verdict.NEEDS_CHANGES, [MemberResult(PR7, [ResultComment(
        "src/a.py", 30, None, Severity.MINOR, Confidence.HIGH, FindingKind.FINDING, "Drop this check.",
        "style:kiss-guard", "style")], "Summary.", head_sha="newhead1")])
    RecordReview(stores, secrets, hosts, clock).record(rid, result)
    assert stores.reviews.get(rid).status == ReviewStatus.DONE
    inline = next(c for c in t.calls if c["method"] == "POST" and c["path"].endswith("/pulls/7/comments"))
    assert inline["body"] == {"body": "Drop this check.", "commit_id": "newhead1", "path": "src/a.py", "line": 30,
                              "side": "RIGHT"}
    assert inline["headers"]["Authorization"] == "Bearer ghp_SECRET_write"
    [c] = stores.comments.for_review(rid)
    assert (c.note_id, c.thread_id) == ("rc:901", "rc:901")
