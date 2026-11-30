#!/usr/bin/env python3
"""
GitLab MR review helper for gitlab.example.com.

Usage:
    gitlab_review.py fetch <mr-url-or-shortform>
        Prints JSON to stdout:
        {
          "project_path": "...",
          "encoded": "...",
          "mr_iid": 42,
          "title": "...",
          "author": "...",
          "base_sha": "...",
          "start_sha": "...",
          "head_sha": "...",
          "changes": [{"old_path": "...", "new_path": "...", "new_file": false, "diff": "..."}, ...]
        }

    gitlab_review.py post <mr-url-or-shortform> <payload.json> [--out <result.json>]
        Posts inline discussions + a summary note; prints the result JSON,
        and with --out also writes exactly that JSON to <result.json>.
        payload.json shape:
        {
          "comments": [
            {"file": "src/Foo.php", "line": 30, "body": "...", "old_line": null}
          ],
          "summary": "**Verdict**: ⚠️ Needs Changes\n..."
        }
        - `line` is the new-file line. Use `old_line` ONLY for deleted-line
          comments (file-level fallback handled automatically when both are null).

Requires env var:  GITLAB_TOKEN
Optional env var:  GITLAB_HOST  (default: gitlab.example.com)
"""

from __future__ import annotations

import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request


HOST = os.environ.get("GITLAB_HOST", "gitlab.example.com")
BASE = f"https://{HOST}/api/v4"


def die(msg: str, code: int = 1) -> None:
    print(f"error: {msg}", file=sys.stderr)
    sys.exit(code)


def token() -> str:
    t = os.environ.get("GITLAB_TOKEN")
    if not t:
        die("GITLAB_TOKEN not set in environment")
    return t


def parse_mr(arg: str) -> tuple[str, int]:
    """Accepts:
       - https://<host>/<group>/<project>/-/merge_requests/<iid>
       - <group>/<project> !<iid>
       - <group>/<project>!<iid>
    Returns (project_path, mr_iid).
    """
    arg = arg.strip()
    m = re.match(r"https?://[^/]+/(.+?)/-/merge_requests/(\d+)", arg)
    if m:
        return m.group(1), int(m.group(2))
    m = re.match(r"^(\S+?)\s*!\s*(\d+)$", arg)
    if m:
        return m.group(1), int(m.group(2))
    die(f"could not parse MR reference: {arg!r}")
    return "", 0  # unreachable


def encode_path(p: str) -> str:
    return urllib.parse.quote(p, safe="")


def http(method: str, url: str, body: dict | None = None) -> tuple[int, dict | list | str]:
    data = json.dumps(body).encode() if body is not None else None
    headers = {"PRIVATE-TOKEN": token()}
    if body is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        resp = urllib.request.urlopen(req, timeout=60)  # never hang record (or the hand path) on GitLab
        raw = resp.read().decode()
        try:
            return resp.status, json.loads(raw)
        except json.JSONDecodeError:
            return resp.status, raw
    except urllib.error.HTTPError as e:
        raw = e.read().decode()
        try:
            return e.code, json.loads(raw)
        except json.JSONDecodeError:
            return e.code, raw


def fetch_mr(project_path: str, iid: int) -> dict:
    enc = encode_path(project_path)
    code, meta = http("GET", f"{BASE}/projects/{enc}/merge_requests/{iid}")
    if code >= 300 or not isinstance(meta, dict):
        die(f"failed to fetch MR meta ({code}): {meta}")
    code, changes = http("GET", f"{BASE}/projects/{enc}/merge_requests/{iid}/changes")
    if code >= 300 or not isinstance(changes, dict):
        die(f"failed to fetch MR changes ({code}): {changes}")
    diff_refs = meta.get("diff_refs") or {}
    return {
        "project_path": project_path,
        "encoded": enc,
        "mr_iid": iid,
        "title": meta.get("title"),
        "description": meta.get("description"),
        "author": (meta.get("author") or {}).get("username"),
        "state": meta.get("state"),
        "web_url": meta.get("web_url"),
        "base_sha": diff_refs.get("base_sha"),
        "start_sha": diff_refs.get("start_sha"),
        "head_sha": diff_refs.get("head_sha"),
        "changes": [
            {
                "old_path": c.get("old_path"),
                "new_path": c.get("new_path"),
                "new_file": c.get("new_file", False),
                "deleted_file": c.get("deleted_file", False),
                "renamed_file": c.get("renamed_file", False),
                "diff": c.get("diff", ""),
            }
            for c in (changes.get("changes") or [])
        ],
    }


def post_inline(meta: dict, file: str, new_line: int | None, body: str,
                old_line: int | None = None) -> tuple[bool, str, int | None]:
    enc = meta["encoded"]
    iid = meta["mr_iid"]
    position = {
        "base_sha": meta["base_sha"],
        "start_sha": meta["start_sha"],
        "head_sha": meta["head_sha"],
        "position_type": "text",
        "new_path": file,
        "old_path": file,
    }
    if new_line is not None:
        position["new_line"] = int(new_line)
    if old_line is not None:
        position["old_line"] = int(old_line)
    code, out = http(
        "POST",
        f"{BASE}/projects/{enc}/merge_requests/{iid}/discussions",
        {"body": body, "position": position},
    )
    if code >= 300:
        return False, f"HTTP {code}: {out}", None
    if isinstance(out, dict):
        notes = out.get("notes") or []
        note_id = notes[0].get("id") if notes and isinstance(notes[0], dict) else None
        return True, out.get("id", "?"), note_id
    return True, str(out), None


