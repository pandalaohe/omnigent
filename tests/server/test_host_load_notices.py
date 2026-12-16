"""Host-load notices use inherited placement, a fake clock and real stores/hub."""

import asyncio
import json
import time
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import cast

import pytest

from omnigent.db.db_models import workspace_scope
from omnigent.host import connect as host_connect
from omnigent.host.frames import LoadLevelReport, decode_host_frame
from omnigent.host.load_level import FACTORY_LINES, LevelState
from omnigent.server.host_load_notices import HostLoadNotices
from omnigent.server.system_status import SystemStatusHub
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from tests.server.test_system_status import _connect, _frame

HOST_A = "a" * 32
HOST_B = "b" * 32
RUNNER = "c" * 32


@pytest.fixture
def notices(db_uri, tmp_path):
    store = SqlAlchemyConversationStore(db_uri)
    hub = SystemStatusHub(tmp_path, None)
    clock = SimpleNamespace(now=100000.0, state="idle", result={}, error=False)
    posts = []

    async def state(parent):
        return clock.state, True

    async def post(request, parent, event, **kwargs):
        posts.append((parent, event.data["content"][0]["text"], kwargs["acting_user_id"]))
        if clock.error:
            raise TimeoutError("lost response")
        return clock.result

    notifier = HostLoadNotices(
        conversation_store=store,
        owner_for=lambda parent: "owner",
        owns_parent=lambda parent: parent.runner_id == RUNNER,
        true_state=state,
        post_event=post,
        clock=lambda: clock.now,
    )
    yield SimpleNamespace(store=store, hub=hub, clock=clock, posts=posts, notifier=notifier)
    hub.close()


@pytest.fixture
def enabled_notices(notices):
    notices.hub.put_settings(
        {"load_lines": {"notices_enabled": True, "queue_enabled": True}}, workspace_id=0
    )
    return notices


def _parent(h, host=HOST_A):
    parent = h.store.create_conversation(
        title="mother", host_id=host, workspace="/opt/work/project", runner_id=RUNNER
    )
    h.store.create_conversation(kind="sub_agent", parent_conversation_id=parent.id, title="child")
    return parent


def _report(h, level, *, host=HOST_A, reason="load", workspace=0):
    now = h.clock.now
    _connect(h.hub, host_id=host, now=now, workspace_id=workspace)
    stamp = datetime.fromtimestamp(now, UTC).isoformat()
    frame = _frame(mem_used=92, mem_total=100)
    h.hub.ingest(
        host_id=host,
        workspace_id=workspace,
        now=now,
        frame=replace(
            frame,
            sampled_at=stamp,
            machine=replace(frame.machine, cpu_count=8, load_per_core=4.25, load_equiv=34),
            load_level=LoadLevelReport(level, reason, stamp, 4, 5, None),
        ),
    )


async def _tick(h):
    await h.notifier.tick(h.hub, None)
    await asyncio.gather(*list(h.notifier._tasks.values()))


async def test_default_off_keeps_load_visible_and_discards_old_transitions(notices):
    h = notices
    _parent(h)
    _report(h, "heavy_hold")
    await _tick(h)
    assert h.posts == []
    assert h.hub.host_load(0, HOST_A, now=h.clock.now)["level"] == "heavy_hold"

    h.hub.put_settings({"load_lines": {"notices_enabled": True}}, workspace_id=0)
    await _tick(h)
    assert h.posts == []
    _report(h, "new_session_hold")
    await _tick(h)
    assert len(h.posts) == 1


async def test_busy_hold_clear_hold_composes_current_level_once(enabled_notices):
    h = enabled_notices
    parent = _parent(h)
    h.clock.state = "busy"
    for level in ("heavy_hold", "normal", "new_session_hold", "heavy_hold"):
        _report(h, level)
        await _tick(h)
        h.clock.now += 60
    assert not h.posts
    h.clock.state = "steerable"
    await _tick(h)
    assert len(h.posts) == 1
    assert h.posts[0][0] == parent.id
    assert "advisory heavy-work hold (current load line 4 per core)" in h.posts[0][1]
    assert "4.25 per core" not in h.posts[0][1]
    assert "agent judgement" in h.posts[0][1]
    assert "test queue" in h.posts[0][1]
    assert "heavy test runs" not in h.posts[0][1].lower()
    assert h.posts[0][2] == "owner"
    await _tick(h)
    assert len(h.posts) == 1


