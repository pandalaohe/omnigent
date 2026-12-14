"""Unit tests for the host resource sampler."""

from __future__ import annotations

import contextlib
import os
import subprocess
import sys
import time
from collections import namedtuple
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import psutil
import pytest

from omnigent.host import resource_sampler as sampler_mod
from omnigent.host.frames import ResourceProcessRow
from omnigent.host.resource_sampler import (
    ResourceSampler,
    _apply_payload_cap,
    _cpu_busy_total,
    child_pids,
)
from omnigent.runner.owner_file import write_owner_entry

_PARENT_WITH_CHILD_CODE = (
    "import subprocess, sys, time\n"
    "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
    "print(child.pid, flush=True)\n"
    "time.sleep(60)\n"
)


def _spawn_runner_with_child() -> tuple[subprocess.Popen[bytes], int]:
    """Start a fake runner that spawns one child and prints its pid."""
    parent = subprocess.Popen(
        [sys.executable, "-c", _PARENT_WITH_CHILD_CODE],
        stdout=subprocess.PIPE,
    )
    assert parent.stdout is not None
    child_pid = int(parent.stdout.readline().strip())
    return parent, child_pid


def _terminate(proc: subprocess.Popen[bytes]) -> None:
    """Stop a test child, escalating to a kill if it does not exit."""
    if proc.poll() is None:
        proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5)


def _kill_tree(proc: subprocess.Popen[bytes]) -> None:
    """Kill a process and all of its descendants (deepest first)."""
    try:
        for child in psutil.Process(proc.pid).children(recursive=True):
            with contextlib.suppress(psutil.Error):
                child.kill()
    except psutil.Error:
        pass
    if proc.poll() is None:
        proc.kill()
    proc.wait(timeout=5)


def test_runner_descendants_inherit_the_runner_session(tmp_path: Path) -> None:
    """A runner's child is a ``child`` row attributed to the runner's session."""
    parent, child_pid = _spawn_runner_with_child()
    parent_create_time = psutil.Process(parent.pid).create_time()
    child_create_time = psutil.Process(child_pid).create_time()
    try:
        sampler = ResourceSampler(data_dir=tmp_path, daemon_pid=os.getpid())
        frame = sampler.sample(
            runner_sessions={parent.pid: "conv_r"},
            zygote_pid=None,
            interval_s=60,
        )
    finally:
        _kill_tree(parent)

    by_pid = {row.pid: row for row in frame.processes}
    assert by_pid[parent.pid].role == "runner"
    assert by_pid[parent.pid].session_id == "conv_r"
    assert by_pid[child_pid].role == "child"
    assert by_pid[child_pid].session_id == "conv_r"
    assert by_pid[parent.pid].started_at == parent_create_time
    assert by_pid[child_pid].started_at == child_create_time


