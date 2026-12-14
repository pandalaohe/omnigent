"""Live whole-machine memory-pressure readings and their load-file payload.

Each OS contributes one live signal graded ``none`` / ``warn`` / ``critical``:
macOS ``kern.memorystatus_vm_pressure_level``, Linux PSI ``/proc/pressure/memory``
and Windows commit charge. Swap used is reported for context only and never
grades pressure: swap stays allocated long after the pressure that filled it.
"""

from __future__ import annotations

import ctypes
import logging
import math
import sys
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

_logger = logging.getLogger(__name__)

PressureGrade = Literal["none", "warn", "critical", "unknown"]
PRESSURE_GRADES: frozenset[str] = frozenset({"none", "warn", "critical", "unknown"})
PRESSURE_SOURCES: frozenset[str] = frozenset({"macos_kernel", "linux_psi", "windows_commit"})
ELEVATED_GRADES: frozenset[str] = frozenset({"warn", "critical"})

MACOS_WARN_LEVEL = 2
MACOS_CRITICAL_LEVEL = 4
PSI_SOME_WARN_PCT = 10.0
PSI_FULL_CRITICAL_PCT = 10.0
COMMIT_WARN_PCT = 90.0
COMMIT_CRITICAL_PCT = 97.0
COMMIT_CLEAR_PCT = 88.0

PSI_MEMORY_PATH = Path("/proc/pressure/memory")
_SWAP_SAMPLE_INTERVAL_S = 10.0
_SWAP_RATE_WINDOW_S = 60.0


@dataclass(frozen=True)
class MemoryPressureReading:
    """One graded pressure reading plus the raw signal behind it."""

    grade: PressureGrade
    source: str | None
    macos_level: int | None = None
    psi_some_avg60: float | None = None
    psi_full_avg60: float | None = None
    commit_pct: float | None = None


UNKNOWN_READING = MemoryPressureReading(grade="unknown", source=None)


def grade_macos_level(level: int | None) -> PressureGrade:
    """Map the kernel's 1 / 2 / 4 pressure level to a grade."""
    if level == MACOS_CRITICAL_LEVEL:
        return "critical"
    if level == MACOS_WARN_LEVEL:
        return "warn"
    if level == 1:
        return "none"
    return "unknown"


def grade_psi(some_avg60: float | None, full_avg60: float | None) -> PressureGrade:
    """Grade Linux PSI 60 s averages (percent of time tasks stalled on memory)."""
    if some_avg60 is None or full_avg60 is None:
        return "unknown"
    if full_avg60 >= PSI_FULL_CRITICAL_PCT:
        return "critical"
    if some_avg60 >= PSI_SOME_WARN_PCT:
        return "warn"
    return "none"


def grade_commit(commit_pct: float | None, previous: str | None) -> PressureGrade:
    """Grade Windows commit charge; an elevated grade holds until below the clear line."""
    if commit_pct is None or not math.isfinite(commit_pct):
        return "unknown"
    if commit_pct >= COMMIT_CRITICAL_PCT:
        return "critical"
    if commit_pct >= COMMIT_WARN_PCT:
        return "warn"
    if previous in ELEVATED_GRADES and commit_pct >= COMMIT_CLEAR_PCT:
        return "warn"
    return "none"


def parse_psi_memory(text: str) -> tuple[float | None, float | None]:
    """Return ``(some avg60, full avg60)`` from ``/proc/pressure/memory`` text."""
    values: dict[str, float] = {}
    for line in text.splitlines():
        parts = line.split()
        if not parts or parts[0] not in {"some", "full"}:
            continue
        for field in parts[1:]:
            key, _, raw = field.partition("=")
            if key != "avg60":
                continue
            try:
                value = float(raw)
            except ValueError:
                break
            if math.isfinite(value) and value >= 0.0:
                values[parts[0]] = value
            break
    return values.get("some"), values.get("full")


_libc: Any = None
_libc_failed = False


def _read_macos_pressure_level() -> int | None:
    global _libc, _libc_failed
    if _libc_failed:
        return None
    try:
        if _libc is None:
            _libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
            _libc.sysctlbyname.argtypes = [
                ctypes.c_char_p,
                ctypes.c_void_p,
                ctypes.POINTER(ctypes.c_size_t),
                ctypes.c_void_p,
                ctypes.c_size_t,
            ]
            _libc.sysctlbyname.restype = ctypes.c_int
        value = ctypes.c_int32(0)
        size = ctypes.c_size_t(ctypes.sizeof(value))
        rc = _libc.sysctlbyname(
            b"kern.memorystatus_vm_pressure_level",
            ctypes.byref(value),
            ctypes.byref(size),
            None,
            0,
        )
    except Exception:
        _logger.debug("macOS memory pressure level unavailable", exc_info=True)
        _libc_failed = True
        return None
    return int(value.value) if rc == 0 else None


class _PerformanceInformation(ctypes.Structure):
    _fields_ = [
        ("cb", ctypes.c_uint32),
        ("CommitTotal", ctypes.c_size_t),
        ("CommitLimit", ctypes.c_size_t),
        ("CommitPeak", ctypes.c_size_t),
        ("PhysicalTotal", ctypes.c_size_t),
        ("PhysicalAvailable", ctypes.c_size_t),
        ("SystemCache", ctypes.c_size_t),
        ("KernelTotal", ctypes.c_size_t),
        ("KernelPaged", ctypes.c_size_t),
        ("KernelNonpaged", ctypes.c_size_t),
        ("PageSize", ctypes.c_size_t),
        ("HandleCount", ctypes.c_uint32),
        ("ProcessCount", ctypes.c_uint32),
        ("ThreadCount", ctypes.c_uint32),
    ]


