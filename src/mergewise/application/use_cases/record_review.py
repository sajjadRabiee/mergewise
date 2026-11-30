"""Record a finished review: check every rule, post each payload with the write token, persist. Also approve, retry
and undo.

Everything in a result is untrusted (change request text can steer the reviewer). Refusals post nothing and fail
the review with the reason; not-mine, secret and hand-review refusals also count the start heads as reviewed, so
the same set is not reviewed again every tick. "Posting started" (posted_at) is saved before the first post and
never undone: a review is never posted twice.
"""
import json
import math
import re
from collections import Counter
from dataclasses import dataclass, field, replace

from mergewise.application.ports.clock import Clock
from mergewise.application.ports.code_host import CodeHost, CodePosition, HostError, TokenExpired
from mergewise.application.ports.reviewer_agent import MemberResult, ReviewResult
from mergewise.application.ports.secrets import SecretStore, SecretUnavailable
from mergewise.application.ports.store import StoredComment
from mergewise.domain.change_request import ChangeRef
from mergewise.domain.connection import Connection
from mergewise.domain.finding import Severity
from mergewise.domain.review import Review, ReviewStatus
from mergewise.domain.review_set import set_key

from .errors import Conflict, NotFound
from .manage_connections import HostFactory
from .review_rules import retry_refusal
from .service_settings import connection_pause_key

PAUSED_REASON = "paused_reason"
FALLBACK_TITLE = "### File-level / unpinnable notes"

TOKEN_LIKE = re.compile(r"\b(?:glpat|ghp|gho|ghu|ghs|ghr|github_pat)[-_][A-Za-z0-9_-]{16,}")
PEM = "-----BEGIN"
LONG_RUN = re.compile(r"[A-Za-z0-9+_=-]{40,}")
HEX = re.compile(r"[0-9a-fA-F]+")


# ---------------------------------------------------------------------- secret scan
def _entropy(s: str) -> float:
    n = len(s)
    return -sum(c / n * math.log2(c / n) for c in Counter(s).values())


def _high_entropy(run: str) -> bool:
    """A random-looking token: mixed case and digits, not a hex SHA, not an identifier."""
    if HEX.fullmatch(run):
        return False
    classes = sum(bool(re.search(p, run)) for p in ("[a-z]", "[A-Z]", "[0-9]"))
    return classes == 3 and _entropy(run) >= 4.5


def has_secret(text: str, secrets) -> bool:
    if any(s and s in text for s in secrets):
        return True
    if TOKEN_LIKE.search(text) or PEM in text:
        return True
    return any(_high_entropy(m.group()) for m in LONG_RUN.finditer(text))


REDACTED = "[redacted: looked like a secret]"


def redact(text: str | None, secrets) -> str | None:
    """Reviewer-written text is stored only when it holds nothing that looks like a secret."""
    if text is None:
        return None
    return REDACTED if has_secret(text, secrets) else text


def connection_tokens(secrets_store, connection_id: str) -> list[str]:
    from mergewise.application.ports.secrets import SecretUnavailable

    out = []
    for kind in ("read", "write"):
        try:
            value = secrets_store.get(connection_id, kind)
        except SecretUnavailable:
            continue
        if value:
            out.append(value)
    return out


def member_has_secret(m: MemberResult, secrets) -> bool:
    texts = [m.summary or ""]
    for c in m.comments or []:
        texts += [v for v in (c.body, c.path, c.rule, c.pass_, c.other_ref) if isinstance(v, str)]
    texts.append(json.dumps(texts, ensure_ascii=False))
    return any(has_secret(t, secrets) for t in texts)


def _has_payload(m: MemberResult) -> bool:
    return bool(m.comments) or bool((m.summary or "").strip())


# ---------------------------------------------------------------------- posting
@dataclass
class PostOutcome:
    inline: list = field(default_factory=list)  # (comment, PostedNote)
    fallback_note: object = None
    fallback_comments: list = field(default_factory=list)
    summary_note: object = None
    errors: list[str] = field(default_factory=list)
    token_expired: bool = False  # the host answered 401: posting stopped; what landed so far is above

    @property
    def landed(self) -> int:
        return len(self.inline) + (self.fallback_note is not None) + (self.summary_note is not None)


