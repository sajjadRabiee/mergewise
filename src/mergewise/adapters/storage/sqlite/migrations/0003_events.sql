-- What happened to posted comments (replies, line changes, closes), and the model's refuted/fact notes (no comment).
CREATE TABLE events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  comment_id INTEGER REFERENCES comments(id) ON DELETE CASCADE,
  type TEXT NOT NULL,
  at TEXT NOT NULL,
  payload_json TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX events_by_comment ON events (comment_id, id);
CREATE INDEX events_by_type ON events (type);
