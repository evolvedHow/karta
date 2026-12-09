"""Security tests for the filesystem boundary: release blockers."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from karta.errors import KartaError
from karta.tools import call_tool
from karta.workspace import Workspace, check_workspace

ALL = frozenset({"read_file", "write_file", "edit_file", "list_files", "search_files"})


@pytest.mark.parametrize("path", ["../outside", "/etc/passwd", "a/../../outside", "a\0b"])
def test_traversal_is_rejected(repo: Path, path: str) -> None:
    """Relative, absolute and null-byte escapes fail."""
    with pytest.raises(KartaError):
        Workspace(repo).write(path, "x")


def test_symlinks_cannot_leave_the_workspace(repo: Path, tmp_path: Path) -> None:
    """File and directory links pointing outside are refused."""
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("secret", encoding="utf-8")
    (repo / "dirlink").symlink_to(outside)
    (repo / "filelink").symlink_to(outside / "secret.txt")
    space = Workspace(repo)
    for path in ("dirlink/secret.txt", "filelink"):
        with pytest.raises(KartaError, match="escapes"):
            space.read(path)
        with pytest.raises(KartaError, match="escapes"):
            space.write(path, "owned")
    assert (outside / "secret.txt").read_text(encoding="utf-8") == "secret"
    assert space.search("secret") == []


def test_internal_symlinks_work(repo: Path) -> None:
    """Links that stay inside the workspace are followed."""
    (repo / "alias.md").symlink_to("README.md")
    Workspace(repo).write("alias.md", "changed")
    assert (repo / "README.md").read_text(encoding="utf-8") == "changed"
    assert (repo / "alias.md").is_symlink()


@pytest.mark.parametrize(
    "path", [".git/hooks/pre-commit", ".GIT/config", ".env", "sub/.env.local", "certs/server.key"]
)
def test_vcs_internals_and_secrets_are_blocked(repo: Path, path: str) -> None:
    """The agent can neither plant hooks nor read credentials."""
    space = Workspace(repo)
    with pytest.raises(KartaError, match="not allowed"):
        space.write(path, "x")
    with pytest.raises(KartaError, match="not allowed"):
        space.read(path)


def test_blocked_through_a_symlink(repo: Path) -> None:
    """A link cannot smuggle access to a blocked file."""
    (repo / ".env").write_text("TOKEN=abc", encoding="utf-8")
    (repo / "notes.txt").symlink_to(".env")
    with pytest.raises(KartaError, match="not allowed"):
        Workspace(repo).read("notes.txt")
    assert Workspace(repo).search("TOKEN") == []


def test_special_and_binary_files_are_refused(repo: Path) -> None:
    """A FIFO must not hang the worker and binaries are not decoded."""
    os.mkfifo(repo / "pipe")
    (repo / "blob").write_bytes(b"\0\1")
    for name in ("pipe", "blob"):
        output, failed = call_tool(Workspace(repo), ALL, "read_file", {"path": name}, 100)
        assert failed, output


def test_write_edit_search_and_truncate(repo: Path) -> None:
    """The happy paths, preserving the executable bit."""
    space = Workspace(repo)
    space.write("bin/run.sh", "echo one\n")
    (repo / "bin/run.sh").chmod(0o755)
    space.edit("bin/run.sh", "one", "two")
    assert space.read("bin/run.sh") == "echo two\n"
    assert os.access(repo / "bin/run.sh", os.X_OK)
    assert space.search("two") == ["bin/run.sh:1: echo two"]
    assert space.read("bin/run.sh", offset=2) == ""
    assert "dir bin" in space.list()
    output, failed = call_tool(space, ALL, "read_file", {"path": "bin/run.sh"}, 4)
    assert not failed and output.startswith("echo\n... truncated")
    with pytest.raises(KartaError, match="need exactly 1"):
        space.edit("bin/run.sh", "o", "0")


def test_hidden_home_folders_are_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A folder such as ~/.config is full of other tools' tokens."""
    (tmp_path / ".config" / "nvim").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(tmp_path))
    with pytest.raises(KartaError, match="hidden home"):
        check_workspace(tmp_path / ".config")
    assert check_workspace(tmp_path / ".config" / "nvim")


def test_dangerous_workspaces_are_refused(tmp_path: Path, repo: Path) -> None:
    """The root, home and karta's own directories are not workspaces."""
    for path in ("/", str(Path.home()), str(Path.home().parent), str(tmp_path / "missing")):
        with pytest.raises(KartaError):
            check_workspace(path)
    with pytest.raises(KartaError, match="overlaps"):
        check_workspace(tmp_path, protected=(tmp_path / "config",))
    with pytest.raises(KartaError, match="allowed roots"):
        check_workspace(repo, allowed_roots=(tmp_path / "elsewhere",))
    assert check_workspace(repo, allowed_roots=(tmp_path,)) == repo.resolve()
