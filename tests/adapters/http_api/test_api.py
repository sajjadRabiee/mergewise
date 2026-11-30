"""The v1 HTTP API against a real server on port 0, with fake hosts and agent."""
import json
import socket
import time
from pathlib import Path

import pytest
from apiharness import SECRET_READ, SECRET_WRITE, Api

from mergewise.domain.review import ReviewStatus


@pytest.fixture
def api(tmp_path):
    a = Api(tmp_path)
    yield a
    a.close()


def test_health_is_open(api):
    status, body = api.call("GET", "/health", token=None)
    assert status == 200 and body["api"] == "v1" and body["uptime_s"] >= 0


def test_401_without_bearer(api):
    for token in (None, "wrong"):
        status, body = api.call("GET", "/state", token=token)
        assert status == 401 and body["error"]["code"] == "unauthorized"


def test_api_token_file_is_0600(api):
    path = api.app.config.config_dir / "api-token"
    assert path.read_text().strip() == api.token and oct(path.stat().st_mode & 0o777) == "0o600"


def test_host_header_checked(api):
    s = socket.create_connection(("127.0.0.1", api.port))
    s.sendall(b"GET /api/v1/health HTTP/1.1\r\nHost: evil.example.com\r\nConnection: close\r\n\r\n")
    data = s.recv(4096).decode()
    s.close()
    assert data.split(" ")[1] in ("403", "421")


def _preflight(api, origin):
    return api.call("OPTIONS", "/state", token=None, headers={"Origin": origin,
                                                              "Access-Control-Request-Method": "GET"}, raw=True)


def test_cors_by_default_allows_only_the_services_own_origin(api):
    own = f"http://127.0.0.1:{api.port}"
    ok = _preflight(api, own)
    assert ok[0] == 204 and ok[1].get("Access-Control-Allow-Origin") == own
    for other in ("http://localhost:5173", "https://evil.example.com"):
        bad = _preflight(api, other)
        assert bad[0] == 403 and "Access-Control-Allow-Origin" not in bad[1]
    _, hdrs, _ = api.call("GET", "/state", headers={"Origin": "https://evil.example.com"}, raw=True)
    assert "Access-Control-Allow-Origin" not in hdrs


def test_a_dev_server_origin_must_be_opted_in(tmp_path):
    (tmp_path / "config.toml").write_text('cors_origins = ["http://localhost:5173"]\n')
    a = Api(tmp_path)
    try:
        ok = _preflight(a, "http://localhost:5173")
        assert ok[0] == 204 and ok[1].get("Access-Control-Allow-Origin") == "http://localhost:5173"
    finally:
        a.close()


def test_unknown_route_and_bad_json(api):
    assert api.call("GET", "/nope")[1]["error"]["code"] == "not_found"
    status, _hdrs, _data = api.call("POST", "/connections", raw=True, headers={"Content-Type": "application/json"},
                                  body=None)
    assert status == 422


def test_add_connection_validates_and_hides_tokens(api):
    conn = api.seed()
    assert conn["id"] == "gl-1" and conn["has_write_token"] and SECRET_READ not in json.dumps(conn)
    status, body = api.call("POST", "/connections", {"host_kind": "gitlab", "base_url": "https://x",
                                                     "label": "L"})
    assert status == 422 and body["error"]["code"] == "invalid"


def test_token_never_in_any_response(api):
    api.seed()
    bodies = []
    for path in ("/state", "/connections", "/connections/gl-1/repos", "/change-requests", "/reviews",
                 f"/reviews/{api.done}", f"/reviews/{api.done}/log", "/settings", "/lessons", "/health"):
        status, _hdrs, data = api.call("GET", path, raw=True)
        assert status == 200, path
        bodies.append(data)
    bodies.append(api.call("POST", "/connections/gl-1/test", raw=True)[2])
    bodies.append(api.call("PATCH", "/connections/gl-1", {"label": "New", "read_token": SECRET_READ}, raw=True)[2])
    files = [p for p in Path(api.app.config.home).rglob("*") if p.is_file()]
    blobs = bodies + [p.read_bytes() for p in files]
    for secret in (SECRET_READ, SECRET_WRITE):
        assert not any(secret.encode() in b for b in blobs), secret
    assert any(p.suffix == ".sqlite" for p in files)