def test_owner_file_root_wins_over_inherited_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A harness recorded in an owner file keeps its conversation, not None."""
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path))
    parent, harness_pid = _spawn_runner_with_child()
    try:
        write_owner_entry(pid=harness_pid, conversation_id="conv_h", kind="harness")
        sampler = ResourceSampler(data_dir=tmp_path, daemon_pid=os.getpid())
        # The runner has no primary session, so without the owner record the
        # harness would inherit None.
        frame = sampler.sample(
            runner_sessions={parent.pid: None},
            zygote_pid=None,
            interval_s=60,
        )
    finally:
        _kill_tree(parent)

    by_pid = {row.pid: row for row in frame.processes}
    assert by_pid[harness_pid].role == "harness"
    assert by_pid[harness_pid].session_id == "conv_h"


def test_child_pids_lists_a_known_child() -> None:
    """The native child list (or its documented absence) matches the platform."""
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        found = child_pids(os.getpid())
    finally:
        _terminate(child)

    if sys.platform.startswith("linux") or sys.platform == "darwin":
        assert found is not None
        assert child.pid in found
    else:
        assert found is None


def test_pid_cache_drops_vanished_pids(tmp_path: Path) -> None:
    """CPU baselines are dropped for pids that did not answer a later sample."""
    parent, child_pid = _spawn_runner_with_child()
    sampler = ResourceSampler(data_dir=tmp_path, daemon_pid=os.getpid())
    try:
        sampler.sample(
            runner_sessions={parent.pid: "conv_r"},
            zygote_pid=None,
            interval_s=60,
        )
        assert any(pid == child_pid for pid, _create_time in sampler._proc_cache)

        _kill_tree(parent)
        sampler.sample(runner_sessions={}, zygote_pid=None, interval_s=60)
    finally:
        if parent.poll() is None:
            _kill_tree(parent)

    assert not any(pid == child_pid for pid, _create_time in sampler._proc_cache)


def test_fallback_tree_used_when_child_pids_is_unsupported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without a native child list the psutil tree is walked once per 60 s."""
    monkeypatch.setattr(sampler_mod, "child_pids", lambda pid: None)
    table_walks: list[bool] = []

    class _ProcProxy:
        def __init__(self, process: psutil.Process) -> None:
            self._process = process

        def children(self, recursive: bool = False) -> list[psutil.Process]:
            table_walks.append(recursive)
            return self._process.children(recursive=recursive)

        def __getattr__(self, name: str) -> object:
            return getattr(self._process, name)

    class _PsutilProxy:
        def Process(self, *args: object, **kwargs: object) -> _ProcProxy:
            return _ProcProxy(psutil.Process(*args, **kwargs))

        def __getattr__(self, name: str) -> object:
            return getattr(psutil, name)

    monkeypatch.setattr(sampler_mod, "psutil", _PsutilProxy())

    clock = SimpleNamespace(value=1000.0)

    class _TimeProxy:
        def monotonic(self) -> float:
            return clock.value

        def __getattr__(self, name: str) -> object:
            return getattr(time, name)

    monkeypatch.setattr(sampler_mod, "time", _TimeProxy())

    parent, child_pid = _spawn_runner_with_child()
    sampler = ResourceSampler(data_dir=tmp_path, daemon_pid=os.getpid())
    try:
        first = sampler.sample(
            runner_sessions={parent.pid: None},
            zygote_pid=None,
            interval_s=60,
        )
        assert len(table_walks) == 1

        clock.value += 1.0
        sampler.sample(runner_sessions={parent.pid: None}, zygote_pid=None, interval_s=60)
        assert len(table_walks) == 1, "the tree must be reused inside 60 s"

        clock.value += 61.0
        sampler.sample(runner_sessions={parent.pid: None}, zygote_pid=None, interval_s=60)
        assert len(table_walks) == 2
    finally:
        _kill_tree(parent)

    by_pid = {row.pid: row for row in first.processes}
    assert by_pid[child_pid].role == "child"


