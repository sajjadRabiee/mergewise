"""The `mergewise` command: API client commands, `init`, and the reviewer-side `host` verbs."""
import argparse
import io
import json
import stat
import threading

import pytest

from mergewise.adapters.cli import __main__ as cli
from mergewise.adapters.cli.api_client import ApiClient
from mergewise.adapters.http_api.stub import make_stub_server
from mergewise.application.ports.code_host import Note, Thread
from mergewise.application.testing import fakes
from mergewise.domain.change_request import ChangeRef, ChangeRequest
from mergewise.domain.policies.classify import FileDiff

A = ChangeRef("gl-1", "acme/api", 12)


class Recorder:
    """An ApiClient transport that records calls and answers from a table."""

    def __init__(self, answers=None):
        self.calls = []
        self.answers = answers or {}

    def __call__(self, method, path, body):
        self.calls.append((method, path, body))
        return self.answers.get((method, path.split("?")[0]), (200, {}))


def run(argv, client=None, stdin="", env=None, host=None, git=None, secrets=None, monkeypatch=None):
    out, err = io.StringIO(), io.StringIO()
    code = cli.main(argv, client=client, stdin=io.StringIO(stdin), stdout=out, stderr=err, environ=env or {},
                    host_factory=(lambda c, t: host) if host else None, git=git, secrets=secrets)
    return code, out.getvalue(), err.getvalue()


def all_options(parser: argparse.ArgumentParser):
    for action in parser._actions:
        yield from action.option_strings
        if isinstance(action, argparse._SubParsersAction):
            for sub in action.choices.values():
                yield from all_options(sub)


def test_no_token_flag_exists():
    options = set(all_options(cli.build_parser()))
    assert "--token" not in options and not any(o.endswith("-token") for o in options)
    assert "--token-stdin" in options


def test_connections_add_reads_token_from_stdin():
    rec = Recorder({("POST", "/connections"): (201, {"id": "gl-1", "label": "Work", "has_write_token": True})})
    code, out, _ = run(["connections", "add", "--host", "gitlab", "--base-url", "https://gitlab.example.com",
                        "--label", "Work", "--scope", "selected", "--repo", "acme/api", "--token-stdin",
                        "--with-write"], client=ApiClient("http://x", "t", transport=rec),
                       stdin="tok-SECRET-read\ntok-SECRET-write\n")
    assert code == 0 and "gl-1" in out and "tok-SECRET" not in out
    method, path, body = rec.calls[0]
    assert (method, path) == ("POST", "/connections")
    assert body == {"host_kind": "gitlab", "base_url": "https://gitlab.example.com", "label": "Work",
                    "scope": "selected", "repos": ["acme/api"], "read_token": "tok-SECRET-read",
                    "write_token": "tok-SECRET-write"}


def test_connections_add_refused_prints_the_reason():
    rec = Recorder({("POST", "/connections"): (422, {"error": {"code": "read-token-can-write", "message": "m"}})})
    code, _, err = run(["connections", "add", "--host", "gitlab", "--base-url", "https://x", "--label", "L",
                        "--token-stdin"], client=ApiClient("http://x", "t", transport=rec), stdin="tok\n")
    assert code == 1 and "read-token-can-write" in err


def test_simple_commands_map_to_the_api():
    rec = Recorder({("GET", "/reviews"): (200, []), ("GET", "/reviews/7/log"): (200, "log text\n"),
                    ("POST", "/connections/gl-1/test"): (200, {"ok": True, "account": "alice", "error": None}),
                    ("GET", "/connections/gl-1/repos"): (200, {"repos": [], "next_page": None}),
                    ("PUT", "/settings"): (200, {"tick_s": 120, "settle_s": 300})})
    client = ApiClient("http://x", "t", transport=rec)
    for argv in (["check-now"], ["review-now", "gl-1:acme/api:12"], ["connections", "rm", "gl-1"],
                 ["connections", "test", "gl-1"], ["connections", "scope", "gl-1", "selected", "--repo", "acme/api"],
                 ["repos", "ls", "gl-1", "--query", "api"], ["reviews", "ls", "--limit", "5"],
                 ["reviews", "log", "7"], ["settings", "set", "--tick-s", "120", "--settle-s", "300"]):
        assert run(argv, client=client)[0] == 0, argv
    assert [c[:2] for c in rec.calls] == [
        ("POST", "/check-now"), ("POST", "/change-requests/gl-1%3Aacme%2Fapi%3A12/review-now"),
        ("DELETE", "/connections/gl-1"), ("POST", "/connections/gl-1/test"), ("PATCH", "/connections/gl-1"),
        ("GET", "/connections/gl-1/repos?query=api"), ("GET", "/reviews?limit=5"), ("GET", "/reviews/7/log"),
        ("PUT", "/settings")]
    assert rec.calls[4][2] == {"scope": "selected", "repos": ["acme/api"]}
    assert rec.calls[-1][2] == {"tick_s": 120, "settle_s": 300}


