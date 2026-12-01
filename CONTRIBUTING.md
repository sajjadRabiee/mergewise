# Contributing

Thanks for helping. A few rules keep mergewise safe to run against real code hosts. By taking part you agree to the
[Code of Conduct](CODE_OF_CONDUCT.md).

**Security issues are not filed as issues.** Report them through GitHub's private vulnerability reporting (the
repository's **Security** tab, **Report a vulnerability**); see [SECURITY.md](SECURITY.md).

## Dev setup

You need Python 3.12 or newer and [uv](https://docs.astral.sh/uv/). Claude Code and a code host account are only
needed to run the service for real, never for the tests.

```bash
git clone https://github.com/sajjadRabiee/mergewise.git
cd mergewise
uv sync                     # creates .venv with the dev dependencies
uv run mergewise --help
uv run mergewise dev-stub   # serves the openapi.yaml examples, for client development
```

To try a change against a real service without touching your own setup, point `MERGEWISE_HOME` at a scratch
directory: config, data and the API token then all live there.

## Tests

```bash
uv run pytest -q            # the whole suite, about half a minute
uv run ruff check           # lint
```

CI runs both on Linux and macOS with Python 3.12 and 3.13; a pull request needs them green.

- **Tests never touch the network.** A test may only connect to servers it started itself (tests/conftest.py
  enforces it), never starts `claude`, and never uses the real OS keyring.
- **TDD.** Write the failing test first, watch it fail for the right reason, then make it pass. A bug fix starts
  with a test that reproduces the bug.
- **The API contract comes first.** Change `api/openapi.yaml`, then the implementation. `tests/test_contract.py`
  validates every response against it; the dashboard and the Herdr mod code against it.

## Design rules

- **The Dependency Rule.** `domain/` imports only the standard library; `application/` imports `domain/` and its own
  ports; everything with I/O lives in `adapters/`; `main.py` wires them. `tests/test_architecture.py` enforces it.
- **No host branching outside `adapters/hosts/`.** A new code host is a new adapter that implements the `CodeHost`
  port and is registered in `adapters/hosts/registry.py`; no use case changes.
- **Secrets.** No token in an API response, a log line, the database, an exception message or a command line.

## The scrub rule

Nothing private is ever committed: no real people, company or customer names, internal hostnames, private repo
names, ticket keys, paths from your own machine (anything under your home directory) or tokens, real or
realistic.

- **Text.** Use the sample world: the `acme` organization, the people `alice` and `bob`, `gitlab.example.com` and
  `ghe.example.com`, tokens like `tok-SECRET-read`. `tests/test_scrub.py` (the scrub gate) scans every tracked and
  new file and fails on the strings that must never be published. It stores them only as sha256 digests of the
  lowercase string, so adding one never publishes it.
- **Images.** The scrub gate cannot read pixels, so you are the gate. A screenshot shows only the sample world, and
  you look at every image you add, including window titles, tab names and terminal prompts. Strip metadata before
  committing (`magick in.png -strip out.png`) and make sure no text chunk carries a path or a name.
- **Commit messages and branch names** follow the same rule.

## Commit style

- [Conventional Commits](https://www.conventionalcommits.org/): `feat:`, `fix:`, `docs:`, `test:`, `refactor:`,
  `chore:`, with an optional scope (`fix(api): …`). The subject says what changes for the user, in the present
  tense, under about 72 characters; the body says why.
- Small commits: one behavior per commit, with its test in the same commit.
- Never rewrite history that others may have pulled: no force-push to `main`, no amending a pushed commit. Fix
  forward with a new commit.
- If a tool helped write the change, say so with a `Co-Authored-By:` trailer.

## Releases

Maintainers release by setting `__version__` in `src/mergewise/__init__.py` (the only place it lives), merging that
to `main`, and pushing the tag `v<version>`. `.github/workflows/release.yml` then tests, builds, checks that the tag
matches the version, and publishes to PyPI through Trusted Publishing; no token is stored anywhere.

## Pull requests

Fill in the pull request template: what changes, why, how you tested it, and the scrub checklist. Keep each pull
request to one topic; a contract change and its implementation may travel together.
