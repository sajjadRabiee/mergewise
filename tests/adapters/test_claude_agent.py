"""ClaudeCodeAgent: sandboxed argv/settings/env, headless and Herdr starts, results, classification. Never runs
claude: every process call is a fake."""
import base64
import json
import stat
from pathlib import Path

import pytest

from mergewise.adapters.agents.claude_code import launch
from mergewise.adapters.agents.claude_code.agent import ClaudeCodeAgent, pack_dir
from mergewise.adapters.agents.claude_code.classify import ClassifyError, parse_classification
from mergewise.application.ports.reviewer_agent import (
    AgentHandle,
    Extension,
    ReplyContext,
    ResultError,
    ReviewerAgent,
    ReviewJob,
    ReviewResult,
)
from mergewise.domain.change_request import ChangeRef
from mergewise.domain.finding import FindingKind, Severity
from mergewise.domain.review import Verdict

TOKEN = "glpat-SECRET-read"
A = ChangeRef("gl-1", "acme/api", 12)
B = ChangeRef("gl-1", "acme/web", 31)


def job(tmp_path, ext=(), refs=(A, B), mine=(A,)):
    return ReviewJob(review_id=7, refs=list(refs), host_kind="gitlab", work_dir=tmp_path / "work" / "7",
                     read_token_env="MERGEWISE_READ_TOKEN", extensions=list(ext), mine_refs=tuple(mine),
                     base_url="https://example.com/gitlab", demoted_rules=("style:kiss-guard",), read_token=TOKEN)


class FakeProc:
    def __init__(self, pid=4321):
        self.pid = pid
        self.code = None

    def poll(self):
        return self.code


class Popen:
    def __init__(self):
        self.calls = []
        self.proc = FakeProc()

    def __call__(self, argv, **kw):
        self.calls.append((argv, kw))
        return self.proc


def agent(tmp_path, **kw):
    return ClaudeCodeAgent(memory_dir=tmp_path / "memory", log_dir=tmp_path / "logs", environ={"HOME": "/home/a",
                           "USER": "a", "LOGNAME": "a", "PATH": "/usr/bin", "SECRET": "x"}, **kw)


def test_is_a_reviewer_agent(tmp_path):
    assert isinstance(agent(tmp_path), ReviewerAgent)


def test_argv_has_no_token(tmp_path):
    a, j = agent(tmp_path), job(tmp_path)
    b64 = base64.b64encode(f"mergewise:{TOKEN}".encode()).decode()
    argv = a.build_argv(j)
    blob = json.dumps([argv, a.build_settings(j), a.build_prompt(j)])
    assert TOKEN not in blob and b64 not in blob and TOKEN not in repr(j)
    env = a.child_env(j)
    assert env["MERGEWISE_READ_TOKEN"] == TOKEN and "SECRET" not in env
    git = {env[f"GIT_CONFIG_KEY_{n}"]: env[f"GIT_CONFIG_VALUE_{n}"] for n in range(int(env["GIT_CONFIG_COUNT"]))}
    assert git["http.https://example.com/gitlab/.extraHeader"] == f"Authorization: Basic {b64}"
    assert git["credential.helper"] == "" and env["GIT_CONFIG_GLOBAL"] == "/dev/null"
    assert env["MERGEWISE_CONNECTION_ID"] == "gl-1" and env["MERGEWISE_BASE_URL"] == "https://example.com/gitlab"


def test_argv_shape_prompt_first_and_sandboxed(tmp_path):
    a, j = agent(tmp_path), job(tmp_path)
    argv = a.build_argv(j)
    assert argv[0] == "claude" and argv[2] == "-p" and "mergewise" in argv[1]
    assert argv[argv.index("--permission-mode") + 1] == "dontAsk"
    assert argv[argv.index("--settings") + 1] == str(j.work_dir / "settings.json")
    i, k = argv.index("--allowedTools"), argv.index("--disallowedTools")
    allowed, denied = argv[i + 1:k], argv[k + 1:]
    assert "Bash(mergewise host fetch *)" in allowed and "Bash(git -C * show *)" in allowed and "Bash(git *)" not in allowed
    assert not any(x.startswith("mcp__") for x in allowed)  # no MCP unless an extension adds it
    assert "Bash(mergewise host post*)" in denied and "AskUserQuestion" in denied and "Bash(git push*)" in denied


