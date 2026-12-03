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

    # Excessive TTL (> 60 s) is clamped to now + 60 s rather than ignored.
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
    assert cache.read(tmp_path, now=now) == (True, "wedged", _utc_iso(now))
    assert cache.read(tmp_path, now=now + 60.0) == (False, None, None)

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


def test_active_cpu_share_preserves_small_positive_precision_end_to_end(
    tmp_path: Path,
) -> None:
    """H1: small positive share (0.04) keeps precision through config, file, CLI, and wire."""
    from omnigent.host.frames import (
        HostResourceSnapshotFrame,
        ResourceMachine,
        decode_host_frame,
        encode_host_frame,
    )
    from omnigent.host.load_level import read_local_load
    from omnigent.host.presence import valid_active_cpu_share

    cfg = tmp_path / "config.yaml"
    cfg.write_text("host:\n  active_cpu_share: 0.04\n", encoding="utf-8")
    share = load_active_cpu_share(cfg)
    assert share == pytest.approx(0.04)
    assert valid_active_cpu_share(share) == pytest.approx(0.04)

    frame = HostResourceSnapshotFrame(
        sampled_at="2026-12-02T15:50:00+00:00",
        interval_s=60,
        machine=ResourceMachine(
            cpu_pct=10.0,
            mem_used=512,
            mem_total=1024,
            disk_used=10,
            disk_total=20,
            load1=None,
        ),
        processes=[],
        runner_count=0,
        sampler_cpu_ms=0.5,
        monitor_rss_delta=0,
        active_cpu_share=share,
    )
    decoded = decode_host_frame(encode_host_frame(frame))
    assert isinstance(decoded, HostResourceSnapshotFrame)
    assert decoded.active_cpu_share == pytest.approx(0.04)

    now = 1_800_000_000.0
    load_path = tmp_path / "run" / "host-load.json"
    load_path.parent.mkdir(parents=True, exist_ok=True)
    load_path.write_text(
        json.dumps(
            {
                "schema_version": 2,
                "schema": 2,
                "host_id": "11111111111111111111111111111111",
                "sampled_at": _utc_iso(now),
                "reading_at": _utc_iso(now),
                "cpu_count": 8,
                "cpu_pct": {"10s": 10.0, "60s": 10.0},
                "load1": None,
                "load_equiv": None,
                "estimate": False,
                "load_per_core": None,
                "mem_pct": 50.0,
                "level_basis": "cpu",
                "level": "spare",
                "reason": None,
                "since": _utc_iso(now - 30),
                "lines": {"heavy": 4.0, "new_session": 5.0},
                "cpu_lines": {"heavy": 85.0, "new_session": 95.0},
                "lines_synced_at": None,
                "gpu": None,
                "user_idle_s": 0.0,
                "active_cpu_share": share,
                "presence": {
                    "state": "active",
                    "since": _utc_iso(now - 30),
                    "reading_at": _utc_iso(now),
                    "signals": None,
                },
                "path": str(load_path),
            }
        ),
        encoding="utf-8",
    )
    payload, fresh = read_local_load(load_path, now=now)
    assert fresh is True
    assert payload["active_cpu_share"] == pytest.approx(0.04)


