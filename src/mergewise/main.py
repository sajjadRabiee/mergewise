"""Composition root: config → adapters → use cases → the HTTP service and its loops."""
import logging
import signal
import threading
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

from mergewise import config as config_mod
from mergewise.adapters.agents.claude_code.agent import ClaudeCodeAgent
from mergewise.adapters.hosts import registry
from mergewise.adapters.http_api.server import make_server
from mergewise.adapters.http_api.sse import EventBus
from mergewise.adapters.memory.files import MemoryDir
from mergewise.adapters.secrets.chain import ChainSecretStore
from mergewise.adapters.secrets.env_store import EnvSecretStore
from mergewise.adapters.secrets.keyring_store import KeyringSecretStore
from mergewise.adapters.storage.sqlite.db import open_db
from mergewise.adapters.storage.sqlite.repos import SqliteStores
from mergewise.application.lessons import Lessons
from mergewise.application.use_cases.learn_from_replies import LearnFromReplies
from mergewise.application.use_cases.manage_connections import ManageConnections
from mergewise.application.use_cases.poll_review_requests import PollReviewRequests
from mergewise.application.use_cases.record_review import RecordReview
from mergewise.application.use_cases.run_review import RunReview
from mergewise.application.use_cases.service_settings import ServiceSettings
from mergewise.application.use_cases.watch_repos import WatchRepos

log = logging.getLogger("mergewise.service")
LEARN_INTERVAL_S = 1800


class SystemClock:
    def now(self) -> datetime:
        return datetime.now(UTC)


class Service:
    """The review loop (every tick_s, or at once on wake) and the learn loop."""

    def __init__(self, app: "App"):
        self.app = app
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._threads: list[threading.Thread] = []
        self.next_tick_at: datetime | None = None

    def wake(self) -> None:
        self._wake.set()

    def start(self) -> None:
        for name, target in (("review-loop", self._review_loop), ("learn-loop", self._learn_loop)):
            t = threading.Thread(target=target, name=name, daemon=True)
            t.start()
            self._threads.append(t)

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        for t in self._threads:
            t.join(timeout=5)

    def _review_loop(self) -> None:
        while not self._stop.is_set():
            self.review_cycle()
            interval = self.app.settings.tick_s()
            self.next_tick_at = self.app.clock.now() + timedelta(seconds=interval)
            self._wake.wait(interval)
            self._wake.clear()

    def _learn_loop(self) -> None:
        while not self._stop.wait(LEARN_INTERVAL_S):
            self.learn_cycle()

    def review_cycle(self) -> None:
        app = self.app
        with self._lock:
            run = app.stores.runs.start("review", app.clock.now())
            result, error = None, None
            try:
                finished = app.run_review.check()
                if finished is not None:
                    try:
                        report = app.record.record(finished.review.id, finished.result)
                    except Exception as exc:
                        self._fail_unrecorded(finished.review.id, exc)
                        raise
                    review = app.stores.reviews.get(finished.review.id)
                    app.bus.publish("review-finished", {"review_id": report.review_id, "status": str(review.status),
                                                        "verdict": str(review.verdict) if review.verdict else None})
                if app.settings.paused():
                    result = "paused"
                else:
                    tick = app.poll.poll()
                    result = f"seen={tick.seen} due={len(tick.due)}" + (f" started={tick.started}" if tick.started
                                                                        else "")
                    if tick.errors:
                        error = "; ".join(f"{k}: {v}" for k, v in sorted(tick.errors.items()))
                    if tick.started:
                        active = app.stores.reviews.active()
                        app.bus.publish("review-started", {"review_id": active.id if active else None,
                                                           "refs": tick.started.split("+")})
                    app.bus.publish("tick", {"at": app.clock.now().isoformat(), "seen": tick.seen,
                                             "due": len(tick.due)})
            except Exception as exc:  # noqa: BLE001 - the loop must survive any one cycle
                error = f"{type(exc).__name__}: {str(exc)[:200]}"
                log.error("review cycle failed: %s", error)
            app.stores.runs.finish(run, app.clock.now(), result, error)
            app.bus.publish("state-changed")

    def _fail_unrecorded(self, review_id: int, exc: Exception) -> None:
        """record raised before posting started: fail the review so the next one can run (never re-posted)."""
        from dataclasses import replace

        from mergewise.domain.review import ReviewStatus

        review = self.app.stores.reviews.get(review_id)
        if review is not None and review.status == ReviewStatus.RUNNING and review.posted_at is None:
            self.app.stores.reviews.update(replace(review, status=ReviewStatus.FAILED,
                                                   error=f"record-error: {type(exc).__name__}",
                                                   finished_at=self.app.clock.now()))

    def learn_cycle(self) -> None:
        app = self.app
        with self._lock:
            run = app.stores.runs.start("learn", app.clock.now())
            result, error = None, None
            try:
                r = app.learn.learn()
                result = f"checked={r.checked} finalised={r.finalised} replies={r.replies} lessons={r.lessons}"
                if r.connection_errors or r.errors:
                    error = "; ".join([f"{k}: {v}" for k, v in sorted(r.connection_errors.items())]
                                      + ([f"{r.errors} retried later"] if r.errors else []))
            except Exception as exc:  # noqa: BLE001
                error = f"{type(exc).__name__}: {str(exc)[:200]}"
                log.error("learn cycle failed: %s", error)
            app.stores.runs.finish(run, app.clock.now(), result, error)
            app.bus.publish("state-changed")


