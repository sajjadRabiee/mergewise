"""GitHubHost against fixtures shaped like GitHub REST responses: no network."""
from datetime import UTC, datetime

import pytest
from ghfakes import FakeTransport, fixture

from mergewise.adapters.hosts import registry
from mergewise.adapters.hosts.github.host import GitHubHost, format_ref, parse_web_ref
from mergewise.application.ports.code_host import CodeHost, CodePosition, TokenExpired
from mergewise.domain.change_request import ChangeRef
from mergewise.domain.connection import Connection, RepoScope

T0 = datetime(2026, 11, 30, tzinfo=UTC)
TOKEN = "github_pat_SECRET_read"
API = ""  # api.github.com has no path prefix
PR7 = ChangeRef("gh-2", "acme/cli", 7)


def conn(base="https://github.com"):
    return Connection("gh-2", "github", base, "GH", "alice", RepoScope("all"), T0, None, None)


def host(routes, base="https://github.com"):
    t = FakeTransport(routes)
    return GitHubHost(conn(base), TOKEN, transport=t), t


def search(call):
    q = call["query"]["q"][0]
    return (200, {}, fixture("search_requested.json" if "user-review-requested:@me" in q else "search_reviewed.json"))


ME = {("GET", "/user"): (200, {}, fixture("user.json"))}
PULLS = {("GET", "/repos/acme/cli/pulls/7"): (200, {}, fixture("pull_7.json")),
         ("GET", "/repos/acme/cli/pulls/5"): (200, {}, fixture("pull_5.json"))}


def test_is_a_code_host_and_registered():
    h, _ = host({})
    assert isinstance(h, CodeHost)
    assert registry.display_ref(PR7, "github") == "acme/cli#7"
    assert registry.network_hosts("github", "https://github.com") == ["github.com", "api.github.com"]
    assert registry.network_hosts("github", "https://ghe.example.com") == ["ghe.example.com"]


def test_requested_prs_are_mine_reviewed_by_hits_are_only_candidates():
    h, t = host({**ME, **PULLS, ("GET", "/search/issues"): search})
    crs = {c.ref.number: c for c in h.list_review_requests(RepoScope("all"))}
    assert sorted(crs) == [5, 7]
    assert crs[7].i_am_reviewer and not crs[5].i_am_reviewer  # 5: I only reviewed it; the poll decides
    qs = [c["query"]["q"][0] for c in t.calls if c["path"] == "/search/issues"]
    assert any("user-review-requested:@me" in q for q in qs) and any("reviewed-by:@me" in q for q in qs)
    assert not any(" review-requested:@me" in q for q in qs)  # never team requests
    assert all("is:pr" in q and "is:open" in q and "-author:@me" in q for q in qs)
    seven = crs[7]
    assert (seven.head_sha, seven.source_branch, seven.author, seven.state) == ("41d07e9c", "ABC-7-windows", "bob",
                                                                               "opened")


def test_own_pr_is_never_a_review_request():
    own = {**fixture("pull_5.json"), "user": {"login": "alice", "id": 4242}}
    h, _ = host({**ME, ("GET", "/repos/acme/cli/pulls/7"): (200, {}, fixture("pull_7.json")),
                 ("GET", "/repos/acme/cli/pulls/5"): (200, {}, own), ("GET", "/search/issues"): search})
    assert [c.ref.number for c in h.list_review_requests(RepoScope("all"))] == [7]


def test_review_requests_filtered_by_scope_before_fetching():
    h, t = host({**ME, **PULLS, ("GET", "/search/issues"): search})
    assert h.list_review_requests(RepoScope("selected", frozenset({"acme/web"}))) == []
    assert not any(c["path"].startswith("/repos/") for c in t.calls)


