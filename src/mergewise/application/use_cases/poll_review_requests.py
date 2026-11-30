"""One review tick: refresh every connection's review requests, then start at most one due set.

Each connection is polled on its own: a revoked token or a failing host marks
only that connection (`last_error`) and the others still poll. A connection's first successful poll is its
baseline: what is open then counts as reviewed (Review now can still start it).
"""
import json
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta

from mergewise.application.ports.clock import Clock
from mergewise.application.ports.code_host import CodeHost, HostError, TokenExpired
from mergewise.application.ports.secrets import SecretStore, SecretUnavailable
from mergewise.domain.change_request import ChangeRef, ChangeRequest
from mergewise.domain.connection import Connection
from mergewise.domain.policies.due import MemberState, SetHistory, order_due, set_status
from mergewise.domain.policies.exclusion import is_excluded
from mergewise.domain.policies.settle import newest_seen
from mergewise.domain.review import ReviewStatus
from mergewise.domain.review_set import group_sets, set_key

from .errors import Busy
from .review_rules import ADVANCE_REFUSALS, failed_at_heads, retry_refusal, undone_at_heads  # noqa: F401

FORCE_PREFIX = "force:"
FORCE_TTL = timedelta(hours=1)  # a Review now request older than this is dropped
EXPANSION_LOOKBACK = timedelta(days=30)  # sibling repos searched: open change requests, or a head seen this recently
WRITE_PAUSES = ("write-token", "write-keychain")
PAUSED_REASON = "paused_reason"

HostFactory = Callable[[Connection, str], CodeHost]
Starter = Callable[[list[ChangeRef], tuple[ChangeRef, ...], datetime], int]


@dataclass
class QueueRow:
    tracked: object  # TrackedChangeRequest
    status: str  # requested | due | settle | running | reviewed | baseline | failed | unknown
    requested: bool
    set_refs: list[ChangeRef]
    newest_seen: datetime | None


@dataclass
class TickReport:
    seen: int = 0
    due: list[list[ChangeRef]] = field(default_factory=list)
    started: str | None = None
    blocked: list[str] = field(default_factory=list)
    errors: dict[str, str] = field(default_factory=dict)
    paused: dict[str, str] | None = None  # connection id -> why it starts nothing (its write token failed)


def baseline_key(connection_id: str) -> str:
    return f"baseline_done:{connection_id}"


def request_review_now(settings, ref: ChangeRef, head: str | None, now: datetime, scope: str = "full",
                       since: str | None = None) -> None:
    """Record a Review now request for `ref` at the head it was made at. scope "changes" reviews only what changed
    since `since` (the last reviewed head); "full" reviews the whole change."""
    settings.set(FORCE_PREFIX + ref.key, json.dumps({"at": now.isoformat(), "head": head, "scope": scope,
                                                     "since": since if scope == "changes" else None}))


def _error_code(exc: HostError) -> str:
    if isinstance(exc, TokenExpired):
        return "token-expired"
    return f"host-error {exc.status}" if exc.status else "host-error"


def _counts_as_failure(exc: HostError) -> bool:
    """403/404 are definitive (gone, or not visible: not a member); anything else leaves the view incomplete."""
    return exc.status not in (403, 404)


