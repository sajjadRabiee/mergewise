"""Turn a finished review's result file into SQLite rows; for auto reviews, post the payloads first."""
import importlib.util
import json
import math
import re
from collections import Counter
from datetime import datetime

from . import config, db


def _stamp(now: float) -> str:
    return datetime.fromtimestamp(now).isoformat()


def _manual_review(conn, result: dict, now: float) -> int:
    """Create the reviews row (and minimal mrs rows) for a hand-path result."""
    heads = {}
    for m in result.get("mrs") or []:
        head = (m.get("post_result") or {}).get("head_sha") or m.get("head_sha")
        # head_seen_at as the epoch float upsert_mrs writes: the selection reads it on the next tick
        conn.execute(
            "INSERT OR IGNORE INTO mrs(project, iid, head_sha, head_seen_at) VALUES (?, ?, ?, ?)",
            (m["project"], m["iid"], head, now),
        )
        heads[f"{m['project']}!{m['iid']}"] = head
    cur = conn.execute(
        "INSERT INTO reviews(kind, status, heads_json, started_at) VALUES ('manual', 'done', ?, ?)",
        (json.dumps(heads), _stamp(now)),
    )
    return cur.lastrowid


def _load_post_results(result: dict) -> dict:
    """Inline every `post_result: {"file": path}` (the post script's --out file)."""
    mrs = []
    for m in result.get("mrs") or []:
        post = m.get("post_result")
        if isinstance(post, dict) and set(post) == {"file"}:
            try:
                with open(post["file"], encoding="utf-8") as fh:
                    post = json.load(fh)
            except (OSError, ValueError) as exc:
                raise ValueError(f"post_result file {post['file']}: {exc}") from exc
            m = {**m, "post_result": post}
        mrs.append(m)
    return {**result, "mrs": mrs}


def _save_copy(result: dict) -> None:
    config.RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    path = config.RESULTS_DIR / f"{result['review_id']}.json"
    path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def ingest(conn, result: dict, now: float, kind: str = "auto") -> int:
    """Ingest in one transaction; on error roll back, mark the review failed, re-raise."""
    try:
        return _ingest(conn, result, now, kind)
    except Exception as exc:
        conn.rollback()
        rid = result.get("review_id")
        if rid and conn.execute("SELECT 1 FROM reviews WHERE id=?", (rid,)).fetchone():
            conn.execute(
                "UPDATE reviews SET status='failed', error=?, finished_at=? WHERE id=?",
                (repr(exc), _stamp(now), rid),
            )
        else:
            conn.execute(
                "INSERT INTO reviews(kind, status, started_at, finished_at, error) "
                "VALUES (?, 'failed', ?, ?, ?)",
                (kind, _stamp(now), _stamp(now), repr(exc)),
            )
        conn.commit()
        raise


