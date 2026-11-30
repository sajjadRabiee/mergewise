-- mergewise schema v1. Every change-request key is (connection_id, repo, number). No secret columns.
CREATE TABLE connections (
  id TEXT PRIMARY KEY,
  host_kind TEXT NOT NULL CHECK (host_kind IN ('gitlab', 'github')),
  base_url TEXT NOT NULL,
  label TEXT NOT NULL,
  account TEXT,
  scope_mode TEXT NOT NULL CHECK (scope_mode IN ('all', 'selected')),
  scope_repos_json TEXT NOT NULL DEFAULT '[]',
  read_only INTEGER,
  verified INTEGER NOT NULL DEFAULT 0,
  scopes_json TEXT NOT NULL DEFAULT '[]',
  created_at TEXT NOT NULL,
  last_ok_at TEXT,
  last_error TEXT
);

CREATE TABLE change_requests (
  connection_id TEXT NOT NULL,
  repo TEXT NOT NULL,
  number INTEGER NOT NULL,
  title TEXT NOT NULL DEFAULT '',
  author TEXT NOT NULL DEFAULT '',
  web_url TEXT NOT NULL DEFAULT '',
  state TEXT NOT NULL CHECK (state IN ('opened', 'closed', 'merged')),
  draft INTEGER NOT NULL DEFAULT 0,
  source_branch TEXT NOT NULL DEFAULT '',
  target_branch TEXT NOT NULL DEFAULT '',
  description TEXT NOT NULL DEFAULT '',
  head_sha TEXT NOT NULL DEFAULT '',
  i_am_reviewer INTEGER NOT NULL DEFAULT 0,
  head_seen_at TEXT,
  last_reviewed_head TEXT,
  baseline INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (connection_id, repo, number)
);

CREATE TABLE review_sets (
  key TEXT PRIMARY KEY,
  last_reviewed_heads_json TEXT NOT NULL
);

CREATE TABLE reviews (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  set_key TEXT NOT NULL,
  kind TEXT NOT NULL CHECK (kind IN ('auto', 'manual')),
  status TEXT NOT NULL CHECK (status IN ('queued', 'running', 'done', 'stalled', 'failed', 'skipped-closed',
                                         'skipped-head-moved', 'baseline')),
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
CREATE INDEX reviews_by_set ON reviews (set_key, id);
CREATE INDEX reviews_by_status ON reviews (status);

CREATE TABLE comments (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  review_id INTEGER NOT NULL REFERENCES reviews(id),
  connection_id TEXT NOT NULL,
  repo TEXT NOT NULL,
  number INTEGER NOT NULL,
  thread_id TEXT,
  note_id TEXT,
  path TEXT,
  line INTEGER,
  rule TEXT,
  pass TEXT,
  severity TEXT NOT NULL,
  confidence TEXT NOT NULL,
  kind TEXT NOT NULL CHECK (kind IN ('finding', 'question')),
  body TEXT NOT NULL,
  other_ref TEXT,
  posted_at TEXT,
  posted_head TEXT,
  web_url TEXT,
  outcome TEXT NOT NULL DEFAULT 'open' CHECK (outcome IN ('open', 'accepted', 'rejected', 'answered', 'ignored')),
  outcome_at TEXT,
  outcome_evidence TEXT
);
CREATE INDEX comments_by_review ON comments (review_id);
CREATE INDEX comments_by_outcome ON comments (outcome);

CREATE TABLE lessons (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  connection_id TEXT NOT NULL,
  repo TEXT,
  file TEXT NOT NULL,
  heading TEXT NOT NULL,
  text TEXT NOT NULL,
  source_comment_ids_json TEXT NOT NULL DEFAULT '[]',
  written_at TEXT,
  undone_at TEXT
);

CREATE TABLE runs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  job TEXT NOT NULL CHECK (job IN ('review', 'learn')),
  started_at TEXT NOT NULL,
  finished_at TEXT,
  result TEXT,
  error TEXT
);

CREATE TABLE state (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);
