"""A file's state by absolute host path: present, removed but in Git, or gone."""

from __future__ import annotations

import os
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
    real = subprocess.run

    def counting(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[object]:
        if "--no-optional-locks" in args:
            calls.append(args[args.index("--no-optional-locks") + 1 :])
        return real(args, **kwargs)

    monkeypatch.setattr(file_state_module.subprocess, "run", counting)
    return calls


def test_present_file_needs_no_git(repo: Path, git_calls: list[list[str]]) -> None:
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
    # Cost per click: toplevel, one log, one batched object lookup and one blob read.
    assert [call[:2] for call in git_calls] == [
        ["rev-parse", "--show-toplevel"],
        ["log", "-1"],
        ["cat-file", "--batch-check"],
        ["cat-file", "blob"],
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

    assert binary["binary"] is True and "content" not in binary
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


def test_non_ascii_name_and_side_branch_removal(repo: Path) -> None:
    """A name Git would quote is matched as is; a merged side-branch deletion names the merge."""
    (repo / "计划.md").write_text("# 计划\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "add 计划")
    kept = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-q", "-b", "side")
    _git(repo, "rm", "-q", "计划.md")
    _git(repo, "commit", "-q", "-m", "drop on side")
    _git(repo, "checkout", "-q", "main")
    (repo / "other.md").write_text("main moves on\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "main work")
    before_merge = _git(repo, "rev-parse", "HEAD")
    _git(repo, "merge", "-q", "--no-edit", "side")
    merge = _git(repo, "rev-parse", "HEAD")

    state = file_state(str(repo / "计划.md"), content=True)

    assert state["state"] == "removed"
    assert state["removed_by"]["commit"] == merge
    assert state["version"]["commit"] == before_merge != kept
    assert state["content"] == "# 计划\n"


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="FIFOs are POSIX-only")
def test_fifo_and_unreadable_paths_never_block(repo: Path) -> None:
    fifo = repo / "pipe"
    os.mkfifo(fifo)
    assert file_state(str(fifo), content=True) == {
        "state": "present",
        "path": str(fifo),
        "type": "other",
        "bytes": None,
    }
    locked = repo / "locked"
    locked.mkdir()
    (locked / "secret.md").write_text("x")
    locked.chmod(0)
    try:
        if os.access(locked, os.X_OK):
            pytest.skip("running with permissions that ignore the mode")
        with pytest.raises(OSError):
            file_state(str(locked / "secret.md"), content=False)
    finally:
        locked.chmod(0o755)


@pytest.mark.parametrize(
    "path", ["", "relative/notes.md", "/opt/work/a\x00b", "/opt/work/../etc/notes", "/opt/a\nb"]
)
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


def test_large_present_file_is_not_read(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(file_state_module, "FILE_STATE_MAX_BYTES", 4)
    with monkeypatch.context() as guard:
        guard.setattr(file_state_module.os, "open", lambda *_a, **_k: pytest.fail("read"))
        assert file_state(str(repo / "notes" / "plan.md"), content=True)["truncated"] is True