def _ingest(conn, result: dict, now: float, kind: str) -> int:
    result = _load_post_results(result)
    if kind == "manual" and not result.get("review_id"):
        result = {**result, "review_id": _manual_review(conn, result, now)}
    review_id = result["review_id"]
    _save_copy(result)
    stamp = _stamp(now)
    error = result.get("error")
    note_ids: list = []
    heads: dict = {}
    count = 0

    for m in result.get("mrs") or []:
        project, iid = m["project"], m["iid"]
        post = m.get("post_result") or {}
        head = post.get("head_sha") or m.get("head_sha")
        ref = f"{project}!{iid}"
        heads[ref] = head
        if post.get("summary_note_id") is not None:
            note_ids.append(post["summary_note_id"])
        for c in post.get("posted") or []:
            if c.get("note_id") is None:
                continue
            if c.get("fallback") and c["note_id"] not in note_ids:
                note_ids.append(c["note_id"])
            dup = conn.execute(
                "SELECT 1 FROM comments WHERE review_id=? AND project=? AND iid=? AND note_id=? "
                "AND IFNULL(file,'')=IFNULL(?,'') AND IFNULL(line,-1)=IFNULL(?,-1) "
                "AND IFNULL(body,'')=IFNULL(?,'')",
                (review_id, project, iid, c["note_id"], c.get("file"), c.get("line"), c.get("body")),
            ).fetchone()
            if dup:
                continue
            conn.execute(
                "INSERT INTO comments(review_id, project, iid, discussion_id, note_id, file, line, rule, "
                "pass, severity, confidence, kind, body, other_mr, posted_at, posted_head, outcome) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?, 'open')",
                (review_id, project, iid, c.get("discussion_id"), c["note_id"], c.get("file"),
                 c.get("line"), c.get("rule"), c.get("pass"), c.get("severity"), c.get("confidence"),
                 c.get("kind") or "finding", c.get("body"), c.get("other_mr"), stamp, head),
            )
            count += 1
        if head and not error:
            conn.execute(
                "UPDATE mrs SET last_reviewed_head=? WHERE project=? AND iid=?", (head, project, iid)
            )

    for etype, key in (("refuted", "refuted"), ("fact", "facts")):
        stored = [{k: v for k, v in json.loads(r["payload_json"] or "{}").items() if k != "review_id"}
                  for r in conn.execute("SELECT payload_json FROM events WHERE comment_id IS NULL AND type=?", (etype,))]
        for item in result.get(key) or []:
            if not isinstance(item, dict):
                continue
            item = {k: v for k, v in item.items() if k != "review_id"}  # the id is ours, never the file's
            if item in stored:
                continue
            stored.append(item)
            conn.execute(
                "INSERT INTO events(comment_id, type, at, payload_json) VALUES (NULL, ?, ?, ?)",
                (etype, stamp, json.dumps({**item, "review_id": review_id}, sort_keys=True)),
            )

    row = conn.execute("SELECT set_id FROM reviews WHERE id=?", (review_id,)).fetchone()
    set_id = row["set_id"] if row else None
    conn.execute(
        "UPDATE reviews SET status=?, verdict=?, finished_at=?, summary_note_ids_json=?, error=? WHERE id=?",
        ("failed" if error else "done", result.get("verdict"), stamp, json.dumps(note_ids),
         error, review_id),
    )
    if set_id is not None and heads and not error:
        srow = conn.execute("SELECT last_reviewed_heads_json FROM sets WHERE id=?", (set_id,)).fetchone()
        merged = json.loads(srow["last_reviewed_heads_json"] or "{}")
        merged.update(heads)
        conn.execute(
            "UPDATE sets SET last_reviewed_heads_json=? WHERE id=?", (json.dumps(merged), set_id)
        )
    conn.commit()
    return count


# ---------- auto reviews: record posts, the review model never does ----------
# The review runs with a read-only token inside a sandbox and only writes a result file. `run-review` then calls
# record with the review id from its own argv. Everything in the file is untrusted (MR text can steer the model),
# so every rule below is checked here before anything is posted with the write token.

class RecordRefused(Exception):
    """The review row is not one record may post for (unknown, not auto, not running, or already posting)."""


GLPAT = re.compile(r"glpat-[A-Za-z0-9_-]{20,}")
PEM = "-----BEGIN"
LONG_RUN = re.compile(r"[A-Za-z0-9+_=-]{40,}")
HEX = re.compile(r"[0-9a-fA-F]+")


