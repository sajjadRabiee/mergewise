## What changes

<!-- What this pull request changes for someone using mergewise. -->

## Why

<!-- The problem it solves; link the issue if there is one (Fixes #123). -->

## How it was tested

<!-- The tests you added (written first, seen failing) and anything you ran by hand. -->

## Checklist

- [ ] `uv run pytest -q` and `uv run ruff check` pass
- [ ] Tests come first and cover the change; no test reaches the network or starts `claude`
- [ ] An API change updates `api/openapi.yaml` first
- [ ] No token, private name, internal host, private repo, ticket key or local path in code, docs, commit messages or images (see the scrub rule in CONTRIBUTING.md)
- [ ] Every image added shows only the sample data (`acme`, `alice`, `bob`) and has no metadata
- [ ] Commits follow Conventional Commits
