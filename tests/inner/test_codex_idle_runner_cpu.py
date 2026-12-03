"""Regression tests for idle Codex runner CPU reduction and Windows liveness probes."""

from __future__ import annotations

import asyncio
import contextlib
import os
import subprocess
import sys
import threading
import time
from unittest.mock import MagicMock

import psutil
import pytest

from omnigent.inner import _proc, codex_executor


class _FakeProc:
    """Weak-referenceable stub matching the asyncio.subprocess.Process fields used here."""

    def __init__(self, pid: int, returncode: int | None = None) -> None:
        self.pid = pid
        self.returncode = returncode


def _make_codex_session(
    proc: _FakeProc,
    *,
    started: bool = True,
) -> codex_executor._CodexAppServerSession:
    session = codex_executor._CodexAppServerSession(
        codex_path="/opt/work/omnigent/bin/codex",
        cwd="/opt/work/omnigent/fork/wt",
        env={},
        tool_executor=None,
    )
    session._proc = proc  # type: ignore[assignment]
    session._started = started
    return session


@pytest.mark.asyncio
async def test_codex_idle_worker_census_uses_1s_interval_with_fake_clock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Idle census slows from 10 Hz to 1 Hz on the owner loop once startup ends."""
    proc = _FakeProc(pid=424242, returncode=None)
    session = _make_codex_session(proc, started=True)

    real_sleep = asyncio.sleep
    loop_tid = threading.get_ident()
    virtual_now = 0.0
    scan_times: list[float] = []
    scan_tids: list[int] = []

    def fake_refresh(target: object) -> None:
        assert target is proc
        scan_times.append(virtual_now)
        scan_tids.append(threading.get_ident())

    async def fake_sleep(delay: float, result: object = None) -> object:
        nonlocal virtual_now
        virtual_now += max(delay, 0.0)
        if virtual_now >= 10.0:
            proc.returncode = 0
        await real_sleep(0)
        return result

    monkeypatch.setattr(codex_executor, "_WORKER_CENSUS_STARTUP_WINDOW_SECONDS", 0.0)
    monkeypatch.setattr(_proc, "refresh_process_tree", fake_refresh)
    monkeypatch.setattr(codex_executor.asyncio, "sleep", fake_sleep)

    await asyncio.wait_for(session._refresh_worker_census(), timeout=5.0)

    # 1 Hz over 10 idle seconds => ~10 scans (base 10 Hz produces ~100 scans).
    assert 9 <= len(scan_times) <= 12, (
        f"Expected ~10 census scans in 10 idle seconds (1 Hz), got {len(scan_times)}: {scan_times}"
    )
    assert all(tid == loop_tid for tid in scan_tids)


@pytest.mark.asyncio
async def test_codex_active_and_startup_census_keeps_base_100ms_interval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Startup window, active turns, helpers, and keep-warm retain base 0.1 s cadence."""
    real_sleep = asyncio.sleep

    async def _measure_1s(
        *,
        started: bool = True,
        startup_window: float = 0.0,
        parent_turn_open: bool = False,
        helper_turn: bool = False,
        keep_warm: bool = False,
        stream_burst: bool = False,
    ) -> tuple[list[float], list[float]]:
        proc = _FakeProc(pid=424243, returncode=None)
        session = _make_codex_session(proc, started=started)
        session._parent_turn_open = parent_turn_open
        if helper_turn:
            session._helper_turns["thr-helper"] = "turn-1"

        virtual_now = 100.0
        scan_times: list[float] = []
        sleep_delays: list[float] = []

        def fake_refresh(_target: object) -> None:
            scan_times.append(virtual_now)
            if stream_burst and len(scan_times) == 2:
                for _ in range(40):
                    session._note_helper_frame(
                        {"method": "item/agentMessage/delta", "params": {"turnId": "turn-1"}},
                        "thr-helper",
                    )

        async def fake_sleep(delay: float, result: object = None) -> object:
            nonlocal virtual_now
            sleep_delays.append(delay)
            virtual_now += max(delay, 0.0)
            if virtual_now >= 101.0:
                proc.returncode = 0
            await real_sleep(0)
            return result

        monkeypatch.setattr(
            codex_executor, "_WORKER_CENSUS_STARTUP_WINDOW_SECONDS", startup_window
        )
        monkeypatch.setattr(codex_executor.time, "monotonic", lambda: virtual_now)
        monkeypatch.setattr(_proc, "refresh_process_tree", fake_refresh)
        monkeypatch.setattr(codex_executor.asyncio, "sleep", fake_sleep)

        if keep_warm:
            async with session._keep_warm_lock:
                await asyncio.wait_for(session._refresh_worker_census(), timeout=5.0)
        else:
            await asyncio.wait_for(session._refresh_worker_census(), timeout=5.0)
        return scan_times, sleep_delays

    for label, kwargs in (
        ("startup_window", {"started": True, "startup_window": 2.0}),
        ("not_started", {"started": False, "startup_window": 0.0}),
        ("parent_turn", {"parent_turn_open": True}),
        ("helper_turn_with_burst", {"helper_turn": True, "stream_burst": True}),
        ("keep_warm", {"keep_warm": True}),
    ):
        scans, delays = await _measure_1s(**kwargs)
        assert 9 <= len(scans) <= 12, f"{label}: expected ~10 scans in 1.0 s, got {len(scans)}"
        assert all(d == pytest.approx(0.1) for d in delays), f"{label}: unexpected delays {delays}"


