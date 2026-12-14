"""Unit tests for the 1 Hz host telemetry sampler, GPU/idle probes, and status hook reader."""

from __future__ import annotations

import contextlib
import json
import subprocess
from collections import namedtuple
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from omnigent.host import host_telemetry as telemetry_mod
from omnigent.host import windows_idle
from omnigent.host.host_telemetry import (
    GpuSnapshot,
    HostTelemetrySampler,
    StatusHookEntry,
    parse_nvidia_smi_csv,
    probe_nvidia_smi_sync,
    read_status_hooks,
    read_user_idle_seconds,
)

_WinCpuTimes = namedtuple("scputimes", "user system idle interrupt dpc")
_PosixCpuTimes = namedtuple("scputimes", "user nice system idle")


def _utc_iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, UTC).isoformat(timespec="seconds")


def test_1hz_cpu_ring_windows_subtracts_interrupt_and_dpc(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Windows system time already includes interrupt and dpc; do not double-count them."""
    monkeypatch.setattr(telemetry_mod.sys, "platform", "win32")
    # 10 s of busy (user=5, system=5, of which interrupt=2, dpc=1) + 10 s idle => 50.0 % busy.
    readings = iter(
        [
            _WinCpuTimes(user=100.0, system=100.0, idle=200.0, interrupt=10.0, dpc=5.0),
            _WinCpuTimes(user=105.0, system=105.0, idle=210.0, interrupt=12.0, dpc=6.0),
        ]
    )
    monkeypatch.setattr(telemetry_mod.psutil, "cpu_times", lambda: next(readings))
    monkeypatch.setattr(
        telemetry_mod.psutil,
        "virtual_memory",
        lambda: SimpleNamespace(total=1000, available=400),
    )

    sampler = HostTelemetrySampler()
    sampler.tick_1hz(now_mono=100.0, now_wall=1_700_000_000.0)
    first = sampler.snapshot(now_mono=100.0)
    assert first.cpu_pct_10s is None
    assert first.cpu_pct_60s is None
    assert first.mem_pct == 60.0

    sampler.tick_1hz(now_mono=101.0, now_wall=1_700_000_001.0)
    second = sampler.snapshot(now_mono=101.0)
    assert second.cpu_pct_10s == pytest.approx(50.0)
    assert second.cpu_pct_60s == pytest.approx(50.0)
    assert second.reading_at == 1_700_000_001.0


def test_1hz_cpu_ring_handles_5s_stall_and_skips_zero_interval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A 5 s stall weights the real elapsed interval and ignores zero-interval ticks."""
    monkeypatch.setattr(telemetry_mod.sys, "platform", "darwin")
    state = SimpleNamespace(busy=0.0, idle=0.0)
    monkeypatch.setattr(
        telemetry_mod.psutil,
        "cpu_times",
        lambda: _PosixCpuTimes(user=state.busy, nice=0.0, system=0.0, idle=state.idle),
    )
    monkeypatch.setattr(
        telemetry_mod.psutil,
        "virtual_memory",
        lambda: SimpleNamespace(total=1000, available=500),
    )

    sampler = HostTelemetrySampler()
    # Baseline at t=0
    sampler.tick_1hz(now_mono=0.0, now_wall=1_700_000_000.0)
    # 5 normal 1 s ticks at 10 % CPU (t=1..5)
    for t in range(1, 6):
        state.busy += 1.0
        state.idle += 9.0
        sampler.tick_1hz(now_mono=float(t), now_wall=1_700_000_000.0 + t)

    # Zero-interval tick at t=5 must be ignored without corrupting the baseline.
    sampler.tick_1hz(now_mono=5.0, now_wall=1_700_000_005.0)

    # 5 s stall (t=5 -> t=10) at 100 % CPU across the entire 5 s interval.
    state.busy += 50.0
    sampler.tick_1hz(now_mono=10.0, now_wall=1_700_000_010.0)

    snap = sampler.snapshot(now_mono=10.0)
    # 5 s at 10 % + 5 s at 100 % => exact duration-weighted mean = 55.0 %.
    assert snap.cpu_pct_10s == pytest.approx(55.0)
    assert snap.cpu_pct_60s == pytest.approx(55.0)
    assert snap.cpu_covered_s == pytest.approx(10.0)


def test_1hz_cpu_ring_10s_vs_60s_rolling_means(monkeypatch: pytest.MonkeyPatch) -> None:
    """10 s mean reflects recent burst while 60 s mean smooths over the full minute."""
    monkeypatch.setattr(telemetry_mod.sys, "platform", "linux")
    state = SimpleNamespace(busy=0.0, idle=0.0)
    monkeypatch.setattr(
        telemetry_mod.psutil,
        "cpu_times",
        lambda: _PosixCpuTimes(user=state.busy, nice=0.0, system=0.0, idle=state.idle),
    )
    monkeypatch.setattr(
        telemetry_mod.psutil,
        "virtual_memory",
        lambda: SimpleNamespace(total=1000, available=500),
    )
    sampler = HostTelemetrySampler()
    sampler.tick_1hz(now_mono=0.0, now_wall=1_700_000_000.0)
    # 50 s at 10 % CPU, then 10 s at 100 % CPU.
    for t in range(1, 51):
        state.busy += 1.0
        state.idle += 9.0
        sampler.tick_1hz(now_mono=float(t), now_wall=1_700_000_000.0 + t)
    for t in range(51, 61):
        state.busy += 10.0
        sampler.tick_1hz(now_mono=float(t), now_wall=1_700_000_000.0 + t)

    snap = sampler.snapshot(now_mono=60.0)
    assert snap.cpu_pct_10s == pytest.approx(100.0)
    assert snap.cpu_pct_60s == pytest.approx(25.0)


def test_parse_nvidia_smi_csv_picks_busiest_gpu_and_skips_bad_rows() -> None:
    """Multi-GPU output selects highest util_pct (tie-break VRAM); [N/A] rows are skipped."""
    raw = "[N/A], 0, 0\n12, 2048, 24564\n87, 10240, 24564\nbad-line\n"
    parsed = parse_nvidia_smi_csv(raw)
    assert parsed == GpuSnapshot(util_pct=87.0, vram_used_mb=10240.0, vram_total_mb=24564.0)
    assert parse_nvidia_smi_csv("[N/A], [N/A], [N/A]\n") is None
    assert parse_nvidia_smi_csv("") is None


def test_gpu_rolling_window_and_staleness() -> None:
    """GPU readings average over 10 s, survive 15 s idle polls, and clear once stale."""
    sampler = HostTelemetrySampler()
    sampler.record_gpu_sample(100.0, GpuSnapshot(20.0, 2000.0, 24564.0))
    sampler.record_gpu_sample(105.0, GpuSnapshot(60.0, 4000.0, 24564.0))
    snap = sampler.snapshot(now_mono=105.0)
    assert snap.gpu == GpuSnapshot(util_pct=40.0, vram_used_mb=3000.0, vram_total_mb=24564.0)
    # Survives across a 15 s idle poll + probe timeout without flickering to None.
    assert sampler.snapshot(now_mono=121.0).gpu is not None
    # Past 35 s freshness limit -> clears cleanly to None.
    assert sampler.snapshot(now_mono=141.0).gpu is None


def test_gpu_transient_failure_retains_latest_reading_through_freshness_window() -> None:
    """One transient probe failure at 17 s keeps the last good GPU reading until 35 s."""
    sampler = HostTelemetrySampler()
    good = GpuSnapshot(55.0, 6000.0, 24564.0)
    sampler.record_gpu_sample(100.0, good)
    # Transient failure 17 s later (> 12.5 s averaging window, < 35 s freshness window).
    sampler.record_gpu_sample(117.0, None)
    assert sampler.snapshot(now_mono=117.0).gpu == good
    # Past 35 s -> pruned cleanly.
    sampler.record_gpu_sample(136.0, None)
    assert sampler.snapshot(now_mono=136.0).gpu is None
    # Permanent missing binary clears immediately.
    sampler.record_gpu_sample(200.0, good)
    sampler.record_gpu_sample(201.0, None, clear=True)
    assert sampler.snapshot(now_mono=201.0).gpu is None


def test_120s_cpu_window_averages_alternating_hot_and_cool_minutes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """120 s CPU mean covers the full idle window instead of only the trailing 60 s."""
    from collections import namedtuple

    times_type = namedtuple("scputimes", "user system idle")
    busy = 0.0
    idle = 0.0
    monkeypatch.setattr(telemetry_mod.psutil, "cpu_times", lambda: times_type(busy, 0.0, idle))
    monkeypatch.setattr(
        telemetry_mod.psutil,
        "virtual_memory",
        lambda: SimpleNamespace(total=1000, available=500),
    )
    sampler = HostTelemetrySampler()
    sampler.tick_1hz(0.0, 1000.0)
    # Minute 1 (0..60 s): 30 % CPU; Minute 2 (60..120 s): 95 % CPU.
    for sec in range(1, 121):
        pct = 30.0 if sec <= 60 else 95.0
        busy += pct / 100.0
        idle += (100.0 - pct) / 100.0
        sampler.tick_1hz(float(sec), 1000.0 + sec)

    snap = sampler.snapshot(now_mono=120.0)
    assert snap.cpu_pct_60s == pytest.approx(95.0)
    assert sampler.cpu_window_mean(120.0, 120.0) == pytest.approx(62.5)


def test_probe_nvidia_smi_uses_create_no_window_and_handles_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Windows GPU probe passes CREATE_NO_WINDOW and signals missing binary cleanly."""
    seen: list[dict[str, Any]] = []

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen.append(kwargs)
        return subprocess.CompletedProcess(cmd, 0, stdout="45, 3500, 24564\n", stderr="")

    monkeypatch.setattr(telemetry_mod.subprocess, "run", fake_run)
    monkeypatch.setattr(telemetry_mod.sys, "platform", "win32")
    monkeypatch.setattr(telemetry_mod.subprocess, "CREATE_NO_WINDOW", 0x08000000, raising=False)

    sample, missing = probe_nvidia_smi_sync("nvidia-smi")
    assert not missing
    assert sample == GpuSnapshot(45.0, 3500.0, 24564.0)
    assert seen[0]["creationflags"] == 0x08000000
    assert seen[0]["timeout"] == 2.0

    def raise_missing(*_args: Any, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        raise FileNotFoundError("nvidia-smi")

    monkeypatch.setattr(telemetry_mod.subprocess, "run", raise_missing)
    sample2, missing2 = probe_nvidia_smi_sync("nvidia-smi")
    assert sample2 is None
    assert missing2 is True


def test_user_idle_windows_ignores_streaming_consumer_control(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A continuously reporting DAC cannot make an idle desktop look active."""
    monkeypatch.setattr(telemetry_mod.sys, "platform", "win32")
    now = 401.0
    session = 1
    station_flags = 1

    def session_id(_pid: int, result: Any) -> bool:
        result._obj.value = session
        return True

    def window_station() -> int:
        return 1

    def window_station_flags(_handle: Any, _index: int, result: Any, *_args: Any) -> bool:
        result._obj.dwFlags = station_flags
        return True

    def latest_dac_report(result: Any) -> bool:
        result._obj.dwTime = int(now * 1000)
        return True

    native = SimpleNamespace(
        kernel32=SimpleNamespace(
            ProcessIdToSessionId=session_id,
            GetCurrentProcessId=lambda: 1,
            GetTickCount=lambda: int(now * 1000),
        ),
        user32=SimpleNamespace(
            GetProcessWindowStation=window_station,
            GetUserObjectInformationW=window_station_flags,
            GetLastInputInfo=latest_dac_report,
        ),
    )
    monkeypatch.setattr(telemetry_mod.ctypes, "windll", native, raising=False)
    # Stub the listener's elapsed time once a filtered source is available.
    monkeypatch.setattr(telemetry_mod, "_read_windows_input_idle", lambda: now - 1, raising=False)

    assert read_user_idle_seconds() == 400.0
    now += 1
    assert read_user_idle_seconds() == 401.0

    station_flags = 0
    assert read_user_idle_seconds() is None
    station_flags = 1
    session = 0
    assert read_user_idle_seconds() is None


def test_windows_raw_input_clock_ignores_hid_and_resets_for_mouse_and_keyboard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    listener = windows_idle._WindowsInputIdle()
    # Run the pump inline with native calls stubbed. Before any real input,
    # report unknown until observation alone proves the away threshold.
    listener._retry_at = float("inf")
    now = 1.0
    monkeypatch.setattr(windows_idle, "time", SimpleNamespace(monotonic=lambda: now))
    readings: list[float | None] = []
    reports = iter([(2.0, 2), (401.0, 2), (402.0, 0), (403.0, 1), (404.0, None)])
    registered = []
    destroyed = []

    def create_window(*args: Any) -> int:
        assert args[3] == 0  # No visible window style.
        assert args[8].value == windows_idle.wintypes.HWND(-3).value
        return 22

    def register(devices: Any, count: int, size: int) -> bool:
        assert size == windows_idle.ctypes.sizeof(devices[0])
        registered.extend(
            (
                devices[index].usage_page,
                devices[index].usage,
                devices[index].flags,
                devices[index].target,
            )
            for index in range(count)
        )
        return True

    def get_message(result: Any, *_args: Any) -> int:
        nonlocal now
        try:
            now, device_type = next(reports)
        except StopIteration:
            return 0
        result._obj.message = 0x00FF
        result._obj.lParam = -1 if device_type is None else device_type
        return 1

    def get_raw_input(handle: int, command: int, header: Any, size: Any, header_size: int) -> int:
        assert command == 0x10000005  # RID_HEADER, never read payloads.
        assert size._obj.value == header_size
        if handle == -1:
            return 0xFFFFFFFF
        header._obj.device_type = handle
        return header_size

    def default_window_proc(*_args: Any) -> int:
        readings.append(listener.read())
        return 0

    native = SimpleNamespace(
        CreateWindowExW=create_window,
        DestroyWindow=lambda window: destroyed.append(window),
        RegisterRawInputDevices=register,
        GetMessageW=get_message,
        GetRawInputData=get_raw_input,
        DefWindowProcW=default_window_proc,
        DispatchMessageW=lambda _: pytest.fail("WM_INPUT must use the default window procedure"),
    )
    monkeypatch.setattr(windows_idle.ctypes, "WinDLL", lambda *_a, **_kw: native, raising=False)

    listener._run()

    assert registered == [(0x01, 0x02, 0x0100, 22), (0x01, 0x06, 0x0100, 22)]
    assert readings == [None, 400.0, 0.0, 0.0, 1.0]
    assert destroyed == [22]
    assert listener.read() is None


def test_user_idle_linux_returns_none(monkeypatch: pytest.MonkeyPatch) -> None:
    """Linux returns None without probing display sockets."""
    monkeypatch.setattr(telemetry_mod.sys, "platform", "linux")
    assert read_user_idle_seconds() is None


def test_read_status_hooks_validation_caps_expiry_and_no_dir_creation(tmp_path: Path) -> None:
    """Status hook reader never creates the dir, enforces caps/expiry, and drops extras."""
    now = 1_800_000_000.0
    hook_dir = tmp_path / "run" / "host-status.d"
    assert read_status_hooks(tmp_path, now=now) == []
    assert not hook_dir.exists(), "host must never create run/host-status.d"

    hook_dir.mkdir(parents=True)
    # Valid entry with extra writer-private keys.
    (hook_dir / "alpha.json").write_text(
        json.dumps(
            {
                "label": "Queue mode",
                "value": "active · 1/2",
                "reason": "user active",
                "since": _utc_iso(now - 30),
                "expires_at": _utc_iso(now + 120),
                "private_debug": "must-not-relay",
            }
        ),
        encoding="utf-8",
    )
    # Expired entry -> skipped.
    (hook_dir / "expired.json").write_text(
        json.dumps(
            {
                "label": "Old",
                "value": "gone",
                "expires_at": _utc_iso(now - 1),
            }
        ),
        encoding="utf-8",
    )
    # Naive timestamp -> skipped.
    (hook_dir / "naive.json").write_text(
        json.dumps(
            {
                "label": "Naive",
                "value": "bad",
                "expires_at": "2099-01-01T00:00:00",
            }
        ),
        encoding="utf-8",
    )
    # Control character in label -> skipped.
    (hook_dir / "ctrl.json").write_text(
        json.dumps(
            {
                "label": "Bad\nLabel",
                "value": "x",
                "expires_at": _utc_iso(now + 120),
            }
        ),
        encoding="utf-8",
    )
    # Oversized (> 4096 B) -> skipped.
    (hook_dir / "huge.json").write_text(
        json.dumps(
            {
                "label": "Huge",
                "value": "ok",
                "expires_at": _utc_iso(now + 120),
                "pad": "x" * 5000,
            }
        ),
        encoding="utf-8",
    )
    # Hidden dotfile / .tmp -> skipped.
    (hook_dir / ".alpha.json.tmp").write_text(
        json.dumps({"label": "Tmp", "value": "no", "expires_at": _utc_iso(now + 120)}),
        encoding="utf-8",
    )
    # Symlink -> skipped (if platform allows symlinks).
    with contextlib.suppress(OSError):
        (hook_dir / "link.json").symlink_to(hook_dir / "alpha.json")

    entries = read_status_hooks(tmp_path, now=now)
    assert entries == [
        StatusHookEntry(
            writer="alpha",
            label="Queue mode",
            value="active · 1/2",
            reason="user active",
            since=_utc_iso(now - 30),
            expires_at=_utc_iso(now + 120),
        )
    ]

    # Cap at 16 candidate files in a fresh hook dir.
    cap_root = tmp_path / "cap_case"
    cap_dir = cap_root / "run" / "host-status.d"
    cap_dir.mkdir(parents=True)
    for idx in range(20):
        (cap_dir / f"w{idx:02d}.json").write_text(
            json.dumps(
                {
                    "label": f"L{idx}",
                    "value": f"V{idx}",
                    "expires_at": _utc_iso(now + 120),
                }
            ),
            encoding="utf-8",
        )
    capped = read_status_hooks(cap_root, now=now)
    assert len(capped) == 16


@pytest.mark.parametrize(
    ("directory", "updated_at"),
    [
        ("host-status.d", "2026-12-02T19:13:08.123+08:00"),
        ("server-status.d", "2026-12-02T11:13:08Z"),
    ],
)
def test_slots_preserve_missing_queue_and_expire_with_hook(
    tmp_path: Path, directory: str, updated_at: str
) -> None:
    now = 1_796_210_000.0
    hook_dir = tmp_path / "run" / directory
    hook_dir.mkdir(parents=True)
    slots = {
        "schema": 1,
        "base": 4,
        "running": 6,
        "queued": 120,
        "updated_at": updated_at,
        "kinds": [
            {"id": "test", "running": 3, "queued": 120},
            {"id": "build", "running": 2},
            {"id": "render", "label": {"en": "Render"}, "running": 0, "queued": 0},
        ],
        "note": "19 GiB free",
    }
    display = {"label": "Work slots", "state": "warn", "metrics": [], "slots": slots}
    raw = {
        "label": "Jobs",
        "value": "busy",
        "presentation": display,
        "expires_at": _utc_iso(now + 60),
    }
    (hook_dir / "jobs.json").write_text(json.dumps(raw), encoding="utf-8")
    [entry] = read_status_hooks(tmp_path, now=now, dir_name=directory)
    assert entry.presentation == display
    assert read_status_hooks(tmp_path, now=now + 60, dir_name=directory) == []


@pytest.mark.parametrize(
    "bad",
    [
        {"schema": True},
        {"schema": 2},
        {"base": -1},
        {"running": "5"},
        {"queued": 2**53},
        {"max": 8},
        {"updated_at": "2026-01-01T00:00:00"},
        {"updated_at": "2026-01-01T00:00:00+01:60"},
        {"updated_at": "2026-01-01T00:00:00.123-00:99"},
        {"updated_at": "2026-01-01T00:00:00+24:00"},
        {"note": "bad\ntext"},
        {"kinds": [{"id": "build", "running": 2, "queued": False}]},
        {"kinds": [{"id": "other", "running": 1}]},
        {"kinds": [{"id": "bad/id", "running": 1, "label": "Invalid"}]},
        {"kinds": [{"id": "test", "running": 1}] * 2},
        {"kinds": [{"id": str(i), "label": "Other", "running": 0} for i in range(9)]},
    ],
)
def test_invalid_slots_keep_the_ordinary_presentation(bad: dict[str, Any]) -> None:
    now = 1_796_210_000.0
    display = {"label": "Jobs", "state": "alert", "metrics": []}
    slots = {
        "schema": 1,
        "base": 0,
        "running": 1,
        "queued": 0,
        "kinds": [],
        "updated_at": _utc_iso(now),
        **bad,
    }
    raw = {
        "label": "Jobs",
        "value": "busy",
        "expires_at": _utc_iso(now + 60),
        "presentation": {**display, "slots": slots},
    }
    entry = telemetry_mod.validate_status_hook_dict("jobs", raw, now=now)
    assert entry and entry.presentation == display


@pytest.mark.parametrize(
    "bad",
    [
        {"action": {"url": "https://example.org"}},
        {"label": "invalid\ntext"},
        {"since": "2026-01-01T00:00:00Z"},
        {"metrics": [{"label": "Delay", "value": float("inf"), "unit": "s"}]},
        {"metrics": [{"label": "Delay", "value": True, "unit": "s"}]},
        {"metrics": [{"label": "Delay", "value": 1, "unit": "unknown"}]},
        {"metrics": [{"label": "Count", "value": 1, "unit": "count"}] * 9},
    ],
)
def test_invalid_presentation_keeps_only_the_valid_base_entry(bad: dict[str, Any]) -> None:
    now = 1_796_210_000.0
    raw = {
        "label": "Jobs",
        "value": "2 queued",
        "since": _utc_iso(now - 120),
        "expires_at": _utc_iso(now + 60),
        "presentation": {"state": "warn", "label": "Queue", "metrics": [], **bad},
    }
    entry = telemetry_mod.validate_status_hook_dict("jobs", raw, now=now)
    assert entry and entry.presentation is None and entry.value == "2 queued"
    assert telemetry_mod.validate_status_hook_dict("jobs", raw, now=now + 60) is None


def test_status_hooks_fstat_reparse_candidate_cap_and_recursion_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fix 3: cap 16 candidates before parsing, catch RecursionError, skip non-regular/reparse."""
    import os
    import stat

    now = 1_796_210_000.0
    hook_dir = tmp_path / "run" / "host-status.d"
    hook_dir.mkdir(parents=True)

    # (a) 16 invalid JSON files sorted before valid 'zz_valid.json' -> cap 16 BEFORE parsing -> [].
    for idx in range(16):
        (hook_dir / f"{idx:02d}_bad.json").write_text("{not-json", encoding="utf-8")
    (hook_dir / "zz_valid.json").write_text(
        json.dumps({"label": "Late", "value": "ok", "expires_at": _utc_iso(now + 120)}),
        encoding="utf-8",
    )
    assert read_status_hooks(tmp_path, now=now) == []

    # Clean up and test (b) deeply nested JSON (RecursionError) isolated to that file.
    for path in list(hook_dir.iterdir()):
        path.unlink()
    (hook_dir / "01_deep.json").write_text("[" * 1500 + "]" * 1500, encoding="utf-8")
    (hook_dir / "02_good.json").write_text(
        json.dumps({"label": "Good", "value": "alive", "expires_at": _utc_iso(now + 120)}),
        encoding="utf-8",
    )
    entries = read_status_hooks(tmp_path, now=now)
    assert [e.writer for e in entries] == ["02_good"]

    # (c) FIFO / non-regular handle detected via os.fstat -> skipped without reading.
    real_fstat = os.fstat

    def fake_fstat(fd: int) -> Any:
        st = real_fstat(fd)
        return SimpleNamespace(
            st_mode=(st.st_mode & ~0o170000) | stat.S_IFIFO,
            st_size=st.st_size,
        )

    monkeypatch.setattr(telemetry_mod.os, "fstat", fake_fstat)
    assert read_status_hooks(tmp_path, now=now) == []
    monkeypatch.setattr(telemetry_mod.os, "fstat", real_fstat)

    # (d) Reparse point (Windows FILE_ATTRIBUTE_REPARSE_POINT = 0x0400) -> skipped.
    real_lstat = os.lstat
    real_lstat_rel = telemetry_mod._lstat_rel

    def _as_reparse(path: Any, st: Any) -> Any:
        if Path(path).name == "02_good.json":
            return SimpleNamespace(
                st_mode=st.st_mode,
                st_size=st.st_size,
                st_file_attributes=0x0400,
            )
        return st

    def fake_lstat(path: Any) -> Any:
        return _as_reparse(path, real_lstat(path))

    def fake_lstat_rel(name: str, *, dir_fd: int) -> Any:
        return _as_reparse(name, real_lstat_rel(name, dir_fd=dir_fd))

    monkeypatch.setattr(telemetry_mod.os, "lstat", fake_lstat)
    monkeypatch.setattr(telemetry_mod, "_lstat_rel", fake_lstat_rel)
    assert read_status_hooks(tmp_path, now=now) == []


def test_cpu_ring_rejects_counter_discontinuity_and_rebaselines_after_stale_gap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fix 4: inconsistent CPU counter deltas are dropped; gaps > MAX_READING_AGE_S rebaseline."""
    monkeypatch.setattr(telemetry_mod.sys, "platform", "win32")
    # Sequence: baseline -> 2 valid 50% ticks -> busy rollback -> idle rollback -> stale 240s gap.
    readings = iter(
        [
            _WinCpuTimes(100.0, 0.0, 100.0, 0.0, 0.0),  # t=1000 baseline
            _WinCpuTimes(105.0, 0.0, 105.0, 0.0, 0.0),  # t=1001 50%
            _WinCpuTimes(110.0, 0.0, 110.0, 0.0, 0.0),  # t=1002 50%
            _WinCpuTimes(108.0, 0.0, 120.0, 0.0, 0.0),  # t=1003 busy rollback (-2, total +8)
            _WinCpuTimes(
                120.0, 0.0, 115.0, 0.0, 0.0
            ),  # t=1004 idle rollback (busy +12 > total +7)
            _WinCpuTimes(200.0, 0.0, 200.0, 0.0, 0.0),  # t=1244 gap=240s > 180s -> rebaseline
            _WinCpuTimes(209.0, 0.0, 201.0, 0.0, 0.0),  # t=1245 fresh 1s 90%
        ]
    )
    monkeypatch.setattr(telemetry_mod.psutil, "cpu_times", lambda: next(readings))
    monkeypatch.setattr(
        telemetry_mod.psutil,
        "virtual_memory",
        lambda: SimpleNamespace(total=1000, available=500),
    )

    sampler = HostTelemetrySampler()
    sampler.tick_1hz(1000.0, 1_796_200_000.0)
    sampler.tick_1hz(1001.0, 1_796_200_001.0)
    sampler.tick_1hz(1002.0, 1_796_200_002.0)
    snap_ok = sampler.snapshot(1002.0)
    assert snap_ok.cpu_pct_10s == pytest.approx(50.0)
    assert snap_ok.reading_at == pytest.approx(1_796_200_002.0)

    # Partial rollbacks must NOT clamp to 0% or 100% or advance reading_at.
    sampler.tick_1hz(1003.0, 1_796_200_003.0)
    sampler.tick_1hz(1004.0, 1_796_200_004.0)
    snap_after_disc = sampler.snapshot(1004.0)
    assert snap_after_disc.cpu_pct_10s == pytest.approx(50.0)
    assert snap_after_disc.cpu_sample_count == 2
    assert snap_after_disc.reading_at == pytest.approx(1_796_200_002.0)

    # Gap > MAX_READING_AGE_S (240 s) clears ring & rebaselines (never fills 60 s from 1 delta).
    sampler.tick_1hz(1244.0, 1_796_200_244.0)
    snap_rebased = sampler.snapshot(1244.0)
    assert snap_rebased.cpu_pct_60s is None
    assert snap_rebased.cpu_covered_s == 0.0

    # Next 1 s tick starts fresh 1 s coverage at 90%.
    sampler.tick_1hz(1245.0, 1_796_200_245.0)
    snap_fresh = sampler.snapshot(1245.0)
    assert snap_fresh.cpu_pct_60s == pytest.approx(90.0)
    assert snap_fresh.cpu_covered_s == pytest.approx(1.0)


def test_memory_probe_failure_invalidates_stale_percentage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fix 5: virtual_memory failure clears mem_pct instead of reusing an old percentage."""
    monkeypatch.setattr(telemetry_mod.sys, "platform", "win32")
    state = {"busy": 0.0, "idle": 0.0, "fail_mem": False}

    def fake_cpu() -> Any:
        state["busy"] += 2.0
        state["idle"] += 8.0
        return _WinCpuTimes(state["busy"], 0.0, state["idle"], 0.0, 0.0)

    def fake_mem() -> Any:
        if state["fail_mem"]:
            raise OSError("memory probe failed")
        return SimpleNamespace(total=1000, available=500)

    monkeypatch.setattr(telemetry_mod.psutil, "cpu_times", fake_cpu)
    monkeypatch.setattr(telemetry_mod.psutil, "virtual_memory", fake_mem)

    sampler = HostTelemetrySampler()
    sampler.tick_1hz(1000.0, 1_796_200_000.0)
    sampler.tick_1hz(1001.0, 1_796_200_001.0)
    assert sampler.snapshot(1001.0).mem_pct == pytest.approx(50.0)

    state["fail_mem"] = True
    sampler.tick_1hz(1002.0, 1_796_200_002.0)
    snap = sampler.snapshot(1002.0)
    assert snap.mem_pct is None
    assert snap.mem_total == 0


def test_status_hook_truncates_overlong_fields_with_ellipsis_and_keeps_entry(
    tmp_path: Path,
) -> None:
    """L2: over-long label/value (>64) or reason (>160) truncate with ellipsis and stay kept."""
    from omnigent.host.host_telemetry import (
        STATUS_HOOK_MAX_LABEL_LEN,
        STATUS_HOOK_MAX_REASON_LEN,
        STATUS_HOOK_MAX_VALUE_LEN,
        LivePlayHookCache,
    )

    now = 1_800_000_000.0
    hook_dir = tmp_path / "run" / "host-status.d"
    hook_dir.mkdir(parents=True)

    long_label = "Label-" + ("L" * 80)
    long_value = "Value-" + ("V" * 80)
    long_reason = "/opt/work/games/deep/nested/" + ("subpath/" * 25) + "game.exe"
    assert len(long_label) > STATUS_HOOK_MAX_LABEL_LEN
    assert len(long_value) > STATUS_HOOK_MAX_VALUE_LEN
    assert len(long_reason) > STATUS_HOOK_MAX_REASON_LEN

    (hook_dir / "custom.json").write_text(
        json.dumps(
            {
                "label": long_label,
                "value": long_value,
                "reason": long_reason,
                "expires_at": _utc_iso(now + 120),
            }
        ),
        encoding="utf-8",
    )
    (hook_dir / "live-play.json").write_text(
        json.dumps(
            {
                "label": "live_play",
                "value": "on",
                "reason": long_reason,
                "expires_at": _utc_iso(now + 30),
            }
        ),
        encoding="utf-8",
    )

    entries = read_status_hooks(tmp_path, now=now)
    by_writer = {entry.writer: entry for entry in entries}
    assert "custom" in by_writer
    custom = by_writer["custom"]
    assert custom.label == f"{long_label[: STATUS_HOOK_MAX_LABEL_LEN - 1]}…"
    assert custom.value == f"{long_value[: STATUS_HOOK_MAX_VALUE_LEN - 1]}…"
    assert custom.reason == f"{long_reason[: STATUS_HOOK_MAX_REASON_LEN - 1]}…"
    assert len(custom.label) == STATUS_HOOK_MAX_LABEL_LEN
    assert len(custom.value) == STATUS_HOOK_MAX_VALUE_LEN
    assert custom.reason is not None and len(custom.reason) == STATUS_HOOK_MAX_REASON_LEN

    active, lp_reason, _ = LivePlayHookCache().read(tmp_path, now=now)
    assert active is True
    assert lp_reason == f"{long_reason[: STATUS_HOOK_MAX_REASON_LEN - 1]}…"

    # 4096-byte cap still drops oversized files even when individual fields truncate.
    (hook_dir / "oversized.json").write_text(
        json.dumps(
            {
                "label": "Oversized",
                "value": "ok",
                "reason": "r" * 4200,
                "expires_at": _utc_iso(now + 120),
            }
        ),
        encoding="utf-8",
    )
    entries_after = read_status_hooks(tmp_path, now=now)
    assert "oversized" not in {entry.writer for entry in entries_after}


def test_tick_records_live_pressure_and_snapshot_drops_it_when_stale(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The 1 Hz tick carries the live pressure grade; a stale reading is not reused."""
    from omnigent.host.host_telemetry import fresh_memory_pressure
    from omnigent.host.memory_pressure import MemoryPressureReading

    monkeypatch.setattr(telemetry_mod.sys, "platform", "linux")
    monkeypatch.setattr(
        telemetry_mod.psutil,
        "cpu_times",
        lambda: _PosixCpuTimes(user=1.0, nice=0.0, system=0.0, idle=9.0),
    )
    monkeypatch.setattr(
        telemetry_mod.psutil, "virtual_memory", lambda: SimpleNamespace(total=1000, available=600)
    )
    monkeypatch.setattr(
        telemetry_mod.psutil,
        "swap_memory",
        lambda: SimpleNamespace(sout=4096, percent=83.0),
    )
    previous: list[str | None] = []
    grades = iter(["warn", "warn", "unknown", "none"])

    def fake_read(previous_grade: str | None = None) -> MemoryPressureReading:
        previous.append(previous_grade)
        return MemoryPressureReading(
            grade=next(grades), source="linux_psi", psi_some_avg60=12.0, psi_full_avg60=1.0
        )

    monkeypatch.setattr(telemetry_mod, "read_memory_pressure", fake_read)
    sampler = HostTelemetrySampler()
    sampler.tick_1hz(now_mono=10.0, now_wall=1_800_000_000.0)
    sampler.tick_1hz(now_mono=11.0, now_wall=1_800_000_001.0)
    snap = sampler.snapshot(11.0)

    assert previous == [None, "warn"]
    assert snap.memory_pressure is not None and snap.memory_pressure.grade == "warn"
    assert snap.swap_used_pct == 83.0
    assert fresh_memory_pressure(snap, 1_800_000_002.0) == snap.memory_pressure
    assert fresh_memory_pressure(snap, 1_800_000_001.0 + 181.0) is None

    # A failed probe reads unknown but keeps the last known grade for hysteresis.
    sampler.tick_1hz(now_mono=12.0, now_wall=1_800_000_002.0)
    assert sampler.snapshot(12.0).memory_pressure.grade == "unknown"
    sampler.tick_1hz(now_mono=13.0, now_wall=1_800_000_003.0)
    assert previous == [None, "warn", "warn", "warn"]


def test_status_hook_set_cache_reports_value_changes_not_refreshes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only (writer, label, value) changes count; unchanged keys skip file reads."""
    import os

    from omnigent.host.host_telemetry import STATUS_HOOK_MAX_FILES, StatusHookSetCache

    now = 1_800_000_000.0
    hook_dir = tmp_path / "run" / "host-status.d"
    hook_dir.mkdir(parents=True)
    hook = hook_dir / "slots-writer.json"

    def write(target: Path, value: str, expires_in: float, reason: str = "two free") -> None:
        tmp = target.with_suffix(".tmp")
        tmp.write_text(
            json.dumps(
                {
                    "label": "slots",
                    "value": value,
                    "reason": reason,
                    "expires_at": _utc_iso(now + expires_in),
                }
            ),
            encoding="utf-8",
        )
        os.replace(tmp, target)

    real_read = telemetry_mod._read_bounded_regular_file
    read_calls = 0
    fail_reads = False

    def counting_read(path: Path, *, max_bytes: int) -> bytes | None:
        nonlocal read_calls
        read_calls += 1
        if fail_reads:
            raise OSError("transient read failure")
        return real_read(path, max_bytes=max_bytes)

    monkeypatch.setattr(telemetry_mod, "_read_bounded_regular_file", counting_read)

    cache = StatusHookSetCache()
    write(hook, "2", 90)
    assert cache.changed(tmp_path, now=now) is False  # baseline
    assert read_calls == 1
    # Unchanged metadata before expiry does not reopen or parse files.
    assert cache.changed(tmp_path, now=now + 10) is False
    assert read_calls == 1
    write(hook, "2", 120, reason="refreshed")
    assert cache.changed(tmp_path, now=now + 30) is False
    assert read_calls == 2
    write(hook, "1", 150)
    assert cache.changed(tmp_path, now=now + 40) is True
    assert cache.changed(tmp_path, now=now + 50) is False
    assert read_calls == 3
    # The writer stops refreshing: expiry triggers a re-read and reports a change.
    assert cache.changed(tmp_path, now=now + 151) is True
    assert read_calls == 4

    # A transient I/O error leaves the key uncached so recovery notifies without a metadata change.
    write(hook, "3", 300)
    fail_reads = True
    assert cache.changed(tmp_path, now=now + 160) is False
    fail_reads = False
    assert cache.changed(tmp_path, now=now + 170) is True

    # Files past STATUS_HOOK_MAX_FILES are ignored and do not force reparsing.
    cap_root = tmp_path / "capped"
    cap_dir = cap_root / "run" / "host-status.d"
    cap_dir.mkdir(parents=True)
    for idx in range(STATUS_HOOK_MAX_FILES + 2):
        write(cap_dir / f"w{idx:02d}.json", "ok", 300)
    cap_cache = StatusHookSetCache()
    read_calls = 0
    assert cap_cache.changed(cap_root, now=now) is False
    assert read_calls == STATUS_HOOK_MAX_FILES
    write(cap_dir / f"w{STATUS_HOOK_MAX_FILES + 1:02d}.json", "changed", 300)
    assert cap_cache.changed(cap_root, now=now + 5) is False
    assert read_calls == STATUS_HOOK_MAX_FILES

    # A symlinked hook directory is never followed.
    sym_root = tmp_path / "sym"
    (sym_root / "run").mkdir(parents=True)
    (sym_root / "run" / "host-status.d").symlink_to(hook_dir)
    read_calls = 0
    assert StatusHookSetCache().changed(sym_root, now=now) is False
    assert read_calls == 0


def test_server_status_hooks_reject_symlinked_run_dir_and_expire_on_io_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Symlinked run/ dirs are rejected and cached entries expire even during dir I/O errors."""
    from omnigent.host.host_telemetry import (
        SERVER_STATUS_HOOK_DIR_NAME,
        StatusHookSetCache,
        read_status_hooks,
    )

    now = 1_800_000_000.0
    real_run = tmp_path / "real_run"
    (real_run / SERVER_STATUS_HOOK_DIR_NAME).mkdir(parents=True)
    (real_run / SERVER_STATUS_HOOK_DIR_NAME / "door.json").write_text(
        json.dumps({"label": "queue", "value": "1", "expires_at": _utc_iso(now + 60)}),
        encoding="utf-8",
    )
    sym_root = tmp_path / "sym_run"
    sym_root.mkdir()
    (sym_root / "run").symlink_to(real_run)
    assert read_status_hooks(sym_root, now=now, dir_name=SERVER_STATUS_HOOK_DIR_NAME) == []

    # Cached server-status.d entry must drop once expired even if directory read fails.
    cache_root = tmp_path / "cache_root"
    hook_dir = cache_root / "run" / SERVER_STATUS_HOOK_DIR_NAME
    hook_dir.mkdir(parents=True)
    (hook_dir / "door.json").write_text(
        json.dumps({"label": "queue", "value": "2", "expires_at": _utc_iso(now + 30)}),
        encoding="utf-8",
    )
    cache = StatusHookSetCache(dir_name=SERVER_STATUS_HOOK_DIR_NAME)
    assert len(cache.entries(cache_root, now=now)) == 1

    monkeypatch.setattr(
        telemetry_mod, "_list_status_hook_candidates_fd", lambda *_a, **_kw: (None, None)
    )
    assert len(cache.entries(cache_root, now=now + 10)) == 1
    assert cache.entries(cache_root, now=now + 31) == []


def test_status_hook_reader_selects_dir_fd_path_on_posix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """POSIX runtimes (including macOS Python 3.12) select descriptor-relative reads."""
    import os

    if os.name != "posix":
        return

    from omnigent.host.host_telemetry import SERVER_STATUS_HOOK_DIR_NAME, read_status_hooks

    assert telemetry_mod._SUPPORTS_DIR_FD is True
    now = 1_800_000_000.0
    hook_dir = tmp_path / "run" / SERVER_STATUS_HOOK_DIR_NAME
    hook_dir.mkdir(parents=True)
    (hook_dir / "door.json").write_text(
        json.dumps({"label": "queue", "value": "3", "expires_at": _utc_iso(now + 60)}),
        encoding="utf-8",
    )

    at_calls: list[tuple[str, int]] = []
    real_at = telemetry_mod._read_bounded_regular_file_at

    def spy_at(name: str, *, dir_fd: int, max_bytes: int) -> bytes | None:
        at_calls.append((name, dir_fd))
        return real_at(name, dir_fd=dir_fd, max_bytes=max_bytes)

    def fail_path_fallback(*_args, **_kwargs):
        raise AssertionError("path fallback should not run when _SUPPORTS_DIR_FD is True")

    monkeypatch.setattr(telemetry_mod, "_read_bounded_regular_file_at", spy_at)
    monkeypatch.setattr(telemetry_mod, "_list_status_hook_candidates", fail_path_fallback)

    entries = read_status_hooks(tmp_path, now=now, dir_name=SERVER_STATUS_HOOK_DIR_NAME)
    assert len(entries) == 1
    assert entries[0].value == "3"
    assert len(at_calls) == 1
    assert at_calls[0][0] == "door.json"
    assert isinstance(at_calls[0][1], int)
