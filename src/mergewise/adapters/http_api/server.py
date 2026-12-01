"""The HTTP server: 127.0.0.1 only, Host check, bearer auth, CORS for configured origins, JSON errors, SSE."""
import hmac
import json
import logging
import mimetypes
import queue
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlsplit

from mergewise.application.ports.code_host import HostError, TokenExpired
from mergewise.application.ports.secrets import SecretUnavailable
from mergewise.application.use_cases.errors import Busy, Conflict, ConnectionRefused, Invalid, NotFound, UseCaseError

from .routes import Request, Response, Routes
from .sse import HEARTBEAT, HEARTBEAT_S

BASE = "/api/v1"
SECURITY_HEADERS = {
    "Content-Security-Policy": "frame-ancestors 'none'",
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
}
log = logging.getLogger("mergewise.http")


def _error(status: int, code: str, message: str) -> Response:
    return Response(status, {"error": {"code": code, "message": message}})


def error_response(exc: Exception) -> Response:
    if isinstance(exc, NotFound):
        return _error(404, exc.code, str(exc))
    if isinstance(exc, (Conflict, Busy)):
        return _error(409, exc.code, str(exc))
    if isinstance(exc, (Invalid, ConnectionRefused, ValueError)):
        code = exc.code if isinstance(exc, UseCaseError) else "invalid"
        return _error(422, code, str(exc))
    if isinstance(exc, SecretUnavailable):
        return _error(422, "keyring-unavailable", "the keyring could not be read; unlock it or use env tokens")
    if isinstance(exc, TokenExpired):
        return _error(502, "token-expired", "the host rejected the token")
    if isinstance(exc, HostError):
        return _error(502, "host-error", f"the host failed ({exc.status})")
    if isinstance(exc, UseCaseError):
        return _error(409, exc.code, str(exc))
    log.error("internal error: %s", type(exc).__name__)
    return _error(500, "internal", "internal error")