async def test_turning_off_notices_discards_a_pending_delivery(enabled_notices):
    h = enabled_notices
    _parent(h)
    h.clock.state = "busy"
    _report(h, "heavy_hold")
    await _tick(h)
    assert h.posts == []

    h.hub.put_settings({"load_lines": {"notices_enabled": False}}, workspace_id=0)
    h.clock.state = "idle"
    await _tick(h)
    h.hub.put_settings({"load_lines": {"notices_enabled": True}}, workspace_id=0)
    await _tick(h)
    assert h.posts == []


@pytest.fixture
def sample_host_load(enabled_notices, monkeypatch):
    h = enabled_notices
    _connect(h.hub, host_id=HOST_A, now=60000, workspace_id=0)
    monkeypatch.setattr(
        host_connect,
        "time",
        SimpleNamespace(time=lambda: h.clock.now, thread_time=time.thread_time),
    )
    sampler = SimpleNamespace()
    host = SimpleNamespace(
        _resource_sampler=sampler,
        _load_state=LevelState(),
        _load_lines=FACTORY_LINES,
        _load_report=None,
        _load_lines_synced_at=None,
    )

    def sample(at, load):
        h.clock.now = at
        frame = _frame(mem_used=50, mem_total=100)
        sampler.sample_load_per_core = load
        sampler.sample = lambda **_: replace(
            frame,
            sampled_at=datetime.fromtimestamp(at, UTC).isoformat(),
            machine=replace(frame.machine, load_per_core=load),
        )
        report = decode_host_frame(
            host_connect.HostProcess._sample_resource_snapshot(
                cast(host_connect.HostProcess, host), {}, None, 60
            )
        )
        h.hub.ingest(host_id=HOST_A, workspace_id=0, now=at, frame=report)

    return sample


async def test_notice_uses_deciding_minute_even_when_latest_sample_crosses_line(
    enabled_notices, sample_host_load
):
    h = enabled_notices
    _parent(h)
    for at, load in ((60000, 4.5), (60060, 4.5), (60120, 5.8), (60150, 3.2), (60180, 2.01)):
        sample_host_load(at, load)
    await _tick(h)
    assert len(h.posts) == 1
    hold = h.posts[0][1]

    for at, load in ((60240, 2.8), (60300, 3.2), (60360, 4.56)):
        sample_host_load(at, load)
    await _tick(h)
    assert len(h.posts) == 1
    sample_host_load(60420, 4.56)
    sample_host_load(60480, 4.56)
    await _tick(h)
    assert len(h.posts) == 2
    clear = h.posts[1][1]

    assert "is on advisory heavy-work hold" in hold
    assert "deciding minute averaged 4.50 per core and 50.0% memory" in hold
    assert "2.01 per core" not in hold
    assert "is clear" in clear
    assert "deciding minute averaged 3.20 per core and 50.0% memory" in clear
    assert "4.56 per core" not in clear


async def test_pending_notice_labels_the_current_line_after_settings_change(
    enabled_notices, sample_host_load
):
    h = enabled_notices
    _parent(h)
    h.clock.state = "busy"
    for minute in range(4):
        sample_host_load(60000 + 60 * minute, 4.5)
    await _tick(h)
    assert not h.posts

    h.hub.put_settings({"load_lines": {"default": {"heavy": 5, "new_session": 6}}})
    h.clock.state = "idle"
    await _tick(h)
    assert len(h.posts) == 1
    assert "heavy-work hold (current load line 5 per core)" in h.posts[0][1]
    assert "deciding minute averaged 4.50 per core and 50.0% memory" in h.posts[0][1]


