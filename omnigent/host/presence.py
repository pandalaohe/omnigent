"""Host user-presence state machine and payload normalization.

Classifies whole-machine user presence from generic OS signals (input idle,
display-required assertions, lock screen) plus an optional generic
``run/host-status.d/live-play.json`` hook. Escalates immediately on the 1 Hz
tick (<= 2 s to ``host-load.json``), de-escalates after 5 min, and enforces a
minimum 60 s dwell per state.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal, cast

from omnigent.host.load_level import MAX_READING_AGE_S, utc_iso

PresenceMode = Literal["active", "away", "live_play", "unknown"]

PRESENCE_MODES: frozenset[str] = frozenset({"active", "away", "live_play", "unknown"})

AWAY_IDLE_THRESHOLD_S = 300.0
DEESCALATE_HOLD_S = 300.0
MIN_STATE_DWELL_S = 60.0
PRESENCE_MAX_AGE_S = MAX_READING_AGE_S
LIVE_PLAY_MAX_TTL_S = 60.0
DEFAULT_ACTIVE_CPU_SHARE = 50.0
_CLOCK_SUSPEND_SKEW_S = 60.0

_STATE_RANK: dict[PresenceMode, int] = {
    "away": 0,
    "active": 1,
    "live_play": 2,
}


@dataclass(frozen=True)
class PresenceSignals:
    """Raw point-in-time signals evaluated on each 1 Hz presence tick."""

    user_idle_s: float | None
    display_required: bool | None
    session_locked: bool | None
    live_play: bool
    live_play_reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "user_idle_s": self.user_idle_s,
            "display_required": self.display_required,
            "session_locked": self.session_locked,
            "live_play": self.live_play,
            "live_play_reason": self.live_play_reason,
        }


@dataclass(frozen=True)
class PresenceSnapshot:
    """Published presence state plus timestamps and contributing signals."""

    state: PresenceMode
    since: str | None
    reading_at: str | None
    signals: PresenceSignals

    def to_dict(self) -> dict[str, Any]:
        return {
            "state": self.state,
            "since": self.since,
            "reading_at": self.reading_at,
            "signals": self.signals.to_dict(),
        }


def unknown_presence_dict() -> dict[str, Any]:
    """Return the fail-open presence payload used when data is missing or stale."""
    return {
        "state": "unknown",
        "since": None,
        "reading_at": None,
        "signals": None,
    }


def _parse_aware_iso(value: object) -> float | None:
    if not isinstance(value, str):
        return None
    try:
        stamp = datetime.fromisoformat(value)
    except (ValueError, TypeError):
        return None
    if stamp.utcoffset() is None:
        return None
    try:
        return stamp.timestamp()
    except (OverflowError, OSError, ValueError):
        return None


def _normalize_signals_dict(raw: object) -> dict[str, Any] | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        return None
    idle = raw.get("user_idle_s")
    idle_out: float | None
    if idle is None:
        idle_out = None
    elif isinstance(idle, bool) or not isinstance(idle, (int, float)):
        return None
    else:
        try:
            idle_f = float(idle)
        except OverflowError:
            return None
        if not math.isfinite(idle_f) or idle_f < 0.0:
            return None
        idle_out = idle_f
    disp = raw.get("display_required")
    if disp is not None and not isinstance(disp, bool):
        return None
    locked = raw.get("session_locked")
    if locked is not None and not isinstance(locked, bool):
        return None
    live_play = raw.get("live_play")
    if not isinstance(live_play, bool):
        return None
    reason = raw.get("live_play_reason")
    if reason is not None and not isinstance(reason, str):
        return None
    return {
        "user_idle_s": idle_out,
        "display_required": disp,
        "session_locked": locked,
        "live_play": live_play,
        "live_play_reason": reason,
    }


def normalize_presence_dict(raw: object, *, now: float) -> dict[str, Any]:
    """Validate and freshness-check a serialized ``presence`` dict; fail open to unknown."""
    if not isinstance(raw, dict):
        return unknown_presence_dict()
    state = raw.get("state")
    if not isinstance(state, str) or state not in PRESENCE_MODES:
        return unknown_presence_dict()
    reading_raw = raw.get("reading_at")
    reading_ts = _parse_aware_iso(reading_raw)
    if reading_ts is None or not 0.0 <= now - reading_ts <= PRESENCE_MAX_AGE_S:
        return unknown_presence_dict()
    since_raw = raw.get("since")
    if state == "unknown":
        since_out: str | None = None
    else:
        since_ts = _parse_aware_iso(since_raw)
        if since_ts is None or since_ts > reading_ts:
            return unknown_presence_dict()
        since_out = cast(str, since_raw)
    signals = _normalize_signals_dict(raw.get("signals"))
    if raw.get("signals") is not None and signals is None:
        return unknown_presence_dict()
    return {
        "state": state,
        "since": since_out,
        "reading_at": cast(str, reading_raw),
        "signals": signals,
    }


def valid_active_cpu_share(value: object) -> float | None:
    """Validate a configured active-state CPU ceiling in ``(0, 100]`` preserving precision."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        if not 0 < value <= 100:
            return None
        return float(value)
    if isinstance(value, float):
        if not math.isfinite(value) or not 0.0 < value <= 100.0:
            return None
        return value
    return None


