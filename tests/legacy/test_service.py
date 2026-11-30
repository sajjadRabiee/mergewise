import json
import os
import time
from datetime import datetime

import pytest

from mergewise.legacy import db, gitlab, service

NOW = 1_800_000_000.0
LOCAL = {"Host": "127.0.0.1:8766"}


def stamp(t):
    return datetime.fromtimestamp(t).isoformat()


@pytest.fixture
def conn(tmp_path):
    c = db.connect(tmp_path / "t.sqlite")
    yield c
    c.close()


@pytest.fixture
def connect(tmp_path):
    return lambda: db.connect(tmp_path / "t.sqlite")


def last_run(conn, job):
    return conn.execute("SELECT * FROM runs WHERE job=? ORDER BY id DESC LIMIT 1", (job,)).fetchone()


def add_review(conn, status="done", heads=None, set_id=None, finished=None, tab=None, pid=None, started=None):
    return conn.execute(
        "INSERT INTO reviews(set_id, kind, status, heads_json, started_at, finished_at, herdr_tab, pid) "
        "VALUES (?, 'auto', ?, ?, ?, ?, ?, ?)",
        (set_id, status, json.dumps(heads or {}), stamp(started or NOW), finished, tab, pid)).lastrowid


def add_comment(conn, rid, project, iid, severity, posted=True):
    conn.execute("INSERT INTO comments(review_id, project, iid, severity, rule, posted_at) VALUES (?,?,?,?,?,?)",
                 (rid, project, iid, severity, "style:dto", stamp(NOW) if posted else None))
    conn.commit()


def test_token_expired_sets_pause_and_resumes(conn):
    def expired():
        raise gitlab.TokenExpired("401")

    service.run_job(conn, "review", expired, NOW)
    assert db.get_state(conn, "paused_reason") == "token"
    assert last_run(conn, "review")["result"] == "paused"

    ran = []
    # still expired: probe fails, job is not run, stays paused
    service.run_job(conn, "review", lambda: ran.append(1), NOW, probe=expired)
    assert ran == [] and db.get_state(conn, "paused_reason") == "token"
    # token fixed: probe succeeds, pause cleared, job runs
    service.run_job(conn, "review", lambda: ran.append(1), NOW, probe=lambda: None)
    assert ran == [1] and db.get_state(conn, "paused_reason") is None
    assert last_run(conn, "review")["result"] == "ok"


def test_keychain_error_pauses_with_keychain_reason(conn):
    def locked():
        raise service.KeychainError("locked")

    service.run_job(conn, "learn", locked, NOW)
    assert db.get_state(conn, "paused_reason") == "keychain"


def test_make_client_wraps_keyring_failure(monkeypatch):
    def boom(*a):
        raise RuntimeError("locked")

    monkeypatch.setattr("mergewise.legacy.gitlab.keyring.get_password", boom)
    with pytest.raises(service.KeychainError):
        service.make_client("readonly")
    monkeypatch.setattr("mergewise.legacy.gitlab.keyring.get_password", lambda *a: None)
    with pytest.raises(service.KeychainError):
        service.make_client("readonly")


def test_job_error_recorded_and_service_continues(conn):
    def bad():
        raise ValueError("boom")

    service.run_job(conn, "review", bad, NOW)
    r = last_run(conn, "review")
    assert r["result"] == "error" and "boom" in r["error"]
    assert db.get_state(conn, "paused_reason") is None
    service.run_job(conn, "learn", lambda: {"x": 1}, NOW)
    assert last_run(conn, "learn")["result"] == "ok"


def test_run_cycle_uses_readonly_client_and_own_connections(connect, monkeypatch):
    kinds, conns = [], []
    monkeypatch.setattr("mergewise.legacy.service.review.tick", lambda c, cl, n, **k: conns.append(c) or {})
    monkeypatch.setattr("mergewise.legacy.service.learn.tick", lambda c, cl, n, **k: conns.append(c) or {})
    service.run_cycle(NOW, connect=connect, client_factory=lambda k: kinds.append(k) or object())
    assert kinds == ["readonly", "readonly"] and conns[0] is not conns[1]


def test_startup_recovery_stalls_orphans(conn):
    dead = add_review(conn, "running", pid=111, started=NOW - 60)
    gone = add_review(conn, "running", tab="t-gone", started=NOW - 60)
    alive = add_review(conn, "running", pid=222, started=NOW - 60)
    old = add_review(conn, "running", pid=222, started=NOW - 5000)
    conn.commit()
    herdr = lambda argv: (0, json.dumps({"result": {"tabs": []}}))
    service.startup_recovery(conn, NOW, herdr=herdr, pid_alive=lambda p: p == 222, kill=lambda *a: None)
    st = {r["id"]: r["status"] for r in conn.execute("SELECT id, status FROM reviews")}
    assert st[dead] == st[gone] == st[old] == "stalled"
    assert st[alive] == "running"
    assert conn.execute("SELECT 1 FROM reviews WHERE status='running' AND id!=?", (alive,)).fetchone() is None


def test_prune_only_old_finished_review_dirs(conn, tmp_path):
    work, tmpr = tmp_path / "work", tmp_path / "tmp"
    old = add_review(conn, "done", finished=stamp(NOW - 90000))
    fresh = add_review(conn, "done", finished=stamp(NOW - 100))
    running = add_review(conn, "running")
    conn.commit()
    for name in (str(old), str(fresh), str(running), "999", "other"):
        (work / name).mkdir(parents=True)
    for name in (f"mrr{old}", f"mrr{fresh}", "mrr999", "keep"):
        (tmpr / name).mkdir(parents=True)
    service.prune_workdirs(conn, NOW, work_root=work, tmp_root=tmpr)
    assert sorted(p.name for p in work.iterdir()) == sorted([str(fresh), str(running), "999", "other"])
    assert sorted(p.name for p in tmpr.iterdir()) == sorted([f"mrr{fresh}", "mrr999", "keep"])


