"""The v1 contract (api/openapi.yaml) that the dashboard and the Herdr mod code against."""
import re
from pathlib import Path

import pytest
import yaml
from openapi_spec_validator import validate

ROOT = Path(__file__).resolve().parents[1]
SPEC_PATH = ROOT / "api" / "openapi.yaml"

# Spec §6: 22 table rows, with pause/resume and settings GET/PUT and lessons GET/undo split out = 24 operations.
SPEC_ROWS = [
    ("get", "/health"),
    ("get", "/state"),
    ("get", "/events"),
    ("get", "/connections"),
    ("post", "/connections"),
    ("patch", "/connections/{id}"),
    ("delete", "/connections/{id}"),
    ("post", "/connections/{id}/test"),
    ("get", "/connections/{id}/repos"),
    ("get", "/change-requests"),
    ("get", "/reviews"),
    ("get", "/reviews/{id}"),
    ("get", "/reviews/{id}/log"),
    ("post", "/change-requests/{ref}/review-now"),
    ("post", "/change-requests/{ref}/approve"),
    ("post", "/reviews/{id}/retry"),
    ("post", "/reviews/{id}/undo"),
    ("post", "/check-now"),
    ("post", "/service/pause"),
    ("post", "/service/resume"),
    ("get", "/settings"),
    ("put", "/settings"),
    ("get", "/lessons"),
    ("post", "/lessons/{id}/undo"),
]
REQUIRED_SCHEMAS = ["Connection", "ConnectionSummary", "Repo", "ChangeRequestRow", "ReviewRow", "ReviewDetail",
                    "Comment", "RunRow", "Settings", "Lesson", "State", "Error"]
METHODS = {"get", "put", "post", "delete", "patch"}


@pytest.fixture(scope="module")
def doc() -> dict:
    return yaml.safe_load(SPEC_PATH.read_text(encoding="utf-8"))


def _operations(doc):
    for path, item in doc["paths"].items():
        for method, op in item.items():
            if method in METHODS:
                yield method, path, op


def test_openapi_is_valid(doc):
    assert doc["openapi"].startswith("3.1")
    validate(doc)


def test_every_spec_row_has_an_operation(doc):
    assert len(SPEC_ROWS) == 24
    ops = {(m, p) for m, p, _ in _operations(doc)}
    missing = [row for row in SPEC_ROWS if row not in ops]
    assert not missing, f"operations missing from openapi.yaml: {missing}"


def test_servers_use_v1_base(doc):
    assert any(s["url"].endswith("/api/v1") for s in doc["servers"])


def test_required_schemas_present(doc):
    schemas = doc["components"]["schemas"]
    assert not [s for s in REQUIRED_SCHEMAS if s not in schemas]


def test_bearer_security_scheme_and_open_health(doc):
    scheme = doc["components"]["securitySchemes"]["bearer"]
    assert scheme["type"] == "http" and scheme["scheme"] == "bearer"
    assert doc["security"] == [{"bearer": []}]
    assert doc["paths"]["/health"]["get"]["security"] == []


def test_every_2xx_has_example(doc):
    missing = []
    for method, path, op in _operations(doc):
        for code, resp in op["responses"].items():
            if not str(code).startswith("2"):
                continue
            content = resp.get("content")
            if not content:  # 204 and bodiless 202 carry nothing to exemplify
                continue
            for media, body in content.items():
                if "example" not in body and "examples" not in body:
                    missing.append(f"{method.upper()} {path} {code} {media}")
    assert not missing, f"2xx responses without an example: {missing}"


def test_events_is_server_sent_events(doc):
    resp = doc["paths"]["/events"]["get"]["responses"]["200"]
    assert "text/event-stream" in resp["content"]
    text = resp["description"] + resp["content"]["text/event-stream"]["example"]
    for name in ("state-changed", "review-started", "review-finished", "tick"):
        assert name in text


def test_connection_schema_has_no_token_fields(doc):
    schemas = doc["components"]["schemas"]
    for name in ("Connection", "ConnectionSummary"):
        props = schemas[name]["properties"]
        leaking = [p for p in props if re.search(r"token$", p) and p != "has_write_token"]
        assert not leaking, f"{name} exposes token fields: {leaking}"
        assert "has_write_token" in props


def test_errors_use_error_envelope(doc):
    err = doc["components"]["schemas"]["Error"]
    assert err["required"] == ["error"]
    assert set(err["properties"]["error"]["required"]) == {"code", "message"}


def test_examples_match_their_schemas(doc):
    from jsonschema import Draft202012Validator
    from referencing import Registry, Resource

    registry = Registry().with_resource("urn:mergewise", Resource.opaque(doc))
    bad = []
    for method, path, op in _operations(doc):
        bodies = [("request", op.get("requestBody", {}).get("content", {}))]
        bodies += [(code, r.get("content", {})) for code, r in op["responses"].items() if "$ref" not in r]
        for where, content in bodies:
            for media, body in content.items():
                if media != "application/json" or "example" not in body:
                    continue
                schema = _rebase(body["schema"])
                errors = list(Draft202012Validator(schema, registry=registry).iter_errors(body["example"]))
                bad += [f"{method.upper()} {path} {where}: {e.message}" for e in errors]
    for name, resp in doc["components"]["responses"].items():
        body = resp["content"]["application/json"]
        errors = Draft202012Validator(_rebase(body["schema"]), registry=registry).iter_errors(body["example"])
        bad += [f"response {name}: {e.message}" for e in errors]
    assert not bad, "\n".join(bad)


