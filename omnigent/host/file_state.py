"""Where one file named by an absolute host path stands, read once when asked.

A file is present on disk, removed but kept in Git history (with its last
committed content and the commit that removed it), or gone with no record.
Served as the ``file_state`` op of ``host.fs_request``; nothing here runs
in the background.
"""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from omnigent.host.frames import HostFsRequestFrame, HostFsResultFrame

FILE_STATE_OP = "file_state"
# Larger files report their size only; the reader opens them where they live.
FILE_STATE_MAX_BYTES = 1024 * 1024
# Every Git call of one request shares this, below the server's 20 s wait.
_GIT_DEADLINE_S = 12.0
# Only these survive from the host's environment, so no GIT_* variable can
# redirect the repository; the rest keeps Git read-only, local and literal.
_INHERITED = ("PATH", "HOME", "XDG_CONFIG_HOME", "TMPDIR")
_INHERITED_WINDOWS = ("SYSTEMROOT", "COMSPEC", "PATHEXT", "USERPROFILE", "TEMP", "TMP")
_FIXED = {
    "GIT_OPTIONAL_LOCKS": "0",
    "GIT_NO_LAZY_FETCH": "1",
    "GIT_TERMINAL_PROMPT": "0",
    "GIT_ALLOW_PROTOCOL": "",
    "GIT_LITERAL_PATHSPECS": "1",
    "GIT_NO_REPLACE_OBJECTS": "1",
    "LC_ALL": "C",
}
_CONFIGURATION = ("core.fsmonitor=false", "protocol.allow=never", "core.quotePath=false")


class FileStateError(ValueError):
    """The request names no usable absolute path."""


class _Unreadable(OSError):
    """The host could not tell whether the file is there."""