def test_ghe_base_url():
    h, t = host({("GET", "/api/v3/user"): (200, {}, fixture("user.json"))}, base="https://ghe.example.com")
    h.whoami()
    assert t.calls[0]["url"] == "https://ghe.example.com/api/v3/user"
    assert h.clone_url("acme/cli") == "https://ghe.example.com/acme/cli.git"
    h2, t2 = host({("GET", "/user"): (200, {}, fixture("user.json"))})
    h2.whoami()
    assert t2.calls[0]["url"] == "https://api.github.com/user"
    assert t2.calls[0]["headers"]["Authorization"] == f"Bearer {TOKEN}"


def test_link_header_pagination():
    link = '<https://api.github.com/user/repos?per_page=100&page=2>; rel="next", ' \
           '<https://api.github.com/user/repos?per_page=100&page=2>; rel="last"'
    h, t = host({("GET", "/user/repos"): [(200, {"link": link}, fixture("repos_page1.json")),
                                          (200, {}, fixture("repos_page2.json"))]})
    first = h.list_accessible_repos()
    assert [r.full_name for r in first.repos] == ["acme/cli", "acme/web"] and first.next_page == "2"
    second = h.list_accessible_repos(page=first.next_page)
    assert [r.full_name for r in second.repos] == ["acme/docs"] and second.next_page is None
    assert t.calls[1]["query"]["page"] == ["2"] and len(t.calls) == 2


def test_inline_position_mapping():
    h, t = host({("POST", "/repos/acme/cli/pulls/7/comments"): (201, {}, {"id": 301, "html_url": "u"}),
                 ("POST", "/repos/acme/cli/issues/7/comments"): (201, {}, {"id": 401, "html_url": "v"}),
                 ("POST", "/repos/acme/cli/pulls/7/comments/101/replies"): (201, {}, {"id": 302})})
    note = h.post_inline(PR7, CodePosition("src/a.py", 30, "new", "H", "B", "S"), "No backoff.")
    assert t.calls[0]["body"] == {"body": "No backoff.", "commit_id": "H", "path": "src/a.py", "line": 30,
                                  "side": "RIGHT"}
    assert (note.id, note.thread_id) == ("rc:301", "rc:301")
    h.post_inline(PR7, CodePosition("src/a.py", 9, "old", "H", "B", "S"), "Gone.")
    assert t.calls[1]["body"]["side"] == "LEFT"
    s = h.post_summary(PR7, "Summary")
    assert (s.id, s.thread_id) == ("ic:401", "ic:401")
    assert h.reply(PR7, "rc:101", "Thanks").thread_id == "rc:101"


def test_threads_group_replies_and_ids_route_deletes():
    h, t = host({("GET", "/repos/acme/cli/pulls/7/comments"): (200, {}, fixture("review_comments.json")),
                 ("GET", "/repos/acme/cli/issues/7/comments"): (200, {}, fixture("issue_comments.json")),
                 ("DELETE", "/repos/acme/cli/pulls/comments/101"): (204, {}, b""),
                 ("DELETE", "/repos/acme/cli/issues/comments/201"): (204, {}, b"")})
    threads = h.list_threads(PR7)
    review, summary = threads
    assert review.id == "rc:101" and [n.id for n in review.notes] == ["rc:101", "rc:102"]
    assert (review.path, review.line) == ("src/a.py", 30) and review.notes[1].author == "bob"
    assert summary.id == "ic:201" and summary.notes[0].author_id == "4242"
    h.delete_note(PR7, "rc:101", "rc:101")
    h.delete_note(PR7, "ic:201", "ic:201")
    assert [c["path"] for c in t.calls if c["method"] == "DELETE"] == [
        "/repos/acme/cli/pulls/comments/101", "/repos/acme/cli/issues/comments/201"]


