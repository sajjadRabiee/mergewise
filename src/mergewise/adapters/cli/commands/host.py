"""`mergewise host ...`: the verbs the sandboxed reviewer runs (fetch, threads, clone), straight to the code host
with the read token from its environment and never through the API; and `host post`, which the interactive skill
uses to post a payload the user picked, with the write token from the secret store."""
import json
import subprocess
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path

from mergewise.application.ports.reviewer_agent import ResultComment
from mergewise.application.use_cases.record_review import post_payload
from mergewise.domain.change_request import ChangeRef
from mergewise.domain.connection import Connection, RepoScope
from mergewise.domain.finding import Confidence, FindingKind, Severity

REVIEWER_ENV = ("MERGEWISE_READ_TOKEN", "MERGEWISE_CONNECTION_ID", "MERGEWISE_HOST_KIND", "MERGEWISE_BASE_URL")


class UsageError(Exception):
    pass


def _ref(text: str) -> ChangeRef:
    try:
        return ChangeRef.parse_key(text)
    except ValueError:
        raise UsageError(f"not a change-request key: {text!r} (use the key from the prompt)") from None


def _connection_from_api(ctx, ref: ChangeRef) -> Connection:
    conns = {c["id"]: c for c in ctx.client.call("GET", "/connections")}
    c = conns.get(ref.connection_id)
    if c is None:
        raise UsageError(f"no connection {ref.connection_id}")
    return Connection(c["id"], c["host_kind"], c["base_url"], c.get("label") or "", None, RepoScope("all"),
                      datetime.now(UTC), None, None)


def _user_host(ctx, ref: ChangeRef, kind: str):
    """Outside a review (the interactive skill): the connection from the API, the token from the secret store."""
    if ctx.environ.get("MERGEWISE_REVIEWER") == "1":
        raise UsageError(f"host {'post and approve' if kind == 'write' else kind} never run with the write token "
                         "inside a review: the service posts automatic reviews")
    conn = _connection_from_api(ctx, ref)
    token = ctx.secrets.get(ref.connection_id, kind) if ctx.secrets else None
    if not token:
        raise UsageError(f"connection {ref.connection_id} has no {kind} token")
    return ctx.host_factory(conn, token), conn, token


def _reviewer_host(ctx, ref: ChangeRef):
    """The read-side host: inside a review from MERGEWISE_* env only; outside one, through the API + secret store."""
    if not any(ctx.environ.get(k) for k in REVIEWER_ENV) and ctx.environ.get("MERGEWISE_REVIEWER") != "1":
        return _user_host(ctx, ref, "read")[0]
    missing = [k for k in REVIEWER_ENV if not ctx.environ.get(k)]
    if missing:
        raise UsageError(f"host verbs run inside a review; missing {', '.join(missing)}")
    if ref.connection_id != ctx.environ["MERGEWISE_CONNECTION_ID"]:
        raise UsageError("this review's token belongs to another connection")
    conn = Connection(ref.connection_id, ctx.environ["MERGEWISE_HOST_KIND"], ctx.environ["MERGEWISE_BASE_URL"],
                      "", None, RepoScope("all"), datetime.now(UTC), None, None)
    return ctx.host_factory(conn, ctx.environ["MERGEWISE_READ_TOKEN"])


def _ts(dt):
    return dt.isoformat() if dt else None


def fetch(ctx, args) -> int:
    ref = _ref(args.ref)
    host = _reviewer_host(ctx, ref)
    cr = host.get_change_request(ref)
    d = host.diff_refs(ref)
    changes = host.compare(ref.repo, d.start_sha or d.base_sha, d.head_sha)
    ctx.stdout.write(json.dumps({
        "ref": ref.key, "title": cr.title, "description": cr.description, "author": cr.author, "draft": cr.draft,
        "state": cr.state, "source_branch": cr.source_branch, "target_branch": cr.target_branch,
        "web_url": cr.web_url, "diff_refs": {"base_sha": d.base_sha, "start_sha": d.start_sha, "head_sha": d.head_sha},
        "changes": [{"old_path": c.old_path, "new_path": c.new_path or c.old_path, "new_file": c.new_file,
                     "deleted_file": c.deleted_file, "renamed_file": c.renamed_file, "diff": c.diff}
                    for c in changes]}, indent=2) + "\n")
    return 0