async def test_delayed_clear_keeps_deciding_minute_after_spare_to_normal(
    enabled_notices, sample_host_load
):
    h = enabled_notices
    _parent(h)
    for minute, load in enumerate((4.5, 4.5, 4.5, 0.4)):
        sample_host_load(60000 + 60 * minute, load)
    await _tick(h)
    assert len(h.posts) == 1
    assert "is on advisory heavy-work hold" in h.posts[0][1]

    h.clock.state = "busy"
    for minute, load in enumerate((0.4, 0.4, 1.4), start=4):
        sample_host_load(60000 + 60 * minute, load)
    assert h.hub.host_load(0, HOST_A, now=h.clock.now)["level"] == "spare"
    await _tick(h)
    assert len(h.posts) == 1

    for minute, load in enumerate((1.4, 4.56, 0.5), start=7):
        sample_host_load(60000 + 60 * minute, load)
    assert h.hub.host_load(0, HOST_A, now=h.clock.now)["level"] == "normal"
    h.clock.state = "idle"
    await _tick(h)
    assert len(h.posts) == 2
    assert "is clear" in h.posts[1][1]
    assert "deciding minute averaged 0.40 per core and 50.0% memory" in h.posts[1][1]


async def test_step_down_to_heavy_hold_omits_new_session_clear_reading(
    enabled_notices, sample_host_load
):
    h = enabled_notices
    _parent(h)
    for minute, load in enumerate((5.5, 5.5, 5.5, 4.5)):
        sample_host_load(60000 + 60 * minute, load)
    await _tick(h)
    assert len(h.posts) == 1
    assert "is on new-session hold" in h.posts[0][1]
    assert "deciding minute averaged 5.50 per core and 50.0% memory" in h.posts[0][1]

    for minute, load in enumerate((4.5, 2.0, 4.5), start=4):
        sample_host_load(60000 + 60 * minute, load)
    assert h.hub.host_load(0, HOST_A, now=h.clock.now)["level"] == "heavy_hold"
    await _tick(h)
    assert len(h.posts) == 1

    sample_host_load(60420, 4.5)
    sample_host_load(60480, 4.5)
    await _tick(h)
    assert len(h.posts) == 2
    assert "is on advisory heavy-work hold (current load line 4 per core)" in h.posts[1][1]
    assert "agent judgement" in h.posts[1][1]
    assert "test queue" in h.posts[1][1]
    assert "deciding minute" not in h.posts[1][1]


async def test_cooldown_and_spare_clear_then_normal_are_quiet(enabled_notices):
    h = enabled_notices
    _parent(h)
    _report(h, "heavy_hold", reason="memory")
    await _tick(h)
    assert "heavy-work hold (current memory line 90%)" in h.posts[0][1]
    assert "92.0%" not in h.posts[0][1]
    h.clock.now += 299
    _report(h, "spare", reason=None)
    await _tick(h)
    assert len(h.posts) == 1
    h.clock.now += 1
    await _tick(h)
    assert "discretionary work may resume" in h.posts[1][1]
    assert "test queue" in h.posts[1][1]
    for level in ("normal", "spare", "normal"):
        h.clock.now += 300
        _report(h, level, reason=None)
        await _tick(h)
    assert len(h.posts) == 2


async def test_recipients_inherit_host_and_include_parent_own_host(enabled_notices):
    h = enabled_notices
    inherited = _parent(h)
    other = _parent(h, HOST_B)
    cross = h.store.create_conversation(
        title="cross-host mother", host_id=HOST_A, workspace="/opt/work/project", runner_id=RUNNER
    )
    h.store.create_conversation(
        kind="sub_agent",
        parent_conversation_id=cross.id,
        host_id=HOST_B,
        workspace="/opt/work/other",
    )
    archived = _parent(h)
    h.store.update_conversation(archived.id, archived=True)
    closed = _parent(h)
    h.store.set_labels(closed.id, {"omnigent.closed": "true"})
    _report(h, "heavy_hold")
    await _tick(h)
    recipients = {parent for parent, _, _ in h.posts}
    assert recipients == {inherited.id, cross.id}
    assert other.id not in recipients


