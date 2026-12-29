"""Tests for concurrency-only queuing, outage cancellation, and recovery notices."""

from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from omnigent.server.auth import LEVEL_OWNER, RESERVED_USER_LOCAL
from omnigent.server.child_cap import CHILD_CAP_LABEL_KEY, ChildCapLocks
from omnigent.server.dispatch_availability import DispatchAvailabilityNotices
from omnigent.server.host_load_queue import LABEL, HostLoadQueue, held_host
from omnigent.server.session_choice import (
    CHOICE_LABEL,
    QUOTA_OR_ROUTE_FAULT_WHYS,
    SLOT_LABEL,
    ChoiceRequest,
    SessionChoice,
    parse_session_choice,
    plan_choice,
)
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.usage.contract import UsageAccountView, UsageWindowView
from tests._helpers.polling import poll_until_async

HOST = "11111111111111111111111111111111"
OWNER_A = "owner-a@example.test"
OWNER_B = "owner-b@example.test"


def _settings_with_link(
    agent: str = "agent-a",
    *,
    model: str = "model-a",
    pool: str = "pool-a",
    max_running: int | None = 1,
) -> SessionChoice:
    raw = {
        "schemaVersion": 1,
        "hosts": {
            HOST: {
                "work": [
                    [
                        {
                            "links": [
                                {
                                    "agent": agent,
                                    "model": model,
                                    "meter": pool,
                                }
                            ]
                        }
                    ]
                ]
            }
        },
        "workTypes": [{"id": "work", "label": "Work", "ifFull": "queue"}],
        "limits": {
            pool: {
                "reserve": {"mode": "total", "window": "7d", "pct": 10, "stopPct": 5},
                **({"maxRunning": max_running} if max_running is not None else {}),
            }
        },
    }
    return parse_session_choice(raw)


def _reading(pool: str, *, used: float = 20.0, now: float = 1000.0) -> UsageAccountView:
    state = "exhausted" if used >= 100 else ("ok" if used < 85 else "low")
    return UsageAccountView(
        id=pool,
        kind="account",
        display_name=pool,
        freshness="fresh",
        state=state,
        windows=[
            UsageWindowView(
                id="7d",
                kind="weekly",
                remaining_pct=max(0.0, 100.0 - used),
                resets_at=now + 86400,
                window_minutes=10080,
                state=state,
            )
        ],
    )


def test_mixed_busy_and_quota_fault_refuses_without_queueing() -> None:
    now = 1000.0
    raw = {
        "hosts": {
            HOST: {
                "work": [
                    [
                        {
                            "links": [
                                {
                                    "agent": "agent-a",
                                    "model": "m1",
                                    "meter": "pool-a",
                                },
                                {"agent": "agent-b", "model": "m2", "meter": "pool-b"},
                            ]
                        }
                    ]
                ]
            }
        },
        "workTypes": [{"id": "work", "label": "Work", "ifFull": "queue"}],
        "limits": {"pool-a": {"maxRunning": 1}},
    }
    settings = parse_session_choice(raw)
    req = ChoiceRequest(OWNER_A, HOST)
    plan = plan_choice(
        settings,
        "work",
        req,
        {
            "pool-a": _reading("pool-a", used=20.0, now=now),
            "pool-b": _reading("pool-b", used=100.0, now=now),
        },
        {"pool-a": ("running-1",)},
        {},
        {},
        {},
        now=now,
    )
    assert plan.choice.outcome == "ask"
    assert {item.why for item in plan.choice.skipped} >= {"busy", "exhausted"}
    assert plan.choice.clears_at == now + 86400


def test_quota_and_route_faults_never_queue_even_with_future_clears_at() -> None:
    now = 1000.0
    settings = _settings_with_link(max_running=None)
    req = ChoiceRequest(OWNER_A, HOST)

    for cooldowns, readings in (
        ({}, {"pool-a": _reading("pool-a", used=100.0, now=now)}),
        ({"pool-a": now + 600}, {"pool-a": _reading("pool-a", used=10.0, now=now)}),
        ({}, {"pool-a": _reading("pool-a", used=92.0, now=now)}),
        ({}, {"pool-a": _reading("pool-a", used=96.0, now=now)}),
    ):
        plan = plan_choice(
            settings,
            "work",
            req,
            readings,
            {},
            {},
            cooldowns,
            {},
            now=now,
        )
        assert plan.choice.outcome == "ask"
        assert plan.choice.skipped[0].why in QUOTA_OR_ROUTE_FAULT_WHYS

    # Pure temporary concurrency still queues cleanly.
    busy_plan = plan_choice(
        _settings_with_link(max_running=1),
        "work",
        req,
        {"pool-a": _reading("pool-a", used=10.0, now=now)},
        {"pool-a": ("child-1",)},
        {},
        {},
        {},
        now=now,
    )
    assert busy_plan.choice.outcome == "hold"
    assert busy_plan.choice.reason == "busy"


