"""GitLabHost against fixtures shaped like GitLab API responses: no network."""
from dataclasses import replace
from datetime import UTC, datetime

import pytest
from glfakes import FakeTransport, fixture

from mergewise.adapters.hosts.gitlab.host import GitLabHost, format_ref, parse_web_ref
from mergewise.application.ports.code_host import CodeHost, CodePosition, HostError, TokenExpired
from mergewise.domain.change_request import ChangeRef
from mergewise.domain.connection import Connection, RepoScope

T0 = datetime(2026, 11, 30, tzinfo=UTC)
API = "/api/v4"
TOKEN = "glpat-SECRET-token"


def conn(base="https://gitlab.example.com", cid="gl-1"):
    return Connection(cid, "gitlab", base, "Work", "alice", RepoScope("all"), T0, None, None)


def host(routes, base="https://gitlab.example.com", prefix=""):
    t = FakeTransport({(m, prefix + p): v for (m, p), v in routes.items()})
    return GitLabHost(conn(base), TOKEN, transport=t), t


ME = {("GET", f"{API}/user"): (200, {}, fixture("user.json"))}
MRS = {("GET", f"{API}/merge_requests"): [(200, {"x-next-page": "2"}, fixture("reviewer_mrs_page1.json")),
                                          (200, {"x-next-page": ""}, fixture("reviewer_mrs_page2.json"))]}


def test_is_a_code_host():
    assert isinstance(host({})[0], CodeHost)


def test_list_review_requests_maps_reviewer_mrs_own_included_draft_flagged():
    h, t = host({**ME, **MRS})
    crs = h.list_review_requests(RepoScope("all"))
    assert [c.ref.key for c in crs] == ["gl-1:acme/api:12", "gl-1:acme/web:31", "gl-1:acme/backend/sub/lib:4"]
    api, web, own = crs
    assert api.title.startswith("Add rate") and api.author == "bob" and api.head_sha == "9f2c1ab0aa"
    assert api.source_branch == "ABC-12-rate-limit" and api.i_am_reviewer and api.state == "opened"
    assert web.draft and not api.draft and own.author == "alice"
    mr_calls = [c for c in t.calls if c["path"] == f"{API}/merge_requests"]
    assert mr_calls[0]["query"]["reviewer_id"] == ["4242"] and mr_calls[0]["query"]["state"] == ["opened"]
    assert [c["query"]["page"] for c in mr_calls] == [["1"], ["2"]]


def test_list_review_requests_filters_by_scope():
    h, _ = host({**ME, **MRS})
    crs = h.list_review_requests(RepoScope("selected", frozenset({"acme/web"})))
    assert [c.ref.key for c in crs] == ["gl-1:acme/web:31"]


def test_list_accessible_repos_paginates_with_x_next_page():
    h, t = host({("GET", f"{API}/projects"): [(200, {"x-next-page": "2"}, fixture("projects_page1.json")),
                                              (200, {"x-next-page": ""}, fixture("projects_page2.json"))]})
    first = h.list_accessible_repos(query="ac")
    assert [r.full_name for r in first.repos] == ["acme/api", "acme/web"] and first.next_page == "2"
    second = h.list_accessible_repos(query="ac", page=first.next_page)
    assert [r.full_name for r in second.repos] == ["acme/backend/sub/lib"] and second.next_page is None
    q = t.calls[0]["query"]
    assert q["search"] == ["ac"] and q["membership"] == ["true"] and q["page"] == ["1"]
    assert t.calls[1]["query"]["page"] == ["2"]
    assert len(t.calls) == 2  # one page per call: a token that sees 2,000 repos is not listed in one go


def test_base_url_with_path_prefix():
    h, t = host({**ME, **MRS}, base="https://example.com/gitlab/", prefix="/gitlab")
    h.whoami()
    assert t.calls[0]["url"] == "https://example.com/gitlab/api/v4/user"
    assert h.clone_url("acme/api") == "https://example.com/gitlab/acme/api.git"
    cr = h.list_review_requests(RepoScope("all"))[0]
    text = "see https://example.com/gitlab/acme/web/-/merge_requests/31 and acme/lib!5"
    assert h.linked_refs(replace(cr, description=text)) == {ChangeRef("gl-1", "acme/web", 31),
                                                            ChangeRef("gl-1", "acme/lib", 5)}


def test_linked_refs_ignore_other_hosts_and_self():
    h, _ = host({**ME, **MRS})
    cr = h.list_review_requests(RepoScope("all"))[0]
    text = "https://other.example.org/acme/web/-/merge_requests/9 and acme/api!12 and acme/web!31"
    assert h.linked_refs(replace(cr, description=text)) == {ChangeRef("gl-1", "acme/web", 31)}


