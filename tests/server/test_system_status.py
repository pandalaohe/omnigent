"""Unit tests for the server-side system-status hub."""

from __future__ import annotations

import asyncio
import inspect
import json
import threading
import time
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest

from omnigent.host.frames import (
    CAP_LOAD_LEVEL_V1,
    CAP_RESOURCE_SNAPSHOT,
    HostResourceSnapshotFrame,
    LoadLevelReport,
    ResourceMachine,
    ResourceProcessRow,
)
from omnigent.server import system_status
from omnigent.server.system_status import SystemStatusHub

_GIB = 1024 * 1024 * 1024


def _frame(
    *,
    cpu_pct: float = 10.0,
    mem_used: int = 4 * _GIB,
    mem_total: int = 16 * _GIB,
    disk_used: int = 40,
    disk_total: int = 100,
    load1: float | None = 0.5,
    runner_count: int = 1,
    sampler_cpu_ms: float = 0.5,
    monitor_rss_delta: int = 1024,
    sessions: dict[str, float] | None = None,
    processes: list[ResourceProcessRow] | None = None,
) -> HostResourceSnapshotFrame:
    """Build a realistic-enough snapshot frame for hub tests."""
    if processes is None:
        session_cpu = {"conv_a": 1.0} if sessions is None else sessions
        processes = [
            ResourceProcessRow(
                pid=100 + index,
                ppid=99,
                name=f"proc{index}",
                role="child",
                session_id=session_id,
                cpu_pct=cpu,
                rss=1024 * 1024,
            )
            for index, (session_id, cpu) in enumerate(session_cpu.items())
        ]
    return HostResourceSnapshotFrame(
        sampled_at="2026-09-29T09:25:00+00:00",
        interval_s=60,
        machine=ResourceMachine(
            cpu_pct=cpu_pct,
            mem_used=mem_used,
            mem_total=mem_total,
            disk_used=disk_used,
            disk_total=disk_total,
            load1=load1,
        ),
        processes=processes,
        runner_count=runner_count,
        sampler_cpu_ms=sampler_cpu_ms,
        monitor_rss_delta=monitor_rss_delta,
    )


def _connect(hub: SystemStatusHub, *, host_id: str, now: float, workspace_id: int = 0) -> None:
    hub.host_changed(
        host_id=host_id,
        workspace_id=workspace_id,
        owner="alice",
        name=f"laptop-{host_id}",
        conn_capabilities=[CAP_RESOURCE_SNAPSHOT, CAP_LOAD_LEVEL_V1],
        now=now,
    )


def _tick(hub: SystemStatusHub, now: float) -> bool:
    """Run one tick; the server tick loop reads disk usage off-loop."""
    return hub.tick(now, server_disk_pct=0.0)


def test_host_changed_tracks_connect_disconnect_and_needs_update(tmp_path: Path) -> None:
    """State transitions restamp ``since`` only when the state changes."""
    hub = SystemStatusHub(tmp_path, None)
    entry_key = (0, "host_a")

    hub.host_changed(
        host_id="host_a",
        workspace_id=0,
        owner="alice",
        name="laptop",
        conn_capabilities=None,
        now=1.0,
    )
    entry = hub._entries[entry_key]
    assert entry.state == "offline"
    assert entry.since == 1.0
    assert entry.owner == "alice"
    assert entry.name == "laptop"

    hub.host_changed(
        host_id="host_a",
        workspace_id=0,
        owner="alice",
        name="laptop",
        conn_capabilities=["something_else"],
        now=2.0,
    )
    assert entry.state == "needs_update"
    assert entry.since == 2.0

    hub.host_changed(
        host_id="host_a",
        workspace_id=0,
        owner="alice",
        name="laptop",
        conn_capabilities=[CAP_RESOURCE_SNAPSHOT, CAP_LOAD_LEVEL_V1],
        now=3.0,
    )
    assert entry.state == "online"
    assert entry.since == 3.0

    hub.host_changed(
        host_id="host_a",
        workspace_id=0,
        owner="alice",
        name="laptop",
        conn_capabilities=[CAP_RESOURCE_SNAPSHOT, CAP_LOAD_LEVEL_V1],
        now=4.0,
    )
    assert entry.since == 3.0, "an unchanged state must not restamp since"

    hub.ingest(host_id="host_a", workspace_id=0, frame=_frame(), now=4.5)
    snapshot = entry.last_snapshot
    hub.host_changed(
        host_id="host_a",
        workspace_id=0,
        owner="alice",
        name=None,
        conn_capabilities=None,
        now=5.0,
    )
    assert entry.state == "offline"
    assert entry.since == 5.0
    assert entry.last_snapshot == snapshot, "a disconnect keeps the last snapshot"


def test_owner_change_resets_telemetry_and_findings(tmp_path: Path) -> None:
    """A new owner must not see the previous owner's points or findings."""
    hub = SystemStatusHub(tmp_path, None)
    now = time.time()
    _connect(hub, host_id="host_a", now=now)
    for minute in range(10):
        hub.ingest(
            host_id="host_a",
            workspace_id=0,
            frame=_frame(cpu_pct=95.0),
            now=now + minute * 60.0 + 1,
        )
        _tick(hub, now + (minute + 1) * 60.0)
    assert (0, "host_a:cpu") in hub._findings
    entry = hub._entries[(0, "host_a")]
    assert entry.points and entry.last_snapshot is not None

    hub.host_changed(
        host_id="host_a",
        workspace_id=0,
        owner="bob",
        name="bob-laptop",
        conn_capabilities=[CAP_RESOURCE_SNAPSHOT],
        now=now + 650.0,
    )
    assert entry.owner == "bob"
    assert entry.points == []
    assert entry.minute_buffer == []
    assert entry.last_snapshot is None
    assert entry.last_runner_count == 0
    assert not any(finding_id.startswith("host_a:") for _ws, finding_id in hub._findings)

    _tick(hub, now + 700.0)
    assert not any(finding_id.startswith("host_a:") for _ws, finding_id in hub._findings), (
        "the next evaluation must not resurrect the old findings"
    )

    view = hub.view(
        user_id="bob",
        is_admin=False,
        own_host_ids=set(),
        own_offline_hosts=[],
        workspace_id=0,
        summary=False,
    )
    assert view["findings"] == []
    assert view["hosts"][0]["last_snapshot"] is None
    assert (
        hub.history("host_a", user_id="bob", is_admin=False, own_host_ids=set(), workspace_id=0)
        == []
    )


def test_owner_change_announces_dropped_findings(tmp_path: Path, monkeypatch) -> None:
    """An owner reset that drops a finding bumps the revision and announces once."""
    hub = SystemStatusHub(tmp_path, None)
    now = time.time()
    _connect(hub, host_id="host_a", now=now)
    for minute in range(10):
        hub.ingest(
            host_id="host_a",
            workspace_id=0,
            frame=_frame(cpu_pct=95.0),
            now=now + minute * 60.0 + 1,
        )
        _tick(hub, now + (minute + 1) * 60.0)
    assert (0, "host_a:cpu") in hub._findings

    announcements: list[set[int]] = []
    monkeypatch.setattr(hub, "_announce", announcements.append)
    revision = hub._revision
    hub.host_changed(
        host_id="host_a",
        workspace_id=0,
        owner="bob",
        name="bob-laptop",
        conn_capabilities=[CAP_RESOURCE_SNAPSHOT],
        now=now + 650.0,
    )
    assert hub._revision == revision + 1
    assert announcements == [{0}]

    _connect(hub, host_id="host_b", now=now + 660.0)
    hub.host_changed(
        host_id="host_b",
        workspace_id=0,
        owner="bob",
        name="bob-laptop",
        conn_capabilities=[CAP_RESOURCE_SNAPSHOT],
        now=now + 670.0,
    )
    assert hub._revision == revision + 1, "an owner change with no findings must not bump"
    assert len(announcements) == 1


def test_tick_closes_a_minute_point_with_top_sessions(tmp_path: Path) -> None:
    """A minute of snapshots becomes one point with the top 3 sessions."""
    hub = SystemStatusHub(tmp_path, None)
    _connect(hub, host_id="host_a", now=0.0)
    hub.ingest(
        host_id="host_a",
        workspace_id=0,
        frame=_frame(cpu_pct=20.0, sessions={"conv_a": 1.0, "conv_b": 5.0}),
        now=10.0,
    )
    hub.ingest(
        host_id="host_a",
        workspace_id=0,
        frame=_frame(cpu_pct=40.0, sessions={"conv_a": 2.0, "conv_b": 1.0}),
        now=40.0,
    )

    assert _tick(hub, 60.0) is False
    (point,) = hub._entries[(0, "host_a")].points
    assert point["t"] == 60.0
    assert point["cpu_avg"] == 30.0
    assert point["cpu_max"] == 40.0
    assert point["mem_used"] == 4 * _GIB
    assert point["mem_total"] == 16 * _GIB
    assert point["disk_pct"] == 40.0
    assert point["load1"] == 0.5
    assert point["top"] == [["conv_b", 6.0], ["conv_a", 3.0]]

    assert _tick(hub, 120.0) is False
    assert len(hub._entries[(0, "host_a")].points) == 1, "an empty minute adds no point"


def test_tick_trims_and_drops_a_stale_offline_target(tmp_path: Path) -> None:
    """A target offline past 24 h loses its points and then its entry."""
    hub = SystemStatusHub(tmp_path, None)
    _connect(hub, host_id="host_a", now=0.0)
    hub.ingest(host_id="host_a", workspace_id=0, frame=_frame(), now=1.0)
    _tick(hub, 60.0)
    assert len(hub._entries[(0, "host_a")].points) == 1

    hub.host_changed(
        host_id="host_a",
        workspace_id=0,
        owner="alice",
        name=None,
        conn_capabilities=None,
        now=120.0,
    )
    _tick(hub, 26 * 60 * 60.0)

    assert (0, "host_a") not in hub._entries
    view = hub.view(
        user_id="alice",
        is_admin=True,
        own_host_ids=set(),
        own_offline_hosts=[],
        workspace_id=0,
        summary=False,
    )
    assert view["hosts"] == []


def test_offline_with_runners_is_red_after_two_minutes(tmp_path: Path) -> None:
    """An offline host with runners raises a red finding after 120 s."""
    hub = SystemStatusHub(tmp_path, None)
    _connect(hub, host_id="host_a", now=0.0)
    hub.ingest(host_id="host_a", workspace_id=0, frame=_frame(runner_count=2), now=1.0)
    hub.host_changed(
        host_id="host_a",
        workspace_id=0,
        owner="alice",
        name=None,
        conn_capabilities=None,
        now=100.0,
    )

    assert _tick(hub, 160.0) is False, "under 120 s offline there is no finding"
    (entry,) = hub._entries.values()
    assert entry.points, "the point established before the disconnect survives"

    assert _tick(hub, 221.0) is True
    findings = hub._findings[(0, "host_a:offline")]
    assert findings["level"] == "red"
    assert findings["since"] == 220.0

    assert _tick(hub, 280.0) is False, "a still-holding finding does not re-announce"
    assert hub._findings[(0, "host_a:offline")]["since"] == 220.0


