"""Server shared folders: settings storage, path confinement, ownership, and file ops."""

from __future__ import annotations

import base64
import codecs
import contextlib
import errno
import hashlib
import json
import mimetypes
import ntpath
import os
import re
import stat
import tempfile
import threading
import time
from collections import deque
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO, Literal, cast

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.runner.environment_filesystem import (
    _DEFAULT_DEPRIORITIZED_DIRS,
    _MAX_READ_BYTES,
    _SEARCH_SCAN_BUDGET,
    _glob_to_regex,
    split_glob_list,
)
from omnigent.server.admin_list import resolve_data_dir
from omnigent.util.http_etag import if_none_match_matches, workspace_file_etag

AccessLevel = Literal["none", "read", "write"]
EntryType = Literal["file", "directory", "symlink", "other"]

VALID_ACCESS_LEVELS: frozenset[str] = frozenset({"none", "read", "write"})
FOLDER_SETTINGS_FILENAME = "shared_folders.json"

_FOLDER_ID_PREFIX = "sf_"
_SETTINGS_VERSION = 1
_MAX_SYMLINK_HOPS = 40
_MAX_SEARCH_LIMIT = 500
_BINARY_SNIFF_BYTES = 8192
_COPY_CHUNK_BYTES = 64 * 1024
_TEMP_FILE_PREFIX = ".omnigent-tmp-"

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


def _download_etag(fobj: BinaryIO) -> str | None:
    """Strong validator for ranged downloads (mirrors runner resource downloads)."""
    try:
        st = os.fstat(fobj.fileno())
    except (AttributeError, OSError, ValueError):
        return None
    return f'"{st.st_dev:x}-{st.st_ino:x}-{st.st_size:x}-{st.st_mtime_ns:x}-{st.st_ctime_ns:x}"'


def _entry_type_from_stat(st: os.stat_result) -> EntryType:
    if stat.S_ISDIR(st.st_mode):
        return "directory"
    if stat.S_ISLNK(st.st_mode):
        return "symlink"
    if stat.S_ISREG(st.st_mode):
        return "file"
    return "other"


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


@dataclass(frozen=True)
class ResolvedTarget:
    """A validated, root-confined filesystem target inside one shared folder."""

    rel_path: str
    parts: tuple[str, ...]
    logical_path: Path
    resolved_path: Path
    stat_result: os.stat_result | None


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
    if filename in (".", ".."):
        raise OmnigentError(
            f"Invalid upload filename {filename!r}",
            code=ErrorCode.INVALID_INPUT,
        )
    return filename


def _rel_stack_for_symlink(
    real_root: Path,
    parent_dir: Path,
    link_raw: str,
) -> tuple[str, ...]:
    """Convert *link_raw* relative to *parent_dir* without escaping *real_root*."""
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
        stack: list[str] = []
        tail_parts = link_parts[len(root_parts) :]
    else:
        stack = list(parent_dir.relative_to(real_root).parts)
        tail_parts = tuple(link_raw.split("/"))

    for part in tail_parts:
        if not part or part == ".":
            continue
        if part == "..":
            if not stack:
                raise OmnigentError(
                    "Symlink resolves outside shared folder root",
                    code=ErrorCode.INVALID_INPUT,
                )
            stack.pop()
        else:
            stack.append(part)
    return tuple(stack)