def test_auth_header_and_json_body():
    h, t = host({("POST", f"{API}/projects/acme%2Fapi/merge_requests/12/discussions"):
                 (201, {}, fixture("discussion_created.json"))})
    h.post_summary(ChangeRef("gl-1", "acme/api", 12), "Summary")
    call = t.calls[0]
    assert call["headers"]["PRIVATE-TOKEN"] == TOKEN and call["body"] == {"body": "Summary"}


def test_post_inline_builds_position_from_code_position():
    path = f"{API}/projects/acme%2Fapi/merge_requests/12/discussions"
    h, t = host({("POST", path): (201, {}, fixture("discussion_created.json"))})
    ref = ChangeRef("gl-1", "acme/api", 12)
    posted = h.post_inline(ref, CodePosition("src/a.py", 30, "new", "H", "B", "S"), "body")
    assert posted.id == "601" and posted.thread_id == "f5a6"
    assert t.calls[0]["body"] == {"body": "body", "position": {
        "position_type": "text", "base_sha": "B", "start_sha": "S", "head_sha": "H",
        "old_path": "src/a.py", "new_path": "src/a.py", "new_line": 30}}
    h.post_inline(ref, CodePosition("src/b.py", 7, "old", "H", "B", "S", old_path="src/old_b.py"), "gone")
    pos = t.calls[1]["body"]["position"]
    assert pos["old_line"] == 7 and "new_line" not in pos and pos["old_path"] == "src/old_b.py"


def test_reply_and_approve_paths():
    base = f"{API}/projects/acme%2Fapi/merge_requests/12"
    h, t = host({("POST", f"{base}/discussions/d1a2/notes"): (201, {}, fixture("note_created.json")),
                 ("POST", f"{base}/approve"): (201, {}, {"id": 1})})
    ref = ChangeRef("gl-1", "acme/api", 12)
    assert h.reply(ref, "d1a2", "thanks").thread_id == "d1a2"
    h.approve(ref)
    assert [c["path"] for c in t.calls] == [f"{base}/discussions/d1a2/notes", f"{base}/approve"]


def test_401_is_token_expired_and_errors_never_hold_the_token():
    h, _ = host({("GET", f"{API}/user"): (401, {}, {"message": "401 Unauthorized"})})
    with pytest.raises(TokenExpired) as e:
        h.whoami()
    assert e.value.connection_id == "gl-1" and TOKEN not in str(e.value)
    h2, _ = host({("GET", f"{API}/user"): (500, {}, {"message": "boom"})})
    with pytest.raises(HostError) as e2:
        h2.whoami()
    assert e2.value.status == 500 and not isinstance(e2.value, TokenExpired) and TOKEN not in str(e2.value)
    assert TOKEN not in repr(h)


def test_token_scopes_read_only_iff_read_scopes():
    h, _ = host({("GET", f"{API}/personal_access_tokens/self"): (200, {}, fixture("pat_self_readonly.json"))})
    info = h.token_scopes()
    assert info.read_only and info.verified and info.scopes == ("read_api", "read_repository")
    assert info.expires_at.date().isoformat() == "2027-03-01"
    h2, _ = host({("GET", f"{API}/personal_access_tokens/self"): (200, {}, fixture("pat_self_write.json"))})
    assert not h2.token_scopes().read_only and h2.token_scopes().verified


def test_token_scopes_unknown_when_endpoint_missing():
    h, _ = host({})  # older GitLab, or a non-personal token: 404
    info = h.token_scopes()
    assert not info.verified and not info.read_only and info.scopes == ()


def test_pushed_at_is_the_newest_push_of_that_head():
    path = f"{API}/projects/acme%2Fapi/merge_requests/12/versions"
    h, _ = host({("GET", path): (200, {}, fixture("versions.json"))})
    ref = ChangeRef("gl-1", "acme/api", 12)
    assert h.pushed_at(ref, "9f2c1ab0aa") == datetime(2026, 11, 30, 9, 41, 10, tzinfo=UTC)
    assert h.pushed_at(ref, "unknown") is None
    broken, _ = host({("GET", path): (502, {}, {"message": "bad gateway"})})
    assert broken.pushed_at(ref, "9f2c1ab0aa") is None
    dead, _ = host({("GET", path): (401, {}, {})})
    with pytest.raises(TokenExpired):
        dead.pushed_at(ref, "9f2c1ab0aa")


