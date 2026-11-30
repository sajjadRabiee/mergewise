import json

from mergewise.legacy import db, runner

P1 = "acme/backend-api"
P2 = "acme/backend"
WRAPPER = runner.RUN_REVIEW


def conn(tmp_path):
    return db.connect(tmp_path / "t.sqlite")


class FakeHerdr:
    def __init__(self, workspaces=None, rc=0, tabs=None):
        self.calls = []
        self.workspaces = workspaces if workspaces is not None else [{"label": "mr-review", "workspace_id": "wY"}]
        self.rc = rc
        self.tabs = tabs if tabs is not None else []

    def __call__(self, argv):
        self.calls.append(list(argv))
        if self.rc:
            return self.rc, ""
        if argv[:2] == ["workspace", "list"]:
            return 0, json.dumps({"result": {"workspaces": self.workspaces}})
        if argv[:2] == ["tab", "create"]:
            return 0, json.dumps({"result": {"tab": {"tab_id": "wY:t9"}, "root_pane": {"pane_id": "wY:t9:p1"}}})
        if argv[:2] == ["tab", "list"]:
            return 0, json.dumps({"result": {"tabs": [{"tab_id": t} for t in self.tabs]}})
        return 0, "{}"


class FakePopen:
    def __init__(self):
        self.calls = []

    def __call__(self, argv, **kw):
        self.calls.append((argv, kw))

        class P:
            pid = 4242
        return P()


def seed_mr(c, project=P1, iid=1456, head="H1"):
    c.execute("INSERT INTO mrs(project, iid, head_sha) VALUES (?,?,?)", (project, iid, head))
    c.commit()


def test_start_uses_herdr_tab_when_workspace_exists(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "PROMPTS_DIR", tmp_path / "data/prompts")
    c = conn(tmp_path)
    seed_mr(c)
    h, po = FakeHerdr(), FakePopen()
    rid = runner.start(c, "k", [f"{P1}!1456"], 1000.0, herdr=h, popen=po)
    tc = next(x for x in h.calls if x[:2] == ["tab", "create"])
    assert tc[tc.index("--workspace") + 1] == "wY" and "--no-focus" in tc
    assert tc[tc.index("--label") + 1] == "api!1456"
    assert ["pane", "run", "wY:t9:p1", *WRAPPER, str(rid)] in h.calls
    assert po.calls == []
    row = c.execute("SELECT * FROM reviews WHERE id=?", (rid,)).fetchone()
    assert row["status"] == "running" and row["herdr_tab"] == "wY:t9" and row["pid"] is None
    assert json.loads(row["heads_json"]) == {f"{P1}!1456": "H1"}
    assert f"review id {rid}" in (tmp_path / f"data/prompts/{rid}.md").read_text()
    s = c.execute("SELECT * FROM sets WHERE key='k'").fetchone()
    assert json.loads(s["members_json"]) == [f"{P1}!1456"] and s["last_reviewed_heads_json"] == "{}"
    assert row["set_id"] == s["id"]


def test_start_headless_when_herdr_down(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "PROMPTS_DIR", tmp_path / "data/prompts")
    monkeypatch.setattr(runner, "LOG_DIR", tmp_path / "logs")
    c = conn(tmp_path)
    seed_mr(c)
    po = FakePopen()
    rid = runner.start(c, "k", [f"{P1}!1456"], 1000.0, herdr=FakeHerdr(rc=1), popen=po)
    argv, kw = po.calls[0]
    assert argv == [*WRAPPER, str(rid), "--headless"]
    assert kw["stdout"].name.endswith(f"review-{rid}.log")
    row = c.execute("SELECT * FROM reviews WHERE id=?", (rid,)).fetchone()
    assert row["herdr_tab"] is None and row["pid"] == 4242 and row["status"] == "running"


def test_start_headless_when_no_workspace(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "PROMPTS_DIR", tmp_path / "data/prompts")
    monkeypatch.setattr(runner, "LOG_DIR", tmp_path / "logs")
    c = conn(tmp_path)
    seed_mr(c)
    po = FakePopen()
    runner.start(c, "k", [f"{P1}!1456"], 1000.0, herdr=FakeHerdr(workspaces=[]), popen=po)
    assert len(po.calls) == 1


