"""Bounded, .gitignore-aware cached file indexing for workspace quick-open.

Lists workspace-relative file paths via ``rg --files --null`` (falling back to
``git ls-files`` minus deleted tracked paths, and finally a budgeted
``os.scandir`` walk that refuses to bypass ``.gitignore``), caches listings
briefly per workspace root with single-flight coalescing so interactive typing
does not re-walk the tree, and optionally fuzzy-ranks queries using ``frizbee``
with a pure-Python fallback.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import ntpath
import os
import subprocess
import threading
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, cast

from omnigent.host import workspace_fuzzy
from omnigent.inner._cwd_scan import _DEFAULT_DEPRIORITIZED_DIRS

_logger = logging.getLogger(__name__)

MAX_INDEXED_FILES = 50_000
# Keep serialized sandbox stdout comfortably below os_env's 5,000,000-char cap.
MAX_INDEX_JSON_CHARS = 4_000_000
MAX_INDEX_OUTPUT_BYTES = 5_000_000
MAX_WALK_ENTRIES = 200_000
DEFAULT_LIST_LIMIT = 5_000
MAX_LIST_LIMIT = 20_000
MAX_QUERY_LENGTH = 512
INDEX_TTL_S = 10.0
MAX_CACHED_ROOTS = 16
LIST_TIMEOUT_S = 15

IndexSource = Literal["rg", "git", "walk"]


@dataclass(frozen=True)
class FileIndexEntry:
    """Cached snapshot of workspace-relative file paths for one root."""

    paths: tuple[str, ...]
    truncated: bool
    source: IndexSource
    created_at: float
    degraded: bool = False


def normalize_relative_path(raw: str, *, path_sep: str = os.sep) -> str | None:
    """Normalize a listed path to clean ``/``-separated workspace-relative form.

    Returns ``None`` for empty, absolute, drive-qualified, NUL-bearing, or
    traversal paths. Only converts ``\\`` to ``/`` when ``path_sep == "\\\\"``
    so literal POSIX backslashes in filenames are preserved.
    """
    if not raw or "\x00" in raw:
        return None
    normalized = raw.replace("\\", "/") if path_sep == "\\" else raw
    while normalized.startswith("./"):
        normalized = normalized[2:]
    normalized = normalized.rstrip("/")
    if not normalized or normalized.startswith("/"):
        return None
    if path_sep == "\\" and ntpath.isabs(normalized):
        return None
    if len(normalized) >= 2 and normalized[1] == ":" and normalized[0].isalpha():
        return None
    parts = normalized.split("/")
    if any(part in ("", ".", "..") for part in parts):
        return None
    return normalized


def _json_item_cost(path: str) -> int:
    """Exact JSON character overhead for adding *path* to the ``paths`` list."""
    return len(json.dumps(path, ensure_ascii=False)) + 2


# Stdlib-only script executed inside the session's OS environment sandbox.
_LIST_FILES_SCRIPT_BODY = r"""
import contextlib
import json
import ntpath
import os
import subprocess
import threading
import time


def normalize(raw):
    if not raw or "\x00" in raw:
        return None
    p = raw.replace("\\", "/") if os.sep == "\\" else raw
    while p.startswith("./"):
        p = p[2:]
    p = p.rstrip("/")
    if not p or p.startswith("/"):
        return None
    if os.sep == "\\" and ntpath.isabs(p):
        return None
    if len(p) >= 2 and p[1] == ":" and p[0].isalpha():
        return None
    parts = p.split("/")
    if any(part in ("", ".", "..") for part in parts):
        return None
    return p


def json_item_cost(path):
    return len(json.dumps(path, ensure_ascii=False)) + 2


