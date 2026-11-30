"""The long-running service: review ticks every settings.tick_s (learn ticks every TICK_S), pause on a dead
token, startup recovery, JSON API.

This is trusted code. The review process it starts is not; see the design spec's Security model.
"""
import json
import shutil
import sys
import threading
import time
import traceback
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

from . import config, db, gitlab, learn, lessons, review, runner, select, settings
from .sets import set_key

HOST = "127.0.0.1"
PRUNE_AFTER_S = 86400
LEARN_BUDGET_S = 240  # per learn tick; the rest resumes next tick
MAX_BODY = 64 * 1024
PLACEHOLDER = "mr-review service is running; the dashboard page is not installed yet."
INDEX = Path(__file__).with_name("web") / "index.html"


KeychainError = gitlab.KeychainError
# set by Check GitLab now / Review now: the review loop runs a cycle now instead of waiting out its interval
WAKE = threading.Event()
WRITE_PAUSES = ("write-token", "write-keychain")  # set by record; only new reviews wait on them
# when each loop last started a cycle, when it wakes next, whether a cycle runs now (epoch s); /api/state reads it
SCHEDULE: dict[str, dict] = {}
_SCHEDULE_LOCK = threading.Lock()


def make_client(kind: str, transport=None):
    """A GitLab client whose token is known to be readable; Keychain trouble becomes KeychainError."""
    try:
        gitlab.get_token(kind)
    except gitlab.TokenExpired as exc:
        raise KeychainError(str(exc)) from exc
    except Exception as exc:  # keyring backends raise their own types
        raise KeychainError(f"keychain: {exc!r}") from exc
    return gitlab.Client(transport=transport, kind=kind)


def _stamp(now: float) -> str:
    return datetime.fromtimestamp(now).isoformat()


def _pause(conn, reason: str) -> None:
    db.set_state(conn, "paused_reason", reason)


def _unpause(conn) -> None:
    conn.execute("DELETE FROM state WHERE key='paused_reason'")
    conn.commit()


def _default_probe() -> None:
    make_client("readonly").get("/user")


def _default_write_probe() -> None:
    """What `mr-auto token check` does: GET /user with the write token."""
    make_client("write").get("/user")


def _default_write_keychain_probe() -> None:
    """Read the write token's Keychain item (no GitLab call): KeychainError while it is still refused."""
    make_client("write")


def run_job(conn, name: str, fn, now: float, probe=None, write_probe=None, write_keychain_probe=None) -> None:
    """Run one job and record it in `runs`. A dead token or Keychain pauses; any other error is recorded.

    A `write-token` pause (set by record) only stops new reviews from starting: the job still runs (reap, learn,
    which need only the read-only token), and the pause clears once the write token works again. A
    `write-keychain` pause (record could not read the write token's Keychain item) behaves the same and clears only
    once that item can be read: the read-only probe working says nothing about it. While a write pause is set, a
    read-only token or Keychain failure does not replace it: it is recorded in `runs` as an error.
    """
    probe = probe or _default_probe
    write_probe = write_probe or _default_write_probe
    write_keychain_probe = write_keychain_probe or _default_write_keychain_probe
    rid = conn.execute("INSERT INTO runs(job, started_at) VALUES (?, ?)", (name, _stamp(now))).lastrowid
    conn.commit()

    def finish(result: str, error: str | None = None) -> None:
        conn.execute("UPDATE runs SET finished_at=?, result=?, error=? WHERE id=?",
                     (_stamp(time.time()), result, error, rid))
        conn.commit()

    try:
        reason = db.get_state(conn, "paused_reason")
        if reason in WRITE_PAUSES:
            try:
                (write_probe if reason == "write-token" else write_keychain_probe)()
                _unpause(conn)
            except Exception:  # still dead (or the Keychain refused): stay paused for posting only
                pass
        elif reason:
            probe()
            _unpause(conn)
        out = fn()
    except (gitlab.TokenExpired, KeychainError) as exc:
        if db.get_state(conn, "paused_reason") in WRITE_PAUSES:
            # the write pause and its banner stay until their own probe clears them; this failure is logged here
            finish("error", f"{type(exc).__name__}: {exc}")
        else:
            _pause(conn, "token" if isinstance(exc, gitlab.TokenExpired) else "keychain")
            finish("paused", str(exc))
    except Exception as exc:
        finish("error", f"{type(exc).__name__}: {exc}")
    else:
        finish("ok", json.dumps(out) if out else None)