@pytest.mark.parametrize("outcome", ["rejected", "uncertain"])
async def test_definite_failure_retries_but_lost_response_spends_budget(enabled_notices, outcome):
    h = enabled_notices
    _parent(h)
    _report(h, "new_session_hold")
    h.clock.result = {"forwarded": False}
    h.clock.error = outcome == "uncertain"
    await _tick(h)
    assert "queued and start automatically" in h.posts[0][1]
    h.clock.result, h.clock.error = {}, False
    await _tick(h)
    assert len(h.posts) == (2 if outcome == "rejected" else 1)


async def test_workspace_and_archived_after_mark_are_isolated(enabled_notices):
    h = enabled_notices
    _parent(h)
    with workspace_scope(2):
        parent = _parent(h)
    h.clock.state = "busy"
    h.hub.put_settings({"load_lines": {"notices_enabled": True}}, workspace_id=2)
    _report(h, "heavy_hold", workspace=2)
    await _tick(h)
    with workspace_scope(2):
        h.store.update_conversation(parent.id, archived=True)
    h.clock.state = "idle"
    await _tick(h)
    assert not h.posts


async def test_readiness_probe_does_not_deliver_an_old_level(enabled_notices):
    h = enabled_notices
    _parent(h)
    _report(h, "new_session_hold")

    async def state(parent):
        _report(h, "heavy_hold", reason="memory")
        return "idle", True

    h.notifier._true_state = state
    await _tick(h)
    assert len(h.posts) == 1
    assert "heavy-work hold (current memory line 90%)" in h.posts[0][1]


async def test_owner_read_failure_keeps_pending_until_retry(enabled_notices):
    h = enabled_notices
    _parent(h)
    _report(h, "heavy_hold")

    def unavailable(parent):
        raise RuntimeError("owner lookup unavailable")

    h.notifier._owner_for = unavailable
    await _tick(h)
    assert not h.posts
    h.notifier._owner_for = lambda parent: "owner"
    await _tick(h)
    assert len(h.posts) == 1


async def test_slow_posts_are_bounded_without_blocking_tick_or_duplicate_delivery(enabled_notices):
    h = enabled_notices
    parents = [_parent(h) for _ in range(6)]
    _report(h, "heavy_hold")
    started, release = asyncio.Event(), asyncio.Event()
    posts = []
    active = peak = 0

    async def slow_post(request, parent, event, **kwargs):
        nonlocal active, peak
        posts.append(parent)
        active += 1
        peak = max(peak, active)
        if active == 4:
            started.set()
        await release.wait()
        active -= 1
        return {}

    h.notifier._post_event = slow_post
    try:
        await asyncio.wait_for(h.notifier.tick(h.hub, None), timeout=2)
        await asyncio.wait_for(started.wait(), timeout=2)
        await asyncio.wait_for(h.notifier.tick(h.hub, None), timeout=2)
        assert len(posts) == 4
        assert len(h.notifier._tasks) == 6
        release.set()
        await asyncio.gather(*list(h.notifier._tasks.values()))
        assert peak == 4
        assert set(posts) == {parent.id for parent in parents}
        assert len(posts) == 6
    finally:
        release.set()
        await h.notifier.shutdown()


async def test_queue_disabled_notice_does_not_promise_automatic_start(enabled_notices):
    h = enabled_notices
    _parent(h)
    h.hub.put_settings({"load_lines": {"queue_enabled": False}}, workspace_id=0)
    _report(h, "new_session_hold")
    await _tick(h)
    assert "heavy test runs" not in h.posts[0][1].lower()
    assert "test queue" in h.posts[0][1]
    assert "queuing is disabled" in h.posts[0][1]
    assert "queued and start automatically" not in h.posts[0][1]