def test_offline_without_runners_is_not_a_finding(tmp_path: Path) -> None:
    """Offline with no runners (and needs_update) stays out of findings."""
    hub = SystemStatusHub(tmp_path, None)
    _connect(hub, host_id="host_a", now=0.0)
    hub.ingest(host_id="host_a", workspace_id=0, frame=_frame(runner_count=0), now=1.0)
    hub.host_changed(
        host_id="host_a",
        workspace_id=0,
        owner="alice",
        name=None,
        conn_capabilities=None,
        now=100.0,
    )
    assert _tick(hub, 1000.0) is False
    assert hub._findings == {}

    hub.host_changed(
        host_id="host_b",
        workspace_id=0,
        owner="alice",
        name="old",
        conn_capabilities=[],
        now=1001.0,
    )
    assert _tick(hub, 2000.0) is False
    assert hub._findings == {}


def test_cpu_finding_needs_ten_sustained_minutes(tmp_path: Path) -> None:
    """A CPU finding appears only after 10 points above the threshold."""
    hub = SystemStatusHub(tmp_path, None)
    _connect(hub, host_id="host_a", now=0.0)
    for minute in range(9):
        hub.ingest(
            host_id="host_a",
            workspace_id=0,
            frame=_frame(cpu_pct=90.0),
            now=minute * 60.0 + 1,
        )
        assert _tick(hub, (minute + 1) * 60.0) is False
    assert (0, "host_a:cpu") not in hub._findings

    hub.ingest(host_id="host_a", workspace_id=0, frame=_frame(cpu_pct=90.0), now=9 * 60.0 + 1)
    assert _tick(hub, 10 * 60.0) is True
    finding = hub._findings[(0, "host_a:cpu")]
    assert finding["level"] == "amber"
    assert finding["kind"] == "cpu"
    assert finding["id"] == "host_a:cpu"


def test_cpu_finding_honors_custom_sustain_minutes(tmp_path: Path) -> None:
    """``cpu_sustain_min`` decides how many hot points the CPU finding needs."""
    hub = SystemStatusHub(tmp_path, None)
    hub.put_settings({"cpu_sustain_min": 3})
    _connect(hub, host_id="host_a", now=0.0)
    for minute in range(2):
        hub.ingest(
            host_id="host_a",
            workspace_id=0,
            frame=_frame(cpu_pct=90.0),
            now=minute * 60.0 + 1,
        )
        assert _tick(hub, (minute + 1) * 60.0) is False
    assert (0, "host_a:cpu") not in hub._findings

    hub.ingest(host_id="host_a", workspace_id=0, frame=_frame(cpu_pct=90.0), now=2 * 60.0 + 1)
    assert _tick(hub, 3 * 60.0) is True
    finding = hub._findings[(0, "host_a:cpu")]
    assert finding["level"] == "amber"
    assert finding["detail"] == "cpu above 85% for 3 minutes"


def test_cpu_finding_needs_contiguous_minutes(tmp_path: Path) -> None:
    """Ten hot points an hour apart are not ten sustained minutes."""
    hub = SystemStatusHub(tmp_path, None)
    _connect(hub, host_id="host_a", now=0.0)
    for hour in range(10):
        hub.ingest(
            host_id="host_a",
            workspace_id=0,
            frame=_frame(cpu_pct=95.0),
            now=hour * 3600.0 + 1,
        )
        _tick(hub, (hour + 1) * 3600.0)
    assert (0, "host_a:cpu") not in hub._findings


@pytest.mark.parametrize(
    "conn_capabilities", [None, ["something_else"]], ids=["offline", "needs_update"]
)
def test_stale_points_clear_every_resource_finding(
    tmp_path: Path, conn_capabilities: list[str] | None
) -> None:
    """Hot points older than the freshness window raise no finding."""
    hub = SystemStatusHub(tmp_path, None)
    _connect(hub, host_id="host_a", now=0.0)
    for minute in range(10):
        hub.ingest(
            host_id="host_a",
            workspace_id=0,
            frame=_frame(
                cpu_pct=95.0,
                mem_used=15 * _GIB,
                mem_total=16 * _GIB,
                disk_used=95,
                disk_total=100,
            ),
            now=minute * 60.0 + 1,
        )
        _tick(hub, (minute + 1) * 60.0)
    assert {(0, "host_a:cpu"), (0, "host_a:mem"), (0, "host_a:disk")} <= set(hub._findings)

    hub.host_changed(
        host_id="host_a",
        workspace_id=0,
        owner="alice",
        name=None,
        conn_capabilities=conn_capabilities,
        now=650.0,
    )
    _tick(hub, 1000.0)

    assert (0, "host_a:cpu") not in hub._findings
    assert (0, "host_a:mem") not in hub._findings
    assert (0, "host_a:disk") not in hub._findings


def test_revision_bumps_only_when_the_finding_set_changes(tmp_path: Path) -> None:
    """Revision stays put while the same findings hold across ticks."""
    hub = SystemStatusHub(tmp_path, None)
    _connect(hub, host_id="host_a", now=0.0)
    hub.ingest(host_id="host_a", workspace_id=0, frame=_frame(runner_count=1), now=1.0)
    assert _tick(hub, 60.0) is False
    assert hub._revision == 0
    assert _tick(hub, 120.0) is False
    assert hub._revision == 0

    hub.host_changed(
        host_id="host_a",
        workspace_id=0,
        owner="alice",
        name=None,
        conn_capabilities=None,
        now=130.0,
    )
    assert _tick(hub, 260.0) is True, "a new red finding bumps the revision"
    assert hub._revision == 1
    assert _tick(hub, 320.0) is False
    assert hub._revision == 1


@pytest.mark.parametrize("cpu_count", [32, None])
def test_view_visibility_for_admin_and_member(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cpu_count: int | None
) -> None:
    """Admins see the server card and every host; members see only their own."""
    monkeypatch.setattr(system_status.os, "cpu_count", lambda: cpu_count)
    hub = SystemStatusHub(tmp_path, None)
    hub.host_changed(
        host_id="host_a",
        workspace_id=0,
        owner="alice",
        name="alice-laptop",
        conn_capabilities=[CAP_RESOURCE_SNAPSHOT],
        now=0.0,
    )
    hub.host_changed(
        host_id="host_b",
        workspace_id=0,
        owner="bob",
        name="bob-laptop",
        conn_capabilities=[CAP_RESOURCE_SNAPSHOT],
        now=0.0,
    )
    hub.ingest(host_id="host_a", workspace_id=0, frame=_frame(), now=1.0)
    hub.ingest(host_id="host_b", workspace_id=0, frame=_frame(), now=1.0)
    _tick(hub, 60.0)

    admin = hub.view(
        user_id="admin",
        is_admin=True,
        own_host_ids=set(),
        own_offline_hosts=[],
        workspace_id=0,
        summary=False,
    )
    assert {host["host_id"] for host in admin["hosts"]} == {"host_a", "host_b"}
    assert admin["server"] is not None
    assert admin["server"]["cpu_count"] == cpu_count
    assert admin["server"]["last_point"] is None

    member = hub.view(
        user_id="bob",
        is_admin=False,
        own_host_ids={"host_b"},
        own_offline_hosts=[{"host_id": "host_c", "name": "old-bob-host"}],
        workspace_id=0,
        summary=False,
    )
    assert {host["host_id"] for host in member["hosts"]} == {"host_b", "host_c"}
    assert member["server"] is None
    assert member["hosts"][1]["state"] == "offline"
    assert member["hosts"][1]["last_snapshot"] is None

    summary = hub.view(
        user_id="bob",
        is_admin=False,
        own_host_ids=set(),
        own_offline_hosts=[],
        workspace_id=0,
        summary=True,
    )
    assert set(summary) == {"revision", "level", "findings"}


def test_view_findings_are_filtered_by_visibility(tmp_path: Path) -> None:
    """A member never sees another owner's host finding or the server finding."""
    hub = SystemStatusHub(tmp_path, None)
    hub.host_changed(
        host_id="host_a",
        workspace_id=0,
        owner="alice",
        name="alice-laptop",
        conn_capabilities=[CAP_RESOURCE_SNAPSHOT],
        now=0.0,
    )
    hub.ingest(host_id="host_a", workspace_id=0, frame=_frame(runner_count=1), now=1.0)
    hub.host_changed(
        host_id="host_a",
        workspace_id=0,
        owner="alice",
        name=None,
        conn_capabilities=None,
        now=100.0,
    )
    _tick(hub, 300.0)
    assert hub._findings[(0, "host_a:offline")]["level"] == "red"

    member = hub.view(
        user_id="bob",
        is_admin=False,
        own_host_ids=set(),
        own_offline_hosts=[],
        workspace_id=0,
        summary=False,
    )
    assert member["findings"] == []
    assert member["level"] == "ok"

    admin = hub.view(
        user_id="admin",
        is_admin=True,
        own_host_ids=set(),
        own_offline_hosts=[],
        workspace_id=0,
        summary=False,
    )
    assert [finding["id"] for finding in admin["findings"]] == ["host_a:offline"]
    assert admin["level"] == "red"


def test_history_visibility_and_age_filter(tmp_path: Path) -> None:
    """History is age-filtered at read time and only visible per caller."""
    hub = SystemStatusHub(tmp_path, None)
    now = time.time()
    fresh = {"t": now - 60.0, "cpu_avg": 10.0}
    stale = {"t": now - 25 * 60 * 60.0, "cpu_avg": 99.0}
    hub._server_points = [stale, fresh]
    _connect(hub, host_id="host_a", now=now)
    hub._entries[(0, "host_a")].points = [stale, fresh]

    assert hub.history(
        "server", user_id="admin", is_admin=True, own_host_ids=set(), workspace_id=0
    ) == [fresh]
    assert (
        hub.history("server", user_id="bob", is_admin=False, own_host_ids=set(), workspace_id=0)
        is None
    )
    assert hub.history(
        "host_a", user_id="alice", is_admin=False, own_host_ids=set(), workspace_id=0
    ) == [fresh]
    assert (
        hub.history("host_a", user_id="bob", is_admin=False, own_host_ids=set(), workspace_id=0)
        is None
    )
    assert hub.history(
        "host_a", user_id="bob", is_admin=False, own_host_ids={"host_a"}, workspace_id=0
    ) == [fresh]
    assert (
        hub.history("host_x", user_id="admin", is_admin=True, own_host_ids=set(), workspace_id=0)
        is None
    )


