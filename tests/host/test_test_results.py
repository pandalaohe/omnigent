"""Host result-spool and test-results HTTP contract, with a local ASGI stub."""

from __future__ import annotations

import asyncio
import json
import threading
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from omnigent.host.test_results import ResultSpool, read_result_spool

_NOW = datetime(2026, 1, 1, tzinfo=UTC)
_URL = "https://server.example.test/v1/hosts/test-host/test-results"
_HEADERS = {"Authorization": "Bearer sample", "X-Workspace": "example"}


async def _connect_headers() -> dict[str, str]:
    return _HEADERS


def _write_result(data_dir: Path, stem: str, run: str, **fields: Any) -> Path:
    spool = data_dir / "run" / "test-results.d"
    spool.mkdir(parents=True, exist_ok=True)
    payload = {
        "version": 1,
        "run": run,
        "environment": {"id": "ci", "label": "Test server"},
        "label": "Related tests",
        "conclusion": "failed",
        "failed": {"count": 2, "first": ["tests/test_sample.py::test_one"]},
        "finished_at": (_NOW - timedelta(minutes=1)).isoformat(),
        "expires_at": (_NOW + timedelta(hours=1)).isoformat(),
        **fields,
    }
    path = spool / f"{stem}.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def test_reads_any_writer_and_skips_invalid_files(tmp_path: Path) -> None:
    record = r"C:\Build Results\sample.gate.json"
    _write_result(tmp_path, "another-writer--filename", "fresh", record=record, extra="ignored")
    expired = _write_result(tmp_path, "probe--expired", "old", expires_at=_NOW.isoformat())
    _write_result(tmp_path, "probe--wrong-version", "v2", version=2)
    _write_result(tmp_path, "probe--missing-failed", "missing-failed", failed=None)
    _write_result(
        tmp_path, "probe--invalid-count", "invalid-count", failed={"count": True, "first": []}
    )
    _write_result(tmp_path, "probe--naive-time", "naive-time", finished_at="2026-01-01T00:00:00")
    _write_result(tmp_path, "probe--oversized", "large", extra="x" * 8192)
    _write_result(tmp_path, "no-separator", "temporary")
    bad = _write_result(tmp_path, "probe--invalid-json", "bad")
    bad.write_bytes(b"{")

    fresh, expired_files = read_result_spool(tmp_path, now=_NOW.timestamp())

    assert list(fresh) == [("ci", "fresh")]
    assert fresh["ci", "fresh"][1].record == record
    assert [entry.path for entry in expired_files] == [expired]


@pytest.mark.parametrize("ancestor", ["run", "test-results.d"])
def test_skips_windows_reparse_directories(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ancestor: str
) -> None:
    _write_result(tmp_path, "probe--fresh", "fresh")
    original_lstat = Path.lstat

    def lstat(path: Path):
        attrs = original_lstat(path)
        if path.name == ancestor:
            return SimpleNamespace(st_mode=attrs.st_mode, st_file_attributes=0x400)
        return attrs

    monkeypatch.setattr(Path, "lstat", lstat)
    assert read_result_spool(tmp_path, now=_NOW.timestamp()) == ({}, [])


@pytest.mark.asyncio
async def test_older_server_keeps_fresh_results_until_expiry_and_reconnect(tmp_path: Path) -> None:
    first = _write_result(tmp_path, "probe--first", "first")
    second = _write_result(
        tmp_path, "probe--second", "second", expires_at=(_NOW + timedelta(seconds=15)).isoformat()
    )
    requests: list[dict] = []

    async def post(request: Request) -> JSONResponse:
        assert request.headers["Authorization"] == _HEADERS["Authorization"]
        assert request.headers["X-Workspace"] == _HEADERS["X-Workspace"]
        body = await request.json()
        requests.append(body)
        if len(requests) == 1:
            return JSONResponse({}, status_code=404)
        return JSONResponse({"consumed": ["first"]})

    stub = Starlette(routes=[Route("/v1/hosts/test-host/test-results", post, methods=["POST"])])
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=stub)) as client:
        spool = ResultSpool(tmp_path)
        await spool.forward(
            client,
            _URL,
            _connect_headers,
            wall_clock=lambda: _NOW.timestamp(),
            monotonic_clock=lambda: 0,
        )
        assert first.exists() and second.exists()
        await spool.forward(
            client,
            _URL,
            _connect_headers,
            wall_clock=lambda: _NOW.timestamp() + 15,
            monotonic_clock=lambda: 15,
        )
        assert first.exists() and not second.exists()
        assert len(requests) == 1
        spool.reconnect()
        await spool.forward(
            client,
            _URL,
            _connect_headers,
            wall_clock=lambda: _NOW.timestamp() + 15,
            monotonic_clock=lambda: 15,
        )

    assert not first.exists()
    assert len(requests) == 2
    assert requests[1]["results"][0] == {
        "run": "first",
        "environment_id": "ci",
        "environment_label": "Test server",
        "label": "Related tests",
        "conclusion": "failed",
        "failed_count": 2,
        "failed_first": ["tests/test_sample.py::test_one"],
        "preexisting_count": 0,
        "preexisting_first": [],
        "total": None,
        "session": None,
        "task": None,
        "record": None,
        "finished_at": "2025-12-31T23:59:00Z",
        "expires_at": "2026-01-01T01:00:00Z",
    }