async def test_cpu_basis_notice_and_hosts_line_use_cpu_units(enabled_notices):
    from omnigent.server.host_load_notices import hosts_line

    h = enabled_notices
    _parent(h)
    now = h.clock.now
    _connect(h.hub, host_id=HOST_A, now=now, workspace_id=0)
    stamp = datetime.fromtimestamp(now, UTC).isoformat()
    frame = _frame(mem_used=50, mem_total=100)
    h.hub.ingest(
        host_id=HOST_A,
        workspace_id=0,
        now=now,
        frame=replace(
            frame,
            sampled_at=stamp,
            machine=replace(frame.machine, cpu_pct=91.0, cpu_pct_10s=94.0, cpu_pct_60s=91.0),
            load_level=LoadLevelReport(
                level="heavy_hold",
                reason="cpu",
                since=stamp,
                heavy=4.0,
                new_session=5.0,
                lines_synced_at=None,
                basis="cpu",
                cpu_heavy=85.0,
                cpu_new_session=95.0,
                decision_cpu_pct=91.0,
                decision_mem_pct=50.0,
            ),
        ),
    )
    await _tick(h)
    assert len(h.posts) == 1
    assert "current CPU line 85%" in h.posts[0][1]
    assert "deciding window averaged 91.0% CPU and 50.0% memory" in h.posts[0][1]
    assert "per core" not in h.posts[0][1]
    line = hosts_line(h.hub, 0, {HOST_A}, now)
    assert "94% CPU heavy_hold (cpu; advisory; test queue handles tests)" in line

    _report(h, "new_session_hold", host=HOST_B, reason="load")
    line_both = hosts_line(h.hub, 0, {HOST_A, HOST_B}, now)
    assert (
        "new_session_hold (load; agent children queue if enabled; test queue handles tests)"
        in line_both
    )


def _status(h, values, *, host=HOST_A, reason="from the writer"):
    """Ingest a fresh snapshot carrying one ``slots-writer`` entry per label."""
    from omnigent.host.frames import HostStatusEntry

    now = h.clock.now
    _connect(h.hub, host_id=host, now=now, workspace_id=0)
    stamp = datetime.fromtimestamp(now, UTC).isoformat()
    frame = _frame(mem_used=50, mem_total=100)
    h.hub.ingest(
        host_id=host,
        workspace_id=0,
        now=now,
        frame=replace(
            frame,
            sampled_at=stamp,
            load_level=LoadLevelReport("normal", None, stamp, 4, 5, None),
            status_entries=[
                HostStatusEntry(
                    writer="slots-writer",
                    label=label,
                    value=value,
                    reason=reason,
                    expires_at=datetime.fromtimestamp(now + 90, UTC).isoformat(),
                )
                for label, value in values.items()
            ],
        ),
    )


async def _status_tick(h):
    await h.notifier.tick(h.hub, None)
    await asyncio.gather(
        *list(h.notifier._tasks.values()), *list(h.notifier._status_tasks.values())
    )


async def test_status_change_notice_is_coalesced_and_skips_refreshes(enabled_notices):
    h = enabled_notices
    parent = _parent(h)
    _status(h, {"slots": "2"})
    await _status_tick(h)
    assert h.posts == []  # first sight after start: the parent's context already has it

    h.clock.now += 30
    _status(h, {"slots": "2"}, reason="refreshed")
    await _status_tick(h)
    assert h.posts == []

    h.clock.now += 30
    _status(h, {"slots": "1"})
    await _status_tick(h)
    assert len(h.posts) == 1
    assert h.posts[0][0] == parent.id
    assert h.posts[0][1].startswith("[System: host status] Host ")
    assert "slots=1 (slots-writer; from the writer) (was 2)" in h.posts[0][1]

    # A second change inside the window waits, then arrives with the latest value only.
    h.clock.now += 10
    _status(h, {"slots": "0"})
    await _status_tick(h)
    h.clock.now += 10
    _status(h, {"slots": "3"})
    await _status_tick(h)
    assert len(h.posts) == 1
    h.clock.now += 45
    _status(h, {"slots": "3"})
    await _status_tick(h)
    assert len(h.posts) == 2
    assert "slots=3 (slots-writer; from the writer) (was 1)" in h.posts[1][1]

    # A change that reverts before delivery sends nothing.
    h.clock.state = "busy"
    h.clock.now += 60
    _status(h, {"slots": "0"})
    await _status_tick(h)
    _status(h, {"slots": "3"})
    h.clock.state = "idle"
    h.clock.now += 60
    await _status_tick(h)
    assert len(h.posts) == 2

    from omnigent.server.host_load_notices import hosts_line

    assert hosts_line(h.hub, 0, {HOST_A}, h.clock.now).endswith("normal [slots=3]")