def test_lock_blocks_second_start(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "PROMPTS_DIR", tmp_path / "data/prompts")
    c = conn(tmp_path)
    seed_mr(c)
    runner.start(c, "k", [f"{P1}!1456"], 1000.0, herdr=FakeHerdr(), popen=FakePopen())
    try:
        runner.start(c, "k2", [f"{P1}!1456"], 1001.0, herdr=FakeHerdr(), popen=FakePopen())
        assert False, "expected RunnerBusy"
    except runner.RunnerBusy:
        pass
    assert c.execute("SELECT COUNT(*) FROM reviews").fetchone()[0] == 1


def running(c, started, pid=None, tab=None):
    c.execute("INSERT INTO reviews(kind,status,started_at,pid,herdr_tab) VALUES ('auto','running',?,?,?)",
              (runner._stamp(started), pid, tab))
    c.commit()
    return c.execute("SELECT MAX(id) FROM reviews").fetchone()[0]


def status(c, rid):
    return c.execute("SELECT status, error FROM reviews WHERE id=?", (rid,)).fetchone()


def test_reap_marks_timeout_stalled(tmp_path):
    c = conn(tmp_path)
    rid = running(c, 0, pid=1)
    runner.reap(c, 2000.0, herdr=FakeHerdr(), pid_alive=lambda p: True)
    assert status(c, rid)["status"] == "stalled"
    assert "timeout" in status(c, rid)["error"]


def test_reap_marks_dead_pid_stalled(tmp_path):
    c = conn(tmp_path)
    rid = running(c, 1000, pid=1)
    runner.reap(c, 1100.0, herdr=FakeHerdr(), pid_alive=lambda p: False)
    assert status(c, rid)["status"] == "stalled"


def test_reap_keeps_live_review(tmp_path):
    c = conn(tmp_path)
    rid = running(c, 1000, pid=1)
    rid2 = running(c, 1000, tab="wY:t9")
    runner.reap(c, 1100.0, herdr=FakeHerdr(tabs=["wY:t9"]), pid_alive=lambda p: True)
    assert status(c, rid)["status"] == "running" and status(c, rid2)["status"] == "running"


def test_reap_marks_missing_tab_stalled(tmp_path):
    c = conn(tmp_path)
    rid = running(c, 1000, tab="wY:t9")
    runner.reap(c, 1100.0, herdr=FakeHerdr(tabs=["other"]), pid_alive=lambda p: True)
    assert status(c, rid)["status"] == "stalled"


def test_reap_herdr_error_does_not_stall(tmp_path):
    c = conn(tmp_path)
    rid = running(c, 1000, tab="wY:t9")
    runner.reap(c, 1100.0, herdr=FakeHerdr(rc=1), pid_alive=lambda p: True)
    assert status(c, rid)["status"] == "running"


def test_reap_closes_old_and_excess_tabs(tmp_path):
    c = conn(tmp_path)
    # 12 finished tabs, finished 1h..12h ago, plus one 2 days old
    for i in range(12):
        c.execute("INSERT INTO reviews(kind,status,finished_at,herdr_tab) VALUES ('auto','done',?,?)",
                  (runner._stamp(100000 - 3600 * (i + 1)), f"t{i}"))
    c.execute("INSERT INTO reviews(kind,status,finished_at,herdr_tab) VALUES ('auto','done',?,'old')",
              (runner._stamp(100000 - 2 * 86400),))
    c.commit()
    h = FakeHerdr(tabs=[f"t{i}" for i in range(12)] + ["old"])
    runner.reap(c, 100000.0, herdr=h, pid_alive=lambda p: True)
    closed = {x[2] for x in h.calls if x[:2] == ["tab", "close"]}
    assert closed == {"t10", "t11", "old"}
    assert c.execute("SELECT herdr_tab FROM reviews WHERE finished_at IS NOT NULL AND herdr_tab IS NOT NULL").fetchall().__len__() == 10


def test_label_for_set():
    refs = ["acme/backend-api!1456", "acme/backend!11750"]
    assert runner.label_for(refs) == "set api!1456+backend!11750"
    assert runner.label_for(["acme/billing!71"]) == "billing!71"
    assert runner.label_for([refs[1]]) == "backend!11750"


