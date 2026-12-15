"""Batched wait-probe RPC: frames, host batching limits, and server routing."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from omnigent.host.connect import HostProcess
from omnigent.host.frames import (
    CAP_WAIT_PROBE_V1,
    HOST_CAPABILITIES,
    HostFrame,
    HostHelloFrame,
    HostWaitProbeFrame,
    HostWaitProbeResultFrame,
    decode_host_frame,
    encode_host_frame,
)
from omnigent.host.identity import HostIdentity
from omnigent.server.host_registry import HostConnection, HostRegistry
from omnigent.server.routes._host_wait_probe import (
    HostWaitProbeOutcome,
    probe_waits_on_host,
)
from omnigent.server.routes.host_tunnel import _receive_loop
from omnigent.session_wait import (
    WAIT_PROBE_MAX_BATCH,
    WAIT_PROBE_MAX_COMMAND_BATCH,
    parse_wait_spec,
)
from omnigent.stores.host_store import Host
from omnigent.wait_probe import WaitProbeRequest, WaitProbeResult

_SPEC_BASE: dict[str, object] = {
    "kind": "file",
    "id": "wait",
    "session_id": "session-1",
    "summary": "wait for the marker file",
    "path": "/opt/work/project/marker.txt",
}


def _probe(
    wait_id: str,
    *,
    kind: str = "file",
    cwd: str | None = None,
) -> dict[str, Any]:
    """Build one serialized probe item of the requested wait kind."""
    spec: dict[str, object] = {
        "kind": kind,
        "id": wait_id,
        "session_id": "session-1",
        "summary": f"wait {wait_id}",
    }
    if kind == "command":
        spec["argv"] = ["ps", "-p", "4321"]
    else:
        spec["path"] = "/opt/work/project/marker.txt"
    item: dict[str, Any] = {"wait_id": wait_id, "spec": spec}
    if cwd is not None:
        item["cwd"] = cwd
    return item


def _request(wait_id: str, *, kind: str = "file", cwd: str | None = None) -> WaitProbeRequest:
    """Build the typed request the server would batch for one wait."""
    item = _probe(wait_id, kind=kind, cwd=cwd)
    return WaitProbeRequest(wait_id=wait_id, spec=parse_wait_spec(item["spec"]), cwd=cwd)


class _FakeWs:
    """Host-side socket double that decodes every frame the host sends."""

    def __init__(self) -> None:
        self.frames: list[HostFrame] = []

    async def send(self, data: str) -> None:
        self.frames.append(decode_host_frame(data))

    def wait_probe_result(self) -> HostWaitProbeResultFrame:
        """Return the single result frame the host answered with."""
        assert len(self.frames) == 1, self.frames
        frame = self.frames[0]
        assert isinstance(frame, HostWaitProbeResultFrame)
        return frame


class _ProbeRunner:
    """Deterministic ``run_wait_probe`` double tracking parallel execution."""

    def __init__(self, *, barrier_party: int | None = None, delay_s: float = 0.0) -> None:
        self._lock = threading.Lock()
        self._active = 0
        self._barrier = (
            threading.Barrier(barrier_party, timeout=10.0) if barrier_party is not None else None
        )
        self._delay_s = delay_s
        self.peak = 0
        self.calls: list[str] = []

    def __call__(
        self, request: WaitProbeRequest, *, command_semaphore: Any = None
    ) -> WaitProbeResult:
        # Mirror run_wait_probe: only command probes take the shared semaphore.
        if command_semaphore is None or request.spec.kind != "command":
            return self._observe(request)
        with command_semaphore:
            return self._observe(request)

    def _observe(self, request: WaitProbeRequest) -> WaitProbeResult:
        with self._lock:
            self._active += 1
            self.peak = max(self.peak, self._active)
            self.calls.append(request.wait_id)
        try:
            if self._barrier is not None:
                self._barrier.wait()
            if self._delay_s:
                time.sleep(self._delay_s)
            return WaitProbeResult(
                wait_id=request.wait_id,
                status="waiting",
                detail="process_alive",
                duration_ms=1,
            )
        finally:
            with self._lock:
                self._active -= 1


def _host_process() -> HostProcess:
    """Build a bare host process for frame-dispatch tests."""
    return HostProcess(
        identity=HostIdentity(host_id="host_wait_probe", name="test-host"),
        server_url="http://127.0.0.1:8000",
    )


def _hello(*, capabilities: list[str] | None = None) -> HostHelloFrame:
    """Build a host hello frame advertising the given capabilities."""
    return HostHelloFrame("0.1.0", 1, "test-host", capabilities=list(capabilities or []))


def test_wait_probe_capability_is_advertised() -> None:
    assert CAP_WAIT_PROBE_V1 == "wait_probe_v1"
    assert CAP_WAIT_PROBE_V1 in HOST_CAPABILITIES


def test_wait_probe_frames_roundtrip() -> None:
    request = HostWaitProbeFrame(request_id="req-1", probes=[_probe("w1")], deadline_s=5.0)
    assert decode_host_frame(encode_host_frame(request)) == request

    result = HostWaitProbeResultFrame(
        request_id="req-1",
        results=[{"wait_id": "w1", "status": "ended", "detail": "file_exists", "duration_ms": 3}],
        error="partial",
    )
    assert decode_host_frame(encode_host_frame(result)) == result


def _raw_wait_probe(**overrides: object) -> str:
    payload: dict[str, object] = {
        "kind": "host.wait_probe",
        "request_id": "req-1",
        "probes": [],
        "deadline_s": 12.0,
    }
    payload.update(overrides)
    return json.dumps(payload)


@pytest.mark.parametrize(
    "overrides",
    [
        {"deadline_s": True},
        {"deadline_s": 0.05},
        {"deadline_s": 60.1},
        {"deadline_s": "12"},
        {"probes": ["not-an-object"]},
        {"probes": {"wait_id": "w1"}},
    ],
)
def test_wait_probe_frame_rejects_invalid_fields(overrides: dict[str, object]) -> None:
    with pytest.raises(ValueError):
        decode_host_frame(_raw_wait_probe(**overrides))


def test_wait_probe_result_rejects_non_object_results() -> None:
    raw = json.dumps(
        {"kind": "host.wait_probe_result", "request_id": "req-1", "results": ["nope"]}
    )
    with pytest.raises(ValueError):
        decode_host_frame(raw)


@pytest.mark.asyncio
async def test_wait_probe_runs_four_probes_concurrently(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = _ProbeRunner(barrier_party=4)
    monkeypatch.setattr("omnigent.host.connect.run_wait_probe", runner)
    host = _host_process()
    ws = _FakeWs()
    try:
        await host._dispatch_host_frame(
            ws,  # type: ignore[arg-type]
            HostWaitProbeFrame(
                request_id="req-1",
                probes=[_probe(f"w{index}") for index in range(4)],
                deadline_s=10.0,
            ),
        )
    finally:
        host._shutdown_wait_probe_executor()
    frame = ws.wait_probe_result()
    assert [entry["wait_id"] for entry in frame.results] == [f"w{index}" for index in range(4)]
    assert [entry["status"] for entry in frame.results] == ["waiting"] * 4
    assert runner.peak == 4


@pytest.mark.asyncio
async def test_wait_probe_caps_concurrent_command_probes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = _ProbeRunner(barrier_party=2)
    monkeypatch.setattr("omnigent.host.connect.run_wait_probe", runner)
    host = _host_process()
    ws = _FakeWs()
    try:
        await host._dispatch_host_frame(
            ws,  # type: ignore[arg-type]
            HostWaitProbeFrame(
                request_id="req-1",
                probes=[_probe(f"c{index}", kind="command") for index in range(4)],
                deadline_s=10.0,
            ),
        )
    finally:
        host._shutdown_wait_probe_executor()
    frame = ws.wait_probe_result()
    assert len(runner.calls) == 4
    assert runner.peak == 2
    assert [entry["status"] for entry in frame.results] == ["waiting"] * 4


@pytest.mark.asyncio
async def test_wait_probe_enforces_total_and_command_batch_caps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = _ProbeRunner()
    monkeypatch.setattr("omnigent.host.connect.run_wait_probe", runner)
    host = _host_process()
    ws = _FakeWs()
    probes = [_probe(f"c{index}", kind="command") for index in range(10)]
    probes += [_probe(f"f{index}") for index in range(WAIT_PROBE_MAX_BATCH + 2 - 10)]
    try:
        await host._dispatch_host_frame(
            ws,  # type: ignore[arg-type]
            HostWaitProbeFrame(request_id="req-1", probes=probes, deadline_s=10.0),
        )
    finally:
        host._shutdown_wait_probe_executor()
    frame = ws.wait_probe_result()
    assert len(frame.results) == len(probes)
    details = [entry["detail"] for entry in frame.results]
    statuses = [entry["status"] for entry in frame.results]
    assert details[:WAIT_PROBE_MAX_COMMAND_BATCH] == ["process_alive"] * (
        WAIT_PROBE_MAX_COMMAND_BATCH
    )
    assert (
        details[WAIT_PROBE_MAX_COMMAND_BATCH : WAIT_PROBE_MAX_COMMAND_BATCH + 2]
        == ["batch_limit_exceeded"] * 2
    )
    assert details[WAIT_PROBE_MAX_COMMAND_BATCH + 2 : WAIT_PROBE_MAX_BATCH] == [
        "process_alive"
    ] * (WAIT_PROBE_MAX_BATCH - WAIT_PROBE_MAX_COMMAND_BATCH - 2)
    assert details[WAIT_PROBE_MAX_BATCH:] == ["batch_limit_exceeded"] * 2
    assert statuses[WAIT_PROBE_MAX_COMMAND_BATCH:WAIT_PROBE_MAX_BATCH][:2] == (["probe_error"] * 2)
    assert statuses[WAIT_PROBE_MAX_BATCH:] == ["probe_error"] * 2
    assert len(runner.calls) == WAIT_PROBE_MAX_COMMAND_BATCH + (WAIT_PROBE_MAX_BATCH - 10)


@pytest.mark.asyncio
async def test_wait_probe_reports_partial_results_at_frame_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    release = threading.Event()
    finished = threading.Event()

    def run(request: WaitProbeRequest, *, command_semaphore: Any = None) -> WaitProbeResult:
        del command_semaphore
        if request.wait_id == "slow":
            try:
                # Block until the frame has already answered, so the test never
                # depends on a sleep racing the deadline.
                release.wait(timeout=10.0)
            finally:
                finished.set()
        return WaitProbeResult(
            wait_id=request.wait_id,
            status="waiting",
            detail="process_alive",
            duration_ms=1,
        )

    monkeypatch.setattr("omnigent.host.connect.run_wait_probe", run)
    host = _host_process()
    ws = _FakeWs()
    try:
        await asyncio.wait_for(
            host._dispatch_host_frame(
                ws,  # type: ignore[arg-type]
                HostWaitProbeFrame(
                    request_id="req-1",
                    probes=[_probe("fast"), _probe("slow")],
                    deadline_s=0.2,
                ),
            ),
            timeout=5.0,
        )
        frame = ws.wait_probe_result()
        assert not release.is_set()
        assert not finished.is_set()
    finally:
        release.set()
    assert finished.wait(timeout=10.0)
    host._shutdown_wait_probe_executor()
    assert frame.results[0]["wait_id"] == "fast"
    assert frame.results[0]["status"] == "waiting"
    assert frame.results[1]["wait_id"] == "slow"
    assert frame.results[1]["status"] == "probe_error"
    assert frame.results[1]["detail"] == "frame_deadline_exceeded"


@pytest.mark.asyncio
async def test_wire_detail_is_sanitized_to_known_tokens(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry = HostRegistry()
    registry.register(
        "host_wait_probe",
        AsyncMock(),
        _hello(capabilities=[CAP_WAIT_PROBE_V1]),
        None,
    )

    async def request_wait_probes(
        connection: HostConnection,
        probes: list[dict[str, Any]],
        *,
        deadline_s: float = 12.0,
        timeout_s: float = 15.0,
    ) -> HostWaitProbeResultFrame:
        del connection, probes, deadline_s, timeout_s
        return HostWaitProbeResultFrame(
            request_id="req-1",
            results=[
                {"wait_id": "safe", "status": "ended", "detail": "file_exists"},
                {
                    "wait_id": "unsafe",
                    "status": "ended",
                    "detail": "/opt/work/project/LEAK-ME",
                },
                {
                    "wait_id": "open-error",
                    "status": "probe_error",
                    "detail": "open_error:13",
                },
                {"wait_id": "bad-err", "status": "ended", "detail": None},
            ],
        )

    monkeypatch.setattr(registry, "request_wait_probes", request_wait_probes)
    outcomes = await probe_waits_on_host(
        [_request(name) for name in ("safe", "unsafe", "open-error", "bad-err")],
        host_id="host_wait_probe",
        host_registry=registry,
    )
    assert [outcome.detail for outcome in outcomes] == [
        "file_exists",
        "probe_detail_redacted",
        "open_error:13",
        "probe_detail_redacted",
    ]


@pytest.mark.asyncio
async def test_frame_error_is_sanitized(monkeypatch: pytest.MonkeyPatch) -> None:
    registry = HostRegistry()
    conn = registry.register(
        "host_wait_probe",
        AsyncMock(),
        _hello(capabilities=[CAP_WAIT_PROBE_V1]),
        None,
    )

    async def request_wait_probes(
        connection: HostConnection,
        probes: list[dict[str, Any]],
        *,
        deadline_s: float = 12.0,
        timeout_s: float = 15.0,
    ) -> HostWaitProbeResultFrame:
        del connection, probes, deadline_s, timeout_s
        return HostWaitProbeResultFrame(
            request_id="req-1",
            results=[],
            error="/opt/work/project/LEAK-ME: host crashed",
        )

    monkeypatch.setattr(registry, "request_wait_probes", request_wait_probes)
    assert conn is not None
    outcomes = await probe_waits_on_host(
        [_request("w1")], host_id="host_wait_probe", host_registry=registry
    )
    assert outcomes == [HostWaitProbeOutcome("w1", "probe_error", "host_probe_failed")]


def test_wait_probe_executor_is_released_on_shutdown() -> None:
    host = _host_process()
    executor = host._wait_probe_executor_for()
    assert host._wait_probe_executor is executor
    host._shutdown_wait_probe_executor()
    assert host._wait_probe_executor is None
    replacement = host._wait_probe_executor_for()
    assert replacement is not executor
    host._shutdown_wait_probe_executor()


def test_host_supports_wait_probe_tracks_capability() -> None:
    registry = HostRegistry()
    assert registry.host_supports_wait_probe("host_wait_probe") is False
    registry.register("host_wait_probe", AsyncMock(), _hello(), None)
    assert registry.host_supports_wait_probe("host_wait_probe") is False
    registry.register(
        "host_wait_probe",
        AsyncMock(),
        _hello(capabilities=[CAP_WAIT_PROBE_V1]),
        None,
    )
    assert registry.host_supports_wait_probe("host_wait_probe") is True
    registry.deregister("host_wait_probe")
    assert registry.host_supports_wait_probe("host_wait_probe") is False


class _FrameQueueWs:
    """Host socket double fed by a queue of encoded frames."""

    def __init__(self) -> None:
        self.inbound: asyncio.Queue[dict[str, Any]] = asyncio.Queue()

    async def receive(self) -> dict[str, Any]:
        return await self.inbound.get()

    async def send_text(self, data: str) -> None:
        raise AssertionError(f"host tunnel pushed {data!r} directly")


@pytest.mark.asyncio
async def test_request_wait_probes_is_settled_by_tunnel_dispatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry = HostRegistry()
    conn = registry.register(
        "host_wait_probe",
        AsyncMock(),
        _hello(capabilities=[CAP_WAIT_PROBE_V1]),
        None,
    )
    ws = _FrameQueueWs()

    def send(connection: HostConnection, raw: str) -> None:
        request = decode_host_frame(raw)
        assert isinstance(request, HostWaitProbeFrame)
        reply = HostWaitProbeResultFrame(
            request_id=request.request_id,
            results=[
                {"wait_id": "w1", "status": "ended", "detail": "file_exists", "duration_ms": 7}
            ],
        )
        ws.inbound.put_nowait({"type": "websocket.receive", "text": encode_host_frame(reply)})

    monkeypatch.setattr(registry, "send_text", send)
    receive_task = asyncio.create_task(
        _receive_loop(  # type: ignore[arg-type]
            ws,
            conn,
            "host_wait_probe",
            Mock(),
            registry,
            None,
            None,
            None,
            None,
            None,
            None,
        )
    )
    try:
        frame = await registry.request_wait_probes(
            conn, [_probe("w1")], deadline_s=5.0, timeout_s=5.0
        )
    finally:
        receive_task.cancel()
        await asyncio.gather(receive_task, return_exceptions=True)
    assert frame.results == [
        {"wait_id": "w1", "status": "ended", "detail": "file_exists", "duration_ms": 7}
    ]
    assert conn.pending_wait_probes == {}


@pytest.mark.asyncio
async def test_request_wait_probes_wakes_on_disconnect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry = HostRegistry()
    conn = registry.register(
        "host_wait_probe",
        AsyncMock(),
        _hello(capabilities=[CAP_WAIT_PROBE_V1]),
        None,
    )
    monkeypatch.setattr(registry, "send_text", lambda connection, raw: None)
    task = asyncio.create_task(registry.request_wait_probes(conn, [_probe("w1")], timeout_s=10.0))
    await asyncio.sleep(0)
    assert conn.pending_wait_probes
    registry.deregister("host_wait_probe")
    with pytest.raises(ConnectionError):
        await task
    assert conn.pending_wait_probes == {}


class _HostRowStore:
    """Stand-in host store answering one row for any host id."""

    def __init__(self, host: Host | None) -> None:
        self._host = host
        self.requested: list[str] = []

    def get_host(self, host_id: str) -> Host | None:
        self.requested.append(host_id)
        return self._host


def _host_row(
    *,
    user_id: str = "alice@example.com",
    status: str = "online",
    updated_at: int | None = None,
) -> Host:
    """Build a host row with a fresh last-seen time unless overridden."""
    now = int(time.time())
    return Host(
        host_id="host_wait_probe",
        name="test-host",
        user_id=user_id,
        status=status,
        created_at=now,
        updated_at=now if updated_at is None else updated_at,
    )


@pytest.mark.asyncio
async def test_probe_waits_requires_host_capability(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry = HostRegistry()
    registry.register("host_wait_probe", AsyncMock(), _hello(), None)
    missing = await probe_waits_on_host(
        [_request("w1")], host_id="host_wait_probe", host_registry=registry
    )
    assert missing == [HostWaitProbeOutcome("w1", "unsupported", "host_missing_capability")]

    sent: list[list[dict[str, Any]]] = []

    async def request_wait_probes(
        connection: HostConnection,
        probes: list[dict[str, Any]],
        *,
        deadline_s: float = 12.0,
        timeout_s: float = 15.0,
    ) -> HostWaitProbeResultFrame:
        del connection, deadline_s, timeout_s
        sent.append(probes)
        return HostWaitProbeResultFrame(
            request_id="req-1",
            results=[
                {"wait_id": "w1", "status": "ended", "detail": "file_exists", "duration_ms": 4}
            ],
        )

    monkeypatch.setattr(registry, "request_wait_probes", request_wait_probes)
    registry.register(
        "host_wait_probe",
        AsyncMock(),
        _hello(capabilities=[CAP_WAIT_PROBE_V1]),
        None,
    )
    resolved = await probe_waits_on_host(
        [_request("w1", cwd="/opt/work/project")],
        host_id="host_wait_probe",
        host_registry=registry,
    )
    assert resolved == [HostWaitProbeOutcome("w1", "ended", "file_exists", 4)]
    assert sent and sent[0][0]["wait_id"] == "w1"
    assert sent[0][0]["cwd"] == "/opt/work/project"
    assert isinstance(sent[0][0]["spec"], dict)


@pytest.mark.asyncio
async def test_probe_waits_distinguishes_another_replica_from_offline() -> None:
    registry = HostRegistry()
    live = await probe_waits_on_host(
        [_request("w1")],
        host_id="host_wait_probe",
        host_registry=registry,
        host_store=_HostRowStore(_host_row()),  # type: ignore[arg-type]
    )
    assert live == [HostWaitProbeOutcome("w1", "probe_error", "host on another replica")]

    offline = await probe_waits_on_host(
        [_request("w1")],
        host_id="host_wait_probe",
        host_registry=registry,
        host_store=_HostRowStore(  # type: ignore[arg-type]
            _host_row(status="offline", updated_at=int(time.time()) - 3600)
        ),
    )
    assert offline == [HostWaitProbeOutcome("w1", "probe_error", "host_offline")]

    unknown = await probe_waits_on_host(
        [_request("w1")],
        host_id="host_wait_probe",
        host_registry=registry,
        host_store=_HostRowStore(None),  # type: ignore[arg-type]
    )
    assert unknown == [HostWaitProbeOutcome("w1", "probe_error", "host_not_found")]


@pytest.mark.asyncio
async def test_probe_waits_rejects_host_owner_mismatch() -> None:
    registry = HostRegistry()
    registry.register(
        "host_wait_probe",
        AsyncMock(),
        _hello(capabilities=[CAP_WAIT_PROBE_V1]),
        None,
    )
    outcomes = await probe_waits_on_host(
        [_request("w1")],
        host_id="host_wait_probe",
        owner_id="bob@example.com",
        host_registry=registry,
        host_store=_HostRowStore(_host_row(user_id="alice@example.com")),  # type: ignore[arg-type]
    )
    assert outcomes == [HostWaitProbeOutcome("w1", "probe_error", "host_owner_mismatch")]


@pytest.mark.asyncio
async def test_probe_waits_runs_locally_without_a_host(tmp_path: Path) -> None:
    marker = tmp_path / "done.txt"
    marker.write_text("done", encoding="utf-8")
    spec = {
        **_SPEC_BASE,
        "id": "local",
        "path": str(marker),
    }
    outcomes = await probe_waits_on_host(
        [WaitProbeRequest(wait_id="local", spec=parse_wait_spec(spec), cwd=str(tmp_path))],
        host_id=None,
        runner_id=None,
    )
    assert [(outcome.wait_id, outcome.status, outcome.detail) for outcome in outcomes] == [
        ("local", "ended", "file_exists")
    ]


@pytest.mark.asyncio
async def test_probe_waits_never_probes_for_an_unproven_runner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []

    def fail(request: WaitProbeRequest, *, command_semaphore: Any = None) -> WaitProbeResult:
        del command_semaphore
        calls.append(request.wait_id)
        raise AssertionError("an external runner's waits must not probe on the server")

    monkeypatch.setattr("omnigent.server.routes._host_wait_probe.run_wait_probe", fail)
    outcomes = await probe_waits_on_host([_request("w1")], host_id=None, runner_id="r1")
    assert outcomes == [HostWaitProbeOutcome("w1", "unsupported", "unproven_runner_host")]
    assert calls == []

    assert await probe_waits_on_host([], host_id=None, runner_id=None) == []


@pytest.mark.asyncio
async def test_local_probe_sets_deadline_and_cancels_pending_futures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen_deadlines: list[float | None] = []
    started = threading.Event()
    release = threading.Event()
    spawn_attempts: list[str] = []

    def inspect_request(
        request: WaitProbeRequest, *, command_semaphore: Any = None
    ) -> WaitProbeResult:
        del command_semaphore
        seen_deadlines.append(request.deadline_monotonic)
        if request.wait_id == "slow-1":
            started.set()
            release.wait(timeout=10.0)
        else:
            spawn_attempts.append(request.wait_id)
        return WaitProbeResult(wait_id=request.wait_id, status="waiting", detail="manual_wait")

    from concurrent.futures import ThreadPoolExecutor

    import omnigent.server.routes._host_wait_probe as local_probe

    monkeypatch.setattr("omnigent.server.routes._host_wait_probe.run_wait_probe", inspect_request)
    single_worker = ThreadPoolExecutor(max_workers=1)
    monkeypatch.setattr(local_probe, "_local_probe_executor_for", lambda: single_worker)
    try:
        task = asyncio.create_task(
            probe_waits_on_host(
                [_request("slow-1"), _request("slow-2")],
                host_id=None,
                runner_id=None,
                deadline_s=5.0,
            )
        )
        await asyncio.wait_for(asyncio.to_thread(started.wait, timeout=5.0), timeout=5.0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        release.set()
        single_worker.shutdown(wait=True)
    assert seen_deadlines and all(deadline is not None for deadline in seen_deadlines)
    assert spawn_attempts == []

    # Also verify queued commands see the local deadline and bail before spawning.
    queued = _request("queued", kind="command")
    monkeypatch.undo()
    gate = threading.Semaphore(1)
    monkeypatch.setattr(local_probe, "_local_probe_cmd_sem", gate)
    monkeypatch.setattr(
        "omnigent.wait_probe.subprocess.Popen",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("queued command must not spawn")),
    )
    gate.acquire()
    try:
        outcomes = await probe_waits_on_host(
            [queued],
            host_id=None,
            runner_id=None,
            deadline_s=0.15,
        )
    finally:
        gate.release()
    assert len(outcomes) == 1
    assert outcomes[0].status == "probe_error"
    assert outcomes[0].detail in {"frame_deadline_exceeded", "command_timeout"}
