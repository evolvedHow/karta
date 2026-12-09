"""SQLite persistence. The ``tasks`` table doubles as the durable work queue.

Every read and write takes a ``tenant_id`` predicate; callers derive it from
the authenticated principal, never from request data.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from .config import private_dir
from .errors import KartaError

STALE_SECONDS = 60.0
TERMINAL = frozenset({"completed", "failed"})

_SCHEMA = """
CREATE TABLE IF NOT EXISTS projects (
    id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, name TEXT NOT NULL,
    workspace_path TEXT NOT NULL, created_at TEXT NOT NULL,
    UNIQUE (tenant_id, name));
CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, project_id TEXT NOT NULL,
    agent_profile_id TEXT NOT NULL, agent_profile_version TEXT NOT NULL,
    profile_hash TEXT NOT NULL, prompt TEXT NOT NULL, status TEXT NOT NULL,
    read_only INTEGER NOT NULL DEFAULT 0, idempotency_key TEXT,
    workspace_path TEXT NOT NULL, result TEXT, error TEXT,
    input_tokens INTEGER NOT NULL DEFAULT 0, output_tokens INTEGER NOT NULL DEFAULT 0,
    correlation_id TEXT NOT NULL, cancel_requested INTEGER NOT NULL DEFAULT 0,
    heartbeat REAL NOT NULL DEFAULT 0, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
    UNIQUE (tenant_id, idempotency_key));
CREATE INDEX IF NOT EXISTS ix_tasks_queue ON tasks (tenant_id, status, created_at);
CREATE TABLE IF NOT EXISTS events (
    task_id TEXT NOT NULL, tenant_id TEXT NOT NULL, sequence INTEGER NOT NULL,
    event_id TEXT NOT NULL, event_type TEXT NOT NULL, occurred_at TEXT NOT NULL,
    payload TEXT NOT NULL, correlation_id TEXT NOT NULL,
    PRIMARY KEY (task_id, sequence));