def _walk_confined_segments(
    real_root: Path,
    segments: Sequence[str],
    *,
    hops: int,
    must_exist: bool,
    allow_missing_ancestors: bool,
    allow_dangling_target: bool,
) -> tuple[Path, Path, os.stat_result | None]:
    """Walk *segments* component-wise from *real_root*, confining symlinks."""
    current = real_root
    if not segments:
        try:
            root_st = os.lstat(real_root)
        except OSError as exc:
            raise OmnigentError("Shared folder is unavailable", code=ErrorCode.NOT_FOUND) from exc
        return real_root, real_root, root_st

    for index, segment in enumerate(segments):
        is_last = index == len(segments) - 1
        candidate = current / segment
        try:
            st = os.lstat(candidate)
        except FileNotFoundError as exc:
            if allow_missing_ancestors:
                unresolved = (
                    candidate.joinpath(*segments[index + 1 :]) if not is_last else candidate
                )
                return unresolved, unresolved, None
            if is_last and not must_exist:
                return candidate, candidate, None
            missing_rel = "/".join(segments[: index + 1])
            raise OmnigentError(
                f"Path not found: {missing_rel!r}", code=ErrorCode.NOT_FOUND
            ) from exc
        except OSError as exc:
            raise OmnigentError(
                f"Cannot access path {'/'.join(segments[: index + 1])!r}: {exc}",
                code=ErrorCode.INVALID_INPUT,
            ) from exc

        if stat.S_ISLNK(st.st_mode):
            if hops >= _MAX_SYMLINK_HOPS:
                raise OmnigentError(
                    "Too many levels of symbolic links",
                    code=ErrorCode.INVALID_INPUT,
                )
            try:
                link_raw = os.readlink(candidate)
            except OSError as exc:
                raise OmnigentError(
                    f"Cannot read symbolic link {segment!r}",
                    code=ErrorCode.INVALID_INPUT,
                ) from exc
            target_segments = _rel_stack_for_symlink(real_root, current, link_raw)
            resolved_logical, resolved_target, resolved_st = _walk_confined_segments(
                real_root,
                target_segments,
                hops=hops + 1,
                must_exist=not (is_last and allow_dangling_target),
                allow_missing_ancestors=False,
                allow_dangling_target=allow_dangling_target if is_last else False,
            )
            del resolved_logical
            if not is_last:
                if resolved_st is None:
                    raise OmnigentError(
                        f"Path not found: {'/'.join(segments[: index + 1])!r}",
                        code=ErrorCode.NOT_FOUND,
                    )
                if not stat.S_ISDIR(resolved_st.st_mode):
                    raise OmnigentError(
                        f"Path component is not a directory: {segment!r}",
                        code=ErrorCode.INVALID_INPUT,
                    )
                current = resolved_target
                continue
            return candidate, resolved_target, st

        if not is_last:
            if not stat.S_ISDIR(st.st_mode):
                raise OmnigentError(
                    f"Path component is not a directory: {segment!r}",
                    code=ErrorCode.INVALID_INPUT,
                )
            current = candidate
            continue

        return candidate, candidate, st

    raise AssertionError("unreachable")  # pragma: no cover