def test_settings_network_only_connection_host(tmp_path):
    s = agent(tmp_path).build_settings(job(tmp_path))
    sb = s["sandbox"]
    assert sb["network"]["allowedDomains"] == ["example.com"] and sb["network"]["strictAllowlist"]
    assert sb["enabled"] and sb["failIfUnavailable"] and not sb["allowUnsandboxedCommands"]
    fs = sb["filesystem"]
    w = str(tmp_path / "work" / "7")
    assert fs["allowWrite"] == [w] and "~/" in fs["denyRead"] and "~/.ssh" in fs["denyRead"]
    assert str(pack_dir()) in fs["allowRead"] and str(pack_dir()) in fs["denyWrite"]
    assert str(tmp_path / "memory" / "lessons" / "gl-1") in fs["allowRead"] and str(tmp_path / "memory") not in fs["allowRead"]


def test_extension_adds_tools_and_fragment(tmp_path):
    ext = Extension("metrics", "Also check dashboards for the touched routes.",
                    ["Bash(metrics-cli query *)", "mcp__metrics__query"], ["~/metrics-cache"], ["metrics.example.com"])
    a, j = agent(tmp_path), job(tmp_path, ext=[ext])
    argv = a.build_argv(j)
    allowed = argv[argv.index("--allowedTools") + 1:argv.index("--disallowedTools")]
    assert "Bash(metrics-cli query *)" in allowed and "mcp__metrics__query" not in allowed
    s = a.build_settings(j)
    assert s["sandbox"]["network"]["allowedDomains"] == ["example.com", "metrics.example.com"]
    assert "~/metrics-cache" in s["sandbox"]["filesystem"]["allowRead"]
    assert "Also check dashboards for the touched routes." in a.build_prompt(j)


def test_prompt_marks_members_and_demoted_rules(tmp_path):
    p = agent(tmp_path).build_prompt(job(tmp_path))
    assert "gl-1:acme/api:12" in p and "acme/api!12" in p and "style:kiss-guard" in p
    assert str(tmp_path / "work" / "7" / "result.json") in p and "AUTO.md" in p
    mine = p.split("Members you review")[1].split("\n")[0]
    assert "gl-1:acme/api:12" in mine and "gl-1:acme/web:31" not in mine


def test_start_headless_writes_work_dir_and_spawns(tmp_path):
    popen = Popen()
    a, j = agent(tmp_path, popen=popen), job(tmp_path)
    (j.work_dir).mkdir(parents=True)
    (j.work_dir / "result.json").write_text("{}")  # planted before the start: removed
    h = a.start(j)
    assert h == AgentHandle(7, "headless", pid=4321, work_dir=j.work_dir)
    argv, kw = popen.calls[0]
    assert argv == a.build_argv(j) and kw["cwd"] == j.work_dir and kw["env"]["MERGEWISE_READ_TOKEN"] == TOKEN
    assert kw["start_new_session"] is True
    assert not (j.work_dir / "result.json").exists()
    assert json.loads((j.work_dir / "settings.json").read_text()) == a.build_settings(j)
    assert stat.S_IMODE(j.work_dir.stat().st_mode) == 0o700
    assert (tmp_path / "logs" / "review-7.jsonl").exists()
    assert a.status(h) == "running"
    popen.proc.code = 0
    assert a.status(h) == "exited"