def test_fallback_edge_with_a_reused_pid_is_not_attributed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cached child whose real ppid moved elsewhere is skipped entirely."""
    monkeypatch.setattr(sampler_mod, "child_pids", lambda pid: None)
    parent, _child_pid = _spawn_runner_with_child()
    other_parent, other_child_pid = _spawn_runner_with_child()
    sampler = ResourceSampler(data_dir=tmp_path, daemon_pid=os.getpid())
    monkeypatch.setattr(
        sampler,
        "_fallback_children_map",
        lambda: {parent.pid: [other_child_pid]},
    )
    queried: list[int] = []
    children_of = sampler._children_of

    def _spy(pid: int) -> list[int]:
        queried.append(pid)
        return children_of(pid)

    monkeypatch.setattr(sampler, "_children_of", _spy)
    try:
        frame = sampler.sample(
            runner_sessions={parent.pid: "conv_r"},
            zygote_pid=None,
            interval_s=60,
        )
    finally:
        _kill_tree(parent)
        _kill_tree(other_parent)

    by_pid = {row.pid: row for row in frame.processes}
    assert parent.pid in by_pid
    assert other_child_pid not in by_pid
    assert other_child_pid not in queried, "a mismatched child must not be walked"


def test_sample_skips_a_failing_pid(tmp_path: Path) -> None:
    """A missing runner / zygote pid is skipped, not raised."""
    sampler = ResourceSampler(data_dir=tmp_path, daemon_pid=os.getpid())

    frame = sampler.sample(
        runner_sessions={1_073_741_824: None},
        zygote_pid=1_073_741_825,
        interval_s=60,
    )

    assert all(row.pid not in (1_073_741_824, 1_073_741_825) for row in frame.processes)


def test_non_posix_skips_emulated_load_and_attaches_telemetry_and_hooks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Windows skips psutil.getloadavg, drops estimate, and attaches 1 Hz telemetry + hooks."""
    import json
    from datetime import UTC, datetime

    from omnigent.host.host_telemetry import GpuSnapshot, HostTelemetrySampler

    monkeypatch.setattr(sampler_mod, "IS_POSIX", False)
    emulated_load = Mock(side_effect=AssertionError("Windows must not call psutil.getloadavg"))
    monkeypatch.setattr(sampler_mod.psutil, "getloadavg", emulated_load)

    clock = SimpleNamespace(mono=100.0, wall=1_800_000_000.0)
    monkeypatch.setattr(
        sampler_mod,
        "time",
        SimpleNamespace(monotonic=lambda: clock.mono, time=lambda: clock.wall),
    )

    telemetry = HostTelemetrySampler()
    # Seed 10 s at 90 % CPU after 50 s at 10 % CPU => 10 s = 90 %, 60 s = 23.33 %.
    times_type = namedtuple("scputimes", "user system idle interrupt dpc")
    state = SimpleNamespace(busy=0.0, idle=0.0)
    monkeypatch.setattr(
        "omnigent.host.host_telemetry.psutil.cpu_times",
        lambda: times_type(state.busy, 0.0, state.idle, 0.0, 0.0),
    )
    monkeypatch.setattr(
        "omnigent.host.host_telemetry.psutil.virtual_memory",
        lambda: SimpleNamespace(total=1000, available=400),
    )
    monkeypatch.setattr("omnigent.host.host_telemetry.read_user_idle_seconds", lambda: 15.5)

    telemetry.tick_1hz(40.0, clock.wall - 60.0)
    for t in range(41, 91):
        state.busy += 1.0
        state.idle += 9.0
        telemetry.tick_1hz(float(t), clock.wall - (100 - t))
    for t in range(91, 101):
        state.busy += 9.0
        state.idle += 1.0
        telemetry.tick_1hz(float(t), clock.wall - (100 - t))
    telemetry.record_gpu_sample(100.0, GpuSnapshot(35.0, 4096.0, 24564.0))
    telemetry.refresh_user_idle()

    hook_dir = tmp_path / "run" / "host-status.d"
    hook_dir.mkdir(parents=True)
    (hook_dir / "writer-a.json").write_text(
        json.dumps(
            {
                "label": "Mode",
                "value": "active",
                "reason": "keyboard",
                "presentation": {"label": "Activity", "state": "ok", "metrics": []},
                "expires_at": datetime.fromtimestamp(clock.wall + 60, UTC).isoformat(),
            }
        ),
        encoding="utf-8",
    )

    sampler = ResourceSampler(data_dir=tmp_path, daemon_pid=os.getpid(), telemetry=telemetry)
    frame_idle = sampler.sample(runner_sessions={}, zygote_pid=None, interval_s=60)
    frame_fast = sampler.sample(runner_sessions={}, zygote_pid=None, interval_s=10)

    emulated_load.assert_not_called()
    assert frame_idle.machine.load1 is None
    assert frame_idle.machine.load_equiv is None
    assert frame_idle.machine.load_per_core is None
    assert frame_idle.machine.estimate is False
    assert sampler.sample_load_per_core is None
    assert frame_idle.machine.cpu_pct_10s == pytest.approx(90.0)
    assert frame_idle.machine.cpu_pct_60s == pytest.approx(23.33)
    assert frame_idle.machine.cpu_pct == pytest.approx(23.33)
    assert frame_fast.machine.cpu_pct == pytest.approx(90.0)
    assert frame_idle.machine.gpu is not None
    assert frame_idle.machine.gpu.util_pct == 35.0
    assert frame_idle.machine.user_idle_s == 15.5
    assert len(frame_idle.status_entries) == 1
    assert frame_idle.status_entries[0].writer == "writer-a"
    assert frame_idle.status_entries[0].value == "active"
    assert frame_idle.status_entries[0].presentation == {
        "label": "Activity",
        "state": "ok",
        "metrics": [],
    }


