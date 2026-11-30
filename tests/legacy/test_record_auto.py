"""`mr-auto record --review-id <id> <result>`: trusted code posts an auto review's payloads after its checks."""
import importlib.util
import json
from pathlib import Path

import pytest

from mergewise.legacy import config, db, record, select
from mergewise.legacy.sets import set_key

SCRIPT = Path(__file__).resolve().parents[2] / "src/mergewise/legacy/scripts" / "gitlab_review.py"
P = "acme/backend-api"
P2 = "acme/backend"
REF = f"{P}!1456"
REF2 = f"{P2}!11750"
SECRETS = ["glpat-WRITEwriteWRITEwrite0123", "ro-token-value-ABCdef123456"]
SHA = "86179eb6efb91e77fdd9a657b00f27f3f8aa268b"


def load_script(head="H9", fail_on_post=None, post_status=None, discussions=None, get_status=None):
    spec = importlib.util.spec_from_file_location("gitlab_review_t", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    calls = []

    def http(method, url, body=None):
        calls.append((method, url))
        if method == "GET" and get_status:
            return get_status, {"message": "401 Unauthorized"}
        if method == "GET" and "/discussions" in url:
            return 200, (discussions or {}).get(url.split("/merge_requests/")[1].split("/")[0], [])
        if method == "GET" and url.endswith("/changes"):
            return 200, {"changes": []}
        if method == "GET":
            h = head(url) if callable(head) else head
            return 200, {"title": "t", "web_url": "https://x/mr/1456", "state": "opened",
                         "diff_refs": {"base_sha": "B", "start_sha": "S", "head_sha": h}}
        n = sum(1 for m, _ in calls if m == "POST")
        if fail_on_post and n == fail_on_post:
            raise RuntimeError("network died after the first post")
        if post_status and n in post_status:
            return post_status[n], {"message": "401 Unauthorized"}
        if url.endswith("/discussions"):
            return 201, {"id": "d1", "notes": [{"id": 77}]}
        return 201, {"id": 88}

    mod.http = http
    mod.calls = calls
    return mod


def seed(tmp_path, mine=(REF,), refs=(REF,), status="running", kind="auto", posted_at=None, heads=None):
    c = db.connect(tmp_path / "t.sqlite")
    for r in refs:
        project, _, iid = r.rpartition("!")
        c.execute("INSERT INTO mrs(project, iid, head_sha, head_seen_at, state, is_mine_reviewer) "
                  "VALUES (?, ?, 'H9', '0', 'opened', ?)", (project, int(iid), int(r in mine)))
    c.execute("INSERT INTO sets(key, members_json, last_reviewed_heads_json) VALUES (?, ?, '{}')",
              (set_key(list(refs)), json.dumps(list(refs))))
    c.execute("INSERT INTO reviews(set_id, kind, status, heads_json, mine_refs_json, posted_at) "
              "VALUES (1, ?, ?, ?, ?, ?)",
              (kind, status, json.dumps(heads if heads is not None else {r: "H9" for r in refs}),
               json.dumps(list(mine)), posted_at))
    c.commit()
    return c


def comment(body="use dto"):
    return {"file": "a.php", "line": 3, "body": body, "rule": "style:dto", "pass": "style",
            "severity": "minor", "confidence": "high", "kind": "finding", "other_mr": None}


def member(ref=REF, head="H9", comments=None, summary="what and why\n\n**Verdict**: ⚠️ Needs Changes"):
    project, _, iid = ref.rpartition("!")
    return {"project": project, "iid": int(iid), "head_sha": head,
            "payload": {"comments": [comment()] if comments is None else comments, "summary": summary}}


def result(*members, review_id=1):
    r = {"verdict": "needs_changes", "mrs": list(members) or [member()],
         "refuted": [], "facts": [], "skipped_demoted": [], "error": None}
    if review_id is not None:
        r["review_id"] = review_id
    return r


def run(c, res, gl, review_id=1, now=1000.0):
    return record.post_and_ingest(c, review_id, res, now, gl=gl, secrets=SECRETS)


def posts(mod):
    return [u for m, u in mod.calls if m == "POST"]


def review(c):
    return c.execute("SELECT status, error, posted_at, finished_at FROM reviews WHERE id=1").fetchone()


def set_heads(c):
    return json.loads(c.execute("SELECT last_reviewed_heads_json FROM sets WHERE id=1").fetchone()[0])


# ---------- happy paths ----------

def test_record_posts_payload_for_mine_member(tmp_path):
    c = seed(tmp_path)
    gl = load_script()
    assert run(c, result(), gl) == 1
    assert len(posts(gl)) == 2  # one inline discussion, one summary note
    row = c.execute("SELECT * FROM comments").fetchone()
    assert (row["note_id"], row["discussion_id"], row["rule"], row["posted_head"]) == (77, "d1", "style:dto", "H9")
    rv = c.execute("SELECT status, posted_at, summary_note_ids_json FROM reviews WHERE id=1").fetchone()
    assert rv["status"] == "done" and rv["posted_at"] and json.loads(rv["summary_note_ids_json"]) == [88]
    assert set_heads(c) == {REF: "H9"}
    saved = json.loads((config.RESULTS_DIR / "1.json").read_text())
    assert saved["mrs"][0]["post_result"]["summary_note_id"] == 88


def test_record_review_id_absent_in_file_uses_argv(tmp_path):
    c = seed(tmp_path)
    gl = load_script()
    assert run(c, result(review_id=None), gl) == 1
    assert review(c)["status"] == "done"


def test_record_empty_payload_posts_nothing_but_records_head(tmp_path):
    c = seed(tmp_path)
    gl = load_script()
    run(c, result(member(comments=[], summary="")), gl)
    assert posts(gl) == []
    assert review(c)["status"] == "done" and set_heads(c) == {REF: "H9"}


def test_record_readonly_member_without_payload_is_fine(tmp_path):
    c = seed(tmp_path, refs=(REF, REF2), mine=(REF,))
    gl = load_script()
    ro = {**member(REF2), "payload": None}
    run(c, result(member(), ro), gl)
    assert len(posts(gl)) == 2 and review(c)["status"] == "done"


# ---------- rule 4: one test each ----------

def test_record_refuses_review_id_mismatch(tmp_path):
    c = seed(tmp_path)
    gl = load_script()
    run(c, result(review_id=2), gl)
    assert posts(gl) == []
    rv = review(c)
    assert rv["status"] == "failed" and rv["error"].startswith("review-id-mismatch")


@pytest.mark.parametrize("state", [{"status": "done"}, {"kind": "manual"}, {"posted_at": "2026-11-13T00:00:00"}])
def test_record_requires_running_auto_unposted_review(tmp_path, state):
    c = seed(tmp_path, **state)
    gl = load_script()
    with pytest.raises(record.RecordRefused):
        run(c, result(), gl)
    assert posts(gl) == [] and c.execute("SELECT COUNT(*) FROM comments").fetchone()[0] == 0


def test_record_unknown_review_refused(tmp_path):
    c = seed(tmp_path)
    with pytest.raises(record.RecordRefused):
        run(c, result(review_id=None), load_script(), review_id=9)


def test_record_refuses_duplicate_refs(tmp_path):
    c = seed(tmp_path)
    gl = load_script()
    run(c, result(member(), member()), gl)
    assert posts(gl) == []
    assert review(c)["error"].startswith("duplicate-ref")


def test_record_refuses_ref_not_in_review(tmp_path):
    c = seed(tmp_path)
    gl = load_script()
    run(c, result(member(), {**member(REF2), "payload": None}), gl)
    assert posts(gl) == []
    assert review(c)["error"].startswith("unknown-ref")


def test_record_refuses_non_mine_member_and_advances_heads(tmp_path):
    c = seed(tmp_path, mine=())
    gl = load_script()
    run(c, result(), gl)
    assert posts(gl) == []
    rv = review(c)
    assert rv["status"] == "failed" and rv["error"].startswith("not-mine") and rv["posted_at"] is None
    assert c.execute("SELECT COUNT(*) FROM comments").fetchone()[0] == 0
    # an injected set is not re-reviewed every tick: the stored start heads count as reviewed
    assert set_heads(c) == {REF: "H9"}
    assert select.due_sets(c, [[REF]], 100_000.0) == []


def test_record_refuses_head_sha_not_stored_at_start(tmp_path):
    c = seed(tmp_path)
    gl = load_script(head="H10")  # live head agrees with the model, not with the start
    run(c, result(member(head="H10")), gl)
    assert posts(gl) == []
    assert review(c)["error"].startswith("head-mismatch")


def test_record_refuses_when_start_head_unknown(tmp_path):
    c = seed(tmp_path, heads={REF: None})
    gl = load_script()
    run(c, result(), gl)
    assert posts(gl) == [] and review(c)["error"].startswith("head-mismatch")


def test_record_head_moved_posts_nothing(tmp_path):
    c = seed(tmp_path)
    gl = load_script(head="H10")
    run(c, result(), gl)
    assert posts(gl) == []
    rv = review(c)
    # not a failure: the set is due again once the new head has settled (no Retry needed)
    assert (rv["status"], rv["error"], rv["posted_at"]) == ("skipped-head-moved", "head-moved", None)
    assert set_heads(c) == {}
    select.upsert_mrs(c, [{"references": {"full": REF}, "sha": "H10", "state": "opened"}], 2000.0, mine=True)
    assert select.due_sets(c, [[REF]], 2000.0 + 600) == [set_key([REF])]


@pytest.mark.parametrize("leak", [
    SECRETS[0], SECRETS[1], "glpat-" + "x" * 20, "-----BEGIN OPENSSH PRIVATE KEY-----",
    "aB3dE5fG7hJ9kL1mN3pQ5rS7tU9vW1xY3zA5bC7dE9", "c2VjcmV0LXZhbHVlLWJhc2U2NC1lbmNvZGVkLTEyMzQ1Ng==",
])
def test_record_refuses_secret_in_payload_and_advances_heads(tmp_path, leak):
    c = seed(tmp_path)
    gl = load_script()
    run(c, result(member(comments=[comment(f"see {leak} here")])), gl)
    assert posts(gl) == []
    rv = review(c)
    assert rv["status"] == "failed" and rv["error"] == "secret-in-payload"
    assert set_heads(c) == {REF: "H9"}
    saved = (config.RESULTS_DIR / "1.json").read_text() if (config.RESULTS_DIR / "1.json").exists() else ""
    assert leak not in saved and leak not in (rv["error"] or "")


def test_record_secret_in_summary_refused(tmp_path):
    c = seed(tmp_path)
    gl = load_script()
    run(c, result(member(summary=f"token {SECRETS[1]}")), gl)
    assert posts(gl) == [] and review(c)["error"] == "secret-in-payload"


def test_record_secret_scan_allows_shas_and_identifiers(tmp_path):
    c = seed(tmp_path)
    gl = load_script()
    body = (f"Re-reviewed at {SHA[:8]}; head {SHA}, sha256 {'ab' * 32}; "
            "ReportRowsRepositoryInterface and get_report_rows")
    run(c, result(member(comments=[comment(body)])), gl)
    assert len(posts(gl)) == 2 and review(c)["status"] == "done"


@pytest.mark.parametrize("bad", ["not json object", ["a", "list"], 7])
def test_record_non_dict_result_fails_not_stuck(tmp_path, bad):
    c = seed(tmp_path)
    run(c, bad, load_script())
    rv = review(c)
    assert rv["status"] == "failed" and rv["error"].startswith("invalid-result") and rv["finished_at"]


def test_record_non_dict_payload_fails(tmp_path):
    c = seed(tmp_path)
    gl = load_script()
    run(c, result({**member(), "payload": "post this"}), gl)
    assert posts(gl) == [] and review(c)["error"].startswith("invalid-result")


def test_record_post_401_fails_without_advancing_heads(tmp_path):
    c = seed(tmp_path)
    gl = load_script(post_status={1: 401, 2: 401, 3: 401})
    run(c, result(), gl)
    rv = review(c)
    assert rv["status"] == "failed" and rv["error"] == "write-token"
    assert db.get_state(c, "paused_reason") == "write-token"
    assert set_heads(c) == {}
    assert c.execute("SELECT last_reviewed_head FROM mrs").fetchone()[0] is None


def test_record_partial_post_failure_advances_heads_and_never_reposts(tmp_path):
    c = seed(tmp_path)
    gl = load_script(post_status={2: 500})  # the inline lands, the summary fails
    run(c, result(), gl)
    rv = review(c)
    assert rv["status"] == "failed" and "500" in rv["error"] and rv["posted_at"]
    assert set_heads(c) == {REF: "H9"}
    assert c.execute("SELECT COUNT(*) FROM comments").fetchone()[0] == 1
    with pytest.raises(record.RecordRefused):
        run(c, result(), load_script())


def test_record_crash_after_post_not_reposted(tmp_path):
    c = seed(tmp_path)
    gl = load_script(fail_on_post=2)  # the inline post lands, then the summary POST raises
    with pytest.raises(RuntimeError):
        run(c, result(), gl)
    assert len(posts(gl)) == 2
    rv = review(c)
    assert rv["posted_at"] and rv["status"] == "failed"
    assert select.due_sets(c, [[REF]], 100_000.0) == []
    gl2 = load_script()
    with pytest.raises(record.RecordRefused):
        run(c, result(), gl2)
    assert posts(gl2) == []


def test_record_refuses_post_result_in_auto(tmp_path):
    c = seed(tmp_path)
    gl = load_script()
    r = result()
    r["mrs"][0]["post_result"] = {"posted": [{"note_id": 1}]}
    run(c, r, gl)
    assert posts(gl) == [] and review(c)["status"] == "failed"


# ---------- the result file ----------

def test_record_file_missing_or_invalid_marks_failed(tmp_path):
    c = seed(tmp_path)
    record.record_file(c, 1, tmp_path / "nope.json", 1000.0, gl=load_script(), secrets=SECRETS)
    assert review(c)["status"] == "failed" and review(c)["error"].startswith("invalid-result")
    (tmp_path / "b").mkdir()
    c2 = seed(tmp_path / "b")
    bad = tmp_path / "bad.json"
    bad.write_text("{not json")
    record.record_file(c2, 1, bad, 1000.0, gl=load_script(), secrets=SECRETS)
    assert review(c2)["status"] == "failed"


def test_record_file_posts(tmp_path):
    c = seed(tmp_path)
    f = tmp_path / "result.json"
    f.write_text(json.dumps(result()))
    gl = load_script()
    assert record.record_file(c, 1, f, 1000.0, gl=gl, secrets=SECRETS) == 1
    assert len(posts(gl)) == 2


# ---------- the CLI ----------

def test_cli_auto_record_needs_review_id(tmp_path, monkeypatch, capsys):
    from mergewise.legacy import cli

    c = seed(tmp_path)
    monkeypatch.setattr(db, "connect", lambda *a, **k: c)
    f = tmp_path / "result.json"
    f.write_text(json.dumps(result()))
    assert cli.main(["record", str(f)]) == 2
    assert "--review-id" in capsys.readouterr().err
    assert review(c)["status"] == "running"


def test_cli_auto_record_uses_argv_review_id(tmp_path, monkeypatch, capsys):
    from mergewise.legacy import cli

    c = seed(tmp_path)
    monkeypatch.setattr(db, "connect", lambda *a, **k: c)
    gl = load_script()
    monkeypatch.setattr(record, "load_gitlab_script", lambda: gl)
    monkeypatch.setattr(record, "_known_tokens", lambda: SECRETS)
    f = tmp_path / "result.json"
    f.write_text(json.dumps(result(review_id=None)))
    assert cli.main(["record", "--review-id", "1", str(f)]) == 0
    assert len(posts(gl)) == 2 and review(c)["status"] == "done"
    assert cli.main(["record", "--review-id", "1", str(f)]) == 1  # refused: no longer running
    assert "not posting" in capsys.readouterr().err


def test_loaded_script_posts_with_keychain_write_token(monkeypatch):
    from mergewise.legacy import gitlab

    monkeypatch.setenv("GITLAB_TOKEN", "env-readonly")
    monkeypatch.setattr(gitlab, "get_token", lambda kind="write": f"kc-{kind}")
    assert record.load_gitlab_script().token() == "kc-write"


# ---------- round 5: exact payload schema, serialized secret scan, heads with posted_at, fallback ----------

def test_record_rejects_non_string_file(tmp_path):
    c = seed(tmp_path)
    gl = load_script()
    bad = {**comment(), "file": ["a.php", SECRETS[0]]}
    run(c, result(member(comments=[bad])), gl)
    assert posts(gl) == []
    rv = review(c)
    assert rv["status"] == "failed" and rv["error"].startswith("invalid-result")


@pytest.mark.parametrize("extra", [{"note": "x"}, {"position": {"new_line": 1}}])
def test_record_rejects_unknown_comment_key(tmp_path, extra):
    c = seed(tmp_path)
    gl = load_script()
    run(c, result(member(comments=[{**comment(), **extra}])), gl)
    assert posts(gl) == [] and review(c)["error"].startswith("invalid-result")


@pytest.mark.parametrize("field,value", [
    ("kind", "approve"), ("line", "3"), ("line", True), ("old_line", 2.5), ("severity", None), ("body", 5),
    ("other_mr", 7),
])
def test_record_rejects_wrong_comment_types(tmp_path, field, value):
    c = seed(tmp_path)
    gl = load_script()
    run(c, result(member(comments=[{**comment(), field: value}])), gl)
    assert posts(gl) == [] and review(c)["error"].startswith("invalid-result")


def test_record_rejects_unknown_payload_key_and_non_string_summary(tmp_path):
    for payload in ({"comments": [], "summary": "s", "approve": True}, {"comments": [], "summary": ["s"]}):
        d = tmp_path / str(len(list(tmp_path.iterdir())))
        d.mkdir()
        c = seed(d)
        gl = load_script()
        run(c, result({**member(), "payload": payload}), gl)
        assert posts(gl) == [] and review(c)["error"].startswith("invalid-result")


@pytest.mark.parametrize("where", ["other_mr", "summary", "list"])
def test_secret_scan_covers_serialized_payload(tmp_path, where):
    c = seed(tmp_path)
    gl = load_script()
    m = member()
    if where == "other_mr":
        m["payload"]["comments"][0]["other_mr"] = f"x!{SECRETS[0]}"
    elif where == "summary":
        m["payload"]["summary"] = f"summary {SECRETS[1]}"
    else:  # a token hidden in a list never reaches a string-only scan; the schema refuses it too
        m["payload"]["comments"][0]["rule"] = [SECRETS[0]]
    run(c, result(m), gl)
    assert posts(gl) == []
    assert review(c)["status"] == "failed"
    assert has_scan_or_schema_refusal(review(c)["error"])
    # and the scan itself works on the serialized form, whatever the field type
    assert record.payload_has_secret({"comments": [{"x": [SECRETS[0]]}], "summary": ""}, SECRETS)


def has_scan_or_schema_refusal(error):
    return error == "secret-in-payload" or error.startswith("invalid-result")


def test_heads_advanced_with_posted_at_before_first_post(tmp_path):
    c = seed(tmp_path)
    gl = load_script()
    seen = []
    orig = gl.http

    def http(method, url, body=None):
        if method == "POST" and not seen:
            # a separate connection sees what was committed before the first POST
            other = db.connect(tmp_path / "t.sqlite")
            rv = other.execute("SELECT posted_at FROM reviews WHERE id=1").fetchone()
            seen.append((rv["posted_at"], json.loads(other.execute(
                "SELECT last_reviewed_heads_json FROM sets WHERE id=1").fetchone()[0]),
                other.execute("SELECT last_reviewed_head FROM mrs").fetchone()[0]))
        return orig(method, url, body)

    gl.http = http
    run(c, result(), gl)
    assert seen and seen[0][0] and seen[0][1] == {REF: "H9"} and seen[0][2] == "H9"
    assert review(c)["status"] == "done"


def test_inline_400_with_fallback_is_done(tmp_path):
    c = seed(tmp_path)
    gl = load_script(post_status={1: 400})  # the inline is refused; the fallback note and the summary land
    assert run(c, result(), gl) == 1
    rv = review(c)
    assert rv["status"] == "done" and rv["error"] is None
    row = c.execute("SELECT note_id FROM comments").fetchone()
    assert row["note_id"] == 88  # posted as part of the fallback note
    assert set_heads(c) == {REF: "H9"}


# ---------- I1: a dead write token or Keychain fails the review and pauses; never left running ----------

def test_record_fetch_401_is_write_token(tmp_path):
    c = seed(tmp_path)
    gl = load_script(get_status=401)
    assert run(c, result(), gl) == 0
    rv = review(c)
    assert (rv["status"], rv["error"], rv["posted_at"]) == ("failed", "write-token", None)
    assert posts(gl) == [] and db.get_state(c, "paused_reason") == "write-token"


def test_record_missing_write_token_is_write_token(tmp_path):
    from mergewise.legacy import gitlab

    c = seed(tmp_path)
    gl = load_script()

    def http(method, url, body=None):
        raise gitlab.TokenExpired("no write token")
    gl.http = http
    assert run(c, result(), gl) == 0
    assert review(c)["error"] == "write-token" and review(c)["status"] == "failed"
    assert db.get_state(c, "paused_reason") == "write-token"


@pytest.mark.parametrize("denied,reason", [("write", "write-keychain"), ("readonly", "keychain")])
def test_record_keyring_error_in_known_tokens(tmp_path, monkeypatch, denied, reason):
    from mergewise.legacy import gitlab

    c = seed(tmp_path)
    gl = load_script()

    def get_token(kind="write"):
        if kind == denied:
            raise RuntimeError("User interaction is not allowed")
        return f"{kind}-token-value"
    monkeypatch.setattr(gitlab, "get_token", get_token)
    assert record.post_and_ingest(c, 1, result(), 1000.0, gl=gl) == 0
    rv = review(c)
    assert (rv["status"], rv["error"]) == ("failed", reason) and posts(gl) == []
    assert db.get_state(c, "paused_reason") == reason


def test_record_keyring_error_while_posting_is_keychain(tmp_path):
    from mergewise.legacy import gitlab

    c = seed(tmp_path)
    gl = load_script()
    orig = gl.http

    def http(method, url, body=None):
        if method == "POST":
            raise gitlab.WriteKeychainError("keychain locked")  # what the script's token() raises
        return orig(method, url, body)
    gl.http = http
    assert run(c, result(), gl) == 0
    rv = review(c)
    assert (rv["status"], rv["error"]) == ("failed", "write-keychain") and rv["posted_at"]
    assert set_heads(c) == {}  # nothing landed: heads restored
    assert db.get_state(c, "paused_reason") == "write-keychain"


def test_loaded_script_maps_keyring_failure_to_keychain_error(monkeypatch):
    from mergewise.legacy import gitlab

    def locked(kind="write"):
        raise RuntimeError("locked")
    monkeypatch.setattr(gitlab, "get_token", locked)
    with pytest.raises(gitlab.WriteKeychainError):
        record.load_gitlab_script().token()


def test_known_tokens_keyring_error_raises_keychain_error(monkeypatch):
    from mergewise.legacy import gitlab

    monkeypatch.setattr(gitlab.keyring, "get_password", lambda *a: (_ for _ in ()).throw(RuntimeError("denied")))
    with pytest.raises(gitlab.WriteKeychainError):  # the write item is read first
        record._known_tokens()


# ---------- I4: a hand review that lands while the auto review runs ----------

def hand_disc(note_id, created="2100-01-01T00:00:00Z", author=4242):
    return [{"id": "dh", "notes": [{"id": note_id, "author": {"id": author}, "created_at": created}]}]


def started(c, at="2026-11-13T10:00:00"):
    c.execute("UPDATE reviews SET started_at=? WHERE id=1", (at,))
    c.commit()


def test_record_refuses_when_hand_reviewed_during_run(tmp_path):
    c = seed(tmp_path)
    started(c)
    gl = load_script(discussions={"1456": hand_disc(555)})
    assert run(c, result(), gl) == 0
    assert posts(gl) == []
    rv = review(c)
    assert (rv["status"], rv["error"], rv["posted_at"]) == ("failed", "hand-reviewed", None)
    assert set_heads(c) == {REF: "H9"}  # not reviewed again at these heads
    assert select.due_sets(c, [[REF]], 100_000.0) == []


def test_record_hand_note_recorded_by_hand_path_still_counts(tmp_path):
    c = seed(tmp_path)
    started(c)
    c.execute("INSERT INTO reviews(kind, status) VALUES ('manual', 'done')")
    c.execute("INSERT INTO comments(review_id, note_id) VALUES (2, 555)")
    c.commit()
    gl = load_script(discussions={"1456": hand_disc(555)})
    run(c, result(), gl)
    assert posts(gl) == [] and review(c)["error"] == "hand-reviewed"


@pytest.mark.parametrize("disc", [
    hand_disc(555, created="2020-01-01T00:00:00Z"),  # before the review started
    hand_disc(555, author=7),                          # someone else's thread
])
def test_record_old_or_foreign_discussions_do_not_block(tmp_path, disc):
    c = seed(tmp_path)
    started(c)
    gl = load_script(discussions={"1456": disc})
    assert run(c, result(), gl) == 1 and review(c)["status"] == "done"


def test_record_my_approval_system_note_does_not_block(tmp_path):
    c = seed(tmp_path)
    started(c)
    approval = [{"id": "da", "individual_note": True,
                 "notes": [{"id": 555, "system": True, "body": "approved this merge request",
                            "author": {"id": 4242}, "created_at": "2100-01-01T00:00:00Z"}]}]
    gl = load_script(discussions={"1456": approval})
    assert run(c, result(), gl) == 1 and review(c)["status"] == "done"


def test_record_own_auto_notes_do_not_block(tmp_path):
    c = seed(tmp_path)
    started(c)
    c.execute("INSERT INTO reviews(kind, status, summary_note_ids_json) VALUES ('auto', 'done', '[555]')")
    c.commit()
    gl = load_script(discussions={"1456": hand_disc(555)})
    assert run(c, result(), gl) == 1 and review(c)["status"] == "done"


# ---------- M1: posting starts only for a review still running and unposted ----------

def test_record_aborts_when_review_changed_before_posting(tmp_path):
    c = seed(tmp_path)

    def head(url):  # the reaper stalls the review while record fetches the MR
        other = db.connect(tmp_path / "t.sqlite")
        other.execute("UPDATE reviews SET status='stalled' WHERE id=1")
        other.commit()
        other.close()
        return "H9"
    gl = load_script(head=head)
    with pytest.raises(record.RecordRefused):
        run(c, result(), gl)
    assert posts(gl) == []
    rv = review(c)
    assert rv["status"] == "stalled" and rv["posted_at"] is None


def test_hand_review_on_another_mine_member_blocks_posting(tmp_path):
    """I4: the user hand-reviewed mine member B while the auto review posts only on mine member A of the same set."""
    c = seed(tmp_path, refs=(REF, REF2), mine=(REF, REF2))
    started(c)
    gl = load_script(discussions={"11750": hand_disc(555)})
    run(c, result(member(), {**member(REF2), "payload": None}), gl)
    assert posts(gl) == [] and review(c)["error"] == "hand-reviewed"


def test_nothing_landed_failure_can_be_retried(tmp_path):
    """C2 escape hatch: every POST failed (heads restored, posted_at set): Retry clears it; a landed post cannot."""
    from mergewise.legacy import service

    c = seed(tmp_path)
    gl = load_script(post_status={1: 500, 2: 500, 3: 500})
    run(c, result(), gl)
    rv = review(c)
    assert rv["status"] == "failed" and rv["posted_at"] and set_heads(c) == {}
    assert select.due_sets(c, [[REF]], 100_000.0) == []  # blocked at these heads (C2)
    assert c.execute("SELECT nothing_landed FROM reviews WHERE id=1").fetchone()[0] == 1
    assert service.api_retry(c, {"review_id": 1}) == (200, {"ok": True})
    assert select.due_sets(c, [[REF]], 100_000.0) == [set_key([REF])]


def test_partly_landed_failure_cannot_be_retried(tmp_path):
    from mergewise.legacy import service

    c = seed(tmp_path)
    run(c, result(), load_script(post_status={2: 500}))  # the inline landed, the summary failed
    assert c.execute("SELECT nothing_landed FROM reviews WHERE id=1").fetchone()[0] == 0
    assert service.api_retry(c, {"review_id": 1}) == (409, {"error": "posting-started"})


def test_hand_reviewed_refusal_cannot_be_retried(tmp_path):
    """record advanced the heads on purpose (a hand review landed): Retry must not make the set due again."""
    from mergewise.legacy import service

    c = seed(tmp_path)
    started(c)
    run(c, result(), load_script(discussions={"1456": hand_disc(555)}))
    assert review(c)["error"] == "hand-reviewed"
    s, body = service.api_retry(c, {"review_id": 1})
    assert s == 409 and "hand-reviewed" in body["error"]
    assert set_heads(c) == {REF: "H9"} and select.due_sets(c, [[REF]], 100_000.0) == []


def test_credential_failure_with_nothing_landed_is_marked(tmp_path):
    from mergewise.legacy import gitlab

    c = seed(tmp_path)
    gl = load_script()
    orig = gl.http

    def http(method, url, body=None):
        if method == "POST":
            raise gitlab.WriteKeychainError("keychain locked")
        return orig(method, url, body)
    gl.http = http
    run(c, result(), gl)
    assert c.execute("SELECT nothing_landed FROM reviews WHERE id=1").fetchone()[0] == 1
