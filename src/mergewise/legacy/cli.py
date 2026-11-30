import argparse
import sys

# Later tasks register subcommands here: name -> (help, add_arguments(parser), handler(args) -> int)
COMMANDS: dict = {}


def _token_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("action", choices=["set", "check"], help="set: read token from stdin; check: GET /user")
    p.add_argument("--readonly", action="store_true",
                   help="the read-only token automatic reviews run with (check also proves it cannot write)")


def _token(args) -> int:
    from . import gitlab

    kind = "readonly" if args.readonly else "write"
    if args.action == "set":
        if sys.stdin.isatty():
            import getpass

            token = getpass.getpass(f"GitLab {kind} token: ")
        else:
            token = sys.stdin.readline()
        token = token.strip()
        if not token:
            print("empty token", file=sys.stderr)
            return 1
        gitlab.keyring.set_password(gitlab.KEYRING_SERVICE, gitlab.KEYRING_ACCOUNTS[kind], token)
        print(f"{kind} token stored")
        return 0
    try:
        client = gitlab.Client(kind=kind)
        user = client.get("/user")["username"]
        if not args.readonly:
            print(user)
            return 0
        scopes = client.get("/personal_access_tokens/self").get("scopes") or []
    except gitlab.TokenExpired as exc:
        print(f"expired or missing: {exc}")
        return 1
    print(f"user: {user}")
    print(f"scopes: {', '.join(scopes) or '(none)'}")
    if not gitlab.readonly_scopes_ok(scopes):
        print(f"NOT read-only: this token CAN WRITE (allowed scopes: {', '.join(sorted(gitlab.READONLY_SCOPES))})")
        return 1
    print("read-only: ok")
    return 0


COMMANDS["token"] = ("store or check the GitLab token", _token_args, _token)


def _record_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("path", help="result JSON file")
    p.add_argument("--review-id", type=int, help="auto: the review this result belongs to (run-review passes it)")
    p.add_argument("--manual", action="store_true", help="hand-path result: create the reviews row")
    p.add_argument("--project")
    p.add_argument("--iid", type=int)


def _record(args) -> int:
    import json
    import time

    from . import db, record

    if not args.manual:
        # auto: only run-review calls this, after the review process has exited; the id never comes from the file
        if args.review_id is None:
            print("auto record needs --review-id <id> (run-review passes it)", file=sys.stderr)
            return 2
        conn = db.connect()
        try:
            n = record.record_file(conn, args.review_id, args.path, time.time())
        except record.RecordRefused as exc:
            print(f"refused: {exc}", file=sys.stderr)
            return 1
        row = conn.execute("SELECT status, error FROM reviews WHERE id=?", (args.review_id,)).fetchone()
        print(f"review {args.review_id}: {row['status']}{': ' + row['error'] if row['error'] else ''}; "
              f"recorded {n} comments")
        return 0 if row["status"] == "done" else 1

    with open(args.path, encoding="utf-8") as fh:
        result = json.load(fh)
    if not result.get("mrs"):
        # raw `gitlab_review.py post` output: wrap it
        result = {
            "mrs": [{"project": args.project, "iid": args.iid,
                     "head_sha": result.get("head_sha"), "post_result": result}],
            "verdict": None, "refuted": [], "facts": [], "skipped_demoted": [], "error": None,
        }
    else:
        for m in result["mrs"]:
            m.setdefault("project", args.project)
            m.setdefault("iid", args.iid)
    result.pop("review_id", None)
    n = record.ingest(db.connect(), result, time.time(), kind="manual")
    print(f"recorded {n} comments")
    return 0


COMMANDS["record"] = ("ingest a finished review's result file", _record_args, _record)


def _tick_review_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--dry-run", action="store_true", help="read GitLab, print what would happen, write nothing")


def _tick_review(args) -> int:
    import json
    import time

    from . import db, gitlab, review

    conn = db.connect()
    try:
        result = review.tick(conn, gitlab.Client(kind="readonly"), time.time(), dry_run=args.dry_run)
    except gitlab.TokenExpired as exc:
        print(f"token expired or missing: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result))
    return 0


COMMANDS["tick-review"] = ("poll GitLab and start at most one due review", _tick_review_args, _tick_review)


def _tick_learn(args) -> int:
    import json
    import time

    from . import db, gitlab, learn

    conn = db.connect()
    try:
        result = learn.tick(conn, gitlab.Client(kind="readonly"), time.time())
    except gitlab.TokenExpired as exc:
        print(f"token expired or missing: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result))
    return 0


COMMANDS["tick-learn"] = ("follow posted comments to an outcome and write auto lessons", lambda p: None, _tick_learn)


def _baseline(args) -> int:
    import time

    from . import db, gitlab, review

    conn = db.connect()
    try:
        n = review.baseline_now(conn, gitlab.Client(kind="readonly"), time.time())
    except gitlab.TokenExpired as exc:
        print(f"token expired or missing: {exc}", file=sys.stderr)
        return 1
    print(f"baselined {n} open MRs")
    return 0


COMMANDS["baseline"] = ("record every open MR as already reviewed (go-live)", lambda p: None, _baseline)


def _serve_args(p: argparse.ArgumentParser) -> None:
    from . import config

    p.add_argument("--port", type=int, default=config.PORT)


def _serve(args) -> int:
    from . import service

    service.serve(args.port)
    return 0


COMMANDS["serve"] = ("run the service: review/learn ticks and the dashboard API on 127.0.0.1", _serve_args, _serve)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="mr-auto", description="mr-review auto service")
    sub = parser.add_subparsers(dest="command", metavar="<command>")
    for name, (help_text, add_args, _handler) in COMMANDS.items():
        p = sub.add_parser(name, help=help_text)
        add_args(p)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.command:
        parser.print_help()
        return 0
    return COMMANDS[args.command][2](args) or 0


if __name__ == "__main__":
    sys.exit(main())