def test_classic_token_scopes_are_verified():
    h, _ = host({("GET", "/user"): (200, {"x-oauth-scopes": "repo, read:org"}, fixture("user.json"))})
    info = h.token_scopes()
    assert info.scopes == ("repo", "read:org") and info.verified and not info.read_only
    assert info.warning == ("This classic token can write (scope repo). Use a fine-grained token with Contents: read "
                            "and Pull requests: read as the read token.")
    ro, _ = host({("GET", "/user"): (200, {"x-oauth-scopes": "read:org, read:user"}, fixture("user.json"))})
    r = ro.token_scopes()
    assert r.verified and r.read_only and r.warning is None
    for writable in ("public_repo", "write:packages", "admin:org", "delete_repo"):
        w, _ = host({("GET", "/user"): (200, {"x-oauth-scopes": writable}, fixture("user.json"))})
        assert not w.token_scopes().read_only, writable
    fine, _ = host({("GET", "/user"): (200, {}, fixture("user.json"))})
    fi = fine.token_scopes()
    assert not fi.verified and fi.scopes == () and fi.warning is None


def test_401_and_errors_hold_no_token():
    h, _ = host({("GET", "/user"): (401, {}, {"message": "Bad credentials"})})
    with pytest.raises(TokenExpired) as e:
        h.whoami()
    assert TOKEN not in str(e.value) and TOKEN not in repr(h)


def test_change_request_states_diff_refs_compare_and_links():
    merged = {**fixture("pull_7.json"), "state": "closed", "merged_at": "2026-11-30T12:00:00Z"}
    h, _ = host({**ME, ("GET", "/repos/acme/cli/pulls/7"): (200, {}, merged),
                 ("GET", "/repos/acme/cli/compare/B...H"): (200, {}, fixture("compare.json"))})
    cr = h.get_change_request(PR7)
    assert cr.state == "merged" and cr.i_am_reviewer
    d = h.diff_refs(PR7)
    assert (d.base_sha, d.head_sha) == ("base0", "41d07e9c")
    a, renamed = h.compare("acme/cli", "B", "H")
    assert a.old_path == "src/a.py" and a.diff.startswith("@@")
    assert (renamed.old_path, renamed.new_path, renamed.renamed_file) == ("src/old.py", "src/new.py", True)
    assert h.linked_refs(cr) == {ChangeRef("gh-2", "acme/docs", 3), ChangeRef("gh-2", "acme/web", 9)}
    assert h.pushed_at(PR7, "41d07e9c") is None  # GitHub has no push time: the settle window starts when seen


def test_find_by_branch_approve_and_refs():
    h, t = host({**ME, ("GET", "/repos/acme/web/pulls"): (200, {}, [fixture("pull_5.json")]),
                 ("POST", "/repos/acme/cli/pulls/7/reviews"): (200, {}, {"id": 1})})
    found = h.find_by_branch("acme/web", "retry")
    pulls = next(c for c in t.calls if c["path"] == "/repos/acme/web/pulls")
    assert pulls["query"]["head"] == ["acme:retry"] and pulls["query"]["state"] == ["open"]
    assert [c.ref.number for c in found] == [5]
    h.approve(PR7)
    assert t.calls[-1]["body"] == {"event": "APPROVE"}
    assert format_ref(PR7) == "acme/cli#7" and h.fetch_head_ref(PR7) == "refs/pull/7/head"
    assert parse_web_ref("acme/cli#7", "gh-2") == PR7
    assert parse_web_ref("https://github.com/acme/cli/pull/7", "gh-2") == PR7


def test_approve_sends_the_commit_id():
    h, t = host({("POST", "/repos/acme/cli/pulls/7/reviews"): (200, {}, {"id": 1})})
    h.approve(PR7, head_sha="H1")
    assert t.calls[-1]["body"] == {"event": "APPROVE", "commit_id": "H1"}


@pytest.mark.parametrize("scopes,writable", [
    ("read:org, read:user, user:email", None), ("read:packages", None),
    ("gist", "gist"), ("repo:status", "repo:status"), ("read:org, workflow", "workflow"), ("notifications", "notifications"),
    ("user", "user"), ("project", "project"), ("security_events", "security_events"), ("codespace", "codespace"),
])
def test_only_read_scopes_count_as_read_only(scopes, writable):
    h, _ = host({("GET", "/user"): (200, {"x-oauth-scopes": scopes}, fixture("user.json"))})
    info = h.token_scopes()
    assert info.verified and info.read_only is (writable is None)
    if writable:
        assert f"(scope {writable})" in info.warning
