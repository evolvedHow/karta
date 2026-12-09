# kartā (कर्ता)

*Sanskrit: "the doer".* A small, self-hosted coding agent for any
OpenAI-compatible model. It reads, searches and edits files in one directory,
from your terminal or over an HTTP API. One Python process, SQLite, four
dependencies. MIT licensed.

## Install

Needs Linux, macOS or WSL, and [uv](https://docs.astral.sh/uv/) (or `pipx`).

```sh
uv tool install git+https://github.com/evolvedHow/karta
karta doctor          # finds your model server and checks it can call tools
```

## Use

```sh
cd my-project
karta run "add type hints to utils.py"
karta run --read-only "how does the retry logic work?"
git diff              # review what changed
```

`karta run` needs no server or setup. With no configuration it looks for
[Marg](https://github.com/claritypath-us/marg) (`:8010`), llama.cpp (`:8080`)
and Ollama (`:11434`) on this machine.

**Models.** `karta doctor` checks that yours can call tools. If a llama.cpp chat
template has no tool support, kartā describes the tools in the prompt instead;
a model with native tool calling is more reliable. `karta run` reports when no
file was changed, whatever the model claims.

## Configure

Environment variables, or the same names without `KARTA_`, lower-case, in
`~/.config/karta/config.toml` (secrets only as environment variables):

| Variable | Default | Meaning |
|---|---|---|
| `KARTA_LLM_URL` | auto-detect | OpenAI-compatible base URL, ending in `/v1`. `KARTA_MARG_URL` also works. |
| `KARTA_MODEL` | auto | Model id. |
| `KARTA_LLM_API_KEY` | empty | Sent only to `KARTA_LLM_URL`. Falls back to vault context `karta` when `VAULT_URL`/`VAULT_TOKEN` are set. |
| `KARTA_MAX_TOKENS` | server default | Completion cap. |
| `KARTA_TOOL_OUTPUT_LIMIT` | `12000` | Characters per tool result. Lower it for small context windows. |
| `KARTA_WORKERS` | `2` | Concurrent tasks in `serve`. |
| `KARTA_ALLOWED_ROOTS` | any | `:`-separated directories workspaces must be inside. |
| `KARTA_ALLOWED_HOSTS` | loopback | Extra `Host` names, for a reverse proxy. |
| `KARTA_API_TOKEN` | generated | API bearer token. |
| `KARTA_TENANT_ID` | `local` | Owner of everything this process creates. |

Custom agents: put a TOML file in `~/.config/karta/profiles/` (copy
[`coding.toml`](src/karta/profiles/coding.toml)) and use `--profile <id>`.

## HTTP API

```sh
karta serve                       # http://127.0.0.1:8100, docs at /docs
AUTH="Authorization: Bearer $(karta token)"
curl -H "$AUTH" -H 'Content-Type: application/json' \
  -d '{"name":"demo","workspace_path":"/path/to/repo"}' http://127.0.0.1:8100/api/v1/projects
curl -H "$AUTH" -H 'Content-Type: application/json' \
  -d '{"project_id":"<id>","prompt":"..."}' http://127.0.0.1:8100/api/v1/tasks
curl -N -H "$AUTH" http://127.0.0.1:8100/api/v1/tasks/<id>/events/stream
```

See [docs/api.md](docs/api.md) for events and task states.

## Docker

```sh
git clone https://github.com/evolvedHow/karta && cd karta
KARTA_WORKSPACES=$HOME/code docker compose up -d --build
docker compose exec karta karta token
```

Register projects by their path inside the container (`/workspaces/<repo>`).
Set `KARTA_UID`/`KARTA_GID` if your user id is not 1000.

## Security model

The agent can only use five file tools; it cannot run commands or reach the
network itself.

- Paths are confined to the workspace, including through symlinks.
- `.git`, `.ssh`, `.env*`, keys and other credential files are off limits.
- `/`, your home directory, its hidden folders (`~/.config`, …) and karta's own
  folders cannot be workspaces.
- The API binds loopback, requires a token and checks the `Host` header. For
  remote access put a TLS reverse proxy in front.

What it does **not** protect against: file contents are sent to your model
endpoint, and a model (or text planted in a file) can make bad edits to files
you later execute. Work in a git repository and review the diff.

## Develop

```sh
uv sync && uv run pytest && uv run ruff check .
```

| Path | Contents |
|---|---|
| `src/karta/` | agent loop, model client, tools, store, API, CLI |
| `tests/` | agent, workspace-security, API and tenant-isolation tests |
| `docs/` | API notes and decision records |
| `requirements/` | long-term platform specification |