class PollReviewRequests:
    def __init__(self, stores, secrets: SecretStore, hosts: HostFactory, clock: Clock, settle_s: Callable[[], int],
                 ticket_key_regex: str, starter: Starter | None = None):
        self.s = stores
        self.secrets = secrets
        self.hosts = hosts
        self.clock = clock
        self.settle_s = settle_s
        self.ticket_key_regex = ticket_key_regex
        self.starter = starter

    # ------------------------------------------------------------------ the tick
    def poll(self) -> TickReport:
        now = self.clock.now()
        report = TickReport()
        candidates: list[tuple[list[ChangeRef], datetime | None, bool]] = []
        blocked: set[str] = set()
        forced_all: set[ChangeRef] = set()
        for connection in self.s.connections.list():
            try:
                token = self.secrets.get(connection.id, "read")
            except SecretUnavailable:
                report.errors[connection.id] = "keychain"
                continue
            if not token:
                report.errors[connection.id] = "no-read-token"
                continue
            host = self.hosts(connection, token)
            try:
                failed = self._gather(connection, host, now)
                self.s.connections.save(replace(connection, last_ok_at=now, last_error=None))
                if not self.s.settings.get(baseline_key(connection.id)):
                    self._baseline(connection.id)
                    continue
                due, blk, forced = self._due(connection, host, now, failed)
            except HostError as e:
                code = _error_code(e)
                report.errors[connection.id] = code
                self.s.connections.save(replace(connection, last_error=code))
                continue
            candidates += due
            blocked |= blk
            forced_all |= forced
        report.seen = len(self.s.change_requests.list_open())
        report.due = order_due(candidates)
        report.blocked = [set_key(refs) for refs in report.due if set_key(refs) in blocked]
        from .service_settings import connection_pause_key

        paused = {c.id: reason for c in self.s.connections.list()
                  if (reason := self.s.settings.get(connection_pause_key(c.id))) in WRITE_PAUSES}
        if paused:
            report.paused = paused  # record could not post there: that connection starts nothing until fixed
        startable = [refs for refs in report.due
                     if set_key(refs) not in blocked and refs[0].connection_id not in paused]
        if startable and self.starter is not None:
            refs = startable[0]
            hit = forced_all.intersection(refs)
            mine = tuple(r for r in refs if self.s.change_requests.get(r).cr.i_am_reviewer)
            since = {}
            for ref in sorted(hit):
                req = self._force_request(ref) or {}
                if req.get("scope") == "changes" and req.get("since"):
                    since[ref] = req["since"]
            try:
                self.starter(refs, mine, now, **({"since_heads": since} if since else {}))
            except Busy:
                return report  # a Review now request stays and starts first on a later tick
            except BaseException:
                self._clear_force(hit)
                raise
            self._clear_force(hit)
            report.started = set_key(refs)
        return report

    def queue(self) -> list[QueueRow]:
        """Open change requests I review, each with the status of its set (no host call beyond link parsing)."""
        now = self.clock.now()
        requested = {k[len(FORCE_PREFIX):] for k in self.s.settings.keys(FORCE_PREFIX)}
        out = []
        for connection in self.s.connections.list():
            rows = self.s.change_requests.list_open(connection.id)
            try:
                token = self.secrets.get(connection.id, "read")
            except SecretUnavailable:
                token = None  # the queue still shows; set links wait for the keyring
            host = self.hosts(connection, token) if token else None
            links = {t.cr.ref: host.linked_refs(t.cr) for t in rows} if host else {}
            set_of = {r: refs for refs in group_sets([t.cr for t in rows], self.ticket_key_regex, links) for r in refs}
            for t in rows:
                if not t.cr.i_am_reviewer:
                    continue
                refs = set_of[t.cr.ref]
                st = self._status(refs, now, forced=False)
                status = "unknown" if st is None else ("baseline" if st == ("reviewed", "baseline") else st[0])
                is_requested = t.cr.ref.key in requested
                if is_requested and status not in ("running", "reviewed"):
                    status = "requested"
                newest = newest_seen([self.s.change_requests.get(r).head_seen_at for r in refs])
                out.append(QueueRow(t, status, is_requested, refs, newest))
        return out

    # ------------------------------------------------------------------ gathering
    def _upsert(self, host: CodeHost, cr: ChangeRequest, now: datetime) -> None:
        """Store `cr`. A new row or a new head starts its settle window when that head was pushed (else now)."""
        old = self.s.change_requests.get(cr.ref)
        seen = now
        if (old is None or old.cr.head_sha != cr.head_sha) and cr.head_sha:
            try:
                pushed = host.pushed_at(cr.ref, cr.head_sha)
            except TokenExpired:
                raise
            except HostError:
                pushed = None
            if pushed is not None:
                seen = min(pushed, now)  # never in the future (clock skew)
        self.s.change_requests.upsert(cr, seen)

    def _gather(self, connection: Connection, host: CodeHost, now: datetime) -> set[str]:
        """Refresh this connection's rows. Returns what a failed expansion call left unknown (repos and keys)."""
        mine = [c for c in host.list_review_requests(connection.scope) if not is_excluded(c) and self._mine(c)]
        mine_refs = {c.ref for c in mine}
        for c in mine:
            self._upsert(host, replace(c, i_am_reviewer=True), now)
        members, failed = self._expand(connection, host, mine, now)
        for m in members:
            self._upsert(host, replace(m, i_am_reviewer=False), now)
        open_refs = mine_refs | {m.ref for m in members if m.state == "opened"}
        if failed:
            # an incomplete view must not close (and so shrink) sets: keep every known read-only member open
            open_refs |= {t.cr.ref for t in self.s.change_requests.list_open(connection.id)
                          if not t.cr.i_am_reviewer}
        self.s.change_requests.mark_closed(connection.id, open_refs)
        return failed

    def _mine(self, cr: ChangeRequest) -> bool:
        """Requested now, or requested before (the host may drop me once I review); a change request I only
        commented on, or my own, is never mine."""
        if cr.i_am_reviewer:
            return True
        tracked = self.s.change_requests.get(cr.ref)
        return tracked is not None and tracked.ever_requested

    def _expand(self, connection: Connection, host: CodeHost, mine: list[ChangeRequest],
                now: datetime) -> tuple[list[ChangeRequest], set[str]]:
        """Change requests in other repos that belong to the same sets as mine (same branch, or linked)."""
        # only watched repos: text in a change request must not pull an unwatched (private) repo into the review
        allowed = connection.scope.allows
        known = {r for r in self.s.change_requests.recent_repos(connection.id, now - EXPANSION_LOOKBACK) if allowed(r)}
        links = {c.ref: {r for r in host.linked_refs(c) if allowed(r.repo)} for c in mine}
        for refs in links.values():
            known |= {r.repo for r in refs}
        seen = {c.ref for c in mine}
        found: dict[ChangeRef, ChangeRequest] = {}
        failed: set[str] = set()
        for c in mine:
            if c.source_branch:
                for other in sorted(known - {c.ref.repo}):
                    try:
                        for o in host.find_by_branch(other, c.source_branch):
                            found.setdefault(o.ref, o)
                    except TokenExpired:
                        raise
                    except HostError as e:
                        if _counts_as_failure(e):
                            failed |= {other, c.ref.key}
            for lref in sorted(links[c.ref]):
                if lref in seen or lref in found:
                    continue
                try:
                    o = host.get_change_request(lref)
                except TokenExpired:
                    raise
                except HostError as e:
                    if _counts_as_failure(e):
                        failed |= {lref.repo, c.ref.key}
                    continue
                if o.state == "opened":
                    found[lref] = o
        return [o for r, o in found.items() if r not in seen and o.ref.connection_id == connection.id
                and allowed(o.ref.repo)], failed

    def _baseline(self, connection_id: str) -> None:
        """Go-live for this connection: everything open now counts as reviewed at its current head."""
        rows = self.s.change_requests.list_open(connection_id)
        for t in rows:
            self.s.change_requests.set_last_reviewed_head(t.cr.ref, t.cr.head_sha, baseline=True)
        heads = {t.cr.ref: t.cr.head_sha for t in rows}
        for refs in group_sets([t.cr for t in rows], self.ticket_key_regex):
            self.s.reviews.save_set_heads(set_key(refs), {r: heads[r] for r in refs})
        self.s.settings.set(baseline_key(connection_id), "1")

    # ------------------------------------------------------------------ what is due
    def _due(self, connection: Connection, host: CodeHost, now: datetime, failed: set[str]):
        rows = [t for t in self.s.change_requests.list_open(connection.id) if connection.scope.allows(t.cr.ref.repo)]
        links = {t.cr.ref: host.linked_refs(t.cr) for t in rows}
        groups = group_sets([t.cr for t in rows], self.ticket_key_regex, links)
        forced = self._refetch_forced(connection, host, now)
        known_notes = self.s.comments.note_ids() | self.s.reviews.summary_note_ids()
        me = None
        due, blocked = [], set()
        for refs in groups:
            hit = forced.intersection(refs)
            st = self._status(refs, now, forced=bool(hit))
            if hit and (st is None or st[0] in ("reviewed", "failed")):
                # refused for good at these heads: a standing request would skip the settle window on the next push
                self._clear_force(hit)
                forced -= hit
                hit = set()
                st = self._status(refs, now, forced=False)
            if st is None or st[0] != "due":
                continue
            redo = bool(hit) and self._undone(refs)
            skip_all = True
            for ref in refs:
                t = self.s.change_requests.get(ref)
                if t.cr.head_sha == t.last_reviewed_head and not (hit and (t.baseline or redo)):
                    continue  # reviewed at this head (Review now: a go-live baseline or an undone review is not)
                me = me or host.whoami().id
                if self._hand_reviewed(host, ref, t.head_seen_at or now, me, known_notes):
                    self.s.change_requests.set_last_reviewed_head(ref, t.cr.head_sha)
                else:
                    skip_all = False
            if skip_all:
                self.s.reviews.save_set_heads(set_key(refs), {r: self.s.change_requests.get(r).cr.head_sha
                                                              for r in refs})
                self._clear_force(hit)
                continue
            newest = newest_seen([self.s.change_requests.get(r).head_seen_at for r in refs])
            due.append((refs, newest, bool(hit)))
            if any(r.key in failed or r.repo in failed for r in refs):
                blocked.add(set_key(refs))
        return due, blocked, forced

    @staticmethod
    def _hand_reviewed(host: CodeHost, ref: ChangeRef, since: datetime, me: str, known: set[str]) -> bool:
        """I started a thread after the head was seen that the tool did not post. System notes ("approved this
        merge request") are not a review."""
        for th in host.list_threads(ref):
            if not th.notes:
                continue
            first = th.notes[0]
            if first.system:
                continue
            if first.author_id == me and first.created_at is not None and first.created_at >= since \
                    and first.id not in known:
                return True
        return False

    def redo_allowed(self, refs: list[ChangeRef]) -> bool:
        """Review now may redo this reviewed set (its review at these heads was undone)."""
        return self._undone(refs)

    def forced_refusal(self, refs: list[ChangeRef]) -> str | None:
        """Why Review now would be refused for a set whose review at these heads failed; None when it may run."""
        st = self._status(refs, self.clock.now(), forced=True)
        return st[1] if st is not None and st[0] == "failed" else None

    def _undone(self, refs: list[ChangeRef]) -> bool:
        current = {r: self.s.change_requests.get(r).cr.head_sha for r in refs}
        return undone_at_heads(self.s.reviews.for_set(set_key(refs)), current)

    def _status(self, refs: list[ChangeRef], now: datetime, forced: bool):
        tracked = [self.s.change_requests.get(r) for r in refs]
        if any(t is None for t in tracked):
            return None
        key = set_key(refs)
        history_rows = self.s.reviews.for_set(key)
        running = any(r.status in (ReviewStatus.QUEUED, ReviewStatus.RUNNING) for r in history_rows)
        last = self.s.reviews.set_heads(key)
        if last is None and history_rows:
            last = {}  # a review was started for this set but none advanced its heads
        current = {t.cr.ref: t.cr.head_sha for t in tracked}
        failed = failed_at_heads(history_rows, current)
        history = SetHistory(
            running=running, last_reviewed_heads=last, failed_at_heads=failed is not None,
            retry_refusal=retry_refusal(failed, history_rows, current) if failed else None,
            baseline_only=any(t.baseline and t.last_reviewed_head == t.cr.head_sha for t in tracked),
            redo_allowed=undone_at_heads(history_rows, current))
        members = [MemberState(t.cr.ref, t.cr.state == "opened", t.cr.i_am_reviewer, t.cr.head_sha,
                               t.last_reviewed_head, t.head_seen_at) for t in tracked]
        return set_status(members, history, now, self.settle_s(), forced=forced)

    # ------------------------------------------------------------------ Review now
    def _force_request(self, ref: ChangeRef) -> dict | None:
        try:
            req = json.loads(self.s.settings.get(FORCE_PREFIX + ref.key) or "")
            req["at"] = datetime.fromisoformat(req["at"])
        except (ValueError, TypeError, KeyError):
            return None
        return req

    def _force_expired(self, ref: ChangeRef, req: dict | None, now: datetime) -> bool:
        """Used up or too old: unreadable, older than an hour, or an auto review of it started after it was made
        (that review answered it)."""
        if req is None or now - req["at"] > FORCE_TTL:
            return True
        return any(r.kind == "auto" and r.status != ReviewStatus.BASELINE and r.started_at is not None
                   and r.started_at > req["at"] for r in self.s.reviews.with_ref(ref))

    def _clear_force(self, refs) -> None:
        for ref in refs:
            self.s.settings.delete(FORCE_PREFIX + ref.key)

    def _refetch_forced(self, connection: Connection, host: CodeHost, now: datetime) -> set[ChangeRef]:
        """The Review now requests still standing for this connection, each re-fetched (a push the reviewer list
        has not caught up with is seen). Dropped: no longer open or mine, used up or too old, or the head moved
        from the one it was made at (the new head waits the settle window)."""
        requested = set()
        for key in self.s.settings.keys(FORCE_PREFIX):
            try:
                ref = ChangeRef.parse_key(key[len(FORCE_PREFIX):])
            except ValueError:
                self.s.settings.delete(key)
                continue
            if ref.connection_id == connection.id:
                requested.add(ref)
        if not requested:
            return set()
        mine = {t.cr.ref for t in self.s.change_requests.list_open(connection.id) if t.cr.i_am_reviewer}
        reqs = {ref: self._force_request(ref) for ref in requested & mine}
        gone = {ref for ref, req in reqs.items() if self._force_expired(ref, req, now)}
        self._clear_force((requested - mine) | gone)
        keep = set()
        for ref in sorted(set(reqs) - gone):
            try:
                fresh = host.get_change_request(ref)
            except TokenExpired:
                raise
            except HostError:
                fresh = None  # review the head the list gave
            if fresh is not None:
                if fresh.state != "opened" or is_excluded(fresh):
                    self._clear_force([ref])
                    continue
                self._upsert(host, replace(fresh, i_am_reviewer=True), now)
            if self.s.change_requests.get(ref).cr.head_sha != reqs[ref].get("head"):
                self._clear_force([ref])
                continue
            keep.add(ref)
        return keep