def make_server(app, port: int, host: str = "127.0.0.1") -> ThreadingHTTPServer:
    routes = Routes(app)

    class Handler(BaseHTTPRequestHandler):
        server_version = "mergewise"
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):  # request lines only, never headers or bodies
            log.info("%s %s", self.command, urlsplit(self.path).path)

        # -- checks
        def _allowed_hosts(self) -> set[str]:
            bound = self.server.server_address[1]
            return {f"127.0.0.1:{bound}", f"localhost:{bound}"}

        def _origins(self) -> set[str]:
            bound = self.server.server_address[1]
            return set(app.config.cors_origins) | {f"http://127.0.0.1:{bound}", f"http://localhost:{bound}"}

        def end_headers(self) -> None:
            for name, value in SECURITY_HEADERS.items():  # every response: API, dashboard, errors, events
                self.send_header(name, value)
            super().end_headers()

        def _cors(self) -> None:
            origin = self.headers.get("Origin")
            if origin and origin in self._origins():
                self.send_header("Access-Control-Allow-Origin", origin)
                self.send_header("Vary", "Origin")
                self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type")
                self.send_header("Access-Control-Allow-Methods", "GET, POST, PUT, PATCH, DELETE, OPTIONS")

        def _authorized(self) -> bool:
            auth = self.headers.get("Authorization", "")
            given = auth[7:].strip() if auth.startswith("Bearer ") else ""
            return bool(given) and hmac.compare_digest(given.encode(), app.api_token.encode())

        # -- output
        def _send(self, resp: Response) -> None:
            if resp.body is None:
                data = b""
            elif isinstance(resp.body, bytes):
                data = resp.body
            elif resp.content_type.startswith("application/json"):
                data = json.dumps(resp.body).encode()
            else:
                data = str(resp.body).encode()
            self.send_response(resp.status)
            self._cors()
            if data:
                self.send_header("Content-Type", resp.content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            if data and self.command != "HEAD":  # HEAD: the GET status and headers, never the body
                self.wfile.write(data)

        def _static(self, method: str, path: str) -> None:
            """The dashboard build at /: a file when it exists inside the build; index.html for extension-less
            client-side routes; 404 for any other missing path."""
            root = Path(app.config.dashboard_dir).resolve() if app.config.dashboard_dir else None
            if root is None or method != "GET":
                return self._send(_error(404, "not_found", "no such route"))
            rel = unquote(path).lstrip("/")
            target = (root / rel).resolve()
            if not target.is_relative_to(root) or not target.is_file():
                # a missing file (an extension, or anything under assets/) is a broken build: fail visibly;
                # only extension-less paths are client-side routes that get index.html
                last = rel.rsplit("/", 1)[-1]
                if "." in last or rel == "assets" or rel.startswith("assets/"):
                    return self._send(_error(404, "not_found", "no such file in the dashboard build"))
                target = root / "index.html"
            if not target.is_file():
                return self._send(_error(404, "not_found", "no dashboard build"))
            ctype = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
            if ctype.startswith("text/") or ctype in ("application/javascript", "application/json"):
                ctype += "; charset=utf-8"
            self._send(Response(200, target.read_bytes(), ctype))

        def _events(self) -> None:
            if self.command == "HEAD":  # the stream's headers, then close: no subscription, no events
                self.send_response(200)
                self._cors()
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.close_connection = True
                return
            q = app.bus.subscribe()
            try:
                self.send_response(200)
                self._cors()
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Connection", "keep-alive")
                self.end_headers()
                self.close_connection = True
                self.wfile.write(b": connected\n\n")
                self.wfile.flush()
                while not app.closing.is_set():
                    try:
                        chunk = q.get(timeout=HEARTBEAT_S)
                    except queue.Empty:
                        chunk = HEARTBEAT
                    self.wfile.write(chunk)
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            finally:
                app.bus.unsubscribe(q)

        # -- dispatch
        def _handle(self, method: str) -> None:
            if self.headers.get("Host", "") not in self._allowed_hosts():
                return self._send(_error(403, "bad-host", "requests must address 127.0.0.1 or localhost"))
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b""
            parts = urlsplit(self.path)
            if method == "OPTIONS":
                origin = self.headers.get("Origin")
                ok = origin in self._origins() if origin else False
                return self._send(Response(204) if ok else _error(403, "origin", "origin not allowed"))
            if not parts.path.startswith(BASE + "/") and parts.path != BASE:
                return self._static(method, parts.path)
            path = parts.path[len(BASE):] or "/"
            handler, params = routes.match(method, path)
            if handler is None:
                if params:
                    return self._send(_error(405, "method_not_allowed", f"{method} is not allowed here"))
                if path == "/events" and method == "GET":
                    if not self._authorized():
                        return self._send(_error(401, "unauthorized", "missing or invalid bearer token"))
                    return self._events()
                return self._send(_error(404, "not_found", "no such route"))
            if path != "/health" and not self._authorized():
                return self._send(_error(401, "unauthorized", "missing or invalid bearer token"))
            body = None
            if raw:
                try:
                    body = json.loads(raw)
                except ValueError:
                    return self._send(_error(422, "invalid", "the body is not JSON"))
            elif method in ("POST", "PUT", "PATCH") and handler.__name__ in (
                    "add_connection", "update_connection", "put_settings"):
                return self._send(_error(422, "invalid", "a JSON body is required"))
            try:
                resp = handler(Request(method, params, parts.query, body))
            except Exception as exc:  # noqa: BLE001 - every failure becomes an error envelope
                resp = error_response(exc)
            self._send(resp)

        def do_GET(self):
            self._handle("GET")

        def do_HEAD(self):  # routed as GET; _send and _events leave the body out
            self._handle("GET")

        def do_POST(self):
            self._handle("POST")

        def do_PUT(self):
            self._handle("PUT")

        def do_PATCH(self):
            self._handle("PATCH")

        def do_DELETE(self):
            self._handle("DELETE")

        def do_OPTIONS(self):
            self._handle("OPTIONS")

    server = ThreadingHTTPServer((host, port), Handler)
    server.daemon_threads = True
    app.bound_port = server.server_address[1]
    return server
