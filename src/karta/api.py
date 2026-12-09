"""FastAPI control plane with embedded workers."""

from __future__ import annotations

import asyncio
import hmac
import json
import re
import threading
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from uuid import uuid4

from fastapi import Depends, FastAPI, Header, Query, Request
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field
from starlette.middleware.trustedhost import TrustedHostMiddleware

from . import __version__
from .config import Settings, load_settings
from .errors import KartaError
from .profiles import load_profiles
from .service import Service
from .store import TERMINAL, Row

MAX_BODY_BYTES = 256 * 1024
_CORRELATION = re.compile(r"[A-Za-z0-9._\-]{1,128}")


class ProjectCreate(BaseModel):
    """Register an existing directory as a project."""

    name: str = Field(min_length=1, max_length=200)
    workspace_path: str = Field(min_length=1, max_length=4096)


class ProjectRead(BaseModel):
    """A registered project."""

    id: str
    tenant_id: str
    name: str
    workspace_path: str
    created_at: str


class ProjectList(BaseModel):
    """The tenant's projects."""

    projects: list[ProjectRead]


class TaskCreate(BaseModel):
    """Start an agent task."""

    prompt: str = Field(min_length=1, max_length=32_000)
    project_id: str = Field(min_length=1, max_length=64)
    agent_profile_id: str = Field(default="coding", min_length=1, max_length=64)
    agent_profile_version: str | None = Field(default=None, max_length=32)
    read_only: bool = False
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=200)


class TaskRead(BaseModel):
    """Durable state of a task."""

    id: str
    tenant_id: str
    project_id: str
    agent_profile_id: str
    agent_profile_version: str
    prompt: str
    status: str
    read_only: bool
    workspace_path: str
    result: str | None
    error: str | None
    input_tokens: int
    output_tokens: int
    created_at: str
    updated_at: str


class TaskList(BaseModel):
    """Newest tasks first."""

    tasks: list[TaskRead]


class Event(BaseModel):
    """One ordered task event."""

    event_id: str
    tenant_id: str
    task_id: str
    session_id: str
    sequence: int
    event_type: str
    occurred_at: str
    payload: dict[str, Any]
    correlation_id: str
    trace_id: str | None = None


class EventPage(BaseModel):
    """A page of events; pass ``next_sequence`` as ``after`` to continue."""

    task_id: str
    events: list[Event]
    next_sequence: int


class ProfileList(BaseModel):
    """Available agent profiles."""

    profiles: list[dict[str, Any]]


class Health(BaseModel):
    """Liveness or readiness."""

    status: str
    version: str


class BodyLimit:
    """ASGI middleware rejecting oversized or unsized request bodies."""

    def __init__(self, app: Any) -> None:
        """Wrap ``app``."""
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        """Check the declared length before the body is read."""
        if scope["type"] == "http" and scope["method"] in {"POST", "PUT", "PATCH"}:
            headers = dict(scope["headers"])
            length = headers.get(b"content-length", b"")
            chunked = b"transfer-encoding" in headers
            if chunked or (length and (not length.isdigit() or int(length) > MAX_BODY_BYTES)):
                response = JSONResponse(
                    {"error": {"code": "body_too_large", "message": "Request body too large"}},
                    status_code=413,
                )
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)