async def test_status_notice_reaches_a_new_parent_and_reports_removed_entries(enabled_notices):
    h = enabled_notices
    _status(h, {"slots": "2", "door": "open"})
    await _status_tick(h)

    parent = _parent(h)
    h.clock.now += 60
    _status(h, {"slots": "2", "door": "open"})
    await _status_tick(h)
    assert h.posts == []  # no change: new parents are found by the rate-limited rescan

    h.clock.now += 600
    _status(h, {"slots": "2", "door": "open"})
    await _status_tick(h)
    assert [post[0] for post in h.posts] == [parent.id]
    assert "slots=2 (slots-writer; from the writer); door=open" in h.posts[0][1]
    assert "(was" not in h.posts[0][1]

    h.clock.now += 60
    _status(h, {"slots": "2"})
    await _status_tick(h)
    assert len(h.posts) == 2
    assert "No longer reported: door." in h.posts[1][1]


async def test_first_entry_after_an_empty_start_reaches_existing_parents(enabled_notices):
    h = enabled_notices
    parent = _parent(h)
    _status(h, {})
    await _status_tick(h)
    h.clock.now += 60
    _status(h, {"slots": "2"})
    await _status_tick(h)
    assert [post[0] for post in h.posts] == [parent.id]
    assert "slots=2 (slots-writer; from the writer)" in h.posts[0][1]


async def test_failed_scan_keeps_the_change_and_a_parent_without_children_gets_none(
    enabled_notices,
):
    h = enabled_notices
    parent = _parent(h)
    leaving = _parent(h)
    _status(h, {"slots": "2"})
    await _status_tick(h)

    real_map = h.notifier._recipient_map

    def broken(hosts):
        raise RuntimeError("store unavailable")

    h.notifier._recipient_map = broken
    h.clock.now += 60
    _status(h, {"slots": "1"})
    await _status_tick(h)
    assert h.posts == []

    h.notifier._recipient_map = real_map
    for child in h.store.list_conversations(kind="sub_agent", include_archived=False).data:
        if child.parent_conversation_id == leaving.id:
            h.store.update_conversation(child.id, archived=True)
    h.clock.now += 60
    _status(h, {"slots": "1"})
    await _status_tick(h)
    assert [post[0] for post in h.posts] == [parent.id]
    assert not any(key[1] == leaving.id for key in h.notifier._status_deliveries)


async def test_change_during_first_scan_is_not_swallowed_as_baseline(enabled_notices):
    h = enabled_notices
    parent = _parent(h)
    _status(h, {"slots": "2"})

    real_map = h.notifier._recipient_map

    def mutating_scan(hosts):
        result = real_map(hosts)
        h.clock.now += 5
        _status(h, {"slots": "1"})
        return result

    h.notifier._recipient_map = mutating_scan
    await _status_tick(h)
    assert [post[0] for post in h.posts] == [parent.id]
    assert "slots=1 (slots-writer; from the writer) (was 2)" in h.posts[0][1]

    # The change drained on the next tick already matches what was delivered.
    h.notifier._recipient_map = real_map
    h.clock.now += 65
    await _status_tick(h)
    assert len(h.posts) == 1


