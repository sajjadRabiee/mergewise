import json

import pytest

from mergewise.legacy import gitlab
from mergewise.legacy.gitlab import Client, GitLabError, TokenExpired


class FakeTransport:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def __call__(self, method, url, headers, body):
        self.calls.append((method, url, headers, body))
        status, hdrs, payload = self.responses.pop(0)
        return status, hdrs, json.dumps(payload).encode()


@pytest.fixture(autouse=True)
def _token(monkeypatch):
    monkeypatch.setattr(gitlab, "get_token", lambda kind="write": "t0k")


def test_401_raises_token_expired():
    c = Client(FakeTransport([(401, {}, {"message": "401 Unauthorized"})]))
    with pytest.raises(TokenExpired):
        c.get("/user")


def test_error_status_raises_gitlab_error():
    c = Client(FakeTransport([(404, {}, {})]))
    with pytest.raises(GitLabError) as e:
        c.get("/user")
    assert e.value.status == 404


def test_paginate_follows_next_page():
    t = FakeTransport([(200, {"x-next-page": "2"}, [1, 2]), (200, {"x-next-page": ""}, [3])])
    assert Client(t).get("/x", paginate=True) == [1, 2, 3]
    assert "page=2" in t.calls[1][1]


def test_project_path_is_url_encoded():
    t = FakeTransport([(200, {}, {"iid": 5})])
    Client(t).mr("acme/backend-api", 5)
    assert t.calls[0][1].endswith("/projects/acme%2Fbackend-api/merge_requests/5")
    assert t.calls[0][2]["PRIVATE-TOKEN"] == "t0k"


def test_compare_and_approve():
    t = FakeTransport([(200, {}, {}), (201, {}, {})])
    c = Client(t)
    c.compare("a/b", "s1", "s2")
    c.approve("a/b", 7)
    assert "/projects/a%2Fb/repository/compare?" in t.calls[0][1]
    assert "straight=true" in t.calls[0][1]
    assert t.calls[1][0] == "POST" and t.calls[1][1].endswith("/merge_requests/7/approve")


def test_token_falls_back_to_env(monkeypatch):
    monkeypatch.undo()
    monkeypatch.setattr(gitlab.keyring, "get_password", lambda s, a: None)
    monkeypatch.setenv("GITLAB_TOKEN", "envtok")
    assert gitlab.get_token() == "envtok"


def test_no_token_raises(monkeypatch):
    monkeypatch.undo()
    monkeypatch.setattr(gitlab.keyring, "get_password", lambda s, a: None)
    monkeypatch.delenv("GITLAB_TOKEN", raising=False)
    with pytest.raises(TokenExpired):
        gitlab.get_token()


def test_token_kind_selects_keychain_account(monkeypatch):
    monkeypatch.undo()
    seen = []
    monkeypatch.setattr(gitlab.keyring, "get_password", lambda s, a: seen.append((s, a)) or f"tok-{a}")
    assert gitlab.get_token() == "tok-token"
    assert gitlab.get_token("write") == "tok-token"
    assert gitlab.get_token("readonly") == "tok-readonly-token"
    assert seen == [("mr-review-gitlab", "token")] * 2 + [("mr-review-gitlab", "readonly-token")]


def test_readonly_token_never_falls_back_to_env(monkeypatch):
    monkeypatch.undo()
    monkeypatch.setattr(gitlab.keyring, "get_password", lambda s, a: None)
    monkeypatch.setenv("GITLAB_TOKEN", "envtok")
    with pytest.raises(TokenExpired):
        gitlab.get_token("readonly")
    with pytest.raises(ValueError):
        gitlab.get_token("admin")


def test_client_uses_its_token_kind(monkeypatch):
    monkeypatch.setattr(gitlab, "get_token", lambda kind="write": f"t-{kind}")
    t = FakeTransport([(200, {}, {}), (200, {}, {})])
    Client(t).get("/user")
    Client(t, kind="readonly").get("/personal_access_tokens/self")
    assert [c[2]["PRIVATE-TOKEN"] for c in t.calls] == ["t-write", "t-readonly"]


def test_readonly_scopes_check():
    assert gitlab.readonly_scopes_ok(["read_api"]) is True
    assert gitlab.readonly_scopes_ok(["read_api", "read_repository", "read_user"]) is True
    assert gitlab.readonly_scopes_ok(["api"]) is False
    assert gitlab.readonly_scopes_ok(["read_api", "write_repository"]) is False
    assert gitlab.readonly_scopes_ok([]) is False


def test_mr_versions_is_a_paginated_get():
    t = FakeTransport([(200, {"x-next-page": "2"}, [{"head_commit_sha": "a"}]),
                       (200, {}, [{"head_commit_sha": "b"}])])
    out = Client(t).mr_versions("a/b", 7)
    assert [v["head_commit_sha"] for v in out] == ["a", "b"]
    assert all(m == "GET" for m, *_ in t.calls)
    assert "/projects/a%2Fb/merge_requests/7/versions?" in t.calls[0][1] and "page=2" in t.calls[1][1]