def run_bounded_nul(args, deadline, require_exists=False):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return [], True, False
    try:
        proc = subprocess.Popen(
            args,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
        )
    except FileNotFoundError:
        return None, False, False

    expired = threading.Event()

    def kill_proc():
        expired.set()
        with contextlib.suppress(OSError):
            proc.kill()

    timer = threading.Timer(remaining, kill_proc)
    timer.start()
    seen = {}
    truncated = False
    read_bytes = 0
    json_chars = 128
    buf = b""

    def accept(raw_item):
        nonlocal truncated, json_chars
        if not raw_item:
            return
        try:
            text = raw_item.decode("utf-8")
        except UnicodeDecodeError:
            return
        path = normalize(text)
        if path is None or path in seen:
            return
        if require_exists and not os.path.lexists(path):
            return
        cost = json_item_cost(path)
        if len(seen) >= max_files or json_chars + cost > max_json_chars:
            truncated = True
            return
        seen[path] = None
        json_chars += cost

    try:
        while True:
            chunk = proc.stdout.read(65536)
            if not chunk:
                break
            read_bytes += len(chunk)
            buf += chunk
            parts = buf.split(b"\x00")
            buf = parts.pop()
            for raw_item in parts:
                accept(raw_item)
                if truncated:
                    break
            if truncated or read_bytes >= max_bytes or time.monotonic() >= deadline:
                truncated = True
                break
        if not truncated and buf:
            accept(buf)
    finally:
        if proc.poll() is None:
            with contextlib.suppress(OSError):
                proc.kill()
        proc.wait()
        timer.cancel()
        if proc.stdout is not None:
            proc.stdout.close()

    if expired.is_set():
        truncated = True
    ok = proc.returncode in (0, 1) or truncated
    return sorted(seen), truncated, ok


def walk_fallback(deadline):
    seen = {}
    budget_hit = False
    degraded = False
    json_chars = 128
    visited = 0
    stack = ["."]
    while stack:
        if time.monotonic() >= deadline or visited >= max_walk_entries:
            budget_hit = True
            break
        cur = stack.pop()
        subdirs = []
        files = []
        has_gitignore = False
        try:
            with os.scandir(cur) as it:
                for entry in it:
                    visited += 1
                    if visited > max_walk_entries or (
                        visited % 256 == 0 and time.monotonic() >= deadline
                    ):
                        budget_hit = True
                        break
                    name = entry.name
                    if name == ".gitignore":
                        has_gitignore = True
                        break
                    if name == ".git":
                        continue
                    try:
                        is_dir = entry.is_dir(follow_symlinks=False)
                    except OSError:
                        continue
                    if is_dir:
                        if name not in skip_dirs:
                            subdirs.append(entry.path)
                    else:
                        files.append(entry.path)
        except OSError:
            continue
        if has_gitignore:
            # Never bypass .gitignore rules when neither rg nor git is available,
            # while continuing to scan visible sibling directories.
            degraded = True
            continue
        if budget_hit:
            break
        for rel in sorted(files):
            path = normalize(rel)
            if path is None or path in seen:
                continue
            cost = json_item_cost(path)
            if len(seen) >= max_files or json_chars + cost > max_json_chars:
                budget_hit = True
                return sorted(seen), True, degraded
            seen[path] = None
            json_chars += cost
        for sub in sorted(subdirs, reverse=True):
            stack.append(sub)
    return sorted(seen), budget_hit or degraded, degraded


deadline = time.monotonic() + timeout_s
degraded = False
paths, truncated, ok = run_bounded_nul(
    [
        "rg",
        "--files",
        "--null",
        "--no-config",
        "--hidden",
        "--no-require-git",
        "--glob=!.git",
        "--color=never",
    ],
    deadline,
)
source = "rg"
if paths is None or (not ok and not paths):
    paths, truncated, ok = run_bounded_nul(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z", "--", "."],
        deadline,
        require_exists=True,
    )
    source = "git"
if paths is None or (not ok and not paths):
    paths, truncated, degraded = walk_fallback(deadline)
    source = "walk"

