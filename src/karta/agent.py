"""The agent loop: ask the model, run its tools, repeat until it answers."""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .errors import KartaError
from .llm import ContextOverflowError, LLMClient, Reply, ends_with_call
from .profiles import Profile
from .tools import SCHEMAS, WRITE_TOOLS, call_tool
from .workspace import Workspace

Emit = Callable[[str, dict[str, Any]], None]
NUDGE = "Your tool call was not run. Reply with only the tool call and no other text."
ELIDED = "(older tool output removed to fit the context window)"


@dataclass
class Outcome:
    """How a run ended."""

    status: str = "completed"
    text: str = ""
    stop_reason: str = "stop"
    error: str | None = None
    input_tokens: int = 0
    output_tokens: int = 0


def _parse(arguments: str) -> dict[str, Any] | None:
    """Parse tool arguments; ``None`` when they are not a JSON object."""
    try:
        value = json.loads(arguments or "{}")
    except (ValueError, RecursionError):
        return None
    return value if isinstance(value, dict) else None


def _elide(messages: list[dict[str, Any]]) -> bool:
    """Drop the content of all but the newest tool result; True if anything shrank."""
    results = [m for m in messages if m["role"] == "tool"]
    stale = [m for m in results[:-1] if len(m["content"]) > len(ELIDED)]
    if not stale and results and len(results[-1]["content"]) > 2000:
        results[-1]["content"] = results[-1]["content"][:2000] + "\n... truncated"
        return True
    for message in stale:
        message["content"] = ELIDED
    return bool(stale)


def run_agent(
    llm: LLMClient,
    workspace: Workspace,
    profile: Profile,
    prompt: str,
    emit: Emit,
    cancel: threading.Event,
    read_only: bool = False,
    output_limit: int = 12_000,
) -> Outcome:
    """Execute one task.

    Args:
        llm (LLMClient): Model client.
        workspace (Workspace): Confined filesystem.
        profile (Profile): Instructions, tools and limits.
        prompt (str): The user's request.
        emit (Emit): Receives ``(event_type, payload)``.
        cancel (threading.Event): Set to stop the run.
        read_only (bool): Withhold the tools that modify files.
        output_limit (int): Maximum characters per tool result.

    Returns:
        Outcome: Final status, text and token usage.

    """
    allowed = frozenset(profile.tools) - (WRITE_TOOLS if read_only else frozenset())
    schemas = [SCHEMAS[name] for name in profile.tools if name in allowed]
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": profile.instructions},
        {"role": "user", "content": prompt},
    ]
    outcome = Outcome()
    deadline = time.monotonic() + profile.max_execution_minutes * 60
    tool_calls = 0
    nudges = 0

    def on_text(delta: str) -> None:
        emit("message.delta", {"delta": delta})

    def check() -> None:
        if cancel.is_set():
            raise KartaError("cancelled", "Task was cancelled")
        if time.monotonic() > deadline:
            raise KartaError("time_limit", "Execution time limit exceeded")

    def ask() -> Reply:
        while True:
            try:
                return llm.chat(messages, schemas, on_text, deadline, cancel)
            except ContextOverflowError:
                if not _elide(messages):
                    raise

    try:
        for _ in range(profile.max_iterations):
            check()
            reply = ask()
            outcome.input_tokens += reply.input_tokens
            outcome.output_tokens += reply.output_tokens
            outcome.text = reply.text or outcome.text
            emit("message.complete", {})
            if not reply.tool_calls:
                if nudges < 2 and ends_with_call(reply.text, allowed):
                    nudges += 1
                    messages.append({"role": "assistant", "content": reply.text})
                    messages.append({"role": "user", "content": NUDGE})
                    continue
                if reply.finish_reason == "length":
                    raise KartaError("truncated", "Model reply hit the token limit")
                outcome.stop_reason = reply.finish_reason
                return outcome
            messages.append(
                {
                    "role": "assistant",
                    "content": reply.text,
                    "tool_calls": [
                        {
                            "id": call.id,
                            "type": "function",
                            "function": {
                                "name": call.name,
                                # Servers re-parse history, so never echo broken JSON.
                                "arguments": call.arguments
                                if _parse(call.arguments) is not None
                                else "{}",
                            },
                        }
                        for call in reply.tool_calls
                    ],
                }
            )
            nudges = 0
            for call in reply.tool_calls:
                check()
                tool_calls += 1
                if tool_calls > profile.max_tool_calls:
                    raise KartaError("tool_limit", "Tool call limit exceeded")
                args = _parse(call.arguments)
                target = str((args or {}).get("path") or "")[:300]
                emit("tool.started", {"tool_name": call.name[:100], "path": target})
                output, failed = call_tool(workspace, allowed, call.name, args, output_limit)
                done = {"tool_name": call.name[:100], "path": target, "is_error": failed}
                if failed:
                    done["detail"] = output[:200]
                emit("tool.completed", done)
                messages.append({"role": "tool", "tool_call_id": call.id, "content": output})
        raise KartaError("iteration_limit", "Iteration limit exceeded")
    except KartaError as exc:
        outcome.status = "failed"
        outcome.stop_reason = exc.code
        outcome.error = exc.message
        return outcome