def test_status_against_stub():
    server = make_stub_server(port=0)
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        client = ApiClient(f"http://127.0.0.1:{server.server_address[1]}/api/v1", "any")
        code, out, _ = run(["status"], client=client)
        assert code == 0 and "running" in out and "acme/api!12" in out and "Work GitLab" in out
        code, out, _ = run(["--json", "status"], client=client)
        assert json.loads(out)["service"]["running_review_id"] == 42
    finally:
        server.shutdown()
        server.server_close()


def test_init_writes_config_and_api_token(tmp_path):
    code, _out, _ = run(["init"], env={"MERGEWISE_HOME": str(tmp_path)})
    assert code == 0 and (tmp_path / "config.toml").is_file()
    text = (tmp_path / "config.toml").read_text()
    assert '# cors_origins = ["http://localhost:5173"]' in text and "dashboard_dir" in text
    token = tmp_path / "api-token"
    assert stat.S_IMODE(token.stat().st_mode) == 0o600
    first = token.read_text()
    run(["init"], env={"MERGEWISE_HOME": str(tmp_path)})
    assert token.read_text() == first  # never rotated by a second init


HOST_ENV = {"MERGEWISE_READ_TOKEN": "tok-SECRET-read", "MERGEWISE_CONNECTION_ID": "gl-1",
            "MERGEWISE_HOST_KIND": "gitlab", "MERGEWISE_BASE_URL": "https://gitlab.example.com",
            "MERGEWISE_WORK_DIR": "/w/7"}


def fake_host():
    cr = ChangeRequest(A, "Add limits", "bob", "https://gitlab.example.com/acme/api/-/merge_requests/12", "opened",
                       False, "feat", "main", "Why.", "H1", True)
    host = fakes.FakeCodeHost(change_requests={A: cr})
    host.compares[("acme/api", "S", "H1")] = [FileDiff("a.py", "@@ -1 +1 @@\n-x\n+y\n", "a.py")]
    host.threads = {A: [Thread("t1", (Note("1", "alice", "1", "Hmm.", __import__("datetime").datetime(2026, 11, 30)),))]}
    return host


class Boom:
    def __call__(self, *a, **k):
        raise AssertionError("host verbs never call the API")


def test_host_fetch_uses_env_token_not_api():
    seen = {}
    host = fake_host()

    def factory(connection, token):
        seen.update(connection=connection, token=token)
        return host

    out, err = io.StringIO(), io.StringIO()
    code = cli.main(["host", "fetch", A.key], client=Boom(), stdin=io.StringIO(), stdout=out, stderr=err,
                    environ=HOST_ENV, host_factory=factory)
    assert code == 0, err.getvalue()
    data = json.loads(out.getvalue())
    assert seen["token"] == "tok-SECRET-read" and seen["connection"].base_url == "https://gitlab.example.com"
    assert data["title"] == "Add limits" and data["diff_refs"] == {"base_sha": "B", "start_sha": "S", "head_sha": "H1"}
    assert data["changes"][0]["old_path"] == "a.py" and "tok-SECRET" not in out.getvalue()


def test_host_verbs_need_the_whole_reviewer_env_inside_a_review():
    code, _, err = run(["host", "fetch", A.key], env={"MERGEWISE_READ_TOKEN": "t"}, host=fake_host(), client=Boom())
    assert code == 2 and "MERGEWISE_CONNECTION_ID" in err


def test_host_verbs_outside_a_review_need_a_known_connection():
    rec = Recorder({("GET", "/connections"): (200, [])})
    code, _, err = run(["host", "fetch", A.key], env={}, host=fake_host(),
                       client=ApiClient("http://x", "t", transport=rec), secrets=fakes.InMemorySecretStore())
    assert code == 2 and "no connection gl-1" in err


def test_the_suite_cannot_reach_a_real_service():
    with pytest.raises(AssertionError, match="127.0.0.1:8766"):
        ApiClient("http://127.0.0.1:8766/api/v1", "t").call("GET", "/connections")
    import socket

    with pytest.raises(AssertionError, match="example.com:443"):
        socket.create_connection(("example.com", 443), timeout=1)
    with pytest.raises(AssertionError):
        socket.socket().connect(("10.0.0.1", 80))


def test_host_threads():
    code, out, _ = run(["host", "threads", A.key], env=HOST_ENV, host=fake_host(), client=Boom())
    assert code == 0 and json.loads(out)[0]["notes"][0]["body"] == "Hmm."