def test_api_state_shape(conn):
    rid = add_review(conn, "done", {"p/x!1": "h"})
    add_comment(conn, rid, "p/x", 1, "minor")
    conn.execute("INSERT INTO lessons(file, heading, text) VALUES ('f','h','t')")
    conn.commit()
    service.run_job(conn, "review", lambda: {}, NOW)
    st = service.api_state(conn)
    assert set(st) == {"paused_reason", "last_runs", "queue", "reviews", "comments", "lessons", "rule_stats", "my_mrs",
                       "last_review_tick", "schedule"}
    assert set(st["last_runs"]) == {"review", "learn"} and st["last_runs"]["review"]["result"] == "ok"
    assert st["last_runs"]["learn"] is None
    assert st["comments"][0]["outcome"] == "open" and len(st["lessons"]) == 1
    assert st["rule_stats"] == [{"rule": "style:dto", "project": "p/x", "accepted": 0, "rejected": 0,
                                 "answered": 0, "ignored": 0, "open": 1}]
    json.dumps(st)


def test_retry_clears_set_heads(conn):
    sid = conn.execute("INSERT INTO sets(key, members_json, last_reviewed_heads_json) "
                       "VALUES ('k','[\"p/x!1\"]','{\"p/x!1\":\"h\"}')").lastrowid
    conn.execute("INSERT INTO mrs(project, iid, head_sha) VALUES ('p/x', 1, 'h')")
    done = add_review(conn, "done", {"p/x!1": "h"}, set_id=sid)
    rid = add_review(conn, "stalled", {"p/x!1": "h"}, set_id=sid)
    conn.commit()
    assert service.api_retry(conn, {"review_id": done})[0] == 409
    assert service.api_retry(conn, {"review_id": rid}) == (200, {"ok": True})
    assert conn.execute("SELECT last_reviewed_heads_json FROM sets").fetchone()[0] == "{}"


# ---- Retry only re-opens the latest failed/stalled review of a set, at the heads the set has now ----

A = "p/x!1"


def retry_set(conn, current="H2", last=None):
    """A one-member set whose MR is at `current` (settled long ago), last reviewed at `last`."""
    from mergewise.legacy.sets import set_key

    conn.execute("INSERT INTO mrs(project, iid, head_sha, head_seen_at, state, is_mine_reviewer) "
                 "VALUES ('p/x', 1, ?, 0, 'opened', 1)", (current,))
    sid = conn.execute("INSERT INTO sets(key, members_json, last_reviewed_heads_json) VALUES (?, ?, ?)",
                       (set_key([A]), json.dumps([A]), json.dumps(last or {}))).lastrowid
    conn.commit()
    return sid


def due(conn):
    from mergewise.legacy import select

    return select.due_sets(conn, [[A]], NOW)


def test_retry_refuses_non_latest_review(conn):
    sid = retry_set(conn)
    old = add_review(conn, "failed", {A: "H2"}, set_id=sid)
    new = add_review(conn, "failed", {A: "H2"}, set_id=sid)
    conn.commit()
    s, body = service.api_retry(conn, {"review_id": old})
    assert s == 409 and "latest" in body["error"]
    assert conn.execute("SELECT retry_requested_at FROM reviews WHERE id=?", (old,)).fetchone()[0] is None
    assert service.api_retry(conn, {"review_id": new}) == (200, {"ok": True})


def test_retry_refuses_when_heads_moved_on(conn):
    sid = retry_set(conn, current="H2", last={A: "H0"})
    rid = add_review(conn, "failed", {A: "H1"}, set_id=sid)
    conn.commit()
    s, body = service.api_retry(conn, {"review_id": rid})
    assert s == 409 and "heads" in body["error"]
    assert conn.execute("SELECT last_reviewed_heads_json FROM sets").fetchone()[0] == json.dumps({A: "H0"})


@pytest.mark.parametrize("error", ["hand-reviewed", f"not-mine: {A} not marked as the user's in this review",
                                   "secret-in-payload"])
def test_retry_refuses_advance_type_refusals(conn, error):
    """record counted these heads as reviewed on purpose: Retry must not make the set due again."""
    sid = retry_set(conn, current="H2", last={A: "H2"})
    rid = add_review(conn, "failed", {A: "H2"}, set_id=sid)
    conn.execute("UPDATE reviews SET error=? WHERE id=?", (error, rid))
    conn.execute("UPDATE mrs SET last_reviewed_head='H2'")
    conn.commit()
    s, body = service.api_retry(conn, {"review_id": rid})
    assert s == 409 and error.split(":")[0] in body["error"]
    assert conn.execute("SELECT last_reviewed_heads_json FROM sets").fetchone()[0] == json.dumps({A: "H2"})
    assert conn.execute("SELECT last_reviewed_head FROM mrs").fetchone()[0] == "H2"
    assert due(conn) == []


def test_retry_accepts_latest_failed_nothing_landed(conn):
    sid = retry_set(conn, current="H2")
    rid = add_review(conn, "failed", {A: "H2"}, set_id=sid)
    conn.execute("UPDATE reviews SET posted_at=? WHERE id=?", (stamp(NOW), rid))
    conn.commit()
    assert service.api_retry(conn, {"review_id": rid}) == (409, {"error": "posting-started"})
    assert due(conn) == []
    conn.execute("UPDATE reviews SET nothing_landed=1 WHERE id=?", (rid,))  # record: every POST failed
    conn.commit()
    assert service.api_retry(conn, {"review_id": rid}) == (200, {"ok": True})
    assert due(conn) == [A]


