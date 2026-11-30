-- Reviews can be undone: widen the status CHECK (SQLite cannot alter a CHECK in place, so the table is rebuilt).
CREATE TABLE reviews_v2 (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  set_key TEXT NOT NULL,
  kind TEXT NOT NULL CHECK (kind IN ('auto', 'manual')),
  status TEXT NOT NULL CHECK (status IN ('queued', 'running', 'done', 'stalled', 'failed', 'skipped-closed',
                                         'skipped-head-moved', 'baseline', 'undone')),
  heads_json TEXT NOT NULL,
  mine_refs_json TEXT NOT NULL DEFAULT '[]',
  started_at TEXT,
  finished_at TEXT,
  verdict TEXT CHECK (verdict IS NULL OR verdict IN ('none', 'needs_changes', 'critical')),
  error TEXT,
  posted_at TEXT,
  retry_requested_at TEXT,
  nothing_landed INTEGER NOT NULL DEFAULT 0,
  terminal TEXT,
  pid INTEGER,
  summary_note_ids_json TEXT NOT NULL DEFAULT '[]'
);
INSERT INTO reviews_v2 SELECT id, set_key, kind, status, heads_json, mine_refs_json, started_at, finished_at, verdict,
  error, posted_at, retry_requested_at, nothing_landed, terminal, pid, summary_note_ids_json FROM reviews;
DROP INDEX reviews_by_set;
DROP INDEX reviews_by_status;
DROP TABLE reviews;
ALTER TABLE reviews_v2 RENAME TO reviews;
CREATE INDEX reviews_by_set ON reviews (set_key, id);
CREATE INDEX reviews_by_status ON reviews (status);
