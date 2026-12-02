"""Tests for host presence state machine, OS display/lock probes, live-play hook, and config."""

from __future__ import annotations

import contextlib
import ctypes
import json
import os
import stat
import sys
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from omnigent.host import host_telemetry
from omnigent.host.identity import load_active_cpu_share
from omnigent.host.presence import (
    AWAY_IDLE_THRESHOLD_S,
    DEESCALATE_HOLD_S,
    DEFAULT_ACTIVE_CPU_SHARE,
    MIN_STATE_DWELL_S,
    PRESENCE_MAX_AGE_S,
    PresenceSignals,
    PresenceState,
    normalize_presence_dict,
)


def _utc_iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, UTC).isoformat()


def test_presence_escalation_is_immediate_and_preempts_dwell() -> None:
    """away -> active and active -> live_play escalate on the same tick (<= 2 s)."""
    state = PresenceState()
    t_mono, t_wall = 1000.0, 1_800_000_000.0

    # Start unattended -> away immediately.
    snap, changed = state.step(
        t_mono,
        t_wall,
        PresenceSignals(
            user_idle_s=600.0, display_required=False, session_locked=False, live_play=False
        ),
    )
    assert snap.state == "away"
    assert snap.since == _utc_iso(t_wall)
    assert changed is True

    # 5 s later (< 60 s dwell), user moves mouse -> active immediately.
    snap, changed = state.step(
        t_mono + 5.0,
        t_wall + 5.0,
        PresenceSignals(
            user_idle_s=0.0, display_required=False, session_locked=False, live_play=False
        ),
    )
    assert snap.state == "active"
    assert snap.since == _utc_iso(t_wall + 5.0)
    assert changed is True

    # 3 s later (< 60 s dwell), live-play starts -> live_play immediately.
    snap, changed = state.step(
        t_mono + 8.0,
        t_wall + 8.0,
        PresenceSignals(
            user_idle_s=3.0,
            display_required=True,
            session_locked=False,
            live_play=True,
            live_play_reason="game.exe",
        ),
    )
    assert snap.state == "live_play"
    assert snap.since == _utc_iso(t_wall + 8.0)
    assert snap.signals.live_play_reason == "game.exe"
    assert changed is True


def test_presence_active_to_away_at_5_min_without_double_delay() -> None:
    """Stopping input enters away at exact 5 min (300 s), not 10 min."""
    state = PresenceState()
    t_mono, t_wall = 2000.0, 1_800_000_000.0

    snap, _ = state.step(
        t_mono,
        t_wall,
        PresenceSignals(
            user_idle_s=0.0, display_required=False, session_locked=False, live_play=False
        ),
    )
    assert snap.state == "active"

    # Periodic tick at 150 s (avoiding >180 s stall reset) and 299 s idle: still active.
    for dt in (150.0, 299.0):
        snap, changed = state.step(
            t_mono + dt,
            t_wall + dt,
            PresenceSignals(
                user_idle_s=dt, display_required=False, session_locked=False, live_play=False
            ),
        )
        assert snap.state == "active"
        assert changed is False

    # At 300 s idle (>= 60 s dwell), transitions directly to away.
    snap, changed = state.step(
        t_mono + AWAY_IDLE_THRESHOLD_S,
        t_wall + AWAY_IDLE_THRESHOLD_S,
        PresenceSignals(
            user_idle_s=AWAY_IDLE_THRESHOLD_S,
            display_required=False,
            session_locked=False,
            live_play=False,
        ),
    )
    assert snap.state == "away"
    assert snap.since == _utc_iso(t_wall + AWAY_IDLE_THRESHOLD_S)
    assert changed is True


def test_presence_display_required_overrides_idle_and_lock_suppresses_it() -> None:
    """Display-required keeps active with 5 min post-clear grace; lock suppresses it."""
    state = PresenceState()
    t_mono, t_wall = 3000.0, 1_800_000_000.0

    # Watching a 30-min video with no input -> stays active.
    snap, _ = state.step(
        t_mono,
        t_wall,
        PresenceSignals(
            user_idle_s=1800.0, display_required=True, session_locked=False, live_play=False
        ),
    )
    assert snap.state == "active"

    # Video ends (display_required clears) while idle is already 1801 s -> 5 min grace.
    snap, changed = state.step(
        t_mono + 1.0,
        t_wall + 1.0,
        PresenceSignals(
            user_idle_s=1801.0, display_required=False, session_locked=False, live_play=False
        ),
    )
    assert snap.state == "active"
    assert changed is False

    # Periodic ticks up to 299 s after display_required cleared -> still active.
    for dt in (150.0, 299.0):
        snap, _ = state.step(
            t_mono + dt,
            t_wall + dt,
            PresenceSignals(
                user_idle_s=1800.0 + dt,
                display_required=False,
                session_locked=False,
                live_play=False,
            ),
        )
        assert snap.state == "active"

    # 300 s after display_required cleared -> transitions to away.
    snap, changed = state.step(
        t_mono + 300.0,
        t_wall + 300.0,
        PresenceSignals(
            user_idle_s=2100.0, display_required=False, session_locked=False, live_play=False
        ),
    )
    assert snap.state == "away"
    assert changed is True

    # New state machine: display_required=True while session_locked=True does NOT hold active.
    locked_state = PresenceState()
    snap, _ = locked_state.step(
        t_mono,
        t_wall,
        PresenceSignals(
            user_idle_s=400.0, display_required=True, session_locked=True, live_play=False
        ),
    )
    assert snap.state == "away"