def test_retry_probe_stalled_posting_review_behind_a_done_one(conn):
    """Reviewer's probe: stalled with posted_at at H1, then done at H2, MR now at H2: Retry of the stale one is
    refused and the set stays not due."""
    sid = retry_set(conn, current="H2", last={A: "H2"})
    stale = add_review(conn, "stalled", {A: "H1"}, set_id=sid)
    conn.execute("UPDATE reviews SET posted_at=? WHERE id=?", (stamp(NOW - 900), stale))
    add_review(conn, "done", {A: "H2"}, set_id=sid)
    conn.execute("UPDATE mrs SET last_reviewed_head='H2'")
    conn.commit()
    assert service.api_retry(conn, {"review_id": stale})[0] == 409
    assert due(conn) == []


class FakeWrite:
    def __init__(self):
        self.calls = []

    def approve(self, project, iid):
        self.calls.append((project, iid))


def post(connect, path, body, fake=None, headers=None):
    h = {**LOCAL, **({"X-MR-Review": "1"} if headers is None else headers)}
    fake = fake or FakeWrite()
    kinds = []
    out = service.dispatch("POST", path, h, json.dumps(body).encode(), connect=connect,
                           client_factory=lambda k: kinds.append(k) or fake)
    return out[0], json.loads(out[2]), fake, kinds


def test_approve_only_via_post(conn, connect):
    rid = add_review(conn, "done", {"p/x!1": "h"})
    conn.commit()
    fake = FakeWrite()
    status, _, _ = service.dispatch("GET", "/api/approve", LOCAL, b"", connect=connect,
                                    client_factory=lambda k: fake)
    assert status == 405 and fake.calls == []
    # no CSRF header
    s, _, f, _ = post(connect, "/api/approve", {"project": "p/x", "iid": 1}, fake, headers={})
    assert s == 403 and fake.calls == []
    # latest review done, nothing severe posted: approves, with the write client
    s, _, f, kinds = post(connect, "/api/approve", {"project": "p/x", "iid": 1}, fake)
    assert s == 200 and fake.calls == [("p/x", 1)] and kinds == ["write"]


def test_approve_refused_when_not_done_or_blocker_posted(conn, connect):
    rid = add_review(conn, "stalled", {"p/x!1": "h"})
    conn.commit()
    s, body, f, _ = post(connect, "/api/approve", {"project": "p/x", "iid": 1})
    assert s == 409 and f.calls == []
    # unknown MR
    s, _, f, _ = post(connect, "/api/approve", {"project": "p/y", "iid": 9})
    assert s == 409 and f.calls == []
    done = add_review(conn, "done", {"p/x!1": "h"})
    add_comment(conn, done, "p/x", 1, "major")
    s, body, f, _ = post(connect, "/api/approve", {"project": "p/x", "iid": 1})
    assert s == 409 and "major" in body["error"] and f.calls == []
    # an unposted blocker (refuted/skipped) does not count; a posted minor does not either
    done2 = add_review(conn, "done", {"p/x!1": "h"})
    add_comment(conn, done2, "p/x", 1, "blocker", posted=False)
    add_comment(conn, done2, "p/x", 1, "minor")
    s, _, f, _ = post(connect, "/api/approve", {"project": "p/x", "iid": 1})
    assert s == 200 and f.calls == [("p/x", 1)]


def test_post_endpoints_need_header(conn, connect):
    for path in ("/api/retry", "/api/undo", "/api/focus", "/api/approve"):
        s, _, _, _ = post(connect, path, {}, headers={"X-MR-Review": "0"})
        assert s == 403


def test_get_root_placeholder_and_state(connect, monkeypatch, tmp_path):
    monkeypatch.setattr("mergewise.legacy.service.INDEX", tmp_path / "missing.html")
    s, ctype, body = service.dispatch("GET", "/", LOCAL, b"", connect=connect)
    assert s == 200 and ctype.startswith("text/html") and b"service" in body
    (tmp_path / "i.html").write_text("<h1>hi</h1>")
    monkeypatch.setattr("mergewise.legacy.service.INDEX", tmp_path / "i.html")
    assert service.dispatch("GET", "/", LOCAL, b"", connect=connect)[2] == b"<h1>hi</h1>"
    assert json.loads(service.dispatch("GET", "/api/state", LOCAL, b"", connect=connect)[2])["paused_reason"] is None
    assert float(json.loads(service.dispatch("GET", "/version", LOCAL, b"")[2])["version"]) > 0


def test_server_binds_localhost_only():
    server = service.make_server(0)
    try:
        assert server.server_address[0] == "127.0.0.1"
    finally:
        server.server_close()


def test_retry_refuses_review_with_posted_at(conn):
    sid = conn.execute("INSERT INTO sets(key, members_json, last_reviewed_heads_json) VALUES ('k','[]','{\"a\":\"h\"}')").lastrowid
    rid = add_review(conn, "failed", {}, set_id=sid)
    conn.execute("UPDATE reviews SET posted_at=? WHERE id=?", (stamp(NOW), rid))
    conn.commit()
    s, body = service.api_retry(conn, {"review_id": rid})
    assert s == 409 and body["error"] == "posting-started"
    assert conn.execute("SELECT last_reviewed_heads_json FROM sets").fetchone()[0] != "{}"