def post_note(meta: dict, body: str) -> tuple[bool, str, int | None]:
    enc = meta["encoded"]
    iid = meta["mr_iid"]
    code, out = http(
        "POST",
        f"{BASE}/projects/{enc}/merge_requests/{iid}/notes",
        {"body": body},
    )
    if code >= 300:
        return False, f"HTTP {code}: {out}", None
    if isinstance(out, dict):
        return True, str(out.get("id", "?")), out.get("id")
    return True, str(out), None


def cmd_fetch(args: list[str]) -> None:
    if len(args) != 1:
        die("usage: gitlab_review.py fetch <mr-url-or-shortform>")
    project, iid = parse_mr(args[0])
    meta = fetch_mr(project, iid)
    json.dump(meta, sys.stdout, ensure_ascii=False, indent=2)
    sys.stdout.write("\n")


def cmd_post(args: list[str]) -> None:
    out_path = None
    if "--out" in args:
        i = args.index("--out")
        if i + 1 >= len(args):
            die("--out needs a path")
        out_path = args[i + 1]
        args = args[:i] + args[i + 2:]
    if len(args) != 2:
        die("usage: gitlab_review.py post <mr-url-or-shortform> <payload.json> [--out <result.json>]")
    project, iid = parse_mr(args[0])
    payload_path = args[1]
    try:
        with open(payload_path, "r", encoding="utf-8") as fh:
            payload = json.load(fh)
    except (OSError, json.JSONDecodeError) as e:
        die(f"could not read payload {payload_path}: {e}")

    meta = fetch_mr(project, iid)
    if not meta["head_sha"]:
        die("MR has no diff_refs (closed/empty?)")
    result = post_payload(meta, payload)
    text = json.dumps(result, ensure_ascii=False, indent=2) + "\n"
    sys.stdout.write(text)  # first: the posts are done, never lose their ids
    if out_path:
        with open(out_path, "w", encoding="utf-8") as fh:
            fh.write(text)


def post_payload(meta: dict, payload: dict) -> dict:
    """Post a payload's inline comments, the fallback note and the summary; return the result dict.

    Also used by `mr-auto record`, which imports this script: the auto review model never posts.
    """
    posted_inline = 0
    failed_inline: list[dict] = []
    fallback_notes: list[str] = []
    posted: list[dict] = []
    fallback_entries: list[dict] = []
    echo_keys = ("rule", "pass", "severity", "confidence", "kind", "other_mr", "body")

    def entry(c: dict, line, discussion_id, note_id, fallback: bool) -> dict:
        e = {"file": c.get("file"), "line": line, "discussion_id": discussion_id,
             "note_id": note_id, "fallback": fallback}
        for k in echo_keys:
            if k in c:
                e[k] = c[k]
        return e

    for c in payload.get("comments", []) or []:
        file = c.get("file")
        new_line = c.get("line")
        old_line = c.get("old_line")
        body = c.get("body", "").strip()
        if not file or not body:
            print(f"skip: missing file/body in {c}", file=sys.stderr)
            continue
        if new_line is None and old_line is None:
            # file-level: fall back to plain note
            fallback_notes.append(f"**`{file}`**: {body}")
            fallback_entries.append(entry({**c, "body": body}, None, None, None, True))
            continue
        ok, info, note_id = post_inline(meta, file, new_line, body, old_line)
        if ok:
            posted_inline += 1
            posted.append(entry({**c, "body": body}, new_line or old_line, info, note_id, False))
            print(f"  ✓ {file}:{new_line or old_line} → {info}", file=sys.stderr)
        else:
            print(f"  ✗ {file}:{new_line or old_line} — {info}", file=sys.stderr)
            failed_inline.append({"file": file, "line": new_line or old_line, "body": body, "error": info})
            # Pinning often fails when the line isn't in the diff hunk —
            # fall back to a plain note so the feedback isn't lost.
            fallback_notes.append(f"**`{file}:{new_line or old_line}`**: {body}")
            fallback_entries.append(entry({**c, "body": body}, new_line or old_line, None, None, True))

    if fallback_notes:
        combined = "### File-level / unpinnable notes\n\n" + "\n\n".join(f"- {n}" for n in fallback_notes)
        ok, info, fb_id = post_note(meta, combined)
        if ok:
            for e in fallback_entries:
                e["note_id"] = fb_id
            posted.extend(fallback_entries)
        print(f"  {'✓' if ok else '✗'} fallback note → {info}", file=sys.stderr)

    summary = (payload.get("summary") or "").strip()
    summary_note_id = None
    if summary:
        ok, info, sid = post_note(meta, summary)
        if ok:
            summary_note_id = sid
        print(f"  {'✓' if ok else '✗'} summary note → {info}", file=sys.stderr)

    return {
        "mr": meta["web_url"],
        "inline_posted": posted_inline,
        "inline_failed": len(failed_inline),
        "fallback_notes": len(fallback_notes),
        "summary_posted": bool(summary),
        "failures": failed_inline,
        "posted": posted,
        "summary_note_id": summary_note_id,
        "head_sha": meta["head_sha"],
    }


def main() -> None:
    if len(sys.argv) < 2:
        print(__doc__, file=sys.stderr)
        sys.exit(2)
    cmd = sys.argv[1]
    args = sys.argv[2:]
    if cmd == "fetch":
        cmd_fetch(args)
    elif cmd == "post":
        cmd_post(args)
    elif cmd in ("-h", "--help", "help"):
        print(__doc__)
    else:
        die(f"unknown command: {cmd}")


if __name__ == "__main__":
    main()
