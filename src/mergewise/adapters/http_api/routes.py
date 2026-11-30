"""The /api/v1 handlers: parse the request, call a use case, present the result. Nothing else."""
import re
import time
from dataclasses import dataclass
from urllib.parse import parse_qs, unquote

from mergewise import __version__
from mergewise.application.dto import UNSET, AddConnection, UpdateConnection
from mergewise.application.use_cases.errors import Conflict, Invalid, NotFound
from mergewise.application.use_cases.poll_review_requests import request_review_now
from mergewise.domain.change_request import ChangeRef

from .presenters import Presenter, review_progress, ts


@dataclass
class Response:
    status: int
    body: object = None
    content_type: str = "application/json"


class Request:
    def __init__(self, method: str, params: dict, query: str, body):
        self.method = method
        self.params = params
        self.query = {k: v[-1] for k, v in parse_qs(query).items()}
        self.body = body

    def json_object(self) -> dict:
        if not isinstance(self.body, dict):
            raise Invalid("the request body must be a JSON object")
        return self.body


def _str(body: dict, key: str, required: bool = True):
    v = body.get(key)
    if v is None and not required:
        return None
    if not isinstance(v, str) or not v:
        raise Invalid(f"{key} must be a non-empty string")
    return v


def _int_param(value: str, name: str) -> int:
    if not re.fullmatch(r"\d{1,12}", value or ""):
        raise NotFound(f"no {name} {value!r}")
    return int(value)


def _ref(value: str) -> ChangeRef:
    try:
        return ChangeRef.parse_key(unquote(value))
    except ValueError:
        raise NotFound(f"no change request {unquote(value)!r}") from None


