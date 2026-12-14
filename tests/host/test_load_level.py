"""Load classifier scenarios from the host-local scheduling contract."""

from pathlib import Path

import pytest

from omnigent.host.load_level import FACTORY_LINES, LevelState, LoadLines, load_equiv
from omnigent.util.atomic_json import atomic_write_json


def _buckets(
    state: LevelState,
    loads: list[float | None],
    *,
    start: int = 0,
    memory: float = 50,
    pressure: str | None = None,
) -> list[tuple[str, str | None]]:
    results = []
    for index, load in enumerate(loads, start):
        if load is not None:
            state.add_sample(index * 60 + 1, load, memory, pressure)
        results.append(state.step((index + 1) * 60, FACTORY_LINES))
    return results


@pytest.mark.parametrize(
    ("loads", "memory", "expected"),
    [
        ([4.2, 4.5, 4.1], 50, ("heavy_hold", "load")),
        ([3.0, 6.0, 3.1], 50, ("normal", None)),
        ([0.5] * 3, 92, ("heavy_hold", "memory")),
        ([0.5] * 3, 50, ("spare", None)),
        ([4.2, None, 4.3, 4.4], 50, ("normal", None)),
    ],
)
def test_completed_minute_flags(
    loads: list[float | None], memory: float, expected: tuple[str, str | None]
) -> None:
    assert _buckets(LevelState(), loads, memory=memory)[-1] == expected


@pytest.mark.parametrize(
    ("pressure", "expected"),
    [
        ("warn", ("heavy_hold", "memory")),
        ("critical", ("new_session_hold", "memory")),
        ("none", ("spare", None)),
        ("unknown", ("spare", None)),
    ],
)
def test_memory_pressure_minutes_raise_the_level(
    pressure: str, expected: tuple[str, str | None]
) -> None:
    """Live pressure holds a host at low load and memory %; unknown never escalates."""
    state = LevelState()
    assert _buckets(state, [0.5] * 3, memory=60, pressure=pressure)[-1] == expected
    if expected[0] != "spare":
        assert state.decision_pressure == pressure
        assert _buckets(state, [0.5] * 3, start=3, memory=60, pressure="none")[-1] == (
            "spare",
            None,
        )


def test_minute_pressure_grade_needs_half_of_the_samples() -> None:
    state = LevelState()
    for minute in range(3):
        state.add_sample(minute * 60 + 1, 0.5, 50, "warn")
        state.add_sample(minute * 60 + 20, 0.5, 50, "none")
        state.add_sample(minute * 60 + 40, 0.5, 50, "none")
    assert state.step(180, FACTORY_LINES) == ("spare", None)


def test_constant_overload_and_clear_across_bands() -> None:
    state = LevelState()
    assert _buckets(state, [6] * 6)[2:] == [("new_session_hold", "load")] * 4
    assert _buckets(state, [4.5, 3, 0.5], start=6)[-1] == ("heavy_hold", "load")
    assert _buckets(state, [3], start=9)[-1] == ("normal", None)


def test_bucket_mean_and_no_partial_bucket_changes() -> None:
    state = LevelState()
    for minute in range(3):
        state.add_sample(minute * 60 + 1, 6, 50)
        state.add_sample(minute * 60 + 30, 2, 50)
        assert state.step(minute * 60 + 59, FACTORY_LINES) == ("normal", None)
    assert state.step(180, FACTORY_LINES) == ("heavy_hold", "load")


def test_sensor_failure_resets_flags_and_requires_new_run() -> None:
    state = LevelState()
    _buckets(state, [4.2] * 3)
    assert state.step(321, FACTORY_LINES) == ("unknown", None)
    assert _buckets(state, [4.2] * 2, start=6)[-1] == ("normal", None)
    assert _buckets(state, [4.2], start=8)[-1] == ("heavy_hold", "load")


def test_invalid_readings_do_not_keep_a_hold_alive() -> None:
    state = LevelState()
    _buckets(state, [6] * 3)
    state.add_sample(400, float("nan"), 50)
    state.add_sample(400, 6, float("nan"))
    assert state.step(400, FACTORY_LINES) == ("unknown", None)


def test_resuming_after_a_stall_resets_old_hold() -> None:
    state = LevelState()
    _buckets(state, [6] * 3)
    state.add_sample(400, 6, 50)
    assert state.step(400, FACTORY_LINES) == ("normal", None)


def test_windows_equivalent_and_missing_inputs() -> None:
    assert load_equiv(2, 50, 24, windows=True) == 14
    assert load_equiv(2, None, None, windows=False) == 2
    assert load_equiv(None, 50, 24, windows=True) is None
    assert load_equiv(2, None, 24, windows=True) is None
    assert load_equiv(2, 50, None, windows=True) is None


@pytest.mark.parametrize("values", [(5, 4, 90), (0, 5, 90), (4, 65, 90), (4, 5, float("nan"))])
def test_invalid_lines_rejected(values: tuple[float, float, float]) -> None:
    with pytest.raises(ValueError):
        LoadLines(*values)


