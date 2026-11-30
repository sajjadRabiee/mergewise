"""Request and response models shared by the HTTP API and the CLI. Plain dataclasses.

Views never hold a token. Commands that carry one keep it out of repr().
"""
from dataclasses import dataclass, field
from datetime import datetime

from mergewise.domain.connection import HostKind, ScopeMode

UNSET = object()  # an UpdateConnection field that was not given


@dataclass(frozen=True)
class AddConnection:
    host_kind: HostKind
    base_url: str
    label: str
    read_token: str = field(repr=False)
    write_token: str | None = field(default=None, repr=False)
    scope: ScopeMode = "selected"
    repos: tuple[str, ...] = ()
    id: str | None = None  # chosen up front (e.g. to name MERGEWISE_TOKEN_<ID>_* first); else the next free id


@dataclass(frozen=True)
class UpdateConnection:
    """Absent fields (UNSET) are left as they are. write_token=None removes the write token."""

    label: object = UNSET
    scope: object = UNSET
    repos: object = UNSET
    read_token: object = field(default=UNSET, repr=False)
    write_token: object = field(default=UNSET, repr=False)


@dataclass(frozen=True)
class ConnectionView:
    id: str
    host_kind: HostKind
    base_url: str
    label: str
    account: str | None
    scope: ScopeMode
    repos: tuple[str, ...]
    has_write_token: bool
    read_only: bool | None
    verified: bool
    scopes: tuple[str, ...]
    created_at: datetime
    last_ok_at: datetime | None
    last_error: str | None


@dataclass(frozen=True)
class TestResult:
    __test__ = False  # not a pytest test class

    ok: bool
    account: str | None
    scopes: tuple[str, ...]
    read_only: bool | None
    verified: bool
    error: str | None


@dataclass(frozen=True)
class RepoView:
    id: str
    full_name: str
    web_url: str
    watched: bool


@dataclass(frozen=True)
class RepoPageView:
    repos: list[RepoView]
    next_page: str | None
