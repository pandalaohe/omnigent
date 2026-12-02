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
    """GPU readings average over the 10 s rolling window and clear once stale."""
    sampler = HostTelemetrySampler()
    sampler.record_gpu_sample(100.0, GpuSnapshot(20.0, 2000.0, 24564.0))
    sampler.record_gpu_sample(105.0, GpuSnapshot(60.0, 4000.0, 24564.0))
    snap = sampler.snapshot(now_mono=105.0)
    assert snap.gpu == GpuSnapshot(util_pct=40.0, vram_used_mb=3000.0, vram_total_mb=24564.0)
    # Past 15 s freshness limit -> clears cleanly to None.
    assert sampler.snapshot(now_mono=121.0).gpu is None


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


def test_user_idle_windows_interactive_wraparound_and_session0(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Windows returns wraparound-safe seconds in interactive sessions and None in Session 0."""
    monkeypatch.setattr(telemetry_mod.sys, "platform", "win32")
    # 32-bit wraparound: dwTime = 0xFFFF_F000, tick = 0x0000_1000 => delta = 0x2000 ms = 8.192 s.
    monkeypatch.setattr(
        telemetry_mod,
        "_windows_idle_raw",
        lambda: (1, True, 0xFFFFF000, 0x00001000),
    )
    assert read_user_idle_seconds() == pytest.approx(8.2)

    # Session 0 must return None, never bogus uptime.
    monkeypatch.setattr(telemetry_mod, "_windows_idle_raw", lambda: (0, False, 0, 500_000))
    assert read_user_idle_seconds() is None

    # Non-visible window station returns None.
    monkeypatch.setattr(telemetry_mod, "_windows_idle_raw", lambda: (1, False, 1000, 5000))
    assert read_user_idle_seconds() is None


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

    # Cap at 16 files.
    for idx in range(20):
        (hook_dir / f"w{idx:02d}.json").write_text(
            json.dumps(
                {
                    "label": f"L{idx}",
                    "value": f"V{idx}",
                    "expires_at": _utc_iso(now + 120),
                }
            ),
            encoding="utf-8",
        )
    capped = read_status_hooks(tmp_path, now=now)
    assert len(capped) == 16