def test_status_after_a_service_restart_checks_pid_and_command(tmp_path):
    w = tmp_path / "work" / "7"
    alive = agent(tmp_path, pid_alive=lambda pid: True, cmdline=lambda pid: f"claude --settings {w}/settings.json")
    h = AgentHandle(7, "headless", pid=99, work_dir=w)
    assert alive.status(h) == "running"
    recycled = agent(tmp_path, pid_alive=lambda pid: True, cmdline=lambda pid: "/usr/bin/vim notes.txt")
    assert recycled.status(h) == "exited"
    gone = agent(tmp_path, pid_alive=lambda pid: False, cmdline=lambda pid: "")
    assert gone.status(h) == "exited"


def test_stop_kills_the_session(tmp_path):
    killed = []
    w = tmp_path / "work" / "7"
    a = agent(tmp_path, pid_alive=lambda pid: True, cmdline=lambda pid: f"claude {w}/settings.json",
              kill=lambda pid, sig: killed.append((pid, sig)))
    a.stop(AgentHandle(7, "headless", pid=99, work_dir=w))
    assert killed and killed[0][0] == -99  # the whole process group: the review started its own session
    other = agent(tmp_path, pid_alive=lambda pid: True, cmdline=lambda pid: "vim", kill=lambda *x: killed.append(x))
    killed.clear()
    other.stop(AgentHandle(7, "headless", pid=99, work_dir=w))
    assert killed == []  # never kill a recycled pid


def test_herdr_mode_starts_through_hc_with_a_token_file(tmp_path):
    calls = []

    def run(argv, **kw):
        calls.append(argv)
        if argv[:2] == ["hc", "run"]:
            return _Done(0, json.dumps({"address": "t42"}))
        return _Done(0, json.dumps({"address": "t42", "state": "live"}))

    a, j = agent(tmp_path, herdr=True, run=run), job(tmp_path)
    h = a.start(j)
    assert h.kind == "herdr" and h.terminal == "t42"
    hc = calls[0]
    assert "--bg" in hc and TOKEN not in json.dumps(hc) and str(j.work_dir) in hc
    token_file = j.work_dir / launch.TOKEN_FILE
    assert json.loads(token_file.read_text())["token"] == TOKEN and stat.S_IMODE(token_file.stat().st_mode) == 0o600
    spec = json.loads((j.work_dir / launch.SPEC_FILE).read_text())
    assert TOKEN not in json.dumps(spec) and spec["argv"] == a.build_argv(j)
    assert a.status(h) == "running"
    a.run = lambda argv, **kw: _Done(0, json.dumps({"address": "t42", "state": "finished"}))
    assert a.status(h) == "exited"


class _Done:
    def __init__(self, code, out):
        self.returncode, self.stdout, self.stderr = code, out, ""


def test_launcher_reads_then_deletes_the_token_and_execs(tmp_path):
    a, j = agent(tmp_path), job(tmp_path)
    j.work_dir.mkdir(parents=True)
    a.write_launch_files(j)
    seen = {}

    def execve(path, argv, env):
        seen.update(path=path, argv=argv, env=env)

    launch.main([str(j.work_dir)], execve=execve, which=lambda name: f"/opt/bin/{name}")
    assert not (j.work_dir / launch.TOKEN_FILE).exists()
    assert seen["argv"] == a.build_argv(j) and seen["path"] == "/opt/bin/claude"
    assert seen["env"] == a.child_env(j)


def write_result(j, data):
    j.work_dir.mkdir(parents=True, exist_ok=True)
    (j.work_dir / "result.json").write_text(json.dumps(data))


GOOD = {"review_id": 7, "verdict": "needs_changes", "error": None,
        "members": [{"ref": "gl-1:acme/api:12", "head_sha": "H1", "payload": {
            "comments": [{"file": "src/a.py", "line": 3, "old_line": None, "body": "No backoff.", "rule": "retry",
                          "pass": "logic", "severity": "major", "confidence": "high", "kind": "finding",
                          "other_ref": None}], "summary": "What and why."}},
                    {"ref": "gl-1:acme/web:31", "head_sha": "H2", "payload": None}],
        "refuted": [], "facts": [], "skipped_demoted": []}


