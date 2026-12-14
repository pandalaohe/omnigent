"""Host load classification and the local, fail-open load-file contract."""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

Level = Literal["spare", "normal", "heavy_hold", "new_session_hold", "unknown"]
LoadBasis = Literal["load", "cpu"]
LoadReason = Literal["load", "cpu", "memory"]

LEVELS = {"spare", "normal", "heavy_hold", "new_session_hold", "unknown"}
LOAD_BASES = {"load", "cpu"}
LOAD_REASONS = {"load", "cpu", "memory"}
MAX_READING_AGE_S = 180
HOST_LOAD_SCHEMA_VERSION = 2
CPU_WARMUP_MIN_COVERED_S = 9.5
_HOLD_LEVELS = {"heavy_hold", "new_session_hold"}


@dataclass(frozen=True)
class LoadLines:
    heavy: float
    new_session: float
    mem_pct: float

    def __post_init__(self) -> None:
        if not (
            all(
                not isinstance(v, bool) and math.isfinite(v)
                for v in (self.heavy, self.new_session, self.mem_pct)
            )
            and 0 < self.heavy < self.new_session <= 64
            and 0 < self.mem_pct <= 100
        ):
            raise ValueError(
                "Load lines require 0 < heavy < new_session <= 64 and 0 < mem_pct <= 100"
            )


@dataclass(frozen=True)
class CpuLoadLines:
    """CPU-percentage hold lines for hosts classified by measured CPU (Windows)."""

    heavy: float = 85.0
    new_session: float = 95.0
    mem_pct: float = 90.0

    def __post_init__(self) -> None:
        if not (
            all(
                not isinstance(v, bool) and math.isfinite(v)
                for v in (self.heavy, self.new_session, self.mem_pct)
            )
            and 0 < self.heavy < self.new_session <= 100
            and 0 < self.mem_pct <= 100
        ):
            raise ValueError(
                "CPU load lines require 0 < heavy < new_session <= 100 and 0 < mem_pct <= 100"
            )


FACTORY_LINES = LoadLines(heavy=4.0, new_session=5.0, mem_pct=90.0)
FACTORY_CPU_LINES = CpuLoadLines(heavy=85.0, new_session=95.0, mem_pct=90.0)


def load_equiv(
    load1: float | None,
    cpu_minute_pct: float | None,
    cpu_count: int | None,
    *,
    windows: bool,
) -> float | None:
    """Add Windows' running share to its ready-thread queue estimate."""
    if load1 is None or not math.isfinite(load1) or load1 < 0:
        return None
    if not windows:
        return load1
    if (
        cpu_minute_pct is None
        or not math.isfinite(cpu_minute_pct)
        or not 0 <= cpu_minute_pct <= 100
        or cpu_count is None
        or cpu_count <= 0
    ):
        return None
    return load1 + cpu_minute_pct / 100 * cpu_count


@dataclass
class _Flag:
    active: bool = False
    run: int = 0
    reason: str | None = None

    def update(self, condition: bool, reason: str) -> None:
        self.run = self.run + 1 if condition != self.active else 0
        if self.run >= 3:
            self.active = condition
            self.reason = reason if condition else None
            self.run = 0