@pytest.mark.asyncio
async def test_oldest_first_and_no_starvation_with_forty_pending_runs(tmp_path: Path) -> None:
    for index in reversed(range(40)):
        offset = timezone(timedelta(hours=8 if index % 2 else -5))
        finished = (_NOW - timedelta(seconds=40 - index)).astimezone(offset)
        _write_result(
            tmp_path, f"probe--{39 - index:02}", str(index), finished_at=finished.isoformat()
        )
    posted: list[list[str]] = []

    def post(request: httpx.Request) -> httpx.Response:
        posted.append([row["run"] for row in json.loads(request.content)["results"]])
        # Unsent run ids in the reply cannot trigger deletion.
        return httpx.Response(200, json={"consumed": ["39"] if len(posted) == 1 else []})

    spool = ResultSpool(tmp_path)
    async with httpx.AsyncClient(transport=httpx.MockTransport(post)) as client:
        for second in (0, 15, 599, 600):
            await spool.forward(
                client,
                _URL,
                _connect_headers,
                wall_clock=lambda second=second: _NOW.timestamp() + second,
                monotonic_clock=lambda second=second: second,
            )

    assert posted == [
        list(map(str, range(32))),
        list(map(str, range(32, 40))),
        list(map(str, range(32))),
    ]
    assert (tmp_path / "run" / "test-results.d" / "probe--00.json").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["rename", "unlink"])