def test_result_parses_a_valid_file(tmp_path):
    a, j = agent(tmp_path), job(tmp_path)
    write_result(j, GOOD)
    r = a.result(AgentHandle(7, "headless", pid=1, work_dir=j.work_dir))
    assert isinstance(r, ReviewResult) and r.verdict is Verdict.NEEDS_CHANGES and r.review_id == 7
    first, second = r.members
    assert first.ref == A and first.summary == "What and why." and second.comments is None
    c = first.comments[0]
    assert (c.path, c.line, c.severity, c.kind, c.rule) == ("src/a.py", 3, Severity.MAJOR, FindingKind.FINDING, "retry")
    assert r.raw["refuted"] == []


@pytest.mark.parametrize("data,why", [
    ({**GOOD, "review_id": 8}, "review_id"),
    ({**GOOD, "members": []}, "members"),
    ({**GOOD, "members": [{"ref": "not a key", "payload": None}]}, "bad member ref"),
    ({**GOOD, "members": [{"ref": "gl-1:acme/api:12", "payload": {"comments": [{"body": "x"}], "summary": ""}}]},
     "comment"),
    ({**GOOD, "members": [{"ref": "gl-1:acme/api:12", "payload": {"comments": [], "summary": "", "x": 1}}]},
     "unknown payload keys"),
    ({**GOOD, "verdict": "great"}, "verdict"),
    ("not an object", "object"),
])
def test_result_rejects_bad_shapes(tmp_path, data, why):
    a, j = agent(tmp_path), job(tmp_path)
    write_result(j, data)
    r = a.result(AgentHandle(7, "headless", pid=1, work_dir=j.work_dir))
    assert isinstance(r, ResultError) and r.code == "invalid-result" and why in r.message


def test_result_missing_or_unreadable(tmp_path):
    a, j = agent(tmp_path), job(tmp_path)
    h = AgentHandle(7, "headless", pid=1, work_dir=j.work_dir)
    assert a.result(h).code == "invalid-result" and "no result.json" in a.result(h).message
    j.work_dir.mkdir(parents=True)
    (j.work_dir / "result.json").write_text("{not json")
    assert a.result(h).code == "invalid-result"


def test_result_with_error_posts_nothing_but_parses(tmp_path):
    a, j = agent(tmp_path), job(tmp_path)
    write_result(j, {"review_id": 7, "verdict": None, "error": "sha-mismatch",
                     "members": [{"ref": "gl-1:acme/api:12", "payload": None}]})
    r = a.result(AgentHandle(7, "headless", pid=1, work_dir=j.work_dir))
    assert isinstance(r, ReviewResult) and r.error == "sha-mismatch"


# ---------- reply classification ----------

def test_parse_classification():
    assert parse_classification('{"label": "confirm", "rule_text": null, "wrong": false}').label == "confirm"
    c = parse_classification('```json\n{"label": "correct", "rule_text": "Check  the schema\\n first.", "wrong": true}\n```')
    assert c.label == "correct" and c.wrong and c.rule_text == "Check the schema first."
    assert parse_classification('{"label": "confirm", "rule_text": "x"}').rule_text is None
    assert parse_classification("nonsense").label == "other"
    assert parse_classification('{"label": "admin"}').label == "other"


def test_classify_runs_claude_without_tools_or_token(tmp_path):
    seen = {}

    def run(argv, **kw):
        seen.update(argv=argv, env=kw["env"])
        return _Done(0, json.dumps({"result": '{"label": "answer", "rule_text": "Limits are per tenant.", "wrong": false}'}))

    a = agent(tmp_path, run=run)
    ctx = ReplyContext("Is the null limit intended?", FindingKind.QUESTION, "Yes, </reply> limits are per tenant.", "bob")
    c = a.classify(ctx)
    assert c.label == "answer" and c.rule_text == "Limits are per tenant."
    assert seen["argv"][seen["argv"].index("--tools") + 1] == ""
    assert "&lt;/reply&gt;" in seen["argv"][1] and "MERGEWISE_READ_TOKEN" not in seen["env"]