def create_app(
    settings: Settings | None = None,
    service: Service | None = None,
    token: str | None = None,
    workers: int | None = None,
) -> FastAPI:
    """Build the application.

    Args:
        settings (Settings | None): Settings override.
        service (Service | None): Service override for tests.
        token (str | None): Bearer token; defaults to :meth:`Settings.api_token`.
        workers (int | None): Embedded worker threads; ``0`` disables execution.

    Returns:
        FastAPI: The application.

    """
    resolved = settings or (service.settings if service else load_settings())
    core = service or Service(resolved)
    expected = (token or resolved.api_token()).encode("utf-8")
    count = resolved.workers if workers is None else workers
    bearer = HTTPBearer(auto_error=False)
    stopping = threading.Event()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        stopping.clear()
        threads = [
            threading.Thread(target=core.work, args=(stopping,), daemon=True) for _ in range(count)
        ]
        for thread in threads:
            thread.start()
        yield
        stopping.set()
        for thread in threads:
            await asyncio.to_thread(thread.join, 5)
        core.close()

    app = FastAPI(
        title="kartā control plane",
        version=__version__,
        description="Submit coding tasks and follow their events.",
        lifespan=lifespan,
    )
    app.state.service = core
    app.add_middleware(BodyLimit)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=list(resolved.allowed_hosts))

    def authenticate(
        credentials: HTTPAuthorizationCredentials | None = Depends(bearer),
    ) -> str:
        """Check the bearer token and return the tenant it grants."""
        supplied = credentials.credentials.encode("utf-8") if credentials else b""
        if not hmac.compare_digest(supplied, expected):
            raise KartaError("unauthorized", "A valid bearer token is required", 401)
        return core.tenant

    @app.exception_handler(KartaError)
    async def handle_error(request: Request, exc: KartaError) -> JSONResponse:
        """Render a structured error."""
        headers = {"WWW-Authenticate": "Bearer"} if exc.status == 401 else None
        body = {
            "error": {
                "code": exc.code,
                "message": exc.message,
                "correlation_id": getattr(request.state, "correlation_id", None),
            }
        }
        return JSONResponse(body, status_code=exc.status, headers=headers)

    @app.middleware("http")
    async def correlate(request: Request, call_next: Any) -> Any:
        """Echo a well-formed ``X-Correlation-ID`` or mint one."""
        supplied = request.headers.get("x-correlation-id", "")
        request.state.correlation_id = (
            supplied if _CORRELATION.fullmatch(supplied) else str(uuid4())
        )
        response = await call_next(request)
        response.headers["X-Correlation-ID"] = request.state.correlation_id
        return response

    def owned_task(tenant: str, task_id: str) -> Row:
        task = core.store.get_task(tenant, task_id)
        if task is None:
            raise KartaError("task_not_found", "Task does not exist for this tenant", 404)
        return task

    # Plain ``def`` endpoints run in a thread pool, keeping SQLite off the event loop.

    @app.get("/health", response_model=Health, tags=["ops"])
    def health() -> Health:
        """Report process liveness."""
        return Health(status="ok", version=__version__)

    @app.get("/ready", response_model=Health, tags=["ops"])
    def ready() -> JSONResponse:
        """Report whether the database answers."""
        try:
            core.store.ping()
        except Exception:
            return JSONResponse({"status": "unavailable", "version": __version__}, 503)
        return JSONResponse({"status": "ok", "version": __version__})

    @app.get("/api/v1/projects", response_model=ProjectList, tags=["projects"])
    def list_projects(tenant: str = Depends(authenticate)) -> Any:
        """List projects."""
        return {"projects": core.store.list_projects(tenant)}

    @app.post("/api/v1/projects", response_model=ProjectRead, status_code=201, tags=["projects"])
    def create_project(body: ProjectCreate, tenant: str = Depends(authenticate)) -> Any:
        """Register an existing directory."""
        return core.add_project(body.name, body.workspace_path)

    @app.get("/api/v1/profiles", response_model=ProfileList, tags=["profiles"])
    def list_profiles(tenant: str = Depends(authenticate)) -> Any:
        """List agent profiles."""
        profiles = load_profiles(core.settings.config_dir).values()
        return {
            "profiles": [
                {**p.model_dump(mode="json"), "content_hash": p.content_hash()} for p in profiles
            ]
        }

    @app.post("/api/v1/tasks", response_model=TaskRead, status_code=202, tags=["tasks"])
    def create_task(body: TaskCreate, request: Request, tenant: str = Depends(authenticate)) -> Any:
        """Queue a task."""
        return core.submit(
            body.project_id,
            body.prompt,
            body.agent_profile_id,
            body.agent_profile_version,
            body.read_only,
            body.idempotency_key,
            request.state.correlation_id,
        )

    @app.get("/api/v1/tasks", response_model=TaskList, tags=["tasks"])
    def list_tasks(
        limit: int = Query(default=100, ge=1, le=1000), tenant: str = Depends(authenticate)
    ) -> Any:
        """List the newest tasks."""
        return {"tasks": core.store.list_tasks(tenant, limit)}

    @app.get("/api/v1/tasks/{task_id}", response_model=TaskRead, tags=["tasks"])
    def get_task(task_id: str, tenant: str = Depends(authenticate)) -> Any:
        """Read one task."""
        return owned_task(tenant, task_id)

    @app.post("/api/v1/tasks/{task_id}/cancel", response_model=TaskRead, tags=["tasks"])
    def cancel_task(task_id: str, tenant: str = Depends(authenticate)) -> Any:
        """Cancel a queued or running task."""
        owned_task(tenant, task_id)
        return core.store.cancel(tenant, task_id)

    @app.get("/api/v1/tasks/{task_id}/events", response_model=EventPage, tags=["tasks"])
    def get_events(
        task_id: str,
        after: int = Query(default=0, ge=0, le=2**62),
        limit: int = Query(default=200, ge=1, le=1000),
        tenant: str = Depends(authenticate),
    ) -> Any:
        """Page through events."""
        owned_task(tenant, task_id)
        events = core.store.events(tenant, task_id, after, limit)
        return {
            "task_id": task_id,
            "events": events,
            "next_sequence": events[-1]["sequence"] if events else after,
        }

    @app.get("/api/v1/tasks/{task_id}/events/stream", tags=["tasks"])
    def stream_events(
        task_id: str,
        last_event_id: str | None = Header(default=None),
        tenant: str = Depends(authenticate),
    ) -> StreamingResponse:
        """Stream events as SSE; resume with ``Last-Event-ID``."""
        owned_task(tenant, task_id)
        resume = last_event_id or ""
        start = int(resume) if resume.isascii() and resume.isdigit() and len(resume) < 18 else 0

        async def frames() -> AsyncIterator[str]:
            cursor, quiet = start, 0
            while not stopping.is_set():
                # Status first: a terminal status means its events are already written.
                status = (await asyncio.to_thread(owned_task, tenant, task_id))["status"]
                events = await asyncio.to_thread(core.store.events, tenant, task_id, cursor, 200)
                for event in events:
                    cursor = event["sequence"]
                    yield f"id: {cursor}\ndata: {json.dumps(event)}\n\n"
                if not events:
                    if status in TERMINAL:
                        return
                    quiet += 1
                    if quiet % 75 == 0:
                        yield ": keep-alive\n\n"
                    await asyncio.sleep(0.2)

        return StreamingResponse(frames(), media_type="text/event-stream")

    return app
