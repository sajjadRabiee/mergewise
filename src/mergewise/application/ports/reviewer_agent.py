"""The ReviewerAgent port: runs one review in a sandbox and classifies replies for learning."""
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, Protocol, runtime_checkable

from mergewise.domain.change_request import ChangeRef
from mergewise.domain.connection import HostKind
from mergewise.domain.finding import Confidence, FindingKind, Severity
from mergewise.domain.review import Verdict


@dataclass(frozen=True)
class Extension:
    """An optional capability (a prompt fragment plus the tools, paths and hosts it needs). None ship enabled."""

    name: str
    prompt_fragment: str
    allowed_tools: list[str] = field(default_factory=list)
    sandbox_read: list[str] = field(default_factory=list)
    network_hosts: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class ReviewJob:
    review_id: int
    refs: list[ChangeRef]
    host_kind: HostKind
    work_dir: Path
    read_token_env: str  # the name of the env var that carries the connection's read token
    extensions: list[Extension]
    mine_refs: tuple[ChangeRef, ...] = ()  # members I review (posting targets); the rest are read-only context
    base_url: str = ""
    demoted_rules: tuple[str, ...] = ()
    read_token: str = field(default="", repr=False)  # handed to the reviewer only through env[read_token_env]
    since_heads: dict = field(default_factory=dict)  # Review changes: ref -> the head last reviewed (diff base)


@dataclass(frozen=True)
class AgentHandle:
    review_id: int
    kind: Literal["herdr", "headless"]
    terminal: str | None = None
    pid: int | None = None
    work_dir: Path | None = None


@dataclass(frozen=True)
class ResultComment:
    path: str | None
    line: int | None
    old_line: int | None
    severity: Severity
    confidence: Confidence
    kind: FindingKind
    body: str
    rule: str | None = None
    pass_: str | None = None
    other_ref: str | None = None


@dataclass(frozen=True)
class MemberResult:
    ref: ChangeRef
    comments: list[ResultComment] | None  # None: no payload for this member (nothing to post)
    summary: str = ""
    head_sha: str | None = None  # the head the review says it read


@dataclass(frozen=True)
class ReviewResult:
    review_id: int
    verdict: Verdict | None
    members: list[MemberResult]
    error: str | None = None  # the agent stopped early (sha-mismatch, fetch failure, 401, ...)
    raw: dict = field(default_factory=dict, repr=False, compare=False)  # the whole result file, for learning


@dataclass(frozen=True)
class ResultError:
    code: str  # invalid-result, no-result, ...
    message: str


ReplyLabel = Literal["confirm", "correct", "answer", "other"]


class ClassificationFailed(Exception):
    """The reply could not be classified now (the agent failed); it stays unclassified and is retried later."""


@dataclass(frozen=True)
class ReplyContext:
    comment_body: str
    comment_kind: FindingKind
    reply_body: str
    reply_author: str


@dataclass(frozen=True)
class Classification:
    label: ReplyLabel
    rule_text: str | None = None
    wrong: bool = False  # a correction that says the comment itself was wrong (a false alarm)


@runtime_checkable
class ReviewerAgent(Protocol):
    def start(self, job: ReviewJob) -> AgentHandle: ...

    def status(self, handle: AgentHandle) -> Literal["running", "exited"]: ...

    def result(self, handle: AgentHandle) -> ReviewResult | ResultError: ...

    def stop(self, handle: AgentHandle) -> None:
        """End a review that ran too long (the reaper)."""
        ...

    def cleanup(self, handle: AgentHandle) -> None:
        """Remove what the review left on disk (its work dir), once it ended."""
        ...

    def classify(self, reply: ReplyContext) -> Classification: ...
