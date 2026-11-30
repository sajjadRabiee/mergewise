import json
import sqlite3
import threading

import pytest

from mergewise.legacy import config, db, select, service, settings

LOCAL = {"Host": "127.0.0.1:8766", "X-MR-Review": "1"}


@pytest.fixture
def conn(tmp_path):
    c = db.connect(tmp_path / "t.sqlite")
    yield c
    c.close()


@pytest.fixture
def connect(tmp_path):
    return lambda: db.connect(tmp_path / "t.sqlite")


def post(connect, body, headers=LOCAL, wake=None):
    wake = wake if wake is not None else threading.Event()
    raw = body if isinstance(body, bytes) else json.dumps(body).encode()
    s, _, out = service.dispatch("POST", "/api/settings", headers, raw, connect=connect, wake=wake)
    return s, json.loads(out), wake


def test_defaults_when_unset(conn):
    assert settings.tick_s(conn) == config.TICK_S == 300
    assert settings.settle_s(conn) == config.SETTLE_S == 600


def test_a_stored_value_outside_the_choices_falls_back_to_the_default(conn):
    db.set_state(conn, "setting:tick_s", "7")
    db.set_state(conn, "setting:settle_s", "soon")
    assert settings.tick_s(conn) == 300 and settings.settle_s(conn) == 600


def test_allowed_values_are_exactly_the_brief():
    assert settings.TICK_CHOICES_S == (60, 120, 300, 600, 900, 1800)
    assert settings.SETTLE_CHOICES_S == (0, 120, 300, 600, 1200)


@pytest.mark.parametrize("body", [
    {}, {"tick_s": 60}, {"settle_s": 0}, {"tick_s": 61, "settle_s": 0}, {"tick_s": 60, "settle_s": 1},
    {"tick_s": "60", "settle_s": 0}, {"tick_s": 60.0, "settle_s": 0}, {"tick_s": True, "settle_s": 0},
    {"tick_s": 60, "settle_s": None}, {"tick_s": 0, "settle_s": 0},
])
def test_settings_validation(connect, conn, body):
    s, out, wake = post(connect, body)
    assert s == 400 and "error" in out and not wake.is_set()
    assert db.get_state(conn, "setting:tick_s") is None and db.get_state(conn, "setting:settle_s") is None


def test_settings_need_the_header_and_a_local_host(connect):
    assert post(connect, {"tick_s": 60, "settle_s": 0}, headers={"Host": "127.0.0.1:8766"})[0] == 403
    assert post(connect, {"tick_s": 60, "settle_s": 0}, headers={**LOCAL, "Host": "evil:8766"})[0] == 403
    assert service.dispatch("GET", "/api/settings", LOCAL, b"", connect=connect)[0] == 405


def test_settings_persist_wake_the_loop_and_show_in_state(connect, conn):
    s, out, wake = post(connect, {"tick_s": 120, "settle_s": 1200})
    assert s == 200 and out == {"ok": True, "tick_s": 120, "settle_s": 1200, "changed": True} and wake.is_set()
    assert db.get_state(conn, "setting:tick_s") == "120" and db.get_state(conn, "setting:settle_s") == "1200"
    assert settings.tick_s(conn) == 120 and settings.settle_s(conn) == 1200
    sched = service.api_state(conn)["schedule"]
    assert sched["tick_s"] == 120 and sched["settle_s"] == 1200


def mine(conn, iid, seen):
    conn.execute("INSERT INTO mrs(project, iid, title, state, source_branch, head_sha, head_seen_at, is_mine_reviewer)"
                 " VALUES ('p/x', ?, 't', 'opened', ?, 'H1', ?, 1)", (iid, f"b{iid}", seen))
    conn.commit()
    return f"p/x!{iid}"