def test_load_drops_points_older_than_24_hours(tmp_path: Path) -> None:
    """Startup restore keeps 1 h-old points and drops 25 h-old ones."""
    hub = SystemStatusHub(tmp_path, None)
    state_dir = tmp_path / "system-status"
    state_dir.mkdir(parents=True)
    now = time.time()
    (state_dir / "history.json").write_text(
        json.dumps(
            {
                "version": 1,
                "server": [{"t": now - 25 * 60 * 60.0}, {"t": now - 60 * 60.0}],
                "hosts": {
                    "0:host_a": {
                        "owner": "alice",
                        "name": "laptop",
                        "points": [
                            {"t": now - 25 * 60 * 60.0},
                            {"t": now - 60 * 60.0, "cpu_avg": 10.0},
                        ],
                    },
                    "0:host_b": {
                        "owner": "bob",
                        "name": "old",
                        "points": [{"t": now - 25 * 60 * 60.0}],
                    },
                },
            }
        )
    )

    hub.load()

    assert hub._server_points == [{"t": now - 60 * 60.0}]
    assert list(hub._entries) == [(0, "host_a")]
    entry = hub._entries[(0, "host_a")]
    assert entry.owner == "alice"
    assert entry.name == "laptop"
    assert entry.state == "offline"
    assert len(entry.points) == 1


def test_corrupt_history_file_is_ignored(tmp_path: Path) -> None:
    """A corrupt history file is logged, ignored, and replaced on write."""
    state_dir = tmp_path / "system-status"
    state_dir.mkdir(parents=True)
    (state_dir / "history.json").write_text("{not json")

    hub = SystemStatusHub(tmp_path, None)
    hub.load()
    assert hub._entries == {}
    assert hub._server_points == []

    _connect(hub, host_id="host_a", now=0.0)
    hub.ingest(host_id="host_a", workspace_id=0, frame=_frame(), now=1.0)
    _tick(hub, 60.0)
    system_status.write_history(hub.history_path, hub.history_payload())
    payload = json.loads((state_dir / "history.json").read_text())
    assert payload["version"] == 1
    assert set(payload["hosts"]) == {"0:host_a"}


def test_history_payload_snapshots_the_point_lists(tmp_path: Path) -> None:
    """The payload owns copies, so a worker can serialize it without racing."""
    hub = SystemStatusHub(tmp_path, None)
    _connect(hub, host_id="host_a", now=0.0)
    hub.ingest(host_id="host_a", workspace_id=0, frame=_frame(), now=1.0)
    _tick(hub, 60.0)

    payload = hub.history_payload()
    hub._entries[(0, "host_a")].points.clear()

    assert payload["hosts"]["0:host_a"]["points"], "the payload owns a copy"


def test_save_history_without_points_creates_nothing(tmp_path: Path) -> None:
    """A hub that never recorded a point must not create the state directory."""
    hub = SystemStatusHub(tmp_path, None)

    asyncio.run(hub.save_history())
    hub.close()

    assert not hub.history_path.exists()
    assert not hub.history_path.parent.exists()


def test_save_history_overwrites_stale_file_after_owner_reset(tmp_path: Path) -> None:
    """An owner reset empties the history; the stale points must not survive."""
    hub = SystemStatusHub(tmp_path, None)
    _connect(hub, host_id="host_a", now=0.0)
    hub.ingest(host_id="host_a", workspace_id=0, frame=_frame(), now=1.0)
    _tick(hub, 60.0)
    asyncio.run(hub.save_history())
    assert hub.history_path.exists()

    hub.host_changed(
        host_id="host_a",
        workspace_id=0,
        owner="bob",
        name="laptop-host_a",
        conn_capabilities=[CAP_RESOURCE_SNAPSHOT],
        now=120.0,
    )
    assert hub.history_payload()["hosts"]["0:host_a"]["points"] == []

    asyncio.run(hub.save_history())
    hub.close()

    assert json.loads(hub.history_path.read_text()) == {
        "version": 1,
        "server": [],
        "hosts": {"0:host_a": {"owner": "bob", "name": "laptop-host_a", "points": []}},
    }


def test_save_history_writes_in_submission_order(tmp_path: Path, monkeypatch) -> None:
    """A cancelled save leaves its queued write ahead of the next one."""
    hub = SystemStatusHub(tmp_path, None)
    _connect(hub, host_id="host_a", now=0.0)
    hub.ingest(host_id="host_a", workspace_id=0, frame=_frame(cpu_pct=10.0), now=1.0)
    _tick(hub, 60.0)

    written: list[dict] = []
    started = threading.Event()
    release = threading.Event()
    real_write_history = system_status.write_history

    def blocking_write_history(path: Path, payload: dict) -> None:
        started.set()
        assert release.wait(timeout=5.0)
        written.append(payload)
        real_write_history(path, payload)

    monkeypatch.setattr(system_status, "write_history", blocking_write_history)

    async def scenario() -> None:
        first = asyncio.create_task(hub.save_history())
        assert await asyncio.to_thread(started.wait, 5.0)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first

        hub.ingest(host_id="host_a", workspace_id=0, frame=_frame(cpu_pct=20.0), now=61.0)
        _tick(hub, 120.0)
        second = asyncio.create_task(hub.save_history())
        await asyncio.sleep(0)
        release.set()
        await asyncio.wait_for(second, timeout=5.0)

    asyncio.run(scenario())
    hub.close()

    assert [len(payload["hosts"]["0:host_a"]["points"]) for payload in written] == [1, 2]
    assert json.loads(hub.history_path.read_text()) == written[1]


def test_save_settings_writes_in_submission_order(tmp_path: Path, monkeypatch) -> None:
    """A cancelled settings save leaves its queued write ahead of the next one."""
    hub = SystemStatusHub(tmp_path, None)
    old = hub.put_settings({"cpu_pct": 80.0})
    new = hub.put_settings({"cpu_pct": 70.0})

    written: list[dict] = []
    started = threading.Event()
    release = threading.Event()
    real_write_settings = system_status.write_settings

    def blocking_write_settings(path: Path, payload: dict) -> None:
        started.set()
        assert release.wait(timeout=5.0)
        written.append(payload)
        real_write_settings(path, payload)

    monkeypatch.setattr(system_status, "write_settings", blocking_write_settings)

    async def scenario() -> None:
        first = asyncio.create_task(hub.save_settings(old))
        assert await asyncio.to_thread(started.wait, 5.0)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first

        second = asyncio.create_task(hub.save_settings(new))
        await asyncio.sleep(0)
        release.set()
        await asyncio.wait_for(second, timeout=5.0)

    asyncio.run(scenario())
    hub.close()

    assert [payload["cpu_pct"] for payload in written] == [80.0, 70.0]
    assert json.loads(hub.settings_path.read_text()) == new


def test_settings_round_trip_and_validation(tmp_path: Path) -> None:
    """Thresholds persist and reject unknown keys / out-of-range numbers."""
    hub = SystemStatusHub(tmp_path, None)
    assert hub.get_settings() == {
        "cpu_pct": 85.0,
        "cpu_sustain_min": 10,
        "mem_pct": 90.0,
        "disk_pct": 90.0,
        "server_5xx_pct": 5.0,
        "health_check": {"project_id": None, "host_id": None, "prompt": None},
        "load_lines": {},
    }

    updated = hub.put_settings({"cpu_pct": 70, "cpu_sustain_min": 3.0})
    assert updated["cpu_pct"] == 70.0
    assert updated["cpu_sustain_min"] == 3
    assert updated["mem_pct"] == 90.0
    system_status.write_settings(hub.settings_path, updated)
    reloaded = SystemStatusHub(tmp_path, None)
    assert reloaded.get_settings()["cpu_pct"] == 70.0
    assert reloaded.get_settings()["cpu_sustain_min"] == 3

    (tmp_path / "system-status" / "settings.json").write_text(
        json.dumps({"cpu_sustain_min": 0, "cpu_pct": 70})
    )
    repaired = SystemStatusHub(tmp_path, None)
    assert repaired.get_settings()["cpu_sustain_min"] == 10
    assert repaired.get_settings()["cpu_pct"] == 70.0

    bad_settings: list[dict[str, object]] = [
        {"nope": 1},
        {"cpu_pct": True},
        {"cpu_pct": 0},
        {"cpu_pct": 101},
        {"cpu_pct": "x"},
        {"cpu_sustain_min": 0},
        {"cpu_sustain_min": 1441},
        {"cpu_sustain_min": 2.5},
        {"cpu_sustain_min": True},
        {"cpu_sustain_min": "3"},
    ]
    for bad in bad_settings:
        try:
            hub.put_settings(bad)
        except ValueError:
            continue
        raise AssertionError(f"{bad!r} should have been rejected")


def test_fast_hosts_leases(tmp_path: Path) -> None:
    """A viewer lease keeps a host fast for 25 s and then lapses."""
    hub = SystemStatusHub(tmp_path, None)
    hub.mark_viewer(["host_a", "host_b"], workspace_id=0, now=100.0)
    assert set(hub.fast_hosts(110.0)) == {(0, "host_a"), (0, "host_b")}
    assert set(hub.fast_hosts(125.0)) == {(0, "host_a"), (0, "host_b")}
    assert hub.fast_hosts(125.1) == []


def test_load_lines_patch_persists_and_isolates_workspaces(tmp_path: Path) -> None:
    hub = SystemStatusHub(tmp_path, None)
    assert hub.queue_enabled(1) is False
    hub.put_settings(
        {
            "load_lines": {
                "default": {"heavy": 2, "new_session": 3},
                "hosts": {"host_a": {"heavy": 6, "new_session": 7}},
                "queue_enabled": False,
            }
        },
        workspace_id=1,
    )
    stored = hub.put_settings(
        {
            "load_lines": {
                "hosts": {"host_a": {"heavy": 8, "new_session": 9}},
                "queue_enabled": True,
                "notices_enabled": True,
            }
        },
        workspace_id=2,
    )
    system_status.write_settings(hub.settings_path, stored)
    hub.close()
    hub = SystemStatusHub(tmp_path, None)
    assert hub.effective_load_lines(1, "host_a").heavy == 6
    assert hub.effective_load_lines(2, "host_a").heavy == 8
    assert hub.queue_enabled(1) is False
    assert hub.queue_enabled(2) is True
    assert hub.get_settings(2)["load_lines"]["notices_enabled"] is True
    assert hub.get_settings(3)["load_lines"]["notices_enabled"] is False
    assert hub.host_load(1, "host_a")["lines_source"] == "host"
    assert hub.host_load(3, "host_a")["lines_source"] == "factory"

    removed = hub.put_settings({"load_lines": {"hosts": {"host_a": None}}}, workspace_id=1)
    assert hub.effective_load_lines(1, "host_a").heavy == 2
    assert hub.host_load(1, "host_a")["lines_source"] == "default"
    assert removed["load_lines"]["2"] == stored["load_lines"]["2"]
    assert hub.get_settings(1)["load_lines"] == {
        "default": {"heavy": 2.0, "new_session": 3.0},
        "hosts": {},
        "queue_enabled": False,
        "notices_enabled": False,
    }
    copied = hub.get_settings(2)
    copied["load_lines"]["hosts"].clear()
    assert hub.effective_load_lines(2, "host_a").heavy == 8


