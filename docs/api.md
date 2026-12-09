# API notes

Request and response schemas are generated: run `karta serve` and open `/docs`.

All `/api/v1/*` calls need `Authorization: Bearer <token>`. The tenant comes
from the server, never from the request. Errors are
`{"error": {"code", "message", "correlation_id"}}`; send `X-Correlation-ID`
(letters, digits, `._-`) to set the id.

## Task states

`queued` → `running` → `completed` | `failed`

- Tasks in one project run one at a time.
- `POST /api/v1/tasks/{id}/cancel` stops a task at the next stream chunk or tool call.
- A task whose process died is marked `failed` after 60 seconds. It is not
  re-run, because it may already have edited files.
- A repeated `idempotency_key` returns the first task.

## Events

Ordered by `sequence` (1, 2, …) per task. The SSE stream uses it as `id`, so
reconnecting with `Last-Event-ID` resumes without gaps. It ends when the task does.

| `event_type` | Payload |
|---|---|
| `task.created` | `profile_id`, `profile_version` |
| `task.started` | none |
| `message.delta` | `delta` (coalesced text) |
| `message.complete` | none |
| `tool.started` | `tool_name`, `path` |
| `tool.completed` | `tool_name`, `path`, `is_error`, `detail` on error |
| `usage.recorded` | `input_tokens`, `output_tokens`, `total_tokens` |
| `task.completed` | `stop_reason` |
| `task.failed` | `error` |

Model reasoning fields are never stored.
