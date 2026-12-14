"""Read local finished test results and forward them over the host connection."""

from __future__ import annotations

import asyncio
import heapq
import logging
import stat
import time
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Annotated, Literal
from uuid import uuid4

import httpx
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from omnigent.host.host_telemetry import _is_symlink_or_reparse, _read_bounded_regular_file

POLL_INTERVAL_S = 15
_REPOST_INTERVAL_S = 600
_MAX_FILE_BYTES = 8192
_MAX_BATCH_SIZE = 32
_logger = logging.getLogger(__name__)

type _ShortText = Annotated[str, Field(min_length=1, max_length=64)]
type _TestName = Annotated[str, Field(max_length=200)]
type _Count = Annotated[int, Field(ge=0)]
type _Conclusion = Literal["passed", "failed", "incomplete", "preexisting"]


class _Environment(BaseModel):
    model_config = ConfigDict(strict=True)

    id: _ShortText
    label: _ShortText


class _Failures(BaseModel):
    model_config = ConfigDict(strict=True)

    count: _Count
    first: list[_TestName] = Field(max_length=5)


class _ResultFileV1(BaseModel):
    model_config = ConfigDict(strict=True)

    version: Annotated[int, Field(ge=1, le=1)]
    run: Annotated[str, Field(min_length=1, max_length=128)]
    environment: _Environment
    label: Annotated[str, Field(min_length=1, max_length=80)]
    conclusion: _Conclusion
    failed: _Failures | None = None
    preexisting: _Failures | None = None
    total: _Count | None = None
    session: _ShortText | None = None
    task: _ShortText | None = None
    record: Annotated[str, Field(max_length=300)] | None = None
    finished_at: AwareDatetime
    expires_at: AwareDatetime


class RunResult(BaseModel):
    """Normalized result carried by POST /v1/hosts/{host_id}/test-results."""

    run: str
    environment_id: str
    environment_label: str
    label: str
    conclusion: _Conclusion
    failed_count: int
    failed_first: list[str]
    preexisting_count: int
    preexisting_first: list[str]
    total: int | None
    session: str | None
    task: str | None
    record: str | None
    finished_at: AwareDatetime
    expires_at: AwareDatetime

    @classmethod
    def _from_file(cls, result: _ResultFileV1) -> RunResult:
        failed = result.failed
        preexisting = result.preexisting
        return cls(
            run=result.run,
            environment_id=result.environment.id,
            environment_label=result.environment.label,
            label=result.label,
            conclusion=result.conclusion,
            failed_count=failed.count if failed else 0,
            failed_first=failed.first if failed else [],
            preexisting_count=preexisting.count if preexisting else 0,
            preexisting_first=preexisting.first if preexisting else [],
            total=result.total,
            session=result.session,
            task=result.task,
            record=result.record,
            finished_at=result.finished_at,
            expires_at=result.expires_at,
        )


@dataclass(frozen=True)
class _SpoolFile:
    path: Path
    identity: tuple[int, int, int, int]
    changed_at_ns: int
    claimed: bool = False

    @classmethod
    def at(cls, path: Path) -> _SpoolFile | None:
        info = path.lstat()
        if _is_symlink_or_reparse(info) or not stat.S_ISREG(info.st_mode):
            return None
        if info.st_size > _MAX_FILE_BYTES:
            return None
        return cls(
            path, (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size), info.st_ctime_ns
        )


type _RunKey = tuple[str, str]
type _FreshRuns = dict[_RunKey, tuple[_SpoolFile, RunResult]]
type _ParseCache = dict[_SpoolFile, tuple[float, RunResult] | None]


def _is_plain_directory(path: Path) -> bool:
    info = path.lstat()
    return stat.S_ISDIR(info.st_mode) and not _is_symlink_or_reparse(info)


def read_result_spool(
    data_dir: Path, *, now: float, cache: _ParseCache | None = None
) -> tuple[_FreshRuns, list[_SpoolFile]]:
    """Return validated fresh runs and expired files, with identity for later deletion."""
    if cache is None:
        cache = {}
    spool = data_dir / "run" / "test-results.d"
    try:
        if not _is_plain_directory(spool.parent) or not _is_plain_directory(spool):
            return {}, []
        paths = list(spool.iterdir())
    except OSError:
        return {}, []

    fresh: _FreshRuns = {}
    expired: list[_SpoolFile] = []
    parsed_files: _ParseCache = {}
    for path in paths:
        writer, _, name = path.stem.partition("--")
        if path.suffix != ".json" or not writer or not name:
            continue
        try:
            entry = _SpoolFile.at(path)
            if entry is None:
                continue
            parsed = cache[entry] if entry in cache else _parse_result(entry)
        except OSError:
            continue
        parsed_files[entry] = parsed
        if parsed is None:
            continue
        expires_at, result = parsed
        if expires_at <= now:
            expired.append(entry)
        else:
            key = (result.environment_id, result.run)
            existing = fresh.get(key)
            if existing is None or path.name < existing[0].path.name:
                fresh[key] = (entry, result)
    cache.clear()
    cache.update(parsed_files)
    return fresh, expired


