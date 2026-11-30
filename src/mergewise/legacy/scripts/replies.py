#!/usr/bin/env python3
"""
List GitLab MR comments the reviewer should learn from.

Usage:
    replies.py --since <ISO8601> [--user-id 4242] [--project <path>] [--lookback-days 60] [--limit 200]

MRs are found independently of --since: every MR the user commented on in the
last --lookback-days (events API), plus every MR the user authored or reviews
that was updated after --since. --since filters only the replies themselves,
so a reply that arrives today to a comment from last month is still found.

Prints a JSON array, oldest first. Each element:
    kind            "reply_to_mine" (another user's note after mine in the same thread)
                    or "on_my_mr" (another user's note on an MR I authored)
    project, iid, mr_title, mr_author, mr_url, discussion_id
    my_note_id, my_note_body   (null for on_my_mr)
    note_id, author, created_at, body, file, line

Bot authors (DevSecops1, names containing "_bot") are skipped. An MR that can
no longer be read is skipped with a line on stderr.

Requires env var:  GITLAB_TOKEN
Optional env var:  GITLAB_HOST  (default: gitlab.example.com)
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

BOT_AUTHORS = {"DevSecops1"}


def die(msg: str, code: int = 1) -> None:
    print(f"error: {msg}", file=sys.stderr)
    sys.exit(code)


def token() -> str:
    t = os.environ.get("GITLAB_TOKEN")
    if not t:
        die("GITLAB_TOKEN not set in environment")
    return t


def host() -> str:
    return os.environ.get("GITLAB_HOST", "gitlab.example.com")


class Unreadable(Exception):
    pass


def get(path: str, params: dict | None = None) -> tuple[list | dict, dict]:
    url = f"https://{host()}/api/v4/{path}"
    if params:
        url += "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={"PRIVATE-TOKEN": token()})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.loads(r.read().decode()), dict(r.headers)
    except urllib.error.HTTPError as e:
        if e.code == 401:
            die("401 from GitLab: refresh GITLAB_TOKEN and retry")
        raise Unreadable(f"{e.code} on {path}") from e
    except urllib.error.URLError as e:
        raise Unreadable(f"{e.reason} on {path}") from e


def paged(path: str, params: dict) -> list:
    out: list = []
    page = 1
    while True:
        data, headers = get(path, {**params, "per_page": 100, "page": page})
        if not isinstance(data, list):
            raise Unreadable(f"unexpected response on {path}")
        out.extend(data)
        nxt = headers.get("X-Next-Page") or headers.get("x-next-page")
        if not nxt:
            return out
        page = int(nxt)


def parse_ts(s: str) -> datetime:
    s = s.replace("Z", "+00:00")
    s = re.sub(r"([+-]\d{2})(\d{2})$", r"\1:\2", s)
    d = datetime.fromisoformat(s)
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def enc(path: str) -> str:
    return urllib.parse.quote(path, safe="")


def is_bot(username: str) -> bool:
    return username in BOT_AUTHORS or "_bot" in username.lower()


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--since", required=True)
    ap.add_argument("--user-id", type=int, default=4242)
    ap.add_argument("--project")
    ap.add_argument("--lookback-days", type=int, default=60)
    ap.add_argument("--limit", type=int, default=200)
    a = ap.parse_args()

    since = parse_ts(a.since)
    lookback = (datetime.now(timezone.utc) - timedelta(days=a.lookback_days)).date().isoformat()

    targets: dict[tuple[int, int], bool] = {}
    try:
        for e in paged(f"users/{a.user_id}/events", {"action": "commented", "after": lookback}):
            n = e.get("note") or {}
            if n.get("noteable_type") == "MergeRequest" and n.get("noteable_iid"):
                targets.setdefault((e["project_id"], n["noteable_iid"]), False)
        for key in ("author_id", "reviewer_id"):
            for m in paged("merge_requests", {key: a.user_id, "scope": "all", "updated_after": since.isoformat()}):
                targets[(m["project_id"], m["iid"])] = targets.get((m["project_id"], m["iid"]), False) or key == "author_id"
    except Unreadable as e:
        die(f"could not list merge requests: {e}")

    project_paths: dict[int, str | None] = {}

    def path_of(pid: int) -> str | None:
        if pid not in project_paths:
            try:
                p, _ = get(f"projects/{pid}")
                project_paths[pid] = p["path_with_namespace"]
            except Unreadable as e:
                print(f"skip project {pid}: {e}", file=sys.stderr)
                project_paths[pid] = None
        return project_paths[pid]

    out: list[dict] = []
    for (pid, iid), _ in targets.items():
        path = path_of(pid)
        if path is None or (a.project and path != a.project):
            continue
        try:
            mr, _ = get(f"projects/{enc(path)}/merge_requests/{iid}")
            discussions = paged(f"projects/{enc(path)}/merge_requests/{iid}/discussions", {})
        except Unreadable as e:
            print(f"skip {path}!{iid}: {e}", file=sys.stderr)
            continue
        authored = mr["author"]["id"] == a.user_id
        base = {"project": path, "iid": iid, "mr_title": mr["title"], "mr_author": mr["author"]["username"], "mr_url": mr["web_url"]}
        for d in discussions:
            notes = [n for n in d["notes"] if not n.get("system")]
            mine: dict | None = None
            for n in notes:
                pos = n.get("position") or {}
                if n["author"]["id"] == a.user_id:
                    mine = n
                    continue
                if is_bot(n["author"]["username"]) or parse_ts(n["created_at"]) <= since:
                    continue
                row = {**base, "discussion_id": d["id"], "note_id": n["id"], "author": n["author"]["username"], "created_at": n["created_at"], "body": n["body"], "file": pos.get("new_path") or pos.get("old_path"), "line": pos.get("new_line") or pos.get("old_line")}
                if mine is not None:
                    out.append({"kind": "reply_to_mine", "my_note_id": mine["id"], "my_note_body": mine["body"], **row})
                elif authored:
                    out.append({"kind": "on_my_mr", "my_note_id": None, "my_note_body": None, **row})
    out.sort(key=lambda r: r["created_at"])
    json.dump(out[: a.limit], sys.stdout, ensure_ascii=False, indent=1)
    print()


if __name__ == "__main__":
    main()
