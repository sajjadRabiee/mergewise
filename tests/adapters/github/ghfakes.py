import json
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

FIX = Path(__file__).resolve().parents[2] / "fixtures" / "github"


def fixture(name):
    return json.loads((FIX / name).read_text())


class FakeTransport:
    """Routes (METHOD, path) to scripted responses; a list is served one item per call (pages)."""

    def __init__(self, routes):
        self.routes = {k: (list(v) if isinstance(v, list) else v) for k, v in routes.items()}
        self.calls = []

    def __call__(self, method, url, headers, body):
        parts = urlsplit(url)
        self.calls.append({"method": method, "url": url, "path": parts.path, "query": parse_qs(parts.query),
                           "headers": headers, "body": json.loads(body) if body else None})
        route = self.routes.get((method, parts.path))
        if route is None:
            return 404, {}, b'{"message":"404 Not found"}'
        if callable(route):
            route = route(self.calls[-1])
        if isinstance(route, list):
            route = route.pop(0) if len(route) > 1 else route[0]
        status, hdrs, data = route
        return status, hdrs, data if isinstance(data, bytes) else json.dumps(data).encode()
