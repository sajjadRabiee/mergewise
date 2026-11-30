"""Every operation in api/openapi.yaml, called on the real server with fakes, answers what the contract says."""
import sys
from pathlib import Path

import pytest
import yaml
from jsonschema import Draft202012Validator
from referencing import Registry, Resource

sys.path.insert(0, str(Path(__file__).parent / "adapters" / "http_api"))
from apiharness import Api

DOC = yaml.safe_load((Path(__file__).resolve().parents[1] / "api" / "openapi.yaml").read_text())
REGISTRY = Registry().with_resource("urn:mergewise", Resource.opaque(DOC))


def _rebase(node):
    if isinstance(node, dict):
        return {k: (f"urn:mergewise{v}" if k == "$ref" and v.startswith("#") else _rebase(v)) for k, v in node.items()}
    if isinstance(node, list):
        return [_rebase(v) for v in node]
    return node


def check(method, path_template, status, body):
    responses = DOC["paths"][path_template][method]["responses"]
    resp = responses.get(str(status))
    assert resp is not None, f"{method.upper()} {path_template} answered {status}, not in the contract"
    if "$ref" in resp:
        resp = DOC["components"]["responses"][resp["$ref"].rsplit("/", 1)[1]]
    content = resp.get("content")
    if not content:
        assert body in (None, "", b""), f"{method.upper()} {path_template} {status} must have no body"
        return
    media, spec = next(iter(content.items()))
    if media != "application/json":
        assert isinstance(body, str)
        return
    errors = list(Draft202012Validator(_rebase(spec["schema"]), registry=REGISTRY).iter_errors(body))
    assert not errors, f"{method.upper()} {path_template} {status}: " + "; ".join(e.message for e in errors[:5])


@pytest.fixture
def api(tmp_path):
    a = Api(tmp_path)
    a.seed()
    yield a
    a.close()


def test_contract(api):
    ref = api.ref_path()
    done, running = api.done, api.running
    calls = [
        ("get", "/health", "/health", None),
        ("get", "/state", "/state", None),
        ("get", "/connections", "/connections", None),
        ("post", "/connections", "/connections", {"host_kind": "github", "base_url": "https://github.com",
                                                  "label": "GH", "read_token": "tok-other"}),
        ("patch", "/connections/{id}", "/connections/gl-1", {"label": "Renamed", "scope": "selected",
                                                            "repos": ["acme/api"]}),
        ("post", "/connections/{id}/test", "/connections/gl-1/test", None),
        ("get", "/connections/{id}/repos", "/connections/gl-1/repos?query=acme", None),
        ("get", "/change-requests", "/change-requests", None),
        ("get", "/change-requests", "/change-requests?status=running", None),
        ("get", "/reviews", "/reviews?limit=5", None),
        ("get", "/reviews/{id}", f"/reviews/{done}", None),
        ("get", "/reviews/{id}/log", f"/reviews/{done}/log", None),
        ("post", "/change-requests/{ref}/review-now", f"/change-requests/{ref}/review-now", None),
        ("post", "/change-requests/{ref}/approve", f"/change-requests/{ref}/approve", None),
        ("post", "/reviews/{id}/retry", f"/reviews/{done}/retry", None),
        ("post", "/reviews/{id}/undo", f"/reviews/{done}/undo", None),
        ("post", "/reviews/{id}/undo", f"/reviews/{running}/undo", None),
        ("post", "/check-now", "/check-now", None),
        ("post", "/service/pause", "/service/pause", {"reason": "x"}),
        ("post", "/service/resume", "/service/resume", None),
        ("get", "/settings", "/settings", None),
        ("put", "/settings", "/settings", {"tick_s": 600, "settle_s": 0}),
        ("get", "/lessons", "/lessons", None),
        ("post", "/lessons/{id}/undo", "/lessons/1/undo", None),
        ("get", "/reviews/{id}", "/reviews/999", None),
        ("post", "/change-requests/{ref}/approve", "/change-requests/gl-1%3Aacme%2Fnope%3A1/approve", None),
        ("delete", "/connections/{id}", "/connections/gh-2", None),
        ("delete", "/connections/{id}", "/connections/gh-2", None),
    ]
    seen = set()
    for method, template, path, body in calls:
        status, parsed = api.call(method.upper(), path, body)
        check(method, template, status, parsed)
        seen.add((method, template))
    status, parsed = api.call("POST", "/change-requests/gl-1%3Aacme%2Fnope%3A1/approve")
    assert status == 404  # an unknown ref is not found, not a conflict
    ops = {(m, p) for p, item in DOC["paths"].items() for m in item if m in ("get", "post", "put", "patch", "delete")}
    assert ops - seen == {("get", "/events")}  # SSE has its own test
