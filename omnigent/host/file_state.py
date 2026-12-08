"""Where one file named by an absolute host path stands, read once when asked.

A file is present on disk, removed but kept in Git history (with its last
committed content and the commit that removed it), or gone with no record.
Served as the ``file_state`` op of ``host.fs_request``; nothing here runs
in the background.
"""

from __future__ import annotations

import base64
import os
import subprocess
from pathlib import Path
from typing import Any

from omnigent.git_commands import run_git
from omnigent.host.frames import HostFsRequestFrame, HostFsResultFrame

FILE_STATE_OP = "file_state"
# Larger files report their size only; the reader opens them where they live.
FILE_STATE_MAX_BYTES = 1024 * 1024
_GIT_TIMEOUT_S = 10.0
_GIT_ENV = {"GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never", "GIT_OPTIONAL_LOCKS": "0"}


class FileStateError(ValueError):
    """The request names no absolute path."""


def handle_file_state_request(frame: HostFsRequestFrame) -> HostFsResultFrame:
    """Answer a ``file_state`` fs request.

    :param frame: Request whose ``params`` carry ``path`` and an optional ``content`` flag.
    :returns: An ``ok`` result with :func:`file_state`'s payload, or a 400 for a bad path.
    """
    params = frame.params or {}
    try:
        payload = file_state(str(params.get("path") or ""), content=bool(params.get("content")))
    except FileStateError as exc:
        return HostFsResultFrame(
            request_id=frame.request_id,
            status="error",
            error_status=400,
            error_code="invalid_path",
            error=str(exc),
        )
    return HostFsResultFrame(request_id=frame.request_id, status="ok", payload=payload)


def file_state(path: str, *, content: bool) -> dict[str, Any]:
    """Describe a file: one stat, then Git only when it is missing.

    :param path: Absolute or ``~``-prefixed path, e.g. ``"/opt/work/notes.md"``.
    :param content: Also return the file's (or its last committed version's) bytes.
    :returns: ``{"state": "present" | "removed" | "gone", "path": ...}`` plus, for
        ``present``, ``type`` and ``bytes``; for ``removed``, ``version`` (the commit
        holding the last content and its ``bytes``) and ``removed_by`` (the removing
        commit, or ``None`` when only the working copy lost it); for ``gone``, ``reason``
        (``"no_repository"`` or ``"no_history"``). With ``content``, a file under
        :data:`FILE_STATE_MAX_BYTES` adds ``encoding`` and ``content``; a larger one
        adds ``truncated: True``.
    :raises FileStateError: When the path is not absolute or holds a NUL byte.
    """
    if not path or "\x00" in path:
        raise FileStateError("path must be a non-empty absolute path")
    target = Path(os.path.expanduser(path))
    if not target.is_absolute():
        raise FileStateError("path must be absolute")
    target = Path(os.path.normpath(target))
    try:
        info = target.stat()
    except FileNotFoundError:
        return _missing(target, content=content)
    except OSError:
        info = None
    if info is None or not target.is_file():
        kind = "directory" if info is not None and target.is_dir() else "other"
        return {"state": "present", "path": str(target), "type": kind, "bytes": None}
    result: dict[str, Any] = {
        "state": "present",
        "path": str(target),
        "type": "file",
        "bytes": info.st_size,
    }
    if content:
        if info.st_size > FILE_STATE_MAX_BYTES:
            result["truncated"] = True
        else:
            try:
                result.update(_encoded(target.read_bytes()))
            except OSError:
                result["truncated"] = True
    return result


def _missing(target: Path, *, content: bool) -> dict[str, Any]:
    """Look the missing file up in the Git history of its nearest existing folder."""
    gone = {"state": "gone", "path": str(target)}
    folder = target.parent
    while not folder.is_dir():
        if folder.parent == folder:
            return {**gone, "reason": "no_repository"}
        folder = folder.parent
    top = _git(folder, "rev-parse", "--show-toplevel")
    if top is None or not top.strip():
        return {**gone, "reason": "no_repository"}
    root = Path(top.strip())
    try:
        relative = (folder.resolve() / target.relative_to(folder)).relative_to(root.resolve())
    except ValueError:
        return {**gone, "reason": "no_repository"}
    name = relative.as_posix()
    log = _git(root, "log", "-1", "--format=%H%x1f%P%x1f%ct%x1f%s", "--", f":(literal){name}")
    if not log or not log.strip():
        return {**gone, "reason": "no_history"}
    commit, parents, committed_at, subject = (log.strip("\n").split("\x1f", 3) + [""] * 3)[:4]
    # The last commit touching it still holds it when only the working copy lost it.
    removed_by: dict[str, Any] | None = None
    version, blob = commit, _blob(root, commit, name)
    if blob is None and parents.split():
        version, blob = parents.split()[0], _blob(root, parents.split()[0], name)
        removed_by = {"commit": commit, "subject": subject, "time": _int(committed_at)}
    if blob is None:
        return {**gone, "reason": "no_history"}
    object_name, size = blob
    result: dict[str, Any] = {
        "state": "removed",
        "path": str(target),
        "version": {"commit": version, "bytes": size},
        "removed_by": removed_by,
    }
    if content:
        data = None
        if size <= FILE_STATE_MAX_BYTES:
            data = _git(root, "cat-file", "blob", object_name, text=False)
        if isinstance(data, bytes):
            result.update(_encoded(data))
        else:
            result["truncated"] = True
    return result


def _blob(root: Path, revision: str, name: str) -> tuple[str, int] | None:
    """The blob ``name`` names at ``revision`` and its size, or ``None``."""
    listing = _git(root, "ls-tree", "-l", "--full-tree", revision, "--", name)
    if not listing:
        return None
    meta, _, listed = listing.rstrip("\n").partition("\t")
    fields = meta.split()
    if listed != name or len(fields) != 4 or fields[1] != "blob":
        return None
    return fields[2], _int(fields[3])


def _git(cwd: Path, *args: str, text: bool = True) -> Any:
    """Run one read-only Git command; ``None`` when it fails or times out."""
    try:
        completed = run_git(
            ["git", *args],
            cwd=cwd,
            env={**os.environ, **_GIT_ENV},
            capture_output=True,
            text=text,
            timeout=_GIT_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return completed.stdout if completed.returncode == 0 else None


def _encoded(data: bytes) -> dict[str, str]:
    """UTF-8 text as is, anything else as base64."""
    try:
        return {"encoding": "utf-8", "content": data.decode("utf-8")}
    except UnicodeDecodeError:
        return {"encoding": "base64", "content": base64.b64encode(data).decode("ascii")}


def _int(value: str) -> int:
    try:
        return int(value)
    except ValueError:
        return 0