@pytest.mark.parametrize("enable_notices", [False, True])
async def test_saved_load_lines_remain_readable_after_rollback(
    tmp_path: Path, enable_notices: bool
) -> None:
    hub = SystemStatusHub(tmp_path, None)
    workspace_lines = {
        "default": {"heavy": 2, "new_session": 3},
        "hosts": {"host_a": {"heavy": 6, "new_session": 7}},
        "queue_enabled": True,
    }
    hub.put_settings({"load_lines": workspace_lines}, workspace_id=1)
    if enable_notices:
        hub.put_settings({"load_lines": {"notices_enabled": True}}, workspace_id=1)
    await hub.save_settings(hub.put_settings({"mem_pct": 75}, workspace_id=1))
    stored = json.loads(hub.settings_path.read_text())
    # The rollback reader rejects the entire workspace on any fourth field.
    assert stored["load_lines"] == {"1": workspace_lines}
    assert stored.get("load_notices_enabled") == ({"1": True} if enable_notices else None)
    hub.close()

    hub = SystemStatusHub(tmp_path, None)
    try:
        assert hub.notices_enabled(1) is enable_notices
        projected = hub.get_settings(1)
        assert "load_notices_enabled" not in projected
        assert projected["load_lines"]["notices_enabled"] is enable_notices
        cleared = hub.put_settings({"load_lines": {"notices_enabled": False}}, workspace_id=1)
        assert "load_notices_enabled" not in cleared
        assert cleared["load_lines"] == stored["load_lines"]
    finally:
        hub.close()


@pytest.mark.parametrize(
    "patch",
    [
        None,
        {"other_workspace": {}},
        {"default": {"heavy": 5, "new_session": 4}},
        {"default": {"heavy": 0, "new_session": 4}},
        {"default": {"heavy": True, "new_session": 4}},
        {"default": {"heavy": "2", "new_session": 4}},
        {"default": {"heavy": float("nan"), "new_session": 4}},
        {"default": {"heavy": 2, "new_session": float("inf")}},
        {"default": {"heavy": 2, "new_session": 65}},
        {"hosts": {"host_a": {"heavy": 2}}},
        {"hosts": {"": {"heavy": 2, "new_session": 3}}},
        {"hosts": []},
        {"queue_enabled": 1},
        {"notices_enabled": 1},
    ],
)
def test_load_lines_validation_is_atomic(tmp_path: Path, patch: object) -> None:
    hub = SystemStatusHub(tmp_path, None)
    before = hub.get_settings()
    revision = hub._lines_revision
    with pytest.raises(ValueError):
        hub.put_settings({"mem_pct": 75, "load_lines": patch}, workspace_id=1)
    assert hub.get_settings() == before
    assert hub._lines_revision == revision


def test_host_load_distinguishes_a_missing_rolling_cpu_sample_from_idle(tmp_path: Path) -> None:
    hub = SystemStatusHub(tmp_path, None)
    now = float(int(time.time()))
    _connect(hub, host_id="host_a", now=now)
    frame = replace(_frame(cpu_pct=0.0), sampled_at=datetime.fromtimestamp(now, UTC).isoformat())
    modern = replace(frame, machine=replace(frame.machine, memory_pressure="unknown"))

    hub.ingest(host_id="host_a", workspace_id=0, frame=modern, now=now)
    assert hub.host_load(0, "host_a", now=now)["cpu_pct"] == {"10s": None, "60s": None}

    idle = replace(modern, machine=replace(modern.machine, cpu_pct_10s=0.0))
    hub.ingest(host_id="host_a", workspace_id=0, frame=idle, now=now)
    assert hub.host_load(0, "host_a", now=now)["cpu_pct"] == {"10s": 0.0, "60s": None}

    hub.ingest(host_id="host_a", workspace_id=0, frame=frame, now=now)
    assert hub.host_load(0, "host_a", now=now)["cpu_pct"] == {"10s": 0.0, "60s": None}


def test_host_load_report_history_and_change_drain(tmp_path: Path, monkeypatch) -> None:
    hub = SystemStatusHub(tmp_path, None)
    now = float(int(time.time()))
    _connect(hub, host_id="host_a", now=now, workspace_id=1)
    announcements = []
    monkeypatch.setattr(hub, "_announce", announcements.append)
    report = LoadLevelReport("heavy_hold", "memory", "2026-10-25T00:00:00+00:00", 4, 5, None)
    frame = _frame()
    frame = replace(
        frame,
        sampled_at=datetime.fromtimestamp(now, UTC).isoformat(),
        machine=replace(frame.machine, cpu_count=8, load_per_core=0.25, load_equiv=2),
        load_level=report,
    )
    hub.ingest(host_id="host_a", workspace_id=1, frame=frame, now=now)
    load = hub.host_load(1, "host_a", now=now)
    assert load["level"] == "heavy_hold", "the server must not reclassify the host's report"
    assert load["reason"] == "memory"
    assert load["level_since"] == report.since
    assert load["load_per_core"] == 0.25
    assert load["load_equiv"] == 2
    assert load["cpu_count"] == 8
    assert load["estimate"] is False
    assert load["queued_children"] == 0
    assert load["sampled_at"] == frame.sampled_at
    assert load["mem_pct"] == 25
    _tick(hub, now + 60)
    point = hub._entries[(1, "host_a")].points[-1]
    assert point["load_per_core"] == 0.25
    assert point["level"] == "heavy_hold"
    (change,) = hub.drain_level_changes()
    assert (change.workspace_id, change.host_id, change.old, change.new) == (
        1,
        "host_a",
        "unknown",
        "heavy_hold",
    )
    assert change.reason == "memory"
    assert change.load_per_core == 0.25
    assert change.lines.heavy == 4
    assert change.at == now
    assert announcements == [{1}]
    assert hub.drain_level_changes() == []
    hub.ingest(host_id="host_a", workspace_id=1, frame=frame, now=now + 60)
    assert hub.drain_level_changes() == []


@pytest.mark.parametrize("boundary", ["disconnect", "stale", "missing_report", "old_host"])
def test_load_holds_fail_open(tmp_path: Path, boundary: str) -> None:
    hub = SystemStatusHub(tmp_path, None)
    now = float(int(time.time()))
    _connect(hub, host_id="host_a", now=now)
    frame = replace(
        _frame(),
        sampled_at=datetime.fromtimestamp(now, UTC).isoformat(),
        load_level=LoadLevelReport("new_session_hold", "load", "2026-10-25T00:00:00Z", 4, 5, None),
    )
    hub.ingest(host_id="host_a", workspace_id=0, frame=frame, now=now)
    hub.drain_level_changes()
    if boundary in {"disconnect", "old_host"}:
        hub.host_changed(
            host_id="host_a",
            workspace_id=0,
            owner="alice",
            name=None,
            conn_capabilities=None if boundary == "disconnect" else [CAP_RESOURCE_SNAPSHOT],
            now=now + 1,
        )
        if boundary == "old_host":
            # A report cannot grant a capability the current connection lacks.
            hub.ingest(host_id="host_a", workspace_id=0, frame=frame, now=now + 1)
            assert hub._entries[(0, "host_a")].state == "needs_update"
    elif boundary == "missing_report":
        hub.ingest(host_id="host_a", workspace_id=0, frame=_frame(), now=now + 1)
    else:
        assert hub.host_load(0, "host_a", now=now + 180)["level"] == "new_session_hold"
        _tick(hub, now + 181)
    assert hub.host_load(0, "host_a", now=now + 181)["level"] == "unknown"
    (change,) = hub.drain_level_changes()
    assert (change.old, change.new, change.reason) == ("new_session_hold", "unknown", None)
    if boundary == "disconnect":
        _connect(hub, host_id="host_a", now=now + 182)
        assert hub.host_load(0, "host_a", now=now + 182)["level"] == "unknown"


@pytest.mark.parametrize("sample", ["stale", "malformed", "future", "naive"])
def test_load_report_rejects_invalid_sample_time(tmp_path: Path, sample: str) -> None:
    hub = SystemStatusHub(tmp_path, None)
    now = 1_800_000_000.0
    _connect(hub, host_id="host_a", now=now)
    sampled_at = {
        "stale": datetime.fromtimestamp(now - 181, UTC).isoformat(),
        "malformed": "not-a-timestamp",
        "future": datetime.fromtimestamp(now + 1, UTC).isoformat(),
        "naive": datetime.fromtimestamp(now, UTC).replace(tzinfo=None).isoformat(),
    }[sample]
    frame = replace(
        _frame(),
        sampled_at=sampled_at,
        load_level=LoadLevelReport("new_session_hold", "load", "2026-10-25T00:00:00Z", 4, 5, None),
    )
    hub.ingest(host_id="host_a", workspace_id=0, frame=frame, now=now)
    assert hub.host_load(0, "host_a", now=now)["level"] == "unknown"
    assert hub.drain_level_changes() == []


@pytest.mark.parametrize("expiry_via", ["read", "tick"])
def test_replayed_load_report_expires_from_original_sample(
    tmp_path: Path, expiry_via: str
) -> None:
    hub = SystemStatusHub(tmp_path, None)
    sampled = 1_800_000_000.0
    _connect(hub, host_id="host_a", now=sampled)
    frame = replace(
        _frame(),
        sampled_at=datetime.fromtimestamp(sampled, UTC).isoformat(),
        load_level=LoadLevelReport("new_session_hold", "load", "2026-10-25T00:00:00Z", 4, 5, None),
    )
    # Arrival and replays are recent; the original sample still ages out at 181 s.
    for received in (sampled + 100, sampled + 180):
        hub.ingest(host_id="host_a", workspace_id=0, frame=frame, now=received)
        assert hub.host_load(0, "host_a", now=received)["level"] == "new_session_hold"
    hub.drain_level_changes()
    if expiry_via == "tick":
        _tick(hub, sampled + 181)
        assert hub._entries[(0, "host_a")].level == "unknown"
    assert hub.host_load(0, "host_a", now=sampled + 181)["level"] == "unknown"
    (change,) = hub.drain_level_changes()
    assert (change.old, change.new) == ("new_session_hold", "unknown")
    for received in (sampled + 200, sampled + 400):
        hub.ingest(host_id="host_a", workspace_id=0, frame=frame, now=received)
        assert hub.host_load(0, "host_a", now=received)["level"] == "unknown"
    assert hub.drain_level_changes() == []