def test_retry_without_set_returns_409(conn):
    rid = add_review(conn, "stalled", {}, set_id=None)
    conn.commit()
    assert service.api_retry(conn, {"review_id": rid})[0] == 409


def test_retry_list_review_id_400(conn, connect):
    assert post(connect, "/api/retry", {"review_id": [1]})[0] == 400
    assert post(connect, "/api/retry", {"review_id": True})[0] == 400


def test_focus_dict_review_id_400(conn, connect):
    assert post(connect, "/api/focus", {"review_id": {"a": 1}})[0] == 400


@pytest.fixture
def live(tmp_path, monkeypatch):
    import threading

    monkeypatch.setattr("mergewise.legacy.config.DB_PATH", tmp_path / "live.sqlite")
    server = service.make_server(0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server.server_address
    server.shutdown()
    server.server_close()


def raw_request(addr, data: bytes, host=True) -> bytes:
    import socket

    if host:  # what a browser sends for http://127.0.0.1:<port>/
        line, rest = data.split(b"\r\n", 1)
        data = line + f"\r\nHost: 127.0.0.1:{addr[1]}".encode() + b"\r\n" + rest

    with socket.create_connection(addr, timeout=5) as s:
        s.sendall(data)
        out = b""
        while chunk := s.recv(4096):
            out += chunk
    return out


def test_bad_content_length_400(live):
    assert live[0] == "127.0.0.1"
    out = raw_request(live, b"POST /api/retry HTTP/1.0\r\nX-MR-Review: 1\r\nContent-Length: abc\r\n\r\n")
    assert out.startswith(b"HTTP/1.0 400")
    out = raw_request(live, b"POST /api/retry HTTP/1.0\r\nX-MR-Review: 1\r\nContent-Length: 999999\r\n\r\n")
    assert out.startswith(b"HTTP/1.0 413")
    out = raw_request(live, b"GET /api/state HTTP/1.0\r\n\r\n")
    assert out.startswith(b"HTTP/1.0 200")


def test_internal_error_returns_500(live, monkeypatch, capsys):
    def boom(*a, **k):
        raise RuntimeError("kaput")

    monkeypatch.setattr("mergewise.legacy.service.dispatch", boom)
    out = raw_request(live, b"GET /api/state HTTP/1.0\r\n\r\n")
    assert out.startswith(b"HTTP/1.0 500") and b'"internal"' in out
    assert "kaput" in capsys.readouterr().err


def test_review_job_stores_last_tick_result(connect, monkeypatch):
    out = {"seen": 2, "due": ["a!1"], "started": None, "blocked": ["a!1"]}
    monkeypatch.setattr("mergewise.legacy.service.review.tick", lambda c, cl, n, **k: out)
    monkeypatch.setattr("mergewise.legacy.service.learn.tick", lambda c, cl, n, **k: {})
    service.run_cycle(NOW, connect=connect, client_factory=lambda k: object())
    c = connect()
    assert service.api_state(c)["last_review_tick"] == out


def test_write_token_pause_probes_write_and_keeps_other_jobs_running(conn):
    db.set_state(conn, "paused_reason", "write-token")
    ran, probed = [], []

    def dead():
        probed.append("write")
        raise gitlab.TokenExpired("401")
    # the read-only probe must not clear a write-token pause; the job itself still runs (reap, learn)
    service.run_job(conn, "review", lambda: ran.append(1), NOW, probe=lambda: None, write_probe=dead)
    assert probed == ["write"] and ran == [1] and db.get_state(conn, "paused_reason") == "write-token"
    service.run_job(conn, "learn", lambda: ran.append(2), NOW, probe=lambda: None,
                    write_probe=lambda: (_ for _ in ()).throw(service.KeychainError("locked")))
    assert ran == [1, 2] and db.get_state(conn, "paused_reason") == "write-token"
    # `mr-auto token set` fixed it: the write probe succeeds and the pause clears
    service.run_job(conn, "review", lambda: ran.append(3), NOW, probe=lambda: None, write_probe=lambda: None)
    assert ran == [1, 2, 3] and db.get_state(conn, "paused_reason") is None


def test_default_write_probe_is_token_check(monkeypatch):
    seen = []

    class C:
        def get(self, path):
            seen.append(path)
            return {"username": "s"}
    monkeypatch.setattr(service, "make_client", lambda kind, transport=None: seen.append(kind) or C())
    service._default_write_probe()
    assert seen == ["write", "/user"]


def test_dashboard_has_write_token_banner():
    html = service.INDEX.read_text(encoding="utf-8")
    assert 'r === "write-token"' in html and "GitLab write token expired — run: " in html
    assert 'TOKEN_CMD = "python -m mergewise.legacy.cli token set"' in html


def test_learn_cycle_passes_the_time_budget(connect, monkeypatch):
    seen = {}
    monkeypatch.setattr("mergewise.legacy.service.learn.tick", lambda c, cl, n, **k: seen.update(k) or {})
    service.learn_cycle(NOW, connect=connect, client_factory=lambda k: object())
    assert seen["budget_s"] == service.LEARN_BUDGET_S == 240


def test_learn_runs_on_its_own_thread():
    """I7b: a review cycle that never returns does not stop the learn cycle."""
    import threading

    stop, release, in_review, learned = (threading.Event() for _ in range(4))
    order = []

    def review_cycle():
        order.append("review")
        in_review.set()
        release.wait(5)

    threads = service.start_loops(stop, 0.01, review=review_cycle, learn_=learned.set,
                                  recover=lambda: order.append("recover"))
    try:
        assert in_review.wait(2)
        learned.clear()
        assert learned.wait(2), "learn never ran while review was busy"
        assert order == ["recover", "review"]
        assert {t.name for t in threads} == {"review-loop", "learn-loop"}
    finally:
        stop.set()
        release.set()
        for t in threads:
            t.join(2)


def test_requests_with_a_foreign_host_are_refused(connect):
    """M3: DNS rebinding: a page on evil.example resolving to 127.0.0.1 sends Host: evil.example:8766."""
    for host in ("evil.example:8766", "127.0.0.1:9999", "localhost", None):
        h = {} if host is None else {"Host": host}
        assert service.dispatch("GET", "/api/state", h, b"", connect=connect)[0] == 403, host
        s, _, _ = service.dispatch("POST", "/api/undo", {**h, "X-MR-Review": "1"}, b"{}", connect=connect)
        assert s == 403
    for host in ("127.0.0.1:8766", "localhost:8766"):
        assert service.dispatch("GET", "/api/state", {"Host": host}, b"", connect=connect)[0] == 200
    assert service.dispatch("GET", "/version", {"Host": "localhost:9000"}, b"", port=9000)[0] == 200


def test_live_server_checks_host_against_its_own_port(live):
    assert raw_request(live, b"GET /version HTTP/1.0\r\n\r\n").startswith(b"HTTP/1.0 200")
    out = raw_request(live, b"GET /version HTTP/1.0\r\nHost: evil.example\r\n\r\n", host=False)
    assert out.startswith(b"HTTP/1.0 403")


def test_write_keychain_pause_cleared_only_by_reading_the_write_item(conn):
    """Ruling B: record could not read the write token's Keychain item. The read-only probe working says nothing
    about that item, so only a probe that reads the write item clears the pause."""
    db.set_state(conn, "paused_reason", "write-keychain")
    ran, probed = [], []

    def denied():
        probed.append("write-item")
        raise service.KeychainError("denied")
    service.run_job(conn, "review", lambda: ran.append(1), NOW, probe=lambda: probed.append("readonly"),
                    write_keychain_probe=denied)
    assert probed == ["write-item"] and ran == [1] and db.get_state(conn, "paused_reason") == "write-keychain"
    service.run_job(conn, "review", lambda: ran.append(2), NOW, probe=lambda: None, write_keychain_probe=lambda: None)
    assert ran == [1, 2] and db.get_state(conn, "paused_reason") is None


def test_default_write_keychain_probe_reads_the_write_item(monkeypatch):
    seen = []
    monkeypatch.setattr("mergewise.legacy.gitlab.get_token", lambda kind="write": seen.append(kind) or "t")
    service._default_write_keychain_probe()
    assert seen == ["write"]
    monkeypatch.undo()
    monkeypatch.setattr("mergewise.legacy.gitlab.keyring.get_password", lambda *a: (_ for _ in ()).throw(RuntimeError("no")))
    with pytest.raises(service.KeychainError):
        service._default_write_keychain_probe()


def test_dashboard_has_write_keychain_banner():
    html = service.INDEX.read_text(encoding="utf-8")
    assert 'r === "write-keychain"' in html
    assert ("Keychain denied access to the GitLab write token — unlock the login Keychain / click Always Allow"
            in html)


@pytest.mark.parametrize("write_reason", ["write-token", "write-keychain"])
@pytest.mark.parametrize("readonly_failure,name", [(gitlab.TokenExpired("401 from GitLab"), "TokenExpired"),
                                                   (service.KeychainError("locked"), "KeychainError")])
def test_readonly_failure_keeps_a_write_pause(conn, write_reason, readonly_failure, name):
    """The write pause (and its banner) stays: only its own probe clears it. The read-only failure is in runs."""
    db.set_state(conn, "paused_reason", write_reason)

    def job():
        raise readonly_failure
    still_dead = lambda: (_ for _ in ()).throw(service.KeychainError("still"))
    service.run_job(conn, "learn", job, NOW, probe=lambda: None, write_probe=still_dead,
                    write_keychain_probe=still_dead)
    assert db.get_state(conn, "paused_reason") == write_reason
    r = last_run(conn, "learn")
    assert r["result"] == "error" and r["error"].startswith(f"{name}: ")
    # once the write side works again, the next read-only failure pauses as usual
    service.run_job(conn, "learn", job, NOW, probe=lambda: None, write_probe=lambda: None,
                    write_keychain_probe=lambda: None)
    assert db.get_state(conn, "paused_reason") == ("token" if name == "TokenExpired" else "keychain")


# ---- Review now / Check GitLab now ----

import threading  # noqa: E402

from mergewise.legacy import select  # noqa: E402


def mr_row(conn, iid=1, mine=1, state="opened", head="H1", seen=0.0, last=None, project="p/x", branch=None):
    conn.execute("INSERT INTO mrs(project, iid, title, author, web_url, state, source_branch, head_sha, head_seen_at, "
                 "is_mine_reviewer, last_reviewed_head) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                 (project, iid, f"title {iid}", "alice", f"https://gitlab.example.com/{project}/-/merge_requests/{iid}",
                  state, branch or f"b{iid}", head, seen, mine, last))
    conn.commit()
    return f"{project}!{iid}"


