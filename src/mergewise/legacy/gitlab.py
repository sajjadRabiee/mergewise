import json
import os
import urllib.error
import urllib.parse
import urllib.request

import keyring

from .config import HOST

BASE = f"https://{HOST}/api/v4"
KEYRING_SERVICE = "mr-review-gitlab"
KEYRING_ACCOUNT = "token"
KEYRING_ACCOUNTS = {"write": KEYRING_ACCOUNT, "readonly": "readonly-token"}
# a token whose scopes are all in here cannot write to GitLab
READONLY_SCOPES = {"read_api", "read_repository", "read_user"}


class TokenExpired(Exception):
    pass


class KeychainError(Exception):
    """The Keychain could not give a token (locked, denied, backend error): not an expired token."""


class WriteKeychainError(KeychainError):
    """The Keychain refused the write token's item specifically (record's pause reason `write-keychain`)."""


class GitLabError(Exception):
    def __init__(self, status: int, message: str = ""):
        super().__init__(f"GitLab HTTP {status}: {message}")
        self.status = status


def get_token(kind: str = "write") -> str:
    """The write token (Keychain, else $GITLAB_TOKEN) or the read-only one (Keychain only, never env).

    Automatic reviews run with the read-only token; only trusted code (record) holds the write token.
    """
    if kind not in KEYRING_ACCOUNTS:
        raise ValueError(f"unknown token kind {kind!r}")
    token = keyring.get_password(KEYRING_SERVICE, KEYRING_ACCOUNTS[kind])
    if not token and kind == "write":
        token = os.environ.get("GITLAB_TOKEN")
    if not token:
        raise TokenExpired(f"no {kind} token")
    return token


def readonly_scopes_ok(scopes) -> bool:
    return bool(scopes) and set(scopes) <= READONLY_SCOPES


def _urllib_transport(method, url, headers, body):
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status, {k.lower(): v for k, v in resp.headers.items()}, resp.read()
    except urllib.error.HTTPError as e:
        return e.code, {k.lower(): v for k, v in e.headers.items()}, e.read()


def enc(project: str) -> str:
    return urllib.parse.quote(project, safe="")


class Client:
    def __init__(self, transport=None, kind: str = "write"):
        self.transport = transport or _urllib_transport
        self.kind = kind

    def _request(self, method, path, params=None):
        url = BASE + path
        if params:
            url += "?" + urllib.parse.urlencode(params)
        headers = {"PRIVATE-TOKEN": get_token(self.kind), "Accept": "application/json"}
        status, hdrs, raw = self.transport(method, url, headers, None)
        if status == 401:
            raise TokenExpired("401 from GitLab")
        if status >= 300:
            raise GitLabError(status, raw[:200].decode("utf-8", "replace"))
        return hdrs, (json.loads(raw) if raw else None)

    def get(self, path, params=None, paginate=False):
        if not paginate:
            return self._request("GET", path, params)[1]
        out, page = [], 1
        while page:
            hdrs, data = self._request("GET", path, {**(params or {}), "page": page})
            out.extend(data)
            nxt = hdrs.get("x-next-page", "")
            page = int(nxt) if nxt else 0
        return out

    def reviewer_mrs(self, user_id):
        return self.get(
            "/merge_requests",
            {"reviewer_id": user_id, "state": "opened", "scope": "all", "per_page": 100},
            paginate=True,
        )

    def mr(self, project, iid):
        return self.get(f"/projects/{enc(project)}/merge_requests/{iid}")

    def discussions(self, project, iid):
        return self.get(f"/projects/{enc(project)}/merge_requests/{iid}/discussions", {"per_page": 100}, paginate=True)

    def notes(self, project, iid):
        return self.get(f"/projects/{enc(project)}/merge_requests/{iid}/notes", {"per_page": 100}, paginate=True)

    def mr_versions(self, project, iid):
        """The MR's diff versions, one per push: `head_commit_sha` and `created_at` (when that push arrived)."""
        return self.get(f"/projects/{enc(project)}/merge_requests/{iid}/versions", {"per_page": 100}, paginate=True)

    def commits(self, project, iid):
        return self.get(f"/projects/{enc(project)}/merge_requests/{iid}/commits")

    def compare(self, project, from_sha, to_sha):
        return self.get(
            f"/projects/{enc(project)}/repository/compare",
            {"from": from_sha, "to": to_sha, "straight": "true"},
        )

    def search_mrs(self, project, source_branch):
        return self.get(
            f"/projects/{enc(project)}/merge_requests",
            {"state": "opened", "source_branch": source_branch},
        )

    def approve(self, project, iid):
        return self._request("POST", f"/projects/{enc(project)}/merge_requests/{iid}/approve")[1]
