"""A static dashboard build served by the core at /, same origin as the API."""
import pytest
from apiharness import Api


@pytest.fixture
def dash(tmp_path):
    build = tmp_path / "dashboard"
    (build / "assets").mkdir(parents=True)
    (build / "index.html").write_text("<!doctype html><title>mergewise</title>")
    (build / "assets" / "app.js").write_text("console.log('hi')")
    (tmp_path / "secret.txt").write_text("outside the build")
    (tmp_path / "config.toml").write_text(f'[ui]\ndashboard_dir = "{build}"\n')
    a = Api(tmp_path)
    yield a
    a.close()


def get(api, path):
    import urllib.error
    import urllib.request

    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{api.port}{path}", timeout=5) as r:
            return r.status, r.headers.get("Content-Type", ""), r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.headers.get("Content-Type", ""), e.read()


def test_index_assets_and_spa_fallback(dash):
    assert get(dash, "/")[2].startswith(b"<!doctype html>")
    status, ctype, body = get(dash, "/assets/app.js")
    assert status == 200 and "javascript" in ctype and body == b"console.log('hi')"
    status, ctype, body = get(dash, "/reviews/41")  # a client-side route
    assert status == 200 and ctype.startswith("text/html") and body.startswith(b"<!doctype html>")


def test_never_serves_outside_the_build(dash):
    for path in ("/../secret.txt", "/%2e%2e/secret.txt", "/assets/../../secret.txt"):
        assert b"outside the build" not in get(dash, path)[2], path


def test_api_still_needs_its_token_and_dashboard_url_is_the_own_origin(dash):
    assert dash.call("GET", "/state", token=None)[0] == 401
    state = dash.call("GET", "/state")[1]
    assert state["service"]["dashboard_url"] == f"http://127.0.0.1:{dash.port}/"


def test_without_a_dashboard_dir_root_is_404(tmp_path):
    a = Api(tmp_path)
    try:
        assert get(a, "/")[0] == 404
    finally:
        a.close()


SECURITY = {"Content-Security-Policy": "frame-ancestors 'none'", "X-Frame-Options": "DENY",
            "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer"}


def _headers(api, path, method="GET", token=True):
    import urllib.error
    import urllib.request

    req = urllib.request.Request(f"http://127.0.0.1:{api.port}{path}", method=method)
    if token:
        req.add_header("Authorization", f"Bearer {api.token}")
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.headers
    except urllib.error.HTTPError as e:
        return e.headers


def test_security_headers_on_every_response(dash):
    for path, method, token in (("/api/v1/state", "GET", True), ("/api/v1/state", "GET", False),
                                ("/api/v1/nope", "GET", True), ("/", "GET", False), ("/assets/app.js", "GET", False),
                                ("/api/v1/state", "OPTIONS", False)):
        h = _headers(dash, path, method, token)
        for k, v in SECURITY.items():
            assert v in (h.get(k) or ""), (path, method, k)


@pytest.mark.parametrize("path", ["/assets/missing.js", "/assets/chunk", "/missing.css", "/favicon.ico",
                                  "/reviews/41.json"])
def test_a_missing_file_is_404_not_the_index(dash, path):
    status, _, body = get(dash, path)
    assert status == 404 and not body.startswith(b"<!doctype html>")


def test_extension_less_routes_still_get_the_index(dash):
    for path in ("/queue", "/reviews/41", "/connections/gl-1"):
        status, _, body = get(dash, path)
        assert status == 200 and body.startswith(b"<!doctype html>"), path
