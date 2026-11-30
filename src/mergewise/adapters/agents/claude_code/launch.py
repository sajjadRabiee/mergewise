"""Start a review inside a Herdr terminal: `python -m mergewise.adapters.agents.claude_code.launch <work dir>`.

`hc run` cannot pass environment variables, so the service writes the argv and the environment (with the token
replaced by placeholders) to `<work>/launch.json`, and the token alone to `<work>/.read-token` (mode 0600). This
reads both, deletes the token file, and execs claude with the real environment. The token never appears in an argv.
"""
import base64
import json
import os
import shutil
import sys
from pathlib import Path

SPEC_FILE = "launch.json"
TOKEN_FILE = ".read-token"
TOKEN = "{{MERGEWISE_TOKEN}}"
TOKEN_BASIC = "{{MERGEWISE_TOKEN_BASIC}}"


def basic(token: str) -> str:
    """HTTP basic credentials for git over HTTPS; GitLab and GitHub both accept any user name with a token."""
    return base64.b64encode(f"mergewise:{token}".encode()).decode()


def fill(env: dict, token: str) -> dict:
    return {k: v.replace(TOKEN_BASIC, basic(token)).replace(TOKEN, token) for k, v in env.items()}


def main(argv=None, execve=os.execve, which=shutil.which) -> None:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1:
        sys.exit("usage: python -m mergewise.adapters.agents.claude_code.launch <work dir>")
    work = Path(args[0])
    spec = json.loads((work / SPEC_FILE).read_text(encoding="utf-8"))
    token_path = work / TOKEN_FILE
    raw = token_path.read_text(encoding="utf-8")
    token_path.unlink()
    secret = json.loads(raw) if raw.startswith("{") else {"token": raw, "env": {}}
    env = {**fill(spec["env"], secret["token"]), **secret.get("env", {})}
    program = which(spec["argv"][0]) or spec["argv"][0]
    execve(program, spec["argv"], env)


if __name__ == "__main__":
    main()
