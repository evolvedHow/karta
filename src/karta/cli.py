"""The ``karta`` command. Heavy imports are deferred so ``--help`` is instant."""

from __future__ import annotations

import argparse
import json
import re
import sys
from typing import Any

from . import __version__

_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")


NO_TOOLS_HINT = (
    "the model never called a tool, so it cannot read or change files. Use a tool-capable "
    "model (for llama.cpp, one whose chat template supports tools): -m MODEL or KARTA_MODEL"
)


def clean(text: str) -> str:
    """Strip terminal control characters from untrusted text.

    Args:
        text (str): Model or file derived text.

    Returns:
        str: Text safe to print.

    """
    return _CONTROL.sub("", text)


def _service() -> Any:
    from .config import load_settings
    from .service import Service

    return Service(load_settings())


def _dump(value: Any) -> None:
    print(clean(json.dumps(value, indent=2, ensure_ascii=False)))


def cmd_run(args: argparse.Namespace) -> int:
    """Run one task in this process, streaming the answer."""
    from .tools import WRITE_TOOLS

    prompt = sys.stdin.read() if args.prompt == "-" else args.prompt
    if not prompt.strip():
        print("karta: the prompt is empty", file=sys.stderr)
        return 2
    service = _service()
    if args.model:
        from dataclasses import replace

        service.settings = replace(service.settings, model=args.model)
    llm = service.llm()  # Fail before creating a task if no model is available.
    project = service.project_for(args.directory)
    task = service.submit(project["id"], prompt, args.profile, read_only=args.read_only, start=True)
    streaming = not args.json
    at_line_start = True
    used_tools = changed = False

    def show(event_type: str, payload: dict[str, Any]) -> None:
        nonlocal at_line_start, used_tools, changed
        used_tools = used_tools or event_type == "tool.started"
        if event_type == "tool.completed" and payload["tool_name"] in WRITE_TOOLS:
            changed = changed or not payload["is_error"]
        if event_type == "message.delta" and streaming:
            text = clean(payload["delta"])
            if text:
                sys.stdout.write(text)
                sys.stdout.flush()
                at_line_start = text.endswith("\n")
        elif event_type == "tool.completed" or event_type == "message.complete":
            if not at_line_start:
                sys.stdout.write("\n")
                sys.stdout.flush()
                at_line_start = True
            if event_type == "tool.completed":
                mark = "✗" if payload["is_error"] else "✓"
                detail = clean(f"{payload['tool_name']} {payload['path']}")
                if payload["is_error"]:
                    detail += clean(f"  ({payload['detail']})")
                print(f"  {mark} {detail}", file=sys.stderr)

    print(f"karta: {llm.model} in {project['workspace_path']}", file=sys.stderr)
    finished = service.execute(task, show)
    if args.json:
        _dump(finished)
    elif finished["status"] == "failed":
        print(f"karta: task failed: {clean(finished['error'] or '')}", file=sys.stderr)
    if not changed and not args.read_only and not args.json:
        print("karta: no files were changed", file=sys.stderr)
        if not used_tools:
            print("karta: no tools were used; `karta doctor` checks support", file=sys.stderr)
    service.close()
    return 0 if finished["status"] == "completed" else 1


def cmd_serve(args: argparse.Namespace) -> int:
    """Run the API and workers on loopback."""
    import logging

    import uvicorn

    from .api import create_app
    from .config import load_settings

    logging.basicConfig(level=logging.INFO)
    settings = load_settings()
    app = create_app(settings, workers=args.workers)
    print(f"karta: http://127.0.0.1:{args.port}/docs  (token: `karta token`)", file=sys.stderr)
    uvicorn.run(app, host="127.0.0.1", port=args.port, timeout_graceful_shutdown=5)
    return 0