def test_start_failure_after_insert_marks_stalled(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "PROMPTS_DIR", tmp_path / "data/prompts")
    monkeypatch.setattr(runner, "LOG_DIR", tmp_path / "logs")
    c = conn(tmp_path)
    seed_mr(c)

    def boom(argv, **kw):
        raise OSError("no exec")
    try:
        runner.start(c, "k", [f"{P1}!1456"], 1000.0, herdr=FakeHerdr(rc=1), popen=boom)
        assert False, "expected OSError"
    except OSError:
        pass
    row = c.execute("SELECT status, error FROM reviews").fetchone()
    assert row["status"] == "stalled" and "no exec" in row["error"]
    runner.start(c, "k2", [f"{P1}!1456"], 1001.0, herdr=FakeHerdr(), popen=FakePopen())  # lock is free


def test_pid_alive_reaps_exited_child():
    import subprocess
    import sys
    import time
    p = subprocess.Popen([sys.executable, "-c", "pass"])
    time.sleep(0.5)
    assert runner._pid_alive(p.pid) is False


def test_reap_timeout_kills_process_group(tmp_path):
    c = conn(tmp_path)
    rid = running(c, 0, pid=77)
    killed = []
    runner.reap(c, 2000.0, herdr=FakeHerdr(), pid_alive=lambda p: True, kill=lambda pid, sig: killed.append((pid, sig)),
                ps=lambda pid: f"uv run --directory x python /a/app/bin/run-review {rid} --headless")
    assert killed == [(77, runner.signal.SIGTERM)]
    h = FakeHerdr(tabs=["wY:t9"])
    rid2 = running(c, 0, tab="wY:t9")
    runner.reap(c, 2000.0, herdr=h, pid_alive=lambda p: True, kill=lambda *a: None)
    assert ["tab", "close", "wY:t9"] in h.calls

def test_prompt_marks_mine_and_readonly_members():
    a, b = f"{P1}!1456", f"{P2}!11750"
    p = runner.build_prompt(5, [a, b], {}, mine_refs=[a])
    assert f"The user reviews (comment only on these): {a}" in p
    assert f"Read-only members: {b}" in p
    unmarked = runner.build_prompt(6, [a], {})
    assert "The user reviews" not in unmarked and "not marked" in unmarked


def test_start_passes_mine_refs(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "PROMPTS_DIR", tmp_path / "data/prompts")
    monkeypatch.setattr(runner, "LOG_DIR", tmp_path / "logs")
    c = conn(tmp_path)
    seed_mr(c)
    seed_mr(c, project=P2, iid=11750, head="H2")
    c.execute("UPDATE mrs SET is_mine_reviewer=1 WHERE project=? AND iid=1456", (P1,))
    c.commit()
    a, b = f"{P1}!1456", f"{P2}!11750"
    rid = runner.start(c, "k", [a, b], 1000.0, herdr=FakeHerdr(rc=1), popen=FakePopen())
    p = (tmp_path / f"data/prompts/{rid}.md").read_text()
    assert f"The user reviews (comment only on these): {a}" in p and f"Read-only members: {b}" in p
    row = c.execute("SELECT mine_refs_json FROM reviews WHERE id=?", (rid,)).fetchone()
    assert json.loads(row["mine_refs_json"]) == [a]



# ---------- the review process: sandbox settings, read-only env, child + record ----------

W = runner.WORK_ROOT / "7"
SECRET_PATHS = ["~/Library/Application Support/glab-cli", "~/.zshrc", "~/.zprofile", "~/.ssh", "~/.claude.json",
                "~/.config", "~/Library/Keychains"]