def startup_recovery(conn, now: float, **reap_kw) -> None:
    """A review left `running` by a restart or reboot: stall it if its process or tab is gone (or it timed out).

    Stalling releases the lock (the lock is the `running` status). A review whose process is still alive keeps running.
    """
    runner.reap(conn, now, **reap_kw)


def prune_workdirs(conn, now: float, work_root: Path | None = None, tmp_root: Path = Path("/tmp")) -> list[Path]:
    """Delete the work/temp dirs of reviews finished > 24 h ago. Only paths built from a review id in the DB."""
    work_root = Path(work_root) if work_root is not None else runner.WORK_ROOT
    removed = []
    rows = conn.execute("SELECT id, finished_at FROM reviews WHERE status NOT IN ('queued','running') "
                        "AND finished_at IS NOT NULL").fetchall()
    for r in rows:
        done = runner._parse(r["finished_at"])
        if done is None or now - done <= PRUNE_AFTER_S:
            continue
        for p in (work_root / str(r["id"]), Path(tmp_root) / f"mrr{r['id']}"):
            if p.is_dir() and not p.is_symlink():
                shutil.rmtree(p, ignore_errors=True)
                removed.append(p)
    return removed


def _job_conn():
    return db.connect()


def review_job(conn, client, now: float) -> dict:
    """The review tick; its result (due, started, blocked) is kept for the dashboard."""
    out = review.tick(conn, client, now, runner=runner, dry_run=False)
    db.set_state(conn, "last_review_tick", json.dumps(out))
    return out


def _run(name: str, fn, now: float, connect, probe, client_factory) -> None:
    conn = connect()
    try:
        run_job(conn, name, lambda: fn(conn, client_factory("readonly"), now), now, probe=probe)
    finally:
        conn.close()


def review_cycle(now: float | None = None, connect=_job_conn, probe=None, client_factory=make_client) -> None:
    """The review tick (reap, poll, start at most one review), then prune old work dirs."""
    now = time.time() if now is None else now
    _run("review", review_job, now, connect, probe, client_factory)
    conn = connect()
    try:
        prune_workdirs(conn, now)
    except Exception:
        _log("prune failed")
    finally:
        conn.close()


def learn_cycle(now: float | None = None, connect=_job_conn, probe=None, client_factory=make_client) -> None:
    """The learn tick, cut at LEARN_BUDGET_S: classifying many replies must not delay the next tick for long."""
    now = time.time() if now is None else now
    _run("learn", lambda c, cl, n: learn.tick(c, cl, n, budget_s=LEARN_BUDGET_S), now, connect, probe,
         client_factory)


def run_cycle(now: float | None = None, connect=_job_conn, probe=None, client_factory=make_client) -> None:
    """One review cycle then one learn cycle, each on its own connection (the service runs them on two threads)."""
    now = time.time() if now is None else now
    review_cycle(now, connect, probe, client_factory)
    learn_cycle(now, connect, probe, client_factory)


def _log(what: str) -> None:
    print(f"{datetime.now().isoformat()} {what}\n{traceback.format_exc()}", file=sys.stderr, flush=True)


def _recover() -> None:
    conn = db.connect()
    try:
        startup_recovery(conn, time.time())
    finally:
        conn.close()


def schedule_of(name: str) -> dict:
    """A copy of one loop's schedule; nulls while that loop has not run in this process."""
    with _SCHEDULE_LOCK:
        return dict(SCHEDULE.get(name) or {"last_started_at": None, "next_at": None, "running": False})


def _mark(name, **kw) -> None:
    if name is None:
        return
    with _SCHEDULE_LOCK:
        SCHEDULE[name] = {**(SCHEDULE.get(name) or {}), **kw}


def _interval(interval) -> float:
    """`interval` is seconds or a function returning them (read before every wait, so a new setting applies)."""
    if not callable(interval):
        return interval
    try:
        return interval()
    except Exception:
        _log("reading the interval failed")
        return config.TICK_S


