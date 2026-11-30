"""`mr-auto token set|check [--readonly]`."""
import io

from mergewise.legacy import cli, gitlab


def test_token_set_readonly_stores_under_readonly_account(monkeypatch, capsys):
    stored = []
    monkeypatch.setattr(gitlab.keyring, "set_password", lambda s, a, t: stored.append((s, a, t)))
    monkeypatch.setattr("sys.stdin", io.StringIO("ro-tok\n"))
    assert cli.main(["token", "set", "--readonly"]) == 0
    monkeypatch.setattr("sys.stdin", io.StringIO("w-tok\n"))
    assert cli.main(["token", "set"]) == 0
    assert stored == [("mr-review-gitlab", "readonly-token", "ro-tok"), ("mr-review-gitlab", "token", "w-tok")]


class FakeClient:
    scopes = ["read_api"]

    def __init__(self, transport=None, kind="write"):
        self.kind = kind

    def get(self, path, params=None, paginate=False):
        if path == "/user":
            return {"username": f"user-{self.kind}"}
        assert path == "/personal_access_tokens/self" and self.kind == "readonly"
        return {"scopes": FakeClient.scopes, "name": "mr-review-readonly"}


def test_token_check_readonly_prints_scopes_and_passes(monkeypatch, capsys):
    monkeypatch.setattr(gitlab, "Client", FakeClient)
    FakeClient.scopes = ["read_api", "read_repository"]
    assert cli.main(["token", "check", "--readonly"]) == 0
    out = capsys.readouterr().out
    assert "user-readonly" in out and "read_api" in out and "read_repository" in out and "read-only" in out


def test_token_check_readonly_fails_on_write_scope(monkeypatch, capsys):
    monkeypatch.setattr(gitlab, "Client", FakeClient)
    FakeClient.scopes = ["api"]
    assert cli.main(["token", "check", "--readonly"]) == 1
    assert "CAN WRITE" in capsys.readouterr().out


def test_token_check_write_unchanged(monkeypatch, capsys):
    monkeypatch.setattr(gitlab, "Client", FakeClient)
    assert cli.main(["token", "check"]) == 0
    assert capsys.readouterr().out.strip() == "user-write"