def post_payload(host: CodeHost, ref: ChangeRef, diff, comments, summary: str) -> PostOutcome:
    """Post inline comments, one file-level note for those that cannot be pinned, then the summary.
    A refused inline comment is not an error: it goes into the file-level note, so nothing is lost. A 401 stops
    posting and is reported in the outcome (token_expired) together with everything that landed before it."""
    out = PostOutcome()
    fallback = []
    try:
        for c in comments:
            body = (c.body or "").strip()
            line = c.line if c.line is not None else c.old_line
            if not body:
                continue
            if not c.path or line is None:
                fallback.append(f"**`{c.path or 'general'}`**: {body}")
                out.fallback_comments.append(c)
                continue
            at = CodePosition(c.path, int(line), "new" if c.line is not None else "old", diff.head_sha,
                              diff.base_sha, diff.start_sha)
            try:
                out.inline.append((c, host.post_inline(ref, at, body)))
            except TokenExpired:
                raise
            except HostError:
                fallback.append(f"**`{c.path}:{line}`**: {body}")
                out.fallback_comments.append(c)
        if fallback:
            text = FALLBACK_TITLE + "\n\n" + "\n\n".join(f"- {n}" for n in fallback)
            try:
                out.fallback_note = host.post_summary(ref, text)
            except TokenExpired:
                raise
            except HostError as e:
                out.errors.append(f"fallback note on {ref.key}: {e}")
        summary = (summary or "").strip()
        if summary:
            try:
                out.summary_note = host.post_summary(ref, summary)
            except TokenExpired:
                raise
            except HostError as e:
                out.errors.append(f"summary on {ref.key}: {e}")
    except TokenExpired:
        out.token_expired = True
    return out


# ---------------------------------------------------------------------- reports
@dataclass
class RecordReport:
    review_id: int
    status: ReviewStatus
    posted: int = 0
    error: str | None = None


@dataclass
class UndoReport:
    deleted: int = 0
    kept_with_replies: list[str] = field(default_factory=list)


class _PostLog:
    def __init__(self):
        self.ok = 0
        self.errors: list[str] = []


