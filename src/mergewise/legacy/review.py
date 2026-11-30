"""Review tick: poll GitLab for MRs I review, expand cross-repo sets, start at most one review."""
import json
import sqlite3
from datetime import datetime

from . import config, gitlab, runner as runner_mod, select, sets
from .db import get_state, set_state


def _excluded(mr: dict) -> bool:
    """Drafts are not reviewed. MRs I authored are: I ask for a review of my own work by adding myself as reviewer."""
    return bool(mr.get("draft"))


def _note_error(conn: sqlite3.Connection, now: float, what: str, exc: Exception,
                result: str = "expansion-skipped") -> None:
    stamp = datetime.fromtimestamp(now).isoformat()
    conn.execute(
        "INSERT INTO runs(job, started_at, finished_at, result, error) VALUES ('tick-review', ?, ?, ?, ?)",
        (stamp, stamp, result, f"{what}: {exc}"),
    )
    conn.commit()


def _counts_as_failure(exc: Exception) -> bool:
    """404/403 are definitive (gone or not visible: not a member); anything else leaves the view incomplete."""
    return not (isinstance(exc, gitlab.GitLabError) and exc.status in (403, 404))


def _expand(conn, client, mine: list[dict], now: float) -> tuple[list[dict], set[str]]:
    """Other-repo MRs that belong to the same sets as mine. A failed call is recorded and skipped.

    Returns the members found and what a failed call left unknown: the project searched or linked, and the mine
    MR whose search or link failed ("project" and "group/project!iid" strings in one set).
    """
    # projects with an open MR (mine are stored as open just before this) or with any MR whose head was seen in
    # the last EXPANSION_LOOKBACK_S: a sibling repo with no open MR right now is still searched while it was
    # active recently, and the calls per tick stay bounded as history grows (head_seen_at is epoch text)
    known = {r["project"] for r in conn.execute(
        "SELECT DISTINCT project FROM mrs WHERE state = 'opened' OR CAST(head_seen_at AS REAL) >= ?",
        (now - config.EXPANSION_LOOKBACK_S,)).fetchall()}
    for m in mine:
        known |= {select.split_ref(r)[0] for r in sets.linked_refs(f"{m.get('title') or ''}\n{m.get('description') or ''}")}
    found: dict[str, dict] = {}
    failed: set[str] = set()
    seen = {sets.mr_ref(m) for m in mine}
    for m in mine:
        ref = sets.mr_ref(m)
        project = select.split_ref(ref)[0]
        branch = m.get("source_branch")
        if branch:
            for other in sorted(known - {project}):
                try:
                    for o in client.search_mrs(other, branch):
                        found.setdefault(sets.mr_ref(o), o)
                except (gitlab.GitLabError, OSError) as exc:
                    if _counts_as_failure(exc):
                        failed |= {other, ref}
                    _note_error(conn, now, f"search {other}@{branch}", exc)
        text = f"{m.get('title') or ''}\n{m.get('description') or ''}"
        for lref in sorted(sets.linked_refs(text)):
            if lref in seen or lref in found:
                continue
            p, iid = select.split_ref(lref)
            try:
                o = client.mr(p, iid)
            except (gitlab.GitLabError, OSError) as exc:
                if _counts_as_failure(exc):
                    failed |= {p, ref}
                _note_error(conn, now, f"mr {lref}", exc)
                continue
            if o.get("state") == "opened":
                o.setdefault("references", {"full": lref})
                found[lref] = o
    return [o for r, o in found.items() if r not in seen], failed


def _pushed_at(client, project: str, iid: int, head: str) -> float | None:
    """When `head` was pushed to the MR (its diff version's created_at), None when unknown. Any failure but a dead
    token or Keychain falls back (the caller uses now: the settle window then starts when the service saw it)."""
    try:
        versions = client.mr_versions(project, iid)
    except (gitlab.TokenExpired, gitlab.KeychainError):
        raise
    except Exception:  # noqa: BLE001 - GitLab/network/parse trouble: fall back to now
        return None
    return select.push_time(versions, head)


BACKFILL_KEY = "settle_backfill_v1"


