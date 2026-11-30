"""Claude Code settings for a sandboxed review: what its Bash may read, write and reach, and which tools it may use.

Containment is by capability: Bash writes only in the work dir, reaches only the code host (plus extension hosts),
cannot read credential paths, and the session holds only the connection's read token. The tool lists are defense
in depth on top. An optional rtk PreToolUse hook rewrites some commands to `rtk ...` before rules match, so every
command shape is listed in both forms.
"""
import sys
from pathlib import Path

import mergewise

ALLOWED_COMMANDS = [
    "mergewise host fetch *", "mergewise host threads *", "mergewise host clone *",
    "git *", "jq *", "sed -n *", "ls *", "grep *", "cat *", "head *", "tail *", "wc *",
]
READ_TOOLS = ("Read", "Grep", "Glob")
STATIC_TOOLS = ["TodoWrite"]
DENIED_COMMANDS = [
    "mergewise host post*", "mergewise *approve*", "mergewise serve*", "mergewise connections*",
    "git push*", "git * push*", "curl *", "wget *",
]
# Unreadable by sandboxed commands and by the Read/Grep/Glob tools.
SECRET_PATHS = [
    "~/.ssh", "~/.gnupg", "~/.netrc", "~/.git-credentials", "~/.config", "~/.claude.json", "~/.claude/secrets",
    "~/Library/Keychains", "~/.local/share/keyrings", "~/.aws", "~/.kube", "~/.docker", "~/.npmrc", "~/.pypirc",
    "~/.gitconfig", "~/.zshrc", "~/.zprofile", "~/.bashrc", "~/.profile", "~/.zsh_history", "~/.bash_history",
    "~/.claude/.credentials.json",
]
SYSTEM_DENY = ["/proc"]  # Linux: other processes' environments (a service started with env tokens)
READ_TOOL_DENY_PATTERNS = ["~/.claude/projects/**/*.jsonl", "~/.claude/projects/**/tool-results/**"]


def _both(cmd: str) -> tuple[str, str]:
    return cmd, f"rtk {cmd}"


def runtime_read_paths() -> list[str]:
    """What the `mergewise host ...` commands need to run inside the sandbox: the interpreter and the package."""
    paths = {str(Path(sys.prefix)), str(Path(sys.base_prefix)), str(Path(mergewise.__file__).resolve().parents[1])}
    return sorted(paths)


def readable(work: Path, pack: Path, memory: Path, connection_id: str) -> list[str]:
    """The only paths the review may read: its own work dir, the pack, and this connection's memory files."""
    return [str(work), str(pack), str(memory / "profile.md"), str(memory / "lessons" / "_general.md"),
            str(memory / "lessons" / connection_id)]


def allowed_tools(work: Path, extensions, pack: Path | None = None, memory: Path | None = None,
                  connection_id: str = "") -> list[str]:
    tools = [*STATIC_TOOLS, f"Edit(/{work}/**)"]
    if pack is not None and memory is not None:
        for path in readable(work, pack, memory, connection_id):
            glob = "/**" if not path.endswith(".md") else ""
            tools += [f"{tool}(/{path}{glob})" for tool in READ_TOOLS]
    tools += [f"Bash({form})" for cmd in ALLOWED_COMMANDS for form in _both(cmd)]
    tools.append("Bash(rtk read *)")
    for ext in extensions:
        tools += [t for t in ext.allowed_tools if t not in tools]
    return tools


def disallowed_tools() -> list[str]:
    return ["AskUserQuestion"] + [f"Bash({form})" for cmd in DENIED_COMMANDS for form in _both(cmd)]


def build_settings(work: Path, pack: Path, memory: Path, network_hosts: list[str], extensions,
                   connection_id: str = "") -> dict:
    allow_read = [*readable(work, pack, memory, connection_id), *runtime_read_paths()]
    hosts = list(dict.fromkeys(h for h in network_hosts if h))
    for ext in extensions:
        allow_read += [p for p in ext.sandbox_read if p not in allow_read]
        hosts += [h for h in ext.network_hosts if h not in hosts]
    return {
        "sandbox": {
            "enabled": True,
            "failIfUnavailable": True,          # never run unsandboxed
            "allowUnsandboxedCommands": False,  # no dangerouslyDisableSandbox retry
            "autoAllowBashIfSandboxed": False,  # the allowlist still decides what runs
            "excludedCommands": [],
            "filesystem": {
                "allowWrite": [str(work)],
                "denyWrite": [str(work / "settings.json"), str(pack), str(memory)],
                "denyRead": ["~/", *SECRET_PATHS, *SYSTEM_DENY],
                "allowRead": allow_read,
            },
            # trustd: TLS verification of Go and native tools on macOS goes through it
            "network": {"allowedDomains": hosts, "strictAllowlist": True,
                        "allowMachLookup": ["com.apple.trustd.agent", "com.apple.trustd"]},
        },
        "permissions": {
            "additionalDirectories": [str(pack), str(memory / "lessons" / connection_id)],
            "deny": [rule for p in SECRET_PATHS for rule in (f"Read({p})", f"Read({p}/**)")]
            + [f"Read({p})" for p in READ_TOOL_DENY_PATTERNS]
            + [f"Read(/{p}/**)" for p in SYSTEM_DENY]
            + [f"Edit(/{work}/settings.json)", f"Edit(/{pack}/**)", f"Edit(/{memory}/**)"],
        },
    }
