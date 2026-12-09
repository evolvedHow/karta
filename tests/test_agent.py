"""End-to-end agent runs against the scripted model."""

from __future__ import annotations

import threading
from dataclasses import replace
from pathlib import Path

import pytest
from conftest import FakeModel, text_reply, tool_reply

from karta.errors import KartaError
from karta.llm import LLMClient, pick_model
from karta.service import Service


def run(service: Service, repo: Path, **kwargs: object) -> dict:
    """Submit and execute one task."""
    project = service.project_for(str(repo))
    task = service.submit(project["id"], "do it", start=True, **kwargs)
    return service.execute(task)


def types(service: Service, task: dict) -> list[str]:
    """Return the event types of a task."""
    return [e["event_type"] for e in service.store.events(service.tenant, task["id"])]


def test_tool_call_changes_a_file(service: Service, model: FakeModel, repo: Path) -> None:
    """The model's tool call is executed and everything is persisted."""
    model.replies = [
        tool_reply("write_file", {"path": "note.txt", "content": "hello kartā"}),
        text_reply("Wrote the note."),
    ]
    task = run(service, repo)
    assert task["status"] == "completed", task["error"]
    assert task["result"] == "Wrote the note."
    assert (repo / "note.txt").read_text(encoding="utf-8") == "hello kartā"
    assert (task["input_tokens"], task["output_tokens"]) == (10, 5)
    seen = types(service, task)
    assert seen[:2] == ["task.created", "task.started"]
    assert seen[-2:] == ["usage.recorded", "task.completed"]
    assert "tool.completed" in seen and "message.delta" in seen
    assert model.requests[1]["messages"][-1]["role"] == "tool"


def test_read_only_withholds_write_tools(service: Service, model: FakeModel, repo: Path) -> None:
    """A read-only task cannot write even if the model asks."""
    model.replies = [tool_reply("write_file", {"path": "x", "content": "y"})]
    run(service, repo, read_only=True)
    assert not (repo / "x").exists()
    offered = {t["function"]["name"] for t in model.requests[0]["tools"]}
    assert offered == {"read_file", "list_files", "search_files"}


def test_broken_arguments_are_reported_to_the_model(
    service: Service, model: FakeModel, repo: Path
) -> None:
    """Invalid JSON becomes a tool error and is not echoed back to the server."""
    model.replies = [tool_reply("write_file", '{"path": "x", "con')]
    assert run(service, repo)["status"] == "completed"
    history = model.requests[1]["messages"]
    assert history[-2]["tool_calls"][0]["function"]["arguments"] == "{}"
    assert "not valid JSON" in history[-1]["content"]


def test_context_overflow_elides_old_output(service: Service, model: FakeModel, repo: Path) -> None:
    """The run shrinks history and continues."""
    (repo / "big.txt").write_text("x" * 5000, encoding="utf-8")
    model.replies = [
        tool_reply("read_file", {"path": "big.txt"}),
        (400, '{"error": "exceeds the available context size"}'),
        text_reply("ok then"),
    ]
    task = run(service, repo)
    assert task["status"] == "completed", task["error"]
    assert len(model.requests[2]["messages"][-1]["content"]) < 2100


def test_provider_errors_fail_the_task_without_leaking(
    service: Service, model: FakeModel, repo: Path
) -> None:
    """Provider failures end the task with a redacted reason."""
    model.replies = [(401, "bad key sk-abcdef")]
    task = run(service, repo)
    assert task["status"] == "failed" and "HTTP 401" in task["error"]
    assert "abcdef" not in task["error"]
    assert types(service, task)[-1] == "task.failed"


def test_iteration_limit(service: Service, model: FakeModel, repo: Path) -> None:
    """A model that never stops is stopped."""
    model.replies = [tool_reply("list_files", {"path": "."}) for _ in range(40)]
    task = run(service, repo)
    assert task["status"] == "failed" and "Iteration limit" in task["error"]


def test_cancellation_and_project_lock(service: Service, repo: Path) -> None:
    """One running task per project, and a set cancel flag stops it."""
    project = service.project_for(str(repo))
    task = service.submit(project["id"], "one", start=True)
    with pytest.raises(KartaError, match="Another task"):
        service.submit(project["id"], "two", start=True)
    cancel = threading.Event()
    cancel.set()
    assert service.execute(task, cancel=cancel)["error"] == "Task was cancelled"


def test_stale_tasks_are_failed_not_rerun(service: Service, repo: Path) -> None:
    """A task whose process died is closed out."""
    project = service.project_for(str(repo))
    task = service.submit(project["id"], "one", start=True)
    service.store._db().execute("UPDATE tasks SET heartbeat=0")
    assert service.store.reap(service.tenant) == 1
    assert service.store.get_task(service.tenant, task["id"])["status"] == "failed"
    assert service.store.claim(service.tenant) is None


