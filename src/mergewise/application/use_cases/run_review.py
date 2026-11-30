"""Run one review: start the reviewer agent for a due set (one at a time), then watch it.

`start` is the starter the poll tick calls. `check` is the reaper: it stalls a review over the timeout, fails one
that exited without a usable result, and hands a good result to record.
"""
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path

from mergewise.application.ports.clock import Clock
from mergewise.application.ports.reviewer_agent import (
    AgentHandle,
    Extension,
    ResultError,
    ReviewerAgent,
    ReviewJob,
    ReviewResult,
)
from mergewise.application.ports.secrets import SecretStore, SecretUnavailable
from mergewise.domain.change_request import ChangeRef
from mergewise.domain.review import Review, ReviewStatus

from .errors import Busy, Invalid

READ_TOKEN_ENV = "MERGEWISE_READ_TOKEN"
POSTING_GRACE_S = 600  # record crashed after posting started: the review is failed after this, never re-posted


@dataclass(frozen=True)
class FinishedReview:
    review: Review
    result: ReviewResult


class RunReview:
    def __init__(self, stores, secrets: SecretStore, agent: ReviewerAgent, clock: Clock, work_root: Path,
                 extensions: list[Extension], review_timeout_s: Callable[[], int],
                 demoted_rules: Callable[[ChangeRef], tuple[str, ...]] | None = None):
        self.s = stores
        self.secrets = secrets
        self.agent = agent
        self.clock = clock
        self.work_root = Path(work_root)
        self.extensions = list(extensions)
        self.review_timeout_s = review_timeout_s
        self.demoted_rules = demoted_rules or (lambda ref: ())

    def work_dir(self, review_id: int) -> Path:
        return self.work_root / str(review_id)

    def handle_of(self, review: Review) -> AgentHandle:
        kind = "herdr" if review.terminal else "headless"
        return AgentHandle(review.id, kind, terminal=review.terminal, pid=review.pid, work_dir=self.work_dir(review.id))

    def _finish(self, review: Review, status: ReviewStatus, error: str) -> None:
        self.s.reviews.update(replace(review, status=status, error=error, finished_at=self.clock.now()))

    # ------------------------------------------------------------------ start
    def start(self, refs: list[ChangeRef], mine_refs: tuple[ChangeRef, ...], now: datetime,
              since_heads: dict[ChangeRef, str] | None = None) -> int:
        if self.s.reviews.active() is not None:
            raise Busy("a review is already running")
        connections = {r.connection_id for r in refs}
        if len(connections) != 1:
            raise Invalid("a review set must belong to one connection", "mixed-connections")
        connection = self.s.connections.get(connections.pop())
        if connection is None:
            raise Invalid("unknown connection", "not_found")
        heads = {r: self.s.change_requests.get(r).cr.head_sha for r in refs}
        review_id = self.s.reviews.add(Review(None, "auto", ReviewStatus.RUNNING, heads, now,
                                              mine_refs=tuple(mine_refs)))
        review = self.s.reviews.get(review_id)
        try:
            token = self.secrets.get(connection.id, "read")
        except SecretUnavailable:
            self._finish(review, ReviewStatus.FAILED, "keychain")
            raise
        if not token:
            self._finish(review, ReviewStatus.FAILED, "no-read-token")
            raise Invalid("the connection has no read token", "no-read-token")
        demoted = tuple(dict.fromkeys(rule for r in refs for rule in self.demoted_rules(r)))
        job = ReviewJob(review_id=review_id, refs=list(refs), host_kind=connection.host_kind,
                        work_dir=self.work_dir(review_id), read_token_env=READ_TOKEN_ENV,
                        extensions=self.extensions, mine_refs=tuple(mine_refs), base_url=connection.base_url,
                        demoted_rules=demoted, read_token=token,
                        since_heads={r: h for r, h in (since_heads or {}).items() if r in heads})
        try:
            handle = self.agent.start(job)
        except BaseException as e:
            self._finish(review, ReviewStatus.STALLED, f"start failed: {type(e).__name__}")
            raise
        self.s.reviews.update(replace(review, terminal=handle.terminal, pid=handle.pid))
        return review_id

    # ------------------------------------------------------------------ watch
    def check(self) -> FinishedReview | None:
        review = self.s.reviews.active()
        if review is None or review.kind != "auto":
            return None
        if review.posted_at is not None:
            # record started posting and never finished (a crash): free the service, but never post again
            if (self.clock.now() - review.posted_at).total_seconds() > POSTING_GRACE_S:
                self._finish(review, ReviewStatus.FAILED, "post-interrupted: posting started and never finished")
            return None
        handle = self.handle_of(review)
        if self.agent.status(handle) == "running":
            started = review.started_at or self.clock.now()
            if (self.clock.now() - started).total_seconds() > self.review_timeout_s():
                self.agent.stop(handle)
                self.agent.cleanup(handle)
                self._finish(review, ReviewStatus.STALLED, "timeout")
            return None
        result = self.agent.result(handle)
        self.agent.cleanup(handle)  # the result is read: nothing of this review stays on disk
        if isinstance(result, ResultError):
            from .record_review import connection_tokens, redact

            tokens = connection_tokens(self.secrets, next(iter(review.heads)).connection_id)
            self._finish(review, ReviewStatus.FAILED, redact(f"{result.code}: {result.message}", tokens))
            return None
        outside = [m.ref for m in result.members if m.ref not in review.heads]
        if outside:
            self._finish(review, ReviewStatus.FAILED, f"invalid-result: member {outside[0].key} is not in this review")
            return None
        return FinishedReview(review, result)
