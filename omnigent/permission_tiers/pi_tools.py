"""Read Pi-owned registration facts from this launch's protected local bridge."""

from __future__ import annotations

import json
import os
import stat
from collections.abc import Mapping
from pathlib import Path

from omnigent._platform import IS_WINDOWS


def _file_identity(info: os.stat_result, *, path_to_handle: bool = False) -> tuple[int, ...]:
    identity = (info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns)
    # Windows path and handle stats can report different ctimes for the same file.
    return identity if IS_WINDOWS and path_to_handle else (*identity, info.st_ctime_ns)


def _read_file(
    path: Path,
    *,
    require_nofollow: bool = False,
) -> bytes:
    """Read one stable regular file identity without following symlinks on open."""
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    if require_nofollow and not nofollow and not IS_WINDOWS:
        raise ValueError("No-follow file validation is unavailable")
    before = path.lstat()
    if not stat.S_ISREG(before.st_mode):
        raise ValueError("Registration file is not regular")
    resolved = path.resolve(strict=True)
    target_before = resolved.lstat()
    if not stat.S_ISREG(target_before.st_mode):
        raise ValueError("Registration target is not regular")
    fd = os.open(
        path,
        os.O_RDONLY | nofollow | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0),
    )
    try:
        opened = os.fstat(fd)
        if _file_identity(opened, path_to_handle=True) != _file_identity(
            target_before, path_to_handle=True
        ):
            raise ValueError("Registration changed before open")
        chunks = []
        while chunk := os.read(fd, 1024 * 1024):
            chunks.append(chunk)
        if (
            _file_identity(os.fstat(fd)) != _file_identity(opened)
            or _file_identity(path.lstat()) != _file_identity(before)
            or _file_identity(resolved.lstat(), path_to_handle=True)
            != _file_identity(opened, path_to_handle=True)
            or path.resolve(strict=True) != resolved
        ):
            raise ValueError("Registration changed during read")
        return b"".join(chunks)
    finally:
        os.close(fd)


def _object(path: Path, *, require_nofollow: bool = False) -> dict:
    value = json.loads(_read_file(path, require_nofollow=require_nofollow))
    if not isinstance(value, dict):
        raise ValueError("malformed registry")
    return value


def pi_permission_control_path(
    bridge: Path, name: str, expected: Mapping[str, object] | None = None
) -> Path:
    """Keep RPC receipts beside their unique, process-owned extension file."""
    if expected is None:
        expected = _object(bridge / "permission_expected.json")
    if expected.get("harness") == "pi":
        extension = expected.get("extension_path")
        if not isinstance(extension, str) or not extension:
            raise ValueError("missing RPC extension path")
        return Path(f"{extension}.{name}")
    return bridge / name