def test_settings_sandbox_paths_and_hosts():
    s = runner.build_settings(W)
    sb = s["sandbox"]
    assert sb["enabled"] is True and sb["failIfUnavailable"] is True
    assert sb["allowUnsandboxedCommands"] is False and sb["autoAllowBashIfSandboxed"] is False
    assert sb["excludedCommands"] == []  # nothing runs outside the sandbox
    fs = sb["filesystem"]
    assert fs["allowWrite"] == [str(W)]
    assert {str(W / "settings.json"), str(W / "glab")} <= set(fs["denyWrite"])
    for path in SECRET_PATHS + ["~/.claude/secrets"]:
        assert path in fs["denyRead"], path
    # trustd: TLS certificate checks of Go tools (glab) fail inside Seatbelt without it
    assert sb["network"] == {"allowedDomains": ["gitlab.example.com"], "strictAllowlist": True,
                             "allowMachLookup": ["com.apple.trustd.agent", "com.apple.trustd"]}
    deny = s["permissions"]["deny"]
    for path in SECRET_PATHS:
        assert f"Read({path})" in deny and f"Read({path}/**)" in deny, path
    assert f"Edit(/{W}/settings.json)" in deny and f"Edit(/{W}/glab/**)" in deny
    # the skill dir is readable by Bash (dontAsk denies Bash reads outside the working dirs) but never writable
    skill = str(runner.SKILL_DIR)
    assert s["permissions"]["additionalDirectories"] == [skill]
    assert skill in fs["denyWrite"] and f"Edit(/{skill}/**)" in deny


def test_prepare_work_dir_writes_settings_and_isolated_glab_config(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "temp_dir", lambda work: tmp_path / f"mrr{work.name}")
    w = tmp_path / "7"
    runner.prepare_work_dir(w, "ro-tok")
    assert json.loads((w / "settings.json").read_text()) == runner.build_settings(w)
    cfg = (w / "glab/config.yml").read_text()
    assert "host: gitlab.example.com" in cfg and "token: ro-tok" in cfg and "git_protocol: https" in cfg
    assert (w / "glab/config.yml").stat().st_mode & 0o777 == 0o600
    assert (w / "glab").stat().st_mode & 0o777 == 0o700 and w.stat().st_mode & 0o777 == 0o700


def test_prepare_work_dir_starts_fresh(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "temp_dir", lambda work: tmp_path / f"mrr{work.name}")
    w = tmp_path / "7"
    (w / "mr-x-1/hooks").mkdir(parents=True)
    (w / "result.json").write_text("{}")  # planted before the review started
    (tmp_path / "mrr7/stale").mkdir(parents=True)
    runner.prepare_work_dir(w, "ro-tok")
    assert sorted(x.name for x in w.iterdir()) == ["glab", "settings.json"]
    assert list((tmp_path / "mrr7").iterdir()) == []


def test_review_env_has_readonly_token_only():
    import base64

    parent = {"HOME": "/h", "USER": "u", "LOGNAME": "l", "PATH": "/bin", "GITLAB_TOKEN": "write-tok", "SECRET": "x"}
    env = runner.review_env(parent, "ro-tok", W)
    assert env["GITLAB_TOKEN"] == "ro-tok" and env["GLAB_CONFIG_DIR"] == str(W / "glab")
    assert env["MR_AUTO"] == "1" and env["GIT_TERMINAL_PROMPT"] == "0"
    assert env["HOME"] == "/h" and env["PATH"] == "/bin" and "SECRET" not in env
    assert not any("write-tok" in v for v in env.values())
    # git over HTTPS authenticates with the read-only token from env, never from argv
    i = int(env["GIT_CONFIG_COUNT"])
    cfg = {env[f"GIT_CONFIG_KEY_{n}"]: env[f"GIT_CONFIG_VALUE_{n}"] for n in range(i)}
    assert cfg["http.https://gitlab.example.com/.extraHeader"] == \
        "Authorization: Basic " + base64.b64encode(b"oauth2:ro-tok").decode()
    assert cfg["credential.helper"] == ""
    # dry run 6: parallel lazy fetches left a commit in the commit-graph but not in the object store
    assert cfg["core.commitGraph"] == "false" and cfg["fetch.writeCommitGraph"] == "false"
    # a short per-review temp dir: the sandbox's writable temp is then not the shared per-user temp dir
    assert env["CLAUDE_CODE_TMPDIR"] == "/tmp/mrr7"