"""

Row = dict[str, Any]


def utc_now() -> str:
    """Return the current UTC time as ISO-8601 ending in ``Z``."""
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class Store:
    """Thread-safe access to the database, one connection per thread."""

    def __init__(self, path: Path) -> None:
        """Open or create the database.

        Args:
            path (Path): Database file; created with mode 0600.

        """
        self.path = path
        private_dir(path.parent)
        os.close(os.open(path, os.O_RDWR | os.O_CREAT, 0o600))
        self._local = threading.local()
        self._db().executescript(_SCHEMA)

    def _db(self) -> sqlite3.Connection:
        """Return this thread's connection."""
        db = getattr(self._local, "db", None)
        if db is None:
            db = sqlite3.connect(self.path, timeout=15.0, isolation_level=None)
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA synchronous=NORMAL")
            self._local.db = db
        return db

    def close(self) -> None:
        """Close this thread's connection."""
        db = getattr(self._local, "db", None)
        if db is not None:
            db.close()
            self._local.db = None

    @contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        """Run a block inside an immediate (write-locked) transaction."""
        db = self._db()
        db.execute("BEGIN IMMEDIATE")
        try:
            yield db
        except BaseException:
            db.execute("ROLLBACK")
            raise
        db.execute("COMMIT")

    def _one(self, sql: str, *args: object) -> Row | None:
        row = self._db().execute(sql, args).fetchone()
        return dict(row) if row else None

    def _all(self, sql: str, *args: object) -> list[Row]:
        return [dict(row) for row in self._db().execute(sql, args).fetchall()]

    def ping(self) -> None:
        """Raise if the database cannot be queried."""
        self._db().execute("SELECT 1 FROM tasks LIMIT 1")

    # Projects -----------------------------------------------------------

    def add_project(self, tenant_id: str, name: str, workspace_path: str) -> Row:
        """Register a project; re-registering the same name and path returns it.

        Args:
            tenant_id (str): Owner.
            name (str): Unique name within the tenant.
            workspace_path (str): Validated directory.

        Returns:
            Row: The project.

        Raises:
            KartaError: When the name is taken by another directory.

        """
        with self._write() as db:
            db.execute(
                "INSERT OR IGNORE INTO projects VALUES (?, ?, ?, ?, ?)",
                (str(uuid4()), tenant_id, name, workspace_path, utc_now()),
            )
        row = self._one("SELECT * FROM projects WHERE tenant_id=? AND name=?", tenant_id, name)
        assert row is not None
        if row["workspace_path"] != workspace_path:
            raise KartaError("project_exists", f"Project {name!r} points elsewhere", 409)
        return row

    def get_project(self, tenant_id: str, project_id: str) -> Row | None:
        """Return a project owned by the tenant."""
        return self._one("SELECT * FROM projects WHERE tenant_id=? AND id=?", tenant_id, project_id)

    def list_projects(self, tenant_id: str) -> list[Row]:
        """Return the tenant's projects, oldest first."""
        return self._all(
            "SELECT * FROM projects WHERE tenant_id=? ORDER BY created_at, id", tenant_id
        )

    # Tasks --------------------------------------------------------------

    def create_task(
        self,
        tenant_id: str,
        project: Row,
        profile_id: str,
        profile_version: str,
        profile_hash: str,
        prompt: str,
        correlation_id: str,
        read_only: bool = False,
        idempotency_key: str | None = None,
        start: bool = False,
    ) -> Row:
        """Insert a task and its ``task.created`` event.

        Args:
            tenant_id (str): Owner.
            project (Row): Project row owned by the tenant.
            profile_id (str): Agent profile id.
            profile_version (str): Agent profile version.
            profile_hash (str): Content hash of the profile.
            prompt (str): The request.
            correlation_id (str): Trace identifier.
            read_only (bool): Forbid file changes.
            idempotency_key (str | None): Repeats return the first task.
            start (bool): Mark running immediately so no server worker claims it.

        Returns:
            Row: New or previously created task.

        Raises:
            KartaError: When ``start`` is set and the project is already busy.

        """
        task_id = str(uuid4())
        now = utc_now()
        with self._write() as db:
            if idempotency_key:
                old = db.execute(
                    "SELECT * FROM tasks WHERE tenant_id=? AND idempotency_key=?",
                    (tenant_id, idempotency_key),
                ).fetchone()
                if old:
                    return dict(old)
            if (
                start
                and db.execute(
                    "SELECT 1 FROM tasks WHERE tenant_id=? AND project_id=? AND status='running' "
                    "AND heartbeat>?",
                    (tenant_id, project["id"], time.time() - STALE_SECONDS),
                ).fetchone()
            ):
                raise KartaError("project_busy", "Another task is running in this project", 409)
            db.execute(
                "INSERT INTO tasks (id, tenant_id, project_id, agent_profile_id, "
                "agent_profile_version, profile_hash, prompt, status, read_only, "
                "idempotency_key, workspace_path, correlation_id, heartbeat, created_at, "
                "updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    task_id,
                    tenant_id,
                    project["id"],
                    profile_id,
                    profile_version,
                    profile_hash,
                    prompt,
                    "running" if start else "queued",
                    int(read_only),
                    idempotency_key,
                    project["workspace_path"],
                    correlation_id,
                    time.time(),
                    now,
                    now,
                ),
            )
            self._append(
                db,
                tenant_id,
                task_id,
                correlation_id,
                "task.created",
                {"profile_id": profile_id, "profile_version": profile_version},
            )
            if start:
                self._append(db, tenant_id, task_id, correlation_id, "task.started", {})
        task = self.get_task(tenant_id, task_id)
        assert task is not None
        return task

    def claim(self, tenant_id: str) -> Row | None:
        """Atomically start the oldest queued task whose project is idle."""
        idle = (
            "SELECT * FROM tasks AS t WHERE tenant_id=? AND status='queued' AND NOT EXISTS "
            "(SELECT 1 FROM tasks AS r WHERE r.tenant_id=t.tenant_id AND "
            "r.project_id=t.project_id AND r.status='running') ORDER BY created_at, rowid LIMIT 1"
        )
        # Cheap unlocked look first so idle workers do not contend for the write lock.
        if self._one(idle, tenant_id) is None:
            return None
        with self._write() as db:
            row = db.execute(idle, (tenant_id,)).fetchone()
            if row is None:
                return None
            db.execute(
                "UPDATE tasks SET status='running', heartbeat=?, updated_at=? WHERE id=?",
                (time.time(), utc_now(), row["id"]),
            )
            self._append(db, tenant_id, row["id"], row["correlation_id"], "task.started", {})
        return self.get_task(tenant_id, row["id"])

    def reap(self, tenant_id: str) -> int:
        """Fail running tasks whose process stopped sending heartbeats.

        They are not re-run: a half-finished run may already have edited files.

        Args:
            tenant_id (str): Owner.

        Returns:
            int: Number of tasks failed.

        """
        stale = self._all(
            "SELECT id FROM tasks WHERE tenant_id=? AND status='running' AND heartbeat<=?",
            tenant_id,
            time.time() - STALE_SECONDS,
        )
        return sum(
            self.finish(tenant_id, row["id"], "failed", error="Worker stopped before finishing")
            for row in stale
        )

    def heartbeat(self, tenant_id: str, task_id: str) -> bool:
        """Mark a task alive; return True if it should stop."""
        with self._write() as db:
            db.execute(
                "UPDATE tasks SET heartbeat=? WHERE tenant_id=? AND id=?",
                (time.time(), tenant_id, task_id),
            )
        row = self.get_task(tenant_id, task_id)
        return row is None or bool(row["cancel_requested"]) or row["status"] != "running"

    def finish(
        self,
        tenant_id: str,
        task_id: str,
        status: str,
        result: str | None = None,
        error: str | None = None,
        stop_reason: str = "error",
        input_tokens: int = 0,
        output_tokens: int = 0,
    ) -> bool:
        """Move a running task to a terminal state exactly once.

        Returns:
            bool: False when the task was not running.

        """
        with self._write() as db:
            row = db.execute(
                "SELECT correlation_id FROM tasks WHERE tenant_id=? AND id=? AND status='running'",
                (tenant_id, task_id),
            ).fetchone()
            if row is None:
                return False
            db.execute(
                "UPDATE tasks SET status=?, result=?, error=?, input_tokens=?, "
                "output_tokens=?, updated_at=? WHERE id=?",
                (status, result, error, input_tokens, output_tokens, utc_now(), task_id),
            )
            correlation = row["correlation_id"]
            if input_tokens or output_tokens:
                usage = {
                    "input_tokens": input_tokens,
                    "output_tokens": output_tokens,
                    "total_tokens": input_tokens + output_tokens,
                }
                self._append(db, tenant_id, task_id, correlation, "usage.recorded", usage)
            payload = {"error": error} if status == "failed" else {"stop_reason": stop_reason}
            self._append(db, tenant_id, task_id, correlation, f"task.{status}", payload)
        return True

    def cancel(self, tenant_id: str, task_id: str) -> Row | None:
        """Request cancellation; queued tasks fail immediately."""
        with self._write() as db:
            row = db.execute(
                "SELECT status, correlation_id FROM tasks WHERE tenant_id=? AND id=?",
                (tenant_id, task_id),
            ).fetchone()
            if row is None:
                return None
            if row["status"] == "running":
                db.execute("UPDATE tasks SET cancel_requested=1 WHERE id=?", (task_id,))
            elif row["status"] == "queued":
                db.execute(
                    "UPDATE tasks SET status='failed', error='Task was cancelled', updated_at=? "
                    "WHERE id=?",
                    (utc_now(), task_id),
                )
                self._append(
                    db,
                    tenant_id,
                    task_id,
                    row["correlation_id"],
                    "task.failed",
                    {"error": "Task was cancelled"},
                )
        return self.get_task(tenant_id, task_id)

    def get_task(self, tenant_id: str, task_id: str) -> Row | None:
        """Return a task owned by the tenant."""
        return self._one("SELECT * FROM tasks WHERE tenant_id=? AND id=?", tenant_id, task_id)

    def list_tasks(self, tenant_id: str, limit: int = 100) -> list[Row]:
        """Return the newest tasks first."""
        return self._all(
            "SELECT * FROM tasks WHERE tenant_id=? ORDER BY created_at DESC, rowid DESC LIMIT ?",
            tenant_id,
            limit,
        )

    # Events -------------------------------------------------------------

    @staticmethod
    def _append(
        db: sqlite3.Connection,
        tenant_id: str,
        task_id: str,
        correlation_id: str,
        event_type: str,
        payload: Row,
    ) -> None:
        db.execute(
            "INSERT INTO events SELECT ?, ?, COALESCE(MAX(sequence), 0) + 1, ?, ?, ?, ?, ? "
            "FROM events WHERE task_id=?",
            (
                task_id,
                tenant_id,
                str(uuid4()),
                event_type,
                utc_now(),
                json.dumps(payload, separators=(",", ":")),
                correlation_id,
                task_id,
            ),
        )

    def add_event(
        self, tenant_id: str, task_id: str, correlation_id: str, event_type: str, payload: Row
    ) -> None:
        """Append an event to a running task; ignored once it has finished."""
        with self._write() as db:
            if db.execute(
                "SELECT 1 FROM tasks WHERE tenant_id=? AND id=? AND status='running'",
                (tenant_id, task_id),
            ).fetchone():
                self._append(db, tenant_id, task_id, correlation_id, event_type, payload)

    def events(self, tenant_id: str, task_id: str, after: int = 0, limit: int = 200) -> list[Row]:
        """Return events with ``sequence > after`` in order."""
        rows = self._all(
            "SELECT * FROM events WHERE tenant_id=? AND task_id=? AND sequence>? "
            "ORDER BY sequence LIMIT ?",
            tenant_id,
            task_id,
            after,
            limit,
        )
        for row in rows:
            row["payload"] = json.loads(row["payload"])
            row["session_id"] = row["task_id"]
            row["trace_id"] = None
        return rows
