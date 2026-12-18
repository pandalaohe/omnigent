"""Descriptor-confined workspace and shared-folder mutations."""

from __future__ import annotations

import base64
import contextlib
import ctypes
import errno
import hashlib
import json
import ntpath
import os
import shutil
import stat
import sys
import time
import uuid
from collections import deque
from collections.abc import Callable, Generator, Iterator, Sequence
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import Any, BinaryIO, Literal, cast

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.native.owner_claim import current_boot_id

ConflictChoice = Literal["skip", "keep_both", "replace"]
CHUNK_BYTES = 64 * 1024
STAGING_PREFIX = ".omnigent-tmp-"
_DIR_FLAGS = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
_READ_FLAGS = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
_SAFE_DESCRIPTORS = bool(
    getattr(os, "O_NOFOLLOW", 0)
    and getattr(os, "O_DIRECTORY", 0)
    and shutil.rmtree.avoids_symlink_attacks
)


def invalid(message: str) -> OmnigentError:
    return OmnigentError(message, code=ErrorCode.INVALID_INPUT)


def conflict(message: str) -> OmnigentError:
    return OmnigentError(message, code=ErrorCode.CONFLICT)


def conflict_choice(value: object) -> ConflictChoice:
    if value not in ("skip", "keep_both", "replace"):
        raise invalid("Invalid conflict policy")
    return cast(ConflictChoice, value)


def file_parts(path: object) -> tuple[str, ...]:
    if not isinstance(path, str) or "\0" in path or "\\" in path or ntpath.splitdrive(path)[0]:
        raise invalid("Expected a relative file path")
    parts = tuple(path.rstrip("/").split("/"))
    if any(
        not name or name in {".", ".."} or name.lower().startswith(STAGING_PREFIX)
        for name in parts
    ):
        raise invalid("Expected a non-root relative file path without reserved components")
    return parts


def rename_no_replace(src_fd: int, src: str, dst_fd: int, dst: str) -> None:
    """Publish an entry atomically while allowing a concurrent creator to win."""
    libc = ctypes.CDLL(None, use_errno=True)
    if sys.platform == "darwin":
        rename = getattr(libc, "renameatx_np", None)
        flag = 4  # RENAME_EXCL
    elif sys.platform.startswith("linux"):
        rename = getattr(libc, "renameat2", None)
        flag = 1  # RENAME_NOREPLACE
    else:
        rename = None
    if rename is None:
        raise OSError(errno.ENOTSUP, "Atomic no-replace rename is unavailable")
    rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    rename.restype = ctypes.c_int
    if rename(src_fd, os.fsencode(src), dst_fd, os.fsencode(dst), flag) != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), src, None, dst)


def _identity(info: os.stat_result) -> tuple[int, int]:
    return info.st_dev, info.st_ino


@cache
def filesystem_identity_domain() -> str | None:
    """Scope inode numbers to a kernel boot without relaying its raw identifier."""
    if sys.platform.startswith("linux"):
        boot_id = current_boot_id()
        return hashlib.sha256(boot_id.encode()).hexdigest() if boot_id else None
    if sys.platform == "darwin":
        sysctl = getattr(ctypes.CDLL(None, use_errno=True), "sysctlbyname", None)
        if sysctl is None:
            return None
        sysctl.argtypes = [
            ctypes.c_char_p,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_size_t),
            ctypes.c_void_p,
            ctypes.c_size_t,
        ]
        sysctl.restype = ctypes.c_int
        buffer = ctypes.create_string_buffer(64)
        length = ctypes.c_size_t(len(buffer))
        if (
            sysctl(b"kern.bootsessionuuid", buffer, ctypes.byref(length), None, 0) == 0
            and buffer.value
        ):
            return hashlib.sha256(buffer.value).hexdigest()
    return None