def test_argv_headless_stream_with_settings_and_prompt_first():
    argv = runner.build_argv("PROMPT", W)
    assert argv[:2] == ["claude", "PROMPT"] and "PROMPT" not in argv[2:]
    assert "-p" in argv and argv[argv.index("--output-format") + 1] == "stream-json" and "--verbose" in argv
    assert argv[argv.index("--permission-mode") + 1] == "dontAsk"
    assert argv[argv.index("--setting-sources") + 1] == "user"
    assert argv[argv.index("--settings") + 1] == str(W / "settings.json")
    i, j = argv.index("--allowedTools"), argv.index("--disallowedTools")
    assert argv[i + 1:j] == runner.allowed_tools(W) and argv[j + 1:] == runner.DISALLOWED_TOOLS
    assert argv.count("--allowedTools") == argv.count("--disallowedTools") == 1


def test_allowlist_is_small_and_capability_scoped():
    a = runner.allowed_tools(W)
    for t in ("Read", "Grep", "Glob", "Agent", "TodoWrite", "Skill(mr-review)", f"Edit(/{W}/**)"):
        assert t in a, t
    assert not any(x.startswith("mcp__") for x in a)  # no MCP server unless an extension adds one
    for cmd in ("git *", "glab api *", "jq *", "sed -n *", "ls *", "grep *", "cat *", "head *", "tail *", "wc *"):
        assert f"Bash({cmd})" in a and f"Bash(rtk {cmd})" in a, cmd
    assert not any("mr-auto" in x or "gitlab_review.py" in x or "gq.py" in x or "dbq.py" in x for x in a)
    assert not any(x.startswith("Write") for x in a) and "Edit" not in a and "Skill" not in a
    # rtk rewrites cat/head/tail to `rtk read …` (dry run 6 lost a `cat` to that)
    assert "Bash(rtk read *)" in a
    assert len([x for x in a if x.startswith("Bash(")]) == 21


def test_denies_record_and_gitlab_writes_plain_and_rtk():
    d = set(runner.DISALLOWED_TOOLS)
    assert "AskUserQuestion" in d
    for s in ("*mr-auto*", "*record*--manual*", "glab mr approve:*", "glab mr merge:*", "glab mr note:*",
              "glab api -X*", "glab api * -f*", "glab api *--field*", "glab api *--input*", "glab api *graphql*",
              "git push*", "git * push*"):
        assert f"Bash({s})" in d and f"Bash(rtk {s})" in d, s
    # spelling-based git/sed/python denies are gone: the sandbox and the read-only token contain those
    assert not any(x in d for x in ("Bash(git *-c *)", "Bash(sed *-i*)", "Bash(python3 -c*)"))


def _matches(cmd, rules):
    import fnmatch

    return any(r.startswith("Bash(") and fnmatch.fnmatchcase(cmd, r[5:-1].replace(":*", "*")) for r in rules)


def test_sample_commands_land_on_the_right_side():
    a, d = runner.allowed_tools(W), runner.DISALLOWED_TOOLS
    allowed = [
        f"git clone --filter=blob:none --no-checkout https://gitlab.example.com/acme/x.git {W}/mr-x-1",
        f"git -C {W}/mr-x-1 diff B H -- config/services.yml", 'glab api "projects/a%2Fb/merge_requests/1"',
        "sed -n 1,20p", "jq -r .sha",
    ]
    denied = [
        "uv run --directory /opt/mergewise mr-auto record --review-id 1 r.json",
        "mr-auto record x --manual", "glab api projects/x/merge_requests/1/notes -fbody=x", "glab mr approve 1",
        "git -C /r push origin x", "python3 -c 'print(1)'", "curl https://x", "security find-generic-password -w",
    ]
    for cmd in allowed:
        assert _matches(cmd, a) and not _matches(cmd, d), cmd
    for cmd in denied:
        for form in (cmd, "rtk " + cmd):
            assert _matches(form, d) or not _matches(form, a), form


def test_prompt_lists_demoted_rules_and_never_record():
    p = runner.build_prompt(5, ["acme/api!1"], {"acme/pricing": ["style:dto", "style:naming"]})
    assert "auto mode" in p and "acme/api!1" in p and f"{runner.work_dir(5)}/result.json" in p
    assert "style:dto" in p and "style:naming" in p and "review id 5" in p
    assert "never run `mr-auto record`" in p and "as the last command" not in p
    assert "none" in runner.build_prompt(6, ["a/b!1"], {})


class FakeProc:
    def __init__(self, lines, rc=0):
        self.stdout = iter(lines)
        self.rc = rc

    def wait(self):
        return self.rc