class LevelState:
    """Three independent flags over completed wall-clock minute buckets (POSIX)."""

    def __init__(self) -> None:
        self.reading_at: float | None = None
        self.decision_reading: tuple[float, float] | None = None
        self.decision_pressure: str | None = None
        # bucket -> (load sum, memory sum, samples, warn-or-worse samples, critical samples)
        self._buckets: dict[int, tuple[float, float, int, int, int]] = {}
        self._next_bucket: int | None = None
        self._flags = [_Flag(), _Flag(), _Flag()]

    def add_sample(
        self,
        at: float,
        load_per_core: float | None,
        mem_pct: float,
        pressure: str | None = None,
    ) -> None:
        if (
            load_per_core is None
            or not math.isfinite(load_per_core)
            or load_per_core < 0
            or not math.isfinite(mem_pct)
            or not 0 <= mem_pct <= 100
        ):
            return
        bucket = int(at // 60)
        if self.reading_at is not None and at - self.reading_at > MAX_READING_AGE_S:
            self._flags = [_Flag(), _Flag(), _Flag()]
            self.decision_reading = None
            self.decision_pressure = None
            self._buckets.clear()
            self._next_bucket = bucket
        if self._next_bucket is not None and bucket < self._next_bucket:
            return
        load, memory, count, elevated, critical = self._buckets.get(bucket, (0.0, 0.0, 0, 0, 0))
        self._buckets[bucket] = (
            load + load_per_core,
            memory + mem_pct,
            count + 1,
            elevated + (pressure in ("warn", "critical")),
            critical + (pressure == "critical"),
        )
        if self._next_bucket is None:
            self._next_bucket = bucket
        self.reading_at = at

    def step(self, now: float, lines: LoadLines) -> tuple[Level, str | None]:
        current = int(now // 60)
        status = self._status()
        for bucket in sorted(key for key in self._buckets if key < current):
            if bucket != self._next_bucket:
                for flag in self._flags:
                    flag.run = 0
            load, memory, count, elevated, critical = self._buckets.pop(bucket)
            load /= count
            memory /= count
            # A minute's grade is the worst grade held by at least half of its samples.
            grade = (
                "critical"
                if critical * 2 >= count
                else "warn"
                if elevated * 2 >= count
                else "none"
            )
            new_session, heavy, spare = self._flags
            new_session.update(
                load >= lines.new_session or grade == "critical",
                "load" if load >= lines.new_session else "memory",
            )
            heavy.update(
                load >= lines.heavy or memory >= lines.mem_pct or grade != "none",
                "load" if load >= lines.heavy else "memory",
            )
            spare.update(load < 1 and memory < lines.mem_pct and grade == "none", "load")
            next_status = self._status()
            old_level, new_level = status[0], next_status[0]
            if old_level == "new_session_hold" and new_level == "heavy_hold":
                # This minute cleared the new-session hold. The heavy flag can predate it.
                self.decision_reading = None
                self.decision_pressure = None
            elif old_level != new_level and (
                old_level in _HOLD_LEVELS or new_level in _HOLD_LEVELS
            ):
                # Spare/normal changes do not trigger scheduling notices.
                self.decision_reading = (load, memory)
                self.decision_pressure = grade
            status = next_status
            self._next_bucket = bucket + 1
        if self._next_bucket is not None and self._next_bucket < current:
            for flag in self._flags:
                flag.run = 0
            self._next_bucket = current
        if self.reading_at is None or now - self.reading_at > MAX_READING_AGE_S:
            self._flags = [_Flag(), _Flag(), _Flag()]
            self.decision_reading = None
            self.decision_pressure = None
            self._buckets.clear()
            self._next_bucket = current
            return "unknown", None
        return status

    def _status(self) -> tuple[Level, str | None]:
        levels: tuple[Level, ...] = ("new_session_hold", "heavy_hold", "spare")
        for level, flag in zip(levels, self._flags, strict=True):
            if flag.active:
                return level, None if level == "spare" else flag.reason
        return "normal", None


class CpuLevelState:
    """Deadband hysteresis classifier driven by 60 s rolling CPU % and memory % (Windows)."""

    def __init__(self) -> None:
        self.reading_at: float | None = None
        self.decision_reading: tuple[float, float] | None = None
        self.decision_pressure: str | None = None
        self._new_session = False
        self._new_session_reason: str | None = None
        self._heavy = False
        self._heavy_reason: str | None = None
        self._spare = False
        self._level: Level = "unknown"

    def _reset(self) -> None:
        self._new_session = False
        self._new_session_reason = None
        self._heavy = False
        self._heavy_reason = None
        self._spare = False
        self._level = "unknown"
        self.decision_reading = None
        self.decision_pressure = None

    def step(
        self,
        now: float,
        *,
        cpu_pct_60s: float | None,
        covered_s: float,
        mem_pct: float | None,
        reading_at: float | None,
        lines: CpuLoadLines,
        pressure: str | None = None,
    ) -> tuple[Level, str | None]:
        """Evaluate current 60 s rolling CPU %, memory % and pressure grade against *lines*.

        The pressure grade carries its own clear line, so ``warn`` / ``critical``
        hold directly; ``unknown`` behaves as ``none``.
        """
        if (
            reading_at is None
            or not math.isfinite(reading_at)
            or now - reading_at > MAX_READING_AGE_S
            or now - reading_at < 0
            or cpu_pct_60s is None
            or not math.isfinite(cpu_pct_60s)
            or not 0.0 <= cpu_pct_60s <= 100.0
            or mem_pct is None
            or not math.isfinite(mem_pct)
            or not 0.0 <= mem_pct <= 100.0
            or covered_s < CPU_WARMUP_MIN_COVERED_S
        ):
            self._reset()
            return "unknown", None

        self.reading_at = reading_at
        old_level = self._level

        spare_below = min(60.0, max(5.0, lines.heavy - 10.0))
        db_heavy = min(5.0, lines.heavy / 4.0)
        db_new = min(5.0, (lines.new_session - lines.heavy) / 2.0)
        db_spare = min(5.0, max(1.0, (lines.heavy - spare_below) / 2.0))
        db_mem = min(2.0, lines.mem_pct / 10.0)

        elevated = pressure in ("warn", "critical")
        critical = pressure == "critical"

        if not self._new_session:
            if cpu_pct_60s >= lines.new_session:
                self._new_session = True
                self._new_session_reason = "cpu"
            elif critical:
                self._new_session = True
                self._new_session_reason = "memory"
        elif cpu_pct_60s < lines.new_session - db_new and not critical:
            self._new_session = False
            self._new_session_reason = None
        elif cpu_pct_60s >= lines.new_session:
            self._new_session_reason = "cpu"
        elif critical:
            self._new_session_reason = "memory"

        if not self._heavy:
            if cpu_pct_60s >= lines.heavy:
                self._heavy = True
                self._heavy_reason = "cpu"
            elif mem_pct >= lines.mem_pct or elevated:
                self._heavy = True
                self._heavy_reason = "memory"
        else:
            if (
                cpu_pct_60s < lines.heavy - db_heavy
                and mem_pct < lines.mem_pct - db_mem
                and not elevated
            ):
                self._heavy = False
                self._heavy_reason = None
            elif cpu_pct_60s >= lines.heavy:
                self._heavy_reason = "cpu"
            elif mem_pct >= lines.mem_pct or elevated:
                self._heavy_reason = "memory"

        if not self._spare:
            if cpu_pct_60s < spare_below and mem_pct < lines.mem_pct - db_mem and not elevated:
                self._spare = True
        elif cpu_pct_60s >= spare_below + db_spare or mem_pct >= lines.mem_pct or elevated:
            self._spare = False

        if self._new_session:
            new_level: Level = "new_session_hold"
            reason: str | None = self._new_session_reason or "cpu"
        elif self._heavy:
            new_level = "heavy_hold"
            reason = self._heavy_reason or "cpu"
        elif self._spare:
            new_level = "spare"
            reason = None
        else:
            new_level = "normal"
            reason = None

        if old_level == "new_session_hold" and new_level == "heavy_hold":
            self.decision_reading = None
            self.decision_pressure = None
        elif old_level != new_level and (old_level in _HOLD_LEVELS or new_level in _HOLD_LEVELS):
            self.decision_reading = (cpu_pct_60s, mem_pct)
            self.decision_pressure = pressure

        self._level = new_level
        return new_level, reason


def utc_iso(at: float) -> str:
    return datetime.fromtimestamp(at, UTC).isoformat(timespec="seconds")


def _valid_optional_pct(value: object) -> bool:
    if value is None:
        return True
    return (
        not isinstance(value, bool)
        and isinstance(value, (int, float))
        and math.isfinite(value)
        and 0.0 <= float(value) <= 100.0
    )


def _valid_optional_nonneg(value: object) -> bool:
    if value is None:
        return True
    return (
        not isinstance(value, bool)
        and isinstance(value, (int, float))
        and math.isfinite(value)
        and float(value) >= 0.0
    )


def _valid_optional_gpu(value: object) -> bool:
    if value is None:
        return True
    if not isinstance(value, dict):
        return False
    util = value.get("util_pct")
    used = value.get("vram_used_mb")
    total = value.get("vram_total_mb")
    return (
        util is not None
        and used is not None
        and total is not None
        and _valid_optional_pct(util)
        and _valid_optional_nonneg(used)
        and _valid_optional_nonneg(total)
        and float(total) > 0.0
    )


def _valid_aware_iso(value: object, *, allow_none: bool) -> bool:
    if value is None:
        return allow_none
    if not isinstance(value, str):
        return False
    stamp = datetime.fromisoformat(value)
    return stamp.utcoffset() is not None


def read_local_load(path: Path, *, now: float) -> tuple[dict[str, Any], bool]:
    """Read schema 2 (or legacy schema 1); unreadable, invalid or stale data becomes unknown."""
    from omnigent.host.memory_pressure import (
        unknown_memory_pressure_dict,
        valid_memory_pressure_dict,
    )
    from omnigent.host.presence import (
        normalize_presence_dict,
        unknown_presence_dict,
        valid_active_cpu_share,
    )

    fallback: dict[str, Any] = {
        "schema_version": HOST_LOAD_SCHEMA_VERSION,
        "schema": HOST_LOAD_SCHEMA_VERSION,
        "host_id": "",
        "sampled_at": utc_iso(now),
        "reading_at": None,
        "cpu_count": None,
        "cpu_pct": {"10s": None, "60s": None},
        "load1": None,
        "load_equiv": None,
        "estimate": False,
        "load_per_core": None,
        "mem_pct": None,
        "level_basis": "load",
        "level": "unknown",
        "reason": None,
        "since": None,
        "lines": {"heavy": FACTORY_LINES.heavy, "new_session": FACTORY_LINES.new_session},
        "cpu_lines": {
            "heavy": FACTORY_CPU_LINES.heavy,
            "new_session": FACTORY_CPU_LINES.new_session,
        },
        "lines_synced_at": None,
        "gpu": None,
        "user_idle_s": None,
        "active_cpu_share": None,
        "presence": unknown_presence_dict(),
        "memory_pressure": unknown_memory_pressure_dict(),
        "path": str(path),
    }
    v1_required = {
        "schema",
        "host_id",
        "sampled_at",
        "reading_at",
        "cpu_count",
        "load1",
        "load_equiv",
        "estimate",
        "load_per_core",
        "mem_pct",
        "level",
        "reason",
        "lines",
        "lines_synced_at",
        "path",
    }
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict) or not v1_required <= payload.keys():
            return fallback, False
        raw_schema = payload.get("schema_version", payload["schema"])
        if isinstance(raw_schema, bool) or raw_schema not in (1, HOST_LOAD_SCHEMA_VERSION):
            return fallback, False
        if (
            isinstance(payload["schema"], bool)
            or payload["schema"] != raw_schema
            or not isinstance(payload["host_id"], str)
            or payload["level"] not in LEVELS
            or (payload["reason"] is not None and payload["reason"] not in LOAD_REASONS)
            or not isinstance(payload["estimate"], bool)
        ):
            return fallback, False
        for key in ("load1", "load_equiv", "load_per_core", "mem_pct", "cpu_count"):
            if not _valid_optional_nonneg(payload[key]):
                return fallback, False
        if not _valid_optional_pct(payload["mem_pct"]):
            return fallback, False
        cores = payload["cpu_count"]
        if cores is not None and (not isinstance(cores, int) or cores <= 0):
            return fallback, False
        lines = payload["lines"]
        if not isinstance(lines, dict):
            return fallback, False
        LoadLines(lines["heavy"], lines["new_session"], FACTORY_LINES.mem_pct)
        if not (
            _valid_aware_iso(payload["sampled_at"], allow_none=False)
            and _valid_aware_iso(payload["reading_at"], allow_none=True)
            and _valid_aware_iso(payload["lines_synced_at"], allow_none=True)
        ):
            return fallback, False

        if raw_schema == HOST_LOAD_SCHEMA_VERSION:
            cpu_pct = payload.get("cpu_pct")
            if (
                not isinstance(cpu_pct, dict)
                or set(cpu_pct) != {"10s", "60s"}
                or not _valid_optional_pct(cpu_pct["10s"])
                or not _valid_optional_pct(cpu_pct["60s"])
            ):
                return fallback, False
            basis = payload.get("level_basis")
            if basis not in LOAD_BASES:
                return fallback, False
            if not _valid_aware_iso(payload.get("since"), allow_none=True):
                return fallback, False
            cpu_lines = payload.get("cpu_lines")
            if not isinstance(cpu_lines, dict):
                return fallback, False
            CpuLoadLines(cpu_lines["heavy"], cpu_lines["new_session"], FACTORY_CPU_LINES.mem_pct)
            if not _valid_optional_gpu(payload.get("gpu")):
                return fallback, False
            if not _valid_optional_nonneg(payload.get("user_idle_s")):
                return fallback, False
        else:
            # Normalize schema v1 payloads with v2 defaults so callers see one shape.
            payload.setdefault("schema_version", 1)
            payload.setdefault("cpu_pct", {"10s": None, "60s": None})
            payload.setdefault("level_basis", "load")
            payload.setdefault("since", None)
            payload.setdefault(
                "cpu_lines",
                {
                    "heavy": FACTORY_CPU_LINES.heavy,
                    "new_session": FACTORY_CPU_LINES.new_session,
                },
            )
            payload.setdefault("gpu", None)
            payload.setdefault("user_idle_s", None)

        # Optional additive object: absent on older writers, validated when present.
        raw_pressure = payload.get("memory_pressure")
        if raw_pressure is not None and not valid_memory_pressure_dict(raw_pressure):
            return fallback, False
        reading = payload["reading_at"]
        age = now - datetime.fromisoformat(reading).timestamp() if reading else math.inf
        fresh = payload["level"] != "unknown" and 0 <= age <= MAX_READING_AGE_S
        sampled_raw = payload.get("sampled_at")
        sampled_age = (
            now - datetime.fromisoformat(sampled_raw).timestamp()
            if isinstance(sampled_raw, str)
            else math.inf
        )
        file_fresh = 0 <= sampled_age <= MAX_READING_AGE_S
        payload["presence"] = (
            normalize_presence_dict(payload.get("presence"), now=now)
            if file_fresh
            else unknown_presence_dict()
        )
        raw_share = payload.get("active_cpu_share")
        payload["active_cpu_share"] = (
            valid_active_cpu_share(raw_share) if file_fresh and raw_share is not None else None
        )
        payload["memory_pressure"] = (
            raw_pressure
            if file_fresh and raw_pressure is not None
            else unknown_memory_pressure_dict()
        )
        payload["path"] = str(path)
        if not fresh:
            payload.update(level="unknown", reason=None, since=None)
        return payload, fresh
    except (OSError, ValueError, TypeError, KeyError, OverflowError):
        return fallback, False
