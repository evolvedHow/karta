"""Minimal streaming client for OpenAI-compatible chat completions."""

from __future__ import annotations

import json
import os
import re
import secrets
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

from .config import Settings
from .errors import KartaError

# Probed in order when no endpoint is configured: Marg, llama.cpp, Ollama.
LOCAL_ENDPOINTS = (
    "http://127.0.0.1:8010/v1",
    "http://127.0.0.1:8080/v1",
    "http://127.0.0.1:11434/v1",
)
RETRY_STATUS = frozenset({429, 500, 502, 503, 504})


@dataclass
class ToolCall:
    """One tool invocation requested by the model."""

    id: str
    name: str
    arguments: str


@dataclass
class Reply:
    """A complete assistant turn."""

    text: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    finish_reason: str = "stop"
    input_tokens: int = 0
    output_tokens: int = 0


class ContextOverflowError(KartaError):
    """The conversation no longer fits the model's context window."""


def redact(message: str) -> str:
    """Strip credentials and URLs from provider error text.

    Args:
        message (str): Raw text.

    Returns:
        str: Bounded, sanitized text.

    """
    message = re.sub(r"(?i)(bearer\s+|sk-|key[=:]\s*)[A-Za-z0-9._\-]+", r"\1[redacted]", message)
    return re.sub(r"https?://\S+", "[url]", message)[:300]


_WRAPPER = re.compile(r"^(?:<tool_call>|```(?:json)?)\s*(.*?)\s*(?:</tool_call>|```)$", re.DOTALL)
_LEADING = re.compile(r"\s*<tool_call>\s*(\{.*?\})\s*</tool_call>", re.DOTALL)
_PREFIXES = ("{", "<tool_call>", "```json")


def looks_like_call(text: str) -> bool:
    """Return whether streamed text may turn out to be a textual tool call.

    Args:
        text (str): Content received so far.

    Returns:
        bool: True while the text should be held back from the user.

    """
    head = text.lstrip()
    return not head or any(head.startswith(p) or p.startswith(head) for p in _PREFIXES)


def textual_call(text: str, names: frozenset[str]) -> ToolCall | None:
    """Recover a tool call that a small model wrote as plain content.

    Only a reply that consists of nothing but one call to an offered tool counts.

    Args:
        text (str): The whole assistant message.
        names (frozenset[str]): Offered tool names.

    Returns:
        ToolCall | None: The recovered call.

    """
    body = text.strip()
    wrapped = _WRAPPER.match(body)
    try:
        value = json.loads(wrapped.group(1) if wrapped else body)
    except (ValueError, RecursionError):
        return None
    if not isinstance(value, dict) or set(value) != {"name", "arguments"}:
        return None
    name, arguments = value["name"], value["arguments"]
    if not isinstance(name, str) or name not in names or not isinstance(arguments, dict):
        return None
    return ToolCall(f"call_{secrets.token_hex(4)}", name, json.dumps(arguments))


def ends_with_call(text: str, names: frozenset[str]) -> bool:
    """Return whether prose finishes with a textual tool call.

    Such a call is never executed; the agent asks the model to resend it alone.

    Args:
        text (str): The assistant message.
        names (frozenset[str]): Offered tool names.

    Returns:
        bool: True when the tail of the message is a call.

    """
    body = text.rstrip().removesuffix("```").removesuffix("</tool_call>").rstrip()
    start = body.rfind('{"name"')
    return start > 0 and textual_call(body[start:], names) is not None