def test_presence_live_play_deescalates_after_5_min_and_enforces_60s_dwell() -> None:
    """live_play holds 5 min after hook clears, cancels on resume, next state dwells >= 60s."""
    state = PresenceState()
    t_mono, t_wall = 4000.0, 1_800_000_000.0

    snap, _ = state.step(
        t_mono,
        t_wall,
        PresenceSignals(
            user_idle_s=0.0,
            display_required=True,
            session_locked=False,
            live_play=True,
            live_play_reason="demo.exe",
        ),
    )
    assert snap.state == "live_play"

    # Hook clears for 120 s -> still live_play.
    snap, _ = state.step(
        t_mono + 120.0,
        t_wall + 120.0,
        PresenceSignals(
            user_idle_s=10.0, display_required=False, session_locked=False, live_play=False
        ),
    )
    assert snap.state == "live_play"

    # Hook resumes at +121 s -> resets de-escalation timer.
    snap, _ = state.step(
        t_mono + 121.0,
        t_wall + 121.0,
        PresenceSignals(
            user_idle_s=0.0,
            display_required=True,
            session_locked=False,
            live_play=True,
            live_play_reason="demo.exe",
        ),
    )
    assert snap.state == "live_play"

    # Hook clears again; periodic ticks through 299 s after last live_play tick -> still live_play.
    for dt in (150.0, 299.0):
        snap, _ = state.step(
            t_mono + 121.0 + dt,
            t_wall + 121.0 + dt,
            PresenceSignals(
                user_idle_s=max(0.0, dt - 4.0),
                display_required=False,
                session_locked=False,
                live_play=False,
            ),
        )
        assert snap.state == "live_play"

    # 300 s after last live_play tick (+421 s), idle=296 s -> transitions live_play -> active.
    t_exit = t_mono + 121.0 + DEESCALATE_HOLD_S
    w_exit = t_wall + 121.0 + DEESCALATE_HOLD_S
    snap, changed = state.step(
        t_exit,
        w_exit,
        PresenceSignals(
            user_idle_s=296.0, display_required=False, session_locked=False, live_play=False
        ),
    )
    assert snap.state == "active"
    assert changed is True

    # 10 s later idle >= 300 s, but active dwell is only 10 s < 60 s -> stays active.
    snap, changed = state.step(
        t_exit + 10.0,
        w_exit + 10.0,
        PresenceSignals(
            user_idle_s=306.0, display_required=False, session_locked=False, live_play=False
        ),
    )
    assert snap.state == "active"
    assert changed is False

    # Once active dwell reaches 60 s -> transitions active -> away.
    snap, changed = state.step(
        t_exit + MIN_STATE_DWELL_S,
        w_exit + MIN_STATE_DWELL_S,
        PresenceSignals(
            user_idle_s=356.0, display_required=False, session_locked=False, live_play=False
        ),
    )
    assert snap.state == "away"
    assert changed is True


def test_presence_transient_probe_error_and_suspend_resume_gap() -> None:
    """Single unreadable tick does not flap; > 180 s unreadable fails open; wake re-initializes."""
    state = PresenceState()
    t_mono, t_wall = 5000.0, 1_800_000_000.0

    snap, _ = state.step(
        t_mono,
        t_wall,
        PresenceSignals(
            user_idle_s=5.0, display_required=False, session_locked=False, live_play=False
        ),
    )
    assert snap.state == "active"

    # One transient unreadable probe keeps active.
    snap, changed = state.step(
        t_mono + 10.0,
        t_wall + 10.0,
        PresenceSignals(
            user_idle_s=None, display_required=None, session_locked=None, live_play=False
        ),
    )
    assert snap.state == "active"
    assert changed is False

    # Continuously unreadable past PRESENCE_MAX_AGE_S -> fail open to unknown.
    snap, changed = state.step(
        t_mono + PRESENCE_MAX_AGE_S + 20.0,
        t_wall + PRESENCE_MAX_AGE_S + 20.0,
        PresenceSignals(
            user_idle_s=None, display_required=None, session_locked=None, live_play=False
        ),
    )
    assert snap.state == "unknown"
    assert snap.since is None
    assert changed is True

    # After a long suspend/resume gap (> 180 s), fresh post-wake reading takes effect cleanly.
    snap, changed = state.step(
        t_mono + 1000.0,
        t_wall + 1000.0,
        PresenceSignals(
            user_idle_s=0.0, display_required=False, session_locked=False, live_play=False
        ),
    )
    assert snap.state == "active"
    assert changed is True


