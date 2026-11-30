"""Start automatic reviews as `claude` processes (Herdr tab or headless), lock, reap."""
import base64
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

from . import config, db
from .config import LOG_DIR, REVIEW_TIMEOUT_S, SKILL_DIR, TAB_TTL_S
from .lessons import demoted_rules

WORKSPACE_LABEL = "mr-review"
WORKDIR = Path.home()  # cwd of a review's Herdr tab
MAX_FINISHED_TABS = 10
PROMPT_TEMPLATE = Path(__file__).with_name("prompt.md")

_SKILL = str(SKILL_DIR)  # the legacy package: prompt template and scripts, read-only for the reviewer
PROMPTS_DIR = config.PROMPTS_DIR
# every review gets its own work dir: the only place its Bash may write, its cwd, its scratch clones
WORK_ROOT = config.DATA_DIR / "work"
# Containment is by capability, not spelling: Bash runs in Claude Code's sandbox (writes only in the work dir,
# network only to the code host, credential paths unreadable) and holds only the read-only token. These shapes
# are broad on purpose. An optional rtk PreToolUse hook rewrites some commands (`git ...`, `glab ...`) to
# `rtk ...` before rules are matched, so every shape is listed in both forms.
_ALLOWED_COMMANDS = [
    "git *", "glab api *", "jq *", "sed -n *",
    # read-only utilities the model reaches for; harmless in the sandbox
    "ls *", "grep *", "cat *", "head *", "tail *", "wc *",
]
_STATIC_TOOLS = [
    "Read", "Grep", "Glob", "Agent", "TodoWrite", "Skill(mr-review)",
    *(f"Bash({form})" for cmd in _ALLOWED_COMMANDS for form in (cmd, f"rtk {cmd}")),
    "Bash(rtk read *)",  # the rtk hook rewrites cat/head/tail to `rtk read ...`
]
# Defense in depth only (the read-only token already makes every write fail at the server), plus record:
# only run-review runs it, after the review has exited.
_GLAB_WRITE_FLAGS = ["-f", "-F", "--field", "--raw-field", "--input", "-X", "--method"]
_DENIED_COMMANDS = [
    "*mr-auto*", "*record*--manual*",
    "glab mr approve:*", "glab mr merge:*", "glab mr close:*", "glab mr note:*",
    *(f"glab api {flag}*" for flag in _GLAB_WRITE_FLAGS),  # flag right after `api`
    "glab api * -f*", "glab api * -F*", "glab api *--field*", "glab api *--raw-field*", "glab api *--input*",
    "glab api *-X*", "glab api *--method*", "glab api *graphql*", "git push*", "git * push*",
]
DISALLOWED_TOOLS = ["AskUserQuestion"] + [
    f"Bash({form})" for cmd in _DENIED_COMMANDS for form in (cmd, f"rtk {cmd}")
]
# Credential locations: unreadable by sandboxed commands (sandbox.filesystem.denyRead) and by Read/Grep/Glob.
SECRET_PATHS = [
    "~/Library/Application Support/glab-cli", "~/.zshrc", "~/.zprofile", "~/.bashrc", "~/.profile", "~/.ssh",
    "~/.claude.json", "~/.config", "~/Library/Keychains", "~/.claude/secrets", "~/.netrc", "~/.git-credentials",
    "~/.local/share/keyrings",
]
# Sandboxed commands read nothing under ~ except these: the package, the rtk binary the optional hook rewrites
# commands to, and the user settings rtk reads.
SANDBOX_READ = [_SKILL, "~/.local/bin/rtk", "~/.claude/settings.json"]
# The Read/Grep/Glob tools run outside the sandbox; these are denied to them on top of SECRET_PATHS.
READ_TOOL_DENY = [
    "~/.zsh_history", "~/.bash_history", "~/.docker", "~/.kube", "~/.aws", "~/.npmrc", "~/.pypirc", "~/.gitconfig",
]
# patterns: session transcripts and tool output
READ_TOOL_DENY_PATTERNS = ["~/.claude/projects/**/*.jsonl", "~/.claude/projects/**/tool-results/**"]
RUN_REVIEW = [sys.executable, str(SKILL_DIR / "run-review")]
# while record posts (reviews.posted_at set) the reaper leaves the review alone for this long
POSTING_GRACE_S = 600


