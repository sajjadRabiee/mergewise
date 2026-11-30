"""A connection: one account on one code host, and which of its repos are watched."""
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

HostKind = Literal["gitlab", "github"]
ScopeMode = Literal["all", "selected"]


@dataclass(frozen=True)
class RepoScope:
    """`all`: every repo the read token can see. `selected`: only `repos` (full names)."""

    mode: ScopeMode
    repos: frozenset[str] = frozenset()

    def __post_init__(self):
        if self.mode not in ("all", "selected"):
            raise ValueError(f"bad scope mode {self.mode!r}")

    def allows(self, repo: str) -> bool:
        return self.mode == "all" or repo in self.repos


@dataclass(frozen=True)
class Connection:
    id: str
    host_kind: HostKind
    base_url: str
    label: str
    account: str | None
    scope: RepoScope
    created_at: datetime
    last_ok_at: datetime | None
    last_error: str | None
    # What the host reported about the read token (never the token itself).
    read_only: bool | None = None
    verified: bool = False
    scopes: tuple[str, ...] = ()