def test_model_discovery_never_leaks_the_key(
    service: Service, model: FakeModel, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Auto-detected endpoints receive no credential; configured ones do."""
    monkeypatch.setattr("karta.llm.LOCAL_ENDPOINTS", (model.url,))
    detected = LLMClient.from_settings(replace(service.settings, llm_url=None, model=None))
    assert detected.model == "fake-model"
    assert "Authorization" not in detected._http.headers
    configured = LLMClient.from_settings(service.settings)
    assert configured._http.headers["Authorization"] == "Bearer model-key"


def test_pick_model() -> None:
    """Aliases win, then loaded models; embedding models are skipped."""
    loaded = {"id": "b", "status": {"value": "loaded"}}
    assert pick_model([{"id": "nomic-embed"}, {"id": "a"}]) == "a"
    assert pick_model([{"id": "a"}, loaded]) == "b"
    assert pick_model([loaded, {"id": "strong"}]) == "strong"
    assert pick_model([]) is None


@pytest.mark.parametrize("wrap", ["{}", "<tool_call>\n{}\n</tool_call>", "```json\n{}\n```"])
def test_tool_call_written_as_text_is_executed(
    service: Service, model: FakeModel, repo: Path, wrap: str
) -> None:
    """Small local models often put the call in the content."""
    call = '{"name": "write_file", "arguments": {"path": "t.txt", "content": "x"}}'
    model.replies = [text_reply(wrap.replace("{}", call)), text_reply("done")]
    task = run(service, repo)
    assert (repo / "t.txt").read_text(encoding="utf-8") == "x"
    deltas = [
        e["payload"]["delta"]
        for e in service.store.events(service.tenant, task["id"])
        if e["event_type"] == "message.delta"
    ]
    assert "".join(deltas) == "done"


@pytest.mark.parametrize(
    "text", ['{"name": "rm_rf", "arguments": {}}', '{"a": 1}', "Here: {x}", "{not json"]
)
def test_ordinary_text_is_never_treated_as_a_call(
    service: Service, model: FakeModel, repo: Path, text: str
) -> None:
    """Anything but an exact call to an offered tool stays text."""
    model.replies = [text_reply(text)]
    task = run(service, repo)
    assert task["result"] == text
    assert "tool.started" not in types(service, task)


def test_prose_ending_in_a_call_is_nudged_not_executed(
    service: Service, model: FakeModel, repo: Path
) -> None:
    """The call runs only once the model resends it on its own."""
    call = '{"name": "write_file", "arguments": {"path": "n.txt", "content": "x"}}'
    model.replies = [text_reply(f"I will write it.\n\n{call}"), text_reply("ok")]
    run(service, repo)
    assert not (repo / "n.txt").exists()
    assert "not run" in model.requests[1]["messages"][-1]["content"]


def test_templates_without_tools_are_prompted(
    service: Service, model: FakeModel, repo: Path
) -> None:
    """Tools move into the prompt and history becomes plain text."""
    service.llm()._native = False
    call = (
        '<tool_call>{"name": "write_file", "arguments": {"path": "p", "content": "x"}}</tool_call>'
    )
    model.replies = [text_reply(call), text_reply("done")]
    assert run(service, repo)["status"] == "completed"
    assert (repo / "p").read_text(encoding="utf-8") == "x"
    sent = model.requests[1]
    assert "tools" not in sent
    assert "write_file" in sent["messages"][0]["content"]
    assert [m["role"] for m in sent["messages"]] == ["system", "user", "assistant", "user"]
    assert "<tool_response>" in sent["messages"][-1]["content"]


def test_leading_tagged_call_runs_only_for_prompted_models(
    service: Service, model: FakeModel, repo: Path
) -> None:
    """Trailing narration is dropped in prompted mode and never executed otherwise."""
    call = (
        '<tool_call>{"name": "write_file", "arguments": {"path": "q", "content": "x"}}</tool_call>'
    )
    model.replies = [text_reply(f"{call}\nI have written it."), text_reply("done")]
    run(service, repo)
    assert not (repo / "q").exists()
    service.llm()._native = False
    model.replies = [text_reply(f"{call}\nI have written it."), text_reply("done")]
    assert run(service, repo)["result"] == "done"
    assert (repo / "q").exists()


def test_doctor_probe_gets_the_tool_guide_when_prompted(service: Service, model: FakeModel) -> None:
    """The probe has no system message of its own, so one is added."""
    service.llm()._native = False
    model.replies = [text_reply('<tool_call>{"name": "ping", "arguments": {}}</tool_call>')]
    assert service.llm().supports_tools()
    assert "ping" in model.requests[0]["messages"][0]["content"]
