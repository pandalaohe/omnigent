"""Server shared folders: settings storage, descriptor-confined access, ownership, and file ops."""

from __future__ import annotations

import base64
import codecs
import contextlib
import ctypes
import errno
import hashlib
import json
import logging
import mimetypes
import ntpath
import os
import re
import stat
import sys
import threading
import time
import uuid
import weakref
from collections import deque
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, BinaryIO, Literal, cast

try:
    import fcntl as _fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    _fcntl = None

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.runner.environment_filesystem import (
    _DEFAULT_DEPRIORITIZED_DIRS,
    _MAX_READ_BYTES,
    _SEARCH_SCAN_BUDGET,
    _glob_to_regex,
    split_glob_list,
)
from omnigent.server.admin_list import resolve_data_dir
from omnigent.util.atomic_json import atomic_write_json
from omnigent.util.http_etag import if_none_match_matches, workspace_file_etag

AccessLevel = Literal["none", "read", "write"]
EntryType = Literal["file", "directory", "symlink", "other"]

VALID_ACCESS_LEVELS: frozenset[str] = frozenset({"none", "read", "write"})
FOLDER_SETTINGS_FILENAME = "shared_folders.json"

_FOLDER_ID_PREFIX = "sf_"
_SETTINGS_LOCK_FILENAME = ".shared_folders.lock"
_SETTINGS_VERSION = 1
_MAX_SYMLINK_HOPS = 40
_MAX_SEARCH_LIMIT = 500
_BINARY_SNIFF_BYTES = 8192
_COPY_CHUNK_BYTES = 64 * 1024
_TEMP_FILE_PREFIX = ".omnigent-tmp-"
_STAGING_DIR_NAME = ".omnigent-tmp-staging"


def _is_internal_name(name: str) -> bool:
    return name.lower().startswith(_TEMP_FILE_PREFIX)


def _stat_is_forbidden(
    st: os.stat_result | None, forbidden_ids: frozenset[tuple[int, int]]
) -> bool:
    return (
        st is not None
        and bool(forbidden_ids)
        and st.st_ino != 0
        and (st.st_dev, st.st_ino) in forbidden_ids
    )


def _fd_mount_key(fd: int) -> tuple[int, int | None]:
    """Return ``(st_dev, linux_mnt_id)`` so bind mounts on the same device are distinct."""
    st = os.fstat(fd)
    mnt_id: int | None = None
    if sys.platform.startswith("linux"):
        try:
            with open(f"/proc/self/fdinfo/{fd}", encoding="utf-8") as fh:
                for line in fh:
                    if line.startswith("mnt_id:"):
                        mnt_id = int(line.split(":", 1)[1].strip())
                        break
        except (OSError, ValueError):
            mnt_id = None
    return st.st_dev, mnt_id


_O_CLOEXEC = getattr(os, "O_CLOEXEC", 0)
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_O_DIRECTORY = getattr(os, "O_DIRECTORY", 0)
_O_NONBLOCK = getattr(os, "O_NONBLOCK", 0)

_MACOS_RENAME_EXCL = 0x00000004
_LINUX_RENAME_NOREPLACE = 1

_logger = logging.getLogger(__name__)

IsRootFn = Callable[[], bool]
ChownFn = Callable[[Path, int, int], None]


def default_is_root() -> bool:
    """Return ``True`` when the current process runs with effective UID 0."""
    return hasattr(os, "geteuid") and os.geteuid() == 0


def default_chown(path: Path, uid: int, gid: int) -> None:
    """Set ``uid:gid`` on *path* without following symlinks or altering mode bits."""
    if hasattr(os, "lchown"):
        os.lchown(path, uid, gid)
    else:
        os.chown(path, uid, gid)


def folder_id_for_root(root: Path) -> str:
    """Derive a stable opaque identifier from canonical *root* revealing no path."""
    digest = hashlib.sha256(str(root).encode("utf-8")).hexdigest()[:16]
    return f"{_FOLDER_ID_PREFIX}{digest}"


def _default_alias(root: Path) -> str:
    return root.name or "/"


def _etag_from_stat(st: os.stat_result) -> str:
    """Strong validator for ranged downloads (mirrors runner resource downloads)."""
    return f'"{st.st_dev:x}-{st.st_ino:x}-{st.st_size:x}-{st.st_mtime_ns:x}-{st.st_ctime_ns:x}"'


def _entry_type_from_stat(st: os.stat_result) -> EntryType:
    if stat.S_ISDIR(st.st_mode):
        return "directory"
    if stat.S_ISLNK(st.st_mode):
        return "symlink"
    if stat.S_ISREG(st.st_mode):
        return "file"
    return "other"


def _close_fd(fd: int | None) -> None:
    if fd is None or fd < 0:
        return
    with contextlib.suppress(OSError):
        os.close(fd)


def _close_fd_dict(open_fds: dict[str, int]) -> None:
    for fid in list(open_fds):
        _close_fd(open_fds.pop(fid, None))


def _open_dir_fd(
    path_or_name: str | Path,
    *,
    dir_fd: int | None = None,
    follow_symlinks: bool = False,
) -> int:
    flags = os.O_RDONLY | _O_DIRECTORY | _O_CLOEXEC | (0 if follow_symlinks else _O_NOFOLLOW)
    if dir_fd is None:
        return os.open(path_or_name, flags)
    return os.open(path_or_name, flags, dir_fd=dir_fd)


def _open_regular_fd_at(dir_fd: int, name: str) -> tuple[int, os.stat_result]:
    """Open *name* inside *dir_fd* non-blockingly and verify it is a regular file."""
    flags = os.O_RDONLY | _O_NOFOLLOW | _O_NONBLOCK | _O_CLOEXEC
    try:
        fd = os.open(name, flags, dir_fd=dir_fd)
    except OSError as exc:
        if exc.errno == errno.ENOENT:
            raise OmnigentError(f"Path not found: {name!r}", code=ErrorCode.NOT_FOUND) from exc
        if exc.errno == errno.EISDIR:
            raise OmnigentError(
                f"Path {name!r} is a directory", code=ErrorCode.INVALID_INPUT
            ) from exc
        raise OmnigentError(
            f"Cannot open path {name!r}: {exc}", code=ErrorCode.INVALID_INPUT
        ) from exc
    try:
        st = os.fstat(fd)
        if stat.S_ISDIR(st.st_mode):
            raise OmnigentError(f"Path {name!r} is a directory", code=ErrorCode.INVALID_INPUT)
        if not stat.S_ISREG(st.st_mode):
            raise OmnigentError(
                f"Path {name!r} is not a regular file",
                code=ErrorCode.INVALID_INPUT,
            )
    except BaseException:
        os.close(fd)
        raise
    return fd, st


def _copy_fd_chunks(src_fd: int, dst_fd: int) -> None:
    while True:
        chunk = os.read(src_fd, _COPY_CHUNK_BYTES)
        if not chunk:
            break
        _write_all_fd(dst_fd, chunk)


def _lstat_at(dir_fd: int, name: str) -> os.stat_result:
    return os.stat(name, dir_fd=dir_fd, follow_symlinks=False)


def _write_all_fd(fd: int, data: bytes) -> None:
    view = memoryview(data)
    offset = 0
    while offset < len(view):
        written = os.write(fd, view[offset:])
        if written <= 0:  # pragma: no cover - defensive POSIX guard
            raise OSError(errno.EIO, "Short write while staging file")
        offset += written


def _create_temp_file_at(
    dir_fd: int, parent_dir: Path, *, mode: int = 0o600
) -> tuple[int, str, Path]:
    """Create a unique staging file relative to verified *dir_fd*."""
    flags = os.O_CREAT | os.O_EXCL | os.O_RDWR | _O_NOFOLLOW | _O_CLOEXEC
    for _ in range(32):
        name = f"{_TEMP_FILE_PREFIX}{uuid.uuid4().hex[:12]}"
        try:
            fd = os.open(name, flags, mode, dir_fd=dir_fd)
            return fd, name, parent_dir / name
        except FileExistsError:
            continue
    raise OSError(errno.EEXIST, "Failed to allocate unique staging filename")


def _rename_no_replace(
    src_dir_fd: int,
    src_name: str,
    dst_dir_fd: int,
    dst_name: str,
) -> None:
    """Atomically rename *src_name* to *dst_name*, failing with EEXIST if target exists."""
    libc = ctypes.CDLL(None, use_errno=True)
    src_b = os.fsencode(src_name)
    dst_b = os.fsencode(dst_name)
    if sys.platform == "darwin":
        fn = getattr(libc, "renameatx_np", None)
        if fn is not None:
            fn.argtypes = [
                ctypes.c_int,
                ctypes.c_char_p,
                ctypes.c_int,
                ctypes.c_char_p,
                ctypes.c_uint,
            ]
            fn.restype = ctypes.c_int
            ctypes.set_errno(0)
            rc = fn(src_dir_fd, src_b, dst_dir_fd, dst_b, _MACOS_RENAME_EXCL)
            if rc == 0:
                return
            err = ctypes.get_errno()
            raise OSError(err, os.strerror(err), src_name, None, dst_name)
    elif sys.platform.startswith("linux"):
        fn = getattr(libc, "renameat2", None)
        if fn is not None:
            fn.argtypes = [
                ctypes.c_int,
                ctypes.c_char_p,
                ctypes.c_int,
                ctypes.c_char_p,
                ctypes.c_uint,
            ]
            fn.restype = ctypes.c_int
            ctypes.set_errno(0)
            rc = fn(src_dir_fd, src_b, dst_dir_fd, dst_b, _LINUX_RENAME_NOREPLACE)
            if rc == 0:
                return
            err = ctypes.get_errno()
            if err != errno.ENOSYS:
                raise OSError(err, os.strerror(err), src_name, None, dst_name)
    raise RuntimeError("Atomic no-clobber directory rename is unsupported on this platform")


def _publish_file_atomic(
    src_dir_fd: int,
    temp_name: str,
    dst_dir_fd: int,
    dest_name: str,
    *,
    overwrite: bool,
) -> bool:
    """Atomically publish *temp_name* from *src_dir_fd* -> *dst_dir_fd*/*dest_name*."""
    for _ in range(4):
        try:
            os.link(temp_name, dest_name, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)
        except FileExistsError:
            if not overwrite:
                raise OmnigentError(
                    f"Destination {dest_name!r} already exists",
                    code=ErrorCode.CONFLICT,
                ) from None
            try:
                existing_st = _lstat_at(dst_dir_fd, dest_name)
            except FileNotFoundError:
                # Destination vanished concurrently before replace; retry create-if-absent.
                continue
            if stat.S_ISDIR(existing_st.st_mode):
                raise OmnigentError(
                    f"Destination {dest_name!r} is a directory",
                    code=ErrorCode.CONFLICT,
                ) from None
            try:
                os.rename(temp_name, dest_name, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)
            except OSError as exc:
                if exc.errno in (errno.EISDIR, errno.ENOTEMPTY, errno.EEXIST, errno.ENOTDIR):
                    raise OmnigentError(
                        f"Cannot replace destination {dest_name!r}: {exc}",
                        code=ErrorCode.CONFLICT,
                    ) from exc
                raise
            return False
        except OSError as exc:
            if exc.errno in (errno.EPERM, errno.EXDEV, errno.EOPNOTSUPP):
                if not overwrite:
                    try:
                        _rename_no_replace(src_dir_fd, temp_name, dst_dir_fd, dest_name)
                        return True
                    except FileExistsError as dup_exc:
                        raise OmnigentError(
                            f"Destination {dest_name!r} already exists",
                            code=ErrorCode.CONFLICT,
                        ) from dup_exc
                    except OSError as rn_exc:
                        if rn_exc.errno in (errno.EEXIST, errno.ENOTEMPTY):
                            raise OmnigentError(
                                f"Destination {dest_name!r} already exists",
                                code=ErrorCode.CONFLICT,
                            ) from rn_exc
                        raise
                try:
                    _rename_no_replace(src_dir_fd, temp_name, dst_dir_fd, dest_name)
                    return True
                except FileExistsError:
                    try:
                        existing_st = _lstat_at(dst_dir_fd, dest_name)
                    except FileNotFoundError:
                        continue
                    if stat.S_ISDIR(existing_st.st_mode):
                        raise OmnigentError(
                            f"Destination {dest_name!r} is a directory",
                            code=ErrorCode.CONFLICT,
                        ) from exc
                    os.rename(temp_name, dest_name, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)
                    return False
                except OSError as rn_exc:
                    if rn_exc.errno in (
                        errno.EISDIR,
                        errno.ENOTEMPTY,
                        errno.EEXIST,
                        errno.ENOTDIR,
                    ):
                        raise OmnigentError(
                            f"Cannot replace destination {dest_name!r}: {rn_exc}",
                            code=ErrorCode.CONFLICT,
                        ) from rn_exc
                    raise
            raise
        else:
            os.unlink(temp_name, dir_fd=src_dir_fd)
            return True
    raise OmnigentError(
        f"Concurrent modification prevented publishing {dest_name!r}",
        code=ErrorCode.CONFLICT,
    )


def _verify_dir_beneath_root(dir_fd: int, root_id: tuple[int, int]) -> None:
    """Verify via upward ``..`` traversal that open *dir_fd* resides inside *root_id*."""
    cur_fd = os.dup(dir_fd)
    seen: set[tuple[int, int]] = set()
    try:
        while True:
            cur_st = os.fstat(cur_fd)
            if not stat.S_ISDIR(cur_st.st_mode) or cur_st.st_nlink == 0:
                raise OmnigentError(
                    "Path escapes shared folder",
                    code=ErrorCode.INVALID_INPUT,
                )
            cur_id = (cur_st.st_dev, cur_st.st_ino)
            if cur_id == root_id:
                return
            if cur_id in seen or len(seen) >= 512:
                raise OmnigentError(
                    "Path escapes shared folder",
                    code=ErrorCode.INVALID_INPUT,
                )
            seen.add(cur_id)
            parent_fd = _open_dir_fd("..", dir_fd=cur_fd, follow_symlinks=False)
            os.close(cur_fd)
            cur_fd = parent_fd
            parent_st = os.fstat(cur_fd)
            if (parent_st.st_dev, parent_st.st_ino) == cur_id:
                raise OmnigentError(
                    "Path escapes shared folder",
                    code=ErrorCode.INVALID_INPUT,
                )
    except OSError as exc:
        raise OmnigentError(
            "Path escapes shared folder",
            code=ErrorCode.INVALID_INPUT,
        ) from exc
    finally:
        _close_fd(cur_fd)