def _backfill_settle(conn, client, now: float, fetched: set) -> None:
    """Once: open rows not reviewed at their head get head_seen_at from their head's push time, so an MR the
    service first saw before push times were used is not held by that later first sighting. A row whose versions
    cannot be read keeps its value. `fetched`: refs already looked up this tick."""
    if get_state(conn, BACKFILL_KEY):
        return
    rows = conn.execute("SELECT project, iid, head_sha FROM mrs WHERE state='opened' AND head_sha IS NOT NULL "
                        "AND (last_reviewed_head IS NULL OR last_reviewed_head != head_sha)").fetchall()
    for r in rows:
        if f"{r['project']}!{r['iid']}" in fetched:
            continue
        pushed = _pushed_at(client, r["project"], r["iid"], r["head_sha"])
        if pushed is not None:
            conn.execute("UPDATE mrs SET head_seen_at=? WHERE project=? AND iid=? AND head_sha=?",
                         (min(pushed, now), r["project"], r["iid"], r["head_sha"]))
            conn.commit()  # before the next GitLab call
    set_state(conn, BACKFILL_KEY, datetime.fromtimestamp(now).isoformat())


def _pushed_at_fn(client, fetched: set):
    def pushed_at(project, iid, head):
        fetched.add(f"{project}!{iid}")
        return _pushed_at(client, project, iid, head)
    return pushed_at


def _gather(conn, client, now, fetched: set | None = None):
    fetched = set() if fetched is None else fetched
    pushed_at = _pushed_at_fn(client, fetched)
    mine = [m for m in client.reviewer_mrs(config.USER_ID) if not _excluded(m)]
    select.upsert_mrs(conn, mine, now, mine=True, pushed_at=pushed_at)
    mine_refs = {sets.mr_ref(m) for m in mine}
    members, failed = _expand(conn, client, mine, now)
    select.upsert_mrs(conn, members, now, mine=False, pushed_at=pushed_at)
    open_refs = mine_refs | {sets.mr_ref(m) for m in members if m.get("state") == "opened"}
    if failed:
        # an incomplete view must not close (and so shrink) sets: keep every known read-only member open
        open_refs |= {select.ref_of(r) for r in select.open_rows(conn) if not r["is_mine_reviewer"]}
    select.mark_closed(conn, open_refs)
    rows = select.open_rows(conn)
    return select.groups(rows), rows, failed


def baseline_now(conn, client, now) -> int:
    """Fetch the current open MRs and record them as already reviewed (go-live)."""
    _gather(conn, client, now)
    return select.baseline(conn, now)


def _record_heads(conn, key: str, refs: list[str]) -> None:
    """Remember the heads of a set skipped as hand-reviewed so it is not due again until a new push."""
    heads = {}
    for ref in refs:
        project, iid = select.split_ref(ref)
        heads[ref] = conn.execute("SELECT head_sha FROM mrs WHERE project=? AND iid=?", (project, iid)).fetchone()[0]
    conn.execute(
        "INSERT INTO sets(key, members_json, last_reviewed_heads_json, created_at) VALUES (?,?,?,?) "
        "ON CONFLICT(key) DO UPDATE SET members_json=excluded.members_json, "
        "last_reviewed_heads_json=excluded.last_reviewed_heads_json",
        (key, json.dumps(refs), json.dumps(heads), datetime.now().isoformat()),
    )


def _head(conn, ref: str) -> str | None:
    project, iid = select.split_ref(ref)
    row = conn.execute("SELECT head_sha FROM mrs WHERE project=? AND iid=?", (project, iid)).fetchone()
    return row["head_sha"] if row else None


def _refetch_forced(conn, client, now, fetched: set) -> set[str]:
    """The Review now requests still standing: one per open MR of mine, made at the head it has now.

    Dropped: an MR no longer open or mine; a request used up or too old (select.force_expired); a request whose
    MR's head moved from the head it was made at (the new head waits the settle window). Each MR's head is
    re-fetched first, so a push the reviewer list has not caught up with is seen. A failed fetch (but a dead token
    or Keychain) keeps the listed head."""
    forced = select.forced_refs(conn)
    if not forced:
        return set()
    mine = {select.ref_of(r) for r in select.open_rows(conn) if r["is_mine_reviewer"]}
    reqs = {ref: select.force_request(conn, ref) for ref in forced & mine}
    gone = {ref for ref, req in reqs.items() if select.force_expired(conn, ref, req, now)}
    select.clear_force(conn, (forced - mine) | gone)
    keep = set()
    for ref in sorted(set(reqs) - gone):
        project, iid = select.split_ref(ref)
        conn.commit()  # no write transaction across the GitLab call
        try:
            mr = client.mr(project, iid)
        except (gitlab.TokenExpired, gitlab.KeychainError):
            raise
        except Exception as exc:  # noqa: BLE001 - GitLab/network trouble: review the head the list gave
            _note_error(conn, now, f"mr {ref}", exc, result="force-refetch-failed")
        else:
            if mr.get("state") != "opened" or _excluded(mr):
                select.clear_force(conn, [ref])
                continue
            mr.setdefault("references", {"full": ref})
            select.upsert_mrs(conn, [mr], now, mine=True, pushed_at=_pushed_at_fn(client, fetched))
        if _head(conn, ref) != reqs[ref].get("head"):
            select.clear_force(conn, [ref])
            continue
        keep.add(ref)
    return keep


