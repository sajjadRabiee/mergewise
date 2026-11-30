import sqlite3
from pathlib import Path

from . import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS mrs (
  project TEXT NOT NULL,
  iid INTEGER NOT NULL,
  title TEXT,
  author TEXT,
  web_url TEXT,
  state TEXT,
  source_branch TEXT,
  description TEXT,
  head_sha TEXT,
  head_seen_at TEXT,
  last_reviewed_head TEXT,
  is_mine_reviewer INTEGER NOT NULL DEFAULT 0,
  baseline INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (project, iid)
);
CREATE TABLE IF NOT EXISTS sets (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  key TEXT NOT NULL UNIQUE,
  members_json TEXT NOT NULL,
  last_reviewed_heads_json TEXT,
  created_at TEXT
);
CREATE TABLE IF NOT EXISTS reviews (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  set_id INTEGER REFERENCES sets(id),
  kind TEXT NOT NULL CHECK (kind IN ('auto','manual')),
  status TEXT NOT NULL CHECK (status IN ('queued','running','done','stalled','failed','skipped-closed','skipped-head-moved','baseline')),
  heads_json TEXT,
  started_at TEXT,
  finished_at TEXT,
  verdict TEXT,
  herdr_tab TEXT,
  pid INTEGER,
  summary_note_ids_json TEXT,
  error TEXT
);
CREATE TABLE IF NOT EXISTS comments (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  review_id INTEGER REFERENCES reviews(id),
  project TEXT,
  iid INTEGER,
  discussion_id TEXT,
  note_id INTEGER,
  file TEXT,
  line INTEGER,
  rule TEXT,
  pass TEXT,
  severity TEXT,
  confidence TEXT,
  kind TEXT CHECK (kind IN ('finding','question')),
  body TEXT,
  other_mr TEXT,
  posted_at TEXT,
  posted_head TEXT,
  outcome TEXT NOT NULL DEFAULT 'open' CHECK (outcome IN ('open','accepted','rejected','answered','ignored')),
  outcome_at TEXT,
  outcome_evidence TEXT
);
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  comment_id INTEGER REFERENCES comments(id),
  type TEXT NOT NULL,
  at TEXT NOT NULL,
  payload_json TEXT
);
CREATE TABLE IF NOT EXISTS lessons (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  file TEXT,
  heading TEXT,
  text TEXT,
  source_comment_ids_json TEXT,
  written_at TEXT,
  undone_at TEXT
);
CREATE TABLE IF NOT EXISTS runs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  job TEXT NOT NULL,
  started_at TEXT,
  finished_at TEXT,
  result TEXT,
  error TEXT
);
CREATE TABLE IF NOT EXISTS state (
  key TEXT PRIMARY KEY,
  value TEXT
);
"""


def connect(path: Path | None = None) -> sqlite3.Connection:
    path = Path(path) if path is not None else config.DB_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 5000")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.executescript(SCHEMA)
    _migrate(conn)
    return conn


# Columns added after the first schema; ALTER is idempotent through table_info.
# reviews.posted_at marks "posting started": the status CHECK cannot be altered in place in SQLite, so a
# crash after the first POST leaves status running/failed with posted_at set, and nothing re-posts.
# reviews.retry_requested_at: the dashboard Retry on a failed/stalled review; until then its set is not due again
# at the same heads.
# reviews.nothing_landed: record saw every POST fail after posting started and restored the heads; Retry may clear
# such a review although posted_at is set.
_ADDED_COLUMNS = [
    ("reviews", "mine_refs_json", "TEXT"),
    ("reviews", "posted_at", "TEXT"),
    ("reviews", "retry_requested_at", "TEXT"),
    ("reviews", "nothing_landed", "INTEGER NOT NULL DEFAULT 0"),
]


def _migrate(conn: sqlite3.Connection) -> None:
    for table, column, decl in _ADDED_COLUMNS:
        cols = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
        if column not in cols:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")
    conn.commit()


def get_state(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("SELECT value FROM state WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else None


def set_state(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO state(key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, value),
    )
    conn.commit()
