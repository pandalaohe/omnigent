"""Bounded reader for server-local test environment snapshots."""

from __future__ import annotations

import json
import os
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from heapq import nsmallest
from itertools import islice
from pathlib import Path
from threading import Lock
from typing import Literal
from urllib.parse import urlsplit

from cachetools import LRUCache

from omnigent.db.workspace_cache import WorkspaceScopedCache
from omnigent.host.host_telemetry import (
    _parse_aware_iso,
    _read_bounded_regular_file,
)

_DIRECTORY = "test-environments.d"
_MAX_FILES = 16
_MAX_BYTES = 64 * 1024
_MAX_RUNS_PER_STATUS = 200
_STALE_SECONDS = 24 * 60 * 60
_DIRECTORY_FLAGS = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
_SUPPORTS_DIR_FD = (
    hasattr(os, "O_DIRECTORY")
    and hasattr(os, "O_NOFOLLOW")
    and os.open in os.supports_dir_fd
    and os.stat in os.supports_dir_fd
    and os.stat in os.supports_follow_symlinks
    and os.scandir in os.supports_fd
)


@dataclass(frozen=True)
class TestRunLink:
    label: str
    url: str


@dataclass(frozen=True)
class TestRunView:
    id: str
    label: str
    status: Literal["running", "queued"]
    rank: int | None
    started_at: str | None
    task: str | None
    session: str | None
    link: TestRunLink | None


@dataclass(frozen=True)
class TestEnvironmentView:
    id: str
    label: str
    state: Literal["live", "stale"]
    reported_at: str | None
    running: int
    queued: int
    runs: list[TestRunView]


@dataclass(frozen=True)
class _Snapshot:
    label: str
    reported_at: str
    expires_at: float
    running: int
    queued: int
    runs: tuple[TestRunView, ...]


def _text(value: object, limit: int) -> str | None:
    if (
        isinstance(value, str)
        and 0 < len(value) <= limit
        and value.isprintable()
        and value.strip()
    ):
        return value
    return None


def _parse_link(value: object) -> TestRunLink | None:
    if not isinstance(value, dict):
        return None
    label, url = _text(value.get("label"), 32), _text(value.get("url"), 500)
    if label is None or url is None:
        return None
    try:
        parts = urlsplit(url)
        if parts.scheme in {"http", "https"} and parts.hostname:
            return TestRunLink(label, url)
    except ValueError:
        pass
    return None


def _parse_run(value: object, status: Literal["running", "queued"]) -> TestRunView | None:
    if not isinstance(value, dict) or value.get("status") != status:
        return None
    run_id, label = _text(value.get("id"), 128), _text(value.get("label"), 80)
    if run_id is None or label is None:
        return None
    rank = None
    started_at = None
    if status == "queued":
        rank = value.get("rank")
        if type(rank) is not int or rank < 1:
            return None
    else:
        started_at, _ = _parse_aware_iso(_text(value.get("started_at"), 64))
        if started_at is None:
            return None

    return TestRunView(
        run_id,
        label,
        status,
        rank,
        started_at,
        _text(value.get("task"), 64),
        _text(value.get("session"), 64),
        _parse_link(value.get("link")),
    )


def _parse_snapshot(data: bytes, environment_id: str) -> _Snapshot | None:
    try:
        payload = json.loads(data.decode("utf-8"))
    except (ValueError, RecursionError):
        return None
    if not isinstance(payload, dict) or type(payload.get("version")) is not int:
        return None
    if payload["version"] != 1:
        return None
    environment = payload.get("environment")
    running, queued = payload.get("running"), payload.get("queued")
    if (
        not isinstance(environment, dict)
        or not isinstance(running, list)
        or not isinstance(queued, list)
    ):
        return None
    reported_at, _ = _parse_aware_iso(_text(payload.get("generated_at"), 64))
    _, expires_at = _parse_aware_iso(_text(payload.get("expires_at"), 64))
    if reported_at is None or expires_at is None:
        return None

    runs = tuple(
        view
        for status, entries in (("running", running), ("queued", queued))
        for row in islice(entries, _MAX_RUNS_PER_STATUS)
        if (view := _parse_run(row, status)) is not None
    )
    label = _text(environment.get("label"), 64) or environment_id
    return _Snapshot(label, reported_at, expires_at, len(running), len(queued), runs)


@contextmanager
def _open_directory(directory: Path) -> Iterator[int]:
    """Pin both path components without following symlinks."""
    run_fd = os.open(directory.parent, _DIRECTORY_FLAGS)
    try:
        directory_fd = os.open(directory.name, _DIRECTORY_FLAGS, dir_fd=run_fd)
        try:
            yield directory_fd
        finally:
            os.close(directory_fd)
    finally:
        os.close(run_fd)


def _stat_key(entry: os.stat_result) -> tuple[int, int, int, int, int, int]:
    return (
        entry.st_dev,
        entry.st_ino,
        entry.st_mode,
        entry.st_size,
        entry.st_mtime_ns,
        entry.st_ctime_ns,
    )


# Cache unprojected reporter data under the current workspace. The stat key
# and clock are evaluated independently on every read.
_cache = WorkspaceScopedCache[Path, tuple[tuple[int, ...], _Snapshot | None]](
    lambda: LRUCache(maxsize=_MAX_FILES)
)
_cache_lock = Lock()


def read_test_environments(data_dir: Path, *, now: float) -> list[TestEnvironmentView]:
    """Read at most 16 snapshots in filename order without writing reporter files."""
    if not _SUPPORTS_DIR_FD:
        return []

    directory = data_dir / "run" / _DIRECTORY
    views: list[TestEnvironmentView] = []
    with _cache_lock:
        try:
            with _open_directory(directory) as directory_fd:
                with os.scandir(directory_fd) as entries:
                    names = nsmallest(
                        _MAX_FILES,
                        (
                            entry.name
                            for entry in entries
                            if entry.name.endswith(".json") and _text(Path(entry.name).stem, 64)
                        ),
                    )
                for name in names:
                    path = directory / name
                    environment_id = path.stem
                    try:
                        entry = os.lstat(name, dir_fd=directory_fd)
                    except OSError:
                        continue
                    key = _stat_key(entry)
                    cached = _cache.get(path)
                    snapshot = None
                    try:
                        if cached is not None and cached[0] == key:
                            snapshot = cached[1]
                        else:
                            data = _read_bounded_regular_file(
                                Path(name),
                                max_bytes=_MAX_BYTES,
                                dir_fd=directory_fd,
                            )
                            if data is not None:
                                snapshot = _parse_snapshot(data, environment_id)
                            # An in-place edit or replacement during the read
                            # must not be associated with the old stat key.
                            if _stat_key(os.lstat(name, dir_fd=directory_fd)) != key:
                                continue
                            _cache[path] = key, snapshot
                    except OSError:
                        # A transient read failure is retried next request.
                        snapshot = None

                    expires_at = snapshot.expires_at if snapshot is not None else entry.st_mtime
                    if now >= expires_at + _STALE_SECONDS:
                        continue
                    live = snapshot is not None and now < expires_at
                    views.append(
                        TestEnvironmentView(
                            environment_id,
                            snapshot.label if snapshot is not None else environment_id,
                            "live" if live else "stale",
                            snapshot.reported_at if snapshot is not None else None,
                            snapshot.running if live else 0,
                            snapshot.queued if live else 0,
                            list(snapshot.runs) if live else [],
                        )
                    )
        except OSError:
            return []
    return views