@dataclass
class App:
    config: config_mod.Config
    port: int
    stores: SqliteStores
    secrets: object
    clock: object
    api_token: str
    bus: EventBus
    settings: ServiceSettings
    connections: ManageConnections
    watch: WatchRepos
    poll: PollReviewRequests
    run_review: RunReview
    record: RecordReview
    lessons: Lessons
    learn: LearnFromReplies
    closing: threading.Event = field(default_factory=threading.Event)
    service: Service = None

    def make_server(self):
        return make_server(self, self.port)

    def close(self) -> None:
        self.closing.set()
        self.stores.db.close()


def _private_dirs(cfg: config_mod.Config) -> None:
    """The data dir holds clones, logs and the database: readable by this user only."""
    for d in (Path(cfg.data_dir), Path(cfg.data_dir) / "logs"):
        d.mkdir(parents=True, exist_ok=True)
        d.chmod(0o700)


def _logging(cfg: config_mod.Config) -> None:
    logs = Path(cfg.data_dir) / "logs"
    log_file = logs / "service.log"
    log_file.touch(mode=0o600, exist_ok=True)
    log_file.chmod(0o600)
    handler = logging.FileHandler(log_file, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
    root = logging.getLogger("mergewise")
    if not any(getattr(h, "baseFilename", None) == handler.baseFilename for h in root.handlers):
        root.addHandler(handler)
    root.setLevel(logging.INFO)


def build_app(cfg: config_mod.Config, *, hosts=None, agent=None, secrets=None, clock=None,
              port: int | None = None) -> App:
    _private_dirs(cfg)
    _logging(cfg)
    data = Path(cfg.data_dir)
    stores = SqliteStores(open_db(data / "mergewise.sqlite"))
    (data / "mergewise.sqlite").chmod(0o600)
    secrets = secrets or ChainSecretStore([KeyringSecretStore(), EnvSecretStore()])
    clock = clock or SystemClock()
    hosts = hosts or (lambda connection, token: registry.build_host(connection, token))
    agent = agent or ClaudeCodeAgent(memory_dir=data / "memory", log_dir=data / "logs", herdr=cfg.herdr)
    settings = ServiceSettings(stores.settings, cfg.tick_s, cfg.settle_s, cfg.review_timeout_s)

    def display_ref(ref):
        c = stores.connections.get(ref.connection_id)
        try:
            return registry.display_ref(ref, c.host_kind if c else "gitlab")
        except ValueError:
            return ref.key

    lessons = Lessons(stores, MemoryDir(data / "memory"), display_ref, clock)
    run_review = RunReview(stores, secrets, agent, clock, work_root=data / "work", extensions=list(cfg.extensions),
                           review_timeout_s=lambda: settings.review_timeout_s, demoted_rules=lessons.demoted_rules)
    app = App(
        config=cfg, port=cfg.port if port is None else port, stores=stores, secrets=secrets, clock=clock,
        api_token=config_mod.ensure_api_token(cfg), bus=EventBus(), settings=settings,
        connections=ManageConnections(stores.connections, secrets, hosts, clock, stores.settings),
        watch=WatchRepos(stores.connections, secrets, hosts),
        poll=PollReviewRequests(stores, secrets, hosts, clock, settle_s=settings.settle_s,
                                ticket_key_regex=cfg.ticket_key_regex, starter=run_review.start),
        run_review=run_review, record=RecordReview(stores, secrets, hosts, clock), lessons=lessons,
        learn=LearnFromReplies(stores, secrets, hosts, agent, clock, lessons))
    app.service = Service(app)
    return app


def serve(cfg: config_mod.Config | None = None) -> None:
    """`mergewise serve`: the service in the foreground until interrupted."""
    cfg = cfg or config_mod.load()
    app = build_app(cfg)
    server = app.make_server()
    app.service.start()
    stop = threading.Event()

    def _stop(*_):
        stop.set()
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _stop)
    print(f"mergewise on http://127.0.0.1:{server.server_address[1]}/api/v1", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        app.service.stop()
        server.server_close()
        app.close()
