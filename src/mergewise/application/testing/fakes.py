"""In-memory fakes of every port, for use-case tests. No I/O."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Literal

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
from mergewise.application.ports.reviewer_agent import (
    AgentHandle,
    Classification,
    ReplyContext,
    ResultError,
    ReviewJob,
    ReviewResult,
)
from mergewise.application.ports.store import (
    EventRecord,
    LessonRecord,
    RunRecord,
    StoredComment,
    TrackedChangeRequest,
)
from mergewise.domain.change_request import ChangeRef, ChangeRequest
from mergewise.domain.connection import Connection, HostKind, RepoScope
from mergewise.domain.finding import Outcome
from mergewise.domain.review import Review, ReviewStatus


class FixedClock:
    def __init__(self, at: datetime):
        self.at = at

    def now(self) -> datetime:
        return self.at

    def advance(self, **delta) -> None:
        self.at += timedelta(**delta)


def repo(full_name: str, base: str = "https://gitlab.example.com") -> Repo:
    return Repo(id=str(abs(hash(full_name)) % 10**6), full_name=full_name, web_url=f"{base}/{full_name}")


class FakeCodeHost:
    """A scripted host. `fail` maps a method name to an exception it raises; `posted` records every write."""

    def __init__(self, account: Account | None = None, token_info: TokenInfo | None = None,
                 repos: list[Repo] | None = None, review_requests: list[ChangeRequest] | None = None,
                 change_requests: dict[ChangeRef, ChangeRequest] | None = None,
                 branches: dict[tuple[str, str], list[ChangeRequest]] | None = None,
                 links: dict[ChangeRef, set[ChangeRef]] | None = None,
                 pushed: dict[tuple[ChangeRef, str], datetime] | None = None,
                 threads: dict[ChangeRef, list[Thread]] | None = None,
                 fail: dict[str, Exception] | None = None, page_size: int = 100, base_url: str = "https://gitlab.example.com"):
        self.account = account or Account("1", "alice")
        self.info = token_info or TokenInfo(read_only=True, verified=True, scopes=("read_api",))
        self.repos = repos or []
        self.review_requests = review_requests or []
        self.change_requests = change_requests or {}
        self.branches = branches or {}
        self.links = links or {}
        self.pushed = pushed or {}
        self.threads = threads or {}
        self.fail = fail or {}
        self.page_size = page_size
        self.base_url = base_url
        self.posted: list[tuple] = []
        self.calls: list[str] = []
        self.searched: list[tuple[str, str]] = []
        self.compares: dict = {}
        self.approved_heads: dict = {}
        self._ids = 0

    def _check(self, name: str) -> None:
        self.calls.append(name)
        if name in self.fail:
            raise self.fail[name]

    def _note(self, thread: str | None = None) -> PostedNote:
        self._ids += 1
        return PostedNote(id=str(self._ids), thread_id=thread or f"t{self._ids}")

    def whoami(self) -> Account:
        self._check("whoami")
        return self.account

    def token_scopes(self) -> TokenInfo:
        self._check("token_scopes")
        return self.info

    def list_accessible_repos(self, query: str = "", page: str | None = None) -> RepoPage:
        self._check("list_accessible_repos")
        found = [r for r in self.repos if query in r.full_name]
        start = int(page or 0)
        chunk = found[start:start + self.page_size]
        nxt = start + self.page_size
        return RepoPage(chunk, str(nxt) if nxt < len(found) else None)

    def list_review_requests(self, scope: RepoScope) -> list[ChangeRequest]:
        self._check("list_review_requests")
        return [c for c in self.review_requests if scope.allows(c.ref.repo)]

    def get_change_request(self, ref: ChangeRef) -> ChangeRequest:
        self._check("get_change_request")
        found = self.change_requests.get(ref) or next((c for c in self.review_requests if c.ref == ref), None)
        if found is None:
            from mergewise.application.ports.code_host import HostError
            raise HostError(404, f"no change request {ref.key}")
        return found

    def find_by_branch(self, repo: str, branch: str) -> list[ChangeRequest]:
        self._check("find_by_branch")
        self.searched.append((repo, branch))
        return list(self.branches.get((repo, branch), []))

    def linked_refs(self, cr: ChangeRequest) -> set[ChangeRef]:
        self._check("linked_refs")
        return set(self.links.get(cr.ref, set()))

    def pushed_at(self, ref: ChangeRef, head: str) -> datetime | None:
        self._check("pushed_at")
        return self.pushed.get((ref, head))

    def diff_refs(self, ref: ChangeRef) -> DiffRefs:
        self._check("diff_refs")
        return DiffRefs("B", "S", self.get_change_request(ref).head_sha)

    def delete_note(self, ref: ChangeRef, note_id: str, thread_id: str | None) -> None:
        self._check("delete_note")
        self.posted.append(("delete", ref, note_id))

    def compare(self, repo: str, from_sha: str, to_sha: str):
        self._check("compare")
        return list(self.compares.get((repo, from_sha, to_sha), []))

    def list_threads(self, ref: ChangeRef) -> list[Thread]:
        self._check("list_threads")
        return list(self.threads.get(ref, []))

    def post_inline(self, ref: ChangeRef, at: CodePosition, body: str) -> PostedNote:
        self._check("post_inline")
        self.posted.append(("inline", ref, at, body))
        return self._note()

    def post_summary(self, ref: ChangeRef, body: str) -> PostedNote:
        self._check("post_summary")
        self.posted.append(("summary", ref, body))
        return self._note()

    def reply(self, ref: ChangeRef, thread_id: str, body: str) -> PostedNote:
        self._check("reply")
        self.posted.append(("reply", ref, thread_id, body))
        return self._note(thread_id)

    def approve(self, ref: ChangeRef, head_sha: str | None = None) -> None:
        self._check("approve")
        self.posted.append(("approve", ref))
        self.approved_heads[ref] = head_sha

    def clone_url(self, repo: str) -> str:
        return f"{self.base_url}/{repo}.git"

    def fetch_head_ref(self, ref: ChangeRef) -> str:
        return f"refs/merge-requests/{ref.number}/head"


class FakeAgent:
    """Starts nothing. `results[review_id]` is what result() returns once finish() was called."""

    def __init__(self, results: dict[int, ReviewResult | ResultError] | None = None,
                 classify_fn: Callable[[ReplyContext], Classification] | None = None):
        self.results = results or {}
        self.classify_fn = classify_fn or (lambda r: Classification("other"))
        self.started: list[ReviewJob] = []
        self.classified: list[ReplyContext] = []
        self.stopped: list[int] = []
        self.cleaned: list[int] = []
        self.fail_start: Exception | None = None
        self._exited: set[int] = set()

    def start(self, job: ReviewJob) -> AgentHandle:
        if self.fail_start is not None:
            raise self.fail_start
        self.started.append(job)
        return AgentHandle(job.review_id, "headless", pid=40000 + job.review_id, work_dir=job.work_dir)

    def cleanup(self, handle: AgentHandle) -> None:
        self.cleaned.append(handle.review_id)

    def stop(self, handle: AgentHandle) -> None:
        self.stopped.append(handle.review_id)
        self._exited.add(handle.review_id)

    def finish(self, handle: AgentHandle) -> None:
        self._exited.add(handle.review_id)

    def status(self, handle: AgentHandle) -> Literal["running", "exited"]:
        return "exited" if handle.review_id in self._exited else "running"

    def result(self, handle: AgentHandle) -> ReviewResult | ResultError:
        return self.results.get(handle.review_id, ResultError("invalid-result", "no result.json"))

    def classify(self, reply: ReplyContext) -> Classification:
        self.classified.append(reply)
        return self.classify_fn(reply)


class InMemorySecretStore:
    def __init__(self):
        self._data: dict[tuple[str, str], str] = {}

    def put(self, connection_id: str, kind: str, value: str) -> None:
        self._data[(connection_id, kind)] = value

    def get(self, connection_id: str, kind: str) -> str | None:
        return self._data.get((connection_id, kind))

    def delete(self, connection_id: str, kind: str) -> None:
        self._data.pop((connection_id, kind), None)

    def __repr__(self) -> str:
        return f"InMemorySecretStore({len(self._data)} secrets)"


class InMemoryConnections:
    def __init__(self):
        self._rows: dict[str, Connection] = {}
        self._seq = 0

    def next_id(self, host_kind: HostKind) -> str:
        return f"{'gl' if host_kind == 'gitlab' else 'gh'}-{self._seq + 1}"

    def add(self, connection: Connection) -> None:
        if connection.id in self._rows:
            raise ValueError(f"connection {connection.id} exists")
        self._rows[connection.id] = connection
        n = connection.id.rsplit("-", 1)[-1]
        if n.isdigit():
            self._seq = max(self._seq, int(n))

    def save(self, connection: Connection) -> None:
        self._rows[connection.id] = connection

    def get(self, connection_id: str) -> Connection | None:
        return self._rows.get(connection_id)

    def list(self) -> list[Connection]:
        return sorted(self._rows.values(), key=lambda c: c.id)

    def remove(self, connection_id: str) -> None:
        self._rows.pop(connection_id, None)


class InMemoryChangeRequests:
    def __init__(self):
        self._rows: dict[ChangeRef, TrackedChangeRequest] = {}

    def upsert(self, cr: ChangeRequest, seen_at: datetime) -> TrackedChangeRequest:
        old = self._rows.get(cr.ref)
        if old is None:
            row = TrackedChangeRequest(cr, seen_at, None, ever_requested=cr.i_am_reviewer)
        else:
            seen = old.head_seen_at if old.cr.head_sha == cr.head_sha else seen_at
            row = replace(old, cr=cr, head_seen_at=seen, ever_requested=old.ever_requested or cr.i_am_reviewer)
        self._rows[cr.ref] = row
        return row

    def get(self, ref: ChangeRef) -> TrackedChangeRequest | None:
        return self._rows.get(ref)

    def list_open(self, connection_id: str | None = None) -> list[TrackedChangeRequest]:
        return sorted((r for r in self._rows.values() if r.cr.state == "opened"
                       and (connection_id is None or r.cr.ref.connection_id == connection_id)),
                      key=lambda r: r.cr.ref.key)

    def mark_closed(self, connection_id: str, open_refs: set[ChangeRef]) -> list[ChangeRef]:
        closed = []
        for ref, row in list(self._rows.items()):
            if ref.connection_id == connection_id and row.cr.state == "opened" and ref not in open_refs:
                self._rows[ref] = replace(row, cr=replace(row.cr, state="closed"))
                closed.append(ref)
        return sorted(closed)

    def set_last_reviewed_head(self, ref: ChangeRef, head: str | None, baseline: bool = False) -> None:
        self._rows[ref] = replace(self._rows[ref], last_reviewed_head=head, baseline=baseline)

    def set_head_seen_at(self, ref: ChangeRef, at: datetime) -> None:
        self._rows[ref] = replace(self._rows[ref], head_seen_at=at)

    def recent_repos(self, connection_id: str, since: datetime) -> set[str]:
        return {ref.repo for ref, r in self._rows.items() if ref.connection_id == connection_id
                and (r.cr.state == "opened" or (r.head_seen_at is not None and r.head_seen_at >= since))}


class InMemoryReviews:
    def __init__(self):
        self._rows: dict[int, Review] = {}
        self._set_heads: dict[str, dict[ChangeRef, str]] = {}

    def add(self, review: Review) -> int:
        rid = max(self._rows, default=0) + 1
        self._rows[rid] = replace(review, id=rid)
        return rid

    def get(self, review_id: int) -> Review | None:
        return self._rows.get(review_id)

    def update(self, review: Review) -> None:
        if review.id not in self._rows:
            raise KeyError(review.id)
        self._rows[review.id] = review

    def active(self) -> Review | None:
        return next((r for r in self._rows.values() if r.status in (ReviewStatus.QUEUED, ReviewStatus.RUNNING)), None)

    def list(self, limit: int = 50, before: int | None = None) -> list[Review]:
        rows = [r for i, r in sorted(self._rows.items(), reverse=True) if before is None or i < before]
        return rows[:limit]

    def for_set(self, set_key: str) -> list[Review]:
        from mergewise.domain.review_set import set_key as key_of
        return [r for r in self.list(limit=10**9) if key_of(list(r.heads)) == set_key]

    def set_heads(self, set_key: str) -> dict[ChangeRef, str] | None:
        heads = self._set_heads.get(set_key)
        return dict(heads) if heads is not None else None

    def save_set_heads(self, set_key: str, heads: dict[ChangeRef, str]) -> None:
        self._set_heads[set_key] = dict(heads)

    def with_ref(self, ref: ChangeRef) -> list[Review]:
        return [r for r in self.list(limit=10**9) if ref in r.heads]

    def summary_note_ids(self) -> set[str]:
        return {i for r in self._rows.values() for i in r.summary_note_ids}


class InMemoryComments:
    def __init__(self):
        self._rows: dict[int, StoredComment] = {}

    def add(self, comment: StoredComment) -> int:
        cid = max(self._rows, default=0) + 1
        self._rows[cid] = replace(comment, id=cid)
        return cid

    def get(self, comment_id: int) -> StoredComment | None:
        return self._rows.get(comment_id)

    def for_review(self, review_id: int) -> list[StoredComment]:
        return [c for _, c in sorted(self._rows.items()) if c.review_id == review_id]

    def open(self) -> list[StoredComment]:
        return [c for _, c in sorted(self._rows.items()) if c.outcome == Outcome.OPEN]

    def note_ids(self) -> set[str]:
        return {c.note_id for c in self._rows.values() if c.note_id}

    def with_outcomes(self, outcomes) -> list[StoredComment]:
        return [c for _, c in sorted(self._rows.items()) if c.outcome in outcomes]

    def delete_for_review(self, review_id: int, keep_note_ids: set[str]) -> None:
        for cid, c in list(self._rows.items()):
            if c.review_id == review_id and c.note_id not in keep_note_ids:
                del self._rows[cid]

    def set_outcome(self, comment_id: int, outcome: Outcome, at: datetime, evidence: str | None) -> None:
        self._rows[comment_id] = replace(self._rows[comment_id], outcome=outcome, outcome_at=at,
                                         outcome_evidence=evidence)


class InMemoryRuns:
    def __init__(self):
        self._rows: dict[int, RunRecord] = {}

    def start(self, job, at: datetime) -> int:
        rid = max(self._rows, default=0) + 1
        self._rows[rid] = RunRecord(rid, job, at)
        return rid

    def finish(self, run_id: int, at: datetime, result: str | None, error: str | None) -> None:
        self._rows[run_id] = replace(self._rows[run_id], finished_at=at, result=result, error=error)

    def recent(self, limit: int = 20) -> list[RunRecord]:
        return [r for _, r in sorted(self._rows.items(), reverse=True)][:limit]


class InMemorySettings:
    def __init__(self):
        self._data: dict[str, str] = {}

    def get(self, key: str) -> str | None:
        return self._data.get(key)

    def set(self, key: str, value: str) -> None:
        self._data[key] = value

    def delete(self, key: str) -> None:
        self._data.pop(key, None)

    def keys(self, prefix: str = "") -> list[str]:
        return sorted(k for k in self._data if k.startswith(prefix))


class InMemoryLessons:
    def __init__(self):
        self._rows: dict[int, LessonRecord] = {}

    def add(self, lesson: LessonRecord) -> int:
        lid = max(self._rows, default=0) + 1
        self._rows[lid] = replace(lesson, id=lid)
        return lid

    def get(self, lesson_id: int) -> LessonRecord | None:
        return self._rows.get(lesson_id)

    def list(self, limit: int = 200) -> list[LessonRecord]:
        return [r for _, r in sorted(self._rows.items(), reverse=True)][:limit]

    def mark_undone(self, lesson_id: int, at: datetime) -> None:
        self._rows[lesson_id] = replace(self._rows[lesson_id], undone_at=at)


class InMemoryEvents:
    def __init__(self):
        self._rows: list[EventRecord] = []

    def add(self, comment_id, type, at, payload) -> int:
        eid = len(self._rows) + 1
        self._rows.append(EventRecord(eid, comment_id, type, at, dict(payload)))
        return eid

    def for_comment(self, comment_id: int) -> list[EventRecord]:
        return [e for e in self._rows if e.comment_id == comment_id]

    def unattached(self, types) -> list[EventRecord]:
        return [e for e in self._rows if e.comment_id is None and e.type in types]


class InMemoryFiles:
    def __init__(self, files: dict[str, str] | None = None):
        self.files = dict(files or {})

    def read(self, rel_path: str) -> str:
        return self.files.get(rel_path, "")

    def update(self, rel_path: str, change) -> None:
        self.files[rel_path] = change(self.files.get(rel_path, ""))


@dataclass
class InMemoryStores:
    connections: InMemoryConnections = field(default_factory=InMemoryConnections)
    change_requests: InMemoryChangeRequests = field(default_factory=InMemoryChangeRequests)
    reviews: InMemoryReviews = field(default_factory=InMemoryReviews)
    comments: InMemoryComments = field(default_factory=InMemoryComments)
    runs: InMemoryRuns = field(default_factory=InMemoryRuns)
    settings: InMemorySettings = field(default_factory=InMemorySettings)
    lessons: InMemoryLessons = field(default_factory=InMemoryLessons)
    events: InMemoryEvents = field(default_factory=InMemoryEvents)