def work_dir(review_id: int) -> Path:
    return WORK_ROOT / str(review_id)


def temp_dir(work: Path) -> Path:
    """Claude Code's temp dir for this review (CLAUDE_CODE_TMPDIR). Sandboxed commands may write their per-user
    temp dir; with the default that is the shared per-user Claude temp dir (other reviews, other sessions). It must
    stay short, or Claude Code falls back to that shared dir for sandboxed commands."""
    return Path(f"/tmp/mrr{work.name}")


def allowed_tools(work: Path) -> list[str]:
    # the Write tool is matched against Edit(...) path rules (a Write(...) path rule is ignored; verified 2026-11-13)
    return [*_STATIC_TOOLS[:5], f"Edit(/{work}/**)", *_STATIC_TOOLS[5:]]


def build_settings(work: Path) -> dict:
    """The --settings file: Claude Code's Bash sandbox plus the Read/Edit deny rules for the same paths."""
    return {
        "sandbox": {
            "enabled": True,
            "failIfUnavailable": True,          # never run unsandboxed
            "allowUnsandboxedCommands": False,  # no dangerouslyDisableSandbox retry
            "autoAllowBashIfSandboxed": False,  # the allowlist still decides what runs
            "excludedCommands": [],
            "filesystem": {
                "allowWrite": [str(work)],
                # additionalDirectories below would make the skill dir writable; it must stay read-only
                "denyWrite": [str(work / "settings.json"), str(work / "glab"), _SKILL],
                "denyRead": ["~/", *SECRET_PATHS],
                "allowRead": SANDBOX_READ,
            },
            # trustd: Go tools (glab) verify TLS certificates through it; without it every HTTPS call fails
            "network": {"allowedDomains": [config.HOST], "strictAllowlist": True,
                        "allowMachLookup": ["com.apple.trustd.agent", "com.apple.trustd"]},
        },
        "permissions": {
            # with cwd <W>, dontAsk denies Bash reads of skill files (`sed -n …/memory/decisions.jsonl`, dry run 6)
            "additionalDirectories": [_SKILL],
            "deny": [rule for p in SECRET_PATHS + READ_TOOL_DENY for rule in (f"Read({p})", f"Read({p}/**)")]
            + [f"Read({p})" for p in READ_TOOL_DENY_PATTERNS]
            + [f"Edit(/{work}/settings.json)", f"Edit(/{work}/glab/**)", f"Edit(/{_SKILL}/**)"],
        },
    }


def glab_config(token: str) -> str:
    return (f"host: {config.HOST}\ncheck_update: false\nhosts:\n    {config.HOST}:\n        api_protocol: https\n"
            f"        api_host: {config.HOST}\n        git_protocol: https\n        token: {token}\n")


def prepare_work_dir(work: Path, readonly_token: str) -> None:
    """A fresh work dir and temp dir: nothing planted before the review started (a result file, a clone) is used."""
    for d in (work, temp_dir(work)):
        if d.exists():
            shutil.rmtree(d)
        d.mkdir(parents=True, mode=0o700)
        d.chmod(0o700)
    (work / "settings.json").write_text(json.dumps(build_settings(work), indent=2) + "\n")
    glab = work / "glab"
    glab.mkdir(exist_ok=True)
    glab.chmod(0o700)
    cfg = glab / "config.yml"
    cfg.touch(mode=0o600, exist_ok=True)
    cfg.chmod(0o600)
    cfg.write_text(glab_config(readonly_token))


def build_prompt(review_id: int, refs: list[str], demoted: dict[str, list[str]],
                 mine_refs: list[str] | None = None) -> str:
    lines = [f"{p}: {', '.join(rules)}" for p, rules in demoted.items() if rules]
    if mine_refs is None:
        members = "Members are not marked; use the reviewers fallback in SKILL.md \"Auto mode\"."
    else:
        readonly = [r for r in refs if r not in mine_refs]
        members = (f"The user reviews (comment only on these): {', '.join(mine_refs) or 'none'}. "
                   f"Read-only members: {', '.join(readonly) or 'none'}.")
    return PROMPT_TEMPLATE.read_text().format(
        work=work_dir(review_id),
        refs=", ".join(refs),
        review_id=review_id,
        members=members,
        demoted="; ".join(lines) if lines else "none",
    ).strip()