async def test_pending_notice_held_on_scan_failure_and_dropped_if_children_leave(
    enabled_notices,
):
    h = enabled_notices
    leaving = _parent(h)
    _status(h, {"slots": "2"})
    await _status_tick(h)

    # Busy parent gets a pending notice, then loses its last child.
    h.clock.state = "busy"
    h.clock.now += 60
    _status(h, {"slots": "1"})
    await _status_tick(h)
    assert h.posts == []

    for child in h.store.list_conversations(kind="sub_agent", include_archived=False).data:
        if child.parent_conversation_id == leaving.id:
            h.store.update_conversation(child.id, archived=True)

    # Even if a subsequent change's scan fails while the parent turns idle, delivery is held.
    real_map = h.notifier._recipient_map

    def broken(hosts):
        raise RuntimeError("store unavailable")

    h.notifier._recipient_map = broken
    h.clock.state = "idle"
    h.clock.now += 60
    _status(h, {"slots": "0"})
    await _status_tick(h)
    assert h.posts == []

    # Even without a new change, a formerly busy parent that lost its children is not woken.
    h.notifier._recipient_map = real_map
    leaving2 = _parent(h)
    h.clock.now += 60
    _status(h, {"slots": "3"})
    await _status_tick(h)
    assert len(h.posts) == 1
    h.clock.state = "busy"
    h.clock.now += 60
    _status(h, {"slots": "4"})
    await _status_tick(h)
    for child in h.store.list_conversations(kind="sub_agent", include_archived=False).data:
        if child.parent_conversation_id == leaving2.id:
            h.store.update_conversation(child.id, archived=True)
    h.clock.state = "idle"
    h.clock.now += 60
    await _status_tick(h)
    assert len(h.posts) == 1


async def test_stale_host_with_pending_notice_skips_parent_probes(enabled_notices):
    h = enabled_notices
    _parent(h)
    _status(h, {"slots": "2"})
    await _status_tick(h)

    h.clock.state = "busy"
    h.clock.now += 60
    _status(h, {"slots": "1"})
    await _status_tick(h)

    # Host goes stale (> 180 s); ticking again must not probe the parent.
    probes = 0

    async def counting_state(parent):
        nonlocal probes
        probes += 1
        return "idle", True

    h.notifier._true_state = counting_state
    h.clock.now += 200
    await _status_tick(h)
    assert probes == 0
    assert h.posts == []


async def test_status_notice_respects_the_notices_setting(notices):
    h = notices
    _parent(h)
    _status(h, {"slots": "2"})
    await _status_tick(h)
    h.clock.now += 60
    _status(h, {"slots": "1"})
    await _status_tick(h)
    assert h.posts == []


async def test_memory_pressure_hold_names_the_grade(enabled_notices):
    h = enabled_notices
    _parent(h)
    now = h.clock.now
    _connect(h.hub, host_id=HOST_A, now=now, workspace_id=0)
    stamp = datetime.fromtimestamp(now, UTC).isoformat()
    frame = _frame(mem_used=60, mem_total=100)
    h.hub.ingest(
        host_id=HOST_A,
        workspace_id=0,
        now=now,
        frame=replace(
            frame,
            sampled_at=stamp,
            machine=replace(frame.machine, memory_pressure="critical"),
            load_level=LoadLevelReport(
                "new_session_hold",
                "memory",
                stamp,
                4,
                5,
                None,
                decision_load_per_core=0.4,
                decision_mem_pct=60.0,
                decision_memory_pressure="critical",
            ),
        ),
    )
    await _tick(h)
    assert len(h.posts) == 1
    assert "is on new-session hold (memory pressure critical)" in h.posts[0][1]


def _write_server_status(
    h, writer: str, label: str, value: str, *, reason: str | None = None
) -> None:
    status_dir = h.hub._data_dir / "run" / "server-status.d"
    status_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "label": label,
        "value": value,
        "expires_at": datetime.fromtimestamp(h.clock.now + 90, UTC).isoformat(),
    }
    if reason is not None:
        payload["reason"] = reason
    (status_dir / f"{writer}.json").write_text(json.dumps(payload), encoding="utf-8")


