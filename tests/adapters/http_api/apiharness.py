"""A running mergewise service on port 0 with fake hosts and a fake agent, for the API tests."""
import json
import threading
import urllib.error
import urllib.parse
import urllib.request
from datetime import UTC, datetime

from mergewise import config as config_mod
from mergewise.application.ports.code_host import Note, Thread, TokenInfo
from mergewise.application.ports.store import LessonRecord, StoredComment
from mergewise.application.testing import fakes
from mergewise.domain.change_request import ChangeRef, ChangeRequest
from mergewise.domain.review import Review, ReviewStatus, Verdict
from mergewise.main import build_app

T0 = datetime(2026, 11, 30, 10, tzinfo=UTC)
SECRET_READ, SECRET_WRITE = "tok-SECRET", "tok-SECRET-write"
A = ChangeRef("gl-1", "acme/api", 12)


class Api:
    def __init__(self, tmp_path, start_loops=False):
        cfg = config_mod.load(tmp_path)
        self.host = fakes.FakeCodeHost(token_info=TokenInfo(read_only=True, verified=True, scopes=("read_api",)),
                                       repos=[fakes.repo("acme/api"), fakes.repo("acme/web")])
        self.agent = fakes.FakeAgent()
        self.clock = fakes.FixedClock(T0)
        self.app = build_app(cfg, hosts=lambda connection, token: self.host, agent=self.agent,
                             secrets=fakes.InMemorySecretStore(), clock=self.clock, port=0)
        self.server = self.app.make_server()
        self.port = self.server.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}/api/v1"
        self.token = self.app.api_token
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        if start_loops:
            self.app.service.start()

    def close(self):
        self.app.service.stop()
        self.server.shutdown()
        self.server.server_close()
        self.app.close()

    def call(self, method, path, body=None, token="default", headers=None, raw=False):
        req = urllib.request.Request(self.base + path, method=method,
                                     data=json.dumps(body).encode() if body is not None else None)
        if token == "default":
            token = self.token
        if token:
            req.add_header("Authorization", f"Bearer {token}")
        if body is not None:
            req.add_header("Content-Type", "application/json")
        for k, v in (headers or {}).items():
            req.add_header(k, v)
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                status, hdrs, data = resp.status, dict(resp.headers), resp.read()
        except urllib.error.HTTPError as e:
            status, hdrs, data = e.code, dict(e.headers), e.read()
        if raw:
            return status, hdrs, data
        ctype = hdrs.get("Content-Type", "")
        parsed = json.loads(data) if data and ctype.startswith("application/json") else data.decode()
        return status, parsed

    def seed(self):
        """A connection (through the API), a done review with comments, a running one, a lesson and a run."""
        status, conn = self.call("POST", "/connections", {
            "host_kind": "gitlab", "base_url": "https://gitlab.example.com", "label": "Work",
            "read_token": SECRET_READ, "write_token": SECRET_WRITE, "scope": "all"})
        assert status == 201, conn
        s = self.app.stores
        cr = ChangeRequest(A, "Add rate limits", "bob", "https://gitlab.example.com/acme/api/-/merge_requests/12",
                           "opened", False, "feat", "main", "", "9f2c1ab0aa", True)
        self.host.change_requests[A] = cr
        self.host.review_requests = [cr]
        s.change_requests.upsert(cr, T0)
        s.settings.set("baseline_done:gl-1", "1")
        done = s.reviews.add(Review(None, "auto", ReviewStatus.DONE, {A: "88aa"}, T0, finished_at=T0,
                                    verdict=Verdict.NEEDS_CHANGES, mine_refs=(A,), pid=123,
                                    summary_note_ids=("2",)))
        s.comments.add(StoredComment(None, done, A, "t1", "1", "src/a.py", 3, "retry", "logic", "major", "high",
                                     "finding", "No backoff.", None, T0, "88aa", "https://gitlab.example.com/x#n1"))
        self.running = s.reviews.add(Review(None, "auto", ReviewStatus.RUNNING, {A: "9f2c1ab0aa"}, T0,
                                            mine_refs=(A,), terminal="t42"))
        s.lessons.add(LessonRecord(None, "gl-1", "acme/api", "lessons/gl-1/acme-api.md", "Conventions",
                                   "- rule text (auto, acme/api!12, 2026-11-30)", (1,), T0))
        run = s.runs.start("review", T0)
        s.runs.finish(run, T0, "seen=1 due=0", None)
        log = self.app.config.data_dir / "logs" / f"review-{done}.jsonl"
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "Read the diff."}]}}) + "\n")
        self.host.threads = {A: [Thread("t1", (Note("1", "alice", "1", "No backoff.", T0),))]}
        self.done = done
        return conn

    @staticmethod
    def ref_path(ref=A):
        return urllib.parse.quote(ref.key, safe="")