def threads(ctx, args) -> int:
    ref = _ref(args.ref)
    out = [{"id": t.id, "path": t.path, "line": t.line,
            "notes": [{"id": n.id, "author": n.author, "body": n.body, "created_at": _ts(n.created_at),
                       "system": n.system} for n in t.notes]}
           for t in _reviewer_host(ctx, ref).list_threads(ref)]
    ctx.stdout.write(json.dumps(out, indent=2) + "\n")
    return 0


def _run_git(argv, env) -> tuple[int, str]:
    proc = subprocess.run(argv, env=env, capture_output=True, text=True, check=False)
    return proc.returncode, (proc.stderr or "")[-300:]


def _git_auth_env(ctx, ref: ChangeRef) -> dict:
    """Outside a review, git over HTTPS authenticates with the read token through env config, never argv."""
    import base64

    conn = _connection_from_api(ctx, ref)
    token = ctx.secrets.get(ref.connection_id, "read") if ctx.secrets else None
    if not token:
        return {}
    basic = base64.b64encode(f"mergewise:{token}".encode()).decode()
    return {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": f"http.{conn.base_url.rstrip('/')}/.extraHeader",
            "GIT_CONFIG_VALUE_0": f"Authorization: Basic {basic}", "GIT_TERMINAL_PROMPT": "0"}


def clone(ctx, args) -> int:
    ref = _ref(args.ref)
    host = _reviewer_host(ctx, ref)
    work = Path(ctx.environ.get("MERGEWISE_WORK_DIR") or ".")
    target = work / f"{ref.repo.replace('/', '-')}-{ref.number}"
    git = ctx.git or _run_git
    env = {k: v for k, v in ctx.environ.items() if k != "MERGEWISE_READ_TOKEN"}  # git authenticates via its config
    if not ctx.environ.get("MERGEWISE_READ_TOKEN"):
        env.update(_git_auth_env(ctx, ref))
    if not target.exists():
        code, err = git(["git", "clone", "--bare", "--filter=blob:none", host.clone_url(ref.repo), str(target)], env)
        if code:
            ctx.stderr.write(f"clone failed: {err}\n")
            return 1
    head_ref = host.fetch_head_ref(ref)
    code, err = git(["git", "-C", str(target), "fetch", "origin", f"+{head_ref}:refs/mr/{ref.number}"], env)
    if code:
        ctx.stderr.write(f"fetch failed: {err}\n")
        return 1
    ctx.stdout.write(f"{target}\n")
    return 0


def _comment(c: dict) -> ResultComment:
    def enum(cls, value, default):
        try:
            return cls(value)
        except ValueError:
            return default

    return ResultComment(path=c.get("file"), line=c.get("line"), old_line=c.get("old_line"),
                         severity=enum(Severity, c.get("severity"), Severity.NIT),
                         confidence=enum(Confidence, c.get("confidence"), Confidence.MEDIUM),
                         kind=enum(FindingKind, c.get("kind"), FindingKind.FINDING), body=str(c.get("body") or ""),
                         rule=c.get("rule"), pass_=c.get("pass"), other_ref=c.get("other_ref"))


def post(ctx, args) -> int:
    ref = _ref(args.ref)
    if ctx.environ.get("MERGEWISE_REVIEWER") == "1":
        raise UsageError("host post never runs inside a review: the service posts automatic reviews")
    payload = json.loads(Path(args.payload).read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise UsageError("the payload must be a JSON object with comments and summary")
    host = _user_host(ctx, ref, "write")[0]
    diff = host.diff_refs(ref)
    out = post_payload(host, ref, diff, [_comment(x) for x in payload.get("comments") or []],
                       str(payload.get("summary") or ""))
    result = {"ref": ref.key, "head_sha": diff.head_sha, "inline_posted": len(out.inline),
              "fallback_notes": len(out.fallback_comments) if out.fallback_note else 0,
              "summary_note_id": out.summary_note.id if out.summary_note else None,
              "posted": [{"file": cm.path, "line": cm.line if cm.line is not None else cm.old_line,
                          **{k: v for k, v in asdict(note).items() if k in ("id", "thread_id", "web_url")}}
                         for cm, note in out.inline],
              "errors": out.errors + (["the write token was rejected; posting stopped"] if out.token_expired else [])}
    ctx.stdout.write(json.dumps(result, indent=2) + "\n")
    return 1 if out.errors or out.token_expired else 0


def approve(ctx, args) -> int:
    ref = _ref(args.ref)
    if ctx.environ.get("MERGEWISE_REVIEWER") == "1":
        raise UsageError("host approve never runs inside a review")
    _user_host(ctx, ref, "write")[0].approve(ref)
    ctx.stdout.write(f"approved {ref.key}\n")
    return 0