def test_review_now_queues_a_force_request(api):
    api.seed()
    api.app.stores.reviews.update(api.app.stores.reviews.get(api.running).__class__(
        **{**api.app.stores.reviews.get(api.running).__dict__, "status": ReviewStatus.FAILED}))
    status, _body = api.call("POST", f"/change-requests/{api.ref_path()}/review-now")
    assert status == 202 and api.app.stores.settings.keys("force:") == ["force:gl-1:acme/api:12"]
    assert api.call("POST", "/change-requests/gl-1%3Aacme%2Fnope%3A1/review-now")[0] == 404


def test_pause_resume_and_settings(api):
    assert api.call("POST", "/service/pause", {"reason": "holiday"})[1] == {"paused": True}
    state = api.call("GET", "/state")[1]
    assert state["service"]["paused"] and state["service"]["pause_reason"] == "holiday"
    assert api.call("POST", "/service/resume")[1] == {"paused": False}
    assert api.call("PUT", "/settings", {"tick_s": 120, "settle_s": 300})[1]["tick_s"] == 120
    assert api.call("GET", "/settings")[1] == {"tick_s": 120, "settle_s": 300, "review_timeout_s": 1800}
    status, _body = api.call("PUT", "/settings", {"tick_s": 7, "settle_s": 300})
    assert status == 422 and api.call("GET", "/settings")[1]["tick_s"] == 120


def test_state_shape(api):
    api.seed()
    state = api.call("GET", "/state")[1]
    [row] = state["queue"]
    assert row["ref"] == "gl-1:acme/api:12" and row["display_ref"] == "acme/api!12" and row["status"] == "running"
    running = next(r for r in state["reviews"] if r["id"] == api.running)
    assert running["session"] == {"kind": "herdr", "terminal": "t42"}
    assert running["members"][0]["can_write"] and running["members"][0]["host_kind"] == "gitlab"
    assert state["service"]["running_review_id"] == api.running
    assert state["service"]["today"] == {"reviewed": 1, "comments": 1, "failed": 0}


def test_undo_and_lessons(api):
    api.seed()
    status, body = api.call("POST", f"/reviews/{api.done}/undo")
    assert status == 200 and body == {"deleted": 2, "kept_with_replies": []}
    assert api.call("POST", f"/reviews/{api.done}/undo")[0] == 409
    lesson = api.call("GET", "/lessons")[1][0]
    assert lesson["repo"] == "acme/api"
    status, body = api.call("POST", f"/lessons/{lesson['id']}/undo")
    assert status in (200, 409)


def test_sse_emits_state_changed_after_check_now(tmp_path):
    api = Api(tmp_path, start_loops=True)
    try:
        s = socket.create_connection(("127.0.0.1", api.port), timeout=10)
        s.sendall((f"GET /api/v1/events HTTP/1.1\r\nHost: 127.0.0.1:{api.port}\r\n"
                   f"Authorization: Bearer {api.token}\r\n\r\n").encode())
        time.sleep(0.2)
        assert api.call("POST", "/check-now")[0] == 202
        buf, deadline = b"", time.time() + 10
        while b"event: state-changed" not in buf and time.time() < deadline:
            buf += s.recv(4096)
        s.close()
        assert b"text/event-stream" in buf and b"event: state-changed" in buf
        body = buf.split(b"\r\n\r\n", 1)[1]
        events = [chunk for chunk in body.split(b"\n\n") if b"event: " in chunk]
        assert events and body.endswith(b"\n\n")  # every event is terminated by a blank line
    finally:
        api.close()