async def test_server_status_d_notices_coalesce_and_skip_refreshes(enabled_notices):
    from omnigent.server.host_load_notices import hosts_line

    h = enabled_notices
    parent = _parent(h)
    await _status_tick(h)  # empty server-status.d baseline
    assert h.posts == []

    h.clock.now += 60
    _write_server_status(h, "door", "queue", "2/4 run", reason="admission")
    await _status_tick(h)
    assert len(h.posts) == 1
    assert h.posts[0][0] == parent.id
    assert "Server status:" in h.posts[0][1]
    assert "queue=2/4 run (door; admission)" in h.posts[0][1]

    # Refresh-only rewrite inside the 60 s window: unchanged value sends no notice.
    h.clock.now += 30
    _write_server_status(h, "door", "queue", "2/4 run", reason="refreshed")
    await _status_tick(h)
    assert len(h.posts) == 1

    # Second change within 60 s of the first delivery coalesces; delivers once window elapses.
    h.clock.now += 10
    _write_server_status(h, "door", "queue", "4/4 run")
    await _status_tick(h)
    h.clock.now += 10
    _write_server_status(h, "door", "queue", "1/4 run")
    await _status_tick(h)
    assert len(h.posts) == 1

    h.clock.now += 15
    _write_server_status(h, "door", "queue", "1/4 run")
    await _status_tick(h)
    assert len(h.posts) == 2
    assert "queue=1/4 run (door) (was 2/4 run)" in h.posts[1][1]

    assert hosts_line(h.hub, 0, set(), h.clock.now) == "Hosts: server [queue=1/4 run]"

    # Expiry triggers removal notice once expired.
    h.clock.now += 100
    await _status_tick(h)
    assert len(h.posts) == 3
    assert "No longer reported: queue." in h.posts[2][1]


async def test_server_status_d_notices_skip_non_admin_parents(enabled_notices):
    h = enabled_notices
    admin_parent = _parent(h)
    _parent(h)
    h.notifier._owner_for = lambda parent: "admin" if parent.id == admin_parent.id else "member"
    h.notifier._is_admin_owner = lambda owner: owner == "admin"

    await _status_tick(h)  # empty server-status.d baseline
    h.clock.now += 60
    _write_server_status(h, "door", "queue", "2/4 run")
    await _status_tick(h)
    assert [post[0] for post in h.posts] == [admin_parent.id]


async def test_server_status_d_reuses_app_poll_and_holds_on_transient_io_error(
    enabled_notices, monkeypatch: pytest.MonkeyPatch
):
    """A pre-polled tick does not re-poll, and ok=False avoids false removal notices."""
    h = enabled_notices
    parent = _parent(h)
    await _status_tick(h)  # empty server-status.d baseline

    h.clock.now += 60
    _write_server_status(h, "door", "queue", "1/4 run")
    await _status_tick(h)
    assert len(h.posts) == 1
    assert "queue=1/4 run" in h.posts[0][1]

    # Trigger a change inside the 60s cooldown so delivery stays pending, then simulate
    # a transient directory I/O failure (ok=False) supplied by the outer tick loop.
    h.clock.now += 15
    _write_server_status(h, "door", "queue", "2/4 run")
    await _status_tick(h)
    assert len(h.posts) == 1

    calls: list[float] = []
    monkeypatch.setattr(
        h.hub,
        "poll_server_status",
        lambda *, now: calls.append(now) or ([], False),
    )
    h.clock.now += 60
    poll_res = h.hub.poll_server_status(now=h.clock.now)
    assert len(calls) == 1
    await h.notifier.tick(h.hub, None, server_status_poll=poll_res)
    await asyncio.sleep(0)
    assert len(calls) == 1  # notifier did not re-poll when given server_status_poll
    assert len(h.posts) == 1  # no false "No longer reported" notice during ok=False

    # Recovery with ok=True delivers the real pending value.
    monkeypatch.undo()
    h.clock.now += 60
    _write_server_status(h, "door", "queue", "2/4 run")
    await _status_tick(h)
    assert len(h.posts) == 2
    assert "queue=2/4 run" in h.posts[1][1]
    assert parent.id == h.posts[1][0]