def one_set(conn, ref, last=None):
    return conn.execute("INSERT INTO sets(key, members_json, last_reviewed_heads_json) VALUES (?,?,?)",
                        (ref, json.dumps([ref]), json.dumps(last or {}))).lastrowid


def review_now(connect, body, wake=None, headers=None):
    h = {**LOCAL, **({"X-MR-Review": "1"} if headers is None else headers)}
    wake = wake if wake is not None else threading.Event()
    s, _, out = service.dispatch("POST", "/api/review-now", h, json.dumps(body).encode(), connect=connect, wake=wake)
    return s, json.loads(out), wake


def test_review_now_validation(conn, connect):
    assert review_now(connect, {"project": "p/x", "iid": 1}, headers={})[0] == 403
    assert review_now(connect, {"project": "p/x", "iid": "1"})[0] == 400
    assert review_now(connect, {"project": "p/x", "iid": True})[0] == 400
    s, body, wake = review_now(connect, {"project": "p/x", "iid": 1})
    assert s == 404 and not wake.is_set()  # unknown ref
    mr_row(conn, iid=2, state="closed")
    assert review_now(connect, {"project": "p/x", "iid": 2})[0] == 404
    mr_row(conn, iid=3, mine=0)
    s, body, wake = review_now(connect, {"project": "p/x", "iid": 3})
    assert s == 409 and "not one of your" in body["error"] and not wake.is_set()
    assert select.forced_refs(conn) == set()