def test_events_need_the_bearer_token(api):
    status, body = api.call("GET", "/events", token=None)
    assert status == 401 and body["error"]["code"] == "unauthorized"


def test_approve_unknown_ref_is_404(api):
    api.seed()
    status, body = api.call("POST", "/change-requests/gl-1%3Aacme%2Fnope%3A1/approve")
    assert status == 404 and body["error"]["code"] == "not_found"


@pytest.mark.parametrize("last,head,baseline,expected", [
    (None, "H1", False, (None, False)),        # never reviewed
    ("H1", "H1", False, ("H1", False)),        # reviewed at this head
    ("H1", "H2", False, ("H1", True)),         # reviewed before, new commits since
    ("H1", "H2", True, (None, False)),         # a go-live baseline is not a review
])
def test_changed_since_review_truth_table(last, head, baseline, expected):
    from types import SimpleNamespace

    from mergewise.adapters.http_api.presenters import review_progress

    tracked = SimpleNamespace(last_reviewed_head=last, baseline=baseline, cr=SimpleNamespace(head_sha=head))
    assert review_progress(tracked) == expected


def _reviewed_before(api, head_now="9f2c1ab0aa", last="88aa0f31aa"):
    s = api.app.stores
    s.reviews.update(s.reviews.get(api.running).__class__(**{**s.reviews.get(api.running).__dict__,
                                                             "status": ReviewStatus.DONE}))
    s.change_requests.set_last_reviewed_head(api_ref(), last)


def api_ref():
    from apiharness import A
    return A


def _force(api):
    import json as _json
    return _json.loads(api.app.stores.settings.get("force:gl-1:acme/api:12"))


def test_review_now_defaults_to_changes_after_a_review(api):
    api.seed()
    _reviewed_before(api)
    assert api.call("POST", f"/change-requests/{api.ref_path()}/review-now")[0] == 202
    assert _force(api)["scope"] == "changes" and _force(api)["since"] == "88aa0f31aa"


def test_review_now_defaults_to_full_when_never_reviewed(api):
    api.seed()
    s = api.app.stores
    s.reviews.update(s.reviews.get(api.running).__class__(**{**s.reviews.get(api.running).__dict__,
                                                             "status": ReviewStatus.FAILED}))
    assert api.call("POST", f"/change-requests/{api.ref_path()}/review-now")[0] == 202
    assert _force(api)["scope"] == "full" and _force(api)["since"] is None


def test_review_now_full_on_request(api):
    api.seed()
    _reviewed_before(api)
    assert api.call("POST", f"/change-requests/{api.ref_path()}/review-now", {"scope": "full"})[0] == 202
    assert _force(api)["scope"] == "full" and _force(api)["since"] is None


def test_review_now_nothing_new(api):
    api.seed()
    _reviewed_before(api, last="9f2c1ab0aa")
    status, body = api.call("POST", f"/change-requests/{api.ref_path()}/review-now", {"scope": "changes"})
    assert status == 409 and body["error"]["code"] == "nothing-new"


def test_review_now_bad_scope(api):
    api.seed()
    status, _body = api.call("POST", f"/change-requests/{api.ref_path()}/review-now", {"scope": "everything"})
    assert status == 422


def test_resume_clears_every_connection_pause(api):
    api.seed()
    api.app.stores.settings.set("paused_reason:gl-1", "write-token")
    assert api.call("GET", "/connections")[1][0]["paused_reason"] == "write-token"
    api.call("POST", "/service/resume")
    assert api.call("GET", "/connections")[1][0]["paused_reason"] is None


@pytest.mark.parametrize("body", [None, {}])
def test_pause_without_a_reason_reports_null(api, body):
    assert api.call("POST", "/service/pause", body)[1] == {"paused": True}
    service = api.call("GET", "/state")[1]["service"]
    assert service["paused"] is True and service["pause_reason"] is None
