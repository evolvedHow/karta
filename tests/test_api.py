"""HTTP API, authentication, tenant isolation and CLI tests."""

from __future__ import annotations

import json
import stat
import time
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path

import pytest
from conftest import FakeModel, text_reply, tool_reply
from fastapi.testclient import TestClient

from karta.api import create_app
from karta.cli import main
from karta.config import Settings
from karta.service import Service

AUTH = {"Authorization": "Bearer test-token"}


def client_for(service: Service, workers: int) -> TestClient:
    """Build a client bound to a service."""
    app = create_app(service=service, workers=workers)
    return TestClient(app, base_url="http://127.0.0.1")


@pytest.fixture()
def client(service: Service) -> Iterator[TestClient]:
    """Yield a client with one embedded worker."""
    with client_for(service, 1) as created:
        yield created


def project(client: TestClient, repo: Path) -> str:
    """Register the workspace."""
    response = client.post(
        "/api/v1/projects", json={"name": "r", "workspace_path": str(repo)}, headers=AUTH
    )
    assert response.status_code == 201, response.text
    return response.json()["id"]


def wait(client: TestClient, task_id: str) -> dict:
    """Wait for a task to finish."""
    for _ in range(200):
        task = client.get(f"/api/v1/tasks/{task_id}", headers=AUTH).json()
        if task["status"] in {"completed", "failed"}:
            return task
        time.sleep(0.05)
    raise AssertionError("task did not finish")


def test_task_lifecycle_over_http(client: TestClient, model: FakeModel, repo: Path) -> None:
    """Submit, execute, page and stream."""
    model.replies = [tool_reply("write_file", {"path": "n", "content": "1"}), text_reply("done")]
    body = {"prompt": "go", "project_id": project(client, repo), "idempotency_key": "k"}
    first = client.post("/api/v1/tasks", json=body, headers=AUTH)
    assert first.status_code == 202, first.text
    assert client.post("/api/v1/tasks", json=body, headers=AUTH).json()["id"] == first.json()["id"]
    task = wait(client, first.json()["id"])
    assert task["status"] == "completed", task["error"]

    url = f"/api/v1/tasks/{task['id']}/events"
    events = client.get(url, headers=AUTH).json()["events"]
    assert [e["sequence"] for e in events] == list(range(1, len(events) + 1))
    assert len({e["correlation_id"] for e in events}) == 1
    stream = client.get(url + "/stream", headers={**AUTH, "Last-Event-ID": "2"}).text
    assert stream.startswith("id: 3\n") and "task.completed" in stream


def test_authentication_and_input_hardening(client: TestClient, repo: Path) -> None:
    """Bad tokens, hosts, bodies, headers and paths are refused."""
    for headers in ({}, {"Authorization": "Bearer nope"}, {"Authorization": "Basic x"}):
        assert client.get("/api/v1/tasks", headers=headers).status_code == 401
    assert client.get("/health", headers={"Host": "evil.example"}).status_code == 400
    huge = client.post("/api/v1/tasks", content=b"x" * 300_000, headers=AUTH)
    assert huge.status_code == 413
    odd = client.get("/health", headers={"X-Correlation-ID": "a b<>"})
    assert odd.headers["X-Correlation-ID"] != "a b<>"
    root = client.post("/api/v1/projects", json={"name": "x", "workspace_path": "/"}, headers=AUTH)
    assert root.json()["error"]["code"] == "workspace_unsafe"
    assert client.get("/ready").status_code == 200


def test_cancel_queued_task(service: Service, repo: Path) -> None:
    """Without workers a queued task can be cancelled."""
    with client_for(service, 0) as client:
        body = {"prompt": "go", "project_id": project(client, repo)}
        task_id = client.post("/api/v1/tasks", json=body, headers=AUTH).json()["id"]
        cancelled = client.post(f"/api/v1/tasks/{task_id}/cancel", headers=AUTH).json()
        assert cancelled["status"] == "failed"


def test_tenants_are_isolated(service: Service, settings: Settings, repo: Path) -> None:
    """Release blocker: tenant B sees and touches nothing of tenant A."""
    other = Service(replace(settings, tenant_id="b"))
    with client_for(service, 0) as a, client_for(other, 0) as b:
        project_id = project(a, repo)
        body = {"prompt": "go", "project_id": project_id}
        task_id = a.post("/api/v1/tasks", json=body, headers=AUTH).json()["id"]
        for suffix in ("", "/events", "/events/stream"):
            assert b.get(f"/api/v1/tasks/{task_id}{suffix}", headers=AUTH).status_code == 404
        assert b.post(f"/api/v1/tasks/{task_id}/cancel", headers=AUTH).status_code == 404
        assert b.post("/api/v1/tasks", json=body, headers=AUTH).status_code == 404
        assert b.get("/api/v1/tasks", headers=AUTH).json() == {"tasks": []}
        assert b.get("/api/v1/projects", headers=AUTH).json() == {"projects": []}
        assert other.store.claim("b") is None


def test_generated_token_is_private_and_stable(settings: Settings) -> None:
    """The token file and database are created with mode 0600."""
    token = settings.api_token({})
    assert len(token) > 30 and settings.api_token({}) == token
    assert stat.S_IMODE((settings.config_dir / "token").stat().st_mode) == 0o600
    service = Service(settings)
    assert stat.S_IMODE(settings.database.stat().st_mode) == 0o600
    service.close()


def test_cli_run(
    env: dict[str, str], model: FakeModel, repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """``karta run`` works with no server and strips terminal escapes."""
    model.replies = [text_reply("all \x1b[31mgood")]
    with pytest.raises(SystemExit) as exit_info:
        main(["run", "hi", "-C", str(repo)])
    assert exit_info.value.code == 0
    assert capsys.readouterr().out == "all [31mgood\n"
    with pytest.raises(SystemExit):
        main(["run", "hi", "-C", str(repo), "--json"])
    assert json.loads(capsys.readouterr().out)["status"] == "completed"


def test_doctor_detects_missing_tool_support(
    env: dict[str, str], model: FakeModel, capsys: pytest.CaptureFixture[str]
) -> None:
    """A model that ignores tools fails the check."""
    for reply, code in ((text_reply("I did it"), 1), (tool_reply("ping", {}), 0)):
        model.replies = [reply]
        with pytest.raises(SystemExit) as exit_info:
            main(["doctor"])
        assert exit_info.value.code == code
    assert "NOT SUPPORTED" in capsys.readouterr().out
