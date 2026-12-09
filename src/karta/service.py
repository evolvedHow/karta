"""Use cases shared by the CLI and the API: register, submit and execute."""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any
from uuid import uuid4

from .agent import run_agent
from .config import Settings
from .errors import KartaError
from .llm import LLMClient
from .profiles import Profile, load_profiles
from .store import Row, Store
from .workspace import Workspace, check_workspace

LOGGER = logging.getLogger("karta")
HEARTBEAT_SECONDS = 1.0
FLUSH_SECONDS = 0.2


class Service:
    """Application layer over the store and the agent."""

    def __init__(self, settings: Settings, llm: LLMClient | None = None) -> None:
        """Create the service.

        Args:
            settings (Settings): Runtime settings.
            llm (LLMClient | None): Client override; otherwise resolved on first use.

        """
        self.settings = settings
        self.tenant = settings.tenant_id
        self.store = Store(settings.database)
        self._llm = llm
        self._llm_lock = threading.Lock()

    def llm(self) -> LLMClient:
        """Return the model client, discovering the endpoint on first use."""
        with self._llm_lock:
            if self._llm is None:
                self._llm = LLMClient.from_settings(self.settings)
            return self._llm

    def close(self) -> None:
        """Release connections."""
        if self._llm is not None:
            self._llm.close()
        self.store.close()

    def _checked(self, path: str) -> str:
        """Validate a workspace path and return its resolved form."""
        settings = self.settings
        return str(
            check_workspace(path, settings.allowed_roots, (settings.config_dir, settings.data_dir))
        )

    def add_project(self, name: str, path: str) -> Row:
        """Register a workspace under a name."""
        return self.store.add_project(self.tenant, name, self._checked(path))

    def project_for(self, path: str) -> Row:
        """Return the project for a directory, naming it by its full path."""
        resolved = self._checked(path)
        for project in self.store.list_projects(self.tenant):
            if project["workspace_path"] == resolved:
                return project
        return self.store.add_project(self.tenant, resolved, resolved)

    def profile(self, profile_id: str, version: str | None = None) -> Profile:
        """Return a profile, optionally requiring a version."""
        profile = load_profiles(self.settings.config_dir).get(profile_id)
        if profile is None:
            raise KartaError("profile_not_found", f"Unknown agent profile: {profile_id}", 404)
        if version and profile.version != version:
            raise KartaError(
                "profile_version_mismatch",
                f"Profile {profile_id} is version {profile.version}, not {version}",
                409,
            )
        return profile

    def submit(
        self,
        project_id: str,
        prompt: str,
        profile_id: str = "coding",
        profile_version: str | None = None,
        read_only: bool = False,
        idempotency_key: str | None = None,
        correlation_id: str | None = None,
        start: bool = False,
    ) -> Row:
        """Create a task for a worker, or for immediate execution when ``start`` is set."""
        project = self.store.get_project(self.tenant, project_id)
        if project is None:
            raise KartaError("project_not_found", "Project does not exist for this tenant", 404)
        profile = self.profile(profile_id, profile_version)
        self.store.reap(self.tenant)
        return self.store.create_task(
            self.tenant,
            project,
            profile.id,
            profile.version,
            profile.content_hash(),
            prompt,
            correlation_id or str(uuid4()),
            read_only,
            idempotency_key,
            start,
        )

    def execute(
        self,
        task: Row,
        on_event: Callable[[str, dict[str, Any]], None] | None = None,
        cancel: threading.Event | None = None,
        shutdown: threading.Event | None = None,
    ) -> Row:
        """Run a task already marked running and persist how it ends.

        Args:
            task (Row): Task row.
            on_event (Callable | None): Live listener for CLI output.
            cancel (threading.Event | None): External stop signal.
            shutdown (threading.Event | None): Set when the whole process is stopping.

        Returns:
            Row: The finished task.

        """
        tenant, task_id = self.tenant, task["id"]
        stop = cancel or threading.Event()
        done = threading.Event()
        pending: list[str] = []
        flushed = time.monotonic()

        def record(event_type: str, payload: dict[str, Any]) -> None:
            self.store.add_event(tenant, task_id, task["correlation_id"], event_type, payload)

        def flush() -> None:
            nonlocal flushed
            if pending:
                record("message.delta", {"delta": "".join(pending)})
                pending.clear()
            flushed = time.monotonic()

        def emit(event_type: str, payload: dict[str, Any]) -> None:
            if on_event:
                on_event(event_type, payload)
            if event_type == "message.delta":
                # Coalesce token deltas so streaming does not cost one commit per token.
                pending.append(payload["delta"])
                if time.monotonic() - flushed >= FLUSH_SECONDS:
                    flush()
                return
            flush()
            record(event_type, payload)

        def pulse() -> None:
            while not done.wait(HEARTBEAT_SECONDS):
                try:
                    stopping = shutdown is not None and shutdown.is_set()
                    if self.store.heartbeat(tenant, task_id) or stopping:
                        stop.set()
                except Exception:
                    LOGGER.exception("heartbeat failed for %s", task_id)
            self.store.close()

        beat = threading.Thread(target=pulse, daemon=True)
        beat.start()
        try:
            profile = self.profile(task["agent_profile_id"], task["agent_profile_version"])
            if profile.content_hash() != task["profile_hash"]:
                raise KartaError("profile_changed", "Agent profile changed after submission")
            # Re-validate: the directory may have been swapped since submission.
            if self._checked(task["workspace_path"]) != task["workspace_path"]:
                raise KartaError("workspace_changed", "Workspace moved after submission")
            outcome = run_agent(
                self.llm(),
                Workspace(Path(task["workspace_path"])),
                profile,
                task["prompt"],
                emit,
                stop,
                bool(task["read_only"]),
                self.settings.tool_output_limit,
            )
            flush()
            self.store.finish(
                tenant,
                task_id,
                outcome.status,
                result=outcome.text,
                error=outcome.error,
                stop_reason=outcome.stop_reason,
                input_tokens=outcome.input_tokens,
                output_tokens=outcome.output_tokens,
            )
        except KartaError as exc:
            self.store.finish(tenant, task_id, "failed", error=exc.message)
        except KeyboardInterrupt:
            self.store.finish(tenant, task_id, "failed", error="Task was cancelled")
            raise
        except Exception:
            LOGGER.exception("task %s crashed", task_id)
            self.store.finish(tenant, task_id, "failed", error="Internal error; see server log")
        finally:
            done.set()
            beat.join(timeout=5)
        result = self.store.get_task(tenant, task_id)
        assert result is not None
        return result

    def work(self, stop: threading.Event, idle: float = 0.2) -> None:
        """Claim and execute queued tasks until ``stop`` is set."""
        last_reap = 0.0
        while not stop.is_set():
            try:
                if time.monotonic() - last_reap > 15:
                    self.store.reap(self.tenant)
                    last_reap = time.monotonic()
                task = self.store.claim(self.tenant)
                if task is None:
                    stop.wait(idle)
                    continue
                self.execute(task, shutdown=stop)
            except Exception:
                LOGGER.exception("worker error")
                stop.wait(1.0)
        self.store.close()