def test_hub_never_calls_metrics_snapshot() -> None:
    """The hub reads ``metrics.last_snapshot``; snapshot() resets its baseline."""
    source = inspect.getsource(system_status)
    assert ".snapshot(" not in source


def _brief(
    hub: SystemStatusHub,
    now: float,
    *,
    workspace_id: int = 0,
    own_offline_hosts: list[dict[str, object]] | None = None,
    host_versions: dict[str, str] | None = None,
    server_version: str = "9.9.9",
) -> str:
    return hub.brief(
        now=now,
        workspace_id=workspace_id,
        own_offline_hosts=own_offline_hosts or [],
        host_versions=host_versions or {},
        server_version=server_version,
    )


def test_health_check_settings_round_trip(tmp_path: Path) -> None:
    """The health_check object round-trips; the thresholds stay numeric."""
    hub = SystemStatusHub(tmp_path, None)
    assert hub.get_settings()["health_check"] == {
        "project_id": None,
        "host_id": None,
        "prompt": None,
    }

    updated = hub.put_settings(
        {"health_check": {"project_id": "p1", "host_id": "h1", "prompt": None}}
    )
    assert updated["health_check"] == {"project_id": "p1", "host_id": "h1", "prompt": None}
    assert updated["cpu_pct"] == 85.0
    assert updated["cpu_sustain_min"] == 10

    replaced = hub.put_settings({"health_check": {"project_id": "p2"}})
    assert replaced["health_check"] == {"project_id": "p2", "host_id": None, "prompt": None}
    assert hub.get_settings()["health_check"]["project_id"] == "p2"


def test_health_check_settings_validation(tmp_path: Path) -> None:
    """Bad payloads raise; a whitespace-only prompt becomes ``None``."""
    hub = SystemStatusHub(tmp_path, None)
    hub.put_settings({"health_check": {"project_id": "p1", "host_id": "h1", "prompt": "x"}})
    before = hub.get_settings()

    bad_values: list[object] = [
        5,
        {"foo": 1},
        {"project_id": 5},
        {"project_id": ""},
        {"project_id": "x" * 65},
        {"host_id": 5},
        {"host_id": ""},
        {"host_id": "x" * 65},
        {"prompt": 5},
        {"prompt": "x" * 20_001},
    ]
    for bad in bad_values:
        with pytest.raises(ValueError):
            hub.put_settings({"health_check": bad})
    assert hub.get_settings() == before

    cleared = hub.put_settings({"health_check": {"prompt": "  \n "}})
    assert cleared["health_check"] == {"project_id": None, "host_id": None, "prompt": None}


def test_health_check_settings_survive_restart(tmp_path: Path) -> None:
    """A persisted health_check is restored; an invalid one falls back."""
    hub = SystemStatusHub(tmp_path, None)
    stored = hub.put_settings(
        {"health_check": {"project_id": "p1", "host_id": "h1", "prompt": "custom"}}
    )
    system_status.write_settings(hub.settings_path, stored)
    hub.close()

    reloaded = SystemStatusHub(tmp_path, None)
    assert reloaded.get_settings()["health_check"] == {
        "project_id": "p1",
        "host_id": "h1",
        "prompt": "custom",
    }

    hub.settings_path.write_text(json.dumps({"cpu_pct": 70, "health_check": {"project_id": 5}}))
    repaired = SystemStatusHub(tmp_path, None)
    assert repaired.get_settings()["health_check"] == {
        "project_id": None,
        "host_id": None,
        "prompt": None,
    }
    assert repaired.get_settings()["cpu_pct"] == 70.0


def test_brief_happy_path(tmp_path: Path) -> None:
    """Brief carries header, finding, server maxima, host summaries and tables."""
    hub = SystemStatusHub(tmp_path, None)
    now = 1_750_000_000.0
    hub._server_points = [
        {
            "t": now - 3600.0,
            "cpu": 10.0,
            "rss": 100 * 1024 * 1024,
            "in_flight": 1,
            "websockets": 2,
            "req": 100,
            "err": 20,
            "load1": 0.5,
            "disk_pct": 95.0,
        },
        {
            "t": now - 60.0,
            "cpu": 20.0,
            "rss": 200 * 1024 * 1024,
            "in_flight": 5,
            "websockets": 3,
            "req": 50,
            "err": 1,
            "load1": 0.6,
            "disk_pct": 40.0,
        },
    ]
    hub._findings[(0, "host_a:cpu")] = {
        "id": "host_a:cpu",
        "target": "host_a",
        "kind": "cpu",
        "level": "amber",
        "since": now - 600.0,
        "detail": "cpu above 85% for 10 minutes",
        "top_session": "conv_a",
    }

    _connect(hub, host_id="host_a", now=now)
    hub.ingest(
        host_id="host_a",
        workspace_id=0,
        frame=_frame(
            cpu_pct=12.0,
            processes=[
                ResourceProcessRow(
                    pid=1,
                    ppid=0,
                    name="omnigent-daemon",
                    role="daemon",
                    session_id=None,
                    cpu_pct=0.5,
                    rss=50 * 1024 * 1024,
                    started_at=now - 11_520.0,
                ),
                ResourceProcessRow(
                    pid=2,
                    ppid=1,
                    name="hot-child",
                    role="child",
                    session_id="conv_a",
                    cpu_pct=40.0,
                    rss=10 * 1024 * 1024,
                    started_at=now - 60.0,
                ),
            ],
        ),
        now=now,
    )
    hub._entries[(0, "host_a")].points = [
        {
            "t": now - 120.0,
            "cpu_max": 95.0,
            "mem_used": 15 * _GIB,
            "mem_total": 16 * _GIB,
            "disk_pct": 80.0,
            "load1": 4.0,
            "top": [["conv_b", 10.0], ["conv_a", 2.0]],
        },
        {
            "t": now - 60.0,
            "cpu_max": 20.0,
            "mem_used": 8 * _GIB,
            "mem_total": 16 * _GIB,
            "disk_pct": 50.0,
            "load1": 1.0,
            "top": [["conv_b", 5.0], ["conv_c", 3.0]],
        },
    ]

    _connect(hub, host_id="host_b", now=now)
    hub.ingest(host_id="host_b", workspace_id=0, frame=_frame(cpu_pct=5.0), now=now)
    hub._entries[(0, "host_b")].points = [
        {
            "t": now - 60.0,
            "cpu_max": 30.0,
            "mem_used": 4 * _GIB,
            "mem_total": 16 * _GIB,
            "disk_pct": 20.0,
            "load1": 0.5,
            "top": [],
        }
    ]

    text = _brief(hub, now, host_versions={"host_a": "1.2.3", "host_b": "1.2.3"})

    assert text.startswith(
        f"Monitor snapshot, generated {system_status._format_utc(now)}, server 9.9.9\n"
    )
    assert "- [amber] host_a: cpu above 85% for 10 minutes" in text
    assert "top conv_a)" in text
    assert f"24h: max cpu 20.0% at {system_status._format_utc(now - 60.0)}" in text
    assert f"max in-flight 5 at {system_status._format_utc(now - 60.0)}" in text
    assert f"max disk 95.0% at {system_status._format_utc(now - 3600.0)}" in text
    assert "requests 150" in text
    assert "5xx 21 (14.0%)" in text
    assert text.count("version 1.2.3") == 2
    assert "coverage 2/1440 min" in text
    assert "max memory 93.8%" in text
    assert "top sessions: conv_b 15.0%, conv_c 3.0%, conv_a 2.0%" in text
    assert text.index("omnigent-daemon") < text.index("hot-child"), "roots come first"
    assert text.rstrip().endswith(
        "Only Omnigent's own processes are sampled; other processes on these machines "
        "are not listed."
    )


def test_brief_stays_under_the_byte_cap(tmp_path: Path) -> None:
    """3 hosts x 200 long-named root rows stay within 16 KiB with cap lines."""
    hub = SystemStatusHub(tmp_path, None)
    now = 1_750_000_000.0
    hub._server_points = [
        {
            "t": now - 60.0,
            "cpu": 10.0,
            "rss": 100 * 1024 * 1024,
            "in_flight": 1,
            "websockets": 1,
            "req": 10,
            "err": 0,
            "load1": 0.5,
            "disk_pct": 40.0,
        }
    ]
    hub._findings[(0, "host_a:cpu")] = {
        "id": "host_a:cpu",
        "target": "host_a",
        "kind": "cpu",
        "level": "amber",
        "since": now - 600.0,
        "detail": "cpu above 85% for 10 minutes",
        "top_session": None,
    }
    long_name = "p" * 60
    for host_id in ("host_a", "host_b", "host_c"):
        _connect(hub, host_id=host_id, now=now)
        rows = [
            ResourceProcessRow(
                pid=index,
                ppid=0,
                name=f"{long_name}{index}",
                role="runner",
                session_id=None,
                cpu_pct=float(index),
                rss=1024 * 1024,
                started_at=now - index,
            )
            for index in range(200)
        ]
        hub.ingest(host_id=host_id, workspace_id=0, frame=_frame(processes=rows), now=now)
        hub._entries[(0, host_id)].points = [
            {
                "t": now - 60.0,
                "cpu_max": 10.0,
                "mem_used": _GIB,
                "mem_total": 2 * _GIB,
                "disk_pct": 10.0,
                "load1": 0.1,
                "top": [["conv_a", 1.0]],
            }
        ]

    text = _brief(hub, now)

    assert len(text.encode("utf-8")) <= 16_384
    assert "Monitor snapshot, generated" in text
    assert "- [amber] host_a: cpu above 85%" in text
    assert "Server:" in text
    assert "24h: max cpu 10.0%" in text
    for host_id in ("host_a", "host_b", "host_c"):
        assert f"Host {host_id} (" in text
        assert f"Host {host_id} process table:" in text
    assert text.count("24h: max cpu") == 4, "server + one per host"
    assert text.count("coverage 1/1440 min") == 4, "server + one per host"
    assert text.count("top sessions: conv_a 1.0%") == 3
    assert text.count("rows not shown (cap)") >= 3
    assert text.rstrip().endswith(
        "Only Omnigent's own processes are sampled; other processes on these machines "
        "are not listed."
    )