def _setup_run(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "temp_dir", lambda work: tmp_path / f"mrr{work.name}")
    monkeypatch.setattr(runner, "PROMPTS_DIR", tmp_path / "data/prompts")
    monkeypatch.setattr(runner, "LOG_DIR", tmp_path / "logs")
    monkeypatch.setattr(runner, "WORK_ROOT", tmp_path / "work")
    (tmp_path / "data/prompts").mkdir(parents=True)
    (tmp_path / "data/prompts/7.md").write_text("multi\nline $PROMPT 'q'")


def test_run_review_runs_child_then_records_with_argv_id(tmp_path, monkeypatch):
    import io

    _setup_run(tmp_path, monkeypatch)
    order, seen = [], {}
    events = [json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "reading"}]}}) + "\n"]

    def token_fn(kind="write"):
        order.append(("token", kind))
        return {"readonly": "ro-tok", "write": "write-tok"}[kind]

    def popen(argv, **kw):
        order.append("popen")
        seen.update(argv=argv, **kw)
        return FakeProc(events)

    def record_cli(argv):
        order.append(("record", argv))
        return 0

    out = io.StringIO()
    rc = runner.run_review(7, popen=popen, token_fn=token_fn, environ={"PATH": "/bin", "GITLAB_TOKEN": "write-tok"},
                           record_cli=record_cli, out=out)
    w = tmp_path / "work/7"
    assert rc == 0
    assert order == [("token", "readonly"), "popen", ("record", ["record", "--review-id", "7", str(w / "result.json")])]
    assert seen["argv"][1] == "multi\nline $PROMPT 'q'" and seen["cwd"] == w
    assert seen["env"]["GITLAB_TOKEN"] == "ro-tok" and seen["env"]["GLAB_CONFIG_DIR"] == str(w / "glab")
    assert not any("write-tok" in v for v in seen["env"].values())
    assert (w / "settings.json").exists() and (w / "glab/config.yml").exists()
    assert "reading" in out.getvalue()
    assert (tmp_path / "logs/review-7.jsonl").read_text() == events[0]


def test_run_review_no_record_skips_record(tmp_path, monkeypatch):
    import io

    _setup_run(tmp_path, monkeypatch)
    called = []
    out = io.StringIO()
    rc = runner.run_review(7, no_record=True, popen=lambda a, **k: FakeProc([], rc=0),
                           token_fn=lambda kind="write": called.append(kind) or "t", environ={},
                           record_cli=lambda argv: called.append("record"), out=out)
    assert rc == 0 and called == ["readonly"] and "record skipped" in out.getvalue()


def test_run_review_without_readonly_token_fails_fast(tmp_path, monkeypatch):
    import io

    from mergewise.legacy.gitlab import TokenExpired

    _setup_run(tmp_path, monkeypatch)
    c = conn(tmp_path)
    c.execute("INSERT INTO reviews(id, kind, status, started_at) VALUES (7, 'auto', 'running', 'x')")
    c.commit()
    monkeypatch.setattr(runner.db, "connect", lambda *a, **k: c)

    def token_fn(kind="write"):
        if kind == "readonly":
            raise TokenExpired("no readonly token")
        raise AssertionError("never falls back to the write token")

    def popen(argv, **kw):
        raise AssertionError("no review without the read-only token")
    out = io.StringIO()
    assert runner.run_review(7, popen=popen, token_fn=token_fn, environ={}, record_cli=popen, out=out) == 1
    row = c.execute("SELECT status, error FROM reviews WHERE id=7").fetchone()
    assert row["status"] == "failed" and "token set --readonly" in row["error"]
    assert "token set --readonly" in out.getvalue()


def test_format_event_shows_text_tools_and_denials():
    f = runner.format_event
    assert f(json.dumps({"type": "assistant", "message": {"content": [
        {"type": "text", "text": "Checking the diff"},
        {"type": "tool_use", "name": "Bash", "input": {"command": "git -C /w diff A B"}}]}})) == \
        ["Checking the diff", "⚙ Bash: git -C /w diff A B"]
    assert f(json.dumps({"type": "user", "message": {"content": [
        {"type": "tool_result", "is_error": True, "content": "touch: x: Operation not permitted"}]}})) == \
        ["✗ BLOCKED touch: x: Operation not permitted"]
    res = f(json.dumps({"type": "result", "subtype": "success", "num_turns": 3, "duration_ms": 61000,
                        "permission_denials": [{"tool_name": "Bash", "tool_input": {"command": "curl x"}}]}))
    assert res[0].startswith("■ success: 3 turns, 61s, 1 permission denials") and "✗ denied Bash: curl x" in res[1]
    assert f("not json\n") == ["not json"]
    assert f(json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "content": "ok"}]}})) == []


