"""Read project skill files without following paths changed after validation."""

from __future__ import annotations

import os
import stat
from pathlib import Path


def read_scoped_skill_text(resolved: Path, allowed_roots: tuple[Path, ...]) -> str:
    """Read a pre-resolved regular file, enforcing its scope at open time."""
    if not resolved.is_absolute() or not any(
        resolved.is_relative_to(root) for root in allowed_roots
    ):
        raise PermissionError("Skill file is outside its allowed roots")

    if os.name == "nt":
        from omnigent.inner.acp_executor import (
            _normalize_windows_kernel_path,
            _windows_final_handle_path,
        )

        fd = os.open(resolved, os.O_RDONLY | os.O_BINARY)
        if _windows_final_handle_path(fd) != _normalize_windows_kernel_path(str(resolved)):
            os.close(fd)
            raise PermissionError("Skill file changed while opening it")
    else:
        from omnigent.runner.environment_filesystem import _open_directory_beneath

        # Start at the filesystem anchor so replacing the allowed root itself
        # with a symlink cannot turn a checked path into an out-of-scope open.
        parent_fd = _open_directory_beneath(
            Path(resolved.anchor), resolved.parts[1:-1], follow_root=False
        )
        try:
            fd = os.open(
                resolved.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent_fd
            )
        finally:
            os.close(parent_fd)

    with os.fdopen(fd, encoding="utf-8") as opened:
        if not stat.S_ISREG(os.fstat(opened.fileno()).st_mode):
            raise OSError("Skill file is not a regular file")
        return opened.read()
