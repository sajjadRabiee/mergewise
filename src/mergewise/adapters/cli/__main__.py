"""The `mergewise` command. Admin and read commands go through the local API; `host` verbs go to the code host."""
import argparse
import getpass
import os
import sys
from dataclasses import dataclass

from mergewise import __version__

from .api_client import ApiClient, ApiError
from .commands import api as api_cmds
from .commands import host as host_cmds
from .commands import service as service_cmds
from .commands import skill as skill_cmds


@dataclass
class Context:
    client: object
    stdin: object
    stdout: object
    stderr: object
    environ: dict
    json: bool
    host_factory: object
    git: object
    secrets: object
    getpass: object = getpass.getpass


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="mergewise", description="Automatic, learning code review.")
    parser.add_argument("--version", action="version", version=f"mergewise {__version__}")
    parser.add_argument("--json", action="store_true", help="print JSON instead of text")
    parser.add_argument("--url", help="the service's API base (default: from config.toml)")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("init", help="write config.toml and the API token")
    serve = sub.add_parser("serve", help="run the service in the foreground")
    serve.add_argument("--port", type=int, help="listen on this port (overrides config.toml for this run)")
    sub.add_parser("status", help="service, connections and queue")
    sub.add_parser("check-now", help="check the code hosts now")
    p = sub.add_parser("review-now", help="review a change request now (only its new changes, when reviewed before)")
    p.add_argument("ref", help="its key, <connection>:<repo>:<number>")
    p.add_argument("--full", action="store_true", help="review the whole change, not only what changed")
    stub = sub.add_parser("dev-stub", help="serve the API examples from openapi.yaml, for client development")
    stub.add_argument("--port", type=int, default=8766)

    conns = sub.add_parser("connections", help="manage connections (accounts on code hosts)")
    csub = conns.add_subparsers(dest="action", required=True)
    add = csub.add_parser("add", help="add a connection; tokens are read from stdin or a hidden prompt")
    add.add_argument("--id", help="choose the connection id (to set MERGEWISE_TOKEN_<ID>_* before adding)")
    add.add_argument("--host", choices=("gitlab", "github"), required=True)
    add.add_argument("--base-url", required=True)
    add.add_argument("--label", required=True)
    add.add_argument("--scope", choices=("all", "selected"), default="selected")
    add.add_argument("--repo", action="append", help="a watched repo (repeatable; with --scope selected)")
    add.add_argument("--token-stdin", action="store_true", help="read the token(s) from stdin, one per line")
    add.add_argument("--with-write", action="store_true", help="also take a write token (to post reviews)")
    csub.add_parser("ls", help="list connections")
    for name in ("test", "rm"):
        csub.add_parser(name).add_argument("id")
    scope = csub.add_parser("scope", help="watch all repos, or selected ones")
    scope.add_argument("id")
    scope.add_argument("mode", choices=("all", "selected"))
    scope.add_argument("--repo", action="append")

    repos = sub.add_parser("repos", help="repos a connection can see")
    rsub = repos.add_subparsers(dest="action", required=True)
    rls = rsub.add_parser("ls")
    rls.add_argument("id")
    rls.add_argument("--query")
    rls.add_argument("--page")

    reviews = sub.add_parser("reviews", help="review history")
    vsub = reviews.add_subparsers(dest="action", required=True)
    vls = vsub.add_parser("ls")
    vls.add_argument("--limit", type=int, default=20)
    for name in ("show", "log"):
        vsub.add_parser(name).add_argument("id", type=int)

    settings = sub.add_parser("settings", help="review timing")
    ssub = settings.add_subparsers(dest="action", required=True)
    ssub.add_parser("get")
    sset = ssub.add_parser("set")
    sset.add_argument("--tick-s", type=int, required=True)
    sset.add_argument("--settle-s", type=int, required=True)

    host = sub.add_parser("host", help="reviewer verbs: talk to the code host directly")
    hsub = host.add_subparsers(dest="action", required=True)
    for name in ("fetch", "threads", "clone"):
        hsub.add_parser(name).add_argument("ref")
    hpost = hsub.add_parser("post", help="post a picked payload with the write token (interactive skill)")
    hpost.add_argument("ref")
    hpost.add_argument("payload")
    hsub.add_parser("approve", help="approve with the write token (interactive skill)").add_argument("ref")

    service = sub.add_parser("service", help="run the service at login")
    vsvc = service.add_subparsers(dest="action", required=True)
    sin = vsvc.add_parser("install", help="write a launchd agent (macOS) or systemd user unit (Linux)")
    sin.add_argument("--dir", help="where to write it (default: the service manager's user directory)")
    sin.add_argument("--platform", help=argparse.SUPPRESS)

    skill = sub.add_parser("skill", help="the interactive Claude Code skill")
    ksub = skill.add_subparsers(dest="action", required=True)
    kin = ksub.add_parser("install", help="install it into a Claude Code skills directory")
    kin.add_argument("--dir", default="~/.claude/skills")
    return parser


