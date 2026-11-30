"""`mergewise dev-stub`: serve every operation's documented example, so clients can be built before the service.

Any non-empty bearer token is accepted. `/events` sends its example stream once and closes.
"""
import json
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

from mergewise.contract import load_openapi

BASE = "/api/v1"
METHODS = ("get", "put", "post", "delete", "patch")
LOCAL_ORIGIN = re.compile(r"^http://(localhost|127\.0\.0\.1)(:\d+)?$")


def _route_regex(template: str) -> re.Pattern:
    # Match raw (still percent-encoded) segments, so a ref with %2F stays one segment.
    parts = [r"[^/]+" if re.fullmatch(r"\{[^}]+\}", p) else re.escape(p) for p in template.split("/")]
    return re.compile("^" + "/".join(parts) + "$")


def _routes(doc: dict) -> list[tuple[re.Pattern, dict]]:
    out = [(_route_regex(path), item) for path, item in doc["paths"].items()]
    # Literal templates before parameterised ones of the same length.
    return sorted(out, key=lambda r: r[0].pattern.count("[^/]+"))


def _first_success(op: dict) -> tuple[int, str | None, object]:
    code = min(int(c) for c in op["responses"] if str(c).startswith("2"))
    resp = op["responses"][str(code)]
    content = resp.get("content")
    if not content:
        return code, None, None
    media, body = next(iter(content.items()))
    return code, media, body.get("example")


def make_stub_server(port: int = 8766, host: str = "127.0.0.1") -> ThreadingHTTPServer:
    doc = load_openapi()
    routes = _routes(doc)
    default_security = doc.get("security", [])

    class Handler(BaseHTTPRequestHandler):
        server_version = "mergewise-dev-stub"

        def log_message(self, fmt, *args):  # quiet: the stub is for local development
            pass

        def _cors(self):
            origin = self.headers.get("Origin", "")
            if LOCAL_ORIGIN.match(origin):
                self.send_header("Access-Control-Allow-Origin", origin)
                self.send_header("Vary", "Origin")
                self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type")
                self.send_header("Access-Control-Allow-Methods", "GET, POST, PUT, PATCH, DELETE, OPTIONS")

        def _send(self, code: int, media: str | None = None, body: bytes = b""):
            self.send_response(code)
            self._cors()
            if media:
                self.send_header("Content-Type", media)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if body:
                self.wfile.write(body)

        def _error(self, code: int, err: str, message: str):
            self._send(code, "application/json", json.dumps({"error": {"code": err, "message": message}}).encode())

        def _handle(self, method: str):
            length = int(self.headers.get("Content-Length") or 0)
            if length:
                self.rfile.read(length)
            path = urlsplit(self.path).path
            if not path.startswith(BASE):
                return self._error(404, "not_found", f"no route {path}")
            sub = path[len(BASE):] or "/"
            item = next((it for rx, it in routes if rx.match(sub)), None)
            if item is None:
                return self._error(404, "not_found", f"no route {sub}")
            op = item.get(method)
            if op is None:
                return self._error(405, "method_not_allowed", f"{method.upper()} {sub}")
            if op.get("security", default_security):
                auth = self.headers.get("Authorization", "")
                if not (auth.startswith("Bearer ") and auth[7:].strip()):
                    return self._error(401, "unauthorized", "missing or invalid bearer token")
            code, media, example = _first_success(op)
            if media is None:
                return self._send(code)
            if media == "application/json":
                body = json.dumps(example).encode()
            else:
                body = str(example).encode()
            if media.startswith("text/"):
                media += "; charset=utf-8"
            self._send(code, media, body)

        def do_OPTIONS(self):
            self._send(204)

        def do_GET(self):
            self._handle("get")

        def do_POST(self):
            self._handle("post")

        def do_PUT(self):
            self._handle("put")

        def do_PATCH(self):
            self._handle("patch")

        def do_DELETE(self):
            self._handle("delete")

    return ThreadingHTTPServer((host, port), Handler)


def serve_stub(port: int = 8766) -> None:
    server = make_stub_server(port=port)
    print(f"mergewise dev-stub on http://127.0.0.1:{server.server_address[1]}{BASE} (any bearer token)", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