def build_argv(prompt: str, work: Path) -> list[str]:
    # prompt first: --allowedTools/--disallowedTools are variadic and would swallow a trailing prompt.
    # user settings only (the user's hooks; no allow rules); the local/project
    # settings.local.json files allow `rtk curl *`, `python3 *`, ... The sandbox comes from --settings.
    return ["claude", prompt, "-p", "--output-format", "stream-json", "--verbose",
            "--permission-mode", "dontAsk", "--setting-sources", "user", "--settings", str(work / "settings.json"),
            "--allowedTools", *allowed_tools(work),
            "--disallowedTools", *DISALLOWED_TOOLS]


def review_env(parent: dict, readonly_token: str, work: Path) -> dict:
    """The review process env: the read-only token only; the write token never enters it."""
    env = {k: parent[k] for k in ("HOME", "USER", "LOGNAME", "PATH") if k in parent}
    basic = base64.b64encode(f"oauth2:{readonly_token}".encode()).decode()
    git_config = {
        f"http.https://{config.HOST}/.extraHeader": f"Authorization: Basic {basic}",  # not visible in argv
        "credential.helper": "",  # no Keychain helper
        # parallel lazy fetches into one blobless clone left a commit in the commit-graph but not in the object
        # store (dry run 6: "in the commit graph file but not in the object database")
        "core.commitGraph": "false",
        "fetch.writeCommitGraph": "false",
    }
    env.update({
        "MR_AUTO": "1",
        "GITLAB_TOKEN": readonly_token,
        "GLAB_CONFIG_DIR": str(work / "glab"),
        "CLAUDE_CODE_TMPDIR": str(temp_dir(work)),
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_CONFIG_GLOBAL": "/dev/null",  # ~/.gitconfig has credential helpers and is unreadable in the sandbox
        "GIT_CONFIG_COUNT": str(len(git_config)),
    })
    for n, (k, v) in enumerate(git_config.items()):
        env[f"GIT_CONFIG_KEY_{n}"], env[f"GIT_CONFIG_VALUE_{n}"] = k, v
    return env


_BLOCKED = ("Operation not permitted", "CONNECT tunnel failed", "network-outbound", "Permission to use",
            "has been denied", "denied by your permission settings")


def _short(tool: str, inp: dict) -> str:
    for key in ("command", "file_path", "skill", "pattern", "description", "prompt"):
        if isinstance(inp.get(key), str):
            text = inp[key]
            break
    else:
        text = json.dumps(inp, ensure_ascii=False)
    text = " ".join(text.split())
    return text[:200] + ("…" if len(text) > 200 else "")


def format_event(line: str) -> list[str]:
    """One stream-json line → readable lines for the Herdr tab: text, tool calls, blocks and denials."""
    try:
        e = json.loads(line)
    except ValueError:
        return [line.rstrip("\n")] if line.strip() else []
    if not isinstance(e, dict):
        return []
    t = e.get("type")
    content = ((e.get("message") or {}).get("content") or []) if t in ("assistant", "user") else []
    out = []
    if t == "system" and e.get("subtype") == "init":
        out.append(f"■ session {e.get('session_id', '')} model {e.get('model', '')}, {len(e.get('tools') or [])} tools")
    for c in content if isinstance(content, list) else []:
        if not isinstance(c, dict):
            continue
        if c.get("type") == "text" and c.get("text", "").strip():
            out.append(c["text"].strip()[:1500])
        elif c.get("type") == "tool_use":
            out.append(f"⚙ {c.get('name')}: {_short(c.get('name'), c.get('input') or {})}")
        elif c.get("type") == "tool_result":
            body = c.get("content")
            if isinstance(body, list):
                body = " ".join(x.get("text", "") for x in body if isinstance(x, dict))
            body = " ".join(str(body or "").split())
            if any(b in body for b in _BLOCKED):
                out.append(f"✗ BLOCKED {body[:300]}")
            elif c.get("is_error"):
                out.append(f"✗ {body[:300]}")
    if t == "result":
        denials = e.get("permission_denials") or []
        out.append(f"■ {e.get('subtype')}: {e.get('num_turns')} turns, {round((e.get('duration_ms') or 0) / 1000)}s, "
                   f"{len(denials)} permission denials")
        out += [f"✗ denied {d.get('tool_name')}: {_short(d.get('tool_name'), d.get('tool_input') or {})}"
                for d in denials]
    return out