def test_review_now_refused_when_reviewed_at_head(conn, connect):
    ref = mr_row(conn, last="H1")
    one_set(conn, ref, last={ref: "H1"})
    conn.commit()
    s, body, wake = review_now(connect, {"project": "p/x", "iid": 1})
    assert (s, body) == (409, {"error": "already reviewed at this head"}) and not wake.is_set()
    assert select.forced_refs(conn) == set()


def test_review_now_refused_while_its_own_review_runs(conn, connect):
    ref = mr_row(conn)
    sid = one_set(conn, ref)
    add_review(conn, "running", {ref: "H1"}, set_id=sid)
    conn.commit()
    s, body, _ = review_now(connect, {"project": "p/x", "iid": 1})
    assert s == 409 and "running" in body["error"]


def test_review_now_refused_where_retry_is(conn, connect):
    ref = mr_row(conn)
    sid = one_set(conn, ref)
    rid = add_review(conn, "failed", {ref: "H1"}, set_id=sid)
    conn.execute("UPDATE reviews SET posted_at=? WHERE id=?", (stamp(NOW), rid))
    conn.commit()
    assert review_now(connect, {"project": "p/x", "iid": 1})[:2] == (409, {"error": "posting-started"})
    conn.execute("UPDATE reviews SET nothing_landed=1 WHERE id=?", (rid,))
    conn.commit()
    assert review_now(connect, {"project": "p/x", "iid": 1})[0] == 202


def test_review_now_records_force_and_wakes(conn, connect):
    ref = mr_row(conn, seen=time.time())  # just pushed: still in the settle window
    before = time.time()
    s, body, wake = review_now(connect, {"project": "p/x", "iid": 1})
    assert s == 202 and body == {"ok": True, "status": "starting"} and wake.is_set()
    assert select.forced_refs(conn) == {ref}
    req = json.loads(db.get_state(conn, f"force:{ref}"))  # the head it was asked at, and when
    assert req["head"] == "H1" and before <= req["at"] <= time.time()


def test_review_now_queued_while_another_review_runs(conn, connect):
    mr_row(conn)
    other = mr_row(conn, iid=9)
    add_review(conn, "running", {other: "H1"}, set_id=one_set(conn, other))
    conn.commit()
    s, body, wake = review_now(connect, {"project": "p/x", "iid": 1})
    assert s == 202 and body == {"ok": True, "status": "queued: another review is running"} and wake.is_set()
    assert select.forced_refs(conn) == {"p/x!1"}


def test_check_now_returns_202_and_wakes(connect):
    wake = threading.Event()
    s, _, out = service.dispatch("POST", "/api/check-now", {**LOCAL, "X-MR-Review": "1"}, b"", connect=connect,
                                 wake=wake)
    assert s == 202 and json.loads(out) == {"ok": True} and wake.is_set()
    wake.clear()
    s, _, _ = service.dispatch("POST", "/api/check-now", LOCAL, b"", connect=connect, wake=wake)
    assert s == 403 and not wake.is_set()
    assert service.dispatch("GET", "/api/check-now", LOCAL, b"", connect=connect, wake=wake)[0] == 405


def test_review_loop_waits_on_the_wake_event_with_the_interval_as_timeout():
    stop, waits = threading.Event(), []

    class Wake:
        def wait(self, timeout=None):
            waits.append(timeout)
            n = waits.count(300)
            if n == 2:
                stop.set()
            return n == 1  # first wait woken early, second times out

        def clear(self):
            waits.append("clear")

    cycles = []
    service._loop(stop, 300, lambda: cycles.append(1), wake=Wake())
    assert cycles == [1, 1] and waits == [300, "clear", 300, "clear"]


def test_check_now_wakes_the_running_review_loop(connect):
    stop, wake, ran = threading.Event(), threading.Event(), threading.Semaphore(0)
    threads = service.start_loops(stop, 3600, review=ran.release, learn_=lambda: None, recover=lambda: None,
                                  wake=wake)
    try:
        assert ran.acquire(timeout=2)  # the first cycle at start
        assert not ran.acquire(timeout=0.2)  # then it waits the interval
        s, _, _ = service.dispatch("POST", "/api/check-now", {**LOCAL, "X-MR-Review": "1"}, b"", connect=connect,
                                   wake=wake)
        assert s == 202 and ran.acquire(timeout=2), "check-now did not start a review cycle"
        assert not ran.acquire(timeout=0.2)  # one cycle, then back to the interval
    finally:
        stop.set()
        wake.set()
        for t in threads:
            t.join(2)
    assert not any(t.is_alive() for t in threads)


