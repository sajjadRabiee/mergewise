# mergewise architecture

mergewise follows Clean Architecture: entities in the middle, use cases around them, and everything that
touches the outside world (code hosts, SQLite, the keyring, HTTP, the CLI, Claude Code) as a replaceable detail
at the edge. `main.py` is the composition root that wires the details to the use cases.

## Layers

```
            +-----------------------------------------------------------+
            |  main.py  (composition root: config, wiring, serve)       |
            +-----------------------------------------------------------+
            |  adapters/                                                |
            |    hosts/gitlab  hosts/github      (CodeHost)             |
            |    agents/claude_code              (ReviewerAgent)        |
            |    storage/sqlite                  (store repositories)   |
            |    secrets/keyring, secrets/env    (SecretStore)          |
            |    http_api  (/api/v1)   cli  (`mergewise`)               |
            |   +---------------------------------------------------+   |
            |   |  application/                                     |   |
            |   |    ports/   code_host, reviewer_agent, store,     |   |
            |   |             secrets, clock                        |   |
            |   |    use_cases/  manage_connections, watch_repos,   |   |
            |   |      poll_review_requests, run_review,            |   |
            |   |      record_review, learn_from_replies, ...       |   |
            |   |    dto.py                                         |   |
            |   |   +-------------------------------------------+   |   |
            |   |   |  domain/                                  |   |   |
            |   |   |    ChangeRequest, ChangeRef, Connection,  |   |   |
            |   |   |    RepoScope, Review, Finding, review sets|   |   |
            |   |   |    policies/ (settle, due, exclusion, ...)|   |   |
            |   |   +-------------------------------------------+   |   |
            |   +---------------------------------------------------+   |
            +-----------------------------------------------------------+
```

Clients (the dashboard and the Herdr mod, each in its own repo) sit outside the core. They depend only on the
versioned HTTP API, described by [`api/openapi.yaml`](../api/openapi.yaml).

## The Dependency Rule

Source dependencies point inward only: `domain` ← `application` ← `adapters` ← `main`.

- `domain/` imports nothing outside `domain/` and the standard library's pure modules.
- `application/` imports `domain/` and its own ports. It never imports `adapters/`, `keyring`, `sqlite3`,
  `urllib`, `http` or `subprocess`.
- Use cases depend on **ports** (Protocols they own). Adapters implement the ports; `main.py` injects them.

`tests/test_architecture.py` walks the imports of every module under `domain/` and `application/` and fails on
any forbidden import.

## Ports

### `CodeHost` (one per connection)

```python
class CodeHost(Protocol):
    def whoami(self) -> Account
    def token_scopes(self) -> TokenInfo                 # read-only vs write; verified=False when the host can't tell
    def list_accessible_repos(self, query: str = "", page: str | None = None) -> RepoPage   # repo picker, paginated
    def list_review_requests(self, scope: RepoScope) -> list[ChangeRequest]   # where I am a requested reviewer
    def get_change_request(self, ref: ChangeRef) -> ChangeRequest
    def find_by_branch(self, repo: str, branch: str) -> list[ChangeRequest]   # cross-repo sets
    def pushed_at(self, ref: ChangeRef, head: str) -> datetime | None
    def list_threads(self, ref: ChangeRef) -> list[Thread]
    def post_inline(self, ref: ChangeRef, at: CodePosition, body: str) -> PostedNote
    def post_summary(self, ref: ChangeRef, body: str) -> PostedNote
    def reply(self, ref: ChangeRef, thread_id: str, body: str) -> PostedNote
    def approve(self, ref: ChangeRef) -> None
    def clone_url(self, repo: str) -> str
    def fetch_head_ref(self, ref: ChangeRef) -> str     # refs/merge-requests/N/head vs refs/pull/N/head
```

`CodePosition(path, line, side, head_sha, base_sha, start_sha)` is host-neutral. The GitLab adapter builds its
`position` object from it; the GitHub adapter uses `commit_id/path/line/side`. Host-specific shapes, and any
`if host == ...` decision, live only inside `adapters/hosts/`. A new host is a new adapter; no use case changes.

### `ReviewerAgent`

`start(job) -> handle`, `status(handle)`, `result(handle) -> ReviewResult | ResultError`, and
`classify(reply) -> label` for learning from replies. The shipped adapter runs Claude Code headless (or in a
Herdr tab) in a sandbox that can read only its work dir and the prompt pack, reach only the connection's host,
and holds only the connection's **read** token (in an environment variable, never in argv).