def test_host_clone_makes_a_bare_blobless_clone_in_the_work_dir(tmp_path):
    calls = []

    def git(argv, env):
        calls.append(argv)
        return 0, ""

    env = {**HOST_ENV, "MERGEWISE_WORK_DIR": str(tmp_path)}
    code, out, _ = run(["host", "clone", A.key], env=env, host=fake_host(), git=git, client=Boom())
    assert code == 0 and out.strip() == str(tmp_path / "acme-api-12")
    assert calls[0] == ["git", "clone", "--bare", "--filter=blob:none", "https://gitlab.example.com/acme/api.git",
                        str(tmp_path / "acme-api-12")]
    assert calls[1] == ["git", "-C", str(tmp_path / "acme-api-12"), "fetch", "origin",
                        "+refs/merge-requests/12/head:refs/mr/12"]
    assert not any("tok-SECRET" in a for c in calls for a in c)


def test_host_post_uses_the_write_token_from_the_secret_store(tmp_path):
    host = fake_host()
    secrets = fakes.InMemorySecretStore()
    secrets.put("gl-1", "write", "tok-SECRET-write")
    tokens = []
    payload = tmp_path / "payload.json"
    payload.write_text(json.dumps({"comments": [{"file": "a.py", "line": 1, "body": "Fix."},
                                                {"file": "b.py", "body": "File note."}], "summary": "Sum."}))
    rec = Recorder({("GET", "/connections"): (200, [{"id": "gl-1", "host_kind": "gitlab",
                                                     "base_url": "https://gitlab.example.com", "label": "W"}])})
    out, err = io.StringIO(), io.StringIO()
    code = cli.main(["host", "post", A.key, str(payload)], client=ApiClient("http://x", "t", transport=rec),
                    stdin=io.StringIO(), stdout=out, stderr=err, environ={},
                    host_factory=lambda c, t: (tokens.append(t), host)[1], secrets=secrets)
    assert code == 0, err.getvalue()
    assert tokens == ["tok-SECRET-write"] and [p[0] for p in host.posted] == ["inline", "summary", "summary"]
    result = json.loads(out.getvalue())
    assert result["inline_posted"] == 1 and result["fallback_notes"] == 1 and result["summary_note_id"]


def test_host_post_refused_inside_a_review_sandbox(tmp_path):
    payload = tmp_path / "p.json"
    payload.write_text("{}")
    code, _, err = run(["host", "post", A.key, str(payload)], env={**HOST_ENV, "MERGEWISE_REVIEWER": "1"},
                       host=fake_host())
    assert code == 2 and "review" in err


def test_dev_stub_parses_port():
    args = cli.build_parser().parse_args(["dev-stub", "--port", "9999"])
    assert args.command == "dev-stub" and args.port == 9999


@pytest.mark.parametrize("argv", [["connections"], ["reviews"], ["host"]])
def test_groups_need_a_subcommand(argv):
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(argv)


def test_serve_port_overrides_config(monkeypatch, tmp_path):
    seen = {}
    monkeypatch.setattr("mergewise.main.serve", lambda cfg: seen.setdefault("port", cfg.port))
    code, _, _ = run(["serve", "--port", "18999"], env={"MERGEWISE_HOME": str(tmp_path)})
    assert code == 0 and seen["port"] == 18999
    seen.clear()
    (tmp_path / "config.toml").write_text("port = 18000\n")
    run(["serve"], env={"MERGEWISE_HOME": str(tmp_path)})
    assert seen["port"] == 18000


def test_review_now_scope_flags():
    rec = Recorder()
    client = ApiClient("http://x", "t", transport=rec)
    run(["review-now", "gl-1:acme/api:12"], client=client)
    run(["review-now", "gl-1:acme/api:12", "--full"], client=client)
    assert rec.calls[0][2] is None and rec.calls[1][2] == {"scope": "full"}


def test_status_marks_new_changes():
    state = {"service": {"paused": False, "pause_reason": None, "next_tick_at": None, "running_review_id": None},
             "connections": [], "queue": [
                 {"display_ref": "acme/api!12", "status": "reviewed", "title": "T", "changed_since_review": True},
                 {"display_ref": "acme/web!3", "status": "settle", "title": "U", "changed_since_review": False}]}
    _, out, _ = run(["status"], client=ApiClient("http://x", "t", transport=Recorder({("GET", "/state"): (200, state)})))
    line_new = next(x for x in out.splitlines() if "acme/api!12" in x)
    line_old = next(x for x in out.splitlines() if "acme/web!3" in x)
    assert "new changes" in line_new and "new changes" not in line_old


def test_connections_add_with_a_chosen_id():
    rec = Recorder({("POST", "/connections"): (201, {"id": "work", "label": "W", "has_write_token": False})})
    run(["connections", "add", "--id", "work", "--host", "gitlab", "--base-url", "https://x", "--label", "W",
         "--token-stdin"], client=ApiClient("http://x", "t", transport=rec), stdin="tok\n")
    assert rec.calls[0][2]["id"] == "work"
