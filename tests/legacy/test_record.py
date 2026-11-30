import json

from mergewise.legacy import cli, db, record

P = "acme/pricing"


def conn(tmp_path):
    return db.connect(tmp_path / "t.sqlite")


def seed(c):
    c.execute("INSERT INTO mrs(project, iid, head_sha) VALUES (?, 1, 'H1')", (P,))
    c.execute("INSERT INTO sets(key, members_json, last_reviewed_heads_json) VALUES ('k', '[]', '{}')")
    c.execute("INSERT INTO reviews(set_id, kind, status) VALUES (1, 'auto', 'running')")
    c.commit()
    return 1


def result(rid=1, **over):
    r = {
        "review_id": rid, "verdict": "needs_changes",
        "mrs": [{"project": P, "iid": 1, "head_sha": "H1", "post_result": {
            "head_sha": "H2", "summary_note_id": 88,
            "posted": [
                {"file": "a.php", "line": 3, "discussion_id": "d1", "note_id": 77, "fallback": False,
                 "rule": "style:dto", "pass": "style", "severity": "major", "confidence": "high",
                 "body": "use dto"},
                {"file": "b.php", "line": None, "discussion_id": None, "note_id": 99, "fallback": True,
                 "kind": "question", "body": "why?"},
            ]}}],
        "refuted": [{"project": P, "iid": 1, "rule": "r", "file": "a.php", "line": 1, "refutation": "no"}],
        "facts": [{"project": P, "text": "fact"}],
        "skipped_demoted": [], "error": None,
    }
    r.update(over)
    return r


def test_ingest_creates_open_track_lines(tmp_path):
    c = conn(tmp_path)
    seed(c)
    assert record.ingest(c, result(), 1000.0) == 2
    rows = c.execute("SELECT * FROM comments ORDER BY note_id").fetchall()
    assert [r["outcome"] for r in rows] == ["open", "open"]
    assert rows[0]["posted_head"] == "H2" and rows[0]["rule"] == "style:dto" and rows[0]["kind"] == "finding"
    assert rows[1]["kind"] == "question"
    rv = c.execute("SELECT * FROM reviews WHERE id=1").fetchone()
    assert rv["status"] == "done" and rv["verdict"] == "needs_changes" and rv["finished_at"]
    assert c.execute("SELECT last_reviewed_head FROM mrs").fetchone()[0] == "H2"
    assert json.loads(c.execute("SELECT last_reviewed_heads_json FROM sets").fetchone()[0]) == {f"{P}!1": "H2"}
    types = sorted(r["type"] for r in c.execute("SELECT type FROM events WHERE comment_id IS NULL"))
    assert types == ["fact", "refuted"]
    # idempotent
    assert record.ingest(c, result(), 2000.0) == 0
    assert c.execute("SELECT COUNT(*) FROM comments").fetchone()[0] == 2
    assert c.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 2


def test_ingest_leaves_decisions_untouched(tmp_path, monkeypatch):
    mem = tmp_path / "memory"
    mem.mkdir()
    f = mem / "decisions.jsonl"
    f.write_bytes(b'{"a": 1}\n')
    monkeypatch.setattr("mergewise.legacy.config.MEMORY_DIR", mem)
    c = conn(tmp_path)
    seed(c)
    record.ingest(c, result(), 1000.0)
    assert f.read_bytes() == b'{"a": 1}\n'


def test_ingest_stores_summary_and_fallback_note_ids(tmp_path):
    c = conn(tmp_path)
    seed(c)
    record.ingest(c, result(), 1000.0)
    ids = json.loads(c.execute("SELECT summary_note_ids_json FROM reviews").fetchone()[0])
    assert sorted(ids) == [88, 99]


def test_ingest_error_marks_failed(tmp_path):
    c = conn(tmp_path)
    seed(c)
    n = record.ingest(c, result(mrs=[], refuted=[], facts=[], verdict=None, error="boom"), 1000.0)
    assert n == 0
    rv = c.execute("SELECT status, error FROM reviews WHERE id=1").fetchone()
    assert (rv["status"], rv["error"]) == ("failed", "boom")


def test_ingest_manual_creates_review_row(tmp_path, monkeypatch):
    monkeypatch.setattr("mergewise.legacy.config.DB_PATH", tmp_path / "m.sqlite")
    path = tmp_path / "r.json"
    r = result()
    r.pop("review_id")
    path.write_text(json.dumps(r))
    assert cli.main(["record", str(path), "--manual", "--project", P, "--iid", "1"]) == 0
    c = db.connect(tmp_path / "m.sqlite")
    rv = c.execute("SELECT kind, status FROM reviews").fetchone()
    assert (rv["kind"], rv["status"]) == ("manual", "done")
    assert c.execute("SELECT COUNT(*) FROM comments").fetchone()[0] == 2
    assert c.execute("SELECT COUNT(*) FROM mrs WHERE project=? AND iid=1", (P,)).fetchone()[0] == 1


