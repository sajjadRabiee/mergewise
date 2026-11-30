"""GitHubHost: the CodeHost port on the GitHub REST API (github.com or GitHub Enterprise Server)."""
from datetime import datetime
from urllib.parse import quote

from mergewise.adapters.hosts.http import HttpClient, Transport
from mergewise.application.ports.code_host import (
    Account,
    CodePosition,
    DiffRefs,
    PostedNote,
    Repo,
    RepoPage,
    Thread,
    TokenInfo,
)
from mergewise.domain.change_request import ChangeRef, ChangeRequest
from mergewise.domain.connection import Connection, RepoScope
from mergewise.domain.policies.classify import FileDiff

from . import mapping
from .mapping import format_ref, parse_web_ref  # noqa: F401 - the GitHub ref formats live here

PER_PAGE = 100
CLASSIC_CAN_WRITE = ("This classic token can write (scope {scope}). Use a fine-grained token with Contents: read and "
                     "Pull requests: read as the read token.")


READ_ONLY_SCOPES = ("user:email",)  # plus every read:* scope


def writable_scope(scopes) -> str | None:
    """The first classic-token scope that is not known to only read, or None when every scope only reads.
    An allow-list: a scope GitHub adds later counts as able to write until listed here."""
    for s in scopes:
        if not (s.startswith("read:") or s in READ_ONLY_SCOPES):
            return s
    return None