def prompted_messages(
    messages: list[dict[str, Any]], tools: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Express tools and tool history as plain text for templates without tool support.

    Args:
        messages (list[dict[str, Any]]): Conversation in the native tool format.
        tools (list[dict[str, Any]]): Tool definitions.

    Returns:
        list[dict[str, Any]]: Equivalent system, user and assistant messages.

    """
    guide = (
        "You can act on files only through these tools:\n"
        + "\n".join(json.dumps(tool["function"]) for tool in tools)
        + "\nTo use one, reply with only this and nothing else:\n"
        '<tool_call>{"name": "tool_name", "arguments": {}}</tool_call>\n'
        "You then receive the result. Describing a change does not make it. "
        "Answer in plain text only when the work is done."
    )
    converted: list[dict[str, Any]] = []
    if not messages or messages[0]["role"] != "system":
        messages = [{"role": "system", "content": ""}, *messages]
    for message in messages:
        role, content = message["role"], message.get("content") or ""
        if role == "system":
            content = f"{content}\n{guide}"
        elif role == "tool":
            role, content = "user", f"<tool_response>\n{content}\n</tool_response>"
        for call in message.get("tool_calls") or []:
            function = call["function"]
            body = {"name": function["name"], "arguments": json.loads(function["arguments"])}
            content += f"<tool_call>{json.dumps(body)}</tool_call>"
        converted.append({"role": role, "content": content})
    return converted


def pick_model(listing: list[dict[str, Any]]) -> str | None:
    """Choose a chat model from a ``/models`` response.

    Args:
        listing (list[dict[str, Any]]): The ``data`` array.

    Returns:
        str | None: The ``strong`` alias, else a loaded model, else the first.

    """
    models = [
        item
        for item in listing
        if isinstance(item.get("id"), str) and "embed" not in item["id"].lower()
    ]
    for item in models:
        if item["id"] == "strong":
            return "strong"
    for item in models:
        status = item.get("status")
        if isinstance(status, dict) and status.get("value") == "loaded":
            return item["id"]
    return models[0]["id"] if models else None


def vault_key(env: Mapping[str, str] | None = None) -> str:
    """Fetch ``KARTA_LLM_API_KEY`` from the vault's ``karta`` context, if configured.

    Args:
        env (Mapping[str, str] | None): Environment; defaults to ``os.environ``.

    Returns:
        str: The key, or an empty string when the vault is unavailable.

    """
    source = dict(os.environ if env is None else env)
    stack = Path.home() / "docker" / "stack" / ".env"
    if not (source.get("VAULT_URL") and source.get("VAULT_TOKEN")) and stack.is_file():
        for line in stack.read_text(encoding="utf-8", errors="ignore").splitlines():
            name, _, value = line.removeprefix("export ").partition("=")
            if name.strip() in {"VAULT_URL", "VAULT_TOKEN"} and not source.get(name.strip()):
                source[name.strip()] = value.strip().strip("\"'")
    url, token = source.get("VAULT_URL", ""), source.get("VAULT_TOKEN", "")
    if not url.startswith("https://") or not token:
        return ""
    try:
        response = httpx.get(
            f"{url.rstrip('/')}/secrets/karta/KARTA_LLM_API_KEY",
            headers={"Authorization": f"Bearer {token}"},
            timeout=5.0,
        )
        value = response.json().get("value") if response.status_code == 200 else None
    except (httpx.HTTPError, ValueError, AttributeError):
        return ""
    return value if isinstance(value, str) else ""


class LLMClient:
    """Streams chat completions from one endpoint; safe to share between threads."""

    def __init__(
        self, base_url: str, model: str, api_key: str = "", max_tokens: int | None = None
    ) -> None:
        """Create the client.

        Args:
            base_url (str): OpenAI-compatible base URL.
            model (str): Model id.
            api_key (str): Bearer token for this endpoint only.
            max_tokens (int | None): Optional completion cap.

        """
        self.base_url = base_url
        self.model = model
        self.max_tokens = max_tokens
        self._native: bool | None = None
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        self._http = httpx.Client(headers=headers, timeout=httpx.Timeout(300.0, connect=5.0))

    @classmethod
    def from_settings(cls, settings: Settings) -> LLMClient:
        """Resolve the endpoint, key and model.

        A configured API key is only ever sent to a configured endpoint, never
        to an auto-detected one.

        Args:
            settings (Settings): Runtime settings.

        Returns:
            LLMClient: Ready client.

        Raises:
            KartaError: When no usable endpoint or model is found.

        """
        configured = settings.llm_url
        key = (settings.api_key or vault_key()) if configured else ""
        failures = []
        for url in (configured,) if configured else LOCAL_ENDPOINTS:
            try:
                response = httpx.get(
                    f"{url}/models",
                    headers={"Authorization": f"Bearer {key}"} if key else {},
                    timeout=10.0 if configured else 1.5,
                )
                response.raise_for_status()
                model = settings.model or pick_model(response.json()["data"])
            except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError) as exc:
                if configured and settings.model:
                    return cls(url, settings.model, key, settings.max_tokens)
                failures.append(f"{url}: {type(exc).__name__}")
                continue
            if model:
                return cls(url, model, key, settings.max_tokens)
            failures.append(f"{url}: no models")
        raise KartaError(
            "no_model",
            "No model endpoint is reachable. Start llama.cpp, Ollama or Marg, or set "
            f"KARTA_LLM_URL and KARTA_MODEL. Tried {'; '.join(failures)}",
            503,
        )

    def supports_tools(self) -> bool:
        """Return whether the model actually issues a tool call when asked to.

        Some local chat templates silently drop tool definitions; the model then
        describes edits it never made.

        Returns:
            bool: True when a tool call came back.

        """
        ping = {
            "type": "function",
            "function": {
                "name": "ping",
                "description": "Check the connection.",
                "parameters": {"type": "object", "properties": {}},
            },
        }
        reply = self.chat(
            [{"role": "user", "content": "Call the ping tool now."}],
            [ping],
            lambda _: None,
            time.monotonic() + 180,
            threading.Event(),
        )
        return bool(reply.tool_calls)

    def native_tools(self) -> bool:
        """Return False only when llama.cpp says the chat template cannot take tools."""
        if self._native is None:
            try:
                response = self._http.get(
                    f"{self.base_url.removesuffix('/v1')}/props",
                    params={"model": self.model},
                    timeout=30.0,
                )
                caps = response.json()["chat_template_caps"]
                self._native = caps.get("supports_tools") is not False
            except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError):
                self._native = True
        return self._native

    def close(self) -> None:
        """Close pooled connections."""
        self._http.close()

    def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        on_text: Callable[[str], None],
        deadline: float,
        cancel: threading.Event,
    ) -> Reply:
        """Run one completion, retrying transient failures before any output.

        Args:
            messages (list[dict[str, Any]]): Conversation so far.
            tools (list[dict[str, Any]]): Tool definitions.
            on_text (Callable[[str], None]): Receives text as it streams.
            deadline (float): ``time.monotonic()`` value that aborts the call.
            cancel (threading.Event): Set to abort the call.

        Returns:
            Reply: The assistant turn.

        Raises:
            KartaError: On provider errors, timeout or cancellation.

        """
        body: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "stream": True,
            "stream_options": {"include_usage": True},
        }
        if tools and self.native_tools():
            body["tools"] = tools
        elif tools:
            body["messages"] = prompted_messages(messages, tools)
        if self.max_tokens:
            body["max_tokens"] = self.max_tokens
        names = frozenset(tool["function"]["name"] for tool in tools)
        for attempt in range(3):
            reply = Reply()
            held: list[str] = []
            holding = bool(names)

            def forward(delta: str, held: list[str] = held) -> None:
                nonlocal holding
                if holding:
                    held.append(delta)
                    if looks_like_call("".join(held)):
                        return
                    holding = False
                    delta = "".join(held)
                    held.clear()
                on_text(delta)

            calls: dict[int, ToolCall] = {}
            try:
                remaining = max(deadline - time.monotonic(), 1.0)
                with self._http.stream(
                    "POST",
                    f"{self.base_url}/chat/completions",
                    json=body,
                    timeout=httpx.Timeout(min(remaining, 300.0), connect=5.0),
                ) as response:
                    if response.status_code >= 400:
                        detail = response.read().decode("utf-8", "replace")
                        if response.status_code in RETRY_STATUS and attempt < 2:
                            cancel.wait(2**attempt)
                            continue
                        raise self._http_error(response.status_code, detail)
                    done = False
                    for line in response.iter_lines():
                        if cancel.is_set():
                            raise KartaError("cancelled", "Task was cancelled")
                        if time.monotonic() > deadline:
                            raise KartaError("time_limit", "Execution time limit exceeded")
                        if not line.startswith("data:"):
                            continue
                        data = line[5:].strip()
                        if data == "[DONE]":
                            done = True
                            break
                        done = self._merge(json.loads(data), reply, calls, forward) or done
                    if not done:
                        raise KartaError("llm_error", "Model stream ended early", 502)
            except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
                if attempt < 2:
                    cancel.wait(2**attempt)
                    continue
                raise KartaError("llm_unreachable", "Model endpoint is unreachable", 502) from exc
            except httpx.HTTPError as exc:
                raise KartaError(
                    "llm_error", f"Model request failed: {type(exc).__name__}"
                ) from exc
            except (ValueError, TypeError, AttributeError) as exc:
                raise KartaError("llm_error", "Model endpoint sent an invalid stream", 502) from exc
            reply.tool_calls = [calls[index] for index in sorted(calls)]
            if held:
                candidate = reply.text
                # We asked a prompted model for tags, so an opening tagged call is
                # intentional; whatever it narrates afterwards has not happened.
                if not self.native_tools() and (leading := _LEADING.match(candidate)):
                    candidate = leading.group(1)
                recovered = None if reply.tool_calls else textual_call(candidate, names)
                if recovered:
                    reply.text = ""
                    reply.tool_calls = [recovered]
                else:
                    on_text("".join(held))
            return reply
        raise KartaError("llm_error", "Model endpoint kept failing", 502)

    @staticmethod
    def _http_error(status: int, detail: str) -> KartaError:
        """Classify a provider error response."""
        lowered = detail.lower()
        if status in {400, 413} and ("context" in lowered or "too long" in lowered):
            return ContextOverflowError("context_overflow", "Conversation exceeds the context size")
        return KartaError("llm_error", f"Model returned HTTP {status}: {redact(detail)}", 502)

    @staticmethod
    def _merge(
        chunk: dict[str, Any],
        reply: Reply,
        calls: dict[int, ToolCall],
        on_text: Callable[[str], None],
    ) -> bool:
        """Fold one stream chunk into the reply; return True once the turn finished."""
        if chunk.get("error"):
            raise KartaError("llm_error", redact(json.dumps(chunk["error"])), 502)
        usage = chunk.get("usage")
        if usage:
            reply.input_tokens = int(usage.get("prompt_tokens") or 0)
            reply.output_tokens = int(usage.get("completion_tokens") or 0)
        finished = False
        for choice in chunk.get("choices") or []:
            delta = choice.get("delta") or {}
            text = delta.get("content")
            if text:
                reply.text += text
                on_text(text)
            # Reasoning fields are intentionally ignored and never persisted.
            for part in delta.get("tool_calls") or []:
                function = part.get("function") or {}
                index = part.get("index", len(calls))
                call = calls.setdefault(index, ToolCall(f"call_{index}", "", ""))
                call.id = part.get("id") or call.id
                call.name = function.get("name") or call.name
                arguments = function.get("arguments") or ""
                call.arguments += arguments if isinstance(arguments, str) else json.dumps(arguments)
            if choice.get("finish_reason"):
                reply.finish_reason = choice["finish_reason"]
                finished = True
        return finished