class PresenceState:
    """Stateful presence classifier with immediate escalation and 5 min de-escalation."""

    def __init__(self) -> None:
        self.state: PresenceMode = "unknown"
        self.since: str | None = None
        self.reading_at: float | None = None
        self._since_wall: float | None = None
        self._entered_mono: float | None = None
        self._prev_mono: float | None = None
        self._prev_wall: float | None = None
        self._last_display_active_mono: float | None = None
        self._last_live_play_mono: float | None = None
        self._unknown_since_mono: float | None = None

    def _reset_timers(self) -> None:
        self.state = "unknown"
        self.since = None
        self.reading_at = None
        self._since_wall = None
        self._entered_mono = None
        self._last_display_active_mono = None
        self._last_live_play_mono = None
        self._unknown_since_mono = None

    def _enter_state(self, new_state: PresenceMode, now_mono: float, now_wall: float) -> None:
        self.state = new_state
        if new_state == "unknown":
            self.since = None
            self._since_wall = None
            self._entered_mono = None
        else:
            self.since = utc_iso(now_wall)
            self._since_wall = now_wall
            self._entered_mono = now_mono

    def step(
        self,
        now_mono: float,
        now_wall: float,
        signals: PresenceSignals,
    ) -> tuple[PresenceSnapshot, bool]:
        """Advance presence state by one tick; returns ``(snapshot, state_changed)``."""
        prev_state = self.state
        if self._prev_mono is not None and self._prev_wall is not None:
            mono_dt = now_mono - self._prev_mono
            wall_dt = now_wall - self._prev_wall
            if (
                mono_dt < 0.0
                or mono_dt > PRESENCE_MAX_AGE_S
                or wall_dt > PRESENCE_MAX_AGE_S
                or (wall_dt - mono_dt) > _CLOCK_SUSPEND_SKEW_S
                or wall_dt < -_CLOCK_SUSPEND_SKEW_S
            ):
                # Suspend/resume (incl. macOS sleep where monotonic pauses), long stall,
                # or large backward clock jump: drop stale dwell and re-initialize cleanly.
                self._reset_timers()

        self._prev_mono = now_mono
        self._prev_wall = now_wall
        idle_val = signals.user_idle_s
        idle_f: float | None = None
        if idle_val is not None and not isinstance(idle_val, bool):
            try:
                cand = float(idle_val)
            except (OverflowError, TypeError, ValueError):
                cand = math.nan
            if math.isfinite(cand) and cand >= 0.0:
                idle_f = cand
        idle_valid = idle_f is not None
        display_active = bool(signals.display_required) and not bool(signals.session_locked)

        raw: PresenceMode
        if signals.live_play:
            raw = "live_play"
            self._last_live_play_mono = now_mono
            if display_active:
                self._last_display_active_mono = now_mono
        elif not idle_valid:
            raw = "unknown"
        else:
            assert idle_f is not None
            if display_active:
                self._last_display_active_mono = now_mono
            quiet_s = (
                idle_f
                if self._last_display_active_mono is None
                else min(idle_f, max(0.0, now_mono - self._last_display_active_mono))
            )
            raw = "active" if (display_active or quiet_s < AWAY_IDLE_THRESHOLD_S) else "away"

        if raw == "unknown":
            if self.state == "live_play":
                # Headless host whose live-play hook cleared: honor 5 min de-escalation.
                self.reading_at = now_wall
                dwell_s = (
                    0.0 if self._entered_mono is None else max(0.0, now_mono - self._entered_mono)
                )
                lp_quiet = (
                    0.0
                    if self._last_live_play_mono is None
                    else max(0.0, now_mono - self._last_live_play_mono)
                )
                if lp_quiet >= DEESCALATE_HOLD_S and dwell_s >= MIN_STATE_DWELL_S:
                    self._enter_state("unknown", now_mono, now_wall)
            elif self.state != "unknown":
                if self._unknown_since_mono is None:
                    self._unknown_since_mono = now_mono
                if (
                    now_mono - self._unknown_since_mono > PRESENCE_MAX_AGE_S
                    or self.reading_at is None
                    or not 0.0 <= now_wall - self.reading_at <= PRESENCE_MAX_AGE_S
                ):
                    self._enter_state("unknown", now_mono, now_wall)
        else:
            self._unknown_since_mono = None
            self.reading_at = now_wall
            if self.state == "unknown":
                self._enter_state(raw, now_mono, now_wall)
            elif _STATE_RANK[raw] > _STATE_RANK[self.state]:
                # Escalate immediately, preempting dwell.
                self._enter_state(raw, now_mono, now_wall)
            elif _STATE_RANK[raw] < _STATE_RANK[self.state]:
                dwell_s = (
                    0.0 if self._entered_mono is None else max(0.0, now_mono - self._entered_mono)
                )
                if self.state == "live_play":
                    lp_quiet = (
                        0.0
                        if self._last_live_play_mono is None
                        else max(0.0, now_mono - self._last_live_play_mono)
                    )
                    if lp_quiet >= DEESCALATE_HOLD_S and dwell_s >= MIN_STATE_DWELL_S:
                        self._enter_state(raw, now_mono, now_wall)
                elif self.state == "active" and raw == "away" and dwell_s >= MIN_STATE_DWELL_S:
                    self._enter_state("away", now_mono, now_wall)

        # Keep since <= reading_at even across small backward NTP wall-clock steps.
        if (
            self.state != "unknown"
            and self.reading_at is not None
            and (self._since_wall is None or self.reading_at < self._since_wall)
        ):
            self._since_wall = self.reading_at
            self.since = utc_iso(self.reading_at)

        snapshot = PresenceSnapshot(
            state=self.state,
            since=self.since if self.state != "unknown" else None,
            reading_at=utc_iso(self.reading_at) if self.reading_at is not None else None,
            signals=signals,
        )
        return snapshot, self.state != prev_state