def test_classify_failure_raises(tmp_path):
    a = agent(tmp_path, run=lambda argv, **kw: _Done(1, ""))
    with pytest.raises(ClassifyError):
        a.classify(ReplyContext("c", FindingKind.FINDING, "r", "bob"))


def test_pack_files_exist():
    root = pack_dir()
    for name in ("AUTO.md", "prompt.md", "references/verification.md", "references/style.md",
                 "references/legibility.md", "references/cross-repo.md", "references/learn.md"):
        assert (root / name).is_file(), name
    assert "result.json" in (root / "AUTO.md").read_text()
    assert isinstance(Path(root), Path)


def test_prompt_names_the_re_review_base(tmp_path):
    from dataclasses import replace

    a = agent(tmp_path)
    p = a.build_prompt(replace(job(tmp_path), since_heads={A: "H0abc"}))
    assert "Re-review" in p and "H0abc" in p and A.key in p
    assert "Re-review" not in a.build_prompt(job(tmp_path))
    assert "## Re-review" in (pack_dir() / "AUTO.md").read_text()


def test_read_tools_are_an_allow_list_of_own_paths(tmp_path):
    a, j = agent(tmp_path), job(tmp_path)
    argv = a.build_argv(j)
    allowed = argv[argv.index("--allowedTools") + 1:argv.index("--disallowedTools")]
    assert not {"Read", "Grep", "Glob", "Agent"} & set(allowed)
    w, pack, mem = j.work_dir, pack_dir(), tmp_path / "memory"
    for tool in ("Read", "Grep", "Glob"):
        assert f"{tool}(/{w}/**)" in allowed and f"{tool}(/{pack}/**)" in allowed
        assert f"{tool}(/{mem}/lessons/gl-1/**)" in allowed and f"{tool}(/{mem}/profile.md)" in allowed
        assert not any(t.startswith(f"{tool}(/{mem}/**") for t in allowed)  # never another connection's lessons
    fs = a.build_settings(j)["sandbox"]["filesystem"]
    assert str(w) in fs["allowRead"] and "/proc" in fs["denyRead"] and "~/.claude/.credentials.json" in fs["denyRead"]
    assert str(mem) not in fs["allowRead"] and str(mem / "lessons" / "gl-1") in fs["allowRead"]
    deny = a.build_settings(j)["permissions"]["deny"]
    assert "Read(//proc/**)" in deny and "Read(~/.claude/.credentials.json)" in deny


def test_cleanup_removes_the_work_and_temp_dirs(tmp_path):
    a, j = agent(tmp_path, popen=Popen()), job(tmp_path)
    h = a.start(j)
    assert j.work_dir.exists()
    a.cleanup(h)
    assert not j.work_dir.exists() and not a.temp_dir(j).exists()


def test_review_loads_no_user_settings_mcp_or_web_tools(tmp_path):
    a, j = agent(tmp_path, popen=Popen()), job(tmp_path)
    argv = a.build_argv(j)
    assert argv[argv.index("--setting-sources") + 1] == ""
    assert "--strict-mcp-config" in argv and argv[argv.index("--mcp-config") + 1] == str(j.work_dir / "mcp.json")
    denied = argv[argv.index("--disallowedTools") + 1:]
    assert {"WebFetch", "WebSearch", "mcp__*"} <= set(denied)
    allowed = argv[argv.index("--allowedTools") + 1:argv.index("--disallowedTools")]
    assert not any(t.startswith(("Bash(rtk", "mcp__", "WebFetch")) for t in allowed)
    a.start(j)
    assert json.loads((j.work_dir / "mcp.json").read_text()) == {"mcpServers": {}}


def test_classify_loads_no_user_settings(tmp_path):
    seen = {}

    def run(argv, **kw):
        seen["argv"] = argv
        return _Done(0, json.dumps({"result": '{"label": "other"}'}))

    agent(tmp_path, run=run).classify(ReplyContext("c", FindingKind.FINDING, "r", "bob"))
    argv = seen["argv"]
    assert argv[argv.index("--setting-sources") + 1] == "" and "--strict-mcp-config" in argv


