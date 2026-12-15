"""Whole-machine 1 Hz host telemetry, optional GPU/idle probes, and status hooks.

The host daemon runs :class:`HostTelemetrySampler` independently of the server
tunnel so ``<data dir>/run/host-load.json`` stays fresh for host-local readers
and feeds snapshots without repeating per-process tree walks at 1 Hz.

Generic status hooks live in ``<data dir>/run/host-status.d/<writer>.json``.
The host never creates or cleans that directory; each writer must create it and
manage its own file. Valid unexpired entries are relayed verbatim.
"""

from __future__ import annotations

import ctypes
import errno
import json
import logging
import math
import os
import re
import stat
import struct
import subprocess
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Annotated, Any, Literal, Self

import psutil
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    ValidatorFunctionWrapHandler,
    field_validator,
    model_validator,
)

from omnigent.host.load_level import MAX_READING_AGE_S
from omnigent.host.memory_pressure import (
    MemoryPressureReading,
    SwapRate,
    read_memory_pressure,
)
from omnigent.host.presence import LIVE_PLAY_MAX_TTL_S
from omnigent.host.windows_idle import read_windows_input_idle as _read_windows_input_idle

_logger = logging.getLogger(__name__)

_CPU_WINDOW_SHORT_S = 10.0
_CPU_WINDOW_LONG_S = 60.0
_CPU_WINDOW_MAX_S = 120.0
_CPU_PRUNE_AGE_S = 120.5

_GPU_WINDOW_S = 12.5
# Keep the latest GPU sample fresh across the 15 s idle poll interval plus
# probe timeout and scheduling jitter; stale after ~2 missed idle polls.
_GPU_MAX_AGE_S = 35.0
_GPU_QUERY_ARGS = (
    "--query-gpu=utilization.gpu,memory.used,memory.total",
    "--format=csv,noheader,nounits",
)

STATUS_HOOK_DIR_NAME = "host-status.d"
SERVER_STATUS_HOOK_DIR_NAME = "server-status.d"
STATUS_HOOK_MAX_FILES = 16
STATUS_HOOK_MAX_BYTES = 4096
STATUS_HOOK_MAX_LABEL_LEN = 64
STATUS_HOOK_MAX_VALUE_LEN = 64
STATUS_HOOK_MAX_REASON_LEN = 160
_WRITER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")


@dataclass(frozen=True)
class GpuSnapshot:
    """10 s rolling NVIDIA GPU utilization and VRAM summary."""

    util_pct: float
    vram_used_mb: float
    vram_total_mb: float


type _Label = Annotated[str, Field(min_length=1, max_length=64, pattern=r"^[^\x00-\x1f\x7f]+$")]
type _Detail = Annotated[str, Field(min_length=1, max_length=160, pattern=r"^[^\x00-\x1f\x7f]+$")]
type _Localized[T] = T | Annotated[dict[Literal["en", "zh-CN"], T], Field(min_length=1)]