def test_list_threads_maps_discussions():
    h, _ = host({("GET", f"{API}/projects/acme%2Fapi/merge_requests/12/discussions"):
                 (200, {}, fixture("discussions.json"))})
    threads = h.list_threads(ChangeRef("gl-1", "acme/api", 12))
    assert [t.id for t in threads] == ["d1a2", "e3f4"]
    first = threads[0]
    assert (first.path, first.line) == ("src/upload.py", 88)
    assert [(n.id, n.author, n.author_id) for n in first.notes] == [("501", "alice", "4242"), ("502", "bob", "7")]
    assert threads[1].notes[0].system and threads[1].path is None


def test_get_change_request_and_find_by_branch():
    one = fixture("reviewer_mrs_page1.json")[0]
    other = {**one, "reviewers": [], "iid": 13, "references": {"full": "acme/api!13"}}
    h, t = host({**ME, ("GET", f"{API}/projects/acme%2Fapi/merge_requests/12"): (200, {}, one),
                 ("GET", f"{API}/projects/acme%2Fweb/merge_requests"): (200, {}, [other])})
    cr = h.get_change_request(ChangeRef("gl-1", "acme/api", 12))
    assert cr.i_am_reviewer and cr.ref.key == "gl-1:acme/api:12"
    found = h.find_by_branch("acme/web", "ABC-12-rate-limit")
    assert [c.ref.number for c in found] == [13] and not found[0].i_am_reviewer
    q = t.calls[-1]["query"]
    assert q["source_branch"] == ["ABC-12-rate-limit"] and q["state"] == ["opened"]


def test_format_and_parse_refs():
    ref = ChangeRef("gl-1", "acme/backend/api", 12)
    assert format_ref(ref) == "acme/backend/api!12"
    assert parse_web_ref("acme/backend/api!12", "gl-1") == ref
    assert parse_web_ref("https://gitlab.example.com/acme/backend/api/-/merge_requests/12", "gl-1") == ref
    assert parse_web_ref("https://example.com/gitlab/acme/api/-/merge_requests/3", "gl-1",
                         base_url="https://example.com/gitlab") == ChangeRef("gl-1", "acme/api", 3)
    with pytest.raises(ValueError):
        parse_web_ref("acme/api#12", "gl-1")


def test_fetch_head_ref():
    h, _ = host({})
    assert h.fetch_head_ref(ChangeRef("gl-1", "acme/api", 12)) == "refs/merge-requests/12/head"


def test_diff_refs_and_delete_note():
    one = fixture("reviewer_mrs_page1.json")[0]
    one = {**one, "diff_refs": {"base_sha": "B1", "start_sha": "S1", "head_sha": "9f2c1ab0aa"}}
    base = f"{API}/projects/acme%2Fapi/merge_requests/12"
    h, t = host({**ME, ("GET", base): (200, {}, one), ("DELETE", f"{base}/notes/501"): (204, {}, b"")})
    ref = ChangeRef("gl-1", "acme/api", 12)
    d = h.diff_refs(ref)
    assert (d.base_sha, d.start_sha, d.head_sha) == ("B1", "S1", "9f2c1ab0aa")
    h.delete_note(ref, "501", "d1a2")
    assert t.calls[-1]["method"] == "DELETE" and t.calls[-1]["path"] == f"{base}/notes/501"


def test_compare_and_line_changed_system_notes():
    base = f"{API}/projects/acme%2Fapi"
    diff = {"diffs": [{"old_path": "src/a.py", "new_path": "src/a.py", "diff": "@@ -10,1 +10,1 @@\n-old\n+new\n"}]}
    disc = [{"id": "d1", "notes": [
        {"id": 1, "body": "x", "author": {"id": 4242, "username": "alice"}, "created_at": "2026-11-30T08:00:00Z"},
        {"id": 2, "body": "changed this line in [version 2 of the diff](/acme/api/-/merge_requests/12/diffs?diff_id=9)",
         "author": {"id": 7, "username": "bob"}, "created_at": "2026-11-30T09:00:00Z", "system": True}]}]
    h, t = host({("GET", f"{base}/repository/compare"): (200, {}, diff),
                 ("GET", f"{base}/merge_requests/12/discussions"): (200, {}, disc)})
    [d] = h.compare("acme/api", "H1", "H2")
    assert (d.old_path, d.diff.startswith("@@")) == ("src/a.py", True)
    assert t.calls[0]["query"] == {"from": ["H1"], "to": ["H2"], "straight": ["true"]}
    notes = h.list_threads(ChangeRef("gl-1", "acme/api", 12))[0].notes
    assert [n.kind for n in notes] == ["", "line_changed"]


def test_approve_sends_the_head_sha():
    base = f"{API}/projects/acme%2Fapi/merge_requests/12"
    h, t = host({("POST", f"{base}/approve"): (201, {}, {"id": 1})})
    h.approve(ChangeRef("gl-1", "acme/api", 12), head_sha="H1")
    assert t.calls[-1]["body"] == {"sha": "H1"}
