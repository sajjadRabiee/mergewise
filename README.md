<p align="center"><img src="assets/icon/icon-1024.png" width="128" alt="mergewise icon"></p>

<h1 align="center">mergewise</h1>

<p align="center"><b>Your review requests, reviewed by Claude Code before you open them: checked, sandboxed, and learning from your team.</b></p>

<p align="center">
  <a href="https://pypi.org/project/mergewise/"><img src="https://img.shields.io/pypi/v/mergewise?label=pypi&labelColor=26323e&color=f3d34a" alt="PyPI version"></a>
  <a href="https://github.com/sajjadRabiee/mergewise/actions/workflows/ci.yml"><img src="https://github.com/sajjadRabiee/mergewise/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <a href="LICENSE"><img src="docs/images/badge-license.svg" alt="License: MIT"></a>
  <a href="pyproject.toml"><img src="docs/images/badge-python.svg" alt="Python 3.12+"></a>
</p>

mergewise reviews the GitLab merge requests and GitHub pull requests you are asked to review. It waits until the
author stops pushing, runs a Claude Code review in a sandbox that holds only a read-only token, checks every finding
before it is shown, and posts with a separate write token. It learns from how you and the authors reply. It runs as
one local service per user, with a versioned HTTP API, a `mergewise` command, a web dashboard and a Herdr mod.

**Status: pre-release.**

## Why mergewise

- **Reviews are ready before you look.** It watches the change requests you are a requested reviewer on, waits until
  the newest push has settled, and reviews them in the background. "Review now" covers the urgent ones, and a second
  review covers only what changed since.
- **Safe by construction, not by prompt.** The reviewer runs in Claude Code's sandbox with a read-only token, no MCP
  server and no web tools. Only the service holds the write token, and it posts only a result it has checked.
- **It learns your team's taste.** Replies to its comments are classified as accepted, rejected or answered. A rule
  rejected three times in a repo stops being posted there, and conventions people state become lessons the reviewer
  reads first. Every automatic lesson can be undone.
- **One change, many repos, two hosts.** GitLab (gitlab.com or self-hosted) and GitHub (github.com or Enterprise
  Server) side by side. Change requests across repos that share a branch, a ticket key or a link are reviewed
  together as one change.

## Screenshots

<p align="center"><img src="docs/images/dashboard-overview.png" width="820" alt="The dashboard overview: the review running now, the next checks, the latest reviews and the connections"></p>
<p align="center"><i>The dashboard: what is being reviewed now, what settles when, the latest reviews.</i></p>

<p align="center"><img src="docs/images/dashboard-queue.png" width="820" alt="The queue: change requests waiting to settle, with Review changes and Full review"></p>
<p align="center"><i>The queue: each change request settles after its newest push; "Review changes" reviews only what is new.</i></p>

<table>
  <tr>
    <td width="64%"><img src="docs/images/dashboard-add-connection.png" alt="The connections page: adding a GitHub connection, step 1 of 3, above the Work GitLab and GitHub connections"></td>
    <td width="36%"><img src="docs/images/herdr-panel.png" alt="The mergewise panel in Herdr: the running review, the queue and recent reviews"></td>
  </tr>
  <tr>
    <td><i>Connections: add one in three steps (host, tokens, repos); each shows what its tokens can do.</i></td>
    <td><i>The Herdr mod: status, queue and actions next to your terminals.</i></td>
  </tr>
</table>

## Architecture

<p align="center"><img src="docs/images/architecture.svg" width="860" alt="Architecture: the CLI, the dashboard and the Herdr mod talk to one local mergewise service through its HTTP API. The service holds the use cases, SQLite and the GitLab and GitHub adapters, which post with the write token. It starts a sandboxed Claude Code reviewer that holds only the read token."></p>