### Stores, secrets, clock

- Store repositories: `ConnectionRepo`, `ChangeRequestRepo`, `ReviewRepo`, `CommentRepo`, `RunRepo`,
  `SettingsRepo`, `LessonRepo`. The SQLite adapter implements them; it has no secret columns.
- `SecretStore.put/get/delete(connection_id, kind)` with `kind` `read` or `write`. The OS keyring is the default
  (service `mergewise`); `MERGEWISE_TOKEN_<CONNECTION_ID>_<READ|WRITE>` environment variables are the fallback.
- `Clock.now()`, so every policy is testable at fixed times.

## Identity: `ChangeRef`

A change request (GitLab merge request or GitHub pull request) is identified by
`ChangeRef(connection_id, repo, number)`.

- Its **key** is `<connection_id>:<repo>:<number>`, for example `gl-1:acme/backend/api:12`. The key is what the
  database stores, what the API returns as `ref`, and what clients send back, URL-encoded as one path segment
  (`gl-1%3Aacme%2Fbackend%2Fapi%3A12`). Clients never build or parse it.
- Connection ids are assigned by the service, match `^[a-z0-9][a-z0-9-]{0,31}$` and never contain `:`. The key
  is parsed by splitting at the first and the last `:`, so a repo path may contain anything else.
- The **display form** belongs to the host adapter: `acme/api!12` on GitLab, `acme/api#12` on GitHub. Use cases
  never parse or format display refs.
- The same `repo` and `number` on two connections are two different change requests.

## Who holds which token

| Actor | Read token | Write token | API bearer token |
|---|---|---|---|
| Service (`record_review`, `approve`, `undo`) | yes | yes | serves it |
| Sandboxed reviewer (`mergewise host fetch/clone/threads`) | via env only | never | never |
| CLI, dashboard, Herdr mod | never | never | yes |

No token is ever returned by the API, written to a log line or stored in SQLite.

**Is the read token read-only?** A connection is added only after the host confirms both tokens work, and a read
token the host reports as able to write is refused.

- GitLab personal access tokens report their scopes: read-only means only `read_api`, `read_repository`,
  `read_user` (verified).
- GitHub classic tokens report their scopes (`X-OAuth-Scopes`), so they are verified too: read-only only when every scope
  is `read:*` or `user:email`; any other scope counts as able to write. A writable classic read token is refused
  with "This classic token can write (scope X). Use a fine-grained token with Contents: read and Pull requests: read
  as the read token." A classic token is fine as the write token.
- GitHub fine-grained tokens do not report their permissions: they are accepted as `verified: false` (the dashboard
  shows "read-only not verified"). Recommended read token: Contents: read and Pull requests: read; write token:
  Pull requests: write.

## Runtime

- **Config dir:** `$MERGEWISE_HOME` if set, else `$XDG_CONFIG_HOME/mergewise`, else `~/.config/mergewise`.
  **Data dir:** `$MERGEWISE_HOME/data` if set, else `$XDG_DATA_HOME/mergewise`, else `~/.local/share/mergewise`.
  This holds on macOS and Linux alike; only Windows (without `MERGEWISE_HOME`) uses `platformdirs`.
- `<config dir>/config.toml` holds the tick, settle window, port (default `8766`), timeouts, CORS origins, the
  regex that links change requests across repos into one review set (ticket keys in branch names), and
  `[ui] dashboard_url` (reported as `service.dashboard_url` in `/state`, for "Open dashboard").
- A review's reviewer process runs headless or in a Herdr terminal; `ReviewRow.session` names it so a client can
  focus it.
- **Baseline, per connection.** A connection's first successful poll is its go-live: every change request open
  then counts as reviewed at its current head and is not reviewed automatically (status `baseline` in the queue).
  A new push makes it due as usual, and Review now starts it at once. A connection added later baselines on its
  own first poll, so adding a token never starts a burst of reviews.
- The service binds `127.0.0.1` only, checks the `Host` header, and requires the bearer token from
  `<config dir>/api-token` (mode 0600, written on first start) on every request except `GET /health`.
  Every response carries `Content-Security-Policy: frame-ancestors 'none'`, `X-Frame-Options: DENY`,
  `X-Content-Type-Options: nosniff` and `Referrer-Policy: no-referrer`. CORS allows only the service's own origin
  plus `cors_origins` (empty by default). With `[ui] dashboard_dir`, the dashboard build is served at `/`.
- `mergewise dev-stub` serves the examples in `api/openapi.yaml`, for building clients without the service.