def test_ingest_keeps_two_fallback_comments_same_file(tmp_path):
    c = conn(tmp_path)
    seed(c)
    posted = [
        {"file": "a.php", "line": None, "discussion_id": None, "note_id": 99, "fallback": True, "body": "one"},
        {"file": "a.php", "line": None, "discussion_id": None, "note_id": 99, "fallback": True, "body": "two"},
    ]
    r = result()
    r["mrs"][0]["post_result"]["posted"] = posted
    assert record.ingest(c, r, 1000.0) == 2
    assert record.ingest(c, r, 2000.0) == 0
    assert c.execute("SELECT COUNT(*) FROM comments").fetchone()[0] == 2


def test_manual_record_from_raw_post_output(tmp_path, monkeypatch):
    monkeypatch.setattr("mergewise.legacy.config.DB_PATH", tmp_path / "m.sqlite")
    raw = {"mr": "u", "inline_posted": 1, "posted": result()["mrs"][0]["post_result"]["posted"],
           "summary_note_id": 88, "head_sha": "H7"}
    path = tmp_path / "raw.json"
    path.write_text(json.dumps(raw))
    assert cli.main(["record", str(path), "--manual", "--project", P, "--iid", "1"]) == 0
    c = db.connect(tmp_path / "m.sqlite")
    rows = c.execute("SELECT posted_head, project, iid FROM comments").fetchall()
    assert len(rows) == 2 and all(r["posted_head"] == "H7" and r["project"] == P for r in rows)


def test_ingest_error_midway_marks_failed_and_writes_no_comments(tmp_path):
    import pytest

    c = conn(tmp_path)
    seed(c)
    r = result()
    r["mrs"][0]["post_result"]["posted"][1]["kind"] = "bogus"
    with pytest.raises(Exception):
        record.ingest(c, r, 1000.0)
    assert c.execute("SELECT COUNT(*) FROM comments").fetchone()[0] == 0
    rv = c.execute("SELECT status, error FROM reviews WHERE id=1").fetchone()
    assert rv["status"] == "failed" and "CHECK" in rv["error"]


def test_ingest_post_result_file(tmp_path):
    c = conn(tmp_path)
    seed(c)
    r = result()
    f = tmp_path / "post-pricing-1.json"
    f.write_text(json.dumps(r["mrs"][0]["post_result"]))
    r["mrs"][0]["post_result"] = {"file": str(f)}
    assert record.ingest(c, r, 1000.0) == 2
    assert c.execute("SELECT posted_head FROM comments").fetchone()[0] == "H2"


def test_ingest_missing_post_result_file_fails(tmp_path):
    import pytest

    c = conn(tmp_path)
    seed(c)
    r = result()
    r["mrs"][0]["post_result"] = {"file": str(tmp_path / "nope.json")}
    with pytest.raises(Exception):
        record.ingest(c, r, 1000.0)
    rv = c.execute("SELECT status, error FROM reviews WHERE id=1").fetchone()
    assert rv["status"] == "failed" and "post_result file" in rv["error"] and "nope.json" in rv["error"]
    assert c.execute("SELECT COUNT(*) FROM comments").fetchone()[0] == 0


def test_ingest_copies_result_to_results_dir(tmp_path, monkeypatch):
    out_dir = tmp_path / "res"
    monkeypatch.setattr("mergewise.legacy.config.RESULTS_DIR", out_dir)
    c = conn(tmp_path)
    seed(c)
    r = result()
    posted = r["mrs"][0]["post_result"]
    f = tmp_path / "post.json"
    f.write_text(json.dumps(posted))
    r["mrs"][0]["post_result"] = {"file": str(f)}
    record.ingest(c, r, 1000.0)
    saved = json.loads((out_dir / "1.json").read_text())
    assert saved["mrs"][0]["post_result"] == posted
    assert saved["review_id"] == 1 and saved["verdict"] == "needs_changes"


def test_ingest_keeps_review_id_on_refuted_and_fact_events(tmp_path):
    c = conn(tmp_path)
    seed(c)
    record.ingest(c, result(), 1000.0)
    payloads = [json.loads(r[0]) for r in c.execute("SELECT payload_json FROM events WHERE comment_id IS NULL")]
    assert all(p["review_id"] == 1 for p in payloads)
    # the same item from a later review is not stored twice
    c.execute("INSERT INTO reviews(set_id, kind, status) VALUES (1, 'auto', 'running')")
    c.commit()
    record.ingest(c, result(rid=2), 2000.0)
    assert c.execute("SELECT COUNT(*) FROM events WHERE comment_id IS NULL").fetchone()[0] == 2