def test_api_state_lists_my_mrs_with_status(conn):
    now = 100_000.0
    from mergewise.legacy.config import SETTLE_S

    reviewed = mr_row(conn, iid=1, head="aaaaaaaaaaaa", last="aaaaaaaaaaaa")
    one_set(conn, reviewed, last={reviewed: "aaaaaaaaaaaa"})
    due_ = mr_row(conn, iid=2, seen=now - SETTLE_S - 1)
    settle = mr_row(conn, iid=3, seen=now - 10)
    running = mr_row(conn, iid=4)
    add_review(conn, "running", {running: "H1"}, set_id=one_set(conn, running))
    failed = mr_row(conn, iid=5)
    add_review(conn, "stalled", {failed: "H1"}, set_id=one_set(conn, failed))
    mr_row(conn, iid=6, mine=0)  # not mine
    mr_row(conn, iid=7, state="closed")  # not open
    select.request_force(conn, settle, "H1", now)
    conn.commit()
    mine = service.api_state(conn, now=now)["my_mrs"]
    by_ref = {m["ref"]: m for m in mine}
    assert set(by_ref) == {reviewed, due_, settle, running, failed}
    assert {r: m["status"] for r, m in by_ref.items()} == {
        reviewed: "reviewed at head", due_: "due", settle: "review requested", running: "review running",
        failed: "failed at head"}
    m = by_ref[reviewed]
    assert (m["project"], m["iid"], m["title"], m["author"], m["head"]) == ("p/x", 1, "title 1", "alice", "aaaaaaaa")
    assert m["web_url"] == "https://gitlab.example.com/p/x/-/merge_requests/1"
    assert by_ref[settle]["requested"] is True and by_ref[due_]["requested"] is False


def test_dashboard_has_your_mrs_section():
    html = service.INDEX.read_text(encoding="utf-8")
    assert "<h2>Your MRs</h2>" in html and 'id="my-mrs"' in html
    assert 'post("/api/check-now", {}, "checknow")' in html and "Check GitLab now" in html
    assert 'post("/api/review-now", {project: m.project, iid: m.iid}, key)' in html and '"Review now"' in html
    # the button is hidden while that MR's review runs or once it is reviewed at its head
    assert 'm.status !== "review running" && m.status !== "reviewed at head"' in html
    assert '"X-MR-Review": "1"' in html and "innerHTML" not in html
    assert "safeUrl(m.web_url)" in html


def test_review_now_refused_after_a_hand_review_recorded_by_hand_path(tmp_path, monkeypatch):
    """record --manual sets mrs.last_reviewed_head but writes no set row: the MR is still reviewed at its head."""
    from mergewise.legacy import cli, review
    from test_review_tick import FakeClient, FakeRunner, gl

    monkeypatch.setattr("mergewise.legacy.config.DB_PATH", tmp_path / "live.sqlite")
    f = tmp_path / "post.json"
    f.write_text(json.dumps({"head_sha": "H1", "summary_note_id": 88, "posted": []}))
    assert cli.main(["record", str(f), "--manual", "--project", "p/x", "--iid", "1"]) == 0
    c = db.connect(tmp_path / "live.sqlite")
    db.set_state(c, "baseline_done", "1")
    now = time.time()  # within the settle window of the record: the tick has not recorded the set's heads
    review.tick(c, FakeClient(mine=[gl("p/x!1", sha="H1")]), now, runner=FakeRunner())
    assert c.execute("SELECT count(*) FROM sets").fetchone()[0] == 0
    assert service.api_review_now(c, {"project": "p/x", "iid": 1}, threading.Event(), now=now) == (
        409, {"error": "already reviewed at this head"})
    assert [m["status"] for m in service.my_mrs(c, now)] == ["reviewed at head"]


# ---- fix round 1 ----

def baselined_db(tmp_path, monkeypatch, sha="H1"):
    from mergewise.legacy import review
    from test_review_tick import FakeClient, FakeRunner, gl

    monkeypatch.setattr("mergewise.legacy.config.DB_PATH", tmp_path / "live.sqlite")
    c = db.connect(tmp_path / "live.sqlite")
    review.tick(c, FakeClient(mine=[gl("p/x!1", sha=sha)]), time.time() - 3600, runner=FakeRunner())  # go-live
    assert db.get_state(c, "baseline_done")
    return c


def test_review_now_accepts_a_baselined_mr(tmp_path, monkeypatch):
    c = baselined_db(tmp_path, monkeypatch)
    assert [m["status"] for m in service.my_mrs(c, time.time())] == ["baseline (not reviewed)"]
    s, body = service.api_review_now(c, {"project": "p/x", "iid": 1}, threading.Event())
    assert s == 202 and body["status"] == "starting" and select.forced_refs(c) == {"p/x!1"}


def test_review_now_refused_for_baselined_then_hand_recorded_at_the_head(tmp_path, monkeypatch):
    from mergewise.legacy import cli

    c = baselined_db(tmp_path, monkeypatch)
    f = tmp_path / "post.json"
    f.write_text(json.dumps({"head_sha": "H1", "summary_note_id": 88, "posted": []}))
    assert cli.main(["record", str(f), "--manual", "--project", "p/x", "--iid", "1"]) == 0
    assert service.api_review_now(c, {"project": "p/x", "iid": 1}, threading.Event()) == (
        409, {"error": "already reviewed at this head"})
    assert [m["status"] for m in service.my_mrs(c, time.time())] == ["reviewed at head"]


