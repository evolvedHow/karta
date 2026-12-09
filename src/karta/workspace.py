"""Confined filesystem access: the only way the agent touches a disk.

Paths are resolved, checked against the workspace root and then opened one
component at a time with ``O_NOFOLLOW``, so a symlink swapped in after the
check cannot redirect an operation outside the workspace.
"""

from __future__ import annotations

import fnmatch
import os
import secrets
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from .errors import KartaError

MAX_FILE_BYTES = 2 * 1024 * 1024
MAX_ENTRIES = 500
MAX_MATCHES = 100
MAX_SCANNED_FILES = 5000

# Writing into these yields code execution (git hooks) or exposes credentials.
BLOCKED_DIRS = frozenset({".git", ".ssh", ".aws", ".gnupg", ".azure", ".kube"})
SECRET_FILES = (
    ".env",
    ".env.*",
    "*.pem",
    "*.key",
    "*.p12",
    "*.pfx",
    "id_rsa*",
    "id_ed25519*",
    "id_ecdsa*",
    ".netrc",
    ".npmrc",
    ".pypirc",
    ".git-credentials",
    "*.secrets.csv",
    "credentials.json",
)
PUBLIC_FILES = (".env.example", ".env.sample", ".env.template")
# Skipped by search because they are large and rarely what was meant.
NOISY_DIRS = frozenset(
    {"node_modules", ".venv", "venv", "__pycache__", "dist", "build", "target", ".cache"}
)


def is_blocked(parts: tuple[str, ...]) -> bool:
    """Return whether a workspace-relative path is off limits to the agent.

    Args:
        parts (tuple[str, ...]): Path components.

    Returns:
        bool: True for VCS internals and credential files.

    """
    lowered = [part.lower() for part in parts]
    if any(part in BLOCKED_DIRS for part in lowered):
        return True
    if not lowered or lowered[-1] in PUBLIC_FILES:
        return False
    return any(fnmatch.fnmatchcase(lowered[-1], pattern) for pattern in SECRET_FILES)


def check_workspace(
    path: str | Path,
    allowed_roots: tuple[Path, ...] = (),
    protected: tuple[Path, ...] = (),
) -> Path:
    """Validate a directory before the agent is allowed to work in it.

    Args:
        path (str | Path): Candidate workspace directory.
        allowed_roots (tuple[Path, ...]): Optional allow-list of parent directories.
        protected (tuple[Path, ...]): Directories the workspace must not overlap.

    Returns:
        Path: The resolved directory.

    Raises:
        KartaError: When the directory is missing or too broad to be safe.

    """
    try:
        root = Path(path).expanduser().resolve(strict=True)
    except (OSError, RuntimeError, ValueError) as exc:
        raise KartaError("workspace_not_found", f"Workspace does not exist: {path}") from exc
    if not root.is_dir():
        raise KartaError("workspace_not_found", f"Workspace is not a directory: {root}")
    home = Path.home().resolve()
    if root == home or root in home.parents:
        raise KartaError(
            "workspace_unsafe", f"Refusing to use {root}: pick a project directory, not your home"
        )
    if root.parent == home and root.name.startswith("."):
        # ~/.config, ~/.local and friends hold tokens for other tools.
        raise KartaError("workspace_unsafe", f"Refusing to use a hidden home folder: {root}")
    if any(part.lower() in BLOCKED_DIRS for part in root.parts):
        raise KartaError("workspace_unsafe", f"Refusing to use a protected directory: {root}")
    for guarded in (item.resolve() for item in protected):
        if root == guarded or root in guarded.parents or guarded in root.parents:
            raise KartaError("workspace_unsafe", f"Workspace overlaps karta's own files: {root}")
    if allowed_roots and not any(root == item or item in root.parents for item in allowed_roots):
        raise KartaError("workspace_forbidden", f"Workspace is outside the allowed roots: {root}")
    return root