def _read_windows_commit_pct() -> float | None:
    windll = getattr(ctypes, "windll", None)
    if windll is None:
        return None
    try:
        info = _PerformanceInformation()
        info.cb = ctypes.sizeof(info)
        if not windll.kernel32.K32GetPerformanceInfo(ctypes.byref(info), info.cb):
            return None
    except Exception:
        _logger.debug("Windows commit charge unavailable", exc_info=True)
        return None
    if info.CommitLimit <= 0:
        return None
    return info.CommitTotal / info.CommitLimit * 100.0


def read_memory_pressure(previous_grade: str | None = None) -> MemoryPressureReading:
    """Read this machine's live pressure signal; failures and other OSes are ``unknown``.

    :param previous_grade: Last known (not ``unknown``) grade, for Windows hysteresis.
    """
    if sys.platform == "darwin":
        level = _read_macos_pressure_level()
        return MemoryPressureReading(
            grade=grade_macos_level(level), source="macos_kernel", macos_level=level
        )
    if sys.platform.startswith("linux"):
        try:
            some, full = parse_psi_memory(PSI_MEMORY_PATH.read_text(encoding="ascii"))
        except (OSError, UnicodeDecodeError):
            return UNKNOWN_READING
        return MemoryPressureReading(
            grade=grade_psi(some, full),
            source="linux_psi",
            psi_some_avg60=some,
            psi_full_avg60=full,
        )
    if sys.platform == "win32":
        commit = _read_windows_commit_pct()
        return MemoryPressureReading(
            grade=grade_commit(commit, previous_grade),
            source="windows_commit",
            commit_pct=round(commit, 2) if commit is not None else None,
        )
    return UNKNOWN_READING


class SwapRate:
    """Swap-out bytes/s over the last minute from cumulative counters, sampled every 10 s."""

    def __init__(self) -> None:
        self._samples: deque[tuple[float, int]] = deque(maxlen=8)
        self.swap_used_pct: float | None = None

    def due(self, now_mono: float) -> bool:
        return not self._samples or now_mono - self._samples[-1][0] >= _SWAP_SAMPLE_INTERVAL_S

    def record(self, now_mono: float, swapped_out: int | None, used_pct: float | None) -> None:
        self.swap_used_pct = used_pct
        if swapped_out is None or swapped_out < 0:
            self._samples.clear()
            return
        if self._samples and swapped_out < self._samples[-1][1]:
            self._samples.clear()
        self._samples.append((now_mono, swapped_out))
        while self._samples and now_mono - self._samples[0][0] > _SWAP_RATE_WINDOW_S + 5.0:
            self._samples.popleft()

    def per_second(self) -> float | None:
        if len(self._samples) < 2:
            return None
        (start, first), (end, last) = self._samples[0], self._samples[-1]
        if end - start <= 0.0:
            return None
        return round((last - first) / (end - start), 1)


def memory_pressure_dict(
    reading: MemoryPressureReading | None,
    *,
    reading_at: str | None,
    swapout_per_s: float | None,
    swap_used_pct: float | None,
) -> dict[str, Any]:
    """Build the ``memory_pressure`` object written to ``host-load.json``."""
    current = reading or UNKNOWN_READING
    return {
        "grade": current.grade,
        "source": current.source,
        "reading_at": reading_at if reading is not None else None,
        "macos_level": current.macos_level,
        "psi_some_avg60": current.psi_some_avg60,
        "psi_full_avg60": current.psi_full_avg60,
        "commit_pct": current.commit_pct,
        "swapout_per_s": swapout_per_s,
        "swap_used_pct": swap_used_pct,
    }


def unknown_memory_pressure_dict() -> dict[str, Any]:
    """Fail-open ``memory_pressure`` object for missing, stale or older load files."""
    return memory_pressure_dict(None, reading_at=None, swapout_per_s=None, swap_used_pct=None)


def _nonneg_or_none(value: object) -> bool:
    return value is None or (
        not isinstance(value, bool)
        and isinstance(value, (int, float))
        and math.isfinite(value)
        and value >= 0
    )


def valid_memory_pressure_dict(raw: object) -> bool:
    """Return True when *raw* is a well-formed ``memory_pressure`` object."""
    if not isinstance(raw, dict):
        return False
    if raw.get("grade") not in PRESSURE_GRADES:
        return False
    source = raw.get("source")
    if source is not None and source not in PRESSURE_SOURCES:
        return False
    if raw.get("reading_at") is not None and not isinstance(raw.get("reading_at"), str):
        return False
    level = raw.get("macos_level")
    if level is not None and (isinstance(level, bool) or not isinstance(level, int)):
        return False
    return all(
        _nonneg_or_none(raw.get(key))
        for key in (
            "psi_some_avg60",
            "psi_full_avg60",
            "commit_pct",
            "swapout_per_s",
            "swap_used_pct",
        )
    )