def _loop(stop: threading.Event, interval, cycle, before=None, wake=None, name: str | None = None) -> None:
    """Run `cycle`, then wait `interval` s, until `stop` is set. With `wake` the wait is `wake.wait(interval)`:
    setting `wake` ends the wait early, and setting it while a cycle runs makes the next wait return at once.
    `wake` is cleared after each wait, before the next cycle. `stop` does not end a wait on `wake`: a caller that
    sets `stop` must set `wake` too (serve does). `interval` may be a function, called before each wait. With
    `name`, the loop records its schedule in SCHEDULE: a wake ends the wait and the next cycle records its start."""
    if before is not None:
        try:
            before()
        except Exception:
            _log("startup recovery failed")
    while not stop.is_set():
        _mark(name, last_started_at=time.time(), next_at=None, running=True)
        try:
            cycle()
        except Exception:
            _log("tick failed")
        wait = _interval(interval)
        _mark(name, next_at=time.time() + wait, running=False)
        if wake is None:
            stop.wait(wait)
        else:
            wake.wait(wait)
            wake.clear()


def review_interval() -> float:
    """The saved "Check GitLab every" (settings.tick_s), read from the DB before each wait of the review loop."""
    conn = db.connect()
    try:
        return settings.tick_s(conn)
    finally:
        conn.close()


def start_loops(stop: threading.Event, interval: float, review=None, learn_=None, recover=None, wake=None,
                review_interval=None) -> list:
    """Two threads: review (+ startup recovery, reap, prune) and learn. A slow learn tick (one claude call per
    reply) never delays reaping a stalled review or starting the next one. `wake` (default WAKE) wakes the review
    loop only. The review loop waits `review_interval` (seconds or a function, default `interval`); the learn
    loop always waits `interval`."""
    wake = WAKE if wake is None else wake
    review_every = interval if review_interval is None else review_interval
    threads = [
        threading.Thread(target=_loop, args=(stop, review_every, review or review_cycle, recover or _recover, wake),
                         kwargs={"name": "review"}, daemon=True, name="review-loop"),
        threading.Thread(target=_loop, args=(stop, interval, learn_ or learn_cycle), kwargs={"name": "learn"},
                         daemon=True, name="learn-loop"),
    ]
    for t in threads:
        t.start()
    return threads


# ---- HTTP API -------------------------------------------------------------------------------------------------

def _rows(conn, sql, args=()):
    return [dict(r) for r in conn.execute(sql, args).fetchall()]


STATUS_LABELS = {"reviewed": "reviewed at head", "due": "due", "settle": "waiting (settle)",
                 "running": "review running", "failed": "failed at head", "baseline": "baseline (not reviewed)",
                 "requested": "review requested"}


def _my_status(st, requested: bool) -> str:
    """The dashboard label of a set_status result. A set counted as reviewed only through the go-live baseline is
    "baseline (not reviewed)": Review now can still start it. A standing Review now request shows as "review
    requested" while nothing has answered it yet (not running, not reviewed)."""
    if st is None:
        return "unknown"
    status, detail = st
    if status == "reviewed" and detail == "baseline":
        status = "baseline"
    if requested and status not in ("running", "reviewed"):
        status = "requested"
    return STATUS_LABELS.get(status, status)


def _newest_seen(members) -> float | None:
    """When the newest head of a set was first seen: the set settles SETTLE_S after it (select.set_status waits
    for every member). None when a member's head has no time yet (it counts as just seen until it gets one)."""
    seen = [m["head_seen_at"] for m in members]
    if any(v is None for v in seen):
        return None
    try:
        return max(float(v) for v in seen)
    except ValueError:
        return None


def my_mrs(conn, now: float) -> list[dict]:
    """Open MRs the user reviews, each with the status of its set (select.set_status), and the settle window:
    head_seen_at (epoch, the set's newest head; see _newest_seen) and settle_s (the effective window)."""
    rows = select.open_rows(conn)
    set_of = {ref: refs for refs in select.groups(rows) for ref in refs}
    row_of = {select.ref_of(r): r for r in rows}
    forced = select.forced_refs(conn)
    settle = settings.settle_s(conn)
    out = []
    for r in sorted(rows, key=lambda r: (r["project"], r["iid"])):
        if not r["is_mine_reviewer"]:
            continue
        ref = select.ref_of(r)
        st = select.set_status(conn, set_of[ref], now)
        out.append({"ref": ref, "project": r["project"], "iid": r["iid"], "title": r["title"],
                    "author": r["author"], "web_url": r["web_url"], "head": (r["head_sha"] or "")[:8],
                    "status": _my_status(st, ref in forced), "requested": ref in forced,
                    "head_seen_at": _newest_seen([row_of[x] for x in set_of[ref]]), "settle_s": settle})
    return out