def cmd_doctor(_: argparse.Namespace) -> int:
    """Check configuration, storage and the model endpoint."""
    service = _service()
    settings = service.settings
    print(f"karta {__version__}")
    print(f"config   {settings.config_dir}")
    service.store.ping()
    print(f"database {settings.database} ok")
    llm = service.llm()
    print(f"endpoint {llm.base_url}")
    print(f"model    {llm.model}")
    usable = llm.supports_tools()
    mode = "ok" if llm.native_tools() else "ok (prompted; a tool-capable model works better)"
    print(f"tools    {mode if usable else 'NOT SUPPORTED'}")
    if not usable:
        print(f"karta: {NO_TOOLS_HINT}", file=sys.stderr)
    service.close()
    return 0 if usable else 1


def cmd_token(_: argparse.Namespace) -> int:
    """Print the API token."""
    from .config import load_settings

    print(load_settings().api_token())
    return 0


def cmd_project(args: argparse.Namespace) -> int:
    """Add or list projects."""
    service = _service()
    if args.action == "add":
        _dump(service.add_project(args.name, args.path))
    else:
        _dump(service.store.list_projects(service.tenant))
    return 0


def cmd_task(args: argparse.Namespace) -> int:
    """List, show, replay or cancel tasks."""
    from .errors import KartaError

    service = _service()
    store, tenant = service.store, service.tenant
    if args.action == "list":
        for task in store.list_tasks(tenant, 20):
            summary = clean(" ".join(task["prompt"].split()))[:60]
            print(f"{task['id']}  {task['status']:9}  {summary}")
        return 0
    task = store.get_task(tenant, args.task_id)
    if task is None:
        raise KartaError("task_not_found", f"Unknown task: {args.task_id}", 404)
    if args.action == "events":
        _dump(store.events(tenant, args.task_id, limit=100_000))
    elif args.action == "cancel":
        _dump(store.cancel(tenant, args.task_id))
    else:
        _dump(task)
    return 0


def build_parser() -> argparse.ArgumentParser:
    """Return the argument parser."""
    parser = argparse.ArgumentParser(prog="karta", description="kartā (कर्ता) — coding agent")
    parser.add_argument("--version", action="version", version=f"karta {__version__}")
    commands = parser.add_subparsers(dest="command", required=True, metavar="command")

    run = commands.add_parser("run", help="run a task here and stream the answer")
    run.add_argument("prompt", help="what to do ('-' reads stdin)")
    run.add_argument("-C", "--directory", default=".", help="workspace (default: current)")
    run.add_argument("-m", "--model", help="model id (default: auto)")
    run.add_argument("--profile", default="coding")
    run.add_argument("--read-only", action="store_true", help="do not allow file changes")
    run.add_argument("--json", action="store_true", help="print the finished task as JSON")
    run.set_defaults(handler=cmd_run)

    serve = commands.add_parser("serve", help="run the HTTP API and workers on 127.0.0.1")
    serve.add_argument("--port", type=int, default=8100)
    serve.add_argument("--workers", type=int, help="concurrent tasks (default: 2)")
    serve.set_defaults(handler=cmd_serve)

    commands.add_parser("doctor", help="check the setup").set_defaults(handler=cmd_doctor)
    commands.add_parser("token", help="print the API token").set_defaults(handler=cmd_token)

    project = commands.add_parser("project", help="manage projects used by the API")
    actions = project.add_subparsers(dest="action", required=True)
    add = actions.add_parser("add")
    add.add_argument("name")
    add.add_argument("path")
    actions.add_parser("list")
    project.set_defaults(handler=cmd_project)

    task = commands.add_parser("task", help="inspect tasks")
    actions = task.add_subparsers(dest="action", required=True)
    actions.add_parser("list")
    for name in ("show", "events", "cancel"):
        actions.add_parser(name).add_argument("task_id")
    task.set_defaults(handler=cmd_task)
    return parser


def main(argv: list[str] | None = None) -> None:
    """Run the command line."""
    args = build_parser().parse_args(argv)
    from .errors import KartaError

    try:
        code = args.handler(args)
    except KartaError as exc:
        print(f"karta: {clean(exc.message)}", file=sys.stderr)
        code = 1
    except BrokenPipeError:
        code = 1
    except KeyboardInterrupt:
        print("\nkarta: interrupted", file=sys.stderr)
        code = 130
    sys.exit(code)