@pytest.mark.asyncio
async def test_codex_idle_census_wakes_immediately_on_short_helper_and_keep_warm(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Activity counter wakes idle census immediately for short helpers and keep-warm pings."""
    proc = _FakeProc(pid=424244, returncode=None)
    session = _make_codex_session(proc, started=True)
    session.thread_id = "thr-main"

    real_sleep = asyncio.sleep
    idle_entered = asyncio.Event()
    release_idle = asyncio.Event()
    base_sleep_entered = asyncio.Event()
    release_base_sleep: asyncio.Event | None = None
    scan_event = asyncio.Event()
    scans = 0
    seen_delays: list[float] = []

    def fake_refresh(_target: object) -> None:
        nonlocal scans
        scans += 1
        scan_event.set()

    async def fake_sleep(delay: float, result: object = None) -> object:
        seen_delays.append(delay)
        if delay > 0.15:
            idle_entered.set()
            await release_idle.wait()
            return result
        base_sleep_entered.set()
        if release_base_sleep is not None:
            await release_base_sleep.wait()
        await real_sleep(0)
        return result

    monkeypatch.setattr(codex_executor, "_WORKER_CENSUS_STARTUP_WINDOW_SECONDS", 0.0)
    monkeypatch.setattr(_proc, "refresh_process_tree", fake_refresh)
    monkeypatch.setattr(codex_executor.asyncio, "sleep", fake_sleep)

    task = asyncio.create_task(session._refresh_worker_census())
    try:
        # 1. Reach the 0.9 s idle wait.
        await asyncio.wait_for(idle_entered.wait(), timeout=2.0)
        scans_at_idle = scans

        # 2. Short helper starts AND finishes while census is parked in idle wait -> wakes now!
        scan_event.clear()
        idle_entered.clear()
        short_task = asyncio.create_task(asyncio.sleep(0))
        session._helper_tasks.add(short_task)
        session._wake_worker_census()
        await short_task
        session._helper_tasks.discard(short_task)
        session._wake_worker_census()

        await asyncio.wait_for(scan_event.wait(), timeout=2.0)
        assert scans == scans_at_idle + 1
        await asyncio.wait_for(idle_entered.wait(), timeout=2.0)

        # 3. Short helper starts & finishes DURING the 0.1 s base sleep -> skips 0.9 s idle wait!
        release_base_sleep = asyncio.Event()
        base_sleep_entered.clear()
        idle_entered.clear()
        scan_event.clear()
        # Wake out of idle to enter a scan + gated 0.1 s base sleep.
        session._wake_worker_census()
        await asyncio.wait_for(base_sleep_entered.wait(), timeout=2.0)
        scans_before_base_activity = scans
        # Activity happens and finishes during the 0.1 s sleep.
        session._wake_worker_census()
        scan_event.clear()
        release_base_sleep.set()
        await asyncio.wait_for(scan_event.wait(), timeout=2.0)
        assert scans == scans_before_base_activity + 1
        assert not idle_entered.is_set(), (
            "Activity during base 0.1 s sleep must re-scan at 0.1 s instead of entering idle wait"
        )
        release_base_sleep = None
        await asyncio.wait_for(idle_entered.wait(), timeout=2.0)

        # 4. keep_warm_ping wakes idle census immediately and holds active cadence until exit.
        ping_entered = asyncio.Event()
        release_ping = asyncio.Event()

        async def fake_drive_keep_warm_ping(**_kw: object) -> codex_executor.KeepWarmPingResult:
            ping_entered.set()
            await release_ping.wait()
            return codex_executor.KeepWarmPingResult(outcome="ok")

        monkeypatch.setattr(codex_executor, "drive_keep_warm_ping", fake_drive_keep_warm_ping)
        scan_event.clear()
        idle_entered.clear()
        ping_task = asyncio.create_task(session.keep_warm_ping())
        await asyncio.wait_for(ping_entered.wait(), timeout=2.0)
        await asyncio.wait_for(scan_event.wait(), timeout=2.0)
        assert session._worker_census_active() is True
        assert not idle_entered.is_set()

        release_ping.set()
        await asyncio.wait_for(ping_task, timeout=2.0)
        await asyncio.wait_for(idle_entered.wait(), timeout=2.0)

        proc.returncode = 0
        release_idle.set()
        await asyncio.wait_for(task, timeout=2.0)
    finally:
        release_idle.set()
        if release_base_sleep is not None:
            release_base_sleep.set()
        if not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task


@pytest.mark.asyncio
async def test_codex_census_continues_after_transport_eof_until_worker_exit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Transport EOF wakes an immediate snapshot and does NOT stop census while worker lives."""
    proc = _FakeProc(pid=424245, returncode=None)
    session = _make_codex_session(proc, started=True)

    real_sleep = asyncio.sleep
    idle_entered = asyncio.Event()
    release_idle = asyncio.Event()
    scan_event = asyncio.Event()
    phase = "initial"
    seen_snapshots: list[dict[int, float]] = []

    def fake_snapshot(pid: int) -> dict[int, float]:
        if phase == "initial":
            snap = {pid: 100.0}
        elif phase == "eof":
            snap = {pid: 100.0, 91001: 200.0}
        else:
            snap = {pid: 100.0, 91001: 200.0, 91002: 250.0}
        seen_snapshots.append(snap)
        scan_event.set()
        return snap

    async def fake_sleep(delay: float, result: object = None) -> object:
        if delay > 0.15:
            idle_entered.set()
            await release_idle.wait()
            release_idle.clear()
        else:
            await real_sleep(0)
        return result

    monkeypatch.setattr(codex_executor, "_WORKER_CENSUS_STARTUP_WINDOW_SECONDS", 0.0)
    monkeypatch.setattr(_proc, "_snapshot_identities", fake_snapshot)
    monkeypatch.setattr(codex_executor.asyncio, "sleep", fake_sleep)

    task = asyncio.create_task(session._refresh_worker_census())
    try:
        await asyncio.wait_for(idle_entered.wait(), timeout=2.0)
        assert len(seen_snapshots) == 1

        # Transport EOF wakes idle wait immediately to capture 91001, and task stays alive!
        phase = "eof"
        scan_event.clear()
        idle_entered.clear()
        session._note_transport_closed("Codex app-server closed stdout", clean_eof=True)
        await asyncio.wait_for(scan_event.wait(), timeout=2.0)
        await asyncio.wait_for(idle_entered.wait(), timeout=2.0)
        assert not task.done(), "Census must keep running after EOF while worker is still alive"

        # A later idle tick while worker is still alive captures descendant 91002.
        phase = "post_eof"
        scan_event.clear()
        idle_entered.clear()
        release_idle.set()
        await asyncio.wait_for(scan_event.wait(), timeout=2.0)
        await asyncio.wait_for(idle_entered.wait(), timeout=2.0)
        assert not task.done()

        proc.returncode = 0
        release_idle.set()
        await asyncio.wait_for(task, timeout=2.0)
        remembered = _proc._remember_identities(proc, {}, remove=True)
        assert remembered.get(91001) == 200.0
        assert remembered.get(91002) == 250.0
    finally:
        release_idle.set()
        if not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task


@pytest.mark.windows_only
def test_windows_process_alive_avoids_psutil_status_and_handles_exit_259(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Windows process_alive uses O(1) Win32 probes instead of psutil.Process.status()."""

    def _forbidden_psutil_process(_pid: int) -> object:
        raise AssertionError("Windows process_alive must not scan via psutil.Process")

    monkeypatch.setattr(_proc.psutil, "Process", _forbidden_psutil_process)

    assert _proc.process_alive(0) is False
    assert _proc.process_alive(-1) is False
    assert _proc.process_alive(2_000_000_000) is False
    assert _proc.process_alive(1 << 40) is False
    assert _proc.process_alive(os.getpid()) is True

    # Real subprocess exiting with 259 (STILL_ACTIVE) while parent still holds the handle.
    child = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import sys; print('ready', flush=True); sys.stdin.readline(); sys.exit(259)",
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        **_proc.no_window_kwargs(),
    )
    try:
        assert child.stdout is not None and child.stdin is not None
        assert child.stdout.readline().strip() == "ready"
        assert _proc.process_alive(child.pid) is True
        child.stdin.write("exit\n")
        child.stdin.flush()
        deadline = time.monotonic() + 5.0
        while _proc.process_alive(child.pid) and time.monotonic() < deadline:
            time.sleep(0.01)
        assert _proc.process_alive(child.pid) is False
    finally:
        child.wait(timeout=5)
    assert _proc.process_alive(child.pid) is False


def test_windows_process_alive_restricted_rights_and_error_paths(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Wait fast path stays O(1); ambiguous 259 or failed query falls back to psutil."""
    kernel32 = MagicMock()
    last_errors: list[int] = []
    psutil_calls: list[int] = []

    def fake_get_last_error() -> int:
        return last_errors.pop(0)

    monkeypatch.setattr(_proc, "IS_POSIX", False)
    monkeypatch.setattr(_proc, "_windows_kernel32", lambda: kernel32)
    monkeypatch.setattr(_proc, "_windows_get_last_error", fake_get_last_error)

    # 1. OpenProcess(SYNCHRONIZE) succeeds -> WAIT_TIMEOUT (alive) / WAIT_OBJECT_0 (dead)
    kernel32.OpenProcess.return_value = 101
    kernel32.WaitForSingleObject.return_value = _proc._WINDOWS_WAIT_TIMEOUT
    assert _proc.process_alive(1234) is True
    kernel32.CloseHandle.assert_called_with(101)

    kernel32.WaitForSingleObject.return_value = _proc._WINDOWS_WAIT_OBJECT_0
    assert _proc.process_alive(1234) is False

    # 2. OpenProcess(SYNCHRONIZE) fails with ERROR_INVALID_PARAMETER -> dead
    kernel32.OpenProcess.side_effect = [0]
    last_errors[:] = [_proc._WINDOWS_ERROR_INVALID_PARAMETER]
    assert _proc.process_alive(1234) is False

    # 3. SYNCHRONIZE denied, QUERY_LIMITED denied -> exists (protected/other user) -> alive
    kernel32.OpenProcess.side_effect = [0, 0]
    last_errors[:] = [_proc._WINDOWS_ERROR_ACCESS_DENIED, _proc._WINDOWS_ERROR_ACCESS_DENIED]
    assert _proc.process_alive(4) is True

    # 4. SYNCHRONIZE denied, QUERY_LIMITED succeeds with non-259 exit code -> dead (no psutil)
    def _exit_code_zero(_handle: int, out_ptr: object) -> int:
        out_ptr._obj.value = 0  # type: ignore[attr-defined]
        return 1

    monkeypatch.setattr(
        _proc.psutil,
        "Process",
        lambda pid: (_ for _ in ()).throw(AssertionError("unexpected psutil call")),
    )
    kernel32.OpenProcess.side_effect = [0, 202]
    kernel32.GetExitCodeProcess.side_effect = _exit_code_zero
    last_errors[:] = [_proc._WINDOWS_ERROR_ACCESS_DENIED]
    assert _proc.process_alive(1234) is False
    kernel32.CloseHandle.assert_called_with(202)

    # 5. SYNCHRONIZE denied + QUERY_LIMITED returns ambiguous 259 -> psutil fallback.
    def _exit_code_259(_handle: int, out_ptr: object) -> int:
        out_ptr._obj.value = _proc._WINDOWS_STILL_ACTIVE  # type: ignore[attr-defined]
        return 1

    def _psutil_dead(pid: int) -> object:
        psutil_calls.append(pid)
        raise psutil.NoSuchProcess(pid)

    monkeypatch.setattr(_proc.psutil, "Process", _psutil_dead)
    kernel32.OpenProcess.side_effect = [0, 203]
    kernel32.GetExitCodeProcess.side_effect = _exit_code_259
    last_errors[:] = [_proc._WINDOWS_ERROR_ACCESS_DENIED]
    assert _proc.process_alive(1234) is False
    assert psutil_calls == [1234]

    # 6. SYNCHRONIZE denied, QUERY_LIMITED GetExitCodeProcess fails (0) -> psutil fallback.
    psutil_calls.clear()
    kernel32.OpenProcess.side_effect = [0, 204]
    kernel32.GetExitCodeProcess.side_effect = lambda _h, _out: 0
    last_errors[:] = [_proc._WINDOWS_ERROR_ACCESS_DENIED]
    assert _proc.process_alive(1235) is False
    assert psutil_calls == [1235]

    # 7. Fallback returns True when psutil reports STATUS_RUNNING.
    psutil_calls.clear()
    running_proc = MagicMock()
    running_proc.status.return_value = psutil.STATUS_RUNNING
    monkeypatch.setattr(
        _proc.psutil,
        "Process",
        lambda pid: (psutil_calls.append(pid), running_proc)[1],
    )
    kernel32.OpenProcess.side_effect = [0, 205]
    kernel32.GetExitCodeProcess.side_effect = _exit_code_259
    last_errors[:] = [_proc._WINDOWS_ERROR_ACCESS_DENIED]
    assert _proc.process_alive(1236) is True
    assert psutil_calls == [1236]