def _rebase(node):
    """Point local `#/components/...` refs at the whole document registered as urn:mergewise."""
    if isinstance(node, dict):
        return {k: (f"urn:mergewise{v}" if k == "$ref" and v.startswith("#") else _rebase(v)) for k, v in node.items()}
    if isinstance(node, list):
        return [_rebase(v) for v in node]
    return node


def test_review_session_lets_clients_focus_the_terminal(doc):
    schemas = doc["components"]["schemas"]
    assert "session" in schemas["ReviewRow"]["required"]
    session = schemas["ReviewSession"]
    assert session["type"] == ["object", "null"]
    assert session["properties"]["kind"]["enum"] == ["herdr", "headless"]
    assert session["properties"]["terminal"]["type"] == ["string", "null"]
    detail = doc["paths"]["/reviews/{id}"]["get"]["responses"]["200"]["content"]["application/json"]["example"]
    assert "session" in detail


def test_service_status_has_running_review_and_dashboard_url(doc):
    status = doc["components"]["schemas"]["ServiceStatus"]
    assert {"running_review_id", "dashboard_url"} <= set(status["required"])
    assert status["properties"]["running_review_id"]["type"] == ["integer", "null"]
    assert status["properties"]["dashboard_url"]["type"] == ["string", "null"]


def test_review_member_knows_its_connection_and_write_access(doc):
    member = doc["components"]["schemas"]["ReviewMember"]
    assert {"connection_id", "host_kind", "can_write"} <= set(member["required"])
    assert member["properties"]["host_kind"] == {"$ref": "#/components/schemas/HostKind"}
    assert member["properties"]["can_write"]["type"] == "boolean"


def test_service_status_has_todays_counts(doc):
    status = doc["components"]["schemas"]["ServiceStatus"]
    assert "today" in status["required"]
    today = status["properties"]["today"]
    assert set(today["required"]) == {"reviewed", "comments", "failed"}
    assert all(today["properties"][k]["type"] == "integer" for k in today["required"])


def test_undo_contract(doc):
    assert "undone" in doc["components"]["schemas"]["ReviewStatus"]["enum"]
    op = doc["paths"]["/reviews/{id}/undo"]["post"]
    ok = op["responses"]["200"]["content"]["application/json"]
    assert ok["schema"] == {"$ref": "#/components/schemas/UndoResult"}
    undo = doc["components"]["schemas"]["UndoResult"]
    assert set(undo["required"]) == {"deleted", "kept_with_replies"}
    assert undo["properties"]["kept_with_replies"]["items"]["type"] == "string"
    assert "no-write-token" in str(op["responses"]["409"]) or "no-write-token" in op["description"]


def test_review_changes_contract(doc):
    row = doc["components"]["schemas"]["ChangeRequestRow"]
    assert {"last_reviewed_head", "changed_since_review"} <= set(row["required"])
    assert row["properties"]["last_reviewed_head"]["type"] == ["string", "null"]
    assert row["properties"]["changed_since_review"]["type"] == "boolean"
    op = doc["paths"]["/change-requests/{ref}/review-now"]["post"]
    assert op["requestBody"]["required"] is False
    body = doc["components"]["schemas"]["ReviewNowRequest"]
    assert body["properties"]["scope"]["enum"] == ["changes", "full"]
    assert "nothing-new" in str(op["responses"]["409"])


def test_review_hardening_contract(doc):
    s = doc["components"]["schemas"]
    assert s["ConnectionCreate"]["properties"]["id"]["$ref"] == "#/components/schemas/ConnectionIdValue"
    for name in ("Connection", "ConnectionSummary"):
        assert "paused_reason" in s[name]["required"] and s[name]["properties"]["paused_reason"]["type"] == ["string", "null"]
    add = doc["paths"]["/connections"]["post"]
    assert "keyring-unavailable" in str(add["responses"]["422"])
    assert "head-moved" in str(doc["paths"]["/change-requests/{ref}/approve"]["post"]["responses"]["409"])


def test_pause_reason_documents_null(doc):
    desc = doc["components"]["schemas"]["ServiceStatus"]["properties"]["pause_reason"]["description"]
    assert "null when paused without a reason" in desc


def _example(doc, path, method="get", status="200"):
    return doc["paths"][path][method]["responses"][status]["content"]["application/json"]["example"]


def test_state_and_connections_examples_agree(doc):
    state, listed = _example(doc, "/state")["connections"], _example(doc, "/connections")
    assert [c["id"] for c in state] == [c["id"] for c in listed]
    by_id = {c["id"]: c for c in listed}
    for c in state:  # the overview's summary is the same connection, field for field
        assert c == {k: by_id[c["id"]][k] for k in c}, c["id"]
    created = _example(doc, "/connections", "post", "201")  # the add, before its later checks
    assert {k: v for k, v in created.items() if k != "last_ok_at"} == {
        k: v for k, v in by_id[created["id"]].items() if k != "last_ok_at"}
