"""ClaudeCodeAgent: the ReviewerAgent port on Claude Code, run headless (a background process) or in a Herdr
terminal. The connection's read token reaches the review only through its environment, never its argv, settings
or prompt."""
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Literal

from mergewise.adapters.hosts import registry
from mergewise.application.ports.reviewer_agent import (
    AgentHandle,
    Classification,
    ReplyContext,
    ResultError,
    ReviewJob,
    ReviewResult,
)

from . import launch, sandbox
from .classify import ClassifyError, build_prompt, parse_classification
from .result import read_result

CLASSIFY_TIMEOUT_S = 120
PASSED_ENV = ("HOME", "USER", "LOGNAME", "PATH", "LANG")
# How Claude Code authenticates and reaches the network, taken from the service environment as they are.
CLAUDE_ENV = ("ANTHROPIC_BASE_URL", "ANTHROPIC_MODEL", "ANTHROPIC_SMALL_FAST_MODEL", "CLAUDE_CODE_USE_BEDROCK",
              "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CONFIG_DIR", "AWS_REGION", "AWS_PROFILE", "CLOUD_ML_REGION",
              "ANTHROPIC_VERTEX_PROJECT_ID", "GOOGLE_APPLICATION_CREDENTIALS", "HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY",
              "https_proxy", "http_proxy", "no_proxy")
CLAUDE_SECRET_ENV = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY",
                     "AWS_SESSION_TOKEN", "AWS_BEARER_TOKEN_BEDROCK")