def test_invalid_config_utf8_and_huge_int_fallback_without_breaking_publish(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """H2: invalid UTF-8 and huge YAML int fall back to 50.0 without aborting telemetry."""
    from omnigent.host import connect as connect_mod
    from omnigent.host.connect import HostProcess
    from omnigent.host.identity import HostIdentity

    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path))
    cfg = tmp_path / "config.yaml"

    # Invalid UTF-8 bytes.
    cfg.write_bytes(b"\xff\xfe\x80\x81host:\n  active_cpu_share: 60\n")
    assert load_active_cpu_share(cfg) == DEFAULT_ACTIVE_CPU_SHARE

    # Huge YAML integer that would raise OverflowError on float().
    cfg.write_text(f"host:\n  active_cpu_share: {'9' * 400}\n", encoding="utf-8")
    assert load_active_cpu_share(cfg) == DEFAULT_ACTIVE_CPU_SHARE

    # Start host with valid config, then corrupt config.yaml mid-run (bad UTF-8 and huge int).
    cfg.write_text("host:\n  active_cpu_share: 60\n", encoding="utf-8")
    host = HostProcess(
        identity=HostIdentity(host_id="host_h2_test", name="h2-host"),
        server_url="http://localhost:8000",
        config_path=cfg,
    )
    monkeypatch.setattr(connect_mod, "read_display_required_and_lock", lambda: (False, False))
    cfg.write_bytes(b"\xff\xfeinvalid-utf8")
    host._publish_local_load()
    load_path = tmp_path / "run" / "host-load.json"
    assert load_path.exists()
    published = json.loads(load_path.read_text(encoding="utf-8"))
    assert published["active_cpu_share"] == DEFAULT_ACTIVE_CPU_SHARE

    # Huge YAML integer mid-run also falls back to 50.0 without aborting publish or snapshot.
    from omnigent.host.frames import HostResourceSnapshotFrame, decode_host_frame

    cfg.write_text(f"host:\n  active_cpu_share: {'9' * 400}\n", encoding="utf-8")
    host._publish_local_load()
    published_huge = json.loads(load_path.read_text(encoding="utf-8"))
    assert published_huge["active_cpu_share"] == DEFAULT_ACTIVE_CPU_SHARE
    snap_frame = decode_host_frame(
        host._sample_resource_snapshot({}, None, 60, publish=False, classify=False)
    )
    assert isinstance(snap_frame, HostResourceSnapshotFrame)
    assert snap_frame.active_cpu_share == DEFAULT_ACTIVE_CPU_SHARE


def test_presence_resets_on_mac_sleep_and_backward_wall_clock_step() -> None:
    """M1: paused monotonic across sleep resets live_play; backward wall keeps since<=reading."""
    state = PresenceState()
    t_mono, t_wall = 1000.0, 1_800_000_000.0

    # Enter live_play before sleep.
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

    # Simulate macOS sleep: monotonic advances only +1 s while wall clock advances +600 s.
    snap, _ = state.step(
        t_mono + 1.0,
        t_wall + 600.0,
        PresenceSignals(
            user_idle_s=600.0,
            display_required=False,
            session_locked=False,
            live_play=False,
        ),
    )
    assert snap.state == "away"

    # Backward wall-clock step: since must never be later than reading_at.
    state2 = PresenceState()
    snap_a, _ = state2.step(
        2000.0,
        1_800_000_500.0,
        PresenceSignals(
            user_idle_s=0.0, display_required=False, session_locked=False, live_play=False
        ),
    )
    assert snap_a.state == "active"
    snap_b, _ = state2.step(
        2001.0,
        1_800_000_380.0,
        PresenceSignals(
            user_idle_s=1.0, display_required=False, session_locked=False, live_play=False
        ),
    )
    assert snap_b.state == "active"
    assert snap_b.since is not None and snap_b.reading_at is not None
    assert datetime.fromisoformat(snap_b.since) <= datetime.fromisoformat(snap_b.reading_at)

    # normalize_presence_dict must reject inconsistent since > reading_at.
    bad_order = {
        "state": "active",
        "since": _utc_iso(1_800_000_500.0),
        "reading_at": _utc_iso(1_800_000_400.0),
        "signals": None,
    }
    assert normalize_presence_dict(bad_order, now=1_800_000_405.0)["state"] == "unknown"