def test_brief_caps_a_large_host_head(tmp_path: Path) -> None:
    """60 online hosts with no process rows still stay within 16 KiB."""
    hub = SystemStatusHub(tmp_path, None)
    now = 1_750_000_000.0
    hub._server_points = [
        {
            "t": now - 60.0,
            "cpu": 10.0,
            "rss": 100 * 1024 * 1024,
            "in_flight": 1,
            "websockets": 1,
            "req": 10,
            "err": 0,
            "load1": 0.5,
            "disk_pct": 40.0,
        }
    ]
    for index in range(60):
        host_id = f"h{index:02d}"
        _connect(hub, host_id=host_id, now=now)
        hub.ingest(host_id=host_id, workspace_id=0, frame=_frame(processes=[]), now=now)
        hub._entries[(0, host_id)].points = [
            {
                "t": now - 60.0,
                "cpu_max": 10.0,
                "mem_used": _GIB,
                "mem_total": 2 * _GIB,
                "disk_pct": 10.0,
                "load1": 0.1,
                "top": [["conv_a", 1.0]],
            }
        ]

    text = _brief(hub, now)

    assert len(text.encode("utf-8")) <= 16_384
    assert text.startswith("Monitor snapshot, generated ")
    assert "Server:" in text
    assert "Latest: cpu 10.0%" in text
    assert text.endswith("… brief truncated at the 16 KB cap\n")


def test_brief_offline_host_shows_only_the_sample_age(tmp_path: Path) -> None:
    """A host with no live tunnel gets one line and no metrics or table."""
    hub = SystemStatusHub(tmp_path, None)
    now = 1_750_000_000.0
    _connect(hub, host_id="host_a", now=now - 10_000.0)
    hub.ingest(host_id="host_a", workspace_id=0, frame=_frame(), now=now - 8100.0)
    _tick(hub, now - 8000.0)
    hub.host_changed(
        host_id="host_a",
        workspace_id=0,
        owner="alice",
        name=None,
        conn_capabilities=None,
        now=now - 100.0,
    )

    text = _brief(hub, now, host_versions={"host_a": "1.2.3"})

    host_lines = [line for line in text.splitlines() if line.startswith("Host host_a")]
    assert len(host_lines) == 1
    assert "— offline, version 1.2.3, last sample 2h13m ago" in host_lines[0]
    assert "Host host_a process table:" not in text
    assert "Latest:" not in text


def test_brief_coverage_counts_distinct_minutes(tmp_path: Path) -> None:
    """300 one-minute points inside the window read as 300/1440."""
    hub = SystemStatusHub(tmp_path, None)
    now = 1_750_000_000.0
    _connect(hub, host_id="host_a", now=now - 100_000.0)
    hub.ingest(host_id="host_a", workspace_id=0, frame=_frame(), now=now - 200.0)
    points = [
        {
            "t": now - 60.0 * (index + 1),
            "cpu_max": 1.0,
            "mem_used": 1,
            "mem_total": 2,
            "disk_pct": 1.0,
            "load1": 0.1,
            "top": [],
        }
        for index in range(300)
    ]
    points.append(dict(points[0]))
    hub._entries[(0, "host_a")].points = points

    text = _brief(hub, now)

    assert "coverage 300/1440 min" in text


def test_cpu_load_lines_persist_rollback_safe_and_hooks_expire_by_sample(tmp_path: Path) -> None:
    """cpu_load_lines stay top-level (rollback-safe); status_entries expire by sample time."""
    from omnigent.host.frames import HostStatusEntry, ResourceGpu

    hub = SystemStatusHub(tmp_path, None)
    now = 1_800_000_000.0
    _connect(hub, host_id="host_win", now=now, workspace_id=1)

    stored = hub.put_settings(
        {"cpu_load_lines": {"hosts": {"host_win": {"heavy": 80, "new_session": 92}}}},
        workspace_id=1,
    )
    assert "load_lines" in stored and stored["load_lines"] == {}
    assert stored["cpu_load_lines"]["1"]["hosts"]["host_win"] == {
        "heavy": 80.0,
        "new_session": 92.0,
    }
    system_status.write_settings(hub.settings_path, stored)
    hub.close()

    hub = SystemStatusHub(tmp_path, None)
    try:
        _connect(hub, host_id="host_win", now=now, workspace_id=1)
        assert hub.effective_cpu_load_lines(1, "host_win").heavy == 80.0
        assert hub.effective_cpu_load_lines(2, "host_win").heavy == 85.0
        assert hub.load_lines_frame(1, "host_win").cpu_heavy == 80.0
        assert hub.load_lines_frame(1, "host_win").cpu_new_session == 92.0

        frame = replace(
            _frame(),
            sampled_at=datetime.fromtimestamp(now, UTC).isoformat(),
            machine=replace(
                _frame().machine,
                cpu_pct=90.0,
                cpu_pct_10s=93.5,
                cpu_pct_60s=90.0,
                cpu_count=24,
                gpu=ResourceGpu(util_pct=44.0, vram_used_mb=5000.0, vram_total_mb=24564.0),
                user_idle_s=12.0,
                memory_pressure="warn",
            ),
            load_level=LoadLevelReport(
                level="heavy_hold",
                reason="cpu",
                since=datetime.fromtimestamp(now - 30, UTC).isoformat(),
                heavy=4.0,
                new_session=5.0,
                lines_synced_at=None,
                basis="cpu",
                cpu_heavy=80.0,
                cpu_new_session=92.0,
                decision_cpu_pct=90.0,
                decision_mem_pct=25.0,
                decision_memory_pressure="warn",
            ),
            status_entries=[
                HostStatusEntry(
                    writer="queue",
                    label="Mode",
                    value="active",
                    reason="user active",
                    since=datetime.fromtimestamp(now - 10, UTC).isoformat(),
                    expires_at=datetime.fromtimestamp(now + 20, UTC).isoformat(),
                )
            ],
        )
        hub.ingest(host_id="host_win", workspace_id=1, frame=frame, now=now)
        live = hub.host_load(1, "host_win", now=now + 5, include_decision=True)
        assert live["level_basis"] == "cpu"
        assert live["cpu_pct"] == {"10s": 93.5, "60s": 90.0}
        assert live["cpu_lines"] == {"heavy": 80.0, "new_session": 92.0}
        assert live["cpu_lines_source"] == "host"
        assert live["gpu"]["util_pct"] == 44.0
        assert live["user_idle_s"] == 12.0
        assert live["decision_cpu_pct"] == 90.0
        assert live["memory_pressure"] == "warn"
        assert live["decision_memory_pressure"] == "warn"
        assert len(live["status_entries"]) == 1
        assert live["status_entries"][0]["writer"] == "queue"

        # Between snapshots an entry stays as sampled: the host pushes when values change,
        # so a refresh-only writer does not flicker on the server's clock.
        later = hub.host_load(1, "host_win", now=now + 25)
        assert len(later["status_entries"]) == 1
        # A snapshot sampled after expires_at drops it; the value change is queued once.
        assert hub.drain_status_changes() == []
        resampled = replace(frame, sampled_at=datetime.fromtimestamp(now + 25, UTC).isoformat())
        hub.ingest(host_id="host_win", workspace_id=1, frame=resampled, now=now + 25)
        assert hub.host_load(1, "host_win", now=now + 26)["status_entries"] == []
        changes = hub.drain_status_changes()
        assert [(change.workspace_id, change.host_id) for change in changes] == [(1, "host_win")]
        hub.ingest(host_id="host_win", workspace_id=1, frame=resampled, now=now + 30)
        assert hub.drain_status_changes() == []

        with pytest.raises(ValueError):
            hub.put_settings(
                {"cpu_load_lines": {"hosts": {"host_win": {"heavy": 95, "new_session": 85}}}},
                workspace_id=1,
            )
    finally:
        hub.close()


def test_view_omits_status_entries_from_nested_last_snapshot(tmp_path: Path) -> None:
    """Fix 6: status view exposes filtered status_entries once, omitting raw last_snapshot copy."""
    from omnigent.host.frames import HostStatusEntry

    now = 1_796_210_000.0
    hub = SystemStatusHub(tmp_path, None)
    try:
        _connect(hub, host_id="host_win", now=now, workspace_id=1)
        frame = replace(
            _frame(),
            sampled_at=datetime.fromtimestamp(now, UTC).isoformat(),
            status_entries=[
                HostStatusEntry(
                    writer="live",
                    label="Mode",
                    value="active",
                    reason=None,
                    since=None,
                    expires_at=datetime.fromtimestamp(now + 60, UTC).isoformat(),
                ),
                HostStatusEntry(
                    writer="stale",
                    label="Old",
                    value="expired",
                    reason=None,
                    since=None,
                    expires_at=datetime.fromtimestamp(now - 5, UTC).isoformat(),
                ),
            ],
        )
        hub.ingest(host_id="host_win", workspace_id=1, frame=frame, now=now)
        view = hub.view(
            user_id="alice",
            is_admin=True,
            own_host_ids=set(),
            own_offline_hosts=[],
            workspace_id=1,
            summary=False,
        )
        host_row = next(row for row in view["hosts"] if row["host_id"] == "host_win")
        assert host_row["last_snapshot"] is not None
        assert "status_entries" not in host_row["last_snapshot"]
        # Only live (unexpired) entry is exposed at top level; if now > expires_at it filters out.
        live = hub.host_load(1, "host_win", now=now + 10)
        assert [e["writer"] for e in live["status_entries"]] == ["live"]
    finally:
        hub.close()


def test_host_load_exposes_presence_omits_raw_snapshot_copy_and_expires(tmp_path: Path) -> None:
    """S3: hub exposes presence + active_cpu_share once, degrades stale/offline to unknown."""
    from omnigent.host.frames import HostPresenceReport

    now = 1_796_210_000.0
    hub = SystemStatusHub(tmp_path, None)
    try:
        _connect(hub, host_id="host_win", now=now, workspace_id=1)
        frame = replace(
            _frame(),
            sampled_at=datetime.fromtimestamp(now, UTC).isoformat(),
            presence=HostPresenceReport(
                state="active",
                since=datetime.fromtimestamp(now - 60, UTC).isoformat(),
                reading_at=datetime.fromtimestamp(now, UTC).isoformat(),
                signals={
                    "user_idle_s": 5.0,
                    "display_required": False,
                    "session_locked": False,
                    "live_play": False,
                    "live_play_reason": None,
                },
            ),
            active_cpu_share=60.0,
        )
        hub.ingest(host_id="host_win", workspace_id=1, frame=frame, now=now)
        view = hub.view(
            user_id="alice",
            is_admin=True,
            own_host_ids=set(),
            own_offline_hosts=[],
            workspace_id=1,
            summary=False,
        )
        host_row = next(row for row in view["hosts"] if row["host_id"] == "host_win")
        assert host_row["last_snapshot"] is not None
        assert "presence" not in host_row["last_snapshot"]
        assert "active_cpu_share" not in host_row["last_snapshot"]

        fresh = hub.host_load(1, "host_win", now=now + 10)
        assert fresh["presence"]["state"] == "active"
        assert fresh["active_cpu_share"] == 60.0

        # Past MAX_READING_AGE_S -> presence degrades to unknown and active_cpu_share clears.
        stale = hub.host_load(1, "host_win", now=now + 200)
        assert stale["presence"]["state"] == "unknown"
        assert stale["presence"]["since"] is None
        assert stale["active_cpu_share"] is None
    finally:
        hub.close()