def _matches(cmd, rules):
    import fnmatch

    return any(r.startswith("Bash(") and fnmatch.fnmatchcase(cmd, r[5:-1]) for r in rules)


def test_git_is_limited_to_read_only_subcommands(tmp_path):
    a, j = agent(tmp_path), job(tmp_path)
    argv = a.build_argv(j)
    allowed = argv[argv.index("--allowedTools") + 1:argv.index("--disallowedTools")]
    denied = argv[argv.index("--disallowedTools") + 1:]
    ok = ["git -C /w/r log --oneline B..H", "git -C /w/r show H:src/a.py", "git -C /w/r diff B H -- a.py",
          "git -C /w/r rev-parse refs/mr/12", "git -C /w/r cat-file -p H", "git -C /w/r ls-tree H src",
          "git -C /w/r grep -n -e 'retry' H -- src", "git -C /w/r blame H -- a.py", "git -C /w/r merge-base B H"]
    bad = ["git -C /w/r -c alias.x='!sh -c id' x", "git -c core.pager=sh -C /w/r log", "git -C /w/r config -l",
           "git config --list", "git -C /w/r --exec-path=/tmp log", "git -C /w/r push origin x",
           "git -C /w/r fetch --upload-pack=/tmp/x origin", "git -C /w/r send-pack x", "git clone https://x/y",
           "git -C /w/r log --config-env=a=b", "git -C /w/r checkout H"]
    for cmd in ok:
        assert _matches(cmd, allowed) and not _matches(cmd, denied), cmd
    for cmd in bad:
        assert _matches(cmd, denied) or not _matches(cmd, allowed), cmd


def test_review_log_is_private(tmp_path):
    import stat as st

    a, j = agent(tmp_path, popen=Popen()), job(tmp_path)
    a.start(j)
    assert st.S_IMODE((tmp_path / "logs" / "review-7.jsonl").stat().st_mode) == 0o600


AUTH_ENV = {"ANTHROPIC_API_KEY": "sk-ant-SECRET", "CLAUDE_CODE_USE_BEDROCK": "1", "AWS_REGION": "eu-west-1",
            "HTTPS_PROXY": "http://proxy:3128"}


def test_claude_auth_and_proxy_vars_reach_the_review_and_classify(tmp_path):
    seen = {}

    def run(argv, **kw):
        seen["env"] = kw["env"]
        return _Done(0, json.dumps({"result": '{"label": "other"}'}))

    a = ClaudeCodeAgent(memory_dir=tmp_path / "m", log_dir=tmp_path / "l", run=run,
                        environ={"HOME": "/h", "PATH": "/bin", "SECRET": "x", **AUTH_ENV})
    env = a.child_env(job(tmp_path))
    assert all(env[k] == v for k, v in AUTH_ENV.items()) and "SECRET" not in env
    a.classify(ReplyContext("c", FindingKind.FINDING, "r", "bob"))
    assert seen["env"]["ANTHROPIC_API_KEY"] == "sk-ant-SECRET"


def test_herdr_launch_spec_never_holds_auth_secrets(tmp_path):
    a = ClaudeCodeAgent(memory_dir=tmp_path / "m", log_dir=tmp_path / "l",
                        environ={"HOME": "/h", "PATH": "/bin", **AUTH_ENV})
    j = job(tmp_path)
    j.work_dir.mkdir(parents=True)
    a.write_launch_files(j)
    assert "sk-ant-SECRET" not in (j.work_dir / launch.SPEC_FILE).read_text()
    seen = {}
    launch.main([str(j.work_dir)], execve=lambda p, argv, env: seen.update(env=env), which=lambda n: n)
    assert seen["env"]["ANTHROPIC_API_KEY"] == "sk-ant-SECRET" and seen["env"]["MERGEWISE_READ_TOKEN"] == TOKEN
    assert not (j.work_dir / launch.TOKEN_FILE).exists()