print(
    json.dumps(
        {"paths": paths, "truncated": truncated, "source": source, "degraded": degraded},
        ensure_ascii=False,
    )
)
"""


def list_workspace_files_script(
    *,
    max_files: int = MAX_INDEXED_FILES,
    max_bytes: int = MAX_INDEX_OUTPUT_BYTES,
    max_json_chars: int = MAX_INDEX_JSON_CHARS,
    max_walk_entries: int = MAX_WALK_ENTRIES,
    timeout: int = LIST_TIMEOUT_S,
) -> str:
    """Build the stdlib-only script that lists workspace files inside a sandbox."""
    header = "\n".join(
        [
            f"max_files = {int(max_files)}",
            f"max_bytes = {int(max_bytes)}",
            f"max_json_chars = {int(max_json_chars)}",
            f"max_walk_entries = {int(max_walk_entries)}",
            f"timeout_s = {int(timeout)}",
            f"skip_dirs = set({json.dumps(sorted(_DEFAULT_DEPRIORITIZED_DIRS))})",
        ]
    )
    return header + "\n" + _LIST_FILES_SCRIPT_BODY


def parse_listed_files_payload(stdout: str) -> FileIndexEntry:
    """Parse and strictly validate JSON printed by :func:`list_workspace_files_script`."""
    raw = json.loads(stdout)
    if not isinstance(raw, dict):
        raise ValueError("Invalid workspace file index payload: expected object")
    raw_paths = raw.get("paths")
    if not isinstance(raw_paths, list):
        raise ValueError("Invalid workspace file index payload: paths must be a list")
    raw_truncated = raw.get("truncated")
    if not isinstance(raw_truncated, bool):
        raise ValueError("Invalid workspace file index payload: truncated must be a bool")
    source_val = raw.get("source")
    if source_val not in ("rg", "git", "walk"):
        raise ValueError("Invalid workspace file index payload: unknown source")
    if "degraded" not in raw or not isinstance(raw["degraded"], bool):
        raise ValueError("Invalid workspace file index payload: degraded must be a bool")
    raw_degraded = raw["degraded"]

    cleaned: list[str] = []
    seen: set[str] = set()
    for item in raw_paths:
        if not isinstance(item, str):
            raise ValueError("Invalid workspace file index payload: path entries must be strings")
        # Paths coming from the sandbox script are already normalized to `/`, so preserve
        # literal POSIX backslashes by passing path_sep="/".
        path = normalize_relative_path(item, path_sep="/")
        if path is None or path in seen:
            continue
        seen.add(path)
        cleaned.append(path)

    return FileIndexEntry(
        paths=tuple(cleaned),
        truncated=raw_truncated,
        source=cast("IndexSource", source_val),
        created_at=time.monotonic(),
        degraded=raw_degraded,
    )


def _run_local_bounded_nul(
    root: Path,
    args: Sequence[str],
    *,
    deadline: float,
    require_exists: bool = False,
    max_files: int = MAX_INDEXED_FILES,
    max_bytes: int = MAX_INDEX_OUTPUT_BYTES,
    max_json_chars: int = MAX_INDEX_JSON_CHARS,
) -> tuple[list[str] | None, bool, bool]:
    """Run NUL-delimited ``rg`` or ``git`` in *root*, returning ``(paths, truncated, ok)``."""
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return [], True, False
    try:
        proc = subprocess.Popen(
            args,
            cwd=str(root),
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
        )
    except FileNotFoundError:
        return None, False, False

    expired = threading.Event()

    def _kill() -> None:
        expired.set()
        with contextlib.suppress(OSError):
            proc.kill()

    timer = threading.Timer(remaining, _kill)
    timer.start()
    seen: dict[str, None] = {}
    truncated = False
    read_bytes = 0
    json_chars = 128
    buf = b""
    root_str = str(root)

    def _accept(raw_item: bytes) -> None:
        nonlocal truncated, json_chars
        if not raw_item:
            return
        try:
            text = raw_item.decode("utf-8")
        except UnicodeDecodeError:
            return
        path = normalize_relative_path(text)
        if path is None or path in seen:
            return
        if require_exists and not os.path.lexists(os.path.join(root_str, path)):
            return
        cost = _json_item_cost(path)
        if len(seen) >= max_files or json_chars + cost > max_json_chars:
            truncated = True
            return
        seen[path] = None
        json_chars += cost

    try:
        assert proc.stdout is not None
        while True:
            chunk = proc.stdout.read(65536)
            if not chunk:
                break
            read_bytes += len(chunk)
            buf += chunk
            parts = buf.split(b"\x00")
            buf = parts.pop()
            for raw_item in parts:
                _accept(raw_item)
                if truncated:
                    break
            if truncated or read_bytes >= max_bytes or time.monotonic() >= deadline:
                truncated = True
                break
        if not truncated and buf:
            _accept(buf)
    finally:
        if proc.poll() is None:
            with contextlib.suppress(OSError):
                proc.kill()
        proc.wait()
        timer.cancel()
        if proc.stdout is not None:
            proc.stdout.close()

    if expired.is_set():
        truncated = True
    ok = proc.returncode in (0, 1) or truncated
    return sorted(seen), truncated, ok


def _walk_local_fallback(
    root: Path,
    *,
    deadline: float,
    max_files: int = MAX_INDEXED_FILES,
    max_json_chars: int = MAX_INDEX_JSON_CHARS,
    max_walk_entries: int = MAX_WALK_ENTRIES,
) -> tuple[list[str], bool, bool]:
    """Bounded ``os.scandir`` fallback when neither ``rg`` nor Git is available.

    Refuses to bypass ``.gitignore``: any directory containing a ``.gitignore``
    is skipped and marked ``degraded=True, truncated=True``.
    """
    seen: dict[str, None] = {}
    budget_hit = False
    degraded = False
    json_chars = 128
    visited = 0
    root_str = str(root)
    cut = len(root_str.rstrip(os.sep)) + 1
    skip_dirs = _DEFAULT_DEPRIORITIZED_DIRS
    stack: list[str] = [root_str]

    while stack:
        if time.monotonic() >= deadline or visited >= max_walk_entries:
            budget_hit = True
            break
        cur = stack.pop()
        subdirs: list[str] = []
        files: list[str] = []
        has_gitignore = False
        try:
            with os.scandir(cur) as it:
                for entry in it:
                    visited += 1
                    if visited > max_walk_entries or (
                        visited % 256 == 0 and time.monotonic() >= deadline
                    ):
                        budget_hit = True
                        break
                    name = entry.name
                    if name == ".gitignore":
                        has_gitignore = True
                        break
                    if name == ".git":
                        continue
                    try:
                        is_dir = entry.is_dir(follow_symlinks=False)
                    except OSError:
                        continue
                    if is_dir:
                        if name not in skip_dirs:
                            subdirs.append(entry.path)
                    else:
                        files.append(entry.path)
        except OSError:
            continue
        if has_gitignore:
            degraded = True
            continue
        if budget_hit:
            break
        for abs_path in sorted(files):
            rel = abs_path[cut:]
            path = normalize_relative_path(rel)
            if path is None or path in seen:
                continue
            cost = _json_item_cost(path)
            if len(seen) >= max_files or json_chars + cost > max_json_chars:
                budget_hit = True
                return sorted(seen), True, degraded
            seen[path] = None
            json_chars += cost
        for sub in sorted(subdirs, reverse=True):
            stack.append(sub)
    return sorted(seen), budget_hit or degraded, degraded


def list_workspace_files_local(
    root: Path,
    *,
    max_files: int = MAX_INDEXED_FILES,
    max_bytes: int = MAX_INDEX_OUTPUT_BYTES,
    max_json_chars: int = MAX_INDEX_JSON_CHARS,
    max_walk_entries: int = MAX_WALK_ENTRIES,
    timeout: int = LIST_TIMEOUT_S,
) -> FileIndexEntry:
    """List workspace files directly on the host with ``rg`` → ``git`` → ``os.scandir``."""
    deadline = time.monotonic() + timeout
    degraded = False
    paths, truncated, ok = _run_local_bounded_nul(
        root,
        [
            "rg",
            "--files",
            "--null",
            "--no-config",
            "--hidden",
            "--no-require-git",
            "--glob=!.git",
            "--color=never",
        ],
        deadline=deadline,
        max_files=max_files,
        max_bytes=max_bytes,
        max_json_chars=max_json_chars,
    )
    source: IndexSource = "rg"
    if paths is None or (not ok and not paths):
        paths, truncated, ok = _run_local_bounded_nul(
            root,
            ["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z", "--", "."],
            deadline=deadline,
            require_exists=True,
            max_files=max_files,
            max_bytes=max_bytes,
            max_json_chars=max_json_chars,
        )
        source = "git"
    if paths is None or (not ok and not paths):
        paths, truncated, degraded = _walk_local_fallback(
            root,
            deadline=deadline,
            max_files=max_files,
            max_json_chars=max_json_chars,
            max_walk_entries=max_walk_entries,
        )
        source = "walk"
    return FileIndexEntry(
        paths=tuple(paths),
        truncated=truncated,
        source=source,
        created_at=time.monotonic(),
        degraded=degraded,
    )


class _SyncInflight:
    """Single-flight coordination state for one synchronous index build."""

    __slots__ = ("done", "entry", "error")

    def __init__(self) -> None:
        self.done = threading.Event()
        self.entry: FileIndexEntry | None = None
        self.error: BaseException | None = None


class FileIndexCache:
    """Short-TTL LRU cache of workspace file listings with single-flight coalescing."""

    def __init__(
        self,
        *,
        ttl_s: float = INDEX_TTL_S,
        max_entries: int = MAX_CACHED_ROOTS,
    ) -> None:
        self._ttl_s = ttl_s
        self._max_entries = max_entries
        self._entries: OrderedDict[str, FileIndexEntry] = OrderedDict()
        self._lock = threading.Lock()
        self._inflight_sync: dict[str, _SyncInflight] = {}
        self._inflight_async: dict[str, asyncio.Task[FileIndexEntry]] = {}

    def get(self, key: str, *, now: float | None = None) -> FileIndexEntry | None:
        """Return a fresh cached entry for *key*, or ``None``."""
        current = time.monotonic() if now is None else now
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return None
            if current - entry.created_at >= self._ttl_s:
                self._entries.pop(key, None)
                return None
            self._entries.move_to_end(key)
            return entry

    def put(self, key: str, entry: FileIndexEntry) -> FileIndexEntry:
        """Store *entry* under *key*, keeping the fresher snapshot and evicting LRU."""
        with self._lock:
            existing = self._entries.get(key)
            if existing is not None and existing.created_at > entry.created_at:
                self._entries.move_to_end(key)
                return existing
            self._entries[key] = entry
            self._entries.move_to_end(key)
            while len(self._entries) > self._max_entries:
                self._entries.popitem(last=False)
        return entry

    def get_or_build(
        self,
        key: str,
        builder: Callable[[], FileIndexEntry],
        *,
        refresh: bool = False,
    ) -> FileIndexEntry:
        """Return cached entry for *key*, coalescing concurrent builds and refreshes."""
        while True:
            with self._lock:
                if not refresh:
                    existing = self._entries.get(key)
                    if existing is not None:
                        if time.monotonic() - existing.created_at < self._ttl_s:
                            self._entries.move_to_end(key)
                            return existing
                        self._entries.pop(key, None)
                inflight = self._inflight_sync.get(key)
                if inflight is None:
                    inflight = _SyncInflight()
                    self._inflight_sync[key] = inflight
                    is_leader = True
                else:
                    is_leader = False

            if not is_leader:
                inflight.done.wait()
                if inflight.error is not None:
                    raise inflight.error
                if inflight.entry is not None:
                    return inflight.entry
                continue

            try:
                entry = builder()
                stored = self.put(key, entry)
                inflight.entry = stored
                return stored
            except BaseException as exc:
                inflight.error = exc
                raise
            finally:
                with self._lock:
                    if self._inflight_sync.get(key) is inflight:
                        self._inflight_sync.pop(key, None)
                inflight.done.set()

    async def get_or_build_async(
        self,
        key: str,
        builder: Callable[[], Awaitable[FileIndexEntry]],
        *,
        refresh: bool = False,
    ) -> FileIndexEntry:
        """Async single-flight build coalescing concurrent misses and refreshes for *key*."""
        if not refresh:
            cached = self.get(key)
            if cached is not None:
                return cached

        task = self._inflight_async.get(key)
        if task is None:

            async def _run() -> FileIndexEntry:
                try:
                    entry = await builder()
                    return self.put(key, entry)
                finally:
                    if self._inflight_async.get(key) is task:
                        self._inflight_async.pop(key, None)

            task = asyncio.create_task(_run())
            self._inflight_async[key] = task
            # Consume unhandled exceptions if every waiting caller cancels before completion.
            task.add_done_callback(lambda done: done.exception() if not done.cancelled() else None)

        return await asyncio.shield(task)

    def clear(self) -> None:
        """Drop all cached listings."""
        with self._lock:
            self._entries.clear()
            self._inflight_sync.clear()
        self._inflight_async.clear()


_default_cache = FileIndexCache()
_fuzzy_corpora = workspace_fuzzy.CorpusCache()


def default_file_index_cache() -> FileIndexCache:
    """Return the process-wide workspace file-index cache."""
    return _default_cache


def clear_file_index_cache() -> None:
    """Clear the process-wide file-index cache (primarily for tests)."""
    _default_cache.clear()


def _fallback_subsequence_match(needle: str, haystack: str) -> tuple[int, list[int]] | None:
    """Score a case-insensitive subsequence match of *needle* in *haystack*."""
    lower = haystack.lower()
    exact_idx = lower.find(needle)
    if exact_idx != -1:
        is_exact = len(needle) == len(lower)
        is_prefix = exact_idx == 0
        is_boundary = is_prefix or haystack[exact_idx - 1] in "/_- ."
        score = 1000 if is_exact else (800 if is_prefix else (650 if is_boundary else 500))
        score -= exact_idx
        return score, list(range(exact_idx, exact_idx + len(needle)))

    indices: list[int] = []
    pos = 0
    for ch in needle:
        found = lower.find(ch, pos)
        if found == -1:
            return None
        indices.append(found)
        pos = found + 1
    span = indices[-1] - indices[0] + 1
    boundaries = sum(
        1
        for i in indices
        if i == 0
        or haystack[i - 1] in "/_- ."
        or (haystack[i].isupper() and haystack[i - 1].islower())
    )
    score = 200 + boundaries * 20 - span - indices[0]
    return score, indices


def _fallback_fuzzy_rank(
    paths: Sequence[str], query: str, limit: int
) -> tuple[list[dict[str, object]], bool]:
    """Pure-Python multi-token fuzzy ranker used when ``frizbee`` is unavailable."""
    tokens = [tok.lower() for tok in query.split() if tok]
    if not tokens or limit <= 0:
        return [], False

    scored: list[tuple[int, int, str, list[int]]] = []
    for path in paths:
        slash = path.rfind("/")
        name = path[slash + 1 :] if slash != -1 else path
        name_offset = slash + 1 if slash != -1 else 0
        total_score = 0
        matched: set[int] = set()
        ok = True
        for token in tokens:
            name_hit = _fallback_subsequence_match(token, name)
            path_hit = _fallback_subsequence_match(token, path)
            if name_hit is None and path_hit is None:
                ok = False
                break
            if name_hit is not None:
                total_score += name_hit[0] * 2
                matched.update(name_offset + i for i in name_hit[1])
            elif path_hit is not None:
                total_score += path_hit[0]
                matched.update(path_hit[1])
        if ok:
            scored.append((-total_score, len(path), path, sorted(matched)))

    scored.sort(key=lambda item: (item[0], item[1], item[2]))
    has_more = len(scored) > limit
    results: list[dict[str, object]] = [
        {"path": path, "matched_indices": indices} for _, _, path, indices in scored[:limit]
    ]
    return results, has_more


def rank_indexed_paths(
    paths: Sequence[str],
    query: str | None,
    limit: int,
    *,
    cache_key: str = "",
) -> tuple[list[dict[str, object]], bool]:
    """Filter and rank *paths* for *query*, or return the first *limit* paths when blank."""
    capped_limit = max(1, min(limit, MAX_LIST_LIMIT))
    trimmed = (query or "").strip()
    if not trimmed:
        return [{"path": p} for p in paths[:capped_limit]], len(paths) > capped_limit

    if workspace_fuzzy.available() and paths:
        corpus = _fuzzy_corpora.corpus(
            cache_key or id(paths),
            (paths,),
            lambda: list(paths),
        )
        ranked, has_more = workspace_fuzzy.rank([corpus], trimmed, capped_limit)
        return [
            {"path": hit.path, "matched_indices": hit.matched_indices} for hit in ranked
        ], has_more

    return _fallback_fuzzy_rank(paths, trimmed, capped_limit)


def build_files_index_payload(
    entry: FileIndexEntry,
    *,
    query: str | None = None,
    limit: int = DEFAULT_LIST_LIMIT,
    cache_key: str = "",
) -> dict[str, object]:
    """Format a :class:`FileIndexEntry` into the REST ``/files-index`` JSON payload."""
    data, has_more = rank_indexed_paths(entry.paths, query, limit, cache_key=cache_key)
    return {
        "object": "list",
        "data": data,
        "total": len(entry.paths),
        "has_more": has_more,
        "truncated": entry.truncated,
        "degraded": entry.degraded,
        "source": entry.source,
    }