def test_sustained_findings_work_with_120s_idle_snapshots(tmp_path: Path) -> None:
    """120 s idle snapshots still trigger CPU (10 min), mem (2 consecutive) and disk alerts."""
    hub = SystemStatusHub(tmp_path, None)
    try:
        _connect(hub, host_id="host_idle", now=0.0)

        def _idle_frame(
            *, cpu_pct: float = 10.0, mem_used: int = 4 * _GIB, disk_used: int = 50
        ) -> HostResourceSnapshotFrame:
            return replace(
                _frame(cpu_pct=cpu_pct, mem_used=mem_used, disk_used=disk_used),
                interval_s=120,
            )

        # Single hot 120 s point triggers disk immediately but not memory or 10-min CPU.
        hub.ingest(
            host_id="host_idle",
            workspace_id=0,
            frame=_idle_frame(cpu_pct=92.0, mem_used=15 * _GIB, disk_used=95),
            now=1.0,
        )
        assert _tick(hub, 60.0) is True
        assert (0, "host_idle:disk") in hub._findings
        assert (0, "host_idle:mem") not in hub._findings
        assert (0, "host_idle:cpu") not in hub._findings

        # Empty alternating 60 s server tick keeps the fresh disk finding intact.
        assert _tick(hub, 120.0) is False
        assert (0, "host_idle:disk") in hub._findings

        # Second consecutive 120 s hot point triggers memory finding (no single-spike alarm).
        hub.ingest(
            host_id="host_idle",
            workspace_id=0,
            frame=_idle_frame(cpu_pct=92.0, mem_used=15 * _GIB, disk_used=95),
            now=121.0,
        )
        assert _tick(hub, 180.0) is True
        assert (0, "host_idle:mem") in hub._findings
        assert (0, "host_idle:cpu") not in hub._findings

        # Points 3 and 4 (6 min and 8 min covered) stay below the 10 min CPU sustain line.
        for sample_t, tick_t in ((241.0, 300.0), (361.0, 420.0)):
            _tick(hub, tick_t - 60.0)
            hub.ingest(
                host_id="host_idle",
                workspace_id=0,
                frame=_idle_frame(cpu_pct=92.0, mem_used=15 * _GIB, disk_used=95),
                now=sample_t,
            )
            assert _tick(hub, tick_t) is False
        assert (0, "host_idle:cpu") not in hub._findings

        # Point 5 reaches 10 min covered (5 x 120 s) -> CPU finding fires.
        _tick(hub, 480.0)
        hub.ingest(
            host_id="host_idle",
            workspace_id=0,
            frame=_idle_frame(cpu_pct=92.0, mem_used=15 * _GIB, disk_used=95),
            now=481.0,
        )
        assert _tick(hub, 540.0) is True
        assert (0, "host_idle:cpu") in hub._findings

        # Stale tail past 120 s + 90 s slack clears all resource findings.
        assert _tick(hub, 800.0) is True
        assert (0, "host_idle:cpu") not in hub._findings
        assert (0, "host_idle:mem") not in hub._findings
        assert (0, "host_idle:disk") not in hub._findings
    finally:
        hub.close()


def test_urgent_pushes_with_120s_interval_do_not_double_count_cpu_sustain(tmp_path: Path) -> None:
    """Urgent snapshots 60 s apart carrying interval_s=120 cannot fire 10-min CPU in 5 min."""
    hub = SystemStatusHub(tmp_path, None)
    try:
        _connect(hub, host_id="host_urgent", now=0.0)
        for minute in range(5):
            hub.ingest(
                host_id="host_urgent",
                workspace_id=0,
                frame=replace(_frame(cpu_pct=95.0), interval_s=120),
                now=minute * 60.0 + 1.0,
            )
            assert _tick(hub, (minute + 1) * 60.0) is False
        assert (0, "host_urgent:cpu") not in hub._findings

        # Continuing through minute 9 (oldest 120 s + 8 x 60 s = 600 s) reaches 10 min.
        for minute in range(5, 8):
            hub.ingest(
                host_id="host_urgent",
                workspace_id=0,
                frame=replace(_frame(cpu_pct=95.0), interval_s=120),
                now=minute * 60.0 + 1.0,
            )
            assert _tick(hub, (minute + 1) * 60.0) is False
        hub.ingest(
            host_id="host_urgent",
            workspace_id=0,
            frame=replace(_frame(cpu_pct=95.0), interval_s=120),
            now=8 * 60.0 + 1.0,
        )
        assert _tick(hub, 9 * 60.0) is True
        assert (0, "host_urgent:cpu") in hub._findings
    finally:
        hub.close()


def test_sustained_window_handles_mixed_idle_and_fast_points(tmp_path: Path) -> None:
    """Switching from 120 s idle to 10 s fast snapshots accumulates exact sustained duration."""
    hub = SystemStatusHub(tmp_path, None)
    try:
        _connect(hub, host_id="host_mix", now=0.0)
        # 3 idle points (360 s covered) at ticks 120, 240, 360.
        for sample_t, tick_t in ((61.0, 120.0), (181.0, 240.0), (301.0, 360.0)):
            hub.ingest(
                host_id="host_mix",
                workspace_id=0,
                frame=replace(_frame(cpu_pct=95.0), interval_s=120),
                now=sample_t,
            )
            assert _tick(hub, tick_t) is False
        # 4 fast minute points (240 s covered) at ticks 420, 480, 540, 600 -> total 600 s.
        for tick_t in (420.0, 480.0, 540.0):
            hub.ingest(
                host_id="host_mix",
                workspace_id=0,
                frame=replace(_frame(cpu_pct=95.0), interval_s=10),
                now=tick_t - 30.0,
            )
            assert _tick(hub, tick_t) is False
        hub.ingest(
            host_id="host_mix",
            workspace_id=0,
            frame=replace(_frame(cpu_pct=95.0), interval_s=10),
            now=570.0,
        )
        assert _tick(hub, 600.0) is True
        assert (0, "host_mix:cpu") in hub._findings
    finally:
        hub.close()


async def test_wait_for_viewer_blocks_until_mark_viewer_and_returns_immediately_when_leased(
    tmp_path: Path,
) -> None:
    """Fast-loop viewer waiter sleeps with zero polling when idle and wakes on mark_viewer."""
    import asyncio

    hub = SystemStatusHub(tmp_path, None)
    try:
        waiter = asyncio.create_task(hub.wait_for_viewer())
        await asyncio.sleep(0.05)
        assert not waiter.done()

        hub.mark_viewer(["host_a"], workspace_id=0, now=1000.0)
        await asyncio.wait_for(waiter, timeout=1.0)

        # Already leased -> returns immediately without blocking.
        await asyncio.wait_for(hub.wait_for_viewer(), timeout=1.0)
    finally:
        hub.close()


def test_huge_interval_in_frame_or_history_clamps_without_overflow(tmp_path: Path) -> None:
    """Out-of-range integer interval_s never raises OverflowError in tick() or view()."""
    now = time.time()
    hub = SystemStatusHub(tmp_path, None)
    try:
        _connect(hub, host_id="host_huge", now=now)
        hub.ingest(
            host_id="host_huge",
            workspace_id=0,
            frame=replace(_frame(cpu_pct=95.0), interval_s=10**400),
            now=now + 1.0,
        )
        _tick(hub, now + 60.0)
        assert hub._entries[(0, "host_huge")].points[-1]["interval_s"] == 180

        # Persisted history point with out-of-range int also clamps safely.
        hub._entries[(0, "host_huge")].points.append(
            {"t": now + 120.0, "obs_t": 10**400, "interval_s": 10**400, "cpu_avg": 95.0}
        )
        _tick(hub, now + 120.0)
        # Full view overhead calculation also handles huge interval_s without OverflowError.
        view = hub.view(
            user_id="alice",
            is_admin=True,
            own_host_ids=set(),
            own_offline_hosts=[],
            workspace_id=0,
            summary=False,
        )
        assert "host_huge" in view["monitor_overhead"]["hosts"]
    finally:
        hub.close()


def test_repeated_gaps_do_not_trigger_sustained_cpu_alert(tmp_path: Path) -> None:
    """Ten hot 60 s points with every other minute missing must not trigger a 10-min CPU alert."""
    hub = SystemStatusHub(tmp_path, None)
    try:
        _connect(hub, host_id="host_gappy", now=0.0)
        for index in range(10):
            obs_t = index * 120.0 + 1.0
            tick_t = index * 120.0 + 60.0
            hub.ingest(
                host_id="host_gappy",
                workspace_id=0,
                frame=_frame(cpu_pct=95.0),
                now=obs_t,
            )
            assert _tick(hub, tick_t) is False
            _tick(hub, tick_t + 60.0)
        assert (0, "host_gappy:cpu") not in hub._findings
    finally:
        hub.close()


def test_replayed_cached_snapshot_does_not_count_as_second_observation(tmp_path: Path) -> None:
    """Resending the same cached hot frame across a minute close cannot trigger a 2-point alert."""
    base_now = 1_796_210_000.0
    hub = SystemStatusHub(tmp_path, None)
    try:
        _connect(hub, host_id="host_replay", now=base_now)
        hot_frame = replace(
            _frame(mem_used=15 * _GIB, mem_total=16 * _GIB),
            sampled_at=datetime.fromtimestamp(base_now + 59.0, UTC).isoformat(),
            interval_s=120,
        )
        hub.ingest(host_id="host_replay", workspace_id=0, frame=hot_frame, now=base_now + 59.0)
        assert _tick(hub, base_now + 60.0) is False
        # Reconnect resends the identical cached frame 2 s later across the minute boundary.
        hub.ingest(host_id="host_replay", workspace_id=0, frame=hot_frame, now=base_now + 61.0)
        assert _tick(hub, base_now + 120.0) is False
        assert (0, "host_replay:mem") not in hub._findings
    finally:
        hub.close()


