"""Grading of live memory-pressure signals and the load-file payload."""

from __future__ import annotations

import pytest

from omnigent.host import memory_pressure as pressure_mod
from omnigent.host.memory_pressure import (
    SwapRate,
    grade_commit,
    grade_macos_level,
    grade_psi,
    memory_pressure_dict,
    parse_psi_memory,
    read_memory_pressure,
    unknown_memory_pressure_dict,
    valid_memory_pressure_dict,
)


@pytest.mark.parametrize(
    ("level", "grade"),
    [(1, "none"), (2, "warn"), (4, "critical"), (None, "unknown"), (3, "unknown")],
)
def test_macos_kernel_level_grades(level: int | None, grade: str) -> None:
    assert grade_macos_level(level) == grade


def test_psi_parse_and_grade() -> None:
    text = (
        "some avg10=30.00 avg60=12.50 avg300=3.00 total=123\n"
        "full avg10=9.00 avg60=4.00 avg300=1.00 total=45\n"
    )
    assert parse_psi_memory(text) == (12.5, 4.0)
    assert grade_psi(12.5, 4.0) == "warn"
    assert grade_psi(30.0, 10.0) == "critical"
    assert grade_psi(9.9, 0.0) == "none"
    assert grade_psi(None, None) == "unknown"
    assert parse_psi_memory("garbage\n") == (None, None)


def test_commit_grade_holds_until_clear_line() -> None:
    assert grade_commit(89.0, None) == "none"
    assert grade_commit(90.0, "none") == "warn"
    assert grade_commit(88.5, "warn") == "warn"
    assert grade_commit(87.9, "warn") == "none"
    assert grade_commit(97.0, "warn") == "critical"
    assert grade_commit(92.0, "critical") == "warn"
    assert grade_commit(None, "warn") == "unknown"


def test_swap_used_alone_never_grades_pressure(monkeypatch: pytest.MonkeyPatch) -> None:
    """A host with most swap used and a normal kernel level reads ``none``."""
    monkeypatch.setattr(pressure_mod.sys, "platform", "darwin")
    monkeypatch.setattr(pressure_mod, "_read_macos_pressure_level", lambda: 1)
    reading = read_memory_pressure()
    payload = memory_pressure_dict(
        reading, reading_at="2026-01-01T00:00:00+00:00", swapout_per_s=0.0, swap_used_pct=83.0
    )
    assert payload["grade"] == "none"
    assert payload["source"] == "macos_kernel"
    assert payload["swap_used_pct"] == 83.0
    assert valid_memory_pressure_dict(payload)


def test_windows_grades_the_unrounded_commit_ratio(monkeypatch: pytest.MonkeyPatch) -> None:
    """Exercise K32GetPerformanceInfo end to end: unrounded threshold grading and failure."""
    import ctypes
    from types import SimpleNamespace

    monkeypatch.setattr(pressure_mod.sys, "platform", "win32")
    state = {"total": 0, "limit": 0, "ok": 1}

    def fake_get_perf(info_ptr: object, cb: int) -> int:
        if not state["ok"]:
            return 0
        info = ctypes.cast(info_ptr, ctypes.POINTER(pressure_mod._PerformanceInformation)).contents
        assert cb == ctypes.sizeof(pressure_mod._PerformanceInformation)
        assert info.cb == cb
        info.CommitTotal = state["total"]
        info.CommitLimit = state["limit"]
        return 1

    fake_windll = SimpleNamespace(kernel32=SimpleNamespace(K32GetPerformanceInfo=fake_get_perf))
    monkeypatch.setattr(pressure_mod.ctypes, "windll", fake_windll, raising=False)

    # 969991 / 1000000 = 96.9991 %: rounds to 97.00 for display, must still grade warn.
    state.update(total=969_991, limit=1_000_000, ok=1)
    reading = read_memory_pressure("warn")
    assert (reading.grade, reading.commit_pct) == ("warn", 97.0)

    # 879991 / 1000000 = 87.9991 %: below 88 % clear line despite rounding to 88.00.
    state.update(total=879_991, limit=1_000_000, ok=1)
    cleared = read_memory_pressure("warn")
    assert (cleared.grade, cleared.commit_pct) == ("none", 88.0)

    # Zero limit or API failure returns unknown without raising.
    state.update(total=100, limit=0, ok=1)
    assert read_memory_pressure("warn").grade == "unknown"
    state.update(total=100, limit=100, ok=0)
    assert read_memory_pressure("warn").grade == "unknown"


def test_linux_without_psi_is_unknown(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    monkeypatch.setattr(pressure_mod.sys, "platform", "linux")
    monkeypatch.setattr(pressure_mod, "PSI_MEMORY_PATH", tmp_path / "absent")
    assert read_memory_pressure().grade == "unknown"


def test_swap_rate_uses_the_last_minute_and_resets_on_counter_drop() -> None:
    rate = SwapRate()
    assert rate.due(0.0)
    rate.record(0.0, 1_000, 50.0)
    assert rate.per_second() is None
    assert not rate.due(5.0)
    rate.record(10.0, 11_000, 50.0)
    assert rate.per_second() == 1000.0
    rate.record(20.0, 500, 50.0)  # counter reset after reboot
    assert rate.per_second() is None


def test_payload_validation() -> None:
    assert valid_memory_pressure_dict(unknown_memory_pressure_dict())
    assert not valid_memory_pressure_dict({"grade": "high"})
    bad = unknown_memory_pressure_dict() | {"commit_pct": -1}
    assert not valid_memory_pressure_dict(bad)
    assert not valid_memory_pressure_dict(unknown_memory_pressure_dict() | {"source": "other"})
