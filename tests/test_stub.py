"""`mergewise dev-stub`: serves the documented example of every operation."""
import json
import threading
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import pytest
import yaml

from mergewise.adapters.http_api.stub import make_stub_server

SPEC = yaml.safe_load((Path(__file__).resolve().parents[1] / "api" / "openapi.yaml").read_text(encoding="utf-8"))


@pytest.fixture
def stub():
    server = make_stub_server(port=0)  # port 0: never collide with a real service
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


def _call(base, method, path, token="anything", body=None):
    req = urllib.request.Request(base + path, method=method, data=json.dumps(body).encode() if body else None)
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    if body is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, resp.headers.get("Content-Type", ""), resp.read()
    except urllib.error.HTTPError as e:
        return e.code, e.headers.get("Content-Type", ""), e.read()


def _example(path, method, code):
    content = SPEC["paths"][path][method]["responses"][code]["content"]
    return next(iter(content.values()))["example"]


def test_stub_serves_state_example(stub):
    status, ctype, body = _call(stub, "GET", "/api/v1/state")
    assert status == 200
    assert ctype.startswith("application/json")
    assert json.loads(body) == _example("/state", "get", "200")


def test_stub_accepts_any_bearer_but_requires_one(stub):
    assert _call(stub, "GET", "/api/v1/connections", token="whatever")[0] == 200
    status, _, body = _call(stub, "GET", "/api/v1/connections", token=None)
    assert status == 401
    assert json.loads(body)["error"]["code"] == "unauthorized"


def test_stub_health_needs_no_token(stub):
    status, _, body = _call(stub, "GET", "/api/v1/health", token=None)
    assert status == 200 and json.loads(body)["api"] == "v1"


def test_stub_matches_ref_with_encoded_slashes(stub):
    ref = urllib.parse.quote("gl-1:acme/backend/api:12", safe="")
    status, _, _ = _call(stub, "POST", f"/api/v1/change-requests/{ref}/review-now")
    assert status == 202


def test_stub_delete_returns_204(stub):
    status, _, body = _call(stub, "DELETE", "/api/v1/connections/gl-1")
    assert status == 204 and body == b""


def test_stub_log_is_text(stub):
    status, ctype, body = _call(stub, "GET", "/api/v1/reviews/7/log")
    assert status == 200 and ctype.startswith("text/plain") and body


def test_stub_events_stream_one_state_changed(stub):
    status, ctype, body = _call(stub, "GET", "/api/v1/events")
    assert status == 200 and ctype.startswith("text/event-stream")
    assert b"event: state-changed" in body


def test_stub_unknown_path_is_404_envelope(stub):
    status, _, body = _call(stub, "GET", "/api/v1/nope")
    assert status == 404 and json.loads(body)["error"]["code"] == "not_found"


def test_stub_cli_parses_port():
    from mergewise.adapters.cli.__main__ import build_parser

    args = build_parser().parse_args(["dev-stub", "--port", "9999"])
    assert args.command == "dev-stub" and args.port == 9999
    assert build_parser().parse_args(["dev-stub"]).port == 8766


def test_stub_cors_allows_local_dashboard_only(stub):
    def preflight(origin):
        req = urllib.request.Request(stub + "/api/v1/state", method="OPTIONS", headers={"Origin": origin})
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.headers.get("Access-Control-Allow-Origin")

    assert preflight("http://localhost:5173") == "http://localhost:5173"
    assert preflight("https://evil.example.com") is None


def test_stub_events_every_event_is_terminated(stub):
    # SSE dispatches an event only at a blank line: an unterminated last event is dropped by spec-following clients
    _, _, body = _call(stub, "GET", "/api/v1/events")
    assert body.endswith(b"\n\n")
    assert body.count(b"event: ") == body.count(b"\n\n") == 4
