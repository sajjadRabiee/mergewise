"""A change request (GitLab merge request or GitHub pull request) and its identity."""
import re
from dataclasses import dataclass
from typing import Literal

CONNECTION_ID = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")

ChangeState = Literal["opened", "closed", "merged"]


@dataclass(frozen=True, order=True)
class ChangeRef:
    """(connection, repo, number). Its key `<connection_id>:<repo>:<number>` is what the store and the API use;
    the human form (`acme/api!12`, `acme/api#12`) belongs to the host adapter."""

    connection_id: str
    repo: str
    number: int

    def __post_init__(self):
        if not CONNECTION_ID.match(self.connection_id):
            raise ValueError(f"bad connection id {self.connection_id!r}")
        if not self.repo or ":" in self.repo:
            raise ValueError(f"bad repo {self.repo!r}")
        if isinstance(self.number, bool) or not isinstance(self.number, int) or self.number < 0:
            raise ValueError(f"bad number {self.number!r}")

    @property
    def key(self) -> str:
        return f"{self.connection_id}:{self.repo}:{self.number}"

    @classmethod
    def parse_key(cls, key: str) -> "ChangeRef":
        conn, sep1, rest = key.partition(":")
        repo, sep2, number = rest.rpartition(":")
        if not (sep1 and sep2) or not number.isdigit():
            raise ValueError(f"bad change-request key {key!r}")
        return cls(conn, repo, int(number))

    def __str__(self) -> str:
        return self.key


@dataclass(frozen=True)
class ChangeRequest:
    ref: ChangeRef
    title: str
    author: str
    web_url: str
    state: ChangeState
    draft: bool
    source_branch: str
    target_branch: str
    description: str
    head_sha: str
    i_am_reviewer: bool