class _StatusMetric(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", str_strip_whitespace=True)

    label: _Localized[_Label]
    value: int | float = Field(allow_inf_nan=False, ge=0, le=2**53 - 1)
    unit: Literal["count", "%", "s", "B", "B/s", "MiB", "GiB"]


type _Count = Annotated[int, Field(ge=0, le=2**53 - 1)]


class _SlotKind(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", str_strip_whitespace=True)

    id: str = Field(pattern=r"^[a-z0-9-]{1,32}$")
    label: _Localized[_Label] | None = None
    running: _Count
    queued: _Count | None = None


class _WorkSlots(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", str_strip_whitespace=True)

    schema_version: int = Field(alias="schema", ge=1, le=1)
    base: _Count
    running: _Count
    queued: _Count
    kinds: list[_SlotKind] = Field(max_length=8)
    note: _Localized[_Detail] | None = None
    updated_at: str = Field(
        max_length=64,
        pattern=(
            r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
            r"(\.[0-9]+)?(Z|[+-]([01][0-9]|2[0-3]):[0-5][0-9])$"
        ),
    )

    @model_validator(mode="after")
    def check_report(self) -> Self:
        if _parse_aware_iso(self.updated_at)[1] is None:
            raise ValueError("Expected a timezone-aware update time")
        if len({kind.id for kind in self.kinds}) != len(self.kinds):
            raise ValueError("Duplicate work kind")
        if any(kind.label is None and kind.id not in {"test", "build"} for kind in self.kinds):
            raise ValueError("Custom work kinds require a label")
        return self


class _StatusPresentation(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", str_strip_whitespace=True)

    label: _Localized[_Label]
    state: Literal["ok", "warn", "alert"]
    metrics: list[_StatusMetric] = Field(max_length=8)
    detail: _Localized[_Detail] | None = None
    action: _Localized[_Detail] | None = None
    since: str | None = Field(default=None, max_length=64)
    slots: _WorkSlots | None = None

    @field_validator("slots", mode="wrap")
    @classmethod
    def optional_slots(
        cls, value: object, handler: ValidatorFunctionWrapHandler
    ) -> _WorkSlots | None:
        try:
            return handler(value)
        except ValidationError:
            return None


@dataclass(frozen=True)
class StatusHookEntry:
    """One validated, unexpired entry from ``<data dir>/run/host-status.d/<writer>.json``."""

    writer: str
    label: str
    value: str
    reason: str | None
    since: str | None
    expires_at: str
    presentation: dict[str, Any] | None = None


@dataclass(frozen=True)
class TelemetrySnapshot:
    """Point-in-time view of the 1 Hz whole-machine sampler."""

    cpu_pct_10s: float | None
    cpu_pct_60s: float | None
    cpu_sample_count: int
    cpu_covered_s: float
    mem_used: int
    mem_total: int
    mem_pct: float | None
    reading_at: float | None
    gpu: GpuSnapshot | None
    user_idle_s: float | None
    mem_sampled: bool = False
    memory_pressure: MemoryPressureReading | None = None
    pressure_reading_at: float | None = None
    swapout_per_s: float | None = None
    swap_used_pct: float | None = None


def fresh_memory_pressure(snap: object, now_wall: float) -> MemoryPressureReading | None:
    """Return the snapshot's pressure reading unless missing or older than the staleness bound."""
    reading = getattr(snap, "memory_pressure", None)
    at = getattr(snap, "pressure_reading_at", None)
    if not isinstance(reading, MemoryPressureReading) or not isinstance(at, (int, float)):
        return None
    if not 0.0 <= now_wall - at <= MAX_READING_AGE_S:
        return None
    return reading


def cpu_busy_total(times: object) -> tuple[float, float]:
    """Return ``(busy, total)`` CPU seconds from a ``psutil.cpu_times()`` tuple.

    Linux subtracts ``guest`` and ``guest_nice`` (already inside ``user``/``nice``).
    Windows subtracts ``interrupt`` and ``dpc`` (``psutil``'s ``system`` comes
    from ``GetSystemTimes()`` kernel minus idle, which already includes both).
    """
    if not isinstance(times, tuple):
        return 0.0, 0.0
    values = [float(value) for value in times if isinstance(value, (int, float))]
    total = sum(values)
    if sys.platform.startswith("linux"):
        for field_name in ("guest", "guest_nice"):
            total -= float(getattr(times, field_name, 0.0))
    elif sys.platform == "win32":
        for field_name in ("interrupt", "dpc"):
            total -= float(getattr(times, field_name, 0.0))
    idle = float(getattr(times, "idle", 0.0)) + float(getattr(times, "iowait", 0.0))
    return total - idle, total


class HostTelemetrySampler:
    """1 Hz whole-machine CPU/memory ring plus bounded GPU and user-idle state."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._prev_cpu: tuple[float, float] | None = None
        self._last_cpu_mono: float | None = None
        # Each item is ``(end_mono, cpu_pct, dt_s)``; weighted by interval overlap.
        self._cpu_samples: deque[tuple[float, float, float]] = deque(maxlen=240)
        self._reading_at: float | None = None
        self._mem_used = 0
        self._mem_total = 0
        self._mem_pct: float | None = None
        self._mem_sampled = False
        self._gpu_lock = threading.Lock()
        self._gpu_samples: deque[tuple[float, GpuSnapshot]] = deque(maxlen=4)
        self._user_idle_s: float | None = None
        self._pressure: MemoryPressureReading | None = None
        self._known_grade: str | None = None
        self._pressure_at: float | None = None
        self._swap_rate = SwapRate()

    def tick_1hz(self, now_mono: float, now_wall: float) -> None:
        """Record one whole-machine CPU delta and memory reading.

        Zero or negative monotonic intervals are skipped without disturbing the
        previous baseline; delayed ticks up to :data:`MAX_READING_AGE_S` record
        their real elapsed interval ``dt`` so rolling means stay duration-accurate;
        gaps longer than :data:`MAX_READING_AGE_S` or inconsistent counter
        deltas rebaseline cleanly instead of fabricating clamped readings.
        """
        with self._lock:
            if self._last_cpu_mono is not None and now_mono - self._last_cpu_mono <= 0.0:
                return
        cpu_reading: tuple[float, float] | None = None
        try:
            cpu_reading = cpu_busy_total(psutil.cpu_times())
        except Exception:
            _logger.debug("host telemetry could not read machine CPU", exc_info=True)
        mem_used = 0
        mem_total = 0
        mem_pct: float | None = None
        try:
            memory = psutil.virtual_memory()
            mem_total = int(memory.total)
            if mem_total <= 0:
                mem_used = 0
                mem_total = 0
                mem_pct = None
            else:
                mem_used = max(0, mem_total - int(memory.available))
                mem_pct = round(mem_used / mem_total * 100.0, 2)
        except Exception:
            _logger.debug("host telemetry could not read memory", exc_info=True)
            mem_used = 0
            mem_total = 0
            mem_pct = None
        previous_grade = self._known_grade
        pressure = read_memory_pressure(previous_grade)
        swap_due = sys.platform != "win32" and self._swap_rate.due(now_mono)
        swapped_out: int | None = None
        swap_pct: float | None = None
        if swap_due:
            # Windows swap counters are not swap-outs; commit charge carries its pressure.
            try:
                swap = psutil.swap_memory()
                swapped_out, swap_pct = int(swap.sout), float(swap.percent)
            except Exception:
                _logger.debug("host telemetry could not read swap", exc_info=True)

        with self._lock:
            if self._last_cpu_mono is not None and now_mono - self._last_cpu_mono <= 0.0:
                return
            self._pressure = pressure
            self._pressure_at = now_wall
            if pressure.grade != "unknown":
                # A failed probe must not reset hysteresis to a clear grade.
                self._known_grade = pressure.grade
            if swap_due:
                self._swap_rate.record(now_mono, swapped_out, swap_pct)
            if cpu_reading is not None:
                busy, total = cpu_reading
                prev_cpu = self._prev_cpu
                prev_mono = self._last_cpu_mono
                self._prev_cpu = (busy, total)
                self._last_cpu_mono = now_mono
                if prev_cpu is not None and prev_mono is not None:
                    dt = now_mono - prev_mono
                    if dt > MAX_READING_AGE_S:
                        # Suspend/resume or long stall past staleness: clear stale
                        # history and rebaseline rather than filling 60 s from one delta.
                        self._cpu_samples.clear()
                    else:
                        busy_delta = busy - prev_cpu[0]
                        total_delta = total - prev_cpu[1]
                        if (
                            dt > 0.0
                            and total_delta > 0.0
                            and -1e-6 <= busy_delta <= total_delta + 1e-6
                        ):
                            pct = max(0.0, min(100.0, busy_delta / total_delta * 100.0))
                            self._cpu_samples.append((now_mono, pct, dt))
                            self._reading_at = now_wall
            self._prune_cpu(now_mono)
            self._mem_sampled = True
            self._mem_used = mem_used
            self._mem_total = mem_total
            self._mem_pct = mem_pct

    def record_gpu_sample(
        self, now_mono: float, sample: GpuSnapshot | None, *, clear: bool = False
    ) -> None:
        """Append one GPU reading, or retain the latest reading across transient failures."""
        with self._gpu_lock:
            if clear:
                self._gpu_samples.clear()
                return
            if sample is not None:
                self._gpu_samples.append((now_mono, sample))
                cutoff = now_mono - _GPU_WINDOW_S
            else:
                # Transient probe failure: keep the latest good reading through _GPU_MAX_AGE_S.
                cutoff = now_mono - _GPU_MAX_AGE_S
            while self._gpu_samples and self._gpu_samples[0][0] < cutoff:
                self._gpu_samples.popleft()

    def cpu_window_mean(self, now_mono: float, window_s: float) -> float | None:
        """Return the duration-weighted CPU % mean over ``min(window_s, 120 s)``."""
        bounded = min(_CPU_WINDOW_MAX_S, max(1.0, window_s))
        with self._lock:
            self._prune_cpu(now_mono)
            mean, _ = self._window_mean(now_mono, bounded)
        return mean

    def refresh_user_idle(self) -> float | None:
        """Refresh and return seconds since last user keyboard/mouse input."""
        idle = read_user_idle_seconds()
        with self._lock:
            self._user_idle_s = idle
        return idle

    def snapshot(self, now_mono: float) -> TelemetrySnapshot:
        """Compute current rolling CPU means, memory, fresh GPU summary, and idle."""
        with self._lock:
            self._prune_cpu(now_mono)
            cpu_10s, _ = self._window_mean(now_mono, _CPU_WINDOW_SHORT_S)
            cpu_60s, covered_60s = self._window_mean(now_mono, _CPU_WINDOW_LONG_S)
            sample_count = len(self._cpu_samples)
            mem_used = self._mem_used
            mem_total = self._mem_total
            mem_pct = self._mem_pct
            reading_at = self._reading_at
            user_idle_s = self._user_idle_s
            mem_sampled = self._mem_sampled
            pressure = self._pressure
            pressure_at = self._pressure_at
            swapout_per_s = self._swap_rate.per_second()
            swap_used_pct = self._swap_rate.swap_used_pct
        gpu = self._gpu_summary(now_mono)
        return TelemetrySnapshot(
            cpu_pct_10s=cpu_10s,
            cpu_pct_60s=cpu_60s,
            cpu_sample_count=sample_count,
            cpu_covered_s=covered_60s,
            mem_used=mem_used,
            mem_total=mem_total,
            mem_pct=mem_pct,
            reading_at=reading_at,
            gpu=gpu,
            user_idle_s=user_idle_s,
            mem_sampled=mem_sampled,
            memory_pressure=pressure,
            pressure_reading_at=pressure_at,
            swapout_per_s=swapout_per_s,
            swap_used_pct=swap_used_pct,
        )

    def _prune_cpu(self, now_mono: float) -> None:
        cutoff = now_mono - _CPU_PRUNE_AGE_S
        while self._cpu_samples and self._cpu_samples[0][0] <= cutoff:
            self._cpu_samples.popleft()

    def _window_mean(self, now_mono: float, window_s: float) -> tuple[float | None, float]:
        window_start = now_mono - window_s
        weighted = 0.0
        covered = 0.0
        for end_mono, pct, dt in self._cpu_samples:
            start_mono = end_mono - dt
            lo = max(start_mono, window_start)
            hi = min(end_mono, now_mono)
            overlap = hi - lo
            if overlap > 0.0:
                weighted += pct * overlap
                covered += overlap
        if covered <= 0.0:
            return None, 0.0
        return round(weighted / covered, 2), covered

    def _gpu_summary(self, now_mono: float) -> GpuSnapshot | None:
        with self._gpu_lock:
            fresh = [
                sample
                for ts, sample in self._gpu_samples
                if 0.0 <= now_mono - ts <= _GPU_MAX_AGE_S
            ]
        if not fresh:
            return None
        count = len(fresh)
        return GpuSnapshot(
            util_pct=round(sum(item.util_pct for item in fresh) / count, 1),
            vram_used_mb=round(sum(item.vram_used_mb for item in fresh) / count, 1),
            vram_total_mb=round(fresh[-1].vram_total_mb, 1),
        )


def parse_nvidia_smi_csv(stdout: str) -> GpuSnapshot | None:
    """Parse ``nvidia-smi --query-gpu=... --format=csv,noheader,nounits`` output.

    Multi-GPU systems return one line per device; picks the GPU with the highest
    utilization (tie-break: highest used VRAM) so utilization and VRAM stay
    coherent for one device.
    """
    best: GpuSnapshot | None = None
    for raw_line in stdout.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        parts = [part.strip() for part in line.split(",")]
        if len(parts) < 3:
            continue
        try:
            util = float(parts[0])
            used = float(parts[1])
            total = float(parts[2])
        except ValueError:
            continue
        if not (
            math.isfinite(util)
            and math.isfinite(used)
            and math.isfinite(total)
            and total > 0.0
            and used >= 0.0
        ):
            continue
        candidate = GpuSnapshot(
            util_pct=max(0.0, min(100.0, util)),
            vram_used_mb=used,
            vram_total_mb=total,
        )
        if best is None or (candidate.util_pct, candidate.vram_used_mb) > (
            best.util_pct,
            best.vram_used_mb,
        ):
            best = candidate
    return best


def probe_nvidia_smi_sync(
    binary: str, *, timeout_s: float = 2.0
) -> tuple[GpuSnapshot | None, bool]:
    """Run one bounded, windowless ``nvidia-smi`` query synchronously.

    Intended for a dedicated single-worker thread so it never stalls the 1 Hz
    CPU sampler or the event loop, regardless of Proactor vs Selector policy.

    :returns: ``(sample, binary_missing)``.
    """
    kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "capture_output": True,
        "text": True,
        "timeout": timeout_s,
        "check": False,
    }
    if sys.platform == "win32":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        result = subprocess.run([binary, *_GPU_QUERY_ARGS], **kwargs)
    except FileNotFoundError:
        return None, True
    except (OSError, subprocess.SubprocessError, UnicodeDecodeError, ValueError):
        _logger.debug("nvidia-smi probe failed", exc_info=True)
        return None, False
    if result.returncode != 0:
        return None, False
    return parse_nvidia_smi_csv(result.stdout), False


class _UserObjectFlags(ctypes.Structure):
    _fields_ = [
        ("fInherit", ctypes.c_int),
        ("fReserved", ctypes.c_int),
        ("dwFlags", ctypes.c_uint32),
    ]


def _windows_idle_seconds() -> float | None:
    windll = getattr(ctypes, "windll", None)
    if windll is None:
        return None
    try:
        kernel32 = windll.kernel32
        user32 = windll.user32
        session_id = ctypes.c_uint32(0)
        if (
            not kernel32.ProcessIdToSessionId(
                kernel32.GetCurrentProcessId(), ctypes.byref(session_id)
            )
            or session_id.value == 0
        ):
            return None
        user32.GetProcessWindowStation.restype = ctypes.c_void_p
        hwinsta = user32.GetProcessWindowStation()
        if not hwinsta:
            return None
        flags = _UserObjectFlags()
        needed = ctypes.c_uint32(0)
        # UOI_FLAGS = 1, WSF_VISIBLE = 0x0001
        if not user32.GetUserObjectInformationW(
            ctypes.c_void_p(hwinsta),
            1,
            ctypes.byref(flags),
            ctypes.sizeof(flags),
            ctypes.byref(needed),
        ):
            return None
        if not flags.dwFlags & 0x0001:
            return None
        return _read_windows_input_idle()
    except Exception:
        _logger.debug("Win32 user idle probe failed", exc_info=True)
        return None


_macos_libs: tuple[ctypes.CDLL, ctypes.CDLL] | None = None
_macos_libs_failed = False


def _load_macos_idle_libs() -> tuple[ctypes.CDLL, ctypes.CDLL] | None:
    global _macos_libs, _macos_libs_failed
    if _macos_libs is not None or _macos_libs_failed:
        return _macos_libs
    try:
        iokit = ctypes.CDLL("/System/Library/Frameworks/IOKit.framework/IOKit")
        cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
        iokit.IOServiceMatching.argtypes = [ctypes.c_char_p]
        iokit.IOServiceMatching.restype = ctypes.c_void_p
        iokit.IOServiceGetMatchingService.argtypes = [ctypes.c_uint32, ctypes.c_void_p]
        iokit.IOServiceGetMatchingService.restype = ctypes.c_uint32
        iokit.IORegistryEntryCreateCFProperty.argtypes = [
            ctypes.c_uint32,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_uint32,
        ]
        iokit.IORegistryEntryCreateCFProperty.restype = ctypes.c_void_p
        iokit.IOObjectRelease.argtypes = [ctypes.c_uint32]
        iokit.IOObjectRelease.restype = ctypes.c_int
        if hasattr(iokit, "IOPMCopyAssertionsStatus"):
            iokit.IOPMCopyAssertionsStatus.argtypes = [ctypes.POINTER(ctypes.c_void_p)]
            iokit.IOPMCopyAssertionsStatus.restype = ctypes.c_int

        cf.CFStringCreateWithCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint32]
        cf.CFStringCreateWithCString.restype = ctypes.c_void_p
        if hasattr(cf, "CFDictionaryGetValue"):
            cf.CFDictionaryGetValue.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
            cf.CFDictionaryGetValue.restype = ctypes.c_void_p
        cf.CFGetTypeID.argtypes = [ctypes.c_void_p]
        cf.CFGetTypeID.restype = ctypes.c_ulong
        cf.CFNumberGetTypeID.argtypes = []
        cf.CFNumberGetTypeID.restype = ctypes.c_ulong
        cf.CFNumberGetValue.argtypes = [ctypes.c_void_p, ctypes.c_long, ctypes.c_void_p]
        cf.CFNumberGetValue.restype = ctypes.c_bool
        cf.CFDataGetTypeID.argtypes = []
        cf.CFDataGetTypeID.restype = ctypes.c_ulong
        cf.CFDataGetLength.argtypes = [ctypes.c_void_p]
        cf.CFDataGetLength.restype = ctypes.c_long
        cf.CFDataGetBytePtr.argtypes = [ctypes.c_void_p]
        cf.CFDataGetBytePtr.restype = ctypes.c_void_p
        cf.CFRelease.argtypes = [ctypes.c_void_p]
        cf.CFRelease.restype = None
    except Exception:
        _logger.debug("IOKit/CoreFoundation unavailable for HIDIdleTime", exc_info=True)
        _macos_libs_failed = True
        return None
    _macos_libs = (iokit, cf)
    return _macos_libs


def _macos_idle_seconds() -> float | None:
    libs = _load_macos_idle_libs()
    if libs is None:
        return None
    iokit, cf = libs
    service = 0
    key_ref = None
    prop_ref = None
    try:
        matching = iokit.IOServiceMatching(b"IOHIDSystem")
        if not matching:
            return None
        # IOServiceGetMatchingService consumes one reference to *matching*.
        service = int(iokit.IOServiceGetMatchingService(0, matching))
        if not service:
            return None
        # kCFStringEncodingUTF8 = 0x08000100
        key_ref = cf.CFStringCreateWithCString(None, b"HIDIdleTime", 0x08000100)
        if not key_ref:
            return None
        prop_ref = iokit.IORegistryEntryCreateCFProperty(service, key_ref, None, 0)
        if not prop_ref:
            return None
        type_id = cf.CFGetTypeID(prop_ref)
        ns: int | None = None
        if type_id == cf.CFNumberGetTypeID():
            value = ctypes.c_int64(0)
            # kCFNumberSInt64Type = 4
            if cf.CFNumberGetValue(prop_ref, 4, ctypes.byref(value)):
                ns = int(value.value)
        elif type_id == cf.CFDataGetTypeID():
            length = int(cf.CFDataGetLength(prop_ref))
            ptr = cf.CFDataGetBytePtr(prop_ref)
            if length == 8 and ptr:
                ns = int(struct.unpack("Q", ctypes.string_at(ptr, 8))[0])
        if ns is None or ns < 0:
            return None
        return round(ns / 1_000_000_000.0, 1)
    except Exception:
        _logger.debug("macOS HIDIdleTime probe failed", exc_info=True)
        return None
    finally:
        if prop_ref:
            cf.CFRelease(prop_ref)
        if key_ref:
            cf.CFRelease(key_ref)
        if service:
            iokit.IOObjectRelease(service)


def read_user_idle_seconds() -> float | None:
    """Return seconds since last keyboard/mouse input, or ``None`` where unreadable.

    Windows listens for mouse and keyboard Raw Input in interactive sessions.
    Session 0 and non-interactive window stations return ``None``.
    macOS reads IOKit ``IOHIDSystem`` ``HIDIdleTime``; other platforms return ``None``.
    """
    if sys.platform == "win32":
        return _windows_idle_seconds()
    if sys.platform == "darwin":
        return _macos_idle_seconds()
    return None


_WIN_SYSTEM_EXECUTION_STATE = 16
_WIN_ES_DISPLAY_REQUIRED = 0x00000002
_WIN_QUNS_NOT_PRESENT = 1
_MACOS_DISPLAY_ASSERTION_KEYS = (
    b"PreventUserIdleDisplaySleep",
    b"NoDisplaySleepAssertion",
    b"UserIsActive",
)

_win_presence_dlls: tuple[Any, Any] | None = None
_win_presence_dlls_failed = False


def _load_windows_presence_dlls() -> tuple[Any, Any] | None:
    global _win_presence_dlls, _win_presence_dlls_failed
    if _win_presence_dlls is not None or _win_presence_dlls_failed:
        return _win_presence_dlls
    win_dll = getattr(ctypes, "WinDLL", None)
    if win_dll is None:
        _win_presence_dlls_failed = True
        return None
    try:
        powrprof = win_dll("powrprof", use_last_error=True)
        shell32 = win_dll("shell32", use_last_error=True)
    except Exception:
        _logger.debug("Win32 presence DLLs unavailable", exc_info=True)
        _win_presence_dlls_failed = True
        return None
    _win_presence_dlls = (powrprof, shell32)
    return _win_presence_dlls


def _windows_display_required_and_lock() -> tuple[bool | None, bool | None]:
    dlls = _load_windows_presence_dlls()
    if dlls is None:
        return None, None
    powrprof, shell32 = dlls
    display_required: bool | None = None
    session_locked: bool | None = None
    try:
        state = ctypes.c_uint32(0)
        rc = powrprof.CallNtPowerInformation(
            _WIN_SYSTEM_EXECUTION_STATE,
            None,
            0,
            ctypes.byref(state),
            ctypes.sizeof(state),
        )
        if rc == 0:
            display_required = bool(state.value & _WIN_ES_DISPLAY_REQUIRED)
    except Exception:
        _logger.debug("CallNtPowerInformation(SystemExecutionState) failed", exc_info=True)
    try:
        quns = ctypes.c_int(0)
        hr = shell32.SHQueryUserNotificationState(ctypes.byref(quns))
        if hr == 0:
            session_locked = quns.value == _WIN_QUNS_NOT_PRESENT
    except Exception:
        _logger.debug("SHQueryUserNotificationState failed", exc_info=True)
    return display_required, session_locked


def _macos_display_required() -> bool | None:
    libs = _load_macos_idle_libs()
    if libs is None:
        return None
    iokit, cf = libs
    if not hasattr(iokit, "IOPMCopyAssertionsStatus") or not hasattr(cf, "CFDictionaryGetValue"):
        return None
    dict_ref = ctypes.c_void_p(None)
    try:
        if int(iokit.IOPMCopyAssertionsStatus(ctypes.byref(dict_ref))) != 0 or not dict_ref.value:
            return None
        active = False
        for key_bytes in _MACOS_DISPLAY_ASSERTION_KEYS:
            key_ref = cf.CFStringCreateWithCString(None, key_bytes, 0x08000100)
            if not key_ref:
                continue
            try:
                val_ref = cf.CFDictionaryGetValue(dict_ref.value, key_ref)
                if val_ref:
                    count = ctypes.c_int64(0)
                    # kCFNumberSInt64Type = 4
                    if cf.CFNumberGetValue(val_ref, 4, ctypes.byref(count)) and count.value > 0:
                        active = True
                        break
            finally:
                cf.CFRelease(key_ref)
        return active
    except Exception:
        _logger.debug("macOS IOPMCopyAssertionsStatus probe failed", exc_info=True)
        return None
    finally:
        if dict_ref.value:
            cf.CFRelease(dict_ref.value)


def read_display_required_and_lock() -> tuple[bool | None, bool | None]:
    """Return ``(display_required, session_locked)`` from OS power/session APIs.

    Windowless and subprocess-free:
    - Windows: ``CallNtPowerInformation(SystemExecutionState)`` checking
      ``ES_DISPLAY_REQUIRED`` (never ``ES_SYSTEM_REQUIRED``) +
      ``SHQueryUserNotificationState`` (``QUNS_NOT_PRESENT``).
    - macOS: ``IOPMCopyAssertionsStatus`` for display-sleep / active-user
      assertions (``session_locked`` is ``None``).
    - Linux/other: ``(None, None)``.
    """
    if sys.platform == "win32":
        return _windows_display_required_and_lock()
    if sys.platform == "darwin":
        return _macos_display_required(), None
    return None, None


def _clean_text(value: object, *, max_len: int, required: bool) -> tuple[str | None, bool]:
    if value is None:
        return (None, not required)
    if not isinstance(value, str):
        return (None, False)
    if _CONTROL_CHAR_RE.search(value):
        return (None, False)
    trimmed = value.strip()
    if not trimmed:
        return (None, not required)
    if len(trimmed) > max_len:
        if max_len <= 1:
            return (trimmed[:max_len], True)
        return (f"{trimmed[: max_len - 1]}…", True)
    return (trimmed, True)


def _parse_aware_iso(value: object) -> tuple[str | None, float | None]:
    if not isinstance(value, str):
        return None, None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None, None
    if parsed.utcoffset() is None:
        return None, None
    try:
        return value, parsed.timestamp()
    except (ValueError, OverflowError, OSError):
        return None, None


def validate_status_hook_dict(writer: str, raw: object, *, now: float) -> StatusHookEntry | None:
    """Validate one hook JSON object and enforce strict expiry against *now*."""
    if not isinstance(writer, str) or not _WRITER_RE.fullmatch(writer):
        return None
    if not isinstance(raw, dict):
        return None
    label, ok_label = _clean_text(
        raw.get("label"), max_len=STATUS_HOOK_MAX_LABEL_LEN, required=True
    )
    value, ok_value = _clean_text(
        raw.get("value"), max_len=STATUS_HOOK_MAX_VALUE_LEN, required=True
    )
    reason, ok_reason = _clean_text(
        raw.get("reason"), max_len=STATUS_HOOK_MAX_REASON_LEN, required=False
    )
    if not (ok_label and ok_value and ok_reason and label is not None and value is not None):
        return None
    expires_raw, expires_ts = _parse_aware_iso(raw.get("expires_at"))
    if expires_raw is None or expires_ts is None or expires_ts <= now:
        return None
    since_val = raw.get("since")
    since_iso: str | None = None
    if since_val is not None:
        since_iso, since_ts = _parse_aware_iso(since_val)
        if since_iso is None or since_ts is None:
            return None
    # A malformed optional display hint cannot invalidate a legacy status or change its age.
    presentation = None
    if raw.get("presentation") is not None:
        try:
            display = _StatusPresentation.model_validate(raw["presentation"])
            if display.since is None or display.since == since_iso:
                presentation = display.model_dump(exclude_none=True, by_alias=True)
        except ValidationError:
            pass
    return StatusHookEntry(
        writer=writer,
        label=label,
        value=value,
        reason=reason,
        since=since_iso,
        expires_at=expires_raw,
        presentation=presentation,
    )


_WIN_FILE_ATTRIBUTE_REPARSE_POINT = 0x0400


def _is_symlink_or_reparse(st: object) -> bool:
    mode = getattr(st, "st_mode", 0)
    if stat.S_ISLNK(mode):
        return True
    attrs = getattr(st, "st_file_attributes", 0)
    return bool(attrs & _WIN_FILE_ATTRIBUTE_REPARSE_POINT)


def _read_bounded_regular_file(
    path: Path, *, max_bytes: int, dir_fd: int | None = None
) -> bytes | None:
    """Open *path* no-follow/non-blocking, fstat as regular file, read bounded bytes."""
    lstat_res = os.lstat(path) if dir_fd is None else os.lstat(path, dir_fd=dir_fd)
    return _read_bounded_from_lstat(path, lstat_res, max_bytes=max_bytes, dir_fd=dir_fd)


_DEFAULT_BOUNDED_READER = _read_bounded_regular_file


def _read_bounded_from_lstat(
    target: Path | str,
    lstat_res: os.stat_result,
    *,
    max_bytes: int,
    dir_fd: int | None = None,
) -> bytes | None:
    if _is_symlink_or_reparse(lstat_res) or not stat.S_ISREG(lstat_res.st_mode):
        return None
    name = target.name if isinstance(target, Path) else target
    if lstat_res.st_size > max_bytes:
        _logger.debug("skipping oversized host-status hook %s (%d B)", name, lstat_res.st_size)
        return None
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_BINARY", 0)
    )
    open_target = str(target) if dir_fd is None else name
    fd = (
        os.open(open_target, flags)
        if dir_fd is None
        else os.open(open_target, flags, dir_fd=dir_fd)
    )
    try:
        fd_st = os.fstat(fd)
        if (
            not stat.S_ISREG(fd_st.st_mode)
            or fd_st.st_size > max_bytes
            or not os.path.samestat(lstat_res, fd_st)
        ):
            return None
        chunks: list[bytes] = []
        remaining = max_bytes + 1
        while remaining > 0:
            chunk = os.read(fd, remaining)
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        raw = b"".join(chunks)
        if len(raw) > max_bytes:
            return None
        return raw
    finally:
        os.close(fd)


def _lstat_rel(name: str, *, dir_fd: int) -> os.stat_result:
    """Stat *name* relative to *dir_fd* without following symlinks."""
    return os.stat(name, dir_fd=dir_fd, follow_symlinks=False)


def _read_bounded_regular_file_at(name: str, *, dir_fd: int, max_bytes: int) -> bytes | None:
    """Open *name* relative to verified *dir_fd* without following symlinks."""
    lstat_res = _lstat_rel(name, dir_fd=dir_fd)
    return _read_bounded_from_lstat(name, lstat_res, max_bytes=max_bytes, dir_fd=dir_fd)


_SUPPORTS_DIR_FD = (
    hasattr(os, "O_DIRECTORY")
    and hasattr(os, "O_NOFOLLOW")
    and os.open in os.supports_dir_fd
    and os.stat in os.supports_dir_fd
    and os.stat in os.supports_follow_symlinks
    and os.listdir in os.supports_fd
)


def _open_verified_hook_dir_fd(data_dir: Path, *, dir_name: str) -> int | None:
    """Open ``<data_dir>/run/<dir_name>`` on POSIX without following symlinks in either segment."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    run_fd = os.open(data_dir / "run", flags)
    try:
        run_st = os.fstat(run_fd)
        if _is_symlink_or_reparse(run_st) or not stat.S_ISDIR(run_st.st_mode):
            return None
        hook_fd = os.open(dir_name, flags, dir_fd=run_fd)
        try:
            hook_st = os.fstat(hook_fd)
            if _is_symlink_or_reparse(hook_st) or not stat.S_ISDIR(hook_st.st_mode):
                os.close(hook_fd)
                return None
            return hook_fd
        except BaseException:
            os.close(hook_fd)
            raise
    finally:
        os.close(run_fd)


def _list_status_hook_candidates(
    data_dir: Path, *, dir_name: str = STATUS_HOOK_DIR_NAME
) -> list[Path] | None:
    """List up to ``STATUS_HOOK_MAX_FILES`` sorted ``.json`` candidates without following symlinks.

    Returns ``[]`` for a missing, symlinked, reparse-point, or non-directory
    ``run/`` or hook path; returns ``None`` on a transient directory read failure.
    """
    run_dir = data_dir / "run"
    hook_dir = run_dir / dir_name
    for component in (run_dir, hook_dir):
        try:
            comp_st = os.lstat(component)
        except FileNotFoundError:
            return []
        except OSError:
            return None
        if _is_symlink_or_reparse(comp_st) or not stat.S_ISDIR(comp_st.st_mode):
            return []
    try:
        return sorted(
            (
                entry
                for entry in hook_dir.iterdir()
                if entry.name.endswith(".json") and _WRITER_RE.fullmatch(entry.stem) is not None
            ),
            key=lambda p: p.name,
        )[:STATUS_HOOK_MAX_FILES]
    except OSError:
        return None


def _list_status_hook_candidates_fd(
    data_dir: Path, *, dir_name: str = STATUS_HOOK_DIR_NAME
) -> tuple[int | None, list[Path] | None]:
    """Open verified hook dir fd (when supported) and return capped sorted candidates."""
    if not _SUPPORTS_DIR_FD:
        return None, _list_status_hook_candidates(data_dir, dir_name=dir_name)
    hook_dir = data_dir / "run" / dir_name
    try:
        hook_fd = _open_verified_hook_dir_fd(data_dir, dir_name=dir_name)
    except (FileNotFoundError, NotADirectoryError):
        return None, []
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            return None, []
        return None, None
    if hook_fd is None:
        return None, []
    try:
        names = sorted(
            name
            for name in os.listdir(hook_fd)
            if name.endswith(".json") and _WRITER_RE.fullmatch(Path(name).stem) is not None
        )[:STATUS_HOOK_MAX_FILES]
        return hook_fd, [hook_dir / name for name in names]
    except OSError:
        os.close(hook_fd)
        return None, None


def _read_status_hook_candidates(
    candidates: list[Path], *, now: float, dir_fd: int | None = None
) -> tuple[list[StatusHookEntry], bool]:
    """Read and validate *candidates*, also reporting whether any candidate failed I/O."""
    entries: list[StatusHookEntry] = []
    had_io_error = False
    use_dir_fd = dir_fd is not None and _read_bounded_regular_file is _DEFAULT_BOUNDED_READER
    for path in candidates:
        try:
            raw_bytes = (
                _read_bounded_regular_file_at(
                    path.name, dir_fd=dir_fd, max_bytes=STATUS_HOOK_MAX_BYTES
                )
                if use_dir_fd and dir_fd is not None
                else _read_bounded_regular_file(path, max_bytes=STATUS_HOOK_MAX_BYTES)
            )
        except OSError:
            _logger.debug("ignoring unreadable host-status hook %s", path.name, exc_info=True)
            had_io_error = True
            continue
        except Exception:
            _logger.debug("ignoring unreadable host-status hook %s", path.name, exc_info=True)
            continue
        if raw_bytes is None:
            continue
        try:
            payload = json.loads(raw_bytes.decode("utf-8"))
            validated = validate_status_hook_dict(path.stem, payload, now=now)
        except Exception:
            _logger.debug("ignoring malformed host-status hook %s", path.name, exc_info=True)
            continue
        if validated is not None:
            entries.append(validated)
    return entries, had_io_error


def read_status_hooks(
    data_dir: Path, *, now: float, dir_name: str = STATUS_HOOK_DIR_NAME
) -> list[StatusHookEntry]:
    """Read validated, unexpired entries from ``<data dir>/run/<dir_name>/``.

    The caller never creates or cleans the hook directory; missing, symlinked,
    or reparse-point directories yield ``[]``. At most :data:`STATUS_HOOK_MAX_FILES`
    candidate ``.json`` files are examined (capped before parsing); each file is
    verified via ``lstat`` and opened-handle ``fstat`` to be a regular file
    within :data:`STATUS_HOOK_MAX_BYTES`.
    """
    hook_fd, candidates = _list_status_hook_candidates_fd(data_dir, dir_name=dir_name)
    try:
        if not candidates:
            return []
        entries, _ = _read_status_hook_candidates(candidates, now=now, dir_fd=hook_fd)
        return entries
    finally:
        if hook_fd is not None:
            os.close(hook_fd)


def filter_unexpired_status_hooks(
    entries: list[StatusHookEntry], *, now: float
) -> list[StatusHookEntry]:
    """Return the subset of *entries* whose ``expires_at`` is still strictly after *now*."""
    kept: list[StatusHookEntry] = []
    for entry in entries:
        _, expires_ts = _parse_aware_iso(entry.expires_at)
        if expires_ts is not None and expires_ts > now:
            kept.append(entry)
    return kept


class StatusHookSetCache:
    """Detects value changes across status-hook entries between periodic checks.

    Only the ``(writer, label, value)`` set counts: a refresh that moves
    ``expires_at``, ``since`` or ``reason`` is not a change; a new, removed or
    expired entry is. The first check records a baseline and reports no change.
    Shares the hardened no-follow candidate list and skips re-parsing while the
    candidates' stat keys are unchanged and no entry has expired; transient I/O
    errors stay uncached so recovery is noticed on the next check.
    """

    def __init__(self, *, dir_name: str = STATUS_HOOK_DIR_NAME) -> None:
        self._dir_name = dir_name
        self._lock = threading.Lock()
        self._values: frozenset[tuple[str, str, str]] | None = None
        self._entries: list[StatusHookEntry] = []
        self._stat_key: tuple[tuple[str, int, int, int, int], ...] | None = None
        self._next_expiry: float | None = None

    def _refresh(self, data_dir: Path, *, now: float) -> tuple[list[StatusHookEntry], bool]:
        with self._lock:
            hook_fd, candidates = _list_status_hook_candidates_fd(
                data_dir, dir_name=self._dir_name
            )
            try:
                if candidates is None:
                    unexpired = filter_unexpired_status_hooks(self._entries, now=now)
                    self._entries = unexpired
                    return list(unexpired), False
                key = _candidates_stat_key(candidates, dir_fd=hook_fd)
                if (
                    key is not None
                    and key == self._stat_key
                    and (self._next_expiry is None or now < self._next_expiry)
                ):
                    unexpired = filter_unexpired_status_hooks(self._entries, now=now)
                    self._entries = unexpired
                    return list(unexpired), True
                entries, had_io_error = _read_status_hook_candidates(
                    candidates, now=now, dir_fd=hook_fd
                )
                expiries = [_parse_aware_iso(entry.expires_at)[1] for entry in entries]
                self._entries = entries
                self._next_expiry = min((at for at in expiries if at is not None), default=None)
                self._stat_key = None if had_io_error else key
                return list(entries), not had_io_error
            finally:
                if hook_fd is not None:
                    os.close(hook_fd)

    def entries(self, data_dir: Path, *, now: float) -> list[StatusHookEntry]:
        """Return validated, unexpired status entries, reusing cached reads while unchanged."""
        entries, _ = self._refresh(data_dir, now=now)
        return entries

    def poll(self, data_dir: Path, *, now: float) -> tuple[list[StatusHookEntry], bool]:
        """Return ``(entries, ok)`` with ``ok=False`` on transient directory/file I/O error."""
        return self._refresh(data_dir, now=now)

    def changed(self, data_dir: Path, *, now: float) -> bool:
        entries, ok = self._refresh(data_dir, now=now)
        if not ok:
            return False
        values = frozenset((entry.writer, entry.label, entry.value) for entry in entries)
        previous, self._values = self._values, values
        return previous is not None and previous != values


def _candidates_stat_key(
    candidates: list[Path], *, dir_fd: int | None = None
) -> tuple[tuple[str, int, int, int, int], ...] | None:
    """No-follow stat tuple per capped candidate; ``None`` if any stat fails."""
    items: list[tuple[str, int, int, int, int]] = []
    use_dir_fd = dir_fd is not None and _SUPPORTS_DIR_FD
    for path in candidates:
        try:
            st = (
                _lstat_rel(path.name, dir_fd=dir_fd)
                if use_dir_fd and dir_fd is not None
                else os.lstat(path)
            )
        except OSError:
            return None
        items.append((path.name, st.st_mtime_ns, st.st_ctime_ns, st.st_size, st.st_ino))
    return tuple(items)


_LIVE_PLAY_HOOK_FILE = "live-play.json"


class LivePlayHookCache:
    """Stat-cached reader for the optional ``run/host-status.d/live-play.json`` hook.

    Never creates or cleans ``run/host-status.d/``. Reuses the hardened lstat /
    opened-fd fstat reader, retries transient I/O errors on the next tick,
    caches parse/schema misses per stat key, and anchors each accepted hook
    version to a monotonic expiry deadline so backward wall-clock steps cannot
    revive expired entries.
    """

    def __init__(self) -> None:
        self._stat_key: tuple[str, int, int, int, int] | None = None
        # ``(deadline_mono, expires_ts, reason, since)`` for an accepted version;
        # ``None`` when cached as invalid or latched expired.
        self._cached: tuple[float, float, str | None, str | None] | None = None

    def read(
        self,
        data_dir: Path,
        *,
        now: float,
        now_mono: float | None = None,
    ) -> tuple[bool, str | None, str | None]:
        """Return ``(active, reason, since)`` for a fresh ``live-play.json`` hook."""
        mono = time.monotonic() if now_mono is None else now_mono
        hook_dir = data_dir / "run" / STATUS_HOOK_DIR_NAME
        hook_path = hook_dir / _LIVE_PLAY_HOOK_FILE
        try:
            dir_st = os.lstat(hook_dir)
            if _is_symlink_or_reparse(dir_st) or not stat.S_ISDIR(dir_st.st_mode):
                return False, None, None
            file_st = os.lstat(hook_path)
            if (
                _is_symlink_or_reparse(file_st)
                or not stat.S_ISREG(file_st.st_mode)
                or file_st.st_size > STATUS_HOOK_MAX_BYTES
            ):
                return False, None, None
        except OSError:
            # Transient lstat error or temporary absence: treat this tick as
            # inactive without clearing any cached version's deadline or expired latch.
            return False, None, None

        key = (
            str(hook_path),
            file_st.st_mtime_ns,
            file_st.st_ctime_ns,
            file_st.st_size,
            file_st.st_ino,
        )
        if key == self._stat_key:
            if self._cached is None:
                return False, None, None
            deadline_mono, expires_ts, reason, since = self._cached
            if mono < deadline_mono and now < expires_ts:
                return True, reason, since
            # Latch expired for this stat key so a backward wall-clock jump cannot revive it.
            self._cached = None
            return False, None, None

        try:
            raw_bytes = _read_bounded_regular_file(hook_path, max_bytes=STATUS_HOOK_MAX_BYTES)
        except Exception:
            _logger.debug("transient error reading live-play status hook", exc_info=True)
            # Never cache a transient I/O error as a permanent miss for this stat key.
            self._stat_key = None
            self._cached = None
            return False, None, None

        if raw_bytes is None:
            self._stat_key = None
            self._cached = None
            return False, None, None

        try:
            payload = json.loads(raw_bytes.decode("utf-8"))
            validated = validate_status_hook_dict("live-play", payload, now=now)
        except Exception:
            _logger.debug("ignoring malformed live-play status hook", exc_info=True)
            self._stat_key = key
            self._cached = None
            return False, None, None

        if validated is None or validated.label != "live_play" or validated.value != "on":
            self._stat_key = key
            self._cached = None
            return False, None, None
        try:
            expires_ts = datetime.fromisoformat(validated.expires_at).timestamp()
        except (ValueError, OverflowError, OSError):
            self._stat_key = key
            self._cached = None
            return False, None, None
        ttl_s = expires_ts - now
        if not math.isfinite(ttl_s) or ttl_s <= 0.0:
            _logger.debug(
                "ignoring live-play status hook with non-positive TTL (%.1f s)",
                ttl_s,
            )
            self._stat_key = key
            self._cached = None
            return False, None, None
        if ttl_s > LIVE_PLAY_MAX_TTL_S:
            _logger.warning(
                "clamping live-play status hook TTL from %.1f s to %.1f s",
                ttl_s,
                LIVE_PLAY_MAX_TTL_S,
            )
            ttl_s = LIVE_PLAY_MAX_TTL_S
            expires_ts = now + LIVE_PLAY_MAX_TTL_S
        self._stat_key = key
        self._cached = (mono + ttl_s, expires_ts, validated.reason, validated.since)
        return True, validated.reason, validated.since