def test_windows_display_required_ignores_es_system_required_and_checks_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Windows probe checks strictly ES_DISPLAY_REQUIRED (0x2), never ES_SYSTEM_REQUIRED (0x1)."""
    state_val = {"v": 0x1, "rc": 0}
    quns_val = {"v": 5, "hr": 0}

    class _FakePowrProf:
        def CallNtPowerInformation(
            self, level: int, _in_buf: object, _in_len: int, out_buf: object, _out_len: int
        ) -> int:
            assert level == 16
            ctypes.cast(out_buf, ctypes.POINTER(ctypes.c_uint32))[0] = state_val["v"]
            return state_val["rc"]

    class _FakeShell32:
        def SHQueryUserNotificationState(self, out_buf: object) -> int:
            ctypes.cast(out_buf, ctypes.POINTER(ctypes.c_int))[0] = quns_val["v"]
            return quns_val["hr"]

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(
        host_telemetry,
        "_load_windows_presence_dlls",
        lambda: (_FakePowrProf(), _FakeShell32()),
    )

    # ES_SYSTEM_REQUIRED (0x1) alone must NOT set display_required.
    assert host_telemetry.read_display_required_and_lock() == (False, False)

    # ES_SYSTEM_REQUIRED | ES_DISPLAY_REQUIRED (0x3) sets display_required=True.
    state_val["v"] = 0x3
    assert host_telemetry.read_display_required_and_lock() == (True, False)

    # QUNS_NOT_PRESENT (1) marks session_locked=True.
    quns_val["v"] = 1
    assert host_telemetry.read_display_required_and_lock() == (True, True)

    # API error degrades cleanly to None.
    state_val["rc"] = -1
    quns_val["hr"] = -1
    assert host_telemetry.read_display_required_and_lock() == (None, None)


def test_macos_display_required_probe_uses_iopm_assertions_and_releases(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """macOS probe queries IOPMCopyAssertionsStatus and releases every CF reference."""
    counts: dict[bytes, int] = {b"PreventUserIdleDisplaySleep": 0, b"UserIsActive": 0}
    released: list[int] = []
    next_id = {"n": 100}
    str_table: dict[int, bytes] = {}
    num_table: dict[int, int] = {}

    class _FakeIOKit:
        def IOPMCopyAssertionsStatus(self, out_ptr: object) -> int:
            ctypes.cast(out_ptr, ctypes.POINTER(ctypes.c_void_p))[0] = 42
            return 0

    class _FakeCF:
        def CFStringCreateWithCString(self, _alloc: object, raw: bytes, _enc: int) -> int:
            next_id["n"] += 1
            ref = next_id["n"]
            str_table[ref] = raw
            return ref

        def CFDictionaryGetValue(self, dict_ref: int, key_ref: int) -> int | None:
            assert dict_ref == 42
            key = str_table[key_ref]
            if key not in counts:
                return None
            next_id["n"] += 1
            ref = next_id["n"]
            num_table[ref] = counts[key]
            return ref

        def CFNumberGetValue(self, num_ref: int, _num_type: int, out_ptr: object) -> bool:
            ctypes.cast(out_ptr, ctypes.POINTER(ctypes.c_int64))[0] = num_table[num_ref]
            return True

        def CFRelease(self, ref: int) -> None:
            released.append(ref)

    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(host_telemetry, "_load_macos_idle_libs", lambda: (_FakeIOKit(), _FakeCF()))

    assert host_telemetry.read_display_required_and_lock() == (False, None)
    assert 42 in released

    counts[b"PreventUserIdleDisplaySleep"] = 1
    assert host_telemetry.read_display_required_and_lock() == (True, None)


def test_live_play_hook_reader_validates_caches_expires_and_never_creates_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """live-play.json reader honors contract, caps TTL <= 60s, expires on cache hit, skips bad."""
    now = 1_800_000_000.0
    cache = host_telemetry.LivePlayHookCache()
    hook_dir = tmp_path / "run" / "host-status.d"

    # Missing dir -> inactive and never creates directory.
    assert cache.read(tmp_path, now=now) == (False, None, None)
    assert not hook_dir.exists()

    hook_dir.mkdir(parents=True)
    hook_path = hook_dir / "live-play.json"

    # Valid entry (TTL 30 s) -> active and cached.
    hook_path.write_text(
        json.dumps(
            {
                "label": "live_play",
                "value": "on",
                "reason": "eldenring.exe",
                "since": _utc_iso(now - 5),
                "expires_at": _utc_iso(now + 30),
            }
        ),
        encoding="utf-8",
    )
    assert cache.read(tmp_path, now=now) == (True, "eldenring.exe", _utc_iso(now - 5))

    # Cache hit still expires when wall clock passes expires_at.
    assert cache.read(tmp_path, now=now + 31.0) == (False, None, None)

    # Excessive TTL (> 60 s) is rejected fail-open.
    hook_path.write_text(
        json.dumps(
            {
                "label": "live_play",
                "value": "on",
                "reason": "wedged",
                "since": _utc_iso(now),
                "expires_at": _utc_iso(now + 3600),
            }
        ),
        encoding="utf-8",
    )
    assert cache.read(tmp_path, now=now) == (False, None, None)

    # Wrong value ("off") -> inactive.
    hook_path.write_text(
        json.dumps(
            {
                "label": "live_play",
                "value": "off",
                "expires_at": _utc_iso(now + 20),
            }
        ),
        encoding="utf-8",
    )
    assert cache.read(tmp_path, now=now) == (False, None, None)

    # Symlink / reparse point -> skipped cleanly.
    hook_path.unlink()
    real_target = tmp_path / "other.json"
    real_target.write_text(
        json.dumps({"label": "live_play", "value": "on", "expires_at": _utc_iso(now + 20)}),
        encoding="utf-8",
    )
    with contextlib.suppress(OSError):
        hook_path.symlink_to(real_target)
        assert cache.read(tmp_path, now=now) == (False, None, None)
        hook_path.unlink()

    # Non-regular fstat (simulated FIFO) -> skipped.
    hook_path.write_text(
        json.dumps({"label": "live_play", "value": "on", "expires_at": _utc_iso(now + 20)}),
        encoding="utf-8",
    )
    orig_fstat = os.fstat
    monkeypatch.setattr(
        host_telemetry.os,
        "fstat",
        lambda _fd: SimpleNamespace(st_mode=stat.S_IFIFO | 0o600, st_size=0),
    )
    try:
        assert cache.read(tmp_path, now=now) == (False, None, None)
    finally:
        monkeypatch.setattr(host_telemetry.os, "fstat", orig_fstat)


def test_load_active_cpu_share_defaults_validates_and_falls_back(tmp_path: Path) -> None:
    """host.active_cpu_share defaults to 50.0, accepts (0, 100], falls back on invalid YAML/val."""
    cfg = tmp_path / "config.yaml"
    assert load_active_cpu_share(cfg) == DEFAULT_ACTIVE_CPU_SHARE

    cfg.write_text("host:\n  active_cpu_share: 65\n", encoding="utf-8")
    assert load_active_cpu_share(cfg) == 65.0

    for bad in (
        "host:\n  active_cpu_share: 0\n",
        "host:\n  active_cpu_share: 105\n",
        "host:\n  active_cpu_share: true\n",
        "host:\n  active_cpu_share: 'fifty'\n",
        ":::not-yaml:::\n[",
    ):
        cfg.write_text(bad, encoding="utf-8")
        assert load_active_cpu_share(cfg) == DEFAULT_ACTIVE_CPU_SHARE


def test_normalize_presence_dict_degrades_stale_or_invalid_to_unknown() -> None:
    """Stale presence.reading_at or malformed payload normalizes to state=unknown."""
    now = 1_800_000_000.0
    fresh = {
        "state": "active",
        "since": _utc_iso(now - 60),
        "reading_at": _utc_iso(now - 2),
        "signals": {
            "user_idle_s": 2.0,
            "display_required": False,
            "session_locked": False,
            "live_play": False,
            "live_play_reason": None,
        },
    }
    assert normalize_presence_dict(fresh, now=now)["state"] == "active"

    stale = {**fresh, "reading_at": _utc_iso(now - PRESENCE_MAX_AGE_S - 5)}
    assert normalize_presence_dict(stale, now=now)["state"] == "unknown"
    assert normalize_presence_dict(stale, now=now)["since"] is None

    assert normalize_presence_dict(None, now=now)["state"] == "unknown"
    assert normalize_presence_dict({"state": "bogus"}, now=now)["state"] == "unknown"