def test_reap_skips_review_while_posting(tmp_path):
    c = conn(tmp_path)
    rid = running(c, 0, pid=77)  # long past the review timeout, and the pid is gone
    c.execute("UPDATE reviews SET posted_at=? WHERE id=?", (runner._stamp(1700.0), rid))
    c.commit()
    killed = []
    runner.reap(c, 2000.0, herdr=FakeHerdr(), pid_alive=lambda p: False, kill=lambda *a: killed.append(a))
    assert status(c, rid)["status"] == "running" and killed == []
    runner.reap(c, 1700.0 + 601, herdr=FakeHerdr(), pid_alive=lambda p: True, kill=lambda *a: killed.append(a),
                ps=lambda pid: f"python run-review {rid}")
    assert status(c, rid)["status"] == "stalled" and killed


def test_sandbox_denies_home_reads_except_what_the_review_needs():
    s = runner.build_settings(W)
    fs = s["sandbox"]["filesystem"]
    assert "~/" in fs["denyRead"]
    assert fs["allowRead"] == [str(runner.SKILL_DIR), "~/.local/bin/rtk", "~/.claude/settings.json"]
    # the Read/Grep/Glob tools run outside the sandbox: explicit deny rules for what the review never needs
    deny = s["permissions"]["deny"]
    for path in ("~/.zsh_history", "~/.bash_history", "~/.docker", "~/.kube", "~/.aws", "~/.npmrc", "~/.pypirc",
                 "~/.gitconfig"):
        assert f"Read({path})" in deny and f"Read({path}/**)" in deny, path
    assert "Read(~/.claude/projects/**/*.jsonl)" in deny and "Read(~/.claude/projects/**/tool-results/**)" in deny


def test_review_env_ignores_global_gitconfig():
    assert runner.review_env({}, "ro", W)["GIT_CONFIG_GLOBAL"] == "/dev/null"


def test_run_review_keychain_error_fails_with_keychain_and_pauses(tmp_path, monkeypatch):
    import io

    _setup_run(tmp_path, monkeypatch)
    c = conn(tmp_path)
    c.execute("INSERT INTO reviews(id, kind, status, started_at) VALUES (7, 'auto', 'running', 'x')")
    c.commit()
    monkeypatch.setattr(runner.db, "connect", lambda *a, **k: c)

    def token_fn(kind="write"):
        raise RuntimeError("User interaction is not allowed")  # a keyring backend error

    def popen(argv, **kw):
        raise AssertionError("no review without the read-only token")
    assert runner.run_review(7, popen=popen, token_fn=token_fn, environ={}, record_cli=popen, out=io.StringIO()) == 1
    row = c.execute("SELECT status, error FROM reviews WHERE id=7").fetchone()
    assert (row["status"], row["error"]) == ("failed", "keychain")
    assert db.get_state(c, "paused_reason") == "keychain"


def test_env_builders_need_only_what_the_service_manager_provides(monkeypatch):
    """I8: claude needs HOME, USER, LOGNAME (and PATH) under a service manager; the unit sets them and the builders
    pass them on. TMPDIR is not needed, so it is not passed."""
    from mergewise.legacy import classify

    launchd = {"HOME": "/home/alice", "USER": "alice", "LOGNAME": "alice", "PATH": "/usr/bin:/bin"}
    assert {"HOME", "USER", "LOGNAME", "PATH"} <= set(launchd)
    review = runner.review_env(launchd, "ro", W)
    assert all(review[k] == launchd[k] for k in ("HOME", "USER", "LOGNAME", "PATH")) and review["MR_AUTO"] == "1"
    for k in list(__import__("os").environ):
        monkeypatch.delenv(k)
    for k, v in {**launchd, "TMPDIR": "/var/folders/x/T/"}.items():
        monkeypatch.setenv(k, v)
    child = classify.child_env()
    assert child == {**{k: launchd[k] for k in ("HOME", "USER", "LOGNAME", "PATH")}, "MR_AUTO": "1"}