@pytest.mark.parametrize("load", [1.75, 0.0, None])
def test_posix_load_uses_os_without_emulation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, load: float | None
) -> None:
    """POSIX keeps its immediate load value and OSError handling."""
    monkeypatch.setattr(sampler_mod, "IS_POSIX", True)
    getloadavg = (
        Mock(side_effect=OSError("load unavailable"))
        if load is None
        else Mock(return_value=(load, 0.0, 0.0))
    )
    monkeypatch.setattr(sampler_mod.os, "getloadavg", getloadavg, raising=False)
    emulated_load = Mock(side_effect=AssertionError("POSIX must use os.getloadavg"))
    monkeypatch.setattr(sampler_mod.psutil, "getloadavg", emulated_load)
    sampler = ResourceSampler(data_dir=tmp_path, daemon_pid=os.getpid())

    assert sampler._machine_metrics().load1 == load
    getloadavg.assert_called_once_with()
    emulated_load.assert_not_called()


def _row(
    pid: int,
    ppid: int,
    cpu_pct: float,
    *,
    rss: int = 0,
    role: str = "child",
    session_id: str | None = None,
    started_at: float | None = None,
) -> ResourceProcessRow:
    return ResourceProcessRow(
        pid=pid,
        ppid=ppid,
        name=f"p{pid}",
        role=role,
        session_id=session_id,
        cpu_pct=cpu_pct,
        rss=rss,
        started_at=started_at,
    )


