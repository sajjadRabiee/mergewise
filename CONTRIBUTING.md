# Contributing

Thanks for helping. A few rules keep mergewise safe to run against real code hosts.

## Setup

```bash
uv sync
uv run pytest -q
uv run ruff check
```

## Rules

- **Tests never touch the network.** A test may only connect to servers it started itself (tests/conftest.py
  enforces it), never starts `claude`, and never uses the real OS keyring.
- **The Dependency Rule.** `domain/` imports only the standard library; `application/` imports `domain/` and its own
  ports; everything with I/O lives in `adapters/`; `main.py` wires them. `tests/test_architecture.py` enforces it.
- **No host branching outside `adapters/hosts/`.** A new code host is a new adapter that implements the `CodeHost`
  port and is registered in `adapters/hosts/registry.py`; no use case changes.
- **The API contract comes first.** Change `api/openapi.yaml`, then the implementation. `tests/test_contract.py`
  validates every response against it; the dashboard and the Herdr mod code against it.
- **Secrets.** No token in an API response, a log line, the database, an exception message or a command line.
- **Scrub gate.** `tests/test_scrub.py` fails on strings that must never be published.
- **TDD.** Write the failing test first; watch it fail; then make it pass.

Commit messages follow Conventional Commits (`feat:`, `fix:`, `docs:`, `test:`, `chore:`).