def test_atomic_json_replaces_and_refuses_symlink(tmp_path: Path) -> None:
    path = tmp_path / "run" / "load.json"
    atomic_write_json(path, {"old": 1})
    atomic_write_json(path, {"new": 2})
    assert path.read_text() == '{"new": 2}'
    link = tmp_path / "link.json"
    link.symlink_to(path)
    with pytest.raises(OSError, match="symlinked"):
        atomic_write_json(link, {"bad": 3})
    assert path.read_text() == '{"new": 2}'
    assert not list(path.parent.glob("*.tmp"))


def test_cpu_level_state_warmup_saturation_deadband_and_staleness() -> None:
    """Windows CPU classifier warms up, enters holds without flapping, and fails open."""
    from omnigent.host.load_level import FACTORY_CPU_LINES, CpuLevelState, CpuLoadLines

    state = CpuLevelState()
    # Warmup (< 10 s covered) -> unknown even at 99 % CPU.
    assert state.step(
        10.0,
        cpu_pct_60s=99.0,
        covered_s=8.0,
        mem_pct=50.0,
        reading_at=10.0,
        lines=FACTORY_CPU_LINES,
    ) == ("unknown", None)

    # Idle -> spare.
    assert state.step(
        20.0,
        cpu_pct_60s=20.0,
        covered_s=20.0,
        mem_pct=50.0,
        reading_at=20.0,
        lines=FACTORY_CPU_LINES,
    ) == ("spare", None)

    # Rising into normal (clears spare at >= 65 %).
    assert state.step(
        40.0,
        cpu_pct_60s=62.0,
        covered_s=40.0,
        mem_pct=50.0,
        reading_at=40.0,
        lines=FACTORY_CPU_LINES,
    ) == ("spare", None)
    assert state.step(
        45.0,
        cpu_pct_60s=66.0,
        covered_s=45.0,
        mem_pct=50.0,
        reading_at=45.0,
        lines=FACTORY_CPU_LINES,
    ) == ("normal", None)

    # Saturation -> heavy_hold at >= 85 %, holds across deadband 81-84 %.
    assert state.step(
        50.0,
        cpu_pct_60s=86.0,
        covered_s=50.0,
        mem_pct=50.0,
        reading_at=50.0,
        lines=FACTORY_CPU_LINES,
    ) == ("heavy_hold", "cpu")
    assert state.decision_reading == (86.0, 50.0)
    assert state.step(
        55.0,
        cpu_pct_60s=82.0,
        covered_s=55.0,
        mem_pct=50.0,
        reading_at=55.0,
        lines=FACTORY_CPU_LINES,
    ) == ("heavy_hold", "cpu")

    # Above 95 % -> new_session_hold; step-down clears decision_reading.
    assert state.step(
        60.0,
        cpu_pct_60s=96.0,
        covered_s=60.0,
        mem_pct=50.0,
        reading_at=60.0,
        lines=FACTORY_CPU_LINES,
    ) == ("new_session_hold", "cpu")
    assert state.decision_reading == (96.0, 50.0)
    assert state.step(
        70.0,
        cpu_pct_60s=88.0,
        covered_s=60.0,
        mem_pct=50.0,
        reading_at=70.0,
        lines=FACTORY_CPU_LINES,
    ) == ("heavy_hold", "cpu")
    assert state.decision_reading is None

    # Drops below 80 % -> clears to normal with deciding reading.
    assert state.step(
        80.0,
        cpu_pct_60s=78.0,
        covered_s=60.0,
        mem_pct=50.0,
        reading_at=80.0,
        lines=FACTORY_CPU_LINES,
    ) == ("normal", None)
    assert state.decision_reading == (78.0, 50.0)

    # Memory breach -> heavy_hold with reason="memory".
    assert state.step(
        90.0,
        cpu_pct_60s=20.0,
        covered_s=60.0,
        mem_pct=92.0,
        reading_at=90.0,
        lines=FACTORY_CPU_LINES,
    ) == ("heavy_hold", "memory")

    # Commit-charge pressure holds through low CPU and memory %, then clears.
    pressure_state = CpuLevelState()
    readings = [("warn", ("heavy_hold", "memory")), ("critical", ("new_session_hold", "memory"))]
    for offset, (grade, expected) in enumerate(readings):
        assert (
            pressure_state.step(
                100.0 + offset,
                cpu_pct_60s=20.0,
                covered_s=60.0,
                mem_pct=50.0,
                reading_at=100.0 + offset,
                lines=FACTORY_CPU_LINES,
                pressure=grade,
            )
            == expected
        )
        assert pressure_state.decision_pressure == grade
    assert pressure_state.step(
        110.0,
        cpu_pct_60s=20.0,
        covered_s=60.0,
        mem_pct=50.0,
        reading_at=110.0,
        lines=FACTORY_CPU_LINES,
        pressure="none",
    ) == ("spare", None)

    # Stale reading (> 180 s) -> fail-open unknown.
    assert state.step(
        300.0,
        cpu_pct_60s=98.0,
        covered_s=60.0,
        mem_pct=95.0,
        reading_at=90.0,
        lines=FACTORY_CPU_LINES,
    ) == ("unknown", None)

    with pytest.raises(ValueError):
        CpuLoadLines(heavy=95.0, new_session=85.0, mem_pct=90.0)
    with pytest.raises(ValueError):
        CpuLoadLines(heavy=85.0, new_session=101.0, mem_pct=90.0)


