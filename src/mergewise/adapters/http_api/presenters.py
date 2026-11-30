"""Domain values → the JSON shapes in api/openapi.yaml. No presenter ever reads a secret's value."""
import json
from datetime import datetime
from pathlib import Path

from mergewise.adapters.hosts import registry
from mergewise.application.dto import ConnectionView, RepoPageView, TestResult
from mergewise.domain.change_request import ChangeRef
from mergewise.domain.finding import Outcome
from mergewise.domain.review import Review, ReviewStatus


def review_progress(tracked) -> tuple[str | None, bool]:
    """(last reviewed head, changed since that review). A go-live baseline is not a review."""
    last = None if tracked.baseline else tracked.last_reviewed_head
    return last, last is not None and tracked.cr.head_sha != last


def ts(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    return dt.isoformat().replace("+00:00", "Z")


class Presenter:
    def __init__(self, app):
        self.app = app
        self._kind: dict[str, str] = {}

    # -- lookups
    def host_kind(self, connection_id: str) -> str:
        if connection_id not in self._kind:
            c = self.app.stores.connections.get(connection_id)
            self._kind[connection_id] = c.host_kind if c else "gitlab"
        return self._kind[connection_id]

    def display_ref(self, ref: ChangeRef) -> str:
        try:
            return registry.display_ref(ref, self.host_kind(ref.connection_id))
        except ValueError:
            return f"{ref.repo}#{ref.number}"

    def can_write(self, connection_id: str) -> bool:
        from mergewise.application.ports.secrets import SecretUnavailable

        try:
            return bool(self.app.secrets.get(connection_id, "write"))
        except SecretUnavailable:
            return False

    # -- connections
    def paused(self, connection_id: str) -> str | None:
        from mergewise.application.use_cases.service_settings import connection_pause_key

        return self.app.stores.settings.get(connection_pause_key(connection_id))

    def connection(self, v: ConnectionView) -> dict:
        return {"id": v.id, "host_kind": v.host_kind, "base_url": v.base_url, "label": v.label, "account": v.account,
                "scope": v.scope, "repos": list(v.repos), "has_write_token": v.has_write_token,
                "read_only": v.read_only, "verified": v.verified, "scopes": list(v.scopes),
                "created_at": ts(v.created_at), "last_ok_at": ts(v.last_ok_at), "last_error": v.last_error,
                "paused_reason": self.paused(v.id)}

    def connection_summary(self, v: ConnectionView) -> dict:
        full = self.connection(v)
        return {k: full[k] for k in ("id", "host_kind", "base_url", "label", "account", "scope", "has_write_token",
                                     "read_only", "verified", "last_ok_at", "last_error", "paused_reason")}

    @staticmethod
    def test_result(r: TestResult) -> dict:
        return {"ok": r.ok, "account": r.account, "scopes": list(r.scopes), "read_only": r.read_only,
                "verified": r.verified, "error": r.error}

    @staticmethod
    def repo_page(p: RepoPageView) -> dict:
        return {"repos": [{"id": r.id, "full_name": r.full_name, "web_url": r.web_url, "watched": r.watched}
                          for r in p.repos], "next_page": p.next_page}

    # -- change requests
    def queue_row(self, row, settle_s: int) -> dict:
        cr = row.tracked.cr
        last, changed = review_progress(row.tracked)
        return {"ref": cr.ref.key, "connection_id": cr.ref.connection_id, "host_kind": self.host_kind(
                    cr.ref.connection_id), "repo": cr.ref.repo, "number": cr.ref.number,
                "display_ref": self.display_ref(cr.ref), "title": cr.title, "author": cr.author,
                "web_url": cr.web_url or "https://invalid.example", "draft": cr.draft, "head": cr.head_sha[:8],
                "last_reviewed_head": last[:8] if last else None, "changed_since_review": changed,
                "status": row.status, "requested": row.requested, "head_seen_at": ts(row.newest_seen),
                "settle_s": settle_s, "set_refs": [r.key for r in row.set_refs]}

    # -- reviews
    @staticmethod
    def session(r: Review) -> dict | None:
        if r.terminal:
            return {"kind": "herdr", "terminal": r.terminal}
        if r.pid:
            return {"kind": "headless", "terminal": None}
        return None

    def review_row(self, r: Review) -> dict:
        members = []
        for ref, head in r.heads.items():
            t = self.app.stores.change_requests.get(ref)
            members.append({"ref": ref.key, "connection_id": ref.connection_id,
                            "host_kind": self.host_kind(ref.connection_id), "can_write": self.can_write(ref.connection_id),
                            "display_ref": self.display_ref(ref), "title": t.cr.title if t else None,
                            "head": (head or "")[:8]})
        comments = self.app.stores.comments.for_review(r.id) if r.id else []
        return {"id": r.id, "kind": r.kind, "status": str(r.status), "verdict": str(r.verdict) if r.verdict else None,
                "started_at": ts(r.started_at), "finished_at": ts(r.finished_at), "members": members,
                "comment_count": len(comments), "nothing_landed": r.nothing_landed, "session": self.session(r),
                "error": r.error}

    def comment(self, c) -> dict:
        return {"id": c.id, "review_id": c.review_id, "ref": c.ref.key, "display_ref": self.display_ref(c.ref),
                "path": c.path, "line": c.line, "rule": c.rule, "pass": c.pass_, "severity": c.severity,
                "confidence": c.confidence, "kind": c.kind, "body": c.body, "web_url": c.web_url,
                "posted_at": ts(c.posted_at), "outcome": str(c.outcome), "outcome_at": ts(c.outcome_at)}

    def review_detail(self, r: Review) -> dict:
        row = self.review_row(r)
        row["comments"] = [self.comment(c) for c in self.app.stores.comments.for_review(r.id)]
        row["log_tail"] = "\n".join(self.log_lines(r.id)[-20:])
        return row

    def log_lines(self, review_id: int) -> list[str]:
        """The review's raw stream rendered as readable lines (assistant text and tool calls, the final result)."""
        path = Path(self.app.config.data_dir) / "logs" / f"review-{review_id}.jsonl"
        try:
            raw = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except FileNotFoundError:
            return []
        out = []
        for line in raw:
            try:
                ev = json.loads(line)
            except ValueError:
                out.append(line[:500])
                continue
            if not isinstance(ev, dict):
                continue
            if ev.get("type") == "assistant":
                for part in (ev.get("message") or {}).get("content") or []:
                    if part.get("type") == "text" and part.get("text"):
                        out.append(part["text"].strip()[:1000])
                    elif part.get("type") == "tool_use":
                        out.append(f"→ {part.get('name')}")
            elif ev.get("type") == "result":
                out.append(f"result: {ev.get('subtype') or 'done'}")
        return out

    # -- runs, lessons
    @staticmethod
    def run(r) -> dict:
        return {"id": r.id, "job": r.job, "started_at": ts(r.started_at), "finished_at": ts(r.finished_at),
                "result": r.result, "error": r.error}

    @staticmethod
    def lesson(rec) -> dict:
        return {"id": rec.id, "connection_id": rec.connection_id, "repo": rec.repo, "heading": rec.heading,
                "text": rec.text, "source_comment_ids": list(rec.source_comment_ids), "written_at": ts(rec.written_at),
                "undone_at": ts(rec.undone_at)}

    # -- today
    def today(self) -> dict:
        today = self.app.clock.now().astimezone().date()

        def on_today(dt):
            return dt is not None and dt.astimezone().date() == today

        reviews = self.app.stores.reviews.list(limit=1000)
        comments = self.app.stores.comments.with_outcomes(tuple(Outcome))
        return {"reviewed": sum(1 for r in reviews if r.status == ReviewStatus.DONE and on_today(r.finished_at)),
                "comments": sum(1 for c in comments if on_today(c.posted_at)),
                "failed": sum(1 for r in reviews if r.status in (ReviewStatus.FAILED, ReviewStatus.STALLED)
                              and on_today(r.finished_at))}