COMMANDS = {
    ("status", None): api_cmds.status, ("check-now", None): api_cmds.check_now,
    ("review-now", None): api_cmds.review_now,
    ("connections", "add"): api_cmds.connections_add, ("connections", "ls"): api_cmds.connections_ls,
    ("connections", "test"): api_cmds.connections_test, ("connections", "rm"): api_cmds.connections_rm,
    ("connections", "scope"): api_cmds.connections_scope, ("repos", "ls"): api_cmds.repos_ls,
    ("reviews", "ls"): api_cmds.reviews_ls, ("reviews", "show"): api_cmds.reviews_show,
    ("reviews", "log"): api_cmds.reviews_log, ("settings", "get"): api_cmds.settings_get,
    ("settings", "set"): api_cmds.settings_set,
    ("host", "fetch"): host_cmds.fetch, ("host", "threads"): host_cmds.threads, ("host", "clone"): host_cmds.clone,
    ("host", "post"): host_cmds.post, ("host", "approve"): host_cmds.approve,
    ("skill", "install"): skill_cmds.install,
}


def _config(environ):
    from mergewise import config as config_mod

    home = environ.get("MERGEWISE_HOME")
    return config_mod.load(__import__("pathlib").Path(home) if home else None)


def _default_client(args, environ):
    from mergewise import config as config_mod

    cfg = _config(environ)
    base = args.url or f"http://127.0.0.1:{cfg.port}/api/v1"
    token_path = config_mod.api_token_path(cfg)
    token = token_path.read_text(encoding="utf-8").strip() if token_path.is_file() else ""
    return ApiClient(base, token)


def _init(ctx) -> int:
    from mergewise import config as config_mod

    cfg = _config(ctx.environ)
    cfg.config_dir.mkdir(parents=True, exist_ok=True)
    path = cfg.config_dir / "config.toml"
    if not path.exists():
        path.write_text("# mergewise configuration; every key is optional.\n"
                        "# port = 8766\n# tick_s = 300\n# settle_s = 600\n"
                        "# Browser origins allowed to call the API besides the service's own (none by default),\n"
                        "# for example a dashboard dev server:\n"
                        "# cors_origins = [\"http://localhost:5173\"]\n"
                        "\n# [ui]\n"
                        "# dashboard_dir = \"/path/to/mergewise-dashboard/dist\"  # served at / by this service\n"
                        "# dashboard_url = \"http://localhost:5173\"\n", encoding="utf-8")
    config_mod.ensure_api_token(cfg)
    ctx.stdout.write(f"config: {path}\napi token: {config_mod.api_token_path(cfg)}\n"
                     "next: `mergewise serve`, then `mergewise connections add ...`\n")
    return 0


def main(argv: list[str] | None = None, *, client=None, stdin=None, stdout=None, stderr=None, environ=None,
         host_factory=None, git=None, secrets=None) -> int:
    args = build_parser().parse_args(argv)
    environ = dict(os.environ) if environ is None else environ
    stdout, stderr = stdout or sys.stdout, stderr or sys.stderr
    if args.command == "dev-stub":
        from mergewise.adapters.http_api.stub import serve_stub

        serve_stub(port=args.port)
        return 0
    if args.command == "serve":
        import dataclasses

        from mergewise import main as main_mod

        cfg = _config(environ)
        main_mod.serve(dataclasses.replace(cfg, port=args.port) if args.port else cfg)
        return 0
    if host_factory is None:
        from mergewise.adapters.hosts.registry import build_host

        host_factory = build_host
    if secrets is None and args.command == "host":
        from mergewise.adapters.secrets.chain import ChainSecretStore
        from mergewise.adapters.secrets.env_store import EnvSecretStore
        from mergewise.adapters.secrets.keyring_store import KeyringSecretStore

        secrets = ChainSecretStore([KeyringSecretStore(), EnvSecretStore(environ)])
    in_review = environ.get("MERGEWISE_READ_TOKEN") and args.command == "host"
    needs_api = args.command not in ("init", "skill", "service") and not in_review
    if client is None and needs_api:
        client = _default_client(args, environ)
    ctx = Context(client, stdin or sys.stdin, stdout, stderr, environ, args.json, host_factory, git, secrets)
    try:
        if args.command == "init":
            return _init(ctx)
        if args.command == "service":
            return service_cmds.install(ctx, args, _config(environ))
        return COMMANDS[(args.command, getattr(args, "action", None))](ctx, args)
    except host_cmds.UsageError as e:
        stderr.write(f"mergewise: {e}\n")
        return 2
    except ApiError as e:
        stderr.write(f"mergewise: {e.code}: {e.message}\n")
        return 1


if __name__ == "__main__":
    sys.exit(main())
