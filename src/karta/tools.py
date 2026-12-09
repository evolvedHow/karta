"""Tool schemas advertised to the model and their dispatch to the workspace."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from .errors import KartaError
from .workspace import Workspace

WRITE_TOOLS = frozenset({"write_file", "edit_file"})


def _schema(name: str, description: str, required: list[str], **properties: str) -> dict[str, Any]:
    """Build one OpenAI function-tool definition; ``properties`` maps name to type."""
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {
                "type": "object",
                "properties": {key: {"type": kind} for key, kind in properties.items()},
                "required": required,
            },
        },
    }


SCHEMAS: dict[str, dict[str, Any]] = {
    "read_file": _schema(
        "read_file",
        "Read a text file. Use offset (first line, from 1) and limit (line count) for big files.",
        ["path"],
        path="string",
        offset="integer",
        limit="integer",
    ),
    "list_files": _schema("list_files", "List a directory.", ["path"], path="string"),
    "search_files": _schema(
        "search_files",
        "Find a literal, case-sensitive string in files under path.",
        ["query"],
        query="string",
        path="string",
    ),
    "write_file": _schema(
        "write_file",
        "Create or overwrite a file with the full content.",
        ["path", "content"],
        path="string",
        content="string",
    ),
    "edit_file": _schema(
        "edit_file",
        "Replace old_text, which must occur exactly once, with new_text.",
        ["path", "old_text", "new_text"],
        path="string",
        old_text="string",
        new_text="string",
    ),
}


def _text(args: dict[str, Any], key: str, default: str | None = None) -> str:
    """Return a string argument or raise a model-readable error."""
    value = args.get(key, default)
    if not isinstance(value, str):
        raise KartaError("bad_arguments", f"{key} must be a string")
    return value


def _integer(args: dict[str, Any], key: str, default: int | None) -> int | None:
    """Return an integer argument, tolerating numeric strings from small models."""
    value = args.get(key)
    if value is None:
        return default
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise KartaError("bad_arguments", f"{key} must be an integer") from exc


def _edit(workspace: Workspace, args: dict[str, Any]) -> str:
    """Apply an ``edit_file`` call."""
    size = workspace.edit(_text(args, "path"), _text(args, "old_text"), _text(args, "new_text"))
    return f"Edited, now {size} bytes"


def _run(workspace: Workspace, name: str, args: dict[str, Any]) -> str:
    """Execute one tool and describe the outcome."""
    handlers: dict[str, Callable[[], str]] = {
        "read_file": lambda: workspace.read(
            _text(args, "path"), _integer(args, "offset", 1) or 1, _integer(args, "limit", None)
        ),
        "list_files": lambda: "\n".join(workspace.list(_text(args, "path", "."))) or "(empty)",
        "search_files": lambda: (
            "\n".join(workspace.search(_text(args, "query"), _text(args, "path", ".")))
            or "(no matches)"
        ),
        "write_file": lambda: (
            f"Wrote {workspace.write(_text(args, 'path'), _text(args, 'content'))} bytes"
        ),
        "edit_file": lambda: _edit(workspace, args),
    }
    return handlers[name]()


def call_tool(
    workspace: Workspace,
    allowed: frozenset[str],
    name: str,
    args: dict[str, Any] | None,
    limit: int,
) -> tuple[str, bool]:
    """Run a model-requested tool without ever raising.

    Args:
        workspace (Workspace): Confined filesystem.
        allowed (frozenset[str]): Tool names this task may use.
        name (str): Requested tool.
        args (dict[str, Any] | None): Parsed arguments; ``None`` if they were not valid JSON.
        limit (int): Maximum characters returned to the model.

    Returns:
        tuple[str, bool]: Text for the model and whether it is an error.

    """
    if name not in allowed or name not in SCHEMAS:
        return f"Error: unknown or disabled tool {name!r}", True
    if args is None:
        return "Error: tool arguments were not valid JSON (the reply may have been cut off)", True
    try:
        output = _run(workspace, name, args)
    except KartaError as exc:
        return f"Error: {exc.message}", True
    except OSError as exc:
        return f"Error: {exc.strerror or 'filesystem error'}", True
    except (ValueError, RecursionError):
        return "Error: invalid arguments", True
    if len(output) > limit:
        output = output[:limit] + f"\n... truncated {len(output) - limit} characters"
    return output, False
