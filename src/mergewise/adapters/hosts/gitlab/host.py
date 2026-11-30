"""GitLabHost: the CodeHost port on the GitLab REST API v4 (gitlab.com or self-hosted, with a path prefix)."""
from datetime import UTC, datetime
from urllib.parse import quote

from mergewise.adapters.hosts.http import HttpClient, Transport
from mergewise.application.ports.code_host import (
    Account,
    CodePosition,
    DiffRefs,
    HostError,
    PostedNote,
    Repo,
    RepoPage,
    Thread,
    TokenExpired,
    TokenInfo,
)
from mergewise.domain.change_request import ChangeRef, ChangeRequest
from mergewise.domain.connection import Connection, RepoScope
from mergewise.domain.policies.classify import FileDiff

from . import mapping
from .mapping import format_ref, parse_web_ref  # noqa: F401 - the GitLab ref formats live here

PER_PAGE = 100


def _enc(repo: str) -> str:
    return quote(repo, safe="")


class GitLabHost:
    def __init__(self, connection: Connection, token: str, transport: Transport | None = None):
        self.connection = connection
        self.base_url = connection.base_url.rstrip("/")
        self.http = HttpClient(f"{self.base_url}/api/v4", {"PRIVATE-TOKEN": token}, connection.id, transport)
        self._me: Account | None = None

    def __repr__(self) -> str:
        return f"GitLabHost({self.connection.id!r}, {self.base_url!r})"

    # -- paths
    def _mr(self, ref: ChangeRef) -> str:
        return f"/projects/{_enc(ref.repo)}/merge_requests/{ref.number}"

    def _all_pages(self, path: str, params: dict) -> list:
        out, page = [], "1"
        while page:
            hdrs, data = self.http.request("GET", path, {**params, "per_page": PER_PAGE, "page": page})
            out.extend(data or [])
            page = hdrs.get("x-next-page") or ""
        return out

    # -- identity and tokens
    def whoami(self) -> Account:
        if self._me is None:
            u = self.http.get("/user")
            self._me = Account(id=str(u["id"]), username=u.get("username") or "")
        return self._me

    def token_scopes(self) -> TokenInfo:
        try:
            pat = self.http.get("/personal_access_tokens/self")
        except TokenExpired:
            raise
        except HostError:
            return TokenInfo(read_only=False, verified=False)
        scopes = tuple(pat.get("scopes") or ())
        expires = pat.get("expires_at")
        expires_at = datetime.fromisoformat(expires).replace(tzinfo=UTC) if expires else None
        read_only = bool(scopes) and set(scopes) <= mapping.READONLY_SCOPES
        return TokenInfo(read_only=read_only, verified=True, scopes=scopes, expires_at=expires_at)

    # -- repos and change requests
    def list_accessible_repos(self, query: str = "", page: str | None = None) -> RepoPage:
        params = {"membership": "true", "simple": "true", "order_by": "path", "sort": "asc",
                  "per_page": PER_PAGE, "page": page or "1"}
        if query:
            params["search"] = query
        hdrs, data = self.http.request("GET", "/projects", params)
        repos = [Repo(id=str(p["id"]), full_name=p["path_with_namespace"], web_url=p.get("web_url") or "")
                 for p in data or []]
        return RepoPage(repos, hdrs.get("x-next-page") or None)

    def list_review_requests(self, scope: RepoScope) -> list[ChangeRequest]:
        me = self.whoami().id
        mrs = self._all_pages("/merge_requests", {"reviewer_id": me, "state": "opened", "scope": "all"})
        crs = [mapping.change_request(m, self.connection.id, me) for m in mrs]
        return [c for c in crs if scope.allows(c.ref.repo)]

    def get_change_request(self, ref: ChangeRef) -> ChangeRequest:
        cr = mapping.change_request(self.http.get(self._mr(ref)), self.connection.id, self.whoami().id)
        return cr

    def find_by_branch(self, repo: str, branch: str) -> list[ChangeRequest]:
        data = self.http.get(f"/projects/{_enc(repo)}/merge_requests", {"state": "opened", "source_branch": branch})
        me = self.whoami().id
        return [mapping.change_request(m, self.connection.id, me) for m in data or []]

    def linked_refs(self, cr: ChangeRequest) -> set[ChangeRef]:
        found = mapping.linked_refs(f"{cr.title}\n{cr.description}", self.connection.id, self.base_url)
        return {r for r in found if r != cr.ref}

    def pushed_at(self, ref: ChangeRef, head: str) -> datetime | None:
        """When `head` was pushed (its diff version's created_at); None when unknown or GitLab fails (the caller
        then uses now). A dead token still raises."""
        try:
            versions = self._all_pages(f"{self._mr(ref)}/versions", {})
        except TokenExpired:
            raise
        except HostError:
            return None
        return mapping.push_time(versions, head)

    def diff_refs(self, ref: ChangeRef) -> DiffRefs:
        d = self.http.get(self._mr(ref)).get("diff_refs") or {}
        if not d.get("head_sha"):
            raise HostError(409, f"{format_ref(ref)} has no diff refs (empty or closed)")
        return DiffRefs(d.get("base_sha") or "", d.get("start_sha") or "", d["head_sha"])

    def compare(self, repo: str, from_sha: str, to_sha: str) -> list[FileDiff]:
        data = self.http.get(f"/projects/{_enc(repo)}/repository/compare",
                             {"from": from_sha, "to": to_sha, "straight": "true"})
        return [FileDiff(d.get("old_path") or "", d.get("diff") or "", d.get("new_path"), bool(d.get("new_file")),
                         bool(d.get("deleted_file")), bool(d.get("renamed_file"))) for d in (data or {}).get("diffs") or []]

    # -- threads and posting
    def list_threads(self, ref: ChangeRef) -> list[Thread]:
        return [mapping.thread(d) for d in self._all_pages(f"{self._mr(ref)}/discussions", {})]

    def _discussion(self, ref: ChangeRef, payload: dict) -> PostedNote:
        _, d = self.http.request("POST", f"{self._mr(ref)}/discussions", json_body=payload)
        notes = (d or {}).get("notes") or [{}]
        return PostedNote(id=str(notes[0].get("id")), thread_id=str((d or {}).get("id")))

    def post_inline(self, ref: ChangeRef, at: CodePosition, body: str) -> PostedNote:
        position = {"position_type": "text", "base_sha": at.base_sha, "start_sha": at.start_sha,
                    "head_sha": at.head_sha, "old_path": at.old_path or at.path, "new_path": at.path}
        position["new_line" if at.side == "new" else "old_line"] = int(at.line)
        return self._discussion(ref, {"body": body, "position": position})

    def post_summary(self, ref: ChangeRef, body: str) -> PostedNote:
        return self._discussion(ref, {"body": body})

    def reply(self, ref: ChangeRef, thread_id: str, body: str) -> PostedNote:
        _, n = self.http.request("POST", f"{self._mr(ref)}/discussions/{quote(thread_id, safe='')}/notes",
                                 json_body={"body": body})
        return PostedNote(id=str((n or {}).get("id")), thread_id=thread_id)

    def approve(self, ref: ChangeRef, head_sha: str | None = None) -> None:
        self.http.request("POST", f"{self._mr(ref)}/approve", json_body={"sha": head_sha} if head_sha else None)

    def delete_note(self, ref: ChangeRef, note_id: str, thread_id: str | None) -> None:
        self.http.request("DELETE", f"{self._mr(ref)}/notes/{quote(str(note_id), safe='')}")

    # -- git
    def clone_url(self, repo: str) -> str:
        return f"{self.base_url}/{repo}.git"

    def fetch_head_ref(self, ref: ChangeRef) -> str:
        return f"refs/merge-requests/{ref.number}/head"