def test_read_local_load_schema_v2_and_v1_fallback(tmp_path: Path) -> None:
    """read_local_load parses schema v2 (cpu_pct, since, gpu, user_idle_s) and v1 fallback."""
    from omnigent.host.load_level import read_local_load, utc_iso

    now = 1_800_000_000.0
    path = tmp_path / "run" / "host-load.json"
    v2 = {
        "schema_version": 2,
        "schema": 2,
        "host_id": "host_win",
        "sampled_at": utc_iso(now),
        "reading_at": utc_iso(now),
        "cpu_count": 24,
        "cpu_pct": {"10s": 94.5, "60s": 89.2},
        "mem_pct": 55.0,
        "load1": None,
        "load_equiv": None,
        "estimate": False,
        "load_per_core": None,
        "level_basis": "cpu",
        "level": "heavy_hold",
        "reason": "cpu",
        "since": utc_iso(now - 20),
        "lines": {"heavy": 4.0, "new_session": 5.0},
        "cpu_lines": {"heavy": 85.0, "new_session": 95.0},
        "lines_synced_at": None,
        "gpu": {"util_pct": 12.0, "vram_used_mb": 3400.0, "vram_total_mb": 24564.0},
        "user_idle_s": 42.5,
        "memory_pressure": {
            "grade": "warn",
            "source": "windows_commit",
            "reading_at": utc_iso(now),
            "macos_level": None,
            "psi_some_avg60": None,
            "psi_full_avg60": None,
            "commit_pct": 91.5,
            "swapout_per_s": None,
            "swap_used_pct": None,
        },
        "path": str(path),
    }
    atomic_write_json(path, v2)
    decoded, fresh = read_local_load(path, now=now + 3)
    assert fresh is True
    assert decoded["schema_version"] == 2
    assert decoded["cpu_pct"] == {"10s": 94.5, "60s": 89.2}
    assert decoded["level"] == "heavy_hold"
    assert decoded["reason"] == "cpu"
    assert decoded["since"] == utc_iso(now - 20)
    assert decoded["gpu"]["util_pct"] == 12.0
    assert decoded["user_idle_s"] == 42.5
    assert decoded["memory_pressure"]["grade"] == "warn"
    assert decoded["memory_pressure"]["commit_pct"] == 91.5

    # A v2 file without the optional object (older writer) reads as unknown pressure.
    atomic_write_json(path, {key: value for key, value in v2.items() if key != "memory_pressure"})
    decoded_old, fresh_old = read_local_load(path, now=now + 3)
    assert fresh_old is True
    assert decoded_old["memory_pressure"]["grade"] == "unknown"

    # A malformed object fails open like any other invalid field.
    atomic_write_json(path, v2 | {"memory_pressure": {"grade": "high"}})
    assert read_local_load(path, now=now + 3)[1] is False

    # Schema v1 file written by an older daemon still reads cleanly.
    v1 = {
        "schema": 1,
        "host_id": "host_old",
        "sampled_at": utc_iso(now),
        "reading_at": utc_iso(now),
        "cpu_count": 12,
        "load1": 2.4,
        "load_equiv": 2.4,
        "estimate": False,
        "load_per_core": 0.2,
        "mem_pct": 40.0,
        "level": "spare",
        "reason": None,
        "lines": {"heavy": 4.0, "new_session": 5.0},
        "lines_synced_at": None,
        "path": str(path),
    }
    atomic_write_json(path, v1)
    decoded_v1, fresh_v1 = read_local_load(path, now=now + 5)
    assert fresh_v1 is True
    assert decoded_v1["level"] == "spare"
    assert decoded_v1["cpu_pct"] == {"10s": None, "60s": None}
    assert decoded_v1["level_basis"] == "load"
    assert decoded_v1["gpu"] is None
    assert decoded_v1["user_idle_s"] is None
    assert decoded_v1["memory_pressure"]["grade"] == "unknown"


def test_atomic_write_json_does_not_retry_permission_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fix 8: shared atomic_write_json stays byte-identical (no PermissionError retry)."""
    import sys
    import time

    from omnigent.util import atomic_json

    calls = 0

    def deny_replace(_src: object, _dst: object) -> None:
        nonlocal calls
        calls += 1
        raise PermissionError("locked by reader")

    # Force win32 branch so POSIX runners also fail on the old 4-attempt retry (base=4, head=1).
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(time, "sleep", lambda _s: None)
    monkeypatch.setattr(atomic_json.os, "replace", deny_replace)
    with pytest.raises(PermissionError):
        atomic_write_json(tmp_path / "lock.json", {"pid": 1})
    assert calls == 1
