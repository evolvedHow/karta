# kartā — Project Rules

## Identity and naming

- Product display name is **kartā**; Devanagari wordmark is **कर्ता**.
- Every machine-facing identifier is ASCII `karta`: repository, binary, Python
  distribution and import module, config directory, data directory, `KARTA_*`
  environment variables and the worker-env vault context.
- Do not introduce `agentos`, `agent-os` or `sutracoder` identifiers in new code,
  paths, topics or environment variables.

## Source of truth and process

- Spec of record: `requirements/new-architecture.md`, adopted verbatim. The
  document's title says "Agent OS"; read that as kartā (`requirements/adoption.md`).
- `requirements/recursive-learn.md` is a separate contract, not a dependency to
  reimplement inside the platform (ADR-012).
- `docs/architecture/decisions/ADR-013-single-python-package.md` describes the
  current stack and overrides the specification where they differ.
- Keep it lean: justify any new runtime dependency or service in an ADR.
- Record deviations in `docs/architecture/decisions/`. Never weaken tenant
  isolation or sandboxing to make a test pass.
- If direction is ambiguous, incomplete or missing, stop and ask for a more
  specific instruction rather than guessing.

## Stack and boundaries

- **Python 3.11+ / FastAPI / Pydantic / uv / Ruff**, one package in `src/karta/`.
  Google-style docstrings with parameter types and returns. No `requirements.txt`.
- State and queue are SQLite (`store.py`); every query takes `tenant_id`.
- The agent reaches the filesystem only through `workspace.py`. Treat its tests
  as release blockers.
- Test with `uv run pytest` and `uv run ruff check .`; `karta doctor` checks a model.
- No Kubernetes.
- A future web app is served by the kartā deployment, not GitHub Pages: no
  `gh-pages` deploy script or repository-relative `base` path.

## External repository boundaries

- **Marg** lives at `~/codebox/claritypath/marg` and is separately versioned.
  Never modify it from here without explicit instruction. kartā calls it over
  HTTP only and also works without it.
- **sutracoder** at `~/codebox/claritypath/sutracoder`, tag `sutracoder-v1-final`, is a frozen
  reference. It is not shipped and receives no changes. Design knowledge is
  ported through `docs/architecture/carry-over-from-sutracoder.md`, not by
  reusing its Go packages.
- Do not add provider routing or policy here; that belongs in Marg.

## Secrets

- The model key comes from `KARTA_LLM_API_KEY`, else vault context `karta`
  (no fallback to other contexts). `VAULT_URL` and `VAULT_TOKEN` come from the
  environment or `~/docker/stack/.env`.
- Never commit secrets, secret CSVs or real values in `.env.example`. Never write
  credentials into this file or any documentation. Reference their location only.
- Do not send provider or MCP credentials to the model, log them, or embed them
  in profile or config files.

## Interaction emission

- The schema-1 JSONL contract in `requirements/recursive-learn.md` is preserved
  by a downstream event consumer (ADR-012). Do not add a JSONL emitter to the
  platform.
- Emit structured, tenant-scoped task and tool events with sequence numbers and
  correlation IDs; the consumer derives the legacy record from those events.

## Quality bar

- Tests accompany every feature: unit, integration, security and
  tenant-isolation as appropriate. Cross-tenant isolation tests are release
  blockers.
- Pin all dependency versions and container images; no floating `latest`.
- Validate request and response schemas with Pydantic or generated types.
- Do not claim a feature is implemented until a test or reproducible manual
  verification exists.
- At the end of each milestone report changed files, commands run, test results,
  known gaps and the next milestone recommendation.