class Routes:
    def __init__(self, app):
        self.app = app
        self.started = time.monotonic()
        table = [
            ("GET", "/health", self.health), ("GET", "/state", self.state),
            ("GET", "/connections", self.list_connections), ("POST", "/connections", self.add_connection),
            ("PATCH", "/connections/{id}", self.update_connection),
            ("DELETE", "/connections/{id}", self.remove_connection),
            ("POST", "/connections/{id}/test", self.test_connection),
            ("GET", "/connections/{id}/repos", self.list_repos),
            ("GET", "/change-requests", self.change_requests),
            ("POST", "/change-requests/{ref}/review-now", self.review_now),
            ("POST", "/change-requests/{ref}/approve", self.approve),
            ("GET", "/reviews", self.reviews), ("GET", "/reviews/{id}", self.review),
            ("GET", "/reviews/{id}/log", self.review_log), ("POST", "/reviews/{id}/retry", self.retry),
            ("POST", "/reviews/{id}/undo", self.undo), ("POST", "/check-now", self.check_now),
            ("POST", "/service/pause", self.pause), ("POST", "/service/resume", self.resume),
            ("GET", "/settings", self.get_settings), ("PUT", "/settings", self.put_settings),
            ("GET", "/lessons", self.lessons), ("POST", "/lessons/{id}/undo", self.undo_lesson),
        ]
        self.table = [(m, re.compile("^" + re.sub(r"\{(\w+)\}", r"(?P<\1>[^/]+)", p) + "$"), h) for m, p, h in table]

    def match(self, method: str, path: str):
        """(handler, params), or (None, allowed methods) when only the method is wrong, or (None, None)."""
        allowed = []
        for m, rx, handler in self.table:
            found = rx.match(path)
            if found:
                if m == method:
                    return handler, found.groupdict()
                allowed.append(m)
        return None, (allowed or None)

    @property
    def p(self) -> Presenter:
        return Presenter(self.app)

    # ------------------------------------------------------------------ service
    def health(self, req):
        return Response(200, {"version": __version__, "api": "v1", "uptime_s": int(time.monotonic() - self.started)})

    def state(self, req):
        app, p = self.app, self.p
        active = app.stores.reviews.active()
        settle = app.settings.settle_s()
        return Response(200, {
            "service": {"paused": app.settings.paused(), "pause_reason": app.settings.pause_reason(),
                        "next_tick_at": ts(app.service.next_tick_at), "running_review_id": active.id if active else None,
                        "dashboard_url": app.config.dashboard_url or (
                            f"http://127.0.0.1:{getattr(app, 'bound_port', None) or app.port}/"
                            if app.config.dashboard_dir else None), "today": p.today(),
                        "settings": app.settings.as_dict()},
            "connections": [p.connection_summary(v) for v in app.connections.list_connections()],
            "queue": [p.queue_row(r, settle) for r in app.poll.queue()],
            "reviews": [p.review_row(r) for r in app.stores.reviews.list(limit=20)],
            "runs": [p.run(r) for r in app.stores.runs.recent(20)],
        })

    def check_now(self, req):
        self.app.service.wake()
        return Response(202)

    def pause(self, req):
        reason = None
        if isinstance(req.body, dict):
            reason = req.body.get("reason") if isinstance(req.body.get("reason"), str) else None
        self.app.settings.pause(reason)
        self.app.bus.publish("state-changed")
        return Response(200, {"paused": True})

    def resume(self, req):
        self.app.settings.resume()
        self.app.bus.publish("state-changed")
        self.app.service.wake()
        return Response(200, {"paused": False})

    def get_settings(self, req):
        return Response(200, self.app.settings.as_dict())

    def put_settings(self, req):
        body = req.json_object()
        saved = self.app.settings.save(body.get("tick_s"), body.get("settle_s"))
        self.app.service.wake()
        return Response(200, saved)

    # ------------------------------------------------------------------ connections
    def list_connections(self, req):
        return Response(200, [self.p.connection(v) for v in self.app.connections.list_connections()])

    def add_connection(self, req):
        body = req.json_object()
        kind = body.get("host_kind")
        if kind not in ("gitlab", "github"):
            raise Invalid("host_kind must be gitlab or github")
        scope = body.get("scope", "selected")
        repos = body.get("repos", [])
        if scope not in ("all", "selected") or not isinstance(repos, list) or \
                not all(isinstance(r, str) for r in repos):
            raise Invalid("scope must be all or selected, and repos a list of strings")
        cmd = AddConnection(kind, _str(body, "base_url"), _str(body, "label"), _str(body, "read_token"),
                            _str(body, "write_token", required=False), scope, tuple(repos),
                            _str(body, "id", required=False))
        view = self.app.connections.add_connection(cmd)
        self.app.bus.publish("state-changed")
        return Response(201, self.p.connection(view))

    def update_connection(self, req):
        body = req.json_object()
        known = {"label", "scope", "repos", "read_token", "write_token"}
        if set(body) - known:
            raise Invalid(f"unknown fields {sorted(set(body) - known)}")
        if "scope" in body and body["scope"] not in ("all", "selected"):
            raise Invalid("scope must be all or selected")
        if "repos" in body and (not isinstance(body["repos"], list) or
                                not all(isinstance(r, str) for r in body["repos"])):
            raise Invalid("repos must be a list of strings")
        cmd = UpdateConnection(
            label=_str(body, "label") if "label" in body else UNSET,
            scope=body.get("scope", UNSET),
            repos=tuple(body["repos"]) if "repos" in body else UNSET,
            read_token=_str(body, "read_token") if "read_token" in body else UNSET,
            write_token=(None if body["write_token"] is None else _str(body, "write_token"))
            if "write_token" in body else UNSET)
        view = self.app.connections.update_connection(req.params["id"], cmd)
        self.app.bus.publish("state-changed")
        return Response(200, self.p.connection(view))

    def remove_connection(self, req):
        self.app.connections.remove_connection(req.params["id"])
        self.app.bus.publish("state-changed")
        return Response(204)

    def test_connection(self, req):
        return Response(200, self.p.test_result(self.app.connections.test_connection(req.params["id"])))

    def list_repos(self, req):
        page = self.app.watch.list_repos(req.params["id"], req.query.get("query", ""), req.query.get("page") or None)
        return Response(200, self.p.repo_page(page))

    # ------------------------------------------------------------------ change requests
    def change_requests(self, req):
        settle = self.app.settings.settle_s()
        want = req.query.get("status")
        rows = [r for r in self.app.poll.queue() if want in (None, "", r.status)]
        return Response(200, [self.p.queue_row(r, settle) for r in rows])

    def review_now(self, req):
        ref = _ref(req.params["ref"])
        scope = None
        if req.body is not None:
            body = req.json_object()
            if set(body) - {"scope"} or body.get("scope", "changes") not in ("changes", "full"):
                raise Invalid("the body is {scope: changes|full}")
            scope = body.get("scope")
        row = next((r for r in self.app.poll.queue() if r.tracked.cr.ref == ref), None)
        if row is None:
            raise NotFound(f"{ref.key} is not an open change request you review (try check-now)")
        if row.status == "running":
            raise Conflict("a review of this change request is running")
        last, _ = review_progress(row.tracked)
        scope = scope or ("changes" if last else "full")
        if scope == "changes" and last and last == row.tracked.cr.head_sha:
            raise Conflict(f"nothing changed since the last review at {last[:8]}", "nothing-new")
        if row.status == "reviewed" and not self.app.poll.redo_allowed(row.set_refs):
            raise Conflict("already reviewed at this head")
        if row.status == "failed":
            why = self.app.poll.forced_refusal(row.set_refs)
            if why:
                raise Conflict(why)
        if scope == "changes" and last:
            # a review of the new commits: the head moved since `last`, so the set is not "reviewed" any more
            request_review_now(self.app.stores.settings, ref, row.tracked.cr.head_sha, self.app.clock.now(),
                               scope="changes", since=last)
        else:
            request_review_now(self.app.stores.settings, ref, row.tracked.cr.head_sha, self.app.clock.now())
        self.app.service.wake()
        return Response(202)

    def approve(self, req):
        self.app.record.approve(_ref(req.params["ref"]))
        return Response(200, {"ok": True})

    # ------------------------------------------------------------------ reviews
    def reviews(self, req):
        limit = req.query.get("limit", "50")
        before = req.query.get("before")
        if not limit.isdigit() or not 1 <= int(limit) <= 500 or (before is not None and not before.isdigit()):
            raise Invalid("limit is 1..500 and before an integer")
        rows = self.app.stores.reviews.list(limit=int(limit), before=int(before) if before else None)
        return Response(200, [self.p.review_row(r) for r in rows])

    def _review(self, req):
        r = self.app.stores.reviews.get(_int_param(req.params["id"], "review"))
        if r is None:
            raise NotFound(f"no review {req.params['id']}")
        return r

    def review(self, req):
        return Response(200, self.p.review_detail(self._review(req)))

    def review_log(self, req):
        r = self._review(req)
        return Response(200, "\n".join(self.p.log_lines(r.id)) + "\n", "text/plain; charset=utf-8")

    def retry(self, req):
        self.app.record.retry(self._review(req).id)
        self.app.service.wake()
        return Response(202)

    def undo(self, req):
        out = self.app.record.undo(self._review(req).id)
        self.app.bus.publish("state-changed")
        return Response(200, {"deleted": out.deleted, "kept_with_replies": list(out.kept_with_replies)})

    # ------------------------------------------------------------------ lessons
    def lessons(self, req):
        return Response(200, [self.p.lesson(r) for r in self.app.stores.lessons.list()])

    def undo_lesson(self, req):
        rec = self.app.lessons.undo(_int_param(req.params["id"], "lesson"))
        return Response(200, self.p.lesson(rec))