def test_cpu_busy_total_does_not_double_count_linux_guest_times(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Linux guest / guest_nice are already inside user / nice."""
    cpu_times_type = namedtuple(
        "cpu_times",
        "user nice system idle iowait irq softirq steal guest guest_nice",
    )
    cpu_times = cpu_times_type(10.0, 2.0, 3.0, 50.0, 5.0, 1.0, 2.0, 0.0, 4.0, 1.0)

    monkeypatch.setattr(sampler_mod.sys, "platform", "linux")
    busy, total = _cpu_busy_total(cpu_times)
    assert total == 73.0
    assert busy == 18.0

    monkeypatch.setattr(sampler_mod.sys, "platform", "darwin")
    busy, total = _cpu_busy_total(cpu_times)
    assert total == 78.0
    assert busy == 23.0


def test_cpu_busy_total_does_not_double_count_windows_interrupt_and_dpc(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Windows system time from GetSystemTimes already includes interrupt and dpc."""
    win_times_type = namedtuple("scputimes", "user system idle interrupt dpc")
    win_times = win_times_type(user=10.0, system=10.0, idle=20.0, interrupt=3.0, dpc=2.0)

    monkeypatch.setattr(sampler_mod.sys, "platform", "win32")
    busy, total = _cpu_busy_total(win_times)
    assert total == 40.0
    assert busy == 20.0


def test_payload_cap_keeps_ancestors_of_kept_rows() -> None:
    """A hot descendant pulls its quiet ancestors into the capped payload."""
    rows = [_row(1, 0, 0.0, role="daemon")]
    rows.append(_row(2, 1, 0.01))
    rows.append(_row(3, 2, 99.0))
    rows.extend(_row(pid, 1, 1.0) for pid in range(100, 310))

    capped = _apply_payload_cap(rows, root_pids={1})

    kept_pids = {row.pid for row in capped}
    assert 2 in kept_pids
    assert 3 in kept_pids
    assert len([row for row in capped if row.role != "folded"]) == 200


def test_payload_cap_folds_remaining_rows_under_nearest_kept_parent() -> None:
    """One folded row per kept parent sums the dropped descendants."""
    rows = [_row(1, 0, 0.0, role="daemon", started_at=123.0)]
    rows.extend(_row(pid, 1, float(pid), rss=pid, started_at=456.0) for pid in range(2, 205))

    capped = _apply_payload_cap(rows, root_pids={1})

    (daemon_row,) = [row for row in capped if row.pid == 1]
    assert daemon_row.started_at == 123.0
    folded = [row for row in capped if row.role == "folded"]
    assert len(folded) == 1
    (summary,) = folded
    assert summary.pid == 0
    assert summary.ppid == 1
    assert summary.name == "4 other processes"
    assert summary.session_id is None
    assert summary.cpu_pct == 14.0
    assert summary.rss == 14
    assert summary.started_at is None


def test_swap_memory_is_cached_for_sixty_seconds(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = SimpleNamespace(value=100.0)
    monkeypatch.setattr(
        sampler_mod,
        "time",
        SimpleNamespace(
            monotonic=lambda: clock.value,
            time=lambda: clock.value,
        ),
    )
    calls = 0

    def fake_swap() -> SimpleNamespace:
        nonlocal calls
        calls += 1
        return SimpleNamespace(used=calls * 10, total=1000)

    monkeypatch.setattr(sampler_mod.psutil, "swap_memory", fake_swap)
    sampler = ResourceSampler(data_dir=tmp_path, daemon_pid=os.getpid())

    first = sampler._machine_metrics()
    assert (first.swap_used, first.swap_total) == (10, 1000)
    assert calls == 1

    # Fast-cadence samples inside 60 s reuse the cached swap reading.
    for delta in (10.0, 20.0, 50.0, 59.0):
        clock.value = 100.0 + delta
        cached = sampler._machine_metrics()
        assert (cached.swap_used, cached.swap_total) == (10, 1000)
    assert calls == 1

    # Once 60 s elapse, swap_memory is sampled again.
    clock.value = 160.0
    refreshed = sampler._machine_metrics()
    assert (refreshed.swap_used, refreshed.swap_total) == (20, 1000)
    assert calls == 2


def test_failed_swap_memory_is_cached_for_sixty_seconds(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = SimpleNamespace(value=100.0)
    monkeypatch.setattr(
        sampler_mod,
        "time",
        SimpleNamespace(
            monotonic=lambda: clock.value,
            time=lambda: clock.value,
        ),
    )
    calls = 0

    def failing_swap() -> SimpleNamespace:
        nonlocal calls
        calls += 1
        raise OSError("swap unavailable")

    monkeypatch.setattr(sampler_mod.psutil, "swap_memory", failing_swap)
    sampler = ResourceSampler(data_dir=tmp_path, daemon_pid=os.getpid())

    first = sampler._machine_metrics()
    assert (first.swap_used, first.swap_total) == (None, None)
    assert calls == 1

    # Fast-cadence samples inside 60 s do not hammer a failing swap_memory().
    for delta in (10.0, 20.0, 50.0, 59.0):
        clock.value = 100.0 + delta
        cached = sampler._machine_metrics()
        assert (cached.swap_used, cached.swap_total) == (None, None)
    assert calls == 1

    # After 60 s elapse, the sampler retries once.
    clock.value = 160.0
    retried = sampler._machine_metrics()
    assert (retried.swap_used, retried.swap_total) == (None, None)
    assert calls == 2


def test_idle_120s_snapshot_uses_full_120s_cpu_mean(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """120 s idle snapshot reports the full 120 s CPU mean while keeping cpu_pct_60s intact."""
    from collections import namedtuple

    import omnigent.host.host_telemetry as telemetry_mod
    import omnigent.host.resource_sampler as sampler_mod
    from omnigent.host.host_telemetry import HostTelemetrySampler

    clock = SimpleNamespace(value=0.0)
    monkeypatch.setattr(
        sampler_mod,
        "time",
        SimpleNamespace(
            monotonic=lambda: clock.value,
            time=lambda: 1000.0 + clock.value,
        ),
    )
    times_type = namedtuple("scputimes", "user system idle")
    busy = 0.0
    idle = 0.0
    monkeypatch.setattr(telemetry_mod.psutil, "cpu_times", lambda: times_type(busy, 0.0, idle))
    monkeypatch.setattr(
        telemetry_mod.psutil,
        "virtual_memory",
        lambda: SimpleNamespace(total=1000, available=500),
    )
    telemetry = HostTelemetrySampler()
    telemetry.tick_1hz(0.0, 1000.0)
    for sec in range(1, 121):
        pct = 30.0 if sec <= 60 else 95.0
        busy += pct / 100.0
        idle += (100.0 - pct) / 100.0
        telemetry.tick_1hz(float(sec), 1000.0 + sec)

    clock.value = 120.0
    sampler = ResourceSampler(data_dir=tmp_path, daemon_pid=os.getpid(), telemetry=telemetry)
    frame = sampler.sample(runner_sessions={}, zygote_pid=None, interval_s=120)
    assert frame.machine.cpu_pct == pytest.approx(62.5)
    assert frame.machine.cpu_pct_60s == pytest.approx(95.0)
