from mergewise.legacy import db

TABLES = {"mrs", "sets", "reviews", "comments", "events", "lessons", "runs", "state"}


def test_connect_creates_all_tables(tmp_path):
    c = db.connect(tmp_path / "t.sqlite")
    names = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert TABLES <= names


def test_connect_is_idempotent(tmp_path):
    p = tmp_path / "t.sqlite"
    c1 = db.connect(p)
    c1.execute("INSERT INTO mrs(project, iid, title) VALUES ('g/p', 7, 'x')")
    c1.commit()
    c2 = db.connect(p)
    row = c2.execute("SELECT title FROM mrs WHERE project='g/p' AND iid=7").fetchone()
    assert row["title"] == "x"


def test_connection_settings(tmp_path):
    c = db.connect(tmp_path / "t.sqlite")
    assert c.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
    assert c.execute("PRAGMA journal_mode").fetchone()[0] == "wal"


def test_state_roundtrip(tmp_path):
    c = db.connect(tmp_path / "t.sqlite")
    assert db.get_state(c, "paused_reason") is None
    db.set_state(c, "paused_reason", "token")
    assert db.get_state(c, "paused_reason") == "token"
    db.set_state(c, "paused_reason", "other")
    assert db.get_state(c, "paused_reason") == "other"


def test_config_reads_mergewise_home(tmp_path, monkeypatch):
    import importlib
    import os
    from mergewise.legacy import config
    (tmp_path / "config.toml").write_text("user_id = 7\n")
    monkeypatch.setenv("MERGEWISE_HOME", str(tmp_path))
    importlib.reload(config)
    try:
        assert config.USER_ID == 7
        assert config.DB_PATH == tmp_path / "data/legacy.sqlite"
        assert config.RESULTS_DIR == tmp_path / "data/results"
    finally:
        monkeypatch.setenv("MERGEWISE_HOME", os.environ["MERGEWISE_TEST_SESSION_HOME"])
        importlib.reload(config)