class Workspace:
    """File operations confined to one directory."""

    def __init__(self, root: Path) -> None:
        """Bind to a workspace.

        Args:
            root (Path): Directory already accepted by :func:`check_workspace`.

        """
        self.root = root.resolve()

    def _locate(self, relative: str) -> tuple[str, ...]:
        """Resolve ``relative`` to safe components below the root."""
        if "\0" in relative:
            raise KartaError("bad_path", "path contains a null byte")
        if os.path.isabs(relative):
            raise KartaError("bad_path", "absolute paths are not allowed")
        try:
            target = (self.root / (relative or ".")).resolve()
        except (OSError, RuntimeError) as exc:
            raise KartaError("bad_path", "path cannot be resolved") from exc
        if target != self.root and self.root not in target.parents:
            raise KartaError("bad_path", "path escapes the workspace")
        parts = target.relative_to(self.root).parts
        if is_blocked(parts) or is_blocked(Path(relative).parts):
            raise KartaError("path_blocked", "access to this path is not allowed")
        return parts

    @contextmanager
    def _directory(self, parts: tuple[str, ...], create: bool = False) -> Iterator[int]:
        """Yield a descriptor for a directory, refusing to traverse symlinks."""
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        descriptor = os.open(self.root, flags)
        try:
            for part in parts:
                if create:
                    try:
                        os.mkdir(part, dir_fd=descriptor)
                    except FileExistsError:
                        pass
                child = os.open(part, flags, dir_fd=descriptor)
                os.close(descriptor)
                descriptor = child
            yield descriptor
        finally:
            os.close(descriptor)

    def _read_bytes(self, parts: tuple[str, ...]) -> bytes:
        """Read a bounded regular file."""
        if not parts:
            raise KartaError("not_a_file", "path is a directory")
        with self._directory(parts[:-1]) as parent:
            # O_NONBLOCK keeps a FIFO from hanging the worker.
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            descriptor = os.open(parts[-1], flags, dir_fd=parent)
            with os.fdopen(descriptor, "rb") as handle:
                info = os.fstat(handle.fileno())
                if not stat.S_ISREG(info.st_mode):
                    raise KartaError("not_a_file", "path is not a regular file")
                if info.st_size > MAX_FILE_BYTES:
                    raise KartaError("file_too_large", "file is larger than 2 MiB")
                return handle.read(MAX_FILE_BYTES)

    def _text(self, parts: tuple[str, ...]) -> str:
        """Read a UTF-8 text file."""
        data = self._read_bytes(parts)
        if b"\0" in data:
            raise KartaError("binary_file", "file is binary")
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise KartaError("binary_file", "file is not UTF-8 text") from exc

    def read(self, path: str, offset: int = 1, limit: int | None = None) -> str:
        """Return file text, optionally a window of lines.

        Args:
            path (str): Workspace-relative file path.
            offset (int): First line to return, starting at 1.
            limit (int | None): Maximum number of lines.

        Returns:
            str: The requested text.

        """
        text = self._text(self._locate(path))
        if offset <= 1 and limit is None:
            return text
        lines = text.splitlines(keepends=True)
        start = max(offset, 1) - 1
        return "".join(lines[start : None if limit is None else start + max(limit, 0)])

    def write(self, path: str, content: str) -> int:
        """Atomically create or replace a text file.

        Args:
            path (str): Workspace-relative file path.
            content (str): New file contents.

        Returns:
            int: Bytes written.

        """
        parts = self._locate(path)
        if not parts:
            raise KartaError("not_a_file", "path is a directory")
        data = content.encode("utf-8")
        if len(data) > MAX_FILE_BYTES:
            raise KartaError("file_too_large", "content is larger than 2 MiB")
        with self._directory(parts[:-1], create=True) as parent:
            name = parts[-1]
            mode = None
            try:
                info = os.stat(name, dir_fd=parent, follow_symlinks=False)
                if not stat.S_ISREG(info.st_mode):
                    raise KartaError("not_a_file", "path is not a regular file")
                mode = stat.S_IMODE(info.st_mode)
            except FileNotFoundError:
                pass
            temporary = f".karta-{secrets.token_hex(8)}.tmp"
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
            descriptor = os.open(temporary, flags, 0o666, dir_fd=parent)
            try:
                with os.fdopen(descriptor, "wb") as handle:
                    handle.write(data)
                    if mode is not None:
                        os.fchmod(handle.fileno(), mode)
                os.replace(temporary, name, src_dir_fd=parent, dst_dir_fd=parent)
            except BaseException:
                try:
                    os.unlink(temporary, dir_fd=parent)
                except FileNotFoundError:
                    pass
                raise
        return len(data)

    def edit(self, path: str, old: str, new: str) -> int:
        """Replace exactly one occurrence of ``old`` with ``new``.

        Args:
            path (str): Workspace-relative file path.
            old (str): Text that must appear exactly once.
            new (str): Replacement text.

        Returns:
            int: Bytes written.

        """
        text = self._text(self._locate(path))
        count = text.count(old) if old else 0
        if count != 1:
            raise KartaError(
                "edit_mismatch",
                f"old_text matched {count} times, need exactly 1. "
                "Call read_file and copy the text to replace exactly.",
            )
        return self.write(path, text.replace(old, new, 1))

    def list(self, path: str = ".") -> list[str]:
        """List a directory as ``dir name`` / ``file name`` lines.

        Args:
            path (str): Workspace-relative directory.

        Returns:
            list[str]: Sorted entries, truncated at ``MAX_ENTRIES``.

        """
        with self._directory(self._locate(path)) as descriptor:
            with os.scandir(descriptor) as entries:
                rows = sorted(
                    f"{'dir' if entry.is_dir(follow_symlinks=False) else 'file'} {entry.name}"
                    for entry in entries
                )
        if len(rows) > MAX_ENTRIES:
            rows = rows[:MAX_ENTRIES] + [f"... {len(rows) - MAX_ENTRIES} more entries"]
        return rows

    def search(self, query: str, path: str = ".") -> list[str]:
        """Find a literal string in text files below ``path``.

        Args:
            query (str): Case-sensitive substring.
            path (str): Workspace-relative directory or file.

        Returns:
            list[str]: ``file:line: text`` matches.

        """
        if not query:
            raise KartaError("bad_query", "query must not be empty")
        start = self.root.joinpath(*self._locate(path))
        matches: list[str] = []
        scanned = 0
        walk = [(str(start.parent), [], [start.name])] if start.is_file() else os.walk(start)
        for directory, folders, files in walk:
            folders[:] = sorted(f for f in folders if f.lower() not in NOISY_DIRS | BLOCKED_DIRS)
            for name in sorted(files):
                scanned += 1
                if scanned > MAX_SCANNED_FILES:
                    return matches + ["... search stopped: too many files"]
                relative = os.path.relpath(os.path.join(directory, name), self.root)
                try:
                    text = self._text(self._locate(relative))
                except (KartaError, OSError):
                    continue
                for number, line in enumerate(text.splitlines(), start=1):
                    if query in line:
                        matches.append(f"{relative}:{number}: {line.strip()[:200]}")
                        if len(matches) >= MAX_MATCHES:
                            return matches + ["... more matches not shown"]
        return matches