def test_live_play_hook_monotonic_deadline_prevents_clock_rollback_revival(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """M1: backward wall-clock step cannot revive an expired live-play hook."""
    import time as time_mod

    hook_dir = tmp_path / "run" / "host-status.d"
    hook_dir.mkdir(parents=True)
    t0 = 1_800_000_000.0
    (hook_dir / "live-play.json").write_text(
        json.dumps(
            {
                "label": "live_play",
                "value": "on",
                "reason": "game.exe",
                "since": _utc_iso(t0 - 2),
                "expires_at": _utc_iso(t0 + 30),
            }
        ),
        encoding="utf-8",
    )

    mono_now = [500.0]
    monkeypatch.setattr(time_mod, "monotonic", lambda: mono_now[0])

    cache = host_telemetry.LivePlayHookCache()
    assert cache.read(tmp_path, now=t0)[0] is True

    # Advance past expiry (+35 s).
    mono_now[0] = 535.0
    assert cache.read(tmp_path, now=t0 + 35.0) == (False, None, None)

    # Wall clock steps backward to t0 + 10 s: expired hook version MUST NOT revive.
    mono_now[0] = 536.0
    assert cache.read(tmp_path, now=t0 + 10.0) == (False, None, None)


def test_live_play_hook_transient_lstat_preserves_deadline_and_expired_latch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R2 M1: transient lstat OSError treats tick as inactive without wiping deadline or latch."""
    import time as time_mod

    hook_dir = tmp_path / "run" / "host-status.d"
    hook_dir.mkdir(parents=True)
    hook_path = hook_dir / "live-play.json"
    t0 = 1_800_000_000.0
    hook_path.write_text(
        json.dumps(
            {
                "label": "live_play",
                "value": "on",
                "reason": "latch.exe",
                "since": _utc_iso(t0 - 2),
                "expires_at": _utc_iso(t0 + 30),
            }
        ),
        encoding="utf-8",
    )

    mono_now = [500.0]
    monkeypatch.setattr(time_mod, "monotonic", lambda: mono_now[0])
    real_lstat = host_telemetry.os.lstat
    fail_lstat = [False]

    def flaky_lstat(path: object, *args: object, **kwargs: object) -> object:
        if fail_lstat[0] and str(path).endswith("live-play.json"):
            raise PermissionError("transient lstat failure")
        return real_lstat(path, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(host_telemetry.os, "lstat", flaky_lstat)

    # (a) Expired latch survives a transient lstat error and still blocks wall-clock rollback.
    cache = host_telemetry.LivePlayHookCache()
    assert cache.read(tmp_path, now=t0)[0] is True
    mono_now[0] = 535.0
    assert cache.read(tmp_path, now=t0 + 35.0) == (False, None, None)
    fail_lstat[0] = True
    mono_now[0] = 536.0
    assert cache.read(tmp_path, now=t0 + 36.0) == (False, None, None)
    fail_lstat[0] = False
    mono_now[0] = 537.0
    assert cache.read(tmp_path, now=t0 + 10.0) == (False, None, None)

    # (b) Active deadline is not extended after a transient lstat error + backward wall step.
    cache2 = host_telemetry.LivePlayHookCache()
    mono_now[0] = 600.0
    assert cache2.read(tmp_path, now=t0)[0] is True  # deadline_mono = 630.0
    fail_lstat[0] = True
    mono_now[0] = 610.0
    assert cache2.read(tmp_path, now=t0 + 10.0) == (False, None, None)
    fail_lstat[0] = False
    # Wall stepped backward to t0 + 5 while mono reached 631 (> original 630 deadline).
    mono_now[0] = 631.0
    assert cache2.read(tmp_path, now=t0 + 5.0) == (False, None, None)


def test_live_play_hook_retries_transient_io_error_but_caches_parse_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """M2: transient OSError on read retries next tick; parse failure caches per stat key."""
    hook_dir = tmp_path / "run" / "host-status.d"
    hook_dir.mkdir(parents=True)
    hook = hook_dir / "live-play.json"
    now = 1_800_000_000.0
    hook.write_text(
        json.dumps(
            {
                "label": "live_play",
                "value": "on",
                "reason": "retry.exe",
                "since": _utc_iso(now - 2),
                "expires_at": _utc_iso(now + 30),
            }
        ),
        encoding="utf-8",
    )

    real_read = host_telemetry._read_bounded_regular_file
    calls = 0

    def flaky_read(path: Path, *, max_bytes: int) -> bytes | None:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise PermissionError("transient sharing violation")
        return real_read(path, max_bytes=max_bytes)

    monkeypatch.setattr(host_telemetry, "_read_bounded_regular_file", flaky_read)
    cache = host_telemetry.LivePlayHookCache()
    assert cache.read(tmp_path, now=now) == (False, None, None)
    # Same unchanged file (identical stat key) must retry and succeed on next tick.
    active, reason, _ = cache.read(tmp_path, now=now + 1.0)
    assert active is True
    assert reason == "retry.exe"
    assert calls == 2

    # Corrupt file: read succeeds, JSON parse fails -> cached miss without re-reading.
    hook.write_text("{corrupt-json", encoding="utf-8")
    parse_calls = 0

    def counting_read(path: Path, *, max_bytes: int) -> bytes | None:
        nonlocal parse_calls
        parse_calls += 1
        return real_read(path, max_bytes=max_bytes)

    monkeypatch.setattr(host_telemetry, "_read_bounded_regular_file", counting_read)
    assert cache.read(tmp_path, now=now + 2.0) == (False, None, None)
    assert cache.read(tmp_path, now=now + 3.0) == (False, None, None)
    assert parse_calls == 1


def test_normalize_presence_dict_contains_signal_numeric_overflow() -> None:
    """M3: oversized integer in signals.user_idle_s fails open without OverflowError."""
    now = 1_800_000_000.0
    huge_payload = {
        "state": "active",
        "since": _utc_iso(now - 10),
        "reading_at": _utc_iso(now - 1),
        "signals": {
            "user_idle_s": 10**400,
            "display_required": False,
            "session_locked": False,
            "live_play": False,
            "live_play_reason": None,
        },
    }
    assert normalize_presence_dict(huge_payload, now=now)["state"] == "unknown"


def test_live_play_far_future_expires_at_clamps_to_60s_logs_warning_and_sets_live_play(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """L1: far-future expires_at clamps to now+60s, logs one WARNING, and drives live_play."""
    import logging

    from omnigent.host.presence import LIVE_PLAY_MAX_TTL_S

    now = 1_800_000_000.0
    mono = 1000.0
    hook_dir = tmp_path / "run" / "host-status.d"
    hook_dir.mkdir(parents=True)
    (hook_dir / "live-play.json").write_text(
        json.dumps(
            {
                "label": "live_play",
                "value": "on",
                "reason": "far-future-game.exe",
                "since": _utc_iso(now),
                "expires_at": _utc_iso(now + 86_400),
            }
        ),
        encoding="utf-8",
    )

    cache = host_telemetry.LivePlayHookCache()
    with caplog.at_level(logging.WARNING, logger="omnigent.host.host_telemetry"):
        active, reason, since = cache.read(tmp_path, now=now, now_mono=mono)
        # Cached hit on the next tick must not emit a second warning.
        active_cached, reason_cached, _ = cache.read(
            tmp_path, now=now + 10.0, now_mono=mono + 10.0
        )

    assert active is True
    assert reason == "far-future-game.exe"
    assert since == _utc_iso(now)
    assert active_cached is True
    assert reason_cached == "far-future-game.exe"
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1

    state = PresenceState()
    snap, _ = state.step(
        mono,
        now,
        PresenceSignals(
            user_idle_s=600.0,
            display_required=False,
            session_locked=False,
            live_play=active,
            live_play_reason=reason,
        ),
    )
    assert snap.state == "live_play"
    assert snap.signals.live_play_reason == "far-future-game.exe"

    # Still live just before the clamped 60 s deadline, then expires at now + LIVE_PLAY_MAX_TTL_S.
    assert cache.read(
        tmp_path, now=now + LIVE_PLAY_MAX_TTL_S - 1.0, now_mono=mono + LIVE_PLAY_MAX_TTL_S - 1.0
    ) == (True, "far-future-game.exe", _utc_iso(now))
    assert cache.read(
        tmp_path, now=now + LIVE_PLAY_MAX_TTL_S, now_mono=mono + LIVE_PLAY_MAX_TTL_S
    ) == (False, None, None)
    # Expired latch stays closed on backward wall-clock step.
    assert cache.read(tmp_path, now=now + 10.0, now_mono=mono + LIVE_PLAY_MAX_TTL_S + 1.0) == (
        False,
        None,
        None,
    )