def pack_dir() -> Path:
    """The generic review prompt pack shipped in the package."""
    return Path(__file__).resolve().parents[3] / "reviewer"


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _cmdline(pid: int) -> str:
    try:
        out = subprocess.run(["ps", "-o", "command=", "-p", str(pid)], check=False, capture_output=True, text=True,
                             timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return out.stdout.strip()


class ClaudeCodeAgent:
    def __init__(self, memory_dir: Path, log_dir: Path, claude_bin: str = "claude", herdr: bool = False,
                 popen=subprocess.Popen, run=subprocess.run, environ: dict | None = None,
                 pid_alive: Callable[[int], bool] = _pid_alive, cmdline: Callable[[int], str] = _cmdline,
                 kill=os.kill, pack: Path | None = None):
        self.memory_dir = Path(memory_dir)
        self.log_dir = Path(log_dir)
        self.claude_bin = claude_bin
        self.herdr = herdr
        self.popen = popen
        self.run = run
        self.environ = os.environ if environ is None else environ
        self.pid_alive = pid_alive
        self.cmdline = cmdline
        self.kill = kill
        self.pack = Path(pack) if pack else pack_dir()
        self._procs: dict[int, object] = {}

    # ------------------------------------------------------------------ what the review gets
    def _network_hosts(self, job: ReviewJob) -> list[str]:
        return registry.network_hosts(job.host_kind, job.base_url)

    @staticmethod
    def _conn(job: ReviewJob) -> str:
        return job.refs[0].connection_id if job.refs else ""

    def build_settings(self, job: ReviewJob) -> dict:
        return sandbox.build_settings(job.work_dir, self.pack, self.memory_dir, self._network_hosts(job),
                                      job.extensions, self._conn(job))

    def build_prompt(self, job: ReviewJob) -> str:
        rows = "\n".join(f"- `{r.key}` ({registry.display_ref(r, job.host_kind)})" for r in job.refs)
        mine = [r for r in job.refs if r in job.mine_refs]
        readonly = [r for r in job.refs if r not in job.mine_refs]
        fragments = "".join(f"\nExtension `{e.name}`:\n{e.prompt_fragment}\n" for e in job.extensions)
        if job.since_heads:
            bases = ", ".join(f"`{r.key}` since `{h}`" for r, h in sorted(job.since_heads.items()))
            fragments = (f"\nRe-review (AUTO.md \"Re-review\"): review only what changed: {bases}. The diff from that "
                         "head to the current head is the focus; earlier threads are context; never repeat an "
                         "earlier comment.\n" + fragments)
        return (self.pack / "prompt.md").read_text(encoding="utf-8").format(
            review_id=job.review_id, pack=self.pack, members_table=rows,
            mine=", ".join(f"`{r.key}`" for r in mine) or "none",
            readonly=", ".join(f"`{r.key}`" for r in readonly) or "none",
            work=job.work_dir, memory=self.memory_dir, connection=self._conn(job),
            demoted=", ".join(job.demoted_rules) or "none", extensions=fragments).strip()

    def build_argv(self, job: ReviewJob) -> list[str]:
        # the prompt first: --allowedTools/--disallowedTools are variadic and would swallow a trailing prompt
        # no user or project settings (their allow rules, hooks and MCP servers would reach outside the sandbox)
        return [self.claude_bin, self.build_prompt(job), "-p", "--output-format", "stream-json", "--verbose",
                "--permission-mode", "dontAsk", "--setting-sources", "",
                "--strict-mcp-config", "--mcp-config", str(job.work_dir / "mcp.json"),
                "--settings", str(job.work_dir / "settings.json"),
                "--allowedTools", *sandbox.allowed_tools(job.work_dir, job.extensions, self.pack, self.memory_dir,
                                                         self._conn(job)),
                "--disallowedTools", *sandbox.disallowed_tools()]

    def _claude_env(self, secrets: bool = True) -> dict:
        names = PASSED_ENV + CLAUDE_ENV + (CLAUDE_SECRET_ENV if secrets else ())
        return {k: self.environ[k] for k in names if k in self.environ}

    def _env(self, job: ReviewJob, token: str, basic: str, secrets: bool = True) -> dict:
        env = self._claude_env(secrets)
        bin_dir = str(Path(sys.executable).parent)
        env["PATH"] = bin_dir + (os.pathsep + env["PATH"] if env.get("PATH") else "")
        git = {
            f"http.{job.base_url.rstrip('/')}/.extraHeader": f"Authorization: Basic {basic}",
            "credential.helper": "",
            # parallel lazy fetches into one blobless clone can leave the commit-graph ahead of the object store
            "core.commitGraph": "false",
            "fetch.writeCommitGraph": "false",
        }
        connection_id = job.refs[0].connection_id if job.refs else ""
        env.update({
            job.read_token_env: token,
            "MERGEWISE_REVIEWER": "1",
            "MERGEWISE_CONNECTION_ID": connection_id,
            "MERGEWISE_HOST_KIND": job.host_kind,
            "MERGEWISE_BASE_URL": job.base_url,
            "MERGEWISE_WORK_DIR": str(job.work_dir),
            "CLAUDE_CODE_TMPDIR": str(self.temp_dir(job)),
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_CONFIG_COUNT": str(len(git)),
        })
        for n, (k, v) in enumerate(git.items()):
            env[f"GIT_CONFIG_KEY_{n}"] = k
            env[f"GIT_CONFIG_VALUE_{n}"] = v
        return env

    def child_env(self, job: ReviewJob) -> dict:
        return self._env(job, job.read_token, launch.basic(job.read_token))

    @staticmethod
    def temp_dir(job: ReviewJob) -> Path:
        """A short per-review temp dir, so the sandbox's writable temp is not shared with other sessions."""
        base = Path("/tmp") if os.name == "posix" else Path(tempfile.gettempdir())
        return base / f"mw{job.review_id}"

    # ------------------------------------------------------------------ running it
    def _prepare(self, job: ReviewJob) -> None:
        """A fresh work dir: nothing planted before the review started (a result file, a clone) is used."""
        for d in (job.work_dir, self.temp_dir(job)):
            if d.exists():
                shutil.rmtree(d)
            d.mkdir(parents=True, mode=0o700)
            d.chmod(0o700)
        (job.work_dir / "settings.json").write_text(json.dumps(self.build_settings(job), indent=2) + "\n")
        (job.work_dir / "mcp.json").write_text(json.dumps({"mcpServers": {}}) + "\n")

    def write_launch_files(self, job: ReviewJob) -> None:
        """launch.json holds no secret; the read token and Claude's auth secrets go in a 0600 file read once."""
        spec = {"argv": self.build_argv(job), "env": self._env(job, launch.TOKEN, launch.TOKEN_BASIC, secrets=False)}
        (job.work_dir / launch.SPEC_FILE).write_text(json.dumps(spec, indent=2))
        token = job.work_dir / launch.TOKEN_FILE
        fd = os.open(token, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump({"token": job.read_token,
                       "env": {k: self.environ[k] for k in CLAUDE_SECRET_ENV if k in self.environ}}, f)

    def start(self, job: ReviewJob) -> AgentHandle:
        self._prepare(job)
        self.log_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        if self.herdr:
            return self._start_herdr(job)
        log_path = self.log_dir / f"review-{job.review_id}.jsonl"
        fd = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)  # private: it holds diffs
        os.chmod(log_path, 0o600)
        with os.fdopen(fd, "ab") as log:
            proc = self.popen(self.build_argv(job), cwd=job.work_dir, env=self.child_env(job), stdout=log,
                              stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, start_new_session=True)
        self._procs[job.review_id] = proc
        return AgentHandle(job.review_id, "headless", pid=proc.pid, work_dir=job.work_dir)

    def _start_herdr(self, job: ReviewJob) -> AgentHandle:
        self.write_launch_files(job)
        argv = ["hc", "run", "--bg", "--json", "--name", f"mw-review-{job.review_id}", "--cwd", str(job.work_dir),
                "--no-parent", "--outlive-parent", "--",
                sys.executable, "-m", "mergewise.adapters.agents.claude_code.launch", str(job.work_dir)]
        out = self.run(argv, capture_output=True, text=True, timeout=30)
        try:
            terminal = json.loads(out.stdout)["address"]
        except (ValueError, KeyError, TypeError):
            (job.work_dir / launch.TOKEN_FILE).unlink(missing_ok=True)
            raise RuntimeError(f"hc run failed ({out.returncode})") from None
        return AgentHandle(job.review_id, "herdr", terminal=terminal, work_dir=job.work_dir)

    def _ours(self, handle: AgentHandle) -> bool:
        """The pid is still this review's claude (a stored pid may be reused after a reboot)."""
        if handle.pid is None or not self.pid_alive(handle.pid):
            return False
        return handle.work_dir is not None and str(handle.work_dir) in self.cmdline(handle.pid)

    def status(self, handle: AgentHandle) -> Literal["running", "exited"]:
        if handle.kind == "herdr" and handle.terminal:
            out = self.run(["hc", "get", handle.terminal, "--json"], capture_output=True, text=True, timeout=10)
            try:
                state = json.loads(out.stdout).get("state")
            except (ValueError, AttributeError):
                state = None
            return "running" if out.returncode == 0 and state == "live" else "exited"
        proc = self._procs.get(handle.review_id)
        if proc is not None:
            return "running" if proc.poll() is None else "exited"
        return "running" if self._ours(handle) else "exited"

    def cleanup(self, handle: AgentHandle) -> None:
        """Remove the review's work and temp dirs once it ended: no later review ever sees its clones."""
        if handle.work_dir is not None:
            shutil.rmtree(handle.work_dir, ignore_errors=True)
            base = Path("/tmp") if os.name == "posix" else Path(tempfile.gettempdir())
            shutil.rmtree(base / f"mw{handle.review_id}", ignore_errors=True)

    def stop(self, handle: AgentHandle) -> None:
        if handle.kind == "herdr" and handle.terminal:
            self.run(["hc", "kill", handle.terminal], capture_output=True, text=True, timeout=10)
            return
        if self._ours(handle):
            try:
                self.kill(-handle.pid if os.name == "posix" and handle.pid > 1 else handle.pid, signal.SIGTERM)
            except (ProcessLookupError, PermissionError):
                pass

    def result(self, handle: AgentHandle) -> ReviewResult | ResultError:
        if handle.work_dir is None:
            return ResultError("invalid-result", "the review has no work dir")
        (handle.work_dir / launch.TOKEN_FILE).unlink(missing_ok=True)  # a Herdr launch that never ran
        return read_result(handle.work_dir / "result.json", handle.review_id)

    # ------------------------------------------------------------------ learning
    def classify(self, reply: ReplyContext) -> Classification:
        argv = [self.claude_bin, build_prompt(reply.comment_body, reply.reply_body), "-p", "--output-format", "json",
                "--setting-sources", "", "--permission-mode", "dontAsk", "--tools", "", "--strict-mcp-config",
                "--no-session-persistence"]
        env = self._claude_env()
        env["MERGEWISE_REVIEWER"] = "1"
        try:
            with tempfile.TemporaryDirectory(prefix="mergewise-classify-") as neutral:  # no project settings apply
                proc = self.run(argv, env=env, capture_output=True, text=True, timeout=CLASSIFY_TIMEOUT_S,
                                stdin=subprocess.DEVNULL, cwd=neutral)
        except (OSError, subprocess.TimeoutExpired) as e:
            raise ClassifyError(type(e).__name__) from None
        try:
            outer = json.loads(proc.stdout)
        except (ValueError, TypeError):
            outer = None
        if proc.returncode != 0 or not isinstance(outer, dict) or outer.get("is_error"):
            raise ClassifyError(f"claude exited {proc.returncode}")
        return parse_classification(outer.get("result"))
