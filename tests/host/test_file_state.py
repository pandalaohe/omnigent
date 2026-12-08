"""A file's state by absolute host path: present, removed but in Git, or gone."""

from __future__ import annotations

import base64
import subprocess
from pathlib import Path

import pytest

from omnigent.host import file_state as file_state_module
from omnigent.host.connect import HostProcess
from omnigent.host.file_state import FILE_STATE_MAX_BYTES, FileStateError, file_state
from omnigent.host.frames import HostFsRequestFrame
from omnigent.host.identity import HostIdentity


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=Test", "-c", "user.email=test@example.com", *args],
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "work"
    (root / "notes").mkdir(parents=True)
    _git(root, "init", "-q", "-b", "main")
    (root / "notes" / "plan.md").write_text("# plan v1\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "add plan")
    (root / "notes" / "plan.md").write_text("# plan v2\n")
    _git(root, "commit", "-q", "-am", "revise plan")
    return root


@pytest.fixture
def git_calls(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    calls: list[list[str]] = []
    real = file_state_module.run_git

    def counting(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[object]:
        calls.append(list(args[1:]))
        return real(args, **kwargs)

    monkeypatch.setattr(file_state_module, "run_git", counting)
    return calls


def test_present_file_is_one_stat_and_no_git(repo: Path, git_calls: list[list[str]]) -> None:
    path = repo / "notes" / "plan.md"
    assert file_state(str(path), content=False) == {
        "state": "present",
        "path": str(path),
        "type": "file",
        "bytes": len("# plan v2\n"),
    }
    read = file_state(str(path), content=True)
    assert (read["encoding"], read["content"]) == ("utf-8", "# plan v2\n")
    assert git_calls == []


def test_file_removed_by_a_commit_reads_its_last_version(
    repo: Path, git_calls: list[list[str]]
) -> None:
    revised = _git(repo, "rev-parse", "HEAD")
    _git(repo, "rm", "-q", "notes/plan.md")
    _git(repo, "commit", "-q", "-m", "clean up plan")
    removing = _git(repo, "rev-parse", "HEAD")
    path = repo / "notes" / "plan.md"

    state = file_state(str(path), content=True)

    assert state["state"] == "removed"
    assert state["version"] == {"commit": revised, "bytes": len("# plan v2\n")}
    assert state["removed_by"]["commit"] == removing
    assert state["removed_by"]["subject"] == "clean up plan"
    assert state["removed_by"]["time"] > 0
    assert (state["encoding"], state["content"]) == ("utf-8", "# plan v2\n")
    # Cost per click: toplevel, one log, at most two tree reads and one blob read.
    assert [call[0] for call in git_calls] == [
        "rev-parse",
        "log",
        "ls-tree",
        "ls-tree",
        "cat-file",
    ]


def test_file_removed_only_from_the_working_copy_reads_the_last_commit(repo: Path) -> None:
    head = _git(repo, "rev-parse", "HEAD")
    (repo / "notes" / "plan.md").unlink()

    state = file_state(str(repo / "notes" / "plan.md"), content=False)

    assert state["state"] == "removed"
    assert state["version"]["commit"] == head
    assert state["removed_by"] is None
    assert "content" not in state


def test_removed_folder_still_finds_the_repository(repo: Path) -> None:
    _git(repo, "rm", "-q", "-r", "notes")
    _git(repo, "commit", "-q", "-m", "drop notes")

    state = file_state(str(repo / "notes" / "plan.md"), content=True)

    assert state["state"] == "removed"
    assert state["content"] == "# plan v2\n"


def test_never_committed_or_outside_git_is_gone(repo: Path, tmp_path: Path) -> None:
    assert file_state(str(repo / "notes" / "draft.md"), content=True) == {
        "state": "gone",
        "path": str(repo / "notes" / "draft.md"),
        "reason": "no_history",
    }
    outside = tmp_path / "loose" / "note.md"
    (tmp_path / "loose").mkdir()
    assert file_state(str(outside), content=False)["reason"] == "no_repository"


def test_binary_and_oversize_versions(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (repo / "image.bin").write_bytes(b"\x89PNG\x00\xff")
    (repo / "big.txt").write_text("x" * 64)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "add files")
    (repo / "image.bin").unlink()
    (repo / "big.txt").unlink()
    monkeypatch.setattr(file_state_module, "FILE_STATE_MAX_BYTES", 32)

    binary = file_state(str(repo / "image.bin"), content=True)
    big = file_state(str(repo / "big.txt"), content=True)

    assert binary["encoding"] == "base64"
    assert base64.b64decode(binary["content"]) == b"\x89PNG\x00\xff"
    assert big["truncated"] is True and "content" not in big
    assert big["version"]["bytes"] == 64
    assert FILE_STATE_MAX_BYTES == 1024 * 1024


def test_directory_is_present_without_content(repo: Path) -> None:
    assert file_state(str(repo / "notes"), content=True) == {
        "state": "present",
        "path": str(repo / "notes"),
        "type": "directory",
        "bytes": None,
    }


@pytest.mark.parametrize("path", ["", "relative/notes.md", "/opt/work/a\x00b"])
def test_rejects_paths_that_are_not_absolute(path: str) -> None:
    with pytest.raises(FileStateError):
        file_state(path, content=False)


def test_host_serves_file_state_without_a_workspace(repo: Path) -> None:
    """The fs_request op answers by path; its workspace is just the host's home."""
    host = HostProcess(
        identity=HostIdentity(host_id="host_file_state", name="test-laptop"),
        server_url="http://localhost:8000",
    )
    _git(repo, "rm", "-q", "-r", "notes")
    _git(repo, "commit", "-q", "-m", "drop notes")

    def ask(path: str) -> object:
        return host._handle_fs_request(
            HostFsRequestFrame(
                request_id="file-state",
                op="file_state",
                workspace="~",
                session_id="",
                params={"path": path, "content": True},
            )
        )

    removed = ask(str(repo / "notes" / "plan.md"))
    invalid = ask("notes/plan.md")

    assert removed.status == "ok", removed
    assert removed.payload["state"] == "removed"
    assert removed.payload["content"] == "# plan v2\n"
    assert (invalid.status, invalid.error_status, invalid.error_code) == (
        "error",
        400,
        "invalid_path",
    )