def _version(info: os.stat_result) -> tuple[int, ...]:
    return (*_identity(info), info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def fd_mount_key(fd: int) -> tuple[int, int | None]:
    """Return the device and, on Linux, the mount ID including bind mounts."""
    device = os.fstat(fd).st_dev
    if sys.platform.startswith("linux"):
        with (
            contextlib.suppress(OSError, ValueError),
            open(f"/proc/self/fdinfo/{fd}", encoding="utf-8") as info,
        ):
            for line in info:
                if line.startswith("mnt_id:"):
                    return device, int(line.split(":", 1)[1])
    return device, None


def _require_same_mount(fd: int, mount: tuple[int, int | None]) -> None:
    if sys.platform.startswith("linux") and mount[1] is None:
        raise invalid("Cannot establish mount identity for file mutations")
    if fd_mount_key(fd) != mount:
        raise invalid("File mutations cannot traverse a mount point")


def _lstat(parent: int, name: str) -> os.stat_result | None:
    try:
        return os.stat(name, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        return None


def _kind(info: os.stat_result) -> Literal["file", "directory"]:
    if stat.S_ISREG(info.st_mode):
        return "file"
    if stat.S_ISDIR(info.st_mode):
        return "directory"
    raise invalid("Symbolic links and special entries are unsupported for file mutations")


def _has_ancestor(fd: int, identity: tuple[int, int]) -> bool:
    current = os.dup(fd)
    try:
        for _ in range(512):
            here = _identity(os.fstat(current))
            if here == identity:
                return True
            parent = os.open("..", _DIR_FLAGS, dir_fd=current)
            os.close(current)
            current = parent
            if _identity(os.fstat(current)) == here:
                break
        return False
    finally:
        os.close(current)


@contextlib.contextmanager
def _private_stage(_root: int, parent: int, path: Path) -> Iterator[tuple[int, Path]]:
    name = STAGING_PREFIX + uuid.uuid4().hex
    os.mkdir(name, mode=0o700, dir_fd=parent)
    try:
        fd = os.open(name, _DIR_FLAGS, dir_fd=parent)
        try:
            yield fd, path / name
        finally:
            os.close(fd)
    finally:
        with contextlib.suppress(OSError):
            os.rmdir(name, dir_fd=parent)


@dataclass
class FileRoot:
    """A filesystem root, with the caller's policy and optional shared staging hooks."""

    path: Path
    open_root: Callable[[], int]
    authorize: Callable[[Path, bool], None]
    stage: Callable[[int, int, Path], contextlib.AbstractContextManager[tuple[int, Path]]] = (
        _private_stage
    )
    chown: Callable[[int, Path], None] | None = None
    forbidden: Callable[[os.stat_result], bool] | None = None

    @contextlib.contextmanager
    def parent(self, parts: Sequence[str]) -> Iterator[tuple[int, int]]:
        if not _SAFE_DESCRIPTORS:
            raise OmnigentError(
                "Safe file mutations are unavailable on this platform", code=ErrorCode.FORBIDDEN
            )
        root = self.open_root()
        parent = os.dup(root)
        try:
            for name in parts:
                child = os.open(name, _DIR_FLAGS, dir_fd=parent)
                os.close(parent)
                parent = child
                self.check(os.fstat(parent))
            yield root, parent
        finally:
            os.close(parent)
            os.close(root)

    def check(self, info: os.stat_result) -> None:
        if self.forbidden is not None and self.forbidden(info):
            raise invalid("Path names an internal staging directory")

    def mkdir(self, path: str, *, parents: bool) -> None:
        parts = file_parts(path)
        self.authorize(self.path.joinpath(*parts), True)
        if not parents:
            with self.parent(parts[:-1]) as (root, parent):
                _require_beneath(root, parent)
                os.mkdir(parts[-1], dir_fd=parent)
            return

        with self.parent(()) as (root, parent):
            current = os.dup(parent)
            try:
                for depth, name in enumerate(parts, 1):
                    _require_beneath(root, current)
                    info = _lstat(current, name)
                    if info is None:
                        self.authorize(self.path.joinpath(*parts[:depth]), True)
                        os.mkdir(name, dir_fd=current)
                    elif _kind(info) != "directory":
                        raise conflict("An entry already exists at the directory path")
                    child = os.open(name, _DIR_FLAGS, dir_fd=current)
                    os.close(current)
                    current = child
                    self.check(os.fstat(current))
            finally:
                os.close(current)


def _require_beneath(root: int, parent: int) -> None:
    if not _has_ancestor(parent, _identity(os.fstat(root))):
        raise conflict("Directory changed during the operation")


def _source_stat(root: FileRoot, parent: int, name: str) -> os.stat_result:
    info = os.stat(name, dir_fd=parent, follow_symlinks=False)
    root.check(info)
    _kind(info)
    return info


def _target_name(
    root: FileRoot,
    parent: int,
    parts: tuple[str, ...],
    choice: ConflictChoice,
    kind: str,
    source_id: tuple[int, int] | None,
) -> str:
    name = parts[-1]
    stem, suffix = os.path.splitext(name) if kind == "file" else (name, "")
    for number in range(1, 10001):
        candidate = name if number == 1 else f"{stem} ({number}){suffix}"
        root.authorize(root.path.joinpath(*parts[:-1], candidate), True)
        existing = _lstat(parent, candidate)
        if existing is None:
            return candidate
        root.check(existing)
        if choice == "keep_both":
            continue
        if choice == "skip":
            raise conflict(f"Destination {candidate!r} already exists")
        if source_id == _identity(existing):
            raise invalid("Source and destination are the same entry")
        if _kind(existing) != kind:
            raise conflict(f"Destination {candidate!r} already exists")
        return candidate
    raise conflict("No available sibling name")


def _replace_or_publish(
    src_fd: int, src: str, dst_fd: int, dst: str, choice: ConflictChoice
) -> None:
    try:
        if choice == "replace":
            os.replace(src, dst, src_dir_fd=src_fd, dst_dir_fd=dst_fd)
        else:
            rename_no_replace(src_fd, src, dst_fd, dst)
    except OSError as exc:
        if exc.errno in (errno.EEXIST, errno.ENOTEMPTY, errno.EISDIR, errno.ENOTDIR):
            raise conflict(f"Cannot publish destination {dst!r}") from exc
        raise


def _walk(
    root: FileRoot,
    root_fd: int,
    parent: int,
    name: str,
    logical: Path,
    relative: tuple[str, ...],
    *,
    data: bool,
    need_write: bool = False,
    mount: tuple[int, int | None] | None = None,
    ancestors: frozenset[tuple[int, int]] = frozenset(),
) -> Generator[tuple[tuple[str, ...], os.stat_result] | bytes, None, None]:
    root.authorize(logical, need_write)
    _require_beneath(root_fd, parent)
    expected = _source_stat(root, parent, name)
    is_directory = stat.S_ISDIR(expected.st_mode)
    fd = os.open(name, _DIR_FLAGS if is_directory else _READ_FLAGS, dir_fd=parent)
    try:
        if mount is None:
            mount = fd_mount_key(parent)
        _require_same_mount(fd, mount)
        observed = os.fstat(fd)
        if _version(observed) != _version(expected):
            raise conflict("Source changed during the operation")
        yield relative, observed
        if is_directory:
            identity = _identity(observed)
            if identity in ancestors:
                raise invalid("Directory aliases are unsupported for file mutations")
            with os.scandir(fd) as scan:
                children = sorted(entry.name for entry in scan)
            for child in children:
                # Use the same relative path rules for descendants as for roots.
                file_parts(child)
                yield from _walk(
                    root,
                    root_fd,
                    fd,
                    child,
                    logical / child,
                    (*relative, child),
                    data=data,
                    need_write=need_write,
                    mount=mount,
                    ancestors=ancestors | {identity},
                )
        elif data:
            remaining = observed.st_size
            while remaining:
                chunk = os.read(fd, min(remaining, CHUNK_BYTES))
                if not chunk:
                    raise conflict("Source was truncated during the operation")
                remaining -= len(chunk)
                yield chunk
        if _version(os.fstat(fd)) != _version(observed):
            raise conflict("Source changed during the operation")
    finally:
        os.close(fd)


def _record_version(
    digest: Any,
    relative: tuple[str, ...],
    info: os.stat_result,
    *,
    original_ctime: int | None = None,
) -> None:
    version = _version(info)
    if not relative and original_ctime is not None:
        # Renaming the top-level entry into quarantine changes its ctime.
        version = (*version[:-1], original_ctime)
    digest.update(json.dumps([relative, version]).encode("ascii"))


def _source_frames(
    root: FileRoot, parts: tuple[str, ...], version: tuple[int, ...]
) -> Generator[dict[str, Any], None, None]:
    digest = hashlib.sha256()
    with root.parent(parts[:-1]) as (root_fd, parent):
        walk = _walk(root, root_fd, parent, parts[-1], root.path.joinpath(*parts), (), data=True)
        with contextlib.closing(walk):
            for frame in walk:
                if isinstance(frame, bytes):
                    yield {"chunk": base64.b64encode(frame).decode("ascii")}
                    continue
                relative, info = frame
                if not relative and _version(info) != version:
                    raise conflict("Source changed before being read")
                _record_version(digest, relative, info)
                yield {
                    "entry": "/".join(relative),
                    "kind": _kind(info),
                    "size": info.st_size,
                    "mode": stat.S_IMODE(info.st_mode) & 0o777,
                }
    yield {"version": digest.hexdigest()}


def _scan_source(
    root: FileRoot,
    root_fd: int,
    parent: int,
    name: str,
    logical: Path,
    *,
    original_ctime: int | None = None,
) -> tuple[str, dict[tuple[str, ...], os.stat_result]]:
    digest = hashlib.sha256()
    manifest: dict[tuple[str, ...], os.stat_result] = {}
    for frame in _walk(root, root_fd, parent, name, logical, (), data=False, need_write=True):
        assert not isinstance(frame, bytes)
        _record_version(digest, *frame, original_ctime=original_ctime)
        relative, info = frame
        manifest[relative] = info
    return digest.hexdigest(), manifest


def _remove_entry(parent: int, name: str, kind: str) -> None:
    if kind == "directory":
        shutil.rmtree(name, dir_fd=parent)
    else:
        os.unlink(name, dir_fd=parent)


def _assert_source_version(actual: os.stat_result | None, expected: os.stat_result) -> None:
    if (
        actual is None
        or actual.st_mode != expected.st_mode
        or _version(actual) != _version(expected)
    ):
        raise conflict("Source changed after it was copied")


def _remove_verified(
    root_fd: int,
    staging_fd: int,
    quarantine: str,
    manifest: dict[tuple[str, ...], os.stat_result],
) -> Generator[None, None, None]:
    """Remove only manifest entries. An extra child makes rmdir fail without following it."""
    mount = fd_mount_key(staging_fd)
    for relative in reversed(manifest):
        expected = manifest[relative]
        path = (quarantine, *relative)
        parent = os.dup(staging_fd)
        try:
            for depth, name in enumerate(path[:-1]):
                child = os.open(name, _DIR_FLAGS, dir_fd=parent)
                os.close(parent)
                parent = child
                _require_same_mount(parent, mount)
                prefix = relative[:depth]
                _assert_source_version(os.fstat(parent), manifest[prefix])
            _require_beneath(root_fd, parent)
            name = path[-1]
            directory = stat.S_ISDIR(expected.st_mode)
            fd = os.open(name, _DIR_FLAGS if directory else _READ_FLAGS, dir_fd=parent)
            try:
                _require_same_mount(fd, mount)
                _assert_source_version(os.fstat(fd), expected)
                _assert_source_version(_lstat(parent, name), expected)
                if directory:
                    os.rmdir(name, dir_fd=parent)
                else:
                    os.unlink(name, dir_fd=parent)
            finally:
                os.close(fd)
            try:
                if relative:
                    # A successful unlink changes the containing directory's version.
                    manifest[relative[:-1]] = os.fstat(parent)
            except OSError:
                # The entry was already removed even though restat failed.
                yield
                raise
            yield
        finally:
            os.close(parent)


def _remove_copied(root: FileRoot, parts: tuple[str, ...], expected: str) -> dict[str, Any]:
    logical = root.path.joinpath(*parts)
    root.authorize(logical, True)
    name = parts[-1]
    with root.parent(parts[:-1]) as (root_fd, parent):
        initial = _source_stat(root, parent, name)
        version, manifest = _scan_source(root, root_fd, parent, name, logical)
        if version != expected:
            raise conflict("Source changed after it was copied")
        files = [_identity(info) for info in manifest.values() if stat.S_ISREG(info.st_mode)]
        if len(files) != len(set(files)):
            raise conflict("Source tree contains hard-linked entries")
        del manifest
        with root.stage(root_fd, parent, logical.parent) as (staging_fd, stage_path):
            _require_beneath(root_fd, parent)
            quarantine = STAGING_PREFIX + uuid.uuid4().hex
            rename_no_replace(parent, name, staging_fd, quarantine)
            partial = False
            try:
                version, manifest = _scan_source(
                    root,
                    root_fd,
                    staging_fd,
                    quarantine,
                    logical,
                    original_ctime=initial.st_ctime_ns,
                )
                if version != expected:
                    raise conflict("Source changed after it was copied")
                with contextlib.closing(
                    _remove_verified(root_fd, staging_fd, quarantine, manifest)
                ) as removal:
                    for _ in removal:
                        partial = True
            except (OSError, OmnigentError) as failure:
                error = (
                    mutation_error(failure).message
                    if isinstance(failure, OSError)
                    else failure.message
                )
                try:
                    _require_beneath(root_fd, parent)
                    rename_no_replace(staging_fd, quarantine, parent, name)
                except (OSError, OmnigentError):
                    recovery = (stage_path / quarantine).relative_to(root.path)
                    return {
                        "removed": False,
                        "message": f"{error}. Remaining source retained at {str(recovery)!r}",
                    }
                if partial:
                    return {
                        "removed": False,
                        "message": f"{error}. Remaining source restored to {str(Path(*parts))!r}",
                    }
                raise
    return {"removed": True}


def _rename(root: FileRoot, source: object, destination: object, choice: ConflictChoice) -> str:
    src = file_parts(source)
    dst = file_parts(destination)
    root.authorize(root.path.joinpath(*src), True)
    with root.parent(src[:-1]) as (root_fd, src_parent), root.parent(dst[:-1]) as (_, dst_parent):
        info = _source_stat(root, src_parent, src[-1])
        kind = _kind(info)
        identity = _identity(info)
        name = _target_name(root, dst_parent, dst, choice, kind, identity)
        if kind == "directory" and _has_ancestor(dst_parent, identity):
            raise invalid("Cannot move a directory inside itself")
        dst_path = root.path.joinpath(*dst[:-1], name)
        for frame in _walk(
            root,
            root_fd,
            src_parent,
            src[-1],
            root.path.joinpath(*src),
            (),
            data=False,
            need_write=True,
        ):
            assert not isinstance(frame, bytes)
            root.authorize(dst_path.joinpath(*frame[0]), True)
        _require_beneath(root_fd, dst_parent)
        _require_beneath(root_fd, src_parent)
        if _version(_source_stat(root, src_parent, src[-1])) != _version(info):
            raise conflict("Source changed during the operation")
        _replace_or_publish(src_parent, src[-1], dst_parent, name, choice)
    return "/".join((*dst[:-1], name))


class _StagedTree:
    """Receive one stream in a private directory and publish only the complete tree."""

    def __init__(
        self,
        root: FileRoot,
        path: object,
        choice: ConflictChoice,
        kind: str,
        source_id: tuple[int, int] | None,
    ) -> None:
        self.root = root
        self.parts = file_parts(path)
        self.choice = choice
        self.kind = kind
        self.source_id = source_id
        self.payload = "payload-" + uuid.uuid4().hex
        self.contexts = contextlib.ExitStack()
        self.file: BinaryIO | None = None
        self.file_mode: int | None = None
        self.directory_modes: list[tuple[tuple[str, ...], int, tuple[int, int]]] = []
        self.remaining: int | None = 0
        self.bytes_written = 0
        self.started = False
        with contextlib.ExitStack() as resources:
            root_fd, parent = resources.enter_context(root.parent(self.parts[:-1]))
            self.parent_id = _identity(os.fstat(parent))
            self.name = _target_name(root, parent, self.parts, choice, kind, source_id)
            if kind == "directory" and source_id is not None and _has_ancestor(parent, source_id):
                raise invalid("Cannot copy a directory inside itself")
            self.dir_fd, self.stage_path = resources.enter_context(
                root.stage(root_fd, parent, root.path.joinpath(*self.parts[:-1]))
            )
            self.contexts = resources.pop_all()

    def _finish_file(self) -> None:
        if self.file is None:
            return
        if self.remaining:
            raise invalid("Transfer ended before all file bytes were received")
        file, self.file = self.file, None
        with file:
            file.flush()
            if self.file_mode is not None:
                os.fchmod(file.fileno(), self.file_mode)

    def frame(self, frame: object) -> None:
        if not isinstance(frame, dict):
            raise invalid("Invalid transfer frame")
        if "chunk" in frame:
            encoded = frame["chunk"]
            if not isinstance(encoded, str) or len(encoded) > 4 * ((CHUNK_BYTES + 2) // 3):
                raise invalid("Oversized transfer chunk")
            try:
                data = base64.b64decode(encoded, validate=True)
            except ValueError as exc:
                raise invalid("Invalid transfer chunk") from exc
            if (
                self.file is None
                or not data
                or len(data) > CHUNK_BYTES
                or (self.remaining is not None and len(data) > self.remaining)
            ):
                raise invalid("Unexpected transfer bytes")
            self.file.write(data)
            if self.remaining is not None:
                self.remaining -= len(data)
            self.bytes_written += len(data)
            return

        self._finish_file()
        path = frame.get("entry")
        kind = frame.get("kind")
        size = frame.get("size")
        mode = frame.get("mode")
        if kind not in ("file", "directory") or (
            size is not None and (not isinstance(size, int) or size < 0)
        ):
            raise invalid("Invalid transfer entry")
        if mode is not None and (not isinstance(mode, int) or not 0 <= mode <= 0o777):
            raise invalid("Invalid transfer permissions")
        parts = file_parts(path) if path != "" else ()
        if not parts:
            if self.started or kind != self.kind:
                raise invalid("Unexpected transfer root")
        elif not self.started or self.kind != "directory":
            raise invalid("Unexpected transfer descendant")
        self.root.authorize(self.root.path.joinpath(*self.parts[:-1], self.name, *parts), True)
        staged = (self.payload, *parts)
        fd = os.dup(self.dir_fd)
        try:
            for segment in staged[:-1]:
                child = os.open(segment, _DIR_FLAGS, dir_fd=fd)
                os.close(fd)
                fd = child
            name = staged[-1]
            if kind == "directory":
                os.mkdir(name, mode=0o700, dir_fd=fd)
                entry_fd = os.open(name, _DIR_FLAGS, dir_fd=fd)
            else:
                entry_fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=fd)
            try:
                if self.root.chown is not None:
                    self.root.chown(entry_fd, self.stage_path.joinpath(*staged))
                if kind == "directory":
                    if mode is not None:
                        self.directory_modes.append((staged, mode, _identity(os.fstat(entry_fd))))
                else:
                    self.file = os.fdopen(entry_fd, "wb")
                    self.remaining = size
                    self.file_mode = mode
                    entry_fd = -1
            finally:
                if entry_fd >= 0:
                    os.close(entry_fd)
        finally:
            os.close(fd)
        self.started = True

    @contextlib.contextmanager
    def _staged_directory(self, parts: Sequence[str]) -> Iterator[int]:
        fd = os.dup(self.dir_fd)
        try:
            for part in parts:
                child = os.open(part, _DIR_FLAGS, dir_fd=fd)
                os.close(fd)
                fd = child
            yield fd
        finally:
            os.close(fd)

    def _restore_directory_mode(self, parts: tuple[str, ...], identity: tuple[int, int]) -> None:
        # Open the already restored parent. The final directory can have mode 000.
        name = parts[-1]
        with self._staged_directory(parts[:-1]) as parent:
            path_flag = getattr(os, "O_PATH", 0)
            if path_flag:
                fd = os.open(name, path_flag | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
                try:
                    if _identity(os.fstat(fd)) != identity:
                        raise conflict("Staged directory changed during rollback")
                    # The Linux procfs descriptor link addresses the open inode.
                    os.chmod(f"/proc/self/fd/{fd}", 0o700)
                finally:
                    os.close(fd)
            else:
                info = _lstat(parent, name)
                if info is None or not stat.S_ISDIR(info.st_mode) or _identity(info) != identity:
                    raise conflict("Staged directory changed during rollback")
                os.chmod(name, 0o700, dir_fd=parent, follow_symlinks=False)

    @contextlib.contextmanager
    def _apply_directory_modes(self) -> Iterator[None]:
        restrictive: list[tuple[tuple[str, ...], tuple[int, int]]] = []
        try:
            for parts, mode, identity in reversed(self.directory_modes):
                with self._staged_directory(parts) as fd:
                    if _identity(os.fstat(fd)) != identity:
                        raise conflict("Staged directory changed before publication")
                    os.fchmod(fd, mode)
                if mode & 0o700 != 0o700:
                    restrictive.append((parts, identity))
            yield
        except BaseException:
            # Apply deepest entries first, then undo from the root toward the leaves.
            for parts, identity in reversed(restrictive):
                self._restore_directory_mode(parts, identity)
            raise

    def publish(self) -> dict[str, Any]:
        self._finish_file()
        if not self.started:
            raise invalid("Transfer contained no entry")
        with self.root.parent(self.parts[:-1]) as (root_fd, parent):
            if _identity(os.fstat(parent)) != self.parent_id:
                raise conflict("Destination directory changed during the operation")
            _require_beneath(root_fd, parent)
            _require_beneath(root_fd, self.dir_fd)
            # Keep-both selected its name before checking every descendant's write access.
            # If another writer claims that name now, fail atomically rather than clobbering it.
            actual_parts = (*self.parts[:-1], self.name)
            self.name = _target_name(
                self.root,
                parent,
                actual_parts,
                "skip" if self.choice == "keep_both" else self.choice,
                self.kind,
                self.source_id,
            )
            with self._apply_directory_modes():
                _replace_or_publish(self.dir_fd, self.payload, parent, self.name, self.choice)
        return {
            "status": "done",
            "path": "/".join(actual_parts),
            "bytes_written": self.bytes_written,
        }

    def close(self) -> None:
        try:
            if self.file is not None:
                with contextlib.suppress(OSError):
                    self.file.close()
            with contextlib.suppress(FileNotFoundError):
                _remove_entry(self.dir_fd, self.payload, self.kind)
        finally:
            self.contexts.close()


_HANDLE_IDLE_SECONDS = 300
_MAX_OPEN_HANDLES = 64


class MutationSession:
    """Bounded, single-use streams retained by one sandbox helper or folder operation."""

    def __init__(
        self,
        root: FileRoot,
        *,
        lock: contextlib.AbstractContextManager[Any] | None = None,
        identity_domain: str | None = None,
    ) -> None:
        self.root = root
        self.identity_domain = identity_domain
        self.lock = contextlib.nullcontext() if lock is None else lock
        self.reads: dict[str, tuple[float, Generator[dict[str, Any], None, None]]] = {}
        self.writes: dict[str, tuple[float, _StagedTree]] = {}
        self.closed = deque[str](maxlen=4 * _MAX_OPEN_HANDLES)

    def close(self) -> None:
        for handle in tuple(self.reads):
            self._close_read(handle)
        for handle in tuple(self.writes):
            self._close_write(handle)

    def _close_read(self, handle: str) -> None:
        entry = self.reads.pop(handle, None)
        if entry is not None:
            entry[1].close()

    def _close_write(self, handle: str) -> None:
        entry = self.writes.pop(handle, None)
        if entry is not None:
            entry[1].close()

    def _new_handle(self) -> str:
        if len(self.reads) + len(self.writes) >= _MAX_OPEN_HANDLES:
            raise OmnigentError("Too many open file transfers", code=ErrorCode.CONFLICT)
        return uuid.uuid4().hex

    def _begin_read(self, path: object, handle: str) -> dict[str, Any]:
        parts = file_parts(path)
        self.root.authorize(self.root.path.joinpath(*parts), False)
        with self.root.parent(parts[:-1]) as (_, parent):
            info = _source_stat(self.root, parent, parts[-1])
        self.reads[handle] = time.monotonic(), _source_frames(self.root, parts, _version(info))
        return {
            "handle": handle,
            "kind": _kind(info),
            "identity": list(_identity(info)),
            "identity_domain": self.identity_domain,
        }

    def _begin_write(self, request: dict[str, Any], handle: str) -> dict[str, Any]:
        kind = request.get("kind")
        identity = request.get("identity")
        if kind not in ("file", "directory"):
            raise invalid("Invalid transfer entry type")
        if identity is not None and (
            not isinstance(identity, list)
            or len(identity) != 2
            or any(not isinstance(value, int) for value in identity)
        ):
            raise invalid("Invalid source identity")
        source_domain = request.get("identity_domain")
        if (
            self.identity_domain
            and isinstance(source_domain, str)
            and len(source_domain) == 64
            and all(char in "0123456789abcdef" for char in source_domain)
            and source_domain != self.identity_domain
        ):
            identity = None
        staged = _StagedTree(
            self.root,
            request.get("path"),
            conflict_choice(request.get("on_conflict", "skip")),
            kind,
            (identity[0], identity[1]) if identity is not None else None,
        )
        self.writes[handle] = time.monotonic(), staged
        return {"handle": handle}

    def execute(self, request: dict[str, Any]) -> dict[str, Any]:
        """Run one request with its coordinator-supplied handle."""
        with self.lock:
            return self._execute_locked(request)

    def _execute_locked(self, request: dict[str, Any]) -> dict[str, Any]:
        now = time.monotonic()
        operation = request.get("action")
        handle = request.get("handle")
        for current, (last_used, _) in tuple(self.reads.items()):
            if now - last_used > _HANDLE_IDLE_SECONDS:
                self._close_read(current)
        for current, (last_used, _) in tuple(self.writes.items()):
            if now - last_used > _HANDLE_IDLE_SECONDS:
                self._close_write(current)
        if operation == "mkdir":
            path = "/".join(file_parts(request.get("path")))
            self.root.mkdir(path, parents=request.get("parents", False))
            return {"status": "done", "path": path}
        if operation == "rename":
            path = _rename(
                self.root,
                request.get("source"),
                request.get("destination"),
                conflict_choice(request.get("on_conflict", "skip")),
            )
            return {"status": "done", "path": path}
        if operation == "copy":
            return self._copy(request)
        if operation == "remove_copied":
            version = request.get("version")
            if not isinstance(version, str) or len(version) != 64:
                raise invalid("Invalid source version")
            try:
                return _remove_copied(self.root, file_parts(request.get("path")), version)
            except (OSError, OmnigentError) as exc:
                error = mutation_error(exc) if isinstance(exc, OSError) else exc
                return {"removed": False, "source_kept": True, "message": error.message}

        if (
            not isinstance(handle, str)
            or len(handle) != 32
            or any(ch not in "0123456789abcdef" for ch in handle)
        ):
            raise invalid("Invalid transfer handle")
        if operation in ("begin_read", "begin_write"):
            if handle in self.reads or handle in self.writes or handle in self.closed:
                raise conflict("Transfer handle has already been used")
            if len(self.reads) + len(self.writes) >= _MAX_OPEN_HANDLES:
                raise OmnigentError("Too many open file transfers", code=ErrorCode.CONFLICT)
            if operation == "begin_read":
                return self._begin_read(request.get("path"), handle)
            return self._begin_write(request, handle)
        if operation == "end_read":
            self.closed.append(handle)
            self._close_read(handle)
            return {}
        if operation == "abort_write":
            # Cleanup may arrive before a delayed begin on a dropped HTTP request.
            self.closed.append(handle)
            self._close_write(handle)
            return {}
        if operation == "read" and handle in self.reads:
            reader = self.reads[handle][1]
            self.reads[handle] = now, reader
            return next(reader, {})
        if operation in ("write", "publish") and handle in self.writes:
            writer = self.writes[handle][1]
            self.writes[handle] = now, writer
            if operation == "write":
                writer.frame(request.get("frame"))
                return {}
            try:
                return writer.publish()
            finally:
                self.closed.append(handle)
                self._close_write(handle)
        raise invalid("Unknown or expired file transfer operation")

    def _copy(self, request: dict[str, Any]) -> dict[str, Any]:
        reader_handle = self._new_handle()
        writer_handle = self._new_handle()
        source = self._begin_read(request.get("source"), reader_handle)
        reader = self.reads[reader_handle][1]
        try:
            self._begin_write(
                {
                    **source,
                    "path": request.get("destination"),
                    "on_conflict": request.get("on_conflict", "skip"),
                },
                writer_handle,
            )
            writer = self.writes[writer_handle][1]
            for frame in reader:
                if "version" in frame:
                    return writer.publish()
                writer.frame(frame)
            raise invalid("Source stream closed before completion")
        finally:
            self._close_read(reader_handle)
            self._close_write(writer_handle)


def mutation_error(exc: OSError) -> OmnigentError:
    if isinstance(exc, PermissionError) or exc.errno in (errno.EACCES, errno.EPERM, errno.EROFS):
        return OmnigentError("File operation denied", code=ErrorCode.FORBIDDEN)
    if exc.errno == errno.ENOENT:
        return OmnigentError("File or directory not found", code=ErrorCode.NOT_FOUND)
    if exc.errno in (errno.EEXIST, errno.ENOTEMPTY):
        return conflict("Destination already exists")
    if exc.errno in (errno.ELOOP, errno.ENOTDIR):
        return invalid("A parent component is not a real directory")
    return invalid(exc.strerror or "File operation failed")