def _dir_fd_was_removed(dir_fd: int, target_id: tuple[int, int]) -> bool:
    """Return ``True`` only if *dir_fd* confirms *target_id* has no remaining directory link."""
    try:
        st = os.fstat(dir_fd)
    except OSError as exc:
        return exc.errno == errno.ENOENT
    if st.st_nlink == 0:
        return True
    try:
        parent_fd = _open_dir_fd("..", dir_fd=dir_fd, follow_symlinks=False)
    except OSError as exc:
        return exc.errno == errno.ENOENT
    try:
        with os.scandir(parent_fd) as it:
            for item in it:
                try:
                    est = item.stat(follow_symlinks=False)
                except OSError:
                    continue
                if (est.st_dev, est.st_ino) == target_id:
                    return False
        return True
    except OSError:
        return False
    finally:
        _close_fd(parent_fd)


def _rmtree_at(root_id: tuple[int, int], parent_fd: int, dir_name: str) -> tuple[int, int]:
    """Iteratively remove *dir_name* via streaming scans checking root ancestry per op."""
    _verify_dir_beneath_root(parent_fd, root_id)
    top_fd = _open_dir_fd(dir_name, dir_fd=parent_fd, follow_symlinks=False)
    frames: list[tuple[int, int, str]] = [(parent_fd, top_fd, dir_name)]
    bytes_deleted = 0
    entries_deleted = 0
    try:
        while frames:
            p_fd, cur_fd, cur_name = frames[-1]
            _verify_dir_beneath_root(cur_fd, root_id)
            descended = False
            with os.scandir(cur_fd) as it:
                for item in it:
                    item_st = item.stat(follow_symlinks=False)
                    if stat.S_ISDIR(item_st.st_mode):
                        _verify_dir_beneath_root(cur_fd, root_id)
                        child_fd = _open_dir_fd(item.name, dir_fd=cur_fd, follow_symlinks=False)
                        frames.append((cur_fd, child_fd, item.name))
                        descended = True
                        _verify_dir_beneath_root(child_fd, root_id)
                        break
                    if stat.S_ISREG(item_st.st_mode):
                        bytes_deleted += item_st.st_size
                    _verify_dir_beneath_root(cur_fd, root_id)
                    os.unlink(item.name, dir_fd=cur_fd)
                    entries_deleted += 1
            if descended:
                continue

            cur_st = os.fstat(cur_fd)
            entry_st = _lstat_at(p_fd, cur_name)
            if (entry_st.st_dev, entry_st.st_ino) != (cur_st.st_dev, cur_st.st_ino):
                raise OmnigentError(
                    "Target directory changed during deletion",
                    code=ErrorCode.INVALID_INPUT,
                )
            _verify_dir_beneath_root(p_fd, root_id)
            frames.pop()
            os.close(cur_fd)
            os.rmdir(cur_name, dir_fd=p_fd)
            entries_deleted += 1
    except BaseException:
        while frames:
            _, open_fd, _ = frames.pop()
            _close_fd(open_fd)
        raise
    return bytes_deleted, entries_deleted


@dataclass(frozen=True)
class ConfiguredSharedFolder:
    """One allow-listed server folder root."""

    folder_id: str
    root: Path
    default_alias: str


@dataclass(frozen=True)
class SharedFolderSettings:
    """Per-folder access policy stored in ``<data_dir>/shared_folders.json``."""

    alias: str
    hosts: dict[str, AccessLevel]
    other_hosts: AccessLevel
    revision: int
    updated_at: int | None = None
    updated_by: str | None = None

    def access_for_host(self, host_id: str) -> AccessLevel:
        """Return effective access level for *host_id*."""
        return self.hosts.get(host_id, self.other_hosts)

    def to_dict(self, folder_id: str) -> dict[str, Any]:
        """Serialize settings for HTTP responses without revealing the server path."""
        return {
            "object": "server_folder.settings",
            "id": folder_id,
            "alias": self.alias,
            "hosts": dict(self.hosts),
            "other_hosts": self.other_hosts,
            "revision": self.revision,
            "updated_at": self.updated_at,
            "updated_by": self.updated_by,
        }