def _blocked(refs: list[str], failed: set[str]) -> bool:
    """A set the incomplete view may have cut short: a member from a project, or a mine MR, whose expansion failed."""
    return any(ref in failed or select.split_ref(ref)[0] in failed for ref in refs)


def _tick(conn, client, now, runner, dry_run) -> dict:
    if not dry_run:
        runner.reap(conn, now)

    fetched: set[str] = set()
    groups, rows, failed = _gather(conn, client, now, fetched)
    result = {"seen": len(rows), "due": [], "started": None, "blocked": []}

    if not get_state(conn, "baseline_done"):
        if dry_run:
            result["would_baseline"] = True
        else:
            select.baseline(conn, now)
        return result
    if dry_run:
        result["would_baseline"] = False

    _backfill_settle(conn, client, now, fetched)
    by_key = {sets.set_key(g): g for g in groups}
    forced = _refetch_forced(conn, client, now, fetched)
    for refs in groups:
        hit = forced.intersection(refs)
        st = select.set_status(conn, refs, now, forced=True) if hit else None
        if hit and (st is None or st[0] in ("reviewed", "failed")):
            # refused for good at these heads: a standing request would skip the settle window on the next push
            select.clear_force(conn, hit)
            forced -= hit
    due = select.due_sets(conn, groups, now, forced)
    known = select.known_note_ids(conn)
    remaining = []
    for key in due:
        refs = by_key[key]
        is_forced = bool(forced.intersection(refs))
        skip_all = True
        for ref in refs:
            project, iid = select.split_ref(ref)
            row = conn.execute("SELECT * FROM mrs WHERE project=? AND iid=?", (project, iid)).fetchone()
            if row["head_sha"] == row["last_reviewed_head"] and not (
                    is_forced and select.baseline_only(conn, ref, row["head_sha"])):
                continue  # reviewed at this head (forced: a go-live baseline is not a review; hand review still wins)
            if select.hand_reviewed_at_head(client.discussions(project, iid), select.seen_at(row, now), known):
                conn.execute("UPDATE mrs SET last_reviewed_head=? WHERE project=? AND iid=?",
                             (row["head_sha"], project, iid))
                conn.commit()  # before the next member's discussions call: no write transaction across GitLab
            else:
                skip_all = False
        if skip_all:
            _record_heads(conn, key, refs)
            select.clear_force(conn, forced.intersection(refs))
        conn.commit()
        if not skip_all:
            remaining.append(key)
    result["due"] = remaining
    result["blocked"] = [key for key in remaining if _blocked(by_key[key], failed)]
    startable = [key for key in remaining if key not in result["blocked"]]
    paused = get_state(conn, "paused_reason")
    if paused in ("write-token", "write-keychain"):
        result["paused"] = paused  # record could not post: start nothing until the write token works again
        startable = []
    if startable and not dry_run:
        key = startable[0]
        try:
            runner.start(conn, key, by_key[key], now)
            result["started"] = key
        except runner_mod.RunnerBusy:
            pass  # a Review now request stays and starts first on a later tick
        except BaseException:
            select.clear_force(conn, forced.intersection(by_key[key]))  # start stalled the review it inserted
            raise
        else:
            select.clear_force(conn, forced.intersection(by_key[key]))
    return result


def tick(conn, client, now, runner=runner_mod, dry_run=False) -> dict:
    if not dry_run:
        return _tick(conn, client, now, runner, False)
    mem = sqlite3.connect(":memory:")
    mem.row_factory = sqlite3.Row
    conn.backup(mem)
    try:
        return _tick(mem, client, now, runner, True)
    finally:
        mem.close()