def _fail_review(review_id: int, error: str, pause: str | None = None) -> None:
    conn = db.connect()
    conn.execute("UPDATE reviews SET status='failed', error=?, finished_at=? WHERE id=? AND status='running'",
                 (error, _stamp(time.time()), review_id))
    conn.commit()
    if pause:
        db.set_state(conn, "paused_reason", pause)


def run_review(review_id: int, no_record: bool = False, print_argv: bool = False, out=None,
               popen=subprocess.Popen, token_fn=None, environ=None, record_cli=None) -> int:
    """run-review: the review as a sandboxed child with the read-only token, then record with the write token.

    The child's stream is shown readably on `out` (the Herdr tab, or the headless log) and kept raw in
    logs/review-<id>.jsonl. The write token is read only after the child has exited, by record, in this process.
    """
    out = out or sys.stdout
    prompt = (PROMPTS_DIR / f"{review_id}.md").read_text()
    work = work_dir(review_id)
    argv = build_argv(prompt, work)
    environ = environ if environ is not None else os.environ
    if print_argv:
        shown = [argv[0], prompt[:80] + ("…" if len(prompt) > 80 else ""), *argv[2:]]
        env = review_env(environ, "<redacted>", work)
        print(json.dumps({"argv": shown, "env_keys": sorted(env), "cwd": str(work),
                          "settings": build_settings(work)}, indent=2), file=out)
        return 0
    if token_fn is None:
        from .gitlab import get_token as token_fn
    from .gitlab import TokenExpired

    try:
        readonly = token_fn("readonly")
    except TokenExpired as exc:
        msg = f"read-only GitLab token missing ({exc}): run `mr-auto token set --readonly`"
        print(f"error: {msg}", file=out, flush=True)
        _fail_review(review_id, msg)
        return 1
    except Exception as exc:  # keyring backends raise their own types: the Keychain is locked or denied
        print(f"error: keychain: {exc!r}", file=out, flush=True)
        _fail_review(review_id, "keychain", pause="keychain")
        return 1
    prepare_work_dir(work, readonly)
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    print(f"■ review {review_id}: sandboxed, read-only token, work dir {work}", file=out, flush=True)
    with open(LOG_DIR / f"review-{review_id}.jsonl", "w", encoding="utf-8") as raw:
        proc = popen(argv, cwd=work, env=review_env(environ, readonly, work), stdin=subprocess.DEVNULL,
                     stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
        for line in proc.stdout:
            raw.write(line)
            raw.flush()
            for shown in format_event(line):
                print(shown, file=out, flush=True)
        rc = proc.wait()
    print(f"■ review process exited with {rc}", file=out, flush=True)
    if no_record:
        print("■ --no-record: record skipped (dry run); nothing posted", file=out, flush=True)
        return rc
    if record_cli is None:
        from .cli import main as record_cli
    print("■ record: checks, then posting with the write token", file=out, flush=True)
    return record_cli(["record", "--review-id", str(review_id), str(work / "result.json")])


class RunnerBusy(Exception):
    pass


def _stamp(now: float) -> str:
    return datetime.fromtimestamp(now).isoformat()


def _parse(stamp: str | None) -> float | None:
    try:
        return datetime.fromisoformat(stamp).timestamp() if stamp else None
    except ValueError:
        return None


def _run_herdr(argv: list[str]) -> tuple[int, str]:
    try:
        p = subprocess.run(["herdr", *argv], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return 1, ""
    return p.returncode, p.stdout


def _json(out: str) -> dict:
    try:
        obj = json.loads(out)
    except ValueError:
        return {}
    return obj if isinstance(obj, dict) else {}


def find_workspace(herdr) -> str | None:
    rc, out = herdr(["workspace", "list"])
    if rc != 0:
        return None
    for ws in (_json(out).get("result") or {}).get("workspaces") or []:
        if ws.get("label") == WORKSPACE_LABEL:
            return ws.get("workspace_id")
    return None


def short_ref(ref: str) -> str:
    project, _, iid = ref.rpartition("!")
    last = project.rsplit("/", 1)[-1].removeprefix("backend-")
    return f"{last}!{iid}"


def label_for(refs: list[str]) -> str:
    short = [short_ref(r) for r in refs]
    return short[0] if len(short) == 1 else "set " + "+".join(short)


def _split(ref: str) -> tuple[str, int]:
    project, _, iid = ref.rpartition("!")
    return project, int(iid)


def _open_tab(herdr, workspace: str, label: str, review_id: int) -> str | None:
    rc, out = herdr(["tab", "create", "--workspace", workspace, "--cwd", str(WORKDIR),
                     "--label", label, "--no-focus"])
    if rc != 0:
        return None
    res = _json(out).get("result") or {}
    tab = (res.get("tab") or {}).get("tab_id")
    pane = (res.get("root_pane") or {}).get("pane_id")
    if not tab or not pane:
        return None
    # a fresh shell needs a moment before it accepts a command
    rc, _ = herdr(["pane", "wait-output", pane, "--regex", "[$%➜❯] ?$", "--timeout", "10000"])
    if rc != 0:
        time.sleep(2)
    rc, _ = herdr(["pane", "run", pane, *RUN_REVIEW, str(review_id)])
    if rc != 0:
        herdr(["tab", "close", tab])
        return None
    return tab


def start(conn, set_key: str, refs: list[str], now: float, herdr=None, popen=None) -> int:
    herdr = herdr or _run_herdr
    popen = popen or subprocess.Popen
    conn.commit()
    conn.execute("BEGIN IMMEDIATE")
    try:
        if conn.execute("SELECT 1 FROM reviews WHERE status='running'").fetchone():
            raise RunnerBusy("a review is already running")
        row = conn.execute("SELECT id FROM sets WHERE key=?", (set_key,)).fetchone()
        if row:
            set_id = row["id"]
        else:
            set_id = conn.execute(
                "INSERT INTO sets(key, members_json, last_reviewed_heads_json, created_at) VALUES (?,?,?,?)",
                (set_key, json.dumps(refs), "{}", _stamp(now))).lastrowid
        heads, mine_refs = {}, []
        for ref in refs:
            project, iid = _split(ref)
            m = conn.execute("SELECT head_sha, is_mine_reviewer FROM mrs WHERE project=? AND iid=?",
                             (project, iid)).fetchone()
            heads[ref] = m["head_sha"] if m else None
            if m and m["is_mine_reviewer"]:
                mine_refs.append(ref)
        review_id = conn.execute(
            "INSERT INTO reviews(set_id, kind, status, heads_json, started_at, mine_refs_json) "
            "VALUES (?, 'auto', 'running', ?, ?, ?)",
            (set_id, json.dumps(heads), _stamp(now), json.dumps(mine_refs))).lastrowid
        conn.commit()
    except BaseException:
        conn.rollback()
        raise

    try:
        projects = list(dict.fromkeys(_split(r)[0] for r in refs))
        demoted = {p: demoted_rules(conn, p) for p in projects}
        prompts = PROMPTS_DIR
        prompts.mkdir(parents=True, exist_ok=True)
        (prompts / f"{review_id}.md").write_text(build_prompt(review_id, refs, demoted, mine_refs))

        tab = None
        workspace = find_workspace(herdr)
        if workspace:
            tab = _open_tab(herdr, workspace, label_for(refs), review_id)
        if tab:
            conn.execute("UPDATE reviews SET herdr_tab=? WHERE id=?", (tab, review_id))
        else:
            LOG_DIR.mkdir(parents=True, exist_ok=True)
            with open(LOG_DIR / f"review-{review_id}.log", "ab") as log:
                proc = popen([*RUN_REVIEW, str(review_id), "--headless"], stdout=log, stderr=subprocess.STDOUT,
                             stdin=subprocess.DEVNULL, start_new_session=True)
            conn.execute("UPDATE reviews SET pid=? WHERE id=?", (proc.pid, review_id))
    except BaseException as exc:
        conn.rollback()
        _stall(conn, review_id, now, f"start failed: {exc!r}")
        conn.commit()
        raise
    conn.commit()
    return review_id


def _pid_alive(pid: int) -> bool:
    try:
        done, _ = os.waitpid(pid, os.WNOHANG)  # reaps a zombie child, which kill(0) would still "see"
        return done == 0
    except ChildProcessError:
        pass
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _stall(conn, rid: int, now: float, why: str) -> bool:
    """Stall a running review; False when the row was no longer running (record or another reaper got there)."""
    cur = conn.execute("UPDATE reviews SET status='stalled', error=?, finished_at=? WHERE id=? AND status='running'",
                       (why, _stamp(now), rid))
    return cur.rowcount == 1


def _cmdline(pid: int) -> str | None:
    try:
        p = subprocess.run(["ps", "-o", "command=", "-p", str(pid)], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    return p.stdout.strip() if p.returncode == 0 and p.stdout.strip() else None


def _runs_review(cmdline: str | None, review_id: int) -> bool:
    """The process is still this review's run-review (a stored pid may have been reused after a reboot)."""
    return bool(cmdline) and re.search(rf"run-review {review_id}(?:\s|$)", cmdline) is not None


def _stop_work(conn, r, herdr, kill, ps=None) -> None:
    """Stop a stalled review's claude so it cannot post after being given up on."""
    ps = ps or _cmdline
    if r["pid"] is not None and _runs_review(ps(r["pid"]), r["id"]):
        try:
            kill(r["pid"], signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            pass
    if r["herdr_tab"]:
        rc, _ = herdr(["tab", "close", r["herdr_tab"]])
        if rc == 0:
            conn.execute("UPDATE reviews SET herdr_tab=NULL WHERE id=?", (r["id"],))
            conn.commit()


def reap(conn, now: float, herdr=None, pid_alive=None, kill=None, ps=None) -> None:
    herdr = herdr or _run_herdr
    pid_alive = pid_alive or _pid_alive
    kill = kill or os.killpg
    rc, out = herdr(["tab", "list"])
    tabs = (_json(out).get("result") or {}).get("tabs") if rc == 0 else None
    # no usable tab list (herdr down, odd reply): unknown, never "every tab is gone"
    live_tabs = {t.get("tab_id") for t in tabs if isinstance(t, dict)} if isinstance(tabs, list) else None

    for r in conn.execute(
            "SELECT id, started_at, pid, herdr_tab, posted_at FROM reviews WHERE status='running'").fetchall():
        started = _parse(r["started_at"])
        posting = _parse(r["posted_at"])
        if posting is not None and now - posting <= POSTING_GRACE_S:
            continue  # record is posting: stopping it now could leave a half-posted review
        why = None
        if started is not None and now - started > REVIEW_TIMEOUT_S:
            why = f"timeout after {REVIEW_TIMEOUT_S}s"
        elif r["pid"] is not None and not pid_alive(r["pid"]):
            why = "process exited without a result"
        elif r["herdr_tab"] and live_tabs is not None and r["herdr_tab"] not in live_tabs:
            why = "herdr tab closed without a result"
        if why and _stall(conn, r["id"], now, why):
            conn.commit()  # the stall is final; ps and herdr below run with no write transaction open
            _stop_work(conn, r, herdr, kill, ps)
    conn.commit()

    finished = conn.execute(
        "SELECT id, finished_at, herdr_tab FROM reviews "
        "WHERE herdr_tab IS NOT NULL AND status != 'running' AND finished_at IS NOT NULL "
        "ORDER BY finished_at DESC, id DESC").fetchall()
    for i, r in enumerate(finished):
        done_at = _parse(r["finished_at"])
        if i >= MAX_FINISHED_TABS or (done_at is not None and now - done_at > TAB_TTL_S):
            rc, _ = herdr(["tab", "close", r["herdr_tab"]])
            if rc == 0 or (live_tabs is not None and r["herdr_tab"] not in live_tabs):
                conn.execute("UPDATE reviews SET herdr_tab=NULL WHERE id=?", (r["id"],))
                conn.commit()  # before the next herdr call
    conn.commit()
