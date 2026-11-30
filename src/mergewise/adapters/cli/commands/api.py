"""Commands that talk to the running service through the API."""
import json
from urllib.parse import quote, urlencode


def _out(ctx, data, human) -> int:
    if ctx.json:
        ctx.stdout.write(json.dumps(data, indent=2) + "\n")
    else:
        human(data)
    return 0


def status(ctx, args) -> int:
    state = ctx.client.call("GET", "/state")

    def human(s):
        svc = s["service"]
        w = ctx.stdout.write
        w(f"service: {'paused (' + str(svc['pause_reason']) + ')' if svc['paused'] else 'running'}\n")
        if svc.get("next_tick_at"):
            w(f"next check: {svc['next_tick_at']}\n")
        if svc.get("running_review_id"):
            w(f"running review: {svc['running_review_id']}\n")
        w("connections:\n")
        for c in s["connections"]:
            health = c["last_error"] or "ok"
            w(f"  {c['id']:8} {c['label']} ({c['host_kind']}, {c['account'] or '?'}) {health}\n")
        w("queue:\n")
        for q in s["queue"]:
            mark = "  (new changes)" if q.get("changed_since_review") else ""
            w(f"  {q['display_ref']:28} {q['status']:9} {q['title']}{mark}\n")
    return _out(ctx, state, human)


def check_now(ctx, args) -> int:
    ctx.client.call("POST", "/check-now")
    ctx.stdout.write("checking now\n")
    return 0


def review_now(ctx, args) -> int:
    body = {"scope": "full"} if getattr(args, "full", False) else None
    ctx.client.call("POST", f"/change-requests/{quote(args.ref, safe='')}/review-now", body)
    ctx.stdout.write(f"review requested: {args.ref}\n")
    return 0


def _read_tokens(ctx, args) -> tuple[str, str | None]:
    """Tokens come from stdin (--token-stdin, one per line) or a hidden prompt; never from argv."""
    if args.token_stdin:
        lines = [line.strip() for line in ctx.stdin.read().splitlines() if line.strip()]
        read = lines[0] if lines else ""
        write = lines[1] if args.with_write and len(lines) > 1 else None
    else:
        read = ctx.getpass("read token (read-only): ")
        write = ctx.getpass("write token (posts reviews): ") if args.with_write else None
    if not read:
        raise SystemExit("no read token given")
    return read, write


def connections_add(ctx, args) -> int:
    read, write = _read_tokens(ctx, args)
    body = {"host_kind": args.host, "base_url": args.base_url, "label": args.label, "scope": args.scope,
            "repos": list(args.repo or []), "read_token": read}
    if write:
        body["write_token"] = write
    if getattr(args, "id", None):
        body["id"] = args.id
    conn = ctx.client.call("POST", "/connections", body)
    return _out(ctx, conn, lambda c: ctx.stdout.write(
        f"added {c['id']} ({c.get('label')}); write token: {'yes' if c.get('has_write_token') else 'no'}\n"))


def connections_ls(ctx, args) -> int:
    conns = ctx.client.call("GET", "/connections")

    def human(cs):
        for c in cs:
            scope = "all repos" if c["scope"] == "all" else f"{len(c['repos'])} repos"
            ctx.stdout.write(f"{c['id']:8} {c['label']} ({c['host_kind']} {c['base_url']}, {c['account'] or '?'}, "
                             f"{scope}, write: {'yes' if c['has_write_token'] else 'no'})\n")
    return _out(ctx, conns, human)


def connections_test(ctx, args) -> int:
    r = ctx.client.call("POST", f"/connections/{args.id}/test")
    _out(ctx, r, lambda x: ctx.stdout.write(f"{'ok' if x.get('ok') else 'failed: ' + str(x.get('error'))} "
                                            f"({x.get('account') or '?'})\n"))
    return 0 if r.get("ok") else 1


def connections_rm(ctx, args) -> int:
    ctx.client.call("DELETE", f"/connections/{args.id}")
    ctx.stdout.write(f"removed {args.id}\n")
    return 0


def connections_scope(ctx, args) -> int:
    body = {"scope": args.mode, "repos": list(args.repo or [])}
    c = ctx.client.call("PATCH", f"/connections/{args.id}", body)
    return _out(ctx, c, lambda x: ctx.stdout.write(f"{args.id}: {x['scope'] if x else args.mode}\n"))


def repos_ls(ctx, args) -> int:
    q = {k: v for k, v in (("query", args.query), ("page", args.page)) if v}
    page = ctx.client.call("GET", f"/connections/{args.id}/repos" + (f"?{urlencode(q)}" if q else ""))

    def human(p):
        for r in p["repos"]:
            ctx.stdout.write(f"{'*' if r['watched'] else ' '} {r['full_name']}\n")
        if p.get("next_page"):
            ctx.stdout.write(f"(more: --page {p['next_page']})\n")
    return _out(ctx, page, human)


def reviews_ls(ctx, args) -> int:
    rows = ctx.client.call("GET", f"/reviews?limit={args.limit}")

    def human(rs):
        for r in rs:
            members = ", ".join(m["display_ref"] for m in r["members"])
            ctx.stdout.write(f"{r['id']:5} {r['status']:18} {r['verdict'] or '-':14} {members}\n")
    return _out(ctx, rows, human)


def reviews_show(ctx, args) -> int:
    r = ctx.client.call("GET", f"/reviews/{args.id}")

    def human(x):
        ctx.stdout.write(f"review {x['id']}: {x['status']} {x['verdict'] or ''}\n")
        for c in x["comments"]:
            ctx.stdout.write(f"  [{c['severity']}] {c['display_ref']} {c['path']}:{c['line']} {c['body']}\n")
    return _out(ctx, r, human)


def reviews_log(ctx, args) -> int:
    ctx.stdout.write(ctx.client.call("GET", f"/reviews/{args.id}/log") or "")
    return 0


def settings_get(ctx, args) -> int:
    s = ctx.client.call("GET", "/settings")
    return _out(ctx, s, lambda x: ctx.stdout.write(f"tick_s={x['tick_s']} settle_s={x['settle_s']} "
                                                   f"review_timeout_s={x['review_timeout_s']}\n"))


def settings_set(ctx, args) -> int:
    s = ctx.client.call("PUT", "/settings", {"tick_s": args.tick_s, "settle_s": args.settle_s})
    return _out(ctx, s, lambda x: ctx.stdout.write(f"tick_s={x['tick_s']} settle_s={x['settle_s']}\n"))