class GitHubHost:
    def __init__(self, connection: Connection, token: str, transport: Transport | None = None):
        self.connection = connection
        self.base_url = connection.base_url.rstrip("/")
        self.http = HttpClient(mapping.api_base(self.base_url), {"Authorization": f"Bearer {token}"}, connection.id,
                               transport, extra_headers={"Accept": "application/vnd.github+json",
                                                         "X-GitHub-Api-Version": "2022-11-28"})
        self._me: Account | None = None

    def __repr__(self) -> str:
        return f"GitHubHost({self.connection.id!r}, {self.base_url!r})"

    @staticmethod
    def _repo(repo: str) -> str:
        owner, name = repo.split("/", 1)
        return f"/repos/{quote(owner, safe='')}/{quote(name, safe='')}"

    def _pull(self, ref: ChangeRef) -> str:
        return f"{self._repo(ref.repo)}/pulls/{ref.number}"

    def _all_pages(self, path: str, params: dict | None = None, key: str | None = None) -> list:
        out, page = [], "1"
        while page:
            hdrs, data = self.http.request("GET", path, {**(params or {}), "per_page": PER_PAGE, "page": page})
            out.extend((data or {}).get(key, []) if key else (data or []))
            page = mapping.next_page(hdrs.get("link"))
        return out

    # -- identity and tokens
    def whoami(self) -> Account:
        if self._me is None:
            u = self.http.get("/user")
            self._me = Account(id=str(u["id"]), username=u.get("login") or "")
        return self._me

    def token_scopes(self) -> TokenInfo:
        hdrs, u = self.http.request("GET", "/user")
        self._me = self._me or Account(id=str(u["id"]), username=u.get("login") or "")
        raw = hdrs.get("x-oauth-scopes")
        if raw is None:  # fine-grained token: GitHub does not report its permissions
            return TokenInfo(read_only=False, verified=False)
        scopes = tuple(s.strip() for s in raw.split(",") if s.strip())
        writes = writable_scope(scopes)
        return TokenInfo(read_only=writes is None, verified=True, scopes=scopes,
                         warning=CLASSIC_CAN_WRITE.format(scope=writes) if writes else None)

    # -- repos and pull requests
    def list_accessible_repos(self, query: str = "", page: str | None = None) -> RepoPage:
        hdrs, data = self.http.request("GET", "/user/repos", {"per_page": PER_PAGE, "page": page or "1",
                                                              "sort": "full_name"})
        repos = [Repo(str(r["id"]), r["full_name"], r.get("html_url") or "") for r in data or []
                 if query.lower() in r["full_name"].lower()]
        return RepoPage(repos, mapping.next_page(hdrs.get("link")))

    def list_review_requests(self, scope: RepoScope) -> list[ChangeRequest]:
        """Open PRs where I am directly requested (i_am_reviewer), plus PRs I already reviewed (i_am_reviewer
        false): GitHub drops a reviewer from requested_reviewers once they review, so the poll keeps one of those
        only when it saw me requested on it before. Team requests and my own PRs are never included."""
        me = self.whoami()
        found: dict[tuple[str, int], bool] = {}
        for who, requested in (("user-review-requested:@me", True), ("reviewed-by:@me", False)):
            q = f"is:pr is:open archived:false -author:@me {who}"
            for item in self._all_pages("/search/issues", {"q": q}, "items"):
                repo = (item.get("repository_url") or "").split("/repos/", 1)[-1]
                if repo and scope.allows(repo):
                    key = (repo, int(item["number"]))
                    found[key] = found.get(key, False) or requested
        out = []
        for (repo, number), requested in sorted(found.items()):
            cr = mapping.change_request(self.http.get(f"{self._repo(repo)}/pulls/{number}"), self.connection.id,
                                        repo, me.username)
            if cr.author == me.username:
                continue
            out.append(ChangeRequest(**{**cr.__dict__, "i_am_reviewer": requested}))
        return out

    def get_change_request(self, ref: ChangeRef) -> ChangeRequest:
        return mapping.change_request(self.http.get(self._pull(ref)), self.connection.id, ref.repo,
                                      self.whoami().username)

    def find_by_branch(self, repo: str, branch: str) -> list[ChangeRequest]:
        owner = repo.split("/", 1)[0]
        data = self.http.get(f"{self._repo(repo)}/pulls", {"state": "open", "head": f"{owner}:{branch}"})
        me = self.whoami().username
        return [mapping.change_request(pr, self.connection.id, repo, me) for pr in data or []]

    def linked_refs(self, cr: ChangeRequest) -> set[ChangeRef]:
        found = mapping.linked_refs(f"{cr.title}\n{cr.description}", self.connection.id, self.base_url)
        return {r for r in found if r != cr.ref}

    def pushed_at(self, ref: ChangeRef, head: str) -> datetime | None:
        return None  # GitHub does not record when a head was pushed; the settle window starts when it is seen

    def diff_refs(self, ref: ChangeRef) -> DiffRefs:
        pr = self.http.get(self._pull(ref))
        base = (pr.get("base") or {}).get("sha") or ""
        return DiffRefs(base, base, (pr.get("head") or {}).get("sha") or "")

    def compare(self, repo: str, from_sha: str, to_sha: str) -> list[FileDiff]:
        data = self.http.get(f"{self._repo(repo)}/compare/{quote(from_sha, safe='')}...{quote(to_sha, safe='')}")
        return [mapping.file_diff(f) for f in (data or {}).get("files") or []]

    # -- threads and posting
    def list_threads(self, ref: ChangeRef) -> list[Thread]:
        review = self._all_pages(f"{self._pull(ref)}/comments")
        issue = self._all_pages(f"{self._repo(ref.repo)}/issues/{ref.number}/comments")
        return mapping.threads(review, issue)

    def post_inline(self, ref: ChangeRef, at: CodePosition, body: str) -> PostedNote:
        payload = {"body": body, "commit_id": at.head_sha, "path": at.path, "line": int(at.line),
                   "side": "RIGHT" if at.side == "new" else "LEFT"}
        _, c = self.http.request("POST", f"{self._pull(ref)}/comments", json_body=payload)
        return PostedNote(f"rc:{c['id']}", f"rc:{c['id']}", c.get("html_url"))

    def post_summary(self, ref: ChangeRef, body: str) -> PostedNote:
        _, c = self.http.request("POST", f"{self._repo(ref.repo)}/issues/{ref.number}/comments",
                                 json_body={"body": body})
        return PostedNote(f"ic:{c['id']}", f"ic:{c['id']}", c.get("html_url"))

    def reply(self, ref: ChangeRef, thread_id: str, body: str) -> PostedNote:
        kind, _, root = thread_id.partition(":")
        if kind == "rc":
            _, c = self.http.request("POST", f"{self._pull(ref)}/comments/{quote(root, safe='')}/replies",
                                     json_body={"body": body})
            return PostedNote(f"rc:{c['id']}", thread_id, c.get("html_url"))
        note = self.post_summary(ref, body)  # issue comments have no threads
        return PostedNote(note.id, thread_id, note.web_url)

    def approve(self, ref: ChangeRef, head_sha: str | None = None) -> None:
        body = {"event": "APPROVE", **({"commit_id": head_sha} if head_sha else {})}
        self.http.request("POST", f"{self._pull(ref)}/reviews", json_body=body)

    def delete_note(self, ref: ChangeRef, note_id: str, thread_id: str | None) -> None:
        kind, _, nid = note_id.partition(":")
        where = "pulls/comments" if kind == "rc" else "issues/comments"
        self.http.request("DELETE", f"{self._repo(ref.repo)}/{where}/{quote(nid, safe='')}")

    # -- git
    def clone_url(self, repo: str) -> str:
        return f"{self.base_url}/{repo}.git"

    def fetch_head_ref(self, ref: ChangeRef) -> str:
        return f"refs/pull/{ref.number}/head"
