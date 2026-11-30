from datetime import UTC, datetime

import pytest

from mergewise.domain.change_request import ChangeRef, ChangeRequest
from mergewise.domain.connection import Connection, RepoScope


def test_same_repo_number_on_two_connections_differ():
    gl, gh = ChangeRef("gl-1", "acme/api", 12), ChangeRef("gh-2", "acme/api", 12)
    assert gl != gh and gl.key != gh.key and len({gl, gh}) == 2


@pytest.mark.parametrize("ref", [
    ChangeRef("gl-1", "acme/api", 12),
    ChangeRef("gl-1", "acme/backend/sub-group/api-v2", 7),
    ChangeRef("gh-2", "acme-co/my.repo_x", 123456),
])
def test_parse_key_round_trip(ref):
    assert ref.key == f"{ref.connection_id}:{ref.repo}:{ref.number}"
    assert ChangeRef.parse_key(ref.key) == ref


@pytest.mark.parametrize("bad", ["", "gl-1", "gl-1:acme/api", "gl-1:acme/api:x", ":acme/api:1", "gl-1::1",
                                 "GL:acme/api:1", "gl-1:acme/api:-1"])
def test_parse_key_rejects_malformed(bad):
    with pytest.raises(ValueError):
        ChangeRef.parse_key(bad)


def test_change_ref_rejects_colon_in_connection_id():
    with pytest.raises(ValueError):
        ChangeRef("a:b", "acme/api", 1)


def test_repo_scope_allows():
    assert RepoScope("all", frozenset()).allows("acme/anything")
    sel = RepoScope("selected", frozenset({"acme/api"}))
    assert sel.allows("acme/api") and not sel.allows("acme/web")
    assert not RepoScope("selected", frozenset()).allows("acme/api")


def test_connection_and_change_request_are_plain_values():
    now = datetime(2026, 11, 30, tzinfo=UTC)
    c = Connection("gl-1", "gitlab", "https://gitlab.example.com", "Work", "alice", RepoScope("all", frozenset()),
                   now, None, None)
    cr = ChangeRequest(ChangeRef("gl-1", "acme/api", 1), "t", "bob", "https://gitlab.example.com/acme/api/-/merge_requests/1",
                       "opened", False, "feat", "main", "", "abc", True)
    assert c.host_kind == "gitlab" and cr.ref.connection_id == c.id


def test_verdict_from_severities_and_worst():
    from mergewise.domain.finding import Severity
    from mergewise.domain.review import Verdict

    assert Verdict.for_severities([Severity.NIT, Severity.BLOCKER]) is Verdict.CRITICAL
    assert Verdict.for_severities([Severity.MINOR]) is Verdict.NEEDS_CHANGES
    assert Verdict.for_severities([]) is Verdict.NONE
    assert Verdict.worst([Verdict.NONE, Verdict.NEEDS_CHANGES]) is Verdict.NEEDS_CHANGES
    assert Verdict.worst([]) is Verdict.NONE


def test_connection_keeps_non_secret_token_facts():
    now = datetime(2026, 11, 30, tzinfo=UTC)
    c = Connection("gh-2", "github", "https://github.com", "GH", "alice", RepoScope("all"), now, None, None)
    assert (c.read_only, c.verified, c.scopes) == (None, False, ())
    c2 = Connection("gl-1", "gitlab", "https://gitlab.example.com", "GL", "alice", RepoScope("all"), now, None, None,
                    read_only=True, verified=True, scopes=("read_api",))
    assert c2.read_only and c2.verified and c2.scopes == ("read_api",)