async def test_acknowledged_windows_sharing_failure_retries_delete_next_tick(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    path = _write_result(tmp_path, "probe--result with spaces", "retry")
    filesystem_operation = getattr(Path, operation)
    attempts = 0

    def locked_on_first_call(candidate: Path, *args, **kwargs):
        nonlocal attempts
        if candidate.parent == path.parent:
            attempts += 1
            if attempts == 1:
                error = PermissionError("sharing violation")
                error.winerror = 32
                raise error
        return filesystem_operation(candidate, *args, **kwargs)

    monkeypatch.setattr(Path, operation, locked_on_first_call)
    posts = 0

    def post(_: httpx.Request) -> httpx.Response:
        nonlocal posts
        posts += 1
        return httpx.Response(200, json={"consumed": ["retry"]})

    spool = ResultSpool(tmp_path)
    async with httpx.AsyncClient(transport=httpx.MockTransport(post)) as client:
        await spool.forward(
            client,
            _URL,
            _connect_headers,
            wall_clock=lambda: _NOW.timestamp(),
            monotonic_clock=lambda: 0,
        )
        assert len(list(path.parent.glob("*.json"))) == 1
        await spool.forward(
            client,
            _URL,
            _connect_headers,
            wall_clock=lambda: _NOW.timestamp() + 15,
            monotonic_clock=lambda: 15,
        )

    assert attempts == 2
    assert posts == 1
    assert list(path.parent.glob("*.json")) == []


@pytest.mark.asyncio
async def test_ack_does_not_delete_a_replacement(tmp_path: Path) -> None:
    path = _write_result(tmp_path, "probe--slot", "sent")

    def post(_: httpx.Request) -> httpx.Response:
        _write_result(tmp_path, "probe--incoming", "new").replace(path)
        return httpx.Response(200, json={"consumed": ["sent"]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(post)) as client:
        await ResultSpool(tmp_path).forward(
            client,
            _URL,
            _connect_headers,
            wall_clock=lambda: _NOW.timestamp(),
            monotonic_clock=lambda: 0,
        )

    assert json.loads(path.read_text(encoding="utf-8"))["run"] == "new"


@pytest.mark.asyncio
async def test_ack_preserves_replacement_after_final_stat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _write_result(tmp_path, "probe--slot", "sent")
    armed = False
    lstat = Path.lstat

    def replace_after_stat(candidate: Path):
        nonlocal armed
        info = lstat(candidate)
        if candidate == path and armed:
            armed = False
            _write_result(tmp_path, "probe--incoming", "new").replace(path)
        return info

    def post(_: httpx.Request) -> httpx.Response:
        nonlocal armed
        armed = True
        return httpx.Response(200, json={"consumed": ["sent"]})

    monkeypatch.setattr(Path, "lstat", replace_after_stat)
    async with httpx.AsyncClient(transport=httpx.MockTransport(post)) as client:
        await ResultSpool(tmp_path).forward(
            client, _URL, _connect_headers, wall_clock=lambda: _NOW.timestamp()
        )

    fresh, _ = read_result_spool(tmp_path, now=_NOW.timestamp())
    assert set(fresh) == {("ci", "new")}


@pytest.mark.asyncio
async def test_transient_scan_miss_does_not_reset_post_gap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _write_result(tmp_path, "probe--pending", "pending")
    available = True
    lstat = Path.lstat
    posts = 0

    def flaky_lstat(candidate: Path):
        if candidate == path and not available:
            raise PermissionError("sharing violation")
        return lstat(candidate)

    def post(_: httpx.Request) -> httpx.Response:
        nonlocal posts
        posts += 1
        return httpx.Response(200, json={"consumed": []})

    monkeypatch.setattr(Path, "lstat", flaky_lstat)
    spool = ResultSpool(tmp_path)
    async with httpx.AsyncClient(transport=httpx.MockTransport(post)) as client:
        for second in (0, 15, 30):
            available = second != 15
            if second == 30:
                spool.reconnect()
            await spool.forward(
                client,
                _URL,
                _connect_headers,
                wall_clock=lambda second=second: _NOW.timestamp() + second,
                monotonic_clock=lambda second=second: second,
            )
    assert posts == 1


@pytest.mark.asyncio
async def test_same_run_in_two_environments_has_unambiguous_acks(tmp_path: Path) -> None:
    first = _write_result(tmp_path, "one--result", "same")
    second = _write_result(
        tmp_path, "two--result", "same", environment={"id": "other", "label": "Other test server"}
    )
    posted = []

    def post(request: httpx.Request) -> httpx.Response:
        rows = json.loads(request.content)["results"]
        assert len(rows) == 1
        posted.append(rows[0]["environment_id"])
        return httpx.Response(200, json={"consumed": ["same"]})

    spool = ResultSpool(tmp_path)
    async with httpx.AsyncClient(transport=httpx.MockTransport(post)) as client:
        await spool.forward(client, _URL, _connect_headers, wall_clock=lambda: _NOW.timestamp())
        assert not first.exists() and second.exists()
        await spool.forward(client, _URL, _connect_headers, wall_clock=lambda: _NOW.timestamp())
        assert not second.exists()
    assert posted == ["ci", "other"]


@pytest.mark.asyncio
async def test_disconnect_during_ack_cleanup_preserves_windows_delete_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _write_result(tmp_path, "probe--pending", "pending")
    entered = threading.Event()
    release = threading.Event()
    unlink = Path.unlink

    def locked_during_disconnect(candidate: Path, *args, **kwargs) -> None:
        if candidate.parent == path.parent and not entered.is_set():
            entered.set()
            assert release.wait(timeout=5)
            raise PermissionError("sharing violation")
        unlink(candidate, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", locked_during_disconnect)
    posts = 0

    def post(_: httpx.Request) -> httpx.Response:
        nonlocal posts
        posts += 1
        return httpx.Response(200, json={"consumed": ["pending"]})

    spool = ResultSpool(tmp_path)
    async with httpx.AsyncClient(transport=httpx.MockTransport(post)) as client:
        tick = asyncio.create_task(
            spool.forward(client, _URL, _connect_headers, wall_clock=lambda: _NOW.timestamp())
        )
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            tick.cancel()
            with pytest.raises(asyncio.CancelledError):
                await tick
        finally:
            release.set()
        spool.reconnect()
        await spool.forward(client, _URL, _connect_headers, wall_clock=lambda: _NOW.timestamp())

    assert list(path.parent.glob("*.json")) == []
    assert posts == 1