@pytest.mark.asyncio
async def test_child_cap_coalesces_single_notice_and_skips_archived_parent(db_uri: str) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    parent = store.create_conversation(
        host_id=HOST,
        workspace="/opt/work/project",
        labels={CHILD_CAP_LABEL_KEY: "1"},
    )
    archived_parent = store.create_conversation(
        host_id=HOST,
        workspace="/opt/work/project",
        labels={CHILD_CAP_LABEL_KEY: "1"},
    )
    notices: list[tuple[str, str]] = []
    sweeper = SimpleNamespace(
        notify_line=AsyncMock(side_effect=lambda sid, line, **_kw: notices.append((sid, line)))
    )
    app = SimpleNamespace(
        state=SimpleNamespace(
            conversation_store=store,
            permission_store=None,
            user_preferences_store=None,
            project_store=None,
            peer_sweeper=sweeper,
        )
    )
    availability = DispatchAvailabilityNotices(store, debounce_s=0.05)
    try:
        availability.record_child_cap_blocked(0, parent.id, RESERVED_USER_LOCAL)
        availability.record_child_cap_blocked(0, archived_parent.id, RESERVED_USER_LOCAL)
        store.update_conversation(archived_parent.id, archived=True)

        # Burst of two release signals coalesces into one notice.
        availability.notify_child_cap_slot_open(app, 0, parent.id)
        availability.notify_child_cap_slot_open(app, 0, parent.id)
        availability.notify_child_cap_slot_open(app, 0, archived_parent.id)
        await asyncio.wait_for(asyncio.gather(*availability._cap_tasks.values()), timeout=5)

        assert len(notices) == 1
        assert notices[0][0] == parent.id
        assert "child slot available" in notices[0][1]

        # Subsequent release without a fresh 409 emits nothing.
        availability.notify_child_cap_slot_open(app, 0, parent.id)
        assert not availability._cap_tasks
        assert len(notices) == 1
    finally:
        await availability.shutdown()


