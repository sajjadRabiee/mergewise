"""The learn job: follow every open comment the tool posted to its outcome, then turn outcomes into lessons.

Only threads the tool posted (stored comments) on watched repos are read, including the user's own replies there;
the user's hand-written comments elsewhere are not. Read-only towards the hosts (the read token).
"""
from dataclasses import dataclass, field

from mergewise.application.lessons import Lessons
from mergewise.application.ports.clock import Clock
from mergewise.application.ports.code_host import CodeHost, HostError, TokenExpired
from mergewise.application.ports.reviewer_agent import ClassificationFailed, ReplyContext, ReviewerAgent
from mergewise.application.ports.secrets import SecretStore, SecretUnavailable
from mergewise.application.ports.store import StoredComment
from mergewise.domain.change_request import ChangeRef
from mergewise.domain.finding import FindingKind, Outcome
from mergewise.domain.policies.classify import Event, decide, is_bot, line_touched

from .manage_connections import HostFactory

BODY_MAX = 2000
SEEN_TYPES = ("reply", "system_note", "line_changed")


@dataclass
class LearnReport:
    checked: int = 0
    finalised: int = 0
    replies: int = 0
    lessons: int = 0
    errors: int = 0
    connection_errors: dict[str, str] = field(default_factory=dict)


class _HostView:
    """One host per connection, one threads and one change-request fetch per change request, per tick."""

    def __init__(self, host: CodeHost):
        self.host = host
        self.me = None
        self.threads: dict[ChangeRef, list] = {}
        self.crs: dict[ChangeRef, object] = {}

    def my_id(self) -> str:
        if self.me is None:
            self.me = self.host.whoami().id
        return self.me

    def thread(self, ref: ChangeRef, thread_id: str):
        if ref not in self.threads:
            self.threads[ref] = self.host.list_threads(ref)
        return next((t for t in self.threads[ref] if t.id == thread_id), None)

    def change_request(self, ref: ChangeRef):
        if ref not in self.crs:
            self.crs[ref] = self.host.get_change_request(ref)
        return self.crs[ref]


class LearnFromReplies:
    def __init__(self, stores, secrets: SecretStore, hosts: HostFactory, agent: ReviewerAgent, clock: Clock,
                 lessons: Lessons, bot_names: tuple[str, ...] = ()):
        self.s = stores
        self.secrets = secrets
        self.hosts = hosts
        self.agent = agent
        self.clock = clock
        self.lessons = lessons
        self.bot_names = bot_names

    def _view(self, views: dict, report: LearnReport, connection_id: str) -> _HostView | None:
        if connection_id in report.connection_errors:
            return None
        if connection_id not in views:
            connection = self.s.connections.get(connection_id)
            try:
                token = self.secrets.get(connection_id, "read") if connection else None
            except SecretUnavailable:
                report.connection_errors[connection_id] = "keychain"
                return None
            if not token:
                report.connection_errors[connection_id] = "no-read-token" if connection else "no-connection"
                return None
            views[connection_id] = _HostView(self.hosts(connection, token))
        return views[connection_id]

    def learn(self) -> LearnReport:
        report = LearnReport()
        views: dict[str, _HostView] = {}
        for c in self.s.comments.open():
            if not c.thread_id or c.posted_at is None:
                continue  # never posted (a review-only connection): nothing to follow
            connection = self.s.connections.get(c.ref.connection_id)
            if connection is None or not connection.scope.allows(c.ref.repo):
                continue
            view = self._view(views, report, c.ref.connection_id)
            if view is None:
                continue
            report.checked += 1
            try:
                if self._follow(view, c, report):
                    report.finalised += 1
            except TokenExpired:
                report.connection_errors[c.ref.connection_id] = "token-expired"
            except (HostError, ClassificationFailed):
                report.errors += 1  # retried next tick; nothing was finalised
        report.lessons += self._write_lessons()
        return report

    def _follow(self, view: _HostView, c: StoredComment, report: LearnReport) -> bool:
        """Record what happened to one comment since it was posted; finalise it when the outcome is decided."""
        now = self.clock.now()
        events = self.s.events.for_comment(c.id)
        seen = {e.payload.get("note_id") for e in events if e.type in SEEN_TYPES}
        thread = view.thread(c.ref, c.thread_id)
        notes = list(thread.notes) if thread else []
        start = next((i for i, n in enumerate(notes) if n.id == c.note_id), 0)
        for n in notes[start + 1:]:
            if n.id in seen:
                continue
            if n.system:
                kind = "line_changed" if n.kind == "line_changed" else "system_note"
                self.s.events.add(c.id, kind, now, {"note_id": n.id})
                continue
            if is_bot(n.author, self.bot_names) or n.author_id == view.my_id():
                continue
            label = self.agent.classify(ReplyContext(c.body or "", FindingKind(c.kind), n.body or "", n.author))
            report.replies += 1
            payload = {"note_id": n.id, "author": n.author, "body": (n.body or "")[:BODY_MAX],
                       "label": label.label, "rule_text": label.rule_text}
            if label.wrong:
                payload["wrong"] = True
            self.s.events.add(c.id, "reply", now, payload)

        cr = view.change_request(c.ref)
        events = self.s.events.for_comment(c.id)
        checked = {e.payload.get("to") for e in events if e.type in ("commit_touch", "head_checked", "compare_failed")}
        if c.posted_head and cr.head_sha and cr.head_sha != c.posted_head and cr.head_sha not in checked \
                and not any(e.type == "commit_touch" for e in events):
            span = {"from": c.posted_head, "to": cr.head_sha}
            try:
                diffs = view.host.compare(c.ref.repo, c.posted_head, cr.head_sha)
            except TokenExpired:
                raise
            except HostError as e:
                if e.status != 404:
                    raise
                self.s.events.add(c.id, "compare_failed", now, {**span, "status": 404})  # force push: head gone
            else:
                touched = line_touched(diffs, c.path, c.line)
                self.s.events.add(c.id, "commit_touch" if touched else "head_checked", now, span)
        if cr.state in ("merged", "closed") and not any(e.type == "closed" for e in events):
            self.s.events.add(c.id, "closed", now, {"state": cr.state})

        decided = [Event(e.type, e.payload) for e in self.s.events.for_comment(c.id)]
        outcome, evidence = decide(c.kind, decided)
        if outcome == Outcome.OPEN:
            return False
        self.s.comments.set_outcome(c.id, outcome, now, evidence)
        return True

    def _write_lessons(self) -> int:
        repos = {(c.ref.connection_id, c.ref.repo)
                 for c in self.s.comments.with_outcomes((Outcome.REJECTED, Outcome.ACCEPTED, Outcome.ANSWERED))}
        for e in self.s.events.unattached(("refuted", "fact")):
            try:
                ref = ChangeRef.parse_key(e.payload.get("ref") or "")
            except ValueError:
                continue
            repos.add((ref.connection_id, ref.repo))
        written = 0
        for connection_id, repo in sorted(repos):
            for proposal in self.lessons.derive(connection_id, repo):
                self.lessons.write(proposal)
                written += 1
        return written
