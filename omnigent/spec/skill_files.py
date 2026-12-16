"""Read project skill files without following paths changed after validation."""

from __future__ import annotations

import os
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from struct import Struct

_WINDOWS_DIRECTORY_ENTRY = Struct("<II6qIII")


def read_scoped_skill_text(resolved: Path, allowed_roots: tuple[Path, ...]) -> str:
    """Read a pre-resolved regular file, enforcing its scope at open time."""
    with os.fdopen(_open_scoped_skill(resolved, allowed_roots), encoding="utf-8") as opened:
        return opened.read()


def read_scoped_skill_bytes(resolved: Path, allowed_roots: tuple[Path, ...], limit: int) -> bytes:
    """Read a bounded prefix of a scoped regular file."""
    with os.fdopen(_open_scoped_skill(resolved, allowed_roots), "rb") as opened:
        return opened.read(limit)


def _open_scoped_skill(resolved: Path, allowed_roots: tuple[Path, ...]) -> int:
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

    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError("Skill file is not a regular file")
        return fd
    except OSError:
        os.close(fd)
        raise


def _windows_directory_batch(data: bytes) -> Iterator[str]:
    """Decode one FILE_FULL_DIR_INFO buffer from a directory handle."""
    offset = 0
    while offset + _WINDOWS_DIRECTORY_ENTRY.size <= len(data):
        fields = _WINDOWS_DIRECTORY_ENTRY.unpack_from(data, offset)
        next_offset, name_size = fields[0], fields[-2]
        start = offset + _WINDOWS_DIRECTORY_ENTRY.size
        end = start + name_size
        if not name_size or name_size % 2 or end > len(data):
            raise OSError("Invalid Windows directory entry")
        name = data[start:end].decode("utf-16-le", "surrogatepass")
        if name not in (".", "..") and not any(char in name for char in "/\\:\x00"):
            yield name
        if not next_offset:
            return
        if next_offset < end - offset:
            raise OSError("Invalid Windows directory offset")
        offset += next_offset
    raise OSError("Truncated Windows directory entry")


@contextmanager
def windows_directory_names(directory: Path) -> Iterator[Iterator[str]]:
    """Enumerate a canonical Windows directory through the handle used to verify it."""
    import ctypes
    from ctypes import wintypes

    from omnigent.inner.acp_executor import (
        _normalize_windows_kernel_path,
        _windows_final_handle_path_raw,
    )

    win_dll = getattr(ctypes, "WinDLL", None)
    last_error = getattr(ctypes, "get_last_error", None)
    if win_dll is None or last_error is None:
        raise OSError("The Windows directory API is unavailable")
    kernel32 = win_dll("kernel32", use_last_error=True)
    create_file = kernel32.CreateFileW
    create_file.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    create_file.restype = wintypes.HANDLE
    close = kernel32.CloseHandle
    close.argtypes = [wintypes.HANDLE]
    close.restype = wintypes.BOOL
    enumerate_directory = kernel32.GetFileInformationByHandleEx
    enumerate_directory.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
    ]
    enumerate_directory.restype = wintypes.BOOL

    # FILE_LIST_DIRECTORY, share read/write/delete, OPEN_EXISTING, BACKUP_SEMANTICS.
    handle = create_file(str(directory), 0x01, 0x07, None, 3, 0x02000000, None)
    if handle in (None, ctypes.c_void_p(-1).value):
        raise OSError(f"Could not open Windows directory ({last_error()})")

    def names() -> Iterator[str]:
        buffer = ctypes.create_string_buffer(64 * 1024)
        file_full_directory_info = 14
        while enumerate_directory(handle, file_full_directory_info, buffer, len(buffer)):
            yield from _windows_directory_batch(buffer.raw)
        if (error := last_error()) != 18:  # ERROR_NO_MORE_FILES
            raise OSError(f"Could not enumerate Windows directory ({error})")

    try:
        if _windows_final_handle_path_raw(handle) != _normalize_windows_kernel_path(
            str(directory)
        ):
            raise PermissionError("Skill directory changed while opening it")
        yield names()
    finally:
        close(handle)
