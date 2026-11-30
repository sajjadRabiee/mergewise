"""A small client for the local mergewise API (the CLI's read and admin commands go through it)."""
import json
import urllib.error
import urllib.request


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(f"{code}: {message}" if message else code)
        self.status, self.code, self.message = status, code, message


def _urllib(base: str, token: str):
    def transport(method: str, path: str, body):
        req = urllib.request.Request(base + path, method=method,
                                     data=json.dumps(body).encode() if body is not None else None)
        req.add_header("Authorization", f"Bearer {token}")
        if body is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                status, ctype, raw = resp.status, resp.headers.get("Content-Type", ""), resp.read()
        except urllib.error.HTTPError as e:
            status, ctype, raw = e.code, e.headers.get("Content-Type", ""), e.read()
        except (urllib.error.URLError, OSError) as e:
            raise ApiError(0, "unreachable", f"the mergewise service is not answering ({type(e).__name__}); "
                                             "start it with `mergewise serve`") from None
        if not raw:
            return status, None
        return status, json.loads(raw) if ctype.startswith("application/json") else raw.decode()
    return transport


class ApiClient:
    def __init__(self, base: str, token: str, transport=None):
        self.base = base.rstrip("/")
        self.transport = transport or _urllib(self.base, token)

    def call(self, method: str, path: str, body=None):
        status, data = self.transport(method, path, body)
        if status >= 400:
            err = (data or {}).get("error", {}) if isinstance(data, dict) else {}
            raise ApiError(status, err.get("code", "error"), err.get("message", ""))
        return data
