# ADR-013: One Python package, SQLite, no separate runtime

Status: Accepted. Supersedes ADR-001 and ADR-005.

## Context

Milestone 1 needed a Python API, a Python worker, a Node runtime wrapping the
Pi SDK, PostgreSQL, Redis and an external Marg before it could run one task. It
could not be installed from GitHub, since migrations and profiles were not
packaged. The Pi adapter used the SDK only for a short tool loop. The stack
also had defects: symlinks escaped the workspace, `.git` was writable, any
directory could be registered, profile saving used SQLite-only SQL against
PostgreSQL, and replies were capped at 512 tokens.

## Decision

- One package, `karta`, installable with `uv tool install git+…`.
- The agent loop is Python (`agent.py`) against any OpenAI-compatible endpoint.
  Marg is the recommended gateway but optional.
- SQLite in WAL mode holds state and is the work queue. No Redis, PostgreSQL,
  SQLAlchemy or migration runner.
- The CLI runs tasks in-process; `karta serve` adds the API and worker threads.
- Four runtime dependencies: FastAPI, uvicorn, Pydantic, httpx.

## Consequences

- Departs from specification §4 (Pi SDK, PostgreSQL, Redis). Tenant scoping,
  the event schema and the HTTP resource layout are kept.
- Multi-host or shared multi-tenant deployment needs a server database and
  row-level security; `store.py` is the only module that would change.
- ADR-012's consumer can still derive the schema-1 record from `events`.
- POSIX only. No Modal deployment: workspaces are local directories and SQLite
  does not suit a network volume.
- Databases from 0.1.0 are not migrated.
