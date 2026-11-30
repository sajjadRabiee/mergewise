"""The CodeHost port: everything mergewise needs from GitLab or GitHub, in host-neutral terms."""
from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal, Protocol, runtime_checkable

from mergewise.domain.change_request import ChangeRef, ChangeRequest
from mergewise.domain.connection import RepoScope
from mergewise.domain.policies.classify import FileDiff


class HostError(Exception):
    """The host refused or failed a call. Messages never contain a token."""

    def __init__(self, status: int, message: str = ""):
        super().__init__(f"host-error {status}" + (f": {message}" if message else ""))
        self.status = status


class TokenExpired(HostError):
    """The host answered 401: the token is revoked, expired or wrong."""

    def __init__(self, connection_id: str = ""):
        super().__init__(401, f"token rejected for connection {connection_id}" if connection_id else "token rejected")
        self.connection_id = connection_id


@dataclass(frozen=True)
class Account:
    id: str
    username: str


@dataclass(frozen=True)
class TokenInfo:
    read_only: bool
    verified: bool  # False when the host cannot report the token's permissions (GitHub fine-grained tokens)
    scopes: tuple[str, ...] = ()
    expires_at: datetime | None = None
    warning: str | None = None  # e.g. a classic GitHub token that cannot be limited to read-only


@dataclass(frozen=True)
class Repo:
    id: str
    full_name: str
    web_url: str


@dataclass(frozen=True)
class RepoPage:
    repos: list[Repo]
    next_page: str | None


@dataclass(frozen=True)
class CodePosition:
    """A line in a change request's diff. `side` "new" is the head side, "old" the base side."""

    path: str
    line: int
    side: Literal["new", "old"]
    head_sha: str
    base_sha: str
    start_sha: str
    old_path: str | None = None  # for a renamed file


@dataclass(frozen=True)
class DiffRefs:
    """The SHAs a diff position is anchored to: base, start (the merge base) and head."""

    base_sha: str
    start_sha: str
    head_sha: str


@dataclass(frozen=True)
class Note:
    id: str
    author: str
    author_id: str
    body: str
    created_at: datetime
    system: bool = False
    kind: str = ""  # host-neutral meaning of a system note: "line_changed" when the host says the line changed


@dataclass(frozen=True)
class Thread:
    id: str
    notes: tuple[Note, ...]
    path: str | None = None
    line: int | None = None


@dataclass(frozen=True)
class PostedNote:
    id: str
    thread_id: str
    web_url: str | None = field(default=None)


@runtime_checkable
class CodeHost(Protocol):
    """One connection's view of its host. Built with one token (read or write) by a HostFactory."""

    def whoami(self) -> Account: ...

    def token_scopes(self) -> TokenInfo: ...

    def list_accessible_repos(self, query: str = "", page: str | None = None) -> RepoPage: ...

    def list_review_requests(self, scope: RepoScope) -> list[ChangeRequest]: ...

    def get_change_request(self, ref: ChangeRef) -> ChangeRequest: ...

    def find_by_branch(self, repo: str, branch: str) -> list[ChangeRequest]: ...

    def linked_refs(self, cr: ChangeRequest) -> set[ChangeRef]: ...

    def pushed_at(self, ref: ChangeRef, head: str) -> datetime | None: ...

    def diff_refs(self, ref: ChangeRef) -> DiffRefs: ...

    def compare(self, repo: str, from_sha: str, to_sha: str) -> list[FileDiff]:
        """The per-file unified diffs between two commits (HostError 404 when one is gone, e.g. after a force push)."""
        ...

    def list_threads(self, ref: ChangeRef) -> list[Thread]: ...

    def post_inline(self, ref: ChangeRef, at: CodePosition, body: str) -> PostedNote: ...

    def post_summary(self, ref: ChangeRef, body: str) -> PostedNote: ...

    def reply(self, ref: ChangeRef, thread_id: str, body: str) -> PostedNote: ...

    def approve(self, ref: ChangeRef, head_sha: str | None = None) -> None:
        """Approve; with head_sha the host refuses if the head is no longer that commit."""
        ...

    def delete_note(self, ref: ChangeRef, note_id: str, thread_id: str | None) -> None: ...

    def clone_url(self, repo: str) -> str: ...

    def fetch_head_ref(self, ref: ChangeRef) -> str: ...