def load_gitlab_script():
    """Import scripts/gitlab_review.py (fetch_mr, post_payload) as a module."""
    path = config.SKILL_DIR / "scripts" / "gitlab_review.py"
    spec = importlib.util.spec_from_file_location("gitlab_review", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    # the script reads $GITLAB_TOKEN; record posts with the Keychain write token instead, read only now
    mod.token = _write_token
    return mod


def _write_token() -> str:
    """The write token for the script: TokenExpired when missing, KeychainError for any Keychain trouble."""
    from . import gitlab

    try:
        return gitlab.get_token("write")
    except gitlab.TokenExpired:
        raise
    except Exception as exc:  # keyring backends raise their own types
        raise gitlab.WriteKeychainError(f"keychain: {exc!r}") from exc


def _ref(m: dict) -> str:
    return f"{m['project']}!{m['iid']}"


def _has_payload(payload) -> bool:
    return bool(payload) and bool(payload.get("comments") or (payload.get("summary") or "").strip())


def _without_post_results(result: dict) -> dict:
    return {**result, "mrs": [{k: v for k, v in m.items() if k != "post_result"} for m in result.get("mrs") or []]}


def _entropy(s: str) -> float:
    n = len(s)
    return -sum(c / n * math.log2(c / n) for c in Counter(s).values())


def _high_entropy(run: str) -> bool:
    """A random-looking token: mixed case and digits, not a hex SHA, not an identifier."""
    if HEX.fullmatch(run):
        return False
    classes = sum(bool(re.search(p, run)) for p in ("[a-z]", "[A-Z]", "[0-9]"))
    return classes == 3 and _entropy(run) >= 4.5


def has_secret(text: str, secrets) -> bool:
    if any(s and s in text for s in secrets):
        return True
    if GLPAT.search(text) or PEM in text:
        return True
    return any(_high_entropy(m.group()) for m in LONG_RUN.finditer(text))


def payload_has_secret(payload: dict, secrets) -> bool:
    """Scan the whole serialized payload, whatever the field types, plus each string value as written."""
    texts = [json.dumps(payload, ensure_ascii=False)]
    texts += [payload.get("summary") or ""] if isinstance(payload.get("summary"), str) else []
    for c in payload.get("comments") or []:
        texts += [v for v in c.values() if isinstance(v, str)] if isinstance(c, dict) else []
    return any(has_secret(t, secrets) for t in texts)


def _mark_failed(conn, rid: int, error: str, now: float) -> None:
    conn.rollback()
    conn.execute("UPDATE reviews SET status='failed', error=?, finished_at=? WHERE id=?", (error, _stamp(now), rid))
    conn.commit()


def _set_heads(conn, row, refs) -> None:
    """Count the heads stored when the review started as reviewed (never the heads the model wrote). No commit."""
    start = json.loads(row["heads_json"] or "{}")
    heads = {r: start[r] for r in refs if start.get(r)}
    for ref, head in heads.items():
        project, _, iid = ref.rpartition("!")
        conn.execute("UPDATE mrs SET last_reviewed_head=? WHERE project=? AND iid=?", (head, project, int(iid)))
    if row["set_id"] is not None and heads:
        srow = conn.execute("SELECT last_reviewed_heads_json FROM sets WHERE id=?", (row["set_id"],)).fetchone()
        merged = json.loads(srow["last_reviewed_heads_json"] or "{}")
        merged.update(heads)
        conn.execute("UPDATE sets SET last_reviewed_heads_json=? WHERE id=?", (json.dumps(merged), row["set_id"]))


def _advance_heads(conn, row, refs) -> None:
    _set_heads(conn, row, refs)
    conn.commit()


def _snapshot_heads(conn, row, refs) -> dict:
    mrs = {}
    for ref in refs:
        project, _, iid = ref.rpartition("!")
        r = conn.execute("SELECT last_reviewed_head FROM mrs WHERE project=? AND iid=?", (project, int(iid))).fetchone()
        mrs[ref] = r["last_reviewed_head"] if r else None
    srow = (conn.execute("SELECT last_reviewed_heads_json FROM sets WHERE id=?", (row["set_id"],)).fetchone()
            if row["set_id"] is not None else None)
    return {"mrs": mrs, "set": srow["last_reviewed_heads_json"] if srow else None}


def _restore_heads(conn, row, snap: dict) -> None:
    """Nothing landed: the heads go back to what they were and the review is marked `nothing_landed`, so the
    dashboard Retry may clear it although posted_at is set (select.failed_at_heads blocks it until then)."""
    conn.execute("UPDATE reviews SET nothing_landed=1 WHERE id=?", (row["id"],))
    for ref, head in snap["mrs"].items():
        project, _, iid = ref.rpartition("!")
        conn.execute("UPDATE mrs SET last_reviewed_head=? WHERE project=? AND iid=?", (head, project, int(iid)))
    if row["set_id"] is not None and snap["set"] is not None:
        conn.execute("UPDATE sets SET last_reviewed_heads_json=? WHERE id=?", (snap["set"], row["set_id"]))
    conn.commit()


# Refusals that count the start heads as reviewed (`_refuse(advance=True)`); the error starts with one of these.
# The dashboard Retry refuses them: re-opening the set would review a hand-reviewed or injected MR again.
ADVANCE_REFUSALS = ("hand-reviewed", "not-mine", "secret-in-payload")


def _refuse(conn, row, result: dict, now: float, error: str, advance: bool = False, redact: bool = False) -> int:
    """Post nothing; the review fails with `error`. `advance`: the set is not picked again at these heads."""
    out = _without_post_results(result)
    if redact:
        out = {**out, "mrs": [{**m, "payload": None} for m in out["mrs"]]}
    try:
        ingest(conn, {**out, "error": error}, now)
    except Exception:  # noqa: BLE001 - ingest has already marked the review failed; keep the refusal reason
        _mark_failed(conn, row["id"], error, now)
    if advance:
        _advance_heads(conn, row, [_ref(m) for m in out["mrs"]])
    return 0


COMMENT_STR = ("file", "body", "rule", "pass", "severity", "confidence", "kind")
COMMENT_KEYS = set(COMMENT_STR) | {"line", "old_line", "other_mr"}
KINDS = {"finding", "question"}


def _int_or_none(v) -> bool:
    return v is None or (isinstance(v, int) and not isinstance(v, bool))


def _comment_error(c) -> str | None:
    if not isinstance(c, dict):
        return "a comment is not an object"
    extra = sorted(set(c) - COMMENT_KEYS)
    if extra:
        return f"unknown comment keys {extra}"
    bad = [k for k in COMMENT_STR if not isinstance(c.get(k), str)]
    if bad:
        return f"comment fields must be strings: {bad}"
    if c["kind"] not in KINDS:
        return f"comment kind must be one of {sorted(KINDS)}"
    if not _int_or_none(c.get("line")) or not _int_or_none(c.get("old_line")):
        return "comment line/old_line must be integers or null"
    if not (c.get("other_mr") is None or isinstance(c.get("other_mr"), str)):
        return "comment other_mr must be a string or null"
    return None


def _payload_error(payload) -> str | None:
    """The exact payload schema: anything else fails the review before any check or POST."""
    if payload is None:
        return None
    if not isinstance(payload, dict):
        return "payload is not an object"
    extra = sorted(set(payload) - {"comments", "summary"})
    if extra:
        return f"unknown payload keys {extra}"
    if not isinstance(payload.get("comments", []), list):
        return "comments must be a list"
    if not isinstance(payload.get("summary", ""), str):
        return "summary must be a string"
    for c in payload.get("comments", []):
        err = _comment_error(c)
        if err:
            return err
    return None


def _shape_error(result) -> str | None:
    if not isinstance(result, dict):
        return "invalid-result: not a JSON object"
    members = result.get("mrs")
    if not isinstance(members, list) or not members:
        return "invalid-result: mrs must be a non-empty list"
    for m in members:
        if not isinstance(m, dict) or not isinstance(m.get("project"), str) or not str(m.get("iid", "")).isdigit():
            return "invalid-result: every member needs project and iid"
        err = _payload_error(m.get("payload"))
        if err:
            return f"invalid-result: {m['project']}!{m['iid']}: {err}"
    return None


def _review_row(conn, review_id: int):
    row = conn.execute("SELECT * FROM reviews WHERE id=?", (review_id,)).fetchone()
    if row is None:
        raise RecordRefused(f"no review {review_id}")
    if row["kind"] != "auto" or row["status"] != "running" or row["posted_at"]:
        raise RecordRefused(f"review {review_id} is {row['kind']}/{row['status']}"
                            f"{', posting already started' if row['posted_at'] else ''}; not posting")
    return row


class _PostLog:
    """Wrap the script's http(): count POSTs that landed and keep the failures that lost text.

    A refused inline discussion is not an error by itself: post_payload always falls back to a file-level note
    for it, and a failed note (fallback or summary) is recorded here.
    """

    def __init__(self, gl):
        self.ok, self.errors, self.inline_failed, self._http = 0, [], 0, gl.http
        self.unauthorized = False  # any 401: the write token is expired or revoked

        def http(method, url, body=None):
            code, out = self._http(method, url, body)
            if code == 401:
                self.unauthorized = True
            if method == "POST":
                if code < 300:
                    self.ok += 1
                elif url.endswith("/discussions"):
                    self.inline_failed += 1
                else:
                    self.errors.append(f"HTTP {code} on {url.rsplit('/', 1)[-1]}")
            return code, out

        gl.http = http


def record_file(conn, review_id: int, path, now: float, gl=None, secrets=None) -> int:
    """`mr-auto record --review-id <id> <path>`: a missing or unreadable file fails the review, never strands it."""
    try:
        with open(path, encoding="utf-8") as fh:
            result = json.load(fh)
    except (OSError, ValueError) as exc:
        _review_row(conn, review_id)
        _mark_failed(conn, review_id, f"invalid-result: {path}: {exc.__class__.__name__}: {exc}", now)
        return 0
    return post_and_ingest(conn, review_id, result, now, gl=gl, secrets=secrets)


def post_and_ingest(conn, review_id: int, result, now: float, gl=None, secrets=None) -> int:
    """Auto path of `mr-auto record`: check every rule, post each marked member's payload, persist, ingest.

    `review_id` comes from run-review's argv; the file's own review_id must match or be absent. Refusals post
    nothing and fail the review with the reason. Not-mine and secret refusals also count the start heads as
    reviewed, so an injected MR is not re-reviewed every tick. "Posting started" (posted_at) is committed before
    the first POST and is never undone: record never posts twice for one review.
    """
    row = _review_row(conn, review_id)
    shape = _shape_error(result)
    if shape:
        _mark_failed(conn, review_id, shape, now)
        return 0
    if result.get("review_id") not in (None, review_id):
        _mark_failed(conn, review_id, f"review-id-mismatch: file says {result.get('review_id')!r}", now)
        return 0
    result = {**result, "review_id": review_id}
    members = result["mrs"]
    refs = [_ref(m) for m in members]
    if any("post_result" in m for m in members):
        return _refuse(conn, row, result, now, "post_result is not accepted in auto results; record posts")
    dups = sorted({r for r in refs if refs.count(r) > 1})
    if dups:
        return _refuse(conn, row, result, now, f"duplicate-ref: {', '.join(dups)}")
    start = json.loads(row["heads_json"] or "{}")
    unknown = [r for r in refs if r not in start]
    if unknown:
        return _refuse(conn, row, result, now, f"unknown-ref: {', '.join(unknown)} not in this review")
    if result.get("error"):
        return ingest(conn, {**_without_post_results(result), "error": str(result["error"])}, now)

    mine = set(json.loads(row["mine_refs_json"] or "[]"))
    to_post = [r for r, m in zip(refs, members) if _has_payload(m.get("payload"))]
    foreign = sorted(set(to_post) - mine)
    if foreign:
        return _refuse(conn, row, result, now, f"not-mine: {', '.join(foreign)} not marked as the user's in this review",
                       advance=True)
    from . import gitlab

    gl = gl or load_gitlab_script()
    log = _PostLog(gl)
    snap = _snapshot_heads(conn, row, refs)
    try:
        if secrets is None:
            secrets = _known_tokens()
        if any(payload_has_secret(m["payload"], secrets) for m in members if m.get("payload")):
            return _refuse(conn, row, result, now, "secret-in-payload", advance=True, redact=True)
        wrong = [r for r, m in zip(refs, members) if not start.get(r) or m.get("head_sha") != start[r]]
        if wrong:
            return _refuse(conn, row, result, now, f"head-mismatch: {', '.join(wrong)} head_sha is not the head "
                                                   "the review started at")
        metas = {}
        for ref, m in zip(refs, members):
            try:
                meta = gl.fetch_mr(m["project"], int(m["iid"]))
            except SystemExit as exc:  # the script's die()
                if log.unauthorized:
                    return _credential_failure(conn, row, now, "write-token")
                return _refuse(conn, row, result, now, f"fetch-failed: {ref}: {exc}")
            if meta.get("head_sha") != start[ref]:
                # not a failure: the new head is reviewed once it settles (select.failed_at_heads ignores it)
                _refuse(conn, row, result, now, "head-moved")
                conn.execute("UPDATE reviews SET status='skipped-head-moved' WHERE id=?", (review_id,))
                conn.commit()
                return 0
            metas[ref] = meta
        if to_post:
            # every mine member: a hand review on one member of the set is a hand review of the set
            hand = _hand_reviewed(conn, gl, row, [metas[r] for r in refs if r in mine])
            if hand:
                return _refuse(conn, row, result, now, "hand-reviewed", advance=True)
            # one transaction, before the first POST: if the process dies while posting (the reaper, a crash), the
            # set already counts as reviewed at these heads and no new review can post them again. Only for a
            # review that is still running and unposted (the reaper may have stalled it meanwhile).
            cur = conn.execute("UPDATE reviews SET posted_at=? WHERE id=? AND status='running' AND posted_at IS NULL",
                               (_stamp(now), review_id))
            if cur.rowcount != 1:
                conn.rollback()
                raise RecordRefused(f"review {review_id} changed while recording (stalled or posting); not posting")
            _set_heads(conn, row, refs)
            conn.commit()

        out = _without_post_results(result)
        try:
            for ref, m in zip(refs, out["mrs"]):
                if ref in to_post:
                    m["post_result"] = gl.post_payload(metas[ref], m["payload"])
                else:
                    m["post_result"] = {"posted": [], "summary_note_id": None, "head_sha": metas[ref]["head_sha"]}
                _save_copy(out)  # every post result is on disk before any DB row
        except (gitlab.TokenExpired, gitlab.KeychainError):
            raise
        except BaseException as exc:
            _mark_failed(conn, review_id, f"post crashed after posting started: {exc!r}", now)
            if not log.ok:
                _restore_heads(conn, row, snap)
            raise
    except _HandCheckFailed as exc:
        return _refuse(conn, row, result, now, f"fetch-failed: {exc}")
    except gitlab.TokenExpired:
        return _credential_failure(conn, row, now, "write-token", snap if not log.ok else None)
    except gitlab.WriteKeychainError:
        return _credential_failure(conn, row, now, "write-keychain", snap if not log.ok else None)
    except gitlab.KeychainError:
        return _credential_failure(conn, row, now, "keychain", snap if not log.ok else None)
    if log.errors:
        error = "write-token" if log.unauthorized else "post-failed: " + "; ".join(log.errors)
        n = ingest(conn, {**out, "error": error}, now)
        if not log.ok:
            _restore_heads(conn, row, snap)
        if log.unauthorized:
            db.set_state(conn, "paused_reason", "write-token")
        return n
    return ingest(conn, out, now)


def _credential_failure(conn, row, now: float, reason: str, snap: dict | None = None) -> int:
    """No usable write token (`write-token`), the Keychain refusing the write token's item (`write-keychain`) or
    any other Keychain trouble (`keychain`): the review fails with that reason,
    the service pauses with it (the dashboard banner), and heads are restored when posting had started and nothing
    landed. Never leaves the review running."""
    _mark_failed(conn, row["id"], reason, now)
    if snap is not None and conn.execute("SELECT posted_at FROM reviews WHERE id=?", (row["id"],)).fetchone()[0]:
        _restore_heads(conn, row, snap)
    db.set_state(conn, "paused_reason", reason)
    return 0


class _HandCheckFailed(Exception):
    """The discussions needed for the hand-review check could not be read."""


def _discussions(gl, meta: dict) -> list:
    from . import gitlab

    out, page = [], 1
    while True:
        url = (f"{gl.BASE}/projects/{meta['encoded']}/merge_requests/{meta['mr_iid']}/discussions"
               f"?per_page=100&page={page}")
        code, data = gl.http("GET", url)
        if code == 401:
            raise gitlab.TokenExpired("401 from GitLab")
        if code >= 300 or not isinstance(data, list):
            raise _HandCheckFailed(f"{meta['project_path']}!{meta['mr_iid']}: discussions HTTP {code}")
        out += data
        if len(data) < 100:
            return out
        page += 1


def _hand_reviewed(conn, gl, row, metas: list[dict]) -> bool:
    """the user started a thread on a member after this review started, and no auto review posted it: a hand review
    landed meanwhile, so posting now would review the MR twice. Notes recorded by the hand path still count."""
    from . import select

    since = datetime.fromisoformat(row["started_at"]).timestamp() if row["started_at"] else 0.0
    known = select.known_note_ids(conn, auto_only=True)
    return any(select.hand_reviewed_at_head(_discussions(gl, meta), since, known) for meta in metas)


def _known_tokens() -> list[str]:
    """Both token values, for the secret scan. A missing one is skipped; Keychain trouble is KeychainError
    (WriteKeychainError for the write token's item)."""
    from . import gitlab

    tokens = []
    for kind in gitlab.KEYRING_ACCOUNTS:
        try:
            tokens.append(gitlab.get_token(kind))
        except gitlab.TokenExpired:
            pass
        except Exception as exc:  # keyring backends raise their own types
            error = gitlab.WriteKeychainError if kind == "write" else gitlab.KeychainError
            raise error(f"keychain ({kind}): {exc!r}") from exc
    return tokens