def resolve_confined_path(
    folder_root: Path,
    raw_path: str,
    *,
    allow_root: bool = False,
    must_exist: bool = False,
    allow_missing_ancestors: bool = False,
    allow_dangling_target: bool = False,
) -> ResolvedTarget:
    """Resolve *raw_path* relative to *folder_root* with strict symlink confinement."""
    parts = validate_relative_path(raw_path, allow_root=allow_root)
    rel_path = "/".join(parts)
    try:
        real_root = Path(os.path.realpath(folder_root))
        root_st = os.lstat(real_root)
    except OSError as exc:
        raise OmnigentError("Shared folder is unavailable", code=ErrorCode.NOT_FOUND) from exc
    if not stat.S_ISDIR(root_st.st_mode):
        raise OmnigentError("Shared folder is unavailable", code=ErrorCode.NOT_FOUND)

    logical_path, resolved_path, st = _walk_confined_segments(
        real_root,
        parts,
        hops=0,
        must_exist=must_exist,
        allow_missing_ancestors=allow_missing_ancestors,
        allow_dangling_target=allow_dangling_target,
    )
    if not allow_root and resolved_path == real_root:
        raise OmnigentError(
            "Operation cannot target the shared folder root",
            code=ErrorCode.INVALID_INPUT,
        )
    return ResolvedTarget(
        rel_path=rel_path,
        parts=parts,
        logical_path=logical_path,
        resolved_path=resolved_path,
        stat_result=st,
    )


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


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    """Persist JSON atomically via temp file in *path.parent* then ``os.replace``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=".shared_folders-", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(serialized)
            fh.flush()
        os.replace(tmp_path, path)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise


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
        self._chown: ChownFn = chown_fn or default_chown
        self._data_dir = data_dir if data_dir is not None else resolve_data_dir()
        self._settings_path = self._data_dir / FOLDER_SETTINGS_FILENAME

        folders: dict[str, ConfiguredSharedFolder] = {}
        ordered_ids: list[str] = []
        for raw_root in roots:
            canonical = Path(os.path.realpath(raw_root))
            fid = folder_id_for_root(canonical)
            if fid in folders:
                raise RuntimeError(
                    f"Shared folder id collision between {folders[fid].root} and {canonical}"
                )
            folder = ConfiguredSharedFolder(
                folder_id=fid,
                root=canonical,
                default_alias=_default_alias(canonical),
            )
            folders[fid] = folder
            ordered_ids.append(fid)

        self._folders = folders
        self._ordered_ids = tuple(ordered_ids)
        self.reconcile_settings()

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

    def _read_storage_unlocked(self) -> tuple[dict[str, Any], bool]:
        if not self._settings_path.exists():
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
        with self._lock:
            storage, existed = self._read_storage_unlocked()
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
                _atomic_write_json(
                    self._settings_path,
                    {
                        "version": _SETTINGS_VERSION,
                        "folders": reconciled_folders,
                        "delete_intents": reconciled_intents,
                    },
                )

    def get_settings(self, folder_id: str) -> SharedFolderSettings:
        """Read current persisted settings for *folder_id*."""
        folder = self.get_folder(folder_id)
        with self._lock:
            storage, _ = self._read_storage_unlocked()
            folders_map = storage.get("folders")
            raw = folders_map.get(str(folder.root)) if isinstance(folders_map, dict) else None
            return _parse_stored_folder_settings(raw, default_alias=folder.default_alias)

    def list_folders(self, *, host_id: str | None = None) -> list[dict[str, Any]]:
        """List all configured folders with opaque IDs, aliases, and host access."""
        with self._lock:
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

        with self._lock:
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
            next_storage = {
                "version": _SETTINGS_VERSION,
                "folders": folders_map,
                "delete_intents": storage.get("delete_intents", {}),
            }
            _atomic_write_json(self._settings_path, next_storage)
            return updated

    def _apply_ownership(self, created_path: Path, folder_root: Path) -> None:
        if not self._is_root():
            return
        root_stat = os.stat(folder_root)
        self._chown(created_path, root_stat.st_uid, root_stat.st_gid)

    def _make_temp_file(self, directory: Path) -> Path:
        fd, raw_name = tempfile.mkstemp(dir=directory, prefix=_TEMP_FILE_PREFIX)
        os.close(fd)
        return Path(raw_name)

    def _copy_regular_file_atomic(
        self,
        source_file: Path,
        dest_file: Path,
        folder_root: Path,
    ) -> int:
        tmp_path = self._make_temp_file(dest_file.parent)
        bytes_written = 0
        try:
            with source_file.open("rb") as src_fh, tmp_path.open("wb") as dst_fh:
                while True:
                    chunk = src_fh.read(_COPY_CHUNK_BYTES)
                    if not chunk:
                        break
                    dst_fh.write(chunk)
                    bytes_written += len(chunk)
                dst_fh.flush()
            self._apply_ownership(tmp_path, folder_root)
            os.replace(tmp_path, dest_file)
            return bytes_written
        except BaseException:
            with contextlib.suppress(OSError):
                tmp_path.unlink(missing_ok=True)
            raise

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
        target = resolve_confined_path(folder.root, raw_path, allow_root=True, must_exist=True)
        resolved_dir = target.resolved_path
        try:
            dir_st = os.stat(resolved_dir)
        except FileNotFoundError as exc:
            raise OmnigentError(f"Path not found: {raw_path!r}", code=ErrorCode.NOT_FOUND) from exc
        except OSError as exc:
            raise OmnigentError(
                f"Cannot access directory {raw_path!r}: {exc}",
                code=ErrorCode.INVALID_INPUT,
            ) from exc
        if not stat.S_ISDIR(dir_st.st_mode):
            raise OmnigentError(
                f"Path {raw_path!r} is not a directory",
                code=ErrorCode.INVALID_INPUT,
            )

        entries: list[SharedFolderEntry] = []
        prefix = f"{target.rel_path}/" if target.rel_path else ""
        try:
            with os.scandir(resolved_dir) as it:
                for dir_entry in it:
                    if dir_entry.name.startswith(_TEMP_FILE_PREFIX):
                        continue
                    try:
                        st = dir_entry.stat(follow_symlinks=False)
                    except OSError:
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
    ) -> tuple[ResolvedTarget, BinaryIO, os.stat_result]:
        target = resolve_confined_path(folder.root, raw_path, allow_root=False, must_exist=True)
        resolved = target.resolved_path
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
        try:
            fd = os.open(resolved, flags)
        except OSError as exc:
            if exc.errno == errno.ENOENT:
                raise OmnigentError(
                    f"Path not found: {raw_path!r}", code=ErrorCode.NOT_FOUND
                ) from exc
            if exc.errno == errno.EISDIR:
                raise OmnigentError(
                    f"Path {raw_path!r} is a directory",
                    code=ErrorCode.INVALID_INPUT,
                ) from exc
            raise OmnigentError(
                f"Cannot open path {raw_path!r}: {exc}",
                code=ErrorCode.INVALID_INPUT,
            ) from exc
        try:
            st = os.fstat(fd)
            if stat.S_ISDIR(st.st_mode):
                raise OmnigentError(
                    f"Path {raw_path!r} is a directory",
                    code=ErrorCode.INVALID_INPUT,
                )
            if not stat.S_ISREG(st.st_mode):
                raise OmnigentError(
                    f"Path {raw_path!r} is not a regular file",
                    code=ErrorCode.INVALID_INPUT,
                )
        except BaseException:
            os.close(fd)
            raise
        return target, os.fdopen(fd, "rb"), st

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
        target, fobj, st = self._open_confined_regular_file(folder, raw_path)
        try:
            etag = workspace_file_etag(st)
            if etag is not None and if_none_match_matches(if_none_match, etag):
                return SharedFolderContent(
                    folder_id=folder_id,
                    path=target.rel_path,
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
        content_type, _ = mimetypes.guess_type(target.resolved_path.name)
        return SharedFolderContent(
            folder_id=folder_id,
            path=target.rel_path,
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
        """Open a confined file descriptor and validators for streaming download."""
        folder = self.get_folder(folder_id)
        target, fobj, st = self._open_confined_regular_file(folder, raw_path)
        return (
            fobj,
            target.resolved_path,
            st,
            workspace_file_etag(st),
            _download_etag(fobj),
        )

    def prepare_upload_target(
        self,
        folder_id: str,
        dir_rel_path: str,
        filename: str | None,
        *,
        overwrite: bool = True,
    ) -> tuple[ConfiguredSharedFolder, str, Path, Path, bool]:
        """Validate upload destination directory and filename, returning temp path."""
        folder = self.get_folder(folder_id)
        safe_name = validate_upload_filename(filename)
        dest_dir = resolve_confined_path(
            folder.root, dir_rel_path, allow_root=True, must_exist=True
        )
        resolved_dir = dest_dir.resolved_path
        if not resolved_dir.is_dir():
            raise OmnigentError(
                f"Upload destination {dir_rel_path!r} is not a directory",
                code=ErrorCode.INVALID_INPUT,
            )

        rel_dest = f"{dest_dir.rel_path}/{safe_name}" if dest_dir.rel_path else safe_name
        dest_target = resolve_confined_path(
            folder.root,
            rel_dest,
            allow_root=False,
            must_exist=False,
            allow_dangling_target=True,
        )
        existing_st = dest_target.stat_result
        if existing_st is not None:
            if stat.S_ISDIR(existing_st.st_mode):
                raise OmnigentError(
                    f"Destination {rel_dest!r} is a directory",
                    code=ErrorCode.CONFLICT,
                )
            if not overwrite:
                raise OmnigentError(
                    f"Destination {rel_dest!r} already exists",
                    code=ErrorCode.CONFLICT,
                )
        temp_path = self._make_temp_file(resolved_dir)
        created = existing_st is None
        return folder, rel_dest, temp_path, dest_target.logical_path, created

    def finalize_upload(
        self,
        folder: ConfiguredSharedFolder,
        rel_dest: str,
        temp_path: Path,
        dest_path: Path,
    ) -> SharedFolderEntry:
        """Apply root ownership if needed and atomically replace *dest_path*."""
        try:
            self._apply_ownership(temp_path, folder.root)
            os.replace(temp_path, dest_path)
            st = os.lstat(dest_path)
        except BaseException:
            with contextlib.suppress(OSError):
                temp_path.unlink(missing_ok=True)
            raise
        return _entry_from_stat(rel_dest, dest_path.name, st)

    def mkdir(
        self,
        folder_id: str,
        raw_path: str,
        *,
        parents: bool = False,
    ) -> tuple[str, SharedFolderEntry]:
        """Create directory *raw_path* inside *folder_id*."""
        folder = self.get_folder(folder_id)
        target = resolve_confined_path(
            folder.root,
            raw_path,
            allow_root=False,
            must_exist=False,
            allow_missing_ancestors=parents,
        )
        if target.stat_result is not None:
            raise OmnigentError(
                f"Path {target.rel_path!r} already exists",
                code=ErrorCode.ALREADY_EXISTS,
            )

        if not parents:
            try:
                os.mkdir(target.logical_path)
            except FileExistsError as exc:
                raise OmnigentError(
                    f"Path {target.rel_path!r} already exists",
                    code=ErrorCode.ALREADY_EXISTS,
                ) from exc
            except FileNotFoundError as exc:
                raise OmnigentError(
                    f"Parent directory for {target.rel_path!r} does not exist",
                    code=ErrorCode.NOT_FOUND,
                ) from exc
            except OSError as exc:
                raise OmnigentError(
                    f"Failed to create directory {target.rel_path!r}: {exc}",
                    code=ErrorCode.INVALID_INPUT,
                ) from exc
            self._apply_ownership(target.logical_path, folder.root)
        else:
            current = Path(os.path.realpath(folder.root))
            for segment in target.parts:
                next_dir = current / segment
                try:
                    st = os.lstat(next_dir)
                except FileNotFoundError:
                    try:
                        os.mkdir(next_dir)
                    except FileExistsError:
                        st = os.lstat(next_dir)
                    else:
                        self._apply_ownership(next_dir, folder.root)
                        current = next_dir
                        continue
                if stat.S_ISLNK(st.st_mode):
                    # Re-check symlink confinement before descending.
                    resolved_seg = resolve_confined_path(
                        folder.root,
                        str(next_dir.relative_to(Path(os.path.realpath(folder.root)))),
                        allow_root=False,
                        must_exist=True,
                    )
                    if resolved_seg.stat_result is None or not resolved_seg.resolved_path.is_dir():
                        raise OmnigentError(
                            f"Path component {segment!r} is not a directory",
                            code=ErrorCode.INVALID_INPUT,
                        )
                    current = resolved_seg.resolved_path
                elif not stat.S_ISDIR(st.st_mode):
                    raise OmnigentError(
                        f"Path component {segment!r} is not a directory",
                        code=ErrorCode.INVALID_INPUT,
                    )
                else:
                    current = next_dir

        st_final = os.lstat(target.logical_path)
        return (
            target.rel_path,
            _entry_from_stat(target.rel_path, target.logical_path.name, st_final),
        )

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
        src = resolve_confined_path(
            folder.root,
            source,
            allow_root=False,
            must_exist=True,
            allow_dangling_target=True,
        )
        dst = resolve_confined_path(
            folder.root,
            destination,
            allow_root=False,
            must_exist=False,
            allow_dangling_target=True,
        )
        assert src.stat_result is not None
        dst_parent_target = (
            resolve_confined_path(
                folder.root,
                "/".join(dst.parts[:-1]),
                allow_root=True,
                must_exist=True,
            )
            if len(dst.parts) > 1
            else resolve_confined_path(folder.root, "", allow_root=True, must_exist=True)
        )
        if not dst_parent_target.resolved_path.is_dir():
            raise OmnigentError(
                "Destination parent is not a directory",
                code=ErrorCode.INVALID_INPUT,
            )

        src_is_dir = stat.S_ISDIR(src.stat_result.st_mode)
        if src_is_dir and (
            dst_parent_target.resolved_path == src.resolved_path
            or dst_parent_target.resolved_path.is_relative_to(src.resolved_path)
        ):
            raise OmnigentError(
                "Cannot move a directory inside itself",
                code=ErrorCode.INVALID_INPUT,
            )

        if dst.stat_result is not None:
            if on_conflict == "fail":
                raise OmnigentError(
                    f"Destination {dst.rel_path!r} already exists",
                    code=ErrorCode.CONFLICT,
                )
            dst_is_dir = stat.S_ISDIR(dst.stat_result.st_mode)
            if src_is_dir != dst_is_dir:
                raise OmnigentError(
                    "Cannot overwrite entry with a different type",
                    code=ErrorCode.CONFLICT,
                )
            if dst_is_dir and any(os.scandir(dst.logical_path)):
                raise OmnigentError(
                    f"Cannot replace non-empty directory {dst.rel_path!r}",
                    code=ErrorCode.CONFLICT,
                )

        try:
            os.replace(src.logical_path, dst.logical_path)
        except OSError as exc:
            if exc.errno in (errno.ENOTEMPTY, errno.EEXIST, errno.EISDIR, errno.ENOTDIR):
                raise OmnigentError(
                    f"Cannot replace destination {dst.rel_path!r}: {exc}",
                    code=ErrorCode.CONFLICT,
                ) from exc
            raise OmnigentError(
                f"Failed to move entry: {exc}", code=ErrorCode.INVALID_INPUT
            ) from exc

        st_final = os.lstat(dst.logical_path)
        return (
            src.rel_path,
            dst.rel_path,
            _entry_from_stat(dst.rel_path, dst.logical_path.name, st_final),
        )

    def _validate_subtree_confined(
        self,
        real_root: Path,
        src_dir: Path,
        *,
        visited: set[tuple[int, int]],
    ) -> list[tuple[Path, Path, Literal["file", "dir"]]]:
        """Validate a directory subtree contains no escaping symlinks and build copy plan."""
        plan: list[tuple[Path, Path, Literal["file", "dir"]]] = []
        dir_st = os.stat(src_dir)
        key = (dir_st.st_dev, dir_st.st_ino)
        if key in visited:
            raise OmnigentError(
                "Cannot copy directory containing symbolic link cycle",
                code=ErrorCode.INVALID_INPUT,
            )
        visited = {*visited, key}

        with os.scandir(src_dir) as it:
            entries = sorted(it, key=lambda e: e.name)
        for entry in entries:
            if entry.name.startswith(_TEMP_FILE_PREFIX):
                continue
            item_path = Path(entry.path)
            l_st = os.lstat(item_path)
            if stat.S_ISLNK(l_st.st_mode):
                rel_from_root = item_path.relative_to(real_root)
                resolved = resolve_confined_path(
                    real_root,
                    rel_from_root.as_posix(),
                    allow_root=False,
                    must_exist=True,
                )
                target = resolved.resolved_path
                t_st = os.stat(target)
                if stat.S_ISDIR(t_st.st_mode):
                    plan.append((target, Path(entry.name), "dir"))
                    for sub_src, sub_rel, kind in self._validate_subtree_confined(
                        real_root, target, visited=visited
                    ):
                        plan.append((sub_src, Path(entry.name) / sub_rel, kind))
                elif stat.S_ISREG(t_st.st_mode):
                    plan.append((target, Path(entry.name), "file"))
                continue
            if stat.S_ISDIR(l_st.st_mode):
                plan.append((item_path, Path(entry.name), "dir"))
                for sub_src, sub_rel, kind in self._validate_subtree_confined(
                    real_root, item_path, visited=visited
                ):
                    plan.append((sub_src, Path(entry.name) / sub_rel, kind))
            elif stat.S_ISREG(l_st.st_mode):
                plan.append((item_path, Path(entry.name), "file"))
        return plan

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
        src = resolve_confined_path(folder.root, source, allow_root=False, must_exist=True)
        dst = resolve_confined_path(
            folder.root,
            destination,
            allow_root=False,
            must_exist=False,
            allow_dangling_target=True,
        )
        dst_parent_target = (
            resolve_confined_path(
                folder.root,
                "/".join(dst.parts[:-1]),
                allow_root=True,
                must_exist=True,
            )
            if len(dst.parts) > 1
            else resolve_confined_path(folder.root, "", allow_root=True, must_exist=True)
        )
        if not dst_parent_target.resolved_path.is_dir():
            raise OmnigentError(
                "Destination parent is not a directory",
                code=ErrorCode.INVALID_INPUT,
            )

        try:
            src_resolved_st = os.stat(src.resolved_path)
        except FileNotFoundError as exc:
            raise OmnigentError(f"Path not found: {source!r}", code=ErrorCode.NOT_FOUND) from exc

        src_is_dir = stat.S_ISDIR(src_resolved_st.st_mode)
        if src_is_dir and (
            dst_parent_target.resolved_path == src.resolved_path
            or dst_parent_target.resolved_path.is_relative_to(src.resolved_path)
        ):
            raise OmnigentError(
                "Cannot copy a directory inside itself",
                code=ErrorCode.INVALID_INPUT,
            )

        if dst.stat_result is not None:
            if on_conflict == "fail":
                raise OmnigentError(
                    f"Destination {dst.rel_path!r} already exists",
                    code=ErrorCode.CONFLICT,
                )
            dst_is_dir = stat.S_ISDIR(dst.stat_result.st_mode)
            if src_is_dir or dst_is_dir:
                raise OmnigentError(
                    "Directory conflict replacement is not supported in copy",
                    code=ErrorCode.CONFLICT,
                )

        if not src_is_dir:
            if not stat.S_ISREG(src_resolved_st.st_mode):
                raise OmnigentError(
                    f"Path {src.rel_path!r} is not a regular file or directory",
                    code=ErrorCode.INVALID_INPUT,
                )
            self._copy_regular_file_atomic(src.resolved_path, dst.logical_path, folder.root)
        else:
            real_root = Path(os.path.realpath(folder.root))
            plan = self._validate_subtree_confined(real_root, src.resolved_path, visited=set())
            os.mkdir(dst.logical_path)
            self._apply_ownership(dst.logical_path, folder.root)
            for src_item, rel_item, kind in plan:
                dst_item = dst.logical_path / rel_item
                if kind == "dir":
                    os.mkdir(dst_item)
                    self._apply_ownership(dst_item, folder.root)
                else:
                    self._copy_regular_file_atomic(src_item, dst_item, folder.root)

        st_final = os.lstat(dst.logical_path)
        return (
            src.rel_path,
            dst.rel_path,
            _entry_from_stat(dst.rel_path, dst.logical_path.name, st_final),
        )

    def delete_entry(
        self,
        folder_id: str,
        raw_path: str,
        *,
        recursive: bool = False,
    ) -> SharedFolderDeleteResult:
        """Delete a confined file, symlink, or directory inside *folder_id*."""
        folder = self.get_folder(folder_id)
        target = resolve_confined_path(
            folder.root,
            raw_path,
            allow_root=False,
            must_exist=True,
            allow_dangling_target=True,
        )
        assert target.stat_result is not None
        st = target.stat_result
        entry_type = _entry_type_from_stat(st)

        if entry_type != "directory":
            try:
                os.unlink(target.logical_path)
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
            with os.scandir(target.logical_path) as it:
                if any(True for _ in it):
                    raise OmnigentError(
                        f"Directory {target.rel_path!r} is not empty; "
                        "pass recursive=true to delete",
                        code=ErrorCode.CONFLICT,
                    )
            os.rmdir(target.logical_path)
            return SharedFolderDeleteResult(
                folder_id=folder_id,
                path=target.rel_path,
                entry_type="directory",
                bytes_deleted=0,
                entries_deleted=1,
            )

        bytes_deleted = 0
        entries_deleted = 0
        stack: list[tuple[Path, bool]] = [(target.logical_path, False)]
        while stack:
            current_dir, expanded = stack.pop()
            if expanded:
                os.rmdir(current_dir)
                entries_deleted += 1
                continue
            stack.append((current_dir, True))
            with os.scandir(current_dir) as it:
                for item in it:
                    item_path = Path(item.path)
                    item_st = item.stat(follow_symlinks=False)
                    if stat.S_ISDIR(item_st.st_mode):
                        stack.append((item_path, False))
                    else:
                        if stat.S_ISREG(item_st.st_mode):
                            bytes_deleted += item_st.st_size
                        os.unlink(item_path)
                        entries_deleted += 1

        return SharedFolderDeleteResult(
            folder_id=folder_id,
            path=target.rel_path,
            entry_type="directory",
            bytes_deleted=bytes_deleted,
            entries_deleted=entries_deleted,
        )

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
        base_target = resolve_confined_path(
            folder.root, raw_path, allow_root=True, must_exist=True
        )
        start_dir = base_target.resolved_path
        if not start_dir.is_dir():
            raise OmnigentError(
                f"Search path {raw_path!r} is not a directory",
                code=ErrorCode.INVALID_INPUT,
            )

        q = query.strip().lower()
        clamped_limit = max(1, min(limit, _MAX_SEARCH_LIMIT))
        if not q:
            return SharedFolderSearchResult(
                folder_id=folder_id,
                base=base_target.rel_path,
                data=(),
                has_more=False,
                truncated=False,
            )

        include_globs = [glob for item in (include or ()) for glob in split_glob_list(item)]
        exclude_globs = [glob for item in (exclude or ()) for glob in split_glob_list(item)]
        include_regexes = [re.compile(_glob_to_regex(pat), re.IGNORECASE) for pat in include_globs]
        exclude_regexes = [re.compile(_glob_to_regex(pat), re.IGNORECASE) for pat in exclude_globs]

        real_root = Path(os.path.realpath(folder.root))
        base_prefix = f"{base_target.rel_path}/" if base_target.rel_path else ""
        results: list[SharedFolderEntry] = []
        deferred: deque[tuple[Path, str]] = deque()
        scanned = 0
        truncated = False
        stop = False
        visited: set[tuple[int, int]] = set()

        try:
            start_st = os.stat(start_dir)
            visited.add((start_st.st_dev, start_st.st_ino))
        except OSError:
            pass

        def _record_if_match(
            rel_from_base: str, name: str, st: os.stat_result, is_dir: bool
        ) -> None:
            if exclude_regexes and any(rx.match(rel_from_base) for rx in exclude_regexes):
                return
            if include_regexes and not any(rx.match(rel_from_base) for rx in include_regexes):
                return
            if q not in rel_from_base.lower():
                return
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

        def _scan(walk_dir: Path, rel_prefix: str, *, defer_depri: bool) -> None:
            nonlocal scanned, truncated, stop
            queue: deque[tuple[Path, str]] = deque([(walk_dir, rel_prefix)])
            while queue and not stop:
                cur_dir, cur_rel_prefix = queue.popleft()
                try:
                    with os.scandir(cur_dir) as it:
                        items = sorted(it, key=lambda item: item.name)
                except OSError:
                    continue

                subdirs: list[tuple[Path, str, str, os.stat_result, bool]] = []
                files: list[tuple[Path, str, str, os.stat_result]] = []
                for item in items:
                    if item.name.startswith(_TEMP_FILE_PREFIX):
                        continue
                    try:
                        l_st = item.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    item_rel = f"{cur_rel_prefix}{item.name}"
                    item_path = Path(item.path)

                    if stat.S_ISLNK(l_st.st_mode):
                        try:
                            resolved_item = resolve_confined_path(
                                real_root,
                                f"{base_prefix}{item_rel}",
                                allow_root=False,
                                must_exist=True,
                            )
                            t_st = os.stat(resolved_item.resolved_path)
                        except (OmnigentError, OSError):
                            continue
                        if stat.S_ISDIR(t_st.st_mode):
                            if item.name == ".git":
                                continue
                            if exclude_regexes and any(
                                rx.match(item_rel) for rx in exclude_regexes
                            ):
                                continue
                            key = (t_st.st_dev, t_st.st_ino)
                            if key in visited:
                                continue
                            visited.add(key)
                            subdirs.append(
                                (resolved_item.resolved_path, item_rel, item.name, t_st, True)
                            )
                        else:
                            files.append((resolved_item.resolved_path, item_rel, item.name, t_st))
                    elif stat.S_ISDIR(l_st.st_mode):
                        if item.name == ".git":
                            continue
                        if exclude_regexes and any(rx.match(item_rel) for rx in exclude_regexes):
                            continue
                        visited.add((l_st.st_dev, l_st.st_ino))
                        subdirs.append((item_path, item_rel, item.name, l_st, False))
                    else:
                        files.append((item_path, item_rel, item.name, l_st))

                for sub_path, sub_rel, sub_name, sub_st, is_symlink in subdirs:
                    scanned += 1
                    if scanned > _SEARCH_SCAN_BUDGET:
                        truncated = True
                        stop = True
                        return
                    _record_if_match(sub_rel, sub_name, sub_st, True)
                    if defer_depri and sub_name in _DEFAULT_DEPRIORITIZED_DIRS and not is_symlink:
                        deferred.append((sub_path, f"{sub_rel}/"))
                    else:
                        queue.append((sub_path, f"{sub_rel}/"))

                for _file_path, file_rel, file_name, file_st in files:
                    scanned += 1
                    if scanned > _SEARCH_SCAN_BUDGET:
                        truncated = True
                        stop = True
                        return
                    _record_if_match(file_rel, file_name, file_st, False)

        _scan(start_dir, "", defer_depri=True)
        while deferred and not stop:
            depri_dir, depri_prefix = deferred.popleft()
            _scan(depri_dir, depri_prefix, defer_depri=False)

        results.sort(key=lambda item: item.path)
        over_limit = len(results) > clamped_limit
        if over_limit:
            truncated = True
        page = tuple(results[:clamped_limit])
        return SharedFolderSearchResult(
            folder_id=folder_id,
            base=base_target.rel_path,
            data=page,
            has_more=over_limit,
            truncated=truncated,
        )