def _parse_result(entry: _SpoolFile) -> tuple[float, RunResult] | None:
    raw = _read_bounded_regular_file(entry.path, max_bytes=_MAX_FILE_BYTES)
    if raw is None or _SpoolFile.at(entry.path) != entry:
        raise OSError("Spool file changed or became unreadable")
    try:
        result = _ResultFileV1.model_validate_json(raw)
        if result.conclusion == "failed" and result.failed is None:
            return None
        return result.expires_at.timestamp(), RunResult._from_file(result)
    except (ValueError, OverflowError):
        return None


def _delete_files(entries: Iterable[_SpoolFile]) -> set[_SpoolFile]:
    retry: set[_SpoolFile] = set()
    for entry in entries:
        path = entry.path
        try:
            if not _is_plain_directory(path.parent.parent) or not _is_plain_directory(path.parent):
                continue
            current = _SpoolFile.at(path)
            if current is None or current.identity != entry.identity:
                continue
            if not entry.claimed:
                if current.changed_at_ns != entry.changed_at_ns:
                    continue
                # Claim under a fresh, still readable spool name before deleting.
                # A racing replacement or a crash leaves a discoverable result.
                claimed = path.rename(path.with_name(f"host--{uuid4().hex}.json"))
                entry = _SpoolFile(claimed, entry.identity, entry.changed_at_ns, claimed=True)
                current = _SpoolFile.at(claimed)
                if current is None or current.identity != entry.identity:
                    continue
            entry.path.unlink()
        except FileNotFoundError:
            pass
        except OSError:
            # On Windows an open handle may prevent unlinking. Try the same file next tick.
            retry.add(entry)
    return retry


class ResultSpool:
    """Forward pending results from a host across tunnel reconnects."""

    def __init__(self, data_dir: Path) -> None:
        self._data_dir = data_dir
        self._supported = True
        self._posted: dict[_RunKey, float] = {}
        self._retry_delete: set[_SpoolFile] = set()
        self._delete_task: asyncio.Task[set[_SpoolFile]] | None = None
        self._parsed: _ParseCache = {}

    def reconnect(self) -> None:
        self._supported = True

    async def _finish_delete(self) -> None:
        if self._delete_task is not None:
            # A disconnect can cancel the waiter while the filesystem call finishes.
            self._retry_delete.update(await asyncio.shield(self._delete_task))
            self._delete_task = None

    async def _delete(self, entries: Iterable[_SpoolFile]) -> None:
        self._delete_task = asyncio.create_task(asyncio.to_thread(_delete_files, entries))
        await self._finish_delete()

    async def forward(
        self,
        client: httpx.AsyncClient,
        url: str,
        build_headers: Callable[[], Awaitable[dict[str, str]]],
        *,
        wall_clock: Callable[[], float] = time.time,
        monotonic_clock: Callable[[], float] = time.monotonic,
    ) -> None:
        await self._finish_delete()
        cache = self._parsed.copy()
        if self._retry_delete:
            retry, self._retry_delete = self._retry_delete, set()
            await self._delete(retry)
        fresh, expired = await asyncio.to_thread(
            read_result_spool, self._data_dir, now=wall_clock(), cache=cache
        )
        self._parsed = cache
        deleting = {entry.path for entry in self._retry_delete}
        expired = [entry for entry in expired if entry.path not in deleting]
        if expired:
            await self._delete(expired)

        now_mono = monotonic_clock()
        self._posted = {
            run: posted
            for run, posted in self._posted.items()
            if now_mono - posted < _REPOST_INTERVAL_S
        }
        if not self._supported or not fresh:
            return
        # ACKs name bare run IDs, so a request can carry each ID only once.
        eligible: dict[str, tuple[_SpoolFile, RunResult]] = {}
        for key, (entry, result) in fresh.items():
            if key in self._posted or entry.path in deleting:
                continue
            existing = eligible.get(result.run)
            if existing is None or _send_order(result) < _send_order(existing[1]):
                eligible[result.run] = (entry, result)
        candidates = heapq.nsmallest(
            _MAX_BATCH_SIZE, eligible.values(), key=lambda pair: _send_order(pair[1])
        )
        if not candidates:
            return

        headers = await build_headers()
        now = wall_clock()
        batch = {
            result.run: (entry, result)
            for entry, result in candidates
            if result.expires_at.timestamp() > now
        }
        if not batch:
            return
        posted_at = monotonic_clock()
        posted_keys = [(result.environment_id, result.run) for _, result in batch.values()]
        self._posted.update(dict.fromkeys(posted_keys, posted_at))
        try:
            response = await client.post(
                url,
                headers=headers,
                json={"results": [result.model_dump(mode="json") for _, result in batch.values()]},
            )
            if response.status_code == 404:
                self._supported = False
                for key in posted_keys:
                    del self._posted[key]
                return
            response.raise_for_status()
            body = response.json()
        except (httpx.HTTPError, ValueError):
            _logger.debug("Could not forward local test results")
            return

        consumed = body.get("consumed") if isinstance(body, dict) else None
        if not isinstance(consumed, list):
            return
        consumed_runs = {run for run in consumed if isinstance(run, str) and run in batch}
        acknowledged = [batch[run][0] for run in consumed_runs]
        if acknowledged:
            await self._delete(acknowledged)


def _send_order(result: RunResult) -> tuple[datetime, str, str]:
    return result.finished_at, result.run, result.environment_id
