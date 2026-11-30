"""Ported from the legacy sets tests: cross-repo set grouping."""
from mergewise.config import DEFAULT_TICKET_KEY_REGEX as RX
from mergewise.domain.change_request import ChangeRef, ChangeRequest
from mergewise.domain.review_set import group_sets, ticket_keys


def cr(repo, n, branch="b", title="t", conn="gl-1"):
    return ChangeRequest(ChangeRef(conn, repo, n), title, "bob", "https://x", "opened", False, branch, "main", "", "H",
                         True)


def keys(groups):
    return [[r.key for r in g] for g in groups]


def test_same_branch_different_repos_join():
    assert keys(group_sets([cr("acme/api", 1, "ABC-12-gold"), cr("acme/web", 2, "ABC-12-gold")], RX)) == [
        ["gl-1:acme/api:1", "gl-1:acme/web:2"]]


def test_same_branch_same_repo_does_not_join():
    assert keys(group_sets([cr("acme/api", 1, "fix"), cr("acme/api", 2, "fix")], RX)) == [
        ["gl-1:acme/api:1"], ["gl-1:acme/api:2"]]


def test_ticket_key_in_title_and_branch_joins():
    a, b = cr("acme/api", 1, "x", title="ABC-77 add x"), cr("acme/web", 2, "feature/ABC-77-y")
    assert len(group_sets([a, b], RX)) == 1


def test_links_join_transitively():
    a, b, c = cr("acme/api", 1, "same"), cr("acme/web", 2, "same"), cr("acme/lib", 3, "other")
    links = {b.ref: {c.ref}}
    assert keys(group_sets([c, a, b], RX, links)) == [["gl-1:acme/api:1", "gl-1:acme/lib:3", "gl-1:acme/web:2"]]


def test_link_to_unlisted_change_request_ignored():
    a = cr("acme/api", 1, "a")
    assert keys(group_sets([a], RX, {a.ref: {ChangeRef("gl-1", "acme/other", 9)}})) == [["gl-1:acme/api:1"]]


def test_unrelated_stay_single():
    assert len(group_sets([cr("acme/api", 1, "a"), cr("acme/web", 2, "b")], RX)) == 2


def test_never_joins_across_connections():
    a, b = cr("acme/api", 1, "ABC-1-x"), cr("acme/web", 2, "ABC-1-x", conn="gh-2")
    assert len(group_sets([a, b], RX)) == 2


def test_ticket_keys_skip_tech_tokens():
    for text in ("UTF-8", "SHA-256", "ISO-8601", "PHP-8", "HTTP-2 and AES-128"):
        assert ticket_keys(text, RX) == set(), text
    assert ticket_keys("feature/ABC-12_beta, DEF-7-x", RX) == {"ABC-12", "DEF-7"}
    assert ticket_keys("xABC-1 ABC-1a", RX) == set()