class RecordReview:
    def __init__(self, stores, secrets: SecretStore, hosts: HostFactory, clock: Clock):
        self.s = stores
        self.secrets = secrets
        self.hosts = hosts
        self.clock = clock

    # ------------------------------------------------------------------ helpers
    def _review(self, review_id: int) -> Review:
        r = self.s.reviews.get(review_id)
        if r is None:
            raise NotFound(f"no review {review_id}")
        return r

    def _connection(self, ref: ChangeRef) -> Connection:
        c = self.s.connections.get(ref.connection_id)
        if c is None:
            raise NotFound(f"no connection {ref.connection_id}")
        return c

    def _write_host(self, ref: ChangeRef) -> CodeHost | None:
        token = self.secrets.get(ref.connection_id, "write")
        return self.hosts(self._connection(ref), token) if token else None

    def _finish(self, review: Review, status: ReviewStatus, error: str | None = None, **changes) -> Review:
        done = replace(review, status=status, error=error, finished_at=self.clock.now(), **changes)
        self.s.reviews.update(done)
        return done

    def _advance_heads(self, review: Review, refs) -> None:
        """Count the heads stored when the review started as reviewed (never the heads the model wrote)."""
        heads = {r: review.heads[r] for r in refs if review.heads.get(r)}
        for ref, head in heads.items():
            self.s.change_requests.set_last_reviewed_head(ref, head)
        key = set_key(list(review.heads))
        merged = self.s.reviews.set_heads(key) or {}
        merged.update(heads)
        self.s.reviews.save_set_heads(key, merged)

    def _snapshot(self, review: Review) -> dict:
        key = set_key(list(review.heads))
        tracked = {r: self.s.change_requests.get(r) for r in review.heads}
        return {"set": self.s.reviews.set_heads(key),
                "refs": {r: (t.last_reviewed_head, t.baseline) if t else (None, False) for r, t in tracked.items()}}

    def _restore(self, review: Review, snap: dict) -> None:
        for ref, (head, baseline) in snap["refs"].items():
            if self.s.change_requests.get(ref) is not None:
                self.s.change_requests.set_last_reviewed_head(ref, head, baseline=baseline)
        if snap["set"] is not None:
            self.s.reviews.save_set_heads(set_key(list(review.heads)), snap["set"])

    def _refuse(self, review: Review, error: str, advance: bool = False) -> RecordReport:
        self._finish(review, ReviewStatus.FAILED, error)
        if advance:
            self._advance_heads(review, list(review.heads))
        return RecordReport(review.id, ReviewStatus.FAILED, error=error)

    def _credential_failure(self, review: Review, snap: dict, log: _PostLog) -> RecordReport:
        nothing = log.ok == 0
        current = self.s.reviews.get(review.id)
        if current.posted_at is not None and nothing:
            self._restore(review, snap)
        self._finish(current, ReviewStatus.FAILED, "write-token", nothing_landed=current.posted_at is not None
                     and nothing)
        self.s.settings.set(connection_pause_key(next(iter(review.heads)).connection_id), "write-token")
        return RecordReport(review.id, ReviewStatus.FAILED, error="write-token")

    def _known_note_ids(self) -> set[str]:
        return self.s.comments.note_ids() | self.s.reviews.summary_note_ids()

    def _hand_reviewed(self, host: CodeHost, review: Review, refs) -> bool:
        """I started a thread on a member after this review started that the tool did not post: a hand review
        landed meanwhile, and posting now would review it twice."""
        me = host.whoami().id
        known = self._known_note_ids()
        since = review.started_at
        for ref in refs:
            for th in host.list_threads(ref):
                if not th.notes or th.notes[0].system:
                    continue
                first = th.notes[0]
                if first.author_id == me and first.id not in known and \
                        (since is None or (first.created_at is not None and first.created_at >= since)):
                    return True
        return False

    # ------------------------------------------------------------------ record
    def record(self, review_id: int, result: ReviewResult) -> RecordReport:
        try:
            return self._record(review_id, result)
        except SecretUnavailable:
            # the keyring failed: the write token may exist, so this is not a review-only connection
            review = self.s.reviews.get(review_id)
            if review is not None and review.status == ReviewStatus.RUNNING:
                self._finish(review, ReviewStatus.FAILED, "keychain")  # not counted as reviewed: Retry it later
            if review is not None and review.heads:
                self.s.settings.set(connection_pause_key(next(iter(review.heads)).connection_id), "write-keychain")
            return RecordReport(review_id, ReviewStatus.FAILED, error="keychain")

    def _record(self, review_id: int, result: ReviewResult) -> RecordReport:
        review = self._review(review_id)
        if review.kind != "auto" or review.status != ReviewStatus.RUNNING or review.posted_at is not None:
            raise Conflict(f"review {review_id} is {review.kind}/{review.status}"
                           f"{', posting already started' if review.posted_at else ''}; not posting")
        refs = [m.ref for m in result.members]
        dups = sorted({r.key for r in refs if refs.count(r) > 1})
        if dups:
            return self._refuse(review, f"duplicate-ref: {', '.join(dups)}")
        unknown = [r.key for r in refs if r not in review.heads]
        if unknown:
            return self._refuse(review, f"unknown-ref: {', '.join(unknown)} not in this review")
        missing = sorted(r.key for r in review.heads if r not in refs)
        if missing:  # a member the reviewer left out was not reviewed: never count its head as reviewed
            return self._refuse(review, f"invalid-result: missing member {', '.join(missing)}")
        if result.error:
            tokens = connection_tokens(self.secrets, next(iter(review.heads)).connection_id)
            return self._refuse(review, redact(str(result.error)[:200], tokens))
        to_post = [m for m in result.members if _has_payload(m)]
        foreign = sorted(m.ref.key for m in to_post if m.ref not in review.mine_refs)
        if foreign:
            return self._refuse(review, f"not-mine: {', '.join(foreign)} not marked as yours in this review",
                                advance=True)
        conn_id = next(iter(review.heads)).connection_id
        tokens = [t for t in (self.secrets.get(conn_id, "read"), self.secrets.get(conn_id, "write")) if t]
        if any(member_has_secret(m, tokens) for m in result.members):
            return self._refuse(review, "secret-in-payload", advance=True)
        self._keep_model_notes(review, result)
        wrong = sorted(m.ref.key for m in result.members if m.head_sha != review.heads.get(m.ref))
        if wrong:
            return self._refuse(review, f"head-mismatch: {', '.join(wrong)} is not at the head the review started at")

        host = self._write_host(next(iter(review.heads)))
        if host is None:
            return self._record_without_posting(review, result)
        log, snap = _PostLog(), self._snapshot(review)
        try:
            diffs = {}
            for m in result.members:
                cr = host.get_change_request(m.ref)
                if cr.state != "opened":
                    self._finish(review, ReviewStatus.SKIPPED_CLOSED, f"closed: {m.ref.key}")
                    return RecordReport(review.id, ReviewStatus.SKIPPED_CLOSED)
                if cr.head_sha != review.heads[m.ref]:
                    # not a failure: the new head is reviewed once it settles
                    self._finish(review, ReviewStatus.SKIPPED_HEAD_MOVED, "head-moved")
                    return RecordReport(review.id, ReviewStatus.SKIPPED_HEAD_MOVED)
                if m in to_post:
                    diffs[m.ref] = host.diff_refs(m.ref)
            if to_post:
                mine = [r for r in review.heads if r in review.mine_refs]
                if self._hand_reviewed(host, review, mine):
                    return self._refuse(review, "hand-reviewed", advance=True)
                current = self.s.reviews.get(review.id)
                if current.status != ReviewStatus.RUNNING or current.posted_at is not None:
                    raise Conflict(f"review {review.id} changed while recording; not posting")
                review = replace(current, posted_at=self.clock.now())
                self.s.reviews.update(review)  # before the first post: a crash never leads to a second post
                self._advance_heads(review, list(review.heads))
            note_ids: list[str] = []
            for m in to_post:
                note_ids += self._post_member(host, review, m, diffs[m.ref], log)
        except TokenExpired:
            return self._credential_failure(review, snap, log)
        except HostError as e:
            if review.posted_at is None:
                return self._refuse(review, f"fetch-failed: {e}")
            log.errors.append(str(e))
            note_ids = []
        if not to_post:
            self._advance_heads(review, list(review.heads))
        if log.errors:
            nothing = log.ok == 0
            if nothing:
                self._restore(review, snap)
            self._finish(review, ReviewStatus.FAILED, "post-failed: " + "; ".join(log.errors)[:300],
                         verdict=result.verdict, nothing_landed=nothing, summary_note_ids=tuple(note_ids))
            return RecordReport(review.id, ReviewStatus.FAILED, posted=log.ok, error="post-failed")
        self._finish(review, ReviewStatus.DONE, None, verdict=result.verdict, summary_note_ids=tuple(note_ids))
        return RecordReport(review.id, ReviewStatus.DONE, posted=log.ok)

    def _keep_model_notes(self, review: Review, result: ReviewResult) -> None:
        """The reviewer's refuted candidates and verified facts, for the learn job. Untrusted text: learn quotes it,
        and an item holding anything that looks like a secret is never stored."""
        tokens = connection_tokens(self.secrets, next(iter(review.heads)).connection_id)
        for key, etype in (("refuted", "refuted"), ("facts", "fact")):
            for item in (result.raw or {}).get(key) or []:
                if not isinstance(item, dict) or not isinstance(item.get("ref"), str):
                    continue
                try:
                    ref = ChangeRef.parse_key(item["ref"])
                except ValueError:
                    continue
                if ref not in review.heads:
                    continue
                payload = {k: v for k, v in item.items() if isinstance(v, (str, int)) and not isinstance(v, bool)}
                if any(isinstance(v, str) and has_secret(v, tokens) for v in payload.values()):
                    continue
                self.s.events.add(None, etype, self.clock.now(), {**payload, "review_id": review.id})

    def _store(self, review: Review, m: MemberResult, c, note, posted: bool) -> None:
        now = self.clock.now() if posted else None
        self.s.comments.add(StoredComment(
            id=None, review_id=review.id, ref=m.ref, thread_id=note.thread_id if note else None,
            note_id=note.id if note else None, path=c.path, line=c.line if c.line is not None else c.old_line,
            rule=c.rule, pass_=c.pass_, severity=str(c.severity), confidence=str(c.confidence), kind=str(c.kind),
            body=c.body.strip(), other_ref=c.other_ref, posted_at=now, posted_head=review.heads[m.ref],
            web_url=note.web_url if note else None))

    def _post_member(self, host: CodeHost, review: Review, m: MemberResult, diff, log: _PostLog) -> list[str]:
        """Post one member's payload; store every comment that landed. Returns the non-inline note ids."""
        out = post_payload(host, m.ref, diff, m.comments or [], m.summary)
        log.ok += out.landed
        log.errors += out.errors
        for c, note in out.inline:
            self._store(review, m, c, note, posted=True)  # stored as it landed, before any 401 is raised
        if out.fallback_note is not None:
            for c in out.fallback_comments:
                self._store(review, m, c, out.fallback_note, posted=True)
        note_ids = [n.id for n in (out.fallback_note, out.summary_note) if n is not None]
        if note_ids:
            current = self.s.reviews.get(review.id)
            self.s.reviews.update(replace(current, summary_note_ids=tuple(current.summary_note_ids) + tuple(note_ids)))
        if out.token_expired:
            raise TokenExpired(m.ref.connection_id)
        return note_ids

    def _record_without_posting(self, review: Review, result: ReviewResult) -> RecordReport:
        """A review-only connection (no write token): keep the findings, post nothing, count the heads reviewed."""
        for m in result.members:
            for c in m.comments or []:
                if m.ref in review.mine_refs and c.body.strip():
                    self._store(review, m, c, None, posted=False)
        self._advance_heads(review, list(review.heads))
        self._finish(review, ReviewStatus.DONE, None, verdict=result.verdict, nothing_landed=True)
        return RecordReport(review.id, ReviewStatus.DONE)

    # ------------------------------------------------------------------ retry
    def retry(self, review_id: int) -> None:
        """Re-open a failed or stalled review's set at its heads, within the retry rules."""
        review = self._review(review_id)
        history = self.s.reviews.for_set(set_key(list(review.heads)))
        current = {}
        for ref in review.heads:
            t = self.s.change_requests.get(ref)
            current[ref] = t.cr.head_sha if t else None
        why = retry_refusal(review, history, current)
        if why is not None:
            raise Conflict(why)
        self.s.reviews.update(replace(review, retry_requested_at=self.clock.now()))
        self.s.reviews.save_set_heads(set_key(list(review.heads)), {})
        for ref in review.heads:
            if self.s.change_requests.get(ref) is not None:
                self.s.change_requests.set_last_reviewed_head(ref, None)

    # ------------------------------------------------------------------ approve
    def approve(self, ref: ChangeRef) -> None:
        """Approve on the host, only after a done review of it that posted nothing blocker or major."""
        if self.s.change_requests.get(ref) is None:
            raise NotFound(f"no change request {ref.key}")
        latest = next(iter(self.s.reviews.with_ref(ref)), None)
        if latest is None or latest.status != ReviewStatus.DONE:
            raise Conflict("the latest review of this change request is not done")
        bad = [c for c in self.s.comments.for_review(latest.id) if c.ref == ref and c.posted_at is not None
               and c.severity in (Severity.BLOCKER, Severity.MAJOR)]
        if bad:
            raise Conflict("a blocker or major comment was posted on this review")
        host = self._write_host(ref)
        if host is None:
            raise Conflict("the connection has no write token", "no-write-token")
        reviewed, current = latest.heads.get(ref), host.get_change_request(ref).head_sha
        if not reviewed or current != reviewed:
            raise Conflict(f"the head moved since the review ({(reviewed or '?')[:8]} -> {current[:8]}); "
                           "review it first", "head-moved")
        host.approve(ref, head_sha=reviewed)

    # ------------------------------------------------------------------ undo
    def undo(self, review_id: int) -> UndoReport:
        """Delete the notes a done review posted that nobody else replied to; the review becomes undone and its
        heads still count as reviewed (Review now redoes it)."""
        review = self._review(review_id)
        if review.status != ReviewStatus.DONE:
            raise Conflict(f"review {review_id} is {review.status}; only a done review can be undone")
        first = next(iter(review.heads))
        host = self._write_host(first)
        if host is None:
            raise Conflict("the connection has no write token", "no-write-token")
        me = host.whoami().id
        comments = [c for c in self.s.comments.for_review(review_id) if c.note_id]
        notes: dict[str, ChangeRef] = {c.note_id: c.ref for c in comments}
        summary_ids = set(review.summary_note_ids)
        for sid in summary_ids:
            notes.setdefault(sid, next((c.ref for c in comments if c.note_id == sid), None))
        replied, thread_of = set(), {}
        for ref in sorted({r for r in notes.values() if r is not None} | set(review.mine_refs)):
            for th in host.list_threads(ref):
                for i, n in enumerate(th.notes):
                    if n.id in notes:
                        notes[n.id] = notes[n.id] or ref
                        thread_of[n.id] = th.id
                        if any(o.author_id != me and not o.system for o in th.notes[i + 1:]):
                            replied.add(n.id)
        report = UndoReport()
        for note_id, ref in sorted(notes.items(), key=lambda kv: kv[0]):
            if note_id in replied:
                report.kept_with_replies.append(note_id)
                continue
            host.delete_note(ref or first, note_id, thread_of.get(note_id))
            report.deleted += 1
        self.s.comments.delete_for_review(review_id, keep_note_ids=set(replied))
        self.s.reviews.update(replace(review, status=ReviewStatus.UNDONE,
                                      summary_note_ids=tuple(i for i in review.summary_note_ids if i in replied)))
        return report
