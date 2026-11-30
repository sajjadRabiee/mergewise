"""Shared HTTP transport for host adapters: JSON in and out, 401 → TokenExpired, >= 300 → HostError.

A transport is `(method, url, headers, body) -> (status, headers, body)`, so tests replace the network.
Error messages carry the status and a short excerpt of the host's answer, never a request header.
"""
import json
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable

from mergewise.application.ports.code_host import HostError, TokenExpired

Transport = Callable[[str, str, dict, bytes | None], tuple[int, dict, bytes]]
TIMEOUT_S = 30


def urllib_transport(method: str, url: str, headers: dict, body: bytes | None) -> tuple[int, dict, bytes]:
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_S) as resp:
            return resp.status, {k.lower(): v for k, v in resp.headers.items()}, resp.read()
    except urllib.error.HTTPError as e:
        return e.code, {k.lower(): v for k, v in e.headers.items()}, e.read()
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise HostError(0, f"network error: {type(e).__name__}") from None


class HttpClient:
    def __init__(self, api_base: str, auth_headers: dict, connection_id: str, transport: Transport | None = None,
                 extra_headers: dict | None = None):
        self.api_base = api_base.rstrip("/")
        self._auth = dict(auth_headers)
        self._extra = dict(extra_headers or {})
        self.connection_id = connection_id
        self.transport = transport or urllib_transport

    def __repr__(self) -> str:
        return f"HttpClient({self.api_base!r}, connection={self.connection_id!r})"

    def url(self, path: str, params: dict | None = None) -> str:
        url = path if path.startswith("http") else self.api_base + path
        if params:
            url += ("&" if "?" in url else "?") + urllib.parse.urlencode(params, doseq=True)
        return url

    def request(self, method: str, path: str, params: dict | None = None, json_body=None) -> tuple[dict, object]:
        headers = {"Accept": "application/json", **self._extra, **self._auth}
        body = None
        if json_body is not None:
            body = json.dumps(json_body).encode()
            headers["Content-Type"] = "application/json"
        status, hdrs, raw = self.transport(method, self.url(path, params), headers, body)
        hdrs = {k.lower(): v for k, v in (hdrs or {}).items()}
        if status == 401:
            raise TokenExpired(self.connection_id)
        if status >= 300 or status < 200:
            raise HostError(status, _excerpt(raw))
        if not raw:
            return hdrs, None
        try:
            return hdrs, json.loads(raw)
        except ValueError:
            raise HostError(status, "the host answered with something that is not JSON") from None

    def get(self, path: str, params: dict | None = None):
        return self.request("GET", path, params)[1]


def _excerpt(raw: bytes) -> str:
    text = (raw or b"")[:200].decode("utf-8", "replace")
    try:
        data = json.loads(raw)
        if isinstance(data, dict):
            text = str(data.get("message") or data.get("error") or text)[:200]
    except ValueError:
        pass
    return text