def test_urgent_pushes_across_minute_boundary_do_not_inflate_duration(tmp_path: Path) -> None:
    """Snapshots 2 s apart straddling a minute close credit 2 s, not 60 s."""
    hub = SystemStatusHub(tmp_path, None)
    try:
        _connect(hub, host_id="host_edge", now=0.0)
        # Pair 1: t=59 (tick 60) and t=61 (tick 120) -> only 2 s apart.
        hub.ingest(
            host_id="host_edge",
            workspace_id=0,
            frame=replace(_frame(cpu_pct=95.0), interval_s=120),
            now=59.0,
        )
        assert _tick(hub, 60.0) is False
        hub.ingest(
            host_id="host_edge",
            workspace_id=0,
            frame=replace(_frame(cpu_pct=95.0), interval_s=120),
            now=61.0,
        )
        assert _tick(hub, 120.0) is False
        # Even with 3 more closely spaced pushes (total elapsed < 200 s), 10-min CPU does not fire.
        for obs_t, tick_t in ((179.0, 180.0), (181.0, 240.0), (239.0, 300.0)):
            hub.ingest(
                host_id="host_edge",
                workspace_id=0,
                frame=replace(_frame(cpu_pct=95.0), interval_s=120),
                now=obs_t,
            )
            assert _tick(hub, tick_t) is False
        assert (0, "host_edge:cpu") not in hub._findings
    finally:
        hub.close()


def test_host_load_names_a_pegged_process_the_machine_average_hides(tmp_path: Path) -> None:
    """One process at a full core on a 32-core host reads ~3 % machine-wide but is flagged."""
    now = 1_796_210_000.0
    hub = SystemStatusHub(tmp_path, None)

    def rows(harness_cpu: float) -> list[ResourceProcessRow]:
        return [
            ResourceProcessRow(
                pid=10, ppid=1, name="omnigent", role="daemon", session_id=None, cpu_pct=2.0, rss=1
            ),
            ResourceProcessRow(
                pid=20,
                ppid=10,
                name="node",
                role="harness",
                session_id="conv_a",
                cpu_pct=harness_cpu,
                rss=1,
            ),
            # A folded row sums many processes; it is never "one process".
            ResourceProcessRow(
                pid=0,
                ppid=20,
                name="12 more",
                role="folded",
                session_id="conv_a",
                cpu_pct=400.0,
                rss=1,
            ),
        ]

    try:
        _connect(hub, host_id="host_big", now=now)
        stamp = datetime.fromtimestamp(now, UTC).isoformat()
        hub.ingest(
            host_id="host_big",
            workspace_id=0,
            frame=replace(_frame(cpu_pct=3.4, processes=rows(99.0)), sampled_at=stamp),
            now=now,
        )
        load = hub.host_load(0, "host_big", now=now + 1)
        assert load["cpu_pct"]["10s"] == 3.4
        assert load["busiest_process"] == {
            "pid": 20,
            "name": "node",
            "role": "harness",
            "session_id": "conv_a",
            "cpu_pct": 99.0,
            "saturated": True,
        }

        hub.ingest(
            host_id="host_big",
            workspace_id=0,
            frame=replace(_frame(cpu_pct=3.4, processes=rows(30.0)), sampled_at=stamp),
            now=now + 2,
        )
        quiet = hub.host_load(0, "host_big", now=now + 3)["busiest_process"]
        assert quiet is not None and quiet["saturated"] is False and quiet["cpu_pct"] == 30.0

        assert hub.host_load(0, "host_big", now=now + 400)["busiest_process"] is None
    finally:
        hub.close()


def test_server_view_reports_loop_delay_and_one_core_cpu(tmp_path: Path) -> None:
    """The server card carries the loop delay and one-core CPU from the latest metrics snapshot."""
    from omnigent.server.performance_metrics import ServerPerformanceMetrics

    clock = [100.0]
    cpu = [0.0]
    metrics = ServerPerformanceMetrics(
        clock=lambda: clock[0],
        process_time_fn=lambda: cpu[0],
        rss_bytes_fn=lambda: 1,
        load_avg_fn=lambda: None,
    )
    hub = SystemStatusHub(tmp_path, metrics)

    def view_server() -> dict:
        view = hub.view(
            user_id="alice",
            is_admin=True,
            own_host_ids=set(),
            own_offline_hosts=[],
            workspace_id=0,
            summary=False,
        )
        return view["server"]["responsiveness"]

    try:
        assert view_server()["loop_delay_max_ms"] is None
        for _ in range(30):
            clock[0] += 1.0
            metrics.record_loop_delay(0.003)
        cpu[0] += 28.5  # 95 % of one core over the 30 s since the baseline
        metrics.last_snapshot = metrics.snapshot()
        server = view_server()
        assert "verdict" not in server
        assert server["cpu_saturated"] is True
        assert server["loop_delay_max_ms"] == pytest.approx(3.0)
    finally:
        hub.close()


def test_server_view_points_and_brief_carry_machine_metrics_and_server_status_entries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Server row and minute points carry machine metrics and valid run/server-status.d entries."""
    from omnigent.server.performance_metrics import (
        ServerMachineSnapshot,
        ServerPerformanceMetrics,
        SystemLoadAverage,
    )

    now = 1_796_210_000.0
    monkeypatch.setattr(system_status.time, "time", lambda: now)
    machine = ServerMachineSnapshot(
        cpu_pct=62.5,
        cpu_pct_60s=60.5,
        mem_available=10 * _GIB,
        mem_total=32 * _GIB,
        swap_used=3 * _GIB,
        swap_total=4 * _GIB,
        swapout_per_s=2048.0,
        memory_pressure={
            "grade": "warn",
            "source": "linux_psi",
            "reading_at": datetime.fromtimestamp(now, UTC).isoformat(),
            "macos_level": None,
            "psi_some_avg60": 14.2,
            "psi_full_avg60": 1.5,
            "commit_pct": None,
            "swapout_per_s": 2048.0,
            "swap_used_pct": 75.0,
        },
        sampled_at=datetime.fromtimestamp(now, UTC).isoformat(),
    )
    metrics = ServerPerformanceMetrics(
        clock=lambda: now,
        process_time_fn=lambda: 0.0,
        rss_bytes_fn=lambda: 512 * 1024 * 1024,
        load_avg_fn=lambda: SystemLoadAverage(16.0, 12.0, 8.0),
        machine_sampler=lambda _mono: machine,
    )
    metrics.last_snapshot = metrics.snapshot()

    status_dir = tmp_path / "run" / "server-status.d"
    status_dir.mkdir(parents=True)
    (status_dir / "door.json").write_text(
        json.dumps(
            {
                "label": "queue",
                "value": "3/4 run",
                "reason": "memory headroom",
                "presentation": {
                    "state": "ok",
                    "label": "Queue",
                    "metrics": [{"label": "Running", "value": 3, "unit": "count"}],
                },
                "since": datetime.fromtimestamp(now - 60, UTC).isoformat(),
                "expires_at": datetime.fromtimestamp(now + 90, UTC).isoformat(),
            }
        ),
        encoding="utf-8",
    )
    (status_dir / "stale.json").write_text(
        json.dumps(
            {
                "label": "old",
                "value": "gone",
                "expires_at": datetime.fromtimestamp(now - 5, UTC).isoformat(),
            }
        ),
        encoding="utf-8",
    )

    hub = SystemStatusHub(tmp_path, metrics)
    hub._server_cpu_count = 32
    try:
        assert _tick(hub, now) is False
        view = hub.view(
            user_id="alice",
            is_admin=True,
            own_host_ids=set(),
            own_offline_hosts=[],
            workspace_id=0,
            summary=False,
        )
        server = view["server"]
        assert server["machine"]["cpu_pct"] == 62.5
        assert server["machine"]["cpu_pct_60s"] == 60.5
        assert server["machine"]["mem_available"] == 10 * _GIB
        assert server["machine"]["mem_total"] == 32 * _GIB
        assert server["machine"]["swap_used"] == 3 * _GIB
        assert server["machine"]["swap_total"] == 4 * _GIB
        assert server["machine"]["swapout_per_s"] == 2048.0
        assert server["machine"]["memory_pressure"]["grade"] == "warn"
        assert server["machine"]["load_per_core"] == pytest.approx(0.5)
        assert [item["writer"] for item in server["status_entries"]] == ["door"]
        assert server["status_entries"][0]["value"] == "3/4 run"
        assert server["status_entries"][0]["presentation"]["metrics"][0]["value"] == 3

        history = hub.history(
            "server", user_id="alice", is_admin=True, own_host_ids=set(), workspace_id=0
        )
        assert history is not None and len(history) == 1
        assert history[0]["machine_cpu_pct"] == 62.5
        assert history[0]["machine_cpu_pct_60s"] == 60.5
        assert history[0]["memory_pressure"] == "warn"
        assert history[0]["load_per_core"] == pytest.approx(0.5)

        brief = hub.brief(
            now=now,
            workspace_id=0,
            own_offline_hosts=[],
            host_versions={},
            server_version="1.0.0",
        )
        assert "machine cpu 62.5%" in brief
        assert "pressure warn" in brief
    finally:
        hub.close()


def test_server_status_d_detects_value_changes_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """run/server-status.d changes queue StatusChange(is_server=True), refreshes stay quiet."""
    now = [1_796_210_000.0]
    monkeypatch.setattr(system_status.time, "time", lambda: now[0])
    hub = SystemStatusHub(tmp_path, None)
    hub.put_settings({"load_lines": {"notices_enabled": True}}, workspace_id=0)
    try:
        # Missing directory: baseline empty, no change queued.
        assert hub.server_status_entries(now=now[0]) == []
        _tick(hub, now[0])
        assert hub.drain_status_changes() == []

        status_dir = tmp_path / "run" / "server-status.d"
        status_dir.mkdir(parents=True)
        hook_file = status_dir / "door.json"
        hook_file.write_text(
            json.dumps(
                {
                    "label": "queue",
                    "value": "2/4 run",
                    "expires_at": datetime.fromtimestamp(now[0] + 90, UTC).isoformat(),
                }
            ),
            encoding="utf-8",
        )
        now[0] += 60.0
        _tick(hub, now[0])
        changes = hub.drain_status_changes()
        assert [(c.workspace_id, c.is_server) for c in changes] == [(0, True)]

        # Refresh-only rewrite (expires_at + reason change, value unchanged): no notice.
        hook_file.write_text(
            json.dumps(
                {
                    "label": "queue",
                    "value": "2/4 run",
                    "reason": "still busy",
                    "expires_at": datetime.fromtimestamp(now[0] + 90, UTC).isoformat(),
                }
            ),
            encoding="utf-8",
        )
        now[0] += 60.0
        _tick(hub, now[0])
        assert hub.drain_status_changes() == []

        # Expiry without rewrite -> value set shrinks -> change queued.
        now[0] += 100.0
        _tick(hub, now[0])
        changes = hub.drain_status_changes()
        assert [(c.workspace_id, c.is_server) for c in changes] == [(0, True)]
    finally:
        hub.close()
