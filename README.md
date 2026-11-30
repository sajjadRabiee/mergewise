# mergewise

mergewise watches the GitHub pull requests and GitLab merge requests you are asked to review, waits for the
author to stop pushing, runs a Claude Code review in a sandbox with a read-only token, and posts verified
findings with a separate write token. It learns from how you and the authors reply. It runs as one local
service with a versioned HTTP API (`/api/v1`, see `api/openapi.yaml`), a `mergewise` CLI, a separate web
dashboard and a Herdr mod.

**Status: pre-release.** The API contract is in place; the service is being built.