def test_settle_uses_the_setting(conn):
    now = 10_000.0
    ref = mine(conn, 1, now - 200)
    assert select.set_status(conn, [ref], now) == ("settle", None)  # default 600 s
    settings.save(conn, 300, 120)
    assert select.set_status(conn, [ref], now) == ("due", None)
    assert select.due_sets(conn, [[ref]], now) == [ref]
    settings.save(conn, 300, 0)
    assert select.set_status(conn, [mine(conn, 2, now)], now) == ("due", None)
    (m1, _) = service.my_mrs(conn, now)
    assert m1["settle_s"] == 0


def test_the_review_loop_reads_its_interval_before_each_wait():
    stop, waits, interval = threading.Event(), [], [300]

    class Wake:
        def wait(self, timeout=None):
            waits.append(timeout)
            interval[0] = 60  # the setting changes while the loop sleeps (api_settings also wakes it)
            if len(waits) == 2:
                stop.set()
            return False

        def clear(self):
            pass

    service._loop(stop, lambda: interval[0], lambda: None, wake=Wake())
    assert waits == [300, 60]


def test_the_loop_records_its_schedule(monkeypatch):
    stop, seen = threading.Event(), []
    clock = iter([1000.0, 1007.5])
    monkeypatch.setattr(service.time, "time", lambda: next(clock))

    class Wake:
        def wait(self, timeout=None):
            seen.append(dict(service.schedule_of("review")))
            stop.set()
            return False

        def clear(self):
            pass

    def cycle():
        seen.append(dict(service.schedule_of("review")))

    service._loop(stop, 300, cycle, wake=Wake(), name="review")
    assert seen == [{"last_started_at": 1000.0, "next_at": None, "running": True},
                    {"last_started_at": 1000.0, "next_at": 1307.5, "running": False}]


def test_state_schedule_shape(conn, monkeypatch):
    monkeypatch.setattr(service, "SCHEDULE", {"review": {"last_started_at": 1.0, "next_at": 301.0, "running": False}})
    sched = service.api_state(conn)["schedule"]
    assert sched == {"tick_s": 300, "settle_s": 600, "review_timeout_s": config.REVIEW_TIMEOUT_S,
                     "review": {"last_started_at": 1.0, "next_at": 301.0, "running": False},
                     "learn": {"last_started_at": None, "next_at": None, "running": False}}


def test_serve_gives_the_review_loop_the_setting_and_learn_the_default(monkeypatch):
    got = {}
    monkeypatch.setattr(service, "start_loops", lambda stop, interval, **kw: got.update(interval=interval, **kw))

    class Server:
        def serve_forever(self):
            raise KeyboardInterrupt

        def server_close(self):
            pass

    monkeypatch.setattr(service, "make_server", lambda port: Server())
    monkeypatch.setattr(service, "WAKE", threading.Event())  # serve sets it on the way out
    with pytest.raises(KeyboardInterrupt):
        service.serve()
    assert got["interval"] == config.TICK_S and got["review_interval"] is service.review_interval


def test_saving_the_same_values_does_not_wake_the_loop(connect, conn):
    s, out, wake = post(connect, {"tick_s": 300, "settle_s": 600})  # the defaults, nothing saved yet
    assert s == 200 and out["changed"] is False and not wake.is_set()
    s, out, wake = post(connect, {"tick_s": 300, "settle_s": 120})
    assert out["changed"] is True and wake.is_set()
    s, out, wake = post(connect, {"tick_s": 300, "settle_s": 120})
    assert out["changed"] is False and not wake.is_set()
    assert settings.settle_s(conn) == 120


def test_save_writes_both_keys_in_one_transaction(conn):
    conn.execute("CREATE TRIGGER no_settle BEFORE INSERT ON state WHEN NEW.key = 'setting:settle_s' "
                 "BEGIN SELECT RAISE(ABORT, 'refused'); END")
    conn.commit()
    with pytest.raises(sqlite3.IntegrityError):
        settings.save(conn, 120, 300)
    assert db.get_state(conn, "setting:tick_s") is None  # the first write was rolled back with the second
    assert not conn.in_transaction