The service is the only part that writes to a code host. Clients (CLI, dashboard, Herdr mod) talk to it through the
HTTP API described in [api/openapi.yaml](api/openapi.yaml). Inside, it follows Clean Architecture: domain, use cases
behind ports, and adapters for the hosts, the reviewer, SQLite, the keyring and HTTP. See
[docs/architecture.md](docs/architecture.md).

## Quick start

You need Python 3.12 or newer, [Claude Code](https://claude.com/claude-code) (`claude` on your PATH), and git.

```bash
# 1. Install (mergewise is an alpha; it needs Python 3.12 or newer)
pipx install mergewise
#    or: uv tool install mergewise
#    or the latest main: pipx install git+https://github.com/sajjadRabiee/mergewise.git

# 2. Write config.toml and the API token
mergewise init

# 3. Start the service, in its own terminal (it runs in the foreground)
mergewise serve
#    or, to run it at login instead (launchd on macOS, systemd user unit on Linux):
#    mergewise service install

# 4. Add a connection (tokens are asked for in a hidden prompt) and pick the repos to watch
mergewise connections add --host gitlab --base-url https://gitlab.com --label Work --with-write
mergewise repos ls gl-1
mergewise connections scope gl-1 selected --repo acme/api --repo acme/web

# 5. See what is going on
mergewise status
```

For the dashboard, build [mergewise-dashboard](https://github.com/sajjadRabiee/mergewise-dashboard) and set
`[ui] dashboard_dir` (see [Configuration](#configuration-configtoml)); the service then serves it at
`http://127.0.0.1:8766/`.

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

- **Dashboard**: [mergewise-dashboard](https://github.com/sajjadRabiee/mergewise-dashboard), a web UI over the same
  API. Point `[ui] dashboard_dir` at its build and the service serves it at `/`, on the API's own origin; or set
  `[ui] dashboard_url` to where it runs.
- **Herdr mod**: [mergewise-herdr](https://github.com/sajjadRabiee/mergewise-herdr), status, queue and actions
  inside Herdr.
- **Interactive skill**: `mergewise skill install` adds a Claude Code skill that reviews a change request on request,
  lets you pick the findings, and posts them with `mergewise host post`.

## Configuration (`config.toml`)

Config lives in `~/.config/mergewise` (or `$XDG_CONFIG_HOME/mergewise`), data in `~/.local/share/mergewise`; set
`MERGEWISE_HOME` to keep both in one directory.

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

- **Read token: only for the reviewer.** It reaches the review through its environment, never a command line. A
  read token the host reports as able to write is refused.
- **Write token: only for posting.** It stays in the service, which uses it to post a checked result, to approve on
  your request, or to undo. The reviewer never sees it and cannot post.
- **No MCP, no web.** The review runs with no MCP server, no WebFetch or WebSearch, and none of your Claude Code
  settings or hooks. Claude Code's sandbox lets it write only its work directory, reach only the code host (and any
  extension hosts you configure), and not read credential files.
- **Results are untrusted.** Before posting, the service checks that every comment targets a change request you
  review, at the head the review read, with no secret in it, and that no hand review landed in the meantime. A review
  is never posted twice.
- **Local API.** It binds `127.0.0.1`, checks the `Host` header and requires the bearer token in
  `<config dir>/api-token` (mode 0600). Browsers get CORS only on the service's own origin. No endpoint ever returns
  a token.

Found a security issue? Report it privately; see [SECURITY.md](SECURITY.md).

## Related repositories

- [mergewise-dashboard](https://github.com/sajjadRabiee/mergewise-dashboard): the web dashboard.
- [mergewise-herdr](https://github.com/sajjadRabiee/mergewise-herdr): the Herdr mod.

## Development

```bash
uv sync
uv run pytest -q            # never contacts a code host, never starts claude
uv run ruff check
uv run mergewise dev-stub   # serves the openapi.yaml examples, for client development
```

See [CONTRIBUTING.md](CONTRIBUTING.md) and the [Code of Conduct](CODE_OF_CONDUCT.md). License: [MIT](LICENSE).