def _reviews(conn) -> list[dict]:
    """The latest reviews, each with `titles`: {ref: the MR's title, or None when the service has no row for it}."""
    out = _rows(conn, "SELECT * FROM reviews ORDER BY id DESC LIMIT 100")
    title_of = {}
    for r in out:
        try:
            heads = json.loads(r["heads_json"] or "{}")
        except ValueError:
            heads = {}
        r["titles"] = {}
        for ref in (heads if isinstance(heads, dict) else {}):
            if ref not in title_of:
                project, _, iid = str(ref).rpartition("!")
                row = conn.execute("SELECT title FROM mrs WHERE project=? AND iid=?",
                                   (project, int(iid))).fetchone() if iid.isdigit() else None
                title_of[ref] = row["title"] if row else None
            r["titles"][ref] = title_of[ref]
    return out


def api_state(conn, now: float | None = None) -> dict:
    now = time.time() if now is None else now
    last = {}
    for job in ("review", "learn"):
        r = conn.execute("SELECT started_at, finished_at, result, error FROM runs WHERE job=? "
                         "ORDER BY id DESC LIMIT 1", (job,)).fetchone()
        last[job] = dict(r) if r else None
    try:
        last_tick = json.loads(db.get_state(conn, "last_review_tick") or "null")
    except ValueError:
        last_tick = None
    return {
        "paused_reason": db.get_state(conn, "paused_reason"),
        "last_review_tick": last_tick,
        "last_runs": last,
        "queue": _rows(conn, "SELECT * FROM reviews WHERE status IN ('queued','running') ORDER BY id"),
        "my_mrs": my_mrs(conn, now),
        "reviews": _reviews(conn),
        "comments": _rows(conn, "SELECT * FROM comments ORDER BY id DESC LIMIT 500"),
        "lessons": _rows(conn, "SELECT * FROM lessons ORDER BY id DESC LIMIT 200"),
        "schedule": {"tick_s": settings.tick_s(conn), "settle_s": settings.settle_s(conn),
                     "review_timeout_s": config.REVIEW_TIMEOUT_S,  # the dashboard's dead-loop limit
                     "review": schedule_of("review"), "learn": schedule_of("learn")},
        "rule_stats": _rows(
            conn,
            "SELECT rule, project, "
            "SUM(outcome='accepted') AS accepted, SUM(outcome='rejected') AS rejected, "
            "SUM(outcome='answered') AS answered, SUM(outcome='ignored') AS ignored, SUM(outcome='open') AS open "
            "FROM comments WHERE rule IS NOT NULL GROUP BY rule, project ORDER BY rule, project"),
    }


def _latest_review_for(conn, ref: str):
    for r in conn.execute("SELECT * FROM reviews WHERE kind IN ('auto','manual') ORDER BY id DESC").fetchall():
        try:
            heads = json.loads(r["heads_json"] or "{}")
        except ValueError:
            continue
        if isinstance(heads, dict) and ref in heads:
            return r
    return None


def _int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def api_retry(conn, body: dict):
    """Re-open a failed or stalled review's set at its heads, within the Retry rules (select.retry_refusal)."""
    if not _int(body.get("review_id")):
        return 400, {"error": "review_id (int) required"}
    r = conn.execute("SELECT * FROM reviews WHERE id=?", (body["review_id"],)).fetchone()
    if r is None:
        return 404, {"error": "no such review"}
    why = select.retry_refusal(conn, r)
    if why is not None:
        return 409, {"error": why}
    heads = json.loads(r["heads_json"])
    # a failed/stalled review blocks its set at these heads (select.failed_at_heads) until this is set
    conn.execute("UPDATE reviews SET retry_requested_at=? WHERE id=?", (datetime.now().isoformat(), r["id"]))
    conn.execute("UPDATE sets SET last_reviewed_heads_json='{}' WHERE id=?", (r["set_id"],))
    for ref in heads:
        project, _, iid = str(ref).rpartition("!")
        if iid.isdigit():
            conn.execute("UPDATE mrs SET last_reviewed_head=NULL WHERE project=? AND iid=?", (project, int(iid)))
    conn.commit()
    return 200, {"ok": True}