# ---- M2: never kill a recycled pid; M1: stop only what this reap stalled; M6: unknown tab list ----

def test_reap_kills_only_a_pid_still_running_this_review(tmp_path):
    c = conn(tmp_path)
    rid = running(c, 0, pid=77)
    killed = []
    for cmd in ("/usr/bin/vim notes.txt", f"python run-review {rid}2", None):  # recycled, prefix id, gone
        c.execute("UPDATE reviews SET status='running' WHERE id=?", (rid,))
        c.commit()
        runner.reap(c, 2000.0, herdr=FakeHerdr(), pid_alive=lambda p: True,
                    kill=lambda *a: killed.append(a), ps=lambda pid, cmd=cmd: cmd)
        assert status(c, rid)["status"] == "stalled"
    assert killed == []


def test_cmdline_reads_ps(monkeypatch):
    import subprocess

    seen = {}

    def run(argv, **kw):
        seen["argv"] = argv
        return subprocess.CompletedProcess(argv, 0, "python /x/run-review 12 --headless\n", "")
    monkeypatch.setattr(runner.subprocess, "run", run)
    assert runner._cmdline(4242) == "python /x/run-review 12 --headless"
    assert seen["argv"] == ["ps", "-o", "command=", "-p", "4242"]
    monkeypatch.setattr(runner.subprocess, "run", lambda argv, **kw: subprocess.CompletedProcess(argv, 1, "", ""))
    assert runner._cmdline(4242) is None


def test_reap_does_not_stop_a_review_another_reaper_already_stalled(tmp_path, monkeypatch):
    """M1: the row changed between the SELECT and the UPDATE (record finished it, or startup recovery stalled it)."""
    c = conn(tmp_path)
    rid = running(c, 0, pid=77, tab="wY:t9")
    real = runner._stall

    def stall(conn_, r, now, why):
        conn_.execute("UPDATE reviews SET status='done' WHERE id=?", (r,))  # record won the race
        return real(conn_, r, now, why)
    monkeypatch.setattr(runner, "_stall", stall)
    killed, h = [], FakeHerdr(tabs=["wY:t9"])
    runner.reap(c, 2000.0, herdr=h, pid_alive=lambda p: True, kill=lambda *a: killed.append(a),
                ps=lambda pid: f"run-review {rid}")
    assert killed == [] and ["tab", "close", "wY:t9"] not in h.calls
    assert status(c, rid)["status"] == "done"


def test_reap_tab_list_without_tabs_is_unknown(tmp_path):
    c = conn(tmp_path)
    rid = running(c, 1000, tab="wY:t9")

    def herdr(argv):
        return (0, json.dumps({"result": {}})) if argv[:2] == ["tab", "list"] else (0, "{}")
    runner.reap(c, 1100.0, herdr=herdr, pid_alive=lambda p: True)
    assert status(c, rid)["status"] == "running"
    runner.reap(c, 1100.0, herdr=lambda argv: (0, "not json"), pid_alive=lambda p: True)
    assert status(c, rid)["status"] == "running"


def test_reap_commits_the_stall_before_ps_and_herdr(tmp_path):
    """I3: no write transaction is held while ps or herdr runs (record and the dashboard write concurrently)."""
    c = conn(tmp_path)
    rid = running(c, 0, pid=77, tab="wY:t9")
    in_tx = []

    class H(FakeHerdr):
        def __call__(self, argv):
            in_tx.append(("herdr", argv[:2], c.in_transaction))
            return super().__call__(argv)

    def ps(pid):
        in_tx.append(("ps", pid, c.in_transaction))
        return f"run-review {rid} --headless"

    runner.reap(c, 2000.0, herdr=H(tabs=["wY:t9"]), pid_alive=lambda p: True, kill=lambda *a: None, ps=ps)
    assert status(c, rid)["status"] == "stalled"
    assert ("ps", 77, False) in in_tx and all(not tx for *_, tx in in_tx)