def handle_file_state_request(frame: HostFsRequestFrame) -> HostFsResultFrame:
    """Answer a ``file_state`` fs request.

    :param frame: Request whose ``params`` carry ``path`` and an optional ``content`` flag.
    :returns: An ``ok`` result with :func:`file_state`'s payload, a 400 for a bad path,
        or a 500 when the host cannot read the path.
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
    except _Unreadable as exc:
        return HostFsResultFrame(
            request_id=frame.request_id,
            status="error",
            error_status=500,
            error_code="unreadable",
            error=f"The host can't read this path: {exc.strerror or exc}",
        )
    return HostFsResultFrame(request_id=frame.request_id, status="ok", payload=payload)


def file_state(path: str, *, content: bool) -> dict[str, Any]:
    """Describe a file: one stat, then Git only when it is missing.

    :param path: Absolute or ``~``-prefixed path, e.g. ``"/opt/work/notes.md"``.
    :param content: Also return the file's (or its last committed version's) bytes.
    :returns: ``{"state": "present" | "removed" | "gone", "path": ...}`` plus, for
        ``present``, ``type`` (``"file"``, ``"directory"`` or ``"other"``) and ``bytes``;
        for ``removed``, ``version`` (the commit holding the last content and its
        ``bytes``) and ``removed_by`` (the removing commit on the checked-out branch's
        first-parent history, or ``None`` when only the working copy lost it); for
        ``gone``, ``reason`` (``"no_repository"`` or ``"no_history"``). With ``content``,
        UTF-8 text up to :data:`FILE_STATE_MAX_BYTES` adds ``encoding`` and ``content``;
        other bytes add ``binary: True``, a larger file ``truncated: True``.
    :raises FileStateError: When the path is not absolute, has ``..`` parts or control
        line breaks, or holds a NUL byte.
    :raises _Unreadable: When the stat fails for a reason other than absence.
    """
    if not path or any(char in path for char in "\x00\n\r"):
        raise FileStateError("path must be a non-empty absolute path on one line")
    target = Path(os.path.expanduser(path))
    if not target.is_absolute() or ".." in target.parts:
        raise FileStateError("path must be absolute, without '..' parts")
    try:
        info = target.stat()
    except (FileNotFoundError, NotADirectoryError):
        return _missing(target, content=content)
    except OSError as exc:
        raise _Unreadable(exc.errno, exc.strerror) from exc
    kind = (
        "file"
        if stat.S_ISREG(info.st_mode)
        else "directory"
        if stat.S_ISDIR(info.st_mode)
        else "other"
    )
    result: dict[str, Any] = {
        "state": "present",
        "path": str(target),
        "type": kind,
        "bytes": info.st_size if kind == "file" else None,
    }
    if content and kind == "file":
        oversize = info.st_size > FILE_STATE_MAX_BYTES
        result.update({"truncated": True} if oversize else _content(_read_capped(target)))
    return result


def _read_capped(target: Path) -> bytes | None:
    """Up to the cap plus one byte of a regular file; never blocks on a FIFO."""
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        descriptor = os.open(target, flags | getattr(os, "O_CLOEXEC", 0))
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            return None
        with os.fdopen(descriptor, "rb", closefd=False) as handle:
            return handle.read(FILE_STATE_MAX_BYTES + 1)
    except OSError:
        return None
    finally:
        os.close(descriptor)


def _content(data: bytes | None) -> dict[str, Any]:
    """UTF-8 text as is; anything else is only flagged."""
    if data is None or len(data) > FILE_STATE_MAX_BYTES:
        return {"truncated": True}
    try:
        return {"encoding": "utf-8", "content": data.decode("utf-8")}
    except UnicodeDecodeError:
        return {"binary": True}


def _missing(target: Path, *, content: bool) -> dict[str, Any]:
    """Look the missing file up in the Git history of its nearest existing folder."""
    gone = {"state": "gone", "path": str(target)}
    folder = target.parent
    while not folder.is_dir():
        if folder.parent == folder:
            return {**gone, "reason": "no_repository"}
        folder = folder.parent
    git = _Git()
    top = git(folder, "rev-parse", "--show-toplevel")
    if not top or not top.strip():
        return {**gone, "reason": "no_repository"}
    root = Path(top.decode().strip())
    try:
        relative = (folder.resolve() / target.relative_to(folder)).relative_to(root.resolve())
    except ValueError:
        return {**gone, "reason": "no_repository"}
    name = relative.as_posix()
    # First-parent history: a side branch's deletion shows as the merge that brought it in.
    log = git(
        root,
        "log",
        "-1",
        "--first-parent",
        "--no-show-signature",
        "--format=%H%x1f%P%x1f%ct%x1f%s",
        "--",
        name,
    )
    if not log or not log.strip():
        return {**gone, "reason": "no_history"}
    commit, parents, committed_at, subject = (
        log.decode().strip("\n").split("\x1f", 3) + [""] * 3
    )[:4]
    first_parent = parents.split()[0] if parents.split() else ""
    # The last commit touching it still holds it when only the working copy lost it.
    revisions = [commit, *([first_parent] if first_parent else [])]
    query = "".join(f"{revision}:{name}\n" for revision in revisions).encode()
    blobs = [
        _blob(line)
        for line in (git(root, "cat-file", "--batch-check", stdin=query) or b"").splitlines()
    ]
    blobs += [None] * 2
    removed_by: dict[str, Any] | None = None
    version, blob = commit, blobs[0]
    if blob is None and first_parent:
        version, blob = first_parent, blobs[1]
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
        data = git(root, "cat-file", "blob", object_name) if size <= FILE_STATE_MAX_BYTES else None
        result.update(_content(data))
    return result


def _blob(line: bytes) -> tuple[str, int] | None:
    """``<object> blob <size>`` from ``cat-file --batch-check``, else ``None``."""
    fields = line.split()
    if len(fields) != 3 or fields[1] != b"blob":
        return None
    return fields[0].decode(), _int(fields[2].decode())


class _Git:
    """Read-only Git calls sharing one deadline, in a clean environment."""

    def __init__(self) -> None:
        self._deadline = time.monotonic() + _GIT_DEADLINE_S
        inherited = _INHERITED + (_INHERITED_WINDOWS if sys.platform == "win32" else ())
        self._environment = {
            **{name: os.environ[name] for name in inherited if name in os.environ},
            **_FIXED,
        }
        # Only absolute search entries, so "git" never resolves inside the looked-up folder.
        search = os.pathsep.join(
            entry for entry in os.environ.get("PATH", "").split(os.pathsep) if os.path.isabs(entry)
        )
        self._environment["PATH"] = search
        self._executable = shutil.which("git", path=search)

    def __call__(self, cwd: Path, *args: str, stdin: bytes | None = None) -> bytes | None:
        """Run one command; ``None`` when it fails or the deadline passes."""
        remaining = self._deadline - time.monotonic()
        if remaining <= 0 or self._executable is None:
            return None
        configuration = [part for pair in _CONFIGURATION for part in ("-c", pair)]
        try:
            completed = subprocess.run(
                [self._executable, *configuration, "--no-optional-locks", *args],
                cwd=cwd,
                env=self._environment,
                input=stdin,
                capture_output=True,
                timeout=remaining,
                check=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        return completed.stdout if completed.returncode == 0 else None


def _int(value: str) -> int:
    try:
        return int(value)
    except ValueError:
        return 0