def test_review_now_while_the_set_is_blocked_says_waiting_for_gitlab(conn, connect):
    ref = mr_row(conn)
    db.set_state(conn, "last_review_tick", json.dumps({"seen": 1, "due": [ref], "started": None, "blocked": [ref]}))
    s, body, _ = review_now(connect, {"project": "p/x", "iid": 1})
    assert s == 202 and body == {"ok": True, "status": "queued: waiting for GitLab"}


def test_dashboard_offers_review_now_for_baselined_mrs():
    html = service.INDEX.read_text(encoding="utf-8")
    assert service.STATUS_LABELS["baseline"] == "baseline (not reviewed)"
    assert '"baseline (not reviewed)"' in html
    assert 'm.status !== "review running" && m.status !== "reviewed at head"' in html


# ---- dashboard tabs: settle countdown and review titles ----

def test_my_mrs_carry_the_settle_window(conn):
    """head_seen_at is when the set's newest head was first seen (the set settles only once every member has), so
    a waiting lane can say when its review starts; settle_s is the window. A missing value stays null."""
    from mergewise.legacy.config import SETTLE_S

    now = 100_000.0
    old = mr_row(conn, iid=1, seen=now - 500, branch="feat")
    new = mr_row(conn, iid=2, project="p/y", seen=now - 100, branch="feat")  # same branch: one set with iid 1
    alone = mr_row(conn, iid=3, seen=now - 50)
    unseen = mr_row(conn, iid=4)
    conn.execute("UPDATE mrs SET head_seen_at=NULL WHERE iid=4")
    conn.commit()
    by_ref = {m["ref"]: m for m in service.api_state(conn, now=now)["my_mrs"]}
    assert {r: by_ref[r]["status"] for r in (old, new, alone)} == dict.fromkeys((old, new, alone), "waiting (settle)")
    assert by_ref[old]["head_seen_at"] == by_ref[new]["head_seen_at"] == now - 100
    assert by_ref[alone]["head_seen_at"] == now - 50 and by_ref[unseen]["head_seen_at"] is None
    assert all(m["settle_s"] == SETTLE_S for m in by_ref.values())
    json.dumps(by_ref)


def test_review_items_carry_the_title_of_each_ref(conn):
    known = mr_row(conn, iid=1)
    add_review(conn, "done", {known: "H1", "p/gone!9": "H2"})
    conn.commit()
    (r,) = service.api_state(conn)["reviews"]
    assert r["titles"] == {known: "title 1", "p/gone!9": None}


def test_review_titles_survive_a_bad_heads_json(conn):
    conn.execute("INSERT INTO reviews(kind, status, heads_json) VALUES ('auto', 'failed', 'not json')")
    conn.commit()
    assert service.api_state(conn)["reviews"][0]["titles"] == {}


def test_dashboard_has_accessible_tabs_kept_in_the_hash():
    html = service.INDEX.read_text(encoding="utf-8")
    assert 'role="tablist"' in html and html.count('role="tab" ') == 4 and html.count('" role="tabpanel" aria-labelledby') == 4
    for name in ("mrs", "reviews", "comments", "learning"):
        assert f'id="tab-{name}"' in html and f'aria-controls="panel-{name}"' in html
        assert f'id="panel-{name}" role="tabpanel" aria-labelledby="tab-{name}"' in html
    assert 'var TABS = ["mrs", "reviews", "comments", "learning"];' in html
    assert 'history.replaceState(null, "", "#" + name)' in html and '"hashchange"' in html
    assert '"ArrowRight"' in html and '"ArrowLeft"' in html and '"Home"' in html and '"End"' in html
    # a comment's full text expands in place, its state kept across polls
    assert 'setAttribute("aria-expanded"' in html and '"Show comment"' in html and '"Hide comment"' in html
    assert "white-space:pre-wrap" in html and "innerHTML" not in html


def test_dashboard_has_the_schedule_bar_and_settings():
    html = service.INDEX.read_text(encoding="utf-8")
    assert 'role="progressbar"' in html and "Next GitLab check in " in html and "Learning next in " in html
    assert '"Checking GitLab…"' in html and "@media (prefers-reduced-motion:reduce){.pbar.busy i{animation:none" in html
    assert "setInterval(renderSchedule, 1000)" in html and "startChecking(); post(\"/api/check-now\"" in html
    assert 'fetch("/api/settings", {method: "POST", headers: {"X-MR-Review": "1"' in html
    assert "var TICK_CHOICES = [1, 2, 5, 10, 15, 30], SETTLE_CHOICES = [0, 2, 5, 10, 20];" in html
    assert 'aria-controls="settings"' in html and 'msg.textContent = "Saved"' in html
    assert "margin:0 auto" in html and "innerHTML" not in html


def test_dashboard_settings_and_schedule_follow_ups():
    html = service.INDEX.read_text(encoding="utf-8")
    assert ("Checking every 1–2 minutes multiplies GitLab calls; every 15–30 minutes delays reviews "
            "(one review starts per check).") in html
    assert "save.disabled = true;" in html and "save.disabled = false;" in html
    assert "if(x.j && x.j.changed) startChecking();" in html
    assert 'post("/api/check-now", {}, "checknow").then(function(ok){if(!ok){checking = null; renderSchedule();}});' in html
    assert '"No GitLab check since "' in html and "now - r.next_at > 2 * sc.tick_s" in html
    assert "now - r.last_started_at > sc.tick_s + (sc.review_timeout_s" in html
    assert "c.posted_at && c.outcome === \"open\"" in html and "!r.retry_requested_at" in html
    assert "innerHTML" not in html