def api_settings(conn, body: dict, wake: threading.Event):
    """Save "Check GitLab every" (tick_s) and "Wait after the last push" (settle_s), both required, each one of the
    exact choices. Only when a value changed does it wake the review loop: it checks now and then waits the new
    interval, and a shorter settle window can make a set due at once."""
    tick, settle = body.get("tick_s"), body.get("settle_s")
    why = settings.refusal(tick, settle)
    if why is not None:
        return 400, {"error": why}
    changed = (tick, settle) != (settings.tick_s(conn), settings.settle_s(conn))
    settings.save(conn, tick, settle)
    if changed:
        wake.set()
    return 200, {"ok": True, "tick_s": tick, "settle_s": settle, "changed": changed}


def api_check_now(wake: threading.Event):
    """Check GitLab now: the review loop runs a cycle now (poll, reap, maybe start one review)."""
    wake.set()
    return 202, {"ok": True}


def api_review_now(conn, body: dict, wake: threading.Event, now: float | None = None):
    """Review now: ask the review tick to start this MR's set at once, without the settle window, as a Retry of a
    failed review at its heads where Retry would allow one. The tick re-checks all of it (and the hand-review and
    record guards still apply); this refuses what it would refuse anyway."""
    now = time.time() if now is None else now
    project, iid = body.get("project"), body.get("iid")
    if not isinstance(project, str) or not _int(iid):
        return 400, {"error": "project (string) and iid (int) required"}
    row = conn.execute("SELECT * FROM mrs WHERE project=? AND iid=?", (project, iid)).fetchone()
    if row is None or row["state"] != "opened":
        return 404, {"error": "not an open MR the service knows (try Check GitLab now)"}
    if not row["is_mine_reviewer"]:
        return 409, {"error": "not one of your reviewer MRs"}
    ref = select.ref_of(row)
    refs = next(g for g in select.groups(select.open_rows(conn)) if ref in g)
    status, why = select.set_status(conn, refs, now, forced=True)
    if status == "reviewed":
        return 409, {"error": "already reviewed at this head"}
    if status == "running":
        return 409, {"error": "a review of this MR is running"}
    if status == "failed":
        return 409, {"error": why}
    select.request_force(conn, ref, row["head_sha"], now)
    wake.set()
    try:
        blocked = (json.loads(db.get_state(conn, "last_review_tick") or "null") or {}).get("blocked") or []
    except (ValueError, AttributeError):
        blocked = []
    if set_key(refs) in blocked:  # the last tick could not finish expanding this set: it starts once it can
        return 202, {"ok": True, "status": "queued: waiting for GitLab"}
    if conn.execute("SELECT 1 FROM reviews WHERE status='running'").fetchone():
        return 202, {"ok": True, "status": "queued: another review is running"}
    return 202, {"ok": True, "status": "starting"}


def api_approve(conn, client_factory, body: dict):
    project, iid = body.get("project"), body.get("iid")
    if not isinstance(project, str) or not _int(iid):
        return 400, {"error": "project (string) and iid (int) required"}
    rv = _latest_review_for(conn, f"{project}!{iid}")
    if rv is None or rv["status"] != "done":
        return 409, {"error": "the latest review of this MR is not done"}
    bad = conn.execute("SELECT 1 FROM comments WHERE review_id=? AND project=? AND iid=? "
                       "AND severity IN ('blocker','major') AND posted_at IS NOT NULL",
                       (rv["id"], project, iid)).fetchone()
    if bad:
        return 409, {"error": "a blocker or major comment was posted on this review"}
    try:
        client = client_factory("write")
        client.approve(project, iid)
    except (KeychainError, gitlab.TokenExpired) as exc:
        return 503, {"error": f"write token unavailable: {exc}"}
    except gitlab.GitLabError as exc:
        return 502, {"error": str(exc)}
    return 200, {"ok": True}


def api_undo(conn, body: dict):
    if not _int(body.get("lesson_id")):
        return 400, {"error": "lesson_id (int) required"}
    ok = lessons.undo(conn, body["lesson_id"])
    return (200, {"ok": True}) if ok else (409, {"error": "nothing to undo"})


