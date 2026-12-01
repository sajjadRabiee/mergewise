<p align="center"><img src="assets/icon/icon-1024.png" width="128" alt="mergewise icon"></p>

# mergewise

mergewise reviews the GitLab merge requests and GitHub pull requests you are asked to review. It waits until the
author stops pushing, runs a Claude Code review in a sandbox that holds only a read-only token, checks every finding
before it is shown, and posts with a separate write token. It learns from how you and the authors reply. It runs as
one local service per user, with a versioned HTTP API, a `mergewise` command, a web dashboard and a Herdr mod.

**Status: pre-release.**

## How it works

- **Connections.** A connection is one account on one code host (gitlab.com, a self-hosted GitLab, github.com or
  GitHub Enterprise). It has a read token (handed to the reviewer) and, optionally, a write token (used only by the
  service to post). It watches all the repos the token can see, or a selected list.
- **What gets reviewed.** Open change requests where you are a requested reviewer (on GitHub: requested, or already
  reviewed by you), in watched repos. Drafts are skipped; your own change requests are reviewed when you add yourself
  as a reviewer. Change requests in several repos that share a branch, a ticket key (`ABC-123`) or a link are reviewed
  together as one change.
- **When.** Every few minutes (`tick_s`), once the newest head is `settle_s` old. The first poll of a new connection
  is its baseline: what is open then counts as reviewed, until a new push or "Review now".
- **Review now.** Starts at once. Once a change request was reviewed, Review now reviews only what changed since
  (`--full` for the whole change).
- **Learning.** Replies to the comments mergewise posted are classified (accepted, rejected, answered); rules rejected
  three times in a repo stop being posted there, and stated conventions become lessons the reviewer reads first.
  Every automatic lesson can be undone.

## Install

Python 3.12 or newer, [Claude Code](https://claude.com/claude-code) (`claude` on your PATH), and git.

```bash
pipx install mergewise        # or: uv tool install mergewise
mergewise init                # writes config.toml and the API token
mergewise serve               # runs the service in the foreground
mergewise service install     # or: run it at login (launchd on macOS, systemd user unit on Linux)
```

Config lives in `~/.config/mergewise` (or `$XDG_CONFIG_HOME/mergewise`), data in `~/.local/share/mergewise`; set
`MERGEWISE_HOME` to keep both in one directory.

## Add a connection

Tokens are read from a hidden prompt (or stdin with `--token-stdin`, one per line), never from the command line.
They are stored in the OS keyring. On a machine without a usable keyring (headless Linux, SSH, containers), the add
answers `keyring-unavailable` and names the variables to set, for example `MERGEWISE_TOKEN_GL_1_READ` and
`MERGEWISE_TOKEN_GL_1_WRITE`: set them in the service's environment, restart it, and run the same add again (pick the
id up front with `--id work` if you like; a failed add never uses an id up).

**GitLab** (gitlab.com or self-hosted, with a path prefix if any):

```bash
mergewise connections add --host gitlab --base-url https://gitlab.example.com --label Work --with-write
```

- Read token: a personal access token with `read_api` and `read_repository` only. A read token that can write is
  refused.
- Write token: `api`.

**GitHub** (github.com, or `https://ghe.example.com` for GitHub Enterprise Server):

```bash
mergewise connections add --host github --base-url https://github.com --label GitHub --with-write
```

- Read token: a fine-grained token with **Contents: read** and **Pull requests: read**. GitHub does not report a
  fine-grained token's permissions, so the dashboard shows it as "read-only not verified". A classic token is
  accepted as the read token only if every scope only reads (`read:*`, `user:email`).
- Write token: **Pull requests: write** (fine-grained), or a classic token.

Without a write token a connection reviews and keeps the findings but posts nothing.

## Choose repos

```bash
mergewise repos ls gl-1 --query api                    # what the read token can see, * = watched
mergewise connections scope gl-1 selected --repo acme/api --repo acme/web
mergewise connections scope gl-1 all
```

## Everyday commands

```bash
mergewise status                       # service, connections, queue ("new changes" marks moved heads)
mergewise review-now gl-1:acme/api:12  # the key is shown by `mergewise --json status`
mergewise review-now gl-1:acme/api:12 --full
mergewise reviews ls; mergewise reviews show 41; mergewise reviews log 41
mergewise settings set --tick-s 300 --settle-s 600
```

## Dashboard, Herdr mod, interactive skill

- **Dashboard**: the [`mergewise-dashboard`](https://github.com/sajjadRabiee/mergewise-dashboard) repository (a web UI over the same API). Point `[ui] dashboard_dir` at its
  build and the service serves it at `/`, on the API's own origin; or set `[ui] dashboard_url` to where it runs.
- **Herdr mod**: the [`mergewise-herdr`](https://github.com/sajjadRabiee/mergewise-herdr) repository (status, queue and actions inside Herdr).
- **Interactive skill**: `mergewise skill install` adds a Claude Code skill that reviews a change request on request,
  lets you pick the findings, and posts them with `mergewise host post`.

## Configuration (`config.toml`)

```toml
port = 8766                 # the API listens on 127.0.0.1 only
tick_s = 300
settle_s = 600
review_timeout_s = 1800
herdr = false               # run reviews in Herdr terminals instead of in the background
cors_origins = []           # browser origins besides the service's own; a dev server must opt in
ticket_key_regex = "..."    # what links change requests across repos (default: ABC-123 style keys)

[ui]
dashboard_dir = "/path/to/mergewise-dashboard/dist"   # served at / on the API's origin
dashboard_url = "http://127.0.0.1:8766/"                # defaults to that when dashboard_dir is set

[extensions.migrations]     # optional: a prompt fragment plus the Bash tools, read paths and hosts it needs
prompt_fragment = "Run the migration linter on every changed migration."
allowed_tools = ["Bash(migration-lint *)"]
network_hosts = []
# The review runs with no MCP server, no WebFetch/WebSearch and none of your Claude Code settings.
```

## Security model

- The reviewer runs in Claude Code's sandbox: it writes only its work directory, reaches only the code host (and
  extension hosts), cannot read credential files, and holds only the read token, in its environment.
- The service posts, with the write token, only after checking the result: the members you review, the heads the
  review read, no secret in any comment, no hand review in the meantime. A review is never posted twice.
- The API binds `127.0.0.1`, checks the `Host` header and requires the bearer token in `<config dir>/api-token`
  (mode 0600). No endpoint ever returns a token.

See [docs/architecture.md](docs/architecture.md) and the API contract in [api/openapi.yaml](api/openapi.yaml).

## Development

```bash
uv sync
uv run pytest -q            # never contacts a code host, never starts claude
uv run ruff check
uv run mergewise dev-stub   # serves the openapi.yaml examples, for client development
```

See [CONTRIBUTING.md](CONTRIBUTING.md). License: [MIT](LICENSE).