@dataclass(frozen=True)
class SharedFolderEntry:
    """Metadata for one entry inside a shared folder."""

    id: str
    name: str
    path: str
    type: EntryType
    bytes: int | None = None
    modified_at: int | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize entry metadata."""
        return {
            "id": self.id,
            "object": "server_folder.entry",
            "name": self.name,
            "path": self.path,
            "type": self.type,
            "bytes": self.bytes,
            "modified_at": self.modified_at,
        }


@dataclass(frozen=True)
class SharedFolderPage:
    """Paginated directory listing inside a shared folder."""

    folder_id: str
    path: str
    data: tuple[SharedFolderEntry, ...]
    first_id: str | None
    last_id: str | None
    has_more: bool


@dataclass(frozen=True)
class SharedFolderContent:
    """JSON file preview inside a shared folder."""

    folder_id: str
    path: str
    content_type: str | None
    bytes: int
    encoding: Literal["utf-8", "base64"]
    content: str
    truncated: bool
    etag: str | None
    not_modified: bool = False


@dataclass(frozen=True)
class SharedFolderSearchResult:
    """Search matches inside a shared folder subtree."""

    folder_id: str
    base: str
    data: tuple[SharedFolderEntry, ...]
    has_more: bool
    truncated: bool


@dataclass(frozen=True)
class SharedFolderDeleteResult:
    """Outcome of deleting an entry inside a shared folder."""

    folder_id: str
    path: str
    entry_type: EntryType
    bytes_deleted: int | None
    entries_deleted: int

    def to_dict(self) -> dict[str, Any]:
        """Serialize delete outcome."""
        return {
            "object": "server_folder.delete_result",
            "folder_id": self.folder_id,
            "operation": "delete",
            "path": self.path,
            "deleted": True,
            "type": self.entry_type,
            "bytes_deleted": self.bytes_deleted,
            "entries_deleted": self.entries_deleted,
        }


@dataclass
class StagedUpload:
    """Open descriptor-anchored staging upload awaiting final ownership and commit."""

    folder: ConfiguredSharedFolder
    rel_dest: str
    orig_dest_parts: tuple[str, ...]
    dest_dir_fd: int
    dest_dir_inode: tuple[int, int]
    staging_dir_fd: int
    temp_fd: int
    temp_name: str
    temp_path: Path
    dest_name: str
    dest_path: Path
    overwrite: bool
    staging_anchor_fd: int | None = None
    staging_dir_id: tuple[int, int] | None = None
    _io_lock: threading.Lock = field(default_factory=threading.Lock)
    _closed: bool = False
    _finalized: bool = False

    def write_chunk(self, data: bytes) -> None:
        """Write *data* directly into the open staging descriptor."""
        with self._io_lock:
            if self._closed or self._finalized or self.temp_fd < 0:
                raise OmnigentError(
                    "Upload staging handle is closed",
                    code=ErrorCode.INVALID_INPUT,
                )
            _write_all_fd(self.temp_fd, data)

    def close_fds(self) -> None:
        """Release open staging and parent directory descriptors."""
        with self._io_lock:
            if self._closed:
                return
            self._closed = True
            _close_fd(self.temp_fd)
            self.temp_fd = -1
            _close_fd(self.staging_dir_fd)
            self.staging_dir_fd = -1
            _close_fd(self.staging_anchor_fd)
            self.staging_anchor_fd = None
            _close_fd(self.dest_dir_fd)
            self.dest_dir_fd = -1


class _ResolvedHandle:
    """Descriptor-anchored resolution result holding verified open directory descriptors."""

    def __init__(
        self,
        *,
        rel_path: str,
        parts: tuple[str, ...],
        real_root: Path,
        logical_path: Path,
        resolved_path: Path,
        resolved_parts: tuple[str, ...],
        leaf_parent_fd: int | None,
        leaf_parent_dir: Path | None,
        leaf_name: str,
        leaf_st: os.stat_result | None,
        resolved_dir_fd: int | None,
        resolved_parent_fd: int | None,
        resolved_name: str,
        resolved_st: os.stat_result | None,
    ) -> None:
        self.rel_path = rel_path
        self.parts = parts
        self.real_root = real_root
        self.logical_path = logical_path
        self.resolved_path = resolved_path
        self.resolved_parts = resolved_parts
        self.leaf_parent_fd = leaf_parent_fd
        self.leaf_parent_dir = leaf_parent_dir
        self.leaf_name = leaf_name
        self.leaf_st = leaf_st
        self.resolved_dir_fd = resolved_dir_fd
        self.resolved_parent_fd = resolved_parent_fd
        self.resolved_name = resolved_name
        self.resolved_st = resolved_st
        self._closed = False

    def __enter__(self) -> _ResolvedHandle:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def close(self) -> None:
        """Close every held file descriptor without double-closing."""
        if self._closed:
            return
        self._closed = True
        fds = {self.leaf_parent_fd, self.resolved_dir_fd, self.resolved_parent_fd}
        fds.discard(None)
        for fd in fds:
            _close_fd(fd)


def validate_relative_path(raw_path: str, *, allow_root: bool = False) -> tuple[str, ...]:
    """Validate that *raw_path* is strictly root-relative without escapes.

    Rejects NUL bytes, backslashes, POSIX/Windows absolute paths, and ``.`` or
    ``..`` segments. Performs no case folding.
    """
    if "\x00" in raw_path:
        raise OmnigentError("Invalid path: NUL byte not allowed", code=ErrorCode.INVALID_INPUT)
    if "\\" in raw_path:
        raise OmnigentError("Invalid path: backslash not allowed", code=ErrorCode.INVALID_INPUT)
    if raw_path.startswith("/") or ntpath.splitdrive(raw_path)[0]:
        raise OmnigentError(
            "Invalid path: absolute paths are not allowed",
            code=ErrorCode.INVALID_INPUT,
        )
    trimmed = raw_path.rstrip("/")
    if not trimmed:
        if allow_root:
            return ()
        raise OmnigentError(
            "Operation cannot target the shared folder root",
            code=ErrorCode.INVALID_INPUT,
        )
    parts = tuple(trimmed.split("/"))
    for segment in parts:
        if not segment or segment in (".", ".."):
            raise OmnigentError(
                f"Invalid path segment {segment!r} in {raw_path!r}",
                code=ErrorCode.INVALID_INPUT,
            )
        if _is_internal_name(segment):
            raise OmnigentError(
                f"Reserved path segment {segment!r} in {raw_path!r}",
                code=ErrorCode.INVALID_INPUT,
            )
    return parts


def validate_upload_filename(filename: str | None) -> str:
    """Validate a single-component filename from multipart upload."""
    if not filename:
        raise OmnigentError("Upload filename is required", code=ErrorCode.INVALID_INPUT)
    if "\x00" in filename or "/" in filename or "\\" in filename or ntpath.splitdrive(filename)[0]:
        raise OmnigentError(
            f"Invalid upload filename {filename!r}",
            code=ErrorCode.INVALID_INPUT,
        )
    if filename in (".", "..") or _is_internal_name(filename):
        raise OmnigentError(
            f"Invalid upload filename {filename!r}",
            code=ErrorCode.INVALID_INPUT,
        )
    return filename


def _expand_symlink_tokens(
    real_root: Path,
    dir_stack: list[tuple[int, str, Path]],
    link_raw: str,
) -> list[str]:
    """Validate *link_raw* shape and return uncollapsed path tokens to walk next."""
    if "\x00" in link_raw or "\\" in link_raw or ntpath.splitdrive(link_raw)[0]:
        raise OmnigentError(
            "Symlink resolves outside shared folder root",
            code=ErrorCode.INVALID_INPUT,
        )
    if os.path.isabs(link_raw):
        root_parts = real_root.parts
        link_parts = Path(link_raw).parts
        if len(link_parts) < len(root_parts) or link_parts[: len(root_parts)] != root_parts:
            raise OmnigentError(
                "Symlink resolves outside shared folder root",
                code=ErrorCode.INVALID_INPUT,
            )
        while len(dir_stack) > 1:
            popped_fd, _, _ = dir_stack.pop()
            os.close(popped_fd)
        return [part for part in link_parts[len(root_parts) :] if part and part != "."]

    # Preserve ".." ordering verbatim: collapsing lexically before walking can bypass
    # intermediate symlinks or redirect above the root.
    return [part for part in link_raw.split("/") if part and part != "."]


def _step_to_dir(
    real_root: Path,
    dir_stack: list[tuple[int, str, Path]],
    initial_tokens: Sequence[str],
    *,
    hops: int,
    forbidden_ids: frozenset[tuple[int, int]],
) -> int:
    """Descend *dir_stack* across *initial_tokens*, resolving symlinks in filesystem order."""
    tokens: deque[str] = deque(initial_tokens)
    while tokens:
        seg = tokens.popleft()
        if seg == ".":
            continue
        if seg == "..":
            if len(dir_stack) <= 1:
                raise OmnigentError(
                    "Symlink resolves outside shared folder root",
                    code=ErrorCode.INVALID_INPUT,
                )
            popped_fd, _, _ = dir_stack.pop()
            os.close(popped_fd)
            continue
        if _is_internal_name(seg):
            raise OmnigentError(
                f"Reserved path segment {seg!r}",
                code=ErrorCode.INVALID_INPUT,
            )

        cur_fd, _, cur_path = dir_stack[-1]
        try:
            st = _lstat_at(cur_fd, seg)
        except FileNotFoundError as exc:
            raise OmnigentError(f"Path not found: {seg!r}", code=ErrorCode.NOT_FOUND) from exc
        except OSError as exc:
            raise OmnigentError(
                f"Cannot access path {seg!r}: {exc}", code=ErrorCode.INVALID_INPUT
            ) from exc
        if _stat_is_forbidden(st, forbidden_ids):
            raise OmnigentError(f"Reserved path segment {seg!r}", code=ErrorCode.INVALID_INPUT)

        if stat.S_ISLNK(st.st_mode):
            if hops >= _MAX_SYMLINK_HOPS:
                raise OmnigentError(
                    "Too many levels of symbolic links", code=ErrorCode.INVALID_INPUT
                )
            try:
                link_raw = os.readlink(seg, dir_fd=cur_fd)
            except OSError as exc:
                raise OmnigentError(
                    f"Cannot read symbolic link {seg!r}", code=ErrorCode.INVALID_INPUT
                ) from exc
            hops += 1
            tokens.extendleft(reversed(_expand_symlink_tokens(real_root, dir_stack, link_raw)))
            continue

        try:
            child_fd = _open_dir_fd(seg, dir_fd=cur_fd, follow_symlinks=False)
        except OSError as exc:
            if exc.errno in (errno.ENOTDIR, errno.ELOOP):
                raise OmnigentError(
                    f"Path component is not a directory: {seg!r}",
                    code=ErrorCode.INVALID_INPUT,
                ) from exc
            raise OmnigentError(
                f"Cannot access path {seg!r}: {exc}", code=ErrorCode.INVALID_INPUT
            ) from exc
        child_st = os.fstat(child_fd)
        if _stat_is_forbidden(child_st, forbidden_ids):
            _close_fd(child_fd)
            raise OmnigentError(f"Reserved path segment {seg!r}", code=ErrorCode.INVALID_INPUT)
        dir_stack.append((child_fd, seg, cur_path / seg))
    return hops


def _resolve_target_tokens(
    real_root: Path,
    base_stack: list[tuple[int, str, Path]],
    link_raw: str,
    *,
    hops: int,
    must_exist: bool,
    allow_dangling_target: bool,
    forbidden_ids: frozenset[tuple[int, int]],
) -> tuple[int | None, str, Path, tuple[str, ...], os.stat_result | None]:
    """Walk symlink target *link_raw* token-by-token; caller owns returned parent_fd."""
    work_stack: list[tuple[int, str, Path]] = [
        (os.dup(fd), seg, path) for fd, seg, path in base_stack
    ]
    try:
        tokens: deque[str] = deque(_expand_symlink_tokens(real_root, work_stack, link_raw))
        while tokens:
            seg = tokens.popleft()
            is_last = not tokens
            if seg == ".":
                continue
            if seg == "..":
                if len(work_stack) <= 1:
                    raise OmnigentError(
                        "Symlink resolves outside shared folder root",
                        code=ErrorCode.INVALID_INPUT,
                    )
                popped_fd, _, _ = work_stack.pop()
                os.close(popped_fd)
                continue
            if _is_internal_name(seg):
                raise OmnigentError(
                    f"Reserved path segment {seg!r}",
                    code=ErrorCode.INVALID_INPUT,
                )

            cur_fd, _, cur_path = work_stack[-1]
            try:
                st = _lstat_at(cur_fd, seg)
            except FileNotFoundError as exc:
                if is_last and (allow_dangling_target or not must_exist):
                    rel_parts = (*tuple(seg_name for _, seg_name, _ in work_stack[1:]), seg)
                    parent_fd = os.dup(cur_fd)
                    return parent_fd, seg, cur_path / seg, rel_parts, None
                raise OmnigentError(f"Path not found: {seg!r}", code=ErrorCode.NOT_FOUND) from exc
            except OSError as exc:
                raise OmnigentError(
                    f"Cannot access path {seg!r}: {exc}", code=ErrorCode.INVALID_INPUT
                ) from exc
            if _stat_is_forbidden(st, forbidden_ids):
                raise OmnigentError(
                    f"Reserved path segment {seg!r}",
                    code=ErrorCode.INVALID_INPUT,
                )

            if stat.S_ISLNK(st.st_mode):
                if hops >= _MAX_SYMLINK_HOPS:
                    raise OmnigentError(
                        "Too many levels of symbolic links", code=ErrorCode.INVALID_INPUT
                    )
                try:
                    nested_raw = os.readlink(seg, dir_fd=cur_fd)
                except OSError as exc:
                    raise OmnigentError(
                        f"Cannot read symbolic link {seg!r}", code=ErrorCode.INVALID_INPUT
                    ) from exc
                hops += 1
                tokens.extendleft(
                    reversed(_expand_symlink_tokens(real_root, work_stack, nested_raw))
                )
                continue

            if not is_last:
                try:
                    child_fd = _open_dir_fd(seg, dir_fd=cur_fd, follow_symlinks=False)
                except OSError as exc:
                    if exc.errno in (errno.ENOTDIR, errno.ELOOP):
                        raise OmnigentError(
                            f"Path component is not a directory: {seg!r}",
                            code=ErrorCode.INVALID_INPUT,
                        ) from exc
                    raise OmnigentError(
                        f"Cannot access path {seg!r}: {exc}", code=ErrorCode.INVALID_INPUT
                    ) from exc
                child_st = os.fstat(child_fd)
                if _stat_is_forbidden(child_st, forbidden_ids):
                    _close_fd(child_fd)
                    raise OmnigentError(
                        f"Reserved path segment {seg!r}",
                        code=ErrorCode.INVALID_INPUT,
                    )
                work_stack.append((child_fd, seg, cur_path / seg))
                continue

            rel_parts = (*tuple(seg_name for _, seg_name, _ in work_stack[1:]), seg)
            return os.dup(cur_fd), seg, cur_path / seg, rel_parts, st

        # Expansion ended on "." or ".." landing directly on a directory.
        top_fd, top_seg, top_path = work_stack[-1]
        if len(work_stack) <= 1:
            return os.dup(top_fd), "", real_root, (), os.fstat(top_fd)
        parent_fd, _, _ = work_stack[-2]
        rel_parts = tuple(seg_name for _, seg_name, _ in work_stack[1:])
        return os.dup(parent_fd), top_seg, top_path, rel_parts, os.fstat(top_fd)
    finally:
        for fd, _, _ in work_stack:
            _close_fd(fd)


def _open_confined_from_root_fd(
    root_fd: int,
    real_root: Path,
    parts: tuple[str, ...],
    *,
    allow_root: bool,
    must_exist: bool,
    allow_dangling_target: bool,
    forbidden_ids: frozenset[tuple[int, int]],
) -> _ResolvedHandle:
    """Walk *parts* relative to verified *root_fd*, returning open verified descriptors."""
    rel_path = "/".join(parts)
    if not parts:
        root_st = os.fstat(root_fd)
        if not stat.S_ISDIR(root_st.st_mode):
            raise OmnigentError("Shared folder is unavailable", code=ErrorCode.NOT_FOUND)
        return _ResolvedHandle(
            rel_path="",
            parts=(),
            real_root=real_root,
            logical_path=real_root,
            resolved_path=real_root,
            resolved_parts=(),
            leaf_parent_fd=None,
            leaf_parent_dir=None,
            leaf_name="",
            leaf_st=root_st,
            resolved_dir_fd=os.dup(root_fd),
            resolved_parent_fd=None,
            resolved_name="",
            resolved_st=root_st,
        )

    dir_stack: list[tuple[int, str, Path]] = [(os.dup(root_fd), "", real_root)]
    leaf_parent_fd: int | None = None
    resolved_parent_fd: int | None = None
    resolved_dir_fd: int | None = None
    try:
        hops = _step_to_dir(real_root, dir_stack, parts[:-1], hops=0, forbidden_ids=forbidden_ids)
        top_fd, _, top_path = dir_stack[-1]
        leaf_name = parts[-1]
        if _is_internal_name(leaf_name):
            raise OmnigentError(
                f"Reserved path segment {leaf_name!r}", code=ErrorCode.INVALID_INPUT
            )
        logical_path = top_path / leaf_name

        try:
            leaf_st = _lstat_at(top_fd, leaf_name)
        except FileNotFoundError as exc:
            if must_exist:
                raise OmnigentError(
                    f"Path not found: {rel_path!r}", code=ErrorCode.NOT_FOUND
                ) from exc
            leaf_parent_fd = os.dup(top_fd)
            return _ResolvedHandle(
                rel_path=rel_path,
                parts=parts,
                real_root=real_root,
                logical_path=logical_path,
                resolved_path=logical_path,
                resolved_parts=(*tuple(seg for _, seg, _ in dir_stack[1:]), leaf_name),
                leaf_parent_fd=leaf_parent_fd,
                leaf_parent_dir=top_path,
                leaf_name=leaf_name,
                leaf_st=None,
                resolved_dir_fd=None,
                resolved_parent_fd=os.dup(leaf_parent_fd),
                resolved_name=leaf_name,
                resolved_st=None,
            )
        except OSError as exc:
            raise OmnigentError(
                f"Cannot access path {rel_path!r}: {exc}", code=ErrorCode.INVALID_INPUT
            ) from exc
        if _stat_is_forbidden(leaf_st, forbidden_ids):
            raise OmnigentError(
                f"Reserved path segment {leaf_name!r}", code=ErrorCode.INVALID_INPUT
            )

        if stat.S_ISLNK(leaf_st.st_mode):
            if hops >= _MAX_SYMLINK_HOPS:
                raise OmnigentError(
                    "Too many levels of symbolic links", code=ErrorCode.INVALID_INPUT
                )
            try:
                link_raw = os.readlink(leaf_name, dir_fd=top_fd)
            except OSError as exc:
                raise OmnigentError(
                    f"Cannot read symbolic link {leaf_name!r}",
                    code=ErrorCode.INVALID_INPUT,
                ) from exc
            (
                resolved_parent_fd,
                resolved_name,
                resolved_path,
                resolved_parts,
                resolved_st,
            ) = _resolve_target_tokens(
                real_root,
                dir_stack,
                link_raw,
                hops=hops + 1,
                must_exist=not allow_dangling_target,
                allow_dangling_target=allow_dangling_target,
                forbidden_ids=forbidden_ids,
            )
            if not allow_root and resolved_parts == ():
                raise OmnigentError(
                    "Operation cannot target the shared folder root",
                    code=ErrorCode.INVALID_INPUT,
                )
            if resolved_st is not None and stat.S_ISDIR(resolved_st.st_mode):
                resolved_dir_fd = (
                    os.dup(resolved_parent_fd)
                    if resolved_parts == () and resolved_parent_fd is not None
                    else _open_dir_fd(
                        resolved_name,
                        dir_fd=resolved_parent_fd,
                        follow_symlinks=False,
                    )
                )
                if _stat_is_forbidden(os.fstat(resolved_dir_fd), forbidden_ids):
                    _close_fd(resolved_dir_fd)
                    resolved_dir_fd = None
                    raise OmnigentError(
                        f"Reserved path segment {resolved_name!r}",
                        code=ErrorCode.INVALID_INPUT,
                    )
            leaf_parent_fd = os.dup(top_fd)
            return _ResolvedHandle(
                rel_path=rel_path,
                parts=parts,
                real_root=real_root,
                logical_path=logical_path,
                resolved_path=resolved_path,
                resolved_parts=resolved_parts,
                leaf_parent_fd=leaf_parent_fd,
                leaf_parent_dir=top_path,
                leaf_name=leaf_name,
                leaf_st=leaf_st,
                resolved_dir_fd=resolved_dir_fd,
                resolved_parent_fd=resolved_parent_fd,
                resolved_name=resolved_name,
                resolved_st=resolved_st,
            )

        leaf_parent_fd = os.dup(top_fd)
        resolved_parts = (*tuple(seg for _, seg, _ in dir_stack[1:]), leaf_name)
        if not allow_root and resolved_parts == ():
            raise OmnigentError(
                "Operation cannot target the shared folder root",
                code=ErrorCode.INVALID_INPUT,
            )
        if stat.S_ISDIR(leaf_st.st_mode):
            resolved_dir_fd = _open_dir_fd(leaf_name, dir_fd=leaf_parent_fd, follow_symlinks=False)
            if _stat_is_forbidden(os.fstat(resolved_dir_fd), forbidden_ids):
                _close_fd(resolved_dir_fd)
                resolved_dir_fd = None
                raise OmnigentError(
                    f"Reserved path segment {leaf_name!r}",
                    code=ErrorCode.INVALID_INPUT,
                )
        return _ResolvedHandle(
            rel_path=rel_path,
            parts=parts,
            real_root=real_root,
            logical_path=logical_path,
            resolved_path=logical_path,
            resolved_parts=resolved_parts,
            leaf_parent_fd=leaf_parent_fd,
            leaf_parent_dir=top_path,
            leaf_name=leaf_name,
            leaf_st=leaf_st,
            resolved_dir_fd=resolved_dir_fd,
            resolved_parent_fd=os.dup(leaf_parent_fd),
            resolved_name=leaf_name,
            resolved_st=leaf_st,
        )
    except BaseException:
        _close_fd(leaf_parent_fd)
        _close_fd(resolved_parent_fd)
        _close_fd(resolved_dir_fd)
        raise
    finally:
        for fd, _, _ in dir_stack:
            _close_fd(fd)


def _entry_from_stat(rel_path: str, name: str, st: os.stat_result) -> SharedFolderEntry:
    entry_type = _entry_type_from_stat(st)
    return SharedFolderEntry(
        id=rel_path or ".",
        name=name or ".",
        path=rel_path,
        type=entry_type,
        bytes=st.st_size if entry_type == "file" else None,
        modified_at=int(st.st_mtime),
    )


def _decode_file_bytes(
    raw: bytes, *, total_size: int, truncated: bool
) -> tuple[Literal["utf-8", "base64"], str]:
    """Sniff UTF-8 text vs binary base64 matching ``os_env._read_conditional_impl``."""
    prefix = raw[:_BINARY_SNIFF_BYTES]
    is_binary = b"\x00" in prefix
    if not is_binary:
        try:
            codecs.getincrementaldecoder("utf-8")("strict").decode(prefix, final=False)
        except UnicodeDecodeError:
            is_binary = True
    if not is_binary:
        try:
            text = codecs.getincrementaldecoder("utf-8")("strict").decode(raw, final=not truncated)
            return "utf-8", text
        except UnicodeDecodeError:
            pass
    del total_size
    return "base64", base64.b64encode(raw).decode("ascii")


def _validate_access_level(value: Any, *, field_name: str) -> AccessLevel:
    if not isinstance(value, str) or value not in VALID_ACCESS_LEVELS:
        raise OmnigentError(
            f"{field_name} must be one of 'none', 'read', or 'write'",
            code=ErrorCode.INVALID_INPUT,
        )
    return cast(AccessLevel, value)


def _parse_stored_folder_settings(
    raw: Any,
    *,
    default_alias: str,
) -> SharedFolderSettings:
    if not isinstance(raw, dict):
        return SharedFolderSettings(
            alias=default_alias,
            hosts={},
            other_hosts="none",
            revision=1,
        )
    alias_raw = raw.get("alias")
    alias = (
        alias_raw.strip() if isinstance(alias_raw, str) and alias_raw.strip() else default_alias
    )
    hosts: dict[str, AccessLevel] = {}
    hosts_raw = raw.get("hosts")
    if isinstance(hosts_raw, dict):
        for host_id, level in hosts_raw.items():
            if isinstance(host_id, str) and host_id.strip() and level in VALID_ACCESS_LEVELS:
                hosts[host_id.strip()] = cast(AccessLevel, level)
    other_raw = raw.get("other_hosts")
    other_hosts: AccessLevel = (
        cast(AccessLevel, other_raw) if other_raw in VALID_ACCESS_LEVELS else "none"
    )
    revision_raw = raw.get("revision")
    revision = (
        revision_raw
        if isinstance(revision_raw, int)
        and not isinstance(revision_raw, bool)
        and revision_raw >= 1
        else 1
    )
    updated_at_raw = raw.get("updated_at")
    updated_at = (
        updated_at_raw
        if isinstance(updated_at_raw, int) and not isinstance(updated_at_raw, bool)
        else None
    )
    updated_by_raw = raw.get("updated_by")
    updated_by = updated_by_raw if isinstance(updated_by_raw, str) else None
    return SharedFolderSettings(
        alias=alias,
        hosts=hosts,
        other_hosts=other_hosts,
        revision=revision,
        updated_at=updated_at,
        updated_by=updated_by,
    )


def _settings_to_storage(settings: SharedFolderSettings) -> dict[str, Any]:
    return {
        "alias": settings.alias,
        "hosts": dict(settings.hosts),
        "other_hosts": settings.other_hosts,
        "revision": settings.revision,
        "updated_at": settings.updated_at,
        "updated_by": settings.updated_by,
    }


def _prune_delete_intents(
    raw_intents: Any,
    *,
    valid_roots: set[str],
    valid_ids: set[str],
) -> tuple[Any, bool]:
    """Drop pending delete intents belonging to removed folder roots."""
    if isinstance(raw_intents, dict):
        kept = {
            intent_id: item
            for intent_id, item in raw_intents.items()
            if _intent_stays_valid(item, valid_roots=valid_roots, valid_ids=valid_ids)
        }
        return kept, len(kept) != len(raw_intents)
    if isinstance(raw_intents, list):
        kept_list = [
            item
            for item in raw_intents
            if _intent_stays_valid(item, valid_roots=valid_roots, valid_ids=valid_ids)
        ]
        return kept_list, len(kept_list) != len(raw_intents)
    if raw_intents is None:
        return {}, False
    return {}, True


def _intent_stays_valid(
    item: Any,
    *,
    valid_roots: set[str],
    valid_ids: set[str],
) -> bool:
    if not isinstance(item, dict):
        return False
    root = item.get("root")
    folder_id = item.get("folder_id")
    if isinstance(root, str) and root not in valid_roots:
        return False
    if isinstance(folder_id, str) and folder_id not in valid_ids:
        return False
    return isinstance(root, str) or isinstance(folder_id, str)


def _open_no_symlinks_from_root(root_fd: int, parts: Sequence[str]) -> int:
    """Re-open *parts* beneath verified *root_fd* following zero symlinks."""
    cur_fd = os.dup(root_fd)
    try:
        for seg in parts:
            next_fd = _open_dir_fd(seg, dir_fd=cur_fd, follow_symlinks=False)
            os.close(cur_fd)
            cur_fd = next_fd
    except BaseException:
        _close_fd(cur_fd)
        raise
    return cur_fd


def _has_git_segment(parts: Sequence[str]) -> bool:
    return any(part == ".git" for part in parts)


class SharedFoldersService:
    """Manages allow-listed shared folder settings, confinement, and file operations."""

    def __init__(
        self,
        roots: Sequence[Path],
        *,
        data_dir: Path | None = None,
        is_root_fn: IsRootFn | None = None,
        chown_fn: ChownFn | None = None,
    ) -> None:
        self._lock = threading.RLock()
        self._is_root: IsRootFn = is_root_fn or default_is_root
        self._chown_is_custom = chown_fn is not None
        self._chown: ChownFn = chown_fn or default_chown
        self._data_dir = data_dir if data_dir is not None else resolve_data_dir()
        self._settings_path = self._data_dir / FOLDER_SETTINGS_FILENAME
        self._settings_lock_path = self._data_dir / _SETTINGS_LOCK_FILENAME

        folders: dict[str, ConfiguredSharedFolder] = {}
        ordered_ids: list[str] = []
        root_fds: dict[str, int] = {}
        seen_inodes: dict[tuple[int, int], Path] = {}
        try:
            for raw_root in roots:
                canonical = Path(os.path.realpath(raw_root))
                fid = folder_id_for_root(canonical)
                if fid in folders:
                    raise RuntimeError(
                        f"Shared folder id collision between {folders[fid].root} and {canonical}"
                    )
                if os.path.lexists(canonical):
                    root_fd = _open_dir_fd(canonical, follow_symlinks=False)
                    st = os.fstat(root_fd)
                    if st.st_ino != 0:
                        root_id = (st.st_dev, st.st_ino)
                        if root_id in seen_inodes:
                            _close_fd(root_fd)
                            raise RuntimeError(
                                f"Duplicate shared folder inode between {seen_inodes[root_id]} "
                                f"and {canonical}"
                            )
                        seen_inodes[root_id] = canonical
                    root_fds[fid] = root_fd
                folder = ConfiguredSharedFolder(
                    folder_id=fid,
                    root=canonical,
                    default_alias=_default_alias(canonical),
                )
                folders[fid] = folder
                ordered_ids.append(fid)
        except BaseException:
            _close_fd_dict(root_fds)
            raise

        self._folders = folders
        self._ordered_ids = tuple(ordered_ids)
        self._root_fds = root_fds
        self._tree_locks: dict[str, threading.RLock] = {
            fid: threading.RLock() for fid in ordered_ids
        }
        self._staging_ids_lock = threading.Lock()
        self._staging_dir_ids: set[tuple[int, int]] = set()
        for root_fd in root_fds.values():
            with contextlib.suppress(OSError):
                st = _lstat_at(root_fd, _STAGING_DIR_NAME)
                if stat.S_ISDIR(st.st_mode) and st.st_ino != 0:
                    self._staging_dir_ids.add((st.st_dev, st.st_ino))
        self._finalizer = weakref.finalize(self, _close_fd_dict, self._root_fds)
        self.reconcile_settings()

    def close(self) -> None:
        """Close open root anchor file descriptors held by this service."""
        if self._finalizer.alive:
            self._finalizer()
        else:
            _close_fd_dict(self._root_fds)

    @property
    def is_configured(self) -> bool:
        """Whether at least one shared folder root is active."""
        return bool(self._ordered_ids)

    @property
    def settings_path(self) -> Path:
        """Path to ``<data_dir>/shared_folders.json``."""
        return self._settings_path

    def configured_folders(self) -> tuple[ConfiguredSharedFolder, ...]:
        """Return configured folders in declared order."""
        return tuple(self._folders[fid] for fid in self._ordered_ids)

    def get_folder(self, folder_id: str) -> ConfiguredSharedFolder:
        """Return configured folder or raise ``404 NOT_FOUND``."""
        folder = self._folders.get(folder_id)
        if folder is None:
            raise OmnigentError(f"Shared folder {folder_id!r} not found", code=ErrorCode.NOT_FOUND)
        return folder

    def _borrow_root_fd(self, folder: ConfiguredSharedFolder) -> int:
        """Validate the configured root anchor and return a duplicated open fd."""
        try:
            cur_lstat = os.lstat(folder.root)
        except OSError as exc:
            raise OmnigentError("Shared folder is unavailable", code=ErrorCode.NOT_FOUND) from exc
        if stat.S_ISLNK(cur_lstat.st_mode) or not stat.S_ISDIR(cur_lstat.st_mode):
            raise OmnigentError("Shared folder is unavailable", code=ErrorCode.NOT_FOUND)

        stored_fd = self._root_fds.get(folder.folder_id)
        if stored_fd is not None:
            try:
                anchor_st = os.fstat(stored_fd)
            except OSError as exc:
                raise OmnigentError(
                    "Shared folder is unavailable", code=ErrorCode.NOT_FOUND
                ) from exc
            if (cur_lstat.st_dev, cur_lstat.st_ino) != (
                anchor_st.st_dev,
                anchor_st.st_ino,
            ) or anchor_st.st_nlink == 0:
                raise OmnigentError("Shared folder is unavailable", code=ErrorCode.NOT_FOUND)
            return os.dup(stored_fd)

        try:
            return _open_dir_fd(folder.root, follow_symlinks=False)
        except OSError as exc:
            raise OmnigentError("Shared folder is unavailable", code=ErrorCode.NOT_FOUND) from exc

    def _staging_ids(self) -> frozenset[tuple[int, int]]:
        with self._staging_ids_lock:
            return frozenset(self._staging_dir_ids)

    def _record_staging_id(self, st: os.stat_result) -> None:
        if st.st_ino != 0:
            with self._staging_ids_lock:
                self._staging_dir_ids.add((st.st_dev, st.st_ino))

    def _discard_staging_id(self, staging_id: tuple[int, int] | None) -> None:
        if staging_id is not None:
            with self._staging_ids_lock:
                self._staging_dir_ids.discard(staging_id)

    def _resolve_open(
        self,
        folder: ConfiguredSharedFolder,
        raw_path: str,
        *,
        allow_root: bool = False,
        must_exist: bool = False,
        allow_dangling_target: bool = False,
    ) -> _ResolvedHandle:
        parts = validate_relative_path(raw_path, allow_root=allow_root)
        root_fd = self._borrow_root_fd(folder)
        try:
            return _open_confined_from_root_fd(
                root_fd,
                folder.root,
                parts,
                allow_root=allow_root,
                must_exist=must_exist,
                allow_dangling_target=allow_dangling_target,
                forbidden_ids=self._staging_ids(),
            )
        finally:
            _close_fd(root_fd)

    @contextlib.contextmanager
    def _settings_lock(self, *, create_dir: bool) -> Iterator[None]:
        """Acquire both the in-process thread lock and cross-process flock."""
        with self._lock:
            if not create_dir and not self._data_dir.exists():
                yield
                return
            if _fcntl is None:  # pragma: no cover - non-POSIX fallback
                yield
                return
            self._data_dir.mkdir(parents=True, exist_ok=True)
            lock_fd = os.open(
                self._settings_lock_path,
                os.O_CREAT | os.O_RDWR | _O_NOFOLLOW | _O_CLOEXEC,
                0o600,
            )
            try:
                _fcntl.flock(lock_fd, _fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    with contextlib.suppress(OSError):
                        _fcntl.flock(lock_fd, _fcntl.LOCK_UN)
            finally:
                _close_fd(lock_fd)

    def _read_storage_unlocked(self) -> tuple[dict[str, Any], bool]:
        if os.path.islink(self._settings_path):
            raise RuntimeError(f"Refusing symlinked settings file {self._settings_path}")
        if not os.path.lexists(self._settings_path):
            return {"version": _SETTINGS_VERSION, "folders": {}, "delete_intents": {}}, False
        try:
            loaded = json.loads(self._settings_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise RuntimeError(f"Failed to load {self._settings_path}: {exc}") from exc
        if not isinstance(loaded, dict):
            raise RuntimeError(f"Invalid JSON object in {self._settings_path}")
        return loaded, True

    def reconcile_settings(self) -> None:
        """Sync ``shared_folders.json`` with configured roots, dropping removed ones."""
        if not self._ordered_ids and not os.path.lexists(self._settings_path):
            return

        with self._settings_lock(create_dir=bool(self._ordered_ids)):
            try:
                storage, existed = self._read_storage_unlocked()
            except (OSError, ValueError, RuntimeError) as exc:
                if not self._ordered_ids:
                    _logger.warning(
                        "Preserving unreadable %s while shared_folders is disabled: %s",
                        self._settings_path,
                        exc,
                    )
                    return
                raise

            if not self._ordered_ids and not existed:
                return

            raw_folders = storage.get("folders")
            existing_folders: dict[str, Any] = (
                dict(raw_folders) if isinstance(raw_folders, dict) else {}
            )
            valid_roots = {str(self._folders[fid].root) for fid in self._ordered_ids}
            valid_ids = set(self._ordered_ids)

            reconciled_folders: dict[str, Any] = {}
            changed = not existed or set(existing_folders.keys()) != valid_roots
            for fid in self._ordered_ids:
                folder = self._folders[fid]
                key = str(folder.root)
                parsed = _parse_stored_folder_settings(
                    existing_folders.get(key),
                    default_alias=folder.default_alias,
                )
                serialized = _settings_to_storage(parsed)
                if existing_folders.get(key) != serialized:
                    changed = True
                reconciled_folders[key] = serialized

            reconciled_intents, intents_changed = _prune_delete_intents(
                storage.get("delete_intents"),
                valid_roots=valid_roots,
                valid_ids=valid_ids,
            )
            if intents_changed or storage.get("version") != _SETTINGS_VERSION:
                changed = True

            if changed:
                atomic_write_json(
                    self._settings_path,
                    cast(
                        dict[str, object],
                        {
                            "version": _SETTINGS_VERSION,
                            "folders": reconciled_folders,
                            "delete_intents": reconciled_intents,
                        },
                    ),
                )

    def get_settings(self, folder_id: str) -> SharedFolderSettings:
        """Read current persisted settings for *folder_id*."""
        folder = self.get_folder(folder_id)
        with self._settings_lock(create_dir=False):
            storage, _ = self._read_storage_unlocked()
            folders_map = storage.get("folders")
            raw = folders_map.get(str(folder.root)) if isinstance(folders_map, dict) else None
            return _parse_stored_folder_settings(raw, default_alias=folder.default_alias)

    def list_folders(self, *, host_id: str | None = None) -> list[dict[str, Any]]:
        """List all configured folders with opaque IDs, aliases, and host access."""
        with self._settings_lock(create_dir=False):
            storage, _ = self._read_storage_unlocked()
            folders_map = storage.get("folders")
            raw_map = folders_map if isinstance(folders_map, dict) else {}
            items: list[dict[str, Any]] = []
            for fid in self._ordered_ids:
                folder = self._folders[fid]
                settings = _parse_stored_folder_settings(
                    raw_map.get(str(folder.root)),
                    default_alias=folder.default_alias,
                )
                items.append(
                    {
                        "id": folder.folder_id,
                        "object": "server_folder",
                        "alias": settings.alias,
                        "abilities": {
                            "read": True,
                            "write": True,
                            "delete": True,
                            "manage": True,
                        },
                        "host_access": settings.access_for_host(host_id) if host_id else None,
                        "other_hosts": settings.other_hosts,
                        "revision": settings.revision,
                    }
                )
            return items

    def update_settings(
        self,
        folder_id: str,
        *,
        alias: str | None,
        hosts: dict[str, str],
        other_hosts: str,
        expected_revision: int,
        updated_by: str | None,
    ) -> SharedFolderSettings:
        """Update per-folder settings after checking ``expected_revision``."""
        folder = self.get_folder(folder_id)
        validated_other = _validate_access_level(other_hosts, field_name="other_hosts")
        validated_hosts: dict[str, AccessLevel] = {}
        for raw_host_id, raw_level in hosts.items():
            if not isinstance(raw_host_id, str) or not raw_host_id.strip():
                raise OmnigentError(
                    "Host identifier in hosts map must be a non-empty string",
                    code=ErrorCode.INVALID_INPUT,
                )
            validated_hosts[raw_host_id.strip()] = _validate_access_level(
                raw_level, field_name=f"hosts[{raw_host_id!r}]"
            )

        with self._settings_lock(create_dir=True):
            storage, _ = self._read_storage_unlocked()
            raw_folders = storage.get("folders")
            folders_map: dict[str, Any] = (
                dict(raw_folders) if isinstance(raw_folders, dict) else {}
            )
            key = str(folder.root)
            current = _parse_stored_folder_settings(
                folders_map.get(key),
                default_alias=folder.default_alias,
            )
            if expected_revision != current.revision:
                raise OmnigentError(
                    f"Settings revision mismatch for {folder_id}: expected {expected_revision}, "
                    f"current {current.revision}",
                    code=ErrorCode.CONFLICT,
                )
            next_alias = (
                alias.strip() if alias is not None and alias.strip() else folder.default_alias
            )
            updated = SharedFolderSettings(
                alias=next_alias,
                hosts=validated_hosts,
                other_hosts=validated_other,
                revision=current.revision + 1,
                updated_at=int(time.time()),
                updated_by=updated_by,
            )
            folders_map[key] = _settings_to_storage(updated)
            next_storage: dict[str, object] = {
                "version": _SETTINGS_VERSION,
                "folders": folders_map,
                "delete_intents": storage.get("delete_intents", {}),
            }
            atomic_write_json(self._settings_path, next_storage)
            return updated

    def _root_uid_gid(self, folder: ConfiguredSharedFolder) -> tuple[int, int]:
        root_fd = self._borrow_root_fd(folder)
        try:
            st = os.fstat(root_fd)
            return st.st_uid, st.st_gid
        finally:
            _close_fd(root_fd)

    def _apply_ownership_fd(
        self,
        *,
        fd: int | None,
        seam_path: Path,
        uid: int,
        gid: int,
    ) -> None:
        if not self._is_root():
            return
        if self._chown_is_custom:
            self._chown(seam_path, uid, gid)
            return
        if fd is not None and hasattr(os, "fchown"):
            os.fchown(fd, uid, gid)
            return
        self._chown(seam_path, uid, gid)

    def _mount_anchor_for_parent(
        self,
        root_fd: int,
        dst_parent_fd: int,
        folder: ConfiguredSharedFolder,
        dst_parent_dir: Path,
    ) -> tuple[int, Path, bool]:
        """Return ``(anchor_fd, anchor_path, is_nonroot)`` on *dst_parent_fd*'s mount."""
        if _fd_mount_key(dst_parent_fd) == _fd_mount_key(root_fd):
            return os.dup(root_fd), folder.root, False
        return os.dup(dst_parent_fd), dst_parent_dir, True

    def _retire_nonroot_staging(
        self,
        folder: ConfiguredSharedFolder,
        anchor_fd: int | None,
        staging_fd: int | None,
        staging_id: tuple[int, int] | None,
    ) -> None:
        """Retire an empty non-root staging directory while verifying ancestry and identity."""
        try:
            if anchor_fd is None or staging_fd is None or staging_id is None:
                return
            with self._folder_tree_lock(folder.folder_id):
                root_fd: int | None = None
                try:
                    root_fd = self._borrow_root_fd(folder)
                    root_st = os.fstat(root_fd)
                    root_id = (root_st.st_dev, root_st.st_ino)
                    staging_st = os.fstat(staging_fd)
                    if (staging_st.st_dev, staging_st.st_ino) != staging_id:
                        return
                    cur_st = _lstat_at(anchor_fd, _STAGING_DIR_NAME)
                    if (cur_st.st_dev, cur_st.st_ino) != staging_id:
                        return
                    _verify_dir_beneath_root(staging_fd, root_id)
                    _verify_dir_beneath_root(anchor_fd, root_id)
                    cur_st = _lstat_at(anchor_fd, _STAGING_DIR_NAME)
                    if (cur_st.st_dev, cur_st.st_ino) != staging_id:
                        return
                    os.rmdir(_STAGING_DIR_NAME, dir_fd=anchor_fd)
                    if _dir_fd_was_removed(staging_fd, staging_id):
                        self._discard_staging_id(staging_id)
                except (OSError, OmnigentError):
                    return
                finally:
                    _close_fd(root_fd)
        finally:
            _close_fd(staging_fd)
            _close_fd(anchor_fd)

    def _open_staging_dir_for_parent(
        self,
        root_fd: int,
        dst_parent_fd: int,
        folder: ConfiguredSharedFolder,
        dst_parent_dir: Path,
    ) -> tuple[int, Path, int | None, tuple[int, int] | None]:
        """Open/create a ``0o700`` staging dir at root or nested mount root."""
        anchor_fd, anchor_path, is_nonroot = self._mount_anchor_for_parent(
            root_fd, dst_parent_fd, folder, dst_parent_dir
        )
        staging_fd: int | None = None
        staging_id: tuple[int, int] | None = None
        try:
            with contextlib.suppress(FileExistsError):
                os.mkdir(_STAGING_DIR_NAME, 0o700, dir_fd=anchor_fd)
            try:
                staging_fd = _open_dir_fd(
                    _STAGING_DIR_NAME, dir_fd=anchor_fd, follow_symlinks=False
                )
            except OSError as exc:
                raise OmnigentError(
                    f"Failed to access private staging directory: {exc}",
                    code=ErrorCode.CONFLICT,
                ) from exc
            st = os.fstat(staging_fd)
            if hasattr(os, "geteuid") and st.st_uid != os.geteuid():
                raise OmnigentError(
                    "Private staging directory owner mismatch",
                    code=ErrorCode.CONFLICT,
                )
            if (st.st_mode & 0o077) != 0 and hasattr(os, "fchmod"):
                os.fchmod(staging_fd, 0o700)
            self._record_staging_id(st)
            if st.st_ino != 0:
                staging_id = (st.st_dev, st.st_ino)
        except BaseException:
            _close_fd(staging_fd)
            _close_fd(anchor_fd)
            raise
        if not is_nonroot:
            _close_fd(anchor_fd)
            return staging_fd, anchor_path / _STAGING_DIR_NAME, None, staging_id
        return staging_fd, anchor_path / _STAGING_DIR_NAME, anchor_fd, staging_id

    def _folder_tree_lock(self, folder_id: str) -> threading.RLock:
        return self._tree_locks[folder_id]

    def _copy_regular_fd_staged(
        self,
        src_fd: int,
        staging_dir_fd: int,
        staging_dir_path: Path,
        dst_dir_fd: int,
        dest_name: str,
        *,
        uid: int,
        gid: int,
        overwrite: bool,
    ) -> os.stat_result:
        """Stage a regular file copy in private *staging_dir_fd* and publish atomically."""
        tmp_fd, tmp_name, tmp_path = _create_temp_file_at(staging_dir_fd, staging_dir_path)
        published = False
        try:
            _copy_fd_chunks(src_fd, tmp_fd)
            self._apply_ownership_fd(fd=tmp_fd, seam_path=tmp_path, uid=uid, gid=gid)
            staged_st = os.fstat(tmp_fd)
            os.close(tmp_fd)
            tmp_fd = -1
            _publish_file_atomic(
                staging_dir_fd,
                tmp_name,
                dst_dir_fd,
                dest_name,
                overwrite=overwrite,
            )
            published = True
            return staged_st
        finally:
            if tmp_fd >= 0:
                _close_fd(tmp_fd)
            if not published:
                with contextlib.suppress(OSError):
                    os.unlink(tmp_name, dir_fd=staging_dir_fd)

    def list_entries(
        self,
        folder_id: str,
        raw_path: str = "",
        *,
        limit: int = 200,
        after: str | None = None,
        before: str | None = None,
        order: Literal["asc", "desc"] = "asc",
    ) -> SharedFolderPage:
        """List directory entries inside a shared folder with cursor pagination."""
        folder = self.get_folder(folder_id)
        with self._resolve_open(folder, raw_path, allow_root=True, must_exist=True) as target:
            if target.resolved_st is None or not stat.S_ISDIR(target.resolved_st.st_mode):
                raise OmnigentError(
                    f"Path {raw_path!r} is not a directory",
                    code=ErrorCode.INVALID_INPUT,
                )
            assert target.resolved_dir_fd is not None
            entries: list[SharedFolderEntry] = []
            prefix = f"{target.rel_path}/" if target.rel_path else ""
            forbidden_ids = self._staging_ids()
            try:
                with os.scandir(target.resolved_dir_fd) as it:
                    for dir_entry in it:
                        if _is_internal_name(dir_entry.name):
                            continue
                        try:
                            st = dir_entry.stat(follow_symlinks=False)
                        except OSError:
                            continue
                        if _stat_is_forbidden(st, forbidden_ids):
                            continue
                        rel_child = f"{prefix}{dir_entry.name}"
                        entries.append(_entry_from_stat(rel_child, dir_entry.name, st))
            except OSError as exc:
                raise OmnigentError(
                    f"Failed to list directory {raw_path!r}: {exc}",
                    code=ErrorCode.INVALID_INPUT,
                ) from exc

        reverse = order == "desc"
        entries.sort(key=lambda item: item.id, reverse=reverse)
        if after is not None:
            entries = [
                item for item in entries if (item.id < after if reverse else item.id > after)
            ]
        if before is not None:
            entries = [
                item for item in entries if (item.id > before if reverse else item.id < before)
            ]
        clamped_limit = max(1, min(limit, 1000))
        has_more = len(entries) > clamped_limit
        page_items = tuple(entries[:clamped_limit])
        return SharedFolderPage(
            folder_id=folder_id,
            path=target.rel_path,
            data=page_items,
            first_id=page_items[0].id if page_items else None,
            last_id=page_items[-1].id if page_items else None,
            has_more=has_more,
        )

    def _open_confined_regular_file(
        self,
        folder: ConfiguredSharedFolder,
        raw_path: str,
    ) -> tuple[str, Path, BinaryIO, os.stat_result]:
        with self._resolve_open(folder, raw_path, allow_root=False, must_exist=True) as target:
            if target.resolved_parent_fd is None:
                raise OmnigentError(
                    f"Path {raw_path!r} is a directory", code=ErrorCode.INVALID_INPUT
                )
            fd, st = _open_regular_fd_at(target.resolved_parent_fd, target.resolved_name)
            return target.rel_path, target.resolved_path, os.fdopen(fd, "rb"), st

    def read_content(
        self,
        folder_id: str,
        raw_path: str,
        *,
        max_bytes: int = _MAX_READ_BYTES,
        if_none_match: str | None = None,
    ) -> SharedFolderContent:
        """Read a confined file for JSON preview with ETag short-circuit."""
        folder = self.get_folder(folder_id)
        rel_path, resolved_path, fobj, st = self._open_confined_regular_file(folder, raw_path)
        try:
            etag = workspace_file_etag(st)
            if etag is not None and if_none_match_matches(if_none_match, etag):
                return SharedFolderContent(
                    folder_id=folder_id,
                    path=rel_path,
                    content_type=None,
                    bytes=st.st_size,
                    encoding="utf-8",
                    content="",
                    truncated=False,
                    etag=etag,
                    not_modified=True,
                )
            raw = fobj.read(max(max_bytes + 1, _BINARY_SNIFF_BYTES))
        finally:
            fobj.close()

        truncated = len(raw) > max_bytes
        capped = raw[:max_bytes]
        encoding, encoded_content = _decode_file_bytes(
            capped,
            total_size=st.st_size,
            truncated=truncated,
        )
        content_type, _ = mimetypes.guess_type(resolved_path.name)
        return SharedFolderContent(
            folder_id=folder_id,
            path=rel_path,
            content_type=content_type,
            bytes=len(capped),
            encoding=encoding,
            content=encoded_content,
            truncated=truncated,
            etag=etag,
        )

    def open_download(
        self,
        folder_id: str,
        raw_path: str,
    ) -> tuple[BinaryIO, Path, os.stat_result, str | None, str | None]:
        """Open a confined file descriptor and validators from one stat snapshot."""
        folder = self.get_folder(folder_id)
        _, resolved_path, fobj, st = self._open_confined_regular_file(folder, raw_path)
        return (
            fobj,
            resolved_path,
            st,
            workspace_file_etag(st),
            _etag_from_stat(st),
        )

    def _validate_upload_destination(
        self,
        root_fd: int,
        folder: ConfiguredSharedFolder,
        dest_parts: tuple[str, ...],
        rel_dest: str,
        *,
        overwrite: bool,
    ) -> tuple[int, Path, tuple[int, int]]:
        """Validate *dest_parts* including symlink targets and return owned parent fd + inode."""
        with _open_confined_from_root_fd(
            root_fd,
            folder.root,
            dest_parts,
            allow_root=False,
            must_exist=False,
            allow_dangling_target=True,
            forbidden_ids=self._staging_ids(),
        ) as dst:
            assert dst.leaf_parent_fd is not None and dst.leaf_parent_dir is not None
            if dst.leaf_st is not None:
                is_dir_target = stat.S_ISDIR(dst.leaf_st.st_mode) or (
                    dst.resolved_st is not None and stat.S_ISDIR(dst.resolved_st.st_mode)
                )
                if is_dir_target:
                    raise OmnigentError(
                        f"Destination {rel_dest!r} is a directory",
                        code=ErrorCode.CONFLICT,
                    )
                if not overwrite:
                    raise OmnigentError(
                        f"Destination {rel_dest!r} already exists",
                        code=ErrorCode.CONFLICT,
                    )
            parent_st = os.fstat(dst.leaf_parent_fd)
            return (
                os.dup(dst.leaf_parent_fd),
                dst.leaf_parent_dir,
                (parent_st.st_dev, parent_st.st_ino),
            )

    def prepare_upload_target(
        self,
        folder_id: str,
        dir_rel_path: str,
        filename: str | None,
        *,
        overwrite: bool = True,
    ) -> StagedUpload:
        """Validate destination dir + leaf and stage inside private staging dir."""
        folder = self.get_folder(folder_id)
        safe_name = validate_upload_filename(filename)
        dir_parts = validate_relative_path(dir_rel_path, allow_root=True)
        orig_dest_parts = (*dir_parts, safe_name)
        with self._folder_tree_lock(folder_id):
            root_fd = self._borrow_root_fd(folder)
            dest_dir_fd: int | None = None
            staging_dir_fd: int | None = None
            staging_anchor_fd: int | None = None
            staging_dir_id: tuple[int, int] | None = None
            temp_fd = -1
            temp_name = ""
            try:
                with _open_confined_from_root_fd(
                    root_fd,
                    folder.root,
                    dir_parts,
                    allow_root=True,
                    must_exist=True,
                    allow_dangling_target=False,
                    forbidden_ids=self._staging_ids(),
                ) as dest_dir:
                    if dest_dir.resolved_st is None or not stat.S_ISDIR(
                        dest_dir.resolved_st.st_mode
                    ):
                        raise OmnigentError(
                            f"Upload destination {dir_rel_path!r} is not a directory",
                            code=ErrorCode.INVALID_INPUT,
                        )
                    dir_rel = dest_dir.rel_path

                rel_dest = f"{dir_rel}/{safe_name}" if dir_rel else safe_name
                dest_dir_fd, resolved_dir_path, dest_dir_inode = self._validate_upload_destination(
                    root_fd, folder, orig_dest_parts, rel_dest, overwrite=overwrite
                )
                staging_dir_fd, staging_dir_path, staging_anchor_fd, staging_dir_id = (
                    self._open_staging_dir_for_parent(
                        root_fd, dest_dir_fd, folder, resolved_dir_path
                    )
                )
                temp_fd, temp_name, temp_path = _create_temp_file_at(
                    staging_dir_fd, staging_dir_path
                )
            except BaseException:
                if temp_fd >= 0:
                    _close_fd(temp_fd)
                if staging_dir_fd is not None and temp_name:
                    with contextlib.suppress(OSError):
                        os.unlink(temp_name, dir_fd=staging_dir_fd)
                _close_fd(dest_dir_fd)
                self._retire_nonroot_staging(
                    folder, staging_anchor_fd, staging_dir_fd, staging_dir_id
                )
                raise
            finally:
                _close_fd(root_fd)

            return StagedUpload(
                folder=folder,
                rel_dest=rel_dest,
                orig_dest_parts=orig_dest_parts,
                dest_dir_fd=dest_dir_fd,
                dest_dir_inode=dest_dir_inode,
                staging_dir_fd=staging_dir_fd,
                temp_fd=temp_fd,
                temp_name=temp_name,
                temp_path=temp_path,
                dest_name=safe_name,
                dest_path=resolved_dir_path / safe_name,
                overwrite=overwrite,
                staging_anchor_fd=staging_anchor_fd,
                staging_dir_id=staging_dir_id,
            )

    def abort_upload(self, staged: StagedUpload) -> None:
        """Unlink a staged upload relative to its private staging descriptor."""
        anchor_fd: int | None = None
        staging_fd: int | None = None
        staging_id = staged.staging_dir_id
        with staged._io_lock:
            if staged._closed or staged._finalized:
                return
            staged._closed = True
            if staged.staging_dir_fd >= 0:
                with contextlib.suppress(OSError):
                    os.unlink(staged.temp_name, dir_fd=staged.staging_dir_fd)
            _close_fd(staged.temp_fd)
            staged.temp_fd = -1
            staging_fd = staged.staging_dir_fd if staged.staging_dir_fd >= 0 else None
            staged.staging_dir_fd = -1
            _close_fd(staged.dest_dir_fd)
            staged.dest_dir_fd = -1
            anchor_fd = staged.staging_anchor_fd
            staged.staging_anchor_fd = None
        self._retire_nonroot_staging(staged.folder, anchor_fd, staging_fd, staging_id)

    def finalize_upload(self, staged: StagedUpload) -> tuple[SharedFolderEntry, bool]:
        """Re-validate original destination path, chown on temp fd, and publish atomically."""
        with staged._io_lock:
            if staged._closed or staged._finalized:
                raise OmnigentError(
                    "Upload staging handle is closed",
                    code=ErrorCode.INVALID_INPUT,
                )
            staged._finalized = True

        published = False
        root_fd: int | None = None
        dst_parent_fd: int | None = None
        try:
            with self._folder_tree_lock(staged.folder.folder_id):
                uid, gid = self._root_uid_gid(staged.folder)
                self._apply_ownership_fd(
                    fd=staged.temp_fd,
                    seam_path=staged.temp_path,
                    uid=uid,
                    gid=gid,
                )
                staged_st = os.fstat(staged.temp_fd)
                os.close(staged.temp_fd)
                staged.temp_fd = -1

                root_fd = self._borrow_root_fd(staged.folder)
                dst_parent_fd, _, dst_inode = self._validate_upload_destination(
                    root_fd,
                    staged.folder,
                    staged.orig_dest_parts,
                    staged.rel_dest,
                    overwrite=staged.overwrite,
                )
                if dst_inode != staged.dest_dir_inode:
                    raise OmnigentError(
                        "Upload destination directory changed during upload",
                        code=ErrorCode.CONFLICT,
                    )
                created = _publish_file_atomic(
                    staged.staging_dir_fd,
                    staged.temp_name,
                    dst_parent_fd,
                    staged.dest_name,
                    overwrite=staged.overwrite,
                )
                published = True
                return _entry_from_stat(staged.rel_dest, staged.dest_name, staged_st), created
        finally:
            _close_fd(dst_parent_fd)
            _close_fd(root_fd)
            if not published and staged.staging_dir_fd >= 0:
                with contextlib.suppress(OSError):
                    os.unlink(staged.temp_name, dir_fd=staged.staging_dir_fd)
            with staged._io_lock:
                anchor_fd = staged.staging_anchor_fd
                staged.staging_anchor_fd = None
                staging_fd = staged.staging_dir_fd if staged.staging_dir_fd >= 0 else None
                staged.staging_dir_fd = -1
                staging_id = staged.staging_dir_id
            staged.close_fds()
            self._retire_nonroot_staging(staged.folder, anchor_fd, staging_fd, staging_id)

    def mkdir(
        self,
        folder_id: str,
        raw_path: str,
        *,
        parents: bool = False,
    ) -> tuple[str, SharedFolderEntry]:
        """Create directory *raw_path* inside *folder_id* using verified descriptors."""
        folder = self.get_folder(folder_id)
        parts = validate_relative_path(raw_path, allow_root=False)
        rel_path = "/".join(parts)
        with self._folder_tree_lock(folder_id):
            forbidden_ids = self._staging_ids()
            uid, gid = self._root_uid_gid(folder)
            root_fd = self._borrow_root_fd(folder)
            dir_stack: list[tuple[int, str, Path]] = [(root_fd, "", folder.root)]
            try:
                if not parents:
                    _step_to_dir(
                        folder.root,
                        dir_stack,
                        parts[:-1],
                        hops=0,
                        forbidden_ids=forbidden_ids,
                    )
                    parent_fd, _, parent_path = dir_stack[-1]
                    leaf = parts[-1]
                    try:
                        os.mkdir(leaf, dir_fd=parent_fd)
                    except FileExistsError as exc:
                        raise OmnigentError(
                            f"Path {rel_path!r} already exists",
                            code=ErrorCode.ALREADY_EXISTS,
                        ) from exc
                    except FileNotFoundError as exc:
                        raise OmnigentError(
                            f"Parent directory for {rel_path!r} does not exist",
                            code=ErrorCode.NOT_FOUND,
                        ) from exc
                    except OSError as exc:
                        raise OmnigentError(
                            f"Failed to create directory {rel_path!r}: {exc}",
                            code=ErrorCode.INVALID_INPUT,
                        ) from exc
                    new_fd = _open_dir_fd(leaf, dir_fd=parent_fd, follow_symlinks=False)
                    try:
                        if _stat_is_forbidden(os.fstat(new_fd), forbidden_ids):
                            raise OmnigentError(
                                f"Reserved path segment {leaf!r}",
                                code=ErrorCode.INVALID_INPUT,
                            )
                        self._apply_ownership_fd(
                            fd=new_fd, seam_path=parent_path / leaf, uid=uid, gid=gid
                        )
                        st_final = os.fstat(new_fd)
                    finally:
                        _close_fd(new_fd)
                    return rel_path, _entry_from_stat(rel_path, leaf, st_final)

                hops = 0
                created_target = False
                for index, segment in enumerate(parts):
                    is_last = index == len(parts) - 1
                    cur_fd, _, cur_path = dir_stack[-1]
                    try:
                        st = _lstat_at(cur_fd, segment)
                    except FileNotFoundError:
                        try:
                            os.mkdir(segment, dir_fd=cur_fd)
                            created_target = is_last
                        except FileExistsError:
                            st = _lstat_at(cur_fd, segment)
                        else:
                            child_fd = _open_dir_fd(segment, dir_fd=cur_fd, follow_symlinks=False)
                            dir_stack.append((child_fd, segment, cur_path / segment))
                            if _stat_is_forbidden(os.fstat(child_fd), forbidden_ids):
                                raise OmnigentError(
                                    f"Reserved path segment {segment!r}",
                                    code=ErrorCode.INVALID_INPUT,
                                )
                            self._apply_ownership_fd(
                                fd=child_fd,
                                seam_path=cur_path / segment,
                                uid=uid,
                                gid=gid,
                            )
                            continue

                    if _stat_is_forbidden(st, forbidden_ids):
                        raise OmnigentError(
                            f"Reserved path segment {segment!r}", code=ErrorCode.INVALID_INPUT
                        )
                    if is_last:
                        raise OmnigentError(
                            f"Path {rel_path!r} already exists",
                            code=ErrorCode.ALREADY_EXISTS,
                        )
                    if stat.S_ISLNK(st.st_mode):
                        if hops >= _MAX_SYMLINK_HOPS:
                            raise OmnigentError(
                                "Too many levels of symbolic links",
                                code=ErrorCode.INVALID_INPUT,
                            )
                        link_raw = os.readlink(segment, dir_fd=cur_fd)
                        hops += 1
                        hops = _step_to_dir(
                            folder.root,
                            dir_stack,
                            _expand_symlink_tokens(folder.root, dir_stack, link_raw),
                            hops=hops,
                            forbidden_ids=forbidden_ids,
                        )
                    elif stat.S_ISDIR(st.st_mode):
                        child_fd = _open_dir_fd(segment, dir_fd=cur_fd, follow_symlinks=False)
                        dir_stack.append((child_fd, segment, cur_path / segment))
                        if _stat_is_forbidden(os.fstat(child_fd), forbidden_ids):
                            raise OmnigentError(
                                f"Reserved path segment {segment!r}", code=ErrorCode.INVALID_INPUT
                            )
                    else:
                        raise OmnigentError(
                            f"Path component {segment!r} is not a directory",
                            code=ErrorCode.INVALID_INPUT,
                        )

                if not created_target:  # pragma: no cover - guarded above
                    raise OmnigentError(
                        f"Path {rel_path!r} already exists", code=ErrorCode.ALREADY_EXISTS
                    )
                leaf_fd, leaf_name, _ = dir_stack[-1]
                return rel_path, _entry_from_stat(rel_path, leaf_name, os.fstat(leaf_fd))
            finally:
                for fd, _, _ in dir_stack:
                    _close_fd(fd)

    def move(
        self,
        folder_id: str,
        source: str,
        destination: str,
        *,
        on_conflict: Literal["fail", "replace"] = "fail",
    ) -> tuple[str, str, SharedFolderEntry]:
        """Move or rename *source* to *destination* inside *folder_id*."""
        folder = self.get_folder(folder_id)
        with (
            self._folder_tree_lock(folder_id),
            self._resolve_open(
                folder, source, allow_root=False, must_exist=True, allow_dangling_target=True
            ) as src,
            self._resolve_open(
                folder,
                destination,
                allow_root=False,
                must_exist=False,
                allow_dangling_target=True,
            ) as dst,
        ):
            assert src.leaf_parent_fd is not None and src.leaf_st is not None
            assert dst.leaf_parent_fd is not None
            src_is_dir = stat.S_ISDIR(src.leaf_st.st_mode)
            if src_is_dir:
                dst_parent_rel = dst.resolved_parts[:-1]
                src_resolved_parts = src.resolved_parts
                if dst_parent_rel[: len(src_resolved_parts)] == src_resolved_parts:
                    raise OmnigentError(
                        "Cannot move a directory inside itself",
                        code=ErrorCode.INVALID_INPUT,
                    )

            if on_conflict == "fail":
                if dst.leaf_st is not None:
                    raise OmnigentError(
                        f"Destination {dst.rel_path!r} already exists",
                        code=ErrorCode.CONFLICT,
                    )
                try:
                    _rename_no_replace(
                        src.leaf_parent_fd,
                        src.leaf_name,
                        dst.leaf_parent_fd,
                        dst.leaf_name,
                    )
                except OSError as exc:
                    if exc.errno in (errno.EEXIST, errno.ENOTEMPTY):
                        raise OmnigentError(
                            f"Destination {dst.rel_path!r} already exists",
                            code=ErrorCode.CONFLICT,
                        ) from exc
                    raise OmnigentError(
                        f"Failed to move entry: {exc}", code=ErrorCode.INVALID_INPUT
                    ) from exc
            else:
                if dst.leaf_st is not None:
                    dst_is_dir = stat.S_ISDIR(dst.leaf_st.st_mode)
                    if src_is_dir != dst_is_dir:
                        raise OmnigentError(
                            "Cannot overwrite entry with a different type",
                            code=ErrorCode.CONFLICT,
                        )
                    if dst_is_dir:
                        check_fd = _open_dir_fd(
                            dst.leaf_name, dir_fd=dst.leaf_parent_fd, follow_symlinks=False
                        )
                        try:
                            with os.scandir(check_fd) as it:
                                if any(True for _ in it):
                                    raise OmnigentError(
                                        f"Cannot replace non-empty directory {dst.rel_path!r}",
                                        code=ErrorCode.CONFLICT,
                                    )
                        finally:
                            _close_fd(check_fd)
                try:
                    os.rename(
                        src.leaf_name,
                        dst.leaf_name,
                        src_dir_fd=src.leaf_parent_fd,
                        dst_dir_fd=dst.leaf_parent_fd,
                    )
                except OSError as exc:
                    if exc.errno in (errno.ENOTEMPTY, errno.EEXIST, errno.EISDIR, errno.ENOTDIR):
                        raise OmnigentError(
                            f"Cannot replace destination {dst.rel_path!r}: {exc}",
                            code=ErrorCode.CONFLICT,
                        ) from exc
                    raise OmnigentError(
                        f"Failed to move entry: {exc}", code=ErrorCode.INVALID_INPUT
                    ) from exc

            st_final = _lstat_at(dst.leaf_parent_fd, dst.leaf_name)
            return (
                src.rel_path,
                dst.rel_path,
                _entry_from_stat(dst.rel_path, dst.leaf_name, st_final),
            )

    def _write_staged_tree_file(
        self,
        src_fd: int,
        dst_dir_fd: int,
        dst_dir_path: Path,
        entry_name: str,
        *,
        uid: int,
        gid: int,
    ) -> None:
        out_fd = os.open(
            entry_name,
            os.O_CREAT | os.O_EXCL | os.O_RDWR | _O_NOFOLLOW | _O_CLOEXEC,
            0o600,
            dir_fd=dst_dir_fd,
        )
        try:
            _copy_fd_chunks(src_fd, out_fd)
            self._apply_ownership_fd(
                fd=out_fd, seam_path=dst_dir_path / entry_name, uid=uid, gid=gid
            )
        finally:
            _close_fd(out_fd)

    def _copy_dir_tree_staged(
        self,
        folder: ConfiguredSharedFolder,
        root_fd: int,
        src_dir_fd: int,
        src_parts: tuple[str, ...],
        dst_dir_fd: int,
        dst_dir_path: Path,
        *,
        uid: int,
        gid: int,
        visited: set[tuple[int, int]],
    ) -> None:
        """Recursively copy a verified directory subtree into an exclusive staging dir."""
        dir_st = os.fstat(src_dir_fd)
        key = (dir_st.st_dev, dir_st.st_ino)
        if key in visited:
            raise OmnigentError(
                "Cannot copy directory containing symbolic link cycle",
                code=ErrorCode.INVALID_INPUT,
            )
        next_visited = {*visited, key}
        self._apply_ownership_fd(fd=dst_dir_fd, seam_path=dst_dir_path, uid=uid, gid=gid)

        with os.scandir(src_dir_fd) as it:
            entries = sorted(it, key=lambda item: item.name)
        forbidden_ids = self._staging_ids()
        for entry in entries:
            if _is_internal_name(entry.name):
                continue
            l_st = entry.stat(follow_symlinks=False)
            if _stat_is_forbidden(l_st, forbidden_ids):
                continue
            if stat.S_ISLNK(l_st.st_mode):
                child_rel = "/".join((*src_parts, entry.name))
                with _open_confined_from_root_fd(
                    root_fd,
                    folder.root,
                    validate_relative_path(child_rel, allow_root=False),
                    allow_root=False,
                    must_exist=True,
                    allow_dangling_target=False,
                    forbidden_ids=forbidden_ids,
                ) as target:
                    if target.resolved_st is None:  # pragma: no cover
                        raise OmnigentError(
                            f"Path not found: {child_rel!r}", code=ErrorCode.NOT_FOUND
                        )
                    if stat.S_ISDIR(target.resolved_st.st_mode):
                        assert target.resolved_dir_fd is not None
                        os.mkdir(entry.name, dir_fd=dst_dir_fd)
                        sub_dst_fd = _open_dir_fd(
                            entry.name, dir_fd=dst_dir_fd, follow_symlinks=False
                        )
                        try:
                            self._copy_dir_tree_staged(
                                folder,
                                root_fd,
                                target.resolved_dir_fd,
                                target.resolved_parts,
                                sub_dst_fd,
                                dst_dir_path / entry.name,
                                uid=uid,
                                gid=gid,
                                visited=next_visited,
                            )
                        finally:
                            _close_fd(sub_dst_fd)
                    else:
                        assert target.resolved_parent_fd is not None
                        src_file_fd, _ = _open_regular_fd_at(
                            target.resolved_parent_fd, target.resolved_name
                        )
                        try:
                            self._write_staged_tree_file(
                                src_file_fd,
                                dst_dir_fd,
                                dst_dir_path,
                                entry.name,
                                uid=uid,
                                gid=gid,
                            )
                        finally:
                            _close_fd(src_file_fd)
            elif stat.S_ISDIR(l_st.st_mode):
                sub_src_fd = _open_dir_fd(entry.name, dir_fd=src_dir_fd, follow_symlinks=False)
                if _stat_is_forbidden(os.fstat(sub_src_fd), forbidden_ids):
                    _close_fd(sub_src_fd)
                    continue
                os.mkdir(entry.name, dir_fd=dst_dir_fd)
                sub_dst_fd = _open_dir_fd(entry.name, dir_fd=dst_dir_fd, follow_symlinks=False)
                try:
                    self._copy_dir_tree_staged(
                        folder,
                        root_fd,
                        sub_src_fd,
                        (*src_parts, entry.name),
                        sub_dst_fd,
                        dst_dir_path / entry.name,
                        uid=uid,
                        gid=gid,
                        visited=next_visited,
                    )
                finally:
                    _close_fd(sub_src_fd)
                    _close_fd(sub_dst_fd)
            elif stat.S_ISREG(l_st.st_mode):
                src_file_fd, _ = _open_regular_fd_at(src_dir_fd, entry.name)
                try:
                    self._write_staged_tree_file(
                        src_file_fd,
                        dst_dir_fd,
                        dst_dir_path,
                        entry.name,
                        uid=uid,
                        gid=gid,
                    )
                finally:
                    _close_fd(src_file_fd)
            else:
                raise OmnigentError(
                    f"Cannot copy special entry {entry.name!r}",
                    code=ErrorCode.INVALID_INPUT,
                )

    def copy(
        self,
        folder_id: str,
        source: str,
        destination: str,
        *,
        on_conflict: Literal["fail", "replace"] = "fail",
    ) -> tuple[str, str, SharedFolderEntry]:
        """Copy file or directory from *source* to *destination* inside *folder_id*."""
        folder = self.get_folder(folder_id)
        with self._folder_tree_lock(folder_id):
            uid, gid = self._root_uid_gid(folder)
            root_fd = self._borrow_root_fd(folder)
            staging_dir_fd: int | None = None
            staging_anchor_fd: int | None = None
            staging_dir_id: tuple[int, int] | None = None
            try:
                root_st = os.fstat(root_fd)
                root_id = (root_st.st_dev, root_st.st_ino)
                forbidden_ids = self._staging_ids()
                with (
                    _open_confined_from_root_fd(
                        root_fd,
                        folder.root,
                        validate_relative_path(source, allow_root=False),
                        allow_root=False,
                        must_exist=True,
                        allow_dangling_target=False,
                        forbidden_ids=forbidden_ids,
                    ) as src,
                    _open_confined_from_root_fd(
                        root_fd,
                        folder.root,
                        validate_relative_path(destination, allow_root=False),
                        allow_root=False,
                        must_exist=False,
                        allow_dangling_target=True,
                        forbidden_ids=forbidden_ids,
                    ) as dst,
                ):
                    if src.resolved_st is None:  # pragma: no cover
                        raise OmnigentError(
                            f"Path not found: {source!r}", code=ErrorCode.NOT_FOUND
                        )
                    assert dst.leaf_parent_fd is not None and dst.leaf_parent_dir is not None

                    src_is_dir = stat.S_ISDIR(src.resolved_st.st_mode)
                    if src_is_dir:
                        dst_parent_rel = dst.resolved_parts[:-1]
                        if dst_parent_rel[: len(src.resolved_parts)] == src.resolved_parts:
                            raise OmnigentError(
                                "Cannot copy a directory inside itself",
                                code=ErrorCode.INVALID_INPUT,
                            )

                    if dst.leaf_st is not None:
                        if on_conflict == "fail":
                            raise OmnigentError(
                                f"Destination {dst.rel_path!r} already exists",
                                code=ErrorCode.CONFLICT,
                            )
                        dst_is_dir = stat.S_ISDIR(dst.leaf_st.st_mode)
                        if src_is_dir != dst_is_dir:
                            raise OmnigentError(
                                "Cannot overwrite entry with a different type",
                                code=ErrorCode.CONFLICT,
                            )
                        if dst_is_dir:
                            check_fd = _open_dir_fd(
                                dst.leaf_name, dir_fd=dst.leaf_parent_fd, follow_symlinks=False
                            )
                            try:
                                with os.scandir(check_fd) as it:
                                    if any(True for _ in it):
                                        raise OmnigentError(
                                            f"Cannot replace non-empty directory {dst.rel_path!r}",
                                            code=ErrorCode.CONFLICT,
                                        )
                            finally:
                                _close_fd(check_fd)

                    (
                        staging_dir_fd,
                        staging_dir_path,
                        staging_anchor_fd,
                        staging_dir_id,
                    ) = self._open_staging_dir_for_parent(
                        root_fd, dst.leaf_parent_fd, folder, dst.leaf_parent_dir
                    )
                    if not src_is_dir:
                        assert src.resolved_parent_fd is not None
                        src_file_fd, _ = _open_regular_fd_at(
                            src.resolved_parent_fd, src.resolved_name
                        )
                        try:
                            st_final = self._copy_regular_fd_staged(
                                src_file_fd,
                                staging_dir_fd,
                                staging_dir_path,
                                dst.leaf_parent_fd,
                                dst.leaf_name,
                                uid=uid,
                                gid=gid,
                                overwrite=on_conflict == "replace",
                            )
                        finally:
                            _close_fd(src_file_fd)
                        return (
                            src.rel_path,
                            dst.rel_path,
                            _entry_from_stat(dst.rel_path, dst.leaf_name, st_final),
                        )

                    assert src.resolved_dir_fd is not None
                    staging_name = f"dir-{uuid.uuid4().hex[:12]}"
                    os.mkdir(staging_name, dir_fd=staging_dir_fd)
                    staging_fd = _open_dir_fd(
                        staging_name, dir_fd=staging_dir_fd, follow_symlinks=False
                    )
                    published = False
                    try:
                        self._copy_dir_tree_staged(
                            folder,
                            root_fd,
                            src.resolved_dir_fd,
                            src.resolved_parts,
                            staging_fd,
                            staging_dir_path / staging_name,
                            uid=uid,
                            gid=gid,
                            visited=set(),
                        )
                        dir_final_st = os.fstat(staging_fd)
                        _close_fd(staging_fd)
                        staging_fd = -1
                        if on_conflict == "fail":
                            try:
                                _rename_no_replace(
                                    staging_dir_fd,
                                    staging_name,
                                    dst.leaf_parent_fd,
                                    dst.leaf_name,
                                )
                            except OSError as exc:
                                if exc.errno in (errno.EEXIST, errno.ENOTEMPTY):
                                    raise OmnigentError(
                                        f"Destination {dst.rel_path!r} already exists",
                                        code=ErrorCode.CONFLICT,
                                    ) from exc
                                raise OmnigentError(
                                    f"Failed to publish copied directory: {exc}",
                                    code=ErrorCode.INVALID_INPUT,
                                ) from exc
                        else:
                            try:
                                os.rename(
                                    staging_name,
                                    dst.leaf_name,
                                    src_dir_fd=staging_dir_fd,
                                    dst_dir_fd=dst.leaf_parent_fd,
                                )
                            except OSError as exc:
                                if exc.errno in (
                                    errno.ENOTEMPTY,
                                    errno.EEXIST,
                                    errno.EISDIR,
                                    errno.ENOTDIR,
                                ):
                                    raise OmnigentError(
                                        f"Cannot replace destination {dst.rel_path!r}: {exc}",
                                        code=ErrorCode.CONFLICT,
                                    ) from exc
                                raise OmnigentError(
                                    f"Failed to publish copied directory: {exc}",
                                    code=ErrorCode.INVALID_INPUT,
                                ) from exc
                        published = True
                    finally:
                        if staging_fd >= 0:
                            _close_fd(staging_fd)
                        if not published:
                            with contextlib.suppress(OSError):
                                _rmtree_at(root_id, staging_dir_fd, staging_name)

                    return (
                        src.rel_path,
                        dst.rel_path,
                        _entry_from_stat(dst.rel_path, dst.leaf_name, dir_final_st),
                    )
            finally:
                self._retire_nonroot_staging(
                    folder, staging_anchor_fd, staging_dir_fd, staging_dir_id
                )
                _close_fd(root_fd)

    def delete_entry(
        self,
        folder_id: str,
        raw_path: str,
        *,
        recursive: bool = False,
    ) -> SharedFolderDeleteResult:
        """Delete a confined file, symlink, or directory via descriptor-relative ops."""
        folder = self.get_folder(folder_id)
        with self._folder_tree_lock(folder_id):
            root_fd = self._borrow_root_fd(folder)
            try:
                root_st = os.fstat(root_fd)
                root_id = (root_st.st_dev, root_st.st_ino)
                with _open_confined_from_root_fd(
                    root_fd,
                    folder.root,
                    validate_relative_path(raw_path, allow_root=False),
                    allow_root=False,
                    must_exist=True,
                    allow_dangling_target=True,
                    forbidden_ids=self._staging_ids(),
                ) as target:
                    assert target.leaf_parent_fd is not None and target.leaf_st is not None
                    st = target.leaf_st
                    entry_type = _entry_type_from_stat(st)

                    if entry_type != "directory":
                        try:
                            os.unlink(target.leaf_name, dir_fd=target.leaf_parent_fd)
                        except FileNotFoundError as exc:
                            raise OmnigentError(
                                f"Path not found: {target.rel_path!r}",
                                code=ErrorCode.NOT_FOUND,
                            ) from exc
                        except OSError as exc:
                            raise OmnigentError(
                                f"Failed to delete {target.rel_path!r}: {exc}",
                                code=ErrorCode.INVALID_INPUT,
                            ) from exc
                        return SharedFolderDeleteResult(
                            folder_id=folder_id,
                            path=target.rel_path,
                            entry_type=entry_type,
                            bytes_deleted=st.st_size if entry_type == "file" else None,
                            entries_deleted=1,
                        )

                    if not recursive:
                        assert target.resolved_dir_fd is not None
                        with os.scandir(target.resolved_dir_fd) as it:
                            if any(True for _ in it):
                                raise OmnigentError(
                                    f"Directory {target.rel_path!r} is not empty; "
                                    "pass recursive=true to delete",
                                    code=ErrorCode.CONFLICT,
                                )
                        os.close(target.resolved_dir_fd)
                        target.resolved_dir_fd = None
                        os.rmdir(target.leaf_name, dir_fd=target.leaf_parent_fd)
                        return SharedFolderDeleteResult(
                            folder_id=folder_id,
                            path=target.rel_path,
                            entry_type="directory",
                            bytes_deleted=0,
                            entries_deleted=1,
                        )

                    if target.resolved_dir_fd is not None:
                        os.close(target.resolved_dir_fd)
                        target.resolved_dir_fd = None
                    bytes_deleted, entries_deleted = _rmtree_at(
                        root_id, target.leaf_parent_fd, target.leaf_name
                    )
                    return SharedFolderDeleteResult(
                        folder_id=folder_id,
                        path=target.rel_path,
                        entry_type="directory",
                        bytes_deleted=bytes_deleted,
                        entries_deleted=entries_deleted,
                    )
            finally:
                _close_fd(root_fd)

    def search_entries(
        self,
        folder_id: str,
        raw_path: str = "",
        *,
        query: str,
        include: Iterable[str] | None = None,
        exclude: Iterable[str] | None = None,
        limit: int = _MAX_SEARCH_LIMIT,
    ) -> SharedFolderSearchResult:
        """Search recursively by name/path substring and glob filters (folders included)."""
        folder = self.get_folder(folder_id)
        forbidden_ids = self._staging_ids()
        root_fd = self._borrow_root_fd(folder)
        try:
            with _open_confined_from_root_fd(
                root_fd,
                folder.root,
                validate_relative_path(raw_path, allow_root=True),
                allow_root=True,
                must_exist=True,
                allow_dangling_target=False,
                forbidden_ids=forbidden_ids,
            ) as base_target:
                if base_target.resolved_st is None or not stat.S_ISDIR(
                    base_target.resolved_st.st_mode
                ):
                    raise OmnigentError(
                        f"Search path {raw_path!r} is not a directory",
                        code=ErrorCode.INVALID_INPUT,
                    )
                base_rel = base_target.rel_path
                base_parts = base_target.parts
                base_resolved_parts = base_target.resolved_parts
                base_inode = (base_target.resolved_st.st_dev, base_target.resolved_st.st_ino)

            q = query.strip().lower()
            clamped_limit = max(1, min(limit, _MAX_SEARCH_LIMIT))
            if not q or _has_git_segment(base_parts) or _has_git_segment(base_resolved_parts):
                return SharedFolderSearchResult(
                    folder_id=folder_id,
                    base=base_rel,
                    data=(),
                    has_more=False,
                    truncated=False,
                )

            include_globs = [glob for item in (include or ()) for glob in split_glob_list(item)]
            exclude_globs = [glob for item in (exclude or ()) for glob in split_glob_list(item)]
            include_regexes = [
                re.compile(_glob_to_regex(pat), re.IGNORECASE) for pat in include_globs
            ]
            exclude_regexes = [
                re.compile(_glob_to_regex(pat), re.IGNORECASE) for pat in exclude_globs
            ]

            base_prefix = f"{base_rel}/" if base_rel else ""
            results: list[SharedFolderEntry] = []
            deferred: deque[tuple[tuple[str, ...], tuple[int, int], str]] = deque()
            scanned = 0
            truncated = False
            stop = False
            visited: set[tuple[int, int]] = {base_inode}
            seen_matched_files: set[tuple[int, int]] = set()

            def _record_if_match(
                rel_from_base: str, name: str, st: os.stat_result, is_dir: bool
            ) -> None:
                if exclude_regexes and any(rx.match(rel_from_base) for rx in exclude_regexes):
                    return
                if include_regexes and not any(rx.match(rel_from_base) for rx in include_regexes):
                    return
                if q not in rel_from_base.lower():
                    return
                if not is_dir and st.st_ino != 0:
                    file_key = (st.st_dev, st.st_ino)
                    if file_key in seen_matched_files:
                        return
                    seen_matched_files.add(file_key)
                folder_rel = f"{base_prefix}{rel_from_base}"
                entry_type: EntryType = "directory" if is_dir else _entry_type_from_stat(st)
                results.append(
                    SharedFolderEntry(
                        id=folder_rel,
                        name=name,
                        path=folder_rel,
                        type=entry_type,
                        bytes=st.st_size if entry_type == "file" else None,
                        modified_at=int(st.st_mtime),
                    )
                )

            def _scan(
                start_parts: tuple[str, ...],
                start_inode: tuple[int, int],
                start_prefix: str,
                *,
                defer_depri: bool,
            ) -> None:
                nonlocal scanned, truncated, stop
                queue: deque[tuple[tuple[str, ...], tuple[int, int], str]] = deque(
                    [(start_parts, start_inode, start_prefix)]
                )
                while queue and not stop:
                    cur_parts, cur_inode, cur_rel_prefix = queue.popleft()
                    try:
                        cur_fd = _open_no_symlinks_from_root(root_fd, cur_parts)
                    except OSError:
                        continue
                    try:
                        cur_st = os.fstat(cur_fd)
                        if (cur_st.st_dev, cur_st.st_ino) != cur_inode:
                            continue
                        with os.scandir(cur_fd) as it:
                            raw_items = sorted(it, key=lambda item: item.name)
                        items: list[tuple[str, os.stat_result]] = []
                        for item in raw_items:
                            if _is_internal_name(item.name):
                                continue
                            with contextlib.suppress(OSError):
                                items.append((item.name, item.stat(follow_symlinks=False)))
                    except OSError:
                        continue
                    finally:
                        _close_fd(cur_fd)

                    subdirs: list[
                        tuple[tuple[str, ...], tuple[int, int], str, str, os.stat_result, bool]
                    ] = []
                    files: list[tuple[str, str, os.stat_result]] = []
                    for item_name, l_st in items:
                        if item_name == ".git" or _is_internal_name(item_name):
                            continue
                        if _stat_is_forbidden(l_st, forbidden_ids):
                            continue
                        item_rel = f"{cur_rel_prefix}{item_name}"

                        if stat.S_ISLNK(l_st.st_mode):
                            try:
                                link_parts = (*cur_parts, item_name)
                                with _open_confined_from_root_fd(
                                    root_fd,
                                    folder.root,
                                    link_parts,
                                    allow_root=False,
                                    must_exist=True,
                                    allow_dangling_target=False,
                                    forbidden_ids=forbidden_ids,
                                ) as resolved_item:
                                    if resolved_item.resolved_st is None:
                                        continue
                                    t_st = resolved_item.resolved_st
                                    target_parts = resolved_item.resolved_parts
                            except (OmnigentError, OSError):
                                continue
                            if (
                                _has_git_segment(target_parts)
                                or any(_is_internal_name(seg) for seg in target_parts)
                                or _stat_is_forbidden(t_st, forbidden_ids)
                            ):
                                continue
                            if stat.S_ISDIR(t_st.st_mode):
                                if exclude_regexes and any(
                                    rx.match(item_rel) for rx in exclude_regexes
                                ):
                                    continue
                                key = (t_st.st_dev, t_st.st_ino)
                                if key in visited:
                                    continue
                                visited.add(key)
                                subdirs.append(
                                    (target_parts, key, item_rel, item_name, t_st, True)
                                )
                            else:
                                files.append((item_rel, item_name, t_st))
                        elif stat.S_ISDIR(l_st.st_mode):
                            if exclude_regexes and any(
                                rx.match(item_rel) for rx in exclude_regexes
                            ):
                                continue
                            key = (l_st.st_dev, l_st.st_ino)
                            if key in visited:
                                continue
                            visited.add(key)
                            subdirs.append(
                                ((*cur_parts, item_name), key, item_rel, item_name, l_st, False)
                            )
                        else:
                            files.append((item_rel, item_name, l_st))

                    for (
                        sub_parts,
                        sub_inode,
                        sub_rel,
                        sub_name,
                        sub_st,
                        is_symlink,
                    ) in subdirs:
                        scanned += 1
                        if scanned > _SEARCH_SCAN_BUDGET:
                            truncated = True
                            stop = True
                            return
                        _record_if_match(sub_rel, sub_name, sub_st, True)
                        if (
                            defer_depri
                            and sub_name in _DEFAULT_DEPRIORITIZED_DIRS
                            and not is_symlink
                        ):
                            deferred.append((sub_parts, sub_inode, f"{sub_rel}/"))
                        else:
                            queue.append((sub_parts, sub_inode, f"{sub_rel}/"))

                    for file_rel, file_name, file_st in files:
                        scanned += 1
                        if scanned > _SEARCH_SCAN_BUDGET:
                            truncated = True
                            stop = True
                            return
                        _record_if_match(file_rel, file_name, file_st, False)

            _scan(base_resolved_parts, base_inode, "", defer_depri=True)
            while deferred and not stop:
                depri_parts, depri_inode, depri_prefix = deferred.popleft()
                _scan(depri_parts, depri_inode, depri_prefix, defer_depri=False)

            results.sort(key=lambda item: item.path)
            over_limit = len(results) > clamped_limit
            if over_limit:
                truncated = True
            page = tuple(results[:clamped_limit])
            return SharedFolderSearchResult(
                folder_id=folder_id,
                base=base_rel,
                data=page,
                has_more=over_limit,
                truncated=truncated,
            )
        finally:
            _close_fd(root_fd)