def api_focus(conn, body: dict, herdr=None):
    herdr = herdr or runner._run_herdr
    if not _int(body.get("review_id")):
        return 400, {"error": "review_id (int) required"}
    r = conn.execute("SELECT herdr_tab FROM reviews WHERE id=?", (body["review_id"],)).fetchone()
    if r is None or not r["herdr_tab"]:
        return 404, {"error": "no tab (headless review)"}
    rc, _ = herdr(["tab", "focus", r["herdr_tab"]])
    return (200, {"ok": True}) if rc == 0 else (502, {"error": "herdr could not focus the tab"})


def version() -> str:
    root = Path(__file__).parent
    files = [*root.glob("*.py"), *(root / "web").glob("*")]
    return str(max((p.stat().st_mtime for p in files if p.is_file()), default=0))


def dispatch(method, path, headers, raw, connect=_job_conn, client_factory=make_client, herdr=None,
             port: int = config.PORT, wake=None):
    """-> (status, content_type, body bytes). One sqlite connection per request."""
    path = urlparse(path).path
    wake = WAKE if wake is None else wake

    def js(status, obj):
        return status, "application/json", json.dumps(obj).encode()

    # DNS rebinding: a page from another origin that resolves to 127.0.0.1 still sends its own Host
    if headers.get("Host") not in (f"127.0.0.1:{port}", f"localhost:{port}"):
        return js(403, {"error": "bad Host header"})

    if method == "GET":
        if path == "/":
            html = INDEX.read_text(encoding="utf-8") if INDEX.exists() else PLACEHOLDER
            return 200, "text/html; charset=utf-8", html.encode()
        if path == "/version":
            return js(200, {"version": version()})
        if path == "/api/state":
            conn = connect()
            try:
                return js(200, api_state(conn))
            finally:
                conn.close()
        if path.startswith("/api/"):
            return js(405, {"error": "use POST"})
        return js(404, {"error": "not found"})
    if method != "POST":
        return js(405, {"error": "method not allowed"})
    routes = {"/api/retry", "/api/approve", "/api/undo", "/api/focus", "/api/check-now", "/api/review-now",
              "/api/settings"}
    if path not in routes:
        return js(404, {"error": "not found"})
    if headers.get("X-MR-Review") != "1":
        return js(403, {"error": "missing X-MR-Review header"})
    try:
        body = json.loads(raw or b"{}")
        if not isinstance(body, dict):
            raise ValueError
    except ValueError:
        return js(400, {"error": "body must be a JSON object"})
    if path == "/api/check-now":
        return js(*api_check_now(wake))
    conn = connect()
    try:
        if path == "/api/retry":
            return js(*api_retry(conn, body))
        if path == "/api/approve":
            return js(*api_approve(conn, client_factory, body))
        if path == "/api/undo":
            return js(*api_undo(conn, body))
        if path == "/api/review-now":
            return js(*api_review_now(conn, body, wake))
        if path == "/api/settings":
            return js(*api_settings(conn, body, wake))
        return js(*api_focus(conn, body, herdr))
    finally:
        conn.close()


class Handler(BaseHTTPRequestHandler):
    def _go(self, method):
        try:
            try:
                n = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                n = -1
            if n < 0:
                status, ctype, data = 400, "application/json", b'{"error": "bad Content-Length"}'
            elif n > MAX_BODY:
                status, ctype, data = 413, "application/json", b'{"error": "body too large"}'
            else:
                status, ctype, data = dispatch(method, self.path, self.headers, self.rfile.read(n) if n else b"",
                                               port=self.server.server_address[1])
        except Exception:
            _log("request failed")
            status, ctype, data = 500, "application/json", b'{"error": "internal"}'
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        self._go("GET")

    def do_POST(self):
        self._go("POST")

    def log_message(self, *a):
        pass


def make_server(port: int = config.PORT) -> ThreadingHTTPServer:
    return ThreadingHTTPServer((HOST, port), Handler)


def serve(port: int = config.PORT) -> None:
    server = make_server(port)
    stop = threading.Event()
    start_loops(stop, config.TICK_S, review_interval=review_interval)
    try:
        server.serve_forever()
    finally:
        stop.set()
        WAKE.set()  # the review loop waits on it, not on stop
        server.server_close()