@pytest.mark.asyncio
async def test_availability_watch_coalesces_cross_account_isolated_and_no_prompt_stored(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    parent = store.create_conversation(host_id=HOST, workspace="/opt/work/project")
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.grant(OWNER_A, parent.id, LEVEL_OWNER)
    notices: list[tuple[str, str]] = []
    sweeper = SimpleNamespace(
        notify_line=AsyncMock(side_effect=lambda sid, line, **_kw: notices.append((sid, line)))
    )
    registry = SimpleNamespace(
        get=lambda host_id, workspace_id=None: object() if host_id == HOST else None
    )
    app = SimpleNamespace(
        state=SimpleNamespace(
            conversation_store=store,
            permission_store=permissions,
            user_preferences_store=None,
            project_store=None,
            host_registry=registry,
            host_store=None,
            peer_sweeper=sweeper,
        )
    )
    availability = DispatchAvailabilityNotices(store, debounce_s=0.05)
    key = (0, OWNER_A, parent.id, HOST)
    ready_flag = [False]
    probe_calls = 0

    async def fake_probe(app_arg, parent_arg, watch, now):
        nonlocal probe_calls
        probe_calls += 1
        return (ready_flag[0], "pool-a" if ready_flag[0] else None, None)

    monkeypatch.setattr(availability, "_probe_routing_ready", fake_probe)
    try:
        availability.record_dispatch_blocked(
            app,
            0,
            OWNER_A,
            parent.id,
            HOST,
            work_type="work",
            pools=("pool-a",),
        )
        # Verify minimal watch stores no prompt/body field.
        stored_watch = next(iter(availability._dispatch_watches.values()))
        assert not hasattr(stored_watch, "prompt")
        assert not hasattr(stored_watch, "message")
        assert not hasattr(stored_watch, "body")

        # Cross-account recovery must not wake Owner A.
        availability.notify_owner_recovery(app, 0, OWNER_B, host_id=HOST, pools=("pool-a",))
        assert not availability._dispatch_tasks
        assert probe_calls == 0
        assert notices == []

        # Burst of 20 ready events while still unready coalesces to 1 probe and 0 notices.
        for _ in range(20):
            availability.notify_owner_recovery(app, 0, OWNER_A, host_id=HOST, pools=("pool-a",))
        await asyncio.wait_for(availability._dispatch_tasks[key], timeout=5)
        assert probe_calls == 1
        assert notices == []

        # Once live routing recheck returns ready, emit exactly one notice and clear watch.
        ready_flag[0] = True
        for _ in range(10):
            availability.notify_owner_recovery(app, 0, OWNER_A, host_id=HOST, pools=("pool-a",))
        await asyncio.wait_for(availability._dispatch_tasks[key], timeout=5)
        assert probe_calls == 2
        assert len(notices) == 1
        assert notices[0][0] == parent.id
        assert "dispatch available" in notices[0][1]
        assert not availability._dispatch_watches
        assert key not in availability._dispatch_locks
    finally:
        await availability.shutdown()


@pytest.mark.asyncio
async def test_deadline_recheck_rearms_when_cooldown_extends(db_uri: str, monkeypatch) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    parent = store.create_conversation(host_id=HOST, workspace="/opt/work/project")
    availability = DispatchAvailabilityNotices(store)
    monkeypatch.setattr(availability, "_parent_active", lambda *_: parent)
    monkeypatch.setattr(availability, "_has_child_cap_headroom", lambda *_: True)
    monkeypatch.setattr("omnigent.server.dispatch_availability._DEADLINE_JITTER_RANGE_S", (0, 0))
    extended = time.time() + 120
    probe = AsyncMock(return_value=(False, None, extended))
    monkeypatch.setattr(availability, "_probe_routing_ready", probe)
    app = SimpleNamespace(
        state=SimpleNamespace(host_registry=SimpleNamespace(get=lambda *_a, **_kw: object()))
    )
    key = (0, OWNER_A, parent.id, HOST)
    try:
        availability.record_dispatch_blocked(
            app, *key, work_type="work", pools=("pool-a",), clears_at=time.time() + 0.01
        )
        _, original = availability._deadline_tasks[key]
        await asyncio.wait_for(original, timeout=2.0)
        probe.assert_awaited_once()
        new_deadline, successor = availability._deadline_tasks[key]
        assert new_deadline == extended
        assert successor is not original and not successor.done()
    finally:
        await availability.shutdown()


@pytest.mark.asyncio
async def test_notice_delivery_failure_keeps_watch_for_bounded_retry(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    parent = store.create_conversation(host_id=HOST, workspace="/opt/work/project")
    calls: list[tuple[str, str]] = []

    async def notify_line(session_id: str, line: str, **_kwargs):
        calls.append((session_id, line))
        if len(calls) == 1:
            raise RuntimeError("temporary sweeper failure")

    app = SimpleNamespace(
        state=SimpleNamespace(
            host_registry=SimpleNamespace(get=lambda *_args, **_kwargs: object()),
            peer_sweeper=SimpleNamespace(notify_line=notify_line),
        )
    )
    availability = DispatchAvailabilityNotices(store, debounce_s=0.0)
    key = (0, OWNER_A, parent.id, HOST)
    ready = AsyncMock(return_value=(True, "pool-a", None))
    monkeypatch.setattr(availability, "_parent_active", lambda *_args: parent)
    monkeypatch.setattr(availability, "_has_child_cap_headroom", lambda *_args: True)
    monkeypatch.setattr(availability, "_probe_routing_ready", ready)
    monkeypatch.setattr("omnigent.server.dispatch_availability._NOTICE_RETRY_DELAYS_S", (0.01,))
    try:
        availability.record_dispatch_blocked(app, *key)
        availability.notify_owner_recovery(app, 0, OWNER_A, host_id=HOST)
        await asyncio.wait_for(availability._dispatch_tasks[key], timeout=2.0)
        retry = availability._notice_retry_tasks[key]
        await asyncio.wait_for(retry, timeout=2.0)

        assert len(calls) == 2
        assert key not in availability._dispatch_watches
        assert ready.await_count == 2
    finally:
        await availability.shutdown()


@pytest.mark.asyncio
async def test_transient_probe_errors_retry_then_deliver_without_losing_watch(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    parent = store.create_conversation(host_id=HOST, workspace="/opt/work/project")
    notices: list[str] = []
    app = SimpleNamespace(
        state=SimpleNamespace(
            host_registry=SimpleNamespace(get=lambda *_args, **_kwargs: object()),
            peer_sweeper=SimpleNamespace(
                notify_line=AsyncMock(
                    side_effect=lambda _sid, line, **_kwargs: notices.append(line)
                )
            ),
        )
    )
    availability = DispatchAvailabilityNotices(store, debounce_s=0.0)
    key = (0, OWNER_A, parent.id, HOST)
    attempts = 0

    async def probe(*_args):
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            raise RuntimeError("temporary routing read failure")
        return True, "pool-a", None

    monkeypatch.setattr(availability, "_parent_active", lambda *_args: parent)
    monkeypatch.setattr(availability, "_has_child_cap_headroom", lambda *_args: True)
    monkeypatch.setattr(availability, "_probe_routing_ready", probe)
    monkeypatch.setattr(
        "omnigent.server.dispatch_availability._NOTICE_RETRY_DELAYS_S", (0.001, 0.001, 0.001)
    )
    try:
        availability.record_dispatch_blocked(app, *key)
        availability.notify_owner_recovery(app, 0, OWNER_A, host_id=HOST)
        await poll_until_async(lambda: attempts == 3 and len(notices) == 1, timeout_s=2.0)

        assert attempts == 3
        assert len(notices) == 1
        assert key not in availability._dispatch_watches
        assert key not in availability._dispatch_locks
    finally:
        await availability.shutdown()


@pytest.mark.asyncio
async def test_unknown_deadline_gets_slow_fallback_and_cancel_stops_it(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    parent = store.create_conversation(host_id=HOST, workspace="/opt/work/project")
    notices: list[str] = []
    sweeper = SimpleNamespace(
        notify_line=AsyncMock(side_effect=lambda _sid, line, **_kwargs: notices.append(line))
    )
    app = SimpleNamespace(
        state=SimpleNamespace(
            host_registry=SimpleNamespace(get=lambda *_args, **_kwargs: object()),
            peer_sweeper=sweeper,
        )
    )
    availability = DispatchAvailabilityNotices(store, debounce_s=0.0)
    key = (0, OWNER_A, parent.id, HOST)
    probe_ready = [False]

    async def probe(*_args):
        return (probe_ready[0], "pool-a" if probe_ready[0] else None, None)

    monkeypatch.setattr("omnigent.server.dispatch_availability._SLOW_RECHECK_S", 0.01)
    monkeypatch.setattr(availability, "_parent_active", lambda *_args: parent)
    monkeypatch.setattr(availability, "_has_child_cap_headroom", lambda *_args: True)
    monkeypatch.setattr(availability, "_probe_routing_ready", probe)
    try:
        availability.record_dispatch_blocked(app, *key)
        availability.notify_owner_recovery(app, 0, OWNER_A, host_id=HOST)
        await asyncio.wait_for(availability._dispatch_tasks[key], timeout=2.0)
        probe_ready[0] = True
        fallback = availability._fallback_tasks[key][1]
        await asyncio.wait_for(fallback, timeout=2.0)

        assert len(notices) == 1
        assert key not in availability._dispatch_watches

        availability.record_dispatch_blocked(app, *key)
        fallback = availability._fallback_tasks[key][1]
        availability.cancel_parent(0, parent.id)
        assert key not in availability._dispatch_watches
        assert key not in availability._dispatch_locks
        await asyncio.sleep(0)
        assert fallback.cancelled() or fallback.done()
    finally:
        await availability.shutdown()


@pytest.mark.asyncio
async def test_concurrency_queue_turning_into_outage_aborts_drops_prompt_and_watches(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.server.session_choice_runtime import ChoiceReleasePlan

    store = SqlAlchemyConversationStore(db_uri)
    parent = store.create_conversation(host_id=HOST, workspace="/opt/work/project")
    child = store.create_conversation(
        parent_conversation_id=parent.id,
        kind="sub_agent",
        host_id=HOST,
        workspace="/opt/work/project",
        labels={
            LABEL: f"queued@{HOST}",
            SLOT_LABEL: f"queued@{HOST}@pool-a",
            CHOICE_LABEL: json.dumps({"agent": "agent-a", "pool": "pool-a", "work_type": "work"}),
            "omnigent.initial_message": json.dumps({"status": "queued", "reason": "pool_full"}),
        },
    )
    notices: list[tuple[str, str]] = []
    inputs = SimpleNamespace()
    sweeper = SimpleNamespace(
        notify_line=AsyncMock(side_effect=lambda sid, line, **_kw: notices.append((sid, line)))
    )
    availability = DispatchAvailabilityNotices(store, debounce_s=0.05)
    queue = HostLoadQueue(store)
    app = SimpleNamespace(
        state=SimpleNamespace(
            conversation_store=store,
            host_load_inputs=inputs,
            child_cap_locks=ChildCapLocks(),
            peer_sweeper=sweeper,
            dispatch_availability=availability,
        )
    )
    monkeypatch.setattr(
        "omnigent.server.session_choice_runtime.plan_release_choice",
        AsyncMock(
            return_value=ChoiceReleasePlan(
                action="abort_outage",
                marker=f"queued@{HOST}@pool-a",
                owner=OWNER_A,
                work_type="work",
                fault_reason="exhausted",
                affected_pools=("pool-a",),
                clears_at=time.time() + 600.0,
                pool="pool-a",
            )
        ),
    )
    start_spy = AsyncMock()
    monkeypatch.setattr(queue, "_start", start_spy)
    try:
        released = await queue.release(app, child.id, HOST)
        assert not released
        start_spy.assert_not_awaited()
        updated = store.get_conversation(child.id)
        assert updated is not None
        assert held_host(updated) is None
        assert LABEL not in updated.labels
        assert SLOT_LABEL not in updated.labels
        assert json.loads(updated.labels["omnigent.initial_message"]) == {
            "status": "cancelled",
            "reason": "exhausted",
        }
        assert len(notices) == 1
        assert notices[0][0] == parent.id
        assert "exhausted" in notices[0][1]
        assert (0, OWNER_A, parent.id, HOST) in availability._dispatch_watches
    finally:
        await queue.shutdown()
        await availability.shutdown()


@pytest.mark.asyncio
async def test_same_agent_switch_allowed_but_no_cross_agent_rebind(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """U1-B: unstarted auto-routed child switches pools on same agent_id only, never agent_id."""
    from omnigent.entities import NewConversationItem
    from omnigent.entities.conversation import MessageData, SlashCommandData, StartupInputOptions
    from omnigent.server.session_choice_runtime import plan_release_choice
    from omnigent.stores.conversation_store import PENDING_INPUT_RESPONSE_ID

    agent_a = "a" * 32
    agent_b = "b" * 32
    store = SqlAlchemyConversationStore(db_uri)
    parent = store.create_conversation(host_id=HOST, workspace="/opt/work/project")
    raw = {
        "schemaVersion": 1,
        "hosts": {
            HOST: {
                "work": [
                    [
                        {
                            "links": [
                                {
                                    "agent": agent_a,
                                    "model": "model-a",
                                    "meter": "pool-a",
                                },
                                {
                                    "agent": agent_b,
                                    "model": "model-b",
                                    "meter": "pool-b",
                                },
                            ]
                        }
                    ]
                ]
            }
        },
        "workTypes": [{"id": "work", "label": "Work", "ifFull": "queue"}],
        "limits": {"pool-a": {"maxRunning": 1}, "pool-b": {"maxRunning": 2}},
    }
    settings_cross = parse_session_choice(raw)
    child_cross = store.create_conversation(
        agent_id=agent_a,
        parent_conversation_id=parent.id,
        kind="sub_agent",
        host_id=HOST,
        workspace="/opt/work/project",
        labels={
            SLOT_LABEL: f"queued@{HOST}@pool-a",
            CHOICE_LABEL: json.dumps(
                {
                    "agent": agent_a,
                    "model": "model-a",
                    "meter": "pool-a",
                    "pool": "pool-a",
                    "work_type": "work",
                    "choice_source": "session_choice",
                    "rebind_allowed": True,
                }
            ),
        },
    )
    blocker = store.create_conversation(
        agent_id=agent_a,
        parent_conversation_id=parent.id,
        kind="sub_agent",
        host_id=HOST,
        workspace="/opt/work/project",
    )
    state_ref = [settings_cross]
    snapshot_ref = [SimpleNamespace(revision="rev-1", locks={})]

    monkeypatch.setattr(
        "omnigent.server.session_choice_runtime.choice_settings_snapshot",
        lambda _app, _owner: (state_ref[0], snapshot_ref[0]),
    )
    monkeypatch.setattr(
        "omnigent.server.session_choice_runtime.context_request",
        AsyncMock(
            return_value=ChoiceRequest(
                RESERVED_USER_LOCAL, HOST, products={agent_a: "p", agent_b: "p"}
            )
        ),
    )
    monkeypatch.setattr(
        "omnigent.server.session_choice_runtime.authorize_agents",
        AsyncMock(side_effect=lambda _app, req: req),
    )
    monkeypatch.setattr(
        "omnigent.server.session_choice_runtime.inputs",
        lambda _app, _settings, _req, _now: ({}, {"pool-a": (blocker.id,)}, {}),
    )
    monkeypatch.setattr(
        "omnigent.server.session_choice_runtime.with_resolved_quotas",
        lambda _app, _settings, req, _floors, _now, **_kw: req,
    )
    monkeypatch.setattr(
        "omnigent.server.session_choice_runtime.limit_receipt",
        lambda *_a, **_kw: {"savedRevision": "rev-1", "effectiveLimits": {}, "legacyChecks": {}},
    )
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def _noop_lock(_key: str):
        yield

    app = SimpleNamespace(
        state=SimpleNamespace(
            conversation_store=store,
            permission_store=None,
            user_preferences_store=None,
            project_store=None,
            agent_store=None,
            child_cap_locks=SimpleNamespace(hold=_noop_lock),
        )
    )
    # Cross-agent link agent-b is free, yet child MUST stay waiting (no cross-agent rebind).
    plan_cross = await plan_release_choice(app, child_cross, HOST)
    assert plan_cross.action == "wait"

    # Now add a free alternate pool/model link on the exact same agent-a -> switches cleanly.
    raw_same = {
        **raw,
        "limits": {"pool-a": {"maxRunning": 1}, "pool-a2": {"maxRunning": 2}},
        "hosts": {
            HOST: {
                "work": [
                    [
                        {
                            "links": [
                                {
                                    "agent": agent_a,
                                    "model": "model-a",
                                    "meter": "pool-a",
                                },
                                {
                                    "agent": agent_a,
                                    "model": "model-a2",
                                    "meter": "pool-a2",
                                },
                            ]
                        }
                    ]
                ]
            }
        },
    }
    state_ref[0] = parse_session_choice(raw_same)
    plan_same = await plan_release_choice(app, child_cross, HOST)
    assert plan_same.action == "admit"
    assert plan_same.update_model_override == "model-a2"
    assert plan_same.pool == "pool-a2"
    assert plan_same.rebound_from is not None
    assert plan_same.rebound_from["agent"] == agent_a
    assert plan_same.rebound_from["model"] == "model-a"
    assert plan_same.rebound_from["pool"] == "pool-a"

    for item_type, data in (
        (
            "message",
            MessageData(
                role="user",
                content=[{"type": "input_text", "text": "keep the saved model"}],
                startup_options=StartupInputOptions(model_override="model-a"),
            ),
        ),
        (
            "message",
            MessageData(
                role="user",
                content=[{"type": "input_text", "text": "keep the saved tools"}],
                startup_options=StartupInputOptions(tools=[]),
            ),
        ),
        (
            "slash_command",
            SlashCommandData(
                agent="pending",
                name="example-skill",
                arguments="",
                startup_options=StartupInputOptions(model_override="model-a"),
            ),
        ),
    ):
        (saved,) = store.append(
            child_cross.id,
            [
                NewConversationItem(
                    type=item_type,
                    response_id=PENDING_INPUT_RESPONSE_ID,
                    status="in_progress",
                    data=data,
                )
            ],
        )
        pending = await plan_release_choice(app, child_cross, HOST)
        assert pending.action == "wait", data
        assert store.transition_pending_input(
            child_cross.id, saved.id, expected="in_progress", status=None
        )

    from omnigent.server.session_choice import state_for

    monkeypatch.setattr(
        state_for(app).route_holds, "can_admit_routes", lambda *_args, **_kwargs: False
    )
    denied_probe = await plan_release_choice(app, child_cross, HOST)
    assert denied_probe.action == "abort_outage"
    assert denied_probe.fault_reason == "route_hold"
    assert set(denied_probe.affected_pools) == {"pool-a", "pool-a2"}
