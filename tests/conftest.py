"""Shared fixtures: a scripted OpenAI-compatible server and isolated settings."""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from karta.config import Settings, load_settings
from karta.llm import LLMClient
from karta.service import Service


def text_reply(text: str) -> list[dict[str, Any]]:
    """Return stream chunks for a final answer."""
    return [
        {"choices": [{"delta": {"content": text[:3]}}]},
        {"choices": [{"delta": {"content": text[3:]}, "finish_reason": "stop"}]},
        {"choices": [], "usage": {"prompt_tokens": 10, "completion_tokens": 5}},
    ]


def tool_reply(name: str, arguments: dict[str, Any] | str) -> list[dict[str, Any]]:
    """Return stream chunks for one tool call, with arguments split in two."""
    raw = arguments if isinstance(arguments, str) else json.dumps(arguments)
    first = {"index": 0, "id": "c1", "function": {"name": name, "arguments": raw[:5]}}
    rest = {"index": 0, "function": {"arguments": raw[5:]}}
    return [
        {"choices": [{"delta": {"tool_calls": [first]}}]},
        {"choices": [{"delta": {"tool_calls": [rest]}, "finish_reason": "tool_calls"}]},
    ]


class FakeModel:
    """HTTP server that plays back queued replies and records requests."""

    def __init__(self) -> None:
        """Start listening on a free loopback port."""
        self.replies: list[Any] = []
        self.requests: list[dict[str, Any]] = []
        model = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: object) -> None:
                pass

            def _send(self, status: int, body: bytes) -> None:
                self.send_response(status)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:  # noqa: N802
                self._send(200, json.dumps({"data": [{"id": "fake-model"}]}).encode())

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers["Content-Length"])
                model.requests.append(json.loads(self.rfile.read(length)))
                reply = model.replies.pop(0) if model.replies else text_reply("done")
                if isinstance(reply, tuple):
                    self._send(reply[0], reply[1].encode())
                    return
                frames = "".join(f"data: {json.dumps(chunk)}\n\n" for chunk in reply)
                self._send(200, (frames + "data: [DONE]\n\n").encode())

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/v1"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        """Stop the server."""
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture()
def model() -> Iterator[FakeModel]:
    """Yield a scripted model server."""
    fake = FakeModel()
    yield fake
    fake.close()


@pytest.fixture()
def env(tmp_path: Path, model: FakeModel, monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    """Return an isolated environment, also applied to the process."""
    values = {
        "KARTA_CONFIG_DIR": str(tmp_path / "config"),
        "KARTA_DATA_DIR": str(tmp_path / "data"),
        "KARTA_LLM_URL": model.url,
        "KARTA_MODEL": "fake-model",
        "KARTA_API_TOKEN": "test-token",
        "KARTA_LLM_API_KEY": "model-key",
    }
    for name, value in values.items():
        monkeypatch.setenv(name, value)
    return values


@pytest.fixture()
def settings(env: dict[str, str]) -> Settings:
    """Return settings for the isolated environment."""
    return load_settings(env)


@pytest.fixture()
def service(settings: Settings) -> Iterator[Service]:
    """Yield a service wired to the fake model."""
    created = Service(settings, LLMClient(settings.llm_url or "", "fake-model"))
    yield created
    created.close()


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    """Create a small workspace."""
    directory = tmp_path / "repo"
    directory.mkdir()
    (directory / "README.md").write_text("initial\n", encoding="utf-8")
    return directory
